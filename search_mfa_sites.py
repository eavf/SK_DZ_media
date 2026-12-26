"""
search_mfa_sites.py — správy o Slovensku na weboch ministerstiev zahraničných vecí Tuniska, Nigeru, Mauritánie
a Senegalu a ich veľvyslanectiev príslušných pre SR. Rovnaký princíp ako search_mfa_gov.py (Alžírsko):
číta sa priamo konkrétny web, bez SerpAPI.

Veľvyslanectvá príslušné pre SR (overené 12/2026): Tunisko – Budapešť (vlastný web sa nenašiel),
Niger a Mauritánia – Berlín, Senegal – Varšava.

Každý web má vlastný čítač (SITES):
  tn  diplomatie.gov.tn      stránka je prázdna (React), dáta sú vo verejnom JSON API back.diplomatie.gov.tn
  ne  diplomatie.gouv.ne     RSS (Joomla)                      ambassadeniger.de        jedna stránka = všetky správy
  mr  diplomatie.gov.mr      zoznam bez dátumov (Drupal)       mauretanien-embassy.de   jedna stránka = všetky správy
  sn  diplomatie.gouv.sn     zoznam s dátumami (Drupal)        ambasenegal-pl.com       jedna stránka = všetky správy

Slovensko sa hľadá v celom texte správy, nielen v titulku. Správy bez dátumu platia za nové odo dňa, keď sme ich
prvýkrát videli (SEEN_FILE v bundle/). Weby, kde sú všetky správy na jednej stránke, nemajú odkaz na jednotlivú
správu: dostane adresu stránky s parametrom ?sprava=<kľúč>, web ho ignoruje. Obsah takej adresy, článku
z tuniského webu a správy MZV a veľvyslanectiev Alžírska (celý text je len v arabskej verzii) vyrobí virtual_page(),
ktorú volá extract_articles_reworked.resolve_and_fetch().

Použitie:
    python search_mfa_sites.py [--when 30d] [--country tn] [--output path/to/output.json]
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

import task_status
from config.config import get_settings, init_cli
from search_mfa_gov import article_data, cutoff_dt, save_mfa_bundle
from text_filters import detect_language, slovak_context_terms

log = logging.getLogger("search_mfa_sites")

TIMEOUT = (15, 60)
MAX_PAGES = 60                 # poistka; pri dosiahnutí sa zapíše varovanie
SEEN_FILE = "mfa_sites_seen.json"
ITEM_PARAM = "sprava"
SNIPPET_CHARS = 180

TN_SITE = "https://www.diplomatie.gov.tn"
TN_API = "https://back.diplomatie.gov.tn/index.php/api"
TN_NEWS = 6                    # kategória aktualít; oznamy (7) sa nečítajú: konkurzy, skeny priamo v JSON (12 MB)
TN_COUNTRY_SLOVAKIA = 197      # ministerstvo označuje správy krajinou, ktorej sa týkajú
MR_SITE = "https://www.diplomatie.gov.mr"
SN_SITE = "https://www.diplomatie.gouv.sn"


@dataclass
class Post:
    url: str
    title: str
    text: str = ""
    day: date | None = None    # None = web dátum neuvádza
    about_slovakia: bool = False   # označené webom, aj keď text Slovensko nespomína


@dataclass
class SiteResult:
    posts: list[Post] = field(default_factory=list)   # správy o Slovensku v časovom okne
    checked: int = 0
    latest: date | None = None
    errors: list[str] = field(default_factory=list)

    def seen(self, post: Post) -> None:
        self.checked += 1
        if post.day and post.day <= date.today():
            self.latest = max(self.latest or post.day, post.day)


# ── pomocné ───────────────────────────────────────────────────────────────────

def _get(url: str, *, virtual: bool = True) -> str:
    """Obsah stránky; rovnaký fetch ako pri článkoch (neúplný certifikát, 403, relé). virtual=False: skutočná stránka webu."""
    from extract_articles_reworked import is_robot_check, resolve_and_fetch   # neskorý import: modul importuje nás
    _, _, body, _, _ = resolve_and_fetch(url, timeout=TIMEOUT, virtual=virtual)
    if is_robot_check(body):
        raise RuntimeError("web vrátil kontrolu robotov")
    return body


def _error_text(e: Exception) -> str:
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status:
        return f"HTTP {status}"
    return str(e) if type(e) in (RuntimeError, ValueError) else type(e).__name__


def _terms() -> list[str]:
    return [t.lower() for t in slovak_context_terms(get_settings().search_terms.get("slovakia"))]


def mentions_slovakia(*texts: str | None) -> bool:
    combined = " ".join(t for t in texts if t).lower()
    return any(t in combined for t in _terms())


_DROP_RE = re.compile(r"<(script|style|svg|nav|header|footer|noscript)\b.*?</\1\s*>", re.S | re.I)
_DATA_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
_SECTION_TAG_RE = re.compile(r"<h[12]\b[^>]*>|<hr\b[^>]*>", re.I)
_BLOCK_TAG_RE = re.compile(r"</?(?:h[1-6]|p|div|li|ul|ol|tr|td|table|section|article|br|blockquote)\b[^>]*>", re.I)
_SECTION = "\x01"


def html_blocks(html: str) -> list[str]:
    """Text stránky po odsekoch; hranica medzi správami (nadpis h1/h2, čiara) je samostatný prvok _SECTION."""
    t = _DATA_IMG_RE.sub(" ", _DROP_RE.sub(" ", html or ""))
    t = _SECTION_TAG_RE.sub(f"\n{_SECTION}\n", t)
    t = html_lib.unescape(re.sub(r"<[^>]*>", " ", _BLOCK_TAG_RE.sub("\n", t)))
    out = []
    for line in t.split("\n"):
        line = " ".join(re.sub(r"[\u200b-\u200f\ufeff]", "", line).split())
        if re.fullmatch(r"[-_=*–—\s]{5,}", line):
            line = _SECTION
        if line and not (line == _SECTION and out and out[-1] == _SECTION):
            out.append(line)
    return out


def html_text(html: str) -> str:
    return "\n".join(b for b in html_blocks(html) if b != _SECTION)


_MONTHS = {m: i for i, names in enumerate((
    ("janvier", "january"), ("février", "fevrier", "february"), ("mars", "march"), ("avril", "april"),
    ("mai", "may"), ("juin", "june"), ("juillet", "july"), ("août", "aout", "august"),
    ("septembre", "september"), ("octobre", "october"), ("novembre", "november"),
    ("décembre", "decembre", "december")), start=1) for m in names}
_DATE_RE = re.compile(
    r"(?<!\d)(?:(?P<d1>\d{1,2})\s*[-/.]\s*(?P<m1>\d{1,2})\s*[-/.]\s*(?P<y1>20\d\d)"
    r"|(?P<y2>20\d\d)\s*[-/.]\s*(?P<m2>\d{1,2})\s*[-/.]\s*(?P<d2>\d{1,2})"
    r"|(?P<d3>\d{1,2})(?:er|st|nd|rd|th)?\s+(?P<m3>" + "|".join(_MONTHS) + r")\s+(?P<y3>20\d\d))(?!\d)", re.I)


def find_date(text: str) -> date | None:
    """Prvý dátum v texte, ktorý nie je v budúcnosti (pozvánky spomínajú aj termín podujatia)."""
    for m in _DATE_RE.finditer(text or ""):
        g = m.groupdict()
        n = next(i for i in "123" if g[f"y{i}"])
        month = _MONTHS[g["m3"].lower()] if n == "3" else int(g[f"m{n}"])
        try:
            found = date(int(g[f"y{n}"]), month, int(g[f"d{n}"]))
        except ValueError:
            continue
        if found <= date.today():
            return found
    return None


def _parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat((value or "")[:10])
    except ValueError:
        return None


def snippet(text: str) -> str:
    """Úsek okolo prvej zmienky o Slovensku, inak začiatok textu."""
    flat = " ".join((text or "").split())
    low = flat.lower()
    hits = [i for i in (low.find(t) for t in _terms()) if i >= 0]
    start = max(0, min(hits) - SNIPPET_CHARS) if hits else 0
    end = min(len(flat), (min(hits) if hits else 0) + SNIPPET_CHARS)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


# ── zapamätané správy bez dátumu ──────────────────────────────────────────────

class Seen:
    """{url: {"first": deň prvého videnia, "sk": spomína Slovensko}} — správy bez dátumu na webe."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, dict] = {}
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("%s sa nedá načítať (%s) — správy bez dátumu budú znova považované za nové",
                        path, type(e).__name__)

    def get(self, url: str) -> dict | None:
        return self.data.get(url)

    def add(self, url: str, sk: bool) -> date:
        entry = self.data.setdefault(url, {"first": date.today().isoformat()})
        entry["sk"] = sk
        return date.fromisoformat(entry["first"])

    def save(self) -> None:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("%s sa nedá uložiť: %s", self.path, type(e).__name__)


