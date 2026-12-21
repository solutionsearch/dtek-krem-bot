import datetime as dt
from pathlib import Path

import pytest
from PIL import Image

from dtek_bot.render import render_schedule_card
from dtek_bot.schedule import DaySchedule, OutageSnapshot, _merge_outages

TODAY = dt.date(2026, 11, 25)


def _day(date: dt.date, pattern: str) -> DaySchedule:
    slots = tuple({".": "on", "X": "off", "?": "maybe"}[c] for c in pattern)
    assert len(slots) == 48
    return DaySchedule(date=date, slots=slots, outages=_merge_outages(slots))


def _render(tmp_path: Path, today: str, tomorrow: str | None, attention: str = "", changes=None) -> Image.Image:
    snap = OutageSnapshot(
        queue="GPV5.1",
        update_text="25.11.2026 10:35",
        attention_text=attention,
        today=_day(TODAY, today),
        tomorrow=_day(TODAY + dt.timedelta(days=1), tomorrow) if tomorrow else None,
        fingerprint="f",
    )
    with Image.open(render_schedule_card(snap, tmp_path / "card.png", changes)) as img:
        assert img.format == "PNG"
        return img.convert("RGB")


@pytest.mark.parametrize(
    ("today", "tomorrow"),
    [
        ("." * 48, None),
        ("X" * 48, "?" * 48),
        ("XX...." * 8, "X?" * 24),  # 8 outages; 48 half-hour ones
        ("." * 16 + "X" * 5 + "." * 27, "." * 48),
    ],
)
def test_card_fits_any_schedule(tmp_path: Path, today, tomorrow):
    img = _render(tmp_path, today, tomorrow, attention="Діють екстрені відключення. " * 8)
    assert img.width == 1080
    assert img.height > 600
    # nothing may be drawn over the outer margin
    for box in ((0, 0, 22, img.height), (img.width - 22, 0, img.width, img.height), (0, img.height - 8, img.width, img.height)):
        assert len(img.crop(box).getcolors()) == 1


def test_bar_colours_match_slots(tmp_path: Path):
    img = _render(tmp_path, "X" * 24 + "." * 24, None)
    colours = {c for _, c in img.getcolors(maxcolors=1 << 20)}
    assert {(0x37, 0x41, 0x51), (0xFF, 0xD8, 0x4D)} <= colours


def test_change_note_makes_card_taller(tmp_path: Path):
    plain = _render(tmp_path, "." * 48, None)
    noted = _render(tmp_path, "." * 48, None, changes={TODAY: "світло буде 16:00–17:00"})
    assert noted.height > plain.height
