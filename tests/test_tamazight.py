"""
Tests for tamazight (berberčina): rozpoznanie v text_filters.py a vynechanie z prekladu.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import extract_bulk
import refetch_article
import search_flow_news
import translate
import translate_tamazight
from text_filters import (
    TAMAZIGHT_QUERY_TERMS, TAMAZIGHT_SLOVAK_TERMS, detect_language, is_tamazight, needs_translation, translation_source,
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


def test_translation_source():
    assert translation_source("ar", None) == "ar" == translation_source(None, "ar")
    assert translation_source("ar", "ber") == "ber"      # jazyk z vyhľadávania bol odhadnutý ako arabčina
    assert translation_source("ber", None) == "ber" and translation_source("fr", None) is None
    assert translation_source("fr", "ar") == "ar"       # MZV Alžírska: francúzsky titulok, arabský text


def test_needs_translation_skips_french_title_of_arabic_text():
    assert needs_translation("السيد شايب", "ar") and needs_translation("Aselway", "ber")
    assert not needs_translation("M. Chaib reçoit l’ambassadeur", "ar") and not needs_translation(None, "ar")


@pytest.mark.parametrize("module,func", [(extract_bulk, "translate_after_extraction"), (refetch_article, "_translate_article")])
def test_article_uses_tamazight_translator(monkeypatch, module, func):
    conn = MagicMock()
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    monkeypatch.setattr(module, "s", SimpleNamespace(deepl_api_key=""), raising=False)
    monkeypatch.setattr(module, "get_db_engine", lambda: engine)
    monkeypatch.setattr(translate, "translate_ar_fr", lambda *a, **k: pytest.fail("arabský prekladač"))
    monkeypatch.setattr(translate_tamazight, "translate_tamazight_fr", lambda texts: ["preklad"] * len(texts))
    getattr(module, func)(1, SimpleNamespace(lang_detected="ber", content_text=ARABIC_SCRIPT), {"language": "ar", "title": "x"})
    saved = conn.execute.call_args[0][1]
    assert saved == {"content_text_fr": f"[{translate_tamazight.NOTE}]\npreklad", "title_fr": "preklad", "id": 1}


# ── Preklad ───────────────────────────────────────────────────────────────────

def test_tifinagh_transliteration():
    assert translate_tamazight.tifinagh_to_latin("ⵖⴻⵔ ⵙⵍⵓⴱⴰⴽⵢⴰ, ⴰⵏⴻⵖⵍⴰⴼ") == "ɣer slubakya, aneɣlaf"


@pytest.mark.parametrize("text,expected", [
    ("ass n usinas deg Bratislava", "mardi deg Bratislava"),
    ("Akras 16 Dujembeṛ 2026", "mercredi 16 décembre 2026"),
    ("اس ن وسيناس ذڨ", "mardi ذڨ"),
    ("Furar d asinasen", "Furar d asinasen"),
])
def test_dates_are_filled_in(text, expected):
    assert translate_tamazight.fill_dates(text) == expected


def test_missing_names_reported():
    src = "ALGER - Yesselwi Mass Sofiane Chaib timlilit n Toumiat deg Beccaṛ"
    assert translate_tamazight.missing_names(src, "M. Sofiane Chaib a présidé une réunion sur l'autoroute à Biskra") == ["Toumiat"]
    assert translate_tamazight.missing_names(src, "M. Sofiane Chaib, réunion Toumiat - Béchar") == []


@pytest.mark.parametrize("text,column", [(LATIN, "anetlay n uwanak"), (TIFINAGH, "anetlay n uwanak"), (ARABIC_SCRIPT, "اونتلاي ن واناك")])
def test_prompt_has_glossary_for_script(monkeypatch, text, column):
    seen = {}

    def chat(system, body, *, model):
        seen.update(system=system, body=body, model=model)
        return "traduction"
    monkeypatch.setattr(translate, "nvidia_chat", chat)
    monkeypatch.delenv("TAMAZIGHT_TRANSLATE_MODEL", raising=False)
    assert translate_tamazight.translate_tamazight_fr([text, ""]) == ["traduction", ""]
    assert column in seen["system"] and seen["model"] == translate_tamazight.DEFAULT_MODEL
    assert not any("\u2d30" <= c <= "\u2d7f" for c in seen["body"])


@pytest.mark.parametrize("answer", ["", LATIN])
def test_unusable_answer_raises(monkeypatch, answer):
    monkeypatch.setattr(translate, "nvidia_chat", lambda *a, **k: answer)
    with pytest.raises(RuntimeError):
        translate_tamazight.translate_tamazight_fr([LATIN])


def test_pending_translation_stops_on_failure(monkeypatch):
    row = {"title": LATIN, "snippet": None, "title_fr": None, "snippet_fr": None, "content_text": LATIN}
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.fetchall.return_value = [{**row, "id": i} for i in (3, 2, 1)]
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    monkeypatch.setattr(extract_bulk, "get_db_engine", lambda: engine)
    monkeypatch.setenv("NVIDIA_API_KEY", "x")
    answers = iter([["a", "b"], RuntimeError("timeout")])

    def fake(texts):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(translate_tamazight, "translate_tamazight_fr", fake)
    assert extract_bulk.translate_pending_tamazight() == 1
    assert conn.execute.call_args[0][1]["id"] == 3 and conn.execute.call_args[0][1]["title_fr"] == "b"
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    assert extract_bulk.translate_pending_tamazight() == 0


def test_search_marks_language():
    items = [{"title": ARABIC_SCRIPT, "link": URL}, {"title": LATIN, "link": "https://x.dz/a"}]
    search_flow_news._enrich_language(items)
    assert [i["language"] for i in items] == ["ber", "ber"]


# ── Slovenský kontext ─────────────────────────────────────────────────────────

SK_TEXTS = ["Tasluvakit n Unmireg", "aneɣlaf asluvaki", "ɣer Sluvakya", "ⵖⴻⵔ ⵙⵍⵓⴱⴰⴽⵢⴰ", "ⴰⵙⵍⵓⴼⴰⴽⵉ", "ⴷⴻⴳ ⴱⵔⴰⵜⵉⵙⵍⴰⴱⴰ"]


@pytest.mark.parametrize("text", SK_TEXTS)
def test_slovak_context_recognised_everywhere(text):
    from ai_relevance import SLOVAK_RE
    from scheduler import _mentions_slovakia
    from web import slovak_terms
    assert _mentions_slovakia(text) and slovak_terms.TERM_RE.search(text) and SLOVAK_RE.search(text)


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
    from web import settings_pages
    terms = settings_pages.settings.search_terms["slovakia"]
    assert settings_pages._compute_default_queries()["q2"] == search_flow_news.build_query(terms)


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
