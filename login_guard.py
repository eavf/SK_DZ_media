"""Obmedzenie pokusov o prihlásenie: po MAX_FAILURES zlých heslách za sebou je meno na LOCK_SECONDS zablokované.

- počíta sa podľa mena účtu, IP adresu za reverzným proxy aplikácia nepozná;
- známe zariadenie: prehliadač, z ktorého sa už niekto pod týmto menom prihlásil (podpísaná cookie), má vlastné
  počítadlo — cudzí človek tak hádaním hesla nezamkne skutočného používateľa;
- pokus sa započíta pred overením hesla, súbežné dotazy preto limit neprekročia; pokusy počas blokovania ho nepredlžujú;
- blokované je aj neexistujúce meno, z hlášky sa nedá zistiť, či účet existuje;
- počítadlo bundle/login_attempts.json je spoločné pre všetky procesy webu a obsahuje len odtlačky mien (do poľa Meno
  niekto omylom napíše heslo). Ak sa nedá zapísať, prihlásenie funguje bez obmedzenia. Zmazaním súboru sa všetci odblokujú.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import logging
import time
import unicodedata
from pathlib import Path

from itsdangerous import BadData, URLSafeTimedSerializer

from config.config import get_settings

logger = logging.getLogger("login_guard")

MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
MAX_ENTRIES = 1000          # nech súbor nenarastie pri skúšaní náhodných mien

COOKIE = "dz_device"
COOKIE_MAX_AGE = 365 * 24 * 3600


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt="known-device")


def device_cookie(secret: str, username: str) -> str:
    """Hodnota cookie po úspešnom prihlásení."""
    return _serializer(secret).dumps(username)


def is_known_device(secret: str, cookie: str | None, username: str) -> bool:
    try:
        return bool(cookie) and _serializer(secret).loads(cookie, max_age=COOKIE_MAX_AGE) == username
    except BadData:
        return False


def key(secret: str, username: str, known_device: bool = False) -> str:
    """Kľúč počítadla. Pri existujúcom účte treba meno z databázy: tá nerozlišuje veľkosť písmen ani diakritiku,
    takže „Admin“ aj „ádmin“ sú ten istý účet a nesmú mať vlastné pokusy."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", username) if not unicodedata.combining(c)).casefold().strip()
    kind = "device" if known_device else "name"
    return hmac.new(secret.encode(), f"{kind}:{plain}".encode(), hashlib.sha256).hexdigest()


def _path() -> Path:
    return Path(get_settings().paths.bundle_dir) / "login_attempts.json"


def _update(change) -> int:
    """Pod zámkom načíta platné záznamy {kľúč: [počet, čas posledného]}, zavolá change(data, now) a uloží ich."""
    try:
        with open(_path(), "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            now = time.time()
            try:
                data = {k: [int(n), float(t)] for k, (n, t) in json.loads(f.read() or "{}").items()
                        if abs(now - float(t)) < LOCK_SECONDS}
            except (ValueError, TypeError, AttributeError):
                data = {}
            result = change(data, now)
            f.seek(0)
            f.truncate()
            json.dump(data, f)
            return result
    except OSError as e:
        logger.error("Počítadlo pokusov o prihlásenie sa nedá zapísať (%s), pokusy sa neobmedzujú", type(e).__name__)
        return 0


def attempt(k: str) -> int:
    """Započíta pokus. 0 = heslo sa môže overiť, inak počet sekúnd do odblokovania (heslo sa overiť nesmie)."""
    def change(data, now):
        count, last = data.get(k, (0, now))
        if count >= MAX_FAILURES:
            return max(1, int(last + LOCK_SECONDS - now))
        if k not in data and len(data) >= MAX_ENTRIES:
            # najprv ide preč meno s najmenej pokusmi: záplava náhodných mien nesmie vynulovať počítadlo skutočného účtu
            del data[min(data, key=lambda x: data[x])]
        data[k] = [count + 1, now]
        return 0
    return _update(change)


def is_locked(k: str) -> bool:
    """Bol práve započítaný pokus posledný povolený?"""
    return bool(_update(lambda data, now: int(data.get(k, (0, now))[0] >= MAX_FAILURES)))


def reset(*keys: str) -> None:
    """Po úspešnom prihlásení alebo novom hesle od admina."""
    def change(data, now):
        for k in keys:
            data.pop(k, None)
        return 0
    _update(change)


def wait_text(seconds: int) -> str:
    return f"Priveľa neúspešných pokusov. Skús to znova o {max(1, -(-seconds // 60))} min."
