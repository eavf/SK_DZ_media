"""
refetch_article.py — Manuálny re-fetch a extrakcia jedného článku podľa DB ID.

Použitie:
    python refetch_article.py --article-id 123

Exituje s kódom 0 (OK) alebo 1 (chyba).
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone

from sqlalchemy import text

# extract_articles_reworked konfiguruje root logging pri importe
from extract_articles_reworked import CandidateArticle, choose_published, extract_candidate, search_date_from_text
from config.config import get_db_engine, init_context
from text_filters import TAMAZIGHT, needs_translation, translation_source
from translate import translate_fields
from classify_ai import classify_and_mark
from ai_relevance import assess_and_save
from countries import assign_many
from source_relink import mark_content_duplicate, mark_url_duplicate, relink_source

s, paths = init_context()
logger = logging.getLogger("refetch_article")


def _to_mysql_dt(iso: str | None) -> str | None:
    """Konvertuje ISO 8601 string na MySQL DATETIME formát 'YYYY-MM-DD HH:MM:SS'."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def fetch_article_url(article_id: int) -> dict | None:
    engine = get_db_engine()
    with engine.begin() as conn:
        row = conn.execute(text("""
            SELECT COALESCE(final_url, url) AS fetch_url, title, snippet,
                   title_fr, snippet_fr, language, relevance
            FROM articles
            WHERE id = :id
        """), {"id": article_id}).mappings().fetchone()
    return dict(row) if row else None


def save_extraction(article_id: int, result, *, delete_duplicates: bool = True):
    """Uloží výsledok extrakcie; článok z google.com/goto preradí na skutočnú doménu.

    Vracia DuplicateResult ak je článok duplikát iného podľa URL, inak None.
    """
    engine = get_db_engine()
    with engine.begin() as conn:
        # dátum z vyhľadávania je v published_at_text (published_at_real mohol prepísať starší fetch)
        search_text = conn.execute(text("SELECT published_at_text FROM articles WHERE id = :id"),
                                   {"id": article_id}).scalar()
        published_at_real, published_conf = choose_published(
            _to_mysql_dt(result.published_at_real), search_date_from_text(search_text))
        auto_irrelevant = result.extraction_ok and (result.is_commercial or result.no_slovak_context)
        conn.execute(text("""
            UPDATE articles
            SET final_url            = :final_url,
                final_url_canonical  = :final_url_canonical,
                final_url_hash       = :final_url_hash,
                fetched_at           = NOW(),
                http_status          = :http_status,
                fetch_error          = :fetch_error,
                content_text         = :content_text,
                content_hash         = :content_hash,
                published_conf       = CASE WHEN :published_at_real IS NULL THEN published_conf ELSE :published_conf END,
                published_at_real    = COALESCE(:published_at_real, published_at_real),
                lang_detected        = :lang_detected,
                extraction_ok        = :extraction_ok,
                relevance_note       = CASE WHEN relevance IS NULL AND :auto_irrelevant THEN :note ELSE relevance_note END,
                relevance            = CASE WHEN relevance IS NULL AND :auto_irrelevant THEN 0 ELSE relevance END
            WHERE id = :id
        """), {
            "final_url":           result.final_url,
            "final_url_canonical": result.final_url_canonical,
            "final_url_hash":      result.final_url_hash,
            "http_status":         result.http_status,
            "fetch_error":         result.fetch_error,
            "content_text":        result.content_text,
            "content_hash":        result.content_hash,
            "published_at_real":   published_at_real,
            "published_conf":      published_conf,
            "lang_detected":       result.lang_detected,
            "extraction_ok":       1 if result.extraction_ok else 0,
            "auto_irrelevant":     1 if auto_irrelevant else 0,
            "note": (f"auto: komerčné ({result.commercial_word})" if result.is_commercial
                     else "auto: bez SK kontextu"),
            "id":                  article_id,
        })
        relink_source(conn, article_id, result.final_url)
        assign_many(conn, [article_id])
        return mark_url_duplicate(conn, article_id) if delete_duplicates else None


def main() -> int:
    p = argparse.ArgumentParser(description="Re-fetch a single article by DB ID.")
    p.add_argument("--article-id", type=int, required=True, help="articles.id to refetch")
    p.add_argument("--keep-duplicates", action="store_true",
                   help="Duplikáty nemazať (ručný fetch z UI — aplikácia ich len zobrazí ako upozornenie)")
    args = p.parse_args()

    article_id = args.article_id
    logger.info("refetch_article started: id=%s", article_id)

    row = fetch_article_url(article_id)
    if not row:
        logger.error("Article not found: id=%s", article_id)
        return 1

    url = row["fetch_url"]
    if not url:
        logger.error("Article has no URL: id=%s", article_id)
        return 1

    candidate = CandidateArticle(
        url=url,
        title=row.get("title"),
        snippet=row.get("snippet"),
    )

    logger.info("Fetching: %s", url)
    result = extract_candidate(candidate)

    dup = save_extraction(article_id, result, delete_duplicates=not args.keep_duplicates)
    if dup and dup.deleted and dup.delete_id == article_id:
        logger.info("OK: id=%s, vyradený ako duplikát #%s", article_id, dup.keep_id)
        return 0

    if result.extraction_ok and not args.keep_duplicates:
        with get_db_engine().begin() as conn:
            dup = mark_content_duplicate(conn, article_id)
        if dup and dup.deleted and dup.delete_id == article_id:
            logger.info("OK: id=%s, vyradený ako duplikát #%s (text)", article_id, dup.keep_id)
            return 0

    if result.extraction_ok:
        # Tamazight najprv preložiť — AI číta preklad, originálu nerozumie
        is_tamazight = translation_source(row.get("language"), result.lang_detected) == TAMAZIGHT
        if is_tamazight and row.get("relevance") != 0:
            _translate_article(article_id, result, row)
        # AI klasifikácia (len ak článok ešte nebol klasifikovaný ani ručne označený)
        try:
            if classify_and_mark(article_id, row.get("title"), result.content_text) == "sport":
                logger.info("OK: id=%s, vyradený ako šport (AI)", article_id)
                return 0
        except Exception as e:
            logger.warning("AI klasifikácia preskočená pre id=%s: %s", article_id, e)
        # AI návrh relevancie (len návrh; ručne označené a už posúdené články sa preskočia)
        try:
            assess_and_save(article_id)
        except Exception as e:
            logger.warning("AI relevancia preskočená pre id=%s: %s", article_id, e)
        if row.get("relevance") != 0 and not is_tamazight:
            _translate_article(article_id, result, row)
        logger.info("OK: id=%s, chars=%s", article_id, result.extracted_chars)
        return 0
    else:
        logger.error("FAIL: id=%s, error=%s", article_id, result.fetch_error)
        return 1


def _translate_article(article_id: int, result, row: dict) -> None:
    """Preloží content_text (a title/snippet ak chýbajú) pre článok v arabčine alebo tamazight."""
    api_key = s.deepl_api_key  # potrebný len pre backend deepl; ostatné backendy si kľúč čítajú samy
    source = translation_source(row.get("language"), result.lang_detected)
    if not source:
        return

    texts, keys = [], []
    if result.content_text:
        texts.append(result.content_text); keys.append("content_text_fr")
    if not row.get("title_fr") and needs_translation(row.get("title"), source):
        texts.append(row["title"]); keys.append("title_fr")
    if not row.get("snippet_fr") and needs_translation(row.get("snippet"), source):
        texts.append(row["snippet"]); keys.append("snippet_fr")

    if not texts:
        return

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


if __name__ == "__main__":
    sys.exit(main())