import datetime as dt
import io
import json
import urllib.error
from pathlib import Path

import pytest

from dtek_bot.main import main, run_once
from dtek_bot.schedule import KYIV_TZ, parse_snapshot
from dtek_bot.telegram_client import TelegramError, build_caption, parse_chat_ids, send_photo


def _ts(day: dt.date) -> str:
    return str(int(dt.datetime(day.year, day.month, day.day, tzinfo=KYIV_TZ).timestamp()))


def _hours(overrides: dict[str, str] | None = None) -> dict[str, str]:
    hours = {str(i): "yes" for i in range(1, 25)}
    hours.update(overrides or {})
    return hours


def _payload(days: dict[dt.date, dict[str, str]], *, attention: str = "", last_updated: str = "",
             update: str = "25.11.2026 10:35"):
    return {
        "lastUpdated": last_updated,
        "attention": {"text": attention},
        "fact": {
            "update": update,
            "data": {_ts(day): {"GPV5.1": _hours(hours)} for day, hours in days.items()},
        },
    }


def _sample_payload():
    today = dt.datetime.now(KYIV_TZ).date()
    return _payload({today: {}}, attention="Стабілізаційні відключення")


class _Recorder:
    """Fake sender: records (chat_id, photo) and returns a file_id for uploads only if asked."""

    def __init__(self, fail: dict[str, Exception] | None = None, file_id: str | None = None):
        self.calls: list[tuple[str, object]] = []
        self.captions: list[str] = []
        self.silent: list[bool] = []
        self.fail = fail or {}
        self.file_id = file_id

    def __call__(self, tok, chat_id, photo, caption, silent=False):
        self.calls.append((chat_id, photo))
        self.captions.append(caption)
        self.silent.append(silent)
        if chat_id in self.fail:
            raise self.fail[chat_id]
        return self.file_id if isinstance(photo, Path) else None

    @property
    def chats(self) -> list[str]:
        return [c for c, _ in self.calls]


def _run(tmp_path: Path, payload, sender, *, now=None, chats="1, 2", **kwargs):
    return run_once(
        state_file=tmp_path / "state.json",
        image_path=tmp_path / "card.png",
        queue="GPV5.1",
        token="tok",
        chat_ids_raw=chats,
        fetcher=lambda: payload,
        sender=sender,
        now=now,
        **kwargs,
    )


def test_parse_chat_ids_strips_whitespace_and_empties():
    assert parse_chat_ids(" 11111 , , -10022222 ") == ["11111", "-10022222"]


def test_run_once_skips_when_unchanged(tmp_path: Path):
    payload = _sample_payload()
    first = _Recorder()
    assert _run(tmp_path, payload, first).sent == ["recipient #1", "recipient #2"]
    assert first.chats == ["1", "2"]
    assert all(isinstance(photo, Path) and photo.exists() for _, photo in first.calls)

    second = _Recorder()
    result = _run(tmp_path, payload, second)
    assert result.sent == [] and second.calls == []
    assert result.state_changed is False


def test_corrupted_state_file_recovers_and_sends(tmp_path: Path):
    (tmp_path / "state.json").write_text("{corrupt", encoding="utf-8")
    rec = _Recorder()
    assert _run(tmp_path, _sample_payload(), rec, chats="123").sent == ["recipient #1"]
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["version"] == 2 and state["days"] and state["retry"] == []


