"""Who to send the letter to, from the vacancy text and url.

Router: a Telegram contact -> tg_dm (a DM from your account), an e-mail -> email, else -> manual
(the bot hands you the link and the text to paste: hh, Djinni, Greenhouse/Lever/Ashby forms, anything else)."""

import re
from dataclasses import dataclass
from urllib.parse import urlparse

# @username: 5-32 chars, starts with a letter; not the "@" of an e-mail (letter/dot before it)
TG_AT = re.compile(r"(?<![\w.@/])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
# t.me/username, but not t.me/username/123 (a post in a channel), t.me/+invite, t.me/joinchat, t.me/c/...
TG_LINK = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})(?![\w/])", re.I)
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
URL = re.compile(r"https?://[^\s<>\"')\]]+")
NOT_PEOPLE = {"joinchat", "share", "addstickers", "proxy", "socks", "iv", "s", "c"}
NO_REPLY = re.compile(r"^(no-?reply|do-?not-?reply|mailer-daemon)@", re.I)

PLATFORMS = {  # url host suffix -> platform
    "hh.ru": "hh", "hh.kz": "hh", "headhunter.ru": "hh", "headhunter.kz": "hh",
    "djinni.co": "djinni",
    "greenhouse.io": "greenhouse", "lever.co": "lever", "ashbyhq.com": "ashby",
    "t.me": "telegram", "telegram.me": "telegram",
}


@dataclass
class Route:
    channel: str  # tg_dm | email | manual
    contact: str  # @username | e-mail | link to apply by hand
    platform: str  # hh | djinni | greenhouse | lever | ashby | telegram | other


def platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for suffix, name in PLATFORMS.items():
        if host == suffix or host.endswith("." + suffix):
            return name
    return "other"


def telegram_users(text: str, exclude: set[str] = frozenset()) -> list[str]:
    """@usernames of people to write to, in order. Bots (application forms) and the channels themselves
    (`exclude`: the source channel and every channel from config) are not people."""
    skip = {e.lstrip("@").lower() for e in exclude} | NOT_PEOPLE
    out = []
    for m in [*TG_AT.finditer(text), *TG_LINK.finditer(text)]:
        name = m.group(1)
        low = name.lower()
        if low in skip or low.endswith("bot") or low in (x.lower() for x in out):
            continue
        out.append(name)
    return out


def emails(text: str) -> list[str]:
    seen = []
    for e in EMAIL.findall(text):
        if not NO_REPLY.match(e) and e.lower() not in (x.lower() for x in seen):
            seen.append(e)
    return seen


def routes(text: str, url: str, exclude: set[str] = frozenset()) -> list[Route]:
    """Every way to reach them, best first: Telegram contact, e-mail, then the manual link (always last)."""
    text = text or ""
    # the apply link: the first link that is not Telegram, else the vacancy itself
    apply_link = next((u for u in URL.findall(text) if platform(u) != "telegram"), url)
    out = [Route("tg_dm", "@" + u, platform(url)) for u in telegram_users(text, exclude)[:1]]
    out += [Route("email", e, platform(url)) for e in emails(text)[:1]]
    return out + [Route("manual", apply_link, platform(apply_link))]


def route(text: str, url: str, exclude: set[str] = frozenset()) -> Route:
    return routes(text, url, exclude)[0]
