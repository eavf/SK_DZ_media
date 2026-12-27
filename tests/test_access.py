"""Prístup podľa roly (web/auth.py): bez prihlásenia len prihlasovacia stránka, spracovanie od roly power."""
from unittest.mock import MagicMock

import pytest

import app as app_module
from web import auth, core

RANK = {"user": 1, "power": 2, "admin": 3}
POWER = {"search_page", "search_run", "search_mfa_run", "process_page", "process_ingest_latest", "process_extract_bulk",
         "job_status", "errors_page", "export_csv", "export_word", "label", "article_label", "delete", "undelete",
         "bulk_delete", "bulk_label", "bulk_restore", "bulk_exclude_domains", "article_set_content", "article_set_countries",
         "article_exclude_domain", "article_unexclude_domain", "tasks_status"}


def _client(monkeypatch, role=None):
    monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(core, "get_db_engine", lambda: MagicMock())
    monkeypatch.setattr(auth.login_manager, "_user_callback", lambda uid: auth.User(1, "t", role))
    client = app_module.app.test_client()
    if role:
        with client.session_transaction() as s:
            s["_user_id"], s["_fresh"] = "1", True
    return client


def _routes():
    for rule in app_module.app.url_map.iter_rules():
        path = rule.rule
        for arg in rule.arguments:
            path = path.replace(f"<int:{arg}>", "1").replace(f"<path:{arg}>", "x").replace(f"<{arg}>", "x")
        for method in rule.methods & {"GET", "POST"}:
            yield rule.endpoint, method, path


def test_nothing_but_login_and_register_is_public(monkeypatch):
    client = _client(monkeypatch)
    for endpoint, method, path in _routes():
        if endpoint in ("login", "logout", "static", "register") or path.startswith("/api/"):
            continue
        r = client.open(path, method=method)
        assert r.status_code == 302 and r.headers["Location"].startswith("/login"), (method, path)
    assert client.get("/login").status_code == 200
    assert client.get("/api/articles").status_code in (401, 503)      # vlastné kľúče, nie prihlásenie


def test_only_admin_decides_about_account_requests(monkeypatch):
    client = _client(monkeypatch, "power")
    for action in ("approve", "reject"):
        assert client.post(f"/account-request/1/{action}").status_code == 403
    assert client.post("/user/1/email", data={"email": "a@b.sk"}).status_code == 403


def test_return_to_page_after_login_but_not_to_post_action(monkeypatch):
    client = _client(monkeypatch)
    assert client.get("/article/5").headers["Location"] == "/login?next=%2Farticle%2F5"
    assert client.post("/label/5").headers["Location"] == "/login"


def test_user_cannot_run_pipeline_or_label(monkeypatch):
    client = _client(monkeypatch, "user")
    checked = set()
    for endpoint, method, path in _routes():
        if endpoint in POWER:
            assert client.open(path, method=method).status_code == 403, (method, path)
            checked.add(endpoint)
    assert checked == POWER


@pytest.mark.parametrize("target, ok", [
    ("/browse?c=dz&days=0", True), ("/", True), ("", False), (None, False), ("https://zly.example/", False),
    ("//zly.example/", False), ("/\\zly.example", False), ("/\t/zly.example", False), ("javascript:alert(1)", False),
])
def test_safe_next(target, ok):
    assert auth.safe_next(target) == (target if ok else None)


@pytest.mark.parametrize("role", ["user", "power", "admin"])
def test_menu_shows_only_what_role_can_use(monkeypatch, role):
    html = _client(monkeypatch, role).get("/account/password").get_data(as_text=True)
    for path, needed in (("/browse", "user"), ("/search", "power"), ("/process", "power"), ("/errors", "power"), ("/users", "admin")):
        assert (f'href="{path}"' in html) == (RANK[role] >= RANK[needed]), path


def test_login_page_has_no_menu(monkeypatch):
    html = _client(monkeypatch).get("/login").get_data(as_text=True)
    assert 'href="/browse"' not in html and 'href="/search"' not in html