@dataclass
class Context:
    cutoff: date
    seen: Seen

    def collect(self, result: SiteResult, post: Post) -> None:
        """Započíta správu a ponechá ju, ak je o Slovensku a v časovom okne."""
        result.seen(post)
        sk = post.about_slovakia or mentions_slovakia(post.title, post.text)
        day = post.day or self.seen.add(post.url, sk)
        if sk and day >= self.cutoff:
            result.posts.append(post)

    def skip_undated(self, url: str) -> bool:
        """Správu bez dátumu netreba znova sťahovať: už vieme, že nie je o Slovensku alebo je mimo okna."""
        known = self.seen.get(url)
        return bool(known) and (not known.get("sk") or date.fromisoformat(known["first"]) < self.cutoff)


def _article_text(url: str) -> str:
    """Text samostatnej stránky so správou (bez menu a zoznamu ďalších správ)."""
    from extract_articles_reworked import extract_text_and_metadata
    return extract_text_and_metadata(_get(url))[0] or ""


# ── Tunisko: JSON API ─────────────────────────────────────────────────────────

_TN_ARTICLE_RE = re.compile(r"^/article/(fr|ar|en)/.*?/?(\d+)/?$")
_AR_RE = re.compile(r"[\u0600-\u06FF]")


def _tn_language(post: dict) -> str:
    """Francúzska verzia, ak existuje (v poli title_fr býva aj arabský titulok), inak arabská."""
    title = post.get("title_fr") or ""
    return "fr" if title and not _AR_RE.search(title) and (post.get("full_text_fr") or post.get("short_text_fr")) else "ar"


