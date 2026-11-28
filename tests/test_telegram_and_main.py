import datetime as dt
import io
import json
import urllib.error
from pathlib import Path

import pytest

from dtek_bot.main import main, run_once
from dtek_bot.schedule import KYIV_TZ, parse_snapshot
from dtek_bot.telegram_client import build_caption, parse_chat_ids, send_photo


def _sample_payload():
    now = dt.datetime.now(KYIV_TZ)
    ts_today = str(
        int(dt.datetime(now.year, now.month, now.day, 0, 0, tzinfo=KYIV_TZ).timestamp())
    )
    return {
        "attention": {"text": "Стабілізаційні відключення"},
        "fact": {
            "update": "25.11.2026 10:35",
            "today": int(ts_today),
            "data": {ts_today: {"GPV5.1": {str(i): "yes" for i in range(1, 25)}}},
        },
    }


def test_parse_chat_ids_strips_whitespace_and_empties():
    assert parse_chat_ids(" 11111 , , -10022222 ") == ["11111", "-10022222"]


def test_run_once_skips_when_fingerprint_unchanged(tmp_path: Path):
    state_file = tmp_path / ".cache" / "state.json"
    img_path = tmp_path / "card.png"
    sent = []
    payload = _sample_payload()

    assert (
        run_once(
            state_file=state_file,
            image_path=img_path,
            queue="GPV5.1",
            token="tok",
            chat_ids_raw="123, 456",
            fetcher=lambda: payload,
            sender=lambda tok, cid, path, cap: sent.append((cid, path.exists())),
        )
        is True
    )
    assert sent == [("123", True), ("456", True)]

    sent.clear()
    assert (
        run_once(
            state_file=state_file,
            image_path=img_path,
            queue="GPV5.1",
            token="tok",
            chat_ids_raw="123, 456",
            fetcher=lambda: payload,
            sender=lambda tok, cid, path, cap: sent.append((cid, path.exists())),
        )
        is False
    )
    assert sent == []


def test_corrupted_state_file_recovers_and_sends(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text("{corrupt", encoding="utf-8")
    sent = []
    assert (
        run_once(
            state_file=state_file,
            image_path=tmp_path / "card.png",
            queue="GPV5.1",
            token="tok",
            chat_ids_raw="123",
            fetcher=_sample_payload,
            sender=lambda tok, cid, path, cap: sent.append(cid),
        )
        is True
    )
    assert sent == ["123"]
    assert "fingerprint" in json.loads(state_file.read_text(encoding="utf-8"))


def test_send_failure_does_not_update_state(tmp_path: Path):
    state_file = tmp_path / "state.json"

    def boom(tok, cid, path, cap):
        if cid == "2":
            raise RuntimeError("telegram 500")

    with pytest.raises(RuntimeError, match="telegram 500"):
        run_once(
            state_file=state_file,
            image_path=tmp_path / "card.png",
            queue="GPV5.1",
            token="tok",
            chat_ids_raw="1,2",
            fetcher=_sample_payload,
            sender=boom,
        )
    assert not state_file.exists()


def test_send_photo_redacts_token_and_chat_id_on_error(tmp_path: Path):
    img_path = tmp_path / "card.png"
    img_path.write_bytes(b"png-bytes")

    def http_fail(req, timeout=25):
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"ok":false,"description":"Forbidden: bot was blocked"}'),
        )

    with pytest.raises(RuntimeError) as exc_info:
        send_photo(
            token="secret-bot-token-123",
            chat_id="-100999888777",
            image_path=img_path,
            caption="test",
            opener=http_fail,
        )
    msg = str(exc_info.value)
    assert "secret-bot-token-123" not in msg
    assert "-100999888777" not in msg
    assert "403" in msg


def test_run_once_delivers_to_healthy_chats_and_preserves_existing_state(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"fingerprint": "old-fp"}', encoding="utf-8")
    delivered = []

    def flaky_sender(tok, cid, path, cap):
        if cid == "-100111":
            raise RuntimeError("Forbidden")
        delivered.append(cid)

    with pytest.raises(RuntimeError) as exc_info:
        run_once(
            state_file=state_file,
            image_path=tmp_path / "card.png",
            queue="GPV5.1",
            token="tok",
            chat_ids_raw="-100111, -100222",
            fetcher=_sample_payload,
            sender=flaky_sender,
        )
    assert delivered == ["-100222"]
    assert "-100111" not in str(exc_info.value)
    assert json.loads(state_file.read_text(encoding="utf-8"))["fingerprint"] == "old-fp"


def test_build_caption_and_main_cli_flags(tmp_path: Path, monkeypatch):
    snap = parse_snapshot(_sample_payload(), queue="GPV5.1")
    caption = build_caption(snap)
    assert "Київська обл." not in caption
    assert "Черга 5.1" not in caption
    assert "Сьогодні" in caption
    assert "Завтра: ще не опубліковано" in caption

    monkeypatch.setattr("dtek_bot.main.fetch_schedule_json", _sample_payload)
    monkeypatch.setenv("DTEK_QUEUE", "")
    img_path = tmp_path / "cli.png"
    state_file = tmp_path / "cli_state.json"
    rc = main(
        [
            "--state-file",
            str(state_file),
            "--image-path",
            str(img_path),
            "--dry-run",
        ]
    )
    assert rc == 0
    assert img_path.exists()
    assert not state_file.exists()

