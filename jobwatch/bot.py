"""Telegram bot: takes ONE vacancy at a time from RabbitMQ (prefetch=1), acks it only when you
press yes/no. Until then the rest stay in the queue; a restart re-delivers the unanswered one.

On ✅ it also drafts a letter (letters.py) and shows it with [Отправить] [Изменить] [Пропустить].
Nothing goes out without [Отправить]; sending itself is apply.py."""

import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import aio_pika
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import apply, config, contacts, db, letters, mq

log = logging.getLogger("bot")
OWNER = int(os.environ.get("OWNER_CHAT_ID", "0"))
STALE_SECONDS = 3 * 3600  # a source silent for 3h (poll is 15 min) is broken, not quiet

bot = Bot(os.environ.get("TELEGRAM_BOT_TOKEN", "0:placeholder"), default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
dp.message.filter(F.chat.id == OWNER)
dp.callback_query.filter(F.message.chat.id == OWNER)

# ponytail: module-level state, single process, single owner
pending: dict[int, aio_pika.abc.AbstractIncomingMessage] = {}
channel: aio_pika.abc.AbstractChannel
background: set[asyncio.Task] = set()  # keeps draft tasks alive until they finish


MARK = {"fit": "🟢 подходит", "maybe": "🟡 возможно"}


def card(v: db.Vacancy) -> str:
    head = f"<b>{html.escape(v.title)}</b>\n"
    if v.llm:  # the model's reading instead of the raw text
        a = json.loads(v.llm)
        meta = " · ".join(x for x in (v.company, v.source, v.salary) if x)
        tags = " · ".join(x for x in (MARK.get(a["verdict"], a["verdict"]), f"CV {a.get('cv', '?')}",
                                       a.get("level", ""), a.get("work", "")) if x and x != "unknown")
        body = "\n".join(x for x in (tags, a.get("summary", ""), a.get("why", "") and f"почему: {a['why']}",
                                      a.get("missing", "") and f"не хватает: {a['missing']}") if x)
    else:
        meta = " · ".join(x for x in (v.company, v.source, v.salary, f"score {v.score:g}") if x)
        body = v.text[:400] + ("…" if len(v.text) > 400 else "")
    return f"{head}{html.escape(meta)}\n\n{html.escape(body)}\n\n<a href=\"{html.escape(v.url)}\">открыть</a>"


def keyboard(vid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Подходит", callback_data=f"v:{vid}:y"),
            InlineKeyboardButton(text="❌ Нет", callback_data=f"v:{vid}:n"),
        ]]
    )


def lines(vs: list[db.Vacancy]) -> str:
    return "\n".join(
        f"#{v.id} <a href=\"{html.escape(v.url)}\">{html.escape(v.title[:70])}</a>"
        f" — {html.escape(v.company)} [{v.score:g}]"
        for v in vs
    ) or "пусто"


def too_old() -> str:
    days = config.load().get("bot_max_age_days", 0)
    if not days:
        return ""
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


async def on_delivery(msg: aio_pika.abc.AbstractIncomingMessage):
    vid = int(msg.body)
    v = db.get(vid)
    if v is None or v.status != "queued":  # already decided (e.g. re-delivery after restart)
        await msg.ack()
        return
    if v.found_at < too_old():  # stays "queued" in the DB, just not shown
        await msg.ack()
        return
    pending[vid] = msg
    if db.cursor_get(f"card:{vid}"):  # re-delivery after a restart: the card with buttons is already in the chat
        return
    try:
        sent = await bot.send_message(OWNER, card(v), reply_markup=keyboard(vid), disable_web_page_preview=True)
        db.cursor_set(f"card:{vid}", sent.message_id)
    except Exception:
        log.exception("send failed, requeue")
        pending.pop(vid, None)
        await asyncio.sleep(30)
        await msg.nack(requeue=True)


