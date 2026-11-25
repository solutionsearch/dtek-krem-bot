import datetime as dt
import json
from pathlib import Path

import pytest

from dtek_bot.main import run_once
from dtek_bot.schedule import KYIV_TZ
from dtek_bot.telegram_client import parse_chat_ids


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
