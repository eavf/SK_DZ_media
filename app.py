import json
import os
import re
import sys
import io
import csv
import threading
import uuid
from datetime import date, datetime, timedelta
import subprocess
from pathlib import Path
from urllib.parse import urlencode, urlparse
import logging
from logging.handlers import RotatingFileHandler

from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, send_file, abort, flash, session, g
from flask_login import LoginManager, UserMixin, login_user, logout_user, current_user
from dotenv import load_dotenv
from sqlalchemy import text, bindparam
from sqlalchemy.exc import IntegrityError
from docx import Document
from werkzeug.security import check_password_hash, generate_password_hash

from config.config import get_db_engine, require, init_context, get_settings
import config.config as _config_mod
import account_requests
import countries
import login_guard
import mailer
import subscriptions
import task_status
from text_filters import (
    FILTER_LANGUAGES, RARE_LANGUAGES, TAMAZIGHT, language_name, needs_translation, slovak_context_terms,
)
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

settings, paths = init_context()
logger = logging.getLogger("app")

def configure_logging(app, settings):
    log_path = settings.paths.log_dir / settings.log_file

    handler = RotatingFileHandler(
        log_path,
        maxBytes=settings.log_max_bytes,
        backupCount=settings.log_backup_count,
        encoding="utf-8",
    )

    level = getattr(logging, settings.log_level.upper(), logging.ERROR)
    handler.setLevel(level)

    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s in %(pathname)s:%(lineno)d"
    ))

    # vyhneš sa duplikáciám handlerov (hlavne pri reloaderi)
    app.logger.handlers.clear()

    app.logger.setLevel(level)
    app.logger.addHandler(handler)

    # (voliteľné) zachytí aj root logy z knižníc
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(handler)


app = Flask(__name__)
app.config["SECRET_KEY"] = require(settings.flask_secret_key, "FLASK_SECRET_KEY")
# cudzí web nesmie v mene prihláseného admina odoslať formulár (schválenie žiadosti, vytvorenie účtu…)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# za reverse proxy (Synology) – aby Flask vedel o pôvodnom HTTPS/hoste
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
configure_logging(app, settings)

# read-only JSON API pre AI agentov (autentifikácia API kľúčom z API_KEYS) — viď api.py
from api import api as api_blueprint  # noqa: E402
app.register_blueprint(api_blueprint)


@app.context_processor
def inject_app_version():
    from version import get_version, version_string
    return {"app_version": get_version(), "app_version_str": version_string()}


@app.template_filter("ts_human")
def ts_human(ts):
    """Unix timestamp → 'YYYY-MM-DD HH:MM'."""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts) if ts else "-"

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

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
    engine = get_db_engine()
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
        with get_db_engine().connect() as conn:
            return account_requests.requests_ready(conn)
    except Exception:
        logger.exception("Žiadosti o účet: stav tabuľky sa nepodarilo zistiť")
        return False


def _subscriptions_ready() -> bool:
    """Dá sa odoberať denný prehľad (migrácia 008)? Chyba DB nesmie zhodiť stránku účtu."""
    try:
        with get_db_engine().connect() as conn:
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
            with get_db_engine().connect() as conn:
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


# ---------------------------------------------------------------------------

SLOVAK_TERMS = slovak_context_terms(settings.search_terms.get("slovakia"))
TERM_RE = re.compile(r"(" + "|".join(re.escape(t) for t in SLOVAK_TERMS) + r")", re.IGNORECASE)


# ── krajiny (countries.py, migrácia 006) ─────────────────────────────────────
# Zvolená krajina sa pamätá v session; parameter `c` ju prepne (prepínač pod horným menu, base.html).
# Hodnoty: kód krajiny | 'all' všetky | 'none' nezaradené.

COUNTRY_PAGES = {"/", "/browse", "/stats"}     # stránky, na ktorých prepínač filtruje


def selected_country() -> str:
    valid = {*countries.codes(), "all", "none"}
    c = request.values.get("c")
    if c in valid:
        if request.path in COUNTRY_PAGES:      # export celej DB (c=all) prepínač nemení
            session["country"] = c
        return c
    c = session.get("country")
    return c if c in valid else countries.default_country()


def country_filter(conn, alias: str = "a") -> tuple[str, dict]:
    """(' AND …', parametre) pre zvolenú krajinu; prázdne bez migrácie alebo pri 'all'."""
    if not countries.countries_ready(conn):
        return "", {}
    cond, params = countries.country_sql(selected_country(), alias)
    return (f" AND {cond}" if cond else ""), params


@app.context_processor
def inject_country_tabs():
    def country_tabs() -> list[dict]:
        if request.path not in COUNTRY_PAGES:
            return []
        try:
            with get_db_engine().begin() as conn:
                if not countries.countries_ready(conn):
                    return []
                unassigned = conn.execute(text(f"""
                    SELECT COUNT(*) FROM articles a JOIN sources s ON s.id = a.source_id
                    WHERE a.deleted_at IS NULL AND s.is_avoided = 0 AND {countries.country_sql("none")[0]}
                """)).scalar()
        except Exception:
            logger.exception("Prepínač krajín sa nepodarilo načítať")
            return []
        active = g.get("country_active") or selected_country()
        tabs = [(c, n) for c, n in countries.names().items()] + [("all", "Všetky")]
        if unassigned or active == "none":
            tabs.append(("none", f"Nezaradené ({unassigned})"))
        # run/rstate: zoznam z runu je naprieč krajinami, prepnutie krajiny ho opúšťa
        keep = [(k, v) for k, v in request.args.items() if k not in ("c", "run", "rstate")]
        return [{"code": c, "name": n, "active": c == active,
                 "url": f"{request.path}?{urlencode([*keep, ('c', c)])}"} for c, n in tabs]
    return {"country_tabs": country_tabs}


BUNDLE_GLOB = "news_bundle*.json"   # news_bundle.json (v run podadresároch)
PYTHON_BIN = sys.executable


def latest_bundle_path() -> str | None:
    p = max(paths.bundle_dir.rglob(BUNDLE_GLOB), default=None, key=lambda x: x.stat().st_mtime)
    return str(p) if p else None


def run_script(args: list[str], env: dict | None = None) -> tuple[int, str]:
    """
    Spustí skript a vráti (returncode, combined_output).
    """
    cp = subprocess.run(
        args,
        capture_output=True,
        text=True,
        env=env,
    )
    out = (cp.stdout or "") + ("\n" + cp.stderr if cp.stderr else "")
    return cp.returncode, out


def _job_path(job_id: str) -> Path:
    return paths.bundle_dir / "jobs" / f"{job_id}.json"


def _run_bg(job_id: str, args: list[str]) -> None:
    rc, out = run_script(args)
    result = {"status": "done" if rc == 0 else "error", "rc": rc, "out": out}
    p = _job_path(job_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(result), encoding="utf-8")


def _job_status(job_id: str) -> dict:
    p = _job_path(job_id)
    if not p.exists():
        return {"status": "running", "rc": None, "out": ""}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "error", "rc": -1, "out": "Chyba čítania job súboru."}


def _parse_ingest_summary(out: str) -> dict | None:
    m = re.search(r'candidates=(\d+), deduped=(\d+), inserted=(\d+), updated=(\d+)', out)
    if m:
        return {"candidates": int(m.group(1)), "deduped": int(m.group(2)),
                "inserted": int(m.group(3)), "updated": int(m.group(4))}
    m = re.search(r'candidates=(\d+), deduped=(\d+)', out)
    if m:
        return {"candidates": int(m.group(1)), "deduped": int(m.group(2))}
    return None


_EXTRACT_SUMMARY_KEYS = ("ok", "soft_deleted", "commercial", "failed", "duplicate", "ai_sport", "pdf_unreadable", "bad_url",
                         "ai_relevant", "ai_irrelevant")


def _parse_extract_summary(out: str) -> dict | None:
    """Čísla z riadku 'Hotovo: ok=…, soft_deleted=…, …' z extract_bulk.py (poradie ani nové kľúče nevadia)."""
    m = re.search(r"Hotovo: (.*)", out or "")
    if not m:
        return None
    found = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", m.group(1))}
    if "ok" not in found:
        return None
    return {k: found.get(k, 0) for k in _EXTRACT_SUMMARY_KEYS}


def split_sentences(text_: str):
    # Simple splitter good enough for FR/EN/AR news text
    return re.split(r'(?<=[.!?؟])\s+', text_)


def extract_context_sentences(text_: str, max_sentences: int = 3):
    if not text_:
        return []
    t = text_.replace("\n", " ")
    sentences = [s.strip() for s in split_sentences(t) if s.strip()]
    hits = []
    for s in sentences:
        if TERM_RE.search(s):
            hits.append(s)
        if len(hits) >= max_sentences:
            break
    return hits


def highlight_terms_html(s: str) -> str:
    # Very simple highlighting (safe enough if we escape later in template)
    return TERM_RE.sub(r"<mark>\1</mark>", s)


def parse_del_mode(value: str) -> tuple[bool, bool]:
    """Parameter `del`: '0' bez zmazaných | '1' aj zmazané | 'ai' len vyradené AI (šport).
    Vracia (include_deleted, only_ai_sport)."""
    return value in ("1", "ai"), value == "ai"


# Filter podľa runu (preklik zo stránky Process): run = priečinok runu, rstate = stĺpec štatistiky
RUN_NAME_RE = re.compile(r"^[\w.-]+$")
RUN_STATES = {
    # rovnaké definície ako _run_db_stats()
    "new": """a.id IN (SELECT ra2.article_id FROM run_articles ra2 JOIN runs r2 ON r2.id = ra2.run_id
                       WHERE r2.bundle_filename = :run_bf
                         AND ra2.run_id = (SELECT MIN(x.run_id) FROM run_articles x WHERE x.article_id = ra2.article_id))""",
    "extracted": "a.deleted_at IS NULL AND a.content_text IS NOT NULL",
    "errors": "a.deleted_at IS NULL AND a.content_text IS NULL AND a.fetch_error IS NOT NULL",
    "pending": "a.deleted_at IS NULL AND a.content_text IS NULL AND a.fetch_error IS NULL",
    "removed": "a.deleted_at IS NOT NULL",
}
RUN_STATE_LABELS = {"new": "nové", "extracted": "extrahované", "errors": "chyby", "pending": "čaká", "removed": "vyradené"}

# Stav extrakcie v celej DB (preklik z úvodnej stránky) — rovnaké pravidlá ako extract_bulk.fetch_pending
EXTRACT_STATE_LABELS = {"pending": "čaká na extrakciu", "failed": "neúspešná extrakcia"}

# AI návrh relevancie (ai_relevance.py, migrácia 004) — kým stĺpce chýbajú, zobrazí sa NULL a filter sa ignoruje
AI_RELEVANCE_COLS = "a.ai_relevance, a.ai_relevance_conf, a.ai_relevance_reason, a.ai_relevance_at"
AI_RELEVANCE_NULL_COLS = ("NULL AS ai_relevance, NULL AS ai_relevance_conf, NULL AS ai_relevance_reason, "
                          "NULL AS ai_relevance_at")
AI_RELEVANCE_FILTERS = {"1": "a.ai_relevance = 1", "0": "a.ai_relevance = 0",
                        "none": "a.ai_relevance_at IS NULL"}


def ai_relevance_ready(conn) -> bool:
    from ai_relevance import columns_ready
    return columns_ready(conn)


def selected_ai_filter(ai_ready: bool) -> str | None:
    """Filter „AI návrh“ z parametra `ai`; None = bez filtra (aj neznáma hodnota alebo chýbajúca migrácia)."""
    value = request.args.get("ai")
    return value if ai_ready and value in AI_RELEVANCE_FILTERS else None


def selected_extract_state() -> str | None:
    value = request.args.get("state")
    return value if value in EXTRACT_STATE_LABELS else None


def _extract_state_sql(state: str) -> str:
    from extract_bulk import TRANSIENT_ERROR_SQL
    if state == "pending":
        return f"a.content_text IS NULL AND (a.fetched_at IS NULL OR {TRANSIENT_ERROR_SQL})"
    # failed: bez irelevantných (relevance=0 — komerčné, nežiaduca URL, ručne označené), tie netreba riešiť
    return (f"a.content_text IS NULL AND a.fetched_at IS NOT NULL AND NOT {TRANSIENT_ERROR_SQL}"
            " AND (a.relevance IS NULL OR a.relevance <> 0)")


def parse_run_filter(run: str | None, rstate: str | None) -> tuple[str | None, str | None]:
    """Validuje parametre run/rstate z requestu; neplatné hodnoty ignoruje."""
    run = (run or "").strip()
    run = run if run and RUN_NAME_RE.match(run) else None
    rstate = rstate if run and rstate in RUN_STATES else None
    return run, rstate


