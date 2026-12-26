"""
countries.py — Krajiny monitoringu (config/countries.json) a priradenie krajiny článku. Bez AI.

Krajinu určuje MÉDIUM, ktoré článok vydalo — zmienky o iných krajinách v texte ju nemenia. Poradie pravidiel:

  manual   používateľ nastavil krajiny v detaile článku — automatika ich nemení
  source   domáce médium jednej zo sledovaných krajín: sources.country (Zdroje) → domains/media → TLD
  copy     zahraničné médium (napr. nytimes.com) prevzalo článok domáceho média, ktorý je v DB → jeho krajina
  topic    zahraničné médium s vlastným článkom: krajiny spomenuté v blízkosti zmienky o Slovensku;
           ak ho našiel alžírsky dopyt (Q1–Q3), vždy aj Alžírsko (ako pred zavedením krajín)
  query    ešte bez textu alebo bez skutočnej domény (google.com/goto) → podľa dopytu, ktorý ho našiel

Zahraničný článok bez zistenej krajiny ostane nezaradený (v UI „Nezaradené“), nič sa nemaže.

assign_country() sa volá po ingeste a po každom stiahnutí článku (vtedy je známa skutočná doména aj text),
takže odkaz cez Google News dostane krajinu cieľového média. Bez migrácie 006 sa nič nerobí.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from sqlalchemy import bindparam, text

from text_filters import is_copy, shingles

logger = logging.getLogger("countries")

CONFIG_PATH = Path(__file__).resolve().parent / "config" / "countries.json"

NEAR_CHARS = 300            # „pri zmienke o Slovensku“ = ± toľko znakov
COPY_WINDOW_DAYS = 60       # originál a prevzatý článok sa hľadajú medzi článkami nájdenými za N dní
REDIRECT_DOMAINS = ("google.com", "news.google.com")
_DZ_QUERIES = {"q1", "q2", "q2_ar", "q3", "mfa", "single"}

BASIS_LABELS = {
    "source": "krajina média", "copy": "prevzatý článok", "topic": "podľa obsahu", "query": "podľa dopytu",
    "legacy": "pôvodný monitoring", "manual": "ručne",
}

_columns_ready = False


# ── konfigurácia ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Country:
    code: str
    name: str
    tld: str
    domains: frozenset[str]          # všetky známe médiá krajiny (domains + media)
    media: tuple[str, ...]           # médiá v dopyte Q4 (najviac 4, dlhší dopyt Google odreže)
    search_terms: tuple[str, ...]    # výrazy v dopyte Q5
    pattern: re.Pattern


def _term_regex(term: str) -> str:
    prefix, word = term.endswith("*"), re.escape(term.rstrip("*"))
    if re.search(r"[؀-ۿ]", term):    # arabčina: predložky a spojky sa píšu spolu so slovom
        return word
    return rf"(?<!\w){word}" + ("" if prefix else r"(?!\w)")


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> tuple[tuple[Country, ...], str, frozenset[str], tuple[str, ...]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for c in data["countries"]:
        media = tuple(c.get("media") or ())
        out.append(Country(
            code=c["code"], name=c["name"], tld=c["tld"],
            domains=frozenset(media) | frozenset(c.get("domains") or ()),
            media=media, search_terms=tuple(c.get("search_terms") or ()),
            pattern=re.compile("|".join(map(_term_regex, c["terms"])), re.IGNORECASE),
        ))
    return tuple(out), data["default"], frozenset(data.get("skip_domains") or ()), tuple(data["slovak_terms"])


def _config():
    # podľa času zmeny súboru — úprava konfigurácie sa prejaví bez reštartu
    return _load(str(CONFIG_PATH), CONFIG_PATH.stat().st_mtime)


def all_countries() -> tuple[Country, ...]:
    return _config()[0]


def default_country() -> str:
    return _config()[1]


def skip_domains() -> frozenset[str]:
    """Športové weby, ktoré sa z dopytov Q4/Q5 zahodia ešte pred ingestom (šetrí AI)."""
    return _config()[2]


def slovak_terms() -> tuple[str, ...]:
    """Krátky zoznam slovenských výrazov do dopytov Q4/Q5."""
    return _config()[3]


def codes() -> list[str]:
    return [c.code for c in all_countries()]


def names() -> dict[str, str]:
    return {c.code: c.name for c in all_countries()}


# ── pravidlá (bez DB) ─────────────────────────────────────────────────────────

def _host(domain: str | None) -> str:
    return (domain or "").strip().lower().split(":")[0].removeprefix("www.")


def home_country(domain: str | None) -> str | None:
    """Krajina média podľa domény: zoznam v konfigurácii (aj subdomény), inak TLD. Zahraničné → None."""
    d = _host(domain)
    if not d or d.startswith("translate.google."):
        return None
    for c in all_countries():
        if any(d == x or d.endswith("." + x) for x in c.domains):
            return c.code
    tld = d.rsplit(".", 1)[-1]
    return next((c.code for c in all_countries() if c.tld == tld), None)


def topic_countries(title: str | None, body: str | None) -> list[str]:
    """Krajiny spomenuté do NEAR_CHARS znakov od zmienky o Slovensku (titulok + text)."""
    from ai_relevance import SLOVAK_RE
    full = " ".join(t for t in (title, body) if t)
    windows = [full[max(0, m.start() - NEAR_CHARS):m.end() + NEAR_CHARS] for m in SLOVAK_RE.finditer(full)]
    return [c.code for c in all_countries() if any(c.pattern.search(w) for w in windows)]


def query_countries(query_ids) -> list[str]:
    """Krajiny podľa dopytov, ktoré článok našli: Q1–Q3/Q2_AR/MFA → dz, 'q4_tn' / 'q5_tn' / 'mfa_tn' → tn."""
    found = set()
    for q in query_ids:
        q = (q or "").lower()
        if q in _DZ_QUERIES:
            found.add("dz")
        elif q.startswith(("q4_", "q5_", "mfa_")):
            found.add(q.split("_", 1)[1])
    return [c for c in codes() if c in found]


def decide(*, domain: str | None, source_country: str | None, title: str | None, body: str | None,
           query_ids=(), copy_of: str | None = None) -> tuple[list[str], str]:
    """(krajiny, dôvod) podľa pravidiel v hlavičke modulu."""
    by_query = query_countries(query_ids)
    if _host(domain) in REDIRECT_DOMAINS:
        return by_query, "query"
    home = source_country or home_country(domain)
    if home:
        return [home], "source"
    if copy_of:
        return [copy_of], "copy"
    if not body:
        return by_query, "query"
    found = set(topic_countries(title, body))
    if "dz" in by_query:
        found.add("dz")
    return [c for c in codes() if c in found], "topic"


# ── DB ────────────────────────────────────────────────────────────────────────

def countries_ready(conn) -> bool:
    """Existuje tabuľka article_countries (migrácia 006)? Pamätá si len kladný výsledok."""
    global _columns_ready
    if not _columns_ready:
        n = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'article_countries'
        """)).scalar()
        _columns_ready = isinstance(n, int) and n > 0
    return _columns_ready


