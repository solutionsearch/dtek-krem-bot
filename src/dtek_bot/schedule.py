from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.request
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

KYIV_TZ = ZoneInfo("Europe/Kyiv")
DEFAULT_DATA_URL = (
    "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
)
API_DATA_URL = (
    "https://api.github.com/repos/uapowerguardkit/outage-data-ua/contents/data/kyiv-region.json"
)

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


def relevant_attention(text: str) -> str:
    """Keep banner lines about Бучанський район or the whole oblast; drop other districts.

    The unit is a line: DTEK writes one notice per line, and a notice's follow-up sentence
    ("...Білоцерківський район. Тут графіки не діють.") must go with the district it names.
    The result drives both change detection and what the card shows.
    """
    kept = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and (_HOME_AREA_RE.search(line) or not _OTHER_AREA_RE.search(line))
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


def fetch_schedule_json(url: str | None = None, timeout: int = 20) -> dict[str, Any]:
    """Fetch and decode the Kyiv Oblast outage JSON feed (preferring fresh GitHub API)."""
    base_headers = {"User-Agent": "dtek-krem-notifier/1.0"}
    if url is not None:
        return _fetch_json(url, base_headers, timeout)

    api_headers = {**base_headers, "Accept": "application/vnd.github.raw+json"}
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        api_headers["Authorization"] = f"Bearer {gh_token}"

    try:
        return _fetch_json(API_DATA_URL, api_headers, timeout)
    except _FETCH_ERRORS as exc:
        # raw.githubusercontent.com is CDN-cached for up to 5 min, so it is only a fallback;
        # main.run_once refuses data older than what was already sent.
        print(
            f"warning: GitHub API fetch failed ({exc.__class__.__name__}: {exc}); using raw CDN copy",
            file=sys.stderr,
        )
        return _fetch_json(DEFAULT_DATA_URL, base_headers, timeout)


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


def _build_day_schedule(day_date: dt.date, queue_hours: dict[str, Any]) -> DaySchedule:
    slots: list[str] = []
    for hour in range(1, 25):
        raw_state = queue_hours.get(str(hour))
        pair = _HOUR_TO_SLOTS.get(raw_state)
        if pair is None:
            raise ScheduleError(f"Unknown or missing state {raw_state!r} for hour {hour} on {day_date}")
        slots.extend(pair)
    slot_tuple = tuple(slots)
    return DaySchedule(date=day_date, slots=slot_tuple, outages=_merge_outages(slot_tuple))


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

    normalized_attention = normalize_attention(attention_text)
    fp_body = json.dumps(
        {
            "queue": queue,
            "today": [today_schedule.date.isoformat(), list(today_schedule.slots)],
            "tomorrow": (
                [tomorrow_schedule.date.isoformat(), list(tomorrow_schedule.slots)]
                if tomorrow_schedule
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
        today=today_schedule,
        tomorrow=tomorrow_schedule,
        fingerprint=fingerprint,
        last_updated=str(payload.get("lastUpdated") or "").strip(),
    )