# Deň publikácie: published_at_real, inak ISO text z vyhľadávania (graf na /stats aj filter v /browse)
PUB_DATE_SQL = "COALESCE(DATE(a.published_at_real), DATE(STR_TO_DATE(a.published_at_text, '%Y-%m-%d')))"


# Jazyk článku: zo stiahnutého textu, inak odhad z titulku pri vyhľadávaní
LANG_SQL = "COALESCE(NULLIF(a.lang_detected, ''), NULLIF(a.language, ''))"


def selected_lang() -> str | None:
    """Filter jazyka z parametra lang: kód jazyka | 'other' = iné ako FILTER_LANGUAGES; neplatný sa ignoruje."""
    value = (request.args.get("lang") or "").strip().lower()
    return value if re.fullmatch(r"[a-z]{2,3}(-[a-z]{2,4})?|other", value) else None


def selected_pub_range() -> tuple[date | None, date | None]:
    """Obdobie publikácie z parametrov pub_from/pub_to (YYYY-MM-DD, vrátane); neplatný dátum sa ignoruje."""
    def parse(name: str) -> date | None:
        try:
            return date.fromisoformat((request.args.get(name) or "").strip())
        except ValueError:
            return None
    return parse("pub_from"), parse("pub_to")


def build_filters(days: int, extraction: str, only_slovak: bool, relevance: str, include_deleted: bool, include_avoided: bool,
                  only_ai_sport: bool = False, run: str | None = None, run_state: str | None = None,
                  extract_state: str | None = None, ai_relevance: str | None = None, country: str | None = None,
                  pub_from: date | None = None, pub_to: date | None = None, lang: str | None = None):
    """
    Zostaví WHERE klauzulu pre browse/export.

    extraction:      'ok' | 'unextracted' | 'all'
    relevance:       'all' | '1' | '0' | 'null' | '1_or_null' | '0_or_null'
    include_deleted: True  → zahrnie záznamy so soft-delete (deleted_at IS NOT NULL)
    include_avoided: True  → zahrnie záznamy zo zdrojov s is_avoided=1
    only_ai_sport:   True  → len články vyradené AI ako šport (ai_label='sport')
    run:             priečinok runu (run_XXX) → len články prepojené s jeho ingestami (run_articles)
    run_state:       new | extracted | errors | pending | removed — ako stĺpce na stránke Process
    extract_state:   pending | failed — ako „Čaká na extrakciu“ / „Neúspešná extrakcia“ na úvodnej stránke
    ai_relevance:    '1' | '0' | 'none' — AI návrh relevancie (ai_relevance.py); None = bez filtra
    country:         kód krajiny | 'none' nezaradené | 'all' / None = bez filtra (countries.py)
    pub_from/pub_to: deň publikácie od/do vrátane (preklik zo stĺpca grafu na /stats)
    lang:            kód jazyka | 'other' iné ako FILTER_LANGUAGES

    Tlačítká na browse.html:
      Reset        — days=0, extraction=all, rel=1_or_null, del=0, av=0  (default pri /browse)
      Všetky v DB  — days=0, extraction=all, rel=all,       del=1, av=1
      Skryté       — days=0, extraction=all, rel=0_or_null, del=1, av=1
    """
    where = []
    params = {}

    if days > 0:
        # čas DB (last_seen_at zapisuje DB cez NOW()); kontajner môže mať iné časové pásmo
        where.append("a.last_seen_at >= NOW() - INTERVAL :days DAY")
        params["days"] = days

    if not include_deleted:
        where.append("a.deleted_at IS NULL")

    if not include_avoided:
        where.append("s.is_avoided = 0")

    if only_ai_sport:
        where.append("a.ai_label = 'sport'")

    if run:
        params["run_bf"] = f"{run}/news_bundle.json"
        where.append("""a.id IN (SELECT ra.article_id FROM run_articles ra JOIN runs r ON r.id = ra.run_id
                                 WHERE r.bundle_filename = :run_bf)""")
        if run_state:
            where.append(f"({RUN_STATES[run_state]})")

    if extract_state in EXTRACT_STATE_LABELS:
        where.append(f"({_extract_state_sql(extract_state)})")

    if ai_relevance in AI_RELEVANCE_FILTERS:
        where.append(AI_RELEVANCE_FILTERS[ai_relevance])

    country_cond, country_params = countries.country_sql(country)
    if country_cond:
        where.append(country_cond)
        params.update(country_params)

    if pub_from:
        where.append(f"{PUB_DATE_SQL} >= :pub_from")
        params["pub_from"] = pub_from
    if pub_to:
        where.append(f"{PUB_DATE_SQL} <= :pub_to")
        params["pub_to"] = pub_to

    if lang == "other":
        where.append(f"{LANG_SQL} NOT IN ({', '.join(repr(c) for c in FILTER_LANGUAGES)})")
    elif lang:
        where.append(f"{LANG_SQL} = :lang")
        params["lang"] = lang

    if extraction == "unextracted":
        where.append("a.content_text IS NULL")
    elif extraction == "ok":
        where.append("a.extraction_ok = 1")

    if relevance in ("1", "0"):
        where.append("a.relevance = :rel")
        params["rel"] = int(relevance)
    elif relevance == "null":
        where.append("a.relevance IS NULL")
    elif relevance == "1_or_null":
        where.append("(a.relevance = 1 OR a.relevance IS NULL)")
    elif relevance == "0_or_null":
        where.append("(a.relevance = 0 OR a.relevance IS NULL)")

    # Slovak context filter:
    # If extracted text exists -> search there; else fall back to title/snippet.
    if only_slovak:
        like_terms = []
        for i, term in enumerate(SLOVAK_TERMS):
            key = f"t{i}"
            params[key] = f"%{term.lower()}%"
            like_terms.append(
                f"(LOWER(COALESCE(a.content_text,'')) LIKE :{key}"
                f" OR LOWER(COALESCE(a.title,'')) LIKE :{key}"
                f" OR LOWER(COALESCE(a.snippet,'')) LIKE :{key})"
            )
        where.append("(" + " OR ".join(like_terms) + ")")

    return (" AND ".join(where) if where else "1=1"), params


def browse_q_from_request():
    """
    Vytiahne len browse filtre (days/extraction/sk/rel/del/av/run/rstate/c) z requestu.
    Funguje pre GET aj POST, lebo request.values = args + form.
    """
    allowed = {"days", "extraction", "sk", "rel", "del", "av", "run", "rstate", "state", "ai", "c", "pub_from", "pub_to", "lang"}
    q = request.values.to_dict(flat=True)
    return {k: v for k, v in q.items() if k in allowed}


def get_selected_article_ids():
    """
    Robustne vytiahne vybrané article IDs z formu.
    Podporuje viacero názvov inputov: ids, article_id, article_ids, id, selected...
    """
    candidate_keys = ("ids", "article_id", "article_ids", "id", "selected", "selected_ids")

    raw = []
    for k in candidate_keys:
        raw.extend(request.form.getlist(k))

    # niekedy príde ako jeden CSV string: "1,2,3"
    if len(raw) == 1 and isinstance(raw[0], str) and "," in raw[0]:
        raw = [x.strip() for x in raw[0].split(",") if x.strip()]

    ids = []
    for x in raw:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue

    # deduplikácia, zachovať poradie
    seen = set()
    out = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def normalize_domain(s: str) -> str:
    s = (s or "").strip().lower()
    if not s:
        return ""
    # ak niekto dá URL, zober netloc
    if "://" in s:
        try:
            s = urlparse(s).netloc.lower()
        except Exception:
            pass
    # odstráň path, query (ak zadal bez schémy)
    s = s.split("/")[0].split("?")[0].split("#")[0]
    if s.startswith("www."):
        s = s[4:]
    return s


@app.get("/")
def dashboard():
    engine = get_db_engine()
    with engine.begin() as conn:
        # posledná aktualizácia = posledný last_seen_at v tabuľke
        last_update = conn.execute(text("SELECT MAX(last_seen_at) FROM articles")).scalar()

        # zdroje (voliteľne – ak máš tabuľku sources)
        sources_count = conn.execute(text("SELECT COUNT(*) FROM sources")).scalar()

        # čísla článkov sú za zvolenú krajinu (rovnako filtruje aj /browse, kam vedú odkazy)
        c_sql, c_params = country_filter(conn)

        # nájdené za 24h (podľa last_seen_at)
        found_24h = conn.execute(text(f"""
            SELECT COUNT(*) FROM articles a
            WHERE a.last_seen_at >= (NOW() - INTERVAL 1 DAY)
              AND a.deleted_at IS NULL{c_sql}
        """), c_params).scalar()

        # Aktívne články bez textu z neskrytých zdrojov — rovnaké pravidlá ako extract_bulk.fetch_pending:
        #   pending = ešte nestiahnuté + prechodné chyby (denný beh ich spracuje / zopakuje)
        #   failed  = trvalé chyby (403, 404, PDF, EXTRACTION_EMPTY, …) a prechodné staršie ako
        #             RETRY_MAX_AGE_DAYS — automaticky sa neopakujú, len ručne; bez irelevantných
        #             (relevance=0: komerčné, nežiaduca URL, ručne označené) — tie netreba riešiť
        # rovnaké podmienky ako filter /browse?state=… (_extract_state_sql), aby číslo sedelo so zoznamom
        counts = conn.execute(text(f"""
            SELECT
                SUM({_extract_state_sql("pending")}) AS pending,
                SUM({_extract_state_sql("failed")}) AS failed
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NULL
              AND s.is_avoided = 0{c_sql}
        """), c_params).mappings().fetchone()
        pending, failed = counts["pending"], counts["failed"]

    # formátovanie času na text (jednoducho, nech to v šablóne nie je None)
    last_update_str = ""
    if last_update:
        try:
            last_update_str = last_update.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            last_update_str = str(last_update)

    return render_template(
        "index.html",              # NOVÁ dashboard šablóna
        last_update=last_update_str or "—",
        sources_count=sources_count or 0,
        found_24h=found_24h or 0,
        pending_count=pending or 0,
        failed_count=failed or 0,
        port=settings.flask_port,
    )


@app.get("/services/status")
@user_required
def services_status():
    """Stav externých služieb pre panel na dashboarde (?refresh=1 = skontrolovať teraz)."""
    from flask import jsonify
    from service_status import get_status
    return jsonify(get_status(refresh=request.args.get("refresh") == "1"))


@app.get("/tasks/status")
@power_required
def tasks_status():
    """Či práve beží hľadanie, ingest alebo sťahovanie textov a ako dopadli naposledy (task_status.py)."""
    return {"tasks": task_status.snapshot()}


