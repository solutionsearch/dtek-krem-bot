import datetime as dt
import json
from pathlib import Path

import pytest

from dtek_bot.emergency import Announcement, classify, on_site
from dtek_bot.main import run_once
from dtek_bot.schedule import KYIV_TZ

T0 = dt.datetime(2026, 12, 28, 9, 1, tzinfo=KYIV_TZ)
REMINDER = "\nНагадаємо, під час екстрених відключень графіки не діють."


@pytest.mark.parametrize(
    ("post", "kind"),
    [  # real @dtek_ua posts of 2026
        ("‼️Київщина: за командою Укренерго застосовані екстрені відключення по всій області" + REMINDER, "start"),
        ("‼️Київ, а також Броварський, Бориспільський, Вишгородський та Бучанський райони області: за командою Укренерго застосовані екстрені відключення", "start"),
        ("‼️Київщина, Бучанський район: за розпорядженням Укренерго застосовуються екстрені відключення.", "start"),
        ("‼️Київщина: через атаку ворога у Бучанському районі фіксуються аварійні відключення", "start"),
        ("‼️ Київщина: екстрені відключення\nЗа командою Укренерго у Вишгородському, Бучанському, Бориспільському та Броварському районах Київської області діють екстрені відключення.", "start"),
        ("Київська область: особливо складна ситуація зі світлом у Бучанському, Вишгородському, Бориспільському та Броварському районах.\nЧерез масштабні пошкодження енергосистеми після обстрілів в області продовжують діяти екстрені відключення.", "start"),
        ("‼️Київ та Київська область: за командою Укренерго тривають екстрені відключення. Графіки не діють.", "start"),
        ("‼️Київщина: повертаємось до графіків, екстрені відключення скасовано", "end"),
        ("💡Київщина: повертаємось до графіків\nВ місті Києві поки тривають екстрені відключення", "end"),
        ("💡 Київщина та правий берег Києва (крім Голосіївського та Печерського районів): екстрені відключення скасовано\nУ Бориспільському та Броварському районах Київщини екстрені відключення тривають", "end"),
        ("‼️Київщина: ситуація зі світлом\nБригади ДТЕК цілодобово працюють в області.\nБучанський район: вдалося стабілізувати ситуацію. Екстрені відключення скасовані, переходимо до графіків.\nБориспільський та Броварський райони: тривають екстрені відключення.", "end"),
        ("Київщина: 86 000 родин залишаються без світла\nНагадуємо, в Броварському районі тривають екстрені відключення.", None),
        ("‼️Київ, а також Броварський і Бориспільський райони Київщини: за командою Укренерго застосовані екстрені відключення" + REMINDER, None),
        ("‼️Київщина: в частині Броварського та Бориспільського районів за командою Укренерго застосовані екстрені відключення", None),
        ("‼️Київщина: екстрені відключення\nУ Броварському районі діють екстрені відключення.", None),
        ("‼️Київщина: графіки відключень на 24 жовтня" + REMINDER, None),
        ("Київ: ситуація зі світлом залишається вкрай складною\nВ столиці діють екстрені відключення.", None),
        ("‼️Одещина: застосовані екстрені відключення", None),
        ("💡Минулого тижня енергетики ДТЕК повернули світло після аварійних відключень", None),
    ],
)
def test_classify_real_posts(post, kind):
    result = classify(post)
    assert (result and result[0]) == kind


class Bot:
    """run_once with a fixed schedule and scripted announcements."""

    def __init__(self, tmp_path: Path):
        self.path, self.texts, self.captions, self.found, self.fail = tmp_path, [], [], [], set()

    def run(self, hours: float, *, off: str = "9", feed_ok: bool = True, banner: str = ""):
        now = T0 + dt.timedelta(hours=hours)
        slots = {str(h): "no" if str(h) == off else "yes" for h in range(1, 25)}
        midnight = now.replace(hour=0, minute=0)
        feed = {"lastUpdated": now.isoformat(), "meta": {}, "attention": {"text": banner}, "fact": {"update": f"{now:%d.%m.%Y %H:%M}",
                "data": {str(int(midnight.timestamp())): {"GPV5.1": slots}}}}

        def text(token, chat, message, silent=False):
            if chat in self.fail:
                raise RuntimeError("502")
            self.texts.append((chat, message))

        def card(token, chat, photo, caption, silent=False):
            if Path(photo).name != "emergency.png":
                self.captions.append(caption)
                return
            assert Path(photo).exists()
            self.pictures += 1
            text(token, chat, caption)

        self.texts.clear()
        self.pictures = 0
        return run_once(
            state_file=self.path / "s.json", image_path=self.path / "c.png", queue="GPV5.1", token="tok",
            chat_ids_raw="1,2,3", fetcher=lambda: feed if feed_ok else {}, now=now, alerter=text, announcer=lambda: self.found,
            sender=card,
        )

    def post(self, number: int, hours: float, kind: str = "start"):
        self.found = [*self.found, Announcement(number, T0 + dt.timedelta(hours=hours), kind, f"Київщина {number}")]


