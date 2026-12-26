from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

import urllib3
import requests
import trafilatura
import fitz  # pymupdf

try:
    # napodobňuje TLS/HTTP2 odtlačok Chrome — prejde cez Akamai/Cloudflare ochranu, ktorá blokuje requests
    from curl_cffi import requests as cffi_requests
except ImportError:  # pragma: no cover — voliteľná závislosť
    cffi_requests = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

import logging

from config.config import get_settings
from search_mfa_sites import is_official_site, virtual_page
from text_filters import detect_language, find_bad_word, slovak_context_terms, text_language

s = get_settings()
log = logging.getLogger("extract_articles")

DEBUG_HTML_DIR = s.paths.bundle_dir / "debug_html"
DEBUG_HTML_DIR.mkdir(parents=True, exist_ok=True)

# Parametre odstránené z URL pred dedupom — z config/url_cleanup.json, fallback ak chýba
DROP_QUERY_KEYS = set(s.drop_query_keys or ()) or {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "fbclid", "yclid", "mc_cid", "mc_eid", "ref", "ref_src",
}

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0 Safari/537.36"
)

REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "fr,en;q=0.8,ar;q=0.7",
}

AGGREGATOR_DOMAINS = {"msn.com"}


@dataclass
class CandidateArticle:
    url: str
    title: str | None = None
    source: str | None = None
    snippet: str | None = None
    published_at_search: str | None = None
    query_key: str | None = None
    query_text: str | None = None
    origin_file: str | None = None
    origin_path: str | None = None
    position: int | None = None
    raw: dict[str, Any] | None = None


@dataclass
class ExtractionResult:
    url: str
    url_canonical: str
    url_hash: str
    final_url: str | None
    final_url_canonical: str | None
    final_url_hash: str | None
    domain: str | None
    domain_root: str | None
    title_search: str | None
    source_search: str | None
    snippet_search: str | None
    published_at_search: str | None
    query_key: str | None
    query_text: str | None
    origin_file: str | None
    origin_path: str | None
    position: int | None
    extraction_ok: bool
    fetch_error: str | None
    http_status: int | None
    extracted_at: str
    content_text: str | None = None
    content_hash: str | None = None
    extracted_chars: int = 0
    published_at_real: str | None = None
    lang_detected: str | None = None
    preferred_source: bool = False
    source_rank: int = 0
    matched_topics: list[str] | None = None
    matched_keywords: dict[str, list[str]] | None = None
    raw_search_result: dict[str, Any] | None = None
    is_commercial: bool = False
    commercial_word: str | None = None  # nájdené komerčné slovo (pre relevance_note)
    no_slovak_context: bool = False


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_hex(k: str) -> str:
    return hashlib.sha256(k.encode("utf-8")).hexdigest()


def domain_root(netloc: str) -> str:
    n = (netloc or "").lower()
    if n.startswith("www."):
        n = n[4:]
    parts = n.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return n


def find_bad_path_marker(url: str | None) -> str | None:
    """Prvý marker z url_cleanup.json → bad_path_markers v kanonickej URL (vyhľadávanie, tagy, zápasy…), inak None."""
    if not url:
        return None
    low = canonicalize_url(url).lower()
    return next((m for m in sorted(s.bad_path_markers or ()) if m in low), None)


# articles.url_canonical / final_url_canonical sú varchar(1024); odkazy google.com/goto?url=… majú aj 1300+ znakov.
# Hash sa počíta z celej URL (dedup sa nemení), do stĺpca ide skrátená — inak INSERT zhodí celý ingest (11/2026).
URL_CANONICAL_MAX = 1024


def fit_canonical(canon: str | None) -> str | None:
    """Kanonická URL skrátená na dĺžku stĺpca (len na uloženie; hash počítaj z neskrátenej)."""
    return canon[:URL_CANONICAL_MAX] if canon else canon


