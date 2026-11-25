from __future__ import annotations

import datetime as dt
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from dtek_bot.schedule import DaySchedule, KYIV_TZ, OutageSnapshot

_WEEKDAYS_UK = ("пн", "вт", "ср", "чт", "пт", "сб", "нд")

_COLORS = {
    "bg": "#0F172A",
    "panel": "#1E293B",
    "border": "#334155",
    "text": "#F8FAFC",
    "muted": "#94A3B8",
    "on": "#22C55E",
    "off": "#EF4444",
    "maybe": "#F59E0B",
    "alert_bg": "#451A03",
    "alert_border": "#F59E0B",
    "alert_text": "#FEF3C7",
    "pill_bg": "#0F172A",
}

_REGULAR_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
)

_BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _BOLD_FONT_CANDIDATES if bold else _REGULAR_FONT_CANDIDATES
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines():
        words = paragraph.split()
        if not words:
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if draw.textlength(candidate, font=font) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


def _format_queue_label(queue: str) -> str:
    cleaned = queue.removeprefix("GPV").strip()
    return f"Черга {cleaned}"


def _format_day_title(prefix: str, day_date: dt.date) -> str:
    weekday = _WEEKDAYS_UK[day_date.weekday()]
    return f"{prefix} · {day_date:%d.%m} ({weekday})"


