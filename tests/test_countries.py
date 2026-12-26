"""Tests for countries.py — krajina článku podľa média, dopyty ostatných krajín, e-mail po krajinách, prepínač."""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest

import countries
import search_flow_news as sfn

SK = "Le ministre slovaque a visité "


def _decide(domain, body=None, queries=(), **kw):
    return countries.decide(domain=domain, source_country=kw.get("source_country"), title=kw.get("title"),
                            body=body, query_ids=queries, copy_of=kw.get("copy_of"))


class TestHomeCountry:
    @pytest.mark.parametrize("domain,code", [
        ("lapresse.tn", "tn"), ("www.mosaiquefm.net", "tn"), ("news.gnet.tn", "tn"), ("anp.ne", "ne"),
        ("m.cridem.org", "mr"), ("seneweb.com", "sn"), ("aps.dz", "dz"), ("embbratislava.mfa.gov.dz", "dz"),
        ("bibliotheque.univ.dz:8080", "dz"), ("elkhabar.com", "dz"),
        ("nytimes.com", None), ("aljazeera.net", None), ("translate.google.dz", None), ("", None), (None, None),
        ("notseneweb.com", None),
    ])
    def test_domain(self, domain, code):
        assert countries.home_country(domain) == code


class TestDecide:
    def test_publisher_decides_despite_mentions(self):
        # článok vydaný v Tunisku o Slovensku a Alžírsku, nájdený alžírskym dopytom → len Tunisko
        assert _decide("lapresse.tn", SK + "Alger et l'Algérie", ["q3"]) == (["tn"], "source")
        assert _decide("aps.dz", SK + "Tunis et la Tunisie", ["q2"]) == (["dz"], "source")

    def test_manual_source_country_wins(self):
        assert _decide("example.com", SK, source_country="sn") == (["sn"], "source")

    def test_foreign_copy_inherits_origin(self):
        assert _decide("nytimes.com", SK + "l'Algérie", ["q3"], copy_of="tn") == (["tn"], "copy")

    def test_google_link_waits_for_real_domain(self):
        assert _decide("google.com", None, ["q5_ne"]) == (["ne"], "query")
        assert _decide("google.com", None, ["q4_mr"]) == (["mr"], "query")

    def test_foreign_topic(self):
        assert _decide("bbc.com", SK + "le Niger et le Sénégal", ["q5_ne"]) == (["ne", "sn"], "topic")
        assert _decide("bbc.com", SK + "Paris", ["q5_ne"]) == ([], "topic")

    def test_foreign_found_by_dz_query_stays_in_dz(self):
        assert _decide("aljazeera.net", SK + "Tunis", ["q3"]) == (["dz", "tn"], "topic")

    def test_far_mention_ignored(self):
        assert _decide("bbc.com", SK + "x " * 400 + "Tunisie", ["q5_tn"]) == ([], "topic")


class TestTerms:
    @pytest.mark.parametrize("text,codes", [
        ("au Nigeria", []), ("au Niger", ["ne"]), ("les Nigériens", ["ne"]), ("les Nigérians", []),
        ("le Rallye Dakar", []), ("وتونس", ["tn"]), ("نيجيريا", []), ("la Mauritanie", ["mr"]),
    ])
    def test_near(self, text, codes):
        assert countries.topic_countries(None, SK + text) == codes


