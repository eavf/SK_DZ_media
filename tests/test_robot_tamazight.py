"""Kontrola robotov nie je text článku; tamazight posudzuje AI podľa francúzskeho prekladu."""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

import classify_ai
import extract_articles_reworked as ex
import extract_bulk

ROBOT = """<html><head><title>Bots verification</title></head><body><form id="lsrecaptcha-form"></form>
<p>Verifying that you are not a robot...</p></body></html>"""


def test_robot_page_is_fetch_error(monkeypatch):
    monkeypatch.setattr(ex, "resolve_and_fetch", lambda url: (url, 200, ROBOT, "text/html", b""))
    r = ex.extract_candidate(ex.CandidateArticle(url="https://x.dz/a", title="الجزائر وسلوفاكيا"))
    assert (r.extraction_ok, r.fetch_error, r.content_text) == (False, "ROBOT_CHECK", None)


def test_normal_page_is_not_robot():
    assert not ex.is_robot_check("<meta name='robots' content='index'><p>Le robot slovaque arrive à Alger</p>")
    assert not ex.is_robot_check(None)


def test_robot_check_is_retried():
    assert "'ROBOT_CHECK'" in extract_bulk.TRANSIENT_ERROR_SQL


def _engine(monkeypatch, module, row):
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.fetchone.return_value = row

    @contextmanager
    def begin():
        yield conn
    monkeypatch.setattr(module, "get_db_engine", lambda: MagicMock(begin=begin))
    return conn


ROW = {"relevance": None, "ai_checked_at": None, "language": "ar", "lang_detected": "ber",
       "title_fr": "Chaïb préside le comité", "content_text_fr": "Le comité algéro-slovaque"}


@pytest.fixture
def ai(monkeypatch):
    calls = []
    monkeypatch.setattr(classify_ai, "is_enabled", lambda: True)
    monkeypatch.setattr(classify_ai, "_call_ai", lambda t, c: calls.append((t, c)) or (False, ""))
    return calls


def test_tamazight_judged_by_translation(monkeypatch, ai):
    _engine(monkeypatch, classify_ai, ROW)
    assert classify_ai.classify_and_mark(1, "يسلوي شايب", "originál") == "other"
    assert ai == [("Chaïb préside le comité", "Le comité algéro-slovaque")]


def test_tamazight_without_translation_waits(monkeypatch, ai):
    _engine(monkeypatch, classify_ai, {**ROW, "content_text_fr": None})
    assert classify_ai.classify_and_mark(1, "يسلوي شايب", "originál") is None and ai == []


def test_other_languages_unchanged(monkeypatch, ai):
    _engine(monkeypatch, classify_ai, {**ROW, "lang_detected": "ar"})
    classify_ai.classify_and_mark(1, "عنوان", "نص")
    assert ai == [("عنوان", "نص")]


@pytest.mark.parametrize("lang,order", [("ber", ["preklad", "šport"]), ("ar", ["šport", "preklad"])])
def test_bulk_translates_tamazight_before_ai(monkeypatch, lang, order):
    steps = []
    row = {"id": 1, "fetch_url": "https://aps.dz/a", "title": "t", "snippet": None, "language": "ar", "relevance": None}
    _engine(monkeypatch, extract_bulk, None)
    result = MagicMock(extraction_ok=True, lang_detected=lang, content_text="x")
    for name, value in {
        "init_cli": lambda *a: None, "fetch_pending": lambda c, n: [row], "extract_candidate": lambda c: result,
        "save_result": lambda *a: "ok", "mark_content_duplicate": lambda *a: None, "assign_many": lambda *a: None,
        "classify_and_mark": lambda *a: steps.append("šport"), "assess_and_save": lambda *a: None,
        "translate_after_extraction": lambda *a: steps.append("preklad") or True,
        "classify_pending": lambda limit: {"sport": 0}, "classify_without_text": lambda: {"sport": 0},
        "assess_pending": lambda limit: {"relevant": 0, "irrelevant": 0},
        "translate_missing_titles": lambda *a: 0, "translate_pending_tamazight": lambda: 0,
    }.items():
        monkeypatch.setattr(extract_bulk, name, value)
    monkeypatch.setattr(extract_bulk.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["extract_bulk.py"])
    extract_bulk.main()
    assert steps == order
