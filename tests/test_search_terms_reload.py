"""Zmena search_terms.json sa prejaví vo všetkých procesoch webu bez reštartu (web/slovak_terms.py)."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

import app as app_module
from web import auth, core, settings_pages, slovak_terms

START = {"slovakia": ["Slovaquie"], "algeria": ["Algérie"]}


@pytest.fixture
def terms_file(tmp_path, monkeypatch):
    path = tmp_path / "search_terms.json"
    loads = []

    def get_settings(force_reload=False):
        if force_reload:
            loads.append(1)
        return SimpleNamespace(search_terms=json.loads(path.read_text(encoding="utf-8")))

    path.write_text(json.dumps(START), encoding="utf-8")
    monkeypatch.setattr(core.paths, "search_terms_path", path)
    monkeypatch.setattr(slovak_terms, "get_settings", get_settings)
    monkeypatch.setattr(settings_pages, "get_settings", get_settings)
    for name in ("SLOVAK_TERMS", "TERM_RE", "_loaded_stamp"):
        monkeypatch.setattr(slovak_terms, name, getattr(slovak_terms, name))       # po teste vrátiť
    monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(auth.login_manager, "_user_callback", lambda uid: auth.User(1, "t", "admin"))
    return path, loads


def client():
    c = app_module.app.test_client()
    with c.session_transaction() as s:
        s["_user_id"], s["_fresh"] = "1", True
    return c


def write(path, terms):
    path.write_text(json.dumps({**START, "slovakia": terms}, ensure_ascii=False), encoding="utf-8")


def test_change_by_another_process_is_picked_up_once(terms_file):
    path, loads = terms_file
    c = client()
    c.get("/admin/search-terms")
    assert not slovak_terms.TERM_RE.search("Košice")
    write(path, ["Slovaquie", "Košice"])            # iný proces webu alebo ručná úprava na serveri
    c.get("/admin/search-terms")
    assert "Košice" in slovak_terms.SLOVAK_TERMS and "<" in slovak_terms.highlight_terms_html("Ambassade à Košice")
    n = len(loads)
    c.get("/admin/search-terms")
    assert len(loads) == n                          # bez zmeny sa súbor nečíta


def test_edit_in_administration(terms_file):
    c = client()

    def queries_page():
        c.get("/admin/search-terms")                # zobrazí hlášku, ktorá obsahuje aj výraz
        return c.get("/admin/queries").get_data(as_text=True)

    assert "Žilina" not in queries_page()
    c.post("/admin/search-terms/add", data={"group": "slovakia", "term": "Žilina"})
    assert "Žilina" in queries_page() and "Žilina" in slovak_terms.SLOVAK_TERMS      # aj náhľad predvolených dopytov
    c.post("/admin/search-terms/delete", data={"group": "slovakia", "term": "Žilina"})
    assert "Žilina" not in queries_page() and "Žilina" not in slovak_terms.SLOVAK_TERMS


def test_same_size_change(terms_file):
    path, _ = terms_file
    c = client()
    c.get("/admin/search-terms")
    write(path, ["Slovaquia"])
    os.utime(path, ns=(1, 1))
    c.get("/admin/search-terms")
    assert "Slovaquia" in slovak_terms.SLOVAK_TERMS


@pytest.mark.parametrize("broken", ['{"slovakia": ["Slov', ""])
def test_broken_or_missing_file_keeps_terms(terms_file, broken):
    path, _ = terms_file
    c = client()
    c.get("/admin/search-terms")
    path.write_text(broken, encoding="utf-8")
    assert c.get("/admin/search-terms").status_code == 200 and "Slovaquie" in slovak_terms.SLOVAK_TERMS
    path.unlink()
    assert c.get("/admin/search-terms").status_code == 200 and "Slovaquie" in slovak_terms.SLOVAK_TERMS
    write(path, ["Slovaquie", "Nitra"])
    c.get("/admin/search-terms")
    assert "Nitra" in slovak_terms.SLOVAK_TERMS
