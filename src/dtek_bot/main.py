from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from dtek_bot.render import render_schedule_card
from dtek_bot import emergency
from dtek_bot.schedule import (
    KYIV_TZ,
    OutageSnapshot,
    ScheduleNotReady,
    describe_changes,
    fetch_snapshot,
    normalize_attention,
    parse_snapshot,
)
from dtek_bot.telegram_client import TelegramError, build_caption, parse_chat_ids, send_message, send_photo

STATE_VERSION = 2

# DTEK often edits tomorrow several times in a row: wait this long and send one card, not three.
TOMORROW_HOLD = dt.timedelta(minutes=9)
# A problem must last this long before the owner hears about it (single hiccups are normal).
ALERT_AFTER = dt.timedelta(minutes=30)
# The feed may stay untouched for hours when nothing changes, but not for this long.
STALE_AFTER = dt.timedelta(hours=14)

# sender(token, chat_id, photo, caption, silent=bool) -> file_id | None; photo: PNG path or file_id.
Sender = Callable[..., "str | None"]
# alerter(token, chat_id, text, silent=bool)
Alerter = Callable[..., None]


@dataclass
class RunResult:
    sent: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # transient: retried on the next run
    dropped: list[str] = field(default_factory=list)  # permanent: chat unusable, not retried
    state_changed: bool = False
    rendered: bool = False
    problem: str = ""  # the feed could not be used at all this run
    note: str = ""


