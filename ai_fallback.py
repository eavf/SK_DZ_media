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
  AI_FALLBACK_DAILY_LIMIT  najviac dotazov za posledných 24 h na poskytovateľa, spolu za všetky modely a opakované
                        pokusy (Groq default 75; 0 = nepoužívať). Počítadlo bundle/ai_usage.json je spoločné pre
                        web aj scheduler; dotaz sa započíta pred odoslaním. Ak sa počítadlo nedá zapísať, dotaz sa
                        neodošle.

Groq bezplatne na model: 10 požiadaviek a 8000 tokenov/min, 100 požiadaviek a 200 000 tokenov/deň (12/2026).
Pri teste 25. 12. 2026 na 22 článkoch mal gpt-oss-120b rovnakú zhodu ako hlavný model (relevancia 10 zo 14,
šport 8 z 8), priemer 6 s na článok.
OpenRouter bez dobitého kreditu: 20 požiadaviek/min a 50/deň spolu na bezplatné modely (12/2026). Väčšina z nich
je však trvalo preťažená (HTTP 429, zdieľaný limit poskytovateľa); pri teste 25. 12. 2026 odpovedali len Flint
(nezávislý od NVIDIA, priemer 22 s na článok) a Nemotron (beží u NVIDIA).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypeVar

import requests

from config.config import get_settings

logger = logging.getLogger("ai_fallback")

PREFIXES = ("AI_FALLBACK", "AI_FALLBACK2")      # poradie skúšania
# začiatok kľúča → (názov, adresa, modely, denný limit dotazov)
KNOWN = {
    "gsk_": ("Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b,openai/gpt-oss-20b", 75),
    "sk-or-": ("OpenRouter", "https://openrouter.ai/api/v1",
               "recursive/flint-v1.1:free,nvidia/nemotron-3.5-super-vl:free,z-ai/glm-5.3:free", None),
}
REQUEST_TIMEOUT = 60
MAX_TOKENS = 1500              # niektoré modely premýšľajú aj s vypnutým premýšľaním
MIN_INTERVAL = 3.2             # s medzi volaniami (OpenRouter: limit 20/min)
GROQ_INTERVAL = 10             # s — Groq: 10 dotazov a 8000 tokenov/min; dotaz má odhadom 1000–1500 tokenov → 6/min
MAX_RETRY_AFTER = 30           # s — pri limite 429 sa raz počká, ak si server vypýta najviac toľkoto
DAY = 24 * 3600
PRIMARY_MAX_FAILURES = 2
PRIMARY_SKIP_SECONDS = 15 * 60

_primary_failures = 0
_skip_primary_until = 0.0
_last_call: dict[str, float] = {}

T = TypeVar("T")


class DailyLimitReached(Exception):
    """Vlastný denný limit dotazov na poskytovateľa je vyčerpaný."""


@dataclass(frozen=True)
class Provider:
    name: str
    api_key: str
    base_url: str
    models: tuple[str, ...]
    daily_limit: int | None = None      # None = bez vlastného limitu

    @property
    def is_openrouter(self) -> bool:
        return "openrouter.ai" in self.base_url

    @property
    def min_interval(self) -> float:
        return GROQ_INTERVAL if "api.groq.com" in self.base_url else MIN_INTERVAL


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
    by_url = next((v for v in KNOWN.values() if v[1] == url), None)
    name = by_url[0] if by_url else url.split("/")[2]
    limit = by_url[3] if by_url else None
    raw_limit = os.getenv(f"{prefix}_DAILY_LIMIT", "").strip()
    if raw_limit:
        try:
            limit = max(0, int(raw_limit))
        except ValueError:
            logger.warning("%s_DAILY_LIMIT nie je číslo — platí %s", prefix, limit)
    return Provider(name, key, url, models, limit)


# ── denný limit dotazov ───────────────────────────────────────────────────────

def _usage_path() -> Path:
    return Path(get_settings().paths.bundle_dir) / "ai_usage.json"


def _recent(raw: str, provider: Provider, now: float) -> tuple[dict, list[float]]:
    """(celý obsah počítadla, časy dotazov na poskytovateľa za posledných 24 h)."""
    if not raw.strip():
        return {}, []
    try:
        data = json.loads(raw)
        return data, [t for t in data.get(provider.name, []) if now - float(t) < DAY]
    except (ValueError, TypeError, AttributeError):
        # poškodené počítadlo: radšej 24 h nič neposlať než prekročiť limit
        logger.error("Počítadlo %s je poškodené — %s sa 24 h nepoužije", _usage_path().name, provider.name)
        return {}, [now] * (provider.daily_limit or 0)


def used_today(provider: Provider) -> int:
    try:
        raw = _usage_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0
    return len(_recent(raw, provider, time.time())[1])


def _reserve(provider: Provider) -> None:
    """Započíta dotaz pred odoslaním; pri vyčerpanom limite DailyLimitReached. Zámok súboru platí medzi procesmi."""
    if provider.daily_limit is None:
        return
    with open(_usage_path(), "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        now = time.time()
        data, recent = _recent(f.read(), provider, now)
        allowed = len(recent) < provider.daily_limit
        data[provider.name] = recent + [now] if allowed else recent
        f.seek(0)
        f.truncate()
        json.dump(data, f)
    if not allowed:
        raise DailyLimitReached(f"{provider.name}: denný limit {provider.daily_limit} dotazov je vyčerpaný")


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
        pause = provider.min_interval - (time.monotonic() - _last_call.get(provider.base_url, float("-inf")))
        if pause > 0:
            time.sleep(pause)
        _reserve(provider)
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
            except DailyLimitReached as e:
                logger.warning("AI záloha: %s", e)
                last = e
                break       # limit platí pre všetky modely poskytovateľa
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
