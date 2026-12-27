"""Spoločné filtre zoznamu, štatistík a exportov: krajina, jazyk, beh, stav, AI návrh → SQL podmienky."""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import urlencode

from flask import g, request, session
from sqlalchemy import text

import countries
from text_filters import FILTER_LANGUAGES
from web import core, slovak_terms
from web.core import app, logger

# ── krajiny (countries.py, migrácia 006) ─────────────────────────────────────
# Zvolená krajina sa pamätá v session; parameter `c` ju prepne (prepínač pod horným menu, base.html).
# Hodnoty: kód krajiny | 'all' všetky | 'none' nezaradené.

COUNTRY_PAGES = {"/", "/browse", "/stats"}     # stránky, na ktorých prepínač filtruje


def selected_country() -> str:
    valid = {*countries.codes(), "all", "none"}
    c = request.values.get("c")
    if c in valid:
        if request.path in COUNTRY_PAGES:      # export celej DB (c=all) prepínač nemení
            session["country"] = c
        return c
    c = session.get("country")
    return c if c in valid else countries.default_country()


def country_filter(conn, alias: str = "a") -> tuple[str, dict]:
    """(' AND …', parametre) pre zvolenú krajinu; prázdne bez migrácie alebo pri 'all'."""
    if not countries.countries_ready(conn):
        return "", {}
    cond, params = countries.country_sql(selected_country(), alias)
    return (f" AND {cond}" if cond else ""), params


@app.context_processor
def inject_country_tabs():
    def country_tabs() -> list[dict]:
        if request.path not in COUNTRY_PAGES:
            return []
        try:
            with core.get_db_engine().begin() as conn:
                if not countries.countries_ready(conn):
                    return []
                unassigned = conn.execute(text(f"""
                    SELECT COUNT(*) FROM articles a JOIN sources s ON s.id = a.source_id
                    WHERE a.deleted_at IS NULL AND s.is_avoided = 0 AND {countries.country_sql("none")[0]}
                """)).scalar()
        except Exception:
            logger.exception("Prepínač krajín sa nepodarilo načítať")
            return []
        active = g.get("country_active") or selected_country()
        tabs = [(c, n) for c, n in countries.names().items()] + [("all", "Všetky")]
        if unassigned or active == "none":
            tabs.append(("none", f"Nezaradené ({unassigned})"))
        # run/rstate: zoznam z runu je naprieč krajinami, prepnutie krajiny ho opúšťa
        keep = [(k, v) for k, v in request.args.items() if k not in ("c", "run", "rstate")]
        return [{"code": c, "name": n, "active": c == active,
                 "url": f"{request.path}?{urlencode([*keep, ('c', c)])}"} for c, n in tabs]
    return {"country_tabs": country_tabs}


def parse_del_mode(value: str) -> tuple[bool, bool]:
    """Parameter `del`: '0' bez zmazaných | '1' aj zmazané | 'ai' len vyradené AI (šport).
    Vracia (include_deleted, only_ai_sport)."""
    return value in ("1", "ai"), value == "ai"


# Filter podľa runu (preklik zo stránky Process): run = priečinok runu, rstate = stĺpec štatistiky
RUN_NAME_RE = re.compile(r"^[\w.-]+$")
RUN_STATES = {
    # rovnaké definície ako _run_db_stats()
    "new": """a.id IN (SELECT ra2.article_id FROM run_articles ra2 JOIN runs r2 ON r2.id = ra2.run_id
                       WHERE r2.bundle_filename = :run_bf
                         AND ra2.run_id = (SELECT MIN(x.run_id) FROM run_articles x WHERE x.article_id = ra2.article_id))""",
    "extracted": "a.deleted_at IS NULL AND a.content_text IS NOT NULL",
    "errors": "a.deleted_at IS NULL AND a.content_text IS NULL AND a.fetch_error IS NOT NULL",
    "pending": "a.deleted_at IS NULL AND a.content_text IS NULL AND a.fetch_error IS NULL",
    "removed": "a.deleted_at IS NOT NULL",
}
RUN_STATE_LABELS = {"new": "nové", "extracted": "extrahované", "errors": "chyby", "pending": "čaká", "removed": "vyradené"}

# Stav extrakcie v celej DB (preklik z úvodnej stránky) — rovnaké pravidlá ako extract_bulk.fetch_pending
EXTRACT_STATE_LABELS = {"pending": "čaká na extrakciu", "failed": "neúspešná extrakcia"}

