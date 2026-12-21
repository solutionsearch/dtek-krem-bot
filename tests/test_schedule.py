import datetime as dt
import io
import json
import urllib.error
from zoneinfo import ZoneInfo

import pytest

from dtek_bot.schedule import (
    SOURCES,
    ScheduleError,
    ScheduleNotReady,
    fetch_snapshot,
    fetch_source_json,
    parse_snapshot,
    relevant_attention,
)

KYIV = ZoneInfo("Europe/Kyiv")
REPO = "uapowerguardkit/outage-data-ua"
API_URL = f"https://api.github.com/repos/{REPO}/contents/data/kyiv-region.json?ref=main"
RAW_URL = f"https://raw.githubusercontent.com/{REPO}/main/data/kyiv-region.json"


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
                    "GPV5.1": _sample_hours(
                        {
                            "10": "second",
                            "11": "no",
                            "24": "no",
                        }
                    )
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
            "today": int(ts_yesterday),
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


def test_tomorrow_and_maybe_slots_affect_fingerprint():
    now = dt.datetime(2026, 11, 25, 15, 30, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 11, 25, 0, 0, tzinfo=KYIV).timestamp()))
    ts_tmrw = str(int(dt.datetime(2026, 11, 26, 0, 0, tzinfo=KYIV).timestamp()))
    base_payload = {
        "attention": {"text": ""},
        "fact": {
            "update": "25.11.2026 15:00",
            "data": {ts_today: {"GPV5.1": _sample_hours({"1": "yes"})}},
        },
    }
    with_tmrw = {
        "attention": {"text": ""},
        "fact": {
            "update": "25.11.2026 15:00",
            "data": {
                ts_today: {"GPV5.1": _sample_hours({"1": "yes"})},
                ts_tmrw: {
                    "GPV5.1": _sample_hours(
                        {"3": "msecond", "4": "maybe", "5": "mfirst"}
                    )
                },
            },
        },
    }
    snap_base = parse_snapshot(base_payload, queue="GPV5.1", now=now)
    snap_tmrw = parse_snapshot(with_tmrw, queue="GPV5.1", now=now)
    assert snap_tmrw.tomorrow is not None
    assert snap_tmrw.tomorrow.date == dt.date(2026, 11, 26)
    assert snap_tmrw.tomorrow.outages == (("02:30", "04:30", "maybe"),)
    assert snap_base.fingerprint != snap_tmrw.fingerprint


def test_empty_fact_data_raises_schedule_error():
    now = dt.datetime(2026, 11, 25, 12, 0, tzinfo=KYIV)
    with pytest.raises(ScheduleError, match="fact.data"):
        parse_snapshot({"fact": {"data": {}}}, queue="GPV5.1", now=now)


def test_fingerprint_ignores_date_only_change_in_attention():
    now = dt.datetime(2026, 11, 29, 0, 10, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 11, 29, 0, 0, tzinfo=KYIV).timestamp()))
    p1 = {
        "attention": {"text": "За наказом НЕК Укренерго 28.11 діють стабілізаційні відключення."},
        "fact": {"data": {ts_today: {"GPV5.1": _sample_hours({"1": "no"})}}},
    }
    p2 = {
        "attention": {"text": "За наказом НЕК Укренерго 29.11 діють стабілізаційні відключення."},
        "fact": {"data": {ts_today: {"GPV5.1": _sample_hours({"1": "no"})}}},
    }
    p_emerg = {
        "attention": {"text": "За наказом НЕК Укренерго 29.11 діють екстрені відключення."},
        "fact": {"data": {ts_today: {"GPV5.1": _sample_hours({"1": "no"})}}},
    }
    assert parse_snapshot(p1, now=now).fingerprint == parse_snapshot(p2, now=now).fingerprint
    assert parse_snapshot(p2, now=now).fingerprint != parse_snapshot(p_emerg, now=now).fingerprint


def test_default_data_url_points_to_uapowerguardkit():
    assert SOURCES[0][1:] == (REPO, "main", "data/kyiv-region.json")


