"""Emergency ("екстрені") outages, announced by DTEK in its official Telegram channel.

While they last the hourly schedule is void, yet DTEK's site often keeps showing it. The site's
own banner sometimes says so and sometimes does not, so either place is enough for the card. The
announcements are free text, but follow a few stable headline patterns; see the tests, which
hold real posts.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

from dtek_bot.schedule import KYIV_TZ
from dtek_bot.telegram_source import fetch_posts

CHANNEL = "dtek_ua"
# DTEK rarely announces the end, so an announcement not repeated for this long stops counting.
ACTIVE_FOR = dt.timedelta(hours=30)
# DTEK repeats "still in force" several times a day; remind the family about twice a day at most.
REMIND_AFTER = dt.timedelta(hours=12)
# After the channel announces the end, a banner still hanging on the site is ignored for this long.
SITE_LAG = dt.timedelta(hours=6)

_EMERGENCY = r"(?:екстрен|аварійн)\w*\s+відключен\w*"
_VERB = r"(?:діють|діяти|тривають|застосован\w*|застосовуються|запроваджен\w*|введен\w*|фіксуються)"
_HEAD_RE = re.compile(_EMERGENCY, re.IGNORECASE)
_BODY_RE = re.compile(rf"{_VERB}\s+(?:також\s+)?{_EMERGENCY}|{_EMERGENCY}\s+{_VERB}", re.IGNORECASE)
_END_RE = re.compile(r"скасован|поверта\w+\s+до\s+графік", re.IGNORECASE)
_GENERAL_RE = re.compile(r"під час|у разі|в разі|якщо|можлив|нагад", re.IGNORECASE)  # rules, not news
_OBLAST_RE = re.compile(r"київщин|київськ\w+\s+област", re.IGNORECASE)
_HOME_RE = re.compile(r"\bбучан", re.IGNORECASE)
_DISTRICT_RE = re.compile(r"\b\w+ськ\w*(?:\s*,\s*\w+ськ\w*|\s+(?:та|і|й)\s+\w+ськ\w*)*\s+район", re.IGNORECASE)


@dataclass(frozen=True)
class Announcement:
    post: int
    time: dt.datetime
    kind: str  # "start" (also "still in force") or "end"
    headline: str


def classify(text: str) -> tuple[str, str] | None:
    """Return (kind, headline) if a post starts or ends emergency outages for Бучанський район."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    headline = re.sub(r"^[^\w«]+", "", lines[0])
    head = re.sub(r"\([^)]*\)", "", headline)  # "(крім ... районів)" would look like districts
    if not (_OBLAST_RE.search(head) or _HOME_RE.search(head)):
        return None
    body = [line for line in lines[1:4] if not re.match(r"\W*нагад", line, re.IGNORECASE)]

    if any(_HOME_RE.search(line) and _END_RE.search(line) for line in lines[1:]):
        return "end", headline  # a round-up post with one line per district
    if _END_RE.search(head):
        kind = "end"
    elif _HEAD_RE.search(head) or any(_BODY_RE.search(line) for line in body):
        kind = "start"
    else:
        return None

    # The first line that names districts decides; no districts at all means the whole oblast.
    for line in [head] + (body if kind == "start" else []):
        if _HOME_RE.search(line):
            break
        if _DISTRICT_RE.search(line):
            return None
    return kind, headline


def fetch_announcements() -> list[Announcement]:
    """Relevant announcements among the channel's latest posts, oldest first."""
    found = []
    for number, time, text in sorted(fetch_posts(CHANNEL)):
        if result := classify(text):
            found.append(Announcement(number, time, *result))
    return found


def _stamp(time: dt.datetime) -> str:
    return f"{time.astimezone(KYIV_TZ):%d.%m %H:%M}"


def update(record: dict[str, Any], found: list[Announcement], now: dt.datetime) -> tuple[dict[str, Any], str]:
    """Apply new announcements to the saved record; returns it and the message to send, if any."""
    fresh = [a for a in found if a.post > record.get("post", 0) and now - a.time < ACTIVE_FOR]
    if not fresh:
        return record, ""
    latest = fresh[-1]
    was_active = is_active(record, now)
    record = {**record, "post": latest.post, "seen": latest.time.isoformat(), "active": latest.kind == "start"}
    source = f"ДТЕК, {_stamp(latest.time)}: {latest.headline}"
    if latest.kind == "end":
        record.pop("told", None)
        return record, f"✅ Екстрені відключення скасовано, знову діє графік.\n\n{source}" if was_active else ""

    told = record.get("told")
    if was_active and told and now - dt.datetime.fromisoformat(told) < REMIND_AFTER:
        return record, ""
    record["told"] = now.isoformat()
    title = "Екстрені (аварійні) відключення тривають" if was_active else "Екстрені (аварійні) відключення"
    return record, (
        f"⚠️ {title}\nГрафік зараз не діє: світло можуть вимкнути або увімкнути будь-коли.\n\n{source}"
    )


def is_active(record: dict[str, Any], now: dt.datetime) -> bool:
    return bool(record.get("active")) and now - dt.datetime.fromisoformat(record["seen"]) < ACTIVE_FOR


def on_site(banner: str) -> bool:
    """Whether the site's banner (already limited to our area) says emergency outages are in force."""
    return any(
        _HEAD_RE.search(line) and not _END_RE.search(line) and not _GENERAL_RE.search(line)
        for line in banner.splitlines()
    )


def card_notice(record: dict[str, Any], now: dt.datetime, banner: str = "") -> str:
    """One line for the card and its caption while emergency outages are in force."""
    if not is_active(record, now):
        just_ended = record.get("active") is False and now - dt.datetime.fromisoformat(record["seen"]) < SITE_LAG
        if on_site(banner) and not just_ended:
            return "Екстрені відключення: графік не діє"
        return ""
    seen = dt.datetime.fromisoformat(record["seen"])
    return f"Екстрені відключення: графік може не діяти (ДТЕК, {_stamp(seen)})"
