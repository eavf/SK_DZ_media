"""
Tests for classify_ai.py — AI response parsing and enable switch.
HTTP calls to NVIDIA API are mocked; DB functions are not tested here.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import classify_ai
from classify_ai import ApiUnavailable, ClassificationStopped, RateLimited, _call_ai, classify_sport, is_enabled


def _mock_response(monkeypatch, status=200, content=""):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = {"choices": [{"message": {"content": content}}]}
    if status >= 400:
        resp.raise_for_status.side_effect = Exception(f"HTTP {status}")
    post = MagicMock(return_value=resp)
    monkeypatch.setattr(classify_ai.requests, "post", post)
    return post


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    monkeypatch.setenv("AI_CLASSIFY_ENABLED", "1")
    monkeypatch.setattr(classify_ai, "_consecutive_failures", 0)


class TestIsEnabled:
    def test_enabled_with_key(self):
        assert is_enabled() is True

    def test_disabled_without_key(self, monkeypatch):
        monkeypatch.setenv("NVIDIA_API_KEY", "")
        assert is_enabled() is False

    def test_disabled_by_flag(self, monkeypatch):
        monkeypatch.setenv("AI_CLASSIFY_ENABLED", "0")
        assert is_enabled() is False


class TestClassifySport:
    def test_sport_true(self, monkeypatch):
        _mock_response(monkeypatch, content='{"sport": true, "reason": "football match report"}')
        assert classify_sport("Algérie - Slovaquie 2-1", "Match amical...") == (True, "football match report")

    def test_sport_false(self, monkeypatch):
        _mock_response(monkeypatch, content='{"sport": false, "reason": "diplomatic visit"}')
        assert classify_sport("Visite du ministre", "...") == (False, "diplomatic visit")

    def test_json_wrapped_in_text(self, monkeypatch):
        _mock_response(monkeypatch, content='Here is the answer:\n```json\n{"sport": false, "reason": "economy"}\n```')
        assert classify_sport("t", "c") == (False, "economy")

    def test_no_json_raises(self, monkeypatch):
        _mock_response(monkeypatch, content="I think it is sport.")
        with pytest.raises(ValueError):
            classify_sport("t", "c")

    def test_non_bool_raises(self, monkeypatch):
        _mock_response(monkeypatch, content='{"sport": "yes"}')
        with pytest.raises(ValueError):
            classify_sport("t", "c")

    def test_rate_limited(self, monkeypatch):
        _mock_response(monkeypatch, status=429)
        with pytest.raises(RateLimited):
            classify_sport("t", "c")

    def test_text_is_truncated(self, monkeypatch):
        post = _mock_response(monkeypatch, content='{"sport": false, "reason": ""}')
        classify_sport("t", "x" * 10_000)
        user_msg = post.call_args.kwargs["json"]["messages"][1]["content"]
        assert len(user_msg) < classify_ai.MAX_TEXT_CHARS + 100

    def test_reasoning_is_disabled(self, monkeypatch):
        # reasoning model by inak minul max_tokens na premýšľanie a vrátil prázdnu odpoveď
        post = _mock_response(monkeypatch, content='{"sport": false, "reason": ""}')
        classify_sport("t", "c")
        assert post.call_args.kwargs["json"]["chat_template_kwargs"] == {"enable_thinking": False}


class TestConsecutiveFailures:
    def test_stops_after_max_failures(self, monkeypatch):
        _mock_response(monkeypatch, status=500)
        for _ in range(classify_ai.MAX_CONSECUTIVE_FAILURES - 1):
            with pytest.raises(Exception) as exc:
                _call_ai("t", "c")
            assert not isinstance(exc.value, ClassificationStopped)
        with pytest.raises(ApiUnavailable):
            _call_ai("t", "c")

    def test_success_resets_counter(self, monkeypatch):
        _mock_response(monkeypatch, status=500)
        for _ in range(classify_ai.MAX_CONSECUTIVE_FAILURES - 1):
            with pytest.raises(Exception):
                _call_ai("t", "c")
        _mock_response(monkeypatch, content='{"sport": false, "reason": ""}')
        assert _call_ai("t", "c") == (False, "")
        assert classify_ai._consecutive_failures == 0

    def test_rate_limit_is_classification_stopped(self, monkeypatch):
        _mock_response(monkeypatch, status=429)
        with pytest.raises(ClassificationStopped):
            _call_ai("t", "c")


def _row(id_, title, url="https://www.elmoudjahid.dz/fr/actualite/x-1", **kw):
    return {"id": id_, "title": title, "title_fr": None, "snippet": None, "snippet_fr": None, "url": url, **kw}


class TestWithoutText:
    """Články, ktoré sa nepodarilo stiahnuť: šport podľa titulku a URL."""

    @pytest.fixture
    def run(self, monkeypatch):
        def _run(rows, answer=(True, "badminton"), **kw):
            conn = MagicMock()
            conn.execute.return_value.mappings.return_value.fetchall.return_value = rows
            engine = MagicMock()
            engine.begin.return_value.__enter__.return_value = conn
            ai = MagicMock(side_effect=answer) if isinstance(answer, (list, Exception)) else MagicMock(return_value=answer)
            monkeypatch.setattr(classify_ai, "get_db_engine", lambda: engine)
            monkeypatch.setattr(classify_ai, "_call_ai", ai)
            monkeypatch.setattr(classify_ai, "_delay", lambda: 0)
            counts = classify_ai.classify_without_text(**kw)
            return counts, ai, [(str(c.args[0]), c.args[1]) for c in conn.execute.call_args_list[1:]]
        return _run

    def test_sport_deleted_with_note(self, run):
        url = "https://www.elmoudjahid.dz/fr/sports/badminton-263180"
        counts, ai, updates = run([_row(1, "Badminton — Algeria International", url)])
        assert counts == {"sport": 1, "other": 0, "failed": 0}
        assert url in ai.call_args.args[1]
        sql, params = updates[0]
        assert "deleted_at = NOW()" in sql and "relevance IS NULL" in sql
        assert params == {"id": 1, "note": "auto: sport (AI, bez textu) – badminton"}

    def test_other_waits_for_text(self, run):
        # ai_checked_at ostáva NULL → po neskoršom stiahnutí článok posúdi classify_and_mark podľa textu
        _, _, updates = run([_row(1, "Taux de participation aux APC")], (False, "elections"))
        assert "ai_label = 'other'" in updates[0][0] and "ai_checked_at" not in updates[0][0]

    def test_slovakia_in_title_or_snippet_is_skipped(self, run):
        _, ai, updates = run([_row(1, "Football : Algérie - Slovaquie"), _row(2, "Football", snippet="match à Bratislava")])
        assert not ai.called and not updates

    def test_skipped_articles_do_not_use_up_limit(self, run):
        counts, _, _ = run([_row(2, "Algérie - Slovaquie"), _row(1, "Classement FIFA")], limit=1)
        assert counts["sport"] == 1

    def test_dry_run_writes_nothing(self, run):
        counts, _, updates = run([_row(1, "Classement FIFA")], apply=False)
        assert counts["sport"] == 1 and not updates

    def test_api_failure_changes_nothing(self, run):
        counts, _, updates = run([_row(1, "a"), _row(2, "b"), _row(3, "c")], [ValueError("x"), RateLimited("429")])
        assert counts == {"sport": 0, "other": 0, "failed": 2} and not updates

    def test_google_redirect_url_not_sent(self):
        assert "URL:" not in classify_ai._content_without_text(_row(1, "t", "https://www.google.com/goto?url=abc"))