def _tn_body(post: dict, lang: str) -> str:
    return post.get(f"full_text_{lang}") or post.get(f"short_text_{lang}") or ""


def _tn_url(post: dict, lang: str) -> str:
    # web číta len číslo na konci, názov v adrese je pre človeka
    title = unicodedata.normalize("NFKD", post.get("title_fr") or post.get("title_en") or "")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title.encode("ascii", "ignore").decode()).strip("-")[:80].strip("-")
    return f"{TN_SITE}/article/{lang}/{slug or 'article'}/{post['id']}"


def _tn_day(post: dict) -> date | None:
    return _parse_day(post.get("published_at")) or _parse_day(post.get("created_at"))


def _tn_post(p: dict) -> Post:
    lang = _tn_language(p)
    # Slovensko sa hľadá vo všetkých jazykoch, preklady na webe bývajú neúplné
    texts = [html_text(_tn_body(p, x)) for x in ("fr", "ar", "en")]
    titles = [p.get(f"title_{x}") or "" for x in ("fr", "ar", "en")]
    return Post(url=_tn_url(p, lang), day=_tn_day(p), text=html_text(_tn_body(p, lang)),
                title=" ".join((p.get(f"title_{lang}") or next(filter(None, titles), "")).split()),
                about_slovakia=p.get("country_id") == TN_COUNTRY_SLOVAKIA or mentions_slovakia(*titles, *texts))


