"""
scheduler.py — Spúšťa pipeline každý deň o SCHEDULE_TIME (predvolene 04:30, podľa TZ z prostredia).

Pipeline:
  1. search_flow_news.py
  2. ingest_to_dz_news_reworked.py
  3. extract_bulk.py

Po skončení odošle emailové upozornenie. V maili sú len články, ktoré prešli filtrami
(nie zmazané, nie relevance=0, nie AI šport) — viď _EMAIL_FILTER_SQL. Články bez textu
(extrakcia zlyhala) sú v samostatnej sekcii, a to len ak titulok/snippet spomína Slovensko.
Pod počtami je rozpis, prečo ostatné články v maili nie sú (fetch_breakdown, _email_bucket).
"""
from __future__ import annotations

import base64
import logging
import os
import smtplib
import subprocess
import sys
import time
from datetime import date, datetime
from email.message import EmailMessage
from urllib.parse import urlparse

import digest
import mailer
import subscriptions
import task_status
from config.config import get_db_engine, init_context

s, paths = init_context()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("scheduler")

PIPELINE = [
    "search_flow_news.py",
    "ingest_to_dz_news_reworked.py",
    "extract_bulk.py",
]

DEFAULT_SCHEDULE_TIME = (4, 30)


def parse_schedule_time(value: str | None) -> tuple[int, int]:
    """'HH:MM' → (hodina, minúta); neplatná hodnota → DEFAULT_SCHEDULE_TIME."""
    try:
        h, m = (int(x) for x in (value or "").strip().split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    if value and value.strip():
        logging.getLogger(__name__).warning("Neplatné SCHEDULE_TIME=%r, použijem %02d:%02d", value, *DEFAULT_SCHEDULE_TIME)
    return DEFAULT_SCHEDULE_TIME


RUN_HOUR, RUN_MINUTE = parse_schedule_time(os.getenv("SCHEDULE_TIME"))


_AR_RE = __import__("re").compile(r"[\u0600-\u06FF]")


def _is_arabic(text: str | None) -> bool:
    return bool(text and _AR_RE.search(text))


def _detect_lang(text: str | None) -> str:
    """Detekuje jazyk z textu. Vracia kód jazyka alebo '?'."""
    from text_filters import detect_language
    return detect_language(text) or "?"


def _translate_missing_for_email(engine, rows) -> dict[int, dict]:
    """Preloží title/snippet pre arabské články bez title_fr. Uloží do DB. Vracia {id: {title_fr, snippet_fr}}."""
    api_key = s.deepl_api_key

    from translate import translate_ar_fr
    from sqlalchemy import text

    # zozbieraj článkov ktoré nemajú title_fr a majú arabský title alebo snippet
    pending: list[tuple[int, str | None, str | None]] = []  # (id, title, snippet)
    for r in rows:
        article_id, title, title_fr, snippet, snippet_fr = r[0], r[1], r[2], r[3], r[4]
        if title_fr:
            continue
        if _is_arabic(title) or _is_arabic(snippet):
            pending.append((article_id, title, snippet))

    if not pending:
        return {}

    result: dict[int, dict] = {}
    for article_id, title, snippet in pending:
        texts, keys = [], []
        if title:
            texts.append(title); keys.append("title_fr")
        if snippet:
            texts.append(snippet); keys.append("snippet_fr")
        if not texts:
            continue
        try:
            translated = translate_ar_fr(texts, api_key=api_key)
            updates = dict(zip(keys, translated))
            updates["id"] = article_id
            set_clause = ", ".join(f"{k} = :{k}" for k in keys)
            with engine.begin() as conn:
                conn.execute(text(f"UPDATE articles SET {set_clause} WHERE id = :id"), updates)
            result[article_id] = updates
            logger.info("Email preklad uložený do DB: id=%s", article_id)
        except Exception as e:
            logger.warning("Preklad pre email zlyhal id=%s: %s", article_id, e)

    return result


# Filtre pre email: skryté (bez SK kontextu, šport, duplikát), irelevantné a AI šport nevypisujeme
_EMAIL_FILTER_SQL = """
    a.deleted_at IS NULL
    AND COALESCE(a.relevance, 1) <> 0
    AND COALESCE(a.ai_label, '') <> 'sport'
"""


def _mentions_slovakia(*texts: str | None) -> bool:
    """Spomína text Slovensko? (rovnaké výrazy ako filter v extrakcii)"""
    from text_filters import slovak_context_terms
    terms = [t.lower() for t in slovak_context_terms(s.search_terms.get("slovakia"))]
    combined = " ".join(t for t in texts if t).lower()
    return any(term in combined for term in terms)


# ── zobrazenie článku v maili ─────────────────────────────────────────────────

def _is_pdf_url(*urls: str | None) -> bool:
    return any(u and urlparse(u).path.lower().endswith(".pdf") for u in urls)


def _display_title_snippet(title, snippet, url, final_url, text_body) -> tuple[str | None, str | None]:
    """Titulok a druhý riadok do mailu. PDF je celé vydanie novín: titulok od Google patrí článku
    z prvej strany (často rozsypaný pri čítaní stĺpcov) — namiesto snippetu ide úsek okolo zmienky o SK."""
    if not _is_pdf_url(url, final_url):
        return title, snippet
    from ai_relevance import SLOVAK_RE
    from text_filters import is_garbled_title, slovak_excerpt
    domain = urlparse(final_url or url).netloc.removeprefix("www.")
    clean = None if is_garbled_title(title) else title
    head = f"PDF {domain}" + (f": {clean}" if clean else "")
    return head, slovak_excerpt(text_body, SLOVAK_RE) or (snippet if clean else None)


def _ai_select(conn) -> str:
    """Stĺpce AI návrhu do SELECTu; bez migrácie 004 NULL (mail funguje aj bez nej)."""
    try:
        from ai_relevance import columns_ready
        if columns_ready(conn):
            return "a.ai_relevance, a.ai_relevance_conf, a.ai_relevance_reason"
    except Exception as e:
        logger.warning("AI návrh do mailu nedostupný: %s", e)
    return "NULL AS ai_relevance, NULL AS ai_relevance_conf, NULL AS ai_relevance_reason"


# Prečo článok nie je v maili — poradie = priorita (článok patrí do prvej zhodnej kategórie)
_BUCKET_LABELS = {
    "sport":       "šport (AI)",
    "duplicate":   "duplikát",
    "commercial":  "komerčné",
    "unreadable":  "nečitateľné PDF / nežiaduca URL",
    "irrelevant":  "označené ako nerelevantné",
    "deleted":     "bez zmienky o Slovensku (zmazané)",
    "no_text_sk":  "text sa nestiahol, spomína Slovensko",
    "no_text":     "text sa nestiahol, Slovensko nespomína",
    "shown":       "v maili",
}


def _email_bucket(ai_label, relevance, note, deleted, has_text, mentions_sk) -> str:
    """Kategória článku pre rozpis v maili (rovnaké pravidlá ako _EMAIL_FILTER_SQL + SK filter)."""
    note = (note or "").lower()
    if ai_label == "sport":
        return "sport"
    if note.startswith("auto: duplikát"):
        return "duplicate"
    if note.startswith("auto: komerčné"):
        return "commercial"
    if note.startswith("auto: pdf") or note.startswith("auto: url"):
        return "unreadable"
    if relevance == 0:
        return "irrelevant"
    if deleted:
        return "deleted"
    if not has_text:
        return "no_text_sk" if mentions_sk else "no_text"
    return "shown"


def format_breakdown(counts: dict[str, int], skip: tuple[str, ...] = ("shown",)) -> str:
    """„bez zmienky o Slovensku (zmazané) 7, šport (AI) 3“ — v poradí _BUCKET_LABELS, nuly vynechané."""
    return ", ".join(f"{label} {counts[k]}" for k, label in _BUCKET_LABELS.items()
                     if counts.get(k) and k not in skip)


def fetch_breakdown(run_ids: list[int], run_start: datetime) -> tuple[dict[str, int], dict[str, int]]:
    """Rozpis článkov tohto behu (nové, znovu videné) podľa toho, prečo (ne)sú v maili."""
    new, reseen = {}, {}
    try:
        from config.config import get_db_engine
        from sqlalchemy import text
        placeholders = ", ".join(f":r{i}" for i in range(len(run_ids)))
        params = {f"r{i}": v for i, v in enumerate(run_ids)}
        params["run_start"] = run_start.strftime("%Y-%m-%d %H:%M:%S")
        with get_db_engine().begin() as conn:
            rows = conn.execute(text(f"""
                SELECT DISTINCT a.id, a.first_seen_at >= :run_start AS is_new, a.ai_label, a.relevance,
                       a.relevance_note, a.deleted_at IS NOT NULL, a.content_text IS NOT NULL,
                       a.title, a.title_fr, a.snippet, a.snippet_fr
                FROM articles a
                JOIN run_articles ra ON ra.article_id = a.id
                WHERE ra.run_id IN ({placeholders})
            """), params).fetchall()
        for r in rows:
            bucket = _email_bucket(r[2], r[3], r[4], r[5], r[6], _mentions_slovakia(r[7], r[8], r[9], r[10]))
            target = new if r[1] else reseen
            target[bucket] = target.get(bucket, 0) + 1
    except Exception as e:
        logger.warning("Nepodarilo sa spočítať rozpis článkov: %s", e)
    return new, reseen


def _add_countries(engine, articles: list[dict]) -> None:
    """Doplní článkom kľúč 'countries' (názvy krajín, [] = nezaradený). Bez migrácie 006 nič nepridá."""
    from countries import countries_for, countries_ready
    try:
        with engine.begin() as conn:
            if not countries_ready(conn):
                return
            by_id = countries_for(conn, [a["id"] for a in articles])
    except Exception as e:
        logger.warning("Krajiny do mailu nedostupné: %s", e)
        return
    for a in articles:
        a["countries"] = [c["name"] for c in by_id.get(a["id"], [])]


def _article_url(url: str | None, final_url: str | None) -> str | None:
    """Presmerovanie cez Google (google.com/goto?…) nahradí skutočnou adresou článku."""
    host = urlparse(url or "").netloc.removeprefix("www.")
    return final_url if final_url and (host == "google.com" or host.endswith(".google.com")) else url


def fetch_reseen_articles(run_ids: list[int], run_start: datetime) -> list[dict]:
    """Vráti články z tohto behu, ktoré existovali pred spustením pipeline."""
    try:
        from config.config import get_db_engine
        from sqlalchemy import text
        engine = get_db_engine()
        placeholders = ", ".join(f":r{i}" for i in range(len(run_ids)))
        params = {f"r{i}": v for i, v in enumerate(run_ids)}
        params["run_start"] = run_start.strftime("%Y-%m-%d %H:%M:%S")
        with engine.begin() as conn:
            rows = conn.execute(text(f"""
                SELECT a.id, COALESCE(a.title_fr, a.title) AS title, a.title AS orig_title, a.url, a.final_url,
                       COALESCE(a.lang_detected, a.language, '?') AS lang, {_ai_select(conn)}, a.published_at_real,
                       CASE WHEN a.url LIKE '%.pdf' OR a.final_url LIKE '%.pdf' THEN a.content_text END AS pdf_text
                FROM articles a
                JOIN run_articles ra ON ra.article_id = a.id
                WHERE ra.run_id IN ({placeholders})
                  AND a.first_seen_at < :run_start
                  AND a.content_text IS NOT NULL
                  AND {_EMAIL_FILTER_SQL}
            """), params).mappings().fetchall()
        result = []
        for r in rows:
            lang = r["lang"]
            if not lang or lang == "?":
                lang = _detect_lang(r["orig_title"])
            title, _ = _display_title_snippet(r["title"], None, r["url"], r["final_url"], r["pdf_text"])
            result.append({"id": r["id"], "title": title, "url": _article_url(r["url"], r["final_url"]), "lang": lang,
                           "published": r["published_at_real"], "ai": r["ai_relevance"], "ai_reason": r["ai_relevance_reason"]})
        _add_countries(engine, result)
        return result
    except Exception as e:
        logger.warning("Nepodarilo sa načítať znovu videné články: %s", e)
        return []


def fetch_todays_articles(run_ids: list[int], run_start: datetime) -> tuple[list[dict], list[dict]]:
    """Nové články z tohto behu, ktoré prešli filtrami. Arabské bez prekladu preloží a uloží do DB.

    Vracia (overené, neoverené): overené majú text a prešli SK/komerčným/AI filtrom; neoverené sú
    články, ktorých extrakcia zlyhala, ale titulok alebo snippet spomína Slovensko.
    """
    try:
        from config.config import get_db_engine
        from sqlalchemy import text
        engine = get_db_engine()
        placeholders = ", ".join(f":r{i}" for i in range(len(run_ids)))
        params = {f"r{i}": v for i, v in enumerate(run_ids)}
        params["run_start"] = run_start.strftime("%Y-%m-%d %H:%M:%S")
        with engine.begin() as conn:
            rows = conn.execute(text(f"""
                SELECT a.id, a.title, a.title_fr, a.snippet, a.snippet_fr, a.url,
                       a.content_text IS NOT NULL AS has_text, COALESCE(a.lang_detected, a.language, '?') AS lang,
                       a.final_url, {_ai_select(conn)},
                       CASE WHEN a.url LIKE '%.pdf' OR a.final_url LIKE '%.pdf' THEN a.content_text END AS pdf_text,
                       a.published_at_real
                FROM articles a
                JOIN run_articles ra ON ra.article_id = a.id
                WHERE ra.run_id IN ({placeholders})
                  AND a.first_seen_at >= :run_start
                  AND {_EMAIL_FILTER_SQL}
                ORDER BY a.first_seen_at DESC
            """), params).fetchall()

        # neoverené (bez textu) len ak titulok/snippet spomína Slovensko — inak by v maili boli aj
        # športové a nesúvisiace články, ktoré filtrami neprešli len preto, že sa nedali stiahnuť
        rows = [r for r in rows if r[6] or _mentions_slovakia(r[1], r[2], r[3], r[4])]

        translations = _translate_missing_for_email(engine, rows)

        verified, unverified = [], []
        for r in rows:
            (article_id, title, title_fr, snippet, snippet_fr, url, has_text, lang_detected,
             final_url, ai_rel, _, ai_reason, pdf_text, published) = r
            tr = translations.get(article_id, {})
            if not lang_detected or lang_detected == "?":
                lang_detected = _detect_lang(title or snippet)
            shown_title, shown_snippet = _display_title_snippet(
                tr.get("title_fr") or title_fr or title, tr.get("snippet_fr") or snippet_fr or snippet,
                url, final_url, pdf_text)
            (verified if has_text else unverified).append({
                "id":      article_id,
                "title":   shown_title,
                "snippet": shown_snippet,
                "url":     _article_url(url, final_url),
                "lang":    lang_detected,
                "published": published,
                "ai":      ai_rel,
                "ai_reason": ai_reason,
            })
        _add_countries(engine, verified + unverified)
        return verified, unverified
    except Exception as e:
        logger.warning("Nepodarilo sa načítať článkov: %s", e)
        return [], []


def serpapi_errors(bundle_path=None) -> list[str]:
    """Chyby SerpAPI z najnovšieho bundla (responses_raw.<dopyt>.error — Q1–Q3, Q2_AR, Q4_<krajina>, Q5_<krajina>).

    search_flow_news pri chybe SerpAPI nezlyhá (dopyt len vráti 0 výsledkov) — bez tejto kontroly
    sa výpadok neprejaví (10/2026: Google prestal podporovať site: v tbm=nws, Q1/Q2 mesiac prázdne).
    """
    import json
    path = bundle_path or (paths.latest_dir / "news_bundle.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8")).get("responses_raw") or {}
    except Exception as e:
        return [f"bundle sa nedá načítať ({path}): {e}"]
    return [f"{q.upper()}: {raw[q]['error']}" for q in sorted(raw) if (raw[q] or {}).get("error")]


