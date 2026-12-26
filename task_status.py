"""Stav úloh pre úvodnú stránku (GET /tasks/status): beží teraz? kedy naposledy a s akým výsledkom?

Zapisujú ho samotné skripty (hľadanie, ingest, sťahovanie textov), preto je v ňom ručné spustenie z webu aj denný beh
z kontajnera dz-scheduler: bundle/ je spoločný priečinok.

    task = task_status.start("extract", "sťahovanie textov")
    task.progress("12 z 40 článkov")
    task.finish("s textom 12, chyby 3")

Či úloha naozaj beží, hovorí zámok súboru bundle/task_<úloha>.lock: systém ho uvoľní aj pri páde, zabití procesu alebo
reštarte kontajnera, takže „beží“ neostane visieť. Úloha, ktorá sa začala, neskončila a zámok nedrží, zlyhala.
Chyba pri zápise stavu nikdy nezastaví samotnú úlohu.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import random
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from config.config import get_settings

logger = logging.getLogger("task_status")

TASKS = {"search": "Hľadanie", "ingest": "Uloženie článkov", "extract": "Sťahovanie textov"}
TRIGGER_ENV = "TASK_TRIGGER"        # nastavuje scheduler.py; bez nej ide o ručné spustenie
DAILY_RUN = "denný beh"
MANUAL_RUN = "ručne"
PROBES = 4


def _path(name: str, suffix: str) -> Path:
    return Path(get_settings().paths.bundle_dir) / f"task_{name}.{suffix}"


def _read(name: str) -> dict:
    try:
        data = json.loads(_path(name, "json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(name: str, data: dict) -> None:
    tmp = _path(name, f"{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _path(name, "json"))


class Task:
    def __init__(self, name: str, what: str = ""):
        self.name = name
        self.info = {"id": f"{os.getpid()}-{time.time()}", "started": time.time(), "what": what,
                     "trigger": os.getenv(TRIGGER_ENV) or MANUAL_RUN, "progress": ""}
        self._lock = None
        self._safe(self._begin)

    def _safe(self, action) -> None:
        try:
            action()
        except Exception as e:
            logger.warning("Stav úlohy %s sa nezapísal: %s", self.name, e)

    def _begin(self) -> None:
        self._lock = open(_path(self.name, "lock"), "a")
        # zdieľaný zámok: súbežné úlohy sa navzájom nečakajú, is_running() skúša výlučný
        fcntl.flock(self._lock, fcntl.LOCK_SH)
        self._save()

    def _save(self) -> None:
        _write(self.name, {**_read(self.name), "current": self.info})

    def progress(self, text: str) -> None:
        self.info["progress"] = text
        self._safe(self._save)

    def finish(self, result: str, ok: bool = True) -> None:
        """ok=False: úloha dobehla, ale výsledok nie je v poriadku (napr. chyba SerpAPI)."""
        def save():
            data = _read(self.name)
            data["last"] = {**self.info, "finished": time.time(), "result": result, "ok": ok}
            if (data.get("current") or {}).get("id") == self.info["id"]:
                data["current"] = None
            _write(self.name, data)
        self._safe(save)
        if self._lock:
            self._lock.close()
            self._lock = None


def start(name: str, what: str = "") -> Task:
    return Task(name, what)


def is_running(name: str) -> bool:
    for attempt in range(PROBES):
        try:
            with open(_path(name, "lock")) as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            # zámok môže na okamih držať aj táto istá kontrola v druhom workeri — preto viac pokusov
            if attempt < PROBES - 1:
                time.sleep(random.uniform(0.01, 0.04))
        except OSError:
            return False
    return True


# ── texty pre stránku ─────────────────────────────────────────────────────────

def when_text(ts: float, today: date | None = None) -> str:
    """„dnes 04:30“, „včera 04:30“, „24. 12. 04:30“."""
    t, today = datetime.fromtimestamp(ts), today or date.today()
    if t.date() == today:
        day = "dnes"
    elif t.date() == today - timedelta(days=1):
        day = "včera"
    else:
        day = f"{t.day}. {t.month}." + (f" {t.year}" if t.year != today.year else "")
    return f"{day} {t:%H:%M}"


def duration_text(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s} s" if s < 60 else f"{round(s / 60)} min" if s < 3600 else f"{s // 3600} h {s % 3600 // 60} min"


def _join(*parts: str) -> str:
    return " · ".join(p for p in parts if p)


def describe(name: str) -> dict:
    """{name, label, state: running|ok|warn|failed|none, text, detail}"""
    running = is_running(name)      # pred čítaním: úloha, ktorá medzitým skončí, už má v súbore výsledok
    data = _read(name)
    cur, last = data.get("current"), data.get("last")
    out = {"name": name, "label": TASKS[name]}
    last_text = f"{when_text(last['finished'])}: {last['result']}" if last else ""
    if running:
        cur = cur or {}
        since = f"od {when_text(cur['started']).removeprefix('dnes ')}" if cur.get("started") else ""
        return {**out, "state": "running", "text": _join(cur.get("progress") or cur.get("what", ""), since, cur.get("trigger", "")),
                "detail": f"naposledy {last_text}" if last else ""}
    if cur:
        return {**out, "state": "failed",
                "text": _join(f"{when_text(cur['started'])}: nedokončené, pozri log", cur.get("what", ""), cur.get("trigger", "")),
                "detail": f"naposledy dokončené {last_text}" if last else ""}
    if last:
        return {**out, "state": "ok" if last["ok"] else "warn", "text": last_text,
                "detail": _join(last.get("what", ""), last.get("trigger", ""), f"trvalo {duration_text(last['finished'] - last['started'])}")}
    return {**out, "state": "none", "text": "zatiaľ bez záznamu", "detail": ""}


def snapshot() -> list[dict]:
    return [describe(name) for name in TASKS]
