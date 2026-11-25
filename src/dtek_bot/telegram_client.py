from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from dtek_bot.schedule import DaySchedule, OutageSnapshot


def parse_chat_ids(raw: str) -> list[str]:
    """Parse a comma-separated list of Telegram chat IDs, stripping whitespace."""
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def _format_day_caption(label: str, day: DaySchedule | None) -> str:
    if day is None:
        return f"{label}: ще не опубліковано"
    off_parts = [f"{s}–{e}" for s, e, kind in day.outages if kind == "off"]
    maybe_parts = [f"{s}–{e}" for s, e, kind in day.outages if kind == "maybe"]
    parts = list(off_parts)
    if maybe_parts:
        parts.append("можливо " + ", ".join(maybe_parts))
    summary = ", ".join(parts) if parts else "без відключень"
    return f"{label} ({day.date:%d.%m}): {summary}"


def build_caption(snapshot: OutageSnapshot) -> str:
    """Build a concise Ukrainian photo caption summarizing Today and Tomorrow."""
    queue_label = snapshot.queue.removeprefix("GPV").strip()
    lines = [
        f"Київська обл. · Черга {queue_label}",
        _format_day_caption("Сьогодні", snapshot.today),
        _format_day_caption("Завтра", snapshot.tomorrow),
    ]
    if snapshot.update_text:
        lines.append(f"Оновлено ДТЕК: {snapshot.update_text}")
    return "\n".join(lines)[:1024]


def _encode_multipart(
    fields: dict[str, str],
    file_field: str,
    filename: str,
    file_bytes: bytes,
) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: image/png\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def send_photo(
    token: str,
    chat_id: str,
    image_path: Path,
    caption: str,
    opener: Callable[..., object] | None = None,
) -> None:
    """Upload a PNG schedule card to Telegram Bot API sendPhoto."""
    body, content_type = _encode_multipart(
        fields={"chat_id": chat_id, "caption": caption},
        file_field="photo",
        filename=image_path.name,
        file_bytes=image_path.read_bytes(),
    )
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": content_type},
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=25) as resp:  # type: ignore[attr-defined]
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").replace(chat_id, "[redacted]")
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        reason = str(exc.reason).replace(chat_id, "[redacted]")
        raise RuntimeError(f"Telegram network error: {reason}") from exc

    if not isinstance(data, dict) or not data.get("ok"):
        safe_data = json.dumps(data, ensure_ascii=False).replace(chat_id, "[redacted]")
        raise RuntimeError(f"Telegram API returned error: {safe_data}")
