"""
Tests for scheduler.py — email filtering helpers.
"""
from __future__ import annotations

import re
import pytest

from scheduler import _EMAIL_FILTER_SQL, _mentions_slovakia


class TestMentionsSlovakia:
    def test_french(self):
        assert _mentions_slovakia("Accord entre l'Algérie et la Slovaquie", None)

    def test_arabic_in_snippet(self):
        assert _mentions_slovakia("عنوان", "اتفاق مع سلوفاكيا")

    def test_case_insensitive(self):
        assert _mentions_slovakia("BRATISLAVA accueille")

    def test_sport_without_slovakia(self):
        assert not _mentions_slovakia("Match Rangers International - MC Alger", "les buts, les compositions")

    def test_empty(self):
        assert not _mentions_slovakia(None, "")


class TestEmailFilterSql:
    def test_excludes_deleted_irrelevant_and_sport(self):
        assert "deleted_at IS NULL" in _EMAIL_FILTER_SQL
        assert "COALESCE(a.relevance, 1) <> 0" in _EMAIL_FILTER_SQL
        assert "'sport'" in _EMAIL_FILTER_SQL


class TestParseExtractSummary:
    """web.jobs._parse_extract_summary — súhrn hromadnej extrakcie na stránke Process."""

    def test_current_format_with_duplicate(self):
        from web.jobs import _parse_extract_summary
        out = "… [INFO] extract_bulk: Hotovo: ok=15, soft_deleted=3, commercial=0, failed=1, duplicate=2, ai_sport=4 in /app/x.py:1"
        assert _parse_extract_summary(out) == {"ok": 15, "soft_deleted": 3, "commercial": 0, "failed": 1,
                                               "duplicate": 2, "ai_sport": 4, "pdf_unreadable": 0, "bad_url": 0,
                                               "ai_relevant": 0, "ai_irrelevant": 0}

    def test_old_format_without_new_keys(self):
        from web.jobs import _parse_extract_summary
        assert _parse_extract_summary("Hotovo: ok=1, soft_deleted=0, commercial=0, failed=0") == {
            "ok": 1, "soft_deleted": 0, "commercial": 0, "failed": 0, "duplicate": 0, "ai_sport": 0, "pdf_unreadable": 0, "bad_url": 0,
            "ai_relevant": 0, "ai_irrelevant": 0}

    def test_ai_relevance_counts(self):
        from web.jobs import _parse_extract_summary
        s = _parse_extract_summary("Hotovo: ok=3, failed=0, ai_relevant=2, ai_irrelevant=1")
        assert s["ai_relevant"] == 2 and s["ai_irrelevant"] == 1

    def test_no_summary(self):
        from web.jobs import _parse_extract_summary
        assert _parse_extract_summary("Žiadne články na extrakciu.") is None


class TestSerpapiErrors:
    """scheduler.serpapi_errors — chyby SerpAPI z bundla sa dostanú do e-mailu."""

    def test_errors_found(self, tmp_path):
        import json
        from scheduler import serpapi_errors
        p = tmp_path / "news_bundle.json"
        p.write_text(json.dumps({"responses_raw": {
            "q1": {"error": "site: not supported", "news_results": []},
            "q2": {"news_results": [{"link": "x"}]},
            "q3": None,
        }}), encoding="utf-8")
        assert serpapi_errors(p) == ["Q1: site: not supported"]

    def test_no_errors(self, tmp_path):
        import json
        from scheduler import serpapi_errors
        p = tmp_path / "news_bundle.json"
        p.write_text(json.dumps({"responses_raw": {"q1": {"news_results": []}}}), encoding="utf-8")
        assert serpapi_errors(p) == []

    def test_missing_bundle_reported(self, tmp_path):
        from scheduler import serpapi_errors
        errs = serpapi_errors(tmp_path / "missing.json")
        assert len(errs) == 1 and "bundle sa nedá načítať" in errs[0]


