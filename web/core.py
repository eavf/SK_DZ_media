"""Základ webovej aplikácie: objekt Flask, nastavenia, logovanie a pripojenie k DB.

Ostatné moduly balíka volajú core.get_db_engine() cez modul (nie importovaný názov), aby ho testy mohli nahradiť na
jednom mieste.
"""
from __future__ import annotations

import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from config.config import get_db_engine, init_context, require  # noqa: F401  (get_db_engine volajú ostatné moduly)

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


# meno „app“ a koreň projektu: šablóny a static/ sú vedľa app.py, nie v balíku web/
app = Flask("app", root_path=str(Path(__file__).resolve().parent.parent))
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
