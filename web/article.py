"""Detail článku: úprava, hodnotenie, krajiny, opätovné stiahnutie, preklad, vložený text."""
from __future__ import annotations

from datetime import datetime

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import text

import countries
from text_filters import needs_translation, TAMAZIGHT
from web import core
from web.auth import admin_required, power_required, user_required
from web.core import app, logger, settings
from web.filters import AI_RELEVANCE_COLS, AI_RELEVANCE_NULL_COLS, ai_relevance_ready
from web.jobs import PYTHON_BIN, run_script
from web.slovak_terms import extract_context_sentences, highlight_terms_html


@app.get("/article/<int:article_id>/edit")
@admin_required
def article_edit(article_id: int):
    engine = core.get_db_engine()
    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT a.id, a.title, a.title_fr,
                   a.snippet, a.snippet_fr,
                   a.published_at_text, a.published_at_real, a.published_conf,
                   a.language, a.lang_detected,
                   a.relevance, a.relevance_note,
                   a.source_label,
                   a.content_text, a.content_text_fr,
                   a.extraction_ok,
                   s.domain
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.id = :id
        """), {"id": article_id}).mappings().fetchone()
    if r is None:
        abort(404)
    return render_template("article_edit.html", r=r)


@app.post("/article/<int:article_id>/edit")
@admin_required
def article_edit_save(article_id: int):
    def _str(key):
        v = request.form.get(key, "").strip()
        return v if v else None

    def _dt(key):
        v = (request.form.get(key) or "").strip()
        if not v:
            return None
        try:
            return datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                return datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                return None

    published_conf = _str("published_conf")
    if published_conf not in (None, "search", "absolute"):
        published_conf = None

    relevance_raw = request.form.get("relevance", "null")
    relevance = None if relevance_raw == "null" else int(relevance_raw)

    extraction_ok = 1 if request.form.get("extraction_ok") == "1" else 0

    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles SET
                title             = :title,
                title_fr          = :title_fr,
                snippet           = :snippet,
                snippet_fr        = :snippet_fr,
                published_at_text = :published_at_text,
                published_at_real = :published_at_real,
                published_conf    = :published_conf,
                language          = :language,
                lang_detected     = :lang_detected,
                relevance         = :relevance,
                relevance_note    = :relevance_note,
                source_label      = :source_label,
                content_text      = :content_text,
                content_text_fr   = :content_text_fr,
                extraction_ok     = :extraction_ok
            WHERE id = :id
        """), {
            "title":             _str("title"),
            "title_fr":          _str("title_fr"),
            "snippet":           _str("snippet"),
            "snippet_fr":        _str("snippet_fr"),
            "published_at_text": _str("published_at_text"),
            "published_at_real": _dt("published_at_real"),
            "published_conf":    published_conf,
            "language":          _str("language"),
            "lang_detected":     _str("lang_detected"),
            "relevance":         relevance,
            "relevance_note":    _str("relevance_note"),
            "source_label":      _str("source_label"),
            "content_text":      _str("content_text"),
            "content_text_fr":   _str("content_text_fr"),
            "extraction_ok":     extraction_ok,
            "id":                article_id,
        })
    logger.info("Article edited: id=%s by=%s", article_id, current_user.username)
    flash("Článok uložený.", "ok")
    return redirect(url_for("article_detail", article_id=article_id))