@app.get("/browse")
def browse():
    days = int(request.args.get("days", 0))
    extraction = request.args.get("extraction", "all")  # ok | unextracted | all
    only_slovak = request.args.get("sk", "0") == "1"
    relevance = request.args.get("rel", "1_or_null")  # all | 1 | 0 | null | 1_or_null
    del_mode = request.args.get("del", "0")
    include_deleted, only_ai_sport = parse_del_mode(del_mode)
    include_avoided = request.args.get("av", "0") == "1"
    run, rstate = parse_run_filter(request.args.get("run"), request.args.get("rstate"))
    state = selected_extract_state()
    engine = get_db_engine()
    with engine.begin() as conn:
        ai_ready = ai_relevance_ready(conn)
        with_countries = countries.countries_ready(conn)
    # zoznam z runu (preklik z Process) je naprieč krajinami, inak by nesedeli počty
    country = "all" if run or not with_countries else selected_country()
    g.country_active = country
    ai_filter = selected_ai_filter(ai_ready)
    pub_from, pub_to = selected_pub_range()
    lang = selected_lang()

    where_sql, params = build_filters(days, extraction, only_slovak, relevance, include_deleted, include_avoided, only_ai_sport,
                                      run=run, run_state=rstate, extract_state=state, ai_relevance=ai_filter, country=country,
                                      pub_from=pub_from, pub_to=pub_to,
                                      lang=lang)

    limit = 300 if days > 0 or extraction == "all" or lang else 100
    sql = f"""
        SELECT
            a.id,
            COALESCE(a.title_fr, a.title) AS title,
            s.domain,
            COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i:%s'), a.published_at_text) AS published,
            (a.published_at_real IS NULL) AS published_estimated,
            COALESCE(a.final_url, a.url) AS url,
            COALESCE(a.extraction_ok, 0) = 1 AS extraction_ok,
            a.fetch_error,
            LEFT(a.content_text, 4000) AS preview,
            LEFT(a.content_text_fr, 4000) AS preview_fr,
            a.snippet,
            a.snippet_fr,
            a.relevance,
            a.relevance_note,
            a.deleted_at,
            a.ai_label,
            {AI_RELEVANCE_COLS if ai_ready else AI_RELEVANCE_NULL_COLS},
            s.id AS source_id,
            s.is_avoided,
            s.notes AS source_notes
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE {where_sql}
        ORDER BY a.published_at_real IS NULL, a.published_at_real DESC, a.first_seen_at DESC
        LIMIT {limit}
    """

    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()
        row_countries = countries.countries_for(conn, [r.id for r in rows]) if with_countries else {}

    enriched = []
    for r in rows:
        preview = r.preview_fr or r.preview or ""
        ctx = extract_context_sentences(preview, max_sentences=3)
        ctx_hl = [highlight_terms_html(c) for c in ctx]
        snippet_display = (r.snippet_fr or r.snippet or "") if not ctx_hl and not preview else ""
        enriched.append((r, ctx_hl, snippet_display))

    # Kompozícia výsledkov
    stats = {
        "extracted": sum(1 for r, *_ in enriched if r.extraction_ok),
        "unextracted": sum(1 for r, *_ in enriched if not r.extraction_ok),
        "rel_1": sum(1 for r, *_ in enriched if r.relevance == 1),
        "rel_0": sum(1 for r, *_ in enriched if r.relevance == 0),
        "rel_null": sum(1 for r, *_ in enriched if r.relevance is None),
        "deleted": sum(1 for r, *_ in enriched if r.deleted_at),
    }

    return render_template(
        "browse.html",
        rows=enriched,
        days=days,
        extraction=extraction,
        only_slovak=only_slovak,
        relevance=relevance,
        include_deleted=include_deleted,
        del_mode=del_mode,
        include_avoided=include_avoided,
        total=len(rows),
        limit=limit,
        stats=stats,
        port=settings.flask_port,
        run=run,
        rstate=rstate,
        rstate_label=RUN_STATE_LABELS.get(rstate),
        state=state,
        state_label=EXTRACT_STATE_LABELS.get(state),
        ai_ready=ai_ready,
        ai_filter=ai_filter,
        pub_from=pub_from,
        pub_to=pub_to,
        lang=lang,
        lang_label="iné" if lang == "other" else language_name(lang),
        lang_options=[(c, language_name(c)) for c in FILTER_LANGUAGES] + [("other", "iné")],
        country=country,
        with_countries=with_countries,
        row_countries=row_countries,
        basis_labels=countries.BASIS_LABELS,
    )


@app.post("/bulk/delete")
@power_required
def bulk_delete():
    mode = request.form.get("mode", "soft")  # soft|hard
    ids_int = get_selected_article_ids()

    if not ids_int:
        logger.warning("bulk_delete called with no articles selected")
        return redirect(url_for("browse", **browse_q_from_request()))

    engine = get_db_engine()
    with engine.begin() as conn:
        if mode == "hard":
            conn.execute(text("""
                DELETE FROM run_articles
                WHERE article_id IN :ids
            """), {"ids": tuple(ids_int)})
            conn.execute(text("""
                DELETE FROM articles
                WHERE id IN :ids
            """), {"ids": tuple(ids_int)})
        else:
            conn.execute(text("""
                UPDATE articles
                SET deleted_at = NOW()
                WHERE id IN :ids
            """), {"ids": tuple(ids_int)})

    logger.info("bulk_delete (%s): %d articles %s", mode, len(ids_int), ids_int)
    return redirect(url_for("browse", **browse_q_from_request()))


_BULK_LABELS = {"1": "Označené ako relevantné", "0": "Označené ako irelevantné", "null": "Hodnotenie zrušené"}


