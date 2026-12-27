"""
extract_bulk.py — Hromadná extrakcia článkov bez content_text.

Pre každý článok kde content_text IS NULL a deleted_at IS NULL:
  - fetchuje URL a extrahuje text
  - ak text neobsahuje slovenský kontext → soft delete
  - ak text je komerčný → relevance=0
  - ak AI vyhodnotí článok ako šport → soft delete + relevance=0 (classify_ai.py)
  - ak extrakcia zlyhala → zapíše chybu, článok ostáva v DB; šport sa posúdi podľa titulku a URL
  - nežiaduca URL zistená až po presmerovaní (google.com/goto → /match-results/ …) → relevance=0
  - PDF bez čitateľného textu (sken, staré arabské kódovanie AXt) → soft delete + relevance=0
  - článok z google.com/goto sa preradí na skutočnú doménu (source_relink.py)
  - duplikát podľa URL (url_hash / final_url_hash) → novší sa soft-deletne (source_relink.py)
  - duplikát podľa textu (rovnaký content_hash na tej istej doméne) → novší sa soft-deletne

Použitie:
    python extract_bulk.py [--limit N] [--dry-run]
    python extract_bulk.py --retry-blocked [--limit N]   # znova 403 / nedostupné (napr. z alžírskej IP)

--retry-blocked: alžírske weby blokujú server v SK (403, timeout), z alžírskej IP fungujú.
Spustenie z lokálneho stroja proti produkčnej DB:
    SKIP_ENV_LOCAL=1 python extract_bulk.py --retry-blocked --limit 200
"""
from __future__ import annotations

import argparse
import os
import logging
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

_RELATIVE_TEXT_RE = re.compile(
    r"il\s+y\s+a\b|ago\b|yesterday|hier|\bقبل\b",
    re.IGNORECASE,
)

from sqlalchemy import text

from extract_articles_reworked import CandidateArticle, choose_published, extract_candidate, find_bad_path_marker
import task_status
from config.config import get_db_engine, init_cli, init_context
from text_filters import TAMAZIGHT, needs_translation, translation_source
from translate import translate_ar_fr, translate_fields
from classify_ai import ClassificationStopped, classify_and_mark, classify_pending, classify_without_text
from ai_relevance import ai_relevance_batch, assess_and_save, assess_pending
from countries import assign_many
from source_relink import mark_content_duplicate, mark_url_duplicate, relink_source

s, paths = init_context()
logger = logging.getLogger("extract_bulk")


