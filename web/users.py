"""Správa používateľov a žiadostí o účet (admin)."""
from __future__ import annotations

from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

import account_requests
import login_guard
import mailer
import subscriptions
from web import core
from web.auth import (
    _account_requests_ready, _subscriptions_ready, admin_required, MIN_PASSWORD_LEN, password_columns_ready,
)
from web.core import app, logger

_VALID_ROLES = ("user", "power", "admin")


@app.get("/users")
@admin_required
def users_page():
    engine = core.get_db_engine()
    requests_ready, daily_ready = _account_requests_ready(), _subscriptions_ready()
    with engine.connect() as conn:
        ready = password_columns_ready(conn)
        cols = "must_change_password, password_changed_at" if ready else "0 AS must_change_password, NULL AS password_changed_at"
        rows = conn.execute(text(f"""
            SELECT id, username, role, created_at, {"email" if requests_ready else "NULL AS email"},
                   {"daily_email" if daily_ready else "0 AS daily_email"}, {cols}
            FROM users
            ORDER BY role DESC, username
        """)).mappings().fetchall()
    pending, contacts = [], {}
    if requests_ready:
        with engine.connect() as conn:
            pending, contacts = account_requests.list_pending(conn), account_requests.contacts(conn)
    return render_template("users.html", users=rows, password_ready=ready, min_len=MIN_PASSWORD_LEN,
                           pending=pending, contacts=contacts, email_ready=requests_ready, daily_ready=daily_ready)


@app.post("/user/<int:user_id>/daily-email")
@admin_required
def user_daily_email(user_id: int):
    """Admin zapne alebo vypne používateľovi denný prehľad; používateľ si to môže v „Môj účet“ zmeniť."""
    on = request.form.get("on") == "1"
    if not _subscriptions_ready():
        flash("Najprv spusti migráciu 008_daily_email.sql.", "warn")
        return redirect(url_for("users_page"))
    with core.get_db_engine().begin() as conn:
        row = conn.execute(text("SELECT username FROM users WHERE id = :id"), {"id": user_id}).fetchone()
        ok = bool(row) and subscriptions.set_daily(conn, user_id, on)
    if not row:
        flash("Používateľ neexistuje.", "warn")
    elif not ok:
        flash(f"Používateľ '{row[0]}' nemá e-mail, najprv ho doplň.", "warn")
    else:
        logger.info("Daily email %s: id=%s by=%s", "on" if on else "off", user_id, current_user.username)
        flash(f"Denný prehľad pre '{row[0]}' je {'zapnutý' if on else 'vypnutý'}.", "ok")
    return redirect(url_for("users_page"))


@app.post("/user/<int:user_id>/email")
@admin_required
def user_set_email(user_id: int):
    """E-mail účtu; je povinný, dá sa len zmeniť (účty spred migrácie 007 ho nemajú, kým ho admin nedoplní)."""
    email = (request.form.get("email") or "").strip()
    if not _account_requests_ready():
        flash("Najprv spusti migráciu 007_account_requests.sql.", "warn")
        return redirect(url_for("users_page"))
    if not account_requests.valid_email(email):
        flash("E-mail je povinný a musí byť platný.", "warn")
        return redirect(url_for("users_page"))
    with core.get_db_engine().begin() as conn:
        row = conn.execute(text("SELECT username FROM users WHERE id = :id"), {"id": user_id}).fetchone()
        if row:
            conn.execute(text("UPDATE users SET email = :e WHERE id = :id"), {"e": email, "id": user_id})
    if not row:
        flash("Používateľ neexistuje.", "warn")
    else:
        logger.info("User email changed: id=%s by=%s", user_id, current_user.username)
        flash(f"E-mail používateľa '{row[0]}' uložený.", "ok")
    return redirect(url_for("users_page"))


