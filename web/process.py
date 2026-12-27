"""Vyhľadávanie a spracovanie (ingest, extrakcia) spúšťané z webu."""
from __future__ import annotations

import threading
import uuid
from pathlib import Path

from flask import flash, redirect, render_template, request, url_for
from sqlalchemy import text

from web import core
from web.auth import power_required
from web.core import app, logger, paths
from web.jobs import (
    _job_status, _parse_extract_summary, _parse_ingest_summary, _run_bg, latest_bundle_path, PYTHON_BIN, run_script,
)


@app.get("/search")
@power_required
def search_page():
    lb = latest_bundle_path()
    return render_template("search.html", latest_bundle=lb)

def _bundle_articles(bundle_path: str | None) -> list[dict]:
    """Extrahuje všetky news_results z bundle JSON."""
    if not bundle_path:
        return []
    try:
        import json as _json
        data = _json.loads(Path(bundle_path).read_text(encoding="utf-8"))
        arts = []
        for resp in (data.get("responses_clean") or {}).values():
            if resp:
                arts.extend(resp.get("news_results") or [])
        return arts
    except Exception as e:
        logger.warning("_bundle_articles error: %s", e)
        return []


@app.post("/search/run")
@power_required
def search_run():
    cmd = [PYTHON_BIN, "search_flow_news.py"]
    hl = request.form.get("hl", "").strip()
    gl = request.form.get("gl", "").strip()
    num = request.form.get("num", "").strip()
    when = request.form.get("when", "").strip()
    if hl:
        cmd += ["--hl", hl]
    if gl:
        cmd += ["--gl", gl]
    if num:
        cmd += ["--num", num]
    if when:
        cmd += ["--when", when]
    if request.form.get("only_dz") == "1":
        cmd.append("--only-dz")
    code, out = run_script(cmd)
    lb = latest_bundle_path()
    if code == 0:
        logger.info("search_run OK: exit_code=%s, bundle=%s", code, lb)
        arts = _bundle_articles(lb)
        flash(f"OK: vyhľadávanie dokončené. Nájdených článkov: {len(arts)}", "ok")
    else:
        logger.error("search_run FAILED: exit_code=%s\n%s", code, out)
        arts = []
        flash("CHYBA: vyhľadávanie zlyhalo (pozri log).", "bad")
    return render_template("search.html", latest_bundle=lb, last_log=out, last_rc=code, bundle_articles=arts)


@app.post("/search/mfa-run")
@power_required
def search_mfa_run():
    when = request.form.get("when", "").strip() or "30d"
    site = "others" if request.form.get("site") == "others" else "dz"
    script = "search_mfa_sites.py" if site == "others" else "search_mfa_gov.py"
    code, out = run_script([PYTHON_BIN, script, "--when", when])
    lb = latest_bundle_path()
    mfa_articles = []
    if code == 0:
        mfa_articles = _bundle_articles(lb)
        flash(f"OK: MFA prehľadávanie dokončené. Nájdených: {len(mfa_articles)}", "ok")
    else:
        flash("CHYBA: MFA prehľadávanie zlyhalo (pozri log).", "bad")
    return render_template("search.html", latest_bundle=lb, last_log=out, last_rc=code,
                           mfa_articles=mfa_articles, mfa_when=when, mfa_site=site)


