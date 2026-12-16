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
from dtek_bot.schedule import (
    OutageSnapshot,
    ScheduleNotReady,
    fetch_schedule_json,
    normalize_attention,
    parse_snapshot,
)
from dtek_bot.telegram_client import TelegramError, build_caption, parse_chat_ids, send_photo

STATE_VERSION = 2

# sender(token, chat_id, photo, caption) -> file_id | None; photo is a PNG path or a file_id.
Sender = Callable[[str, str, "Path | str", str], "str | None"]


@dataclass
class RunResult:
    sent: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # transient: retried on the next run
    dropped: list[str] = field(default_factory=list)  # permanent: chat unusable, not retried
    state_changed: bool = False
    rendered: bool = False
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


def _has_new_info(snapshot: OutageSnapshot, state: dict[str, Any]) -> bool:
    """True only for information nobody has been sent yet.

    Compared per calendar date, so at midnight "tomorrow" turning into "today" with the
    same slots is not news, and tomorrow's row vanishing from the feed is not news either.
    """
    days, attention = _content(snapshot)
    seen_days = state.get("days") or {}
    if any(seen_days.get(day) != code for day, code in days.items()):
        return True
    return state.get("attention") != attention


def _is_older(candidate: str, reference: str) -> bool:
    def parse(value: str) -> dt.datetime | None:
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return None

    c, r = parse(candidate), parse(reference)
    return c is not None and r is not None and c < r


def _upgrade_state(raw: dict[str, Any], snapshot: OutageSnapshot) -> tuple[dict[str, Any], bool]:
    """Return a v2 state and whether it differs from what is on disk.

    A v1 state ({"fingerprint": ...}) that matches the current snapshot is adopted silently,
    so deploying this version does not re-send the card everyone already has.
    """
    if raw.get("version") == STATE_VERSION:
        state = dict(raw)
        state["days"] = raw.get("days") if isinstance(raw.get("days"), dict) else {}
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
    force_send: bool = False,
    dry_run: bool = False,
    fetcher: Callable[[], dict[str, Any]] | None = None,
    sender: Sender | None = None,
    now: dt.datetime | None = None,
) -> RunResult:
    """Fetch the schedule, and send the card to whoever has not seen the latest information."""
    payload = (fetcher or fetch_schedule_json)()
    try:
        snapshot = parse_snapshot(payload, queue=queue, now=now)
    except ScheduleNotReady as exc:
        return RunResult(note=f"{exc}; waiting for upstream")

    if dry_run:
        render_schedule_card(snapshot, image_path, now=now)
        return RunResult(rendered=True, note="dry-run")

    state, state_changed = _upgrade_state(_load_state(state_file), snapshot)

    if not force_send and _is_older(snapshot.last_updated, state.get("last_updated") or ""):
        # Raw-CDN fallback can lag the API by minutes; acting on it would re-send an old card.
        return RunResult(note=f"stale feed copy {snapshot.last_updated}; skipped")

    token = token.strip()
    chat_ids = parse_chat_ids(chat_ids_raw)
    new_info = force_send or _has_new_info(snapshot, state)
    if new_info:
        targets = chat_ids
    else:
        pending = set(state["retry"])
        targets = [c for c in chat_ids if token and _recipient_key(token, c) in pending]
        if pending and token and not targets:
            state["retry"] = []  # pending recipients were removed from TG_CHAT_ID
            state_changed = True

    if not targets:
        if new_info:
            raise RuntimeError("TG_CHAT_ID is empty")
        if state_changed:
            _save_state(state_file, state)
        return RunResult(state_changed=state_changed, note="no changes")
    if not token:
        raise RuntimeError("TG_BOT_TOKEN is empty")

    render_schedule_card(snapshot, image_path, now=now)
    caption = build_caption(snapshot)
    send_fn = sender or send_photo
    result = RunResult(rendered=True)
    position = {chat_id: idx for idx, chat_id in enumerate(chat_ids, start=1)}
    retry: list[str] = []
    file_id: str | None = None  # after the first upload, others get Telegram's copy instantly

    for chat_id in targets:
        label = f"recipient #{position[chat_id]}"
        try:
            try:
                returned = send_fn(token, chat_id, file_id or image_path, caption)
            except TelegramError as exc:
                if file_id is None or exc.permanent or exc.retryable:
                    raise
                returned = send_fn(token, chat_id, image_path, caption)  # file_id rejected: upload
            file_id = file_id or returned
            result.sent.append(label)
        except Exception as exc:  # noqa: BLE001 - one bad chat must not block the others
            safe_err = str(exc).replace(chat_id, "[redacted]")
            if token:
                safe_err = safe_err.replace(token, "[redacted]")
            if isinstance(exc, TelegramError) and exc.permanent:
                result.dropped.append(f"{label}: {safe_err}")
            else:
                result.failed.append(f"{label}: {safe_err}")
                retry.append(_recipient_key(token, chat_id))

    if new_info:
        days, attention = _content(snapshot)
        today_iso = snapshot.today.date.isoformat()
        kept = {d: c for d, c in state["days"].items() if d >= today_iso}
        state["days"] = {**kept, **days}
        state["attention"] = attention
    state["retry"] = retry
    state["last_updated"] = snapshot.last_updated or state.get("last_updated") or ""
    _save_state(state_file, state)
    result.state_changed = True
    return result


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
        force_send=args.force_send,
        dry_run=args.dry_run,
    )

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
    return 1 if result.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
