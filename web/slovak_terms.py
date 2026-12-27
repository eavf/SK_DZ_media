"""Slovenské výrazy v texte: vety s kontextom a zvýraznenie.

SLOVAK_TERMS a TERM_RE sa po zmene search_terms.json prepíšu (refresh_terms), iné moduly ich preto čítajú
ako slovak_terms.SLOVAK_TERMS, nie cez „from … import“.
"""
from __future__ import annotations

import json
import re
import threading

from config.config import get_settings
from text_filters import slovak_context_terms
from web.core import app, logger, paths, settings


def _term_re(terms: list[str]) -> re.Pattern:
    return re.compile(r"(" + "|".join(re.escape(t) for t in terms) + r")", re.IGNORECASE)


SLOVAK_TERMS = slovak_context_terms(settings.search_terms.get("slovakia"))
TERM_RE = _term_re(SLOVAK_TERMS)
_loaded_stamp = None        # (čas, veľkosť) naposledy načítaného search_terms.json
_lock = threading.Lock()


@app.before_request
def refresh_terms() -> None:
    """Po zmene search_terms.json načíta výrazy znova.

    Web beží vo viacerých procesoch a zmenu v administrácii vybaví len jeden, ostatné ju zistia zo súboru.
    """
    global SLOVAK_TERMS, TERM_RE, _loaded_stamp
    try:
        st = paths.search_terms_path.stat()
    except OSError:
        return
    stamp = (st.st_mtime_ns, st.st_size)        # zistené pred čítaním: zmena počas neho sa načíta pri ďalšej požiadavke
    if stamp == _loaded_stamp:
        return
    with _lock:         # súbežné požiadavky počkajú na nové výrazy
        if stamp == _loaded_stamp:
            return
        try:
            json.loads(paths.search_terms_path.read_text(encoding="utf-8"))     # nastavenia by chybný súbor brali ako prázdny
            terms = slovak_context_terms(get_settings(force_reload=True).search_terms.get("slovakia"))
            SLOVAK_TERMS, TERM_RE = terms, _term_re(terms)
        except Exception:
            logger.exception("Vyhľadávacie výrazy sa nepodarilo načítať, platia doterajšie")
        _loaded_stamp = stamp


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
