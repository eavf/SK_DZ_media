"""
Tests for language stats: jazyk z textu (text_filters.text_language) a prehľad po krajinách na /stats.
"""
from __future__ import annotations

import pytest

from web.stats import build_error_stats, build_language_stats
from text_filters import text_language

FR = "Le secrétaire d'Etat a coprésidé mardi à Bratislava les travaux de la première session de la Commission mixte. " * 2
AR = "ترأس كاتب الدولة لدى وزير الشؤون الخارجية أشغال الدورة الأولى للجنة المشتركة الجزائرية السلوفاكية للتعاون " * 2


@pytest.mark.parametrize("text,url,lang", [
    (FR, None, "fr"),
    (AR, None, "ar"),
    (AR, "https://www.aps.dz/tamazight-arb/algerie/x", "ber"),
    ("Nebolo nič so SK", None, None),
    (AR[:100].encode("utf-8").decode("latin-1") + " Verifying that you are not a robot...", None, None),
    (None, None, None),
])
def test_text_language(text, url, lang):
    assert text_language(text, url) == lang


def test_stats_by_country():
    rows = [{"country": "dz", "lang": "ber", "n": 1, "rel": 1}, {"country": "dz", "lang": "ar", "n": 6, "rel": 2},
            {"country": "dz", "lang": "it", "n": 1, "rel": None}, {"country": "tn", "lang": "fr", "n": 2, "rel": 0}]
    stats = {c["code"]: c for c in build_language_stats(rows)}
    dz = stats["dz"]
    assert dz["total"] == 8 and [l["code"] for l in dz["langs"]] == ["ar", "ber", "it"]
    assert (dz["langs"][0]["pct"], dz["langs"][0]["rel"]) == (75.0, 2)
    assert [l["rare"] for l in dz["langs"]] == [False, True, False]
    assert [l["check"] for l in dz["langs"]] == [False, False, True]
    assert stats["tn"]["total"] == 2 and stats["sn"]["total"] == 0 and "none" not in stats


def test_unassigned_and_unknown_language():
    stats = {c["code"]: c for c in build_language_stats([{"country": "none", "lang": None, "n": 1, "rel": 0}])}
    assert stats["none"]["name"] == "Nezaradené" and stats["none"]["langs"][0]["name"] == "neurčený"


@pytest.mark.parametrize("country,total", [("dz", 3), ("tn", 0), ("none", 0)])
def test_stats_follow_selected_country(country, total):
    stats = build_language_stats([{"country": "dz", "lang": "ar", "n": 3, "rel": 0}], country)
    assert [(c["code"], c["total"]) for c in stats] == [(country, total)]


def test_errors_by_country_and_language():
    rows = [{"country": "dz", "lang": "fr", "fetch_error": "HTTPError: 403 Client Error: x", "n": 3},
            {"country": "dz", "lang": "fr", "fetch_error": "HTTPError: 403 Client Error: y", "n": 1},
            {"country": "dz", "lang": "ar", "fetch_error": "HTTPError: 403 Client Error: z", "n": 1},
            {"country": "dz", "lang": None, "fetch_error": "TIMEOUT", "n": 1},
            {"country": "tn", "lang": "fr", "fetch_error": "TIMEOUT", "n": 2}]
    stats = {c["code"]: c for c in build_error_stats(rows)}
    assert [(e["label"], e["n"], e["pct"], e["langs"]) for e in stats["dz"]["errors"]] == [
        ("HTTP 403", 5, 100.0, [("francúzština", 4), ("arabčina", 1)]), ("TIMEOUT", 1, 20.0, [("neurčený", 1)])]
    assert [e["hint"] for e in stats["dz"]["errors"]] == ["web odmieta automatické stiahnutie", "web neodpovedal včas"]
    assert stats["tn"]["total"] == 2 and stats["sn"]["errors"] == []
    assert [c["code"] for c in build_error_stats(rows, "tn")] == ["tn"]