def country_sql(country: str | None, alias: str = "a") -> tuple[str | None, dict]:
    """Podmienka do WHERE: kód krajiny | 'none' (nezaradené) | None / 'all' (bez filtra)."""
    if country in (None, "all"):
        return None, {}
    if country == "none":
        return f"NOT EXISTS (SELECT 1 FROM article_countries ac WHERE ac.article_id = {alias}.id)", {}
    return (f"EXISTS (SELECT 1 FROM article_countries ac WHERE ac.article_id = {alias}.id AND ac.country = :country)",
            {"country": country})


def countries_for(conn, article_ids) -> dict[int, list[dict]]:
    """{article_id: [{code, name, basis}]} v poradí z konfigurácie; nezaradené články chýbajú."""
    ids = list(article_ids)
    if not ids or not countries_ready(conn):
        return {}
    order, label = {c: i for i, c in enumerate(codes())}, names()
    out: dict[int, list[dict]] = {}
    for aid, code, basis in conn.execute(text("""
        SELECT article_id, country, basis FROM article_countries WHERE article_id IN :ids
    """).bindparams(bindparam("ids", expanding=True)), {"ids": ids}).fetchall():
        out.setdefault(aid, []).append({"code": code, "name": label.get(code, code.upper()), "basis": basis})
    for items in out.values():
        items.sort(key=lambda x: order.get(x["code"], 99))
    return out


def _store(conn, article_id: int, found: list[str], basis: str) -> None:
    conn.execute(text("DELETE FROM article_countries WHERE article_id = :id"), {"id": article_id})
    for code in found:
        conn.execute(text("INSERT INTO article_countries (article_id, country, basis) VALUES (:id, :c, :b)"),
                     {"id": article_id, "c": code, "b": basis})


def _is_pdf(*urls: str | None) -> bool:
    return any((u or "").lower().split("?")[0].endswith(".pdf") for u in urls)


