import json
import re
import time
from urllib.parse import urlparse

import requests
from serpapi import GoogleSearch
from datetime import date, datetime, timedelta
import argparse
from pathlib import Path
from collections import Counter

import logging
from config.config import init_context, init_cli, require
from text_filters import TAMAZIGHT, TAMAZIGHT_QUERY_TERMS, find_bad_word, is_blocked_domain, is_tamazight, slovak_context_terms
from search_mfa_gov import scrape_mfa
from search_mfa_sites import scan_sites
import countries
import task_status

# ----------------------------
# CONFIG
# ----------------------------

s, paths = init_context()
logger = logging.getLogger("search_flow_news")

# Načítaj aktívne query presety
def _load_active_query(qtype: str) -> str | None:
    """Vráti aktívny query string pre qtype ('q1'/'q2'/'q3'), alebo None ak je default."""
    try:
        data = json.loads(paths.queries_path.read_text(encoding="utf-8"))
        active_id = data.get("active", {}).get(qtype, "default")
        if active_id == "default":
            return None
        for preset in data.get(f"{qtype}_presets", []):
            if preset.get("id") == active_id:
                return preset.get("query")  # môže byť None
    except Exception:
        pass
    return None

PREFERRED_DOMAINS = s.preferred_domains
SOURCE_RANK = s.source_rank
TOPIC_KEYWORDS = s.topic_keywords
SLOVAKIA_TERMS = s.search_terms.get("slovakia", [])
ALGERIA_TERMS = s.search_terms.get("algeria", [])
BLOCKLIST_DOMAINS = s.blocklist_domains
BLOCKLIST_EXCEPTIONS = s.blocklist_exceptions
ECOM_PATH_MARKERS = s.ecom_path_markers
BAD_PATH_MARKERS = s.bad_path_markers
TITLE_BAD_WORDS = s.title_bad_words
api_key = s.serpapi_key

logger.info(
    f"Config loaded: {len(PREFERRED_DOMAINS)} preferred domains, "
    f"{len(SOURCE_RANK)} ranked sources, "
    f"{len(TOPIC_KEYWORDS)} topic groups, "
    f"{len(SLOVAKIA_TERMS)} slovakia terms, {len(ALGERIA_TERMS)} algeria terms, "
    f"{len(BLOCKLIST_DOMAINS)} blocklist domains"
)

# ----------------------------
# QUERY BUILDING
# ----------------------------

def slovakia_terms() -> str:
    return "(" + " OR ".join(SLOVAKIA_TERMS) + ")"

def mentions_slovakia(item: dict) -> bool:
    text = f"{item.get('title','')} {item.get('snippet','')}".lower()
    return any(term.lower() in text for term in slovak_context_terms(SLOVAKIA_TERMS))

def algeria_terms() -> str:
    return "(" + " OR ".join(f'"{t}"' if " " in t else t for t in ALGERIA_TERMS) + ")"

def unwanted_url_filters() -> str:
    return "-inurl:recherche -inurl:search -inurl:tag -inurl:tags -inurl:page"

def build_site_or(domains: set[str]) -> str:
    if not domains:
        raise ValueError("PREFERRED_DOMAINS is empty")
    return "(" + " OR ".join(f"site:{d}" for d in sorted(domains)) + ")"

def preferred_group(domains: set[str], day: date | None = None) -> set[str]:
    """Preferované domény na daný deň: skupiny po MAX_MEDIA sa denne striedajú (okno 7 dní medzeru pokryje)."""
    lst = sorted(domains)
    groups = [lst[i:i + MAX_MEDIA] for i in range(0, len(lst), MAX_MEDIA)]
    return set(groups[(day or date.today()).toordinal() % len(groups)]) if groups else set()


def build_query_preferred(domains: set[str], day: date | None = None) -> str:
    """Q1: slovenské výrazy + skupina preferovaných domén dňa.

    Všetkých 12 domén naraz Google odrezal aj so slovenskými výrazmi: v 12/2026 vrátil Q1 74 článkov,
    žiadny so Slovenskom v titulku, 21 o zlate (z "OR" ostalo francúzske „or“).
    """
    return f"{_short_slovak_terms()} {build_site_or(preferred_group(domains, day))}"


# Katalóg firiem: od 23. 12. 2026 zapĺňal celý Q2 a vytláčal ostatné weby. Samotné blocklist_domains nestačí,
# to filtruje až vrátené výsledky.
MFA_WHEN = "7d"         # aj po niekoľkodňovom výpadku sa správy ministerstva doplnia; opakované sa neuložia znova
Q2_EXCLUDED_SITES = ("tidjara.dz",)
Q2_MAIN_TERMS = 6     # prvé výrazy zo search_terms.json (Slovensko, Bratislava); za nimi sú mená politikov


def build_query(terms: list[str] | None = None) -> str:
    """Q2: celý alžírsky web (site:.dz) vrátane tamazight.

    Tamazight ide za hlavné výrazy a pred mená, aby pri odrezaní dopytu vypadli najprv mená. Skúška 12/2026
    (when:30d): dopyt so 4 tvarmi navyše (176 znakov) vrátil 94 výsledkov namiesto 92, slovenské ostali.
    """
    terms = list(SLOVAKIA_TERMS if terms is None else terms)
    if terms:
        terms[Q2_MAIN_TERMS:Q2_MAIN_TERMS] = TAMAZIGHT_QUERY_TERMS
    excluded = " ".join(f"-site:{d}" for d in Q2_EXCLUDED_SITES)
    return f"site:.dz ({' OR '.join(terms)}) {unwanted_url_filters()} {excluded}"

