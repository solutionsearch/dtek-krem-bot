from __future__ import annotations

import datetime as dt
import functools
from pathlib import Path
from typing import Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

from dtek_bot.schedule import DaySchedule, OutageSnapshot

_MONTHS_UK = (
    "", "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
)

_CANVAS, _WHITE, _BORDER = "#F7F8FA", "#FFFFFF", "#D8DCE3"
_INK, _MUTED, _RED, _GREEN = "#111827", "#5B6472", "#B42318", "#15803D"
_NOTE_BG, _NOTE_BORDER, _NOTE_INK = "#FEF5CF", "#E5A91A", "#7A3E0A"
_BAR = {"on": "#FFD84D", "off": "#374151", "maybe": "#A9B0BB"}
# Today's plan while emergency outages make it void: still legible, clearly not "how it is now".
_FAINT = "#A3A9B3"
_BAR_FAINT = {"on": "#EEF0F3", "off": "#C3C8D0", "maybe": "#DADDE2"}

# Phones show the card about 390 px wide, i.e. at roughly a third of this size: text below
# ~32 px here would be unreadable there.
_WIDTH = 1080
_MARGIN = 24
_PAD = 34
_LEFT = _MARGIN + _PAD
_INNER = _WIDTH - 2 * _LEFT

_BUNDLED_FONT = Path(__file__).resolve().parent / "fonts" / "Inter.ttf"
_FALLBACK_REGULAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
)
_FALLBACK_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


@functools.lru_cache(maxsize=None)
def _load_font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if _BUNDLED_FONT.exists():
        font = ImageFont.truetype(str(_BUNDLED_FONT), size=size)
        try:
            opsz = float(min(32, max(14, size)))
            font.set_variation_by_axes([opsz, float(weight)])
        except OSError:
            pass
        return font
    candidates = _FALLBACK_BOLD if weight >= 600 else _FALLBACK_REGULAR
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines():
        current = ""
        for word in paragraph.split():
            candidate = f"{current} {word}".strip()
            if current and draw.textlength(candidate, font=font) > max_width:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
    return lines


def _format_day_name(day_date: dt.date) -> str:
    return f"{day_date.day} {_MONTHS_UK[day_date.month]}"


def _hours(slot_count: int) -> str:
    return f"{slot_count / 2:g}".replace(".", ",")


def _summary(day: DaySchedule) -> str:
    off, maybe = day.slots.count("off"), day.slots.count("maybe")
    parts = []
    if off:
        parts.append(f"без світла {_hours(off)} год")
    if maybe:
        parts.append(f"можливо ще {_hours(maybe)} год" if off else f"можливо без світла {_hours(maybe)} год")
    return ", ".join(parts)


def _draw_note(draw: ImageDraw.ImageDraw, x: int, y: int, width: int, lines: Sequence[str]) -> int:
    """Amber box with wrapped text; returns the y just below it."""
    height = 30 + 44 * len(lines)
    draw.rounded_rectangle((x, y, x + width, y + height), radius=16, fill=_NOTE_BG, outline=_NOTE_BORDER, width=2)
    for i, line in enumerate(lines):
        draw.text((x + 20, y + 14 + 44 * i), line, font=_load_font(33, 500), fill=_NOTE_INK)
    return y + height


def _draw_bar(draw: ImageDraw.ImageDraw, day: DaySchedule, y: int, void: bool) -> int:
    slot_w = _INNER / 48
    colours = _BAR_FAINT if void else _BAR
    for i, state in enumerate(day.slots):
        draw.rectangle((_LEFT + i * slot_w, y, _LEFT + (i + 1) * slot_w, y + 46), fill=colours[state])
    font = _load_font(34, 600)
    for hour in range(0, 25, 4):
        label = str(hour)
        w = draw.textlength(label, font=font)
        x = min(max(_LEFT + hour * 2 * slot_w - w / 2, _LEFT), _LEFT + _INNER - w)
        draw.text((x, y + 54), label, font=font, fill=_MUTED)
    return y + 100


