"""
mcp_server.py — MCP server pre AI klientov (Claude, Claude Code, ...) nad read-only API (api.py).

Nepotrebuje prístup k DB, aplikáciu volá cez HTTP. Dva režimy:

1) Lokálne (stdio) — beží na počítači s AI klientom:
    DZ_API_URL   základná URL aplikácie, napr. https://dznews.example.sk  (bez /api)
    DZ_API_KEY   jeden z kľúčov z API_KEYS v .env aplikácie
   Claude Code: claude mcp add dz-news --env DZ_API_URL=... --env DZ_API_KEY=... -- python /cesta/k/mcp_server.py

2) Vzdialene (HTTP, kontajner dz-mcp) — pre claude.ai a aplikáciu Claude (Nastavenia → Konektory →
   Pridať vlastný konektor). Spustenie: python mcp_server.py --http
    MCP_PORT     port (default 5090), MCP_HOST (default 127.0.0.1 — von len cez reverzný proxy s HTTPS)
    MCP_TOKENS   prístupové kľúče (čiarkou), default = API_KEYS
    DZ_API_URL   default http://127.0.0.1:5088, DZ_API_KEY default = prvý z API_KEYS
   Adresa konektora: https://<host>/mcp/<kľúč>  — claude.ai nevie poslať vlastnú hlavičku, kľúč je preto
   v ceste. Iní klienti môžu poslať Authorization: Bearer <kľúč> na https://<host>/mcp.
   Bez platného kľúča server odpovie 404. /health vráti „ok“ (kontrola reverzného proxy).

Inštalácia:  pip install -r requirements-mcp.txt  (v Docker image je)
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError  # text sa zobrazí AI (RuntimeError SDK skryje)

server = MCPServer(
    name="dz-news",
    instructions=(
        "Prístup k článkom médií o vzťahoch Slovenska s Alžírskom, Tuniskom, Nigerom, Mauritániou a Senegalom, "
        "ktoré zbiera aplikácia DZ News Monitor. "
        "Krajina sa volí parametrom country (v zadanie_prehladu krajina): dz = Alžírsko, tn = Tunisko, ne = Niger, "
        "mr = Mauritánia, sn = Senegal, all = všetky. Bez neho dostaneš LEN Alžírsko — keď sa používateľ pýta "
        "na inú krajinu alebo na všetky, vždy ho uveď. "
        "Vyradené články (šport, bez slovenského kontextu, duplikáty) sa nevracajú. "
        "Najprv použi list_articles (predvolene posledných 7 dní), detail a celý text získaš cez get_article. "
        "Ak článok nemá text (has_text = false, fetch_error uvádza dôvod), stiahni stránku z poľa url najprv "
        "vlastným nástrojom na čítanie webu; až keď to zlyhá (blokovanie, 403), použi fetch_article_page — stiahne "
        "ju zo servera aplikácie; pri method = page_text je v texte aj menu webu, vyber z neho len článok. "
        "Keď používateľ chce prehľad / súhrn / čo sa udialo (aj krátko, napr. „prehľad 14 dní, plyn“), "
        "najprv zavolaj zadanie_prehladu(dni, zameranie, krajina) a postupuj presne podľa vráteného zadania — "
        "databáza je len jeden zdroj, hľadaj aj sám na webe. "
        "Kópie (ten istý text pod inou URL) sú v list_articles zlúčené v poli copies — ich text nečítaj. "
        "Arabské články majú francúzsky preklad v poliach *_fr. Odpovedaj po slovensky, ak používateľ nepíše inak."
    ),
)


def _csv_env(name: str) -> list[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


def _get(path: str, params: dict[str, Any] | None = None) -> dict:
    base = os.getenv("DZ_API_URL", "").rstrip("/")
    key = os.getenv("DZ_API_KEY", "") or next(iter(_csv_env("API_KEYS")), "")
    if not base or not key:
        raise ToolError("Nastav DZ_API_URL a DZ_API_KEY v konfigurácii MCP servera")
    clean = {k: v for k, v in (params or {}).items() if v not in (None, "", [])}
    url = f"{base}/api{path}" + (f"?{urllib.parse.urlencode(clean)}" if clean else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(body).get("error", body)
        except ValueError:
            msg = body[:300]
        raise ToolError(f"API {e.code}: {msg}") from None
    except urllib.error.URLError as e:
        raise ToolError(f"Aplikácia nedostupná ({base}): {e.reason}") from None


@server.tool()
def list_articles(
    date_from: str | None = None,
    date_to: str | None = None,
    date_field: str = "found",
    relevance: str = "relevant,unrated",
    topic: str | None = None,
    lang: str | None = None,
    source: str | None = None,
    has_text: bool = False,
    include_text: bool = False,
    max_chars: int = 4000,
    include_copies: bool = False,
    limit: int = 50,
    offset: int = 0,
    country: str = "dz",
) -> dict:
    """Zoznam článkov za obdobie (predvolene posledných 7 dní, len Alžírsko), najnovšie prvé.

    Args:
        date_from: od dátumu YYYY-MM-DD (predvolene date_to − 7 dní)
        date_to: do dátumu YYYY-MM-DD vrátane (predvolene dnes)
        date_field: "found" = kedy aplikácia článok našla, "published" = dátum publikácie
        relevance: čiarkou oddelené: relevant, unrated, irrelevant, all
        topic: čiarkou oddelené témy: politics, economy, security
        lang: čiarkou oddelené jazyky, napr. "ar,fr"
        source: čiarkou oddelené domény zdrojov, napr. "aps.dz"
        has_text: len články so stiahnutým textom
        include_text: pridať text článku (text, text_fr) skrátený na max_chars
        max_chars: max. dĺžka textu pri include_text
        include_copies: vrátiť aj kópie samostatne (predvolene zlúčené: článok s rovnakým textom pod inou
            URL je len v poli `copies` najdlhšej verzie — jeho text nečítaj, stačí uviesť odkaz)
        limit: počet článkov (max 200)
        offset: posun pre stránkovanie
        country: krajina článku (určuje ju médium, ktoré ho vydalo): dz = Alžírsko (predvolene), tn = Tunisko,
            ne = Niger, mr = Mauritánia, sn = Senegal, all = všetky, none = nezaradené. Krajiny článku sú v poli
            `countries`. Iné krajiny než Alžírsko sa zbierajú až od konca decembra 2026.
    """
    return _get("/articles", {
        "from": date_from, "to": date_to, "date_field": date_field, "relevance": relevance,
        "topic": topic, "lang": lang, "source": source,
        "has_text": "1" if has_text else None, "include_text": "1" if include_text else None,
        "max_chars": max_chars if include_text else None,
        "copies": "1" if include_copies else None, "limit": limit, "offset": offset,
        "country": country.strip().lower(),
    })


@server.tool()
def get_article(article_id: int) -> dict:
    """Detail jedného článku vrátane celého textu (originál aj francúzsky preklad) a krajín (`countries`)."""
    return _get(f"/articles/{article_id}")


@server.tool()
def fetch_article_page(article_id: int, max_chars: int = 20000) -> dict:
    """Stiahne pôvodnú stránku článku teraz (zo servera aplikácie na Slovensku) a vráti jej text.

    Záložná možnosť: keď článok nemá uložený text (has_text = false) a stránku z jeho url sa nepodarilo
    otvoriť vlastným nástrojom na čítanie webu. Server obchádza časť ochrán proti robotom. Nič neukladá. method: "article" = hlavný text,
    "page_text" = celá stránka vrátane menu (vyber z nej článok), "pdf" = strany PDF so zmienkou o Slovensku.
    Niektoré alžírske weby (aps.dz, elmoudjahid.dz) prístup zo Slovenska blokujú — vtedy vráti chybu.

    Args:
        article_id: ID článku zo zoznamu
        max_chars: max. dĺžka vráteného textu
    """
    return _get(f"/articles/{article_id}/page", {"max_chars": max_chars})


@server.tool()
def get_filters() -> dict:
    """Dostupné hodnoty filtrov: krajiny (parameter country), témy, relevancia, jazyky a najčastejšie zdroje."""
    return _get("/meta")


# ── zadanie prehľadu (MCP prompt — v Claude cez „+“ → DZ News) ──────────────────

def _search_terms() -> dict:
    """Termíny a preferované zdroje z config/ (rovnaké ako hľadá aplikácia); bez súborov prázdne."""
    from pathlib import Path
    base = Path(__file__).resolve().parent / "config"
    out = {}
    for name, key in (("search_terms.json", None), ("sources.json", "preferred")):
        try:
            data = json.loads((base / name).read_text(encoding="utf-8"))
            out.update(data if key is None else {key: data.get(key, [])})
        except (OSError, ValueError):
            pass
    return out


def _country_config() -> list[dict]:
    """Sledované krajiny z config/countries.json, prvá je predvolená; bez súboru (stdio režim) len Alžírsko."""
    from pathlib import Path
    try:
        data = json.loads((Path(__file__).resolve().parent / "config" / "countries.json").read_text(encoding="utf-8"))
        return sorted(data["countries"], key=lambda c: c["code"] != data["default"])
    except (OSError, ValueError, KeyError):
        return [{"code": "dz", "name": "Alžírsko"}]


# ako krajinu môže napísať používateľ alebo AI navyše k názvu a search_terms z konfigurácie
_COUNTRY_ALIASES = {"algerie": "dz", "algeria": "dz", "alzir": "dz", "tunis": "tn", "mauretania": "mr"}
_ALL_COUNTRIES = {"all", "vsetky", "vsetky krajiny", "vsetko"}


def _plain_text(value: str) -> str:
    """Malé písmená bez diakritiky („Alžírsko“ → „alzirsko“)."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c)).strip().lower()