def test_start_reminder_and_end(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.run(0)
    assert bot.texts == [] and "⚠️" not in bot.captions[-1]
    bot.post(10, 0.1)
    bot.run(0.2)
    assert [chat for chat, _ in bot.texts] == ["1", "2", "3"] and "Графік зараз не діє" in bot.texts[0][1]
    assert bot.pictures == 3
    bot.run(0.3)
    assert bot.texts == []
    bot.run(1, off="12")  # a schedule edit meanwhile: the card says it may not apply
    assert bot.captions[-1].startswith("⚠️ Екстрені відключення: графік може не діяти")
    bot.post(11, 5)
    bot.run(5.1, off="12")
    assert bot.texts == []  # DTEK repeats itself: no spam
    bot.post(12, 13)
    bot.run(13.1, off="12")
    assert len(bot.texts) == 3 and "тривають" in bot.texts[0][1]
    bot.post(13, 14, "end")
    bot.run(14.1, off="12")
    assert len(bot.texts) == 3 and "скасовано" in bot.texts[0][1]
    bot.run(14.2, off="15")
    assert "⚠️" not in bot.captions[-1]


def test_old_posts_and_ends_without_start_are_ignored(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.post(1, -40)
    bot.post(2, -1, "end")
    bot.run(0)
    assert bot.texts == []


def test_failed_recipient_is_retried_alone(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.post(1, 0)
    bot.fail = {"2"}
    bot.run(0.1)
    assert [chat for chat, _ in bot.texts] == ["1", "3"]
    bot.fail = set()
    bot.run(0.2)
    assert [chat for chat, _ in bot.texts] == ["2"]
    assert "1" not in json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))["emergency"]["pending"]


def test_unreadable_channel_never_blocks_the_schedule(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.found = None  # sorting/iterating it fails like a broken page would
    assert bot.run(0).sent == ["recipient #1", "recipient #2", "recipient #3"]
    bot.run(1)
    assert [chat for chat, _ in bot.texts] == ["1"] and "канал ДТЕК" in bot.texts[0][1]  # the owner only


def test_without_a_schedule_the_announcement_is_plain_text(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.post(1, 0)
    bot.run(0.1, feed_ok=False)
    assert len(bot.texts) == 3 and bot.pictures == 0


SITE = "Екстрені відключення. Плановий графік не діє."  # the banner of 30.12.2026


@pytest.mark.parametrize(
    ("banner", "expected"),
    [
        (SITE, True),
        ("Ми проводимо технічні роботи.\n" + SITE, True),
        ("Екстрені відключення скасовано, повертаємось до графіків.", False),
        ("Під час екстрених відключень графіки не діють.", False),
        ("Діють графіки погодинних відключень.", False),
        ("", False),
    ],
)
def test_site_banner(banner, expected):
    assert on_site(banner) is expected


def test_site_banner_keeps_the_mark_after_the_channel_goes_quiet(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.post(1, 0)
    bot.run(0.1, banner=SITE)
    bot.run(31, off="12", banner=SITE)
    assert bot.captions[-1].startswith("⚠️ Екстрені відключення: графік не діє")
    bot.run(32, off="15")
    assert "⚠️" not in bot.captions[-1]


def test_announced_end_beats_a_lingering_site_banner(tmp_path: Path):
    bot = Bot(tmp_path)
    bot.post(1, 0)
    bot.run(0.1, banner=SITE)
    bot.post(2, 2, "end")
    bot.run(2.1, off="12", banner=SITE)
    assert "⚠️" not in bot.captions[-1]
    bot.run(9, off="15", banner=SITE)
    assert bot.captions[-1].startswith("⚠️")
