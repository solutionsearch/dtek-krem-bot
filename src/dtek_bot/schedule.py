from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Callable
from zoneinfo import ZoneInfo

KYIV_TZ = ZoneInfo("Europe/Kyiv")
_LONG_AGO = dt.datetime(2000, 1, 1, tzinfo=KYIV_TZ)
# Independent projects that each read DTEK's own page and publish the same JSON format.
# (name, repository, branch, file). Order matters only between equally fresh copies.
SOURCES: tuple[tuple[str, str, str, str], ...] = (
    ("uapowerguardkit", "uapowerguardkit/outage-data-ua", "main", "data/kyiv-region.json"),
    ("osinniy", "osinniy/outage-data-ua-clean", "main", "data/kyiv-region.json"),
    ("s-deer", "s-deer/outage-data", "main", "data/kyiv-region.json"),
)

# Some source normally looks at DTEK every few minutes; this long without a look is trouble.
BACKUP_AFTER = dt.timedelta(hours=2)

_HOUR_TO_SLOTS: dict[str, tuple[str, str]] = {
    "yes": ("on", "on"),
    "no": ("off", "off"),
    "first": ("off", "on"),
    "second": ("on", "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", "on"),
    "msecond": ("on", "maybe"),
}

# One character per half-hour slot: compact, human-readable day "code" kept in state.
_SLOT_CODES = {"on": ".", "off": "X", "maybe": "?"}

# Banner filter. Home: Бучанський район (Буча, Бучанського, Бучі...). Other: any "<X>ський район"
# that is not ours, plus the other Kyiv Oblast raions' main towns, as stems that survive case
# endings (Білій Церкві, Броварах, Обухові...). Kyiv/oblast-wide lines match neither and are kept.
_HOME_AREA_RE = re.compile(r"\bбуч", re.IGNORECASE)
_OTHER_AREA_RE = re.compile(
    r"\b(?!бучан)\w+ськ\w*\s+район"
    r"|\b(?:білоцерків|біл\w*\s+церкв|борисп|бровар|вишгород|обух[іо]в|фаст[іо]в|славутич)",
    re.IGNORECASE,
)

# Site housekeeping ("технічні роботи", "повідомляйте в чат-боті") says nothing about outages.
_SITE_NOTICE_RE = re.compile(r"технічн\w+\s+робот|чат-?бот|сервіс", re.IGNORECASE)
_OUTAGE_RE = re.compile(r"відключен|знеструмлен|графік", re.IGNORECASE)

# Anything urlopen/json can throw for a bad or unreachable source. URLError, HTTPError,
# TimeoutError and ConnectionError are all OSError; JSONDecodeError/UnicodeDecodeError are ValueError.
_FETCH_ERRORS = (OSError, http.client.HTTPException, ValueError)


class ScheduleError(Exception):
    """Raised when upstream outage data is missing or malformed."""


class ScheduleNotReady(ScheduleError):
    """Upstream has no data for the current Kyiv date yet (typically right after midnight)."""


@dataclass(frozen=True)
class DaySchedule:
    """Normalized 48 half-hour slots and merged outage intervals for one calendar day."""

    date: dt.date
    slots: tuple[str, ...]
    outages: tuple[tuple[str, str, str], ...]

    @property
    def code(self) -> str:
        """48-char slot string ('.' on, 'X' off, '?' maybe) used to detect real changes per date."""
        return "".join(_SLOT_CODES[s] for s in self.slots)


@dataclass(frozen=True)
class OutageSnapshot:
    """Parsed schedule snapshot and deterministic change-detection fingerprint."""

    queue: str
    update_text: str
    attention_text: str
    today: DaySchedule
    tomorrow: DaySchedule | None
    fingerprint: str
    last_updated: str = ""

    @property
    def revision(self) -> dt.datetime | None:
        """When DTEK itself last edited the schedule; comparable between sources."""
        try:
            return dt.datetime.strptime(self.update_text, "%d.%m.%Y %H:%M").replace(tzinfo=KYIV_TZ)
        except ValueError:
            return None


def relevant_attention(text: str) -> str:
    """Keep banner lines about Бучанський район or the whole oblast.

    Dropped: lines about other districts, and website notices that mention no outages.

    The unit is a line: DTEK writes one notice per line, and a notice's follow-up sentence
    ("...Білоцерківський район. Тут графіки не діють.") must go with the district it names.
    The result drives both change detection and what the card shows.
    """
    kept = [
        line.strip()
        for line in text.splitlines()
        if line.strip()
        and (_HOME_AREA_RE.search(line) or not _OTHER_AREA_RE.search(line))
        and (_OUTAGE_RE.search(line) or not _SITE_NOTICE_RE.search(line))
    ]
    return "\n".join(kept)