def pick_countries(krajina: str = "") -> list[dict]:
    """Krajiny podľa kódu alebo názvu; prázdne = predvolená (Alžírsko), all / všetky = všetky."""
    known, wanted = _country_config(), _plain_text(krajina or "")
    if not wanted:
        return known[:1]
    if wanted in _ALL_COUNTRIES:
        return known
    for c in known:
        if wanted in {c["code"], *map(_plain_text, [c["name"], *c.get("search_terms", [])])} \
                or _COUNTRY_ALIASES.get(wanted) == c["code"]:
            return [c]
    raise ToolError(f"Neznáma krajina: {krajina} (dostupné: "
                    + ", ".join(f"{c['code']} = {c['name']}" for c in known) + ", all = všetky)")


def _web_search_lines(selected: list[dict], cfg: dict) -> str:
    """Výrazy a médiá na vlastné hľadanie, riadok na krajinu."""
    lines = []
    for c in selected:
        if c["code"] == "dz":
            terms = cfg.get("algeria") or ["Algérie", "الجزائر"]
            media = cfg.get("preferred") or ["aps.dz", "elmoudjahid.dz", "elwatan.com", "tsa-algerie.com"]
            media = [*media, "mfa.gov.dz", "embbratislava.mfa.gov.dz"]
        else:
            terms = c.get("search_terms") or [c["name"]]
            media = [*c.get("media", []), *c.get("domains", []), "weby vlády a ministerstva zahraničných vecí"]
        lines.append(f"   - {c['name']}: [{', '.join(terms)}]; médiá: {', '.join(media)}")
    return "\n".join(lines)