# AI návrh relevancie (ai_relevance.py, migrácia 004) — kým stĺpce chýbajú, zobrazí sa NULL a filter sa ignoruje
AI_RELEVANCE_COLS = "a.ai_relevance, a.ai_relevance_conf, a.ai_relevance_reason, a.ai_relevance_at"
AI_RELEVANCE_NULL_COLS = ("NULL AS ai_relevance, NULL AS ai_relevance_conf, NULL AS ai_relevance_reason, "
                          "NULL AS ai_relevance_at")
AI_RELEVANCE_FILTERS = {"1": "a.ai_relevance = 1", "0": "a.ai_relevance = 0",
                        "none": "a.ai_relevance_at IS NULL"}


def ai_relevance_ready(conn) -> bool:
    from ai_relevance import columns_ready
    return columns_ready(conn)


def selected_ai_filter(ai_ready: bool) -> str | None:
    """Filter „AI návrh“ z parametra `ai`; None = bez filtra (aj neznáma hodnota alebo chýbajúca migrácia)."""
    value = request.args.get("ai")
    return value if ai_ready and value in AI_RELEVANCE_FILTERS else None


def selected_extract_state() -> str | None:
    value = request.args.get("state")
    return value if value in EXTRACT_STATE_LABELS else None


def _extract_state_sql(state: str) -> str:
    from extract_bulk import TRANSIENT_ERROR_SQL
    if state == "pending":
        return f"a.content_text IS NULL AND (a.fetched_at IS NULL OR {TRANSIENT_ERROR_SQL})"
    # failed: bez irelevantných (relevance=0 — komerčné, nežiaduca URL, ručne označené), tie netreba riešiť
    return (f"a.content_text IS NULL AND a.fetched_at IS NOT NULL AND NOT {TRANSIENT_ERROR_SQL}"
            " AND (a.relevance IS NULL OR a.relevance <> 0)")


def parse_run_filter(run: str | None, rstate: str | None) -> tuple[str | None, str | None]:
    """Validuje parametre run/rstate z requestu; neplatné hodnoty ignoruje."""
    run = (run or "").strip()
    run = run if run and RUN_NAME_RE.match(run) else None
    rstate = rstate if run and rstate in RUN_STATES else None
    return run, rstate


# Deň publikácie: published_at_real, inak ISO text z vyhľadávania (graf na /stats aj filter v /browse)
PUB_DATE_SQL = "COALESCE(DATE(a.published_at_real), DATE(STR_TO_DATE(a.published_at_text, '%Y-%m-%d')))"


# Jazyk článku: zo stiahnutého textu, inak odhad z titulku pri vyhľadávaní
LANG_SQL = "COALESCE(NULLIF(a.lang_detected, ''), NULLIF(a.language, ''))"


def selected_lang() -> str | None:
    """Filter jazyka z parametra lang: kód jazyka | 'other' = iné ako FILTER_LANGUAGES; neplatný sa ignoruje."""
    value = (request.args.get("lang") or "").strip().lower()
    return value if re.fullmatch(r"[a-z]{2,3}(-[a-z]{2,4})?|other", value) else None


def selected_pub_range() -> tuple[date | None, date | None]:
    """Obdobie publikácie z parametrov pub_from/pub_to (YYYY-MM-DD, vrátane); neplatný dátum sa ignoruje."""
    def parse(name: str) -> date | None:
        try:
            return date.fromisoformat((request.args.get(name) or "").strip())
        except ValueError:
            return None
    return parse("pub_from"), parse("pub_to")


