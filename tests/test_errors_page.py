"""Stránka Errors (web/stats.py): dátum článku a zrozumiteľná chyba namiesto celej adresy."""
from unittest.mock import MagicMock

import pytest

import app as app_module
from web import auth, core, stats

LONG = "HTTPError: 429 Client Error: Too Many Requests for url: https://elmaouid.dz/%D9%85"


@pytest.mark.parametrize("error, label, hint", [
    (LONG, "HTTP 429", "robot"), ("HTTPError: 503 Server Error", "HTTP 503", "strane webu"),
    ("NETWORK_UNREACHABLE", "NETWORK_UNREACHABLE", "relé"), ("AGGREGATOR", "AGGREGATOR", "iných médií"),
    ("ValueError: x", "ValueError", ""), (None, "", ""),
])
def test_label_and_hint(error, label, hint):
    assert stats.error_label(error) == label
    assert hint in stats.error_hint(error) and bool(stats.error_hint(error)) == bool(hint)


def test_page(monkeypatch):
    sqls = []

    def execute(stmt, params=None):
        sqls.append(str(stmt))
        res = MagicMock()
        res.mappings.return_value.all.return_value = [
            {"id": 5, "title": "T", "domain": "elmaouid.dz", "published": "2026-12-26 00:00", "fetch_error": LONG}]
        return res
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value.execute.side_effect = execute
    monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(core, "get_db_engine", lambda: engine)
    monkeypatch.setattr(auth.login_manager, "_user_callback", lambda uid: auth.User(1, "t", "power"))
    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s["_user_id"], s["_fresh"] = "1", True
    html = client.get("/errors").get_data(as_text=True)
    assert "HTTP 429" in html and "Celá databáza" in html and "2026-12-26 00:00" in html
    assert "Posledných 0 dní" not in html
    assert any("DATE_FORMAT" in q for q in sqls) and not any("%%" in q for q in sqls)     # %% vypísalo vzor dátumu
