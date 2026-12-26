"""Odber denného prehľadu článkov (subscriptions.py, Môj účet, scheduler.send_subscribers)."""
import pytest

import app as app_module
import mailer
import scheduler
import subscriptions
from test_account_requests import _login, db  # noqa: F401 — spoločná DB v pamäti

ART = {"title": "Titulok", "snippet": "Úryvok", "url": "https://x.dz/1", "lang": "fr", "ai": 1, "ai_reason": "návšteva ministra", "countries": ["Alžírsko"]}


@pytest.fixture
def sent(monkeypatch, db):  # noqa: F811
    out = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, html: out.append((to, subject, body, html)) or True)
    monkeypatch.setattr(scheduler, "get_db_engine", app_module.get_db_engine)
    monkeypatch.setattr(scheduler.s, "notify_to", "Sef <sef@example.org>", raising=False)
    return out


def _user(admin, name, email):
    admin.post("/user/create", data={"username": name, "password": "nejake-heslo", "role": "user", "email": email})
    return _login(name, "nejake-heslo")[0]


def test_user_subscribes_and_gets_own_mail(db, sent):  # noqa: F811
    admin, _ = _login("sef", "sef-heslo")
    first, second = _user(admin, "prvy", "prvy@example.org"), _user(admin, "druhy", "druhy@example.org")
    _user(admin, "treti", "treti@example.org")                           # neodoberá
    assert "Zapnúť odber" in first.get("/account/password").get_data(as_text=True)
    for c in (first, second):
        c.post("/account/daily-email", data={"on": "1"})
    assert "Zrušiť odber" in first.get("/account/password").get_data(as_text=True)
    assert admin.get("/users").get_data(as_text=True).count(">zapnutý</span>") == 2

    scheduler.send_subscribers([ART], [], [])
    assert [m[0] for m in sent] == ["prvy@example.org", "druhy@example.org"]
    assert "Titulok" in sent[0][2] and "https://x.dz/1" in sent[0][2] and "druhy@" not in sent[0][2] and "Môj účet" in sent[0][2]
    assert "Titulok</a>" in sent[0][3] and "Technický" not in sent[0][2] + sent[0][3]

    first.post("/account/daily-email", data={"on": "0"})
    sent.clear()
    scheduler.send_subscribers([], [ART], [])
    assert [m[0] for m in sent] == ["druhy@example.org"]


def test_admin_switches_it_for_user(db, sent):  # noqa: F811
    admin, _ = _login("sef", "sef-heslo")
    user = _user(admin, "prvy", "prvy@example.org")
    page = admin.post("/user/2/daily-email", data={"on": "1"}, follow_redirects=True).get_data(as_text=True)
    assert ">zapnutý</span>" in page and db("SELECT daily_email FROM users ORDER BY id") == [(0,), (1,)]
    assert "Zrušiť odber" in user.get("/account/password").get_data(as_text=True)
    user.post("/account/daily-email", data={"on": "0"})                  # používateľ má posledné slovo
    assert db("SELECT daily_email FROM users WHERE id = 2") == [(0,)]
    admin.post("/user/1/daily-email", data={"on": "1"})                  # účet bez e-mailu
    admin.post("/user/99/daily-email", data={"on": "1"})
    assert db("SELECT daily_email FROM users ORDER BY id") == [(0,), (0,)]
    assert user.post("/user/2/daily-email", data={"on": "1"}).status_code == 403


def test_account_without_email_cannot_subscribe(db, sent):  # noqa: F811
    c, _ = _login("sef", "sef-heslo")
    assert "Popros administrátora" in c.get("/account/password").get_data(as_text=True)
    c.post("/account/daily-email", data={"on": "1"})
    assert db("SELECT daily_email FROM users") == [(0,)]


def test_notify_to_does_not_get_it_twice(db, sent):  # noqa: F811
    c, _ = _login("sef", "sef-heslo")
    c.post("/user/1/email", data={"email": "SEF@example.org"})
    c.post("/account/daily-email", data={"on": "1"})
    assert db("SELECT daily_email FROM users") == [(1,)]
    scheduler.send_subscribers([ART], [], [])
    assert sent == []


def test_nothing_found_sends_nothing(db, sent):  # noqa: F811
    _user(_login("sef", "sef-heslo")[0], "prvy", "prvy@example.org").post("/account/daily-email", data={"on": "1"})
    scheduler.send_subscribers([], [], [])
    assert sent == []


def test_without_migration_or_with_db_error(db, sent, monkeypatch):  # noqa: F811
    monkeypatch.setattr(subscriptions, "subscriptions_ready", lambda conn: False)
    c, _ = _login("sef", "sef-heslo")
    page = c.get("/account/password").get_data(as_text=True)
    assert "Nové heslo" in page and "Denný prehľad" not in page
    assert c.get("/users").status_code == 200 and c.post("/account/daily-email", data={"on": "1"}).status_code == 302
    scheduler.send_subscribers([ART], [], [])
    monkeypatch.setattr(scheduler, "get_db_engine", lambda: 1 / 0)
    scheduler.send_subscribers([ART], [], [])                            # nezhodí pipeline
    assert sent == []