EXPECTED_LANGUAGES = ("fr", "ar")   # hľadajú sa každý deň, v 7-dňovom okne sú vždy aspoň nejaké články
LANGUAGES_SHOWN = 5                 # zvyšok sú krátke titulky so zle určeným jazykom (id, fi, tl…)
LANGUAGE_GAP_RUNS = 2               # upozorniť, až keď jazyk chýba v toľkých behoch po sebe


def search_languages(bundle: dict) -> dict[str, int]:
    """Počet nájdených článkov (bez opakovaní) podľa jazyka titulku, najčastejší prvý."""
    from collections import Counter
    # weby MZV a veľvyslanectiev (mfa_<krajina>) nie sú z Google — výpadok jazyka by zakryli
    by_link = {i.get("link"): i.get("language") for q, r in (bundle.get("responses_clean") or {}).items()
               if not q.startswith("mfa_") for i in (r or {}).get("news_results") or []}
    return dict(Counter(by_link.values()).most_common())


def language_report(runs_dir=None) -> tuple[str | None, list[str]]:
    """(„arabčina 38, francúzština 41“ z posledného behu, jazyky chýbajúce v posledných behoch).

    11–12/2026 vyhľadávanie mesiac nevracalo arabské články a z mailu to nebolo vidieť. Nikdy nezhodí notifikáciu.
    """
    import json
    from text_filters import language_name
    try:
        files = sorted((runs_dir or paths.runs_dir).glob("run_*/news_bundle.json"))[-LANGUAGE_GAP_RUNS:]
        counts = [search_languages(json.loads(f.read_text(encoding="utf-8"))) for f in files]
    except Exception as e:
        logger.warning("Jazyky vyhľadávania sa nepodarilo spočítať: %s", e)
        return None, []
    if not counts:
        return None, []
    top, rest = list(counts[-1].items())[:LANGUAGES_SHOWN], list(counts[-1].values())[LANGUAGES_SHOWN:]
    line = ", ".join([f"{language_name(lang)} {n}" for lang, n in top] + ([f"ostatné {sum(rest)}"] if rest else [])) or "nič sa nenašlo"
    missing = [language_name(lang) for lang in EXPECTED_LANGUAGES if not any(c.get(lang) for c in counts)]
    return line, missing if len(counts) == LANGUAGE_GAP_RUNS else []


