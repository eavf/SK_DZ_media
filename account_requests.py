"""Žiadosti o účet: verejný formulár /register, rozhoduje ktorýkoľvek admin v Používateľoch (migrácia 007).

Žiadateľ si meno a heslo zvolí sám, uloží sa len odtlačok hesla. Schválením z neho vznikne účet, heslo sa teda nikomu
neposiela. Zamietnutá žiadosť sa zmaže aj s údajmi žiadateľa.

Formulár je jediné miesto, kde do databázy zapisuje neprihlásený človek, preto:
- počet je obmedzený spoločne pre všetkých (MAX_PENDING, MAX_PER_HOUR); IP adresu za reverzným proxy aplikácia nepozná,
- skryté pole HONEYPOT vyplnia len roboty,
- meno smie mať len bezpečné znaky (USERNAME_RE) — vypisuje sa aj v potvrdzovacích oknách.
"""
from __future__ import annotations

import logging
import re

from sqlalchemy import text

logger = logging.getLogger("account_requests")

MAX_PENDING = 20
MAX_PER_HOUR = 5
HONEYPOT = "website"
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,31}")
EMAIL_RE = re.compile(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\".]{2,}")
LIMITS = {"full_name": 100, "email": 190, "organization": 150, "reason": 500}

_ready = False


def requests_ready(conn) -> bool:
    """Prebehla migrácia 007 (users.email a tabuľka account_requests)? Pamätá si len kladný výsledok."""
    global _ready
    if not _ready:
        _ready = bool(conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'account_requests'
        """)).scalar())
    return _ready


def clean_form(form) -> dict[str, str]:
    """Vyplnené údaje bez hesla; riadiace znaky (okrem nového riadka v dôvode) sa nahradia medzerou."""
    data = {k: re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", (form.get(k) or "").replace("\r\n", "\n")).strip()
            for k in ("username", *LIMITS)}
    return {k: v if k == "reason" else " ".join(v.split()) for k, v in data.items()}


def valid_email(email: str) -> bool:
    return len(email) <= LIMITS["email"] and bool(EMAIL_RE.fullmatch(email))


def validate(data: dict[str, str]) -> str | None:
    """Chybová hláška alebo None."""
    if not data["full_name"] or not data["reason"]:
        return "Vyplň meno a priezvisko aj dôvod žiadosti."
    if not valid_email(data["email"]):
        return "E-mailová adresa nie je platná."
    if any(len(data[k]) > n for k, n in LIMITS.items()):
        return "Niektorý údaj je príliš dlhý."
    if not USERNAME_RE.fullmatch(data["username"]):
        return "Prihlasovacie meno musí mať 3 až 32 znakov: písmená bez diakritiky, číslice, bodka, pomlčka, podčiarkovník."
    return None


def is_full(conn) -> bool:
    pending, recent = conn.execute(text("""
        SELECT COALESCE(SUM(user_id IS NULL), 0), COALESCE(SUM(created_at > NOW() - INTERVAL 1 HOUR), 0)
        FROM account_requests
    """)).fetchone()
    return pending >= MAX_PENDING or recent >= MAX_PER_HOUR


def username_taken(conn, username: str) -> bool:
    return bool(conn.execute(text("""
        SELECT (SELECT COUNT(*) FROM users WHERE username = :u) + (SELECT COUNT(*) FROM account_requests WHERE username = :u)
    """), {"u": username}).scalar())


def save(conn, data: dict[str, str], password_hash: str) -> None:
    conn.execute(text("""
        INSERT INTO account_requests (username, password_hash, full_name, email, organization, reason)
        VALUES (:username, :h, :full_name, :email, :organization, :reason)
    """), {**data, "organization": data["organization"] or None, "h": password_hash})


def pending_hash(conn, username: str) -> str | None:
    """Odtlačok hesla čakajúcej žiadosti — prihlásenie podľa neho povie, že účet ešte nie je schválený."""
    return conn.execute(text("SELECT password_hash FROM account_requests WHERE username = :u AND user_id IS NULL"),
                        {"u": username}).scalar()


def list_pending(conn) -> list:
    return conn.execute(text("""
        SELECT id, username, full_name, email, organization, reason, created_at
        FROM account_requests WHERE user_id IS NULL ORDER BY created_at, id
    """)).mappings().fetchall()


def count_pending(conn) -> int:
    return int(conn.execute(text("SELECT COUNT(*) FROM account_requests WHERE user_id IS NULL")).scalar() or 0)


def contacts(conn) -> dict[int, dict]:
    """{id účtu: údaje zo schválenej žiadosti}"""
    return {r["user_id"]: dict(r) for r in conn.execute(text("""
        SELECT user_id, full_name, organization, decided_by
        FROM account_requests WHERE user_id IS NOT NULL
    """)).mappings().fetchall()}


def _lock_pending(conn, request_id: int):
    """Čakajúca žiadosť; zámok, aby dvaja admini naraz nerozhodli dvakrát."""
    return conn.execute(text("""
        SELECT id, username, password_hash, full_name, email FROM account_requests
        WHERE id = :id AND user_id IS NULL FOR UPDATE
    """), {"id": request_id}).mappings().fetchone()


def approve(conn, request_id: int, role: str, admin: str) -> dict | None:
    """Vytvorí účet. None = žiadosť už nečaká. IntegrityError = meno medzitým dostal iný účet."""
    req = _lock_pending(conn, request_id)
    if not req:
        return None
    user_id = conn.execute(text("INSERT INTO users (username, password_hash, role, email) VALUES (:u, :h, :r, :e)"),
                           {"u": req["username"], "h": req["password_hash"], "r": role, "e": req["email"]}).lastrowid
    conn.execute(text("""
        UPDATE account_requests SET user_id = :uid, password_hash = NULL, decided_at = NOW(), decided_by = :a WHERE id = :id
    """), {"uid": user_id, "a": admin, "id": request_id})
    return dict(req)


def reject(conn, request_id: int) -> dict | None:
    """Zmaže žiadosť aj s údajmi. None = žiadosť už nečaká."""
    req = _lock_pending(conn, request_id)
    if not req:
        return None
    conn.execute(text("DELETE FROM account_requests WHERE id = :id"), {"id": request_id})
    return dict(req)


# ── texty e-mailov ────────────────────────────────────────────────────────────

def admin_mail(data: dict[str, str]) -> tuple[str, str]:
    """Bez odkazu na web: adresa by pochádzala z požiadavky neprihláseného človeka a dala by sa podvrhnúť."""
    return (f"DZ News – žiadosť o účet ({data['username']})",
            f"Nová žiadosť o účet v DZ News.\n\n"
            f"Meno: {data['full_name']}\nE-mail: {data['email']}\nOrganizácia: {data['organization'] or '-'}\n"
            f"Prihlasovacie meno: {data['username']}\n\nDôvod:\n{data['reason']}\n\n"
            f"Údaje nie sú overené. Rozhodni v aplikácii: horné menu → Používatelia.")


def approved_mail(req: dict, login_url: str) -> tuple[str, str]:
    return ("DZ News – účet bol schválený",
            f"Dobrý deň,\n\nvaša žiadosť o účet v DZ News bola schválená.\n\n"
            f"Prihlásenie: {login_url}\nPrihlasovacie meno: {req['username']}\nHeslo: to, ktoré ste zadali v žiadosti.\n")


def rejected_mail(req: dict) -> tuple[str, str]:
    return ("DZ News – žiadosť o účet",
            "Dobrý deň,\n\nvašej žiadosti o účet v DZ News nebolo vyhovené. Údaje zo žiadosti boli zmazané.\n")
