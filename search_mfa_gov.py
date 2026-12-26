"""
search_mfa_gov.py — Scrape MFA Algeria press releases for Slovakia mentions.

Uses the Next.js JSON data endpoint — no SerpAPI required.
Ministerstvo dáva celý text len do arabskej verzie, francúzska a anglická majú takmer vždy iba titulok (12/2026:
119 zo 120 správ). Preto sa Slovensko hľadá vo francúzskom titulku aj v arabskom titulku a texte (sú priamo v zozname).
Do bundla ide francúzska adresa a titulok; text správy pri extrakcii poskytne article_data().
Output bundle is compatible with extract_articles_reworked.py.

Usage:
    python search_mfa_gov.py [--when 30d] [--output path/to/output.json]
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import urllib3
import requests

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

import task_status
from config.config import init_cli
from text_filters import slovak_context_terms

MFA_BASE = "https://www.mfa.gov.dz"
MFA_NEWS_PATH = "/press-and-information/news-and-press-releases"
MFA_FR_PATH = f"/fr{MFA_NEWS_PATH}"
SNIPPET_CHARS = 300
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/121.0 Safari/537.36"
    ),
    "Accept-Language": "fr,en;q=0.8",
}


def fetch_build_id(session: requests.Session) -> str:
    resp = session.get(f"{MFA_BASE}{MFA_FR_PATH}", timeout=(10, 20))
    resp.raise_for_status()
    m = re.search(r'"buildId"\s*:\s*"([^"]+)"', resp.text)
    if not m:
        raise RuntimeError("buildId not found in MFA page — site may have been redeployed")
    return m.group(1)


def fetch_page(session: requests.Session, build_id: str, page: int, lang: str = "fr") -> dict:
    url = f"{MFA_BASE}/_next/data/{build_id}/{lang}{MFA_NEWS_PATH}.json?page={page}"
    resp = session.get(url, timeout=(10, 20))
    resp.raise_for_status()
    return resp.json()["pageProps"]["data"]


def cutoff_dt(when: str) -> datetime:
    m = re.fullmatch(r"(\d+)([dhwm])", when.strip().lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"d": timedelta(days=n), "h": timedelta(hours=n),
                 "w": timedelta(weeks=n), "m": timedelta(days=n * 30)}[unit]
    else:
        delta = timedelta(days=30)
    return datetime.now(timezone.utc) - delta


def parse_creation_date(date_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except Exception:
        return None


def plain_text(html_text: str | None) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", html_text or "")).split())


# správy ministerstva (www.mfa.gov.dz) aj veľvyslanectiev (emb*.mfa.gov.dz, rovnaký systém, jazyk v adrese nemusí byť)
_ARTICLE_URL_RE = re.compile(
    r"^https?://([a-z0-9-]+\.)?mfa\.gov\.dz/(?:([a-z]{2})/)?"
    r"((?:press-and-information/)?(?:news-and-press-releases|announcements|embassys-activities)/[^/?#]+)/?(?:[?#].*)?$", re.I)
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_MENU_RE = re.compile(r"\W*(République Algérienne Démocratique et Populaire|People.s Democratic Republic of Algeria"
                      r"|الجمهورية الجزائرية الديمقراطية الشعبية)\s*\n")


def is_site_menu(url: str | None, content: str | None) -> bool:
    """Uložený text stránky ministerstva alebo veľvyslanectva Alžírska je len menu webu (na všetkých stránkach rovnaké)."""
    host = (urlparse(url or "").hostname or "").lower()
    return f".{host}".endswith(".mfa.gov.dz") and bool(_MENU_RE.match(content or ""))


def has_menu_instead_of_text(url: str | None, content: str | None) -> bool:
    """Správa stiahnutá pred 26. 12. 2026, kde sa ako text uložilo menu webu (opraví ju nové stiahnutie)."""
    return bool(_ARTICLE_URL_RE.match(url or "")) and is_site_menu(url, content)


def _embedded_article(page_html: str) -> dict:
    m = _NEXT_DATA_RE.search(page_html or "")
    try:
        return ((json.loads(m[1])["props"]["pageProps"].get("data") or {}).get("article") or {}) if m else {}
    except (ValueError, KeyError, AttributeError, TypeError):
        return {}


def _article_html(article: dict) -> str:
    """HTML textu správy; niektoré ho majú v `blocks` namiesto `description`. Bez textu (len titulok, foto) ''."""
    blocks = article.get("blocks")
    parts = [article.get("description")]
    parts += [b.get("description") for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
    return "\n".join(p for p in parts if isinstance(p, str) and plain_text(p))


def article_data(url: str, get) -> dict | None:
    """{title, html, day, lang} správy ministerstva alebo veľvyslanectva Alžírska; get(url) → HTML stránky.
    None = nie je to správa alebo sa zmenil web.

    Text v jazyku adresy, a keď tam nie je (fr, en), arabský. Bežná extrakcia z týchto stránok brala len menu webu.
    """
    m = _ARTICLE_URL_RE.match(url)
    if not m:
        return None
    base, lang, path = f"https://{(m[1] or 'www.').lower()}mfa.gov.dz", (m[2] or "").lower(), m[3]
    article = _embedded_article(get(f"{base}/{lang}/{path}" if lang else f"{base}/{path}"))
    if not article.get("title"):
        return None
    body = _article_html(article)
    if not body and lang != "ar":
        body = _article_html(_embedded_article(get(f"{base}/ar/{path}")))
        lang = "ar" if body else lang
    return {"title": article["title"], "html": body, "day": (article.get("creation_date") or "")[:10], "lang": lang or "en"}


def item_to_news_result(item: dict) -> dict:
    link = item.get("link", "")
    if link and not link.startswith("http"):
        link = f"{MFA_BASE}/fr/{link.lstrip('/')}"
    date_str = (item.get("creation_date") or "")[:10]
    return {
        "link": link,
        "title": item.get("title") or item.get("meta") or "",
        "snippet": plain_text(item.get("description"))[:SNIPPET_CHARS],
        "source": "mfa.gov.dz",
        "date": date_str,
        "published_at": date_str,
    }


def scrape_mfa(when: str, sk_terms: list[str], log: logging.Logger) -> list[dict]:
    session = requests.Session()
    session.headers.update(REQUEST_HEADERS)
    session.verify = False  # mfa.gov.dz má neoveriteľný SSL certifikát
    cutoff = cutoff_dt(when)

    log.info("Fetching MFA buildId...")
    build_id = fetch_build_id(session)
    log.info("buildId: %s", build_id)

    terms = [t.lower() for t in slovak_context_terms(sk_terms)]
    results: list[dict] = []
    checked = without_text = 0
    page = 1

    while True:
        log.info("Fetching page %s...", page)
        try:
            data = fetch_page(session, build_id, page)
        except Exception as e:
            log.warning("Failed to fetch page %s: %s", page, e)
            break

        total_pages = data.get("pages", 1)
        items = data.get("result", [])
        if not items:
            break

        try:
            arabic = {i.get("link"): i for i in fetch_page(session, build_id, page, "ar").get("result", [])}
        except Exception as e:
            log.warning("Arabský zoznam (strana %s) sa nestiahol: %s — kontrolujem len titulky", page, e)
            arabic = {}

        stop = False
        for item in items:
            dt = parse_creation_date(item.get("creation_date", ""))
            if dt and dt < cutoff:
                stop = True
                break

            versions = [item, arabic.get(item.get("link")) or {}]
            checked += 1
            without_text += not any(plain_text(v.get("description")) for v in versions)
            text = " ".join(plain_text(v.get(k)) for v in versions for k in ("title", "description", "meta")).lower()
            if any(t in text for t in terms):
                results.append(item_to_news_result(item))
                log.info("  ✓ [%s] %s", (item.get("creation_date") or "")[:10],
                         (item.get("title") or "")[:80])

        if stop or page >= total_pages:
            break

        page += 1
        time.sleep(0.5)

    log.info("Skontrolované správy: %s (z toho bez textu, len titulok: %s), o Slovensku: %s",
             checked, without_text, len(results))
    return results


def main() -> None:
    s, paths, log = init_cli("search_mfa_gov")

    ap = argparse.ArgumentParser(description="Scrape MFA Algeria press releases for Slovakia mentions.")
    ap.add_argument("--when", default="30d",
                    help="Time window: 7d, 30d, 90d... (default: 30d)")
    ap.add_argument("--output", default=None, help="Output JSON file path (overrides default run dir)")
    args = ap.parse_args()

    sk_terms = s.search_terms.get("slovakia", [])
    if not sk_terms:
        raise SystemExit("No Slovakia search terms configured")

    task = task_status.start("search", "web MZV Alžírska")
    results = scrape_mfa(args.when, sk_terms, log)
    log.info("Found %s matching press releases", len(results))

    now = datetime.now(timezone.utc)
    bundle = {
        "run": {
            "timestamp": int(now.timestamp()),
            "generated_at": now.isoformat(),
            "source": "mfa.gov.dz",
            "when": args.when,
            "sk_terms_count": len(sk_terms),
            "results_count": len(results),
        },
        "responses_clean": {"mfa": {"news_results": results}},
        "responses_raw":   {"mfa": {"news_results": results}},
    }

    save_mfa_bundle(bundle, paths, log, args.output)
    task.finish(f"správy o Slovensku {len(results)}")


def save_mfa_bundle(bundle: dict, paths, log: logging.Logger, output_path: str | None = None) -> None:
    """Uloží bundle do output_path, inak do bundle/runs/mfa_… (používa aj search_mfa_sites.py)."""
    if output_path:
        output = Path(output_path).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Saved: %s", output)
    else:
        # Uložíme do run adresára rovnako ako search_flow_news.py
        run_id = datetime.now().strftime("mfa_%Y%m%d_%H%M%S")
        run_dir = paths.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        bundle_path = run_dir / "news_bundle.json"
        bundle_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Saved bundle: %s", bundle_path)

        # Aktualizujeme latest symlink
        latest = paths.latest_dir
        if latest.exists() or latest.is_symlink():
            latest.unlink()
        latest.symlink_to(run_dir, target_is_directory=True)
        log.info("Updated latest → %s", run_dir)


if __name__ == "__main__":
    main()
