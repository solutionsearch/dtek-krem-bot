# DTEK Kyiv Oblast Telegram Schedule Notifier Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a zero-server Python notifier that runs on public GitHub Actions (`*/5 * * * *`), detects changes to DTEK Kyiv Oblast queue `GPV5.1`, renders one combined Today+Tomorrow PNG card, and sends it to Telegram via `sendPhoto`.

**Architecture:** The project has four focused modules under `src/dtek_bot/`: `schedule.py` fetches and normalizes `kyiv-region.json` using `Europe/Kyiv` calendar dates and computes a deterministic SHA-256 fingerprint; `render.py` draws one mobile-friendly Pillow PNG card containing Today, Tomorrow, and the region alert banner; `telegram_client.py` uploads the PNG via `sendPhoto`; `main.py` orchestrates state loading/saving for `actions/cache` so GitHub Actions only updates cached state after successful delivery.

**Tech Stack:** Python 3.11+, `Pillow`, `tzdata`, `pytest`, stdlib `urllib.request`/`zoneinfo`/`hashlib`, GitHub Actions (`ubuntu-latest`, `actions/cache`, `fonts-dejavu-core`).

**Spec:** `C:\Users\nicolid\.gemini\antigravity\brain\b75697d6-5263-49af-8d38-43a5b45c1b81\dtek-krem-bot-design.md`

## Global Constraints
- Poll source: `https://raw.githubusercontent.com/Baskerville42/outage-data-ua/main/data/kyiv-region.json`.
- Default queue: `GPV5.1` (overridable via `DTEK_QUEUE` env var / GitHub Variable).
- All date/time labels and Today/Tomorrow resolution must use `Europe/Kyiv` timezone, never runner UTC.
- Fingerprint must exclude poll `lastUpdated` and current clock minute, hashing `(queue, today_date, today_slots, tomorrow_date, tomorrow_slots, attention_text)`.
- Secrets (`TG_BOT_TOKEN`, `TG_CHAT_ID`) must never be written to git, state files, or stdout logs.
- No interactive bot commands, no pre-outage countdown reminders, no message editing/deleting/pinning.
- Cyrillic text must render cleanly on Linux runners (install/load `DejaVuSans` TTF).

## Review Focus
1. **Midnight rollover before upstream poll:** When `fact.today` lags behind `Europe/Kyiv` `today` at `00:05`, `fact.data` keys must be matched by their `Europe/Kyiv` calendar date so Today/Tomorrow never shift off by one day (covered in Task 1).
2. **Missing queue key or empty `fact.data`:** An absent queue or missing today data raises `ScheduleError` without overwriting `.cache/state.json` (covered in Task 1 & Task 3).
3. **Half-hour boundary merging & `24:00` end:** Consecutive `'second'` + `'no'` hours merge into one `HH:MM–HH:MM` interval, and `'no'`/`'second'` in hour `24` ends at `24:00` without overflow (covered in Task 1).
4. **Corrupted or missing `.cache/state.json`:** Missing or invalid JSON state file falls back to empty state and triggers a send without crashing (covered in Task 3).
5. **Multi-chat `TG_CHAT_ID` & partial failure:** Whitespace/empty items in comma-separated `TG_CHAT_ID` are stripped/ignored, and any Telegram API failure raises before updating `.cache/state.json` so the next run retries (covered in Task 3).

---

### Task 1: Project Scaffolding, Schedule Parser & Fingerprint (`schedule.py`)

**Files:**
- Create: `requirements.txt`
- Create: `requirements-dev.txt`
- Create: `pyproject.toml`
- Create: `src/dtek_bot/__init__.py`
- Create: `src/dtek_bot/schedule.py`
- Test: `tests/test_schedule.py`