def official_sites_report(bundle_path=None) -> tuple[str | None, list[str]]:
    """(„skontrolované 6 zo 7, správy o Slovensku: 1“, nedostupné weby) z run.mfa_sites najnovšieho bundla."""
    import json
    try:
        path = bundle_path or (paths.latest_dir / "news_bundle.json")
        report = (json.loads(path.read_text(encoding="utf-8")).get("run") or {}).get("mfa_sites") or []
        if not report:
            return None, []
        errors = [f"{r['name']}" + (f" ({r['domain']})" if r.get("domain") else "") + f": {r['error']}"
                  for r in report if r.get("error")]
        line = (f"skontrolované {len(report) - len(errors)} z {len(report)}, "
                f"správy o Slovensku: {sum(r.get('found') or 0 for r in report)}")
        return line, errors
    except Exception as e:
        logger.warning("Stav webov MZV sa nepodarilo zistiť: %s", e)
        return None, []


FLOOD_MIN_RESULTS = 10      # pri menej výsledkoch je prevaha jedného webu bežná


def flooding_sites(bundle_path=None) -> list[str]:
    """Weby, ktoré tvoria viac ako polovicu výsledkov Q2 / Q2_AR v najnovšom bundli — vytláčajú ostatné.

    12/2026: katalóg firiem tidjara.dz zaplnil celý Q2 a z mailu to nebolo vidieť. Počíta sa zo surových výsledkov;
    preferované médiá a výnimky z blokovania sa nehlásia (veľa správ odtiaľ je v poriadku). Nikdy nezhodí notifikáciu.
    """
    import json
    from collections import Counter
    out = []
    try:
        raw = json.loads((bundle_path or (paths.latest_dir / "news_bundle.json")).read_text(encoding="utf-8"))
        wanted = set(s.preferred_domains) | set(s.blocklist_exceptions)
        for q in ("q2", "q2_ar"):
            items = ((raw.get("responses_raw") or {}).get(q) or {}).get("news_results") or []
            sites = Counter(urlparse(i.get("link") or "").netloc.lower().removeprefix("www.") for i in items)
            if len(items) < FLOOD_MIN_RESULTS:
                continue
            site, n = sites.most_common(1)[0]
            if n * 2 > len(items) and site not in wanted:
                out.append(f"{q.upper()}: {n} z {len(items)} výsledkov je z {site}")
    except Exception as e:
        logger.warning("Prevahu jedného webu sa nepodarilo zistiť: %s", e)
    return out