def read_tunisia(ctx: Context, result: SiteResult) -> None:
    # správy, ktoré ministerstvo označilo krajinou Slovensko (z každej kategórie)
    done = set()
    for p in json.loads(_get(f"{TN_API}/get-posts/{TN_COUNTRY_SLOVAKIA}")).get("data") or []:
        done.add(p["id"])
        ctx.collect(result, _tn_post(p))
    for page in range(1, MAX_PAGES + 1):
        data = json.loads(_get(f"{TN_API}/get-posts-category/{TN_NEWS}?page={page}&limit=5"))
        items = data.get("data") or []
        if page == 1 and not items:
            raise RuntimeError("API nevrátilo žiadne aktuality (zmena webu?)")
        for p in items:
            if p["id"] not in done:
                done.add(p["id"])
                ctx.collect(result, _tn_post(p))
        days = [d for d in map(_tn_day, items) if d]
        if not items or (days and min(days) < ctx.cutoff) or page >= (data.get("meta") or {}).get("last_page", 1):
            return
    log.warning("[diplomatie.gov.tn] dosiahnutý limit %s strán, staršie správy chýbajú", MAX_PAGES)


def _tn_page(lang: str, post_id: str) -> str:
    post = (json.loads(_get(f"{TN_API}/post/{post_id}")).get("post")) or {}
    if not post:
        raise ValueError(f"správa {post_id} na webe ministerstva už nie je")
    if not html_text(_tn_body(post, lang)):
        lang = _tn_language(post)
    blocks = [b for b in html_blocks(_tn_body(post, lang)) if b != _SECTION]
    if post.get("country_id") == TN_COUNTRY_SLOVAKIA and not mentions_slovakia(*blocks):
        blocks.append("Pays / البلد: Slovaquie")      # inak by správu vyradila kontrola slovenského kontextu
    return build_page(post.get(f"title_{lang}") or "", blocks, _tn_day(post), lang)


# ── Niger: RSS ────────────────────────────────────────────────────────────────

NE_FEEDS = ("https://diplomatie.gouv.ne/index.php/le-ministere/actualites?format=feed&type=rss",
            "https://diplomatie.gouv.ne/index.php/communiques-maec?format=feed&type=rss")


def read_niger(ctx: Context, result: SiteResult) -> None:
    from email.utils import parsedate_to_datetime
    for feed in NE_FEEDS:
        for item in ElementTree.fromstring(_get(feed).lstrip("\ufeff \r\n").encode("utf-8")).iter("item"):
            try:
                day = parsedate_to_datetime(item.findtext("pubDate") or "").date()
            except (TypeError, ValueError):
                day = None
            url = (item.findtext("link") or "").strip()
            if url:
                ctx.collect(result, Post(url=url, title=" ".join((item.findtext("title") or "").split()),
                                         text=html_text(item.findtext("description") or ""), day=day))


# ── Mauritánia a Senegal: Drupal ──────────────────────────────────────────────

_LINK_RE = re.compile(r'<a\b[^>]*href="(?P<href>[^"]+)"[^>]*>(?P<title>[^<]+)</a>')


def _absolute(site: str, href: str) -> str:
    """Tá istá správa má v zozname adresu s /index.php aj bez nej → vždy bez."""
    return site + re.sub(r"^/index\.php(?=/)", "", html_lib.unescape(href)) if href.startswith("/") else href


def _list_rows(html: str, row_start: str) -> list[tuple[str, str, str]]:
    """[(odkaz, titulok, HTML riadku)] zo zoznamu správ; riadky sa delia podľa značky row_start."""
    out = []
    for row in html.split(row_start)[1:]:
        m = _LINK_RE.search(row)
        if m:
            out.append((m["href"], " ".join(html_lib.unescape(m["title"]).split()), row))
    return out


