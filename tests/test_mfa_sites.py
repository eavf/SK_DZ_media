"""Weby MZV a veľvyslanectiev TN, NE, MR, SN (search_mfa_sites.py) — bez siete."""
import json
from datetime import date, timedelta

import pytest

import search_mfa_sites as m

TODAY = date.today()
RECENT = TODAY - timedelta(days=2)


@pytest.fixture
def ctx(tmp_path):
    return m.Context(TODAY - timedelta(days=7), m.Seen(tmp_path / "seen.json"))


def serve(monkeypatch, pages: dict):
    calls = []

    def get(url):
        calls.append(url)
        if url not in pages:
            raise RuntimeError(f"neočakávaná adresa {url}")
        return pages[url]
    monkeypatch.setattr(m, "_get", get)
    return calls


class TestHelpers:
    @pytest.mark.parametrize("text, expected", [
        ("14-12-2025 صور", date(2025, 12, 14)), ("18 -11-2025", date(2025, 11, 18)), ("2022/11/25", date(2022, 11, 25)),
        ("Berlin, le 20 Novembre 2025", date(2025, 11, 20)), ("Today, 25 August 2025, Ambassador", date(2025, 8, 25)),
        ("le 1er mars 2024", date(2024, 3, 1)), ("31/02/2024", None), ("bez dátumu", None),
        ("pozvánka na 1 janvier 2099, vydané 3 mai 2024", date(2024, 5, 3)),
    ])
    def test_find_date(self, text, expected):
        assert m.find_date(text) == expected

    def test_blocks_drop_menu_and_images(self):
        html = '<nav>Slovaquie</nav><h2>A</h2><p>x <b>y</b></p><img src="data:image/png;base64,AAAA"><p>-------</p><div>z</div>'
        assert m.html_blocks(html) == [m._SECTION, "A", "x y", m._SECTION, "z"]

    def test_official_sites_belong_to_their_country(self):
        from countries import home_country, query_countries
        for site in m.SITES:
            assert home_country(site.domain) == site.country and m.is_official_site("www." + site.domain)
        assert query_countries(["mfa_tn"]) == ["tn"] and query_countries(["mfa"]) == ["dz"]
        assert not m.is_official_site("lapresse.tn") and not m.is_official_site(None)


class TestTunisia:
    def _post(self, id, day=RECENT, **kw):
        return {"id": id, "title_fr": f"Entretien {id}", "full_text_fr": "<p>texte</p>", "title_ar": "لقاء",
                "full_text_ar": "<p>نص</p>", "country_id": None, "published_at": f"{day} 09:00:00", **kw}

    def test_finds_by_text_any_language_and_country(self, monkeypatch, ctx):
        tagged = self._post(4, country_id=m.TN_COUNTRY_SLOVAKIA)
        posts = [self._post(1), self._post(2, full_text_fr="<p>L’Ambassadrice de Slovaquie</p>"),
                 self._post(3, full_text_ar="<p>سفيرة سلوفاكيا</p>"), tagged,
                 self._post(5, day=TODAY - timedelta(days=30), full_text_fr="Slovaquie")]
        calls = serve(monkeypatch, {
            f"{m.TN_API}/get-posts-category/6?page=1&limit=5": json.dumps({"data": posts, "meta": {"last_page": 9}}),
            f"{m.TN_API}/get-posts/{m.TN_COUNTRY_SLOVAKIA}": json.dumps({"data": [tagged]})})
        result = m.SiteResult()
        m.read_tunisia(ctx, result)
        assert [p.url.rsplit("/", 1)[1] for p in result.posts] == ["4", "2", "3"]
        assert len(calls) == 2 and result.checked == 5 and result.latest == RECENT     # staršia správa = koniec

    def test_empty_api_is_an_error(self, monkeypatch, ctx):
        serve(monkeypatch, {f"{m.TN_API}/get-posts-category/6?page=1&limit=5": '{"data": []}',
                            f"{m.TN_API}/get-posts/{m.TN_COUNTRY_SLOVAKIA}": '{"data": []}'})
        with pytest.raises(RuntimeError):
            m.read_tunisia(ctx, m.SiteResult())

    def test_article_page_is_built_from_api(self, monkeypatch):
        serve(monkeypatch, {f"{m.TN_API}/post/9": json.dumps({"post": self._post(9, country_id=m.TN_COUNTRY_SLOVAKIA)})})
        page = m.virtual_page("https://www.diplomatie.gov.tn/article/fr/Entretien/9")
        assert "<h1>Entretien 9</h1>" in page and RECENT.isoformat() in page and "Slovaquie" in page
        assert m.virtual_page("https://www.diplomatie.gov.tn/actualites") is None

    def test_extraction_uses_virtual_page(self, monkeypatch):
        import extract_articles_reworked as x
        text = "<p>M. le Secrétaire d’Etat a reçu l’Ambassadrice de Slovaquie en Tunisie.</p><p>Promotion des échanges.</p>"
        serve(monkeypatch, {f"{m.TN_API}/post/9": json.dumps({"post": self._post(9, full_text_fr=text)})})
        r = x.extract_candidate(x.CandidateArticle(url="https://www.diplomatie.gov.tn/article/fr/a/9",
                                                   title="Promotion de la coopération"))
        assert r.extraction_ok and "Slovaquie" in r.content_text and not r.no_slovak_context
        assert not r.is_commercial and r.published_at_real[:10] == RECENT.isoformat()


