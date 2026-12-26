"""Podoba denného e-mailu (digest.py)."""
from datetime import date, datetime

import pytest

import digest
from digest import Digest

LONG = "https://elmaouid.dz/" + "%D9%85" * 40 + "/"
ART = {"id": 7, "title": "Návšteva", "snippet": "Úryvok", "url": LONG, "lang": "fr", "published": datetime(2026, 12, 22),
       "ai": 1, "ai_reason": "rokovanie", "countries": ["Alžírsko"]}


@pytest.fixture(autouse=True)
def no_url(monkeypatch):
    monkeypatch.delenv("PUBLIC_URL", raising=False)


def test_dates():
    assert digest.long_date(date(2026, 12, 26)) == "sobota 26. decembra 2026"
    assert digest.subject(Digest([ART], day=date(2026, 12, 26))) == "DZ News – prehľad médií 26. 12. 2026, nové články: 1"


def test_address_is_hidden_behind_title():
    html = digest.render_html(Digest([ART]))
    assert html.count(LONG) == 1 and f'href="{LONG}"' in html and ">Návšteva</a>" in html
    assert "elmaouid.dz &middot; francúzština &middot; 22. 12. 2026" in html
    assert "Hodnotenie AI: relevantné – rokovanie" in html


def test_grouping_order_and_missing_countries():
    arts = [{**ART, "title": "S", "countries": ["Senegal"]}, {**ART, "title": "X", "countries": []},
            {**ART, "title": "nerel", "ai": 0}, {**ART, "title": "A", "countries": ["Alžírsko", "Tunisko"]}]
    assert [(c, [a["title"] for a in items]) for c, items in digest.group_by_country(arts)] == [
        ("Alžírsko", ["A", "nerel"]), ("Senegal", ["S"]), ("Nezaradené", ["X"])]
    text = digest.render_text(Digest(arts))
    assert "týka sa aj: Tunisko" in text and "Bez nových článkov: Niger, Mauritánia" in text
    assert "pravdepodobne nerelevantné" in text


def test_without_country_migration():
    a = {k: v for k, v in ART.items() if k != "countries"}
    assert digest.group_by_country([a]) == [(None, [a])]
    assert "Bez nových článkov" not in digest.render_text(Digest([a])) and "Návšteva" in digest.render_html(Digest([a]))


def test_account_link_only_with_public_url(monkeypatch):
    d = Digest([ART], subscriber=True)
    assert "Môj účet" in digest.render_text(d) and "Môj účet" in digest.render_html(d) and "/article/7" not in digest.render_html(d)
    monkeypatch.setenv("PUBLIC_URL", "https://news.example.sk/")
    for out in (digest.render_text(d), digest.render_html(d)):
        assert "https://news.example.sk/account/password" in out and "zrušenie odberu" in out
    assert "https://news.example.sk/article/7" in digest.render_html(d)
    monkeypatch.setenv("PUBLIC_URL", "javascript:alert(1)")
    assert digest.public_url() is None


def test_foreign_text_cannot_change_the_page():
    a = {**ART, "title": "<img src=x onerror=1>", "snippet": "<b>x</b>", "ai_reason": "<i>y</i>", "url": "javascript:alert(1)"}
    html = digest.render_html(Digest([a], alerts=[("<u>", ["<s>"])], tech=[("k", "<em>")]))
    assert not any(x in html for x in ("<img", "<b>x", "<i>y", "javascript:", "<u>", "<s>", "<em>"))


def test_alerts_and_tech_only_when_given():
    d = Digest([ART], alerts=[("Externé služby – problém:", ["AI: HTTP 404"])], tech=[("Nové v databáze", "14, v prehľade 1")])
    for out in (digest.render_text(d), digest.render_html(d)):
        assert "HTTP 404" in out and "14, v prehľade 1" in out
    assert "Technický súhrn" not in digest.render_html(Digest([ART]))


def test_shorten():
    assert digest.shorten("a  b\nc") == "a b c" and digest.shorten(None) == ""
    assert digest.shorten("slovo " * 100, 20) == "slovo slovo slovo…"