def read_mauritania(ctx: Context, result: SiteResult) -> None:
    for lang in ("ar", "fr"):
        rows = [(h, t) for h, t, _ in _list_rows(_get(f"{MR_SITE}/{lang}/actualites"),
                                                 '<li><div class="views-field views-field-field-image">')]
        if not rows:
            raise RuntimeError(f"zoznam správ ({lang}) je prázdny (zmena webu?)")
        for href, title in rows:
            url = _absolute(MR_SITE, href)
            if ctx.skip_undated(url):
                result.checked += 1
                continue
            ctx.collect(result, Post(url=url, title=title, text=_article_text(url)))


def read_senegal(ctx: Context, result: SiteResult) -> None:
    for page in range(MAX_PAGES):
        rows = _list_rows(_get(f"{SN_SITE}/actualites" + (f"?page={page}" if page else "")), 'class="une-actualite"')
        if not rows and not page:
            raise RuntimeError("zoznam aktualít je prázdny (zmena webu?)")
        days = []
        for href, title, row in rows:
            m = re.search(r'date-publication">\s*(\d{4}-\d{2}-\d{2})', row)
            post = Post(url=_absolute(SN_SITE, href), title=title, day=_parse_day(m[1]) if m else None)
            if post.day:
                days.append(post.day)
            if ctx.skip_undated(post.url) or (post.day and post.day < ctx.cutoff):
                result.seen(post)
                continue
            post.text = _article_text(post.url)
            ctx.collect(result, post)
        if not rows or not days or min(days) < ctx.cutoff:
            break
    else:
        log.warning("[diplomatie.gouv.sn] dosiahnutý limit %s strán, staršie správy chýbajú", MAX_PAGES)
    # komuniké nemajú v zozname dátum
    for href, title, row in _list_rows(_get(f"{SN_SITE}/communique"), 'views-view-responsive-grid__item-inner"'):
        url = _absolute(SN_SITE, href)
        if ctx.skip_undated(url):
            result.checked += 1
            continue
        ctx.collect(result, Post(url=url, title=title, text=_article_text(url)))


# ── veľvyslanectvá: všetky správy na jednej stránke ───────────────────────────

EMBASSY_PAGES = {
    "ne": ("https://ambassadeniger.de/actualites", "https://ambassadeniger.de/communiques"),
    "mr": ("https://mauretanien-embassy.de/index.php/ar/embassy-ar/ambassador-ar",
           "https://mauretanien-embassy.de/index.php/ar/werbung"),
    "sn": ("https://ambasenegal-pl.com/activites/", "https://ambasenegal-pl.com/annonces/"),
}
_NEIGHBOURS = 3      # koľko susedných odsekov patrí k odseku so zmienkou (najviac po hranicu správy)


def slovak_passages(html: str) -> dict[str, list[str]]:
    """{kľúč: odseky} — úseky stránky okolo zmienok o Slovensku. Kľúč závisí len od odseku so zmienkou,
    takže sa nezmení, keď na stránku pribudnú ďalšie správy."""
    blocks = html_blocks(html)
    out: dict[str, list[str]] = {}
    end = 0
    for i, block in enumerate(blocks):
        if i < end or not mentions_slovakia(block):
            continue
        start = i
        while start > max(end, i - _NEIGHBOURS) and blocks[start - 1] != _SECTION and not _starts_with_date(blocks[start]):
            start -= 1
        end = i + 1
        while end < min(len(blocks), i + 1 + _NEIGHBOURS) and blocks[end] != _SECTION and not _starts_with_date(blocks[end]):
            end += 1
        key = hashlib.sha256(re.sub(r"\W+", " ", block.lower()).strip().encode("utf-8")).hexdigest()[:12]
        out.setdefault(key, blocks[start:end])
    return out


def _starts_with_date(block: str) -> bool:
    return bool(_DATE_RE.match(block))


def _passage_post(page: str, key: str, blocks: list[str]) -> Post:
    at = next(i for i, b in enumerate(blocks) if mentions_slovakia(b))
    nearest = sorted(range(len(blocks)), key=lambda i: (abs(i - at), i))
    title = blocks[at]
    if len(title) > 140:
        title = title[:140].rsplit(" ", 1)[0] + "…"
    return Post(url=f"{page}?{ITEM_PARAM}={key}", title=title, text="\n".join(blocks),
                day=next(filter(None, (find_date(blocks[i]) for i in nearest)), None))