@app.post("/bulk/label")
@power_required
def bulk_label():
    """Hodnotenie označených článkov naraz. Ručná poznámka ostáva, automatická („auto: …“) by po ručnom hodnotení
    neplatila; pri zmazaných článkoch ostáva aj tá, hovorí prečo boli vyradené."""
    rel = request.form.get("relevance")
    if rel not in _BULK_LABELS:
        abort(400)
    ids = get_selected_article_ids()
    if not ids:
        flash("Nie je označený žiadny článok.", "warn")
        return redirect(url_for("browse", **browse_q_from_request()))
    with get_db_engine().begin() as conn:
        n = conn.execute(text("""
            UPDATE articles
            SET relevance = :rel,
                relevance_note = CASE WHEN deleted_at IS NULL AND relevance_note LIKE 'auto:%' THEN NULL
                                      ELSE relevance_note END
            WHERE id IN :ids
        """).bindparams(bindparam("ids", expanding=True)),
            {"rel": None if rel == "null" else int(rel), "ids": ids}).rowcount
    logger.info("bulk_label: relevance=%s, %d articles %s", rel, n, ids)
    flash(f"{_BULK_LABELS[rel]}: {n}", "ok")
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/undelete/<int:article_id>")
@power_required
def undelete(article_id: int):
    """Undo soft delete: vráti článok späť (deleted_at=NULL)."""
    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles
            SET deleted_at = NULL
            WHERE id = :id
        """), {"id": article_id})

    logger.info("Article restored from soft delete: id=%s", article_id)
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/bulk/exclude_domains")
@power_required
def bulk_exclude_domains():
    note = (request.form.get("note") or "").strip()[:255]
    ids_int = get_selected_article_ids()

    if not ids_int:
        return redirect(url_for("browse", **browse_q_from_request()))

    engine = get_db_engine()
    with engine.begin() as conn:
        # 1) zisti source_id pre vybrané články (EXPANDING!)
        q = text("""
            SELECT DISTINCT source_id
            FROM articles
            WHERE id IN :ids
        """).bindparams(bindparam("ids", expanding=True))

        source_rows = conn.execute(q, {"ids": ids_int}).fetchall()
        source_ids = [row[0] for row in source_rows if row[0] is not None]

        if not source_ids:
            logger.warning("bulk_exclude_domains: no source_ids found for articles %s", ids_int)
            return redirect(url_for("browse", **request.args))

        # 2) umlčať domény (EXPANDING!)
        u = text("""
            UPDATE sources
            SET is_avoided = 1
            WHERE id IN :sids
        """).bindparams(bindparam("sids", expanding=True))

        conn.execute(u, {"sids": source_ids})

        # 3) voliteľne uložiť dôvod do notes
        if note:
            # nastav iba tam, kde je notes prázdne; nech neprepisujeme ručne napísané dôvody
            u2 = text("""
                UPDATE sources
                SET notes = :note
                WHERE id IN :sids
                  AND (notes IS NULL OR TRIM(notes) = '')
            """).bindparams(bindparam("sids", expanding=True))

            conn.execute(u2, {"note": note, "sids": source_ids})

    logger.info("bulk_exclude_domains: %d sources muted from %d articles", len(source_ids), len(ids_int))
    return redirect(url_for("browse", **browse_q_from_request()))


def build_sk_timeline(rows, start: date, end: date, by_week: bool) -> list[dict]:
    """
    Stĺpce grafu na /stats: jeden za každý deň (týždeň od pondelka) obdobia, aj keď v ňom nie sú články,
    aby os zodpovedala skutočnému času. rows: day, sk_count, sk_new (neoznačené), sk_rel;
    pri týždňoch je day aj start pondelok.
    """
    step = timedelta(days=7 if by_week else 1)
    counts = {r["day"]: (int(r["sk_count"]), int(r["sk_new"]), int(r["sk_rel"])) for r in rows}
    if not counts:
        return []
    end = max(end, *counts)      # článok môže mať dátum v budúcnosti
    max_sk = max(total for total, *_ in counts.values())
    n_bars = (end - start) // step + 1
    label_every = 1 if n_bars <= 31 else (4 if by_week else 7)
    out = []
    for i in range(n_bars):
        day = start + i * step
        total, new, rel = counts.get(day, (0, 0, 0))
        out.append({
            "day": day.isoformat(),
            "last_day": (day + step - timedelta(days=1)).isoformat(),
            "label": day.isoformat()[5:],
            "show_label": i % label_every == 0,
            "total": total,
            "new": new,
            "rel": rel,
            "irrel": total - new - rel,
            "height": round(total / max_sk * 100, 1),
        })
    return out


def _group_by_country(rows, country: str) -> list[tuple[str, str, list]]:
    """[(kód, názov, riadky)]: zvolená krajina (aj prázdna), pri 'all' všetky a za nimi nezaradené, ak nejaké sú."""
    names = {**countries.names(), "none": "Nezaradené"}
    groups: dict[str, list] = {c: [] for c in names}
    for r in rows:
        groups.setdefault(r["country"], []).append(r)
    return [(c, names.get(c, c), items) for c, items in groups.items()
            if (c == country if country != "all" else c != "none" or items)]


def error_label(fetch_error: str | None) -> str:
    """Skupina chyby: 'HTTPError: 403 …' → 'HTTP 403', inak text pred dvojbodkou."""
    fe = fetch_error or ""
    m = re.search(r"(\d{3})", fe)
    if fe.startswith("HTTPError") and m:
        return f"HTTP {m.group(1)}"
    return fe.split(":")[0].strip() or fe[:40]


_ERROR_HINTS = {
    "HTTP 400": "web odmietol požiadavku ako chybnú (často neplatná adresa)",
    "HTTP 401": "web vyžaduje prihlásenie",
    "HTTP 403": "web odmieta automatické stiahnutie",
    "HTTP 404": "stránka neexistuje",
    "HTTP 410": "stránka bola zrušená",
    "HTTP 429": "web odmieta automatické stiahnutie (limit alebo overenie, že nie si robot)",
    "HTTP 451": "web blokuje prístup z našej krajiny",
    "TIMEOUT": "web neodpovedal včas",
    "NETWORK_UNREACHABLE": "web alebo relé nedostupné",
    "ROBOT_CHECK": "web pýta overenie, že nie si robot",
    "EXTRACTION_EMPTY": "na stránke sa nenašiel text článku",
    "JS_RENDER_REQUIRED": "text sa zobrazí až v prehliadači, automaticky sa nedá prečítať",
    "AGGREGATOR": "stránka len preberá správy iných médií, text sa nesťahuje",
    "PDF_EXTRACTION_EMPTY": "PDF bez textu (sken)",
    "PDF_LEGACY_ENCODING": "PDF v starom kódovaní",
}


def error_hint(fetch_error: str | None) -> str:
    """Slovné vysvetlenie chyby pre stránky Errors a Štatistiky; neznáma chyba → ''."""
    label = error_label(fetch_error)
    return _ERROR_HINTS.get(label) or ("chyba na strane webu" if label.startswith("HTTP 5") else "")


def build_error_stats(rows, country: str = "all") -> list[dict]:
    """Chyby sťahovania po krajinách, pri každej chybe počty podľa jazyka. rows: country, lang, fetch_error, n."""
    out = []
    for code, name, items in _group_by_country(rows, country):
        errors: dict[str, dict[str, int]] = {}
        for r in items:
            langs = errors.setdefault(error_label(r["fetch_error"]), {})
            lang = language_name(r["lang"])
            langs[lang] = langs.get(lang, 0) + int(r["n"])
        top = max((sum(v.values()) for v in errors.values()), default=0)
        out.append({
            "code": code, "name": name, "total": sum(int(r["n"]) for r in items),
            "errors": [{"label": label, "hint": error_hint(label), "n": sum(langs.values()), "pct": round(sum(langs.values()) / top * 100, 1),
                        "langs": sorted(langs.items(), key=lambda x: -x[1])}
                       for label, langs in sorted(errors.items(), key=lambda x: -sum(x[1].values()))],
        })
    return out


def build_language_stats(rows, country: str = "all") -> list[dict]:
    """Jazyky textov po krajinách: zvolená krajina (aj prázdna), pri 'all' všetky a za nimi nezaradené, ak nejaké sú.

    rows: country, lang, n, rel. Článok patriaci viacerým krajinám sa počíta v každej z nich.
    """
    out = []
    for code, name, items in _group_by_country(rows, country):
        total = sum(int(r["n"]) for r in items)
        langs = [{"code": r["lang"], "name": language_name(r["lang"]), "n": int(r["n"]), "rel": int(r["rel"] or 0),
                  "pct": round(int(r["n"]) / total * 100, 1), "rare": r["lang"] in RARE_LANGUAGES, "check": bool(r["lang"]) and r["lang"] not in FILTER_LANGUAGES}
                 for r in sorted(items, key=lambda r: -int(r["n"]))]
        out.append({"code": code, "name": name, "total": total, "langs": langs})
    return out


# Prečo je článok vyradený (deleted_at); poradie = priorita, poznámky zapisuje extrakcia a source_relink.py.
# Vyradenie bez zmienky o Slovensku nemá poznámku, preto sa nedá odlíšiť od ručného zmazania.
REMOVED_REASON_SQL = """CASE
    WHEN a.ai_label = 'sport' THEN 'sport'
    WHEN a.relevance_note LIKE 'auto: duplikát%' THEN 'duplicate'
    WHEN a.relevance_note LIKE 'auto: PDF%' THEN 'pdf'
    ELSE 'other' END"""
REMOVED_LABELS = {
    "other": "bez zmienky o Slovensku alebo zmazané ručne",
    "duplicate": "duplikát",
    "sport": "šport (AI)",
    "pdf": "nečitateľné PDF",
}


def build_removed_stats(rows) -> dict:
    """Vyradené články podľa dôvodu. rows: reason, n → {total, reasons: [(názov, počet)]} od najčastejšieho."""
    counts = {r["reason"]: int(r["n"]) for r in rows}
    return {"total": sum(counts.values()),
            "reasons": [(REMOVED_LABELS[k], n) for k, n in sorted(counts.items(), key=lambda x: -x[1])]}


def build_copy_stats(rows) -> dict:
    """Kópie medzi článkami grafu: ten istý text pod inou adresou (rovnaké pravidlá ako v API, api.group_copies).

    copies = články navyše (skupina 3 rovnakých = 2 kópie), other_site = z toho prevzaté iným webom.
    """
    from api import group_copies
    groups = []
    for main, _, copies in group_copies([(r, None) for r in rows]):
        if copies:
            members = sorted([main, *copies], key=lambda r: r["id"])
            groups.append({"title": main["title"], "articles": members,
                           "other_site": len({r["domain"] for r in members}) - 1})
    groups.sort(key=lambda g: (-len(g["articles"]), -g["articles"][-1]["id"]))
    copies = sum(len(g["articles"]) - 1 for g in groups)
    other_site = sum(g["other_site"] for g in groups)
    return {"copies": copies, "other_site": other_site, "same_site": copies - other_site, "groups": groups}


@app.get("/stats")
def stats():
    domain = (request.args.get("domain") or "").strip().lower()
    days = int(request.args.get("days", 30))
    cutoff = datetime(2000, 1, 1) if days == 0 else datetime.now() - timedelta(days=days)

    engine = get_db_engine()

    with engine.begin() as conn:
        c_sql, c_params = country_filter(conn)

    # --- Celkové štatistiky ---
    with engine.begin() as conn:
        totals = conn.execute(text(f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN a.first_seen_at >= :cutoff THEN 1 ELSE 0 END) AS new_count,
                SUM(a.extraction_ok) AS extracted,
                SUM(CASE WHEN a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '' THEN 1 ELSE 0 END) AS with_errors,
                SUM(CASE WHEN a.relevance = 1 THEN 1 ELSE 0 END) AS rel_pos,
                SUM(CASE WHEN a.relevance = 0 THEN 1 ELSE 0 END) AS rel_neg,
                SUM(CASE WHEN a.relevance IS NULL THEN 1 ELSE 0 END) AS rel_null,
                COUNT(DISTINCT a.source_id) AS source_count
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NULL AND a.last_seen_at >= :cutoff{c_sql}
        """), {"cutoff": cutoff, **c_params}).mappings().one()
        removed_rows = conn.execute(text(f"""
            SELECT {REMOVED_REASON_SQL} AS reason, COUNT(*) AS n
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NOT NULL AND a.last_seen_at >= :cutoff{c_sql}
            GROUP BY 1
        """), {"cutoff": cutoff, **c_params}).mappings().all()
    general = dict(totals)
    removed_stats = build_removed_stats(removed_rows)

    # --- Jazyky textov po krajinách (podľa prepínača; „Všetky“ = každá krajina zvlášť) ---
    with engine.begin() as conn:
        with_countries = countries.countries_ready(conn)
        stats_country = selected_country() if with_countries else "dz"
        country_col = "COALESCE(ac.country, 'none')" if with_countries else "'dz'"
        country_join = "LEFT JOIN article_countries ac ON ac.article_id = a.id" if with_countries else ""
        lang_rows = conn.execute(text(f"""
            SELECT {country_col} AS country, {LANG_SQL} AS lang,
                   COUNT(*) AS n, SUM(CASE WHEN a.relevance = 1 THEN 1 ELSE 0 END) AS rel
            FROM articles a
            {country_join}
            WHERE a.deleted_at IS NULL AND a.extraction_ok = 1 AND a.last_seen_at >= :cutoff
            GROUP BY 1, 2
        """), {"cutoff": cutoff}).mappings().all()
    language_stats = build_language_stats(lang_rows, stats_country)

    # --- Rozloženie chýb po krajinách a jazykoch (bez textu je jazyk odhad z titulku) ---
    with engine.begin() as conn:
        err_rows = conn.execute(text(f"""
            SELECT {country_col} AS country, {LANG_SQL} AS lang, a.fetch_error, COUNT(*) AS n
            FROM articles a
            {country_join}
            WHERE a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> ''
              AND a.deleted_at IS NULL
              AND a.last_seen_at >= :cutoff
            GROUP BY 1, 2, 3
        """), {"cutoff": cutoff}).mappings().all()
    error_stats = build_error_stats(err_rows, stats_country)

    # --- SK timeline ---
    # LIKE podmienky z SLOVAK_TERMS (rovnaká logika ako browse SK filter)
    sk_likes = []
    sk_params = {}
    for i, term in enumerate(SLOVAK_TERMS):
        k = f"sk{i}"
        sk_params[k] = f"%{term.lower()}%"
        sk_likes.append(
            f"(LOWER(COALESCE(a.content_text,'')) LIKE :{k}"
            f" OR LOWER(COALESCE(a.title,'')) LIKE :{k}"
            f" OR LOWER(COALESCE(a.snippet,'')) LIKE :{k})"
        )
    sk_condition = "(" + " OR ".join(sk_likes) + ")" if sk_likes else "1=0"

    # graf: celé dni, najviac rok dozadu; pri týždňoch od pondelka, aby bol aj prvý týždeň celý
    today = date.today()
    chart_start = today - timedelta(days=min(days, 365) if days > 0 else 365)
    group_by_week = days == 0 or days > 90

    if group_by_week:
        chart_start -= timedelta(days=chart_start.weekday())
        date_expr = f"DATE_SUB({PUB_DATE_SQL}, INTERVAL WEEKDAY({PUB_DATE_SQL}) DAY)"
    else:
        date_expr = PUB_DATE_SQL

    tl_params = {**sk_params, "chart_start": chart_start, **c_params}

    with engine.begin() as conn:
        tl_rows = conn.execute(text(f"""
            SELECT
                {date_expr} AS day,
                COUNT(*) AS sk_count,
                SUM(CASE WHEN a.relevance IS NULL THEN 1 ELSE 0 END) AS sk_new,
                SUM(CASE WHEN a.relevance = 1 THEN 1 ELSE 0 END) AS sk_rel
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE {sk_condition}{c_sql}
              AND a.deleted_at IS NULL
              AND {PUB_DATE_SQL} >= :chart_start
            GROUP BY {date_expr}
            ORDER BY day
        """), tl_params).mappings().all()

    sk_timeline = build_sk_timeline(tl_rows, chart_start, today, group_by_week)

    # Kópie medzi článkami grafu (rovnaké podmienky)
    with engine.begin() as conn:
        copy_rows = conn.execute(text(f"""
            SELECT a.id, a.title, a.url, a.final_url, a.content_text, s.domain
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE {sk_condition}{c_sql}
              AND a.deleted_at IS NULL AND a.content_text IS NOT NULL
              AND {PUB_DATE_SQL} >= :chart_start
        """), tl_params).mappings().all()
    copy_stats = build_copy_stats(copy_rows)

    # 1) TOP 10 (vždy, bez domain filtra)
    with engine.begin() as conn:
        top10 = conn.execute(text("""
            SELECT
                s.id,
                s.domain,
                COALESCE(s.notes, '') AS notes,
                COUNT(a.id) AS total_articles,
                SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END) AS visible_if_unmuted,
                SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS soft_deleted,
                MAX(a.last_seen_at) AS last_seen
            FROM sources s
            JOIN articles a ON a.source_id = s.id
            WHERE s.is_avoided = 1
              AND a.last_seen_at >= :cutoff
            GROUP BY s.id, s.domain, s.notes
            ORDER BY visible_if_unmuted DESC, total_articles DESC
            LIMIT 10
        """), {"cutoff": cutoff}).mappings().all()

    # 1b) Global sum saved (všetky umlčané domény v okne)
    with engine.begin() as conn:
        total_saved_all = conn.execute(text("""
            SELECT
                COALESCE(SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END), 0) AS total_saved
            FROM sources s
            JOIN articles a ON a.source_id = s.id
            WHERE s.is_avoided = 1
              AND a.last_seen_at >= :cutoff
        """), {"cutoff": cutoff}).scalar_one()

    # 2) Tabuľka umlčaných domén (s voliteľným filtrom domain)
    where_extra = ""
    params = {"cutoff": cutoff}
    if domain:
        where_extra = " AND LOWER(s.domain) = :domain "
        params["domain"] = domain

    with engine.begin() as conn:
        rows = conn.execute(text(f"""
            SELECT
                s.id,
                s.domain,
                COALESCE(s.notes, '') AS notes,
                COUNT(a.id) AS total_articles,
                SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END) AS visible_if_unmuted,
                SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS soft_deleted,
                MAX(a.last_seen_at) AS last_seen
            FROM sources s
            JOIN articles a ON a.source_id = s.id
            WHERE s.is_avoided = 1
              AND a.last_seen_at >= :cutoff
              {where_extra}
            GROUP BY s.id, s.domain, s.notes
            ORDER BY visible_if_unmuted DESC, total_articles DESC
        """), params).mappings().all()

    # “ušetrené” = články z umlčaných domén, ktoré by sa inak zobrazili v UI defaultne
    enriched = []
    total_saved = 0
    for r in rows:
        saved = int(r["visible_if_unmuted"] or 0)
        total_saved += saved
        enriched.append({
            "id": r["id"],
            "domain": r["domain"],
            "notes": r["notes"],
            "total_articles": int(r["total_articles"] or 0),
            "saved": saved,
            "soft_deleted": int(r["soft_deleted"] or 0),
            "last_seen": r["last_seen"],
        })

    # 3) Optional: články pre vybranú doménu (aby klik “domain” malo okamžitý efekt priamo v /stats)
    articles = []
    if domain:
        with engine.begin() as conn:
            articles = conn.execute(text("""
                SELECT
                    a.id,
                    a.title,
                    COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i'), a.published_at_text) AS published,
                    COALESCE(a.final_url, a.url) AS url,
                    a.extraction_ok,
                    a.fetch_error,
                    a.deleted_at,
                    a.last_seen_at
                FROM articles a
                JOIN sources s ON s.id = a.source_id
                WHERE LOWER(s.domain) = :domain
                  AND a.last_seen_at >= :cutoff
                ORDER BY a.last_seen_at DESC
                LIMIT 200
            """), {"domain": domain, "cutoff": cutoff}).mappings().all()

    return render_template(
        "stats.html",
        rows=enriched,
        top10=top10,
        articles=articles,
        days=days,
        domain=domain,
        total_saved=total_saved,
        total_saved_all=int(total_saved_all),
        general=general,
        removed_stats=removed_stats,
        copy_stats=copy_stats,
        error_stats=error_stats,
        error_label=error_label,
        error_hint=error_hint,
        sk_timeline=sk_timeline,
        language_stats=language_stats,
        group_by_week=group_by_week,
        country=selected_country(),
    )


@app.post("/label/<int:article_id>")
@power_required
def label(article_id: int):
    rel = request.form.get("relevance")  # "1" or "0" or "null"
    note = (request.form.get("note") or "").strip()[:255]

    if rel not in ("1", "0", "null"):
        abort(400)

    engine = get_db_engine()
    with engine.begin() as conn:
        if rel == "null":
            conn.execute(text("""
                UPDATE articles
                SET relevance=NULL, relevance_note=:note
                WHERE id=:id
            """), {"id": article_id, "note": note})
        else:
            conn.execute(text("""
                UPDATE articles
                SET relevance=:rel, relevance_note=:note
                WHERE id=:id
            """), {"id": article_id, "rel": int(rel), "note": note})

    logger.info("Article labeled: id=%s, relevance=%s, note=%r", article_id, rel, note)
    return redirect(url_for("browse", **browse_q_from_request()))


