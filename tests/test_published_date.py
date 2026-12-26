"""Dátum publikácie — dátum zo šablóny webu sa nesmie uložiť ako dátum článku (aps.dz: 4. 3. 2024)."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import extract_articles_reworked as ear

BODY = "<p>" + "Le ministre a rencontré son homologue slovaque à Bratislava. " * 12 + "</p>"
APS = ('<html><body><article>' + BODY + '</article><script>x.push([1,"'
       r'{\"name\":\"Algérie\",\"created_date\":\"2024-03-04T13:43:52.901Z\"},'
       r'{\"id_article\":1,\"publish_date\":\"2026-12-25T10:47:00.000Z\",\"supTitle\":\"Iný článok\"},'
       r'{\"publish_date\":\"%s\",\"modified_date\":\"2026-12-20T19:00:20.937Z\",\"is_protected\":false,\"fulltext\":\"$28\"}'
       '"])</script></body></html>')


def _date(html):
    return (ear.extract_text_and_metadata(html)[1] or "")[:10]


def test_aps_uses_article_date_not_menu_or_other_article():
    assert _date(APS % "2026-12-14T19:00:23.872Z") == "2026-12-14"


def test_aps_day_in_algerian_time():
    assert _date(APS % "2026-12-14T23:30:00.000Z") == "2026-12-15"


def test_meta_tag_still_used():
    html = '<html><head><meta property="article:published_time" content="2026-11-09T10:00:00Z"></head><body>' + BODY + "</body></html>"
    assert _date(html) == "2026-11-09"


def test_date_not_guessed_from_footer():
    assert _date("<html><body><article>" + BODY + "</article><footer>Copyright 2013</footer></body></html>") == ""


@pytest.mark.parametrize("time_tag,expected", [
    ('<time class="entry-date published updated" datetime="2026-11-02T17:06:59+01:00">2 نوفمبر 2026</time>', "2026-11-02"),
    ('<time class="entry-date published updated" datetime="2026-01-01T10:00:00+01:00">1 جانفي 2026</time>', "2026-01-01"),
    ("", ""),       # na stránke je len rok → platí dátum z vyhľadávania
])
def test_copyright_year_is_not_a_date(time_tag, expected):
    # sarih.dz #3636: článok z 2. 11. 2026 mal dátum 1. 1. 2026 a v štatistike bol v týždni od 29. 12. 2025
    html = ('<html><head><meta itemprop="copyrightYear" content="2026"/></head><body><article>' + time_tag + BODY
            + "</article></body></html>")
    assert _date(html) == expected


@pytest.mark.parametrize("html,search,expected", [
    ("2026-12-14 00:00:00", "2026-12-15 00:00:00", ("2026-12-14 00:00:00", "absolute")),
    ("2025-12-09 00:00:00", "2026-04-14 00:00:00", ("2025-12-09 00:00:00", "absolute")),   # Google našiel neskôr
    ("2026-12-24 00:00:00", "2026-12-15 00:00:00", ("2026-12-15 00:00:00", "search")),     # naposledy upravené
    (None, "2026-12-15 00:00:00", ("2026-12-15 00:00:00", "search")),
    ("2026-12-14 00:00:00", None, ("2026-12-14 00:00:00", "absolute")),
    (None, None, (None, None)),
])
def test_choose_published(html, search, expected):
    assert ear.choose_published(html, search) == expected


def test_search_date_from_text():
    assert ear.search_date_from_text("2026-12-14") == "2026-12-14 00:00:00"
    assert ear.search_date_from_text("il y a 3 jours") is None and ear.search_date_from_text(None) is None


@pytest.mark.parametrize("url,page_date", [
    ("https://www.elmoudjahid.dz/fr/actualite/x-1", "2026-04-26"),
    ("https://casbahtribune.dz/ar/non-classe/x/", "2023-04-05"),
])
def test_unreliable_domain_ignores_html_date(monkeypatch, url, page_date):
    html = f'<html><head><meta property="article:published_time" content="{page_date}"></head><body>{BODY}</body></html>'
    monkeypatch.setattr(ear, "resolve_and_fetch", lambda u, **k: (url, 200, html, "text/html", b""))
    r = ear.extract_candidate(ear.CandidateArticle(url=url, title="Slovaquie"))
    assert r.extraction_ok and r.published_at_real is None


def test_search_date_kept_when_page_has_none(monkeypatch):
    import extract_bulk as eb
    monkeypatch.setattr(eb, "mark_url_duplicate", lambda conn, article_id: None)
    monkeypatch.setattr(eb, "relink_source", lambda conn, article_id, final_url: None)
    conn = MagicMock()
    res = SimpleNamespace(final_url="https://x.dz/a", final_url_canonical="x", final_url_hash="h", extraction_ok=True,
                          fetch_error=None, http_status=200, no_slovak_context=False, is_commercial=False,
                          published_at_real=None, content_text="t", content_hash="c", lang_detected="fr")
    assert eb.save_result(conn, 7, res, "2026-12-15 00:00:00", "2026-12-15") == "ok"
    params = conn.execute.call_args_list[-1].args[1]
    assert (params["published_at_real"], params["published_conf"]) == ("2026-12-15 00:00:00", "search")