def test_midnight_rollover_does_not_resend_same_schedule(tmp_path: Path):
    """Replays the real 16->17.12 night: 23:59 send, 00:01 duplicate (old bug), 00:05 real change."""
    d16, d17 = dt.date(2026, 12, 16), dt.date(2026, 12, 17)
    tmrw = {"1": "no", "2": "no", "3": "no", "4": "first", "8": "no", "11": "first"}
    before = _payload(
        {d16: {"1": "no"}, d17: tmrw},
        attention="За наказом НЕК Укренерго 16.12 діють стабілізаційні відключення.",
        last_updated="2026-12-16T21:56:11Z",
    )
    after_midnight = _payload(
        {d17: tmrw},
        attention="За наказом НЕК Укренерго 17.12 діють стабілізаційні відключення.",
        last_updated="2026-12-16T22:01:50Z",
    )
    real_change = _payload(
        {d17: {**tmrw, "11": "no"}},
        attention="За наказом НЕК Укренерго 17.12 діють стабілізаційні відключення.",
        last_updated="2026-12-16T22:06:07Z",
    )

    rec = _Recorder()
    assert _run(tmp_path, before, rec, now=dt.datetime(2026, 12, 16, 23, 59, tzinfo=KYIV_TZ)).sent
    rec.calls.clear()
    assert _run(tmp_path, after_midnight, rec, now=dt.datetime(2026, 12, 17, 0, 1, tzinfo=KYIV_TZ)).sent == []
    assert rec.calls == []
    assert _run(tmp_path, real_change, rec, now=dt.datetime(2026, 12, 17, 0, 5, tzinfo=KYIV_TZ)).sent
    assert rec.chats == ["1", "2"]


def test_tomorrow_publication_and_attention_change_are_news(tmp_path: Path):
    now = dt.datetime(2026, 12, 16, 18, 0, tzinfo=KYIV_TZ)
    d16, d17 = dt.date(2026, 12, 16), dt.date(2026, 12, 17)
    rec = _Recorder()
    _run(tmp_path, _payload({d16: {}}, attention="A"), rec, now=now, chats="1")
    assert _run(tmp_path, _payload({d16: {}, d17: {"5": "no"}}, attention="A"), rec, now=now, chats="1").sent
    assert _run(tmp_path, _payload({d16: {}, d17: {"5": "no"}}, attention="B"), rec, now=now, chats="1").sent
    assert len(rec.calls) == 3


def test_banner_news_about_other_districts_is_not_sent(tmp_path: Path):
    """Replays 17.12: a Bila Tserkva notice appeared at 07:16 and went away at 11:38."""
    now = dt.datetime(2026, 12, 17, 7, 20, tzinfo=KYIV_TZ)
    d17 = dt.date(2026, 12, 17)
    base = "За наказом НЕК Укренерго 17.12 діють стабілізаційні відключення.\nВ частині Бучанського району застосовуються екстрені відключення."
    bila = base.replace("\n", "\nЧерез аварію знеструмлено частково Білоцерківський район. Тут графіки не діють.\n")
    ours = base + "\nЧерез аварію знеструмлено частину Бучанського району. Тут графіки не діють."
    rec = _Recorder()
    assert _run(tmp_path, _payload({d17: {}}, attention=base), rec, now=now).sent
    assert _run(tmp_path, _payload({d17: {}}, attention=bila), rec, now=now).sent == []
    assert _run(tmp_path, _payload({d17: {}}, attention=base), rec, now=now).sent == []
    assert _run(tmp_path, _payload({d17: {}}, attention=ours), rec, now=now).sent
    assert len(rec.calls) == 4  # 2 recipients x (initial card + Bucha notice)


def test_failed_recipient_is_retried_alone_next_run(tmp_path: Path):
    payload = _sample_payload()
    chats = "111111111, 222222222"
    flaky = _Recorder(fail={"222222222": RuntimeError("telegram 502 for 222222222")})
    result = _run(tmp_path, payload, flaky, chats=chats)
    assert result.sent == ["recipient #1"]
    assert result.failed == ["recipient #2: telegram 502 for [redacted]"]
    assert result.state_changed is True
    state_text = (tmp_path / "state.json").read_text(encoding="utf-8")
    assert "222222222" not in state_text  # only a keyed hash of the chat id is stored

    healed = _Recorder()
    assert _run(tmp_path, payload, healed, chats=chats).sent == ["recipient #2"]
    assert healed.chats == ["222222222"]  # recipient #1 is not spammed again

    idle = _Recorder()
    assert _run(tmp_path, payload, idle, chats=chats).sent == [] and idle.calls == []