**Interfaces:**
- Produces:
  - `KYIV_TZ = ZoneInfo("Europe/Kyiv")`
  - `DEFAULT_DATA_URL = "https://raw.githubusercontent.com/Baskerville42/outage-data-ua/main/data/kyiv-region.json"`
  - `ScheduleError(Exception)`
  - `DaySchedule(date: datetime.date, slots: tuple[str, ...], outages: tuple[tuple[str, str, str], ...])` (48 half-hour states from `{"on", "off", "maybe"}`; `outages` items are `(start_hhmm, end_hhmm, kind)` where `kind` is `"off"` or `"maybe"`)
  - `OutageSnapshot(queue: str, update_text: str, attention_text: str, today: DaySchedule, tomorrow: DaySchedule | None, fingerprint: str)`
  - `fetch_schedule_json(url: str = DEFAULT_DATA_URL, timeout: int = 20) -> dict`
  - `parse_snapshot(payload: dict, queue: str = "GPV5.1", now: datetime.datetime | None = None) -> OutageSnapshot`

- [ ] **Step 1: Create project metadata and dependency files**

Create `requirements.txt` (`Pillow>=10.4.0`, `tzdata>=2024.1`), `requirements-dev.txt` (`-r requirements.txt`, `pytest>=8.0.0`), `pyproject.toml` (configuring `pytest` `pythonpath = ["src"]`), and empty `src/dtek_bot/__init__.py`.

- [ ] **Step 2: Write failing tests in `tests/test_schedule.py`**