def build_filters(days: int, extraction: str, only_slovak: bool, relevance: str, include_deleted: bool, include_avoided: bool,
                  only_ai_sport: bool = False, run: str | None = None, run_state: str | None = None,
                  extract_state: str | None = None, ai_relevance: str | None = None, country: str | None = None,
                  pub_from: date | None = None, pub_to: date | None = None, lang: str | None = None):
    """
    Zostaví WHERE klauzulu pre browse/export.

    extraction:      'ok' | 'unextracted' | 'all'
    relevance:       'all' | '1' | '0' | 'null' | '1_or_null' | '0_or_null'
    include_deleted: True  → zahrnie záznamy so soft-delete (deleted_at IS NOT NULL)
    include_avoided: True  → zahrnie záznamy zo zdrojov s is_avoided=1
    only_ai_sport:   True  → len články vyradené AI ako šport (ai_label='sport')
    run:             priečinok runu (run_XXX) → len články prepojené s jeho ingestami (run_articles)
    run_state:       new | extracted | errors | pending | removed — ako stĺpce na stránke Process
    extract_state:   pending | failed — ako „Čaká na extrakciu“ / „Neúspešná extrakcia“ na úvodnej stránke
    ai_relevance:    '1' | '0' | 'none' — AI návrh relevancie (ai_relevance.py); None = bez filtra
    country:         kód krajiny | 'none' nezaradené | 'all' / None = bez filtra (countries.py)
    pub_from/pub_to: deň publikácie od/do vrátane (preklik zo stĺpca grafu na /stats)
    lang:            kód jazyka | 'other' iné ako FILTER_LANGUAGES

    Tlačítká na browse.html:
      Reset        — days=0, extraction=all, rel=1_or_null, del=0, av=0  (default pri /browse)
      Všetky v DB  — days=0, extraction=all, rel=all,       del=1, av=1
      Skryté       — days=0, extraction=all, rel=0_or_null, del=1, av=1
    """
    where = []
    params = {}

    if days > 0:
        # čas DB (last_seen_at zapisuje DB cez NOW()); kontajner môže mať iné časové pásmo
        where.append("a.last_seen_at >= NOW() - INTERVAL :days DAY")
        params["days"] = days

    if not include_deleted:
        where.append("a.deleted_at IS NULL")

    if not include_avoided:
        where.append("s.is_avoided = 0")

    if only_ai_sport:
        where.append("a.ai_label = 'sport'")

    if run:
        params["run_bf"] = f"{run}/news_bundle.json"
        where.append("""a.id IN (SELECT ra.article_id FROM run_articles ra JOIN runs r ON r.id = ra.run_id
                                 WHERE r.bundle_filename = :run_bf)""")
        if run_state:
            where.append(f"({RUN_STATES[run_state]})")

    if extract_state in EXTRACT_STATE_LABELS:
        where.append(f"({_extract_state_sql(extract_state)})")

    if ai_relevance in AI_RELEVANCE_FILTERS:
        where.append(AI_RELEVANCE_FILTERS[ai_relevance])

    country_cond, country_params = countries.country_sql(country)
    if country_cond:
        where.append(country_cond)
        params.update(country_params)

    if pub_from:
        where.append(f"{PUB_DATE_SQL} >= :pub_from")
        params["pub_from"] = pub_from
    if pub_to:
        where.append(f"{PUB_DATE_SQL} <= :pub_to")
        params["pub_to"] = pub_to

    if lang == "other":
        where.append(f"{LANG_SQL} NOT IN ({', '.join(repr(c) for c in FILTER_LANGUAGES)})")
    elif lang:
        where.append(f"{LANG_SQL} = :lang")
        params["lang"] = lang

    if extraction == "unextracted":
        where.append("a.content_text IS NULL")
    elif extraction == "ok":
        where.append("a.extraction_ok = 1")

    if relevance in ("1", "0"):
        where.append("a.relevance = :rel")
        params["rel"] = int(relevance)
    elif relevance == "null":
        where.append("a.relevance IS NULL")
    elif relevance == "1_or_null":
        where.append("(a.relevance = 1 OR a.relevance IS NULL)")
    elif relevance == "0_or_null":
        where.append("(a.relevance = 0 OR a.relevance IS NULL)")

    # Slovak context filter:
    # If extracted text exists -> search there; else fall back to title/snippet.
    if only_slovak:
        like_terms = []
        for i, term in enumerate(slovak_terms.SLOVAK_TERMS):
            key = f"t{i}"
            params[key] = f"%{term.lower()}%"
            like_terms.append(
                f"(LOWER(COALESCE(a.content_text,'')) LIKE :{key}"
                f" OR LOWER(COALESCE(a.title,'')) LIKE :{key}"
                f" OR LOWER(COALESCE(a.snippet,'')) LIKE :{key})"
            )
        where.append("(" + " OR ".join(like_terms) + ")")

    return (" AND ".join(where) if where else "1=1"), params


def browse_q_from_request():
    """
    Vytiahne len browse filtre (days/extraction/sk/rel/del/av/run/rstate/c) z requestu.
    Funguje pre GET aj POST, lebo request.values = args + form.
    """
    allowed = {"days", "extraction", "sk", "rel", "del", "av", "run", "rstate", "state", "ai", "c", "pub_from", "pub_to", "lang"}
    q = request.values.to_dict(flat=True)
    return {k: v for k, v in q.items() if k in allowed}


def get_selected_article_ids():
    """
    Robustne vytiahne vybrané article IDs z formu.
    Podporuje viacero názvov inputov: ids, article_id, article_ids, id, selected...
    """
    candidate_keys = ("ids", "article_id", "article_ids", "id", "selected", "selected_ids")

    raw = []
    for k in candidate_keys:
        raw.extend(request.form.getlist(k))

    # niekedy príde ako jeden CSV string: "1,2,3"
    if len(raw) == 1 and isinstance(raw[0], str) and "," in raw[0]:
        raw = [x.strip() for x in raw[0].split(",") if x.strip()]

    ids = []
    for x in raw:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue

    # deduplikácia, zachovať poradie
    seen = set()
    out = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out