@dp.callback_query(F.data.startswith("v:"))
async def verdict(cb: CallbackQuery):
    _, vid, ans = cb.data.split(":")
    vid = int(vid)
    status = "yes" if ans == "y" else "no"
    db.set_status(vid, status)
    msg = pending.pop(vid, None)
    if msg:
        await msg.ack()  # releases the next vacancy from the queue
    mark = "✅ подходит" if status == "yes" else "❌ не подходит"
    await cb.message.edit_text(f"{cb.message.html_text}\n\n<b>{mark}</b>", reply_markup=None, disable_web_page_preview=True)
    await cb.answer()
    if status == "yes":  # the LLM takes a while: draft in the background, the next vacancy comes meanwhile
        t = asyncio.create_task(draft_for(vid))
        background.add(t)
        t.add_done_callback(background.discard)


# --- letters (apply.py sends them) ---

CHANNEL = {"tg_dm": "ЛС в Telegram", "email": "email", "manual": "вручную"}
APP_REF = re.compile(r"письмо #(\d+)")  # how a reply finds its letter: the number is in the bot's message


def app_keyboard(aid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="📤 Отправить", callback_data=f"a:{aid}:s"),
            InlineKeyboardButton(text="✏️ Изменить", callback_data=f"a:{aid}:e"),
            InlineKeyboardButton(text="🚫 Пропустить", callback_data=f"a:{aid}:k"),
        ]]
    )


def app_text(a: db.Application, note: str = "") -> str:
    v = db.get(a.vacancy_id)
    kind = " (follow-up)" if a.variant == "followup" else ""
    head = (f"✉️ письмо #{a.id}{kind} · {CHANNEL.get(a.channel, a.channel)} → {html.escape(a.contact or '?')}\n"
            f"<b>{html.escape(v.title if v else '?')}</b> — <a href=\"{html.escape(v.url if v else '')}\">вакансия</a>")
    if v and a.channel != "manual":
        cv = apply.cv_file(v)
        head += f"\n📎 CV: {html.escape(os.path.basename(cv)) if cv else '⚠️ не найден (CV_PATH)'}"
    body = html.escape(a.letter) if a.letter else "<i>(пусто)</i>"
    return f"{head}\n\n{body}\n\n<i>{len(a.letter or '')} знаков</i>" + (f"\n{note}" if note else "")


async def show(aid: int, note: str = ""):
    a = db.get_application(aid)
    await bot.send_message(OWNER, app_text(a, note), reply_markup=app_keyboard(aid), disable_web_page_preview=True)


async def draft_for(vid: int):
    """✅ -> a letter draft in the chat. One application per vacancy (a second ✅ after /unlike does not repeat it)."""
    try:
        if any(a.status != "skipped" for a in db.applications_for(vid)):
            return
        v = db.get(vid)
        cfg = config.load()
        found = contacts.routes(v.text or "", v.url, {*cfg.get("telegram_channels", []), v.company})
        # the best route whose sender is set up in .env; none -> manual, with the best contact to write to
        r = next((x for x in found if x.channel == "manual" or apply.ready(x.channel)), found[-1])
        contact = found[0].contact if r.channel == "manual" else r.contact
        letter, issues = await letters.write(v)
        aid = db.add_application(vid, r.channel, contact, letter, letters.VARIANT, "needs_edit" if issues else "draft")
        note = ""
        if issues:
            note = ("⚠️ модель не уложилась в правила: " + html.escape("; ".join(issues))
                    + "\nОтветь на это сообщение своим текстом.")
        elif r is not found[0]:
            note = f"ℹ️ {CHANNEL[found[0].channel]} не настроен в .env, поэтому {CHANNEL[r.channel]}"
        await show(aid, note)
    except Exception:
        log.exception("draft for #%d failed", vid)
        await bot.send_message(OWNER, f"⚠️ не смог подготовить письмо для #{vid}, смотри логи bot")


async def notify(a: db.Application, text: str):
    v = db.get(a.vacancy_id)
    await bot.send_message(OWNER, f"письмо #{a.id} ({html.escape(v.title if v else '?')}): {html.escape(text)}")


def manual_text(a: db.Application) -> str:
    v = db.get(a.vacancy_id)
    return (f"📥 письмо #{a.id} в очереди на подачу: запусти /apply в Claude Code (Djinni, hh — подаст сам)\n"
            f"или отправь сам → {html.escape(a.contact or '')}\n"
            f"вакансия: {html.escape(v.url if v else '')}\n\n<code>{html.escape(a.letter)}</code>")


