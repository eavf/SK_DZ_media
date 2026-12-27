"""
Tests for pure helper functions in extract_articles_reworked.py.
Network calls (resolve_and_fetch) and trafilatura are not tested here.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from extract_articles_reworked import (
    CandidateArticle,
    canonicalize_url,
    dedupe_candidates,
    domain_root,
    extract_candidates_from_doc,
    find_topic_matches,
    is_js_shell,
    parse_dt,
    sha256_hex,
)


# ── sha256_hex ────────────────────────────────────────────────────────────────

class TestSha256Hex:
    def test_known_hash(self):
        import hashlib
        expected = hashlib.sha256(b"hello").hexdigest()
        assert sha256_hex("hello") == expected

    def test_empty_string(self):
        import hashlib
        assert sha256_hex("") == hashlib.sha256(b"").hexdigest()

    def test_different_inputs_differ(self):
        assert sha256_hex("a") != sha256_hex("b")

    def test_returns_hex_string(self):
        h = sha256_hex("test")
        assert isinstance(h, str)
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)


# ── domain_root ───────────────────────────────────────────────────────────────

class TestDomainRoot:
    def test_strips_www(self):
        assert domain_root("www.example.com") == "example.com"

    def test_plain_domain(self):
        assert domain_root("example.com") == "example.com"

    def test_subdomain(self):
        assert domain_root("news.bbc.co.uk") == "co.uk"

    def test_two_part_domain(self):
        assert domain_root("aps.dz") == "aps.dz"

    def test_empty_string(self):
        assert domain_root("") == ""

    def test_single_label(self):
        assert domain_root("localhost") == "localhost"

    def test_uppercased_input(self):
        assert domain_root("WWW.Example.COM") == "example.com"


# ── canonicalize_url ──────────────────────────────────────────────────────────

class TestCanonicalizeUrl:
    def test_strips_www(self):
        # root path "/" is preserved; only non-root trailing slashes are stripped
        assert canonicalize_url("https://www.example.com/") == "https://example.com/"

    def test_removes_utm_params(self):
        url = "https://example.com/article?utm_source=twitter&utm_medium=social"
        assert "utm_source" not in canonicalize_url(url)
        assert "utm_medium" not in canonicalize_url(url)

    def test_keeps_non_tracking_params(self):
        url = "https://example.com/search?q=slovakia&page=2"
        canon = canonicalize_url(url)
        assert "q=slovakia" in canon
        assert "page=2" in canon

    def test_sorts_query_params(self):
        url1 = "https://example.com/?b=2&a=1"
        url2 = "https://example.com/?a=1&b=2"
        assert canonicalize_url(url1) == canonicalize_url(url2)

    def test_strips_trailing_slash(self):
        assert canonicalize_url("https://example.com/path/") == "https://example.com/path"

    def test_root_slash_kept(self):
        # Root "/" is not stripped — only non-root trailing slashes are
        result = canonicalize_url("https://example.com/")
        assert result == "https://example.com/"

    def test_empty_string_returns_empty(self):
        assert canonicalize_url("") == ""

    def test_http_becomes_https(self):
        # http a https verzia toho istého článku musia mať rovnaký url_hash
        assert canonicalize_url("http://news.radioalgerie.dz/ar/node/93990") == \
            canonicalize_url("https://news.radioalgerie.dz/ar/node/93990")

    def test_http_www_same_as_https(self):
        assert canonicalize_url("http://www.entv.dz/ar/news/x") == "https://entv.dz/ar/news/x"

    def test_lowercases_scheme_and_host(self):
        result = canonicalize_url("HTTPS://EXAMPLE.COM/Path")
        assert result.startswith("https://example.com")

    def test_drops_fbclid(self):
        url = "https://example.com/a?fbclid=abc123"
        assert "fbclid" not in canonicalize_url(url)

    def test_fragment_stripped(self):
        url = "https://example.com/page#section"
        assert "#section" not in canonicalize_url(url)


# ── parse_dt ──────────────────────────────────────────────────────────────────

class TestParseDt:
    def test_none_returns_none(self):
        assert parse_dt(None) is None

    def test_empty_string_returns_none(self):
        assert parse_dt("") is None

    def test_iso_date_string(self):
        result = parse_dt("2024-01-15")
        assert result is not None
        assert "2024-01-15" in result

    def test_iso_datetime_with_z(self):
        result = parse_dt("2024-01-15T12:30:00Z")
        assert result is not None
        assert "2024-01-15" in result

    def test_datetime_object_with_tz(self):
        dt = datetime(2024, 6, 1, 10, 0, tzinfo=timezone.utc)
        result = parse_dt(dt)
        assert result is not None
        assert "2024-06-01" in result

    def test_datetime_object_naive_gets_utc(self):
        dt = datetime(2024, 6, 1, 10, 0)
        result = parse_dt(dt)
        assert result is not None
        assert "+00:00" in result

    def test_unparseable_returns_original_string(self):
        result = parse_dt("not-a-date")
        assert result == "not-a-date"


# ── is_js_shell ───────────────────────────────────────────────────────────────

class TestIsJsShell:
    def test_detects_root_div_with_bundle(self):
        html = '<html><div id="root"></div><script src="/bundles/v1/views/latest/main.js"></script></html>'
        assert is_js_shell(html) is True

    def test_detects_ssr_markers(self):
        html = '<html data-ssr-entry="1"><div ssr-service-entry="app"></div></html>'
        assert is_js_shell(html) is True

    def test_normal_html_is_not_shell(self):
        html = "<html><body><h1>Normal article</h1><p>Content here.</p></body></html>"
        assert is_js_shell(html) is False

    def test_empty_html(self):
        assert is_js_shell("") is False

    def test_none_html(self):
        assert is_js_shell(None) is False


# ── find_topic_matches ────────────────────────────────────────────────────────

class TestFindTopicMatches:
    KEYWORDS = {
        "diplomacy": ["Slovakia", "Bratislava", "ambassador"],
        "economy": ["trade", "export", "GDP"],
    }

    def test_single_topic_match(self):
        topics, kws = find_topic_matches("Slovakia signs new trade deal", self.KEYWORDS)
        assert "diplomacy" in topics
        assert "Slovakia" in kws["diplomacy"]

    def test_multiple_topics_matched(self):
        text = "Bratislava trade mission boosts exports"
        topics, kws = find_topic_matches(text, self.KEYWORDS)
        assert "diplomacy" in topics
        assert "economy" in topics

    def test_no_match(self):
        topics, kws = find_topic_matches("Weather forecast for tomorrow", self.KEYWORDS)
        assert topics == []
        assert kws == {}

    def test_case_insensitive(self):
        topics, _ = find_topic_matches("SLOVAKIA relations with Algeria", self.KEYWORDS)
        assert "diplomacy" in topics

    def test_empty_text(self):
        topics, kws = find_topic_matches("", self.KEYWORDS)
        assert topics == []

    def test_empty_keywords_dict(self):
        topics, kws = find_topic_matches("Slovakia", {})
        assert topics == []

    def test_duplicate_keywords_deduplicated(self):
        # "Slovakia" appears twice in the text, should only appear once in hits
        _, kws = find_topic_matches("Slovakia Slovakia Slovakia", self.KEYWORDS)
        assert kws.get("diplomacy", []).count("Slovakia") == 1


# ── extract_candidates_from_doc ───────────────────────────────────────────────

class TestExtractCandidatesFromDoc:
    def _path(self):
        return Path("test_bundle.json")

    def test_top_level_news_results(self):
        doc = {
            "news_results": [
                {"link": "https://aps.dz/article1", "title": "Title 1"},
                {"link": "https://tsa-algerie.com/article2", "title": "Title 2"},
            ]
        }
        candidates = extract_candidates_from_doc(doc, self._path())
        assert len(candidates) == 2
        urls = {c.url for c in candidates}
        assert "https://aps.dz/article1" in urls

    def test_responses_raw_structure(self):
        doc = {
            "queries": {"q1": "Slovakia site:.dz"},
            "responses_raw": {
                "q1": {
                    "news_results": [
                        {"link": "https://aps.dz/story", "title": "Story"},
                    ]
                }
            },
        }
        candidates = extract_candidates_from_doc(doc, self._path())
        assert len(candidates) == 1
        assert candidates[0].query_key == "q1"
        assert candidates[0].query_text == "Slovakia site:.dz"

    def test_responses_clean_structure(self):
        doc = {
            "responses_clean": {
                "q2": {
                    "news_results": [
                        {"link": "https://elwatan.com/news", "title": "News"},
                    ]
                }
            }
        }
        candidates = extract_candidates_from_doc(doc, self._path())
        assert len(candidates) == 1
        assert candidates[0].origin_path == "responses_clean.q2.news_results"

    def test_skips_items_without_url(self):
        doc = {"news_results": [{"title": "No URL here"}]}
        candidates = extract_candidates_from_doc(doc, self._path())
        assert candidates == []

    def test_url_field_alternative(self):
        doc = {"news_results": [{"url": "https://example.com/page", "title": "Alt URL"}]}
        candidates = extract_candidates_from_doc(doc, self._path())
        assert len(candidates) == 1
        assert candidates[0].url == "https://example.com/page"

    def test_non_dict_returns_empty(self):
        assert extract_candidates_from_doc([], self._path()) == []
        assert extract_candidates_from_doc(None, self._path()) == []


# ── dedupe_candidates ─────────────────────────────────────────────────────────

class TestDedupeCandiates:
    def _make(self, url: str) -> CandidateArticle:
        return CandidateArticle(url=url, title="Title")

    def test_deduplicates_same_url(self):
        url = "https://aps.dz/article"
        items = [self._make(url), self._make(url)]
        result = dedupe_candidates(items)
        assert len(result) == 1

    def test_deduplicates_by_canonical_form(self):
        # www vs no-www and trailing slash
        a = self._make("https://www.aps.dz/article/")
        b = self._make("https://aps.dz/article")
        result = dedupe_candidates([a, b])
        assert len(result) == 1

    def test_deduplicates_utm_variants(self):
        a = self._make("https://aps.dz/art?utm_source=fb")
        b = self._make("https://aps.dz/art?utm_medium=email")
        result = dedupe_candidates([a, b])
        assert len(result) == 1

    def test_different_urls_kept(self):
        items = [
            self._make("https://aps.dz/art1"),
            self._make("https://aps.dz/art2"),
        ]
        result = dedupe_candidates(items)
        assert len(result) == 2

    def test_skips_empty_url(self):
        items = [self._make(""), self._make("https://aps.dz/valid")]
        result = dedupe_candidates(items)
        assert len(result) == 1
        assert result[0].url == "https://aps.dz/valid"


class TestImpersonatedFallback:
    """resolve_and_fetch: pri 403 skúsi curl_cffi (odtlačok Chrome)."""

    def _requests_resp(self, status, url="https://site.dz/a"):
        from unittest.mock import MagicMock
        import requests
        r = MagicMock()
        r.status_code, r.url, r.text, r.content = status, url, "<html/>", b"<html/>"
        r.headers = {"Content-Type": "text/html"}
        if status >= 400:
            r.raise_for_status.side_effect = requests.HTTPError(f"{status} Client Error", response=r)
        return r

    def _cffi_resp(self, status, url="https://site.dz/a"):
        from unittest.mock import MagicMock
        r = MagicMock()
        r.status_code, r.url, r.reason, r.text, r.content = status, url, "Forbidden", "<html>ok</html>", b"x"
        r.headers = {"Content-Type": "text/html"}
        return r

    def _patch(self, monkeypatch, req_status, cffi):
        from unittest.mock import MagicMock
        import extract_articles_reworked as ear
        sess = MagicMock()
        sess.get.return_value = self._requests_resp(req_status)
        monkeypatch.setattr(ear.requests, "Session", MagicMock(return_value=sess))
        fake_cffi = MagicMock()
        if isinstance(cffi, Exception):
            fake_cffi.get.side_effect = cffi
        else:
            fake_cffi.get.return_value = cffi
        monkeypatch.setattr(ear, "cffi_requests", fake_cffi)
        return fake_cffi

    def test_403_falls_back_to_curl_cffi(self, monkeypatch):
        from extract_articles_reworked import resolve_and_fetch
        cffi = self._patch(monkeypatch, 403, self._cffi_resp(200))
        url, status, html, _, _ = resolve_and_fetch("https://site.dz/a")
        assert status == 200 and html == "<html>ok</html>"
        assert cffi.get.call_args.kwargs["impersonate"] == "chrome"

    def test_fallback_error_is_requests_httperror(self, monkeypatch):
        import pytest, requests
        from extract_articles_reworked import resolve_and_fetch
        self._patch(monkeypatch, 403, self._cffi_resp(403))
        with pytest.raises(requests.HTTPError) as e:
            resolve_and_fetch("https://site.dz/a")
        assert e.value.response.status_code == 403
        assert "for url: https://site.dz/a" in str(e.value)

    def test_fallback_exception_keeps_original_403(self, monkeypatch):
        import pytest, requests
        from extract_articles_reworked import resolve_and_fetch
        self._patch(monkeypatch, 403, RuntimeError("curl failed"))
        with pytest.raises(requests.HTTPError):
            resolve_and_fetch("https://site.dz/a")

    def test_no_fallback_for_other_status(self, monkeypatch):
        import pytest, requests
        from extract_articles_reworked import resolve_and_fetch
        cffi = self._patch(monkeypatch, 404, self._cffi_resp(200))
        with pytest.raises(requests.HTTPError):
            resolve_and_fetch("https://site.dz/a")
        cffi.get.assert_not_called()

    def test_ok_without_fallback(self, monkeypatch):
        from extract_articles_reworked import resolve_and_fetch
        cffi = self._patch(monkeypatch, 200, self._cffi_resp(200))
        assert resolve_and_fetch("https://site.dz/a")[1] == 200
        cffi.get.assert_not_called()


# ── DSpace 7 (univerzitné repozitáre) ─────────────────────────────────────────

class TestDspace:
    SHELL = '<!DOCTYPE html><html><head><meta charset="UTF-8"><base href="/"><title>DSpace</title></head><body><ds-app></ds-app></body></html>'

    def test_shell_detected(self):
        from extract_articles_reworked import is_dspace_shell
        assert is_dspace_shell(self.SHELL)

    def test_normal_page_not_shell(self):
        from extract_articles_reworked import is_dspace_shell
        assert not is_dspace_shell("<html><title>DSpace</title>" + "x" * 6000 + "</html>")
        assert not is_dspace_shell("<html><title>El Watan</title></html>")

    def test_bitstream_download_url(self):
        from extract_articles_reworked import dspace_content_url
        url = "https://dspace.univ-tiaret.dz/bitstreams/c5402fb7-f7e9-45e3-a20e-961dbf31cf38/download"
        assert dspace_content_url(url) == (
            "https://dspace.univ-tiaret.dz/server/api/core/bitstreams/c5402fb7-f7e9-45e3-a20e-961dbf31cf38/content")

    def test_handle_url_uses_rest_search(self, monkeypatch):
        import extract_articles_reworked as ear
        calls = {}

        class Resp:
            def raise_for_status(self): pass
            def json(self): return {"_links": {"content": {"href": "https://x.dz/server/api/core/bitstreams/u/content"}}}

        def fake_get(url, params=None, **kw):
            calls.update(url=url, params=params)
            return Resp()

        monkeypatch.setattr(ear.requests, "get", fake_get)
        url = "https://dspace.univ-chlef.dz/bitstream/handle/123456789/2095/a.pdf?sequence=2&isAllowed=y"
        assert ear.dspace_content_url(url) == "https://x.dz/server/api/core/bitstreams/u/content"
        assert calls["url"] == "https://dspace.univ-chlef.dz/server/api/core/bitstreams/search/byItemHandle"
        assert calls["params"] == {"handle": "123456789/2095", "sequence": "2"}

    def test_other_url_none(self):
        from extract_articles_reworked import dspace_content_url
        assert dspace_content_url("https://www.elwatan.dz/article/123") is None


class TestFindBadPathMarker:
    def test_marker_found(self):
        from extract_articles_reworked import find_bad_path_marker
        assert find_bad_path_marker("https://www.aps.dz/tag/politique") == "/tag/"

    def test_case_insensitive_and_canonical(self):
        from extract_articles_reworked import find_bad_path_marker
        assert find_bad_path_marker("http://WWW.APS.DZ/Search?q=x&utm_source=y") == "/search"

    def test_none_and_clean(self):
        from extract_articles_reworked import find_bad_path_marker
        assert find_bad_path_marker(None) is None
        assert find_bad_path_marker("https://www.aps.dz/politique/article-1") is None

    def test_category_listing_in_shipped_config(self, monkeypatch):
        """Výpis rubriky nie je článok (#4887 algeriemaintenant.dz, 12/2026); číta sa skutočný url_cleanup.json."""
        import json
        from pathlib import Path
        import extract_articles_reworked as ear
        cfg = json.loads((Path(__file__).parent.parent / "config" / "url_cleanup.json").read_text(encoding="utf-8"))
        monkeypatch.setattr(ear.s, "bad_path_markers", set(cfg["bad_path_markers"]))
        for url in ("https://algeriemaintenant.dz/category/%D8%A3%D8%AE%D8%A8%D8%A7%D8%B1/",
                    "https://al24news.dz/en/category/diplomacy/"):
            assert ear.find_bad_path_marker(url) == "/category/"
        # skutočné články s podobnou adresou ostávajú
        for url in ("https://ahwal.sa/archives/255880", "https://site.dz/2026/09/category-5-storm/"):
            assert ear.find_bad_path_marker(url) is None


class TestFitCanonical:
    def test_long_url_truncated_hash_from_full(self):
        from extract_articles_reworked import URL_CANONICAL_MAX, canonicalize_url, fit_canonical, sha256_hex
        canon = canonicalize_url("https://www.google.com/goto?url=CAES" + "x" * 1400)
        assert len(fit_canonical(canon)) == URL_CANONICAL_MAX
        assert sha256_hex(canon) != sha256_hex(fit_canonical(canon))  # hash sa počíta z neskrátenej

    def test_short_and_none_unchanged(self):
        from extract_articles_reworked import fit_canonical
        assert fit_canonical("https://aps.dz/a") == "https://aps.dz/a"
        assert fit_canonical(None) is None


class TestCommercialCheck:
    """Komerčné slová sa hľadajú len v titulku a snippete, nie v celom texte článku."""

    def _run(self, monkeypatch, title, body):
        import extract_articles_reworked as ear
        from extract_articles_reworked import CandidateArticle
        monkeypatch.setattr(ear.s, "title_bad_words", {"prix", "offre"}, raising=False)
        monkeypatch.setattr(ear, "resolve_and_fetch",
                            lambda url, timeout=None: (url, 200, "<html></html>", "text/html", b""))
        monkeypatch.setattr(ear, "extract_text_and_metadata", lambda html: (body, None, "fr"))
        return ear.extract_candidate(CandidateArticle(url="https://www.aps.dz/fr/a", title=title, snippet=""))

    def test_word_in_body_only_not_commercial(self, monkeypatch):
        r = self._run(monkeypatch, "Le président reçoit les vœux de son homologue slovaque",
                      "La Slovaquie ... coopération à tout prix ...")
        assert r.extraction_ok and not r.is_commercial and r.commercial_word is None

    def test_word_in_title_commercial(self, monkeypatch):
        r = self._run(monkeypatch, "Offre spéciale roaming Slovaquie", "Slovaquie texte")
        assert r.is_commercial and r.commercial_word == "offre"


class TestRelay:
    """resolve_and_fetch cez relé (proxy v Alžírsku)."""
    PROXY = "http://proxy.example:8888"

    def _setup(self, monkeypatch, direct, relay, domains=""):
        """direct/relay: status kód alebo výnimka pre priamy pokus a pokus cez proxy."""
        from unittest.mock import MagicMock
        import extract_articles_reworked as ear
        monkeypatch.setenv("FETCH_RELAY_PROXY", self.PROXY)
        monkeypatch.setenv("FETCH_RELAY_DOMAINS", domains)
        monkeypatch.setattr(ear, "cffi_requests", None)
        calls = []

        def make_session():
            sess = MagicMock()
            sess.proxies = {}

            def get(url, **kw):
                via = sess.proxies.get("https")
                calls.append((via, kw["timeout"]))
                outcome = relay if via else direct
                if isinstance(outcome, Exception):
                    raise outcome
                return TestImpersonatedFallback()._requests_resp(outcome, url)
            sess.get.side_effect = get
            return sess
        monkeypatch.setattr(ear.requests, "Session", make_session)
        return calls

    def test_relay_domain_goes_straight_to_proxy(self, monkeypatch):
        import extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=200, relay=200, domains="aps.dz, elmoudjahid.dz")
        assert ear.resolve_and_fetch("https://www.aps.dz/fr/a")[1] == 200
        assert calls == [(self.PROXY, ear.RELAY_TIMEOUT)]

    def test_relay_domain_proxy_down_tries_direct(self, monkeypatch):
        import requests, extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=200, relay=requests.ConnectTimeout("vpn dole"), domains="aps.dz")
        assert ear.resolve_and_fetch("https://www.aps.dz/fr/a")[1] == 200
        assert [c[0] for c in calls] == [self.PROXY, None]

    def test_relay_domain_proxy_down_and_blocked_directly_is_network_error(self, monkeypatch):
        """Relé nejde a web priamo vráti 403 → chyba siete (zopakuje sa), nie trvalá 403; 404 ostáva 404."""
        import pytest, requests, extract_articles_reworked as ear
        down = requests.exceptions.ProxyError("vpn dole")
        self._setup(monkeypatch, direct=403, relay=down, domains="elmoudjahid.dz")
        url = "https://www.elmoudjahid.dz/fr/a"
        with pytest.raises(requests.ConnectionError):
            ear.resolve_and_fetch(url)
        assert ear.extract_candidate(ear.CandidateArticle(url=url, title="t")).fetch_error == "NETWORK_UNREACHABLE"
        self._setup(monkeypatch, direct=404, relay=down, domains="elmoudjahid.dz")
        with pytest.raises(requests.HTTPError):
            ear.resolve_and_fetch(url)

    def test_relay_domain_read_timeout_not_retried_direct(self, monkeypatch):
        import pytest, requests, extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=200, relay=requests.ReadTimeout("pomalý web"), domains="aps.dz")
        with pytest.raises(requests.ReadTimeout):
            ear.resolve_and_fetch("https://www.aps.dz/fr/a")
        assert len(calls) == 1

    def test_timeout_falls_back_to_relay(self, monkeypatch):
        import requests, extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=requests.ReadTimeout("t"), relay=200)
        assert ear.resolve_and_fetch("https://site.dz/a")[1] == 200
        assert [c[0] for c in calls] == [None, self.PROXY]

    def test_403_falls_back_to_relay(self, monkeypatch):
        import extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=403, relay=200)
        assert ear.resolve_and_fetch("https://site.dz/a")[1] == 200 and len(calls) == 2

    def test_404_not_relayed(self, monkeypatch):
        import pytest, requests, extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=404, relay=200)
        with pytest.raises(requests.HTTPError):
            ear.resolve_and_fetch("https://site.dz/a")
        assert len(calls) == 1

    def test_relay_down_raises_original_error(self, monkeypatch):
        import pytest, requests, extract_articles_reworked as ear
        orig = requests.ReadTimeout("priamo")
        self._setup(monkeypatch, direct=orig, relay=requests.exceptions.ProxyError("vpn dole"))
        with pytest.raises(requests.ReadTimeout) as e:
            ear.resolve_and_fetch("https://site.dz/a")
        assert e.value is orig

    def test_relay_real_answer_wins(self, monkeypatch):
        import pytest, requests, extract_articles_reworked as ear
        self._setup(monkeypatch, direct=requests.ConnectTimeout("t"), relay=404)
        with pytest.raises(requests.HTTPError) as e:
            ear.resolve_and_fetch("https://site.dz/a")
        assert e.value.response.status_code == 404

    def test_no_proxy_configured(self, monkeypatch):
        import pytest, requests, extract_articles_reworked as ear
        calls = self._setup(monkeypatch, direct=requests.ReadTimeout("t"), relay=200)
        monkeypatch.setenv("FETCH_RELAY_PROXY", "")
        with pytest.raises(requests.ReadTimeout):
            ear.resolve_and_fetch("https://site.dz/a")
        assert len(calls) == 1

    def test_wants_relay_matches_subdomains_only(self, monkeypatch):
        import extract_articles_reworked as ear
        monkeypatch.setenv("FETCH_RELAY_DOMAINS", "aps.dz")
        assert ear.wants_relay("https://news.aps.dz/x") and ear.wants_relay("https://APS.dz/")
        assert not ear.wants_relay("https://maps.dz/") and not ear.wants_relay("https://aps.dz.evil.com/")
