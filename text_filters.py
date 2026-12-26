"""
text_filters.py — Hľadanie "komerčných" slov (title_bad_words z config/url_cleanup.json) v texte.

Hľadajú sa celé slová/frázy, nie podreťazce — inak "pass" zachytí "passé", "passage"
a bežné arabské slová v iných tvaroch označia aj správy (napr. o dodávkach plynu).
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Iterable


@lru_cache(maxsize=16)
def _pattern(words: frozenset[str]) -> re.Pattern | None:
    cleaned = sorted({w.strip().lower() for w in words if w and w.strip()}, key=len, reverse=True)
    if not cleaned:
        return None
    # (?<!\w) / (?!\w) namiesto \b — funguje aj pre frázy a arabské písmo (\w je Unicode)
    return re.compile(r"(?<!\w)(" + "|".join(map(re.escape, cleaned)) + r")(?!\w)", re.IGNORECASE)


def find_bad_word(text: str | None, words: Iterable[str] | None) -> str | None:
    """Vráti prvé nájdené slovo zo `words` (ako celé slovo) alebo None."""
    if not text or not words:
        return None
    pattern = _pattern(frozenset(words))
    if pattern is None:
        return None
    m = pattern.search(text)
    return m.group(1).lower() if m else None


# ── jazyk, titulky z PDF, ukážka okolo zmienky o Slovensku ─────────────────────

_AR_CHAR_RE = re.compile(r"[؀-ۿ]")
_LETTER_RE = re.compile(r"[^\W\d_]")

# Tamazight (berberčina): langdetect ju nepozná a hádže 'et'/'id', v arabskom písme 'ar' (12/2026, aps.dz/tamazight-*).
# Bežné prekladače ju nemajú, prekladá ju LLM so slovníkom (translate_tamazight.py).
TAMAZIGHT = "ber"
_TAMAZIGHT_URL_RE = re.compile(r"//[^/]+/tamazight(?:-[a-z]+)?/", re.IGNORECASE)
_TIFINAGH_RE = re.compile(r"[\u2D30-\u2D7F]")
_TAMAZIGHT_LATIN_RE = re.compile(r"[ɣɛḍṭẓṛḥǧ]", re.IGNORECASE)


def is_tamazight(text: str | None, url: str | None = None, sample_chars: int = 3000) -> bool:
    """Tamazight podľa sekcie webu v URL, písma tifinagh alebo podielu písmen ɣ, ɛ, ḍ, ṭ… v latinke.

    Aspoň jedno ɣ/ɛ je nutné: ḥ, ṭ, ḍ sú aj v prepise arabských mien. V článkoch v tamazight tvoria tieto
    písmená 3,5–4,7 % textu, v ostatných článkoch v DB sa nevyskytujú.
    """
    if url and _TAMAZIGHT_URL_RE.search(url):
        return True
    sample = (text or "")[:sample_chars]
    letters = len(_LETTER_RE.findall(sample))
    if letters < 10:
        return False
    if len(_TIFINAGH_RE.findall(sample)) / letters > 0.3:
        return True
    marks = _TAMAZIGHT_LATIN_RE.findall(sample)
    return any(c in "ɣƔɛƐ" for c in marks) and len(marks) >= 2 and len(marks) / letters > 0.015


def translation_source(language: str | None, lang_detected: str | None) -> str | None:
    """Z čoho sa článok prekladá do francúzštiny: 'ar', 'ber' alebo None (neprekladá sa).

    Tamazight zistený z textu alebo URL má prednosť pred jazykom z vyhľadávania (ten býva 'ar'). Stačí, že je arabský
    text: správy MZV Alžírska majú titulok (a podľa neho `language`) francúzsky.
    """
    if TAMAZIGHT in (language, lang_detected):
        return TAMAZIGHT
    return "ar" if "ar" in (language, lang_detected) else None


def needs_translation(value: str | None, source: str | None) -> bool:
    """Treba titulok/snippet preložiť zo `source`? Správy MZV Alžírska majú francúzsky titulok a arabský text."""
    return bool(value) and (source != "ar" or bool(_AR_CHAR_RE.search(value)))


def detect_language(text: str | None, sample_chars: int = 3000) -> str | None:
    """Jazyk textu ('ar', 'fr', 'en'…) alebo None, ak sa nedá určiť.

    Arabčina podľa podielu arabských písmen (francúzsko-arabské PDF majú obe písma), inak langdetect
    na malých písmenách: titulok VEĽKÝMI PÍSMENAMI langdetect zmätie („L’AFRIQUE VEUT…“ → 'de', 11/2026).
    """
    sample = (text or "")[:sample_chars]
    letters = _LETTER_RE.findall(sample)
    if len(letters) < 10:
        return None
    if is_tamazight(sample):
        return TAMAZIGHT
    if sum(1 for c in letters if _AR_CHAR_RE.match(c)) / len(letters) > 0.3:
        return "ar"
    try:
        from langdetect import DetectorFactory, detect
        DetectorFactory.seed = 0            # langdetect je inak náhodný — rovnaký text, iný výsledok
        return detect(sample.lower())
    except Exception:
        return None


MIN_LANG_LETTERS = 100
_MOJIBAKE_RE = re.compile(r"[ØÙ]")


def text_language(text: str | None, url: str | None = None) -> str | None:
    """Jazyk stiahnutého textu; None = nedá sa určiť (platí potom jazyk odhadnutý z titulku).

    Vynechané sú krátke texty (poznámky, popisy fotiek) a arabčina s rozbitým kódovaním (stránky ochrany
    proti robotom), ktorú langdetect hlási ako vietnamčinu.
    """
    if is_tamazight(text, url):
        return TAMAZIGHT
    sample = (text or "")[:3000]
    letters = _LETTER_RE.findall(sample)
    if len(letters) < MIN_LANG_LETTERS or len(_MOJIBAKE_RE.findall(sample)) / len(letters) > 0.1:
        return None
    return detect_language(sample)


# Slovenské názvy jazykov (štatistiky, filter v /browse). COMMON = bežné jazyky médií v sledovaných krajinách.
LANGUAGE_NAMES = {
    "ar": "arabčina", "fr": "francúzština", "en": "angličtina", TAMAZIGHT: "tamazight (berberčina)",
    "sk": "slovenčina", "cs": "čeština", "es": "španielčina", "pt": "portugalčina", "it": "taliančina",
    "de": "nemčina", "ca": "katalánčina", "tr": "turečtina", "ru": "ruština", "nl": "holandčina",
    "sw": "svahilčina", "so": "somálčina", "ha": "hauština", "wo": "wolof", "ff": "fulbčina",
}
COMMON_LANGUAGES = ("ar", "fr", "en")
FILTER_LANGUAGES = (*COMMON_LANGUAGES, TAMAZIGHT)
RARE_LANGUAGES = (TAMAZIGHT, "ha", "wo", "ff")      # miestne jazyky — v štatistikách zvýraznené


def is_blocked_domain(domain: str, blocked: Iterable[str], exceptions: Iterable[str] = ()) -> bool:
    """Je doména v blocklist_domains (url_cleanup.json)? „*.x.dz“ platí pre subdomény x.dz, nie pre x.dz samotnú."""
    d = (domain or "").lower().removeprefix("www.")
    if d in exceptions:
        return False
    return any(d.endswith(b[1:]) if b.startswith("*.") else d == b for b in blocked)


def language_name(code: str | None) -> str:
    return LANGUAGE_NAMES.get(code or "", code or "neurčený")


def is_garbled_title(title: str | None, min_repeat: int = 15) -> bool:
    """Titulok rozsypaný pri čítaní PDF so stĺpcami (Google News): rovnaký úsek textu sa opakuje.

    „L’Afrique mise sur les compétences ’Afrique mise sur les compétences pour accompa pour…“
    Bežný titulok neopakuje úsek ≥ min_repeat znakov.
    """
    t = " ".join((title or "").split()).lower()
    for i in range(len(t) - 2 * min_repeat + 1):
        if t.find(t[i:i + min_repeat], i + min_repeat) != -1:
            return True
    return False


# Slovensko v tamazight (overené na aps.dz 12/2026): Sluvakya, asluvaki, Tasluvakit; tifinagh ⵙⵍⵓⴱⴰⴽⵢⴰ, ⴰⵙⵍⵓⴼⴰⴽⵉ,
# Bratislava ⴱⵔⴰⵜⵉⵙⵍⴰⴱⴰ. SLOVAK_TERMS = začiatky slov na hľadanie v texte; Google hľadá celé slová,
# preto má dopyt vlastné tvary (len Q2, search_flow_news.build_query — Google dlhý dopyt odreže).
TAMAZIGHT_SLOVAK_TERMS = ("Sluvak", "ⵙⵍⵓⴱⴰⴽ", "ⵙⵍⵓⴼⴰⴽ", "ⴱⵔⴰⵜⵉⵙⵍⴰⴱⴰ")
TAMAZIGHT_QUERY_TERMS = ("Sluvakya", "Tasluvakit", "ⵙⵍⵓⴱⴰⴽⵢⴰ", "ⴰⵙⵍⵓⴼⴰⴽⵉ")


ARABIC_SLOVAK_TERMS = ("براتيسلاف",)      # Bratislava; Slovensko (سلوفاكيا, سلوفاكي) je v search_terms.json


def slovak_context_terms(search_terms: Iterable[str] | None) -> list[str]:
    """Výrazy na kontrolu slovenského kontextu: search_terms.json + arabská Bratislava + tvary v tamazight."""
    terms = list(search_terms or [])
    return [*terms, *ARABIC_SLOVAK_TERMS, *TAMAZIGHT_SLOVAK_TERMS] if terms else []


def slovak_excerpt(text: str | None, pattern: re.Pattern, width: int = 180) -> str | None:
    """Úsek textu okolo prvej zmienky o Slovensku (± width znakov), na jeden riadok."""
    if not text:
        return None
    m = pattern.search(text)
    if not m:
        return None
    start, end = max(m.start() - width, 0), min(m.end() + width, len(text))
    snippet = " ".join(text[start:end].split())
    return ("…" if start else "") + snippet + ("…" if end < len(text) else "")


# ── kópie: ten istý text s malými úpravami (preberanie článkov, aktualizované verzie) ──────────────

SHINGLE_WORDS = 5          # dĺžka n-gramu slov
COPY_MIN_SHINGLES = 150    # kratšie texty sa neporovnávajú (menu webu, prázdne stránky by splývali)
COPY_CONTAINMENT = 0.8     # podiel n-gramov kratšieho textu, ktoré sú aj v dlhšom
COPY_MAX_CHARS = 30000


def shingles(text: str | None) -> set[int]:
    words = re.findall(r"\w+", (text or "")[:COPY_MAX_CHARS].lower())
    return {hash(tuple(words[i:i + SHINGLE_WORDS])) for i in range(len(words) - SHINGLE_WORDS + 1)}


def is_copy(a: set[int], b: set[int]) -> bool:
    """Kratší text (≥ COPY_MIN_SHINGLES n-gramov) je aspoň z COPY_CONTAINMENT obsiahnutý v dlhšom."""
    small, big = sorted((a, b), key=len)
    return len(small) >= COPY_MIN_SHINGLES and len(small & big) >= COPY_CONTAINMENT * len(small)