@app.post("/delete/<int:article_id>")
@power_required
def delete(article_id: int):
    mode = request.form.get("mode", "soft")  # soft | hard

    engine = get_db_engine()
    with engine.begin() as conn:
        if mode == "hard":
            # hard delete must remove links first
            conn.execute(text("DELETE FROM run_articles WHERE article_id=:id"), {"id": article_id})
            conn.execute(text("DELETE FROM articles WHERE id=:id"), {"id": article_id})
        else:
            conn.execute(text("UPDATE articles SET deleted_at=NOW() WHERE id=:id"), {"id": article_id})

    logger.info("Article deleted (%s): id=%s", mode, article_id)
    if mode == "soft":
        return redirect(url_for("article_detail", article_id=article_id))
    return redirect(url_for("browse", **browse_q_from_request()))


EXPORT_TEXT_MAX_CHARS = 30000  # Excel: max 32 767 znakov v bunke


def _export_prefix(country: str) -> str:
    return "dz_news" if country in ("dz", "all") else f"dz_news_{country}"


@app.get("/export/csv")
@power_required
def export_csv():
    days = int(request.args.get("days", 7))
    extraction = request.args.get("extraction", "ok")
    only_slovak = request.args.get("sk", "0") == "1"
    relevance = request.args.get("rel", "all")
    del_mode = request.args.get("del", "0")
    include_deleted, only_ai_sport = parse_del_mode(del_mode)
    include_avoided = request.args.get("av", "0") == "1"
    errors_only = request.args.get("errors_only", "0") == "1"
    run, rstate = parse_run_filter(request.args.get("run"), request.args.get("rstate"))
    pub_from, pub_to = selected_pub_range()
    lang = selected_lang()
    # text=1: aj stav zmazania a extrahovaný text (napr. pre eval_ai_relevance.py), skrátený pre Excel
    with_text = request.args.get("text", "0") == "1"
    text_col = f"LEFT(a.content_text, {EXPORT_TEXT_MAX_CHARS})" if with_text else "NULL"
    with get_db_engine().begin() as conn:
        # zoznam z runu je naprieč krajinami, rovnako ako v browse()
        country = selected_country() if not run and countries.countries_ready(conn) else "all"
        ai_filter = selected_ai_filter(ai_relevance_ready(conn))
    where_sql, params = build_filters(days, extraction, only_slovak, relevance, include_deleted, include_avoided, only_ai_sport,
                                      run=run, run_state=rstate, extract_state=selected_extract_state(),
                                      ai_relevance=ai_filter, country=country, pub_from=pub_from, pub_to=pub_to,
                                      lang=lang)

    errors_clause = " AND (a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '')" if errors_only else ""

    sql = f"""
        SELECT
            a.id,
            s.domain AS domain,
            COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i:%s'), a.published_at_text) AS published,
            COALESCE(a.final_url, a.url) AS url,
            a.title,
            a.snippet,
            a.fetch_error,
            a.relevance,
            a.relevance_note,
            a.deleted_at,
            {text_col} AS content_text
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE {where_sql}{errors_clause}
        ORDER BY a.last_seen_at DESC
    """

    engine = get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()

    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    header = ["id", "domain", "published", "url", "title", "snippet", "fetch_error", "relevance", "note"]
    writer.writerow(header + (["deleted", "text"] if with_text else []))

    if not rows:
        writer.writerow(["", "", "", "", "Žiadne nové správy", "", "", "", ""])
    else:
        for r in rows:
            writer.writerow([
                r.id, r.domain, r.published or "", r.url,
                r.title or "", r.snippet or "",
                r.fetch_error or "",
                "" if r.relevance is None else int(r.relevance),
                r.relevance_note or ""
            ] + ([1 if r.deleted_at else 0, r.content_text or ""] if with_text else []))

    logger.info("CSV export: %d rows, %dd filter", len(rows), days)
    mem = io.BytesIO(out.getvalue().encode("utf-8-sig"))  # BOM helps Excel
    filename = f"{_export_prefix(country)}_{days}d.csv"
    return send_file(mem, as_attachment=True, download_name=filename, mimetype="text/csv")


@app.get("/export/word")
@power_required
def export_word():
    days = int(request.args.get("days", 7))
    extraction = request.args.get("extraction", "ok")
    only_slovak = request.args.get("sk", "0") == "1"
    relevance = request.args.get("rel", "all")
    del_mode = request.args.get("del", "0")
    include_deleted, only_ai_sport = parse_del_mode(del_mode)
    include_avoided = request.args.get("av", "0") == "1"
    errors_only = request.args.get("errors_only", "0") == "1"
    run, rstate = parse_run_filter(request.args.get("run"), request.args.get("rstate"))
    pub_from, pub_to = selected_pub_range()
    lang = selected_lang()

    with get_db_engine().begin() as conn:
        # zoznam z runu je naprieč krajinami, rovnako ako v browse()
        country = selected_country() if not run and countries.countries_ready(conn) else "all"
        ai_filter = selected_ai_filter(ai_relevance_ready(conn))
    where_sql, params = build_filters(days, extraction, only_slovak, relevance, include_deleted, include_avoided, only_ai_sport,
                                      run=run, run_state=rstate, extract_state=selected_extract_state(),
                                      ai_relevance=ai_filter, country=country, pub_from=pub_from, pub_to=pub_to,
                                      lang=lang)

    errors_clause = " AND (a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '')" if errors_only else ""

    sql = f"""
        SELECT
            a.id,
            s.domain AS domain,
            COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i:%s'), a.published_at_text) AS published,
            COALESCE(a.final_url, a.url) AS url,
            a.title,
            a.snippet,
            a.fetch_error,
            a.content_text,
            a.relevance,
            a.relevance_note
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE {where_sql}{errors_clause}
        ORDER BY a.last_seen_at DESC
        LIMIT 200
    """

    engine = get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()

    doc = Document()
    label = countries.names().get(country, {"all": "všetky krajiny", "none": "nezaradené"}.get(country, ""))
    doc.add_heading(f"DZ News – monitoring – {label} (posledných {days} dní)", level=1)

    if not rows:
        doc.add_paragraph("Žiadne nové správy.")
    else:
        for r in rows:
            title = r.title or "— bez titulku —"
            doc.add_heading(title, level=2)
            meta = f"Zdroj: {r.domain} | Dátum: {r.published or ''}"
            if r.relevance is not None:
                meta += f" | Relevancia: {int(r.relevance)}"
            doc.add_paragraph(meta)
            doc.add_paragraph(r.url)

            if r.relevance_note:
                doc.add_paragraph(f"Poznámka: {r.relevance_note}")

            if r.snippet:
                doc.add_paragraph(r.snippet)

            # Slovak context sentences (strict, no inference)
            ctx = extract_context_sentences(r.content_text or "", max_sentences=3)
            if ctx:
                doc.add_paragraph("Výskyt SR v texte (explicitne):")
                for s in ctx:
                    doc.add_paragraph(f"- {s}")

    logger.info("Word export: %d rows, %dd filter", len(rows), days)
    mem = io.BytesIO()
    doc.save(mem)
    mem.seek(0)

    filename = f"{_export_prefix(country)}_{days}d.docx"
    return send_file(mem, as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@app.get("/article/<int:article_id>/edit")
@admin_required
def article_edit(article_id: int):
    engine = get_db_engine()
    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT a.id, a.title, a.title_fr,
                   a.snippet, a.snippet_fr,
                   a.published_at_text, a.published_at_real, a.published_conf,
                   a.language, a.lang_detected,
                   a.relevance, a.relevance_note,
                   a.source_label,
                   a.content_text, a.content_text_fr,
                   a.extraction_ok,
                   s.domain
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.id = :id
        """), {"id": article_id}).mappings().fetchone()
    if r is None:
        abort(404)
    return render_template("article_edit.html", r=r)


@app.post("/article/<int:article_id>/edit")
@admin_required
def article_edit_save(article_id: int):
    def _str(key):
        v = request.form.get(key, "").strip()
        return v if v else None

    def _dt(key):
        v = (request.form.get(key) or "").strip()
        if not v:
            return None
        try:
            return datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                return datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                return None

    published_conf = _str("published_conf")
    if published_conf not in (None, "search", "absolute"):
        published_conf = None

    relevance_raw = request.form.get("relevance", "null")
    relevance = None if relevance_raw == "null" else int(relevance_raw)

    extraction_ok = 1 if request.form.get("extraction_ok") == "1" else 0

    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles SET
                title             = :title,
                title_fr          = :title_fr,
                snippet           = :snippet,
                snippet_fr        = :snippet_fr,
                published_at_text = :published_at_text,
                published_at_real = :published_at_real,
                published_conf    = :published_conf,
                language          = :language,
                lang_detected     = :lang_detected,
                relevance         = :relevance,
                relevance_note    = :relevance_note,
                source_label      = :source_label,
                content_text      = :content_text,
                content_text_fr   = :content_text_fr,
                extraction_ok     = :extraction_ok
            WHERE id = :id
        """), {
            "title":             _str("title"),
            "title_fr":          _str("title_fr"),
            "snippet":           _str("snippet"),
            "snippet_fr":        _str("snippet_fr"),
            "published_at_text": _str("published_at_text"),
            "published_at_real": _dt("published_at_real"),
            "published_conf":    published_conf,
            "language":          _str("language"),
            "lang_detected":     _str("lang_detected"),
            "relevance":         relevance,
            "relevance_note":    _str("relevance_note"),
            "source_label":      _str("source_label"),
            "content_text":      _str("content_text"),
            "content_text_fr":   _str("content_text_fr"),
            "extraction_ok":     extraction_ok,
            "id":                article_id,
        })
    logger.info("Article edited: id=%s by=%s", article_id, current_user.username)
    flash("Článok uložený.", "ok")
    return redirect(url_for("article_detail", article_id=article_id))


@app.get("/article/<int:article_id>")
def article_detail(article_id: int):
    engine = get_db_engine()
    with engine.begin() as conn:
        ai_cols = AI_RELEVANCE_COLS if ai_relevance_ready(conn) else AI_RELEVANCE_NULL_COLS
        r = conn.execute(text(f"""
            SELECT
                a.id,
                a.source_id,
                s.domain,
                s.is_preferred,
                s.is_avoided,
                s.notes AS source_notes,

                a.url,
                a.final_url,
                a.final_url_canonical,
                a.final_url_hash,

                a.url_canonical,
                a.url_hash,

                a.title,
                a.published_at_text,
                a.published_at_real,
                a.published_conf,

                a.snippet,
                a.language,
                a.lang_detected,

                a.extraction_ok,
                a.source_label,

                a.first_seen_at,
                a.last_seen_at,
                a.fetched_at,
                a.http_status,
                a.fetch_error,

                a.content_text,
                a.content_text_fr,
                a.title_fr,
                a.snippet_fr,
                a.content_hash,

                a.ingestion_engine,
                a.ingestion_query_id,
                a.ingestion_rank,

                a.relevance,
                a.relevance_note,
                a.deleted_at,
                {ai_cols}
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.id = :id
        """), {"id": article_id}).mappings().fetchone()

    if r is None:
        abort(404)

    # Preferuj final_url (ak existuje), inak url
    online_url = r["final_url"] or r["url"]

    published_display = (
        r["published_at_real"].strftime("%Y-%m-%d %H:%M:%S")
        if r["published_at_real"]
        else r["published_at_text"] or ""
    )

    ctx_plain_fr = []
    ctx_hl_fr = []

    try:
        ctx_plain = extract_context_sentences(
            r.get("content_text") or "",
            max_sentences=6
        )
        ctx_hl = [highlight_terms_html(s) for s in ctx_plain]
    except Exception:
        ctx_plain = []
        ctx_hl = []

    if r.get("content_text_fr"):
        try:
            ctx_plain_fr = extract_context_sentences(
                r.get("content_text_fr") or "",
                max_sentences=6
            )
            ctx_hl_fr = [highlight_terms_html(s) for s in ctx_plain_fr]
        except Exception:
            ctx_plain_fr = []
            ctx_hl_fr = []

    content_text_hl = highlight_terms_html(r.get("content_text") or "")
    snippet_hl = highlight_terms_html(r.get("snippet") or "")
    content_text_fr_hl = highlight_terms_html(r.get("content_text_fr") or "")
    snippet_fr_hl = highlight_terms_html(r.get("snippet_fr") or "")

    with engine.begin() as conn:
        with_countries = countries.countries_ready(conn)
        article_countries = countries.countries_for(conn, [article_id]).get(article_id, [])

    return render_template(
        "article.html",
        r=r,
        is_tamazight=TAMAZIGHT in (r.get("language"), r.get("lang_detected")),
        with_countries=with_countries,
        article_countries=article_countries,
        country_names=countries.names(),
        basis_labels=countries.BASIS_LABELS,
        online_url=online_url,
        ctx_plain=ctx_plain,
        ctx_hl=ctx_hl,
        ctx_plain_fr=ctx_plain_fr,
        ctx_hl_fr=ctx_hl_fr,
        published_display=published_display,
        sk_context_found=len(ctx_hl) > 0,
        content_text_hl=content_text_hl,
        snippet_hl=snippet_hl,
        content_text_fr_hl=content_text_fr_hl,
        snippet_fr_hl=snippet_fr_hl,
        possible_duplicates=_possible_duplicates(article_id),
        dup_reason_labels=__import__("source_relink").DUP_REASON_LABELS,
    )