def _run_db_stats() -> dict[str, dict]:
    """Štatistiky ingestov podľa runs.bundle_filename ('run_XXX/news_bundle.json').

    ingests / last_ingest — koľkokrát a kedy naposledy bol bundle ingestovaný
    linked     — článkov prepojených s runom (run_articles)
    new        — články, ktoré do DB prvýkrát pridal tento bundle (najstarší run článku patrí jemu)
    extracted / errors / pending — aktívne články s textom / s chybou fetchu / ešte nestiahnuté
    removed    — soft-deleted (bez SK kontextu, duplikát, šport, ručne)
    """
    try:
        with core.get_db_engine().connect() as conn:
            rows = conn.execute(text(r"""
                SELECT r.bundle_filename AS bf,
                       COUNT(DISTINCT r.id) AS ingests,
                       MAX(r.started_at) AS last_ingest,
                       COUNT(DISTINCT a.id) AS linked,
                       COUNT(DISTINCT CASE WHEN f.first_run = ra.run_id THEN a.id END) AS new,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NULL AND a.content_text IS NOT NULL
                                           THEN a.id END) AS extracted,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NULL AND a.content_text IS NULL
                                            AND a.fetch_error IS NOT NULL THEN a.id END) AS errors,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NULL AND a.content_text IS NULL
                                            AND a.fetch_error IS NULL THEN a.id END) AS pending,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NOT NULL THEN a.id END) AS removed
                FROM runs r
                LEFT JOIN run_articles ra ON ra.run_id = r.id
                LEFT JOIN articles a ON a.id = ra.article_id
                LEFT JOIN (SELECT article_id, MIN(run_id) AS first_run
                           FROM run_articles GROUP BY article_id) f ON f.article_id = a.id
                WHERE r.bundle_filename LIKE '%/%'
                GROUP BY r.bundle_filename
            """)).mappings().fetchall()
    except Exception:
        logger.exception("Process: štatistiky runov z DB sa nepodarilo načítať")
        return {}
    return {row["bf"]: dict(row) for row in rows}


def _list_runs() -> list[dict]:
    """Vráti zoznam runov zoradených od najnovšieho, so štatistikou ingestu z DB (entry["db"], None = neingestovaný)."""
    import json as _json
    db_stats = _run_db_stats()
    runs = []
    for run_dir in sorted(paths.runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        bundle = run_dir / "news_bundle.json"
        if not bundle.exists():
            continue
        entry = {"run_id": run_dir.name, "bundle_path": str(bundle), "articles": 0, "timestamp": "", "hl": "", "gl": "",
                 "db": db_stats.get(f"{run_dir.name}/{bundle.name}")}
        try:
            data = _json.loads(bundle.read_text(encoding="utf-8"))
            rc = data.get("responses_clean") or {}
            entry["articles"] = sum(len((v or {}).get("news_results") or []) for v in rc.values())
            run_meta = data.get("run") or {}
            entry["timestamp"] = run_meta.get("timestamp", "")
            entry["hl"] = run_meta.get("hl", "")
            entry["gl"] = run_meta.get("gl", "")
        except Exception:
            pass
        runs.append(entry)
    return runs


@app.get("/process")
@power_required
def process_page():
    return render_template("process.html", runs=_list_runs(), latest_bundle=latest_bundle_path())


@app.post("/process/ingest_latest")
@power_required
def process_ingest_latest():
    lb = request.form.get("bundle_path") or latest_bundle_path()
    if not lb:
        logger.warning("process_ingest_latest: no bundle file found")
        flash("Nenašiel som žiadny bundle.", "bad")
        return redirect(url_for("process_page"))

    logger.info("process_ingest_latest started: bundle=%s", lb)
    code, out = run_script([PYTHON_BIN, "ingest_to_dz_news_reworked.py", lb])
    summary = _parse_ingest_summary(out)
    if code == 0:
        logger.info("process_ingest_latest OK: exit_code=%s, bundle=%s", code, lb)
        flash("OK: ingest hotový.", "ok")
    else:
        logger.error("process_ingest_latest FAILED: exit_code=%s\n%s", code, out)
        flash("CHYBA: ingest zlyhal (pozri log).", "bad")

    return render_template("process.html", runs=_list_runs(), latest_bundle=latest_bundle_path(),
                           last_log=out, last_rc=code, ingested_bundle=lb,
                           last_summary=summary, last_op="ingest")


@app.post("/process/extract_bulk")
@power_required
def process_extract_bulk():
    limit = request.form.get("limit", "50").strip() or "50"
    job_id = uuid.uuid4().hex[:12]
    logger.info("process_extract_bulk started: limit=%s, job=%s", limit, job_id)
    t = threading.Thread(
        target=_run_bg,
        args=(job_id, [PYTHON_BIN, "extract_bulk.py", "--limit", limit]),
        daemon=True,
    )
    t.start()
    return render_template("process.html", runs=_list_runs(), latest_bundle=latest_bundle_path(),
                           last_op="extract", extract_job_id=job_id)


@app.get("/process/job/<job_id>")
@power_required
def job_status(job_id: str):
    from flask import jsonify
    job = _job_status(job_id)
    if job["status"] == "done":
        job["summary"] = _parse_extract_summary(job.get("out", ""))
    return jsonify(job)
