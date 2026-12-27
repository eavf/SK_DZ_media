"""Žiadosti o účet (account_requests.py, /register, rozhodnutie admina na /users). DB v pamäti (SQLite)."""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import StaticPool
from werkzeug.security import generate_password_hash

import account_requests as ar
import app as app_module
from web import account, auth, core
import mailer

GOOD = {"full_name": "Ján Novák", "email": "jan@example.org", "organization": "Úrad", "reason": "Prehľad\r\nspráv",
        "username": "jan.novak", "password": "tajne-heslo", "confirm_password": "tajne-heslo"}


class Conn:
    """SQLite namiesto MariaDB: preloží len to, čo SQLite nepozná."""
    def __init__(self, conn):
        self._c = conn

    def execute(self, stmt, params=None):
        sql = str(stmt).replace(" FOR UPDATE", "").replace("NOW() - INTERVAL 1 HOUR", "datetime('now', '-1 hour')")
        return self._c.execute(text(sql.replace("NOW()", "datetime('now')")), params or {})


class Engine:
    def __init__(self, engine):
        self._e = engine

    def begin(self):
        engine = self._e

        class Ctx:
            def __enter__(self):
                self.ctx = engine.begin()
                return Conn(self.ctx.__enter__())

            def __exit__(self, *exc):
                return self.ctx.__exit__(*exc)
        return Ctx()

    connect = begin


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
    with engine.begin() as c:
        c.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, password_hash TEXT, role TEXT, "
                       "created_at TEXT DEFAULT CURRENT_TIMESTAMP, must_change_password INT DEFAULT 0, password_changed_at TEXT, email TEXT, daily_email INT DEFAULT 0)"))
        c.execute(text("CREATE TABLE account_requests (id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, password_hash TEXT, "
                       "full_name TEXT, email TEXT, organization TEXT, reason TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, "
                       "user_id INT REFERENCES users(id) ON DELETE CASCADE, decided_at TEXT, decided_by TEXT)"))
        c.execute(text("INSERT INTO users (username, password_hash, role) VALUES ('sef', :h, 'admin')"),
                  {"h": generate_password_hash("sef-heslo")})
    monkeypatch.setattr(core, "get_db_engine", lambda: Engine(engine))
    monkeypatch.setattr(auth, "_password_columns_ready", True)
    monkeypatch.setattr(ar, "_ready", True)
    monkeypatch.setattr(account.subscriptions, "_ready", True)
    monkeypatch.setitem(app_module.app.config, "SECRET_KEY", "test-secret")
    return lambda sql: [tuple(r) for r in engine.connect().execute(text(sql))]


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, body: sent.append((to, subject, body)) or True)
    monkeypatch.setattr(account.threading, "Thread",
                        lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    return sent


def _login(name, password):
    c = app_module.app.test_client()
    return c, c.post("/login", data={"username": name, "password": password}, follow_redirects=True).get_data(as_text=True)


def _send(**changes):
    return app_module.app.test_client().post("/register", data={**GOOD, **changes})


def test_request_approve_login(db, mails):
    anon = app_module.app.test_client()
    assert "/register" in anon.get("/login").get_data(as_text=True)
    assert anon.get("/register").status_code == 200
    assert _send().headers["Location"] == "/login"
    assert db("SELECT count(*) FROM users") == [(1,)]                    # bez schválenia účet nevznikne
    assert "jan@example.org" in mails[0][2] and "tajne-heslo" not in str(mails) and "http" not in mails[0][2]
    assert "čaká na schválenie" in _login("jan.novak", "tajne-heslo")[1]
    assert "Nesprávne meno alebo heslo" in _login("jan.novak", "ine-heslo")[1]

    admin, _ = _login("sef", "sef-heslo")
    page = admin.get("/users").get_data(as_text=True)
    assert "Ján Novák" in page and "žiadosti: 1" in page
    admin.post("/account-request/1/approve", data={"role": "power"})
    assert db("SELECT username, role, email FROM users WHERE id = 2") == [("jan.novak", "power", "jan@example.org")]
    assert db("SELECT user_id, password_hash, decided_by FROM account_requests") == [(2, None, "sef")]
    assert mails[1][0] == "jan@example.org" and "/login" in mails[1][2]
    user, _ = _login("jan.novak", "tajne-heslo")
    assert "jan.novak (power)" in user.get("/account/password").get_data(as_text=True)
    page = admin.get("/users").get_data(as_text=True)
    assert "schválil sef" in page and "žiadosti:" not in page

    admin.post("/account-request/1/approve", data={"role": "admin"})     # druhé rozhodnutie nič nezmení
    admin.post("/account-request/1/reject")
    assert db("SELECT role FROM users WHERE id = 2") == [("power",)] and len(mails) == 2
    admin.post("/user/2/delete")
    assert db("SELECT count(*) FROM account_requests") == [(0,)]         # so zmazaným účtom zmiznú aj údaje


@pytest.mark.parametrize("notify, count", [("", 1), ("1", 2)])
def test_reject_deletes_data(db, mails, notify, count):
    _send()
    _login("sef", "sef-heslo")[0].post("/account-request/1/reject", data={"notify": notify})
    assert db("SELECT count(*) FROM account_requests") == [(0,)] and db("SELECT count(*) FROM users") == [(1,)]
    assert len(mails) == count


@pytest.mark.parametrize("changes, code", [
    ({"username": "SEF"}, 409), ({"username": "x');alert(1)//"}, 400), ({"username": "ab"}, 400), ({"username": "ján"}, 400),
    ({"email": "bez-zavinaca"}, 400), ({"email": "a@b.sk, c@d.sk"}, 400), ({"full_name": " "}, 400), ({"reason": "x" * 501}, 400),
    ({"password": "kratke", "confirm_password": "kratke"}, 400), ({"confirm_password": "ine-heslo"}, 400),
])
def test_bad_input_is_not_saved(db, mails, changes, code):
    r = _send(**changes)
    assert r.status_code == code and "tajne-heslo" not in r.get_data(as_text=True)
    assert db("SELECT count(*) FROM account_requests") == [(0,)] and not mails


def test_role_cannot_be_requested_and_values_are_escaped(db, mails):
    _send(role="admin", full_name="<script>x</script>")
    admin, _ = _login("sef", "sef-heslo")
    assert "<script>x" not in admin.get("/users").get_data(as_text=True)
    admin.post("/account-request/1/approve", data={})
    assert db("SELECT role FROM users WHERE id = 2") == [("user",)]
    _send(username="druhy")
    admin.post("/account-request/2/approve", data={"role": "root"})
    assert db("SELECT count(*) FROM users") == [(2,)]


def test_name_taken_in_the_meantime(db, mails):
    _send()
    admin, _ = _login("sef", "sef-heslo")
    admin.post("/user/create", data={"username": "jan.novak", "password": "ine-heslo-1", "role": "user", "email": "iny@example.org"})
    assert "už existuje" in admin.post("/account-request/1/approve", data={"role": "admin"}, follow_redirects=True).get_data(as_text=True)
    assert db("SELECT role FROM users WHERE username = 'jan.novak'") == [("user",)]


def test_limits_and_honeypot(db, mails):
    assert _send(website="http://spam").headers["Location"] == "/login"
    assert db("SELECT count(*) FROM account_requests") == [(0,)] and not mails
    codes = [_send(username=f"meno{i}").status_code for i in range(ar.MAX_PER_HOUR + 1)]
    assert codes == [302] * ar.MAX_PER_HOUR + [429] and len(mails) == ar.MAX_PER_HOUR


def test_without_migration(db, monkeypatch):
    monkeypatch.setattr(ar, "_ready", False)
    monkeypatch.setattr(ar, "requests_ready", lambda conn: False)
    c = app_module.app.test_client()
    assert c.get("/register").status_code == 404 and "/register" not in c.get("/login").get_data(as_text=True)
    assert "Používatelia" in _login("sef", "sef-heslo")[0].get("/users").get_data(as_text=True)


def test_email_is_required_but_old_accounts_work_without_it(db):
    admin, _ = _login("sef", "sef-heslo")                                # účet spred migrácie, bez e-mailu
    assert "bez e-mailu: 1" in admin.get("/users").get_data(as_text=True)
    admin.post("/user/1/email", data={"email": " sef@example.org "})
    assert db("SELECT email FROM users") == [("sef@example.org",)] and "sef@example.org" in admin.get("/users").get_data(as_text=True)
    admin.post("/user/1/email", data={"email": "zle"})
    assert db("SELECT email FROM users") == [("sef@example.org",)]
    admin.post("/user/1/email", data={"email": ""})                      # povinný, nedá sa zmazať
    assert db("SELECT email FROM users") == [("sef@example.org",)]
    for name, email in (("prvy", "prvy@example.org"), ("druhy", ""), ("treti", "zle")):
        admin.post("/user/create", data={"username": name, "password": "nejake-heslo", "role": "user", "email": email, "force_change": "1"})
    assert db("SELECT username, email, must_change_password FROM users WHERE id > 1") == [("prvy", "prvy@example.org", 1)]


def test_create_admin_script_asks_for_email(db, monkeypatch, capsys):
    import create_admin
    monkeypatch.setattr(create_admin, "init_cli", lambda name: None)
    monkeypatch.setattr(create_admin, "get_db_engine", core.get_db_engine)
    monkeypatch.setattr(create_admin.getpass, "getpass", lambda prompt: "nejake-heslo")
    monkeypatch.setattr("sys.argv", ["create_admin.py"])

    def run(*answers):
        it = iter(answers)
        monkeypatch.setattr("builtins.input", lambda prompt: next(it))
        create_admin.main()
    run("novy", "novy@example.org")
    run("sef")                                                           # existujúci účet: len heslo, bez otázky
    with pytest.raises(SystemExit):
        run("dalsi", "")
    assert db("SELECT username, email FROM users") == [("sef", None), ("novy", "novy@example.org")]


def test_session_cookie_is_same_site(db):
    c = app_module.app.test_client()
    assert "SameSite=Lax" in c.post("/login", data={"username": "sef", "password": "sef-heslo"}).headers["Set-Cookie"]


def test_password_guessing_is_limited_for_pending_requests(db, mails):
    _send()
    for name in ("jan.novak", "JAN.NOVAK", "Jan.Novak", "jan.novak", "jan.novak"):
        assert "Nesprávne meno alebo heslo" in _login(name, "ine-heslo")[1]
    assert "Priveľa neúspešných pokusov" in _login("jan.novak", "tajne-heslo")[1]