def test_fetch_source_json_falls_back_to_raw_on_api_error(monkeypatch):
    seen_urls = []

    class FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=20):
        seen_urls.append(req.full_url)
        if req.full_url == API_URL:
            raise urllib.error.HTTPError(req.full_url, 403, "rate limit", {}, io.BytesIO(b""))
        return FakeResp(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    data = fetch_source_json(REPO, "main", "data/kyiv-region.json")
    assert data == {"ok": True}
    assert seen_urls == [API_URL, RAW_URL]


@pytest.mark.parametrize(
    "api_failure",
    [TimeoutError("read timed out"), ConnectionResetError("reset"), b"<html>rate limited</html>"],
)
def test_fetch_falls_back_on_timeouts_and_garbage(monkeypatch, api_failure):
    class FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=20):
        if req.full_url == API_URL:
            if isinstance(api_failure, Exception):
                raise api_failure
            return FakeResp(api_failure)
        return FakeResp(b'{"fact": {}}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert fetch_source_json(REPO, "main", "data/kyiv-region.json") == {"fact": {}}


def test_missing_today_is_not_ready_and_bad_keys_are_skipped():
    now = dt.datetime(2026, 12, 17, 0, 1, tzinfo=KYIV)
    ts_yesterday = str(int(dt.datetime(2026, 12, 16, 0, 0, tzinfo=KYIV).timestamp()))
    payload = {"fact": {"data": {ts_yesterday: {"GPV5.1": _sample_hours({})}, "oops": {}}}}
    with pytest.raises(ScheduleNotReady):
        parse_snapshot(payload, queue="GPV5.1", now=now)


def test_incomplete_tomorrow_is_treated_as_unpublished():
    now = dt.datetime(2026, 12, 16, 20, 0, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 12, 16, 0, 0, tzinfo=KYIV).timestamp()))
    ts_tmrw = str(int(dt.datetime(2026, 12, 17, 0, 0, tzinfo=KYIV).timestamp()))
    half_published = {str(h): "no" for h in range(1, 13)}  # hours 13..24 not there yet
    payload = {
        "lastUpdated": "2026-12-16T18:00:00Z",
        "fact": {
            "data": {
                ts_today: {"GPV5.1": _sample_hours({"3": "no"})},
                ts_tmrw: {"GPV5.1": half_published, "GPV1.1": _sample_hours({})},
            }
        },
    }
    snap = parse_snapshot(payload, queue="GPV5.1", now=now)
    assert snap.tomorrow is None
    assert snap.today.code == "...." + "XX" + "." * 42
    assert snap.last_updated == "2026-12-16T18:00:00Z"
    # a queue missing only from tomorrow is also "not published", not a crash
    payload["fact"]["data"][ts_tmrw] = {"GPV1.1": _sample_hours({})}
    assert parse_snapshot(payload, queue="GPV5.1", now=now).tomorrow is None





_BASE_BANNER = "За наказом НЕК Укренерго 17.12 діють стабілізаційні відключення електроенергії."
_BUCHA_LINE = "В частині Бучанського району застосовуються екстрені відключення."
_BILA_LINE = "Через аварію в мережі знеструмлено частково Білоцерківський район. Тут графіки не діють."


def test_relevant_attention_drops_other_districts_only():
    # the real 17.12 09:21 banner: the Bila Tserkva notice goes, ours and the oblast-wide stay
    real = "\n".join([_BASE_BANNER, _BILA_LINE, _BUCHA_LINE])
    assert relevant_attention(real) == "\n".join([_BASE_BANNER, _BUCHA_LINE])

    kept = [
        "У Бучанському та Броварському районах діють графіки аварійних відключень.",
        "Аварія в м. Буча, роботи триває.",
        "По всій Київській області застосовуються ГАВ.",
        "В Ірпінській громаді проводяться ремонтні роботи.",
    ]
    dropped = [
        "Знеструмлено частину Фастівського району.",
        "Аварія в м. Бровари, графіки не діють.",
        "У Білій Церкві тривають роботи.",
        "Відключення у Вишгородському та Обухівському районах.",
        "Аварійні відключення у Борисполі.",
    ]
    for line in kept:
        assert relevant_attention(line) == line, line
    for line in dropped:
        assert relevant_attention(line) == "", line


def test_parse_snapshot_exposes_filtered_banner():
    now = dt.datetime(2026, 12, 17, 9, 30, tzinfo=KYIV)
    ts_today = str(int(dt.datetime(2026, 12, 17, 0, 0, tzinfo=KYIV).timestamp()))
    payload = {
        "attention": {"text": "\n".join([_BASE_BANNER, _BILA_LINE, _BUCHA_LINE])},
        "fact": {"data": {ts_today: {"GPV5.1": _sample_hours({})}}},
    }
    snap = parse_snapshot(payload, queue="GPV5.1", now=now)
    assert "Білоцерків" not in snap.attention_text
    assert snap.attention_text.endswith(_BUCHA_LINE)


NOW = dt.datetime(2026, 12, 21, 21, 30, tzinfo=KYIV)


def _feed(update: str, off_hour: str, *, day: dt.date = NOW.date(), last_updated: str = "2026-12-21T19:25:00Z"):
    ts = str(int(dt.datetime(day.year, day.month, day.day, tzinfo=KYIV).timestamp()))
    return {
        "lastUpdated": last_updated,
        "fact": {"update": update, "data": {ts: {"GPV5.1": _sample_hours({off_hour: "no"})}}},
    }


