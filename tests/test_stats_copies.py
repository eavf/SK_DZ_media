"""Štatistiky: vyradené články podľa dôvodu a počet kópií medzi článkami grafu (web/stats.py)."""
from web.stats import build_copy_stats, build_removed_stats

ARTICLE = " ".join(f"slovo{i}" for i in range(300))
OTHER = " ".join(f"iné{i}" for i in range(300))
MENU = "République Algérienne Démocratique et Populaire\nMinistère des Affaires étrangères\n" + ARTICLE


def _row(id_, domain, text):
    return {"id": id_, "title": f"T{id_}", "url": f"https://{domain}/{id_}", "final_url": None,
            "content_text": text, "domain": domain}


def test_removed_by_reason():
    stats = build_removed_stats([{"reason": "duplicate", "n": 2}, {"reason": "other", "n": 5}])
    assert stats == {"total": 7, "reasons": [("bez zmienky o Slovensku alebo zmazané ručne", 5), ("duplikát", 2)]}
    assert build_removed_stats([]) == {"total": 0, "reasons": []}


def test_copies_on_other_and_same_site():
    stats = build_copy_stats([_row(1, "a.dz", ARTICLE), _row(2, "b.dz", ARTICLE + " koniec"), _row(3, "a.dz", ARTICLE),
                              _row(4, "c.dz", OTHER)])
    assert (stats["copies"], stats["other_site"], stats["same_site"]) == (2, 1, 1)
    assert [[r["id"] for r in g["articles"]] for g in stats["groups"]] == [[1, 2, 3]]


def test_no_copies():
    assert build_copy_stats([_row(1, "a.dz", ARTICLE), _row(2, "b.dz", OTHER)])["copies"] == 0
    assert build_copy_stats([])["groups"] == []


def test_ministry_menu_is_not_a_copy():
    assert build_copy_stats([_row(1, "www.mfa.gov.dz", MENU), _row(2, "embkiev.mfa.gov.dz", MENU)])["copies"] == 0