class TestLists:
    def _mr(self, *nodes):
        return "".join(f'<li><div class="views-field views-field-field-image"><img></div>'
                       f'<a href="/index.php/ar/node/{n}" hreflang="ar">بيان {n}</a></li>' for n in nodes)

    def test_mauritania_undated_checked_once(self, monkeypatch, ctx):
        monkeypatch.setattr(m, "_article_text", lambda url: "وزير خارجية سلوفاكيا" if url.endswith("/2") else "نص")
        serve(monkeypatch, {f"{m.MR_SITE}/ar/actualites": self._mr(1, 2), f"{m.MR_SITE}/fr/actualites": self._mr(1)})
        result = m.SiteResult()
        m.read_mauritania(ctx, result)
        assert [p.url for p in result.posts] == [f"{m.MR_SITE}/ar/node/2"] and result.posts[0].day is None

        fetched = []
        monkeypatch.setattr(m, "_article_text", lambda url: fetched.append(url) or "سلوفاكيا")
        m.read_mauritania(ctx, m.SiteResult())
        assert fetched == [f"{m.MR_SITE}/ar/node/2"]      # ostatné už boli skontrolované

    def test_undated_post_expires(self, ctx):
        ctx.seen.data["u"] = {"first": (TODAY - timedelta(days=30)).isoformat(), "sk": True}
        result = m.SiteResult()
        ctx.collect(result, m.Post(url="u", title="Slovaquie"))
        assert not result.posts and ctx.skip_undated("u")

    def test_senegal(self, monkeypatch, ctx):
        row = ('<div class="une-actualite"><div class="date-publication">{}</div>'
               '<h5><a href="/index.php/actualites/{}" hreflang="fr">{}</a></h5></div>')
        old = TODAY - timedelta(days=40)
        serve(monkeypatch, {
            f"{m.SN_SITE}/actualites": row.format(RECENT, "a", "Audience") + row.format(old, "b", "Slovaquie"),
            f"{m.SN_SITE}/communique": '<div class="views-view-responsive-grid__item-inner"><a href="/node/7">Communiqué</a></div>'})
        monkeypatch.setattr(m, "_article_text", lambda url: "avec la République slovaque" if url.endswith("/a") else "x")
        result = m.SiteResult()
        m.read_senegal(ctx, result)
        assert [(p.url, p.day) for p in result.posts] == [(f"{m.SN_SITE}/actualites/a", RECENT)] and result.checked == 3

    def test_niger_rss(self, monkeypatch, ctx):
        item = ("<item><title>Audience</title><link>https://diplomatie.gouv.ne/1</link>"
                "<description><![CDATA[<p>Ambassadeur de Slovaquie</p>]]></description><pubDate>{}</pubDate></item>")
        feed = '<?xml version="1.0" encoding="utf-8"?><rss><channel>' \
               + item.format(RECENT.strftime("%a, %d %b %Y 10:00:00 +0000")) + "</channel></rss>"
        serve(monkeypatch, {m.NE_FEEDS[0]: feed, m.NE_FEEDS[1]: "<rss><channel/></rss>"})
        result = m.SiteResult()
        m.read_niger(ctx, result)
        assert [(p.title, p.day) for p in result.posts] == [("Audience", RECENT)]