class TestExtractStateSql:
    """„Neúspešná extrakcia“ na úvodnej stránke a filter /browse?state=failed používajú tú istú podmienku."""

    def test_failed_excludes_irrelevant(self):
        from web.filters import _extract_state_sql
        sql = _extract_state_sql("failed")
        assert "(a.relevance IS NULL OR a.relevance <> 0)" in sql
        assert "a.content_text IS NULL" in sql

    def test_pending_keeps_irrelevant(self):
        from web.filters import _extract_state_sql
        assert "relevance" not in _extract_state_sql("pending")

    def test_browse_filter_uses_same_condition(self):
        from web.filters import build_filters, _extract_state_sql
        where, _ = build_filters(0, "all", False, "all", False, False, extract_state="failed")
        assert _extract_state_sql("failed") in where
        assert "a.deleted_at IS NULL" in where and "s.is_avoided = 0" in where


class TestEmailBreakdown:
    """Rozpis v dennom maili — prečo nové/znovu videné články v maili nie sú."""

    def test_buckets(self):
        from scheduler import _email_bucket as b
        assert b("sport", 0, "auto: sport (AI) – x", True, True, False) == "sport"
        assert b(None, 0, "auto: duplikát #12", True, True, True) == "duplicate"
        assert b(None, 0, "auto: komerčné (promo)", None, True, True) == "commercial"
        assert b(None, 0, "auto: PDF bez textu (sken)", True, False, False) == "unreadable"
        assert b(None, 0, "auto: URL (/tag/)", None, True, False) == "unreadable"
        assert b(None, 0, "ručne", None, True, True) == "irrelevant"
        assert b(None, None, None, True, True, False) == "deleted"
        assert b(None, None, None, False, False, True) == "no_text_sk"
        assert b(None, None, None, False, False, False) == "no_text"
        assert b("other", 1, None, False, True, True) == "shown"

    def test_format_order_and_zeroes(self):
        from scheduler import format_breakdown
        counts = {"shown": 2, "no_text": 2, "sport": 3, "deleted": 7, "commercial": 0}
        assert format_breakdown(counts) == (
            "šport (AI) 3, bez zmienky o Slovensku (zmazané) 7, text sa nestiahol, Slovensko nespomína 2")
        assert format_breakdown({"shown": 4}) == ""

    def test_email_body(self, monkeypatch):
        from unittest.mock import MagicMock
        import scheduler
        for k, v in {"smtp_host": "smtp.x", "notify_to": "a@b", "smtp_user": "u", "smtp_pass": "p",
                     "smtp_port": 587}.items():
            monkeypatch.setattr(scheduler.s, k, v, raising=False)
        smtp = MagicMock()
        monkeypatch.setattr(scheduler.smtplib, "SMTP", smtp)
        arts = [{"title": "t", "snippet": "", "url": "u", "lang": "fr"}] * 2
        scheduler.send_notification(14, 17, None, arts, [{"title": "r", "url": "u", "lang": "fr"}] * 4, [], [],
                                    ({"shown": 2, "deleted": 7, "sport": 3, "no_text": 2},
                                     {"shown": 4, "deleted": 10, "irrelevant": 3}))
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        body = msg.get_body(("plain",)).get_content()
        assert "Nové v databáze: 14, v prehľade 2" in body
        assert "Vyradené filtrami: šport (AI) 3, bez zmienky o Slovensku (zmazané) 7, " \
               "text sa nestiahol, Slovensko nespomína 2" in body
        assert "Opätovne nájdené: 17, v prehľade 4" in body
        assert "Z nich vyradené: označené ako nerelevantné 3, bez zmienky o Slovensku (zmazané) 10" in body
        assert re.fullmatch(r"DZ News – prehľad médií \d+\. \d+\. \d{4}, nové články: 2", msg["Subject"])
        assert "Externé služby" not in body

        scheduler.send_notification(14, 17, None, arts, service_errors=["AI kontrola športu: HTTP 404"])
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        assert msg["Subject"].startswith("⚠ výpadok služby")
        assert "AI kontrola športu: HTTP 404" in msg.get_body(("plain",)).get_content()
        assert "AI kontrola športu: HTTP 404" in msg.get_body(("html",)).get_content()

        monkeypatch.setattr(scheduler.digest, "render_html", lambda d: 1 / 0)         # chyba vzhľadu e-mail nezastaví
        scheduler.send_notification(1, 0, None, arts)
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        assert msg.get_content().startswith("t\nu\n")

        scheduler.send_notification(0, 0, "extract_bulk.py", service_errors=["SMTP: x"])
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        assert "zlyhal (extract_bulk.py)" in msg["Subject"] and "SMTP: x" in msg.get_content()

    def test_service_check_never_breaks_email(self, monkeypatch):
        import scheduler
        import service_status
        monkeypatch.setattr(service_status, "get_status", lambda refresh=False: 1 / 0)
        assert scheduler.service_problems() == []