def service_problems() -> list[str]:
    """Nefunkčné externé služby pre e-mail (obnoví aj stav na dashboarde). Nikdy nezhodí notifikáciu."""
    try:
        from service_status import get_status, problems
        return problems(get_status(refresh=True)["services"])
    except Exception as e:
        logger.warning("Stav externých služieb sa nepodarilo zistiť: %s", type(e).__name__)
        return []


def data_alerts() -> list[tuple[str, list]]:
    """Podozrivé dátumy a neposúdené články (data_checks.py) do upozornení v e-maile. Nikdy nezhodí notifikáciu."""
    try:
        import data_checks
        return data_checks.alerts()
    except Exception as e:
        logger.warning("Kontrola údajov zlyhala: %s", e)
        return []


def _tech_summary(inserted, updated, articles, reseen, breakdown, languages, official_sites) -> list[tuple[str, str]]:
    """Riadky „Technický súhrn“ na konci úplného e-mailu: prečo v ňom nie sú všetky nájdené články."""
    new_bd, reseen_bd = breakdown or ({}, {})
    out = [("Nové v databáze", f"{inserted}, v prehľade {len(articles or [])}")]
    hidden = format_breakdown(new_bd, skip=("shown", "no_text_sk"))
    if hidden:
        out.append(("Vyradené filtrami", hidden))
    out.append(("Opätovne nájdené", f"{updated}, v prehľade {len(reseen or [])}"))
    hidden = format_breakdown(reseen_bd)
    if hidden:
        out.append(("Z nich vyradené", hidden))
    if languages:
        out.append(("Jazyky vyhľadávania", languages))
    if official_sites[0]:
        out.append(("Weby ministerstiev", official_sites[0]))
        out.extend(("Nedostupný web", e) for e in official_sites[1])
    return out + [("Dokončené", datetime.now().strftime("%d.%m.%Y %H:%M"))]


