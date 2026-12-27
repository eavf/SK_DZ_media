"""Hromadné hodnotenie článkov v Browse (/bulk/label) na SQLite."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import app as app_module
from web import auth, core


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as c:
        c.execute(text("CREATE TABLE articles (id INTEGER PRIMARY KEY, relevance INT, relevance_note TEXT, deleted_at TEXT)"))
        c.execute(text("""INSERT INTO articles VALUES (1, NULL, NULL, NULL), (2, 0, 'auto: komerčné (promo)', NULL),
                          (3, NULL, 'moja poznámka', NULL), (4, NULL, 'auto: duplikát #1', '2026-12-01'), (5, NULL, NULL, NULL)"""))
    monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(core, "get_db_engine", lambda: engine)
    monkeypatch.setattr(auth.login_manager, "_user_callback", lambda uid: auth.User(1, "t", "power"))
    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s["_user_id"], s["_fresh"] = "1", True

    def rows():
        with engine.connect() as c:
            return {r[0]: (r[1], r[2]) for r in c.execute(text("SELECT id, relevance, relevance_note FROM articles"))}

    def flashes():
        with client.session_transaction() as s:
            return [m for _, m in s.pop("_flashes", [])]
    return client, rows, flashes


@pytest.mark.parametrize("sent, stored, message", [
    ("1", 1, "Označené ako relevantné: 4"), ("0", 0, "Označené ako irelevantné: 4"), ("null", None, "Hodnotenie zrušené: 4")])
def test_label_selected_articles(env, sent, stored, message):
    client, rows, flashes = env
    r = client.post("/bulk/label", data={"relevance": sent, "ids": ["1", "2", "3", "4"]})
    assert r.status_code == 302 and flashes() == [message]
    assert rows() == {1: (stored, None), 2: (stored, None),           # automatická poznámka po ručnom hodnotení neplatí
                      3: (stored, "moja poznámka"), 4: (stored, "auto: duplikát #1"),    # ručná a dôvod zmazania ostávajú
                      5: (None, None)}


def test_filters_are_kept_and_nothing_selected(env):
    client, rows, flashes = env
    before = rows()
    r = client.post("/bulk/label", data={"relevance": "0", "rel": "null", "ai": "0", "c": "tn", "days": "30"})
    assert all(x in r.headers["Location"] for x in ("rel=null", "ai=0", "c=tn", "days=30"))
    assert "relevance" not in r.headers["Location"]
    assert rows() == before and flashes() == ["Nie je označený žiadny článok."]


@pytest.mark.parametrize("value", ["2", "", None, "1 OR 1=1"])
def test_bad_value(env, value):
    client, rows, _ = env
    before = rows()
    assert client.post("/bulk/label", data={"relevance": value, "ids": "1"} if value is not None else {"ids": "1"}).status_code == 400
    assert rows() == before