def test_permanently_broken_chat_is_dropped_not_retried(tmp_path: Path):
    payload = _sample_payload()
    blocked = TelegramError("Telegram API HTTP 403: bot was blocked by the user", permanent=True)
    rec = _Recorder(fail={"-100111": blocked})
    result = _run(tmp_path, payload, rec, chats="-100111, -100222")
    assert result.sent == ["recipient #2"]
    assert result.failed == [] and len(result.dropped) == 1
    assert "-100111" not in result.dropped[0]

    again = _Recorder(fail={"-100111": blocked})
    assert _run(tmp_path, payload, again, chats="-100111, -100222").sent == []
    assert again.calls == []


def test_stale_fallback_copy_never_resends_old_schedule(tmp_path: Path):
    now = dt.datetime(2026, 12, 7, 14, 20, tzinfo=KYIV_TZ)
    d7 = dt.date(2026, 12, 7)
    fresh = _payload({d7: {"15": "no"}}, last_updated="2026-12-07T12:12:24Z", update="07.12.2026 14:10")
    stale = _payload({d7: {"17": "no"}}, last_updated="2026-12-07T12:01:43Z", update="07.12.2026 13:50")
    rec = _Recorder()
    assert _run(tmp_path, fresh, rec, now=now).sent
    result = _run(tmp_path, stale, rec, now=now)
    assert result.sent == [] and "older copy" in result.note
    assert len(rec.calls) == 2  # only the fresh send


def test_legacy_v1_state_is_adopted_without_resend(tmp_path: Path):
    payload = _sample_payload()
    fp = parse_snapshot(payload, queue="GPV5.1").fingerprint
    (tmp_path / "state.json").write_text(json.dumps({"fingerprint": fp}), encoding="utf-8")
    rec = _Recorder()
    result = _run(tmp_path, payload, rec)
    assert result.sent == [] and rec.calls == []
    assert result.state_changed is True
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["version"] == 2

    (tmp_path / "state.json").write_text(json.dumps({"fingerprint": "old"}), encoding="utf-8")
    assert _run(tmp_path, payload, rec).sent  # a different v1 fingerprint is real news


def test_first_upload_file_id_is_reused_for_other_chats(tmp_path: Path):
    rec = _Recorder(file_id="AgACFILE")
    assert len(_run(tmp_path, _sample_payload(), rec, chats="1,2,3").sent) == 3
    photos = [photo for _, photo in rec.calls]
    assert isinstance(photos[0], Path)
    assert photos[1:] == ["AgACFILE", "AgACFILE"]


def test_rejected_file_id_falls_back_to_upload(tmp_path: Path):
    calls = []

    def sender(tok, chat_id, photo, caption, silent=False):
        calls.append((chat_id, "file_id" if isinstance(photo, str) else "upload"))
        if isinstance(photo, str):
            raise TelegramError("Telegram API HTTP 400: wrong file identifier")
        return "AgACFILE"

    result = _run(tmp_path, _sample_payload(), sender)
    assert result.sent == ["recipient #1", "recipient #2"]
    assert calls == [("1", "upload"), ("2", "file_id"), ("2", "upload")]


def test_missing_today_after_midnight_waits_quietly(tmp_path: Path):
    payload = _payload({dt.date(2026, 12, 16): {"1": "no"}})
    rec = _Recorder()
    result = _run(tmp_path, payload, rec, now=dt.datetime(2026, 12, 17, 0, 1, tzinfo=KYIV_TZ))
    assert result.sent == [] and "waiting for upstream" in result.note
    assert result.problem == ""  # not an error: DTEK is just late
    assert "days" not in json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))


def test_send_photo_redacts_and_does_not_retry_blocked_chat(tmp_path: Path):
    img_path = tmp_path / "card.png"
    img_path.write_bytes(b"png-bytes")
    attempts = []

    def http_fail(req, timeout=25):
        attempts.append(req.full_url)
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"ok":false,"description":"Forbidden: bot was blocked by -100999888777"}'),
        )

    with pytest.raises(TelegramError) as exc_info:
        send_photo(
            token="secret-bot-token-123",
            chat_id="-100999888777",
            photo=img_path,
            caption="test",
            opener=http_fail,
            sleep=lambda s: None,
        )
    msg = str(exc_info.value)
    assert "secret-bot-token-123" not in msg
    assert "-100999888777" not in msg
    assert "403" in msg
    assert exc_info.value.permanent is True
    assert len(attempts) == 1


