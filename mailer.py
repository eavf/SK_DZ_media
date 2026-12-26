"""Odoslanie jedného e-mailu cez SMTP z .env (žiadosti o účet, denný prehľad odberateľom).

Úplný denný súhrn na NOTIFY_TO posiela scheduler.send_notification().
"""
from __future__ import annotations

import base64
import logging
import smtplib
from email.message import EmailMessage

from config.config import get_settings

logger = logging.getLogger("mailer")


def send(to: str, subject: str, body: str, html: str | None = None) -> bool:
    """True = odovzdané SMTP serveru. Chyba sa len zaloguje (bez adresy príjemcu)."""
    s = get_settings()
    if not s.smtp_host or not to:
        logger.info("E-mail „%s“ sa neposlal: SMTP alebo príjemca nie je nastavený.", subject)
        return False
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_user, to
        msg.set_content(body)
        if html:
            msg.add_alternative(html, subtype="html")
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as srv:
            srv.ehlo()
            srv.starttls()
            srv.ehlo()
            cred = base64.b64encode(f"\x00{s.smtp_user}\x00{s.smtp_pass}".encode("utf-8")).decode("ascii")
            code, _ = srv.docmd("AUTH PLAIN", cred)
            if code != 235:
                raise smtplib.SMTPException(f"prihlásenie odmietnuté, kód {code}")
            srv.send_message(msg)
        return True
    except Exception as e:
        logger.error("E-mail „%s“ sa nepodarilo odoslať: %s", subject, type(e).__name__)
        return False