@app.post("/article/<int:article_id>/countries")
@power_required
def article_set_countries(article_id: int):
    """Ručné krajiny článku; bez výberu sa krajina znova určí automaticky."""
    with get_db_engine().begin() as conn:
        if not countries.countries_ready(conn):
            flash("Najprv spusti migráciu 006_countries.sql.", "warn")
            return redirect(url_for("article_detail", article_id=article_id))
        if not conn.execute(text("SELECT 1 FROM articles WHERE id = :id"), {"id": article_id}).fetchone():
            abort(404)
        manual = request.form.getlist("countries")
        found = countries.set_manual(conn, article_id, manual)
    logger.info("Article countries: id=%s, %s (%s)", article_id, found, "manual" if manual else "auto")
    flash("Krajina uložená: " + (", ".join(countries.names()[c] for c in found) or "nezaradené")
          + ("" if manual else " (určená automaticky)"), "ok")
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/label")
@power_required
def article_label(article_id: int):
    relevance_raw = request.form.get("relevance", "null")
    note = (request.form.get("note") or "").strip()[:255]

    if relevance_raw == "null":
        relevance = None
    elif relevance_raw in ("0", "1"):
        relevance = int(relevance_raw)
    else:
        abort(400)

    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles
            SET relevance = :relevance,
                relevance_note = :note
            WHERE id = :id
        """), {"relevance": relevance, "note": note if note else None, "id": article_id})

    logger.info("Article labeled: id=%s, relevance=%s, note=%r", article_id, relevance_raw, note)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/exclude_domain")
@power_required
def article_exclude_domain(article_id: int):
    note = (request.form.get("note") or "").strip()[:255]  # voliteľné: dôvod

    engine = get_db_engine()
    with engine.begin() as conn:
        r = conn.execute(text("""
            SELECT source_id
            FROM articles
            WHERE id = :id
        """), {"id": article_id}).scalar()

        if not r:
            abort(404)

        conn.execute(text("""
            UPDATE sources
            SET is_avoided = 1
            WHERE id = :sid
        """), {"sid": r})

        if note:
            # nastav dôvod len ak prázdny
            conn.execute(text("""
                UPDATE sources
                SET notes = :note
                WHERE id = :sid AND (notes IS NULL OR TRIM(notes) = '')
            """), {"note": note, "sid": r})

    logger.info("Source muted from article: article_id=%s, source_id=%s", article_id, r)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/unexclude_domain")
@power_required
def article_unexclude_domain(article_id: int):
    engine = get_db_engine()
    with engine.begin() as conn:
        sid = conn.execute(text("""
            SELECT source_id FROM articles WHERE id=:id
        """), {"id": article_id}).scalar()
        if not sid:
            abort(404)

        conn.execute(text("""
            UPDATE sources SET is_avoided = 0 WHERE id = :sid
        """), {"sid": sid})

    logger.info("Source unmuted from article: article_id=%s, source_id=%s", article_id, sid)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/fetch")
@user_required
def fetch_extract_article(article_id: int):
    # ručná akcia: duplikáty sa nemažú, len sa zobrazí upozornenie
    code, out = run_script([PYTHON_BIN, "refetch_article.py", "--article-id", str(article_id), "--keep-duplicates"])
    if code == 0:
        logger.info("Article fetch OK: id=%s", article_id)
        flash("Fetch & extract OK.", "success")
        _flash_possible_duplicates(article_id)
    else:
        logger.error("Article fetch failed: id=%s\n%s", article_id, out)
        flash("Fetch & extract FAIL — pozri log.", "error")

    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/translate")
@user_required
def article_translate(article_id: int):
    engine = get_db_engine()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT content_text, snippet, title, content_text_fr, snippet_fr, title_fr, language, lang_detected"
                 " FROM articles WHERE id = :id"),
            {"id": article_id}
        ).fetchone()

    if not row or not row[0]:
        flash("Článok nemá extrahovaný text — preklad nie je možný.", "warn")
        return redirect(url_for("article_detail", article_id=article_id))
    source = TAMAZIGHT if TAMAZIGHT in (row[6], row[7]) else "ar"

    api_key = settings.deepl_api_key

    texts, keys = [], []
    if not row[3]:  # content_text_fr
        texts.append(row[0]); keys.append("content_text_fr")
    if not row[4] and needs_translation(row[1], source):  # snippet_fr
        texts.append(row[1]); keys.append("snippet_fr")
    if not row[5] and needs_translation(row[2], source):  # title_fr
        texts.append(row[2]); keys.append("title_fr")

    if not texts:
        flash("Všetky polia sú už preložené.", "ok")
        return redirect(url_for("article_detail", article_id=article_id))

    try:
        from translate import translate_fields
        updates = translate_fields(texts, keys, source, api_key)
        updates["id"] = article_id
    except Exception as e:
        logger.error("Translation failed: id=%s, error=%s", article_id, e)
        flash(f"Preklad zlyhal: {e}", "bad")
        return redirect(url_for("article_detail", article_id=article_id))

    set_clause = ", ".join(f"{k} = :{k}" for k in keys)
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE articles SET {set_clause} WHERE id = :id"), updates)

    logger.info("Article translated %s→FR: id=%s", source.upper(), article_id)
    if source == TAMAZIGHT:
        flash("Orientačný preklad z tamazight uložený (AI so slovníkom) — mená a fakty over v origináli.", "ok")
        return redirect(url_for("article_detail", article_id=article_id))
    from translate import get_deepl_usage, get_translator_backend
    backend = get_translator_backend()
    usage = get_deepl_usage(api_key) if backend == "deepl" else None
    if usage:
        from datetime import date
        today = date.today()
        reset_day = 6
        if today.day < reset_day:
            reset_date = today.replace(day=reset_day)
        else:
            next_month = today.replace(day=1).replace(month=today.month % 12 + 1) if today.month < 12 else today.replace(year=today.year + 1, month=1, day=1)
            reset_date = next_month.replace(day=reset_day)
        remaining = usage["limit"] - usage["used"]
        flash(f"Preklad AR→FR uložený. DeepL: minuté {usage['used']:,} / zostatok {remaining:,} / limit {usage['limit']:,} znakov. Obnova: {reset_date.strftime('%-d.%-m.%Y')}.", "ok")
    else:
        flash(f"Preklad AR→FR uložený (backend: {backend}).", "ok")
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/article/<int:article_id>/delete_translation")
@user_required
def article_delete_translation(article_id: int):
    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE articles SET content_text_fr = NULL, snippet_fr = NULL, title_fr = NULL WHERE id = :id"),
            {"id": article_id},
        )
    logger.info("Translation deleted: id=%s", article_id)
    flash("Preklad zmazaný (content_text_fr, snippet_fr, title_fr).", "ok")
    return redirect(url_for("article_detail", article_id=article_id))


def _possible_duplicates(article_id: int) -> list[dict]:
    from source_relink import find_possible_duplicates
    try:
        with get_db_engine().connect() as conn:
            return find_possible_duplicates(conn, article_id)
    except Exception:
        logger.exception("Kontrola možných duplikátov zlyhala: id=%s", article_id)
        return []


def _flash_possible_duplicates(article_id: int) -> None:
    """Po ručnom fetchi / vložení textu upozorní na možné duplikáty (nič nemaže)."""
    from source_relink import format_duplicates_flash
    msg = format_duplicates_flash(_possible_duplicates(article_id))
    if msg:
        flash(msg, "warn")


@app.post("/article/<int:article_id>/set_content")
@power_required
def article_set_content(article_id: int):
    content = (request.form.get("content_text") or "").strip()
    if not content:
        flash("Obsah je prázdny — nič neuložené.", "warn")
        return redirect(url_for("article_detail", article_id=article_id))

    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE articles
            SET content_text   = :content,
                content_hash   = SHA2(:content, 256),
                extraction_ok  = 1,
                fetch_error    = NULL,
                fetched_at     = NOW()
            WHERE id = :id
        """), {"content": content, "id": article_id})
        countries.assign_many(conn, [article_id])

    logger.info("Article content set manually: id=%s, chars=%s", article_id, len(content))
    flash("Obsah uložený.", "ok")
    _flash_possible_duplicates(article_id)
    return redirect(url_for("article_detail", article_id=article_id))


@app.post("/bulk/restore")
@power_required
def bulk_restore():
    ids_int = get_selected_article_ids()
    if not ids_int:
        logger.warning("bulk_restore called with no articles selected")
        return redirect(url_for("browse", **browse_q_from_request()))

    engine = get_db_engine()
    with engine.begin() as conn:
        q = text("UPDATE articles SET deleted_at = NULL WHERE id IN :ids")
        conn.execute(q, {"ids": tuple(ids_int)})

    logger.info("bulk_restore: %d articles restored", len(ids_int))
    return redirect(url_for("browse", **browse_q_from_request()))


@app.get("/search")
@power_required
def search_page():
    lb = latest_bundle_path()
    return render_template("search.html", latest_bundle=lb)

def _bundle_articles(bundle_path: str | None) -> list[dict]:
    """Extrahuje všetky news_results z bundle JSON."""
    if not bundle_path:
        return []
    try:
        import json as _json
        data = _json.loads(Path(bundle_path).read_text(encoding="utf-8"))
        arts = []
        for resp in (data.get("responses_clean") or {}).values():
            if resp:
                arts.extend(resp.get("news_results") or [])
        return arts
    except Exception as e:
        logger.warning("_bundle_articles error: %s", e)
        return []


@app.post("/search/run")
@power_required
def search_run():
    cmd = [PYTHON_BIN, "search_flow_news.py"]
    hl = request.form.get("hl", "").strip()
    gl = request.form.get("gl", "").strip()
    num = request.form.get("num", "").strip()
    when = request.form.get("when", "").strip()
    if hl:
        cmd += ["--hl", hl]
    if gl:
        cmd += ["--gl", gl]
    if num:
        cmd += ["--num", num]
    if when:
        cmd += ["--when", when]
    if request.form.get("only_dz") == "1":
        cmd.append("--only-dz")
    code, out = run_script(cmd)
    lb = latest_bundle_path()
    if code == 0:
        logger.info("search_run OK: exit_code=%s, bundle=%s", code, lb)
        arts = _bundle_articles(lb)
        flash(f"OK: vyhľadávanie dokončené. Nájdených článkov: {len(arts)}", "ok")
    else:
        logger.error("search_run FAILED: exit_code=%s\n%s", code, out)
        arts = []
        flash("CHYBA: vyhľadávanie zlyhalo (pozri log).", "bad")
    return render_template("search.html", latest_bundle=lb, last_log=out, last_rc=code, bundle_articles=arts)


@app.post("/search/mfa-run")
@power_required
def search_mfa_run():
    when = request.form.get("when", "").strip() or "30d"
    site = "others" if request.form.get("site") == "others" else "dz"
    script = "search_mfa_sites.py" if site == "others" else "search_mfa_gov.py"
    code, out = run_script([PYTHON_BIN, script, "--when", when])
    lb = latest_bundle_path()
    mfa_articles = []
    if code == 0:
        mfa_articles = _bundle_articles(lb)
        flash(f"OK: MFA prehľadávanie dokončené. Nájdených: {len(mfa_articles)}", "ok")
    else:
        flash("CHYBA: MFA prehľadávanie zlyhalo (pozri log).", "bad")
    return render_template("search.html", latest_bundle=lb, last_log=out, last_rc=code,
                           mfa_articles=mfa_articles, mfa_when=when, mfa_site=site)


