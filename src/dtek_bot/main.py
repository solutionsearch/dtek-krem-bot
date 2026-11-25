from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Callable

from dtek_bot.render import render_schedule_card
from dtek_bot.schedule import OutageSnapshot, fetch_schedule_json, parse_snapshot
from dtek_bot.telegram_client import build_caption, parse_chat_ids, send_photo


def _load_fingerprint(state_file: Path) -> str | None:
    if not state_file.exists():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict):
        fp = data.get("fingerprint")
        return fp if isinstance(fp, str) else None
    return None


def _save_fingerprint(state_file: Path, fingerprint: str) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"fingerprint": fingerprint}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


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
    sender: Callable[[str, str, Path, str], None] | None = None,
) -> bool:
    """Fetch schedule, render card on change, send to Telegram, and persist fingerprint."""
    payload = (fetcher or fetch_schedule_json)()
    snapshot: OutageSnapshot = parse_snapshot(payload, queue=queue)

    if not force_send and not dry_run and _load_fingerprint(state_file) == snapshot.fingerprint:
        return False

    render_schedule_card(snapshot, image_path)
    if dry_run:
        return True

    if not token.strip():
        raise RuntimeError("TG_BOT_TOKEN is empty")
    chat_ids = parse_chat_ids(chat_ids_raw)
    if not chat_ids:
        raise RuntimeError("TG_CHAT_ID is empty")

    caption = build_caption(snapshot)
    send_fn = sender or send_photo
    errors: list[str] = []
    for idx, chat_id in enumerate(chat_ids, start=1):
        try:
            send_fn(token.strip(), chat_id, image_path, caption)
        except Exception as exc:  # noqa: BLE001
            safe_err = str(exc).replace(chat_id, "[redacted]")
            errors.append(f"recipient #{idx}: {safe_err}")

    if errors:
        raise RuntimeError("Delivery failed for " + "; ".join(errors))

    _save_fingerprint(state_file, snapshot.fingerprint)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DTEK Kyiv Oblast Telegram schedule notifier")
    parser.add_argument("--state-file", type=Path, default=Path(".cache/state.json"))
    parser.add_argument("--image-path", type=Path, default=Path(".cache/schedule.png"))
    parser.add_argument("--force-send", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    queue = (os.environ.get("DTEK_QUEUE") or "GPV5.1").strip() or "GPV5.1"
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_ids_raw = os.environ.get("TG_CHAT_ID", "")

    changed = run_once(
        state_file=args.state_file,
        image_path=args.image_path,
        queue=queue,
        token=token,
        chat_ids_raw=chat_ids_raw,
        force_send=args.force_send,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        print(f"Dry-run complete for {queue}; rendered {args.image_path}")
    elif changed:
        print(f"Sent updated schedule card for {queue}")
    else:
        print(f"No schedule changes for {queue}; skipped send")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