def build_overview_prompt(dni: str = "7", zameranie: str = "", krajina: str = "") -> str:
    from datetime import date, timedelta
    try:
        days = max(1, min(int(str(dni).strip() or 7), 366))
    except ValueError:
        days = 7
    selected = pick_countries(krajina)
    many = len(selected) > 1
    only_dz = [c["code"] for c in selected] == ["dz"]
    names = ", ".join(c["name"] for c in selected)
    code = "all" if many else selected[0]["code"]
    date_to = date.today()
    date_from = date_to - timedelta(days=days)
    cfg = _search_terms()
    sk = ", ".join(cfg.get("slovakia") or ["Slovaquie", "Slovakia", "سلوفاكيا", "Bratislava"])
    focus = f"\n**Zameranie:** {zameranie.strip()} — tomuto daj prednosť, ostatné stručne.\n" if zameranie.strip() else ""

    subject = f"vzťahov Slovenska s krajinami **{names}**" if many else f"vzťahov **Slovensko–{names}**"
    partner = "so sledovanou krajinou" if many else f"s krajinou {names}"
    multilateral = ("EÚ, OSN, Palestína, Západná Sahara, energetika EÚ" if only_dz else
                    "EÚ, OSN, Sahel, migrácia, Palestína, Západná Sahara")
    embassy = "Veľvyslanectvo SR v Alžíri" if only_dz else "veľvyslanectvo SR, do ktorého pôsobnosti krajina patrí"
    # nové krajiny sa zbierajú až od nasadenia, staršie články v DB nie sú
    new_note = "" if only_dz else (
        "\n   Iné krajiny než Alžírsko sa zbierajú až od konca decembra 2026 a hľadajú sa každý druhý deň — "
        "pri nich je\n   vlastné hľadanie na webe dôležitejšie; prázdny výsledok z DB neznamená, že sa nič nestalo.")
    all_note = "" if not many else (
        "\n   Pole `countries` hovorí, ku ktorej krajine článok patrí (krajina média, ktoré ho vydalo); "
        "prázdne = nezaradený,\n   krajinu urči podľa obsahu.")
    if many:
        events = (f"2. **Udalosti podľa krajín** ({' · '.join(c['name'] for c in selected)}) — každá krajina má vlastnú časť,\n"
                  "   v nej témy (Diplomacia · Ekonomika a energetika · Ostatné); krajina bez udalostí: „bez udalostí“.\n"
                  "   Udalosť týkajúcu sa viacerých krajín uveď raz a ostatné krajiny pri nej spomeň. Pri každej udalosti:")
    else:
        events = "2. **Udalosti podľa tém** (Diplomacia · Ekonomika a energetika · Ostatné), pri každej:"
    return f"""Priprav prehľad {subject} za obdobie **{date_from:%d.%m.%Y} – {date_to:%d.%m.%Y}** ({days} {"deň" if days == 1 else "dni" if days < 5 else "dní"}).
{focus}
## Čo do prehľadu patrí
- diplomacia: návštevy, rokovania, telefonáty, listy a blahoželania ústavných činiteľov a ministrov,
  veľvyslanci (akreditácia, stretnutia), politické konzultácie, spoločné komisie
- zmluvy, memorandá, dohody (aj pripravované)
- ekonomika: obchod, investície, slovenské firmy v krajine, veľtrhy a podnikateľské misie, energetika{" (plyn)" if only_dz else ""},
  doprava, zdravotníctvo, obranný priemysel
- vzdelávanie, veda, kultúra, štipendiá, konzulárne a vízové veci
- multilaterálne: keď sa **výslovne** spomína Slovensko alebo jeho postoj ({multilateral})

## Čo nepatrí
- šport (aj keď hrá slovenský tím proti tímu z krajiny), reklamy, inzeráty, stránky bez obsahu
- voľby diaspóry (volebné obvody v zahraničí), kde je Slovensko len v zozname krajín
- Slovensko len ako slovo bez súvisu {partner} (napr. článok o Slovensku a inej krajine)
- **okrajové zmienky** (Slovensko v zozname krajín na veľtrhu a pod.) — nevyhadzuj, daj ich do samostatnej sekcie

## Zdroje — použi oba
1. **MCP DZ News** (táto aplikácia; zbiera Google News{" a stránky MZV Alžírska" if only_dz or many else ""}):
   `list_articles(date_from="{date_from}", date_to="{date_to}", country="{code}")`, pri potrebe ďalšie strany (`offset`).
   Text cez `get_article`; ak `has_text` = false, stiahni `url` vlastným nástrojom na čítanie webu
   a až keď to zlyhá, `fetch_article_page`. Arabské články majú francúzsky preklad (`text_fr`).{all_note}{new_note}
2. **Vlastné hľadanie na webe** — databáza nie je úplná. Hľadaj po francúzsky, arabsky a anglicky
   kombinácie [{sk}] × výrazy krajiny:
{_web_search_lines(selected, cfg)}
   Slovenské zdroje: mzv.sk (aj {embassy}), teraz.sk / TASR, vlada.gov.sk, prezident.sk,
   SARIO. Berie sa len to, čo vyšlo v danom období.

## Výstup (po slovensky)
1. **Zhrnutie** — 3–5 viet: najdôležitejšie udalosti obdobia; ak sa nič podstatné nestalo, povedz to.
{events}
   dátum (dd.mm.rrrr) — 1–2 vety čo sa stalo — zdroj (doména, odkaz) — `[DB #id]` alebo `[web]`.
   Rovnakú udalosť z viacerých médií spoj do jednej položky so všetkými odkazmi.
3. **Okrajové zmienky** — krátky zoznam.
4. **Nájdené mimo DB** — relevantné články z webu, ktoré v DZ News chýbajú (odkaz + doména).
5. **Poznámky k DB** — články z DZ News, ktoré podľa pravidiel vyššie nie sú relevantné (`#id` + prečo).

Uvádzaj len to, čo máš doložené zdrojom; pri neistote (dátum, kto, čo) to napíš. Nevymýšľaj odkazy."""


