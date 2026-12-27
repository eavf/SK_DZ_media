"""Zoznam článkov, hodnotenie, mazanie a hromadné akcie."""
from __future__ import annotations

from flask import abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import bindparam, text

import countries
from text_filters import FILTER_LANGUAGES, language_name
from web import core
from web.auth import power_required
from web.core import app, logger, settings
from web.filters import (
    AI_RELEVANCE_COLS, AI_RELEVANCE_NULL_COLS, ai_relevance_ready, browse_q_from_request, build_filters,
    EXTRACT_STATE_LABELS, get_selected_article_ids, parse_del_mode, parse_run_filter, RUN_STATE_LABELS,
    selected_ai_filter, selected_country, selected_extract_state, selected_lang, selected_pub_range,
)
from web.slovak_terms import extract_context_sentences, highlight_terms_html


@app.get("/browse")
def browse():
    days = int(request.args.get("days", 0))
    extraction = request.args.get("extraction", "all")  # ok | unextracted | all
    only_slovak = request.args.get("sk", "0") == "1"
    relevance = request.args.get("rel", "1_or_null")  # all | 1 | 0 | null | 1_or_null
    del_mode = request.args.get("del", "0")
    include_deleted, only_ai_sport = parse_del_mode(del_mode)
    include_avoided = request.args.get("av", "0") == "1"
    run, rstate = parse_run_filter(request.args.get("run"), request.args.get("rstate"))
    state = selected_extract_state()
    engine = core.get_db_engine()
    with engine.begin() as conn:
        ai_ready = ai_relevance_ready(conn)
        with_countries = countries.countries_ready(conn)
    # zoznam z runu (preklik z Process) je naprieč krajinami, inak by nesedeli počty
    country = "all" if run or not with_countries else selected_country()
    g.country_active = country
    ai_filter = selected_ai_filter(ai_ready)
    pub_from, pub_to = selected_pub_range()
    lang = selected_lang()

    where_sql, params = build_filters(days, extraction, only_slovak, relevance, include_deleted, include_avoided, only_ai_sport,
                                      run=run, run_state=rstate, extract_state=state, ai_relevance=ai_filter, country=country,
                                      pub_from=pub_from, pub_to=pub_to,
                                      lang=lang)

    limit = 300 if days > 0 or extraction == "all" or lang else 100
    sql = f"""
        SELECT
            a.id,
            COALESCE(a.title_fr, a.title) AS title,
            s.domain,
            COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i:%s'), a.published_at_text) AS published,
            (a.published_at_real IS NULL) AS published_estimated,
            COALESCE(a.final_url, a.url) AS url,
            COALESCE(a.extraction_ok, 0) = 1 AS extraction_ok,
            a.fetch_error,
            LEFT(a.content_text, 4000) AS preview,
            LEFT(a.content_text_fr, 4000) AS preview_fr,
            a.snippet,
            a.snippet_fr,
            a.relevance,
            a.relevance_note,
            a.deleted_at,
            a.ai_label,
            {AI_RELEVANCE_COLS if ai_ready else AI_RELEVANCE_NULL_COLS},
            s.id AS source_id,
            s.is_avoided,
            s.notes AS source_notes
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE {where_sql}
        ORDER BY a.published_at_real IS NULL, a.published_at_real DESC, a.first_seen_at DESC
        LIMIT {limit}
    """

    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()
        row_countries = countries.countries_for(conn, [r.id for r in rows]) if with_countries else {}

    enriched = []
    for r in rows:
        preview = r.preview_fr or r.preview or ""
        ctx = extract_context_sentences(preview, max_sentences=3)
        ctx_hl = [highlight_terms_html(c) for c in ctx]
        snippet_display = (r.snippet_fr or r.snippet or "") if not ctx_hl and not preview else ""
        enriched.append((r, ctx_hl, snippet_display))

    # Kompozícia výsledkov
    stats = {
        "extracted": sum(1 for r, *_ in enriched if r.extraction_ok),
        "unextracted": sum(1 for r, *_ in enriched if not r.extraction_ok),
        "rel_1": sum(1 for r, *_ in enriched if r.relevance == 1),
        "rel_0": sum(1 for r, *_ in enriched if r.relevance == 0),
        "rel_null": sum(1 for r, *_ in enriched if r.relevance is None),
        "deleted": sum(1 for r, *_ in enriched if r.deleted_at),
    }

    return render_template(
        "browse.html",
        rows=enriched,
        days=days,
        extraction=extraction,
        only_slovak=only_slovak,
        relevance=relevance,
        include_deleted=include_deleted,
        del_mode=del_mode,
        include_avoided=include_avoided,
        total=len(rows),
        limit=limit,
        stats=stats,
        port=settings.flask_port,
        run=run,
        rstate=rstate,
        rstate_label=RUN_STATE_LABELS.get(rstate),
        state=state,
        state_label=EXTRACT_STATE_LABELS.get(state),
        ai_ready=ai_ready,
        ai_filter=ai_filter,
        pub_from=pub_from,
        pub_to=pub_to,
        lang=lang,
        lang_label="iné" if lang == "other" else language_name(lang),
        lang_options=[(c, language_name(c)) for c in FILTER_LANGUAGES] + [("other", "iné")],
        country=country,
        with_countries=with_countries,
        row_countries=row_countries,
        basis_labels=countries.BASIS_LABELS,
    )


