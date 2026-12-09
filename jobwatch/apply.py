"""Sending the letters you approved in the bot, and the follow-up reminders.

Nothing here runs without your tap: the bot moves a letter to `queued` only on [Отправить]. `pump()` then sends
what the rules allow right now (config.yaml -> apply):
- tg_dm: a DM from your Telegram account (the collector's Telethon session), at most daily_tg_cap a day and
  only inside send_window. The rest stays queued for the next window. PeerFlood / FloodWait stops DMs till tomorrow.
- email: SMTP (SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD) with the CV from CV_PATH, inside send_window.
- manual: never queued, the bot gives you the link and the text.
"""

import asyncio
import json
import logging
import mimetypes
import os
import smtplib
import ssl
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from . import config, db, letters
from .sources import telegram

log = logging.getLogger("apply")
DEFAULTS = {"daily_tg_cap": 10, "send_window": "09:00-19:00", "timezone": "Asia/Almaty", "followup_days": 5}
TG_GAP = 120  # seconds between two DMs: not a burst of messages at the same second
_lock = asyncio.Lock()  # one pump at a time: a tap and the timer must not send the same row twice


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("apply") or {})}


def now_local(s: dict, now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(s["timezone"]))


def in_window(local: datetime, window: str) -> bool:
    start, end = (datetime.strptime(x.strip(), "%H:%M").time() for x in window.split("-"))
    return start <= local.time() < end


def day_start_utc(local: datetime) -> str:
    """Local midnight as the UTC "YYYY-MM-DD HH:MM:SS" SQLite stores: the daily cap counts by YOUR day."""
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def blocked(channel: str, s: dict, local: datetime, sent_today: int, tg_block_until: float = 0) -> str:
    """Why this letter cannot go right now; "" = it can."""
    if not in_window(local, s["send_window"]):
        return f"вне окна отправки {s['send_window']} ({s['timezone']})"
    if channel == "tg_dm":
        if tg_block_until > local.timestamp():
            return "Telegram ограничил ЛС (flood), жду до завтра"
        if sent_today >= int(s["daily_tg_cap"]):
            return f"дневной лимит ЛС {s['daily_tg_cap']} исчерпан"
    return ""


def ready(channel: str, cfg: dict | None = None) -> bool:
    """Is this sender configured at all? Not configured -> the bot treats the letter as manual."""
    if channel == "tg_dm":
        return bool(os.environ.get("TG_API_ID") and os.environ.get("TG_API_HASH")
                    and os.path.exists(telegram.SESSION + ".session"))
    if channel == "email":
        return all(os.environ.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "CV_PATH"))
    return False


CV_KINDS = ("Backend", "AIML", "Go", "Generalist")  # the scorer's `cv` field picks one per vacancy


def cv_file(v: db.Vacancy) -> str | None:
    """CV_PATH may contain {cv} and {lang}, e.g. /data/cv/Yerkebulan_Akbay_{cv}_CV_{lang}.pdf.
    Tries the scorer's pick in the vacancy language, then English, then Generalist. A plain path just works."""
    tpl = os.environ.get("CV_PATH", "")
    try:
        pick = (json.loads(v.llm or "{}").get("cv") or "").split("|")[0]  # the model sometimes answers "AIML|Backend"
    except ValueError:
        pick = None
    pick = pick if pick in CV_KINDS else "Generalist"
    lang = letters.language(v.text or v.title)
    for c, l in ((pick, lang), (pick, "en"), ("Generalist", lang), ("Generalist", "en")):
        path = tpl.format(cv=c, lang=l) if tpl else ""
        if path and os.path.exists(path):
            return path
    return None


def working_days(start: date, end: date) -> int:
    """Mon-Fri days after `start` up to and including `end`. Public holidays are not known."""
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        n += d.weekday() < 5
    return n