def _to_mysql_dt(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


RETRY_AFTER_DAYS = 7  # prechodné chyby (timeout, sieť, 5xx) sa skúsia znova najskôr po N dňoch
# Prechodná chyba = zopakuje sa automaticky (aj 429 = priveľa požiadaviek); ostatné chyby sú trvalé (len ručne). Používa aj úvodná stránka (web/filters.py).
# (COALESCE: chýbajúca chyba / status nesmie dať NULL, inak by článok vypadol z oboch skupín)
# PDF bez čitateľného textu: sken bez textovej vrstvy alebo staré arabské fonty (QuarkXPress AXt).
# OCR sa neoplatí (test 11/2026: univerzitné plagáty, noviny bez zmienky o Slovensku) → automaticky vyradiť.
UNREADABLE_PDF_ERRORS = {
    "PDF_EXTRACTION_EMPTY": "auto: PDF bez textu (sken)",
    "PDF_LEGACY_ENCODING": "auto: PDF bez textu (staré kódovanie)",
}

# Automatické opakovanie len pre články nájdené za posledných N dní — trvalo nedostupné URL
# (staré PDF, spamové odkazy) sa inak skúšali donekonečna. Ručne (refetch) sa dajú zopakovať vždy.
RETRY_MAX_AGE_DAYS = 30

TRANSIENT_ERROR_SQL = ("((COALESCE(a.fetch_error IN ('TIMEOUT', 'NETWORK_UNREACHABLE', 'ROBOT_CHECK'), 0)"
                       " OR COALESCE(a.http_status, 0) = 429 OR COALESCE(a.http_status, 0) >= 500)"
                       f" AND a.first_seen_at >= NOW() - INTERVAL {RETRY_MAX_AGE_DAYS} DAY)")


def fetch_pending(conn, limit: int) -> list[dict]:
    """Články na extrakciu: najprv nikdy neskúšané (najnovšie prvé), potom prechodné chyby po RETRY_AFTER_DAYS
    (len články nie staršie ako RETRY_MAX_AGE_DAYS — súčasť TRANSIENT_ERROR_SQL).

    Trvalé chyby (403, PDF_LEGACY_ENCODING, EXTRACTION_EMPTY, ...) sa automaticky neopakujú —
    inak by najstaršie neúspešné články zabrali celý limit a nové by sa nikdy nedostali na rad.
    Ručne sa dajú zopakovať cez refetch v detaile článku.
    """
    rows = conn.execute(text(f"""
        SELECT a.id, COALESCE(a.final_url, a.url) AS fetch_url, a.title, a.snippet,
               a.title_fr, a.snippet_fr, a.language,
               a.published_at_real, a.published_at_text, a.relevance
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.content_text IS NULL
          AND a.deleted_at IS NULL
          AND s.is_avoided = 0
          AND (
                a.fetched_at IS NULL
             OR ({TRANSIENT_ERROR_SQL}
                 AND a.fetched_at < NOW() - INTERVAL :retry_days DAY)
          )
        ORDER BY a.fetched_at IS NOT NULL, a.id DESC
        LIMIT :limit
    """), {"limit": limit, "retry_days": RETRY_AFTER_DAYS}).mappings().fetchall()
    return [dict(r) for r in rows]


def fetch_blocked(conn, limit: int) -> list[dict]:
    """Články, ktorých fetch zlyhal na 403 alebo nedostupnosti — bez ohľadu na RETRY_AFTER_DAYS (najnovšie prvé).

    Len články nájdené za posledných RETRY_MAX_AGE_DAYS dní (staršie sa neopakujú, iba ručne).
    """
    rows = conn.execute(text("""
        SELECT a.id, COALESCE(a.final_url, a.url) AS fetch_url, a.title, a.snippet,
               a.title_fr, a.snippet_fr, a.language,
               a.published_at_real, a.published_at_text, a.relevance
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.content_text IS NULL
          AND a.deleted_at IS NULL
          AND s.is_avoided = 0
          AND (a.http_status = 403 OR a.fetch_error LIKE 'HTTPError: 403%'
               OR a.fetch_error IN ('TIMEOUT', 'NETWORK_UNREACHABLE', 'ROBOT_CHECK'))
          AND a.first_seen_at >= NOW() - INTERVAL :max_age DAY
        ORDER BY a.id DESC
        LIMIT :limit
    """), {"limit": limit, "max_age": RETRY_MAX_AGE_DAYS}).mappings().fetchall()
    return [dict(r) for r in rows]


def translate_after_extraction(article_id: int, result, row: dict) -> bool:
    """Preloží content_text (a title/snippet ak chýbajú) pre článok v arabčine alebo tamazight.

    Vracia False ak je vyčerpaný kredit prekladača (DeepL 456) — ďalšie preklady v behu nemajú zmysel.
    """
    api_key = s.deepl_api_key
    source = translation_source(row.get("language"), result.lang_detected)
    if not source:
        return True

    texts, keys = [], []
    if result.content_text:
        texts.append(result.content_text); keys.append("content_text_fr")
    if not row.get("title_fr") and needs_translation(row.get("title"), source):
        texts.append(row["title"]); keys.append("title_fr")
    if not row.get("snippet_fr") and needs_translation(row.get("snippet"), source):
        texts.append(row["snippet"]); keys.append("snippet_fr")

    if not texts:
        return True

    try:
        updates = translate_fields(texts, keys, source, api_key)
        updates["id"] = article_id
        set_clause = ", ".join(f"{k} = :{k}" for k in keys)
        engine = get_db_engine()
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE articles SET {set_clause} WHERE id = :id"), updates)
        logger.info("Preložené %s→FR: id=%s, polia=%s", source.upper(), article_id, keys)
    except Exception as e:
        logger.warning("Preklad zlyhal pre id=%s: %s", article_id, e)
        if getattr(getattr(e, "response", None), "status_code", None) == 456:
            return False
    return True


def save_result(
    conn,
    article_id: int,
    result,
    existing_published_at_real: str | None = None,
    existing_published_at_text: str | None = None,
) -> str:
    """Uloží výsledok extrakcie. Vracia: 'ok', 'soft_deleted', 'commercial', 'failed', 'duplicate', 'pdf_unreadable',
    'bad_url' (text uložený, ale URL je nežiaduca → relevance=0, bez AI a prekladu).

    existing_published_at_real: hodnota published_at_real z DB pred extrakciou (zo SerpAPI ingesta).
    Ak HTML dátum je novší ako SerpAPI dátum, SerpAPI dátum má prednosť — HTML môže obsahovať
    'last modified' namiesto 'published'. Ak stránka dátum nemá, SerpAPI dátum ostáva (choose_published).

    existing_published_at_text: ak je relatívny reťazec ("Il y a X jours") a trafilatura nájde
    absolútny dátum, prepíše sa na ISO dátum z trafilatury.
    """
    html_date = _to_mysql_dt(result.published_at_real)

    published_at_real, published_conf_val = choose_published(
        html_date, str(existing_published_at_real) if existing_published_at_real else None)

    # Ak trafilatura našla absolútny dátum a published_at_text je relatívny reťazec → normalizuj
    normalize_text = (
        published_conf_val == "absolute"
        and published_at_real
        and existing_published_at_text
        and _RELATIVE_TEXT_RE.search(existing_published_at_text)
    )
    normalized_published_at_text = published_at_real[:10] if normalize_text else None

    # Skutočná URL aj pri neúspechu (napr. 403 až na cieľovom webe) — článok z google.com/goto
    # sa preradí na skutočnú doménu a ďalší pokus o fetch pôjde priamo tam.
    if result.final_url:
        conn.execute(text("""
            UPDATE articles
            SET final_url = :final_url, final_url_canonical = :final_url_canonical, final_url_hash = :final_url_hash
            WHERE id = :id
        """), {
            "final_url": result.final_url,
            "final_url_canonical": result.final_url_canonical,
            "final_url_hash": result.final_url_hash,
            "id": article_id,
        })
        relink_source(conn, article_id, result.final_url)

    # Duplikát podľa URL (napr. google.com/goto a priamy odkaz na ten istý článok) — aj keď prišiel ako druhý
    dup = mark_url_duplicate(conn, article_id)
    if dup and dup.deleted and dup.delete_id == article_id:
        conn.execute(text("""
            UPDATE articles SET fetched_at = NOW(), http_status = :http_status WHERE id = :id
        """), {"http_status": result.http_status, "id": article_id})
        return "duplicate"

    # Nežiaduca URL (zápasy, vyhľadávanie, tagy…) zistená až teraz — článok prišiel cez google.com/goto,
    # takže ingest ju nevidel. Rovnako ako ingest: relevance=0 + poznámka (ručné hodnotenie sa nemení).
    bad_url = False
    bad_marker = find_bad_path_marker(result.final_url)
    if bad_marker:
        res = conn.execute(text("""
            UPDATE articles SET relevance = 0, relevance_note = :note WHERE id = :id AND relevance IS NULL
        """), {"note": f"auto: URL ({bad_marker})", "id": article_id})
        bad_url = bool(res.rowcount)

    if result.extraction_ok and result.no_slovak_context:
        conn.execute(text("""
            UPDATE articles SET deleted_at = NOW() WHERE id = :id
        """), {"id": article_id})
        return "soft_deleted"

    if result.extraction_ok and result.is_commercial:
        conn.execute(text("""
            UPDATE articles
            SET fetched_at          = NOW(),
                http_status         = :http_status,
                fetch_error         = :fetch_error,
                content_text        = :content_text,
                content_hash        = :content_hash,
                published_at_real   = :published_at_real,
                published_conf      = :published_conf,
                published_at_text   = COALESCE(:norm_text, published_at_text),
                lang_detected       = :lang_detected,
                extraction_ok       = 1,
                relevance_note      = CASE WHEN relevance IS NULL THEN :note ELSE relevance_note END,
                relevance           = CASE WHEN relevance IS NULL THEN 0 ELSE relevance END
            WHERE id = :id
        """), {
            "note": f"auto: komerčné ({result.commercial_word})",
            "http_status": result.http_status,
            "fetch_error": result.fetch_error,
            "content_text": result.content_text,
            "content_hash": result.content_hash,
            "published_at_real": published_at_real,
            "published_conf": published_conf_val,
            "norm_text": normalized_published_at_text,
            "lang_detected": result.lang_detected,
            "id": article_id,
        })
        return "commercial"

    if result.extraction_ok:
        conn.execute(text("""
            UPDATE articles
            SET final_url           = :final_url,
                final_url_canonical = :final_url_canonical,
                final_url_hash      = :final_url_hash,
                fetched_at          = NOW(),
                http_status         = :http_status,
                fetch_error         = NULL,
                content_text        = :content_text,
                content_hash        = :content_hash,
                published_at_real   = :published_at_real,
                published_conf      = :published_conf,
                published_at_text   = COALESCE(:norm_text, published_at_text),
                lang_detected       = :lang_detected,
                extraction_ok       = 1
            WHERE id = :id
        """), {
            "final_url": result.final_url,
            "final_url_canonical": result.final_url_canonical,
            "final_url_hash": result.final_url_hash,
            "http_status": result.http_status,
            "content_text": result.content_text,
            "content_hash": result.content_hash,
            "published_at_real": published_at_real,
            "published_conf": published_conf_val,
            "norm_text": normalized_published_at_text,
            "lang_detected": result.lang_detected,
            "id": article_id,
        })
        return "bad_url" if bad_url else "ok"

    # extrakcia zlyhala
    conn.execute(text("""
        UPDATE articles
        SET fetched_at  = NOW(),
            http_status = :http_status,
            fetch_error = :fetch_error,
            extraction_ok = 0
        WHERE id = :id
    """), {
        "http_status": result.http_status,
        "fetch_error": result.fetch_error,
        "id": article_id,
    })

    # Nečitateľné PDF — vyradiť; ručne hodnotené články (relevance nastavená) sa nemažú
    note = UNREADABLE_PDF_ERRORS.get(result.fetch_error or "")
    if note:
        res = conn.execute(text("""
            UPDATE articles
            SET deleted_at = NOW(), relevance = 0, relevance_note = :note
            WHERE id = :id AND relevance IS NULL
        """), {"note": note, "id": article_id})
        if res.rowcount:
            return "pdf_unreadable"
    return "failed"


def translate_missing_titles(limit: int, dry_run: bool) -> int:
    """Preloží title/snippet pre arabské články s extraction_ok=1 a chýbajúcim title_fr."""
    api_key = s.deepl_api_key

    engine = get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT id, title, snippet, title_fr, snippet_fr
            FROM articles
            WHERE (lang_detected = 'ar' OR language = 'ar')
              AND 'ber' NOT IN (COALESCE(lang_detected, ''), COALESCE(language, ''))
              AND title_fr IS NULL
              AND title REGEXP '[ء-ي]'      -- MZV Alžírska: francúzsky titulok, arabský text
              AND deleted_at IS NULL
            ORDER BY id
            LIMIT :limit
        """), {"limit": limit}).mappings().fetchall()
        rows = [dict(r) for r in rows]

    if not rows:
        logger.info("translate_missing_titles: žiadne články na preklad.")
        return 0

    logger.info("translate_missing_titles: %s článkov na preklad nadpisov.", len(rows))
    count = 0
    for row in rows:
        texts, keys = [], []
        if row.get("title"):
            texts.append(row["title"]); keys.append("title_fr")
        if not row.get("snippet_fr") and row.get("snippet"):
            texts.append(row["snippet"]); keys.append("snippet_fr")
        if not texts:
            continue

        if dry_run:
            logger.info("[DRY-RUN] id=%s: preložilo by %s", row["id"], keys)
            count += 1
            continue

        try:
            translated = translate_ar_fr(texts, api_key=api_key)
            updates = dict(zip(keys, translated))
            updates["id"] = row["id"]
            set_clause = ", ".join(f"{k} = :{k}" for k in keys)
            with engine.begin() as conn:
                conn.execute(text(f"UPDATE articles SET {set_clause} WHERE id = :id"), updates)
            logger.info("Preložené AR→FR nadpis: id=%s, polia=%s", row["id"], keys)
            count += 1
        except Exception as e:
            logger.warning("Preklad zlyhal pre id=%s: %s", row["id"], e)

    return count


TAMAZIGHT_BATCH = 5     # jeden článok ~1 min


def translate_pending_tamazight(limit: int = TAMAZIGHT_BATCH) -> int:
    """Dobehne preklad článkov v tamazight, pri ktorých model predtým neodpovedal (posledných RETRY_MAX_AGE_DAYS)."""
    if not os.getenv("NVIDIA_API_KEY", "").strip():
        return 0
    engine = get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT id, title, snippet, title_fr, snippet_fr, content_text
            FROM articles
            WHERE 'ber' IN (COALESCE(lang_detected, ''), COALESCE(language, ''))
              AND content_text IS NOT NULL AND content_text_fr IS NULL
              AND deleted_at IS NULL AND COALESCE(relevance, 1) <> 0
              AND first_seen_at >= NOW() - INTERVAL :max_age DAY
            ORDER BY id DESC
            LIMIT :limit
        """), {"limit": limit, "max_age": RETRY_MAX_AGE_DAYS}).mappings().fetchall()
    count = 0
    for row in rows:
        texts, keys = [row["content_text"]], ["content_text_fr"]
        for col in ("title", "snippet"):
            if row[col] and not row[f"{col}_fr"]:
                texts.append(row[col]); keys.append(f"{col}_fr")
        try:
            updates = translate_fields(texts, keys, "ber")
        except Exception as e:
            logger.warning("Preklad tamazight zlyhal pre id=%s (%s) — skúsi sa v ďalšom behu.", row["id"], e)
            break
        set_clause = ", ".join(f"{k} = :{k}" for k in keys)
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE articles SET {set_clause} WHERE id = :id"), {**updates, "id": row["id"]})
        logger.info("Preložené BER→FR: id=%s, polia=%s", row["id"], keys)
        count += 1
    return count