@app.post("/account-request/<int:request_id>/approve")
@admin_required
def account_request_approve(request_id: int):
    role = request.form.get("role", "user")
    if role not in _VALID_ROLES:
        flash("Neplatná rola.", "warn")
        return redirect(url_for("users_page"))
    try:
        with core.get_db_engine().begin() as conn:
            req = account_requests.approve(conn, request_id, role, current_user.username)
    except IntegrityError:
        flash("Účet s týmto menom už existuje, žiadosť sa nedá schváliť. Zamietni ju, žiadateľ si zvolí iné meno.", "warn")
        return redirect(url_for("users_page"))
    if not req:
        flash("Žiadosť už nečaká, medzitým o nej rozhodol niekto iný.", "warn")
        return redirect(url_for("users_page"))
    logger.info("Account request approved: username=%s role=%s by=%s", req["username"], role, current_user.username)
    sent = mailer.send(req["email"], *account_requests.approved_mail(req, url_for("login", _external=True)))
    flash(f"Účet '{req['username']}' ({role}) vytvorený. "
          + ("Žiadateľ dostal e-mail." if sent else "E-mail sa nepodarilo odoslať, daj žiadateľovi vedieť."), "ok" if sent else "warn")
    return redirect(url_for("users_page"))


@app.post("/account-request/<int:request_id>/reject")
@admin_required
def account_request_reject(request_id: int):
    with core.get_db_engine().begin() as conn:
        req = account_requests.reject(conn, request_id)
    if not req:
        flash("Žiadosť už nečaká, medzitým o nej rozhodol niekto iný.", "warn")
        return redirect(url_for("users_page"))
    logger.info("Account request rejected: username=%s by=%s", req["username"], current_user.username)
    note = ""
    if request.form.get("notify") == "1":
        sent = mailer.send(req["email"], *account_requests.rejected_mail(req))
        note = " Žiadateľ dostal e-mail." if sent else " E-mail sa nepodarilo odoslať."
    flash("Žiadosť zamietnutá, údaje zmazané." + note, "ok")
    return redirect(url_for("users_page"))


@app.post("/user/<int:user_id>/force-password")
@admin_required
def user_force_password(user_id: int):
    """Vynúti (alebo zruší) zmenu hesla pri ďalšej požiadavke používateľa."""
    if user_id == current_user.id:
        flash("Vlastné heslo si zmeň cez „Môj účet“ v hornom menu.", "warn")
        return redirect(url_for("users_page"))
    force = 1 if request.form.get("force", "1") == "1" else 0
    engine = core.get_db_engine()
    with engine.begin() as conn:
        if not password_columns_ready(conn):
            flash("Najprv spusti migráciu 005_user_password_change.sql.", "warn")
            return redirect(url_for("users_page"))
        n = conn.execute(text("UPDATE users SET must_change_password = :f WHERE id = :id"),
                         {"f": force, "id": user_id}).rowcount
    if not n:
        flash("Používateľ neexistuje.", "warn")
    else:
        logger.info("Force password change: id=%s force=%s by=%s", user_id, force, current_user.username)
        flash("Používateľ si pri ďalšej akcii musí zmeniť heslo." if force else "Vynútená zmena hesla zrušená.", "ok")
    return redirect(url_for("users_page"))


