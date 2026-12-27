"""Obmedzenie pokusov o prihlásenie (login_guard.py a /login vo web/account.py)."""
from __future__ import annotations

import json
import multiprocessing

import pytest

import app as app_module
from web import core
import login_guard
from test_auth import FakeDB, db, login  # noqa: F401

LOCKED = "Priveľa neúspešných pokusov"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1_000_000.0
    monkeypatch.setattr(login_guard.time, "time", lambda: Clock.now)
    return Clock


def client():
    return app_module.app.test_client()


def fail(name="user", times=login_guard.MAX_FAILURES, c=None):
    c = c or client()
    return [login(c, name, f"zle-{i}") for i in range(times)][-1]


def logged_in(c):
    return c.get("/account/password").status_code == 200


def test_locked_after_failures_even_with_correct_password(db, clock):
    r = fail(times=login_guard.MAX_FAILURES - 1)
    assert r.status_code == 200 and LOCKED not in r.get_data(as_text=True)
    assert "o 15 min" in fail(times=1).get_data(as_text=True)       # posledný pokus už povie, že je blokované
    c = client()
    r = login(c, "user", "user-heslo")
    assert r.status_code == 429 and LOCKED in r.get_data(as_text=True) and not logged_in(c)
    a = client()
    login(a, "admin", "admin-heslo")                                 # iný účet nie je dotknutý
    assert logged_in(a)


def test_lock_ends_and_is_not_extended_by_further_attempts(db, clock):
    fail()
    clock.now += login_guard.LOCK_SECONDS - 60
    assert "o 1 min" in fail(times=3).get_data(as_text=True)
    clock.now += 61
    c = client()
    login(c, "user", "user-heslo")
    assert logged_in(c)


def test_success_clears_the_count(db, clock):
    for _ in range(3):
        fail(times=login_guard.MAX_FAILURES - 1)
        c = client()
        login(c, "user", "user-heslo")
        assert logged_in(c)


def test_unknown_name_looks_the_same(db, clock):
    def text(r):
        return r.status_code, r.get_data(as_text=True)
    assert [text(fail("nikto", 1)) for _ in range(7)] == [text(fail("user", 1)) for _ in range(7)]


def test_name_variants_share_the_count(db, clock, monkeypatch):
    # MariaDB (utf8mb4_general_ci) nájde účet „user“ aj pod týmito menami
    real = FakeDB.execute

    def execute(self, stmt, params=None):
        if params and params.get("u") in ("USER", "Usér", "uſer"):
            params = {**params, "u": "user"}
        return real(self, stmt, params)
    monkeypatch.setattr(FakeDB, "execute", execute)
    conn = core.get_db_engine().connect().__enter__()
    conn.execute.side_effect = lambda stmt, params=None: execute(db, stmt, params)
    for name in ("USER", "Usér", "uſer", "user", " user "):
        fail(name, 1)
    assert login(client(), "user", "user-heslo").status_code == 429


def test_known_device_is_not_locked_out_by_others(db, clock):
    c = client()
    login(c, "user", "user-heslo")
    c.get("/logout")
    c.post("/logout")
    assert not logged_in(c)
    fail()                                                            # cudzí prehliadač
    assert login(client(), "user", "user-heslo").status_code == 429
    login(c, "user", "user-heslo")
    assert logged_in(c)
    assert login(client(), "user", "user-heslo").status_code == 429   # cudzím sa tým počítadlo nevynuluje


def test_known_device_has_its_own_limit_and_only_for_its_account(db, clock):
    c = client()
    login(c, "user", "user-heslo")
    c.get("/logout")
    c.post("/logout")
    fail("admin", c=c)
    assert login(client(), "admin", "admin-heslo").status_code == 429  # cookie používateľa neplatí pre admina
    fail(c=c)
    assert login(c, "user", "user-heslo").status_code == 429


@pytest.mark.parametrize("cookie", ["", "nezmysel", login_guard.device_cookie("iny-kluc", "user")])
def test_forged_device_cookie(cookie):
    assert not login_guard.is_known_device("test-secret", cookie, "user")
    assert login_guard.is_known_device("test-secret", login_guard.device_cookie("test-secret", "user"), "user")


def test_device_cookie_attributes(db):
    r = client().post("/login", data={"username": "user", "password": "user-heslo"}, base_url="https://localhost")
    cookie = next(h for h in r.headers.getlist("Set-Cookie") if h.startswith(login_guard.COOKIE))
    assert all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=Lax", "Max-Age=31536000"))
    assert login_guard.COOKIE not in str(fail(times=1).headers)


def test_new_password_from_admin_unlocks(db, clock):
    a = client()
    login(a, "admin", "admin-heslo")
    fail()
    a.post("/user/2/reset-password", data={"password": "docasne-123"})
    assert login(client(), "user", "docasne-123").status_code == 302


def test_names_are_not_stored_or_logged(db, clock, caplog):
    fail("Moje-Tajne-Heslo")
    fail("user")
    stored = login_guard._path().read_text()
    assert "tajne" not in stored.lower() and "user" not in stored
    assert "Tajne" not in caplog.text and "neexistujúce meno" in caplog.text and "15 min: user" in caplog.text


def test_unwritable_or_broken_counter_does_not_block_login(db, clock, monkeypatch, tmp_path):
    login_guard._path().write_text('{"a": 1, zle')
    assert login_guard.attempt("x") == 0 and list(json.loads(login_guard._path().read_text())) == ["x"]
    monkeypatch.setattr(login_guard, "_path", lambda: tmp_path / "chyba" / "x.json")
    fail(times=8)
    c = client()
    login(c, "user", "user-heslo")
    assert logged_in(c)


def test_flood_of_random_names_keeps_the_real_count(clock, monkeypatch):
    monkeypatch.setattr(login_guard, "MAX_ENTRIES", 20)
    for _ in range(login_guard.MAX_FAILURES):
        login_guard.attempt("ucet")
    for i in range(100):
        clock.now += 1
        login_guard.attempt(f"n{i}")
    assert login_guard.attempt("ucet") > 0
    assert len(json.loads(login_guard._path().read_text())) == 20


def _attempts(n, q):
    q.put(sum(login_guard.attempt("spolu") == 0 for _ in range(n)))


def test_limit_is_shared_between_processes():
    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()
    procs = [ctx.Process(target=_attempts, args=(20, q)) for _ in range(6)]
    for p in procs:
        p.start()
    allowed = sum(q.get(timeout=20) for _ in procs)
    for p in procs:
        p.join()
    assert allowed == login_guard.MAX_FAILURES