@server.prompt(name="prehlad_sk_dz", title="Prehľad SK–DZ a ďalšie krajiny",
               description="Prehľad vzťahov Slovenska s Alžírskom (alebo Tuniskom, Nigerom, Mauritániou, Senegalom, "
                           "prípadne všetkými) za posledné dni: DZ News + vlastné hľadanie na webe")
def prehlad_sk_dz(dni: str = "7", zameranie: str = "", krajina: str = "") -> str:
    """Zadanie prehľadu.

    Args:
        dni: počet dní dozadu (predvolene 7)
        zameranie: voliteľné — napr. „ekonomika“, „návšteva ministra“, „plyn“
        krajina: voliteľné — dz (predvolene), tn, ne, mr, sn alebo názov krajiny; all = všetky
    """
    return build_overview_prompt(dni, zameranie, krajina)


@server.tool()
def zadanie_prehladu(dni: int = 7, zameranie: str = "", krajina: str = "") -> str:
    """Úplné zadanie prehľadu vzťahov Slovenska so sledovanou krajinou (čo patrí/nepatrí, zdroje, formát výstupu).

    Zavolaj ako prvé, keď používateľ chce prehľad alebo súhrn za obdobie, a potom postupuj podľa neho.

    Args:
        dni: počet dní dozadu (predvolene 7)
        zameranie: voliteľné — napr. „ekonomika“, „plyn“, „návšteva ministra“ (krajinu sem nepíš)
        krajina: dz = Alžírsko (predvolene), tn = Tunisko, ne = Niger, mr = Mauritánia, sn = Senegal, all = všetky
    """
    return build_overview_prompt(str(dni), zameranie, krajina)