@dp.callback_query(F.data.startswith("a:"))
async def app_action(cb: CallbackQuery):
    _, aid, act = cb.data.split(":")
    aid = int(aid)
    a = db.get_application(aid)
    if a is None:
        await cb.answer("нет такого письма")
        return
    if act == "e":
        await cb.answer()
        await cb.message.answer(f"✏️ письмо #{aid}: пришли новый текст ответом на это сообщение",
                                reply_markup=ForceReply(input_field_placeholder="текст письма"))
        return
    if act == "k":
        if db.move_application(aid, "skipped", ("draft", "needs_edit")):
            await cb.message.edit_reply_markup(reply_markup=None)
            await cb.message.reply("🚫 пропущено")
        await cb.answer()
        return
    # act == "s": the only path to sending
    if a.status == "needs_edit":
        await cb.answer("сначала исправь текст: ответь на письмо своим вариантом", show_alert=True)
        return
    if a.channel == "manual":
        if db.move_application(aid, "manual", ("draft",)):
            await cb.message.edit_reply_markup(reply_markup=None)
            await cb.message.reply(manual_text(a), disable_web_page_preview=True)
        await cb.answer()
        return
    if not db.move_application(aid, "queued", ("draft",)):
        await cb.answer(f"уже {a.status}")
        return
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("в очередь на отправку")
    await apply.pump(notify)
    if db.get_application(aid).status == "queued":  # not sent now: say why
        s = apply.settings(config.load())
        local = apply.now_local(s)
        why = apply.blocked(a.channel, s, local, db.sent_since("tg_dm", apply.day_start_utc(local)),
                            db.cursor_get("apply:tg_block_until") or 0) or "пауза между ЛС"
        await cb.message.reply(f"⏳ письмо #{aid} в очереди: {why}. Уйдёт само.")


def _replied_app(m: Message) -> int | None:
    found = APP_REF.search((m.reply_to_message.text or "") if m.reply_to_message else "")
    return int(found.group(1)) if found else None


@dp.message(F.reply_to_message, F.text, ~F.text.startswith("/"), lambda m: _replied_app(m) is not None)
async def edit_letter(m: Message):
    """Your text replaces the draft. Your own words are not blocked by the checker, only flagged."""
    aid = _replied_app(m)
    text = m.text.strip()
    if not db.move_application(aid, "draft", ("draft", "needs_edit"), letter=text):
        await m.answer(f"письмо #{aid} уже не черновик ({db.get_application(aid).status})")
        return
    try:  # the old draft's buttons would act on the new text the old message does not show
        await m.reply_to_message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass  # it was the "пришли новый текст" prompt, it has no buttons
    issues = letters.problems(text)
    await show(aid, ("проверка: " + html.escape("; ".join(issues))) if issues else "✓ обновлено")


async def pump_loop():
    """Queued letters go out when the window opens / the cap allows; one DM per round."""
    while True:
        await asyncio.sleep(300)
        try:
            await apply.pump(notify)
        except Exception:
            log.exception("pump failed")


async def followup_loop():
    """Once an hour inside the send window: follow-up drafts for letters with no follow-up after N working days.
    Reply detection is not built: skip the draft if they already answered."""
    while True:
        try:
            s = apply.settings(config.load())
            local = apply.now_local(s)
            if apply.in_window(local, s["send_window"]):
                for a in apply.due_followups(s, local):
                    if not db.mark_followed_up(a.id):
                        continue
                    v = db.get(a.vacancy_id)
                    fid = db.add_application(a.vacancy_id, a.channel, a.contact, apply.followup_text(v), "followup", "draft")
                    await show(fid, f"прошло {s['followup_days']} раб. дней после письма #{a.id}")
        except Exception:
            log.exception("follow-up failed")
        await asyncio.sleep(3600)


@dp.message(Command("start", "help"))
async def help_(m: Message):
    await m.answer(
        "/stats — счётчики и длина очереди\n"
        "/liked — последние ✅\n"
        "/unlike &lt;id&gt; [id …] — убрать из ✅ (в отсеянные)\n"
        "/skipped — отсеянные по порогу, лучшие сверху (проверка фильтра)\n"
        "/promote &lt;id&gt; — вернуть отсеянную в очередь\n\n"
        "✅ готовит письмо: 📤 отправить · ✏️ изменить (ответь на письмо своим текстом) · 🚫 пропустить"
    )