def canonicalize_url(url: str) -> str:
    """Kľúč pre dedup (url_hash / final_url_hash), nie adresa na fetch.

    https (aj pre http), bez www., bez trackovacích parametrov, zoradené query, bez koncovej lomky.
    Pri zmene pravidiel treba prepočítať uložené hashe (pozri normalize_url_scheme.py).
    """
    if not url:
        return ""
    p = urlparse(url.strip())
    scheme = (p.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"

    netloc = (p.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    q = []
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        if k in DROP_QUERY_KEYS:
            continue
        q.append((k, v))
    q.sort()
    query = urlencode(q, doseq=True)

    path = p.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]

    return urlunparse((scheme, netloc, path, "", query, ""))


def parse_dt(v: Any) -> str | None:
    if not v:
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except Exception:
            return str(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def is_js_shell(html: str) -> bool:
    h = (html or "").lower()
    if '<div id="root"' in h and 'bundles/v1/views/latest' in h:
        return True
    if 'data-ssr-entry' in h and 'ssr-service-entry' in h:
        return True
    return False


# Kontrola robotov so stavom 200 (12/2026: LiteSpeed reCAPTCHA na viacerých alžírskych weboch) — nie je to článok.
# Zvyčajne prechodná, preto sa stiahnutie opakuje v ďalších behoch (extract_bulk.TRANSIENT_ERROR_SQL).
_ROBOT_CHECK_MARKERS = ('id="lsrecaptcha-form"', "verifying that you are not a robot", "<title>just a moment...</title>")


def is_robot_check(html: str | None) -> bool:
    h = (html or "").lower()
    return any(m in h for m in _ROBOT_CHECK_MARKERS)


# (connect, read) v sekundách — niektoré alžírske weby generujú stránku pri prvom otvorení
# aj desiatky sekúnd (potom ju majú v cache), preto dlhší read timeout
FETCH_TIMEOUT: tuple[int, int] = (15, 60)


# Relé: HTTP proxy (tinyproxy) v Alžírsku dostupná cez VPN (FETCH_RELAY_PROXY, napr. http://proxy.example:8888).
# Niektoré alžírske weby zo Slovenska nejdú (timeout, 403), z alžírskej IP áno. Domény z FETCH_RELAY_DOMAINS
# idú rovno cez relé, ostatné len keď priame stiahnutie zlyhá timeoutom, chybou spojenia alebo 403/451.
RELAY_TIMEOUT: tuple[int, int] = (10, 90)   # spojenie s proxy cez VPN; čítanie: stratová linka DZ→SK
RELAY_STATUSES = (403, 451)


def _relay_proxy() -> str | None:
    return os.getenv("FETCH_RELAY_PROXY", "").strip() or None


def _relay_domains() -> list[str]:
    return [d.strip().lower().removeprefix("www.") for d in os.getenv("FETCH_RELAY_DOMAINS", "").split(",") if d.strip()]


def wants_relay(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in _relay_domains())


def _relay_worthy(e: Exception) -> bool:
    if isinstance(e, requests.HTTPError):
        return e.response is not None and e.response.status_code in RELAY_STATUSES
    return isinstance(e, (requests.Timeout, requests.ConnectionError))


def _fetch_impersonated(url: str, timeout: tuple[int, int],
                        proxy: str | None = None) -> tuple[str, int, str, str, bytes]:
    """Fetch cez curl_cffi s odtlačkom Chrome. Chybový stav vyhodí ako requests.HTTPError (rovnako ako requests)."""
    kw = {"proxies": {"http": proxy, "https": proxy}} if proxy else {}
    resp = cffi_requests.get(url, impersonate="chrome", timeout=timeout, allow_redirects=True, verify=False, **kw)
    if resp.status_code >= 400:
        err = requests.Response()
        err.status_code, err.reason, err.url = resp.status_code, resp.reason or "", str(resp.url)
        err.raise_for_status()
    content_type = resp.headers.get("Content-Type", "")
    return str(resp.url), resp.status_code, resp.text, content_type, resp.content


def _fetch(url: str, timeout: tuple[int, int], proxy: str | None = None) -> tuple[str, int, str, str, bytes]:
    sess = requests.Session()
    sess.headers.update(REQUEST_HEADERS)
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    try:
        resp = sess.get(url, allow_redirects=True, timeout=timeout)
    except requests.exceptions.SSLError:
        log.warning("SSL verify failed, retrying without verify: %s", url)
        resp = sess.get(url, allow_redirects=True, timeout=timeout, verify=False)

    # 403 býva ochrana proti botom (Akamai, Cloudflare), ktorá spozná requests podľa TLS odtlačku
    if resp.status_code == 403 and cffi_requests is not None:
        log.info("403 → skúšam curl_cffi (impersonate chrome): %s", resp.url)
        try:
            return _fetch_impersonated(resp.url, timeout, proxy)
        except requests.HTTPError:
            raise
        except Exception as e:
            log.warning("curl_cffi zlyhal (%s: %s), ponechávam 403: %s", type(e).__name__, e, resp.url)

    resp.raise_for_status()
    content_type = resp.headers.get("Content-Type", "")
    if "json" in content_type.lower():
        resp.encoding = "utf-8"     # inak requests háda kódovanie z celej odpovede (pri veľkej odpovedi minúty)
    return resp.url, resp.status_code, resp.text, content_type, resp.content


def resolve_and_fetch(url: str, timeout: tuple[int, int] | None = None, *,
                      virtual: bool = True) -> tuple[str, int, str, str, bytes]:
    timeout = timeout or FETCH_TIMEOUT
    # MZV Tuniska (React, dáta v API), MZV a veľvyslanectvá Alžírska (text len v arabskej verzii) a weby
    # veľvyslanectiev ostatných krajín, kde sú všetky správy na jednej stránke; virtual=False = skutočná stránka webu
    page = virtual_page(url) if virtual else None
    if page is not None:
        return url, 200, page, "text/html; charset=utf-8", page.encode("utf-8")
    proxy = _relay_proxy()
    if proxy and wants_relay(url):
        log.info("relé (doména v FETCH_RELAY_DOMAINS): %s", url)
        try:
            return _fetch(url, RELAY_TIMEOUT, proxy)
        except requests.ConnectionError as e:
            # relé nedostupné (VPN dole, zariadenie vypnuté) — web niekedy ide aj priamo zo SK
            log.warning("relé nedostupné (%s: %s) → skúšam priamo: %s", type(e).__name__, e, url)
            try:
                return _fetch(url, timeout)
            except requests.HTTPError as direct:
                if direct.response is None or direct.response.status_code not in RELAY_STATUSES:
                    raise
                # web blokuje len adresy mimo Alžírska: príčinou je relé, nie článok → prechodná chyba, zopakuje sa
                raise e from direct
    try:
        return _fetch(url, timeout)
    except requests.RequestException as e:
        if not proxy or not _relay_worthy(e):
            raise
        log.info("%s → skúšam relé: %s", type(e).__name__, url)
        try:
            return _fetch(url, RELAY_TIMEOUT, proxy)
        except requests.HTTPError as relay_err:
            if relay_err.response is not None and relay_err.response.status_code in RELAY_STATUSES:
                raise e from relay_err     # blokované aj z DZ → pôvodná chyba (final_url z priameho pokusu)
            raise                          # skutočná odpoveď webu z DZ (napr. 404)
        except requests.RequestException as relay_err:
            log.warning("relé zlyhalo (%s: %s): %s", type(relay_err).__name__, relay_err, url)
            raise e from relay_err


_DSPACE_BITSTREAM_RE = re.compile(r"/bitstreams/([0-9a-f-]{36})/download", re.I)
_DSPACE_HANDLE_RE = re.compile(r"/bitstream/handle/(\d+/\d+)/", re.I)


def is_dspace_shell(html: str) -> bool:
    """DSpace 7 (Angular) vráti na odkaz na súbor len prázdnu stránku s <title>DSpace</title>."""
    h = (html or "").lower()
    return len(h) < 5000 and "<title>dspace</title>" in h


def dspace_content_url(url: str, timeout: tuple[int, int] | None = None) -> str | None:
    """URL súboru cez REST API DSpace 7 pre odkaz z univerzitného repozitára (inak None).

    /bitstreams/<uuid>/download            → /server/api/core/bitstreams/<uuid>/content
    /bitstream/handle/<h>/<name>?sequence=N → vyhľadanie podľa handle (REST) → _links.content.href
    """
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}/server/api/core/bitstreams"
    m = _DSPACE_BITSTREAM_RE.search(p.path)
    if m:
        return f"{base}/{m.group(1)}/content"
    m = _DSPACE_HANDLE_RE.search(p.path)
    if not m:
        return None
    seq = (parse_qs(p.query).get("sequence") or ["1"])[0]
    resp = requests.get(f"{base}/search/byItemHandle", params={"handle": m.group(1), "sequence": seq},
                        headers=REQUEST_HEADERS, timeout=timeout or FETCH_TIMEOUT, verify=False)
    resp.raise_for_status()
    return ((resp.json().get("_links") or {}).get("content") or {}).get("href")


def extract_text_from_pdf(content: bytes, url: str = "") -> str | None:
    try:
        doc = fitz.open(stream=content, filetype="pdf")
        sk_terms = slovak_context_terms(s.search_terms.get("slovakia"))

        all_pages = [page.get_text() for page in doc]
        doc.close()

        if sk_terms:
            sk_pages = [
                t for t in all_pages
                if any(term.lower() in t.lower() for term in sk_terms)
            ]
            if sk_pages:
                log.info("PDF SK-filter: %s/%s stránok obsahuje SK termíny url=%s",
                         len(sk_pages), len(all_pages), url)
                return "\n".join(sk_pages).strip() or None

        # Žiadna SK stránka — vrátime celý text, no_slovak_context sa nastaví downstream
        return "\n".join(all_pages).strip() or None

    except Exception as e:
        log.warning("PDF extraction error url=%s err=%s", url, e)
        return None


def is_legacy_arabic_encoding(text: str) -> bool:
    """Detekuje starý proprietárny arabský font encoding (AXT a pod.) — garbled text.

    Heuristika: text má veľmi málo Unicode arabských znakov, veľa legacy encoding
    sekvencií (napr. 'Gd' = ال, 'GC' = أ, 'GE' = إ) a málo čitateľného Latin textu.
    Francúzsko-arabské noviny s dominantným francúzskym textom sa nevylučujú.
    """
    if not text or len(text) < 200:
        return False
    non_ws = sum(1 for c in text if not c.isspace())
    if non_ws == 0:
        return False
    arabic = sum(1 for c in text if '\u0600' <= c <= '\u06FF')
    lowercase_basic = sum(1 for c in text if 'a' <= c <= 'z')
    arabic_ratio = arabic / non_ws
    lowercase_ratio = lowercase_basic / non_ws
    legacy_markers = text.count('Gd') + text.count('GC') + text.count('GE')
    return arabic_ratio < 0.05 and legacy_markers > 100 and lowercase_ratio < 0.30


# ── dátum publikácie ──────────────────────────────────────────────────────────

# Weby, kde má HTML všetkých článkov rovnaký (nesprávny) dátum zo šablóny → platí dátum z vyhľadávania.
# elmoudjahid.dz: 12 článkov z 6–12/2026 malo 26. 4. alebo 8. 5. 2026.
# casbahtribune.dz: arabské články z 11/2026 mali 5. 4. 2023 (pevný čas v kóde stránky).
UNRELIABLE_DATE_DOMAINS = {"elmoudjahid.dz", "casbahtribune.dz"}

# aps.dz (Next.js): dáta stránky obsahujú dátumy menu (kategórie z 4. 3. 2024) aj iných článkov;
# len pri zobrazenom článku nasleduje za publish_date celý text (fulltext). Úvodzovky sú v zdroji escapované.
_EMBEDDED_ARTICLE_DATE_RE = re.compile(
    r'publish_date\\?":\\?"([^"\\]+)\\?",\\?"modified_date\\?":[^,]*,\\?"is_protected\\?":[^,]*,\\?"fulltext')


# <meta itemprop="copyrightYear" content="2026">: knižnica z roka urobí 1. 1. 2026 a <time datetime="…"> už nehľadá (sarih.dz)
_COPYRIGHT_YEAR_RE = re.compile(r"<meta\b[^>]*\bcopyrightYear\b[^>]*>", re.I)


def html_published_date(html: str, meta: Any = None) -> str | None:
    """Dátum publikácie zo stránky (ISO), alebo None.

    meta musí byť z extract_metadata(extensive=False): predvolený režim háda dátum z ľubovoľného textu
    (menu, pätička) a vracal nezmysly ako 1. 1. 2013 alebo 1. 1. bežného roka.
    """
    m = _EMBEDDED_ARTICLE_DATE_RE.search(html or "")
    if m:
        try:    # čas je v UTC, deň sa počíta podľa Alžírska; ako pri iných weboch sa ukladá len deň
            day = datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).astimezone(ZoneInfo("Africa/Algiers"))
            return parse_dt(day.strftime("%Y-%m-%d"))
        except ValueError:
            pass
    found = getattr(meta, "date", None)
    if str(found or "").endswith("-01-01") and _COPYRIGHT_YEAR_RE.search(html or ""):
        # bez roka autorských práv: presný dátum zo stránky (aj skutočný 1. január), inak None → dátum z vyhľadávania
        meta = trafilatura.metadata.extract_metadata(_COPYRIGHT_YEAR_RE.sub("", html), extensive=False)
        found = getattr(meta, "date", None)
    return parse_dt(found)


