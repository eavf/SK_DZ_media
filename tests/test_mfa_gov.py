"""MZV Alžírska (search_mfa_gov.py): Slovensko v celom texte, text z arabskej verzie — bez siete."""
import json
import logging
from datetime import datetime, timedelta

import pytest

import extract_articles_reworked as ear
import search_mfa_gov as g
import search_mfa_sites as m

LOG = logging.getLogger("test")
TERMS = ["Slovaquie", "slovaque", "سلوفاكيا"]
BASE = "https://www.mfa.gov.dz"
SLUG = "/press-and-information/news-and-press-releases/visite"
ARABIC = "<p>استقبل الوزير وفدا من سلوفاكيا &amp; بحث التعاون.</p>"


def item(link, title, description="", days=1):
    return {"link": link, "title": title, "description": description, "meta": "",
            "creation_date": f"{datetime.now() - timedelta(days=days):%Y-%m-%dT10:00:00}Z"}


def scrape(monkeypatch, fr, ar):
    def fetch_page(session, build_id, page, lang="fr"):
        data = fr if lang == "fr" else ar
        if isinstance(data, Exception):
            raise data
        return {"result": data, "pages": 1}
    monkeypatch.setattr(g, "fetch_build_id", lambda session: "b1")
    monkeypatch.setattr(g, "fetch_page", fetch_page)
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    return g.scrape_mfa("7d", TERMS, LOG)


class TestSearch:
    def test_finds_slovakia_only_in_arabic_text(self, monkeypatch):
        fr = [item("/a", "M. Attaf reçoit une délégation"), item("/b", "Autre visite")]
        ar = [item("/b", "زيارة", "<p>نص</p>"), item("/a", "استقبال", ARABIC)]     # iné poradie
        found = scrape(monkeypatch, fr, ar)
        assert [(r["link"], r["title"], r["snippet"]) for r in found] == [
            (BASE + "/fr/a", "M. Attaf reçoit une délégation", "")]

    def test_arabic_list_failure_keeps_titles(self, monkeypatch, caplog):
        fr = [item("/a", "Visite en Slovaquie"), item("/b", "Autre visite")]
        with caplog.at_level(logging.WARNING):
            found = scrape(monkeypatch, fr, RuntimeError("500"))
        assert [r["link"] for r in found] == [BASE + "/fr/a"] and "len titulky" in caplog.text

    def test_old_items_are_left_out_and_snippet_has_no_html(self, monkeypatch):
        fr = [item("/a", "Visite", "<p>Le ministre slovaque</p>"), item("/b", "Slovaquie", days=30)]
        assert [r["snippet"] for r in scrape(monkeypatch, fr, [])] == ["Le ministre slovaque"]


def page(title, description):
    article = {"title": title, "description": description, "creation_date": "2026-12-14T18:00:00.000Z"}
    data = json.dumps({"props": {"pageProps": {"data": {"article": article}}}}, ensure_ascii=False)
    return f'<nav>Ministère</nav><script id="__NEXT_DATA__" type="application/json">{data}</script>'


class TestText:
    @pytest.fixture
    def site(self, monkeypatch):
        pages, calls = {}, []

        def fetch(url, *args, **kwargs):
            calls.append(url)
            return url, 200, pages[url], "text/html", pages[url].encode()
        monkeypatch.setattr(ear, "_fetch", fetch)
        return pages, calls

    def test_french_page_without_text_gets_arabic_text(self, site):
        pages, calls = site
        pages.update({f"{BASE}/fr{SLUG}": page("M. Chaib en visite", None), f"{BASE}/ar{SLUG}": page("زيارة", ARABIC)})
        url, status, html, _, _ = ear.resolve_and_fetch(f"{BASE}/fr{SLUG}")
        assert (url, status) == (f"{BASE}/fr{SLUG}", 200) and calls == list(pages)     # bez zacyklenia
        assert "M. Chaib en visite" in html and "سلوفاكيا" in html and "2026-12-14" in html and "Ministère" not in html

    def test_page_with_own_text_does_not_ask_for_arabic(self, site):
        pages, calls = site
        pages[f"{BASE}/fr{SLUG}"] = page("Visite", "<p>Texte complet</p>")
        assert "Texte complet" in m.virtual_page(f"https://mfa.gov.dz/fr{SLUG}") and len(calls) == 1

    def test_other_pages_and_changed_site_use_normal_fetch(self, site):
        pages, _ = site
        assert m.virtual_page(f"{BASE}/fr") is None and m.virtual_page("https://embbratislava.mfa.gov.dz/fr/contact") is None
        pages[f"{BASE}/fr{SLUG}"] = "<p>nový web</p>"
        assert m.virtual_page(f"{BASE}/fr{SLUG}") is None
        assert ear.resolve_and_fetch(f"{BASE}/fr{SLUG}")[2] == "<p>nový web</p>"

    @pytest.mark.parametrize("path", ["/fr/news-and-press-releases/x", "/news-and-press-releases/x",
                                      "/en/announcements/x", "/fr/embassys-activities/x"])
    def test_embassy_page_gets_arabic_text(self, site, path):
        base = "https://embbratislava.mfa.gov.dz"
        arabic = f"{base}/ar/" + "/".join(path.split("/")[-2:])
        site[0].update({base + path: page("Mr. Attaf", None), arabic: page("زيارة", ARABIC)})
        assert "سلوفاكيا" in m.virtual_page(base + path) and site[1] == [base + path, arabic]

    def test_text_in_blocks(self):
        assert g._article_html({"description": None, "blocks": [{"title": None, "description": ARABIC}, "x"]}) == ARABIC
        assert g._article_html({"description": "<p> </p>", "blocks": None}) == ""

    def test_stored_menu_is_recognised(self):
        menu = "République Algérienne Démocratique et Populaire\nMinistère des Affaires étrangères\nالعربية"
        assert g.has_menu_instead_of_text(f"{BASE}/fr{SLUG}", menu)
        assert not g.has_menu_instead_of_text(f"{BASE}/fr{SLUG}", "M. Chaib en visite\nTexte")
        assert not g.has_menu_instead_of_text(f"{BASE}/fr/contact", menu)