class _FakeResp:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


_OK = {"ok": True, "result": {"photo": [{"file_id": "small"}, {"file_id": "AgACBIG"}]}}


def test_send_photo_waits_out_rate_limit_and_returns_file_id(tmp_path: Path):
    img_path = tmp_path / "card.png"
    img_path.write_bytes(b"png-bytes")
    slept, calls = [], []

    def opener(req, timeout=25):
        calls.append(req)
        if len(calls) == 1:
            body = b'{"ok":false,"error_code":429,"parameters":{"retry_after":3}}'
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body))
        return _FakeResp(_OK)

    file_id = send_photo("tok", "42", img_path, "cap", opener=opener, sleep=slept.append)
    assert file_id == "AgACBIG"
    assert slept == [3.0]
    assert len(calls) == 2


def test_send_photo_by_file_id_sends_json_without_upload():
    seen = []

    def opener(req, timeout=25):
        seen.append(req)
        return _FakeResp(_OK)

    send_photo("tok", "42", "AgACBIG", "cap", opener=opener)
    assert seen[0].get_header("Content-type") == "application/json"
    assert json.loads(seen[0].data) == {"chat_id": "42", "photo": "AgACBIG", "caption": "cap"}


def test_main_exit_code_and_github_output_on_partial_failure(tmp_path: Path, monkeypatch):
    out_file = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    monkeypatch.setenv("TG_BOT_TOKEN", "tok")
    monkeypatch.setenv("TG_CHAT_ID", "1,2")
    monkeypatch.delenv("DTEK_QUEUE", raising=False)
    monkeypatch.setattr(
        "dtek_bot.main.fetch_snapshot", lambda queue, now: parse_snapshot(_sample_payload(), queue, now)
    )
    monkeypatch.setattr("dtek_bot.main.send_photo", _Recorder(fail={"2": RuntimeError("timeout")}))
    args = ["--state-file", str(tmp_path / "s.json"), "--image-path", str(tmp_path / "c.png")]

    assert main(args) == 1  # red run, but the state is saved and only #2 will be retried
    assert "state_changed=true" in out_file.read_text(encoding="utf-8")

    out_file.write_text("", encoding="utf-8")
    monkeypatch.setattr("dtek_bot.main.send_photo", _Recorder())
    assert main(args) == 0
    assert main(args) == 0
    assert out_file.read_text(encoding="utf-8").splitlines()[-2:] == ["state_changed=false", "sent=0"]


def test_build_caption_and_main_cli_flags(tmp_path: Path, monkeypatch):
    snap = parse_snapshot(_sample_payload(), queue="GPV5.1")
    caption = build_caption(snap)
    assert "Київська обл." not in caption
    assert "Черга 5.1" not in caption
    assert "Сьогодні" in caption
    assert "Завтра: ще не опубліковано" in caption

    monkeypatch.setattr(
        "dtek_bot.main.fetch_snapshot", lambda queue, now: parse_snapshot(_sample_payload(), queue, now)
    )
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


NIGHT = dt.datetime(2026, 12, 19, 5, 16, tzinfo=KYIV_TZ)
EVENING = dt.datetime(2026, 12, 19, 21, 45, tzinfo=KYIV_TZ)
D19, D20 = dt.date(2026, 12, 19), dt.date(2026, 12, 20)


def test_change_is_explained_and_night_is_silent(tmp_path: Path):
    rec = _Recorder()
    _run(tmp_path, _payload({D19: {"17": "no", "18": "no"}}), rec, now=NIGHT, chats="1")
    _run(tmp_path, _payload({D19: {"18": "no", "20": "no"}}), rec, now=NIGHT.replace(hour=23, minute=59), chats="1")
    assert rec.silent == [True, False]  # 05:16 silent, 23:59 still with sound
    assert "⚡" not in rec.captions[0]
    assert rec.captions[1].startswith("⚡ Сьогодні: додали відключення 19:00–20:00; скасували відключення 16:00–17:00")