@app.post("/user/<int:user_id>/reset-password")
@admin_required
def user_reset_password(user_id: int):
    """Admin nastaví dočasné heslo; po migrácii 005 si ho používateľ musí pri prihlásení zmeniť."""
    if user_id == current_user.id:
        flash("Vlastné heslo si zmeň cez „Môj účet“ v hornom menu.", "warn")
        return redirect(url_for("users_page"))
    new = request.form.get("password", "")
    if len(new) < MIN_PASSWORD_LEN:
        flash(f"Heslo musí mať aspoň {MIN_PASSWORD_LEN} znakov.", "warn")
        return redirect(url_for("users_page"))
    engine = core.get_db_engine()
    with engine.begin() as conn:
        extra = ", must_change_password = 1" if password_columns_ready(conn) else ""
        row = conn.execute(text("SELECT username FROM users WHERE id = :id"), {"id": user_id}).fetchone()
        if row:
            conn.execute(text(f"UPDATE users SET password_hash = :h{extra} WHERE id = :id"),
                         {"h": generate_password_hash(new), "id": user_id})
    if not row:
        flash("Používateľ neexistuje.", "warn")
    else:
        # s novým heslom sa dá prihlásiť hneď, aj keď bol účet po zlých pokusoch zablokovaný
        login_guard.reset(*(login_guard.key(app.config["SECRET_KEY"], row[0], known) for known in (False, True)))
        logger.info("Password reset: id=%s by=%s", user_id, current_user.username)
        flash("Heslo nastavené." + (" Používateľ si ho pri prihlásení musí zmeniť." if extra else ""), "ok")
    return redirect(url_for("users_page"))


@app.post("/user/create")
@admin_required
def user_create():
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    role = request.form.get("role", "user")
    email_ready = _account_requests_ready()
    email = (request.form.get("email") or "").strip() if email_ready else ""

    if email_ready and not account_requests.valid_email(email):
        flash("E-mail je povinný a musí byť platný.", "warn")
        return redirect(url_for("users_page"))
    if not username or not password:
        flash("Username aj heslo sú povinné.", "warn")
        return redirect(url_for("users_page"))
    if role not in _VALID_ROLES:
        flash("Neplatná rola.", "warn")
        return redirect(url_for("users_page"))

    engine = core.get_db_engine()
    with engine.begin() as conn:
        existing = conn.execute(
            text("SELECT id FROM users WHERE username = :u"), {"u": username}
        ).fetchone()
        if existing:
            flash(f"Používateľ '{username}' už existuje.", "warn")
            return redirect(url_for("users_page"))
        force = request.form.get("force_change") == "1" and password_columns_ready(conn)
        conn.execute(
            text("INSERT INTO users (username, password_hash, role{c}) VALUES (:u, :h, :r{v})".format(
                c=(", must_change_password" if force else "") + (", email" if email else ""),
                v=(", 1" if force else "") + (", :e" if email else ""))),
            {"u": username, "h": generate_password_hash(password), "r": role, **({"e": email} if email else {})},
        )
    logger.info("User created: username=%s role=%s by=%s", username, role, current_user.username)
    flash(f"Používateľ '{username}' ({role}) vytvorený.", "ok")
    return redirect(url_for("users_page"))


@app.post("/user/<int:user_id>/role")
@admin_required
def user_set_role(user_id: int):
    role = request.form.get("role", "")
    if role not in _VALID_ROLES:
        flash("Neplatná rola.", "warn")
        return redirect(url_for("users_page"))
    if user_id == current_user.id:
        flash("Nemôžeš zmeniť vlastnú rolu.", "warn")
        return redirect(url_for("users_page"))
    engine = core.get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET role = :r WHERE id = :id"),
            {"r": role, "id": user_id},
        )
    logger.info("User role changed: id=%s role=%s by=%s", user_id, role, current_user.username)
    flash("Rola zmenená.", "ok")
    return redirect(url_for("users_page"))


@app.post("/user/<int:user_id>/delete")
@admin_required
def user_delete(user_id: int):
    if user_id == current_user.id:
        flash("Nemôžeš zmazať vlastný účet.", "warn")
        return redirect(url_for("users_page"))
    engine = core.get_db_engine()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT username FROM users WHERE id = :id"), {"id": user_id}
        ).fetchone()
        if not row:
            flash("Používateľ neexistuje.", "warn")
            return redirect(url_for("users_page"))
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    logger.info("User deleted: id=%s username=%s by=%s", user_id, row[0], current_user.username)
    flash(f"Používateľ '{row[0]}' zmazaný.", "ok")
    return redirect(url_for("users_page"))
