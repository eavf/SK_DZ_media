"""Tests for ai_fallback.py — záloha pri výpadku hlavného AI modelu. Sieť je vždy falošná."""
from __future__ import annotations

import pytest
import requests

import ai_fallback as fb
import ai_relevance
import classify_ai

GOOD = '{"sport": false, "reason": "diplomacy"}'


class Net:
    """Falošné requests.post: odpovede podľa modelu — text, HTTP kód alebo výnimka."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append((url, json))
        a = self.answers[json["model"]]
        if isinstance(a, Exception):
            raise a
        r = requests.Response()
        r.status_code = a if isinstance(a, int) else 200
        r._content = b"{}" if isinstance(a, int) else __import__("json").dumps(
            {"choices": [{"message": {"content": a}}]}).encode()
        return r

    @property
    def models(self):
        return [j["model"] for _, j in self.calls]


@pytest.fixture
def net(monkeypatch):
    for k, v in {"NVIDIA_API_KEY": "nv", "NVIDIA_MODEL": "main", "AI_RELEVANCE_MODEL": "main",
                 "AI_FALLBACK_API_KEY": "sk-or-x", "AI_FALLBACK_MODELS": "b1, b2"}.items():
        monkeypatch.setenv(k, v)
    for k, v in {"_primary_failures": 0, "_skip_primary_until": 0.0, "_last_call": {}, "MIN_INTERVAL": 0,
                 "GROQ_INTERVAL": 0}.items():
        monkeypatch.setattr(fb, k, v)
    monkeypatch.setattr(classify_ai, "_consecutive_failures", 0)
    monkeypatch.setattr(ai_relevance, "_consecutive_failures", 0)

    def make(**answers):
        n = Net(answers)
        monkeypatch.setattr(requests, "post", n)
        return n
    return make


def test_primary_ok_never_calls_fallback(net):
    n = net(main=GOOD)
    assert classify_ai._call_ai("t", "c") == (False, "diplomacy")
    assert n.models == ["main"]


@pytest.mark.parametrize("failure", [404, 410, 429, 503, "", "nie json", requests.ReadTimeout("x")])
def test_any_primary_failure_uses_fallback(net, failure):
    n = net(main=failure, b1=GOOD)
    assert classify_ai._call_ai("t", "c") == (False, "diplomacy")
    assert n.models == ["main", "b1"]
    url, body = n.calls[1]
    assert url == "https://openrouter.ai/api/v1/chat/completions" and body["reasoning"] == {"effort": "low"}
    assert body["messages"] == n.calls[0][1]["messages"]       # rovnaké zadanie ako hlavný model
    assert classify_ai._consecutive_failures == 0


def test_next_fallback_model(net):
    n = net(main=404, b1=429, b2=GOOD)
    assert classify_ai._call_ai("t", "c")[0] is False
    assert n.models == ["main", "b1", "b2"]


def test_all_fail_raises_original_error(net):
    net(main=404, b1=503, b2="")
    with pytest.raises(requests.HTTPError) as e:
        classify_ai._call_ai("t", "c")
    assert e.value.response.status_code == 404


def test_rate_limit_still_stops_when_fallback_fails(net):
    net(main=429, b1=503, b2=503)
    with pytest.raises(classify_ai.ClassificationStopped):
        classify_ai._call_ai("t", "c")


def test_disabled_without_key(net, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_API_KEY", "")
    n = net(main=404)
    with pytest.raises(requests.HTTPError):
        classify_ai._call_ai("t", "c")
    assert n.models == ["main"]


def test_primary_skipped_after_repeated_failures_then_recovers(net, monkeypatch):
    n = net(main=404, b1=GOOD)
    for _ in range(3):
        classify_ai._call_ai("t", "c")
    assert n.models == ["main", "b1", "main", "b1", "b1"]
    monkeypatch.setattr(fb, "_skip_primary_until", 0.0)        # uplynulo 15 minút
    n = net(main=GOOD)
    classify_ai._call_ai("t", "c")
    assert n.models == ["main"] and fb._primary_failures == 0


def test_skipped_primary_gets_a_chance_when_fallback_fails(net, monkeypatch):
    monkeypatch.setattr(fb, "_skip_primary_until", fb.time.monotonic() + 100)
    n = net(main=GOOD, b1=503, b2=503)
    assert classify_ai._call_ai("t", "c")[0] is False
    assert n.models == ["b1", "b2", "main"]


def test_relevance_uses_fallback(net):
    n = net(main=404, b1='{"relevant": true, "confidence": 80, "reason": "visit"}')
    row = {"title": "t", "snippet": "s", "text": "Slovaquie", "domain": "aps.dz"}
    assert ai_relevance._assess_counted(row) == (True, 80, "visit")
    assert n.models == ["main", "b1"]


class TestProviders:
    def test_recognised_by_key_in_order(self, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK_API_KEY", "gsk_x")
        monkeypatch.setenv("AI_FALLBACK2_API_KEY", "sk-or-y")
        groq, router = fb.providers()
        assert (groq.name, groq.base_url, groq.models[0]) == ("Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b")
        assert router.name == "OpenRouter" and router.models[0].endswith(":free")

    def test_only_second_configured(self, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK2_API_KEY", "sk-or-y")
        assert [p.name for p in fb.providers()] == ["OpenRouter"]

    def test_unknown_key_needs_url_and_models(self, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK_API_KEY", "abc")
        assert fb.providers() == []         # kľúč sa nikam nepošle
        monkeypatch.setenv("AI_FALLBACK_BASE_URL", "https://api.example.test/v1/")
        monkeypatch.setenv("AI_FALLBACK_MODELS", "m1")
        assert fb.providers()[0].name == "api.example.test"


def test_second_provider_after_first_fails(net, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_API_KEY", "gsk_x")
    monkeypatch.setenv("AI_FALLBACK2_API_KEY", "sk-or-y")
    monkeypatch.setenv("AI_FALLBACK2_MODELS", "r1")
    n = net(main=404, b1=503, b2=503, r1=GOOD)
    assert classify_ai._call_ai("t", "c")[0] is False
    assert [u.split("/")[2] for u, _ in n.calls[1:]] == ["api.groq.com", "api.groq.com", "openrouter.ai"]


@pytest.mark.parametrize("key,retry_after,posts", [("gsk_x", "4", 2), ("gsk_x", "900", 1), ("gsk_x", None, 1), ("sk-or-x", "4", 1)])
def test_waits_once_on_own_rate_limit(net, monkeypatch, key, retry_after, posts):
    monkeypatch.setenv("AI_FALLBACK_API_KEY", key)
    monkeypatch.setenv("AI_FALLBACK_MODELS", "b1")
    slept, calls = [], []
    monkeypatch.setattr(fb.time, "sleep", slept.append)

    def post(url, **k):
        calls.append(url)
        r = requests.Response()
        r.status_code = 429
        if retry_after:
            r.headers["Retry-After"] = retry_after
        return r
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(requests.HTTPError):
        fb.ask_fallback([], lambda a: a)
    assert len(calls) == posts and slept == ([4.0] if posts == 2 else [])


class TestDailyLimit:
    @pytest.fixture
    def groq(self, net, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK_API_KEY", "gsk_x")
        return net

    def test_groq_default_is_75_openrouter_unlimited(self, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK_API_KEY", "gsk_x")
        monkeypatch.setenv("AI_FALLBACK2_API_KEY", "sk-or-y")
        assert [p.daily_limit for p in fb.providers()] == [75, None]
        monkeypatch.setenv("AI_FALLBACK_DAILY_LIMIT", "nezmysel")
        assert fb.providers()[0].daily_limit == 75

    def test_never_more_than_75_requests(self, groq):
        n = groq(b1=503, b2=GOOD)           # každá otázka stojí 2 dotazy: počítajú sa oba modely aj zlyhania
        for _ in range(60):
            try:
                fb.ask_fallback([], classify_ai._parse_answer)
            except fb.DailyLimitReached:
                pass
        assert len(n.calls) == 75 and fb.used_today(fb.providers()[0]) == 75

    def test_next_provider_takes_over(self, groq, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK_DAILY_LIMIT", "1")
        monkeypatch.setenv("AI_FALLBACK2_API_KEY", "sk-or-y")
        monkeypatch.setenv("AI_FALLBACK2_MODELS", "r1")
        n = groq(b1=GOOD, b2=GOOD, r1=GOOD)
        for _ in range(3):
            fb.ask_fallback([], classify_ai._parse_answer)
        assert n.models == ["b1", "r1", "r1"]

    def test_retry_is_counted(self, groq, monkeypatch):
        monkeypatch.setattr(fb.time, "sleep", lambda s: None)
        r = requests.Response()
        r.status_code = 429
        r.headers["Retry-After"] = "1"
        monkeypatch.setattr(requests, "post", lambda *a, **k: r)
        with pytest.raises(requests.HTTPError):
            fb._ask(fb.providers()[0], "b1", [])
        assert fb.used_today(fb.providers()[0]) == 2

    def test_window_is_24_hours(self, groq, monkeypatch):
        monkeypatch.setenv("AI_FALLBACK_DAILY_LIMIT", "1")
        p, now = fb.providers()[0], fb.time.time()
        fb._reserve(p)
        monkeypatch.setattr(fb.time, "time", lambda: now + 23 * 3600)
        with pytest.raises(fb.DailyLimitReached):
            fb._reserve(p)
        monkeypatch.setattr(fb.time, "time", lambda: now + 24 * 3600 + 60)
        fb._reserve(p)

    def test_parallel_reservations(self, groq):
        from concurrent.futures import ThreadPoolExecutor
        p = fb.providers()[0]

        def reserve(_):
            try:
                fb._reserve(p)
                return 1
            except fb.DailyLimitReached:
                return 0
        with ThreadPoolExecutor(16) as pool:
            assert sum(pool.map(reserve, range(200))) == 75

    @pytest.mark.parametrize("content", ["{poskoden", "[]", '{"Groq": "x"}'])
    def test_broken_counter_blocks_instead_of_exceeding(self, groq, content):
        fb._usage_path().write_text(content)
        n = groq(b1=GOOD, b2=GOOD)
        with pytest.raises(fb.DailyLimitReached):
            fb.ask_fallback([], classify_ai._parse_answer)
        assert n.calls == []

    def test_unwritable_counter_sends_nothing(self, groq, monkeypatch, tmp_path):
        monkeypatch.setattr(fb, "_usage_path", lambda: tmp_path / "neexistuje" / "x.json")
        n = groq(b1=GOOD, b2=GOOD)
        with pytest.raises(OSError):
            fb.ask_fallback([], classify_ai._parse_answer)
        assert n.calls == []


def test_groq_calls_are_spaced_by_its_minute_limits(net, monkeypatch):
    """Groq: 10 dotazov a 8000 tokenov za minútu — dlhší rozostup ako pri iných, spoločný pre oba modely."""
    monkeypatch.setattr(fb, "GROQ_INTERVAL", 10)
    now, slept = [100.0], []

    def sleep(s):
        slept.append(round(s, 1))
        now[0] += s
    monkeypatch.setattr(fb.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(fb.time, "sleep", sleep)
    net(m1=GOOD, m2=GOOD)
    groq = fb.Provider("Groq", "gsk_x", "https://api.groq.com/openai/v1", ("m1", "m2"))
    other = fb.Provider("X", "k", "https://x.example/v1", ("m1",))
    for provider, model in ((groq, "m1"), (groq, "m2"), (other, "m1"), (other, "m1")):
        fb._ask(provider, model, [])
        now[0] += 1
    assert slept == [9.0]