@dp.message(Command("stats"))
async def stats(m: Message):
    q = await mq.declare(channel)
    lq = await mq.declare_llm(channel)
    c = db.counts()
    now = time.time()
    health = "\n".join(
        f"{'⚠️' if now - ts > STALE_SECONDS else '✓'} {name}: {int((now - ts) // 60)} мин назад"
        for name, ts in db.cursors("ok:").items()
    ) or "источники ещё ни разу не отработали"
    today = time.strftime("%Y-%m-%d", time.gmtime())
    asleep = db.cursors("llm_until:")
    used = "\n".join(
        f"{'💤' if asleep.get(k.rsplit(':', 1)[0], 0) > now else '⚡'} {k.rsplit(':', 1)[0]}: {n} запросов"
        for k, n in db.cursors("llm:").items() if k.endswith(today)
    )
    await m.answer(
        f"в очереди: {q.declaration_result.message_count} (+{len(pending)} ждёт ответа)\n"
        f"ждут LLM: {lq.declaration_result.message_count}\n"
        f"✅ {c.get('yes', 0)} · ❌ {c.get('no', 0)} · отсеяно {c.get('skipped', 0)}\n\n"
        f"письма: {' · '.join(f'{k} {n}' for k, n in db.application_counts().items()) or 'нет'}\n\n"
        f"последний успешный сбор:\n{health}"
        + (f"\n\nLLM сегодня (UTC):\n{used}" if used else "")
    )


@dp.message(Command("liked"))
async def liked(m: Message):
    await m.answer(lines(db.listing("yes", 20)), disable_web_page_preview=True)


@dp.message(Command("skipped"))
async def skipped(m: Message):
    await m.answer(lines(db.listing("skipped", 15)), disable_web_page_preview=True)


@dp.message(Command("unlike"))
async def unlike(m: Message, command):
    """Move ✅ back to skipped (not ❌): /promote can return it to the queue later."""
    ids = [int(x) for x in (command.args or "").replace(",", " ").split() if x.isdigit()]
    if not ids:
        await m.answer("/unlike &lt;id&gt; [id …] — номера из /liked")
        return
    done = [i for i in ids if db.set_status(i, "skipped", only_from="yes")]
    missed = [i for i in ids if i not in done]
    text = f"убрал из ✅: {', '.join(f'#{i}' for i in done)}" if done else "ничего не убрал"
    if missed:
        text += f"\nне в ✅: {', '.join(f'#{i}' for i in missed)}"
    await m.answer(text)


@dp.message(Command("promote"))
async def promote(m: Message, command):
    try:
        vid = int(command.args)
    except (TypeError, ValueError):
        await m.answer("/promote &lt;id&gt;")
        return
    v = db.get(vid)
    if v and db.set_status(vid, "queued", only_from="skipped"):
        await mq.publish(channel, vid, mq.MAX_PRIORITY)  # you picked it by hand -> top priority
        await m.answer("вернул в очередь")
    else:
        await m.answer("нет такой отсеянной")


async def resume_drafts():
    """✅ pressed but the draft died with a restart (the LLM call runs in the background): draft it now.
    Only ✅ made after auto-apply was switched on, so old likes do not flood the chat."""
    since = db.cursor_get("apply:since")
    if since is None:
        db.cursor_set("apply:since", int(time.time()))
        return
    with db.conn() as c:
        ids = [r[0] for r in c.execute(
            "SELECT id FROM vacancies WHERE status='yes' AND decided_at >= datetime(?, 'unixepoch')"
            " AND id NOT IN (SELECT vacancy_id FROM applications) ORDER BY decided_at", (since,))]
    for vid in ids:
        log.info("resuming draft for #%d", vid)
        await draft_for(vid)


async def main():
    global channel
    db.init()
    connection = await aio_pika.connect_robust(config.AMQP_URL)
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=1)  # <- the whole "one at a time" mechanism
    queue = await mq.declare(channel)
    await queue.consume(on_delivery)
    background.update({asyncio.create_task(pump_loop()), asyncio.create_task(followup_loop()),
                       asyncio.create_task(resume_drafts())})
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(main())