def read_embassy(code: str) -> Callable[[Context, SiteResult], None]:
    def read(ctx: Context, result: SiteResult) -> None:
        for page in EMBASSY_PAGES[code]:
            html = _get(page)
            blocks = html_blocks(html)
            if len(blocks) < 5:
                raise RuntimeError(f"stránka je prázdna (zmena webu?): {page}")
            result.checked += 1
            days = [d for d in map(find_date, blocks) if d]
            result.latest = max([*days, *([result.latest] if result.latest else [])], default=None)
            for key, passage in slovak_passages(html).items():
                ctx.collect(result, _passage_post(page, key, passage))
    return read


# ── stránka jednej správy pre extrakciu ───────────────────────────────────────

def build_page(title: str, blocks: Iterable[str], day: date | None, lang: str | None) -> str:
    esc = html_lib.escape
    meta = f'<meta property="article:published_time" content="{day.isoformat()}">' if day else ""
    return (f'<!DOCTYPE html><html lang="{lang or ""}"><head><meta charset="utf-8"><title>{esc(title)}</title>{meta}</head>'
            f'<body><article><h1>{esc(title)}</h1>' + "".join(f"<p>{esc(b)}</p>" for b in blocks) + "</article></body></html>")


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def virtual_page(url: str) -> str | None:
    """HTML jednej správy pre adresy, kde ho web sám neposkytne; None = bežná stránka, stiahni ju normálne."""
    p = urlparse(url)
    if _host(url) == _host(TN_SITE):
        m = _TN_ARTICLE_RE.match(p.path)
        return _tn_page(m[1], m[2]) if m else None
    if f".{_host(url)}".endswith(".mfa.gov.dz"):
        data = article_data(url, lambda u: _get(u, virtual=False))
        return data and build_page(data["title"], [b for b in html_blocks(data["html"]) if b != _SECTION] or [data["title"]],
                                   _parse_day(data["day"]), data["lang"])
    key = (parse_qs(p.query).get(ITEM_PARAM) or [None])[0]
    if not key or _host(url) not in {_host(x) for pages in EMBASSY_PAGES.values() for x in pages}:
        return None
    page = p._replace(query="").geturl()
    blocks = slovak_passages(_get(page)).get(key)
    if not blocks:
        raise ValueError("správa na stránke veľvyslanectva už nie je")
    post = _passage_post(page, key, blocks)
    return build_page(post.title, blocks, post.day, detect_language(post.text))


# ── prehľadanie všetkých webov ────────────────────────────────────────────────

@dataclass(frozen=True)
class Site:
    country: str
    name: str
    domain: str
    read: Callable[[Context, SiteResult], None]


SITES = (
    Site("tn", "MZV Tunisko", "diplomatie.gov.tn", read_tunisia),
    Site("ne", "MZV Niger", "diplomatie.gouv.ne", read_niger),
    Site("ne", "Veľvyslanectvo Nigeru v Berlíne", "ambassadeniger.de", read_embassy("ne")),
    Site("mr", "MZV Mauritánia", "diplomatie.gov.mr", read_mauritania),
    Site("mr", "Veľvyslanectvo Mauritánie v Berlíne", "mauretanien-embassy.de", read_embassy("mr")),
    Site("sn", "MZV Senegal", "diplomatie.gouv.sn", read_senegal),
    Site("sn", "Veľvyslanectvo Senegalu vo Varšave", "ambasenegal-pl.com", read_embassy("sn")),
)


def is_official_site(domain: str | None) -> bool:
    """Web ministerstva alebo veľvyslanectva zo SITES — komerčné slová („promotion des relations“) tu neplatia."""
    d = (domain or "").lower().split(":")[0].removeprefix("www.")
    return any(d == s.domain for s in SITES)