def _run_db_stats() -> dict[str, dict]:
    """Štatistiky ingestov podľa runs.bundle_filename ('run_XXX/news_bundle.json').

    ingests / last_ingest — koľkokrát a kedy naposledy bol bundle ingestovaný
    linked     — článkov prepojených s runom (run_articles)
    new        — články, ktoré do DB prvýkrát pridal tento bundle (najstarší run článku patrí jemu)
    extracted / errors / pending — aktívne články s textom / s chybou fetchu / ešte nestiahnuté
    removed    — soft-deleted (bez SK kontextu, duplikát, šport, ručne)
    """
    try:
        with get_db_engine().connect() as conn:
            rows = conn.execute(text(r"""
                SELECT r.bundle_filename AS bf,
                       COUNT(DISTINCT r.id) AS ingests,
                       MAX(r.started_at) AS last_ingest,
                       COUNT(DISTINCT a.id) AS linked,
                       COUNT(DISTINCT CASE WHEN f.first_run = ra.run_id THEN a.id END) AS new,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NULL AND a.content_text IS NOT NULL
                                           THEN a.id END) AS extracted,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NULL AND a.content_text IS NULL
                                            AND a.fetch_error IS NOT NULL THEN a.id END) AS errors,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NULL AND a.content_text IS NULL
                                            AND a.fetch_error IS NULL THEN a.id END) AS pending,
                       COUNT(DISTINCT CASE WHEN a.deleted_at IS NOT NULL THEN a.id END) AS removed
                FROM runs r
                LEFT JOIN run_articles ra ON ra.run_id = r.id
                LEFT JOIN articles a ON a.id = ra.article_id
                LEFT JOIN (SELECT article_id, MIN(run_id) AS first_run
                           FROM run_articles GROUP BY article_id) f ON f.article_id = a.id
                WHERE r.bundle_filename LIKE '%/%'
                GROUP BY r.bundle_filename
            """)).mappings().fetchall()
    except Exception:
        logger.exception("Process: štatistiky runov z DB sa nepodarilo načítať")
        return {}
    return {row["bf"]: dict(row) for row in rows}


def _list_runs() -> list[dict]:
    """Vráti zoznam runov zoradených od najnovšieho, so štatistikou ingestu z DB (entry["db"], None = neingestovaný)."""
    import json as _json
    db_stats = _run_db_stats()
    runs = []
    for run_dir in sorted(paths.runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        bundle = run_dir / "news_bundle.json"
        if not bundle.exists():
            continue
        entry = {"run_id": run_dir.name, "bundle_path": str(bundle), "articles": 0, "timestamp": "", "hl": "", "gl": "",
                 "db": db_stats.get(f"{run_dir.name}/{bundle.name}")}
        try:
            data = _json.loads(bundle.read_text(encoding="utf-8"))
            rc = data.get("responses_clean") or {}
            entry["articles"] = sum(len((v or {}).get("news_results") or []) for v in rc.values())
            run_meta = data.get("run") or {}
            entry["timestamp"] = run_meta.get("timestamp", "")
            entry["hl"] = run_meta.get("hl", "")
            entry["gl"] = run_meta.get("gl", "")
        except Exception:
            pass
        runs.append(entry)
    return runs


@app.get("/process")
@power_required
def process_page():
    return render_template("process.html", runs=_list_runs(), latest_bundle=latest_bundle_path())


@app.post("/process/ingest_latest")
@power_required
def process_ingest_latest():
    lb = request.form.get("bundle_path") or latest_bundle_path()
    if not lb:
        logger.warning("process_ingest_latest: no bundle file found")
        flash("Nenašiel som žiadny bundle.", "bad")
        return redirect(url_for("process_page"))

    logger.info("process_ingest_latest started: bundle=%s", lb)
    code, out = run_script([PYTHON_BIN, "ingest_to_dz_news_reworked.py", lb])
    summary = _parse_ingest_summary(out)
    if code == 0:
        logger.info("process_ingest_latest OK: exit_code=%s, bundle=%s", code, lb)
        flash("OK: ingest hotový.", "ok")
    else:
        logger.error("process_ingest_latest FAILED: exit_code=%s\n%s", code, out)
        flash("CHYBA: ingest zlyhal (pozri log).", "bad")

    return render_template("process.html", runs=_list_runs(), latest_bundle=latest_bundle_path(),
                           last_log=out, last_rc=code, ingested_bundle=lb,
                           last_summary=summary, last_op="ingest")


@app.post("/process/extract_bulk")
@power_required
def process_extract_bulk():
    limit = request.form.get("limit", "50").strip() or "50"
    job_id = uuid.uuid4().hex[:12]
    logger.info("process_extract_bulk started: limit=%s, job=%s", limit, job_id)
    t = threading.Thread(
        target=_run_bg,
        args=(job_id, [PYTHON_BIN, "extract_bulk.py", "--limit", limit]),
        daemon=True,
    )
    t.start()
    return render_template("process.html", runs=_list_runs(), latest_bundle=latest_bundle_path(),
                           last_op="extract", extract_job_id=job_id)


@app.get("/process/job/<job_id>")
@power_required
def job_status(job_id: str):
    from flask import jsonify
    job = _job_status(job_id)
    if job["status"] == "done":
        job["summary"] = _parse_extract_summary(job.get("out", ""))
    return jsonify(job)


ERRORS_LIMIT = 300


@app.get("/errors")
@power_required
def errors_page():
    days = int(request.args.get("days", 0))
    engine = get_db_engine()

    date_filter = "AND a.last_seen_at >= (NOW() - INTERVAL :days DAY)" if days > 0 else ""
    params = {"days": days} if days > 0 else {}

    with engine.begin() as conn:
        rows = conn.execute(text(f"""
            SELECT a.id, a.title, s.domain,
                   COALESCE(DATE_FORMAT(a.published_at_real, '%Y-%m-%d %H:%i'), a.published_at_text) AS published,
                   a.fetch_error, a.http_status, a.last_seen_at
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            WHERE a.deleted_at IS NULL
              {date_filter}
              AND (a.fetch_error IS NOT NULL AND TRIM(a.fetch_error) <> '')
            ORDER BY a.last_seen_at DESC
            LIMIT {ERRORS_LIMIT}
        """), params).mappings().all()

    return render_template("errors.html", rows=rows, days=days, limit=ERRORS_LIMIT,
                           error_label=error_label, error_hint=error_hint)



@app.get("/sources")
@admin_required
def sources_page():
    q = (request.args.get("q") or "").strip().lower()
    days = int(request.args.get("days", 30))
    only_avoided = (request.args.get("only_avoided", "0") == "1")
    cutoff = datetime.now() - timedelta(days=days)

    where = ["1=1"]
    params = {"cutoff": cutoff}

    if only_avoided:
        where.append("s.is_avoided = 1")

    if q:
        where.append("LOWER(s.domain) LIKE :q")
        params["q"] = f"%{q}%"

    sql = f"""
        SELECT
            s.id,
            s.domain,
            COALESCE(s.notes, '') AS notes,
            COALESCE(s.is_avoided, 0) AS is_avoided,

            COUNT(a.id) AS total_articles,
            SUM(CASE WHEN a.deleted_at IS NULL THEN 1 ELSE 0 END) AS visible_if_unmuted,
            SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS soft_deleted,
            MAX(a.last_seen_at) AS last_seen
        FROM sources s
        LEFT JOIN articles a
               ON a.source_id = s.id
              AND a.last_seen_at >= :cutoff
        WHERE {" AND ".join(where)}
        GROUP BY s.id, s.domain, s.notes, s.is_avoided
        ORDER BY s.is_avoided DESC, visible_if_unmuted DESC, total_articles DESC, s.domain ASC
    """

    engine = get_db_engine()
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).mappings().all()

        with_countries = countries.countries_ready(conn)
        manual_country = dict(conn.execute(text(
            "SELECT id, country FROM sources WHERE country IS NOT NULL")).fetchall()) if with_countries else {}

    enriched = []
    for r in rows:
        saved = int(r["visible_if_unmuted"] or 0) if int(r["is_avoided"] or 0) == 1 else 0
        # Pozn.: "ušetrené" má význam najmä pri mute doménach; pri nemute dáme 0 (aby to nemiatlo).
        enriched.append({
            "id": r["id"],
            "domain": r["domain"],
            "notes": r["notes"],
            "is_avoided": int(r["is_avoided"] or 0),
            "country": manual_country.get(r["id"]),
            "country_auto": countries.home_country(r["domain"]),
            "total_articles": int(r["total_articles"] or 0),
            "soft_deleted": int(r["soft_deleted"] or 0),
            "saved": saved,
            "last_seen": r["last_seen"],
        })

    return render_template(
        "sources.html",
        rows=enriched,
        q=q,
        days=days,
        only_avoided=only_avoided,
        with_countries=with_countries,
        country_names=countries.names(),
    )


@app.post("/source/create")
@admin_required
def source_create():
    domain_in = request.form.get("domain", "")
    note = (request.form.get("note") or "").strip()

    domain = normalize_domain(domain_in)
    if not domain:
        flash("Chýba doména.", "warn")
        return redirect("/sources")

    engine = get_db_engine()
    with engine.begin() as conn:
        # upsert-like správanie: ak existuje, len update note (ak zadané)
        existing = conn.execute(
            text("SELECT id FROM sources WHERE LOWER(domain) = :d"),
            {"d": domain}
        ).scalar()

        if existing:
            if note:
                conn.execute(
                    text("UPDATE sources SET notes = :n WHERE id = :id"),
                    {"n": note, "id": existing}
                )
            logger.warning("source_create: domain already exists: %s", domain)
            flash(f"Doména už existuje: {domain}", "warn")
        else:
            conn.execute(
                text("""
                    INSERT INTO sources (domain, notes, is_avoided)
                    VALUES (:d, :n, 0)
                """),
                {"d": domain, "n": note}
            )
            logger.info("source_create: new source added: %s", domain)
            flash(f"Pridané: {domain}", "ok")

    return redirect("/sources")


@app.post("/source/note/<int:source_id>")
@admin_required
def source_note(source_id: int):
    note = (request.form.get("note") or "").strip()

    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE sources SET notes = :n WHERE id = :id"),
            {"n": note if note else None, "id": source_id}
        )

    logger.info("Source note updated: id=%s, note=%r", source_id, note)
    flash("Poznámka uložená.", "ok")
    # vráť sa tam, kde bol user (ak posielal zo /sources alebo /stats)
    return redirect(request.referrer or "/sources")


@app.post("/source/country/<int:source_id>")
@admin_required
def source_country(source_id: int):
    """Krajina média (prázdne = automaticky podľa domény); prepočíta krajinu jeho článkov."""
    code = request.form.get("country", "").strip() or None
    if code is not None and code not in countries.codes():
        abort(400)
    with get_db_engine().begin() as conn:
        if not countries.countries_ready(conn):
            flash("Najprv spusti migráciu 006_countries.sql.", "warn")
            return redirect("/sources")
        n = countries.set_source_country(conn, source_id, code)
    logger.info("Source country: id=%s, %s, prepočítaných článkov %s", source_id, code, n)
    flash(f"Krajina zdroja uložená, prepočítaných článkov: {n}", "ok")
    return redirect(request.referrer or "/sources")


@app.post("/source/avoid/<int:source_id>")
@admin_required
def source_avoid(source_id: int):
    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE sources SET is_avoided = 1 WHERE id = :id"),
            {"id": source_id}
        )
    logger.info("Source muted: id=%s", source_id)
    flash("Doména umlčaná (mute).", "ok")
    return redirect(request.referrer or "/sources")


@app.post("/source/unavoid/<int:source_id>")
@admin_required
def source_unavoid(source_id: int):
    engine = get_db_engine()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE sources SET is_avoided = 0 WHERE id = :id"),
            {"id": source_id}
        )
    logger.info("Source unmuted: id=%s", source_id)
    flash("Doména od-umlčaná (unmute).", "ok")
    return redirect(request.referrer or "/sources")


_VALID_ROLES = ("user", "power", "admin")


@app.get("/users")
@admin_required
def users_page():
    engine = get_db_engine()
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
    with get_db_engine().begin() as conn:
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
    with get_db_engine().begin() as conn:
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
        with get_db_engine().begin() as conn:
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
    with get_db_engine().begin() as conn:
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
    engine = get_db_engine()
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
    engine = get_db_engine()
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

    engine = get_db_engine()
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
    engine = get_db_engine()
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
    engine = get_db_engine()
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


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        engine = get_db_engine()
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
        with get_db_engine().begin() as conn:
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
        engine = get_db_engine()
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
        with get_db_engine().connect() as conn:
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
    with get_db_engine().begin() as conn:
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


# ---------------------------------------------------------------------------
# Admin – Queries
# ---------------------------------------------------------------------------

_VALID_QTYPES = ("q1", "q2", "q3")


def _read_queries() -> dict:
    try:
        return json.loads(paths.queries_path.read_text(encoding="utf-8"))
    except Exception:
        return {"active": {"q1": "default", "q2": "default", "q3": "default"},
                "q1_presets": [], "q2_presets": [], "q3_presets": []}


