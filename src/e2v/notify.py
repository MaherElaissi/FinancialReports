from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

import requests

from .config import env

log = logging.getLogger(__name__)


def notify(method: str, title: str, message: str) -> None:
    try:
        if method == "ntfy" and env("NTFY_TOPIC"):
            requests.post(f"https://ntfy.sh/{env('NTFY_TOPIC')}", data=message.encode(),
                          headers={"Title": title.encode("ascii", "ignore").decode()}, timeout=15)
        elif method == "telegram" and env("TELEGRAM_BOT_TOKEN"):
            requests.post(f"https://api.telegram.org/bot{env('TELEGRAM_BOT_TOKEN')}/sendMessage",
                          json={"chat_id": env("TELEGRAM_CHAT_ID"), "text": f"{title}\n\n{message}",
                                "disable_web_page_preview": False}, timeout=15)
        elif method == "email" and env("SMTP_USER"):
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = title, env("SMTP_USER"), env("NOTIFY_EMAIL_TO")
            msg.set_content(message)
            with smtplib.SMTP(env("SMTP_HOST", "smtp.gmail.com"), int(env("SMTP_PORT", "587"))) as s:
                s.starttls()
                s.login(env("SMTP_USER"), env("SMTP_PASSWORD"))
                s.send_message(msg)
        else:
            log.info("[notify:%s] %s\n%s", method, title, message)
    except Exception as exc:  # noqa: BLE001 - notification failure must not crash the run
        log.error("Notification failed: %s", exc)