def _use(monkeypatch, *feeds, page=None):
    by_repo = {source[1]: feed for source, feed in zip(SOURCES, feeds, strict=True)}

    def fake(repo, branch, path, timeout=20):
        feed = by_repo[repo]
        if isinstance(feed, Exception):
            raise feed
        return feed

    def no_network(url):
        raise OSError("telegram down")

    monkeypatch.setattr("dtek_bot.schedule.fetch_source_json", fake)
    monkeypatch.setattr("dtek_bot.telegram_source._get", page or no_network)
    return fetch_snapshot("GPV5.1", NOW)


def test_newest_dtek_edit_wins_whichever_source_has_it(monkeypatch):
    old, new = _feed("21.12.2026 19:22", "3"), _feed("21.12.2026 20:58", "7", last_updated="2026-12-21T19:28:00Z")
    snap = _use(monkeypatch, old, new, old)
    assert snap.today.outages[0][:2] == ("06:00", "07:00")
    # equal edits: the first source in the list; "last looked" is the latest of all
    snap = _use(monkeypatch, _feed("21.12.2026 20:58", "3"), new, old)
    assert snap.today.outages[0][:2] == ("02:00", "03:00")
    assert snap.last_updated == "2026-12-21T19:28:00Z"


@pytest.mark.parametrize(
    "broken",
    [OSError("404"), {"fact": None}, _feed("21.12.2026 23:59", "3"), _feed("garbage", "3"),
     _feed("21.12.2026 20:00", "3", day=dt.date(2026, 12, 20))],
)
def test_one_broken_source_never_matters(monkeypatch, broken):
    good = _feed("21.12.2026 20:58", "7")
    for feeds in ((broken, good, good), (good, broken, good), (broken, broken, good)):
        assert _use(monkeypatch, *feeds).today.outages[0][:2] == ("06:00", "07:00")


def test_all_sources_failing(monkeypatch):
    with pytest.raises(ScheduleError, match="osinniy: 404"):
        _use(monkeypatch, OSError("500"), OSError("404"), {"fact": None})
    yesterday = _feed("20.12.2026 20:58", "7", day=dt.date(2026, 12, 20))
    with pytest.raises(ScheduleNotReady):
        _use(monkeypatch, OSError("500"), yesterday, yesterday)


POST = (
    "🗓️Графік відключень для 5.1 черги на 21.12.2026\n🕒 08:00 - 10:30 (~2.5 год)\n🕒 22:30 - 23:59 (~1.5 год)\n"
    "🗓️Графік відключень для 5.1 черги на 22.12.2026\n🕒 14:00 - 21:00 (~7 год)"
)


def _page(*posts):
    return "".join(
        f'<div class="tgme_widget_message_wrap"><div data-post="grafik_kyivregion/{n}">'
        f'<div class="tgme_widget_message_text js" dir="auto">{text.replace(chr(10), "<br/>")}</div>'
        f'<time datetime="{time}" class="time">x</time></div></div>'
        for n, time, text in posts
    )


def test_telegram_takes_over_only_when_feeds_are_silent(monkeypatch):
    other = POST.replace("5.1", "6.2")
    pages = {
        "https://t.me/s/grafik_kyivregion": _page((40, "2026-12-21T19:07:09+00:00", other)),
        "https://t.me/s/grafik_kyivregion?before=40": _page((38, "2026-12-21T19:07:00+00:00", POST)),
    }
    dead = [OSError("404")] * 3
    snap = _use(monkeypatch, *dead, page=pages.__getitem__)
    assert snap.today.outages == (("08:00", "10:30", "off"), ("22:30", "24:00", "off"))
    assert snap.tomorrow.outages == (("14:00", "21:00", "off"),)
    assert snap.update_text == "21.12.2026 21:07"
    # feeds that looked recently are trusted; frozen ones lose to a later post
    fresh, frozen = _feed("21.12.2026 20:58", "7"), _feed("21.12.2026 09:05", "7", last_updated="2026-12-21T07:10:00Z")
    assert _use(monkeypatch, fresh, frozen, frozen, page=pages.__getitem__).today.outages[0][0] == "06:00"
    assert _use(monkeypatch, frozen, frozen, frozen, page=pages.__getitem__).today.outages[0][0] == "08:00"


@pytest.mark.parametrize(
    "text",
    [
        "🗓️Графік відключень для 5.1 черги на 21.12.2026",  # no intervals: not the same as "no outages"
        POST + "\nГрафіки скасовано",
        POST.replace("10:30", "07:30"),
        POST.replace("10:30", "10:45"),
    ],
)
def test_unfamiliar_telegram_posts_are_rejected(monkeypatch, text):
    page = _page((38, "2026-12-21T19:07:00+00:00", text))
    with pytest.raises(ScheduleError, match="Telegram"):
        _use(monkeypatch, *[OSError("404")] * 3, page=lambda url: page)
