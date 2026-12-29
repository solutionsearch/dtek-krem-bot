"""Last-resort source: a public Telegram channel that posts the Kyiv Oblast schedule as text.

Read through Telegram's open web preview (t.me/s/...). It is unofficial and nobody promises
its format, so parsing is strict: anything unexpected means "no data", never "no outages".
"""

from __future__ import annotations

import datetime as dt
import html
import re
import urllib.request

from dtek_bot.schedule import KYIV_TZ, OutageSnapshot, ScheduleError, ScheduleNotReady, make_day, make_snapshot

CHANNEL = "grafik_kyivregion"
_MAX_PAGES = 4  # 20 posts each; one update is up to 12 posts, one per queue

_HEADER_RE = re.compile(r"Графік відключень для (\d\.\d) черги на (\d\d)\.(\d\d)\.(\d{4})$")
_INTERVAL_RE = re.compile(r"(\d{1,2}):(\d\d)\s*[-–]\s*(\d{1,2}):(\d\d)(?:\s*\(.*\))?$")


def _slot(hour: str, minute: str) -> int:
    if minute == "59" and hour == "23":
        return 48
    if minute not in ("00", "30") or int(hour) > 24:
        raise ScheduleError(f"Telegram: odd time {hour}:{minute}")
    return int(hour) * 2 + (minute == "30")


def parse_post(text: str, queue: str) -> dict[dt.date, tuple[str, ...]]:
    """Return {date: 48 slots} for `queue` ('5.1'); raises ScheduleError on anything unfamiliar."""
    days: dict[dt.date, list[str]] = {}
    current: list[str] | None = None
    for raw in text.splitlines():
        line = raw.strip().lstrip("🗓🕒\ufe0f ")
        if not line:
            continue
        if header := _HEADER_RE.match(line):
            if header[1] != queue:
                raise ScheduleError(f"Telegram: post mixes queues {queue} and {header[1]}")
            current = days[dt.date(int(header[4]), int(header[3]), int(header[2]))] = ["on"] * 48
        elif current is not None and (interval := _INTERVAL_RE.match(line)):
            start, end = _slot(interval[1], interval[2]), _slot(interval[3], interval[4]) or 48
            if not start < end <= 48:
                raise ScheduleError(f"Telegram: odd interval {line!r}")
            current[start:end] = ["off"] * (end - start)
        else:
            raise ScheduleError(f"Telegram: unknown line {line[:60]!r}")
    if any("off" not in slots for slots in days.values()):
        raise ScheduleError("Telegram: a day without intervals")  # could equally be a cut-off post
    return {day: tuple(slots) for day, slots in days.items()}


def _posts(page: str) -> list[tuple[int, dt.datetime, str]]:
    posts = []
    for block in page.split("tgme_widget_message_wrap")[1:]:
        number = re.search(r'data-post="[^"/]+/(\d+)"', block)
        body = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', block, re.S)
        time = re.search(r'<time datetime="([^"]+)" class="time"', block)
        if number and body and time:
            text = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", body[1])))
            posts.append((int(number[1]), dt.datetime.fromisoformat(time[1]), text))
    return posts


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "dtek-krem-notifier/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


def fetch_posts(channel: str) -> list[tuple[int, dt.datetime, str]]:
    """(number, time, text) of a public channel's latest ~20 posts."""
    posts = _posts(_get(f"https://t.me/s/{channel}"))
    if not posts:
        raise ScheduleError(f"Telegram: no posts found in {channel}")
    return posts


def fetch_telegram_snapshot(queue: str, now: dt.datetime) -> OutageSnapshot:
    """Snapshot from the newest post about `queue` ('GPV5.1')."""
    short = queue.removeprefix("GPV")
    url = f"https://t.me/s/{CHANNEL}"
    for _ in range(_MAX_PAGES):
        posts = _posts(_get(url))
        if not posts:
            raise ScheduleError("Telegram: no posts found")
        for _, posted, text in sorted(posts, reverse=True):
            if f"для {short} черги" not in text:
                continue
            days = parse_post(text, short)
            today = now.astimezone(KYIV_TZ).date()
            if today not in days:
                raise ScheduleNotReady(f"Telegram: newest post has no {today.isoformat()}")
            tomorrow = today + dt.timedelta(days=1)
            return make_snapshot(
                queue=queue,
                today=make_day(today, days[today]),
                tomorrow=make_day(tomorrow, days[tomorrow]) if tomorrow in days else None,
                update_text=f"{posted.astimezone(KYIV_TZ):%d.%m.%Y %H:%M}",
                last_updated=posted.isoformat(),
            )
        url = f"https://t.me/s/{CHANNEL}?before={min(p[0] for p in posts)}"
    raise ScheduleError(f"Telegram: no recent post for queue {short}")
