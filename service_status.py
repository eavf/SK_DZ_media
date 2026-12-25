"""Stav externých služieb pre dashboard (GET /services/status).

Kontroluje služby, ktoré aplikácia volá mimo seba: SerpAPI, AI modely (NVIDIA API), aktívny prekladač,
DeepL (ak je nastavený kľúč), SMTP a relé v Alžírsku. Kontroly bežia súbežne, každá má spoločný limit
CHECK_DEADLINE. Overuje sa skutočné použitie, nie len dostupnosť: model musí odpovedať neprázdnym textom
(výpadky 10–12/2026 boli vždy v konkrétnom modeli, zoznam modelov pritom fungoval), prekladač preloží slovo,
SMTP sa prihlási (nič neposiela), SerpAPI vráti zostatok (nemíňa vyhľadávania).

Výsledok sa ukladá do bundle/service_status.json (spoločný pre oba gunicorn workery) a platí CACHE_TTL;
ručné obnovenie najskôr po MIN_REFRESH. Pri každej službe sa pamätá posledná úspešná kontrola a odkedy trvá stav.

Texty chýb sú vlastné — výnimky requests obsahujú URL (kľúč SerpAPI, adresa relé), preto sa nikdy nezobrazujú.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import smtplib
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from functools import partial
from pathlib import Path

import requests

from config.config import get_settings

logger = logging.getLogger("service_status")

CACHE_TTL = 30 * 60        # s — dovtedy dashboard ukazuje uložený výsledok
MIN_REFRESH = 60           # s — ručné „Skontrolovať teraz“ nie častejšie
CHECK_DEADLINE = 25        # s — spoločný limit na všetky kontroly
HTTP_TIMEOUT = (8, 20)
SLOW_SECONDS = 10          # AI model funguje, ale pomaly
SERPAPI_LOW = 20           # zostatok vyhľadávaní, od ktorého sa upozorní

OK, WARN, BAD, OFF = "ok", "warn", "bad", "off"

_lock = threading.Lock()


class CheckFailed(Exception):
    """Zlyhanie s textom, ktorý sa smie zobraziť."""


# ── pomocné ───────────────────────────────────────────────────────────────────

def _describe(e: Exception) -> str:
    """Bezpečný popis chyby (bez URL a kľúčov)."""
    if isinstance(e, CheckFailed):
        return str(e)
    resp = getattr(e, "response", None)
    if resp is not None:
        return _http_text(resp.status_code)
    if isinstance(e, (requests.Timeout, TimeoutError)):
        return "neodpovedá (timeout)"
    if isinstance(e, smtplib.SMTPException):
        return "chyba SMTP"
    if isinstance(e, (requests.RequestException, OSError)):
        return "nedá sa pripojiť"
    return f"chyba kontroly ({type(e).__name__})"


def _http_text(code: int) -> str:
    texts = {401: "neplatný kľúč", 403: "prístup zamietnutý (kľúč?)", 404: "neexistuje (zrušený model?)",
             410: "model bol zrušený", 429: "prekročený limit požiadaviek", 456: "vyčerpaný limit znakov"}
    return f"{texts.get(code, 'chyba služby' if code >= 500 else 'chyba')} – HTTP {code}"


def _res(status: str, detail: str = "") -> dict:
    return {"status": status, "detail": detail}


# ── kontroly ──────────────────────────────────────────────────────────────────

def check_serpapi() -> dict:
    key = get_settings().serpapi_key
    if not key:
        return _res(OFF, "chýba SERPAPI_KEY")
    r = requests.get("https://serpapi.com/account.json", params={"api_key": key}, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    d = r.json()
    left, total = d.get("total_searches_left"), d.get("searches_per_month")
    if left is None:
        return _res(OK)
    detail = f"zostáva {left}" + (f" z {total}" if total else "") + " vyhľadávaní"
    return _res(BAD if left <= 0 else WARN if left < SERPAPI_LOW else OK, detail)


def check_ai_model(model: str) -> dict:
    """Jedna krátka otázka modelu; prázdna odpoveď = nefunguje."""
    from classify_ai import _api_key, _base_url
    t = time.monotonic()
    r = requests.post(
        f"{_base_url()}/chat/completions",
        headers={"Authorization": f"Bearer {_api_key()}", "Accept": "application/json"},
        json={"model": model, "messages": [{"role": "user", "content": "Reply with the single word OK."}],
              "temperature": 0, "max_tokens": 10, "chat_template_kwargs": {"enable_thinking": False}},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    if not (r.json()["choices"][0]["message"].get("content") or "").strip():
        raise CheckFailed("model vrátil prázdnu odpoveď")
    took = time.monotonic() - t
    return _res(WARN if took > SLOW_SECONDS else OK, f"odpoveď za {took:.1f} s".replace(".", ","))


def check_ai_fallback(provider) -> dict:
    """Kľúč a dostupnosť záložných modelov — bez otázky modelu, bezplatné denné limity sú nízke."""
    from ai_fallback import used_today
    usage = ""
    if provider.daily_limit is not None:
        if provider.daily_limit == 0:
            return _res(OFF, "vypnutá (denný limit 0)")
        used = used_today(provider)
        usage = f", dotazy za 24 h: {used} z {provider.daily_limit}"
        if used >= provider.daily_limit:
            return _res(BAD, f"denný limit {provider.daily_limit} dotazov je vyčerpaný")
    headers = {"Authorization": f"Bearer {provider.api_key}"}
    if provider.is_openrouter:      # zoznam modelov je verejný, kľúč overí až /key
        requests.get(f"{provider.base_url}/key", headers=headers, timeout=HTTP_TIMEOUT).raise_for_status()
    r = requests.get(f"{provider.base_url}/models", headers=headers, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    offered = {str(m.get("id")).removeprefix("models/") for m in r.json()["data"]}
    n = sum(m in offered for m in provider.models)
    return _res(OK if n == len(provider.models) else WARN if n else BAD,
                f"kľúč platí, modely v ponuke: {n} z {len(provider.models)}{usage}")


def check_translator() -> dict:
    from translate import translate_ar_fr
    try:
        out = translate_ar_fr(["سلوفاكيا"], get_settings().deepl_api_key)
    except ValueError:
        return _res(BAD, "chýba nastavenie v .env")
    if not out or not (out[0] or "").strip():
        raise CheckFailed("prázdny preklad")
    return _res(OK, "skúšobný preklad v poriadku")


def check_deepl() -> dict:
    from translate import _deepl_url
    key = get_settings().deepl_api_key
    r = requests.get(_deepl_url(key).replace("/translate", "/usage"),
                     headers={"Authorization": f"DeepL-Auth-Key {key}"}, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    d = r.json()
    left = d["character_limit"] - d["character_count"]
    return _res(OK if left > 0 else BAD, f"zostáva {left:,} znakov".replace(",", " "))


def check_smtp() -> dict:
    """Prihlásenie rovnako ako scheduler.send_notification(), e-mail sa neposiela."""
    s = get_settings()
    if not s.smtp_host or not s.notify_to:
        return _res(OFF, "SMTP nie je nastavené")
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as srv:
        srv.ehlo()
        srv.starttls()
        srv.ehlo()
        cred = base64.b64encode(f"\x00{s.smtp_user}\x00{s.smtp_pass}".encode("utf-8")).decode("ascii")
        code, _ = srv.docmd("AUTH PLAIN", cred)
    if code != 235:
        raise CheckFailed(f"prihlásenie odmietnuté – kód {code}")
    return _res(OK, "prihlásenie v poriadku")


def check_relay() -> dict:
    """Relé je záloha/obchádzka — pri výpadku sa weby skúšajú priamo, preto len upozornenie."""
    from extract_articles_reworked import _relay_domains, _relay_proxy
    proxy = _relay_proxy()
    if not proxy:
        return _res(OFF, "FETCH_RELAY_PROXY nie je nastavené")
    domain = (_relay_domains() or ["aps.dz"])[0]
    try:
        r = requests.get(f"https://www.{domain}/", proxies={"http": proxy, "https": proxy},
                         timeout=HTTP_TIMEOUT, stream=True)
        r.close()
    except requests.exceptions.ProxyError as e:
        denied = "403" in str(e)
        return _res(WARN, "relé odmieta tento počítač (403)" if denied else "relé nedostupné, weby sa skúšajú priamo")
    except requests.RequestException:
        return _res(WARN, f"{domain} cez relé neodpovedá")
    return _res(OK if r.status_code < 400 else WARN, f"{domain} cez relé – HTTP {r.status_code}")


# ── zostavenie ────────────────────────────────────────────────────────────────

def _services() -> list[dict]:
    """Zoznam služieb: key, name, used_for, check (None = nekontroluje sa, platí 'result')."""
    import ai_fallback
    import ai_relevance
    import classify_ai
    from translate import get_translator_backend, nvidia_translate_model

    out = [{"key": "serpapi", "name": "SerpAPI", "used_for": "Vyhľadávanie správ", "check": check_serpapi}]

    for key, used_for, mod in (("ai_sport", "AI kontrola športu", classify_ai),
                               ("ai_relevance", "AI návrh relevancie", ai_relevance)):
        svc = {"key": key, "name": f"NVIDIA · {mod._model().split('/')[-1]}", "used_for": used_for}
        if mod.is_enabled():
            svc["model"] = mod._model()
        else:
            svc["result"] = _res(OFF, "vypnuté alebo chýba NVIDIA_API_KEY")
        out.append(svc)

    backups = ai_fallback.providers()
    for n, p in enumerate(backups, 1):
        out.append({"key": f"ai_fallback{n}", "name": p.name, "used_for": f"AI – {n}. záloha",
                    "check": partial(check_ai_fallback, p)})
    if not backups:
        out.append({"key": "ai_fallback1", "name": "nenastavená", "used_for": "AI – 1. záloha",
                    "result": _res(OFF, "chýba AI_FALLBACK_API_KEY")})

    backend = get_translator_backend()
    label = {"local": "MarianMT (lokálna služba)", "deepl": "DeepL", "azure": "Azure Translator",
             "nvidia": f"NVIDIA · {nvidia_translate_model().split('/')[-1]}"}.get(backend, backend)
    out.append({"key": "translator", "name": label, "used_for": "Preklad AR → FR", "check": check_translator})
    if backend != "deepl" and get_settings().deepl_api_key:
        out.append({"key": "deepl", "name": "DeepL", "used_for": "Náhradný prekladač (nepoužíva sa)",
                    "check": check_deepl, "optional": True})

    out.append({"key": "smtp", "name": "SMTP", "used_for": "Denný e-mail", "check": check_smtp})
    out.append({"key": "relay", "name": "Relé v Alžírsku", "used_for": "Sťahovanie blokovaných webov", "check": check_relay})
    return out


def _timed_check(fn, *args) -> dict:
    try:
        return fn(*args)
    except Exception as e:
        logger.warning("Kontrola služby %s: %s (%s)", getattr(fn, "func", fn).__name__, _describe(e), type(e).__name__)
        return _res(BAD, _describe(e))


def run_checks() -> list[dict]:
    services = _services()
    pool = ThreadPoolExecutor(max_workers=8)
    futures: dict = {}      # kľúč úlohy → future; rovnaký model sa kontroluje len raz
    for s in services:
        if s.get("model"):
            s["job"] = f"model:{s['model']}"
            if s["job"] not in futures:
                futures[s["job"]] = pool.submit(_timed_check, check_ai_model, s["model"])
        elif s.get("check"):
            s["job"] = s["key"]
            futures[s["job"]] = pool.submit(_timed_check, s["check"])
    wait(futures.values(), timeout=CHECK_DEADLINE)
    pool.shutdown(wait=False, cancel_futures=True)

    out = []
    for s in services:
        res = s.get("result")
        if res is None:
            f = futures[s["job"]]
            res = f.result() if f.done() and not f.cancelled() else _res(BAD, f"neodpovedá do {CHECK_DEADLINE} s")
        status = res["status"]
        if s.get("optional") and status == BAD:
            status = WARN       # nepoužívaná služba neohrozuje chod
        out.append({"key": s["key"], "name": s["name"], "used_for": s["used_for"],
                    "status": status, "detail": res["detail"]})
    return out


def problems(services: list[dict]) -> list[str]:
    """Riadky do denného e-mailu: nefunkčné služby a dochádzajúci kredit SerpAPI."""
    out = [f"{s['used_for']} ({s['name']}): {s['detail']} – od {s.get('since', '?')}" for s in services
           if s["status"] == BAD or (s["key"] == "serpapi" and s["status"] == WARN)]
    ai_down = any(s["key"] in ("ai_sport", "ai_relevance") and s["status"] == BAD for s in services)
    fallback_ok = any(s["key"].startswith("ai_fallback") and s["status"] in (OK, WARN) for s in services)
    if ai_down:
        out.append("AI zatiaľ zastupuje záloha." if fallback_ok
                   else "AI nemá funkčnú zálohu – články ostanú neposúdené do ďalšieho behu.")
    return out


# ── cache ─────────────────────────────────────────────────────────────────────

def _cache_path() -> Path:
    return Path(get_settings().paths.bundle_dir) / "service_status.json"


def _read_cache() -> dict:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data.get("services"), list) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _write_cache(data: dict) -> None:
    p = _cache_path()
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError as e:
        logger.warning("Stav služieb sa nepodarilo uložiť: %s", e)


def _merge_history(services: list[dict], previous: list[dict], now: str) -> None:
    """Doplní last_ok (posledná úspešná kontrola) a since (odkedy trvá súčasný stav)."""
    prev = {p.get("key"): p for p in previous}
    for s in services:
        p = prev.get(s["key"], {})
        s["last_ok"] = now if s["status"] == OK else p.get("last_ok")
        s["since"] = p["since"] if p.get("status") == s["status"] and p.get("since") else now


def get_status(refresh: bool = False) -> dict:
    """Uložený stav, alebo nová kontrola (po CACHE_TTL; refresh=True už po MIN_REFRESH)."""
    with _lock:
        cached = _read_cache()
        age = time.time() - cached.get("ts", 0)
        if cached and 0 <= age < (MIN_REFRESH if refresh else CACHE_TTL):
            return cached
        services = run_checks()
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        _merge_history(services, cached.get("services", []), now)
        data = {"ts": time.time(), "checked_at": now, "services": services}
        _write_cache(data)
        return data
