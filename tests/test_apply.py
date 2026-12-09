import asyncio
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx

from jobwatch import apply, contacts, db, letters

S = dict(apply.DEFAULTS)  # cap 10, 09:00-19:00 Asia/Almaty, 5 working days


def _db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    db.init()
    return db.add(db.Vacancy("telegram", "ch:1", "Python Developer", "https://t.me/pydevjob/1", "@pydevjob",
                             text="Ищем Python разработчика, FastAPI"), 8, "yes")


# --- contacts / router ---

def test_telegram_contact_wins_and_channels_bots_are_not_people():
    text = ("#вакансия Python dev @pydevjob\nОтклик: @hr_anna или hr@acme.io\nбот: @acme_jobs_bot\n"
            "https://t.me/pydevjob/123")
    r = contacts.route(text, "https://t.me/pydevjob/1", {"pydevjob"})
    assert (r.channel, r.contact, r.platform) == ("tg_dm", "@hr_anna", "telegram")


def test_tme_link_is_a_contact_but_a_post_link_is_not():
    assert contacts.telegram_users("пиши https://t.me/anna_hr") == ["anna_hr"]
    assert contacts.telegram_users("пост https://t.me/somechannel/55 и t.me/+AbCdEf и t.me/joinchat/xyz") == []


def test_email_route_and_email_is_not_a_telegram_user():
    r = contacts.route("Resume to jobs@acme.io (not noreply@acme.io)", "https://remoteok.com/x")
    assert (r.channel, r.contact) == ("email", "jobs@acme.io")
    assert contacts.emails("noreply@acme.io") == []


def test_manual_route_names_the_platform():
    assert contacts.route("Apply: https://boards.greenhouse.io/acme/jobs/1", "https://x.io").platform == "greenhouse"
    assert contacts.route("", "https://hh.kz/vacancy/1") == contacts.Route("manual", "https://hh.kz/vacancy/1", "hh")
    assert contacts.platform("https://jobs.lever.co/a/1") == "lever"
    assert contacts.platform("https://jobs.ashbyhq.com/a") == "ashby"
    assert contacts.platform("https://djinni.co/jobs/1") == "djinni"
    assert contacts.platform("https://example.com/careers") == "other"


# --- letter checker ---

GOOD_RU = ("Увидел, что вы строите RAG по тендерной документации. В TenderTap я собрал свой бенчмарк на 3 000 лотов "
           "и по нему выбирал модель и промпты. Какая у вас вилка и команда?")


def test_good_letter_passes():
    assert letters.problems(GOOD_RU) == []


def test_checker_complaints():
    assert any("characters" in p for p in letters.problems("a" * 601 + " 1?"))
    assert any("banned" in p and "passionate" in p for p in letters.problems("I am passionate about 3 things?"))
    assert any("рад возможности" in p for p in letters.problems("Рад возможности, 3 года опыта?"))
    assert any("digit" in p for p in letters.problems("Нет цифр тут?"))
    assert any('"?"' in p for p in letters.problems("3 года опыта."))
    assert letters.problems("  ") == ["the letter is empty"]


def test_language():
    assert letters.language("Ищем Python разработчика, FastAPI, PostgreSQL") == "ru"
    assert letters.language("We are hiring a Senior LLM Engineer") == "en"