def _warn(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{message}")
    else:
        print(f"warning: {message}", file=sys.stderr)


def _load_state(state_file: Path) -> dict[str, Any]:
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _recipient_key(token: str, chat_id: str) -> str:
    # The Actions cache of a public repo is not a place for raw chat IDs: keep a keyed hash.
    return hmac.new(token.encode("utf-8"), chat_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _content(snapshot: OutageSnapshot) -> tuple[dict[str, str], str]:
    days = {snapshot.today.date.isoformat(): snapshot.today.code}
    if snapshot.tomorrow is not None:
        days[snapshot.tomorrow.date.isoformat()] = snapshot.tomorrow.code
    attention = hashlib.sha256(normalize_attention(snapshot.attention_text).encode("utf-8")).hexdigest()[:16]
    return days, attention


def _find_news(snapshot: OutageSnapshot, state: dict[str, Any]) -> set[str]:
    """Which parts hold information nobody has been sent yet; empty means nothing to send.

    Compared per calendar date, so at midnight "tomorrow" turning into "today" with the
    same slots is not news, and neither is tomorrow's row or the banner vanishing.
    """
    seen = state.get("days") or {}
    news = set()
    if seen.get(snapshot.today.date.isoformat()) != snapshot.today.code:
        news.add("today")
    if snapshot.tomorrow is not None:
        old = seen.get(snapshot.tomorrow.date.isoformat())
        if old is None:
            news.add("tomorrow published")
        elif old != snapshot.tomorrow.code:
            news.add("tomorrow edited")
    if snapshot.attention_text and state.get("attention") != _content(snapshot)[1]:
        news.add("banner")
    return news


def _describe(snapshot: OutageSnapshot, seen_days: dict[str, str]) -> dict[dt.date, str]:
    changes = {}
    for day in (snapshot.today, snapshot.tomorrow):
        old = seen_days.get(day.date.isoformat()) if day else None
        if day and old and (text := describe_changes(old, day)):
            changes[day.date] = text
    return changes


def _is_night(now: dt.datetime) -> bool:
    """00:00-07:00 Kyiv: cards still arrive, but without a sound."""
    return now.hour < 7


def _parse_iso(value: object) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _is_older(candidate: str, reference: str) -> bool:
    c, r = _parse_iso(candidate), _parse_iso(reference)
    return c is not None and r is not None and c < r


def _is_outdated(snapshot: OutageSnapshot, state: dict[str, Any]) -> bool:
    """True for a lagging copy: acting on it would re-send a schedule already replaced.

    DTEK's own edit time decides, because it means the same in every source; `last_updated`
    (when a source looked) is used only where that time is unknown.
    """
    sent = _parse_iso(state.get("revision"))
    if sent and snapshot.revision:
        return snapshot.revision < sent
    return _is_older(snapshot.last_updated, state.get("last_updated") or "")


def _track_health(health: dict[str, Any], problem: str, now: dt.datetime) -> tuple[dict[str, Any], str]:
    """Follow an outage of the bot itself; returns the new health record and an alert to send."""
    if not problem:
        return {}, "✅ Бот графіків знову працює." if health.get("alerted") else ""
    since = _parse_iso(health.get("since"))
    if since is None:
        return {"since": now.isoformat()}, ""
    if health.get("alerted") or now - since < ALERT_AFTER:
        return health, ""
    text = f"⚠️ Бот графіків не працює з {since.astimezone(KYIV_TZ):%d.%m %H:%M}.\nПричина: {problem}"
    return {**health, "alerted": True}, text[:1000]


def _upgrade_state(raw: dict[str, Any], snapshot: OutageSnapshot) -> tuple[dict[str, Any], bool]:
    """Return a v2 state and whether it differs from what is on disk.

    A v1 state ({"fingerprint": ...}) that matches the current snapshot is adopted silently,
    so deploying this version does not re-send the card everyone already has.
    """
    if raw.get("version") == STATE_VERSION:
        state = dict(raw)
        state["days"] = raw.get("days") if isinstance(raw.get("days"), dict) else {}
        state["changes"] = raw.get("changes") if isinstance(raw.get("changes"), dict) else {}
        state["retry"] = [k for k in raw.get("retry") or [] if isinstance(k, str)]
        return state, False
    if isinstance(raw.get("fingerprint"), str) and raw["fingerprint"] == snapshot.fingerprint:
        days, attention = _content(snapshot)
        seeded = {"version": STATE_VERSION, "days": days, "attention": attention, "retry": [],
                  "last_updated": snapshot.last_updated}
        return seeded, True
    return {"version": STATE_VERSION, "days": {}, "attention": None, "retry": [], "last_updated": ""}, True


def run_once(
    *,
    state_file: Path,
    image_path: Path,
    queue: str,
    token: str,
    chat_ids_raw: str,
    owner_chat_id: str = "",
    force_send: bool = False,
    dry_run: bool = False,
    fetcher: Callable[[], dict[str, Any]] | None = None,
    sender: Sender | None = None,
    alerter: Alerter | None = None,
    announcer: Callable[[], list[emergency.Announcement]] | None = None,
    now: dt.datetime | None = None,
) -> RunResult:
    """Fetch the schedule, send the card to whoever lacks the latest news, watch the bot's health.

    The owner (`owner_chat_id`, by default the first recipient) is told when the feed has been
    unusable for ALERT_AFTER, and again when it recovers. Nobody else gets service messages.
    """
    now = (now or dt.datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    token = token.strip()
    chat_ids = parse_chat_ids(chat_ids_raw)
    snapshot: OutageSnapshot | None = None
    problem = fatal = ""
    try:
        if fetcher is not None:
            snapshot = parse_snapshot(fetcher(), queue=queue, now=now)
        else:
            snapshot = fetch_snapshot(queue, now)
        updated = _parse_iso(snapshot.last_updated)
        if updated and now - updated > STALE_AFTER:
            problem = f"джерело не оновлювалося з {updated.astimezone(KYIV_TZ):%d.%m %H:%M}"
    except ScheduleNotReady as exc:
        problem = str(exc)
    except Exception as exc:  # noqa: BLE001 - reported to the owner, and the run turns red
        if dry_run:
            raise
        problem = fatal = f"{type(exc).__name__}: {exc}"

    if dry_run:
        if snapshot is None:
            return RunResult(note=problem)
        render_schedule_card(snapshot, image_path)
        return RunResult(rendered=True, note="dry-run")

    state = _load_state(state_file)
    old_health = state.pop("health", None) or {}
    old_urgent = state.pop("emergency", None) or {}
    urgent = old_urgent
    banner = snapshot.attention_text if snapshot else ""
    if announcer is not None and token:
        try:
            urgent, text = emergency.update(old_urgent, announcer(), now)
            if text:
                urgent = {**urgent, "text": text, "pending": [_recipient_key(token, c) for c in chat_ids]}
        except Exception as exc:  # noqa: BLE001 - the schedule must still go out
            _warn(f"DTEK channel unusable: {type(exc).__name__}: {exc}")
            problem = problem or f"не читається канал ДТЕК з екстреними відключеннями ({type(exc).__name__})"
        card = None
        if urgent.get("pending") and snapshot is not None:
            card = render_schedule_card(
                snapshot, image_path.with_name("emergency.png"), notice=emergency.card_notice(urgent, now, banner)
            )
        urgent = _send_urgent(
            urgent, token=token, chat_ids=chat_ids, now=now, card=card,
            send_text=alerter or send_message, send_card=sender or send_photo,
        )
    if snapshot is None:
        result = RunResult(problem=fatal, note=f"{problem}; waiting for upstream")
    else:
        state, result = _deliver(
            snapshot, state, image_path=image_path, token=token, chat_ids=chat_ids,
            force_send=force_send, send_fn=sender or send_photo, now=now,
            notice=emergency.card_notice(urgent, now, banner),
        )

    health, alert = _track_health(old_health, problem, now)
    owner = owner_chat_id.strip() or (chat_ids[0] if chat_ids else "")
    if alert and token and owner:
        try:
            (alerter or send_message)(token, owner, alert, silent=_is_night(now))
        except Exception as exc:  # noqa: BLE001 - try again next run
            _warn("Owner alert failed: " + str(exc).replace(owner, "[redacted]").replace(token, "[redacted]"))
            health = old_health
    if health != old_health or urgent != old_urgent:
        result.state_changed = True
    if result.state_changed:
        extra = {key: value for key, value in (("health", health), ("emergency", urgent)) if value}
        _save_state(state_file, {**state, **extra})
    return result


def _send_urgent(
    record: dict[str, Any], *, token: str, chat_ids: list[str], now: dt.datetime,
    card: Path | None, send_text: Alerter, send_card: Sender,
) -> dict[str, Any]:
    """Tell everybody still waiting about the latest emergency; failures wait for the next run.

    The message is the card with the announcement as its caption, or plain text without a schedule.
    """
    pending = record.get("pending")
    if not pending:
        return record
    left = []
    for position, chat_id in enumerate(chat_ids, start=1):
        key = _recipient_key(token, chat_id)
        if key not in pending:
            continue
        try:
            if card is not None:
                send_card(token, chat_id, card, record["text"][:1024], silent=_is_night(now))
            else:
                send_text(token, chat_id, record["text"], silent=_is_night(now))
            print(f"Sent emergency message to recipient #{position}")
        except Exception as exc:  # noqa: BLE001 - one bad chat must not block the others
            _warn(f"Emergency message to recipient #{position} failed: "
                  + str(exc).replace(chat_id, "[redacted]").replace(token, "[redacted]"))
            if not (isinstance(exc, TelegramError) and exc.permanent):
                left.append(key)
    return {**record, "pending": left}


def _deliver(
    snapshot: OutageSnapshot,
    raw_state: dict[str, Any],
    *,
    image_path: Path,
    token: str,
    chat_ids: list[str],
    force_send: bool,
    send_fn: Sender,
    now: dt.datetime,
    notice: str = "",
) -> tuple[dict[str, Any], RunResult]:
    """Decide who needs a card, send it, and return the state to save if it changed."""
    state, state_changed = _upgrade_state(raw_state, snapshot)

    if not force_send and _is_outdated(snapshot, state):
        # Raw-CDN fallback can lag the API by minutes; acting on it would re-send an old card.
        return state, RunResult(
            state_changed=state_changed, note=f"older copy ({snapshot.update_text}, {snapshot.last_updated}); skipped"
        )

    news = _find_news(snapshot, state)
    if news == {"tomorrow edited"} and not force_send:
        held_since = _parse_iso(state.get("hold"))
        if held_since is None:
            state["hold"] = now.isoformat()
            state_changed = True
        if held_since is None or now - held_since < TOMORROW_HOLD:
            news = set()
    elif state.pop("hold", None):
        state_changed = True  # sent along with other news below, or the edit was reverted

    fresh = force_send or bool(news)
    if fresh:
        targets = chat_ids
    else:
        pending = set(state["retry"])
        targets = [c for c in chat_ids if token and _recipient_key(token, c) in pending]
        if pending and token and not targets:
            state["retry"] = []  # pending recipients were removed from TG_CHAT_ID
            state_changed = True

    if not targets:
        if fresh:
            raise RuntimeError("TG_CHAT_ID is empty")
        note = "tomorrow edited; waiting for further edits" if state.get("hold") else "no changes"
        return state, RunResult(state_changed=state_changed, note=note)
    if not token:
        raise RuntimeError("TG_BOT_TOKEN is empty")

    if fresh:
        changes = _describe(snapshot, state["days"])
        days, attention = _content(snapshot)
        kept = {d: c for d, c in state["days"].items() if d >= snapshot.today.date.isoformat()}
        state["days"] = {**kept, **days}
        state["attention"] = attention
        state["changes"] = {day.isoformat(): text for day, text in changes.items()}
        state.pop("hold", None)
    else:
        # A late recipient gets the same explanation the others already received.
        changes = {dt.date.fromisoformat(day): text for day, text in state.get("changes", {}).items()}

    render_schedule_card(snapshot, image_path, changes, notice)
    caption = build_caption(snapshot, changes, notice)
    silent = _is_night(now)
    result = RunResult(rendered=True, state_changed=True)
    retry: list[str] = []
    file_id: str | None = None  # after the first upload, others get Telegram's copy instantly

    for position, chat_id in enumerate(chat_ids, start=1):
        if chat_id not in targets:
            continue
        label = f"recipient #{position}"
        try:
            try:
                returned = send_fn(token, chat_id, file_id or image_path, caption, silent=silent)
            except TelegramError as exc:
                if file_id is None or exc.permanent or exc.retryable:
                    raise
                returned = send_fn(token, chat_id, image_path, caption, silent=silent)  # file_id rejected
            file_id = file_id or returned
            result.sent.append(label)
        except Exception as exc:  # noqa: BLE001 - one bad chat must not block the others
            safe_err = str(exc).replace(chat_id, "[redacted]").replace(token, "[redacted]")
            if isinstance(exc, TelegramError) and exc.permanent:
                result.dropped.append(f"{label}: {safe_err}")
            else:
                result.failed.append(f"{label}: {safe_err}")
                retry.append(_recipient_key(token, chat_id))

    state["retry"] = retry
    state["last_updated"] = snapshot.last_updated or state.get("last_updated") or ""
    if snapshot.revision:
        state["revision"] = snapshot.revision.isoformat()
    return state, result


def _write_github_output(**values: object) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={str(value).lower()}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DTEK Kyiv Oblast Telegram schedule notifier")
    parser.add_argument("--state-file", type=Path, default=Path(".cache/state.json"))
    parser.add_argument("--image-path", type=Path, default=Path(".cache/schedule.png"))
    parser.add_argument("--force-send", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    queue = (os.environ.get("DTEK_QUEUE") or "GPV5.1").strip() or "GPV5.1"
    result = run_once(
        state_file=args.state_file,
        image_path=args.image_path,
        queue=queue,
        token=os.environ.get("TG_BOT_TOKEN", ""),
        chat_ids_raw=os.environ.get("TG_CHAT_ID", ""),
        owner_chat_id=os.environ.get("TG_OWNER_CHAT_ID", ""),
        announcer=emergency.fetch_announcements,
        force_send=args.force_send,
        dry_run=args.dry_run,
    )

    if result.problem:
        _warn(f"Schedule feed unusable: {result.problem}")
    for line in result.dropped:
        _warn(f"Not delivered, chat unusable (re-add the bot or fix TG_CHAT_ID): {line}")
    for line in result.failed:
        _warn(f"Not delivered, will retry on the next run: {line}")
    if args.dry_run and result.rendered:
        print(f"Dry-run complete for {queue}; rendered {args.image_path}")
    elif result.sent:
        print(f"Sent updated schedule card for {queue} to {len(result.sent)} recipient(s)")
    else:
        detail = f" ({result.note})" if result.note and result.note != "no changes" else ""
        print(f"No schedule changes for {queue}; skipped send{detail}")

    _write_github_output(state_changed=result.state_changed, sent=len(result.sent))
    return 1 if result.failed or result.problem else 0


if __name__ == "__main__":
    raise SystemExit(main())
