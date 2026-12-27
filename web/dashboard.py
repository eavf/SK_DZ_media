"""Úvodná stránka a stav služieb a úloh."""
from __future__ import annotations

from flask import render_template, request
from sqlalchemy import text

import task_status
from web import core
from web.auth import power_required, user_required
from web.core import app, settings
from web.filters import _extract_state_sql, country_filter


@app.get("/")
def dashboard():
    engine = core.get_db_engine()
    with engine.begin() as conn:
        # posledná aktualizácia = posledný last_seen_at v tabuľke
        last_update = conn.execute(text("SELECT MAX(last_seen_at) FROM articles")).scalar()

        # zdroje (voliteľne – ak máš tabuľku sources)
        sources_count = conn.execute(text("SELECT COUNT(*) FROM sources")).scalar()

        # čísla článkov sú za zvolenú krajinu (rovnako filtruje aj /browse, kam vedú odkazy)
        c_sql, c_params = country_filter(conn)

        # nájdené za 24h (podľa last_seen_at)
        found_24h = conn.execute(text(f"""
            SELECT COUNT(*) FROM articles a
            WHERE a.last_seen_at >= (NOW() - INTERVAL 1 DAY)
              AND a.deleted_at IS NULL{c_sql}
        """), c_params).scalar()

        # Aktívne články bez textu z neskrytých zdrojov — rovnaké pravidlá ako extract_bulk.fetch_pending:
        #   pending = ešte nestiahnuté + prechodné chyby (denný beh ich spracuje / zopakuje)
        #   failed  = trvalé chyby (403, 404, PDF, EXTRACTION_EMPTY, …) a prechodné staršie ako
        #             RETRY_MAX_AGE_DAYS — automaticky sa neopakujú, len ručne; bez irelevantných
        #             (relevance=0: komerčné, nežiaduca URL, ručne označené) — tie netreba riešiť
        # rovnaké podmienky ako filter /browse?state=… (_extract_state_sql), aby číslo sedelo so zoznamom
        counts = conn.execute(text(f"""
            SELECT
                SUM({_extract_state_sql("pending")}) AS pending,
                SUM({_extract_state_sql("failed")}) AS failed
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NULL
              AND s.is_avoided = 0{c_sql}
        """), c_params).mappings().fetchone()
        pending, failed = counts["pending"], counts["failed"]

    # formátovanie času na text (jednoducho, nech to v šablóne nie je None)
    last_update_str = ""
    if last_update:
        try:
            last_update_str = last_update.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            last_update_str = str(last_update)

    return render_template(
        "index.html",              # NOVÁ dashboard šablóna
        last_update=last_update_str or "—",
        sources_count=sources_count or 0,
        found_24h=found_24h or 0,
        pending_count=pending or 0,
        failed_count=failed or 0,
        port=settings.flask_port,
    )


@app.get("/services/status")
@user_required
def services_status():
    """Stav externých služieb pre panel na dashboarde (?refresh=1 = skontrolovať teraz)."""
    from flask import jsonify
    from service_status import get_status
    return jsonify(get_status(refresh=request.args.get("refresh") == "1"))


@app.get("/tasks/status")
@power_required
def tasks_status():
    """Či práve beží hľadanie, ingest alebo sťahovanie textov a ako dopadli naposledy (task_status.py)."""
    return {"tasks": task_status.snapshot()}
