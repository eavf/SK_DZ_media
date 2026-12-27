"""
Tests for build_sk_timeline (web/stats.py): graf na /stats má stĺpec za každý deň/týždeň obdobia.
"""
from __future__ import annotations

from datetime import date

from web.stats import build_sk_timeline


def row(day, sk, rel=0, new=0):
    return {"day": day, "sk_count": sk, "sk_new": new, "sk_rel": rel}


def test_missing_days_are_zero():
    bars = build_sk_timeline([row(date(2026, 12, 3), 4, 1), row(date(2026, 12, 7), 2)],
                             date(2026, 12, 1), date(2026, 12, 10), by_week=False)
    assert [b["label"] for b in bars] == [f"12-{d:02d}" for d in range(1, 11)]
    assert [b["total"] for b in bars] == [0, 0, 4, 0, 0, 0, 2, 0, 0, 0]
    assert (bars[2]["height"], bars[6]["height"], bars[0]["height"]) == (100, 50, 0)
    assert all(b["show_label"] for b in bars)
    assert all(b["last_day"] == b["day"] for b in bars)


def test_parts_add_up_to_total():
    bar = build_sk_timeline([row(date(2026, 12, 3), 12, rel=2, new=7)], date(2026, 12, 3), date(2026, 12, 3), by_week=False)[0]
    assert (bar["total"], bar["new"], bar["rel"], bar["irrel"]) == (12, 7, 2, 3)


def test_weeks_across_new_year():
    bars = build_sk_timeline([row(date(2026, 12, 28), 3), row(date(2027, 1, 11), 1)],
                             date(2026, 12, 21), date(2027, 1, 13), by_week=True)
    assert [(b["day"], b["total"]) for b in bars] == [
        ("2026-12-21", 0), ("2026-12-28", 3), ("2027-01-04", 0), ("2027-01-11", 1)]
    assert bars[1]["last_day"] == "2027-01-03"


def test_future_date_extends_axis():
    bars = build_sk_timeline([row(date(2026, 12, 12), 1)], date(2026, 12, 9), date(2026, 12, 10), by_week=False)
    assert len(bars) == 4 and bars[-1]["total"] == 1


def test_long_period_has_sparse_labels():
    bars = build_sk_timeline([row(date(2026, 12, 1), 1)], date(2026, 9, 11), date(2026, 12, 10), by_week=False)
    assert len(bars) == 91 and sum(b["show_label"] for b in bars) == 13


def test_no_data_means_no_chart():
    assert build_sk_timeline([], date(2026, 12, 1), date(2026, 12, 10), by_week=False) == []
