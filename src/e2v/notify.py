from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

import requests

from .config import env

log = logging.getLogger(__name__)


NEEDS = {"ntfy": ("NTFY_TOPIC",), "telegram": ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"),
         "email": ("SMTP_USER", "SMTP_PASSWORD", "NOTIFY_EMAIL_TO")}


def notify(method: str, title: str, message: str) -> str | None:
    """Send a notification. Never raises; returns why it was not sent, or None if it was
    (or if `method` is none). The reason never holds the ntfy topic or the bot token."""
    if method == "none":
        log.info("[notify:none] %s\n%s", title, message)
        return None
    error = _send(method, title, message)
    if error:
        log.warning("Notification NOT sent (%s): %s\n%s", error, title, message)
    else:
        log.info("Notification sent (%s): %s", method, title)
    return error


def _send(method: str, title: str, message: str) -> str | None:
    if method not in NEEDS:
        return f"unknown notify.method '{method}' in config.yaml"
    missing = [n for n in NEEDS[method] if not env(n)]
    if missing:
        return f"{', '.join(missing)} not set in .env"
    try:
        if method == "ntfy":
            requests.post(f"https://ntfy.sh/{env('NTFY_TOPIC')}", data=message.encode(),
                          headers={"Title": title.encode("ascii", "ignore").decode()},
                          timeout=15).raise_for_status()
        elif method == "telegram":
            requests.post(f"https://api.telegram.org/bot{env('TELEGRAM_BOT_TOKEN')}/sendMessage",
                          json={"chat_id": env("TELEGRAM_CHAT_ID"), "text": f"{title}\n\n{message}",
                                "disable_web_page_preview": False}, timeout=15).raise_for_status()
        else:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = title, env("SMTP_USER"), env("NOTIFY_EMAIL_TO")
            msg.set_content(message)
            with smtplib.SMTP(env("SMTP_HOST", "smtp.gmail.com"), int(env("SMTP_PORT", "587"))) as s:
                s.starttls()
                s.login(env("SMTP_USER"), env("SMTP_PASSWORD"))
                s.send_message(msg)
    except requests.HTTPError as exc:
        return f"{method} answered HTTP {exc.response.status_code}"
    except Exception as exc:  # noqa: BLE001 - notification failure must not crash the run
        return f"{method}: {type(exc).__name__}"  # str(exc) can hold the URL with the topic
    return None
