"""Záložní poskytovatelia LLM pre AI kontrolu športu a návrh relevancie.

Keď hlavný model (NVIDIA API) zlyhá — zrušený model, timeout, limit, prázdna alebo neplatná odpoveď —
tú istú otázku dostanú postupne záložní poskytovatelia (OpenAI-kompatibilné API) a ich modely:
1. záloha AI_FALLBACK_*, 2. záloha AI_FALLBACK2_*. Ak zlyhajú všetci, platí pôvodná chyba a článok
ostane na ďalší beh ako doteraz.

Po PRIMARY_MAX_FAILURES zlyhaniach hlavného modelu za sebou sa na PRIMARY_SKIP_SECONDS ide rovno na zálohu,
aby beh nečakal pri každom článku na timeout.

Premenné (.env), rovnako s predponou AI_FALLBACK2_:
  AI_FALLBACK_API_KEY   kľúč (prázdne = záloha vypnutá); Groq „gsk_…“ a OpenRouter „sk-or-…“ sa rozpoznajú
  AI_FALLBACK_BASE_URL  netreba pre Groq a OpenRouter; pre iného poskytovateľa povinné
  AI_FALLBACK_MODELS    čiarkou oddelené modely v poradí skúšania; netreba pre Groq a OpenRouter

Groq bezplatne: 100 požiadaviek/deň a 8000 tokenov/min na model (12/2026). Pri teste 25. 12. 2026 na 22 článkoch mal
gpt-oss-120b rovnakú zhodu ako hlavný model (relevancia 10 zo 14, šport 8 z 8), priemer 6 s na článok.
OpenRouter bez dobitého kreditu: 20 požiadaviek/min a 50/deň spolu na bezplatné modely (12/2026). Väčšina z nich
je však trvalo preťažená (HTTP 429, zdieľaný limit poskytovateľa); pri teste 25. 12. 2026 odpovedali len Flint
(nezávislý od NVIDIA, priemer 22 s na článok) a Nemotron (beží u NVIDIA).
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

import requests

logger = logging.getLogger("ai_fallback")

PREFIXES = ("AI_FALLBACK", "AI_FALLBACK2")      # poradie skúšania
# začiatok kľúča → (názov, adresa, modely)
KNOWN = {
    "gsk_": ("Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b,openai/gpt-oss-20b"),
    "sk-or-": ("OpenRouter", "https://openrouter.ai/api/v1",
               "recursive/flint-v1.1:free,nvidia/nemotron-3.5-super-vl:free,z-ai/glm-5.3:free"),
}
REQUEST_TIMEOUT = 60
MAX_TOKENS = 1500              # niektoré modely premýšľajú aj s vypnutým premýšľaním
MIN_INTERVAL = 3.2             # s medzi volaniami (limit 20/min)
MAX_RETRY_AFTER = 30           # s — pri limite 429 sa raz počká, ak si server vypýta najviac toľkoto
PRIMARY_MAX_FAILURES = 2
PRIMARY_SKIP_SECONDS = 15 * 60

_primary_failures = 0
_skip_primary_until = 0.0
_last_call: dict[str, float] = {}

T = TypeVar("T")


@dataclass(frozen=True)
class Provider:
    name: str
    api_key: str
    base_url: str
    models: tuple[str, ...]

    @property
    def is_openrouter(self) -> bool:
        return "openrouter.ai" in self.base_url


def _provider(prefix: str) -> Provider | None:
    key = os.getenv(f"{prefix}_API_KEY", "").strip()
    if not key:
        return None
    known = next((v for start, v in KNOWN.items() if key.startswith(start)), ("", "", ""))
    url = (os.getenv(f"{prefix}_BASE_URL", "").strip() or known[1]).rstrip("/")
    raw = os.getenv(f"{prefix}_MODELS", "").strip() or known[2]
    models = tuple(m.strip() for m in raw.split(",") if m.strip())
    if not url or not models:
        logger.warning("%s: neznámy poskytovateľ — doplň %s_BASE_URL a %s_MODELS", prefix, prefix, prefix)
        return None
    name = next((v[0] for v in KNOWN.values() if v[1] == url), "") or url.split("/")[2]
    return Provider(name, key, url, models)


def providers() -> list[Provider]:
    """Nastavené zálohy v poradí skúšania."""
    return [p for p in map(_provider, PREFIXES) if p]


def is_enabled() -> bool:
    return bool(providers())


def _ask(provider: Provider, model: str, messages: list[dict]) -> str:
    body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": MAX_TOKENS}
    # úplné vypnutie premýšľania niektoré modely odmietnu (HTTP 400)
    if provider.is_openrouter:
        body["reasoning"] = {"effort": "low"}
    elif "gpt-oss" in model:
        body["reasoning_effort"] = "low"

    for attempt in (1, 2):
        pause = MIN_INTERVAL - (time.monotonic() - _last_call.get(provider.base_url, float("-inf")))
        if pause > 0:
            time.sleep(pause)
        _last_call[provider.base_url] = time.monotonic()
        resp = requests.post(f"{provider.base_url}/chat/completions",
                             headers={"Authorization": f"Bearer {provider.api_key}"},
                             json=body, timeout=REQUEST_TIMEOUT)
        # vlastný minútový limit sa uvoľní za pár sekúnd; preťaženie u OpenRoutera nie a pokus míňa denný limit
        if resp.status_code == 429 and attempt == 1 and not provider.is_openrouter:
            wait = _retry_after(resp)
            if wait is not None and wait <= MAX_RETRY_AFTER:
                logger.info("AI záloha: limit %s, čakám %.0f s", provider.name, wait)
                time.sleep(wait)
                continue
        break
    resp.raise_for_status()
    # OpenRouter vie vrátiť chybu modelu aj s HTTP 200 (bez „choices“) → KeyError → ďalší model
    return resp.json()["choices"][0]["message"]["content"] or ""


def _retry_after(resp: requests.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers.get("Retry-After", "")))
    except ValueError:
        return None


def ask_fallback(messages: list[dict], parse: Callable[[str], T]) -> T:
    """Prvá platná odpoveď zo záloh; ak zlyhajú všetky, vyhodí poslednú chybu."""
    last: Exception = RuntimeError("žiadna záloha nie je nastavená")
    for provider in providers():
        for model in provider.models:
            try:
                result = parse(_ask(provider, model, messages))
                logger.info("AI záloha: odpovedal %s (%s)", model, provider.name)
                return result
            except Exception as e:
                logger.warning("AI záloha: %s (%s) zlyhal: %s", model, provider.name, e)
                last = e
    raise last


def with_fallback(primary: Callable[[], T], messages: list[dict], parse: Callable[[str], T]) -> T:
    """Výsledok primary(); pri zlyhaní záloha. Ak zlyhá aj tá, vyhodí pôvodnú chybu hlavného modelu."""
    global _primary_failures, _skip_primary_until
    if not is_enabled():
        return primary()

    skipped = time.monotonic() < _skip_primary_until
    if skipped:
        try:
            return ask_fallback(messages, parse)
        except Exception:
            pass        # záloha nejde — hlavný model predsa len dostane šancu
    try:
        result = primary()
    except Exception as e:
        _primary_failures += 1
        if _primary_failures >= PRIMARY_MAX_FAILURES:
            _skip_primary_until = time.monotonic() + PRIMARY_SKIP_SECONDS
        if skipped:
            raise
        logger.warning("Hlavný AI model zlyhal (%s) — skúšam zálohu", e)
        try:
            return ask_fallback(messages, parse)
        except Exception:
            raise e from None
    _primary_failures, _skip_primary_until = 0, 0.0
    return result
