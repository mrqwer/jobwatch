"""A short application letter in your voice, written by the strong LLM slots (config.yaml -> llm.strong).

Formula: a concrete detail of THEIR vacancy -> one of your stories with a number that answers it -> one question.
<= 600 chars, the vacancy's language. Facts come only from profile.md + facts.md, tone from voice.md (both next
to config.yaml). A letter that breaks the rules goes back to the model with the complaint, twice at most;
after that it is stored as needs_edit and you write it yourself."""

import logging
import os
import re
import time

import httpx

from . import config, db, llm

log = logging.getLogger("letters")
MAX_CHARS = 600
RETRIES = 2
VARIANT = "formula-v1"  # bump when the prompt changes: /week compares replies per variant

# human-cv-writing skill: AI-style words a recruiter has seen a thousand times
BANNED_EN = ["passionate", "excited", "thrilled", "leverage", "spearheaded", "synergy", "cutting-edge",
             "robust solutions", "results-driven", "dynamic", "i am writing to express", "delve", "seamless",
             "journey", "fast-paced environment", "proven track record"]
BANNED_RU = ["рад возможности", "рада возможности", "рад(а) возможности", "амбициозный", "стрессоустойчивый",
             "высокомотивированный", "команда профессионалов", "участвовал в различных проектах",
             "обладаю навыками", "и т.д.", "в кратчайшие сроки"]
BANNED = re.compile(
    "|".join(rf"(?<!\w){re.escape(w)}(?!\w)" for w in sorted(BANNED_EN + BANNED_RU, key=len, reverse=True)),
    re.I,
)

PROMPT = """You write a short reply to a job vacancy on behalf of the candidate, as if he typed it himself.

Candidate profile:
---
{profile}
---
Facts you may use (use NOTHING that is not here or in the profile; never invent numbers, employers or tools):
---
{facts}
---
{voice}
Rules:
1. Language: {lang}. Plain text, no markdown, no emoji, no subject line, no signature block.
2. At most {max_chars} characters in total. Two to four short sentences.
3. Formula: start from ONE concrete detail of THEIR vacancy (their product, task or stack, named) ->
   ONE story of the candidate with a number that answers that detail -> end with ONE question to them
   (salary range, remote, team, the task). The text must end with "?".
4. Must contain at least one digit (the number from the story).
5. Never use: {banned}. No lists of three adjectives, no long chains of dashes, no "I am writing to...".
6. Sound like an engineer writing a quick message, not a cover letter.
7. Copy the story's numbers and what they count exactly as the facts say (3,000 hand-labelled tenders stay
   tenders, not "LLM outputs"). Add no claims the facts do not make: no "documented", "led", "owned the stack".
Answer with the letter text only."""


def _conf_file(name: str) -> str:
    """profile.md / facts.md / voice.md live next to config.yaml (/conf in docker)."""
    path = os.path.join(os.path.dirname(os.environ.get("CONFIG_PATH", "config.yaml")), name)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return ""
    return re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()  # instructions to you, not to the model


def language(text: str) -> str:
    """ru when the vacancy is mostly Cyrillic, else en."""
    cyr = len(re.findall(r"[а-яёәғқңөұүһі]", text, re.I))
    lat = len(re.findall(r"[a-z]", text, re.I))
    return "ru" if cyr >= lat * 0.5 and cyr > 0 else "en"


def problems(letter: str) -> list[str]:
    """Why the letter breaks the rules; empty = fine. The complaint goes back to the model as is."""
    out = []
    text = letter.strip()
    if not text:
        return ["the letter is empty"]
    if len(text) > MAX_CHARS:
        out.append(f"it is {len(text)} characters, the limit is {MAX_CHARS}: cut it")
    if hits := sorted({m.group(0).lower() for m in BANNED.finditer(text)}):
        out.append(f"banned phrases: {', '.join(hits)}")
    if not re.search(r"\d", text):
        out.append("no digit: add the number from the candidate's story")
    if not text.endswith("?"):
        out.append('it must end with one question to them, the last character must be "?"')
    if text.count("—") + text.count(" - ") > 2:
        out.append("too many dashes, write plain sentences")
    return out


def clean(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = text.replace("\u2011", "-").replace("\u2010", "-")  # non-breaking hyphens look odd in mail clients
    return text.strip().strip('"«»').strip()


def prompt(v: db.Vacancy) -> tuple[str, str]:
    voice = _conf_file("voice.md")
    system = PROMPT.format(
        profile=_conf_file("profile.md"),
        facts=_conf_file("facts.md") or "(none beyond the profile)",
        voice=f"His voice (how he writes; copy the tone, not the words):\n---\n{voice}\n---\n" if voice else "",
        lang="Russian" if language(v.text or v.title) == "ru" else "English",
        max_chars=MAX_CHARS,
        banned=", ".join(BANNED_EN + BANNED_RU),
    )
    user = f"Vacancy: {v.title}\nCompany: {v.company} | source: {v.source}\n\n{(v.text or '')[:4000]}"
    return system, user


def strong_slots(cfg: dict) -> list[llm.Slot]:
    """Models for letters, in the order of llm.letters (falls back to llm.strong), with a key and not asleep."""
    llm_cfg = cfg.get("llm", {})
    order = llm_cfg.get("letters") or llm_cfg.get("strong", [])
    asleep = db.cursors("llm_until:")
    ok = [s for s in llm.slots(cfg) if llm._base(s.name) in order and asleep.get(s.name, 0) < time.time()]
    return sorted(ok, key=lambda s: order.index(llm._base(s.name)))


async def write(v: db.Vacancy, http: httpx.AsyncClient | None = None) -> tuple[str, list[str]]:
    """(letter, problems). problems empty -> a draft; otherwise the last attempt and why it failed."""
    active = strong_slots(config.load())
    if not active:
        return "", ["no strong LLM slot with a key (config.yaml llm.strong + .env)"]
    system, user = prompt(v)
    letter, issues = "", ["no model answered"]
    own = http is None
    http = http or httpx.AsyncClient(timeout=180)
    try:
        for attempt in range(RETRIES + 1):
            ask = user if attempt == 0 else (
                f"{user}\n\nYour previous letter:\n{letter}\n\nIt breaks the rules: {'; '.join(issues)}. "
                "Write it again.")
            answer = None
            for s in active:  # first slot that answers; a refusing one is skipped for this letter
                try:
                    llm._count(s.name)
                    answer = await llm.chat(http, s, system, ask, 2000, json_mode=False, temperature=0.4)
                    break
                except llm.SlotError as e:
                    log.warning("%s: %s", s.name, e)
            if answer is None:  # every strong slot refused: keep the last attempt and its complaint
                return letter, issues
            letter = clean(answer)
            issues = problems(letter)
            if not issues:
                return letter, []
            log.info("letter for #%d, attempt %d: %s", v.id, attempt + 1, issues)
    finally:
        if own:
            await http.aclose()
    return letter, issues
