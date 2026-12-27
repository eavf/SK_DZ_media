"""Kontrola údajov po dennom behu: články, pri ktorých je pravdepodobne chyba a nikto by si ju nevšimol.

1. Podozrivý dátum vydania: dátum zo stránky je o viac ako MIN_DIFF_DAYS starší než dátum z vyhľadávania. Býva to dátum
   zo šablóny webu (one3.news 1. 1. 2013, elmoudjahid.dz 26. 4. 2026, sarih.dz 1. 1. 2026) a článok je potom v zlom
   týždni štatistík. Weby ministerstiev a veľvyslanectiev sa vynechávajú, staré správy sú tam bežné.
2. Neposúdené články: ani človek, ani AI (nestiahol sa text a titulok spomína Slovensko, alebo AI zlyhala).

Hlásia sa len články nájdené za posledných CHECK_DAYS dní, ktoré nie sú zmazané, umlčané ani označené ako irelevantné.
Opravený alebo označený článok sa už nehlási. Nič sa nemení, scheduler dá výsledok do upozornení v dennom e-maile.

    python data_checks.py [--days 90]      # vypíše nálezy
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime, timedelta

from sqlalchemy import text

import ai_relevance
from config.config import get_db_engine, init_cli
from digest import public_url, short_date, shorten
from extract_articles_reworked import search_date_from_text
from fix_html_dates import MIN_DIFF_DAYS

CHECK_DAYS = 7
MAX_LISTED = 10
TITLE_CHARS = 90
FRESH_HOURS = 20        # neposúdené: články z práve skončeného behu ešte nie, AI ich skúsi aj zajtra

DATES_HEADING = ("Podozrivý dátum vydania, pravdepodobne zo šablóny webu "
                 "(oprav ho v detaile článku cez „Editovať“ alebo článok označ ako irelevantný):")
UNJUDGED_HEADING = "Články, ktoré zatiaľ neposúdil človek ani AI (pozri ich a označ relevantné alebo irelevantné):"

_ACTIVE = "a.deleted_at IS NULL AND s.is_avoided = 0 AND a.first_seen_at >= :since"


def _day(value) -> date:
    return date.fromisoformat(str(value)[:10])


def _is_ministry(domain: str) -> bool:
    from search_mfa_sites import is_official_site
    return domain == "mfa.gov.dz" or domain.endswith(".mfa.gov.dz") or is_official_site(domain)


def suspicious_dates(conn, days: int = CHECK_DAYS) -> list[dict]:
    """[{id, domain, title, page, search, same}]; same = koľko iných článkov webu má ten istý dátum zo stránky."""
    rows = conn.execute(text(f"""
        SELECT a.id, a.source_id, s.domain, COALESCE(a.title_fr, a.title) AS title, a.title AS original,
               a.published_at_real, a.published_at_text
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE {_ACTIVE} AND a.published_conf = 'absolute' AND a.published_at_real IS NOT NULL
          AND (a.relevance IS NULL OR a.relevance <> 0)
        ORDER BY a.id DESC
    """), {"since": datetime.now() - timedelta(days=days)}).mappings().fetchall()
    out = []
    for r in rows:
        search, page = search_date_from_text(r["published_at_text"]), _day(r["published_at_real"])
        if not search or (_day(search) - page).days <= MIN_DIFF_DAYS or _is_ministry(r["domain"]):
            continue
        same = conn.execute(text("""
            SELECT COUNT(DISTINCT title) FROM articles
            WHERE source_id = :s AND published_conf = 'absolute' AND published_at_real >= :d AND published_at_real < :next
              AND title <> :title
        """), {"s": r["source_id"], "d": page, "next": page + timedelta(days=1), "title": r["original"] or ""}).scalar()
        out.append({"id": r["id"], "domain": r["domain"], "title": r["title"], "page": page, "search": _day(search),
                    "same": int(same or 0)})
    return out


def unjudged(conn, days: int = CHECK_DAYS) -> list[dict]:
    """[{id, domain, title, reason}] — bez hodnotenia človeka, kontroly športu aj návrhu relevancie."""
    no_suggestion = "AND a.ai_relevance IS NULL" if ai_relevance.columns_ready(conn) else ""
    rows = conn.execute(text(f"""
        SELECT a.id, s.domain, COALESCE(a.title_fr, a.title) AS title, a.fetch_error, a.fetched_at,
               a.content_text IS NOT NULL AS has_text
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE {_ACTIVE} AND a.first_seen_at < :before
          AND a.relevance IS NULL AND a.ai_label IS NULL AND a.ai_checked_at IS NULL {no_suggestion}
        ORDER BY a.id DESC
    """), {"since": datetime.now() - timedelta(days=days),
           "before": datetime.now() - timedelta(hours=FRESH_HOURS)}).mappings().fetchall()
    return [{"id": r["id"], "domain": r["domain"], "title": r["title"], "reason": _reason(r)} for r in rows]


def _reason(row) -> str:
    if row["has_text"]:
        return "AI ho neposúdila"
    if not row["fetched_at"]:
        return "text sa ešte nesťahoval"
    error = row["fetch_error"] or ""
    status = re.match(r"HTTPError: (\d{3})", error)
    return "text sa nestiahol" + (f" (HTTP {status.group(1)})" if status else f" ({error[:40]})" if error else "")


def _listed(items: list[dict], line) -> list[tuple[str, str | None]]:
    """Riadky upozornenia (text, odkaz na článok v aplikácii); dlhý zoznam sa skráti."""
    base = public_url()
    out = [(line(i), f"{base}/article/{i['id']}" if base else None) for i in items[:MAX_LISTED]]
    return out + ([(f"… a ďalšie: {len(items) - MAX_LISTED}", None)] if len(items) > MAX_LISTED else [])


def _date_line(i: dict) -> str:
    same = f"; rovnaký dátum majú aj iné články webu: {i['same']}" if i["same"] else ""
    return (f"#{i['id']} {i['domain']}: na stránke {short_date(i['page'])}, podľa vyhľadávania {short_date(i['search'])}{same}"
            f" – {shorten(i['title'] or '(bez názvu)', TITLE_CHARS)}")


def _unjudged_line(i: dict) -> str:
    return f"#{i['id']} {i['domain']}: {i['reason']} – {shorten(i['title'] or '(bez názvu)', TITLE_CHARS)}"


def alerts(days: int = CHECK_DAYS) -> list[tuple[str, list[tuple[str, str | None]]]]:
    """Upozornenia pre digest.Digest.alerts; bez nálezu prázdny zoznam."""
    with get_db_engine().connect() as conn:
        dates, waiting = suspicious_dates(conn, days), unjudged(conn, days)
    return [(heading, _listed(items, line)) for heading, items, line in
            ((DATES_HEADING, dates, _date_line), (UNJUDGED_HEADING, waiting, _unjudged_line)) if items]


def main() -> int:
    ap = argparse.ArgumentParser(description="Vypíše články s podozrivým dátumom a neposúdené články (nič nemení).")
    ap.add_argument("--days", type=int, default=CHECK_DAYS, help=f"články nájdené za posledných N dní (default {CHECK_DAYS})")
    args = ap.parse_args()
    init_cli("data_checks")
    with get_db_engine().connect() as conn:
        for heading, items, line in ((DATES_HEADING, suspicious_dates(conn, args.days), _date_line),
                                     (UNJUDGED_HEADING, unjudged(conn, args.days), _unjudged_line)):
            print(f"{heading} {len(items)}")
            for i in items:
                print("  " + line(i))
    return 0


if __name__ == "__main__":
    sys.exit(main())