@app.post("/bulk/delete")
@power_required
def bulk_delete():
    mode = request.form.get("mode", "soft")  # soft|hard
    ids_int = get_selected_article_ids()

    if not ids_int:
        logger.warning("bulk_delete called with no articles selected")
        return redirect(url_for("browse", **browse_q_from_request()))

    engine = core.get_db_engine()
    with engine.begin() as conn:
        if mode == "hard":
            conn.execute(text("""
                DELETE FROM run_articles
                WHERE article_id IN :ids
            """), {"ids": tuple(ids_int)})
            conn.execute(text("""
                DELETE FROM articles
                WHERE id IN :ids
            """), {"ids": tuple(ids_int)})
        else:
            conn.execute(text("""
                UPDATE articles
                SET deleted_at = NOW()
                WHERE id IN :ids
            """), {"ids": tuple(ids_int)})

    logger.info("bulk_delete (%s): %d articles %s", mode, len(ids_int), ids_int)
    return redirect(url_for("browse", **browse_q_from_request()))


_BULK_LABELS = {"1": "Označené ako relevantné", "0": "Označené ako irelevantné", "null": "Hodnotenie zrušené"}


@app.post("/bulk/label")
@power_required
def bulk_label():
    """Hodnotenie označených článkov naraz. Ručná poznámka ostáva, automatická („auto: …“) by po ručnom hodnotení
    neplatila; pri zmazaných článkoch ostáva aj tá, hovorí prečo boli vyradené."""
    rel = request.form.get("relevance")
    if rel not in _BULK_LABELS:
        abort(400)
    ids = get_selected_article_ids()
    if not ids:
        flash("Nie je označený žiadny článok.", "warn")
        return redirect(url_for("browse", **browse_q_from_request()))
    with core.get_db_engine().begin() as conn:
        n = conn.execute(text("""
            UPDATE articles
            SET relevance = :rel,
                relevance_note = CASE WHEN deleted_at IS NULL AND relevance_note LIKE 'auto:%' THEN NULL
                                      ELSE relevance_note END
            WHERE id IN :ids
        """).bindparams(bindparam("ids", expanding=True)),
            {"rel": None if rel == "null" else int(rel), "ids": ids}).rowcount
    logger.info("bulk_label: relevance=%s, %d articles %s", rel, n, ids)
    flash(f"{_BULK_LABELS[rel]}: {n}", "ok")
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/undelete/<int:article_id>")
@power_required
def undelete(article_id: int):
    """Undo soft delete: vráti článok späť (deleted_at=NULL)."""
    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles
            SET deleted_at = NULL
            WHERE id = :id
        """), {"id": article_id})

    logger.info("Article restored from soft delete: id=%s", article_id)
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/bulk/exclude_domains")
@power_required
def bulk_exclude_domains():
    note = (request.form.get("note") or "").strip()[:255]
    ids_int = get_selected_article_ids()

    if not ids_int:
        return redirect(url_for("browse", **browse_q_from_request()))

    engine = core.get_db_engine()
    with engine.begin() as conn:
        # 1) zisti source_id pre vybrané články (EXPANDING!)
        q = text("""
            SELECT DISTINCT source_id
            FROM articles
            WHERE id IN :ids
        """).bindparams(bindparam("ids", expanding=True))

        source_rows = conn.execute(q, {"ids": ids_int}).fetchall()
        source_ids = [row[0] for row in source_rows if row[0] is not None]

        if not source_ids:
            logger.warning("bulk_exclude_domains: no source_ids found for articles %s", ids_int)
            return redirect(url_for("browse", **request.args))

        # 2) umlčať domény (EXPANDING!)
        u = text("""
            UPDATE sources
            SET is_avoided = 1
            WHERE id IN :sids
        """).bindparams(bindparam("sids", expanding=True))

        conn.execute(u, {"sids": source_ids})

        # 3) voliteľne uložiť dôvod do notes
        if note:
            # nastav iba tam, kde je notes prázdne; nech neprepisujeme ručne napísané dôvody
            u2 = text("""
                UPDATE sources
                SET notes = :note
                WHERE id IN :sids
                  AND (notes IS NULL OR TRIM(notes) = '')
            """).bindparams(bindparam("sids", expanding=True))

            conn.execute(u2, {"note": note, "sids": source_ids})

    logger.info("bulk_exclude_domains: %d sources muted from %d articles", len(source_ids), len(ids_int))
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/label/<int:article_id>")
@power_required
def label(article_id: int):
    rel = request.form.get("relevance")  # "1" or "0" or "null"
    note = (request.form.get("note") or "").strip()[:255]

    if rel not in ("1", "0", "null"):
        abort(400)

    engine = core.get_db_engine()
    with engine.begin() as conn:
        if rel == "null":
            conn.execute(text("""
                UPDATE articles
                SET relevance=NULL, relevance_note=:note
                WHERE id=:id
            """), {"id": article_id, "note": note})
        else:
            conn.execute(text("""
                UPDATE articles
                SET relevance=:rel, relevance_note=:note
                WHERE id=:id
            """), {"id": article_id, "rel": int(rel), "note": note})

    logger.info("Article labeled: id=%s, relevance=%s, note=%r", article_id, rel, note)
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/delete/<int:article_id>")
@power_required
def delete(article_id: int):
    mode = request.form.get("mode", "soft")  # soft | hard

    engine = core.get_db_engine()
    with engine.begin() as conn:
        if mode == "hard":
            # hard delete must remove links first
            conn.execute(text("DELETE FROM run_articles WHERE article_id=:id"), {"id": article_id})
            conn.execute(text("DELETE FROM articles WHERE id=:id"), {"id": article_id})
        else:
            conn.execute(text("UPDATE articles SET deleted_at=NOW() WHERE id=:id"), {"id": article_id})

    logger.info("Article deleted (%s): id=%s", mode, article_id)
    if mode == "soft":
        return redirect(url_for("article_detail", article_id=article_id))
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/bulk/restore")
@power_required
def bulk_restore():
    ids_int = get_selected_article_ids()
    if not ids_int:
        logger.warning("bulk_restore called with no articles selected")
        return redirect(url_for("browse", **browse_q_from_request()))

    engine = core.get_db_engine()
    with engine.begin() as conn:
        q = text("UPDATE articles SET deleted_at = NULL WHERE id IN :ids")
        conn.execute(q, {"ids": tuple(ids_int)})

    logger.info("bulk_restore: %d articles restored", len(ids_int))
    return redirect(url_for("browse", **browse_q_from_request()))