@app.get("/article/<int:article_id>")
def article_detail(article_id: int):
    engine = core.get_db_engine()
    with engine.begin() as conn:
        ai_cols = AI_RELEVANCE_COLS if ai_relevance_ready(conn) else AI_RELEVANCE_NULL_COLS
        r = conn.execute(text(f"""
            SELECT
                a.id,
                a.source_id,
                s.domain,
                s.is_preferred,
                s.is_avoided,
                s.notes AS source_notes,

                a.url,
                a.final_url,
                a.final_url_canonical,
                a.final_url_hash,

                a.url_canonical,
                a.url_hash,

                a.title,
                a.published_at_text,
                a.published_at_real,
                a.published_conf,

                a.snippet,
                a.language,
                a.lang_detected,

                a.extraction_ok,
                a.source_label,

                a.first_seen_at,
                a.last_seen_at,
                a.fetched_at,
                a.http_status,
                a.fetch_error,

                a.content_text,
                a.content_text_fr,
                a.title_fr,
                a.snippet_fr,
                a.content_hash,

                a.ingestion_engine,
                a.ingestion_query_id,
                a.ingestion_rank,

                a.relevance,
                a.relevance_note,
                a.deleted_at,
                {ai_cols}
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.id = :id
        """), {"id": article_id}).mappings().fetchone()

    if r is None:
        abort(404)

    # Preferuj final_url (ak existuje), inak url
    online_url = r["final_url"] or r["url"]

    published_display = (
        r["published_at_real"].strftime("%Y-%m-%d %H:%M:%S")
        if r["published_at_real"]
        else r["published_at_text"] or ""
    )

    ctx_plain_fr = []
    ctx_hl_fr = []

    try:
        ctx_plain = extract_context_sentences(
            r.get("content_text") or "",
            max_sentences=6
        )
        ctx_hl = [highlight_terms_html(s) for s in ctx_plain]
    except Exception:
        ctx_plain = []
        ctx_hl = []

    if r.get("content_text_fr"):
        try:
            ctx_plain_fr = extract_context_sentences(
                r.get("content_text_fr") or "",
                max_sentences=6
            )
            ctx_hl_fr = [highlight_terms_html(s) for s in ctx_plain_fr]
        except Exception:
            ctx_plain_fr = []
            ctx_hl_fr = []

    content_text_hl = highlight_terms_html(r.get("content_text") or "")
    snippet_hl = highlight_terms_html(r.get("snippet") or "")
    content_text_fr_hl = highlight_terms_html(r.get("content_text_fr") or "")
    snippet_fr_hl = highlight_terms_html(r.get("snippet_fr") or "")

    with engine.begin() as conn:
        with_countries = countries.countries_ready(conn)
        article_countries = countries.countries_for(conn, [article_id]).get(article_id, [])

    return render_template(
        "article.html",
        r=r,
        is_tamazight=TAMAZIGHT in (r.get("language"), r.get("lang_detected")),
        with_countries=with_countries,
        article_countries=article_countries,
        country_names=countries.names(),
        basis_labels=countries.BASIS_LABELS,
        online_url=online_url,
        ctx_plain=ctx_plain,
        ctx_hl=ctx_hl,
        ctx_plain_fr=ctx_plain_fr,
        ctx_hl_fr=ctx_hl_fr,
        published_display=published_display,
        sk_context_found=len(ctx_hl) > 0,
        content_text_hl=content_text_hl,
        snippet_hl=snippet_hl,
        content_text_fr_hl=content_text_fr_hl,
        snippet_fr_hl=snippet_fr_hl,
        possible_duplicates=_possible_duplicates(article_id),
        dup_reason_labels=__import__("source_relink").DUP_REASON_LABELS,
    )