# ── vzdialený režim (HTTP) ─────────────────────────────────────────────────────

MCP_PATH = "/mcp"


class TokenAuth:
    """ASGI obal: pustí len /mcp/<kľúč> (prepíše na /mcp) alebo /mcp s Authorization: Bearer <kľúč>."""

    def __init__(self, app, tokens: list[str]):
        if not tokens:
            raise SystemExit("Chýba MCP_TOKENS (alebo API_KEYS) — vzdialený MCP server bez kľúča nespustím")
        self.app, self.tokens = app, tokens

    def _valid(self, given: str) -> bool:
        import hmac
        return bool(given) and any(hmac.compare_digest(given.encode(), t.encode()) for t in self.tokens)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":                      # lifespan — spúšťa správcu MCP relácií
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/") or "/"
        if path == "/health":
            return await self._plain(send, 200, b"ok")
        parts = path.split("/")                          # ['', 'mcp', '<kľúč>']
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if (len(parts) == 3 and parts[1] == MCP_PATH[1:] and self._valid(parts[2])) or \
                (path == MCP_PATH and self._valid(bearer)):
            scope = {**scope, "path": MCP_PATH, "raw_path": MCP_PATH.encode()}
            return await self.app(scope, receive, send)
        return await self._plain(send, 404, b"Not Found")   # neprezradí, že tu MCP server je

    @staticmethod
    async def _plain(send, status: int, body: bytes):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def http_app():
    from mcp.server.transport_security import TransportSecuritySettings
    os.environ.setdefault("DZ_API_URL", "http://127.0.0.1:5088")
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,       # každá požiadavka samostatne — prežije reštart kontajnera aj viac klientov
        json_response=True,
        # ochrana pred DNS rebinding je pre servery bez autentifikácie na localhoste; tu je kľúč a reverzný proxy
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return TokenAuth(app, _csv_env("MCP_TOKENS") or _csv_env("API_KEYS"))


if __name__ == "__main__":
    import sys
    if "--http" in sys.argv:
        import uvicorn
        uvicorn.run(http_app(), host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "5090")),
                    proxy_headers=True, forwarded_allow_ips="127.0.0.1",
                    access_log=False)   # access log by vypísal cestu aj s kľúčom (/mcp/<kľúč>)
    else:
        server.run()  # stdio
