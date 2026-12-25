"""
Tests for tamazight (berberčina): rozpoznanie v text_filters.py a vynechanie z prekladu.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import extract_bulk
import refetch_article
import search_flow_news
from text_filters import detect_language, is_tamazight, needs_fr_translation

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