def choose_published(html_date: str | None, search_date: str | None) -> tuple[str | None, str | None]:
    """(dátum, published_conf) z dátumu stránky a vyhľadávania, oba 'YYYY-MM-DD HH:MM:SS'.

    Novší dátum v HTML býva „naposledy upravené“ → platí vyhľadávanie; starší je skutočný dátum článku,
    ktorý Google našiel až neskôr. Bez dátumu v HTML ostáva dátum z vyhľadávania.
    """
    if html_date and not (search_date and html_date > search_date):
        return html_date, "absolute"
    return (search_date, "search") if search_date else (None, None)


def search_date_from_text(published_at_text: str | None) -> str | None:
    """Dátum z vyhľadávania ('2026-12-14…') na tvar pre DB; relatívny text („il y a 3 jours“) → None."""
    m = re.match(r"\d{4}-\d{2}-\d{2}", published_at_text or "")
    return f"{m.group(0)} 00:00:00" if m else None


def extract_text_and_metadata(html: str) -> tuple[str | None, str | None, str | None]:
    text = trafilatura.extract(html, include_comments=False, include_tables=False)
    if not text or not text.strip():
        return None, None, None

    meta = trafilatura.metadata.extract_metadata(html, extensive=False)
    lang = getattr(meta, "language", None) if meta else None
    return text, html_published_date(html, meta), lang