# Google News vracia len jazykové vydanie podľa hl: s hl=fr nenájde arabské články, ani keď je v dopyte arabský
# výraz (od prechodu na google_news 15. 11. 2026 do 26. 12. 2026 ich takto chýbali desiatky). Preto Q2 aj s hl=ar.
_ARABIC_TERM_RE = re.compile(r"[\u0600-\u06FF]")
ARABIC_EXTRA_TERMS = ("السلوفاكي", "سلوفاكية", "براتيسلافا", "تاسلوفاكيت")     # posledný: tamazight v arabskom písme
MAX_ARABIC_TERMS = 8
ARABIC_NUM = 40         # po zoradení (Slovensko v titulku prvé); viac by zaplnilo denný limit extrakcie


def build_query_arabic(terms: list[str] | None = None) -> str:
    """Q2_AR: celý alžírsky web v arabskom vydaní; arabské výrazy zo search_terms.json + ďalšie tvary."""
    arabic = [t for t in (SLOVAKIA_TERMS if terms is None else terms) if _ARABIC_TERM_RE.search(t)]
    main = [t for t in arabic if "سلوفاك" in t]
    names = [t for t in arabic if t not in main]
    unique = list(dict.fromkeys([*main, *ARABIC_EXTRA_TERMS, *names]))
    return f"site:.dz ({' OR '.join(unique[:MAX_ARABIC_TERMS])})"


def slovak_first(results: dict) -> dict:
    """Články so Slovenskom v titulku na začiatok — orezanie na limit potom vyradí tie ostatné."""
    return {**results, "news_results": sorted(extract_news_items(results), key=lambda it: not mentions_slovakia(it))}


def build_query_global() -> str:
    """Q3 fallback: globálne hľadanie článkov spomínajúcich oba štáty (bez site: obmedzenia)."""
    return f"{slovakia_terms()} {algeria_terms()}"


# ── ďalšie krajiny (config/countries.json) ────────────────────────────────────
# Kvóta SerpAPI je spoločná (250/mesiac), preto len 2 dopyty na beh pre všetky krajiny spolu:
#   Q4_<kód> vybrané médiá jednej krajiny (široké site:.tn vracia hlavne e-shopy a inzeráty)
#   Q5_<kód> Slovensko + krajina bez obmedzenia webu (zahraničné médiá)
# Krajiny sa denne striedajú, Q4 a Q5 majú v ten istý deň inú krajinu; okno 7 dní vynechané dni pokryje.
#
# Google News dlhý dopyt ticho odreže: 24 webov + výrazy na konci vrátilo len články o zlate (z "OR" ostalo
# francúzske „or“; 12/2026). Preto slovenské výrazy PRVÉ a najviac MAX_* členov.

OTHER_COUNTRIES_NUM = 30     # max. výsledkov z dopytu — viac by zaplnilo denný limit extrakcie
MAX_SLOVAK_TERMS = 4
MAX_MEDIA = 4
MAX_COUNTRY_TERMS = 3
ARABIC_COUNTRIES = ("tn", "mr")     # striedajú francúzske a arabské vydanie Google News (bez dopytov navyše)
OTHER_COUNTRIES_WHEN = "14d"        # to isté vydanie príde na rad každý 8. deň, 7-dňové okno by nechalo medzeru


def other_countries() -> list:
    return [c for c in countries.all_countries() if c.code != "dz"]


def _short_slovak_terms() -> str:
    return "(" + " OR ".join(countries.slovak_terms()[:MAX_SLOVAK_TERMS]) + ")"


def build_query_media(country) -> str:
    """Q4: slovenské výrazy + vybrané médiá jednej krajiny."""
    return f"{_short_slovak_terms()} {build_site_or(set(country.media[:MAX_MEDIA]))}"


def build_query_country(country) -> str:
    """Q5: slovenské výrazy + výrazy jednej krajiny (zahraničné médiá)."""
    return f"{_short_slovak_terms()} ({' OR '.join(country.search_terms[:MAX_COUNTRY_TERMS])})"


