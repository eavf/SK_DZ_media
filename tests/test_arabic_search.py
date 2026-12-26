"""Arabské vydanie Google News (Q2_AR) a kontrola jazykov v dennom e-maile."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import countries
import scheduler
import search_flow_news as sfn
from ingest_to_dz_news_reworked import _extract_news_results

TERMS = ["Slovaquie", "Fico", "فيتسو", "سلوفاكيا", "سلوفاكي", "بلانار"]


class TestQuery:
    def test_short_arabic_only_slovakia_first(self):
        q = sfn.build_query_arabic(TERMS)
        assert q.startswith("site:.dz (سلوفاكيا OR سلوفاكي OR ") and "Slovaquie" not in q
        assert q.count(" OR ") < sfn.MAX_ARABIC_TERMS and len(q) < 200      # dlhý dopyt Google odreže
        assert "براتيسلافا" in q and "فيتسو" in q

    def test_without_configured_terms(self):
        assert "براتيسلافا" in sfn.build_query_arabic([])

    def test_id_fits_column_and_means_algeria(self):
        assert len("q2_ar") <= 10 and countries.query_countries(["q2_ar"]) == ["dz"]


class TestSearch:
    def test_arabic_edition_and_slovakia_first(self, monkeypatch, tmp_path):
        calls = []
        items = [{"link": f"https://x.dz/{i}", "title": "أخبار الجزائر"} for i in range(60)]
        items.append({"link": "https://x.dz/sk", "title": "رئيس الجمهورية يستقبل سفير سلوفاكيا"})

        def search(**kw):
            calls.append(kw)
            return {"news_results": items}
        monkeypatch.setattr(sfn, "serpapi_google_news_search", search)
        out = sfn.search_arabic(tmp_path, when="7d", gl="dz", api_key="k")
        assert len(calls) == 1 and calls[0]["hl"] == "ar"
        links = [i["link"] for i in out["clean"]["news_results"]]
        assert links[0] == "https://x.dz/sk" and len(links) == sfn.ARABIC_NUM
        rows = _extract_news_results({"responses_clean": {"q1": None, "q2_ar": out["clean"]}})
        assert rows[0][0] == "q2_ar" and len(rows) == sfn.ARABIC_NUM

    def test_failure_goes_to_email_without_key(self, monkeypatch, tmp_path):
        def search(**kw):
            raise RuntimeError("https://serpapi.com/?api_key=tajny")
        monkeypatch.setattr(sfn, "serpapi_google_news_search", search)
        out = sfn.search_arabic(tmp_path, when="7d", gl="dz", api_key="tajny")
        assert out["raw"]["error"] and "tajny" not in str(out)
        path = tmp_path / "b.json"
        path.write_text(json.dumps({"responses_raw": {"q2_ar": out["raw"]}}), encoding="utf-8")
        assert scheduler.serpapi_errors(path)[0].startswith("Q2_AR: ")


def _runs(tmp_path, *langs):
    for n, codes in enumerate(langs):
        d = tmp_path / f"run_2027010{n}_021500"
        d.mkdir()
        items = [{"link": f"u{i}", "language": c} for i, c in enumerate(codes)]
        (d / "news_bundle.json").write_text(json.dumps({"responses_clean": {"q1": {"news_results": items}, "q2": None,
                                                        "q3": {"news_results": items[:1]}}}), encoding="utf-8")
    return tmp_path


class TestLanguageReport:
    def test_counts_unique_links(self, tmp_path):
        assert scheduler.language_report(_runs(tmp_path, ["fr"], ["fr", "ar", "ar"])) == ("arabčina 2, francúzština 1", [])

    def test_missing_only_after_two_runs(self, tmp_path):
        assert scheduler.language_report(_runs(tmp_path, ["fr", "ar"], ["fr"]))[1] == []

    def test_missing_twice(self, tmp_path):
        assert scheduler.language_report(_runs(tmp_path, ["fr", "ar"], ["fr"], ["fr", "en"]))[1] == ["arabčina"]

    def test_no_runs_or_broken_file(self, tmp_path):
        assert scheduler.language_report(tmp_path) == (None, [])
        (_runs(tmp_path, ["fr"]) / "run_20270100_021500" / "news_bundle.json").write_text("{", encoding="utf-8")
        assert scheduler.language_report(tmp_path) == (None, [])

    def test_email(self, monkeypatch):
        for k, v in {"smtp_host": "smtp.x", "notify_to": "a@b", "smtp_user": "u", "smtp_pass": "p",
                     "smtp_port": 587}.items():
            monkeypatch.setattr(scheduler.s, k, v, raising=False)
        smtp = MagicMock()
        monkeypatch.setattr(scheduler.smtplib, "SMTP", smtp)
        scheduler.send_notification(1, 0, None, [], languages=("francúzština 5", ["arabčina"]))
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        assert msg["Subject"].startswith("⚠ chýba arabčina – ")
        assert "Vyhľadávanie podľa jazyka: francúzština 5" in msg.get_content()
        assert "nenašlo žiadny článok v jazyku: arabčina" in msg.get_content()