def test_burst_of_tomorrow_edits_becomes_one_card(tmp_path: Path):
    """Replays 19.12: tomorrow was edited at 21:45, 21:51 and 21:55, three cards in 10 minutes."""
    rec = _Recorder()

    def step(minutes, tomorrow, today=None):
        rec.calls.clear()
        _run(tmp_path, _payload({D19: today or {}, D20: tomorrow}), rec,
             now=EVENING + dt.timedelta(minutes=minutes), chats="1")
        return len(rec.calls)

    assert step(-60, {"3": "no"}) == 1  # published: at once
    assert step(0, {"4": "no"}) == 0
    assert step(6, {"5": "no"}) == 0
    assert step(10, {"6": "no"}) == 1
    assert "05:00–06:00" in rec.captions[-1]
    assert step(15, {"6": "no"}) == 0
    assert step(20, {"7": "no"}) == 0
    assert step(25, {"7": "no"}, today={"24": "no"}) == 1  # today's edit never waits


def test_reverted_tomorrow_edit_sends_nothing(tmp_path: Path):
    rec = _Recorder()
    for minutes, hour in ((-60, "3"), (0, "4"), (5, "3"), (30, "3")):
        _run(tmp_path, _payload({D19: {}, D20: {hour: "no"}}), rec, now=EVENING + dt.timedelta(minutes=minutes), chats="1")
    assert len(rec.calls) == 1
    assert "hold" not in json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))


def test_late_recipient_gets_the_same_explanation(tmp_path: Path):
    _run(tmp_path, _payload({D19: {}}), _Recorder(), now=EVENING, chats="111111111,222222222")
    changed = _payload({D19: {"24": "no"}})
    flaky = _Recorder(fail={"222222222": RuntimeError("502")})
    _run(tmp_path, changed, flaky, now=EVENING, chats="111111111,222222222")
    late = _Recorder()
    _run(tmp_path, changed, late, now=EVENING, chats="111111111,222222222")
    assert late.captions == [flaky.captions[0]] and "⚡" in late.captions[0]


def test_owner_alone_hears_about_a_lasting_failure_and_recovery(tmp_path: Path):
    alerts, rec = [], _Recorder()

    def broken():
        raise OSError("HTTP Error 404: Not Found")

    def step(minutes, fetcher):
        return run_once(
            state_file=tmp_path / "state.json", image_path=tmp_path / "c.png", queue="GPV5.1", token="tok",
            chat_ids_raw="1,2,3", fetcher=fetcher, sender=rec, now=EVENING + dt.timedelta(minutes=minutes),
            alerter=lambda tok, chat, text, silent=False: alerts.append((chat, text)),
        )

    good = lambda: _payload({D19: {}})  # noqa: E731
    assert step(0, good).sent and alerts == []
    assert "404" in step(5, broken).problem
    step(20, broken)
    assert alerts == []
    step(35, broken)
    step(40, broken)
    assert len(alerts) == 1 and alerts[0][0] == "1" and "404" in alerts[0][1]
    assert step(45, good).sent == []  # schedule state survived the outage: no duplicate card
    assert len(alerts) == 2 and "знову працює" in alerts[1][1]
    assert len(rec.calls) == 3


def test_frozen_feed_alerts_but_still_delivers(tmp_path: Path):
    alerts, rec = [], _Recorder()
    payload = _payload({D19: {}}, last_updated="2026-12-19T03:00:00Z")
    for minutes in (0, 31):
        result = _run(tmp_path, payload, rec, now=EVENING + dt.timedelta(minutes=minutes), chats="1",
                      alerter=lambda tok, chat, text, silent=False: alerts.append(text))
        assert result.problem == ""
    assert len(rec.calls) == 1
    assert len(alerts) == 1 and "не оновлювалося" in alerts[0]


def test_vanished_banner_is_not_news(tmp_path: Path):
    rec = _Recorder()
    _run(tmp_path, _payload({D19: {}}, attention="Діють екстрені відключення."), rec, now=EVENING, chats="1")
    site = "Ми проводимо технічні роботи, деякі сервіси тимчасово недоступні. Повідомляйте про відсутність світла в чат-боті Viber або Telegram"
    _run(tmp_path, _payload({D19: {}}, attention=site), rec, now=EVENING, chats="1")
    assert len(rec.calls) == 1