def send_notification(
    inserted: int,
    updated: int,
    failed_step: str | None,
    articles: list[dict] | None = None,
    reseen: list[dict] | None = None,
    unverified: list[dict] | None = None,
    search_errors: list[str] | None = None,
    breakdown: tuple[dict[str, int], dict[str, int]] | None = None,
    service_errors: list[str] | None = None,
    languages: tuple[str | None, list[str]] = (None, []),
    flooding: list[str] | None = None,
    official_sites: tuple[str | None, list[str]] = (None, []),
    data_problems: list[tuple[str, list]] | None = None,
) -> None:
    if not s.smtp_host or not s.notify_to:
        logger.info("SMTP nie je nakonfigurované — notifikácia preskočená.")
        return

    alerts = []
    if search_errors:
        alerts.append(("Vyhľadávanie SerpAPI vrátilo chybu, výsledky môžu chýbať:", search_errors))
    if languages[1]:
        alerts.append((f"Vyhľadávanie v posledných {LANGUAGE_GAP_RUNS} behoch nenašlo žiadny článok v jazyku: "
                       f"{', '.join(languages[1])}", []))
    if flooding:
        alerts.append(("Jeden web zaplavil výsledky vyhľadávania a môže vytláčať ostatné (zvážte vylúčenie z dopytu):", flooding))
    if service_errors:
        alerts.append(("Externé služby – problém:", service_errors))
    alerts.extend(data_problems or [])

    msg = EmailMessage()
    msg["From"] = s.smtp_user
    msg["To"] = s.notify_to
    if failed_step:
        msg["Subject"] = f"⚠ DZ News – denný beh zlyhal ({failed_step})"
        details = "".join(f"\n\n{sentence}\n" + "\n".join(f"   {x}" for x in rows) for sentence, rows in alerts)
        msg.set_content(f"Denný beh zlyhal v kroku {failed_step}, prehľad článkov sa nezostavil.\n"
                        f"Podrobnosti sú v logoch (/app/logs/).{details}")
    else:
        d = digest.Digest(new=articles or [], reseen=reseen or [], unverified=unverified or [], alerts=alerts,
                          tech=_tech_summary(inserted, updated, articles, reseen, breakdown, languages[0], official_sites))
        warning = ("chyba SerpAPI" if search_errors else "výpadok služby" if service_errors
                   else f"chýba {', '.join(languages[1])}" if languages[1] else "")
        msg["Subject"] = digest.subject(d, warning)
        try:
            text, html = digest.render_text(d), digest.render_html(d)
        except Exception:
            # chyba vo vzhľade nesmie zhodiť denný beh ani zatajiť články
            logger.exception("Prehľad sa nepodarilo zostaviť, posielam jednoduchý zoznam")
            text, html = "\n".join(f"{a.get('title')}\n{a.get('url')}\n" for a in d.new + d.unverified + d.reseen), None
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")

    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port) as srv:
            srv.ehlo()
            srv.starttls()
            srv.ehlo()
            credentials = base64.b64encode(
                f"\x00{s.smtp_user}\x00{s.smtp_pass}".encode("utf-8")
            ).decode("ascii")
            srv.docmd("AUTH PLAIN", credentials)
            srv.send_message(msg)
        logger.info("Notifikácia odoslaná na %s", s.notify_to)
    except Exception as e:
        logger.error("Odoslanie emailu zlyhalo: %s", e)


