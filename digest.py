"""Podoba denného e-mailu: ten istý obsah ako HTML (nadpisy, titulok = odkaz) a ako obyčajný text pre staršie programy.

Články sú slovníky zo scheduler.fetch_todays_articles() / fetch_reseen_articles():
title, snippet, url, lang, published, countries, ai (1/0/None), ai_reason, id.

PUBLIC_URL (.env, napr. https://news.example.sk) je adresa webu. Bez nej v e-maile nie sú odkazy na web aplikácie
(nastavenia účtu, záznam článku) — scheduler ju sám nepozná.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime
from html import escape
from urllib.parse import urlparse

from text_filters import language_name

DAYS = ("pondelok", "utorok", "streda", "štvrtok", "piatok", "sobota", "nedeľa")
MONTHS = ("januára", "februára", "marca", "apríla", "mája", "júna", "júla", "augusta", "septembra", "októbra",
          "novembra", "decembra")
UNASSIGNED = "Nezaradené"
SNIPPET_CHARS = 260
NOTE = ("Prehľad zostavuje automaticky systém DZ News z verejne dostupných zdrojov. "
        "Hodnotenie relevantnosti je strojové a má orientačný charakter.")


@dataclass
class Digest:
    new: list[dict]
    reseen: list[dict] = field(default_factory=list)
    unverified: list[dict] = field(default_factory=list)
    # (veta, podrobnosti) — len pre správcu; podrobnosť je text alebo (text, odkaz)
    alerts: list[tuple[str, list[str | tuple[str, str | None]]]] = field(default_factory=list)
    tech: list[tuple[str, str]] = field(default_factory=list)             # (názov, hodnota) — len pre správcu
    subscriber: bool = False
    day: date = field(default_factory=date.today)


# ── pomocné ───────────────────────────────────────────────────────────────────

def public_url() -> str | None:
    url = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    return url if urlparse(url).scheme in ("http", "https") and urlparse(url).netloc else None


def long_date(d: date) -> str:
    return f"{DAYS[d.weekday()]} {d.day}. {MONTHS[d.month - 1]} {d.year}"


def short_date(d: date | datetime) -> str:
    return f"{d.day}. {d.month}. {d.year}"


def shorten(text: str | None, limit: int = SNIPPET_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.–-") + "…"


def group_by_country(articles: list[dict]) -> list[tuple[str | None, list[dict]]]:
    """[(krajina, články)] v poradí z konfigurácie, v krajine strojovo nerelevantné na konci.

    Článok s viacerými krajinami je len pri prvej z nich. Bez údajov o krajinách (chýba migrácia 006) jedna skupina bez názvu.
    """
    articles = sorted(articles, key=lambda a: a.get("ai") == 0)
    if not any("countries" in a for a in articles):
        return [(None, articles)] if articles else []
    from countries import names
    groups: dict[str, list[dict]] = {}
    for a in articles:
        groups.setdefault((a.get("countries") or [UNASSIGNED])[0], []).append(a)
    return [(n, groups[n]) for n in (*names().values(), UNASSIGNED) if n in groups]


def empty_countries(articles: list[dict]) -> str:
    """„Niger, Senegal“ — krajiny bez nového článku, aby bolo jasné, že nevypadli."""
    if not any("countries" in a for a in articles):
        return ""
    from countries import names
    seen = {n for a in articles for n in a.get("countries") or []}
    return ", ".join(n for n in names().values() if n not in seen)


def _domain(a: dict) -> str:
    return urlparse(a.get("url") or "").netloc.lower().removeprefix("www.")


def _meta(a: dict) -> list[str]:
    """Zdroj, jazyk, dátum a ďalšie krajiny článku."""
    lang, published = a.get("lang"), a.get("published")
    parts = [_domain(a), language_name(lang) if lang and lang != "?" else "", short_date(published) if published else ""]
    if len(a.get("countries") or []) > 1:
        parts.append("týka sa aj: " + ", ".join(a["countries"][1:]))
    return [p for p in parts if p]


def _assessment(a: dict, reason: bool) -> str:
    if a.get("ai") is None:
        return ""
    label = "relevantné" if a["ai"] else "pravdepodobne nerelevantné"
    return label + (f" – {a['ai_reason']}" if reason and a.get("ai_reason") else "")


def _sections(d: Digest) -> list[tuple[str, str, list[dict], bool]]:
    """(nadpis, vysvetlenie, články, podrobne?) — prázdne časti sa vynechajú."""
    return [x for x in (
        ("Nové články", "", d.new, True),
        ("Na overenie", "Spomínajú Slovensko, text sa však nepodarilo stiahnuť.", d.unverified, False),
        ("Opätovne zaznamenané", "Staršie články, ktoré sa vo vyhľadávaní objavili znova.", d.reseen, False),
    ) if x[2]]


def _summary(d: Digest) -> str:
    parts = [f"Nové články: {len(d.new)}"]
    if d.unverified:
        parts.append(f"na overenie: {len(d.unverified)}")
    if d.reseen:
        parts.append(f"opätovne zaznamenané: {len(d.reseen)}")
    return " · ".join(parts)


def _account_label(d: Digest) -> str:
    return "Nastavenia účtu a zrušenie odberu" if d.subscriber else "Nastavenia účtu"


def subject(d: Digest, warning: str = "") -> str:
    return (f"⚠ {warning} – " if warning else "") + f"DZ News – prehľad médií {short_date(d.day)}, nové články: {len(d.new)}"


# ── obyčajný text ─────────────────────────────────────────────────────────────

def render_text(d: Digest) -> str:
    base = public_url()
    out = ["PREHĽAD MÉDIÍ – SLOVENSKO", long_date(d.day), "", _summary(d)]
    empty = empty_countries(d.new + d.unverified)
    if empty:
        out.append(f"Bez nových článkov: {empty}")
    if d.alerts:
        out += ["", "UPOZORNENIA"]
        for sentence, details in d.alerts:
            out += [f"! {sentence}", *(f"    {x if isinstance(x, str) else ' '.join(filter(None, x))}" for x in details)]
    for heading, note, articles, detailed in _sections(d):
        out += ["", "", f"{heading.upper()} ({len(articles)})", *([note] if note else [])]
        i = 0
        for country, items in group_by_country(articles):
            out += ["", *([f"{country} ({len(items)})"] if country else [])]
            for a in items:
                i += 1
                out.append(f"{i}. {a.get('title') or '(bez názvu)'}")
                out.append("   " + " · ".join(_meta(a)))
                if detailed and a.get("snippet"):
                    out.append("   " + shorten(a["snippet"]))
                assessment = _assessment(a, reason=detailed)
                if assessment:
                    out.append(f"   Hodnotenie AI: {assessment}")
                out.append(f"   {a.get('url') or ''}")
    if d.tech:
        out += ["", "", "TECHNICKÝ SÚHRN", *(f"{k}: {v}" for k, v in d.tech)]
    out += ["", "--", NOTE]
    if base:
        out.append(f"{_account_label(d)}: {base}/account/password")
    elif d.subscriber:
        out.append("Odber zrušíte v aplikácii DZ News, v hornom menu „Môj účet“.")
    return "\n".join(out)


# ── HTML ──────────────────────────────────────────────────────────────────────
# Štýly sú priamo v značkách a rozloženie v tabuľke: Outlook a Gmail iné spoľahlivo nezobrazia.

_FONT = "font-family:'Segoe UI',Arial,Helvetica,sans-serif;"
_NAVY, _INK, _GREY, _LINE = "#1f3a5f", "#1c2430", "#667085", "#dfe4ea"


def _link(url: str | None, text: str, style: str) -> str:
    if urlparse(url or "").scheme not in ("http", "https"):
        return f'<span style="{style}">{escape(text)}</span>'
    return f'<a href="{escape(url, quote=True)}" style="{style}">{escape(text)}</a>'


def _html_article(a: dict, detailed: bool, base: str | None) -> str:
    dim = a.get("ai") == 0
    color, weight = (_GREY, "normal") if dim else (_NAVY, "600")
    title = _link(a.get("url"), a.get("title") or "(bez názvu)",
                  f"color:{color};font-size:15px;line-height:21px;font-weight:{weight};text-decoration:underline;")
    meta = " &middot; ".join(escape(m) for m in _meta(a))
    if base and a.get("id"):
        meta += " &middot; " + _link(f"{base}/article/{a['id']}", "záznam v DZ News", f"color:{_GREY};text-decoration:underline;")
    out = f'<div dir="auto">{title}</div><div style="color:{_GREY};font-size:12px;line-height:18px;padding-top:2px;">{meta}</div>'
    if detailed and a.get("snippet"):
        out += (f'<div dir="auto" style="color:{_INK};font-size:13px;line-height:19px;padding-top:4px;">'
                f'{escape(shorten(a["snippet"]))}</div>')
    assessment = _assessment(a, reason=detailed)
    if assessment:
        out += (f'<div style="color:{_GREY if dim else "#256b45"};font-size:12px;line-height:18px;padding-top:4px;">'
                f'Hodnotenie AI: {escape(assessment)}</div>')
    return f'<tr><td style="padding:9px 0;border-bottom:1px solid {_LINE};">{out}</td></tr>'


def _html_section(heading: str, note: str, articles: list[dict], detailed: bool, base: str | None) -> str:
    rows = ""
    for country, items in group_by_country(articles):
        if country:
            rows += (f'<tr><td style="padding:14px 0 2px;color:{_INK};font-size:12px;line-height:18px;font-weight:bold;'
                     f'letter-spacing:.06em;text-transform:uppercase;">{escape(country)} '
                     f'<span style="color:{_GREY};font-weight:normal;">({len(items)})</span></td></tr>')
        rows += "".join(_html_article(a, detailed, base) for a in items)
    note = f'<div style="color:{_GREY};font-size:12px;line-height:18px;padding-top:2px;">{escape(note)}</div>' if note else ""
    return (f'<tr><td style="padding:22px 28px 0;"><div style="color:{_NAVY};font-size:17px;line-height:23px;font-weight:600;'
            f'border-bottom:2px solid {_NAVY};padding-bottom:5px;">{escape(heading)} ({len(articles)})</div>{note}'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table></td></tr>')


def render_html(d: Digest) -> str:
    base = public_url()
    body = (f'<tr><td style="background:{_NAVY};padding:20px 28px;">'
            f'<div style="color:#ffffff;font-size:20px;line-height:27px;font-weight:600;">Prehľad médií – Slovensko</div>'
            f'<div style="color:#c9d5e3;font-size:13px;line-height:19px;">{escape(long_date(d.day))}</div></td></tr>')
    empty = empty_countries(d.new + d.unverified)
    empty = (f'<div style="color:{_GREY};font-size:13px;line-height:19px;padding-top:2px;">Bez nových článkov: {escape(empty)}</div>'
             if empty else "")
    body += (f'<tr><td style="padding:16px 28px 0;color:{_INK};font-size:14px;line-height:20px;">'
             f'<strong>{escape(_summary(d))}</strong>{empty}</td></tr>')
    if d.alerts:
        items = "".join(f'<div style="padding-top:4px;"><strong>{escape(sentence)}</strong>'
                        + "".join("<br>" + (escape(x) if isinstance(x, str) else _link(x[1], x[0], f"color:{_INK};"))
                                  for x in details) + "</div>" for sentence, details in d.alerts)
        body += (f'<tr><td style="padding:16px 28px 0;"><div style="background:#fff6e5;border-left:4px solid #d98e04;padding:8px 14px 12px;'
                 f'color:{_INK};font-size:13px;line-height:19px;">{items}</div></td></tr>')
    body += "".join(_html_section(*x, base) for x in _sections(d))
    if d.tech:
        rows = "".join(f'<tr><td valign="top" style="color:{_GREY};padding:3px 14px 3px 0;white-space:nowrap;">{escape(k)}</td>'
                       f'<td style="color:{_INK};padding:3px 0;">{escape(v)}</td></tr>' for k, v in d.tech)
        body += (f'<tr><td style="padding:26px 28px 0;"><div style="background:#f5f7fa;padding:12px 16px;">'
                 f'<div style="color:{_INK};font-size:13px;line-height:19px;font-weight:600;padding-bottom:4px;">Technický súhrn</div>'
                 f'<table role="presentation" cellpadding="0" cellspacing="0" style="font-size:12px;line-height:17px;">{rows}</table>'
                 f'</div></td></tr>')
    links = f"color:{_NAVY};text-decoration:underline;"
    if base:
        footer = (_link(f"{base}/account/password", _account_label(d), links) + " &nbsp;|&nbsp; "
                  + _link(base, "Otvoriť DZ News", links))
    else:
        footer = "Odber zrušíte v aplikácii DZ News, v hornom menu „Môj účet“." if d.subscriber else ""
    body += (f'<tr><td style="padding:24px 28px 24px;"><div style="border-top:1px solid {_LINE};padding-top:12px;color:{_GREY};'
             f'font-size:12px;line-height:18px;">{escape(NOTE)}<div style="padding-top:8px;">{footer}</div></div></td></tr>')
    return ('<!doctype html><html lang="sk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<meta name="color-scheme" content="light"></head>'
            f'<body style="margin:0;padding:0;background:#eef1f5;{_FONT}">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef1f5;"><tr>'
            '<td align="center" style="padding:20px 10px;">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="max-width:680px;background:#ffffff;border:1px solid {_LINE};text-align:left;{_FONT}">'
            f"{body}</table></td></tr></table></body></html>")