def find_topic_matches(text: str, topic_keywords: dict[str, list[str]]) -> tuple[list[str], dict[str, list[str]]]:
    haystack = (text or "").lower()
    matched_topics: list[str] = []
    matched_keywords: dict[str, list[str]] = {}
    for topic, words in topic_keywords.items():
        hits: list[str] = []
        for word in words:
            w = str(word).strip()
            if not w:
                continue
            pattern = re.escape(w.lower())
            if re.search(pattern, haystack):
                hits.append(w)
        if hits:
            matched_topics.append(topic)
            matched_keywords[topic] = sorted(set(hits))
    return matched_topics, matched_keywords


def extract_candidates_from_doc(data: Any, origin_file: Path) -> list[CandidateArticle]:
    candidates: list[CandidateArticle] = []

    def add_items(items: Iterable[dict[str, Any]], *, query_key: str | None = None, query_text: str | None = None,
                  origin_path: str) -> None:
        for item in items or []:
            url = item.get("link") or item.get("url")
            if not url:
                continue
            candidates.append(CandidateArticle(
                url=url,
                title=item.get("title"),
                source=item.get("source"),
                snippet=item.get("snippet"),
                published_at_search=item.get("published_at") or item.get("date"),
                query_key=query_key,
                query_text=query_text,
                origin_file=origin_file.name,
                origin_path=origin_path,
                position=item.get("position"),
                raw=item,
            ))

    if isinstance(data, dict):
        if isinstance(data.get("news_results"), list):
            add_items(data["news_results"], origin_path="news_results")

        responses_raw = data.get("responses_raw")
        if isinstance(responses_raw, dict):
            queries = data.get("queries", {}) if isinstance(data.get("queries"), dict) else {}
            for qkey, qdata in responses_raw.items():
                if isinstance(qdata, dict) and isinstance(qdata.get("news_results"), list):
                    add_items(
                        qdata["news_results"],
                        query_key=qkey,
                        query_text=queries.get(qkey),
                        origin_path=f"responses_raw.{qkey}.news_results",
                    )

        responses_clean = data.get("responses_clean")
        if isinstance(responses_clean, dict):
            queries = data.get("queries", {}) if isinstance(data.get("queries"), dict) else {}
            for qkey, qdata in responses_clean.items():
                if isinstance(qdata, dict) and isinstance(qdata.get("news_results"), list):
                    add_items(
                        qdata["news_results"],
                        query_key=qkey,
                        query_text=queries.get(qkey),
                        origin_path=f"responses_clean.{qkey}.news_results",
                    )

    return candidates


