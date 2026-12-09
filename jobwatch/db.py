import hashlib
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass

DB_PATH = os.environ.get("DB_PATH", "data/jobwatch.db")

# status: pending (waiting for the LLM verdict) | queued (in RabbitMQ, waiting for your verdict)
#       | skipped (LLM said no / below threshold) | yes | no | dup
SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL, ext_id TEXT NOT NULL,
  title TEXT, company TEXT, url TEXT, salary TEXT, text TEXT,
  score REAL, status TEXT NOT NULL,
  found_at TEXT DEFAULT CURRENT_TIMESTAMP, decided_at TEXT,
  UNIQUE (source, ext_id)
);
CREATE TABLE IF NOT EXISTS cursor (key TEXT PRIMARY KEY, value INTEGER);
-- one letter per row; a follow-up is its own row (variant='followup') for the same vacancy.
-- status: draft (waits for your tap) | needs_edit (the model failed the rules, write it yourself)
--       | queued (you tapped Send, waits for the send window / daily cap) | sent | manual (you send it by hand)
--       | skipped
CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY,
  vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
  channel TEXT NOT NULL, contact TEXT, letter TEXT, variant TEXT,
  status TEXT NOT NULL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP, sent_at TEXT, followup_at TEXT
);
CREATE INDEX IF NOT EXISTS applications_vacancy ON applications (vacancy_id);
"""


@dataclass
class Vacancy:
    source: str
    ext_id: str
    title: str
    url: str
    company: str = ""
    salary: str = ""
    text: str = ""
    id: int = 0
    score: float = 0
    status: str = ""
    llm_verdict: str = ""  # fit | maybe | no, empty until the LLM judged it
    llm: str = ""  # the LLM answer as JSON: summary, why, missing, cv, model
    found_at: str = ""  # UTC "YYYY-MM-DD HH:MM:SS", set by SQLite


# ponytail: sync sqlite3 called from async code; calls are ~1ms, aiosqlite if that ever hurts
@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        with c:  # commit / rollback
            yield c
    finally:
        c.close()


def init():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")  # collector and bot share the file
        c.executescript(SCHEMA)
        for col in ("fp", "llm_verdict", "llm"):  # migrations for databases created before these columns
            try:
                c.execute(f"ALTER TABLE vacancies ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError:
                pass
        c.execute("CREATE INDEX IF NOT EXISTS vacancies_fp ON vacancies (fp)")


def fingerprint(v: "Vacancy") -> str:
    """Same post re-published in several channels -> same fingerprint.
    Hashtags, mentions and links differ between channels, so they are dropped.
    Telegram 'company' is the channel name, so it is left out there; elsewhere it tells
    apart two 'Python Developer' vacancies with the same skill list."""
    raw = v.text if v.source == "telegram" else f"{v.title}|{v.company}|{v.text}"
    raw = re.sub(r"https?://\S+|[#@]\w+", "", raw.lower())
    return hashlib.sha1(re.sub(r"\W+", "", raw)[:300].encode()).hexdigest()


def _vac(r) -> Vacancy:
    return Vacancy(**{k: r[k] for k in Vacancy.__dataclass_fields__})


def add(v: Vacancy, score: float, status: str) -> int | None:
    """Insert unless (source, ext_id) or the same content was seen before. Returns row id, None for a duplicate."""
    fp = fingerprint(v)
    with conn() as c:
        if c.execute("SELECT 1 FROM vacancies WHERE fp=?", (fp,)).fetchone():
            return None
        # one job posted per city/country (himalayas, arbeitnow): same source + company + title within 30 days.
        # Not for Telegram (company there is the channel: different employers post the same title) and not
        # without a company. ponytail: SQLite lower() is ASCII-only; reposts keep the same casing anyway.
        if v.company and v.source != "telegram" and c.execute(
            "SELECT 1 FROM vacancies WHERE source=? AND lower(company)=lower(?) AND lower(title)=lower(?)"
            " AND found_at > datetime('now', '-30 days')",
            (v.source, v.company.strip(), v.title.strip()),
        ).fetchone():
            return None
        cur = c.execute(
            "INSERT OR IGNORE INTO vacancies (source, ext_id, title, company, url, salary, text, score, status, fp)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (v.source, v.ext_id, v.title, v.company, v.url, v.salary, v.text, score, status, fp),
        )
        return cur.lastrowid if cur.rowcount else None


def seen(source: str, ext_id: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM vacancies WHERE source=? AND ext_id=?", (source, ext_id)).fetchone() is not None


def repeated_titles(source: str, company: str, min_count: int = 2) -> frozenset[str]:
    with conn() as c:
        rows = c.execute(
            "SELECT title FROM vacancies WHERE source=? AND company=? GROUP BY title HAVING COUNT(*) >= ?",
            (source, company, min_count),
        ).fetchall()
    return frozenset(r[0] for r in rows)


def get(vid: int) -> Vacancy | None:
    with conn() as c:
        r = c.execute("SELECT * FROM vacancies WHERE id=?", (vid,)).fetchone()
    return _vac(r) if r else None


def set_status(vid: int, status: str, only_from: str | None = None) -> bool:
    with conn() as c:
        cur = c.execute(
            "UPDATE vacancies SET status=?,"
            " decided_at=CASE WHEN ? IN ('yes','no') THEN CURRENT_TIMESTAMP END"
            " WHERE id=? AND (? IS NULL OR status=?)",
            (status, status, vid, only_from, only_from),
        )
        return cur.rowcount > 0


def set_llm(vid: int, verdict: str, answer: str, status: str) -> bool:
    """Store the LLM verdict and move the row. Rows you already answered (yes/no) or dups are left alone."""
    with conn() as c:
        cur = c.execute(
            "UPDATE vacancies SET llm_verdict=?, llm=?, status=? WHERE id=? AND status IN ('pending','skipped','queued')",
            (verdict, answer, status, vid),
        )
        return cur.rowcount > 0


def delete(vid: int):
    with conn() as c:
        c.execute("DELETE FROM vacancies WHERE id=?", (vid,))


def listing(status: str, limit: int) -> list[Vacancy]:
    order = "score DESC, id DESC" if status == "skipped" else "decided_at DESC, id DESC"
    with conn() as c:
        rows = c.execute(
            f"SELECT * FROM vacancies WHERE status=? ORDER BY {order} LIMIT ?", (status, limit)
        ).fetchall()
    return [_vac(r) for r in rows]


def counts() -> dict[str, int]:
    with conn() as c:
        return {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM vacancies GROUP BY status")}


def cursor_get(key: str) -> int | None:
    with conn() as c:
        r = c.execute("SELECT value FROM cursor WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def cursor_set(key: str, value: int):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO cursor (key, value) VALUES (?,?)", (key, value))


def cursors(prefix: str) -> dict[str, int]:
    with conn() as c:
        rows = c.execute("SELECT key, value FROM cursor WHERE key LIKE ? ORDER BY key", (prefix + "%",)).fetchall()
    return {k[len(prefix):]: v for k, v in rows}


# --- applications (apply.py, bot.py) ---

@dataclass
class Application:
    id: int
    vacancy_id: int
    channel: str  # tg_dm | email | manual
    contact: str  # @username, e-mail or the link to apply by hand
    letter: str
    variant: str  # which letter formula wrote it; "followup" for a follow-up
    status: str
    created_at: str = ""
    sent_at: str | None = None  # UTC "YYYY-MM-DD HH:MM:SS"
    followup_at: str | None = None  # when the follow-up draft was made


def _app(r) -> "Application":
    return Application(**{k: r[k] for k in Application.__dataclass_fields__})


def add_application(vacancy_id: int, channel: str, contact: str, letter: str, variant: str, status: str) -> int:
    with conn() as c:
        return c.execute(
            "INSERT INTO applications (vacancy_id, channel, contact, letter, variant, status) VALUES (?,?,?,?,?,?)",
            (vacancy_id, channel, contact, letter, variant, status),
        ).lastrowid


def get_application(aid: int) -> Application | None:
    with conn() as c:
        r = c.execute("SELECT * FROM applications WHERE id=?", (aid,)).fetchone()
    return _app(r) if r else None


def applications_for(vacancy_id: int) -> list[Application]:
    with conn() as c:
        rows = c.execute("SELECT * FROM applications WHERE vacancy_id=? ORDER BY id", (vacancy_id,)).fetchall()
    return [_app(r) for r in rows]


def move_application(aid: int, status: str, only_from: tuple[str, ...], letter: str | None = None) -> bool:
    """Atomic status change: False when the row is not in one of `only_from` (double tap, already sent)."""
    with conn() as c:
        cur = c.execute(
            "UPDATE applications SET status=?, letter=COALESCE(?, letter),"
            " sent_at=CASE WHEN ?='sent' THEN CURRENT_TIMESTAMP ELSE sent_at END"
            f" WHERE id=? AND status IN ({','.join('?' * len(only_from))})",
            (status, letter, status, aid, *only_from),
        )
        return cur.rowcount > 0


def applications_by_status(status: str) -> list[Application]:
    with conn() as c:
        rows = c.execute("SELECT * FROM applications WHERE status=? ORDER BY id", (status,)).fetchall()
    return [_app(r) for r in rows]


def sent_since(channel: str, since_utc: str) -> int:
    with conn() as c:
        return c.execute(
            "SELECT COUNT(*) FROM applications WHERE channel=? AND status='sent' AND sent_at >= ?", (channel, since_utc)
        ).fetchone()[0]


def mark_followed_up(aid: int) -> bool:
    with conn() as c:
        return c.execute(
            "UPDATE applications SET followup_at=CURRENT_TIMESTAMP WHERE id=? AND followup_at IS NULL", (aid,)
        ).rowcount > 0


def application_counts() -> dict[str, int]:
    with conn() as c:
        return {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM applications GROUP BY status")}
