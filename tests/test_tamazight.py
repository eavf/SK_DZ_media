"""
Tests for tamazight (berberčina): rozpoznanie v text_filters.py a vynechanie z prekladu.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

import extract_bulk
import refetch_article
import search_flow_news
from text_filters import (
    TAMAZIGHT_QUERY_TERMS, TAMAZIGHT_SLOVAK_TERMS, detect_language, is_tamazight, needs_fr_translation,
    slovak_context_terms,
)

LATIN = "Yesselwi Chaib taɣemlilt 1ut n Tesmilt Tagernabaḍt Turtikt Tadzayrit-Tasluvakit n Unmireg Adamsan"
TIFINAGH = "ⵉⵖⵜⴰⵙⴻⵏ ⵏ ⵓⵙⴻⵍⵡⴰⵢ ⵏ ⵜⴻⴳⴷⵓⴷⴰ"
ARABIC_SCRIPT = "يرمس عطاف اونثلاي ن ؤواناك غر وغليف ن يوژلا يوردانين"
URL = "https://www.aps.dz/tamazight-arb/algerie/actualite-nationale/x"


@pytest.mark.parametrize("text", [LATIN, TIFINAGH])
def test_detected_from_text(text):
    assert detect_language(text) == "ber"


def test_arabic_script_needs_url():
    assert not is_tamazight(ARABIC_SCRIPT) and is_tamazight(ARABIC_SCRIPT, URL)


@pytest.mark.parametrize("text,url", [
    ("Le poète al-Ḥāḍir Ṭāhir a présenté son nouveau recueil lors du salon du livre d'Alger, devant un public nombreux "
     "venu de plusieurs wilayas, a indiqué lundi un communiqué du ministère de la Culture et des Arts.", None),
    ("Un accord algéro-slovaque", "https://www.aps.dz/fr/tag/tamazight/x"),
    ("الجزائر وسلوفاكيا توقعان اتفاقية تعاون", "https://www.aps.dz/algerie/x"),
    (None, None),
])
def test_other_texts_are_not_tamazight(text, url):
    assert not is_tamazight(text, url)


def test_only_arabic_is_translated():
    assert needs_fr_translation("ar", None) and needs_fr_translation(None, "ar")
    assert not needs_fr_translation("ar", "ber")      # jazyk z vyhľadávania bol odhadnutý ako arabčina
    assert not needs_fr_translation("ber", None) and not needs_fr_translation("fr", None)


@pytest.mark.parametrize("module,func", [(extract_bulk, "translate_after_extraction"), (refetch_article, "_translate_if_arabic")])
def test_translator_is_not_called(monkeypatch, module, func):
    monkeypatch.setattr(module, "s", SimpleNamespace(deepl_api_key=""), raising=False)
    monkeypatch.setattr(module, "translate_ar_fr", lambda *a, **k: pytest.fail("tamazight sa nemá prekladať"))
    getattr(module, func)(1, SimpleNamespace(lang_detected="ber", content_text=ARABIC_SCRIPT), {"language": "ar", "title": "x"})


def test_search_marks_language():
    items = [{"title": ARABIC_SCRIPT, "link": URL}, {"title": LATIN, "link": "https://x.dz/a"}]
    search_flow_news._enrich_language(items)
    assert [i["language"] for i in items] == ["ber", "ber"]


# ── Slovenský kontext ─────────────────────────────────────────────────────────

SK_TEXTS = ["Tasluvakit n Unmireg", "aneɣlaf asluvaki", "ɣer Sluvakya", "ⵖⴻⵔ ⵙⵍⵓⴱⴰⴽⵢⴰ", "ⴰⵙⵍⵓⴼⴰⴽⵉ", "ⴷⴻⴳ ⴱⵔⴰⵜⵉⵙⵍⴰⴱⴰ"]


@pytest.mark.parametrize("text", SK_TEXTS)
def test_slovak_context_recognised_everywhere(text):
    import app
    from ai_relevance import SLOVAK_RE
    from scheduler import _mentions_slovakia
    assert _mentions_slovakia(text) and app.TERM_RE.search(text) and SLOVAK_RE.search(text)


def test_base_query_has_tamazight_after_main_terms():
    main = ["Slovaquie", "slovaque", "Slovak", "Bratislava", "سلوفاكيا", "سلوفاكي"]
    q = search_flow_news.build_query([*main, "Fico", "Blanár"])
    assert q.startswith(f"site:.dz ({' OR '.join([*main, *TAMAZIGHT_QUERY_TERMS, 'Fico', 'Blanár'])}) ")
    assert all(any(q_term.lower().find(t.lower()) >= 0 for t in TAMAZIGHT_SLOVAK_TERMS) for q_term in TAMAZIGHT_QUERY_TERMS)
    sent = search_flow_news.build_google_news_query(search_flow_news.build_query(), "7d")
    assert all(t in sent for t in TAMAZIGHT_QUERY_TERMS) and len(sent) < 200


def test_other_queries_stay_short():
    f = search_flow_news
    country = f.other_countries()[0]
    queries = [f.build_query_preferred({"aps.dz", "tsa-algerie.com"}), f.build_query_global(),
               f.build_query_media(country), f.build_query_country(country)]
    assert not any(t in q for q in queries for t in TAMAZIGHT_QUERY_TERMS)


def test_queries_page_shows_what_is_sent():
    import app
    terms = app.settings.search_terms["slovakia"]
    assert app._compute_default_queries()["q2"] == search_flow_news.build_query(terms)


def test_no_terms_configured_stays_empty():
    assert slovak_context_terms([]) == [] == slovak_context_terms(None)


@pytest.mark.parametrize("country,missing", [("Sluvakya", False), ("Fransa", True)])
def test_extraction_keeps_article_mentioning_only_sluvakya(monkeypatch, country, missing):
    import extract_articles_reworked as ex
    url = "https://www.aps.dz/tamazight-tal/algerie/x"
    body = f"Yemlal uneɣlaf ɣer {country}, d yimaslaḍen n umɣiwan aɣelnaw. " * 5
    monkeypatch.setattr(ex, "resolve_and_fetch", lambda u, *a, **k: (url, 200, "<html></html>", "text/html", b""))
    monkeypatch.setattr(ex, "extract_text_and_metadata", lambda html: (body, None, None))
    fields = {f.name: None for f in dataclasses.fields(ex.CandidateArticle)}
    result = ex.extract_candidate(ex.CandidateArticle(**{**fields, "url": url, "title": "Yemlal uneɣlaf"}))
    assert result.extraction_ok and result.lang_detected == "ber"
    assert bool(result.no_slovak_context) is missing
