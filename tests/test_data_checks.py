"""Kontrola údajov po dennom behu (data_checks.py) na SQLite a jej zobrazenie v e-maile."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import data_checks
import digest
import scheduler

NOW = datetime.now()


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as c:
        c.execute(text("CREATE TABLE sources (id INTEGER PRIMARY KEY, domain TEXT UNIQUE, is_avoided INT DEFAULT 0)"))
        c.execute(text("""CREATE TABLE articles (id INTEGER PRIMARY KEY, source_id INT, title TEXT, title_fr TEXT, first_seen_at TEXT,
            published_at_real TEXT, published_at_text TEXT, published_conf TEXT, content_text TEXT, fetched_at TEXT, fetch_error TEXT,
            relevance INT, deleted_at TEXT, ai_label TEXT, ai_checked_at TEXT, ai_relevance INT)"""))
    monkeypatch.setattr(data_checks, "get_db_engine", lambda: engine)
    monkeypatch.setattr(data_checks.ai_relevance, "columns_ready", lambda conn: True)

    def add(domain, days_ago=1, avoided=0, **cols):
        row = {"title": "Titulok", "first_seen_at": (NOW - timedelta(days=days_ago, minutes=5)).isoformat(" "), "content_text": "text",
               "fetched_at": "2026-12-01", "ai_label": "other", "ai_checked_at": "2026-12-01", **cols}
        with engine.begin() as c:
            c.execute(text("INSERT OR IGNORE INTO sources (domain, is_avoided) VALUES (:d, :a)"), {"d": domain, "a": avoided})
            row["source_id"] = c.execute(text("SELECT id FROM sources WHERE domain = :d"), {"d": domain}).scalar()
            return c.execute(text(f"INSERT INTO articles ({', '.join(row)}) VALUES ({', '.join(':' + k for k in row)})"), row).lastrowid
    add.engine = engine
    return add


def dated(page, search="2026-11-03", **more):
    return {"published_at_real": f"{page} 00:00:00", "published_at_text": search, "published_conf": "absolute", **more}


def dates(db, **kw):
    with db.engine.connect() as c:
        return [(i["id"], i["same"]) for i in data_checks.suspicious_dates(c, **kw)]


def unjudged(db, **kw):
    with db.engine.connect() as c:
        return {i["id"]: i["reason"] for i in data_checks.unjudged(c, **kw)}


def test_first_article_with_template_date_is_reported(db):
    a = db("sarih.dz", **dated("2026-01-01"))                                      # skutočný prípad #3636
    db("tsa.dz", **dated("2026-11-01"))
    db("hranica.dz", **dated("2026-10-04"))                                        # presne 30 dní ešte nie
    b = db("hranica.dz", **dated("2026-10-03"), title="31 dní")
    assert dates(db) == [(b, 0), (a, 0)]


def test_same_date_on_the_site_is_counted_also_from_older_and_deleted(db):
    db("one3.news", days_ago=200, title="A", **dated("2013-01-01"))
    db("one3.news", days_ago=100, title="B", deleted_at="2026-10-01", **dated("2013-01-01"))
    db("one3.news", days_ago=100, title="B", deleted_at="2026-10-01", **dated("2013-01-01"))     # ten istý článok
    db("iny.dz", days_ago=100, title="C", **dated("2013-01-01"))
    x = db("one3.news", title="D", **dated("2013-01-01"))
    assert dates(db) == [(x, 2)]


@pytest.mark.parametrize("cols", [
    {"relevance": 0}, {"deleted_at": "2026-12-01"}, {"published_conf": "search"}, {"published_at_text": "il y a 3 jours"},
    {"published_at_text": None}, {"published_at_real": None}, {"days_ago": 8}, {"avoided": 1}])
def test_dates_not_reported(db, cols):
    db("web.dz", **{**dated("2013-01-01"), **cols})
    assert dates(db) == []


@pytest.mark.parametrize("domain", ["mfa.gov.dz", "embbratislava.mfa.gov.dz", "embkiev.mfa.gov.dz", "diplomatie.gov.tn"])
def test_old_news_of_ministries_is_normal(db, domain):
    db(domain, **dated("2022-05-03"))
    assert dates(db) == []


def test_relevant_article_and_longer_period(db):
    a = db("web.dz", days_ago=50, relevance=1, **dated("2013-01-01"))
    assert dates(db) == [] and dates(db, days=60) == [(a, 0)]


def test_unjudged_articles_and_reasons(db):
    empty = {"ai_label": None, "ai_checked_at": None}
    a = db("a.dz", **empty, content_text=None, fetch_error="HTTPError: 403 Client Error: for url: https://a.dz/x")
    b = db("b.dz", **empty, content_text=None, fetch_error="TIMEOUT")
    c = db("c.dz", **empty, content_text=None, fetched_at=None)
    d = db("d.dz", **empty)
    assert unjudged(db) == {a: "text sa nestiahol (HTTP 403)", b: "text sa nestiahol (TIMEOUT)",
                            c: "text sa ešte nesťahoval", d: "AI ho neposúdila"}


@pytest.mark.parametrize("cols", [
    {"ai_label": "other"},                       # posúdený bez textu
    {"ai_checked_at": "2026-12-01"}, {"ai_relevance": 1}, {"relevance": 0}, {"relevance": 1}, {"deleted_at": "2026-12-01"},
    {"days_ago": 0},                             # z práve skončeného behu
    {"days_ago": 8}, {"avoided": 1}])
def test_not_waiting_for_judgement(db, cols):
    db("a.dz", **{"ai_label": None, "ai_checked_at": None, "content_text": None, **cols})
    assert unjudged(db) == {}


def test_works_without_relevance_migration(db, monkeypatch):
    monkeypatch.setattr(data_checks.ai_relevance, "columns_ready", lambda conn: False)
    a = db("a.dz", ai_label=None, ai_checked_at=None, ai_relevance=1)
    assert list(unjudged(db)) == [a]


def test_alerts_in_email(db, monkeypatch):
    assert data_checks.alerts() == []
    monkeypatch.setenv("PUBLIC_URL", "https://dz.example.org")
    for i in range(12):
        x = db("sarih.dz", title=f"<b>Správa</b> {i}", **dated("2026-01-01"))
    alerts = data_checks.alerts()
    assert len(alerts) == 1 and len(alerts[0][1]) == 11 and alerts[0][1][-1] == ("… a ďalšie: 2", None)
    line, url = alerts[0][1][0]
    assert line == (f"#{x} sarih.dz: na stránke 1. 1. 2026, podľa vyhľadávania 3. 11. 2026; "
                    "rovnaký dátum majú aj iné články webu: 11 – <b>Správa</b> 11")
    assert url == f"https://dz.example.org/article/{x}"
    d = digest.Digest(new=[], alerts=[*alerts, ("Iné:", ["obyčajný text"])])
    plain, html = digest.render_text(d), digest.render_html(d)
    assert f"{line} {url}" in plain and "… a ďalšie: 2\n" in plain and "obyčajný text" in plain
    assert f'href="{url}"' in html and "&lt;b&gt;Správa" in html and "<b>Správa" not in html and "obyčajný text" in html


def test_notification_contains_data_problems_and_check_never_breaks_it(monkeypatch):
    for k, v in {"smtp_host": "smtp.x", "notify_to": "a@b", "smtp_user": "u", "smtp_pass": "p", "smtp_port": 587}.items():
        monkeypatch.setattr(scheduler.s, k, v, raising=False)
    smtp = MagicMock()
    monkeypatch.setattr(scheduler.smtplib, "SMTP", smtp)
    scheduler.send_notification(0, 0, None, [], data_problems=[("Podozrivý dátum:", [("#1 web.dz", None)])])
    msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
    assert "#1 web.dz" in msg.get_body(("plain",)).get_content() and "⚠" not in msg["Subject"]
    monkeypatch.setattr(data_checks, "alerts", lambda: 1 / 0)
    assert scheduler.data_alerts() == []