DZ_SITES = ("mfa.gov.dz", "embbratislava.mfa.gov.dz")


def has_repeated_titles(domain: str | None) -> bool:
    """Weby, kde rovnaký titulok neznamená tú istú správu, takže sa podľa neho nesmie zlučovať: SITES („Communiqué“,
    „بيان“) a MZV Alžírska s veľvyslanectvom v Bratislave (Google dáva jeho správam ako titulok názov webu)."""
    d = (domain or "").lower().split(":")[0].removeprefix("www.")
    return d in DZ_SITES or is_official_site(d)


def post_to_news_result(post: Post, site: Site) -> dict:
    out = {"link": post.url, "title": post.title, "snippet": snippet(post.text), "source": site.domain}
    lang = detect_language(f"{post.title} {post.text}")
    if lang:
        out["language"] = lang
    if post.day:
        out["date"] = out["published_at"] = post.day.isoformat()
    return out


def scan_sites(when: str, country: str | None = None, *, seen_path: Path | None = None) -> tuple[dict[str, dict], list[dict]]:
    """({'mfa_tn': {'news_results': […]}, …}, stav webov). Chyba jedného webu ostatné nezastaví."""
    ctx = Context(cutoff_dt(when).date(), Seen(seen_path or get_settings().paths.bundle_dir / SEEN_FILE))
    responses: dict[str, dict] = {}
    report = []
    for site in SITES:
        if country and site.country != country:
            continue
        result = SiteResult()
        try:
            site.read(ctx, result)
        except Exception as e:
            result.errors.append(_error_text(e))
            log.warning("[%s] %s: %s", site.domain, type(e).__name__, e)
        log.info("[%s] skontrolované: %s, najnovšia správa: %s, o Slovensku: %s", site.domain, result.checked,
                 result.latest or "?", len(result.posts))
        for post in result.posts:
            log.info("  ✓ [%s] %s", post.day or "bez dátumu", post.title[:80])
        responses.setdefault(f"mfa_{site.country}", {"news_results": []})["news_results"] += [
            post_to_news_result(p, site) for p in result.posts]
        report.append({"country": site.country, "name": site.name, "domain": site.domain, "checked": result.checked,
                       "found": len(result.posts), "latest": result.latest.isoformat() if result.latest else None,
                       "error": "; ".join(result.errors) or None})
    ctx.seen.save()
    return responses, report


def main() -> None:
    _, paths, logger = init_cli("search_mfa_sites")
    ap = argparse.ArgumentParser(description="Správy o Slovensku na weboch MZV a veľvyslanectiev TN, NE, MR, SN.")
    ap.add_argument("--when", default="30d", help="Časové okno: 7d, 30d, 90d… (default 30d)")
    ap.add_argument("--country", choices=sorted({x.country for x in SITES}), help="Len jedna krajina")
    ap.add_argument("--output", default=None, help="Výstupný JSON (inak bundle/runs/mfa_…)")
    args = ap.parse_args()

    task = task_status.start("search", "weby ministerstiev ostatných krajín")
    responses, report = scan_sites(args.when, args.country)
    found = sum(r["found"] for r in report)
    now = datetime.now(timezone.utc)
    bundle = {
        "run": {"timestamp": int(now.timestamp()), "generated_at": now.isoformat(), "source": "mfa_sites",
                "when": args.when, "results_count": found, "mfa_sites": report},
        "responses_clean": responses,
        "responses_raw": responses,
    }
    save_mfa_bundle(bundle, paths, logger, args.output)
    for r in report:
        if r["error"]:
            logger.error("%s (%s): %s", r["name"], r["domain"], r["error"])
    errors = sum(bool(r["error"]) for r in report)
    task.finish(f"správy o Slovensku {found}" + (f", nedostupné weby {errors} z {len(report)}" if errors else ""), ok=not errors)
    logger.info("Hotovo: weby %s, správy o Slovensku %s, chyby %s", len(report), found, errors)


if __name__ == "__main__":
    main()