def _recent_texts(conn, article_id: int, *, domestic: bool) -> list[dict]:
    """Nedávne články s textom: domáce (dôvod source) alebo zahraničné (bez krajiny média a ručného nastavenia)."""
    exists = "EXISTS" if domestic else "NOT EXISTS"
    basis = "'source'" if domestic else "'source', 'manual', 'legacy'"
    rows = conn.execute(text(f"""
        SELECT a.id, a.url, a.final_url, a.content_text, s.domain,
               (SELECT MIN(ac.country) FROM article_countries ac WHERE ac.article_id = a.id) AS country
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE a.id <> :id AND a.content_text IS NOT NULL
          AND a.first_seen_at >= NOW() - INTERVAL :days DAY
          AND {exists} (SELECT 1 FROM article_countries ac WHERE ac.article_id = a.id AND ac.basis IN ({basis}))
        ORDER BY COALESCE(a.published_at_real, a.first_seen_at), a.id
    """), {"id": article_id, "days": COPY_WINDOW_DAYS}).mappings().fetchall()
    # PDF = celé číslo novín, obsahuje aj cudzie články
    return [r for r in rows if not _is_pdf(r["url"], r["final_url"])
            and _host(r["domain"]) not in REDIRECT_DOMAINS]


def assign_country(conn, article_id: int) -> list[str] | None:
    """Určí a uloží krajiny článku. Vracia ich, alebo None (bez migrácie / článok neexistuje / ručne nastavené)."""
    if not countries_ready(conn):
        return None
    row = conn.execute(text("""
        SELECT a.title, a.snippet, a.content_text, a.url, a.final_url, s.domain, s.country AS source_country
        FROM articles a JOIN sources s ON s.id = a.source_id WHERE a.id = :id
    """), {"id": article_id}).mappings().fetchone()
    if not row:
        return None
    current = conn.execute(text("SELECT country, basis FROM article_countries WHERE article_id = :id"),
                           {"id": article_id}).fetchall()
    if any(b == "manual" for _, b in current):
        return None
    query_ids = [q for (q,) in conn.execute(
        text("SELECT DISTINCT query_id FROM run_articles WHERE article_id = :id"), {"id": article_id}).fetchall()]
    if any(b == "legacy" for _, b in current):
        query_ids.append("single")      # našiel ho alžírsky monitoring

    args = dict(domain=row["domain"], source_country=row["source_country"], title=row["title"],
                body=row["content_text"], query_ids=query_ids)
    found, basis = decide(**args)
    comparable = row["content_text"] and not _is_pdf(row["url"], row["final_url"])
    if comparable and basis == "topic":
        mine = shingles(row["content_text"])
        origin = next((o for o in _recent_texts(conn, article_id, domestic=True)
                       if is_copy(mine, shingles(o["content_text"]))), None)
        if origin:
            found, basis = decide(**args, copy_of=origin["country"])
            logger.info("id=%s (%s): prevzatý článok #%s (%s)", article_id, row["domain"], origin["id"], origin["domain"])

    if sorted(current) != sorted((c, basis) for c in found):
        _store(conn, article_id, found, basis)
        logger.info("id=%s (%s): krajina %s (%s)", article_id, row["domain"], ",".join(found) or "—", basis)

    # originál mohol prísť až po zahraničnej kópii
    if comparable and basis == "source":
        mine = shingles(row["content_text"])
        for o in _recent_texts(conn, article_id, domestic=False):
            if o["country"] != found[0] and is_copy(mine, shingles(o["content_text"])):
                _store(conn, o["id"], found, "copy")
                logger.info("id=%s (%s): prevzatý článok #%s → %s", o["id"], o["domain"], article_id, found[0])
    return found


def assign_many(conn, article_ids) -> int:
    """assign_country pre viac článkov; chyba jedného nezastaví ostatné. Vracia počet spracovaných."""
    n = 0
    if not countries_ready(conn):
        return n
    for aid in article_ids:
        try:
            with conn.begin_nested():
                assign_country(conn, aid)
            n += 1
        except Exception as e:
            logger.error("id=%s: krajinu sa nepodarilo určiť: %s", aid, str(e)[:300])
    return n


def set_manual(conn, article_id: int, selected: list[str]) -> list[str]:
    """Ručné nastavenie krajín; prázdny výber = späť na automatické určenie."""
    chosen = [c for c in codes() if c in selected]
    _store(conn, article_id, chosen, "manual")
    return chosen if chosen else (assign_country(conn, article_id) or [])


def set_source_country(conn, source_id: int, country: str | None) -> int:
    """Nastaví krajinu média (None = automaticky) a prepočíta jeho články okrem ručne nastavených."""
    conn.execute(text("UPDATE sources SET country = :c WHERE id = :id"), {"c": country, "id": source_id})
    ids = [i for (i,) in conn.execute(text("SELECT id FROM articles WHERE source_id = :id ORDER BY id"),
                                      {"id": source_id}).fetchall()]
    return assign_many(conn, ids)
