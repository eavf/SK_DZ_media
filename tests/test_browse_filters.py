"""
Tests for browse filters (web/filters.py, browse.html): štítky aktívnych filtrov hore a prenos filtra AI návrh do odkazov.
DB je falošná — zoznam je prázdny, zachytáva sa len SQL.
"""
from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

import ai_relevance
import app as app_module
from web import auth, core, export, filters
import countries


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(countries, "countries_ready", lambda conn: False)
    monkeypatch.setattr(ai_relevance, "columns_ready", lambda conn: True)
    conn, sqls = MagicMock(), []

    def execute(stmt, params=None):
        sqls.append(str(stmt))
        res = MagicMock()
        res.fetchall.return_value = []
        return res
    conn.execute.side_effect = execute
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    monkeypatch.setattr(core, "get_db_engine", lambda: engine)
    monkeypatch.setattr(auth.login_manager, "_user_callback", lambda uid: auth.User(1, "t", "power"))
    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s["_user_id"], s["_fresh"] = "1", True
    return client, sqls


def topbar(html: str) -> str:
    return html.split('<div class="left">')[1].split('<div class="right">')[0]


@pytest.mark.parametrize("value,label", [("1", "AI: relevantné"), ("0", "AI: nerelevantné"), ("none", "AI: neposúdené")])
def test_ai_filter_has_pill(env, value, label):
    client, sqls = env
    html = client.get(f"/browse?ai={value}").get_data(as_text=True)
    assert f">{label}</span>" in topbar(html)
    assert any(filters.AI_RELEVANCE_FILTERS[value] in s for s in sqls)


@pytest.mark.parametrize("query", ["", "?ai=", "?ai=xx"])
def test_no_pill_without_ai_filter(env, query):
    html = env[0].get("/browse" + query).get_data(as_text=True)
    assert "AI:" not in topbar(html) and "&ai=" not in html


def test_ai_filter_kept_in_links(env):
    html = env[0].get("/browse?ai=1&run=run_X&state=pending").get_data(as_text=True)
    links = re.findall(r'href="(/export/[^"]+|/browse\?days=[^"]+)"', html)
    assert len(links) == 4 and all("&ai=1" in link for link in links)
    assert '["ai", "1"]' in html


def test_run_and_state_kept_in_export_links(env):
    html = env[0].get("/browse?run=run_X&rstate=new&state=pending").get_data(as_text=True)
    links = re.findall(r'href="(/export/[^"]+)"', html)
    assert len(links) == 2 and all("&run=run_X&rstate=new&state=pending" in link for link in links)


@pytest.mark.parametrize("func", ["export_csv", "export_word"])
@pytest.mark.parametrize("query,expected", [
    ("ai=1", "a.ai_relevance = 1"),
    ("run=run_X", "r.bundle_filename = :run_bf"),
    ("run=run_X&rstate=extracted", filters.RUN_STATES["extracted"]),
    ("state=failed", filters._extract_state_sql("failed")),
    ("pub_from=2026-12-14", f"{filters.PUB_DATE_SQL} >= :pub_from"),
    ("pub_to=2026-12-14", f"{filters.PUB_DATE_SQL} <= :pub_to"),
    ("lang=ber", f"{filters.LANG_SQL} = :lang"),
    ("lang=other", f"{filters.LANG_SQL} NOT IN ('ar', 'fr', 'en', 'ber')"),
])
def test_export_uses_list_filters(env, func, query, expected):
    _, sqls = env
    view = getattr(export, func)
    while hasattr(view, "__wrapped__"):
        view = view.__wrapped__
    with app_module.app.test_request_context(f"/export?{query}"):
        view()
    assert any(expected in s for s in sqls)


def test_publication_range_filters_and_is_kept(env):
    client, sqls = env
    html = client.get("/browse?pub_from=2026-12-14&pub_to=2026-12-20&run=run_X&state=pending").get_data(as_text=True)
    assert any(":pub_from" in s and ":pub_to" in s for s in sqls)
    assert "publikované: 2026-12-14 – 2026-12-20" in topbar(html)
    links = re.findall(r'href="(/export/[^"]+|/browse\?days=[^"]+)" title="Zrušiť filter (?:runu|stavu)|href="(/export/[^"]+)"', html)
    assert len(links) == 4 and all("&pub_from=2026-12-14&pub_to=2026-12-20" in (a or b) for a, b in links)
    cancel = re.search(r'href="([^"]+)" title="Zrušiť filter dátumu', html).group(1)
    assert "pub_" not in cancel and "&run=run_X" in cancel and "&state=pending" in cancel
    assert '["pub_from", "2026-12-14"]' in html and '["pub_to", "2026-12-20"]' in html


def test_invalid_publication_date_is_ignored(env):
    client, sqls = env
    assert client.get("/browse?pub_from=xx&pub_to=2026-13-45").status_code == 200
    assert not any(":pub_" in s for s in sqls)


def test_language_filter_has_pill_and_is_kept(env):
    html = env[0].get("/browse?lang=ber&run=run_X&state=pending&pub_from=2026-12-14").get_data(as_text=True)
    assert "jazyk: tamazight (berberčina)" in topbar(html)
    links = re.findall(r'href="(/export/[^"]+|/browse\?days=[^"]+)"', html)
    assert len(links) == 5 and all("&lang=ber" in link for link in links)
    assert '["lang", "ber"]' in html and '<option value="ber" selected>' in html


def test_invalid_language_is_ignored(env):
    client, sqls = env
    assert client.get("/browse?lang=x';--").status_code == 200
    assert not any("= :lang" in s for s in sqls)