class TestEmbassyPages:
    PAGE = m.EMBASSY_PAGES["mr"][0]

    def _html(self, extra=""):
        d = RECENT.strftime("%d-%m-%Y")
        return (f"<html><body>{extra}<p>01-02-2024</p><p>زيارة إلى براغ</p><p>--------------</p><p>{d}</p>"
                "<p>قدم سعادة السفير أوراق اعتماده إلى رئيس سلوفاكيا.</p><p>تفاصيل اللقاء</p><p>--------------</p>"
                "<p>03-03-2023</p><p>لقاء في فيينا</p></body></html>")

    def test_single_item_with_its_own_date(self):
        (key, blocks), = m.slovak_passages(self._html()).items()
        post = m._passage_post(self.PAGE, key, blocks)
        assert post.day == RECENT and "براغ" not in post.text and "فيينا" not in post.text and "تفاصيل" in post.text

    def test_key_survives_new_items_and_page_is_rebuilt(self, monkeypatch):
        (key, _), = m.slovak_passages(self._html()).items()
        serve(monkeypatch, {self.PAGE: self._html("<p>05-05-2024</p><p>خبر جديد</p>")})
        page = m.virtual_page(f"{self.PAGE}?sprava={key}")
        assert "سلوفاكيا" in page and "خبر جديد" not in page and RECENT.isoformat() in page
        with pytest.raises(ValueError):
            m.virtual_page(f"{self.PAGE}?sprava=neexistuje")

    def test_other_sites_are_untouched(self):
        assert m.virtual_page("https://example.com/?sprava=abc") is None and m.virtual_page(self.PAGE) is None

    def test_items_have_different_dedup_hash(self):
        from extract_articles_reworked import canonicalize_url
        assert canonicalize_url(f"{self.PAGE}?sprava=a") != canonicalize_url(f"{self.PAGE}?sprava=b")


def test_failed_site_does_not_stop_others(monkeypatch, tmp_path):
    def broken(ctx, result):
        raise RuntimeError("HTTP 500")

    def works(ctx, result):
        ctx.collect(result, m.Post(url="https://b/1", title="Visite en Slovaquie", text="promotion", day=RECENT))
    monkeypatch.setattr(m, "SITES", (m.Site("sn", "MZV Senegal", "a", broken), m.Site("sn", "Veľvyslanectvo", "b", works)))
    responses, report = m.scan_sites("7d", seen_path=tmp_path / "s.json")
    assert [i["link"] for i in responses["mfa_sn"]["news_results"]] == ["https://b/1"]
    assert [(r["found"], r["error"]) for r in report] == [(0, "HTTP 500"), (1, None)]


def test_ingest_ignores_commercial_words_on_official_sites():
    import ingest_to_dz_news_reworked as ing
    note = lambda url: ing.news_item_to_candidate(
        {"link": url, "title": "Slovaquie : promotion de la coopération"}, "mfa_tn", 1, "x", set()).auto_note
    assert note("https://www.diplomatie.gov.tn/article/fr/a/1") is None
    assert note("https://lapresse.tn/a") == "auto: komerčné (promotion)"


def test_same_title_on_official_site_is_not_merged():
    import ingest_to_dz_news_reworked as ing

    def kept(site):
        items = [{"link": f"{site}/{n}", "title": "Communiqué"} for n in (1, 2)]
        return len(ing.dedupe_candidates([ing.news_item_to_candidate(i, "mfa_mr", 1, "x", set()) for i in items], {}))
    assert kept("https://www.diplomatie.gov.mr/ar/node") == 2
    assert kept("https://www.mfa.gov.dz/fr") == 2 and kept("https://embbratislava.mfa.gov.dz/fr") == 2
    assert kept("https://lapresse.tn") == 1 and kept("https://www.aps.dz") == 1


def test_email_report(tmp_path):
    import scheduler
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"run": {"mfa_sites": [
        {"name": "MZV Tunisko", "domain": "diplomatie.gov.tn", "found": 1, "error": None},
        {"name": "MZV Senegal", "domain": "diplomatie.gouv.sn", "found": 0, "error": "HTTP 500"}]}}), encoding="utf-8")
    line, errors = scheduler.official_sites_report(path)
    assert line == "skontrolované 1 z 2, správy o Slovensku: 1"
    assert errors == ["MZV Senegal (diplomatie.gouv.sn): HTTP 500"]
    path.write_text('{"run": {}}', encoding="utf-8")
    assert scheduler.official_sites_report(path) == (None, [])
    # správy z webov MZV nezakryjú výpadok jazyka v Google News
    assert scheduler.search_languages({"responses_clean": {
        "mfa_mr": {"news_results": [{"link": "a", "language": "ar"}]},
        "q1": {"news_results": [{"link": "b", "language": "fr"}]}}}) == {"fr": 1}
