import datetime as dt
from pathlib import Path

from PIL import Image

from dtek_bot.render import render_schedule_card
from dtek_bot.schedule import DaySchedule, KYIV_TZ, OutageSnapshot


def _make_day(day: dt.date, off_slots: set[int]) -> DaySchedule:
    slots = tuple("off" if i in off_slots else "on" for i in range(48))
    return DaySchedule(date=day, slots=slots, outages=(("08:00", "10:00", "off"),))


def test_render_card_with_today_and_tomorrow(tmp_path: Path):
    now = dt.datetime(2026, 11, 25, 15, 30, tzinfo=KYIV_TZ)
    snap = OutageSnapshot(
        queue="GPV5.1",
        update_text="25.11.2026 10:35",
        attention_text="За наказом НЕК Укренерго діють стабілізаційні відключення.",
        today=_make_day(dt.date(2026, 11, 25), {16, 17, 18, 19}),
        tomorrow=_make_day(dt.date(2026, 11, 26), {4, 5}),
        fingerprint="abc123",
    )
    out = render_schedule_card(snap, tmp_path / "card.png", now=now)
    assert out.exists()
    with Image.open(out) as img:
        assert img.format == "PNG"
        assert img.width >= 900 and img.height >= 500


def test_render_card_without_tomorrow(tmp_path: Path):
    now = dt.datetime(2026, 11, 25, 15, 30, tzinfo=KYIV_TZ)
    snap = OutageSnapshot(
        queue="GPV5.1",
        update_text="25.11.2026 10:35",
        attention_text="",
        today=_make_day(dt.date(2026, 11, 25), set()),
        tomorrow=None,
        fingerprint="def456",
    )
    out = render_schedule_card(snap, tmp_path / "card_no_tmrw.png", now=now)
    assert out.exists() and out.stat().st_size > 1024
