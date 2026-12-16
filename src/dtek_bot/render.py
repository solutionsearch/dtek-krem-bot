from __future__ import annotations

import datetime as dt
import functools
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from dtek_bot.schedule import DaySchedule, KYIV_TZ, OutageSnapshot

_MONTHS_UK = (
    "",
    "січня",
    "лютого",
    "березня",
    "квітня",
    "травня",
    "червня",
    "липня",
    "серпня",
    "вересня",
    "жовтня",
    "листопада",
    "грудня",
)

_COLORS = {
    "canvas": "#F7F8FA",
    "white": "#FFFFFF",
    "header_bg": "#F1F4F9",
    "off_bg": "#E1E4E8",
    "muted_bg": "#FAFBFC",
    "border": "#D8DCE3",
    "ink": "#111827",
    "muted": "#6B7280",
    "today_bg": "#FEF5CF",
    "amber": "#E5A91A",
    "amber_dark": "#92400E",
    "maybe_ink": "#8C959F",
    "on_dot": "#16A34A",
    "off_dot": "#111827",
}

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


def _format_day_name(day_date: dt.date) -> str:
    return f"{day_date.day} {_MONTHS_UK[day_date.month]}"


def _current_status(day: DaySchedule, now_kyiv: dt.datetime) -> tuple[str, str, str]:
    slot_idx = min(47, (now_kyiv.hour * 60 + now_kyiv.minute) // 30)
    state = day.slots[slot_idx]
    if state == "on":
        return f"Зараз світло є · {now_kyiv:%H:%M}", _COLORS["white"], _COLORS["on_dot"]
    if state == "off":
        return f"Зараз світла немає · {now_kyiv:%H:%M}", _COLORS["today_bg"], _COLORS["off_dot"]
    return f"Можливе відключення · {now_kyiv:%H:%M}", _COLORS["today_bg"], _COLORS["amber"]


def _draw_bolt_half(
    tile_w: int,
    tile_h: int,
    bg_hex: str,
    bolt_hex: str,
    slash_hex: str,
) -> Image.Image:
    """Render one supersampled 3x cell tile with background, bolt, and slash."""
    scale = 3
    sw, sh = tile_w * scale, tile_h * scale
    tile = Image.new("RGB", (sw, sh), bg_hex)
    td = ImageDraw.Draw(tile)

    cx, cy = sw / 2.0, sh / 2.0
    unit = min(sw, sh) * 0.44
    bolt = [
        (cx + 0.08 * unit, cy - 0.85 * unit),
        (cx - 0.56 * unit, cy + 0.08 * unit),
        (cx - 0.05 * unit, cy + 0.08 * unit),
        (cx - 0.16 * unit, cy + 0.85 * unit),
        (cx + 0.56 * unit, cy - 0.08 * unit),
        (cx + 0.05 * unit, cy - 0.08 * unit),
    ]
    td.polygon(bolt, fill=bolt_hex)

    slash_p0 = (cx - 0.68 * unit, cy - 0.68 * unit)
    slash_p1 = (cx + 0.68 * unit, cy + 0.68 * unit)
    gap_w = max(5, round(unit * 0.24))
    slash_w = max(3, round(unit * 0.12))
    td.line([slash_p0, slash_p1], fill=bg_hex, width=gap_w)
    td.line([slash_p0, slash_p1], fill=slash_hex, width=slash_w)
    return tile.resize((tile_w, tile_h), Image.Resampling.LANCZOS)


@functools.lru_cache(maxsize=64)
def _render_state_cell(
    width: int,
    height: int,
    left_state: str,
    right_state: str,
) -> Image.Image:
    """Render an authentic DTEK/Yasno cell supporting full and 50/50 half-hour states.

    Cached: a day has at most 9 distinct (left, right) combinations, and the returned tile
    is only ever pasted (read), never drawn on.
    """
    if left_state == "on" and right_state == "on":
        return Image.new("RGB", (width, height), _COLORS["white"])

    def _half_colors(state: str, other_state: str) -> tuple[str, str, str]:
        if state == "on":
            slash = _COLORS["maybe_ink"] if other_state == "maybe" else _COLORS["ink"]
            return _COLORS["white"], _COLORS["amber"], slash
        if state == "maybe":
            return _COLORS["off_bg"], _COLORS["maybe_ink"], _COLORS["maybe_ink"]
        return _COLORS["off_bg"], _COLORS["ink"], _COLORS["ink"]

    if left_state == right_state:
        bg_hex, bolt_hex, slash_hex = _half_colors(left_state, right_state)
        return _draw_bolt_half(width, height, bg_hex, bolt_hex, slash_hex)

    l_bg, l_bolt, l_slash = _half_colors(left_state, right_state)
    r_bg, r_bolt, r_slash = _half_colors(right_state, left_state)
    left_img = _draw_bolt_half(width, height, l_bg, l_bolt, l_slash)
    right_img = _draw_bolt_half(width, height, r_bg, r_bolt, r_slash)

    mid = width // 2
    combined = Image.new("RGB", (width, height), _COLORS["white"])
    combined.paste(left_img.crop((0, 0, mid, height)), (0, 0))
    combined.paste(right_img.crop((mid, 0, width, height)), (mid, 0))
    return combined


def render_schedule_card(
    snapshot: OutageSnapshot,
    output_path: Path,
    now: dt.datetime | None = None,
) -> Path:
    """Render a large, legible Today+Tomorrow light-utility schedule card."""
    now_kyiv = (now or dt.datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    fonts = {
        "title": _load_font(34, weight=700),
        "meta": _load_font(16, weight=500),
        "pill": _load_font(17, weight=600),
        "tbl_hdr": _load_font(17, weight=600),
        "hour_top": _load_font(17, weight=700),
        "hour_bot": _load_font(13, weight=500),
        "day": _load_font(20, weight=700),
        "day_sub": _load_font(15, weight=600),
        "empty": _load_font(19, weight=500),
        "alert": _load_font(16, weight=500),
    }

    width = 1200
    margin_x = 24
    margin_y = 20
    table_w = width - margin_x * 2  # 1152
    label_col_w = 192
    hour_col_w = (table_w - label_col_w) // 24  # 40 exact (192 + 960 = 1152)
    hdr_row_h = 64
    data_row_h = 84
    table_h = hdr_row_h + data_row_h * 2

    scratch = Image.new("RGB", (width, 100), _COLORS["canvas"])
    sd = ImageDraw.Draw(scratch)
    alert_lines = (
        _wrap_text(sd, snapshot.attention_text, fonts["alert"], table_w - 36)
        if snapshot.attention_text
        else []
    )
    alert_h = (22 + len(alert_lines) * 22) if alert_lines else 0

    header_h = 68
    total_h = margin_y + header_h + 14 + table_h + (12 + alert_h if alert_h else 0) + margin_y

    img = Image.new("RGB", (width, total_h), _COLORS["canvas"])
    draw = ImageDraw.Draw(img)

    y = margin_y
    draw.text((margin_x, y), "Графік відключень", font=fonts["title"], fill=_COLORS["ink"])

    status_text, pill_bg, dot_color = _current_status(snapshot.today, now_kyiv)
    pill_w = int(draw.textlength(status_text, font=fonts["pill"])) + 48
    px = width - margin_x - pill_w
    py = y + 2
    draw.rounded_rectangle(
        (px, py, px + pill_w, py + 40),
        radius=20,
        fill=pill_bg,
        outline=_COLORS["amber"] if pill_bg == _COLORS["today_bg"] else _COLORS["border"],
        width=2,
    )
    draw.ellipse((px + 15, py + 14, px + 27, py + 26), fill=dot_color)
    draw.text((px + 35, py + 9), status_text, font=fonts["pill"], fill=_COLORS["ink"])

    meta_parts = []
    if snapshot.update_text:
        meta_parts.append(f"Оновлено: {snapshot.update_text}")
    meta_parts.append(f"Перевірено: {now_kyiv:%d.%m.%Y, %H:%M}")
    draw.text((margin_x, y + 44), "  ·  ".join(meta_parts), font=fonts["meta"], fill=_COLORS["muted"])
    y += header_h + 14

    tbl = Image.new("RGB", (table_w, table_h), _COLORS["white"])
    td = ImageDraw.Draw(tbl)

    # Header row with upright stacked hours (e.g. 00 / -01)
    td.rectangle((0, 0, table_w, hdr_row_h), fill=_COLORS["header_bg"])
    td.text((18, 21), "Часові проміжки", font=fonts["tbl_hdr"], fill=_COLORS["ink"])

    cur_hour = now_kyiv.hour
    for hour in range(24):
        cx0 = label_col_w + hour * hour_col_w
        if hour == cur_hour:
            td.rectangle((cx0, 0, cx0 + hour_col_w, hdr_row_h), fill=_COLORS["today_bg"])
            td.rectangle((cx0, 0, cx0 + hour_col_w, 4), fill=_COLORS["amber"])
        top_txt = f"{hour:02d}"
        bot_txt = f"–{hour + 1:02d}"
        tw_top = td.textlength(top_txt, font=fonts["hour_top"])
        tw_bot = td.textlength(bot_txt, font=fonts["hour_bot"])
        td.text(
            (cx0 + (hour_col_w - tw_top) / 2, 12),
            top_txt,
            font=fonts["hour_top"],
            fill=_COLORS["ink"],
        )
        td.text(
            (cx0 + (hour_col_w - tw_bot) / 2, 34),
            bot_txt,
            font=fonts["hour_bot"],
            fill=_COLORS["amber_dark"] if hour == cur_hour else _COLORS["muted"],
        )

    # Row 1: Today
    r1_y = hdr_row_h
    td.rectangle((0, r1_y, label_col_w, r1_y + data_row_h), fill=_COLORS["today_bg"])
    td.text((18, r1_y + 18), _format_day_name(snapshot.today.date), font=fonts["day"], fill=_COLORS["ink"])
    td.text((18, r1_y + 46), "Сьогодні", font=fonts["day_sub"], fill=_COLORS["amber_dark"])
    for hour in range(24):
        cx0 = label_col_w + hour * hour_col_w
        cell_img = _render_state_cell(
            hour_col_w,
            data_row_h,
            snapshot.today.slots[hour * 2],
            snapshot.today.slots[hour * 2 + 1],
        )
        tbl.paste(cell_img, (cx0, r1_y))

    # Row 2: Tomorrow
    r2_y = hdr_row_h + data_row_h
    tmrw_date = snapshot.today.date + dt.timedelta(days=1)
    td.rectangle((0, r2_y, label_col_w, r2_y + data_row_h), fill=_COLORS["white"])
    td.text((18, r2_y + 18), _format_day_name(tmrw_date), font=fonts["day"], fill=_COLORS["ink"])
    td.text((18, r2_y + 46), "Завтра", font=fonts["day_sub"], fill=_COLORS["muted"])
    if snapshot.tomorrow is not None:
        for hour in range(24):
            cx0 = label_col_w + hour * hour_col_w
            cell_img = _render_state_cell(
                hour_col_w,
                data_row_h,
                snapshot.tomorrow.slots[hour * 2],
                snapshot.tomorrow.slots[hour * 2 + 1],
            )
            tbl.paste(cell_img, (cx0, r2_y))
    else:
        td.rectangle((label_col_w, r2_y, table_w, r2_y + data_row_h), fill=_COLORS["muted_bg"])
        msg = "Графік на завтра ще не опубліковано"
        mw = td.textlength(msg, font=fonts["empty"])
        td.text(
            (label_col_w + (table_w - label_col_w - mw) / 2, r2_y + 30),
            msg,
            font=fonts["empty"],
            fill=_COLORS["muted"],
        )

    # Gridlines & amber divider
    td.line((0, hdr_row_h, table_w, hdr_row_h), fill=_COLORS["border"], width=1)
    td.line((label_col_w, 0, label_col_w, table_h), fill=_COLORS["border"], width=1)
    for hour in range(1, 24):
        gx = label_col_w + hour * hour_col_w
        td.line((gx, 0, gx, r2_y if snapshot.tomorrow is None else table_h), fill=_COLORS["border"], width=1)
    td.line((0, r2_y, table_w, r2_y), fill=_COLORS["amber"], width=2)

    mask = Image.new("L", (table_w, table_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, table_w - 1, table_h - 1), radius=12, fill=255)
    img.paste(tbl, (margin_x, y), mask)
    draw.rounded_rectangle(
        (margin_x, y, margin_x + table_w - 1, y + table_h - 1),
        radius=12,
        outline=_COLORS["border"],
        width=2,
    )
    y += table_h

    if alert_lines:
        y += 12
        draw.rounded_rectangle(
            (margin_x, y, margin_x + table_w - 1, y + alert_h),
            radius=10,
            fill=_COLORS["today_bg"],
            outline=_COLORS["amber"],
            width=1,
        )
        ay = y + 11
        for line in alert_lines:
            draw.text((margin_x + 18, ay), line, font=fonts["alert"], fill=_COLORS["ink"])
            ay += 22

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG")
    return output_path
