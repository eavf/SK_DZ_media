"""Prihlásenie, žiadosť o účet a vlastný účet používateľa."""
from __future__ import annotations

import threading

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_user, logout_user
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

import account_requests
import login_guard
import mailer
import subscriptions
from web import core
from web.auth import (
    _account_requests_ready, _must_change_sql, _subscriptions_ready, login_manager, MIN_PASSWORD_LEN,
    password_columns_ready, safe_next, User, user_required, validate_new_password,
)
from web.core import app, logger, settings


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        engine = core.get_db_engine()
        with engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT id, username, password_hash, role, {_must_change_sql(conn)} FROM users WHERE username = :u"),
                {"u": username},
            ).fetchone()
        can_register = _account_requests_ready()
        secret = app.config["SECRET_KEY"]
        name = row[1] if row else username      # meno z DB, nie napísané: „Admin“ a „admin“ majú spoločné pokusy
        known = login_guard.is_known_device(secret, request.cookies.get(login_guard.COOKIE), name)
        guard = login_guard.key(secret, name, known)
        wait = login_guard.attempt(guard)
        if wait:
            flash(login_guard.wait_text(wait), "error")
            return render_template("login.html", can_register=can_register), 429
        if row and check_password_hash(row[2], password):
            login_guard.reset(guard)
            user = User(row[0], row[1], row[3], row[4])
            login_user(user)
            resp = redirect(safe_next(request.args.get("next")) or url_for("dashboard"))
            resp.set_cookie(login_guard.COOKIE, login_guard.device_cookie(secret, name), max_age=login_guard.COOKIE_MAX_AGE,
                            secure=request.is_secure, httponly=True, samesite="Lax")
            return resp
        # len povolené znaky: databáza berie napr. „ß“ ako „s“ a obmenou mena by pribudli ďalšie pokusy
        if not row and can_register and account_requests.USERNAME_RE.fullmatch(username):
            with engine.connect() as conn:
                pending = account_requests.pending_hash(conn, username)
            if pending and check_password_hash(pending, password):
                login_guard.reset(guard)
                flash("Tvoja žiadosť o účet ešte čaká na schválenie.", "warn")
                return render_template("login.html", can_register=True)
        flash("Nesprávne meno alebo heslo.", "error")
        if login_guard.is_locked(guard):
            # neznáme meno sa do logu nepíše, môže to byť omylom napísané heslo
            logger.warning("Prihlásenie zablokované na %s min: %s%s", login_guard.LOCK_SECONDS // 60,
                           name if row else "neexistujúce meno", " (známe zariadenie)" if known else "")
            flash(login_guard.wait_text(login_guard.LOCK_SECONDS), "error")
    return render_template("login.html", can_register=_account_requests_ready())


@app.route("/register", methods=["GET", "POST"])
def register():
    """Žiadosť o účet (bez prihlásenia); účet vznikne až po schválení adminom."""
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if not _account_requests_ready():
        abort(404)
    data = account_requests.clean_form(request.form)

    def form(error: str | None = None, code: int = 200):
        if error:
            flash(error, "warn")
        return render_template("register.html", data=data, limits=account_requests.LIMITS, min_len=MIN_PASSWORD_LEN,
                               honeypot=account_requests.HONEYPOT), code

    if request.method == "GET":
        return form()
    done = "Žiadosť je odoslaná. Prihlásiť sa budeš môcť, keď ju administrátor schváli, príde ti e-mail."
    if request.form.get(account_requests.HONEYPOT):
        logger.info("Account request: vyplnené skryté pole, zahodené")
        flash(done, "ok")
        return redirect(url_for("login"))
    password = request.form.get("password", "")
    error = account_requests.validate(data) or validate_new_password(password, request.form.get("confirm_password", ""))
    if error:
        return form(error, 400)
    taken = "Toto prihlasovacie meno je už obsadené, zvoľ si iné."
    try:
        with core.get_db_engine().begin() as conn:
            if account_requests.is_full(conn):
                return form("Momentálne je priveľa žiadostí, skús to neskôr.", 429)
            if account_requests.username_taken(conn, data["username"]):
                return form(taken, 409)
            account_requests.save(conn, data, generate_password_hash(password))
    except IntegrityError:
        return form(taken, 409)
    logger.info("Account request: username=%s", data["username"])
    threading.Thread(target=mailer.send, args=(settings.notify_to, *account_requests.admin_mail(data)), daemon=True).start()
    flash(done, "ok")
    return redirect(url_for("login"))


@app.route("/account/password", methods=["GET", "POST"])
def account_password():
    if not current_user.is_authenticated:
        return login_manager.unauthorized()
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        engine = core.get_db_engine()
        with engine.begin() as conn:
            row = conn.execute(text("SELECT password_hash FROM users WHERE id = :id"),
                               {"id": current_user.id}).fetchone()
            if not row or not check_password_hash(row[0], current):
                flash("Súčasné heslo nie je správne.", "error")
                return redirect(url_for("account_password"))
            error = validate_new_password(new, confirm, current)
            if error:
                flash(error, "warn")
                return redirect(url_for("account_password"))
            extra = ", must_change_password = 0, password_changed_at = NOW()" if password_columns_ready(conn) else ""
            conn.execute(text(f"UPDATE users SET password_hash = :h{extra} WHERE id = :id"),
                         {"h": generate_password_hash(new), "id": current_user.id})
        logger.info("Password changed: username=%s", current_user.username)
        flash("Heslo bolo zmenené.", "ok")
        return redirect(url_for("dashboard"))
    subscription = None
    if _subscriptions_ready():
        with core.get_db_engine().connect() as conn:
            subscription = subscriptions.get(conn, current_user.id)
    return render_template("account_password.html", min_len=MIN_PASSWORD_LEN, subscription=subscription)


@app.post("/account/daily-email")
@user_required
def account_daily_email():
    """Používateľ si zapne alebo vypne denný prehľad článkov na e-mail svojho účtu."""
    on = request.form.get("on") == "1"
    if not _subscriptions_ready():
        flash("Odber zatiaľ nie je dostupný (migrácia 008_daily_email.sql).", "warn")
        return redirect(url_for("account_password"))
    with core.get_db_engine().begin() as conn:
        ok = subscriptions.set_daily(conn, current_user.id, on)
    if not ok:
        flash("Tvoj účet nemá e-mail. Popros administrátora, aby ho doplnil.", "warn")
    else:
        logger.info("Daily email %s: username=%s", "on" if on else "off", current_user.username)
        flash("Denný prehľad je zapnutý, príde po najbližšom dennom behu." if on else "Denný prehľad je vypnutý.", "ok")
    return redirect(url_for("account_password"))


@app.post("/logout")
def logout():
    logout_user()
    return redirect(url_for("dashboard"))
