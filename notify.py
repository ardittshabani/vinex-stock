"""Alerts and reports by email and/or Telegram (standard library only).

Channels are configured with environment variables; set one or both:

    Email     VINEX_SMTP_HOST, VINEX_SMTP_PORT (587 = STARTTLS, 465 = SSL), VINEX_SMTP_USER,
              VINEX_SMTP_PASSWORD, VINEX_SMTP_FROM (default: the user), VINEX_ALERT_EMAILS (comma separated)
    Telegram  VINEX_TELEGRAM_TOKEN (from @BotFather), VINEX_TELEGRAM_CHAT (chat or group id)

The scheduler sends the daily alerts once a day after the configured hour and the weekly report on
Mondays. What was already sent is remembered in the database, so a restart does not send twice.
"""
import json
import os
import smtplib
import ssl
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import date, datetime
from email.message import EmailMessage


class NotConfigured(Exception):
    pass


def _env(k, d=""):
    return os.environ.get(k, d).strip()


def channels():
    return {
        "email": bool(_env("VINEX_SMTP_HOST") and _env("VINEX_ALERT_EMAILS")),
        "telegram": bool(_env("VINEX_TELEGRAM_TOKEN") and _env("VINEX_TELEGRAM_CHAT")),
    }


def _send_email(subject, text, html=None):
    msg = EmailMessage()
    sender = _env("VINEX_SMTP_FROM") or _env("VINEX_SMTP_USER")
    msg["Subject"], msg["From"], msg["To"] = subject, sender, _env("VINEX_ALERT_EMAILS")
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    host, port = _env("VINEX_SMTP_HOST"), int(_env("VINEX_SMTP_PORT", "587") or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=20)
    else:
        server = smtplib.SMTP(host, port, timeout=20)
        server.starttls(context=ctx)
    try:
        if _env("VINEX_SMTP_USER"):
            server.login(_env("VINEX_SMTP_USER"), _env("VINEX_SMTP_PASSWORD"))
        server.send_message(msg)
    finally:
        server.quit()


def _send_telegram(subject, text):
    body = f"{subject}\n\n{text}"
    for i in range(0, len(body), 4000):           # Telegram messages are limited to 4096 characters
        data = urllib.parse.urlencode({"chat_id": _env("VINEX_TELEGRAM_CHAT"), "text": body[i:i + 4000]}).encode()
        url = f"https://api.telegram.org/bot{_env('VINEX_TELEGRAM_TOKEN')}/sendMessage"
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
            if r.status != 200:
                raise RuntimeError(f"Telegram HTTP {r.status}")


def send(subject, text, html=None):
    """Send on every configured channel. Returns {channel: "ok" | error text}."""
    ch = channels()
    if not any(ch.values()):
        raise NotConfigured("Asnjë kanal njoftimi nuk është konfiguruar (email ose Telegram).")
    out = {}
    for name, fn in (("email", lambda: _send_email(subject, text, html)), ("telegram", lambda: _send_telegram(subject, text))):
        if ch[name]:
            try:
                fn()
                out[name] = "ok"
            except Exception as e:                # one broken channel must not stop the other
                out[name] = f"{type(e).__name__}: {e}"
    return out


# ---------------------------------------------------------------- error alerts
_last_error_alert = [0.0]


def error_alert(path, exc):
    """An unexpected server error: alert at most once per 10 minutes, in the background."""
    if not any(channels().values()) or time.time() - _last_error_alert[0] < 600:
        return
    _last_error_alert[0] = time.time()
    text = f"{datetime.now():%Y-%m-%d %H:%M} {path}\n\n" + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-3000:]
    threading.Thread(target=lambda: _quiet(send, "Vinex Stock: gabim në server", text), daemon=True).start()


def _quiet(fn, *a):
    try:
        fn(*a)
    except Exception as e:
        print(f"[notify] {e}", flush=True)


# ---------------------------------------------------------------- scheduler
def start_scheduler(connect, get_setting, set_setting, daily, weekly):
    """daily(db) / weekly(db) return (subject, text, html) or None when there is nothing to say."""
    if _env("VINEX_NOTIFY_SCHEDULER", "1") == "0":
        return None

    def run_once(db):
        if not any(channels().values()):
            return
        now = datetime.now()
        if now.hour < int(get_setting(db, "alert_hour") or 7):
            return
        today = date.today().isoformat()
        jobs = [("notify:daily_sent", get_setting(db, "daily_alerts") == "1", daily)]
        if now.weekday() == 0:
            jobs.append(("notify:weekly_sent", get_setting(db, "weekly_report") == "1", weekly))
        for key, enabled, build in jobs:
            if not enabled or get_setting(db, key) == today:
                continue
            set_setting(db, key, today)               # mark first, so a failing channel does not resend every 10 minutes
            msg = build(db)
            if msg:
                result = send(*msg)
                print(f"[notify] {key}: {json.dumps(result)}", flush=True)

    def loop():
        time.sleep(90)
        while True:
            db = None
            try:
                db = connect()
                run_once(db)
            except Exception as e:
                print(f"[notify] failed: {e}", flush=True)
            finally:
                if db is not None:
                    db.close()
            time.sleep(600)

    t = threading.Thread(target=loop, name="vinex-notify", daemon=True)
    t.start()
    return t