def _draw_outages(draw: ImageDraw.ImageDraw, day: DaySchedule, y: int, void: bool) -> int:
    if not day.outages:
        draw.text((_LEFT, y), "Без відключень", font=_load_font(64, 700), fill=_FAINT if void else _GREEN)
        return y + 92
    # Up to three outages: one big line each. More: two columns, so the card stays short.
    two_columns = len(day.outages) > 3
    size, step = (52, 68) if two_columns else (68, 84)
    per_column = (len(day.outages) + 1) // 2 if two_columns else len(day.outages)
    for i, (start, end, kind) in enumerate(day.outages):
        col, row = divmod(i, per_column)
        text = f"{start} – {end}"
        x, row_y = _LEFT + col * (_INNER // 2), y + row * step
        font = _load_font(size, 700)
        draw.text((x, row_y), text, font=font, fill=_FAINT if void else _RED if kind == "off" else _MUTED)
        if kind == "maybe":
            # In two columns there is no room for the word; the grey colour and summary say it.
            suffix = "?" if two_columns else "можливо"
            draw.text((x + draw.textlength(text, font=font) + 16, row_y + size - 38), suffix,
                      font=_load_font(36, 500), fill=_MUTED)
    return y + per_column * step + 10


def _draw_day(draw: ImageDraw.ImageDraw, label: str, date: dt.date, day: DaySchedule | None,
              change: str, y: int, void: bool = False) -> int:
    """Draw one day's contents starting at the top edge of its box; returns the box bottom."""
    draw.text((_LEFT, y + 24), label, font=_load_font(58, 700), fill=_INK)
    date_text, date_font = _format_day_name(date), _load_font(42, 500)
    draw.text((_LEFT + _INNER - draw.textlength(date_text, font=date_font), y + 38), date_text,
              font=date_font, fill=_MUTED)
    y += 106
    if day is None:
        draw.text((_LEFT, y), "Графік ще не опубліковано", font=_load_font(42, 500), fill=_MUTED)
        return y + 80
    if summary := _summary(day):
        if void:
            summary = f"за планом {summary}"
        draw.text((_LEFT, y), summary, font=_load_font(38, 500), fill=_MUTED)
        y += 60
    if change:
        lines = _wrap_text(draw, f"Зміни: {change}", _load_font(33, 500), _INNER - 40)
        y = _draw_note(draw, _LEFT, y, _INNER, lines) + 16
    y = _draw_outages(draw, day, y, void)
    return _draw_bar(draw, day, y, void) + 18


def _layout(
    draw: ImageDraw.ImageDraw, snapshot: OutageSnapshot, changes: Mapping[dt.date, str], notice: str
) -> tuple[list[tuple[int, int]], int]:
    boxes = []
    y = _MARGIN
    if notice:
        font = _load_font(42, 700)
        lines = _wrap_text(draw, notice, font, _INNER)
        height = 36 + 54 * len(lines)
        draw.rounded_rectangle((_MARGIN, y, _WIDTH - _MARGIN, y + height), radius=28, fill=_RED)
        for i, line in enumerate(lines):
            draw.text((_LEFT, y + 16 + 54 * i), line, font=font, fill=_WHITE)
        y += height + 20
    tomorrow = snapshot.today.date + dt.timedelta(days=1)
    for label, date, day in (("Сьогодні", snapshot.today.date, snapshot.today), ("Завтра", tomorrow, snapshot.tomorrow)):
        bottom = _draw_day(draw, label, date, day, changes.get(date, ""), y,
                           void=bool(notice) and date == snapshot.today.date)
        boxes.append((y, bottom))
        y = bottom + 20
    if snapshot.attention_text:
        lines = _wrap_text(draw, snapshot.attention_text, _load_font(33, 500), _WIDTH - 2 * _MARGIN - 40)
        y = _draw_note(draw, _MARGIN, y, _WIDTH - 2 * _MARGIN, lines) + 16
    if snapshot.update_text:
        draw.text((_LEFT, y), f"Оновлено ДТЕК: {snapshot.update_text}", font=_load_font(32, 500), fill=_MUTED)
        y += 44
    return boxes, y + 12


def render_schedule_card(
    snapshot: OutageSnapshot,
    output_path: Path,
    changes: Mapping[dt.date, str] | None = None,
    notice: str = "",
) -> Path:
    """Render the phone-first Today+Tomorrow card.

    The card is a still picture, so it states only what stays true: no "power is on now".
    """
    changes = changes or {}
    # First pass on a scratch image measures; the second draws on a canvas of the right height.
    boxes, height = _layout(ImageDraw.Draw(Image.new("RGB", (_WIDTH, 10))), snapshot, changes, notice)
    img = Image.new("RGB", (_WIDTH, height), _CANVAS)
    draw = ImageDraw.Draw(img)
    for top, bottom in boxes:
        draw.rounded_rectangle((_MARGIN, top, _WIDTH - _MARGIN, bottom), radius=28, fill=_WHITE, outline=_BORDER, width=3)
    _layout(draw, snapshot, changes, notice)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG")
    return output_path
