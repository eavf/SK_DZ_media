"""Tests for service_status.py — stav externých služieb na dashboarde. Sieť je vždy falošná."""
from __future__ import annotations

import json
import time
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import ai_fallback
import app as app_module
import service_status as ss


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    s = SimpleNamespace(serpapi_key="SECRET-SERP", deepl_api_key="", smtp_host="", smtp_port=587, smtp_user="u",
                        smtp_pass="p", notify_to="", paths=SimpleNamespace(bundle_dir=tmp_path))
    monkeypatch.setattr(ss, "get_settings", lambda: s)
    return s


def _resp(status=200, data=None):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(data or {}).encode()
    r.url = "https://example.test/?api_key=SECRET-SERP"
    return r


def _ai(content):
    return _resp(data={"choices": [{"message": {"content": content}}]})


class TestChecks:
    @pytest.mark.parametrize("left,status", [(194, "ok"), (5, "warn"), (0, "bad")])
    def test_serpapi_credit(self, cfg, monkeypatch, left, status):
        monkeypatch.setattr(ss.requests, "get", lambda *a, **k: _resp(
            data={"total_searches_left": left, "searches_per_month": 250}))
        res = ss.check_serpapi()
        assert res["status"] == status and str(left) in res["detail"]

    def test_serpapi_without_key_is_off(self, cfg):
        cfg.serpapi_key = ""
        assert ss.check_serpapi()["status"] == "off"

    def test_ai_ok_and_reasoning_disabled(self, monkeypatch):
        post = MagicMock(return_value=_ai("OK"))
        monkeypatch.setattr(ss.requests, "post", post)
        assert ss.check_ai_model("m")["status"] == "ok"
        assert post.call_args.kwargs["json"]["chat_template_kwargs"] == {"enable_thinking": False}

    def test_ai_empty_answer_is_bad(self, monkeypatch):
        monkeypatch.setattr(ss.requests, "post", lambda *a, **k: _ai(""))
        res = ss._timed_check(ss.check_ai_model, "m")
        assert res["status"] == "bad" and "prázdnu" in res["detail"]

    @pytest.mark.parametrize("code", [404, 410, 429, 503])
    def test_ai_http_error(self, monkeypatch, code):
        monkeypatch.setattr(ss.requests, "post", lambda *a, **k: _resp(code))
        res = ss._timed_check(ss.check_ai_model, "m")
        assert res["status"] == "bad" and str(code) in res["detail"]

    def test_error_text_never_contains_key(self, cfg, monkeypatch):
        def boom(*a, **k):
            raise requests.ConnectionError("https://serpapi.com/account.json?api_key=SECRET-SERP")
        monkeypatch.setattr(ss.requests, "get", boom)
        assert "SECRET" not in ss._timed_check(ss.check_serpapi)["detail"]
        monkeypatch.setattr(ss.requests, "get", lambda *a, **k: _resp(401))
        assert "SECRET" not in ss._timed_check(ss.check_serpapi)["detail"]

    def test_relay_denied_is_only_warning(self, monkeypatch):
        monkeypatch.setenv("FETCH_RELAY_PROXY", "http://10.0.0.9:8888")
        def boom(*a, **k):
            raise requests.exceptions.ProxyError("Tunnel connection failed: 403 Access denied http://10.0.0.9:8888")
        monkeypatch.setattr(ss.requests, "get", boom)
        res = ss.check_relay()
        assert res["status"] == "warn" and "10.0.0.9" not in res["detail"]

    def test_smtp_not_configured(self, cfg):
        assert ss.check_smtp()["status"] == "off"

    def test_smtp_login_only(self, cfg, monkeypatch):
        cfg.smtp_host, cfg.notify_to = "smtp.test", "x@test"
        srv = MagicMock()
        srv.docmd.return_value = (235, b"ok")
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value = srv
        monkeypatch.setattr(ss.smtplib, "SMTP", smtp)
        assert ss.check_smtp()["status"] == "ok"
        srv.send_message.assert_not_called()