def send_subscribers(articles: list[dict], reseen: list[dict], unverified: list[dict]) -> None:
    """Každému odberateľovi samostatný e-mail (adresy ostatných nevidí). Nikdy nezhodí pipeline."""
    try:
        with get_db_engine().connect() as conn:
            if not subscriptions.subscriptions_ready(conn):
                return
            to = subscriptions.recipients(conn, s.notify_to)
        if not to or not (articles or reseen or unverified):
            logger.info("Denný prehľad odberateľom: nič na odoslanie (odberateľov: %s).", len(to))
            return
        d = digest.Digest(new=articles, reseen=reseen, unverified=unverified, subscriber=True)
        mail = digest.subject(d), digest.render_text(d), digest.render_html(d)
        sent = sum(mailer.send(address, *mail) for address in to)
        (logger.info if sent == len(to) else logger.error)("Denný prehľad odberateľom: odoslané %s z %s.", sent, len(to))
    except Exception as e:
        logger.error("Denný prehľad odberateľom zlyhal: %s", type(e).__name__)


_INGEST_RE = __import__("re").compile(r"inserted=(\d+).*?updated=(\d+).*?run_id=(\d+)")


def _parse_ingest_output(output: str) -> tuple[int, int, list[int]]:
    """Parsuje stdout ingesta. Vracia (inserted, updated, run_ids)."""
    inserted, updated, run_ids = 0, 0, []
    for m in _INGEST_RE.finditer(output):
        inserted += int(m.group(1))
        updated += int(m.group(2))
        run_ids.append(int(m.group(3)))
    return inserted, updated, run_ids


