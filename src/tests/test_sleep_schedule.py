"""休眠时段：解析、跨午夜判断、主循环进出休眠与醒来后积压消息不回复。"""

import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.utils.time_window import in_sleep_window, parse_sleep_hours
from src.bot.wechat_bot import WAKE_BACKLOG_SECONDS, WeChatBot


def _at(hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 11, 8, h, m)


class TestParse:
    def test_empty_disables(self):
        assert parse_sleep_hours("") is None
        assert parse_sleep_hours("  ") is None

    @pytest.mark.parametrize("value", ["23:30", "23:30-", "25:00-07:00", "07:00-07:00", "a-b"])
    def test_invalid_raises(self, value):
        with pytest.raises(ValueError):
            parse_sleep_hours(value)


class TestWindow:
    window = parse_sleep_hours("23:30-07:30")

    @pytest.mark.parametrize("hhmm", ["23:30", "23:59", "00:00", "03:00", "07:29"])
    def test_inside_across_midnight(self, hhmm):
        assert in_sleep_window(self.window, _at(hhmm))

    @pytest.mark.parametrize("hhmm", ["07:30", "12:00", "23:00", "23:29"])
    def test_outside(self, hhmm):
        assert not in_sleep_window(self.window, _at(hhmm))

    def test_same_day_window(self):
        window = parse_sleep_hours("01:00-06:00")
        assert in_sleep_window(window, _at("03:00"))
        assert not in_sleep_window(window, _at("23:45"))

    def test_none_never_sleeps(self):
        assert not in_sleep_window(None, _at("03:00"))


def _fake_bot():
    return SimpleNamespace(
        sleep_window=parse_sleep_hours("23:30-07:30"),
        logger=Mock(),
        global_store=Mock(),
        _asleep=False,
        _woke_at=None,
        _backlog_skipped_chats=set(),
    )


class TestBotSleep:
    def test_personal_reminders_continue_during_character_sleep(self, monkeypatch):
        bot = _fake_bot()
        bot._tick_id = 0
        bot.ignore_sleep_hours = False
        bot._check_sleep = lambda now: WeChatBot._check_sleep(bot, now)
        bot.personal_reminder_pusher = Mock()
        bot.scheduled_pusher = Mock()
        bot.tick = Mock()
        monkeypatch.setattr("src.bot.wechat_bot.datetime", Mock(now=lambda: _at("03:00")))
        monkeypatch.setattr("src.bot.wechat_bot.time.sleep", lambda seconds: setattr(bot, "running", False))

        WeChatBot.run_auto(bot)

        bot.personal_reminder_pusher.run_due.assert_called_once_with()
        bot.scheduled_pusher.run_due.assert_not_called()
        bot.tick.assert_not_called()

    def test_personal_reminder_failure_does_not_block_bot_loop(self, monkeypatch):
        bot = _fake_bot()
        bot._tick_id = 0
        bot._check_sleep = lambda now: False
        bot.personal_reminder_pusher = Mock()
        bot.personal_reminder_pusher.run_due.side_effect = RuntimeError("模拟提醒异常")
        bot.scheduled_pusher = Mock()
        bot.tick = Mock(side_effect=lambda: setattr(bot, "running", False))
        monkeypatch.setattr("src.bot.wechat_bot.time.sleep", lambda seconds: None)

        WeChatBot.run_auto(bot)

        bot.scheduled_pusher.run_due.assert_called_once_with()
        bot.tick.assert_called_once_with()

    def test_ignore_sleep_keeps_polling_and_scheduled_push_running(self, monkeypatch):
        bot = _fake_bot()
        bot.ignore_sleep_hours = True
        bot._tick_id = 0
        bot._check_sleep = lambda now: WeChatBot._check_sleep(bot, now)
        bot.scheduled_pusher = Mock()
        bot.tick = Mock(side_effect=lambda: setattr(bot, "running", False))
        monkeypatch.setattr("src.bot.wechat_bot.datetime", Mock(now=lambda: _at("03:00")))
        monkeypatch.setattr("src.bot.wechat_bot.time.sleep", lambda seconds: setattr(bot, "running", False))

        WeChatBot.run_auto(bot)

        bot.tick.assert_called_once_with()
        bot.scheduled_pusher.run_due.assert_called_once_with()
        assert bot._asleep is False
        assert bot._woke_at is None

    def test_enter_and_wake(self):
        bot = _fake_bot()
        assert WeChatBot._check_sleep(bot, _at("23:00")) is False
        assert WeChatBot._check_sleep(bot, _at("23:30")) is True
        assert WeChatBot._check_sleep(bot, _at("03:00")) is True
        assert bot._woke_at is None
        assert WeChatBot._check_sleep(bot, _at("07:30")) is False
        assert bot._woke_at is not None

    def test_backlog_skipped_once_per_chat_after_wake(self):
        bot = _fake_bot()
        WeChatBot._check_sleep(bot, _at("03:00"))
        WeChatBot._check_sleep(bot, _at("07:30"))
        night = [Mock(), Mock()]
        assert WeChatBot._skip_wake_backlog(bot, "人格测试", night) == []
        assert bot.global_store.mark_replied.call_count == 2
        later = [Mock()]
        assert WeChatBot._skip_wake_backlog(bot, "人格测试", later) == later

    def test_messages_after_wake_are_kept(self):
        """有 create_time 时只跳过醒来前发的；醒来后第一次 @ 不能被当成积压。"""
        bot = _fake_bot()
        WeChatBot._check_sleep(bot, _at("03:00"))
        WeChatBot._check_sleep(bot, _at("07:30"))
        woke = _at("07:30").timestamp()
        night = SimpleNamespace(create_time=int(woke) - 3600, timestamp="2026-11-08 06:30:00")
        morning = SimpleNamespace(create_time=int(woke) + 1200, timestamp="2026-11-08 07:50:00")
        assert WeChatBot._skip_wake_backlog(bot, "人格测试", [night, morning]) == [morning]
        bot.global_store.mark_replied.assert_called_once_with("人格测试", night, "")

        only_new = [SimpleNamespace(create_time=int(woke) + 60, timestamp="2026-11-08 07:31:00")]
        assert WeChatBot._skip_wake_backlog(bot, "弓箭2战神公会", only_new) == only_new

    def test_fallback_create_time_without_timestamp_is_backlog(self):
        """截图没识别出时间时 create_time 是识别时刻，不能据此当成醒来后的新消息。"""
        bot = _fake_bot()
        WeChatBot._check_sleep(bot, _at("03:00"))
        WeChatBot._check_sleep(bot, _at("07:30"))
        woke = _at("07:30").timestamp()
        night = SimpleNamespace(create_time=int(woke) + 5, timestamp="")
        assert WeChatBot._skip_wake_backlog(bot, "人格测试", [night]) == []
        bot.global_store.mark_replied.assert_called_once_with("人格测试", night, "")

    def test_no_skip_without_sleep(self):
        bot = _fake_bot()
        msgs = [Mock()]
        assert WeChatBot._skip_wake_backlog(bot, "人格测试", msgs) == msgs

    def test_no_skip_after_backlog_window(self):
        bot = _fake_bot()
        bot._woke_at = time.monotonic() - WAKE_BACKLOG_SECONDS - 1
        msgs = [Mock()]
        assert WeChatBot._skip_wake_backlog(bot, "人格测试", msgs) == msgs