class TestFallback:
    P = ai_fallback.Provider("OpenRouter", "k", "https://openrouter.ai/api/v1", ("a:free", "b:free"))

    def _net(self, monkeypatch, offered, key_status=200):
        monkeypatch.setattr(ss.requests, "get", lambda url, **k: _resp(key_status) if url.endswith("/key")
                            else _resp(data={"data": [{"id": m} for m in offered]}))

    @pytest.mark.parametrize("offered,status", [(["a:free", "b:free"], "ok"), (["b:free"], "warn"), (["x"], "bad")])
    def test_models_offered(self, monkeypatch, offered, status):
        self._net(monkeypatch, offered)
        assert ss.check_ai_fallback(self.P)["status"] == status

    def test_bad_key(self, monkeypatch):
        self._net(monkeypatch, ["a:free", "b:free"], key_status=401)
        assert ss._timed_check(partial(ss.check_ai_fallback, self.P))["status"] == "bad"

    @pytest.mark.parametrize("limit,used,status", [(75, 12, "ok"), (75, 75, "bad"), (0, 0, "off")])
    def test_daily_limit(self, monkeypatch, limit, used, status):
        self._net(monkeypatch, ["m"])
        monkeypatch.setattr(ai_fallback, "used_today", lambda p: used)
        res = ss.check_ai_fallback(ai_fallback.Provider("Groq", "k", "https://api.groq.com/openai/v1", ("m",), limit))
        assert res["status"] == status
        assert status != "ok" or "12 z 75" in res["detail"]

    def test_listed_separately(self, monkeypatch):
        def rows():
            return [(s["key"], s["name"]) for s in ss._services() if s["key"].startswith("ai_fallback")]
        assert rows() == [("ai_fallback1", "nenastavená")]
        monkeypatch.setenv("AI_FALLBACK_API_KEY", "gsk_x")
        monkeypatch.setenv("AI_FALLBACK2_API_KEY", "sk-or-y")
        assert rows() == [("ai_fallback1", "Groq"), ("ai_fallback2", "OpenRouter")]


class TestProblems:
    def _s(self, key, status):
        return {"key": key, "name": "N", "used_for": key, "status": status, "detail": "d", "since": "S"}

    def test_nothing_to_report(self):
        assert ss.problems([self._s("ai_sport", "ok"), self._s("relay", "warn"), self._s("ai_fallback1", "off")]) == []

    def test_ai_down(self):
        lines = ss.problems([self._s("ai_sport", "bad"), self._s("ai_fallback1", "ok")])
        assert len(lines) == 2 and "zastupuje" in lines[1]
        assert "nemá funkčnú zálohu" in ss.problems([self._s("ai_sport", "bad"), self._s("ai_fallback1", "off")])[1]

    def test_low_serpapi_credit(self):
        assert len(ss.problems([self._s("serpapi", "warn")])) == 1


class TestRunChecks:
    def test_same_model_checked_once(self, monkeypatch):
        check = MagicMock(return_value={"status": "ok", "detail": ""}, __name__="check_ai_model")
        monkeypatch.setattr(ss, "check_ai_model", check)
        monkeypatch.setattr(ss, "_services", lambda: [
            {"key": "a", "name": "A", "used_for": "", "model": "m"},
            {"key": "b", "name": "B", "used_for": "", "model": "m"}])
        assert [s["status"] for s in ss.run_checks()] == ["ok", "ok"]
        assert check.call_count == 1

    def test_deadline(self, monkeypatch):
        monkeypatch.setattr(ss, "CHECK_DEADLINE", 0.05)
        monkeypatch.setattr(ss, "_services", lambda: [
            {"key": "a", "name": "A", "used_for": "", "check": lambda: time.sleep(0.5)}])
        assert ss.run_checks()[0]["status"] == "bad"

    def test_unused_service_is_only_warning(self, monkeypatch):
        def failing():
            raise ss.CheckFailed("x")
        monkeypatch.setattr(ss, "_services", lambda: [
            {"key": "deepl", "name": "D", "used_for": "", "check": failing, "optional": True}])
        assert ss.run_checks()[0]["status"] == "warn"


class TestCache:
    def _svc(self, status):
        return [{"key": "a", "name": "A", "used_for": "", "status": status, "detail": ""}]

    def test_cached_then_refreshed(self, cfg, monkeypatch):
        run = MagicMock(side_effect=lambda: self._svc("ok"))
        monkeypatch.setattr(ss, "run_checks", run)
        ss.get_status()
        ss.get_status()
        ss.get_status(refresh=True)      # do MIN_REFRESH sa nekontroluje znova
        assert run.call_count == 1
        monkeypatch.setattr(ss, "MIN_REFRESH", 0)
        ss.get_status(refresh=True)
        assert run.call_count == 2

    def test_history_survives_outage(self):
        now = self._svc("bad")
        ss._merge_history(now, [{"key": "a", "status": "ok", "last_ok": "D1", "since": "D0"}], "D2")
        assert (now[0]["last_ok"], now[0]["since"]) == ("D1", "D2")
        later = self._svc("bad")
        ss._merge_history(later, now, "D3")
        assert (later[0]["last_ok"], later[0]["since"]) == ("D1", "D2")

    def test_broken_cache_is_ignored(self, cfg, monkeypatch):
        (cfg.paths.bundle_dir / "service_status.json").write_text("{nie json")
        monkeypatch.setattr(ss, "run_checks", lambda: self._svc("ok"))
        assert ss.get_status()["services"][0]["status"] == "ok"


class TestRoute:
    def test_anonymous_is_redirected_without_checks(self, monkeypatch):
        monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test")
        run = MagicMock()
        monkeypatch.setattr(ss, "run_checks", run)
        r = app_module.app.test_client().get("/services/status")
        assert r.status_code == 302 and "/login" in r.headers["Location"]
        run.assert_not_called()
