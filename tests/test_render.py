import datetime as dt
from pathlib import Path

from PIL import Image

from dtek_bot.render import render_schedule_card
from dtek_bot.schedule import DaySchedule, KYIV_TZ, OutageSnapshot


def _make_day(day: dt.date, off_slots: set[int], maybe_slots: set[int] | None = None) -> DaySchedule:
    maybe_set = maybe_slots or set()
    slots = tuple(
        "off" if i in off_slots else ("maybe" if i in maybe_set else "on")
        for i in range(48)
    )
    return DaySchedule(date=day, slots=slots, outages=(("08:00", "10:00", "off"),))


def test_render_card_with_today_and_tomorrow_light_utility_style(tmp_path: Path):
    now = dt.datetime(2026, 11, 25, 15, 30, tzinfo=KYIV_TZ)
    snap = OutageSnapshot(
        queue="GPV5.1",
        update_text="25.11.2026 10:35",
        attention_text="За наказом НЕК Укренерго діють стабілізаційні відключення.",
        today=_make_day(dt.date(2026, 11, 25), {16, 17, 18, 19, 20}),
        tomorrow=_make_day(dt.date(2026, 11, 26), {4}, {7}),
        fingerprint="abc123",
    )
    out = render_schedule_card(snap, tmp_path / "card.png", now=now)
    assert out.exists()
    with Image.open(out) as img:
        assert img.format == "PNG"
        assert img.width >= 1100
        # Compact card without summary box or legend; light utility canvas (#F7F8FA)
        assert img.height < 460
        assert img.getpixel((4, 4)) == (247, 248, 250)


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
    with Image.open(out) as img:
        assert img.height < 400
        assert img.getpixel((4, 4)) == (247, 248, 250)
