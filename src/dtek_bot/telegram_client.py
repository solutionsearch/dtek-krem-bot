from __future__ import annotations

import datetime as dt
import http.client
import json
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from dtek_bot.schedule import DaySchedule, OutageSnapshot

# Telegram answers these when the chat itself is unusable: retrying every run would only
# spam the other recipients (and the Actions log) without ever succeeding.
_PERMANENT_MARKERS = (
    "chat not found",
    "bot was blocked",
    "bot was kicked",
    "user is deactivated",
    "group chat was upgraded",
    "not enough rights",
    "have no rights",
    "peer_id_invalid",
)
_MAX_RETRY_AFTER = 30.0


class TelegramError(RuntimeError):
    """Delivery failure.

    permanent: the chat is unusable (blocked bot, deleted chat) - retrying is pointless.
    retryable: a 429/5xx/network hiccup that is worth repeating, after `retry_after` if given.
    """

    def __init__(
        self,
        message: str,
        *,
        permanent: bool = False,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.permanent = permanent
        self.retryable = retryable
        self.retry_after = retry_after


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


def build_caption(
    snapshot: OutageSnapshot, changes: Mapping[dt.date, str] | None = None, notice: str = ""
) -> str:
    """Build a concise Ukrainian photo caption: what changed first, then Today and Tomorrow."""
    changes = changes or {}
    lines = [f"⚠️ {notice}"] if notice else []
    for label, day in (("Сьогодні", snapshot.today), ("Завтра", snapshot.tomorrow)):
        if day is not None and changes.get(day.date):
            lines.append(f"⚡ {label}: {changes[day.date]}")
    lines += [
        _format_day_caption("Сьогодні", snapshot.today),
        _format_day_caption("Завтра", snapshot.tomorrow),
    ]
    if snapshot.update_text:
        lines.append(f"Оновлено: {snapshot.update_text}")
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


def _classify_http_error(code: int, raw_detail: str, safe_detail: str) -> TelegramError:
    # Parse the raw body: redacting first could cut a short chat id out of "429" and break JSON.
    try:
        body = json.loads(raw_detail)
    except ValueError:
        body = {}
    params = body.get("parameters") if isinstance(body, dict) else None
    retry_after = params.get("retry_after") if isinstance(params, dict) else None
    lowered = raw_detail.lower()
    permanent = code == 403 or (code == 400 and any(m in lowered for m in _PERMANENT_MARKERS))
    return TelegramError(
        f"Telegram API HTTP {code}: {safe_detail}",
        permanent=permanent,
        retryable=code == 429 or code >= 500,
        retry_after=float(retry_after) if isinstance(retry_after, (int, float)) else None,
    )


def _post_once(req: urllib.request.Request, open_fn: Callable[..., Any], secrets: tuple[str, ...]) -> Any:
    def redact(text: str) -> str:
        for secret in secrets:
            if secret:
                text = text.replace(secret, "[redacted]")
        return text

    try:
        with open_fn(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw_detail = exc.read().decode("utf-8", errors="replace")
        raise _classify_http_error(exc.code, raw_detail, redact(raw_detail)) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise TelegramError(f"Telegram network error: {redact(str(reason))}", retryable=True) from None
    except ValueError as exc:
        raise TelegramError(f"Telegram returned invalid JSON: {exc}", retryable=True) from None


def _call_api(
    token: str,
    chat_id: str,
    method: str,
    body: bytes,
    content_type: str,
    opener: Callable[..., Any] | None,
    attempts: int,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """POST to the Bot API. 429 honours `retry_after`; network errors and 5xx are retried."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    attempt = 1
    while True:
        req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": content_type})
        try:
            data = _post_once(req, opener or urllib.request.urlopen, (token, chat_id))
            break
        except TelegramError as exc:
            if exc.permanent or not exc.retryable or attempt >= attempts:
                raise
            sleep(min(exc.retry_after or 2.0 * attempt, _MAX_RETRY_AFTER))
            attempt += 1
    if not isinstance(data, dict) or not data.get("ok"):
        safe = json.dumps(data, ensure_ascii=False).replace(chat_id, "[redacted]")
        raise TelegramError(f"Telegram API returned error: {safe}")
    return data


def send_photo(
    token: str,
    chat_id: str,
    photo: Path | str,
    caption: str,
    opener: Callable[..., Any] | None = None,
    *,
    silent: bool = False,
    attempts: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Send a schedule card via sendPhoto and return Telegram's file_id for reuse.

    `photo` is either a PNG path (uploaded as multipart) or a file_id from an earlier send,
    which Telegram re-delivers without another upload. `silent` delivers without a sound.
    """
    if isinstance(photo, Path):
        fields = {"chat_id": chat_id, "caption": caption}
        if silent:
            fields["disable_notification"] = "true"
        body, content_type = _encode_multipart(
            fields=fields, file_field="photo", filename=photo.name, file_bytes=photo.read_bytes()
        )
    else:
        payload: dict[str, Any] = {"chat_id": chat_id, "photo": photo, "caption": caption}
        if silent:
            payload["disable_notification"] = True
        body, content_type = json.dumps(payload).encode("utf-8"), "application/json"

    data = _call_api(token, chat_id, "sendPhoto", body, content_type, opener, attempts, sleep)
    sizes = (data.get("result") or {}).get("photo") or []
    return sizes[-1].get("file_id") if sizes and isinstance(sizes[-1], dict) else None


def send_message(
    token: str,
    chat_id: str,
    text: str,
    opener: Callable[..., Any] | None = None,
    *,
    silent: bool = False,
    attempts: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Send plain text (used for service alerts to the bot's owner)."""
    body = json.dumps({"chat_id": chat_id, "text": text, "disable_notification": silent}).encode("utf-8")
    _call_api(token, chat_id, "sendMessage", body, "application/json", opener, attempts, sleep)