def extract_result(counts: dict[str, int]) -> str:
    """Výsledok pre úvodnú stránku; nulové položky okrem počtu ponechaných sa vynechajú."""
    irrelevant = sum(counts[k] for k in ("commercial", "ai_sport", "pdf_unreadable", "bad_url"))
    parts = [("ponechaných článkov", counts["ok"]), ("bez zmienky o Slovensku", counts["soft_deleted"]),
             ("duplikáty", counts["duplicate"]), ("šport, reklama a nečitateľné", irrelevant), ("nestiahnuté", counts["failed"])]
    return ", ".join(f"{label} {n}" for i, (label, n) in enumerate(parts) if n or i == 0)


def main() -> int:
    init_cli("extract_bulk")  # logovanie do stderr + logs/ (inak sa INFO vrátane súhrnu nevypíše)
    p = argparse.ArgumentParser(description="Hromadná extrakcia článkov bez content_text.")
    p.add_argument("--limit", type=int, default=50, help="Max počet článkov (default 50)")
    p.add_argument("--dry-run", action="store_true", help="Len vypíše čo by urobil, nezapisuje")
    p.add_argument("--retry-blocked", action="store_true",
                   help="Znova skúsi články s chybou 403 / NETWORK_UNREACHABLE / TIMEOUT (napr. z alžírskej IP)")
    args = p.parse_args()

    task = None if args.dry_run else task_status.start("extract", "sťahovanie textov")
    engine = get_db_engine()
    logger.info("DB: %s@%s/%s", s.db_user, s.db_host, s.db_name)

    with engine.begin() as conn:
        pending = fetch_blocked(conn, args.limit) if args.retry_blocked else fetch_pending(conn, args.limit)

    if not pending:
        logger.info("Žiadne články na extrakciu.")
        if task:
            task.finish("žiadne články na stiahnutie")
        return 0

    logger.info("Pending: %s článkov (limit=%s)", len(pending), args.limit)

    counts = {"ok": 0, "soft_deleted": 0, "commercial": 0, "failed": 0, "duplicate": 0, "ai_sport": 0,
              "pdf_unreadable": 0, "bad_url": 0, "ai_relevant": 0, "ai_irrelevant": 0}
    ai_stopped = False
    ai_rel_stopped = False
    translation_stopped = False
    last_domain_fetch: dict[str, float] = {}
    DOMAIN_DELAY = 1.5  # min. sekúnd medzi requestmi na rovnakú doménu

    for n, row in enumerate(pending, 1):
        if task:
            task.progress(f"článok {n} z {len(pending)}")
        article_id = row["id"]
        url = row["fetch_url"]
        if not url:
            logger.warning("id=%s: žiadna URL, preskakujem", article_id)
            continue

        domain = urlparse(url).netloc
        since_last = time.time() - last_domain_fetch.get(domain, 0.0)
        if since_last < DOMAIN_DELAY:
            time.sleep(DOMAIN_DELAY - since_last)

        logger.info("Fetching id=%s: %s", article_id, url)
        candidate = CandidateArticle(
            url=url,
            title=row.get("title"),
            snippet=row.get("snippet"),
        )
        result = extract_candidate(candidate)
        last_domain_fetch[domain] = time.time()

        if args.dry_run:
            status = "ok" if result.extraction_ok else "failed"
            if result.extraction_ok and result.no_slovak_context:
                status = "soft_deleted"
            elif result.extraction_ok and result.is_commercial:
                status = "commercial"
            elif result.fetch_error in UNREADABLE_PDF_ERRORS and row.get("relevance") is None:
                status = "pdf_unreadable"
            elif result.extraction_ok and row.get("relevance") is None and find_bad_path_marker(result.final_url):
                status = "bad_url"
            logger.info("[DRY-RUN] id=%s → %s", article_id, status)
            counts[status] += 1
            continue

        with engine.begin() as conn:
            status = save_result(conn, article_id, result, row.get("published_at_real"), row.get("published_at_text"))

        # Ten istý článok pod inou URL (AMP, iná kategória) — pred AI a prekladom, nech sa za duplikát neplatí
        if status == "ok":
            with engine.begin() as conn:
                dup = mark_content_duplicate(conn, article_id)
            if dup and dup.deleted and dup.delete_id == article_id:
                status = "duplicate"

        # Krajina: až teraz je známa skutočná doména (google.com/goto) a text
        if status not in ("duplicate", "soft_deleted"):
            with engine.begin() as conn:
                assign_many(conn, [article_id])

        # Tamazight najprv preložiť: AI originálu nerozumie (článok o vládnej komisii označila za futbal, 12/2026)
        is_tamazight = translation_source(row.get("language"), result.lang_detected) == TAMAZIGHT
        if is_tamazight and status == "ok" and row.get("relevance") != 0:
            translate_after_extraction(article_id, result, row)

        # AI klasifikácia pred prekladom — športové články neprekladáme
        if status == "ok" and not ai_stopped:
            try:
                if classify_and_mark(article_id, row.get("title"), result.content_text) == "sport":
                    status = "ai_sport"
            except ClassificationStopped as e:
                ai_stopped = True
                logger.warning("AI klasifikácia zastavená (%s) — dokončí sa pri ďalšom behu.", e)

        # AI návrh relevancie (len návrh, relevance/deleted_at nemení) — ponechané, ručne neoznačené články
        if status == "ok" and row.get("relevance") is None and not ai_rel_stopped:
            try:
                ai_rel = assess_and_save(article_id)
                if ai_rel is not None:
                    counts["ai_relevant" if ai_rel else "ai_irrelevant"] += 1
            except ClassificationStopped as e:
                ai_rel_stopped = True
                logger.warning("AI relevancia zastavená (%s) — dokončí sa pri ďalšom behu.", e)

        # prekladajú sa len ponechané články — nie zmazané (bez SK kontextu, duplikát), komerčné,
        # neúspešné ani skôr označené ako irelevantné (relevance=0)
        if status == "ok" and row.get("relevance") != 0 and not translation_stopped and not is_tamazight:
            if not translate_after_extraction(article_id, result, row):
                translation_stopped = True
                logger.warning("Kredit prekladača vyčerpaný (456) — ďalšie články v tomto behu sa neprekladajú.")
        counts[status] += 1
        logger.info("id=%s → %s", article_id, status)
        time.sleep(0.3)

    # Tamazight bez prekladu ešte pred AI — tá číta preklad
    if task:
        task.progress("AI a preklady starších článkov")
        logger.info("Dobehnutý preklad tamazight: %s", translate_pending_tamazight())
    # Dobehnutie AI klasifikácie pre články, kde predtým zlyhalo API
    if not args.dry_run and not ai_stopped:
        counts["ai_sport"] += classify_pending(limit=args.limit)["sport"]
        # Nestiahnuté články filtrom športu inak neprejdú — posúdia sa aspoň podľa titulku a URL
        counts["ai_sport"] += classify_without_text()["sport"]
    # Dobehnutie AI návrhov relevancie (staršie články, zlyhané volania)
    if not args.dry_run and not ai_rel_stopped:
        # veľký model ~10–25 s/článok — v dennom behu len malá dávka, staršie: python ai_relevance.py --apply
        rel = assess_pending(limit=min(args.limit, ai_relevance_batch()))
        counts["ai_relevant"] += rel["relevant"]
        counts["ai_irrelevant"] += rel["irrelevant"]

    logger.info(
        "Hotovo: ok=%s, soft_deleted=%s, commercial=%s, failed=%s, duplicate=%s, ai_sport=%s, pdf_unreadable=%s, "
        "bad_url=%s, ai_relevant=%s, ai_irrelevant=%s",
        counts["ok"], counts["soft_deleted"], counts["commercial"], counts["failed"], counts["duplicate"],
        counts["ai_sport"], counts["pdf_unreadable"], counts["bad_url"], counts["ai_relevant"], counts["ai_irrelevant"]
    )

    translated = translate_missing_titles(args.limit, args.dry_run)
    logger.info("Preložených nadpisov: %s", translated)
    if task:
        task.finish(extract_result(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())