def backfill_missing_language(limit: int = 500) -> int:
    """Doplní pole language pre články kde je NULL. Vracia počet aktualizovaných."""
    try:
        from config.config import get_db_engine
        from sqlalchemy import text
        engine = get_db_engine()
        with engine.begin() as conn:
            rows = conn.execute(text("""
                SELECT id, title, snippet
                FROM articles
                WHERE language IS NULL
                  AND deleted_at IS NULL
                ORDER BY id DESC
                LIMIT :limit
            """), {"limit": limit}).fetchall()

        if not rows:
            return 0

        updated = 0
        with engine.begin() as conn:
            for r in rows:
                lang = _detect_lang(r[1] or r[2])
                if lang and lang != "?":
                    conn.execute(text("UPDATE articles SET language = :lang WHERE id = :id"),
                                 {"lang": lang, "id": r[0]})
                    updated += 1

        logger.info("backfill_missing_language: aktualizovaných %s/%s článkov", updated, len(rows))
        return updated
    except Exception as e:
        logger.warning("backfill_missing_language zlyhal: %s", e)
        return 0


def backfill_text_language(limit: int = 1000) -> int:
    """Doplní lang_detected z textu článkov, ktoré ho nemajú — jazyk z vyhľadávania je len odhad z titulku
    (VEĽKÉ PÍSMENÁ → 'de'). Vracia počet aktualizovaných."""
    try:
        from config.config import get_db_engine
        from sqlalchemy import text
        from text_filters import text_language
        engine = get_db_engine()
        with engine.begin() as conn:
            rows = conn.execute(text("""
                SELECT id, LEFT(content_text, 3000), COALESCE(final_url, url) FROM articles
                WHERE lang_detected IS NULL AND content_text IS NOT NULL AND deleted_at IS NULL
                ORDER BY id DESC LIMIT :limit
            """), {"limit": limit}).fetchall()
            updated = 0
            for article_id, body, url in rows:
                lang = text_language(body, url)
                if lang:
                    conn.execute(text("UPDATE articles SET lang_detected = :lang WHERE id = :id"),
                                 {"lang": lang, "id": article_id})
                    updated += 1
        if rows:
            logger.info("backfill_text_language: aktualizovaných %s/%s článkov", updated, len(rows))
        return updated
    except Exception as e:
        logger.warning("backfill_text_language zlyhal: %s", e)
        return 0