def countries_of_day(day: date | None = None) -> tuple | None:
    """(krajina pre Q4, krajina pre Q5) v daný deň; posun o polovicu zoznamu → každá krajina ide každý 2. deň."""
    lst = other_countries()
    if not lst:
        return None
    n = (day or date.today()).toordinal()
    return lst[n % len(lst)], lst[(n + len(lst) // 2) % len(lst)]


def edition_of_day(code: str, hl: str, day: date | None = None) -> str:
    """Jazyk vydania pre krajinu: pri ARABIC_COUNTRIES sa po každom kole krajín strieda hl a 'ar'."""
    n_countries = len(other_countries()) or 1
    turn = (day or date.today()).toordinal() // n_countries
    return "ar" if code in ARABIC_COUNTRIES and turn % 2 else hl


# ── mesačná kvóta SerpAPI ─────────────────────────────────────────────────────
CORE_SEARCHES_PER_DAY = 4       # Q1, Q2, Q2_AR, Q3


def quota_shortage(api_key: str, today: date | None = None) -> str | None:
    """Text, ak by ostatné krajiny (Q4/Q5) minuli hľadania potrebné pre Alžírsko do obnovy kvóty; inak None.

    Účet sa číta bez spotreby hľadania. Ak sa nedá zistiť, hľadá sa normálne.
    """
    try:
        acc = requests.get("https://serpapi.com/account", params={"api_key": api_key}, timeout=15).json()
        left, renewal = int(acc["total_searches_left"]), date.fromisoformat(acc["plan_renewal_date"])
    except Exception as e:
        logger.warning("Stav kvóty SerpAPI sa nepodarilo zistiť: %s", type(e).__name__)      # text môže obsahovať kľúč
        return None
    days = max((renewal - (today or date.today())).days - 1, 0)
    if left >= days * CORE_SEARCHES_PER_DAY + 2:
        return None
    return f"preskočené, šetrí sa kvóta SerpAPI (ostáva {left} hľadaní na {days} dní)"


def drop_skip_domains(results: dict) -> dict:
    """Vyradí športové weby (skip_domains) z výsledkov Q4/Q5."""
    skip = countries.skip_domains()
    kept = [it for it in extract_news_items(results) if domain_of(it.get("link", "")) not in skip]
    return {**results, "news_results": kept}


def search_arabic(run_dir: Path, *, when: str, gl: str, api_key: str) -> dict:
    """Dopyt Q2_AR → {query, raw, clean}. Chyba nezastaví beh, ostane v 'error' (denný e-mail)."""
    query = build_query_arabic()
    check_query_length(query, "q2_ar")
    logger.info("[+ar] Q2_AR (arabské vydanie): %s", query)
    try:
        raw = serpapi_google_news_search(query=query, api_key=api_key, num=100, hl="ar", gl=gl, when=when)
    except Exception as e:
        logger.error("SerpAPI call failed for Q2_AR: %s", type(e).__name__)
        raw = {"news_results": [], "error": f"volanie zlyhalo ({type(e).__name__})"}
    clean = clean_news_results(slovak_first(raw), limit=ARABIC_NUM)
    save_json(raw, run_dir / "news_q2_ar_raw.json")
    save_json(clean, run_dir / "news_q2_ar_clean.json")
    logger.info("Q2_AR: raw=%s, clean=%s, Slovensko v titulku=%s", len(extract_news_items(raw)),
                len(extract_news_items(clean)), sum(mentions_slovakia(i) for i in extract_news_items(clean)))
    return {"query": query, "raw": raw, "clean": clean}


def search_other_countries(run_dir: Path, *, when: str, hl: str, api_key: str) -> dict[str, dict]:
    """Dopyty Q4 a Q5 → {qid: {query, raw, clean}}. Chyba nezastaví beh (Alžírsko už je hotové), ostane v 'error'."""
    pair = countries_of_day()
    if not pair:
        return {}
    c4, c5 = pair
    plan = [(f"q4_{c4.code}", build_query_media(c4), c4.code), (f"q5_{c5.code}", build_query_country(c5), c5.code)]
    shortage = quota_shortage(api_key)
    if shortage:
        logger.warning("[ostatné krajiny] %s", shortage)
        empty = {"news_results": [], "error": shortage}
        return {qid: {"query": query, "raw": empty, "clean": {"news_results": []}} for qid, query, _ in plan}
    out = {}
    for qid, query, gl in plan:
        time.sleep(1.0)
        check_query_length(query, qid)
        edition = edition_of_day(gl, hl)
        window = OTHER_COUNTRIES_WHEN if gl in ARABIC_COUNTRIES and when == "7d" else when
        logger.info("[ostatné krajiny] %s (hl=%s, %s): %s", qid.upper(), edition, window, query)
        try:
            raw = serpapi_google_news_search(query=query, api_key=api_key, num=100, hl=edition, gl=gl, when=window)
        except Exception as e:
            # text výnimky z requests môže obsahovať URL s kľúčom
            logger.error("SerpAPI call failed for %s: %s", qid.upper(), type(e).__name__)
            raw = {"news_results": [], "error": f"volanie zlyhalo ({type(e).__name__})"}
        clean = clean_news_results(drop_skip_domains(raw), limit=OTHER_COUNTRIES_NUM)
        save_json(raw, run_dir / f"news_{qid}_raw.json")
        save_json(clean, run_dir / f"news_{qid}_clean.json")
        logger.info("%s: raw=%s, clean=%s", qid.upper(), len(extract_news_items(raw)), len(extract_news_items(clean)))
        out[qid] = {"query": query, "raw": raw, "clean": clean}
    return out


_QUERY_WARN_LEN = 1500   # varovanie pri prekročení
_QUERY_MAX_LEN  = 2048   # Google hard limit

def check_query_length(query: str, qtype: str) -> None:
    """Skontroluje počet webov a dĺžku query a zaloguje varovanie / chybu ak ju Google môže odrezať."""
    sites = query.count("site:")
    if sites > MAX_MEDIA:
        logger.warning("%s má %d webov (site:), Google News dlhý dopyt ticho odreže a slovenské výrazy môžu vypadnúť — "
                       "použi najviac %d webov alebo preset Default v Admin → Queries.", qtype.upper(), sites, MAX_MEDIA)
    n = len(query)
    if n >= _QUERY_MAX_LEN:
        logger.error(
            "QUERY LIMIT EXCEEDED: %s má %d znakov (limit Googlu je ~%d). "
            "Výsledky môžu byť neúplné alebo query môže byť ignorovaný. "
            "Skráť zoznam preferovaných domén alebo použij vlastný preset v Admin → Queries.",
            qtype.upper(), n, _QUERY_MAX_LEN,
        )
    elif n >= _QUERY_WARN_LEN:
        logger.warning(
            "QUERY TOO LONG: %s má %d znakov (varovanie pri %d, limit ~%d). "
            "Zváž skrátenie zoznamu preferovaných domén.",
            qtype.upper(), n, _QUERY_WARN_LEN, _QUERY_MAX_LEN,
        )

def normalize_when(when: str | None) -> str:
    """Časové okno z formulára / CLI na tvar '<N><d|h|m>'.

    Holé číslo = dni ('35' → '35d'), týždne sa prepočítajú ('2w' → '14d').
    Neplatná hodnota → '7d' s varovaním (predtým sa ticho použilo 7 dní).
    """
    w = (when or "").strip().lower()
    if re.fullmatch(r"\d+", w):
        return f"{w}d"
    m = re.fullmatch(r"(\d+)w", w)
    if m:
        return f"{int(m.group(1)) * 7}d"
    if re.fullmatch(r"\d+[dhm]", w):
        return w
    logger.warning("Neplatné časové okno when=%r — použijem 7d", when)
    return "7d"


def compute_window(when: str) -> tuple[str, str]:
    """Vypočíta časové okno podľa when (napr. '7d', '70d', '2h').
    Returns ISO strings (start, end)."""
    import re
    now = datetime.now()
    end = now.replace(hour=23, minute=59, second=59, microsecond=0)
    m = re.fullmatch(r"(\d+)([dhm])", when.strip().lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if unit == "h":
            start = now - timedelta(hours=n)
        elif unit == "m":
            start = (end - timedelta(days=n * 30)).replace(hour=0, minute=0, second=0, microsecond=0)
        else:  # d
            start = (end - timedelta(days=n - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = (end - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat(), end.isoformat()


# ----------------------------
# SERPAPI CALL
# ----------------------------


GOOGLE_NEWS_ENGINE = "google_news"
_INURL_RE = re.compile(r"\s*-inurl:\S+", re.IGNORECASE)


def to_google_news_when(when: str) -> str:
    """'7d' / '2h' / '2w' / '1m' → operátor pre Google News ('when:7d', 'when:2h', 'when:14d', 'when:30d')."""
    m = re.fullmatch(r"(\d+)([dhwm])", (when or "").strip().lower())
    if not m:
        return "when:7d"
    n, unit = int(m.group(1)), m.group(2)
    if unit == "w":
        return f"when:{n * 7}d"
    if unit == "m":
        return f"when:{n * 30}d"
    return f"when:{n}{unit}"


def build_google_news_query(query: str, when: str) -> str:
    """Odstráni -inurl: (Google News ho nepodporuje; tie URL vyradí looks_unwanted_news_item) a pridá when:."""
    q = _INURL_RE.sub("", query or "").strip()
    q = re.sub(r"\s*\bwhen:\S+", "", q).strip()
    return f"{q} {to_google_news_when(when)}"


def normalize_google_news_items(items: list[dict]) -> list[dict]:
    """Výsledky engine google_news → formát, s ktorým počíta zvyšok pipeline (pôvodne tbm=nws).

    source {name, icon} → názov; date ← iso_date (absolútny dátum, '2026-11-12T20:49:18Z');
    zoskupené 'stories' sa rozbalia; poradie (position) sa prečísluje.
    """
    flat: list[dict] = []
    for it in items:
        flat.extend(it["stories"] if it.get("stories") else [it])
    out = []
    for it in flat:
        if not it.get("link"):
            continue
        item = dict(it)
        src = item.get("source")
        if isinstance(src, dict):
            item["source"] = src.get("name")
        if item.get("iso_date"):
            item["date"] = item["iso_date"]
        out.append(item)
    for i, item in enumerate(out, 1):
        item["position"] = i
    return out


def _filter_window(items: list[dict], when: str) -> list[dict]:
    """Vyradí výsledky staršie ako okno — Google pri dopytoch s viacerými site: ignoruje when:."""
    start = datetime.fromisoformat(compute_window(when)[0])
    kept = []
    for it in items:
        iso = it.get("iso_date")
        if iso:
            try:
                dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
                if dt < start:
                    continue
            except ValueError:
                pass
        kept.append(it)
    return kept


# Dočasný výpadok SerpAPI/Google ("We couldn't get valid results for this search. Please try again later.",
# 17. 11. 2026 Q1 aj Q3) — rovnaký dopyt o chvíľu prejde, preto sa opakuje.
SERP_RETRIES = 2
SERP_RETRY_DELAY = 60  # s
_TRANSIENT_SERP_MARKERS = ("try again later", "couldn't get valid results", "timed out", "timeout",
                           "internal server error", "service unavailable")


def is_transient_serp_error(err) -> bool:
    """Chyba SerpAPI, pri ktorej má zmysel dopyt zopakovať (nie zlý kľúč, vyčerpaný kredit, prázdny výsledok)."""
    if not err:
        return False
    e = str(err).lower()
    return any(m in e for m in _TRANSIENT_SERP_MARKERS)


def serpapi_google_news_search(query: str, api_key: str, num: int, hl: str, gl: str, when: str) -> dict:
    """Hľadanie cez SerpAPI engine google_news (Google News API).

    Engine google (tbm=nws) od 12. 10. 2026 odmieta operátor site: ("Google doesn't serve the News tab
    for site: queries to signed-out users") — Q1/Q2 vracali 0 výsledkov. google_news site: podporuje,
    vracia všetko jedným volaním (bez stránkovania) s presným iso_date.
    Chyba SerpAPI ostáva v odpovedi pod kľúčom "error" a loguje sa ako ERROR.
    """
    q = build_google_news_query(query, when)
    params = {"engine": GOOGLE_NEWS_ENGINE, "q": q, "api_key": api_key, "hl": hl, "gl": gl}
    data = GoogleSearch(params).get_dict()
    for attempt in range(1, SERP_RETRIES + 1):
        if not is_transient_serp_error(data.get("error")):
            break
        logger.warning("SerpAPI dočasná chyba (%s), opakujem o %s s (pokus %s/%s): %s",
                       data["error"], SERP_RETRY_DELAY, attempt, SERP_RETRIES, q)
        time.sleep(SERP_RETRY_DELAY)
        # no_cache: SerpAPI inak môže vrátiť tú istú odpoveď z hodinovej cache
        data = GoogleSearch({**params, "no_cache": "true"}).get_dict()

    if "error" in data:
        err = str(data["error"])
        if "hasn't returned any results" in err.lower():
            data.pop("error")
        else:
            logger.error("SerpAPI ERROR for query=%r: %s", q, err)
        data["news_results"] = []
        return data

    items = normalize_google_news_items(data.get("news_results") or [])
    in_window = _filter_window(items, when)
    if len(in_window) < len(items):
        logger.info("google_news: %s výsledkov mimo okna %s vyradených", len(items) - len(in_window), when)
    data["news_results"] = in_window[:num]
    return data


# ----------------------------
# JSON HELPERS
# ----------------------------

def save_json(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def extract_news_items(results: dict) -> list[dict]:
    return results.get("news_results") or []


_FR_REL = re.compile(
    r"il\s+y\s+a\s+(\d+)\s+(minute|minutes|heure|heures|jour|jours|semaine|semaines|mois)",
    re.IGNORECASE,
)
_EN_REL = re.compile(
    r"(\d+)\s+(minute|minutes|hour|hours|day|days|week|weeks)\s+ago",
    re.IGNORECASE,
)


def _parse_serp_date(date_str: str | None, fetched_at: datetime) -> tuple[str | None, bool]:
    """Convert SerpAPI date string to ISO date (YYYY-MM-DD).
    Returns (iso_date, is_absolute). is_absolute=True only for dates that were not
    computed from a relative string (e.g. "yesterday", "3 days ago").
    """
    if not date_str:
        return None, False
    s = date_str.strip()

    if re.match(r"\d{4}-\d{2}-\d{2}", s):
        return s[:10], True

    # DD.MM.YYYY alebo D.M.YYYY (európsky formát)
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", s)
    if m:
        try:
            from datetime import date
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            return d.isoformat(), True
        except ValueError:
            pass

    m = _FR_REL.match(s)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit.startswith("minute"):
            delta = timedelta(minutes=n)
        elif unit.startswith("heure"):
            delta = timedelta(hours=n)
        elif unit.startswith("jour"):
            delta = timedelta(days=n)
        elif unit.startswith("semaine"):
            delta = timedelta(weeks=n)
        else:  # mois
            delta = timedelta(days=n * 30)
        return (fetched_at - delta).date().isoformat(), False

    m = _EN_REL.match(s)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit.startswith("minute"):
            delta = timedelta(minutes=n)
        elif unit.startswith("hour"):
            delta = timedelta(hours=n)
        elif unit.startswith("day"):
            delta = timedelta(days=n)
        else:  # week
            delta = timedelta(weeks=n)
        return (fetched_at - delta).date().isoformat(), False

    if re.match(r"(yesterday|hier)$", s, re.IGNORECASE):
        return (fetched_at - timedelta(days=1)).date().isoformat(), False

    return None, False


def _enrich_dates(items: list[dict], fetched_at: datetime) -> None:
    """Add published_at ISO field to items with an absolute (non-computed) date only.
    Relative dates ("yesterday", "3 days ago") are skipped — they are unreliable for
    articles that Google re-surfaces long after original publication.
    """
    for item in items:
        if "published_at" not in item:
            iso, is_absolute = _parse_serp_date(item.get("date"), fetched_at)
            if iso and is_absolute:
                item["published_at"] = iso


def _enrich_language(items: list[dict]) -> None:
    """Doplní pole 'language' pre každý item kde chýba — detekuje z title+snippet."""
    try:
        from langdetect import detect, LangDetectException
    except ImportError:
        return
    for item in items:
        if item.get("language"):
            continue
        text = f"{item.get('title', '')} {item.get('snippet', '')}".strip()
        if is_tamazight(text, item.get("link")):
            item["language"] = TAMAZIGHT
            continue
        if not text or len(text) < 10:
            continue
        try:
            item["language"] = detect(text)
        except Exception:
            pass


def domain_of(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def looks_unwanted_news_item(item: dict) -> bool:
    link = item.get("link") or ""
    if not link:
        return True

    d = domain_of(link)
    if is_blocked_domain(d, BLOCKLIST_DOMAINS, BLOCKLIST_EXCEPTIONS):
        return True

    low_link = link.lower()

    # e-commerce / offers
    if any(m in low_link for m in ECOM_PATH_MARKERS):
        return True

    # search / tag / archive / technical pages
    if any(m in low_link for m in BAD_PATH_MARKERS):
        return True

    # selected technical / directory patterns that showed up in results
    if low_link.endswith("/opac_css/"):
        return True

    if find_bad_word(item.get("title"), TITLE_BAD_WORDS):
        return True

    return False


def clean_news_results(results: dict, limit: int) -> dict:
    """
    Returns a copy of results with news_results filtered and limited.
    """
    items = extract_news_items(results)
    cleaned = [it for it in items if not looks_unwanted_news_item(it)]
    cleaned = cleaned[:limit]

    out = dict(results)
    out["news_results"] = cleaned
    out["cleaning_info"] = {
        "before": len(items),
        "after": len(cleaned),
        "limit": limit,
        "blocklist_domains": sorted(BLOCKLIST_DOMAINS),
    }
    return out


def extract_links_from_news(results: dict) -> list[str]:
    links = []
    for item in extract_news_items(results):
        link = item.get("link")
        if link:
            links.append(link)
    return links


def deduplicate_news(items: list[dict]) -> list[dict]:
    seen = set()
    unique = []

    for item in items:
        link = item.get("link")
        if not link:
            continue

        if link in seen:
            continue

        seen.add(link)
        unique.append(item)

    return unique


def contains_preferred_links(links: list[str]) -> bool:
    for url in links:
        if domain_of(url) in PREFERRED_DOMAINS:
            return True
    return False


def is_full_news_page_raw(results: dict, num: int) -> bool:
    """
    Your rule: fallback only if Q1 and Q2 return a FULL page (== at least num)
    We evaluate this on RAW results (pre-cleaning).
    """
    return len(extract_news_items(results)) >= num


def should_run_preferred_fallback(
    q1_raw: dict,
    q2_raw: dict,
    combined: list[dict],
    *,
    num: int,
    min_unique_ratio: float = 0.70,
    min_preferred: int = 1,
) -> bool:
    """
    Spusti fallback, ak:
    - combined má málo výsledkov
    - alebo v ňom nie sú preferred zdroje
    """

    unique_count = len(combined)
    min_unique = int(num * min_unique_ratio)

    preferred_count = sum(
        1 for it in combined
        if domain_of(it.get("link", "")) in PREFERRED_DOMAINS
    )

    too_few_unique = unique_count < min_unique
    too_few_preferred = preferred_count < min_preferred

    return too_few_unique or too_few_preferred


def count_preferred_in_results(results: dict) -> int:
    links = extract_links_from_news(results)
    return sum(1 for u in links if domain_of(u) in PREFERRED_DOMAINS)


def unique_domain_count(results: dict) -> int:
    domains = [domain_of(u) for u in extract_links_from_news(results)]
    return len({d for d in domains if d})


def domain_stats(items: list[dict]) -> dict:
    domains = []

    for item in items:
        link = item.get("link")
        if not link:
            continue
        domains.append(domain_of(link))

    return dict(Counter(domains))


# ----------------------------
# Helpers
# ----------------------------

RAW_NUM = 100      # Google vráti najviac ~100; na --num sa oreže až po vyradení blokovaných webov, inak zaberú miesto


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hl", default="fr")
    ap.add_argument("--gl", default="dz")
    ap.add_argument("--num", type=int, default=20)
    ap.add_argument("--when", default="7d", help="napr. 1d, 7d, 30d (pôjde do query ako when:Xd)")
    ap.add_argument("--only-dz", action="store_true", help="len Alžírsko (bez dopytov Q4/Q5 pre ostatné krajiny)")
    ap.add_argument("--run-id", default=None, help="ak nezadané, vygeneruje sa timestamp")
    return ap.parse_args()


def update_latest_symlink(run_dir: Path) -> None:
    link = paths.latest_dir
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(run_dir, target_is_directory=True)


def ensure_run_dir(run_id: str) -> Path:
    """
    Ensure required directories exist.
    Safe to call multiple times.
    """
    run_dir = paths.runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def source_score(url: str) -> int:
    domain = domain_of(url)
    return SOURCE_RANK.get(domain, 0)


def rank_news_results(items: list[dict]) -> list[dict]:
    return sorted(
        items,
        key=lambda it: (
            source_score(it.get("link", "")),
            it.get("date", "")
        ),
        reverse=True
    )


def fallback_reason(
    q1_raw: dict,
    q2_raw: dict,
    combined: list[dict],
    num: int,
    min_unique_ratio: float = 0.70,
    min_preferred: int = 1
) -> str:
    unique_count = len(combined)
    min_unique = int(num * min_unique_ratio)

    preferred_count = sum(
        1 for it in combined
        if domain_of(it.get("link", "")) in PREFERRED_DOMAINS
    )

    reasons = []
    if unique_count < min_unique:
        reasons.append(f"too_few_unique {unique_count}<{min_unique}")
    if preferred_count < min_preferred:
        reasons.append(f"too_few_preferred {preferred_count}<{min_preferred}")

    return "yes: " + ", ".join(reasons) if reasons else "no: ok"


# ----------------------------
# MAIN FLOW
# ----------------------------

def search_result(bundle: dict) -> tuple[str, bool]:
    """(výsledok pre úvodnú stránku, bez chyby?): počet článkov ako na stránke Process a chyby SerpAPI."""
    found = sum(len((v or {}).get("news_results") or []) for v in bundle["responses_clean"].values())
    errors = sum(1 for v in bundle["responses_raw"].values() if (v or {}).get("error"))
    return f"nájdených článkov {found}" + (f", dopyty s chybou {errors}" if errors else ""), not errors


def main() -> None:
    """

    :return:
    """
    global s, paths, logger, PREFERRED_DOMAINS, SOURCE_RANK, TOPIC_KEYWORDS, api_key

    s, paths, logger = init_cli("search_flow_news")

    PREFERRED_DOMAINS = s.preferred_domains
    SOURCE_RANK = s.source_rank
    TOPIC_KEYWORDS = s.topic_keywords
    api_key = require(s.serpapi_key, "SERPAPI_KEY")

    logger.info(
        "Config loaded: %s preferred domains, %s ranked sources, %s topic groups",
        len(PREFERRED_DOMAINS),
        len(SOURCE_RANK),
        len(TOPIC_KEYWORDS),
    )

    args = parse_args()
    args.when = normalize_when(args.when)
    task = task_status.start("search", "Google News a weby ministerstiev")

    run_id = args.run_id or datetime.now().strftime("run_%Y%m%d_%H%M%S")
    run_dir = ensure_run_dir(run_id)

    hl = args.hl
    gl = args.gl
    num = args.num
    time_filter_query = f"when:{args.when}"

    ts = int(time.time())

    # Q1: preferred media whitelist
    q1 = _load_active_query("q1") or build_query_preferred(PREFERRED_DOMAINS)
    check_query_length(q1, "q1")
    logger.info("[1/2] Q1 (PREFERRED): %s", q1)
    try:
        q1_raw = serpapi_google_news_search(
            query=q1,
            api_key=api_key,
            num=RAW_NUM,
            hl=hl,
            gl=gl,
            when=args.when
        )
        save_json(q1_raw, run_dir / "news_q1_raw.json")
    except Exception:
        logger.exception("SerpAPI call failed for Q1")
        raise

    time.sleep(1.0)

    # Q2: broad Algerian web/context query
    q2 = _load_active_query("q2") or build_query()
    check_query_length(q2, "q2")
    logger.info("[2/2] Q2 (CONTEXT): %s", q2)
    try:
        q2_raw = serpapi_google_news_search(
            query=q2,
            api_key=api_key,
            num=RAW_NUM,
            hl=hl,
            gl=gl,
            when=args.when
        )
        save_json(q2_raw, run_dir / "news_q2_raw.json")
    except Exception:
        logger.exception("SerpAPI call failed for Q2")
        raise

    # pri ručnom hľadaní s hl=ar už arabské vydanie prehľadal Q2 — dopyt navyše by len míňal kvótu
    arabic = {}
    if hl != "ar":
        time.sleep(1.0)
        arabic = {"q2_ar": search_arabic(run_dir, when=args.when, gl=gl, api_key=api_key)}

    q1_clean = clean_news_results(q1_raw, limit=num)
    q2_clean = clean_news_results(q2_raw, limit=num)

    combined = deduplicate_news(
        extract_news_items(q1_clean) + extract_news_items(q2_clean)
    )
    combined = rank_news_results(combined)

    stats = domain_stats(combined)

    save_json(q1_clean, run_dir / "news_q1_clean.json")
    save_json(q2_clean, run_dir / "news_q2_clean.json")
    save_json({"news_results": combined}, run_dir / "news_combined.json")

    logger.info("\n--- STATS (RAW) ---")
    logger.info("Q1 raw news_results: %s (need >= %s for 'full')", len(extract_news_items(q1_raw)), num)
    logger.info("Q2 raw news_results: %s (need >= %s for 'full')", len(extract_news_items(q2_raw)), num)

    logger.info("\n--- STATS (CLEAN) ---")
    logger.info(
        "Q1 clean news_results: %s, preferred=%s, domains=%s",
        len(extract_news_items(q1_clean)),
        count_preferred_in_results(q1_clean),
        unique_domain_count(q1_clean),
    )
    logger.info(
        "Q2 clean news_results: %s, preferred=%s, domains=%s",
        len(extract_news_items(q2_clean)),
        count_preferred_in_results(q2_clean),
        unique_domain_count(q2_clean),
    )

    any_pref = contains_preferred_links(
        extract_links_from_news({"news_results": combined})
    )

    logger.info("Preferred present in Q1+Q2 (clean): %s", any_pref)
    logger.info("\n--- STATS (Deduplicated) ---")
    logger.info("Unique articles after dedup: %s", len(combined))
    logger.info("\n--- DOMAIN STATS ---")

    for domain, count in sorted(stats.items(), key=lambda x: x[1], reverse=True):
        logger.info("%s: %s", domain, count)

    logger.info("\n--- TOP ARTICLES ---")
    for item in combined[:5]:
        logger.info("%s | %s", domain_of(item.get("link")), item.get("title"))

    q3_raw = None
    q3_clean = None
    q3 = None

    logger.info("Fallback check: %s", fallback_reason(q1_raw, q2_raw, combined, num))

    if should_run_preferred_fallback(q1_raw, q2_raw, combined, num=num):
        time.sleep(1.0)
        q3 = _load_active_query("q3") or build_query_global()
        check_query_length(q3, "q3")
        logger.info("\n[+fallback] Q3 (DZ BROAD): %s", q3)
        try:
            q3_raw = serpapi_google_news_search(
                query=q3,
                api_key=api_key,
                num=RAW_NUM,
                hl=hl,
                gl=gl,
                when=args.when
            )
            save_json(q3_raw, run_dir / "news_q3_raw.json")
        except Exception:
            logger.exception("SerpAPI call failed for Q3")
            raise

        q3_clean = clean_news_results(q3_raw, limit=num)
        save_json(q3_clean, run_dir / "news_q3_clean.json")

        logger.info("\n--- STATS (FALLBACK CLEAN) ---")
        logger.info(
            "Q3 clean news_results: %s, preferred=%s, domains=%s",
            len(extract_news_items(q3_clean)),
            count_preferred_in_results(q3_clean),
            unique_domain_count(q3_clean),
        )
    else:
        logger.info("\n[no fallback] Conditions not met.")

    # MFA: scrape press releases priamo z mfa.gov.dz
    task.progress("weby ministerstiev a veľvyslanectiev")
    logger.info("\n[MFA] Scraping mfa.gov.dz press releases...")
    mfa_items: list[dict] = []
    try:
        mfa_items = scrape_mfa(MFA_WHEN, SLOVAKIA_TERMS, logger)
        logger.info("[MFA] Found %s matching press releases", len(mfa_items))
    except Exception:
        logger.exception("[MFA] Scraping failed, pokračujeme bez MFA výsledkov")

    mfa_response = {"news_results": mfa_items} if mfa_items else None
    if mfa_items:
        combined = rank_news_results(combined + mfa_items)
        save_json(mfa_response, run_dir / "news_mfa.json")

    # Weby MZV a veľvyslanectiev ostatných krajín (bez SerpAPI, každý deň všetky)
    mfa_sites: dict[str, dict] = {}
    mfa_report: list[dict] = []
    if not args.only_dz:
        logger.info("\n[MFA] Weby MZV a veľvyslanectiev TN, NE, MR, SN...")
        try:
            mfa_sites, mfa_report = scan_sites(MFA_WHEN)
        except Exception as e:
            logger.exception("[MFA] Weby ostatných krajín zlyhali, pokračujeme bez nich")
            mfa_report = [{"name": "všetky weby", "error": type(e).__name__}]

    task.progress("Google News – ostatné krajiny")
    others = {} if args.only_dz else search_other_countries(run_dir, when=args.when, hl=hl, api_key=api_key)

    others = {**arabic, **others}

    window_start, window_end = compute_window(args.when)

    fetched_at = datetime.fromtimestamp(ts)
    for results in [q1_clean, q2_clean, q3_clean, mfa_response, *mfa_sites.values(), *(o["clean"] for o in others.values())]:
        if results:
            items = results.get("news_results") or []
            _enrich_dates(items, fetched_at)
            _enrich_language(items)

    bundle = {
        "run": {
            "timestamp": ts,
            "engine": GOOGLE_NEWS_ENGINE,
            "time_filter_query": time_filter_query,
            "window_start": window_start,
            "window_end": window_end,
            "window_type": "rolling_7x24h",
            "num": num,
            "hl": hl,
            "gl": gl,
            "sort": "date",
            "fallback_triggered": q3_raw is not None,
            "mfa_results": len(mfa_items),
            "mfa_sites": mfa_report,
        },
        "queries": {"q1": q1, "q2": q2, "q3": q3, **{q: o["query"] for q, o in others.items()}},
        "responses_raw": {"q1": q1_raw, "q2": q2_raw, "q3": q3_raw, "mfa": mfa_response, **mfa_sites,
                          **{q: o["raw"] for q, o in others.items()}},
        "responses_clean": {"q1": q1_clean, "q2": q2_clean, "q3": q3_clean, "mfa": mfa_response, **mfa_sites,
                            **{q: o["clean"] for q, o in others.items()}},
    }

    save_json(bundle, run_dir / "news_bundle.json")
    update_latest_symlink(run_dir)

    logger.info("Saved bundle: %s", run_dir / "news_bundle.json")
    task.finish(*search_result(bundle))
    logger.info("Done.")



if __name__ == "__main__":
    main()