class TestEmailArticleDisplay:
    """PDF v maili: rozsypaný titulok od Google sa vynechá, namiesto snippetu úsek so zmienkou o SK; AI návrh."""

    GARBLED = ("L’Afrique mise sur les compétences ’Afrique mise sur les compétences pour accompa "
               "pour accompagner ses m gner ses m gner s")
    TEXT = "Début. " + "x " * 200 + "des délégations venues de Belgique, de Slovaquie et de Syrie. " + "y " * 200

    def test_pdf_garbled_title(self):
        from scheduler import _display_title_snippet
        title, snip = _display_title_snippet(self.GARBLED, "snippet", "http://www.mediaexpert.dz/pda/pdf/x.pdf",
                                             None, self.TEXT)
        assert title == "PDF mediaexpert.dz"
        assert "de Slovaquie et de Syrie" in snip and snip.startswith("…")

    def test_pdf_clean_title_kept(self):
        from scheduler import _display_title_snippet
        title, _ = _display_title_snippet("L’AFRIQUE VEUT SE DONNER LES MOYENS", None,
                                          "https://lexpressquotidien.dz/a/1469.pdf", None, self.TEXT)
        assert title == "PDF lexpressquotidien.dz: L’AFRIQUE VEUT SE DONNER LES MOYENS"

    def test_html_unchanged(self):
        from scheduler import _display_title_snippet
        assert _display_title_snippet("T", "S", "https://aps.dz/a", None, None) == ("T", "S")

    def test_google_redirect_is_replaced(self):
        from scheduler import _article_url
        assert _article_url("https://www.google.com/goto?url=x", "https://aps.dz/a") == "https://aps.dz/a"
        assert _article_url("https://aps.dz/a", "https://aps.dz/a?amp") == "https://aps.dz/a"
        assert _article_url("https://google.com/goto?url=x", None) == "https://google.com/goto?url=x"


class TestTextHelpers:
    def test_detect_language(self):
        from text_filters import detect_language
        assert detect_language("L’AFRIQUE VEUT SE DONNER LES MOYENS DE SES AMBITIONS ÉNERGÉTIQUES") == "fr"
        assert detect_language("الجزائر وسلوفاكيا توقعان اتفاقية تعاون في مجال الطاقة") == "ar"
        assert detect_language("123 456") is None and detect_language(None) is None

    def test_garbled(self):
        from text_filters import is_garbled_title
        assert is_garbled_title(TestEmailArticleDisplay.GARBLED)
        assert not is_garbled_title("Le président de la République reçoit les vœux de présidents de pays frères")
        assert not is_garbled_title(None)

    def test_excerpt(self):
        import re
        from text_filters import slovak_excerpt
        assert slovak_excerpt("bez zmienky", re.compile("slovaqu", re.I)) is None
        assert slovak_excerpt("La Slovaquie", re.compile("slovaqu", re.I), width=5) == "La Slovaquie"


class TestScheduleTime:
    @pytest.mark.parametrize("value,expected", [
        ("04:30", (4, 30)), (" 15:00 ", (15, 0)), ("0:05", (0, 5)),
        (None, (4, 30)), ("", (4, 30)), ("25:00", (4, 30)), ("4.30", (4, 30)), ("abc", (4, 30)),
    ])
    def test_parse(self, value, expected):
        import scheduler
        assert scheduler.parse_schedule_time(value) == expected