```python
import datetime as dt
import pytest
from zoneinfo import ZoneInfo
from dtek_bot.schedule import ScheduleError, parse_snapshot

KYIV = ZoneInfo("Europe/Kyiv")


def _sample_hours(overrides: dict[str, str]) -> dict[str, str]:
    hours = {str(i): "yes" for i in range(1, 25)}
    hours.update(overrides)
    return hours


def test_half_hour_merge_and_midnight_end():
    now = dt.datetime(2026, 11, 25, 15, 30, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 11, 25, 0, 0, tzinfo=KYIV).timestamp()))
    payload = {
        "lastUpdated": "2026-11-25T13:21:25Z",
        "attention": {"text": "Стабілізаційні відключення"},
        "fact": {
            "update": "25.11.2026 10:35",
            "today": int(ts_today),
            "data": {
                ts_today: {
                    "GPV5.1": _sample_hours({
                        "10": "second",
                        "11": "no",
                        "24": "no",
                    })
                }
            },
        },
    }
    snap = parse_snapshot(payload, queue="GPV5.1", now=now)
    assert snap.today.date == dt.date(2026, 11, 25)
    assert len(snap.today.slots) == 48
    assert snap.today.outages == (
        ("09:30", "11:00", "off"),
        ("23:00", "24:00", "off"),
    )
    assert snap.tomorrow is None


def test_midnight_rollover_resolves_by_kyiv_calendar_date():
    now = dt.datetime(2026, 11, 26, 0, 5, tzinfo=KYIV)
    ts_yesterday = str(int(dt.datetime(2026, 11, 25, 0, 0, tzinfo=KYIV).timestamp()))
    ts_today = str(int(dt.datetime(2026, 11, 26, 0, 0, tzinfo=KYIV).timestamp()))
    payload = {
        "attention": {"text": ""},
        "fact": {
            "update": "25.11.2026 23:00",
            "today": int(ts_yesterday),  # stale upstream today pointer
            "data": {
                ts_yesterday: {"GPV5.1": _sample_hours({"1": "no"})},
                ts_today: {"GPV5.1": _sample_hours({"2": "first"})},
            },
        },
    }
    snap = parse_snapshot(payload, queue="GPV5.1", now=now)
    assert snap.today.date == dt.date(2026, 11, 26)
    assert snap.today.outages == (("01:00", "01:30", "off"),)
    assert snap.tomorrow is None


def test_fingerprint_ignores_last_updated_and_clock_minute():
    t1 = dt.datetime(2026, 11, 25, 10, 0, tzinfo=KYIV)
    t2 = dt.datetime(2026, 11, 25, 10, 5, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 11, 25, 0, 0, tzinfo=KYIV).timestamp()))
    base = {
        "lastUpdated": "2026-11-25T08:00:00Z",
        "attention": {"text": "Info"},
        "fact": {
            "update": "25.11.2026 09:00",
            "today": int(ts_today),
            "data": {ts_today: {"GPV5.1": _sample_hours({"5": "no"})}},
        },
    }
    alt = {**base, "lastUpdated": "2026-11-25T08:05:00Z"}
    assert parse_snapshot(base, now=t1).fingerprint == parse_snapshot(alt, now=t2).fingerprint


def test_missing_queue_raises_schedule_error():
    now = dt.datetime(2026, 11, 25, 12, 0, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 11, 25, 0, 0, tzinfo=KYIV).timestamp()))
    payload = {"fact": {"data": {ts_today: {"GPV1.1": _sample_hours({})}}}}
    with pytest.raises(ScheduleError, match="GPV5.1"):
        parse_snapshot(payload, queue="GPV5.1", now=now)
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `python -m pytest tests/test_schedule.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'dtek_bot.schedule'`

- [ ] **Step 4: Implement `src/dtek_bot/schedule.py`**

Map each hour `1..24` via table:
- `"yes"` -> `("on", "on")`
- `"no"` -> `("off", "off")`
- `"first"` -> `("off", "on")`
- `"second"` -> `("on", "off")`
- `"maybe"` -> `("maybe", "maybe")`
- `"mfirst"` -> `("maybe", "on")`
- `"msecond"` -> `("on", "maybe")`
Resolve `fact.data` keys to `datetime.fromtimestamp(int(k), tz=KYIV).date()` so `today_date = (now or datetime.now(KYIV)).date()` and `tomorrow_date = today_date + timedelta(days=1)`. Compute `fingerprint` as SHA-256 of JSON `{"queue": queue, "today": [today.date.isoformat(), today.slots], "tomorrow": [tomorrow.date.isoformat(), tomorrow.slots] if tomorrow else None, "attention": attention_text}` with `sort_keys=True`.

- [ ] **Step 5: Run tests to verify they pass**

Run: `python -m pytest tests/test_schedule.py -v`
Expected: PASS (4 passed)

- [ ] **Step 6: Commit**

```bash
git add requirements.txt requirements-dev.txt pyproject.toml src/dtek_bot/__init__.py src/dtek_bot/schedule.py tests/test_schedule.py
git commit -m "feat: add DTEK Kyiv Oblast schedule parser and fingerprint"
```

---

### Task 2: Single-Card PNG Renderer (`render.py`)

**Files:**
- Create: `src/dtek_bot/render.py`
- Test: `tests/test_render.py`

**Interfaces:**
- Consumes: `OutageSnapshot`, `DaySchedule`, `KYIV_TZ` from `dtek_bot.schedule`
- Produces:
  - `render_schedule_card(snapshot: OutageSnapshot, output_path: Path, now: datetime.datetime | None = None) -> Path`

- [ ] **Step 1: Write failing tests in `tests/test_render.py`**

```python
import datetime as dt
from pathlib import Path
from PIL import Image
from dtek_bot.render import render_schedule_card
from dtek_bot.schedule import DaySchedule, OutageSnapshot, KYIV_TZ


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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_render.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'dtek_bot.render'`

- [ ] **Step 3: Implement `render_schedule_card(...)` in `src/dtek_bot/render.py`**

Use Pillow (`Image`, `ImageDraw`, `ImageFont`) to draw a high-contrast dark-slate mobile-readable PNG (`1080px` wide, dynamic height):
- Font loader tries `DejaVuSans.ttf` / `DejaVuSans-Bold.ttf` (Ubuntu `/usr/share/fonts/truetype/dejavu/DejaVuSans*.ttf`, Windows `C:/Windows/Fonts/arial*.ttf` or `segoeui*.ttf` fallback) so Cyrillic renders crisply on both OSes.
- Header: `Київська обл. · Черга 5.1` (strip `GPV` prefix cleanly), `Оновлено: <update_text>`, wrapped `attention_text` callout if non-empty.
- Today section (`СЬОГОДНІ · DD.MM (дн)` + current status `Зараз: світло Є / НЕМАЄ`): 24-hour segmented bar (`48` half-hour cells, green `#22C55E` for `on`, red `#EF4444` for `off`, amber `#F59E0B` for `maybe`), `00`..`24` ticks, current Kyiv time vertical marker on Today bar, and large readable outage intervals text (`Відключення: 09:30–11:00 · 23:00–24:00` or `Відключень не заплановано`).
- Tomorrow section (`ЗАВТРА · DD.MM (дн)`): same bar + intervals when `snapshot.tomorrow` is present, or a clean placeholder box `"Графік на завтра ще не опубліковано"`.
- Compact bottom legend (`■ Світло є   ■ Немає   ■ Можливо`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_render.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
git add src/dtek_bot/render.py tests/test_render.py
git commit -m "feat: add single Today+Tomorrow PNG card renderer"
```

---

### Task 3: Telegram Delivery & CLI Runner (`telegram_client.py` + `main.py`)

**Files:**
- Create: `src/dtek_bot/telegram_client.py`
- Create: `src/dtek_bot/main.py`
- Test: `tests/test_telegram_and_main.py`

**Interfaces:**
- Consumes: `fetch_schedule_json`, `parse_snapshot`, `OutageSnapshot` (`schedule.py`); `render_schedule_card` (`render.py`)
- Produces:
  - `parse_chat_ids(raw: str) -> list[str]`
  - `build_caption(snapshot: OutageSnapshot) -> str`
  - `send_photo(token: str, chat_id: str, image_path: Path, caption: str, opener=None) -> None`
  - `run_once(state_file: Path, image_path: Path, queue: str, token: str, chat_ids_raw: str, force_send: bool = False, dry_run: bool = False, fetcher=None, sender=None) -> bool` (returns `True` if notification sent/dry-run rendered, `False` if skipped due to unchanged fingerprint)
  - `main(argv: list[str] | None = None) -> int`

- [ ] **Step 1: Write failing tests in `tests/test_telegram_and_main.py`**

```python
import datetime as dt
import json
from pathlib import Path
import pytest
from dtek_bot.main import run_once
from dtek_bot.schedule import KYIV_TZ
from dtek_bot.telegram_client import parse_chat_ids


def _sample_payload():
    now = dt.datetime.now(KYIV_TZ)
    ts_today = str(int(dt.datetime(now.year, now.month, now.day, 0, 0, tzinfo=KYIV_TZ).timestamp()))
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

    assert run_once(
        state_file=state_file,
        image_path=img_path,
        queue="GPV5.1",
        token="tok",
        chat_ids_raw="123, 456",
        fetcher=lambda: payload,
        sender=lambda tok, cid, path, cap: sent.append((cid, path.exists())),
    ) is True
    assert sent == [("123", True), ("456", True)]

    sent.clear()
    assert run_once(
        state_file=state_file,
        image_path=img_path,
        queue="GPV5.1",
        token="tok",
        chat_ids_raw="123, 456",
        fetcher=lambda: payload,
        sender=lambda tok, cid, path, cap: sent.append((cid, path.exists())),
    ) is False
    assert sent == []


def test_corrupted_state_file_recovers_and_sends(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text("{corrupt", encoding="utf-8")
    sent = []
    assert run_once(
        state_file=state_file,
        image_path=tmp_path / "card.png",
        queue="GPV5.1",
        token="tok",
        chat_ids_raw="123",
        fetcher=_sample_payload,
        sender=lambda tok, cid, path, cap: sent.append(cid),
    ) is True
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_telegram_and_main.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `src/dtek_bot/telegram_client.py` and `src/dtek_bot/main.py`**

- `telegram_client.py`: build `multipart/form-data` request for `https://api.telegram.org/bot{token}/sendPhoto` with `chat_id`, `caption`, and `photo` PNG bytes via stdlib `urllib.request`, verify JSON `ok is True`, raise `RuntimeError` otherwise without ever printing `token` in exception messages.
- `main.py`: read `TG_BOT_TOKEN`, `TG_CHAT_ID`, `DTEK_QUEUE` (default `GPV5.1`), support CLI flags `--state-file` (default `.cache/state.json`), `--image-path` (default `.cache/schedule.png`), `--force-send`, `--dry-run`. Save `.cache/state.json` **only** after all `send_photo` calls succeed (and never during `--dry-run`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_telegram_and_main.py -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
git add src/dtek_bot/telegram_client.py src/dtek_bot/main.py tests/test_telegram_and_main.py
git commit -m "feat: add Telegram photo client and stateful runner"
```

---

### Task 4: GitHub Actions Workflow, Setup Guide & Full Verification

**Files:**
- Create: `.github/workflows/notify.yml`
- Create: `README.md`
- Create: `.gitignore`

- [ ] **Step 1: Add `.gitignore` and `.github/workflows/notify.yml`**

- `.gitignore`: ignore `.venv/`, `__pycache__/`, `.pytest_cache/`, `.cache/`, `*.png` (keep repository clean).
- `.github/workflows/notify.yml`:
  - `on`: `schedule: [{ cron: '*/5 * * * *' }]`, `workflow_dispatch` with `force_send` boolean input (default `false`).
  - `concurrency: { group: dtek-krem-notify, cancel-in-progress: false }`.
  - Job on `ubuntu-latest`:
    1. `actions/checkout@v4`
    2. `actions/setup-python@v5` (`python-version: '3.12'`, `cache: 'pip'`)
    3. Install system font + deps: `sudo apt-get update && sudo apt-get install -y fonts-dejavu-core && pip install -r requirements.txt`
    4. `actions/cache/restore@v4` (`path: .cache/state.json`, `key: dtek-state-${{ github.run_id }}`, `restore-keys: dtek-state-`)
    5. Run `PYTHONPATH=src python -m dtek_bot.main` passing `TG_BOT_TOKEN` and `TG_CHAT_ID` from `secrets`, `DTEK_QUEUE` from `vars.DTEK_QUEUE || 'GPV5.1'`, and `--force-send` when `inputs.force_send == true`.
    6. `actions/cache/save@v4` (`if: success()`, `path: .cache/state.json`, `key: dtek-state-${{ github.run_id }}`).

- [ ] **Step 2: Write concise setup guide in `README.md`**

Document in Russian/Ukrainian:
1. Создание бота в `@BotFather` -> `TG_BOT_TOKEN`.
2. Получение `TG_CHAT_ID` (для семейного чата или нескольких личных ID через запятую).
3. Публичный GitHub-репозиторий -> добавление `TG_BOT_TOKEN` и `TG_CHAT_ID` в **Settings → Secrets and variables → Actions → Secrets**, и опционально `DTEK_QUEUE` (`GPV5.1`) в **Variables**.
4. Включение GitHub Actions и тестовый запуск через **Run workflow** (`force_send: true`).

- [ ] **Step 3: Run full test suite and live dry-run PNG smoke check**

Run:
```bash
python -m pytest -v
PYTHONPATH=src python -m dtek_bot.main --dry-run --image-path .cache/smoke.png
```
Expected: All unit tests pass, and live `kyiv-region.json` renders `.cache/smoke.png` cleanly.

- [ ] **Step 4: Commit**

```bash
git add .gitignore .github/workflows/notify.yml README.md
git commit -m "chore: add GitHub Actions workflow and setup README"
```