def _utc(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def due_followups(s: dict, local: datetime) -> list[db.Application]:
    """Sent letters (not follow-ups themselves) that waited followup_days working days without a follow-up."""
    return [
        a for a in db.applications_by_status("sent")
        if a.variant != "followup" and not a.followup_at and a.sent_at
        and working_days(_utc(a.sent_at).astimezone(local.tzinfo).date(), local.date()) >= int(s["followup_days"])
    ]


def followup_text(v: db.Vacancy) -> str:
    """Short and fixed on purpose: the first letter carried the substance. Edit it in the bot if you like."""
    if letters.language(v.text or v.title) == "ru":
        return f"Добрый день! Писал вам на прошлой неделе про «{v.title}». Вакансия ещё открыта? Удобно созвониться на 15 минут?"
    return f"Hi! I wrote to you last week about the {v.title} role. Is it still open? Would a 15-minute call work for you?"


def subject(v: db.Vacancy, followup: bool) -> str:
    base = ("Отклик: " if letters.language(v.text or v.title) == "ru" else "Application: ") + v.title
    return ("Re: " + base) if followup else base


# --- senders ---

async def send_tg(username: str, text: str, cv: str | None = None):
    async with telegram.session_lock(wait=300):
        client = telegram._client()
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError("telegram session is not authorized")
            await client.send_message(username, text, parse_mode=None)  # as typed: no markdown eating "_" / "*"
            if cv:
                await client.send_file(username, cv)
        finally:
            await client.disconnect()


def _send_email(to: str, subj: str, text: str, path: str):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = os.environ["SMTP_USER"], to, subj
    msg.set_content(text)
    with open(path, "rb") as f:  # no CV file -> the letter does not go out half-made
        maintype, subtype = (mimetypes.guess_type(path)[0] or "application/pdf").split("/")
        msg.add_attachment(f.read(), maintype=maintype, subtype=subtype, filename=os.path.basename(path))
    host, port = os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as smtp:
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as smtp:
            smtp.starttls(context=ctx)
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            smtp.send_message(msg)


async def send_email(to: str, subj: str, text: str, path: str):
    await asyncio.to_thread(_send_email, to, subj, text, path)


def _is_flood(e: Exception) -> bool:
    from telethon.errors import FloodWaitError, PeerFloodError

    return isinstance(e, (PeerFloodError, FloodWaitError))


async def pump(notify, cfg: dict | None = None) -> int:
    """Send what is queued and allowed now. notify(app, text) tells you what happened. Returns how many went."""
    s = settings(cfg or config.load())
    sent = 0
    async with _lock:
        tg_done = False  # at most one DM per pump: the timer spaces them out
        for a in db.applications_by_status("queued"):
            local = now_local(s)
            today = db.sent_since("tg_dm", day_start_utc(local)) if a.channel == "tg_dm" else 0
            why = blocked(a.channel, s, local, today, db.cursor_get("apply:tg_block_until") or 0)
            if a.channel == "tg_dm" and (tg_done or time.time() - (db.cursor_get("apply:tg_last") or 0) < TG_GAP):
                why = why or "пауза между ЛС"
            if why:
                continue
            v = db.get(a.vacancy_id)
            try:
                if a.channel == "tg_dm":
                    tg_done = True
                    db.cursor_set("apply:tg_last", int(time.time()))
                    await send_tg(a.contact, a.letter, None if a.variant == "followup" else cv_file(v))
                elif a.channel == "email":
                    cv = cv_file(v)
                    if not cv:  # no CV file -> the letter does not go out half-made
                        raise FileNotFoundError(f"no CV for CV_PATH={os.environ.get('CV_PATH')}")
                    await send_email(a.contact, subject(v, a.variant == "followup"), a.letter, cv)
                else:  # manual rows are never queued; be safe
                    db.move_application(a.id, "manual", ("queued",))
                    continue
            except Exception as e:
                if a.channel == "tg_dm" and _is_flood(e):
                    tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    db.cursor_set("apply:tg_block_until", int(tomorrow.timestamp()))
                    await notify(a, f"⛔ Telegram ограничил ЛС ({type(e).__name__}). Остальные ЛС ждут до завтра.")
                    continue
                log.exception("send #%d failed", a.id)
                db.move_application(a.id, "draft", ("queued",))  # back to you: retry, edit or skip
                await notify(a, f"⚠️ не ушло: {type(e).__name__}: {str(e)[:200]}")
                continue
            db.move_application(a.id, "sent", ("queued",))
            sent += 1
            await notify(a, f"📤 отправлено → {a.contact}")
    return sent