def normalize_attention(text: str) -> str:
    """Strip DD.MM(.YYYY) dates so the nightly '16.12' -> '17.12' banner edit is not a change."""
    return re.sub(r"\b\d{2}\.\d{2}(?:\.\d{4})?\b", "<DATE>", text.strip())


def _fetch_json(url: str, headers: dict[str, str], timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected JSON root type {type(data).__name__}")
    return data


def fetch_source_json(repo: str, branch: str, path: str, timeout: int = 20) -> dict[str, Any]:
    """Fetch one feed: fresh through the GitHub API, else the CDN copy (up to 5 min old)."""
    base_headers = {"User-Agent": "dtek-krem-notifier/1.0"}
    api_headers = {**base_headers, "Accept": "application/vnd.github.raw+json"}
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        api_headers["Authorization"] = f"Bearer {gh_token}"
    try:
        return _fetch_json(f"https://api.github.com/repos/{repo}/contents/{path}?ref={branch}", api_headers, timeout)
    except _FETCH_ERRORS as exc:
        print(f"warning: {repo}: GitHub API failed ({exc.__class__.__name__}: {exc}); using raw copy", file=sys.stderr)
        return _fetch_json(f"https://raw.githubusercontent.com/{repo}/{branch}/{path}", base_headers, timeout)


def _parse_time(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def fetch_snapshot(queue: str, now: dt.datetime) -> OutageSnapshot:
    """Read every source at once and return the one with DTEK's newest revision.

    One dead, late or malformed source costs nothing while another works. If nobody has managed
    to read DTEK for BACKUP_AFTER, the Telegram channel is asked too. Raises only when
    none is usable: ScheduleNotReady if at least one is alive but has no data for today yet.
    """

    def load(source: tuple[str, str, str, str]) -> OutageSnapshot | Exception:
        name, repo, branch, path = source
        try:
            return parse_snapshot(fetch_source_json(repo, branch, path), queue=queue, now=now)
        except (ScheduleError, *_FETCH_ERRORS) as exc:
            print(f"warning: source {name} unusable: {exc.__class__.__name__}: {exc}", file=sys.stderr)
            return exc

    with ThreadPoolExecutor(len(SOURCES)) as pool:
        results = list(pool.map(load, SOURCES))
    usable = [r for r in results if isinstance(r, OutageSnapshot)]
    looked = max((t for r in usable if (t := _parse_time(r.last_updated))), default=_LONG_AGO)
    if now - looked > BACKUP_AFTER:
        from dtek_bot.telegram_source import fetch_telegram_snapshot  # it imports this module

        try:
            backup = fetch_telegram_snapshot(queue, now)
            posted = _parse_time(backup.last_updated)
            if posted and posted > looked:  # else the feeds looked later and know better
                print("warning: feeds are silent; using the Telegram channel", file=sys.stderr)
                return backup
        except (ScheduleError, *_FETCH_ERRORS) as exc:
            print(f"warning: Telegram backup unusable: {exc.__class__.__name__}: {exc}", file=sys.stderr)
            results.append(exc)
    if not usable:
        not_ready = next((r for r in results if isinstance(r, ScheduleNotReady)), None)
        names = [source[0] for source in SOURCES] + ["telegram"]
        raise not_ready or ScheduleError("; ".join(f"{n}: {r}" for n, r in zip(names, results)))

    def freshness(snapshot: OutageSnapshot) -> dt.datetime:
        revision = snapshot.revision
        # A date from the future is a broken source, not a fresh one.
        return revision if revision and revision <= now + dt.timedelta(hours=1) else _LONG_AGO

    best = max(usable, key=freshness)  # max() keeps the first of equals: SOURCES order
    # "When did anybody last manage to read DTEK" is what the stale-feed alert needs.
    return replace(best, last_updated=max((s.last_updated for s in usable), default=""))


def _format_slot_time(slot_index: int) -> str:
    total_minutes = slot_index * 30
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours:02d}:{minutes:02d}"


def _merge_outages(slots: tuple[str, ...]) -> tuple[tuple[str, str, str], ...]:
    intervals: list[tuple[str, str, str]] = []
    idx = 0
    while idx < len(slots):
        kind = slots[idx]
        if kind not in ("off", "maybe"):
            idx += 1
            continue
        start = idx
        while idx < len(slots) and slots[idx] == kind:
            idx += 1
        intervals.append((_format_slot_time(start), _format_slot_time(idx), kind))
    return tuple(intervals)


def describe_changes(old_code: str, day: DaySchedule) -> str:
    """Say in words how a day differs from the version sent before ('' if it does not)."""

    def intervals(match: Callable[[str, str], bool]) -> str:
        flags = tuple("off" if match(o, n) else "on" for o, n in zip(old_code, day.code))
        return ", ".join(f"{start}–{end}" for start, end, _ in _merge_outages(flags))

    if len(old_code) != len(day.code):
        return ""
    parts = []
    if added := intervals(lambda o, n: n == "X" and o != "X"):
        parts.append(f"додали відключення {added}")
    if removed := intervals(lambda o, n: n == "." and o != "."):
        parts.append(f"скасували відключення {removed}")
    if maybe := intervals(lambda o, n: n == "?" and o != "?"):
        parts.append(f"можливе відключення {maybe}")
    return "; ".join(parts)


def make_day(day_date: dt.date, slots: tuple[str, ...]) -> DaySchedule:
    return DaySchedule(date=day_date, slots=slots, outages=_merge_outages(slots))


def _build_day_schedule(day_date: dt.date, queue_hours: dict[str, Any]) -> DaySchedule:
    slots: list[str] = []
    for hour in range(1, 25):
        raw_state = queue_hours.get(str(hour))
        pair = _HOUR_TO_SLOTS.get(raw_state)
        if pair is None:
            raise ScheduleError(f"Unknown or missing state {raw_state!r} for hour {hour} on {day_date}")
        slots.extend(pair)
    return make_day(day_date, tuple(slots))


def make_snapshot(
    *,
    queue: str,
    today: DaySchedule,
    tomorrow: DaySchedule | None,
    update_text: str,
    last_updated: str,
    attention_text: str = "",
) -> OutageSnapshot:
    normalized_attention = normalize_attention(attention_text)
    fp_body = json.dumps(
        {
            "queue": queue,
            "today": [today.date.isoformat(), list(today.slots)],
            "tomorrow": (
                [tomorrow.date.isoformat(), list(tomorrow.slots)]
                if tomorrow
                else None
            ),
            "attention": normalized_attention,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    fingerprint = hashlib.sha256(fp_body.encode("utf-8")).hexdigest()

    return OutageSnapshot(
        queue=queue,
        update_text=update_text,
        attention_text=attention_text,
        today=today,
        tomorrow=tomorrow,
        fingerprint=fingerprint,
        last_updated=last_updated,
    )


def parse_snapshot(
    payload: dict[str, Any],
    queue: str = "GPV5.1",
    now: dt.datetime | None = None,
) -> OutageSnapshot:
    """Parse raw outage-data-ua payload into an OutageSnapshot for the given queue."""
    fact = payload.get("fact")
    if not isinstance(fact, dict):
        raise ScheduleError("Missing 'fact' section in payload")
    raw_data = fact.get("data")
    if not isinstance(raw_data, dict) or not raw_data:
        raise ScheduleError("Missing or empty 'fact.data' in payload")

    current_kyiv = (now or dt.datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    today_date = current_kyiv.date()
    tomorrow_date = today_date + dt.timedelta(days=1)

    by_date: dict[dt.date, dict[str, Any]] = {}
    for ts_key, day_groups in raw_data.items():
        if not isinstance(day_groups, dict):
            continue
        try:
            day_date = dt.datetime.fromtimestamp(int(ts_key), tz=KYIV_TZ).date()
        except (TypeError, ValueError, OSError, OverflowError):
            print(f"warning: skipping invalid day key {ts_key!r}", file=sys.stderr)
            continue
        by_date[day_date] = day_groups

    today_groups = by_date.get(today_date)
    if not today_groups:
        raise ScheduleNotReady(f"Schedule data missing for {today_date.isoformat()}")
    today_hours = today_groups.get(queue)
    if not isinstance(today_hours, dict):
        raise ScheduleError(f"Queue {queue!r} not found for {today_date.isoformat()}")
    today_schedule = _build_day_schedule(today_date, today_hours)

    # Tomorrow is best-effort: a half-published or odd entry means "not published yet",
    # never a crashed run that also hides today's (valid) schedule.
    tomorrow_schedule: DaySchedule | None = None
    tomorrow_hours = (by_date.get(tomorrow_date) or {}).get(queue)
    if isinstance(tomorrow_hours, dict):
        try:
            tomorrow_schedule = _build_day_schedule(tomorrow_date, tomorrow_hours)
        except ScheduleError as exc:
            print(f"warning: ignoring incomplete tomorrow schedule: {exc}", file=sys.stderr)

    attention_obj = payload.get("attention") or {}
    raw_attention = (attention_obj.get("text") or "") if isinstance(attention_obj, dict) else ""
    attention_text = relevant_attention(str(raw_attention))
    update_text = str(fact.get("update") or "").strip()

    return make_snapshot(
        queue=queue,
        today=today_schedule,
        tomorrow=tomorrow_schedule,
        attention_text=attention_text,
        update_text=update_text,
        last_updated=str(payload.get("lastUpdated") or "").strip(),
    )