class TestQueries:
    def test_short_and_slovak_terms_first(self):
        # Google News dlhý dopyt odreže → slovenské výrazy musia byť prvé a členov málo
        for c in sfn.other_countries():
            assert 0 < len(c.media) <= sfn.MAX_MEDIA
            for q in (sfn.build_query_media(c), sfn.build_query_country(c)):
                assert q.startswith("(Slovaquie OR ")
                assert q.count(" OR ") <= 6

    def test_every_country_every_second_day(self):
        days = [sfn.countries_of_day(date(2027, 1, 1) + timedelta(days=i)) for i in range(4)]
        everyone = {c.code for c in sfn.other_countries()}
        assert {a.code for a, _ in days} == {b.code for _, b in days} == everyone
        for d1, d2 in zip(days, days[1:]):
            assert {c.code for c in d1 + d2} == everyone

    def test_editions_alternate(self):
        # každý dopyt (Q4 aj Q5) pre Tunisko a Mauritániu sa strieda fr/ar; Niger a Senegal len fr
        seen = {}
        for i in range(16):
            day = date(2027, 1, 1) + timedelta(days=i)
            for q, c in zip(("q4", "q5"), sfn.countries_of_day(day)):
                seen.setdefault((q, c.code), []).append(sfn.edition_of_day(c.code, "fr", day))
        for (q, code), editions in seen.items():
            if code in ("tn", "mr"):
                assert sorted(editions) == ["ar", "ar", "fr", "fr"] and editions[0] != editions[1]
            else:
                assert set(editions) == {"fr"}

    @pytest.mark.parametrize("left,renewal,skipped", [
        (250, "2027-02-01", False), (120, "2027-02-01", True), (6, "2027-01-03", False), (5, "2027-01-03", True)])
    def test_quota_shortage(self, monkeypatch, left, renewal, skipped):
        acc = {"total_searches_left": left, "plan_renewal_date": renewal}
        monkeypatch.setattr(sfn.requests, "get", lambda *a, **k: type("R", (), {"json": lambda self: acc})())
        assert bool(sfn.quota_shortage("k", date(2027, 1, 1))) is skipped

    def test_quota_unknown_does_not_block(self, monkeypatch):
        monkeypatch.setattr(sfn.requests, "get", lambda *a, **k: 1 / 0)
        assert sfn.quota_shortage("k") is None

    def test_shortage_skips_searches(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sfn, "quota_shortage", lambda key: "málo")
        out = sfn.search_other_countries(tmp_path, when="7d", hl="fr", api_key="k")
        assert len(out) == 2 and all(o["raw"]["error"] == "málo" for o in out.values())

    def _run(self, monkeypatch, tmp_path, search):
        monkeypatch.setattr(sfn, "quota_shortage", lambda key: None)
        monkeypatch.setattr(sfn.time, "sleep", lambda s: None)
        monkeypatch.setattr(sfn, "serpapi_google_news_search", search)
        return sfn.search_other_countries(tmp_path, when="7d", hl="fr", api_key="tajny-kluc")

    def test_two_queries_and_sport_sites_dropped(self, monkeypatch, tmp_path):
        calls = []

        def search(**kw):
            calls.append(kw)
            return {"news_results": [{"link": "https://www.canalplus.com/x", "title": "Slovan"},
                                     {"link": "https://lapresse.tn/1", "title": "Slovaquie"}]}
        out = self._run(monkeypatch, tmp_path, search)
        assert len(calls) == 2 and [q[:3] for q in out] == ["q4_", "q5_"]
        for o in out.values():
            assert [i["link"] for i in o["clean"]["news_results"]] == ["https://lapresse.tn/1"]

    def test_failure_does_not_stop_run_or_leak_key(self, monkeypatch, tmp_path):
        def search(**kw):
            raise RuntimeError("https://serpapi.com/?api_key=tajny-kluc")
        out = self._run(monkeypatch, tmp_path, search)
        assert all(o["raw"]["error"] and "tajny" not in str(o) for o in out.values())


class TestCountrySql:
    def test_variants(self):
        assert countries.country_sql("all") == (None, {}) == countries.country_sql(None)
        assert countries.country_sql("none")[0].startswith("NOT EXISTS")
        sql, params = countries.country_sql("tn")
        assert ":country" in sql and params == {"country": "tn"}


class TestEmail:
    ART = {"title": "t", "snippet": None, "url": "u", "lang": "fr"}

    def test_grouped_by_country(self):
        import scheduler
        arts = [{**self.ART, "title": "S", "countries": ["Senegal"]}, {**self.ART, "title": "X", "countries": []},
                {**self.ART, "title": "A", "countries": ["Alžírsko", "Tunisko"]}]
        lines = scheduler._country_lines(arts, scheduler._article_lines)
        assert [l for l in lines if l.startswith("===")] == [
            "=== Alžírsko (1) ===", "=== Senegal (1) ===", "=== Nezaradené (1) ==="]
        assert "1. [jazyk:fr] A" in lines and "3. [jazyk:fr] X" in lines
        assert "   krajiny: Alžírsko, Tunisko" in lines
        assert scheduler._empty_countries(arts) == "Bez nových článkov: Niger, Mauritánia"

    def test_without_migration_flat(self):
        import scheduler
        lines = scheduler._country_lines([self.ART], scheduler._article_lines)
        assert lines == ["1. [jazyk:fr] t", "   u"]
        assert scheduler._empty_countries([self.ART]) is None


class TestSwitcher:
    @pytest.fixture
    def client(self, monkeypatch):
        import app as app_module
        monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
        with app_module.app.test_request_context("/browse?c=tn"):
            assert app_module.selected_country() == "tn"
            assert app_module.session["country"] == "tn"
        return app_module

    def test_export_does_not_change_selection(self, client):
        with client.app.test_request_context("/export/csv?c=all"):
            client.session["country"] = "tn"
            assert client.selected_country() == "all"
            assert client.session["country"] == "tn"

    def test_invalid_falls_back_to_default(self, client):
        with client.app.test_request_context("/browse?c=xx"):
            assert client.selected_country() == "dz"

    def test_filter_empty_without_migration(self, client, monkeypatch):
        monkeypatch.setattr(countries, "_columns_ready", False)
        with client.app.test_request_context("/browse?c=tn"):
            assert client.country_filter(MagicMock()) == ("", {})