def dedupe_candidates(candidates: Iterable[CandidateArticle]) -> list[CandidateArticle]:
    seen: set[str] = set()
    out: list[CandidateArticle] = []
    for item in candidates:
        canon = canonicalize_url(item.url)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        out.append(item)
    return out


def load_candidates(inputs: list[Path]) -> list[CandidateArticle]:
    all_candidates: list[CandidateArticle] = []
    for path in inputs:
        data = load_json(path)
        candidates = extract_candidates_from_doc(data, path)
        log.info("Loaded %s candidates from %s", len(candidates), path)
        all_candidates.extend(candidates)
    return dedupe_candidates(all_candidates)


def extract_candidate(item: CandidateArticle) -> ExtractionResult:
    source_domain = urlparse(item.url).netloc.lower()
    source_root = domain_root(source_domain)
    canon = canonicalize_url(item.url)

    result = ExtractionResult(
        url=item.url,
        url_canonical=fit_canonical(canon),
        url_hash=sha256_hex(canon),
        final_url=None,
        final_url_canonical=None,
        final_url_hash=None,
        domain=source_domain,
        domain_root=source_root,
        title_search=item.title,
        source_search=item.source,
        snippet_search=item.snippet,
        published_at_search=item.published_at_search,
        query_key=item.query_key,
        query_text=item.query_text,
        origin_file=item.origin_file,
        origin_path=item.origin_path,
        position=item.position,
        extraction_ok=False,
        fetch_error=None,
        http_status=None,
        extracted_at=datetime.now(timezone.utc).isoformat(),
        matched_topics=[],
        matched_keywords={},
        raw_search_result=item.raw,
    )

    try:
        final_url, status, html, content_type, raw_content = resolve_and_fetch(item.url)
        # Univerzitný repozitár DSpace 7: namiesto PDF prišla prázdna Angular stránka → súbor cez REST API.
        # final_url ostáva pôvodný odkaz (čitateľný pre človeka), mení sa len obsah.
        if "html" in content_type.lower() and is_dspace_shell(html):
            content_url = dspace_content_url(final_url)
            if content_url:
                log.info("DSpace → REST API: %s", content_url)
                _, status, html, content_type, raw_content = resolve_and_fetch(content_url)
        final_domain = urlparse(final_url).netloc.lower()
        final_root = domain_root(final_domain)
        final_canon = canonicalize_url(final_url)

        result.final_url = final_url
        result.final_url_canonical = fit_canonical(final_canon)
        result.final_url_hash = sha256_hex(final_canon) if final_canon else None
        result.http_status = status
        result.domain = final_domain
        result.domain_root = final_root
        result.preferred_source = final_root in s.preferred_domains or final_domain in s.preferred_domains
        result.source_rank = s.source_rank.get(final_domain, s.source_rank.get(final_root, 0))

        if final_root in AGGREGATOR_DOMAINS:
            result.fetch_error = "AGGREGATOR"
            return result

        is_pdf = "application/pdf" in content_type or final_url.lower().endswith(".pdf")

        if is_pdf:
            text_out = extract_text_from_pdf(raw_content, url=final_url)
            published_real, lang = None, None
            if not text_out:
                try:
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    host = final_domain.replace(":", "_") or "unknown"
                    debug_file = DEBUG_HTML_DIR / f"fail_{stamp}_{host}.pdf"
                    debug_file.write_bytes(raw_content)
                except Exception:
                    pass
                log.warning("PDF_EXTRACTION_EMPTY url=%s", final_url)
                result.fetch_error = "PDF_EXTRACTION_EMPTY"
                return result
            if is_legacy_arabic_encoding(text_out):
                log.warning("PDF_LEGACY_ENCODING url=%s", final_url)
                result.fetch_error = "PDF_LEGACY_ENCODING"
                return result
            # PDF nemá metadáta jazyka — určí sa z textu (inak by sa neskôr hádal z titulku)
            lang = detect_language(text_out)
        elif is_robot_check(html):
            log.warning("ROBOT_CHECK url=%s", final_url)
            result.fetch_error = "ROBOT_CHECK"
            return result
        else:
            text_out, published_real, lang = extract_text_and_metadata(html)
            if final_domain.removeprefix("www.") in UNRELIABLE_DATE_DOMAINS:
                published_real = None
            if not text_out:
                try:
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    host = final_domain.replace(":", "_") or "unknown"
                    debug_file = DEBUG_HTML_DIR / f"fail_{stamp}_{host}.html"
                    debug_file.write_text(html or "", encoding="utf-8")
                except Exception:
                    pass
                result.fetch_error = "JS_RENDER_REQUIRED" if is_js_shell(html) else "EXTRACTION_EMPTY"
                return result

        matched_topics, matched_keywords = find_topic_matches(
            "\n".join(filter(None, [item.title or "", item.snippet or "", text_out])),
            s.topic_keywords,
        )

        # Komerčné slová (title_bad_words: prix, offre, عرض…) len v titulku a snippete — v celom texte
        # dávali falošné zhody v politických článkoch ("à tout prix", "prix Nobel"; 11/2026).
        title_snippet = "\n".join(filter(None, [item.title or "", item.snippet or ""]))
        if not is_official_site(final_domain):
            result.commercial_word = find_bad_word(title_snippet, s.title_bad_words)
        result.is_commercial = result.commercial_word is not None

        slovakia_terms = slovak_context_terms(s.search_terms.get("slovakia"))
        combined_sk = "\n".join(filter(None, [item.title or "", item.snippet or "", text_out])).lower()
        if not any(t.lower() in combined_sk for t in slovakia_terms):
            result.no_slovak_context = True

        result.extraction_ok = True
        result.content_text = text_out
        result.content_hash = sha256_hex(text_out)
        result.extracted_chars = len(text_out)
        result.published_at_real = published_real
        result.lang_detected = text_language(text_out, final_url) or (lang or "").split("-")[0].lower() or None
        result.matched_topics = matched_topics
        result.matched_keywords = matched_keywords
        return result

    except requests.exceptions.ConnectionError:
        result.fetch_error = "NETWORK_UNREACHABLE"
        return result
    except requests.exceptions.Timeout:
        result.fetch_error = "TIMEOUT"
        return result
    except requests.HTTPError as e:
        result.http_status = getattr(e.response, "status_code", None)
        result.fetch_error = f"HTTPError: {e}"
        # po presmerovaní (napr. google.com/goto) chyba vznikla až na cieľovom webe
        err_url = getattr(e.response, "url", None)
        if err_url and err_url != item.url:
            result.final_url = err_url
            result.final_url_canonical = canonicalize_url(err_url)
            result.final_url_hash = sha256_hex(result.final_url_canonical) if result.final_url_canonical else None
        return result
    except Exception as e:
        result.fetch_error = f"{type(e).__name__}: {e}"
        return result


