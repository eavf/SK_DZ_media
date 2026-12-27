"""Slovenské výrazy v texte: vety s kontextom a zvýraznenie.

SLOVAK_TERMS a TERM_RE sa po zmene výrazov v administrácii prepíšu (_reload_search_terms), iné moduly ich preto čítajú
ako slovak_terms.SLOVAK_TERMS, nie cez „from … import“.
"""
from __future__ import annotations

import re

import config.config as _config_mod
from config.config import get_settings
from text_filters import slovak_context_terms
from web.core import settings

SLOVAK_TERMS = slovak_context_terms(settings.search_terms.get("slovakia"))
TERM_RE = re.compile(r"(" + "|".join(re.escape(t) for t in SLOVAK_TERMS) + r")", re.IGNORECASE)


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
