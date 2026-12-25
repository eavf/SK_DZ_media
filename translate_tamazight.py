"""
translate_tamazight.py — Orientačný preklad tamazight (berberčina) → francúzština cez LLM so slovníkom.

Azure, DeepL ani Google Cloud tamazight nemajú a NLLB (kab_Latn) si vymýšľa (12/2026: „turecko-slovenská únia“).
LLM bez slovníka mýli dni a funkcie; so slovníkom úradných výrazov APS (config/tamazight_glossary.json) sedia.
Volá sa cez NVIDIA API (NVIDIA_API_KEY) nezávisle od zvoleného prekladača arabčiny; model TAMAZIGHT_TRANSLATE_MODEL.

APS píše tamazight tromi písmami (sekcie tamazight-tal / -tif / -arb): tifinagh sa najprv prepíše do latinky,
arabské písmo má v slovníku vlastný stĺpec.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger("translate")

DEFAULT_MODEL = "qwen/qwen4-35b-a3b"
GLOSSARY_PATH = Path(__file__).parent / "config" / "tamazight_glossary.json"

_TIFINAGH = dict(zip(
    "ⴰⴱⴲⴳⴴⴵⴷⴸⴹⴺⴻⴼⴽⴾⵀⵃⵄⵅⵇⵉⵊⵍⵎⵏⵓⵔⵕⵖⵙⵚⵛⵜⵝⵟⵠⵡⵢⵣⵥ",
    ["a", "b", "b", "g", "g", "ǧ", "d", "d", "ḍ", "ḍ", "e", "f", "k", "k", "h", "ḥ", "ɛ", "x", "q", "i", "j", "l", "m",
     "n", "u", "r", "ṛ", "ɣ", "s", "ṣ", "c", "t", "t", "ṭ", "v", "w", "y", "z", "ẓ"]))
_TIFINAGH_MAP = str.maketrans({**_TIFINAGH, "ⵯ": "ʷ"})

# Dni dosadí kód: model ich mýlil aj so slovníkom („ass n usinas“ = utorok → „lundi“, 12/2026)
_WEEKDAYS = {
    "lundi": ("aynas", "uynas", "wynas", "ايناس", "ويناس"),
    "mardi": ("asinas", "usinas", "wasinas", "اسيناس", "وسيناس"),
    "mercredi": ("akras", "wakras", "ukras", "اكراس", "واكراس"),
    "jeudi": ("akwas", "wakwas", "ukwas", "اكواس", "واكواس"),
    "vendredi": ("asimwas", "usimwas", "اسيمواس", "وسيمواس"),
    "samedi": ("asiḍyas", "usiḍyas", "اسيضياس", "وسيضياس"),
}
_MONTHS = {
    "yennayer": "janvier", "furar": "février", "meɣres": "mars", "yebrir": "avril", "mayyu": "mai", "yunyu": "juin",
    "yulyu": "juillet", "ɣuct": "août", "ctembeṛ": "septembre", "tubeṛ": "octobre", "wambeṛ": "novembre",
    "dujembeṛ": "décembre",
}
_MONTH_RE = re.compile(r"(?<=\d )(" + "|".join(_MONTHS) + r")(?!\w)", re.IGNORECASE)
_WEEKDAY_OF = {w: day for day, words in _WEEKDAYS.items() for w in words}
_WEEKDAY_RE = re.compile(r"(?<!\w)(?:(?:ass|اس) (?:n|ن) )?(" + "|".join(_WEEKDAY_OF) + r")(?!\w)", re.IGNORECASE)

NOTE = "Orientačný AI preklad z tamazight"

_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_LETTER_RE = re.compile(r"[^\W\d_]")


def model() -> str:
    return os.getenv("TAMAZIGHT_TRANSLATE_MODEL", "").strip() or DEFAULT_MODEL


def tifinagh_to_latin(text: str) -> str:
    return text.translate(_TIFINAGH_MAP)


def fill_dates(text: str) -> str:
    """Dni a mesiace (za číslom) nahradí francúzskymi."""
    text = _WEEKDAY_RE.sub(lambda m: _WEEKDAY_OF[m.group(1).lower()], text)
    return _MONTH_RE.sub(lambda m: _MONTHS[m.group(1).lower()], text)


def _fold(word: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", word.lower()) if not unicodedata.combining(c))


def _similar(word: str, words) -> bool:
    return bool(difflib.get_close_matches(word, words, n=1, cutoff=0.75))


def missing_names(source: str, translation: str) -> list[str]:
    """Mená a miesta (slová s veľkým písmenom vnútri vety, latinka), ktoré v preklade chýbajú — znak vymýšľania.

    12/2026: „Toumiat deg Beccaṛ“ (železnica) → „autoroute Est-Ouest à Biskra“.
    """
    known = {_fold(w) for w in re.findall(r"\w+", glossary("lat"))}
    translated = {_fold(w) for w in re.findall(r"\w+", translation)}
    out = []
    for m in re.finditer(r"(?<=[\w,;)] )[A-ZƔƐḌṬẒṚṢḤǦČ][^\W\d_]{3,}", source):
        word = m.group(0)
        if word.isupper() or word in out or _similar(_fold(word), known) or _similar(_fold(word), translated):
            continue
        out.append(word)
    return out


def is_arabic_script(text: str) -> bool:
    letters = _LETTER_RE.findall(text)
    return bool(letters) and len(_ARABIC_RE.findall(text)) / len(letters) > 0.3


def glossary(script: str) -> str:
    """Slovník ako text do zadania; script = 'lat' | 'ar'."""
    terms = json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))["terms"]
    return "\n".join(f"{t[script]} = {t['fr']}" for t in terms if t.get(script))


def system_prompt(script: str) -> str:
    name = "Arabic script" if script == "ar" else "Latin script"
    return (
        f"The user's message is news text in Tamazight / Kabyle ({name}) from the Algerian press agency APS. "
        "It is not Arabic. Translate it into French in the style of an APS dispatch.\n"
        "Glossary (words also occur with prefixes, in the annexed state and with small spelling differences):\n"
        f"{glossary(script)}\n"
        "Rules: translate only what the text says and add nothing; keep dates and numbers and copy personal names "
        "exactly (do not replace them with similar names); if you do not "
        "understand a word, keep it in the original followed by [?] instead of guessing. "
        "Keep line breaks. Output only the French translation."
    )


def _translate_one(text: str) -> str:
    from translate import _split_chunks, nvidia_chat
    source = fill_dates(tifinagh_to_latin(text))
    prompt = system_prompt("ar" if is_arabic_script(source) else "lat")
    parts = []
    for chunk in _split_chunks(source):
        answer = nvidia_chat(prompt, chunk, model=model())
        if not answer or answer.strip() == chunk.strip():
            raise RuntimeError("model tamazight nepreložil (prázdna alebo nezmenená odpoveď)")
        parts.append(answer)
    return "\n".join(parts)


def translate_tamazight_fr(texts: list[str]) -> list[str]:
    """Preloží texty (naraz, jeden trvá ~1 min). Zlyhanie = výnimka, článok ostane bez prekladu."""
    if not texts:
        return []
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(lambda t: _translate_one(t) if t and t.strip() else t, texts))


def with_note(source: str, translation: str) -> str:
    """Text článku s upozornením na začiatku — vidno ho v detaile, exporte aj v API."""
    missing = missing_names(fill_dates(tifinagh_to_latin(source)), translation)
    check = f"; v preklade chýba: {', '.join(missing)} – over v origináli" if missing else ""
    return f"[{NOTE}{check}]\n{translation}"


def translate_fields(texts: list[str], keys: list[str]) -> dict[str, str]:
    """{stĺpec: preklad}; content_text_fr dostane upozornenie."""
    out = dict(zip(keys, translate_tamazight_fr(texts)))
    if out.get("content_text_fr"):
        out["content_text_fr"] = with_note(texts[keys.index("content_text_fr")], out["content_text_fr"])
    return out