def _write_queries(data: dict):
    paths.queries_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _compute_default_queries() -> dict:
    """Vráti dynamicky zostavené default query stringy (rovnaká logika ako search_flow_news)."""
    sk = settings.search_terms.get("slovakia", [])
    dz = settings.search_terms.get("algeria", [])
    from search_flow_news import build_query, build_query_preferred
    sk_part = "(" + " OR ".join(sk) + ")" if sk else ""
    dz_part = "(" + " OR ".join(f'"{t}"' if " " in t else t for t in dz) + ")" if dz else ""
    return {
        "q1": build_query_preferred(settings.preferred_domains) if settings.preferred_domains else "",
        "q2": build_query(sk) if sk else "",
        "q3": f"{sk_part} {dz_part}".strip(),
    }


@app.get("/admin/queries")
@admin_required
def queries_page():
    data = _read_queries()
    defaults = _compute_default_queries()
    return render_template("admin_queries.html", data=data, defaults=defaults)


@app.post("/admin/queries/activate")
@admin_required
def queries_activate():
    qtype = request.form.get("qtype", "").strip()
    preset_id = request.form.get("preset_id", "").strip()
    if qtype not in _VALID_QTYPES or not preset_id:
        flash("Neplatný vstup.", "bad")
        return redirect(url_for("queries_page"))
    data = _read_queries()
    ids = [p["id"] for p in data.get(f"{qtype}_presets", [])]
    if preset_id not in ids:
        flash("Preset neexistuje.", "bad")
        return redirect(url_for("queries_page"))
    data["active"][qtype] = preset_id
    _write_queries(data)
    flash(f"{qtype.upper()} → aktivovaný preset: {preset_id}", "ok")
    return redirect(url_for("queries_page"))


@app.post("/admin/queries/save")
@admin_required
def queries_save():
    qtype = request.form.get("qtype", "").strip()
    label = request.form.get("label", "").strip()
    query = request.form.get("query", "").strip()
    preset_id = request.form.get("preset_id", "").strip()  # prázdne = nový
    if qtype not in _VALID_QTYPES or not label or not query:
        flash("Vyplň label aj query.", "bad")
        return redirect(url_for("queries_page"))
    data = _read_queries()
    presets = data.setdefault(f"{qtype}_presets", [])
    if preset_id and preset_id != "default":
        # update existujúceho
        for p in presets:
            if p["id"] == preset_id:
                p["label"] = label
                p["query"] = query
                flash(f"Preset '{label}' aktualizovaný.", "ok")
                break
        else:
            flash("Preset nenájdený.", "bad")
            return redirect(url_for("queries_page"))
    else:
        # nový preset
        new_id = re.sub(r"[^a-z0-9_]", "_", label.lower())[:40]
        # ak id koliduje, pridaj suffix
        existing_ids = {p["id"] for p in presets}
        base_id = new_id
        i = 2
        while new_id in existing_ids:
            new_id = f"{base_id}_{i}"
            i += 1
        presets.append({"id": new_id, "label": label, "query": query})
        flash(f"Nový preset '{label}' uložený.", "ok")
    _write_queries(data)
    return redirect(url_for("queries_page"))


@app.post("/admin/queries/delete")
@admin_required
def queries_delete():
    qtype = request.form.get("qtype", "").strip()
    preset_id = request.form.get("preset_id", "").strip()
    if qtype not in _VALID_QTYPES or not preset_id or preset_id == "default":
        flash("Default preset nie je možné odstrániť.", "warn")
        return redirect(url_for("queries_page"))
    data = _read_queries()
    presets = data.get(f"{qtype}_presets", [])
    data[f"{qtype}_presets"] = [p for p in presets if p["id"] != preset_id]
    if data["active"].get(qtype) == preset_id:
        data["active"][qtype] = "default"
    _write_queries(data)
    flash(f"Preset '{preset_id}' odstránený.", "ok")
    return redirect(url_for("queries_page"))


# ---------------------------------------------------------------------------
# Admin – Search terms
# ---------------------------------------------------------------------------

_VALID_GROUPS = ("slovakia", "algeria")


def _reload_search_terms():
    """Prepíše SLOVAK_TERMS a TERM_RE po zmene search_terms.json."""
    global SLOVAK_TERMS, TERM_RE
    _config_mod._CACHED = None
    new_settings = get_settings(force_reload=True)
    SLOVAK_TERMS = slovak_context_terms(new_settings.search_terms.get("slovakia"))
    if SLOVAK_TERMS:
        TERM_RE = re.compile(
            r"(" + "|".join(re.escape(t) for t in SLOVAK_TERMS) + r")",
            re.IGNORECASE,
        )
    else:
        TERM_RE = re.compile(r"(?!)")


def _read_search_terms() -> dict:
    try:
        return json.loads(paths.search_terms_path.read_text(encoding="utf-8"))
    except Exception:
        return {"slovakia": [], "algeria": []}


def _write_search_terms(data: dict):
    paths.search_terms_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


@app.get("/admin/search-terms")
@admin_required
def search_terms_page():
    data = _read_search_terms()
    sk_terms = data.get("slovakia", [])
    dz_terms = data.get("algeria", [])
    # Query preview
    sk_q = " OR ".join(sk_terms) if sk_terms else "—"
    dz_q = " OR ".join(dz_terms) if dz_terms else "—"
    return render_template(
        "admin_search_terms.html",
        sk_terms=sk_terms,
        dz_terms=dz_terms,
        sk_q=sk_q,
        dz_q=dz_q,
    )


@app.post("/admin/search-terms/add")
@admin_required
def search_terms_add():
    group = request.form.get("group", "").strip()
    term = request.form.get("term", "").strip()
    if group not in _VALID_GROUPS or not term:
        flash("Neplatný vstup.", "bad")
        return redirect(url_for("search_terms_page"))
    data = _read_search_terms()
    lst = data.setdefault(group, [])
    if term not in lst:
        lst.append(term)
        _write_search_terms(data)
        _reload_search_terms()
        flash(f"Pridaný termín: {term}", "ok")
    else:
        flash("Termín už existuje.", "warn")
    return redirect(url_for("search_terms_page"))


@app.post("/admin/search-terms/delete")
@admin_required
def search_terms_delete():
    group = request.form.get("group", "").strip()
    term = request.form.get("term", "").strip()
    if group not in _VALID_GROUPS or not term:
        flash("Neplatný vstup.", "bad")
        return redirect(url_for("search_terms_page"))
    data = _read_search_terms()
    lst = data.get(group, [])
    if term in lst:
        lst.remove(term)
        _write_search_terms(data)
        _reload_search_terms()
        flash(f"Odstránený termín: {term}", "ok")
    return redirect(url_for("search_terms_page"))


# ---------------------------------------------------------------------------
# Admin – Maintenance
# ---------------------------------------------------------------------------

@app.get("/admin/maintenance")
@admin_required
def maintenance_page():
    from fix_serp_dates import fix_relative_dates
    from config.config import get_db_engine
    from translate import (
        translator_url, TRANSLATOR_BACKEND,
        get_deepl_usage, get_local_status,
        get_translator_backend_with_source,
    )
    stats = fix_relative_dates(apply=False, engine=get_db_engine())

    tr_backend, tr_source = get_translator_backend_with_source()
    tr_info: dict = {"backend": tr_backend, "source": tr_source, "env_backend": TRANSLATOR_BACKEND}
    if tr_backend == "local":
        tr_info["local"] = get_local_status()
        tr_info["url"] = translator_url() or "(TRANSLATOR_URL nie je nastavený)"
    elif tr_backend == "azure":
        tr_info["azure_region"] = os.getenv("AZURE_TRANSLATOR_REGION", "westeurope")
    elif tr_backend == "nvidia":
        from translate import nvidia_translate_model
        tr_info["nvidia_model"] = nvidia_translate_model()
        tr_info["nvidia_key"] = bool(os.getenv("NVIDIA_API_KEY", "").strip())
    if settings.deepl_api_key:
        tr_info["deepl"] = get_deepl_usage(settings.deepl_api_key)

    return render_template("admin_maintenance.html", stats=stats, tr=tr_info)


@app.post("/admin/maintenance/set-translator")
@admin_required
def maintenance_set_translator():
    from translate import set_translator_backend
    backend = request.form.get("backend", "").strip().lower()
    try:
        set_translator_backend(backend)
        flash(f"Prekladač zmenený na: {backend} (uložené cez UI)", "ok")
    except ValueError as e:
        flash(str(e), "bad")
    return redirect(url_for("maintenance_page"))


@app.post("/admin/maintenance/reset-translator")
@admin_required
def maintenance_reset_translator():
    from translate import _BACKEND_FILE
    try:
        _BACKEND_FILE.unlink(missing_ok=True)
        from translate import TRANSLATOR_BACKEND
        flash(f"UI override zmazaný — aktívny backend z .env: {TRANSLATOR_BACKEND}", "ok")
    except Exception as e:
        flash(str(e), "bad")
    return redirect(url_for("maintenance_page"))


@app.post("/admin/maintenance/fix-dates")
@admin_required
def maintenance_fix_dates():
    from fix_serp_dates import fix_relative_dates
    from config.config import get_db_engine
    stats = fix_relative_dates(apply=True, engine=get_db_engine())
    flash(f"Opravených záznamov: {stats['updated']} z {stats['to_fix']}", "ok")
    return redirect(url_for("maintenance_page"))


@app.get("/admin/maintenance/backup")
@admin_required
def maintenance_backup():
    s = get_settings()
    env = {**os.environ, "MYSQL_PWD": s.db_pass}
    cmd = [
        "mysqldump",
        "-u", s.db_user,
        "-h", s.db_host,
        f"--port={s.db_port}",
        "--no-tablespaces",
        "--single-transaction",
        "--routines",
        "--triggers",
        s.db_name,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, env=env, timeout=120)
    except FileNotFoundError:
        flash("mysqldump nie je dostupný na serveri.", "bad")
        return redirect(url_for("maintenance_page"))
    except subprocess.TimeoutExpired:
        flash("mysqldump vypršal časový limit (120s).", "bad")
        return redirect(url_for("maintenance_page"))

    if result.returncode != 0:
        err = result.stderr.decode(errors="replace")[:300]
        flash(f"mysqldump zlyhalo: {err}", "bad")
        return redirect(url_for("maintenance_page"))

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"dz_news_backup_{ts}.sql"
    mem = io.BytesIO(result.stdout)
    return send_file(mem, as_attachment=True, download_name=filename, mimetype="application/sql")


@app.post("/admin/maintenance/restore")
@admin_required
def maintenance_restore():
    f = request.files.get("backup_file")
    if not f or not f.filename:
        flash("Žiadny súbor nebol nahraný.", "bad")
        return redirect(url_for("maintenance_page"))
    if not f.filename.endswith(".sql"):
        flash("Nahraj .sql súbor.", "bad")
        return redirect(url_for("maintenance_page"))

    s = get_settings()
    env = {**os.environ, "MYSQL_PWD": s.db_pass}
    base_cmd = ["mysql", "-u", s.db_user, "-h", s.db_host, f"--port={s.db_port}"]

    # 1. Ensure schema exists (CREATE IF NOT EXISTS)
    init_sql = Path(__file__).parent / "migrations" / "000_init_schema.sql"
    if init_sql.exists():
        try:
            r = subprocess.run(
                base_cmd,
                input=init_sql.read_bytes(),
                capture_output=True, env=env, timeout=30,
            )
            if r.returncode != 0:
                err = r.stderr.decode(errors="replace")[:300]
                flash(f"Inicializácia schémy zlyhala: {err}", "bad")
                return redirect(url_for("maintenance_page"))
        except subprocess.TimeoutExpired:
            flash("Inicializácia schémy vypršala.", "bad")
            return redirect(url_for("maintenance_page"))

    # 2. Apply uploaded dump
    dump_bytes = f.read()
    try:
        r = subprocess.run(
            base_cmd + [s.db_name],
            input=dump_bytes,
            capture_output=True, env=env, timeout=300,
        )
    except subprocess.TimeoutExpired:
        flash("Obnova vypršala časový limit (300s).", "bad")
        return redirect(url_for("maintenance_page"))

    if r.returncode != 0:
        err = r.stderr.decode(errors="replace")[:300]
        flash(f"Obnova zlyhala: {err}", "bad")
        return redirect(url_for("maintenance_page"))

    flash("Záloha bola úspešne obnovená.", "ok")
    return redirect(url_for("maintenance_page"))


if __name__ == "__main__":
    port = settings.flask_port
    app.run(host="127.0.0.1", port=port, debug=True)