def build_output_payload(results: list[ExtractionResult], inputs: list[Path]) -> dict[str, Any]:
    ok = sum(1 for r in results if r.extraction_ok)
    fail = len(results) - ok
    return {
        "run": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "input_files": [str(p) for p in inputs],
            "input_count": len(inputs),
            "articles_total": len(results),
            "articles_ok": ok,
            "articles_failed": fail,
            "extract_max": s.extract_max,
            "preferred_domains_count": len(s.preferred_domains),
            "source_rank_count": len(s.source_rank),
            "topic_groups_count": len(s.topic_keywords),
        },
        "results": [asdict(r) for r in results],
    }


def default_output_for(inputs: list[Path]) -> Path:
    if len(inputs) == 1:
        return inputs[0].with_name(inputs[0].stem + "_articles.json")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return s.paths.bundle_dir / f"extracted_articles_{stamp}.json"


def resolve_input_paths(cli_inputs: list[str]) -> list[Path]:
    if cli_inputs:
        paths = [Path(p).expanduser().resolve() for p in cli_inputs]
    else:
        preferred = [
            s.paths.bundle_dir / "news_bundle.json",
            s.paths.bundle_dir / "news_combined.json",
        ]
        existing = [p for p in preferred if p.exists()]
        if existing:
            return existing
        paths = sorted(s.paths.runs_dir.glob("*.json"))

    resolved: list[Path] = []
    for path in paths:
        if path.is_dir():
            resolved.extend(sorted(path.glob("*.json")))
        elif path.exists():
            resolved.append(path)
    return resolved


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract article bodies from search result JSON files.")
    parser.add_argument(
        "inputs",
        nargs="*",
        help="Input JSON file(s) or directorie(s). Supports news_bundle.json, news_combined.json and q*_clean/raw files.",
    )
    parser.add_argument("-o", "--output", help="Output JSON path.")
    parser.add_argument("--limit", type=int, default=s.extract_max, help="Maximum number of unique URLs to extract.")
    parser.add_argument("--timeout-connect", type=int, default=FETCH_TIMEOUT[0])
    parser.add_argument("--timeout-read", type=int, default=FETCH_TIMEOUT[1])
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    paths = resolve_input_paths(args.inputs)
    if not paths:
        raise SystemExit("No input JSON files found.")

    global REQUEST_HEADERS, FETCH_TIMEOUT
    REQUEST_HEADERS = dict(REQUEST_HEADERS)
    FETCH_TIMEOUT = (args.timeout_connect, args.timeout_read)

    candidates = load_candidates(paths)
    if not candidates:
        raise SystemExit("No article URLs found in the supplied JSON files.")

    candidates = candidates[: max(1, args.limit)]
    log.info("Processing %s unique URLs", len(candidates))

    results = [extract_candidate(item) for item in candidates]
    payload = build_output_payload(results, paths)

    output_path = Path(args.output).expanduser().resolve() if args.output else default_output_for(paths)
    save_json(output_path, payload)
    log.info("Extraction finished. ok=%s fail=%s output=%s",
             sum(1 for r in results if r.extraction_ok),
             sum(1 for r in results if not r.extraction_ok),
             output_path)
    print(output_path)


if __name__ == "__main__":
    main()
