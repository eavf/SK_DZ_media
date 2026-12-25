"""
fix_html_dates.py — Opraví published_at_real článkov, ktorým sa ako dátum uložil dátum zo šablóny webu.

Do 12/2026 sa dátum hádal z ľubovoľného textu stránky: aps.dz dostával 4. 3. 2024 (dátum vytvorenia kategórie
v menu), one3.news 1. 1. 2013 a pod. Nové články to už nerobia (html_published_date), skript dorovná staré.

Kandidáti: dátum zo stránky je o viac ako MIN_DIFF_DAYS starší ako dátum z vyhľadávania (published_at_text).
Stránka sa stiahne znova a dátum sa určí podľa súčasných pravidiel (choose_published):
  - stránka potvrdí starý dátum (staršie správy na weboch veľvyslanectiev) → nemení sa
  - stránka má iný dátum → uloží sa; nemá žiadny → dátum z vyhľadávania
  - stránka sa nedá stiahnuť → nemení sa (okrem webov z UNRELIABLE_DATE_DOMAINS, tie sa ani nesťahujú)

    python fix_html_dates.py [--domain aps.dz]           # dry-run
    python fix_html_dates.py [--domain aps.dz] --apply   # zapíše
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

import trafilatura
from sqlalchemy import text

from config.config import get_db_engine, init_cli
from extract_articles_reworked import (UNRELIABLE_DATE_DOMAINS, choose_published, html_published_date,
                                       resolve_and_fetch, search_date_from_text)
from extract_bulk import _to_mysql_dt

logger = logging.getLogger("fix_html_dates")

MIN_DIFF_DAYS = 30
FETCH_DELAY = 1.5


def candidates(conn, domain: str | None) -> list[dict]:
    rows = conn.execute(text("""
        SELECT a.id, s.domain, COALESCE(a.final_url, a.url) AS url, a.title, a.published_at_text, a.published_at_real
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE a.published_conf = 'absolute' AND a.published_at_text REGEXP '^20[0-9]{2}-[0-9]{2}-[0-9]{2}'
          AND a.published_at_real < STR_TO_DATE(LEFT(a.published_at_text, 10), '%Y-%m-%d') - INTERVAL :days DAY
          AND (:domain IS NULL OR s.domain = :domain)
        ORDER BY s.domain, a.id
    """), {"days": MIN_DIFF_DAYS, "domain": domain}).mappings().fetchall()
    return [dict(r) for r in rows]


def new_date(row: dict) -> tuple[str | None, str | None] | None:
    """(dátum, published_conf) podľa súčasných pravidiel; None = stránka sa nedá stiahnuť."""
    search = search_date_from_text(row["published_at_text"])
    if row["domain"] in UNRELIABLE_DATE_DOMAINS:
        return choose_published(None, search)
    try:
        _, _, html, _, _ = resolve_and_fetch(row["url"])
    except Exception as e:
        logger.warning("id=%s (%s): stránka nedostupná (%s) — nemením", row["id"], row["domain"], type(e).__name__)
        return None
    if not html:
        return None
    meta = trafilatura.extract_metadata(html, extensive=False)
    return choose_published(_to_mysql_dt(html_published_date(html, meta)), search)


def main() -> int:
    ap = argparse.ArgumentParser(description="Oprava dátumov prevzatých zo šablóny webu (default dry-run).")
    ap.add_argument("--apply", action="store_true", help="zapísať do DB")
    ap.add_argument("--domain", help="len jedna doména, napr. aps.dz")
    args = ap.parse_args()
    init_cli("fix_html_dates")
    engine = get_db_engine()
    with engine.connect() as conn:
        rows = candidates(conn, args.domain)
    counts = {"changed": 0, "same": 0, "unavailable": 0}
    for i, r in enumerate(rows):
        if i and r["domain"] not in UNRELIABLE_DATE_DOMAINS:
            time.sleep(FETCH_DELAY)
        res = new_date(r)
        old = str(r["published_at_real"])
        if res is None:
            counts["unavailable"] += 1
            continue
        if not res[0] or res[0][:10] == old[:10]:
            counts["same"] += 1
            continue
        counts["changed"] += 1
        # starý dátum sa vypíše — z logu sa dá zmena vrátiť
        print(f"id={r['id']} {r['domain']}: {old[:10]} → {res[0][:10]} ({res[1]}) | {(r['title'] or '')[:70]}")
        if args.apply:
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE articles SET published_at_real = :d, published_conf = :c
                    WHERE id = :id AND published_at_real = :old
                """), {"d": res[0], "c": res[1], "id": r["id"], "old": r["published_at_real"]})
    print(f"{'Zapísané' if args.apply else 'DRY-RUN'}: kandidátov={len(rows)}, zmenených={counts['changed']}, "
          f"bez zmeny={counts['same']}, nedostupných={counts['unavailable']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
