"""Štatistiky a prehľad chýb sťahovania."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from flask import render_template, request
from sqlalchemy import text

import countries
from text_filters import FILTER_LANGUAGES, language_name, RARE_LANGUAGES
from web import core, slovak_terms
from web.auth import power_required
from web.core import app
from web.filters import country_filter, LANG_SQL, PUB_DATE_SQL, selected_country


def build_sk_timeline(rows, start: date, end: date, by_week: bool) -> list[dict]:
    """
    Stĺpce grafu na /stats: jeden za každý deň (týždeň od pondelka) obdobia, aj keď v ňom nie sú články,
    aby os zodpovedala skutočnému času. rows: day, sk_count, sk_new (neoznačené), sk_rel;
    pri týždňoch je day aj start pondelok.
    """
    step = timedelta(days=7 if by_week else 1)
    counts = {r["day"]: (int(r["sk_count"]), int(r["sk_new"]), int(r["sk_rel"])) for r in rows}
    if not counts:
        return []
    end = max(end, *counts)      # článok môže mať dátum v budúcnosti
    max_sk = max(total for total, *_ in counts.values())
    n_bars = (end - start) // step + 1
    label_every = 1 if n_bars <= 31 else (4 if by_week else 7)
    out = []
    for i in range(n_bars):
        day = start + i * step
        total, new, rel = counts.get(day, (0, 0, 0))
        out.append({
            "day": day.isoformat(),
            "last_day": (day + step - timedelta(days=1)).isoformat(),
            "label": day.isoformat()[5:],
            "show_label": i % label_every == 0,
            "total": total,
            "new": new,
            "rel": rel,
            "irrel": total - new - rel,
            "height": round(total / max_sk * 100, 1),
        })
    return out


def _group_by_country(rows, country: str) -> list[tuple[str, str, list]]:
    """[(kód, názov, riadky)]: zvolená krajina (aj prázdna), pri 'all' všetky a za nimi nezaradené, ak nejaké sú."""
    names = {**countries.names(), "none": "Nezaradené"}
    groups: dict[str, list] = {c: [] for c in names}
    for r in rows:
        groups.setdefault(r["country"], []).append(r)
    return [(c, names.get(c, c), items) for c, items in groups.items()
            if (c == country if country != "all" else c != "none" or items)]


def error_label(fetch_error: str | None) -> str:
    """Skupina chyby: 'HTTPError: 403 …' → 'HTTP 403', inak text pred dvojbodkou."""
    fe = fetch_error or ""
    m = re.search(r"(\d{3})", fe)
    if fe.startswith("HTTPError") and m:
        return f"HTTP {m.group(1)}"
    return fe.split(":")[0].strip() or fe[:40]


_ERROR_HINTS = {
    "HTTP 400": "web odmietol požiadavku ako chybnú (často neplatná adresa)",
    "HTTP 401": "web vyžaduje prihlásenie",
    "HTTP 403": "web odmieta automatické stiahnutie",
    "HTTP 404": "stránka neexistuje",
    "HTTP 410": "stránka bola zrušená",
    "HTTP 429": "web odmieta automatické stiahnutie (limit alebo overenie, že nie si robot)",
    "HTTP 451": "web blokuje prístup z našej krajiny",
    "TIMEOUT": "web neodpovedal včas",
    "NETWORK_UNREACHABLE": "web alebo relé nedostupné",
    "ROBOT_CHECK": "web pýta overenie, že nie si robot",
    "EXTRACTION_EMPTY": "na stránke sa nenašiel text článku",
    "JS_RENDER_REQUIRED": "text sa zobrazí až v prehliadači, automaticky sa nedá prečítať",
    "AGGREGATOR": "stránka len preberá správy iných médií, text sa nesťahuje",
    "PDF_EXTRACTION_EMPTY": "PDF bez textu (sken)",
    "PDF_LEGACY_ENCODING": "PDF v starom kódovaní",
}


def error_hint(fetch_error: str | None) -> str:
    """Slovné vysvetlenie chyby pre stránky Errors a Štatistiky; neznáma chyba → ''."""
    label = error_label(fetch_error)
    return _ERROR_HINTS.get(label) or ("chyba na strane webu" if label.startswith("HTTP 5") else "")


def build_error_stats(rows, country: str = "all") -> list[dict]:
    """Chyby sťahovania po krajinách, pri každej chybe počty podľa jazyka. rows: country, lang, fetch_error, n."""
    out = []
    for code, name, items in _group_by_country(rows, country):
        errors: dict[str, dict[str, int]] = {}
        for r in items:
            langs = errors.setdefault(error_label(r["fetch_error"]), {})
            lang = language_name(r["lang"])
            langs[lang] = langs.get(lang, 0) + int(r["n"])
        top = max((sum(v.values()) for v in errors.values()), default=0)
        out.append({
            "code": code, "name": name, "total": sum(int(r["n"]) for r in items),
            "errors": [{"label": label, "hint": error_hint(label), "n": sum(langs.values()), "pct": round(sum(langs.values()) / top * 100, 1),
                        "langs": sorted(langs.items(), key=lambda x: -x[1])}
                       for label, langs in sorted(errors.items(), key=lambda x: -sum(x[1].values()))],
        })
    return out


def build_language_stats(rows, country: str = "all") -> list[dict]:
    """Jazyky textov po krajinách: zvolená krajina (aj prázdna), pri 'all' všetky a za nimi nezaradené, ak nejaké sú.

    rows: country, lang, n, rel. Článok patriaci viacerým krajinám sa počíta v každej z nich.
    """
    out = []
    for code, name, items in _group_by_country(rows, country):
        total = sum(int(r["n"]) for r in items)
        langs = [{"code": r["lang"], "name": language_name(r["lang"]), "n": int(r["n"]), "rel": int(r["rel"] or 0),
                  "pct": round(int(r["n"]) / total * 100, 1), "rare": r["lang"] in RARE_LANGUAGES, "check": bool(r["lang"]) and r["lang"] not in FILTER_LANGUAGES}
                 for r in sorted(items, key=lambda r: -int(r["n"]))]
        out.append({"code": code, "name": name, "total": total, "langs": langs})
    return out


# Prečo je článok vyradený (deleted_at); poradie = priorita, poznámky zapisuje extrakcia a source_relink.py.
# Vyradenie bez zmienky o Slovensku nemá poznámku, preto sa nedá odlíšiť od ručného zmazania.
REMOVED_REASON_SQL = """CASE
    WHEN a.ai_label = 'sport' THEN 'sport'
    WHEN a.relevance_note LIKE 'auto: duplikát%' THEN 'duplicate'
    WHEN a.relevance_note LIKE 'auto: PDF%' THEN 'pdf'
    ELSE 'other' END"""
REMOVED_LABELS = {
    "other": "bez zmienky o Slovensku alebo zmazané ručne",
    "duplicate": "duplikát",
    "sport": "šport (AI)",
    "pdf": "nečitateľné PDF",
}


def build_removed_stats(rows) -> dict:
    """Vyradené články podľa dôvodu. rows: reason, n → {total, reasons: [(názov, počet)]} od najčastejšieho."""
    counts = {r["reason"]: int(r["n"]) for r in rows}
    return {"total": sum(counts.values()),
            "reasons": [(REMOVED_LABELS[k], n) for k, n in sorted(counts.items(), key=lambda x: -x[1])]}


def build_copy_stats(rows) -> dict:
    """Kópie medzi článkami grafu: ten istý text pod inou adresou (rovnaké pravidlá ako v API, api.group_copies).

    copies = články navyše (skupina 3 rovnakých = 2 kópie), other_site = z toho prevzaté iným webom.
    """
    from api import group_copies
    groups = []
    for main, _, copies in group_copies([(r, None) for r in rows]):
        if copies:
            members = sorted([main, *copies], key=lambda r: r["id"])
            groups.append({"title": main["title"], "articles": members,
                           "other_site": len({r["domain"] for r in members}) - 1})
    groups.sort(key=lambda g: (-len(g["articles"]), -g["articles"][-1]["id"]))
    copies = sum(len(g["articles"]) - 1 for g in groups)
    other_site = sum(g["other_site"] for g in groups)
    return {"copies": copies, "other_site": other_site, "same_site": copies - other_site, "groups": groups}


@app.get("/stats")
def stats():
    domain = (request.args.get("domain") or "").strip().lower()
    days = int(request.args.get("days", 30))
    cutoff = datetime(2000, 1, 1) if days == 0 else datetime.now() - timedelta(days=days)

    engine = core.get_db_engine()

    with engine.begin() as conn:
        c_sql, c_params = country_filter(conn)

    # --- Celkové štatistiky ---
    with engine.begin() as conn:
        totals = conn.execute(text(f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN a.first_seen_at >= :cutoff THEN 1 ELSE 0 END) AS new_count,
                SUM(a.extraction_ok) AS extracted,
                SUM(CASE WHEN a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '' THEN 1 ELSE 0 END) AS with_errors,
                SUM(CASE WHEN a.relevance = 1 THEN 1 ELSE 0 END) AS rel_pos,
                SUM(CASE WHEN a.relevance = 0 THEN 1 ELSE 0 END) AS rel_neg,
                SUM(CASE WHEN a.relevance IS NULL THEN 1 ELSE 0 END) AS rel_null,
                COUNT(DISTINCT a.source_id) AS source_count
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NULL AND a.last_seen_at >= :cutoff{c_sql}
        """), {"cutoff": cutoff, **c_params}).mappings().one()
        removed_rows = conn.execute(text(f"""
            SELECT {REMOVED_REASON_SQL} AS reason, COUNT(*) AS n
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NOT NULL AND a.last_seen_at >= :cutoff{c_sql}
            GROUP BY 1
        """), {"cutoff": cutoff, **c_params}).mappings().all()
    general = dict(totals)
    removed_stats = build_removed_stats(removed_rows)

    # --- Jazyky textov po krajinách (podľa prepínača; „Všetky“ = každá krajina zvlášť) ---
    with engine.begin() as conn:
        with_countries = countries.countries_ready(conn)
        stats_country = selected_country() if with_countries else "dz"
        country_col = "COALESCE(ac.country, 'none')" if with_countries else "'dz'"
        country_join = "LEFT JOIN article_countries ac ON ac.article_id = a.id" if with_countries else ""
        lang_rows = conn.execute(text(f"""
            SELECT {country_col} AS country, {LANG_SQL} AS lang,
                   COUNT(*) AS n, SUM(CASE WHEN a.relevance = 1 THEN 1 ELSE 0 END) AS rel
            FROM articles a
            {country_join}
            WHERE a.deleted_at IS NULL AND a.extraction_ok = 1 AND a.last_seen_at >= :cutoff
            GROUP BY 1, 2
        """), {"cutoff": cutoff}).mappings().all()
    language_stats = build_language_stats(lang_rows, stats_country)

    # --- Rozloženie chýb po krajinách a jazykoch (bez textu je jazyk odhad z titulku) ---
    with engine.begin() as conn:
        err_rows = conn.execute(text(f"""
            SELECT {country_col} AS country, {LANG_SQL} AS lang, a.fetch_error, COUNT(*) AS n
            FROM articles a
            {country_join}
            WHERE a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> ''
              AND a.deleted_at IS NULL
              AND a.last_seen_at >= :cutoff
            GROUP BY 1, 2, 3
        """), {"cutoff": cutoff}).mappings().all()
    error_stats = build_error_stats(err_rows, stats_country)

    # --- SK timeline ---
    # LIKE podmienky z slovak_terms.SLOVAK_TERMS (rovnaká logika ako browse SK filter)
    sk_likes = []
    sk_params = {}
    for i, term in enumerate(slovak_terms.SLOVAK_TERMS):
        k = f"sk{i}"
        sk_params[k] = f"%{term.lower()}%"
        sk_likes.append(
            f"(LOWER(COALESCE(a.content_text,'')) LIKE :{k}"
            f" OR LOWER(COALESCE(a.title,'')) LIKE :{k}"
            f" OR LOWER(COALESCE(a.snippet,'')) LIKE :{k})"
        )
    sk_condition = "(" + " OR ".join(sk_likes) + ")" if sk_likes else "1=0"

    # graf: celé dni, najviac rok dozadu; pri týždňoch od pondelka, aby bol aj prvý týždeň celý
    today = date.today()
    chart_start = today - timedelta(days=min(days, 365) if days > 0 else 365)
    group_by_week = days == 0 or days > 90

    if group_by_week:
        chart_start -= timedelta(days=chart_start.weekday())
        date_expr = f"DATE_SUB({PUB_DATE_SQL}, INTERVAL WEEKDAY({PUB_DATE_SQL}) DAY)"
    else:
        date_expr = PUB_DATE_SQL

    tl_params = {**sk_params, "chart_start": chart_start, **c_params}

    with engine.begin() as conn:
        tl_rows = conn.execute(text(f"""
            SELECT
                {date_expr} AS day,
                COUNT(*) AS sk_count,
                SUM(CASE WHEN a.relevance IS NULL THEN 1 ELSE 0 END) AS sk_new,
                SUM(CASE WHEN a.relevance = 1 THEN 1 ELSE 0 END) AS sk_rel
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE {sk_condition}{c_sql}
              AND a.deleted_at IS NULL
              AND {PUB_DATE_SQL} >= :chart_start
            GROUP BY {date_expr}
            ORDER BY day
        """), tl_params).mappings().all()

    sk_timeline = build_sk_timeline(tl_rows, chart_start, today, group_by_week)

    # Kópie medzi článkami grafu (rovnaké podmienky)
    with engine.begin() as conn:
        copy_rows = conn.execute(text(f"""
            SELECT a.id, a.title, a.url, a.final_url, a.content_text, s.domain
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE {sk_condition}{c_sql}
              AND a.deleted_at IS NULL AND a.content_text IS NOT NULL
              AND {PUB_DATE_SQL} >= :chart_start
        """), tl_params).mappings().all()
    copy_stats = build_copy_stats(copy_rows)

    # 1) TOP 10 (vždy, bez domain filtra)
    with engine.begin() as conn:
        top10 = conn.execute(text("""
            SELECT
                s.id,
                s.domain,
                COALESCE(s.notes, '') AS notes,
                COUNT(a.id) AS total_articles,
                SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END) AS visible_if_unmuted,
                SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS soft_deleted,
                MAX(a.last_seen_at) AS last_seen
            FROM sources s
            JOIN articles a ON a.source_id = s.id
            WHERE s.is_avoided = 1
              AND a.last_seen_at >= :cutoff
            GROUP BY s.id, s.domain, s.notes
            ORDER BY visible_if_unmuted DESC, total_articles DESC
            LIMIT 10
        """), {"cutoff": cutoff}).mappings().all()

    # 1b) Global sum saved (všetky umlčané domény v okne)
    with engine.begin() as conn:
        total_saved_all = conn.execute(text("""
            SELECT
                COALESCE(SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END), 0) AS total_saved
            FROM sources s
            JOIN articles a ON a.source_id = s.id
            WHERE s.is_avoided = 1
              AND a.last_seen_at >= :cutoff
        """), {"cutoff": cutoff}).scalar_one()

    # 2) Tabuľka umlčaných domén (s voliteľným filtrom domain)
    where_extra = ""
    params = {"cutoff": cutoff}
    if domain:
        where_extra = " AND LOWER(s.domain) = :domain "
        params["domain"] = domain

    with engine.begin() as conn:
        rows = conn.execute(text(f"""
            SELECT
                s.id,
                s.domain,
                COALESCE(s.notes, '') AS notes,
                COUNT(a.id) AS total_articles,
                SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END) AS visible_if_unmuted,
                SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS soft_deleted,
                MAX(a.last_seen_at) AS last_seen
            FROM sources s
            JOIN articles a ON a.source_id = s.id
            WHERE s.is_avoided = 1
              AND a.last_seen_at >= :cutoff
              {where_extra}
            GROUP BY s.id, s.domain, s.notes
            ORDER BY visible_if_unmuted DESC, total_articles DESC
        """), params).mappings().all()

    # “ušetrené” = články z umlčaných domén, ktoré by sa inak zobrazili v UI defaultne
    enriched = []
    total_saved = 0
    for r in rows:
        saved = int(r["visible_if_unmuted"] or 0)
        total_saved += saved
        enriched.append({
            "id": r["id"],
            "domain": r["domain"],
            "notes": r["notes"],
            "total_articles": int(r["total_articles"] or 0),
            "saved": saved,
            "soft_deleted": int(r["soft_deleted"] or 0),
            "last_seen": r["last_seen"],
        })

    # 3) Optional: články pre vybranú doménu (aby klik “domain” malo okamžitý efekt priamo v /stats)
    articles = []
    if domain:
        with engine.begin() as conn:
            articles = conn.execute(text("""
                SELECT
                    a.id,
                    a.title,
                    COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i'), a.published_at_text) AS published,
                    COALESCE(a.final_url, a.url) AS url,
                    a.extraction_ok,
                    a.fetch_error,
                    a.deleted_at,
                    a.last_seen_at
                FROM articles a
                JOIN sources s ON s.id = a.source_id
                WHERE LOWER(s.domain) = :domain
                  AND a.last_seen_at >= :cutoff
                ORDER BY a.last_seen_at DESC
                LIMIT 200
            """), {"domain": domain, "cutoff": cutoff}).mappings().all()

    return render_template(
        "stats.html",
        rows=enriched,
        top10=top10,
        articles=articles,
        days=days,
        domain=domain,
        total_saved=total_saved,
        total_saved_all=int(total_saved_all),
        general=general,
        removed_stats=removed_stats,
        copy_stats=copy_stats,
        error_stats=error_stats,
        error_label=error_label,
        error_hint=error_hint,
        sk_timeline=sk_timeline,
        language_stats=language_stats,
        group_by_week=group_by_week,
        country=selected_country(),
    )


ERRORS_LIMIT = 300


@app.get("/errors")
@power_required
def errors_page():
    days = int(request.args.get("days", 0))
    engine = core.get_db_engine()

    date_filter = "AND a.last_seen_at >= (NOW() - INTERVAL :days DAY)" if days > 0 else ""
    params = {"days": days} if days > 0 else {}

    with engine.begin() as conn:
        rows = conn.execute(text(f"""
            SELECT a.id, a.title, s.domain,
                   COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i'), a.published_at_text) AS published,
                   a.fetch_error, a.http_status, a.last_seen_at
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NULL
              {date_filter}
              AND (a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '')
            ORDER BY a.last_seen_at DESC
            LIMIT {ERRORS_LIMIT}
        """), params).mappings().all()

    return render_template("errors.html", rows=rows, days=days, limit=ERRORS_LIMIT,
                           error_label=error_label, error_hint=error_hint)
