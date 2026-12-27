"""Administrácia: dopyty, vyhľadávacie výrazy, údržba a záloha databázy."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from flask import flash, redirect, render_template, request, send_file, url_for

from config.config import get_settings
from web.auth import admin_required
from web.core import app, paths, settings
from web.slovak_terms import _reload_search_terms

# ---------------------------------------------------------------------------
# Admin – Queries
# ---------------------------------------------------------------------------

_VALID_QTYPES = ("q1", "q2", "q3")


def _read_queries() -> dict:
    try:
        return json.loads(paths.queries_path.read_text(encoding="utf-8"))
    except Exception:
        return {"active": {"q1": "default", "q2": "default", "q3": "default"},
                "q1_presets": [], "q2_presets": [], "q3_presets": []}


def _write_queries(data: dict):
    paths.queries_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _compute_default_queries() -> dict:
    """Vráti dynamicky zostavené default query stringy (rovnaká logika ako search_flow_news)."""
    sk = settings.search_terms.get("slovakia", [])
    dz = settings.search_terms.get("algeria", [])
    from search_flow_news import build_query, build_query_preferred
    sk_part = "(" + " OR ".join(sk) + ")" if sk else ""
    dz_part = "(" + " OR ".join(f'"{t}"' if " " in t else t for t in dz) + ")" if dz else ""
    return {
        "q1": build_query_preferred(settings.preferred_domains) if settings.preferred_domains else "",
        "q2": build_query(sk) if sk else "",
        "q3": f"{sk_part} {dz_part}".strip(),
    }


@app.get("/admin/queries")
@admin_required
def queries_page():
    data = _read_queries()
    defaults = _compute_default_queries()
    return render_template("admin_queries.html", data=data, defaults=defaults)


@app.post("/admin/queries/activate")
@admin_required
def queries_activate():
    qtype = request.form.get("qtype", "").strip()
    preset_id = request.form.get("preset_id", "").strip()
    if qtype not in _VALID_QTYPES or not preset_id:
        flash("Neplatný vstup.", "bad")
        return redirect(url_for("queries_page"))
    data = _read_queries()
    ids = [p["id"] for p in data.get(f"{qtype}_presets", [])]
    if preset_id not in ids:
        flash("Preset neexistuje.", "bad")
        return redirect(url_for("queries_page"))
    data["active"][qtype] = preset_id
    _write_queries(data)
    flash(f"{qtype.upper()} → aktivovaný preset: {preset_id}", "ok")
    return redirect(url_for("queries_page"))


@app.post("/admin/queries/save")
@admin_required
def queries_save():
    qtype = request.form.get("qtype", "").strip()
    label = request.form.get("label", "").strip()
    query = request.form.get("query", "").strip()
    preset_id = request.form.get("preset_id", "").strip()  # prázdne = nový
    if qtype not in _VALID_QTYPES or not label or not query:
        flash("Vyplň label aj query.", "bad")
        return redirect(url_for("queries_page"))
    data = _read_queries()
    presets = data.setdefault(f"{qtype}_presets", [])
    if preset_id and preset_id != "default":
        # update existujúceho
        for p in presets:
            if p["id"] == preset_id:
                p["label"] = label
                p["query"] = query
                flash(f"Preset '{label}' aktualizovaný.", "ok")
                break
        else:
            flash("Preset nenájdený.", "bad")
            return redirect(url_for("queries_page"))
    else:
        # nový preset
        new_id = re.sub(r"[^a-z0-9_]", "_", label.lower())[:40]
        # ak id koliduje, pridaj suffix
        existing_ids = {p["id"] for p in presets}
        base_id = new_id
        i = 2
        while new_id in existing_ids:
            new_id = f"{base_id}_{i}"
            i += 1
        presets.append({"id": new_id, "label": label, "query": query})
        flash(f"Nový preset '{label}' uložený.", "ok")
    _write_queries(data)
    return redirect(url_for("queries_page"))


@app.post("/admin/queries/delete")
@admin_required
def queries_delete():
    qtype = request.form.get("qtype", "").strip()
    preset_id = request.form.get("preset_id", "").strip()
    if qtype not in _VALID_QTYPES or not preset_id or preset_id == "default":
        flash("Default preset nie je možné odstrániť.", "warn")
        return redirect(url_for("queries_page"))
    data = _read_queries()
    presets = data.get(f"{qtype}_presets", [])
    data[f"{qtype}_presets"] = [p for p in presets if p["id"] != preset_id]
    if data["active"].get(qtype) == preset_id:
        data["active"][qtype] = "default"
    _write_queries(data)
    flash(f"Preset '{preset_id}' odstránený.", "ok")
    return redirect(url_for("queries_page"))


# ---------------------------------------------------------------------------
# Admin – Search terms
# ---------------------------------------------------------------------------

_VALID_GROUPS = ("slovakia", "algeria")


def _read_search_terms() -> dict:
    try:
        return json.loads(paths.search_terms_path.read_text(encoding="utf-8"))
    except Exception:
        return {"slovakia": [], "algeria": []}


def _write_search_terms(data: dict):
    paths.search_terms_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


@app.get("/admin/search-terms")
@admin_required
def search_terms_page():
    data = _read_search_terms()
    sk_terms = data.get("slovakia", [])
    dz_terms = data.get("algeria", [])
    # Query preview
    sk_q = " OR ".join(sk_terms) if sk_terms else "—"
    dz_q = " OR ".join(dz_terms) if dz_terms else "—"
    return render_template(
        "admin_search_terms.html",
        sk_terms=sk_terms,
        dz_terms=dz_terms,
        sk_q=sk_q,
        dz_q=dz_q,
    )


@app.post("/admin/search-terms/add")
@admin_required
def search_terms_add():
    group = request.form.get("group", "").strip()
    term = request.form.get("term", "").strip()
    if group not in _VALID_GROUPS or not term:
        flash("Neplatný vstup.", "bad")
        return redirect(url_for("search_terms_page"))
    data = _read_search_terms()
    lst = data.setdefault(group, [])
    if term not in lst:
        lst.append(term)
        _write_search_terms(data)
        _reload_search_terms()
        flash(f"Pridaný termín: {term}", "ok")
    else:
        flash("Termín už existuje.", "warn")
    return redirect(url_for("search_terms_page"))


@app.post("/admin/search-terms/delete")
@admin_required
def search_terms_delete():
    group = request.form.get("group", "").strip()
    term = request.form.get("term", "").strip()
    if group not in _VALID_GROUPS or not term:
        flash("Neplatný vstup.", "bad")
        return redirect(url_for("search_terms_page"))
    data = _read_search_terms()
    lst = data.get(group, [])
    if term in lst:
        lst.remove(term)
        _write_search_terms(data)
        _reload_search_terms()
        flash(f"Odstránený termín: {term}", "ok")
    return redirect(url_for("search_terms_page"))


# ---------------------------------------------------------------------------
# Admin – Maintenance
# ---------------------------------------------------------------------------

@app.get("/admin/maintenance")
@admin_required
def maintenance_page():
    from fix_serp_dates import fix_relative_dates
    from config.config import get_db_engine
    from translate import (
        translator_url, TRANSLATOR_BACKEND,
        get_deepl_usage, get_local_status,
        get_translator_backend_with_source,
    )
    stats = fix_relative_dates(apply=False, engine=get_db_engine())

    tr_backend, tr_source = get_translator_backend_with_source()
    tr_info: dict = {"backend": tr_backend, "source": tr_source, "env_backend": TRANSLATOR_BACKEND}
    if tr_backend == "local":
        tr_info["local"] = get_local_status()
        tr_info["url"] = translator_url() or "(TRANSLATOR_URL nie je nastavený)"
    elif tr_backend == "azure":
        tr_info["azure_region"] = os.getenv("AZURE_TRANSLATOR_REGION", "westeurope")
    elif tr_backend == "nvidia":
        from translate import nvidia_translate_model
        tr_info["nvidia_model"] = nvidia_translate_model()
        tr_info["nvidia_key"] = bool(os.getenv("NVIDIA_API_KEY", "").strip())
    if settings.deepl_api_key:
        tr_info["deepl"] = get_deepl_usage(settings.deepl_api_key)

    return render_template("admin_maintenance.html", stats=stats, tr=tr_info)


@app.post("/admin/maintenance/set-translator")
@admin_required
def maintenance_set_translator():
    from translate import set_translator_backend
    backend = request.form.get("backend", "").strip().lower()
    try:
        set_translator_backend(backend)
        flash(f"Prekladač zmenený na: {backend} (uložené cez UI)", "ok")
    except ValueError as e:
        flash(str(e), "bad")
    return redirect(url_for("maintenance_page"))


@app.post("/admin/maintenance/reset-translator")
@admin_required
def maintenance_reset_translator():
    from translate import _BACKEND_FILE
    try:
        _BACKEND_FILE.unlink(missing_ok=True)
        from translate import TRANSLATOR_BACKEND
        flash(f"UI override zmazaný — aktívny backend z .env: {TRANSLATOR_BACKEND}", "ok")
    except Exception as e:
        flash(str(e), "bad")
    return redirect(url_for("maintenance_page"))


@app.post("/admin/maintenance/fix-dates")
@admin_required
def maintenance_fix_dates():
    from fix_serp_dates import fix_relative_dates
    from config.config import get_db_engine
    stats = fix_relative_dates(apply=True, engine=get_db_engine())
    flash(f"Opravených záznamov: {stats['updated']} z {stats['to_fix']}", "ok")
    return redirect(url_for("maintenance_page"))


@app.get("/admin/maintenance/backup")
@admin_required
def maintenance_backup():
    s = get_settings()
    env = {**os.environ, "MYSQL_PWD": s.db_pass}
    cmd = [
        "mysqldump",
        "-u", s.db_user,
        "-h", s.db_host,
        f"--port={s.db_port}",
        "--no-tablespaces",
        "--single-transaction",
        "--routines",
        "--triggers",
        s.db_name,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, env=env, timeout=120)
    except FileNotFoundError:
        flash("mysqldump nie je dostupný na serveri.", "bad")
        return redirect(url_for("maintenance_page"))
    except subprocess.TimeoutExpired:
        flash("mysqldump vypršal časový limit (120s).", "bad")
        return redirect(url_for("maintenance_page"))

    if result.returncode != 0:
        err = result.stderr.decode(errors="replace")[:300]
        flash(f"mysqldump zlyhalo: {err}", "bad")
        return redirect(url_for("maintenance_page"))

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"dz_news_backup_{ts}.sql"
    mem = io.BytesIO(result.stdout)
    return send_file(mem, as_attachment=True, download_name=filename, mimetype="application/sql")


@app.post("/admin/maintenance/restore")
@admin_required
def maintenance_restore():
    f = request.files.get("backup_file")
    if not f or not f.filename:
        flash("Žiadny súbor nebol nahraný.", "bad")
        return redirect(url_for("maintenance_page"))
    if not f.filename.endswith(".sql"):
        flash("Nahraj .sql súbor.", "bad")
        return redirect(url_for("maintenance_page"))

    s = get_settings()
    env = {**os.environ, "MYSQL_PWD": s.db_pass}
    base_cmd = ["mysql", "-u", s.db_user, "-h", s.db_host, f"--port={s.db_port}"]

    # 1. Ensure schema exists (CREATE IF NOT EXISTS)
    init_sql = Path(app.root_path) / "migrations" / "000_init_schema.sql"
    if init_sql.exists():
        try:
            r = subprocess.run(
                base_cmd,
                input=init_sql.read_bytes(),
                capture_output=True, env=env, timeout=30,
            )
            if r.returncode != 0:
                err = r.stderr.decode(errors="replace")[:300]
                flash(f"Inicializácia schémy zlyhala: {err}", "bad")
                return redirect(url_for("maintenance_page"))
        except subprocess.TimeoutExpired:
            flash("Inicializácia schémy vypršala.", "bad")
            return redirect(url_for("maintenance_page"))

    # 2. Apply uploaded dump
    dump_bytes = f.read()
    try:
        r = subprocess.run(
            base_cmd + [s.db_name],
            input=dump_bytes,
            capture_output=True, env=env, timeout=300,
        )
    except subprocess.TimeoutExpired:
        flash("Obnova vypršala časový limit (300s).", "bad")
        return redirect(url_for("maintenance_page"))

    if r.returncode != 0:
        err = r.stderr.decode(errors="replace")[:300]
        flash(f"Obnova zlyhala: {err}", "bad")
        return redirect(url_for("maintenance_page"))

    flash("Záloha bola úspešne obnovená.", "ok")
    return redirect(url_for("maintenance_page"))