def _llm_handler(answers):
    """A fake OpenAI-compatible endpoint returning the given letters in order; records the prompts."""
    seen = []

    def handler(req: httpx.Request):
        seen.append(json.loads(req.content)["messages"][-1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": answers[min(len(seen), len(answers)) - 1]}}]})

    return handler, seen


def _strong(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "llm:\n  strong: [s]\n  slots:\n    - {name: s, url: 'https://ok/v1', key: K_S, model: m}\n")
    (tmp_path / "profile.md").write_text("python dev")
    (tmp_path / "facts.md").write_text("<!-- note for the owner -->\n- бенчмарк на 3 000 лотов")
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("K_S", "secret")


def test_write_retries_with_the_complaint(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)
    _strong(tmp_path, monkeypatch)
    handler, seen = _llm_handler(["I am thrilled to apply.", GOOD_RU])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await letters.write(db.get(vid), http)

    letter, issues = asyncio.run(go())
    assert (letter, issues) == (GOOD_RU, [])
    assert len(seen) == 2 and "thrilled" in seen[1] and "breaks the rules" in seen[1]


def test_write_gives_up_after_two_retries(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)
    _strong(tmp_path, monkeypatch)
    handler, seen = _llm_handler(["no digit, no question."])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await letters.write(db.get(vid), http)

    _, issues = asyncio.run(go())
    assert len(seen) == 3 and issues  # 1 try + 2 retries -> the bot stores it as needs_edit


def test_prompt_hides_owner_comments(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)
    _strong(tmp_path, monkeypatch)
    system, _ = letters.prompt(db.get(vid))
    assert "3 000 лотов" in system and "note for the owner" not in system and "Russian" in system


# --- cap / window / working days ---

def at(hh, mm=0, d=(2026, 12, 9)):  # 9 Dec 2026 is a Wednesday; Almaty local time
    return datetime(*d, hh, mm, tzinfo=ZoneInfo("Asia/Almaty"))


def test_window():
    assert apply.blocked("tg_dm", S, at(8, 59), 0)
    assert apply.blocked("tg_dm", S, at(9), 0) == ""
    assert apply.blocked("email", S, at(18, 59), 0) == ""
    assert apply.blocked("email", S, at(19), 0)


def test_daily_cap_only_for_dms():
    assert "лимит" in apply.blocked("tg_dm", S, at(12), 10)
    assert apply.blocked("tg_dm", S, at(12), 9) == ""
    assert apply.blocked("email", S, at(12), 50) == ""
    assert "flood" in apply.blocked("tg_dm", S, at(12), 0, tg_block_until=at(23).timestamp())


def test_day_starts_at_local_midnight():
    assert apply.day_start_utc(at(12)) == "2026-12-08 19:00:00"  # Almaty is UTC+5


def test_working_days_skip_weekend():
    fri, mon, next_fri = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 11)
    assert apply.working_days(fri, mon) == 1
    assert apply.working_days(fri, next_fri) == 5
    assert apply.working_days(mon, mon) == 0


# --- draft state transitions + pump ---

def test_draft_transitions(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)
    aid = db.add_application(vid, "tg_dm", "@hr_anna", "", letters.VARIANT, "needs_edit")
    assert not db.move_application(aid, "queued", ("draft",))  # needs_edit cannot be sent
    assert db.move_application(aid, "draft", ("draft", "needs_edit"), letter="мой текст 3?")
    assert db.get_application(aid).letter == "мой текст 3?"
    assert db.move_application(aid, "queued", ("draft",))
    assert not db.move_application(aid, "queued", ("draft",))  # double tap
    assert not db.move_application(aid, "skipped", ("draft", "needs_edit"))  # approved, too late to skip
    assert db.move_application(aid, "sent", ("queued",))
    a = db.get_application(aid)
    assert a.status == "sent" and a.sent_at
    assert db.sent_since("tg_dm", "2000-01-01 00:00:00") == 1


def test_pump_respects_cap_and_logs(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)
    sent, notes = [], []

    async def fake_tg(user, text, cv=None):
        sent.append(("tg", user))

    async def fake_mail(to, subj, text, cv):
        sent.append(("mail", to, subj))

    async def notify(a, text):
        notes.append((a.id, text))

    monkeypatch.setattr(apply, "send_tg", fake_tg)
    monkeypatch.setattr(apply, "send_email", fake_mail)
    monkeypatch.setattr(apply, "cv_file", lambda v: "/data/cv.pdf")
    monkeypatch.setattr(apply, "now_local", lambda s, now=None: at(12))
    cfg = {"apply": {"daily_tg_cap": 1}}
    a1, a2, m = (db.add_application(vid, ch, c, "текст 3?", "v", "queued")
                 for ch, c in [("tg_dm", "@a"), ("tg_dm", "@b"), ("email", "hr@x.io")])
    monkeypatch.setattr(apply.time, "time", lambda: at(12).timestamp())
    asyncio.run(apply.pump(notify, cfg))
    assert sent == [("tg", "@a"), ("mail", "hr@x.io", "Отклик: Python Developer")]
    assert [db.get_application(i).status for i in (a1, a2, m)] == ["sent", "queued", "sent"]
    with db.conn() as c:  # SQLite stamps sent_at with the real clock; put it on the faked day (12:00 Almaty)
        c.execute("UPDATE applications SET sent_at='2026-12-09 07:00:00' WHERE status='sent'")
    monkeypatch.setattr(apply, "now_local", lambda s, now=None: at(15))  # past the DM gap, same day
    monkeypatch.setattr(apply.time, "time", lambda: at(15).timestamp())
    asyncio.run(apply.pump(notify, cfg))  # cap reached: @b waits for tomorrow
    assert sent[-1] == ("mail", "hr@x.io", "Отклик: Python Developer") and len(sent) == 2
    monkeypatch.setattr(apply, "now_local", lambda s, now=None: at(9, 30, d=(2026, 12, 10)))  # next morning
    monkeypatch.setattr(apply.time, "time", lambda: at(9, 30, d=(2026, 12, 10)).timestamp())
    asyncio.run(apply.pump(notify, cfg))
    assert sent[-1] == ("tg", "@b") and db.get_application(a2).status == "sent"
    assert [n for _, n in notes if "отправлено" in n] == ["📤 отправлено → @a", "📤 отправлено → hr@x.io",
                                                          "📤 отправлено → @b"]


def test_failed_send_goes_back_to_draft(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)

    async def broken(to, subj, text, cv):
        raise OSError("smtp down")

    async def notify(a, text):
        pass

    monkeypatch.setattr(apply, "send_email", broken)
    monkeypatch.setattr(apply, "cv_file", lambda v: "/data/cv.pdf")
    monkeypatch.setattr(apply, "now_local", lambda s, now=None: at(12))
    aid = db.add_application(vid, "email", "hr@x.io", "текст 3?", "v", "queued")
    asyncio.run(apply.pump(notify, {}))
    assert db.get_application(aid).status == "draft"


def test_followup_due_after_n_working_days(tmp_path, monkeypatch):
    vid = _db(tmp_path, monkeypatch)
    aid = db.add_application(vid, "tg_dm", "@a", "текст 3?", "v", "sent")
    with db.conn() as c:  # sent on Wednesday 2 Dec, 10:00 Almaty
        c.execute("UPDATE applications SET sent_at='2026-12-02 05:00:00' WHERE id=?", (aid,))
    assert apply.due_followups(S, at(12, d=(2026, 12, 8))) == []  # Tuesday: 4 working days
    assert [a.id for a in apply.due_followups(S, at(12, d=(2026, 12, 9)))] == [aid]  # Wednesday: 5
    assert db.mark_followed_up(aid) and not db.mark_followed_up(aid)
    assert apply.due_followups(S, at(12, d=(2026, 12, 9))) == []
    assert apply.followup_text(db.get(vid)).endswith("?")


def test_routes_best_first_manual_last():
    found = contacts.routes("пиши @hr_anna или hr@acme.io, форма https://jobs.lever.co/acme/1", "https://t.me/ch/1")
    assert [r.channel for r in found] == ["tg_dm", "email", "manual"]
    assert found[-1].contact == "https://jobs.lever.co/acme/1"


def test_send_tg_uses_real_telethon_api(tmp_path, monkeypatch):
    from unittest.mock import create_autospec

    from telethon import TelegramClient

    from jobwatch.sources import telegram

    client = create_autospec(TelegramClient, instance=True)
    client.disconnect.side_effect = lambda: asyncio.sleep(0)
    client.is_user_authorized.return_value = True
    monkeypatch.setattr(telegram, "_client", lambda: client)
    monkeypatch.setattr(telegram, "SESSION", str(tmp_path / "tg"))
    asyncio.run(apply.send_tg("@hr_anna", "my_text *as is* 3?"))
    client.send_message.assert_called_once_with("@hr_anna", "my_text *as is* 3?", parse_mode=None)
    client.disconnect.assert_called_once()


def test_cv_file_picks_scorer_variant_and_falls_back(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from jobwatch import apply
    for name in ("Go_CV_en", "Generalist_CV_en", "Generalist_CV_ru"):
        (tmp_path / f"cv_{name}.pdf").write_bytes(b"%PDF")
    monkeypatch.setenv("CV_PATH", str(tmp_path / "cv_{cv}_CV_{lang}.pdf"))
    v = lambda cv, text: SimpleNamespace(llm=json.dumps({"cv": cv}), text=text, title="t")
    assert apply.cv_file(v("Go", "Senior Go developer, remote")).endswith("cv_Go_CV_en.pdf")
    assert apply.cv_file(v("Go", "Ищем Go-разработчика в команду")).endswith("cv_Go_CV_en.pdf")  # no ru Go -> en
    assert apply.cv_file(v("AIML", "Ищем ML-инженера в команду")).endswith("cv_Generalist_CV_ru.pdf")
    assert apply.cv_file(v("Go|Backend", "Go dev, remote")).endswith("cv_Go_CV_en.pdf")
    assert apply.cv_file(v("weird", "Python dev")).endswith("cv_Generalist_CV_en.pdf")


def test_letter_models_follow_llm_letters_order(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    from jobwatch import letters
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY"):
        monkeypatch.setenv(k, "x")
    slot = lambda n, k: {"name": n, "url": "http://x", "key": k, "model": n}
    cfg = {"llm": {"strong": ["cerebras", "groq"], "letters": ["gemini-flash", "groq", "cerebras"],
                   "slots": [slot("cerebras", "CEREBRAS_API_KEY"), slot("groq", "GROQ_API_KEY"),
                             slot("gemini-flash", "GEMINI_API_KEY")]}}
    assert [s.name for s in letters.strong_slots(cfg)] == ["gemini-flash", "groq", "cerebras"]
    del cfg["llm"]["letters"]  # no list -> the strong slots
    assert [s.name for s in letters.strong_slots(cfg)] == ["cerebras", "groq"]