def _format_outage_lines(
    draw: ImageDraw.ImageDraw,
    day: DaySchedule,
    font: ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    off_parts = [f"{start}–{end}" for start, end, kind in day.outages if kind == "off"]
    maybe_parts = [f"{start}–{end}" for start, end, kind in day.outages if kind == "maybe"]
    segments: list[str] = []
    if off_parts:
        segments.append("Відключення: " + "  ·  ".join(off_parts))
    if maybe_parts:
        segments.append("Можливо: " + "  ·  ".join(maybe_parts))
    if not segments:
        segments.append("Відключень не заплановано")
    wrapped: list[str] = []
    for seg in segments:
        wrapped.extend(_wrap_text(draw, seg, font, max_width))
    return wrapped


def _current_status_badge(day: DaySchedule, now_kyiv: dt.datetime) -> tuple[str, str]:
    slot_idx = min(47, (now_kyiv.hour * 60 + now_kyiv.minute) // 30)
    state = day.slots[slot_idx]
    if state == "on":
        return f"Зараз світло Є ({now_kyiv:%H:%M})", _COLORS["on"]
    if state == "off":
        return f"Зараз світла НЕМАЄ ({now_kyiv:%H:%M})", _COLORS["off"]
    return f"Зараз можливе відкл. ({now_kyiv:%H:%M})", _COLORS["maybe"]


def _measure_day_height(
    draw: ImageDraw.ImageDraw,
    day: DaySchedule | None,
    font_body: ImageFont.ImageFont,
    inner_width: int,
) -> int:
    if day is None:
        return 142
    lines = _format_outage_lines(draw, day, font_body, inner_width)
    return 184 + max(1, len(lines)) * 34


def _draw_day_panel(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    width: int,
    height: int,
    title: str,
    day: DaySchedule | None,
    now_kyiv: dt.datetime | None,
    fonts: dict[str, ImageFont.ImageFont],
) -> None:
    draw.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=18,
        fill=_COLORS["panel"],
        outline=_COLORS["border"],
        width=2,
    )
    pad = 28
    inner_w = width - pad * 2
    draw.text((x + pad, y + 22), title, font=fonts["section"], fill=_COLORS["text"])

    if day is None:
        draw.text(
            (x + pad, y + 78),
            "Графік на завтра ще не опубліковано",
            font=fonts["body"],
            fill=_COLORS["muted"],
        )
        return

    if now_kyiv is not None:
        badge_text, badge_color = _current_status_badge(day, now_kyiv)
        badge_w = int(draw.textlength(badge_text, font=fonts["small_bold"])) + 28
        bx = x + width - pad - badge_w
        by = y + 18
        draw.rounded_rectangle(
            (bx, by, bx + badge_w, by + 38),
            radius=12,
            fill=_COLORS["pill_bg"],
            outline=badge_color,
            width=2,
        )
        draw.text((bx + 14, by + 8), badge_text, font=fonts["small_bold"], fill=badge_color)

    bar_x = x + pad
    bar_y = y + 76
    bar_h = 54
    slot_w = inner_w / 48.0

    for idx, state in enumerate(day.slots):
        sx0 = round(bar_x + idx * slot_w)
        sx1 = round(bar_x + (idx + 1) * slot_w)
        draw.rectangle((sx0, bar_y, sx1, bar_y + bar_h), fill=_COLORS[state])

    for hour in range(1, 24):
        hx = round(bar_x + hour * 2 * slot_w)
        draw.line((hx, bar_y, hx, bar_y + bar_h), fill=_COLORS["bg"], width=2)

    draw.rectangle(
        (bar_x, bar_y, bar_x + inner_w, bar_y + bar_h),
        outline=_COLORS["border"],
        width=2,
    )

    for hour in range(0, 25, 2):
        label = f"{hour:02d}"
        tw = draw.textlength(label, font=fonts["tick"])
        tx = round(bar_x + hour * 2 * slot_w - tw / 2)
        tx = max(bar_x, min(tx, bar_x + inner_w - int(tw)))
        draw.text((tx, bar_y + bar_h + 8), label, font=fonts["tick"], fill=_COLORS["muted"])

    if now_kyiv is not None:
        frac = (now_kyiv.hour * 60 + now_kyiv.minute) / 1440.0
        mx = round(bar_x + frac * inner_w)
        draw.line((mx, bar_y - 6, mx, bar_y + bar_h + 4), fill="#FFFFFF", width=3)

    text_y = bar_y + bar_h + 42
    for line in _format_outage_lines(draw, day, fonts["body"], inner_w):
        draw.text((x + pad, text_y), line, font=fonts["body"], fill=_COLORS["text"])
        text_y += 34


def render_schedule_card(
    snapshot: OutageSnapshot,
    output_path: Path,
    now: dt.datetime | None = None,
) -> Path:
    """Render a single combined Today+Tomorrow PNG card for Telegram."""
    now_kyiv = (now or dt.datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    fonts = {
        "title": _load_font(36, bold=True),
        "subtitle": _load_font(22, bold=False),
        "section": _load_font(28, bold=True),
        "body": _load_font(24, bold=False),
        "small": _load_font(20, bold=False),
        "small_bold": _load_font(20, bold=True),
        "tick": _load_font(18, bold=False),
    }

    width = 1080
    margin = 40
    card_w = width - margin * 2
    inner_w = card_w - 56

    scratch = Image.new("RGB", (width, 100), _COLORS["bg"])
    scratch_draw = ImageDraw.Draw(scratch)

    alert_lines = (
        _wrap_text(scratch_draw, snapshot.attention_text, fonts["small"], inner_w - 16)
        if snapshot.attention_text
        else []
    )
    alert_h = (28 + len(alert_lines) * 28 + 20) if alert_lines else 0
    today_h = _measure_day_height(scratch_draw, snapshot.today, fonts["body"], inner_w)
    tomorrow_h = _measure_day_height(scratch_draw, snapshot.tomorrow, fonts["body"], inner_w)

    total_h = 36 + 88 + alert_h + (20 if alert_h else 0) + today_h + 22 + tomorrow_h + 74
    img = Image.new("RGB", (width, total_h), _COLORS["bg"])
    draw = ImageDraw.Draw(img)

    y = 36
    queue_label = _format_queue_label(snapshot.queue)
    draw.text(
        (margin, y),
        f"Київська обл. · {queue_label}",
        font=fonts["title"],
        fill=_COLORS["text"],
    )
    update_label = f"Оновлено: {snapshot.update_text or '—'}"
    uw = draw.textlength(update_label, font=fonts["subtitle"])
    draw.text(
        (width - margin - uw, y + 10),
        update_label,
        font=fonts["subtitle"],
        fill=_COLORS["muted"],
    )
    draw.text(
        (margin, y + 48),
        "ДТЕК Київські регіональні електромережі",
        font=fonts["subtitle"],
        fill=_COLORS["muted"],
    )
    y += 88

    if alert_lines:
        draw.rounded_rectangle(
            (margin, y, margin + card_w, y + alert_h),
            radius=14,
            fill=_COLORS["alert_bg"],
            outline=_COLORS["alert_border"],
            width=2,
        )
        draw.rectangle((margin + 2, y + 8, margin + 10, y + alert_h - 8), fill=_COLORS["alert_border"])
        ay = y + 16
        for line in alert_lines:
            draw.text((margin + 26, ay), line, font=fonts["small"], fill=_COLORS["alert_text"])
            ay += 28
        y += alert_h + 20

    _draw_day_panel(
        draw,
        x=margin,
        y=y,
        width=card_w,
        height=today_h,
        title=_format_day_title("СЬОГОДНІ", snapshot.today.date),
        day=snapshot.today,
        now_kyiv=now_kyiv,
        fonts=fonts,
    )
    y += today_h + 22

    tomorrow_date = snapshot.today.date + dt.timedelta(days=1)
    _draw_day_panel(
        draw,
        x=margin,
        y=y,
        width=card_w,
        height=tomorrow_h,
        title=_format_day_title("ЗАВТРА", tomorrow_date),
        day=snapshot.tomorrow,
        now_kyiv=None,
        fonts=fonts,
    )
    y += tomorrow_h + 24

    legend_items = (
        ("Світло є", _COLORS["on"]),
        ("Світла немає", _COLORS["off"]),
        ("Можливо", _COLORS["maybe"]),
    )
    lx = margin
    for label, color in legend_items:
        draw.rounded_rectangle((lx, y + 3, lx + 20, y + 23), radius=4, fill=color)
        draw.text((lx + 28, y), label, font=fonts["small"], fill=_COLORS["muted"])
        lx += int(draw.textlength(label, font=fonts["small"])) + 60

    stamp = f"Перевірено {now_kyiv:%H:%M}"
    sw = draw.textlength(stamp, font=fonts["small"])
    draw.text((width - margin - sw, y), stamp, font=fonts["small"], fill=_COLORS["muted"])

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG")
    return output_path
