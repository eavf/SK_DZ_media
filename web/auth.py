"""Prihlásený používateľ, roly (user < power < admin), dekorátory prístupu a kontroly pred každou požiadavkou."""
from __future__ import annotations

import re
from functools import wraps

from flask import abort, flash, redirect, request, url_for
from flask_login import current_user, LoginManager, UserMixin
from sqlalchemy import text

import account_requests
import subscriptions
from web import core
from web.core import app, logger

_ROLE_RANK = {"user": 1, "power": 2, "admin": 3}


class User(UserMixin):
    def __init__(self, id: int, username: str, role: str, must_change_password: bool = False):
        self.id = id
        self.username = username
        self.role = role
        self.must_change_password = bool(must_change_password)

    def has_role(self, minimum: str) -> bool:
        return _ROLE_RANK.get(self.role, 0) >= _ROLE_RANK.get(minimum, 99)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_power(self) -> bool:
        return self.has_role("power")


login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Pre túto akciu sa musíš prihlásiť."
login_manager.login_message_category = "warn"


MIN_PASSWORD_LEN = 8
_password_columns_ready = False


def password_columns_ready(conn) -> bool:
    """Existuje stĺpec users.must_change_password (migrácia 005)? Pamätá si len kladný výsledok."""
    global _password_columns_ready
    if not _password_columns_ready:
        _password_columns_ready = bool(conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' AND COLUMN_NAME = 'must_change_password'
        """)).scalar())
    return _password_columns_ready


def _must_change_sql(conn) -> str:
    return "must_change_password" if password_columns_ready(conn) else "0"


@login_manager.user_loader
def load_user(user_id: str):
    engine = core.get_db_engine()
    with engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT id, username, role, {_must_change_sql(conn)} FROM users WHERE id = :id"),
            {"id": int(user_id)},
        ).fetchone()
    if row:
        return User(row[0], row[1], row[2], row[3])
    return None


# Bez prihlásenia je prístupné len toto; API má vlastné kľúče (api.py). Platí aj pre nové stránky bez dekorátora.
_PUBLIC_ENDPOINTS = {"login", "logout", "static", "register"}


@app.before_request
def require_login():
    if (request.endpoint in _PUBLIC_ENDPOINTS or request.path.startswith("/api/")
            or current_user.is_authenticated):
        return None
    if request.method in ("GET", "HEAD"):
        return login_manager.unauthorized()     # po prihlásení späť na žiadanú stránku
    flash(login_manager.login_message, login_manager.login_message_category)
    return redirect(url_for("login"))


def safe_next(target: str | None) -> str | None:
    """Cesta v tejto aplikácii, kam sa ide po prihlásení; adresa iného webu → None."""
    target = target or ""
    if not target.startswith("/") or target.startswith("//") or "\\" in target or re.search(r"[\x00-\x20]", target):
        return None
    return target


@app.context_processor
def inject_can():
    """can('power') v šablónach: má prihlásený používateľ aspoň túto rolu?"""
    return {"can": lambda role: current_user.is_authenticated and current_user.has_role(role)}


def _account_requests_ready() -> bool:
    """Dá sa žiadať o účet? Bez migrácie 007 alebo pri chybe DB nie; prihlásenie to nesmie zhodiť."""
    try:
        with core.get_db_engine().connect() as conn:
            return account_requests.requests_ready(conn)
    except Exception:
        logger.exception("Žiadosti o účet: stav tabuľky sa nepodarilo zistiť")
        return False


def _subscriptions_ready() -> bool:
    """Dá sa odoberať denný prehľad (migrácia 008)? Chyba DB nesmie zhodiť stránku účtu."""
    try:
        with core.get_db_engine().connect() as conn:
            return subscriptions.subscriptions_ready(conn)
    except Exception:
        logger.exception("Odber denného prehľadu: stav tabuľky sa nepodarilo zistiť")
        return False


@app.context_processor
def inject_account_requests():
    def pending_requests() -> int:
        """Počet čakajúcich žiadostí o účet pre horné menu admina."""
        if not (current_user.is_authenticated and current_user.is_admin) or not _account_requests_ready():
            return 0
        try:
            with core.get_db_engine().connect() as conn:
                return account_requests.count_pending(conn)
        except Exception:
            logger.exception("Počet žiadostí o účet sa nepodarilo načítať")
            return 0
    return {"pending_requests": pending_requests}


# po vynútení adminom smie používateľ len zmeniť heslo alebo sa odhlásiť
_PASSWORD_CHANGE_ALLOWED = {"account_password", "logout", "login", "static"}


@app.before_request
def enforce_password_change():
    if (request.endpoint not in _PASSWORD_CHANGE_ALLOWED and not request.path.startswith("/api/")
            and current_user.is_authenticated and current_user.must_change_password):
        flash("Administrátor požaduje zmenu hesla. Pred ďalšou prácou si nastav nové heslo.", "warn")
        return redirect(url_for("account_password"))


def validate_new_password(new: str, confirm: str, current: str | None = None) -> str | None:
    """Chybová hláška alebo None, ak je nové heslo v poriadku."""
    if len(new) < MIN_PASSWORD_LEN:
        return f"Nové heslo musí mať aspoň {MIN_PASSWORD_LEN} znakov."
    if new != confirm:
        return "Nové heslo a jeho potvrdenie sa nezhodujú."
    if current is not None and new == current:
        return "Nové heslo musí byť iné ako súčasné."
    return None


def _role_required(minimum_role: str):
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()
            if not current_user.has_role(minimum_role):
                abort(403)
            return f(*args, **kwargs)
        return decorated
    return decorator


def user_required(f):
    return _role_required("user")(f)


def power_required(f):
    return _role_required("power")(f)


def admin_required(f):
    return _role_required("admin")(f)