@app.post("/article/<int:article_id>/countries")
@power_required
def article_set_countries(article_id: int):
    """Ručné krajiny článku; bez výberu sa krajina znova určí automaticky."""
    with core.get_db_engine().begin() as conn:
        if not countries.countries_ready(conn):
            flash("Najprv spusti migráciu 006_countries.sql.", "warn")
            return redirect(url_for("article_detail", article_id=article_id))
        if not conn.execute(text("SELECT 1 FROM articles WHERE id = :id"), {"id": article_id}).fetchone():
            abort(404)
        manual = request.form.getlist("countries")
        found = countries.set_manual(conn, article_id, manual)
    logger.info("Article countries: id=%s, %s (%s)", article_id, found, "manual" if manual else "auto")
    flash("Krajina uložená: " + (", ".join(countries.names()[c] for c in found) or "nezaradené")
          + ("" if manual else " (určená automaticky)"), "ok")
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/label")
@power_required
def article_label(article_id: int):
    relevance_raw = request.form.get("relevance", "null")
    note = (request.form.get("note") or "").strip()[:255]

    if relevance_raw == "null":
        relevance = None
    elif relevance_raw in ("0", "1"):
        relevance = int(relevance_raw)
    else:
        abort(400)

    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles
            SET relevance = :relevance,
                relevance_note = :note
            WHERE id = :id
        """), {"relevance": relevance, "note": note if note else None, "id": article_id})

    logger.info("Article labeled: id=%s, relevance=%s, note=%r", article_id, relevance_raw, note)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/exclude_domain")
@power_required
def article_exclude_domain(article_id: int):
    note = (request.form.get("note") or "").strip()[:255]  # voliteľné: dôvod

    engine = core.get_db_engine()
    with engine.begin() as conn:
        r = conn.execute(text("""
            SELECT source_id
            FROM articles
            WHERE id = :id
        """), {"id": article_id}).scalar()

        if not r:
            abort(404)

        conn.execute(text("""
            UPDATE sources
            SET is_avoided = 1
            WHERE id = :sid
        """), {"sid": r})

        if note:
            # nastav dôvod len ak prázdny
            conn.execute(text("""
                UPDATE sources
                SET notes = :note
                WHERE id = :sid AND (notes IS NULL OR TRIM(notes) = '')
            """), {"note": note, "sid": r})

    logger.info("Source muted from article: article_id=%s, source_id=%s", article_id, r)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/unexclude_domain")
@power_required
def article_unexclude_domain(article_id: int):
    engine = core.get_db_engine()
    with engine.begin() as conn:
        sid = conn.execute(text("""
            SELECT source_id FROM articles WHERE id=:id
        """), {"id": article_id}).scalar()
        if not sid:
            abort(404)

        conn.execute(text("""
            UPDATE sources SET is_avoided = 0 WHERE id = :sid
        """), {"sid": sid})

    logger.info("Source unmuted from article: article_id=%s, source_id=%s", article_id, sid)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/fetch")
@user_required
def fetch_extract_article(article_id: int):
    # ručná akcia: duplikáty sa nemažú, len sa zobrazí upozornenie
    code, out = run_script([PYTHON_BIN, "refetch_article.py", "--article-id", str(article_id), "--keep-duplicates"])
    if code == 0:
        logger.info("Article fetch OK: id=%s", article_id)
        flash("Fetch & extract OK.", "success")
        _flash_possible_duplicates(article_id)
    else:
        logger.error("Article fetch failed: id=%s\n%s", article_id, out)
        flash("Fetch & extract FAIL — pozri log.", "error")

    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/translate")
@user_required
def article_translate(article_id: int):
    engine = core.get_db_engine()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT content_text, snippet, title, content_text_fr, snippet_fr, title_fr, language, lang_detected"
                 " FROM articles WHERE id = :id"),
            {"id": article_id}
        ).fetchone()

    if not row or not row[0]:
        flash("Článok nemá extrahovaný text — preklad nie je možný.", "warn")
        return redirect(url_for("article_detail", article_id=article_id))
    source = TAMAZIGHT if TAMAZIGHT in (row[6], row[7]) else "ar"

    api_key = settings.deepl_api_key

    texts, keys = [], []
    if not row[3]:  # content_text_fr
        texts.append(row[0]); keys.append("content_text_fr")
    if not row[4] and needs_translation(row[1], source):  # snippet_fr
        texts.append(row[1]); keys.append("snippet_fr")
    if not row[5] and needs_translation(row[2], source):  # title_fr
        texts.append(row[2]); keys.append("title_fr")

    if not texts:
        flash("Všetky polia sú už preložené.", "ok")
        return redirect(url_for("article_detail", article_id=article_id))

    try:
        from translate import translate_fields
        updates = translate_fields(texts, keys, source, api_key)
        updates["id"] = article_id
    except Exception as e:
        logger.error("Translation failed: id=%s, error=%s", article_id, e)
        flash(f"Preklad zlyhal: {e}", "bad")
        return redirect(url_for("article_detail", article_id=article_id))

    set_clause = ", ".join(f"{k} = :{k}" for k in keys)
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE articles SET {set_clause} WHERE id = :id"), updates)

    logger.info("Article translated %s→FR: id=%s", source.upper(), article_id)
    if source == TAMAZIGHT:
        flash("Orientačný preklad z tamazight uložený (AI so slovníkom) — mená a fakty over v origináli.", "ok")
        return redirect(url_for("article_detail", article_id=article_id))
    from translate import get_deepl_usage, get_translator_backend
    backend = get_translator_backend()
    usage = get_deepl_usage(api_key) if backend == "deepl" else None
    if usage:
        from datetime import date
        today = date.today()
        reset_day = 6
        if today.day < reset_day:
            reset_date = today.replace(day=reset_day)
        else:
            next_month = today.replace(day=1).replace(month=today.month % 12 + 1) if today.month < 12 else today.replace(year=today.year + 1, month=1, day=1)
            reset_date = next_month.replace(day=reset_day)
        remaining = usage["limit"] - usage["used"]
        flash(f"Preklad AR→FR uložený. DeepL: minuté {usage['used']:,} / zostatok {remaining:,} / limit {usage['limit']:,} znakov. Obnova: {reset_date.strftime('%-d.%-m.%Y')}.", "ok")
    else:
        flash(f"Preklad AR→FR uložený (backend: {backend}).", "ok")
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/delete_translation")
@user_required
def article_delete_translation(article_id: int):
    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE articles SET content_text_fr = NULL, snippet_fr = NULL, title_fr = NULL WHERE id = :id"),
            {"id": article_id},
        )
    logger.info("Translation deleted: id=%s", article_id)
    flash("Preklad zmazaný (content_text_fr, snippet_fr, title_fr).", "ok")
    return redirect(url_for("article_detail", article_id=article_id))


def _possible_duplicates(article_id: int) -> list[dict]:
    from source_relink import find_possible_duplicates
    try:
        with core.get_db_engine().connect() as conn:
            return find_possible_duplicates(conn, article_id)
    except Exception:
        logger.exception("Kontrola možných duplikátov zlyhala: id=%s", article_id)
        return []


def _flash_possible_duplicates(article_id: int) -> None:
    """Po ručnom fetchi / vložení textu upozorní na možné duplikáty (nič nemaže)."""
    from source_relink import format_duplicates_flash
    msg = format_duplicates_flash(_possible_duplicates(article_id))
    if msg:
        flash(msg, "warn")


@app.post("/article/<int:article_id>/set_content")
@power_required
def article_set_content(article_id: int):
    content = (request.form.get("content_text") or "").strip()
    if not content:
        flash("Obsah je prázdny — nič neuložené.", "warn")
        return redirect(url_for("article_detail", article_id=article_id))

    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles
            SET content_text   = :content,
                content_hash   = SHA2(:content, 256),
                extraction_ok  = 1,
                fetch_error    = NULL,
                fetched_at     = NOW()
            WHERE id = :id
        """), {"content": content, "id": article_id})
        countries.assign_many(conn, [article_id])

    logger.info("Article content set manually: id=%s, chars=%s", article_id, len(content))
    flash("Obsah uložený.", "ok")
    _flash_possible_duplicates(article_id)
    return redirect(url_for("article_detail", article_id=article_id))
