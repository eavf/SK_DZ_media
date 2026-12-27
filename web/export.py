"""Export zoznamu do CSV a Wordu."""
from __future__ import annotations

import csv
import io

from docx import Document
from flask import request, send_file
from sqlalchemy import text

import countries
from web import core
from web.auth import power_required
from web.core import app, logger
from web.filters import (
    ai_relevance_ready, build_filters, parse_del_mode, parse_run_filter, selected_ai_filter, selected_country,
    selected_extract_state, selected_lang, selected_pub_range,
)
from web.slovak_terms import extract_context_sentences

EXPORT_TEXT_MAX_CHARS = 30000  # Excel: max 32 767 znakov v bunke


def _export_prefix(country: str) -> str:
    return "dz_news" if country in ("dz", "all") else f"dz_news_{country}"


@app.get("/export/csv")
@power_required
def export_csv():
    days = int(request.args.get("days", 7))
    extraction = request.args.get("extraction", "ok")
    only_slovak = request.args.get("sk", "0") == "1"
    relevance = request.args.get("rel", "all")
    del_mode = request.args.get("del", "0")
    include_deleted, only_ai_sport = parse_del_mode(del_mode)
    include_avoided = request.args.get("av", "0") == "1"
    errors_only = request.args.get("errors_only", "0") == "1"
    run, rstate = parse_run_filter(request.args.get("run"), request.args.get("rstate"))
    pub_from, pub_to = selected_pub_range()
    lang = selected_lang()
    # text=1: aj stav zmazania a extrahovaný text (napr. pre eval_ai_relevance.py), skrátený pre Excel
    with_text = request.args.get("text", "0") == "1"
    text_col = f"LEFT(a.content_text, {EXPORT_TEXT_MAX_CHARS})" if with_text else "NULL"
    with core.get_db_engine().begin() as conn:
        # zoznam z runu je naprieč krajinami, rovnako ako v browse()
        country = selected_country() if not run and countries.countries_ready(conn) else "all"
        ai_filter = selected_ai_filter(ai_relevance_ready(conn))
    where_sql, params = build_filters(days, extraction, only_slovak, relevance, include_deleted, include_avoided, only_ai_sport,
                                      run=run, run_state=rstate, extract_state=selected_extract_state(),
                                      ai_relevance=ai_filter, country=country, pub_from=pub_from, pub_to=pub_to,
                                      lang=lang)

    errors_clause = " AND (a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '')" if errors_only else ""

    sql = f"""
        SELECT
            a.id,
            s.domain AS domain,
            COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i:%s'), a.published_at_text) AS published,
            COALESCE(a.final_url, a.url) AS url,
            a.title,
            a.snippet,
            a.fetch_error,
            a.relevance,
            a.relevance_note,
            a.deleted_at,
            {text_col} AS content_text
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE {where_sql}{errors_clause}
        ORDER BY a.last_seen_at DESC
    """

    engine = core.get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()

    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    header = ["id", "domain", "published", "url", "title", "snippet", "fetch_error", "relevance", "note"]
    writer.writerow(header + (["deleted", "text"] if with_text else []))

    if not rows:
        writer.writerow(["", "", "", "", "Žiadne nové správy", "", "", "", ""])
    else:
        for r in rows:
            writer.writerow([
                r.id, r.domain, r.published or "", r.url,
                r.title or "", r.snippet or "",
                r.fetch_error or "",
                "" if r.relevance is None else int(r.relevance),
                r.relevance_note or ""
            ] + ([1 if r.deleted_at else 0, r.content_text or ""] if with_text else []))

    logger.info("CSV export: %d rows, %dd filter", len(rows), days)
    mem = io.BytesIO(out.getvalue().encode("utf-8-sig"))  # BOM helps Excel
    filename = f"{_export_prefix(country)}_{days}d.csv"
    return send_file(mem, as_attachment=True, download_name=filename, mimetype="text/csv")


@app.get("/export/word")
@power_required
def export_word():
    days = int(request.args.get("days", 7))
    extraction = request.args.get("extraction", "ok")
    only_slovak = request.args.get("sk", "0") == "1"
    relevance = request.args.get("rel", "all")
    del_mode = request.args.get("del", "0")
    include_deleted, only_ai_sport = parse_del_mode(del_mode)
    include_avoided = request.args.get("av", "0") == "1"
    errors_only = request.args.get("errors_only", "0") == "1"
    run, rstate = parse_run_filter(request.args.get("run"), request.args.get("rstate"))
    pub_from, pub_to = selected_pub_range()
    lang = selected_lang()

    with core.get_db_engine().begin() as conn:
        # zoznam z runu je naprieč krajinami, rovnako ako v browse()
        country = selected_country() if not run and countries.countries_ready(conn) else "all"
        ai_filter = selected_ai_filter(ai_relevance_ready(conn))
    where_sql, params = build_filters(days, extraction, only_slovak, relevance, include_deleted, include_avoided, only_ai_sport,
                                      run=run, run_state=rstate, extract_state=selected_extract_state(),
                                      ai_relevance=ai_filter, country=country, pub_from=pub_from, pub_to=pub_to,
                                      lang=lang)

    errors_clause = " AND (a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '')" if errors_only else ""

    sql = f"""
        SELECT
            a.id,
            s.domain AS domain,
            COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i:%s'), a.published_at_text) AS published,
            COALESCE(a.final_url, a.url) AS url,
            a.title,
            a.snippet,
            a.fetch_error,
            a.content_text,
            a.relevance,
            a.relevance_note
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE {where_sql}{errors_clause}
        ORDER BY a.last_seen_at DESC
        LIMIT 200
    """

    engine = core.get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()

    doc = Document()
    label = countries.names().get(country, {"all": "všetky krajiny", "none": "nezaradené"}.get(country, ""))
    doc.add_heading(f"DZ News – monitoring – {label} (posledných {days} dní)", level=1)

    if not rows:
        doc.add_paragraph("Žiadne nové správy.")
    else:
        for r in rows:
            title = r.title or "— bez titulku —"
            doc.add_heading(title, level=2)
            meta = f"Zdroj: {r.domain} | Dátum: {r.published or ''}"
            if r.relevance is not None:
                meta += f" | Relevancia: {int(r.relevance)}"
            doc.add_paragraph(meta)
            doc.add_paragraph(r.url)

            if r.relevance_note:
                doc.add_paragraph(f"Poznámka: {r.relevance_note}")

            if r.snippet:
                doc.add_paragraph(r.snippet)

            # Slovak context sentences (strict, no inference)
            ctx = extract_context_sentences(r.content_text or "", max_sentences=3)
            if ctx:
                doc.add_paragraph("Výskyt SR v texte (explicitne):")
                for s in ctx:
                    doc.add_paragraph(f"- {s}")

    logger.info("Word export: %d rows, %dd filter", len(rows), days)
    mem = io.BytesIO()
    doc.save(mem)
    mem.seek(0)

    filename = f"{_export_prefix(country)}_{days}d.docx"
    return send_file(mem, as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
