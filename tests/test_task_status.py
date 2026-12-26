"""Stav hľadania a spracovania na úvodnej stránke (task_status.py)."""
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pytest

import extract_bulk
import search_flow_news
import task_status

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(task_status, "_path", lambda name, suffix: tmp_path / f"task_{name}.{suffix}")
    monkeypatch.delenv(task_status.TRIGGER_ENV, raising=False)
    return tmp_path


def test_no_record():
    assert [t["state"] for t in task_status.snapshot()] == ["none"] * 3


def test_running_then_finished():
    task = task_status.start("extract", "sťahovanie textov")
    task.progress("článok 3 z 10")
    d = task_status.describe("extract")
    assert d["state"] == "running" and "článok 3 z 10" in d["text"] and "ručne" in d["text"]
    assert task_status.describe("search")["state"] == "none"
    task.finish("ponechaných článkov 2")
    d = task_status.describe("extract")
    assert d["state"] == "ok" and d["text"].endswith("ponechaných článkov 2") and "trvalo" in d["detail"]


def test_last_result_stays_visible_while_running():
    task_status.start("search").finish("nájdených článkov 5")
    task = task_status.start("search")
    assert "nájdených článkov 5" in task_status.describe("search")["detail"]
    task.finish("nájdených článkov 6", ok=False)
    assert task_status.describe("search")["state"] == "warn"


def test_daily_run_is_named(monkeypatch):
    monkeypatch.setenv(task_status.TRIGGER_ENV, task_status.DAILY_RUN)
    task_status.start("ingest").finish("nových článkov 1")
    assert "denný beh" in task_status.describe("ingest")["detail"]


def test_killed_process_is_failed_not_running(bundle):
    code = ("import sys, time; from pathlib import Path; import task_status as t;"
            "t._path = lambda n, s: Path(sys.argv[1]) / f'task_{n}.{s}';"
            "x = t.start('search', 'Google News'); print('ok', flush=True); time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", code, str(bundle)], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ok"
        assert task_status.describe("search")["state"] == "running"
    finally:
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
    d = task_status.describe("search")
    assert d["state"] == "failed" and "nedokončené" in d["text"]


def test_simultaneous_checks_do_not_report_running():
    task_status.start("search").finish("x")
    with ThreadPoolExecutor(8) as pool:
        assert not any(pool.map(lambda _: task_status.is_running("search"), range(200)))


def test_older_of_two_parallel_tasks_keeps_newer_running():
    first, second = task_status.start("search", "prvé"), task_status.start("search", "druhé")
    first.finish("nájdených článkov 1")
    d = task_status.describe("search")
    assert d["state"] == "running" and "druhé" in d["text"]
    second.finish("nájdených článkov 2")
    assert task_status.describe("search")["state"] == "ok"


def test_unwritable_state_does_not_stop_the_task(monkeypatch, tmp_path):
    monkeypatch.setattr(task_status, "_path", lambda name, suffix: tmp_path / "neexistuje" / f"{name}.{suffix}")
    task = task_status.start("search")
    task.progress("x")
    task.finish("y")
    assert task_status.describe("search")["state"] == "none"


def test_when_and_duration_text():
    today = date(2026, 12, 26)
    ts = lambda *a: datetime(*a).timestamp()
    assert task_status.when_text(ts(2026, 12, 26, 4, 30), today) == "dnes 04:30"
    assert task_status.when_text(ts(2026, 12, 25, 4, 30), today) == "včera 04:30"
    assert task_status.when_text(ts(2026, 12, 4, 4, 30), today) == "4. 12. 04:30"
    assert task_status.when_text(ts(2025, 12, 4, 4, 30), today) == "4. 12. 2025 04:30"
    assert [task_status.duration_text(s) for s in (5, 125, 3700)] == ["5 s", "2 min", "1 h 1 min"]


def test_result_texts():
    bundle = {"responses_clean": {"q1": {"news_results": [1, 2]}, "q3": None}, "responses_raw": {"q1": {}, "q3": None}}
    assert search_flow_news.search_result(bundle) == ("nájdených článkov 2", True)
    bundle["responses_raw"]["q1"] = {"error": "x"}
    assert search_flow_news.search_result(bundle) == ("nájdených článkov 2, dopyty s chybou 1", False)
    counts = dict.fromkeys(("ok", "soft_deleted", "commercial", "failed", "duplicate", "ai_sport", "pdf_unreadable", "bad_url"), 0)
    assert extract_bulk.extract_result(counts) == "ponechaných článkov 0"
    assert extract_bulk.extract_result({**counts, "ok": 4, "failed": 1, "ai_sport": 2}) == \
        "ponechaných článkov 4, šport, reklama a nečitateľné 2, nestiahnuté 1"
