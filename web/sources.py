"""Správa zdrojov (admin)."""
from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import urlparse

from flask import abort, flash, redirect, render_template, request
from sqlalchemy import text

import countries
from web import core
from web.auth import admin_required
from web.core import app, logger


def normalize_domain(s: str) -> str:
    s = (s or "").strip().lower()
    if not s:
        return ""
    # ak niekto dá URL, zober netloc
    if "://" in s:
        try:
            s = urlparse(s).netloc.lower()
        except Exception:
            pass
    # odstráň path, query (ak zadal bez schémy)
    s = s.split("/")[0].split("?")[0].split("#")[0]
    if s.startswith("www."):
        s = s[4:]
    return s


@app.get("/sources")
@admin_required
def sources_page():
    q = (request.args.get("q") or "").strip().lower()
    days = int(request.args.get("days", 30))
    only_avoided = (request.args.get("only_avoided", "0") == "1")
    cutoff = datetime.now() - timedelta(days=days)

    where = ["1=1"]
    params = {"cutoff": cutoff}

    if only_avoided:
        where.append("s.is_avoided = 1")

    if q:
        where.append("LOWER(s.domain) LIKE :q")
        params["q"] = f"%{q}%"

    sql = f"""
        SELECT
            s.id,
            s.domain,
            COALESCE(s.notes, '') AS notes,
            COALESCE(s.is_avoided, 0) AS is_avoided,

            COUNT(a.id) AS total_articles,
            SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END) AS visible_if_unmuted,
            SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS soft_deleted,
            MAX(a.last_seen_at) AS last_seen
        FROM sources s
        LEFT JOIN articles a
               ON a.source_id = s.id
              AND a.last_seen_at >= :cutoff
        WHERE {" AND ".join(where)}
        GROUP BY s.id, s.domain, s.notes, s.is_avoided
        ORDER BY s.is_avoided DESC, visible_if_unmuted DESC, total_articles DESC, s.domain ASC
    """

    engine = core.get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).mappings().all()

        with_countries = countries.countries_ready(conn)
        manual_country = dict(conn.execute(text(
            "SELECT id, country FROM sources WHERE country IS NOT NULL")).fetchall()) if with_countries else {}

    enriched = []
    for r in rows:
        saved = int(r["visible_if_unmuted"] or 0) if int(r["is_avoided"] or 0) == 1 else 0
        # Pozn.: "ušetrené" má význam najmä pri mute doménach; pri nemute dáme 0 (aby to nemiatlo).
        enriched.append({
            "id": r["id"],
            "domain": r["domain"],
            "notes": r["notes"],
            "is_avoided": int(r["is_avoided"] or 0),
            "country": manual_country.get(r["id"]),
            "country_auto": countries.home_country(r["domain"]),
            "total_articles": int(r["total_articles"] or 0),
            "soft_deleted": int(r["soft_deleted"] or 0),
            "saved": saved,
            "last_seen": r["last_seen"],
        })

    return render_template(
        "sources.html",
        rows=enriched,
        q=q,
        days=days,
        only_avoided=only_avoided,
        with_countries=with_countries,
        country_names=countries.names(),
    )


@app.post("/source/create")
@admin_required
def source_create():
    domain_in = request.form.get("domain", "")
    note = (request.form.get("note") or "").strip()

    domain = normalize_domain(domain_in)
    if not domain:
        flash("Chýba doména.", "warn")
        return redirect("/sources")

    engine = core.get_db_engine()
    with engine.begin() as conn:
        # upsert-like správanie: ak existuje, len update note (ak zadané)
        existing = conn.execute(
            text("SELECT id FROM sources WHERE LOWER(domain) = :d"),
            {"d": domain}
        ).scalar()

        if existing:
            if note:
                conn.execute(
                    text("UPDATE sources SET notes = :n WHERE id = :id"),
                    {"n": note, "id": existing}
                )
            logger.warning("source_create: domain already exists: %s", domain)
            flash(f"Doména už existuje: {domain}", "warn")
        else:
            conn.execute(
                text("""
                    INSERT INTO sources (domain, notes, is_avoided)
                    VALUES (:d, :n, 0)
                """),
                {"d": domain, "n": note}
            )
            logger.info("source_create: new source added: %s", domain)
            flash(f"Pridané: {domain}", "ok")

    return redirect("/sources")


@app.post("/source/note/<int:source_id>")
@admin_required
def source_note(source_id: int):
    note = (request.form.get("note") or "").strip()

    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE sources SET notes = :n WHERE id = :id"),
            {"n": note if note else None, "id": source_id}
        )

    logger.info("Source note updated: id=%s, note=%r", source_id, note)
    flash("Poznámka uložená.", "ok")
    # vráť sa tam, kde bol user (ak posielal zo /sources alebo /stats)
    return redirect(request.referrer or "/sources")


@app.post("/source/country/<int:source_id>")
@admin_required
def source_country(source_id: int):
    """Krajina média (prázdne = automaticky podľa domény); prepočíta krajinu jeho článkov."""
    code = request.form.get("country", "").strip() or None
    if code is not None and code not in countries.codes():
        abort(400)
    with core.get_db_engine().begin() as conn:
        if not countries.countries_ready(conn):
            flash("Najprv spusti migráciu 006_countries.sql.", "warn")
            return redirect("/sources")
        n = countries.set_source_country(conn, source_id, code)
    logger.info("Source country: id=%s, %s, prepočítaných článkov %s", source_id, code, n)
    flash(f"Krajina zdroja uložená, prepočítaných článkov: {n}", "ok")
    return redirect(request.referrer or "/sources")


@app.post("/source/avoid/<int:source_id>")
@admin_required
def source_avoid(source_id: int):
    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE sources SET is_avoided = 1 WHERE id = :id"),
            {"id": source_id}
        )
    logger.info("Source muted: id=%s", source_id)
    flash("Doména umlčaná (mute).", "ok")
    return redirect(request.referrer or "/sources")


@app.post("/source/unavoid/<int:source_id>")
@admin_required
def source_unavoid(source_id: int):
    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE sources SET is_avoided = 0 WHERE id = :id"),
            {"id": source_id}
        )
    logger.info("Source unmuted: id=%s", source_id)
    flash("Doména od-umlčaná (unmute).", "ok")
    return redirect(request.referrer or "/sources")