def run_pipeline() -> None:
    logger.info("=== Pipeline start ===")
    run_start = datetime.now()
    failed_step = None
    ingest_output = ""

    for script in PIPELINE:
        logger.info("Spúšťam: %s", script)
        result = subprocess.run(
            [sys.executable, script],
            capture_output=(script == "ingest_to_dz_news_reworked.py"),
            text=True,
            env={**os.environ, task_status.TRIGGER_ENV: task_status.DAILY_RUN},
        )
        if script == "ingest_to_dz_news_reworked.py":
            ingest_output = result.stdout or ""
            sys.stdout.write(ingest_output)
            sys.stderr.write(result.stderr or "")
        if result.returncode != 0:
            logger.error("ZLYHALO: %s (exit %s)", script, result.returncode)
            failed_step = script
            break

    if not failed_step:
        backfill_missing_language()
        backfill_text_language()
        inserted, updated, run_ids = _parse_ingest_output(ingest_output)
        articles, unverified = fetch_todays_articles(run_ids, run_start) if (run_ids and inserted > 0) else ([], [])
        reseen = fetch_reseen_articles(run_ids, run_start) if run_ids else []
        search_errors = serpapi_errors()
        for e in search_errors:
            logger.error("SerpAPI: %s", e)
        breakdown = fetch_breakdown(run_ids, run_start) if run_ids else ({}, {})
        send_notification(inserted, updated, failed_step, articles, reseen, unverified, search_errors, breakdown,
                          service_problems(), language_report(), flooding_sites(), official_sites_report(),
                          data_alerts())
        send_subscribers(articles, reseen, unverified)
        logger.info("=== Pipeline hotová — nových: %s, aktualizovaných: %s ===", inserted, updated)
    else:
        send_notification(0, 0, failed_step, [], [], service_errors=service_problems())


def main() -> None:
    from version import version_string
    logger.info("Scheduler spustený (%s). Pipeline beží denne o %02d:%02d.", version_string(), RUN_HOUR, RUN_MINUTE)
    last_run: date | None = None

    while True:
        now = datetime.now()
        if now.hour == RUN_HOUR and now.minute >= RUN_MINUTE and now.date() != last_run:
            last_run = now.date()
            run_pipeline()
        time.sleep(60)


if __name__ == "__main__":
    main()