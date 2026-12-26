"""Odber denného prehľadu článkov: používateľ si ho zapína sám v „Môj účet“, posiela ho scheduler.send_subscribers().

Potrebuje migráciu 008 (users.daily_email) a 007 (users.email).
"""
from __future__ import annotations

from email.utils import getaddresses

from sqlalchemy import text

_ready = False


def subscriptions_ready(conn) -> bool:
    """Existujú users.email aj users.daily_email? Pamätá si len kladný výsledok."""
    global _ready
    if not _ready:
        _ready = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' AND COLUMN_NAME IN ('email', 'daily_email')
        """)).scalar() == 2
    return _ready


def get(conn, user_id: int) -> dict | None:
    """{email, daily_email} používateľa."""
    row = conn.execute(text("SELECT email, daily_email FROM users WHERE id = :id"), {"id": user_id}).fetchone()
    return {"email": row[0], "daily_email": bool(row[1])} if row else None


def set_daily(conn, user_id: int, on: bool) -> bool:
    """False = odber sa nedá zapnúť, účet nemá e-mail."""
    if on and not (get(conn, user_id) or {}).get("email"):
        return False
    conn.execute(text("UPDATE users SET daily_email = :d WHERE id = :id"), {"d": int(on), "id": user_id})
    return True


def recipients(conn, notify_to: str | None) -> list[str]:
    """Adresy odberateľov, každá raz; bez adries z NOTIFY_TO, tie dostávajú úplný e-mail."""
    seen = {a.lower() for _, a in getaddresses([notify_to or ""])}
    out = []
    for (email,) in conn.execute(text("SELECT email FROM users WHERE daily_email = 1 AND email IS NOT NULL ORDER BY id")).fetchall():
        if email and email.lower() not in seen:
            seen.add(email.lower())
            out.append(email)
    return out
