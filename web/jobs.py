"""Spúšťanie skriptov z webu (aj na pozadí) a čítanie ich súhrnov."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from web.core import paths

BUNDLE_GLOB = "news_bundle*.json"   # news_bundle.json (v run podadresároch)
PYTHON_BIN = sys.executable


def latest_bundle_path() -> str | None:
    p = max(paths.bundle_dir.rglob(BUNDLE_GLOB), default=None, key=lambda x: x.stat().st_mtime)
    return str(p) if p else None


def run_script(args: list[str], env: dict | None = None) -> tuple[int, str]:
    """
    Spustí skript a vráti (returncode, combined_output).
    """
    cp = subprocess.run(
        args,
        capture_output=True,
        text=True,
        env=env,
    )
    out = (cp.stdout or "") + ("\n" + cp.stderr if cp.stderr else "")
    return cp.returncode, out


def _job_path(job_id: str) -> Path:
    return paths.bundle_dir / "jobs" / f"{job_id}.json"


def _run_bg(job_id: str, args: list[str]) -> None:
    rc, out = run_script(args)
    result = {"status": "done" if rc == 0 else "error", "rc": rc, "out": out}
    p = _job_path(job_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(result), encoding="utf-8")


def _job_status(job_id: str) -> dict:
    p = _job_path(job_id)
    if not p.exists():
        return {"status": "running", "rc": None, "out": ""}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "error", "rc": -1, "out": "Chyba čítania job súboru."}


def _parse_ingest_summary(out: str) -> dict | None:
    m = re.search(r'candidates=(\d+), deduped=(\d+), inserted=(\d+), updated=(\d+)', out)
    if m:
        return {"candidates": int(m.group(1)), "deduped": int(m.group(2)),
                "inserted": int(m.group(3)), "updated": int(m.group(4))}
    m = re.search(r'candidates=(\d+), deduped=(\d+)', out)
    if m:
        return {"candidates": int(m.group(1)), "deduped": int(m.group(2))}
    return None


_EXTRACT_SUMMARY_KEYS = ("ok", "soft_deleted", "commercial", "failed", "duplicate", "ai_sport", "pdf_unreadable", "bad_url",
                         "ai_relevant", "ai_irrelevant")


def _parse_extract_summary(out: str) -> dict | None:
    """Čísla z riadku 'Hotovo: ok=…, soft_deleted=…, …' z extract_bulk.py (poradie ani nové kľúče nevadia)."""
    m = re.search(r"Hotovo: (.*)", out or "")
    if not m:
        return None
    found = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", m.group(1))}
    if "ok" not in found:
        return None
    return {k: found.get(k, 0) for k in _EXTRACT_SUMMARY_KEYS}
