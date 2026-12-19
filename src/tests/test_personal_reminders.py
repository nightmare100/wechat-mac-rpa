"""个人提醒使用合成内容和发送桩，不连接模型、不操作微信。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.bot.personal_reminders import PersonalReminderPusher, load_config
from src.bot.wechat_bot import WeChatBot
from src.models.base import ActionResult


def _config():
    return {
        "enabled": True, "target": "文件传输助手", "timezone": "Asia/Tokyo",
        "templates": {"standard": "{title}：{content} {date} {time} {weekday}"},
        "reminders": [{
            "id": "task", "time": "09:00", "template": "standard",
            "variables": {"title": "合成提醒", "content": "查看日程"},
        }],
    }


def _pusher(tmp_path, data=None, send=None):
    config = tmp_path / "config.json"
    config.write_text(json.dumps(data if data is not None else _config(), ensure_ascii=False))
    return PersonalReminderPusher(
        send if send is not None else Mock(return_value=ActionResult(True)),
        config_path=config, state_path=tmp_path / "state.sqlite3",
    )


def test_daily_template_and_restart_deduplication(tmp_path):
    pusher = _pusher(tmp_path)
    pusher.run_due(datetime(2026, 12, 21, 8, 59))
    pusher.send.assert_not_called()
    pusher.run_due(datetime(2026, 12, 21, 9))
    pusher.send.assert_called_once_with("文件传输助手", "合成提醒：查看日程 2026-12-21 09:00 周一")
    pusher.run_due(datetime(2026, 12, 21, 9, 1))
    restarted = PersonalReminderPusher(pusher.send, pusher.config_path, pusher.state_path)
    restarted.run_due(datetime(2026, 12, 21, 9, 5))
    assert pusher.send.call_count == 1
    restarted.run_due(datetime(2026, 12, 22, 9))
    assert pusher.send.call_count == 2


def test_weekday_and_once_schedules(tmp_path):
    data = _config()
    data["reminders"][0]["weekdays"] = [1, 3, 5]
    single = {**data["reminders"][0], "id": "once", "date": "2026-12-22"}
    single.pop("weekdays")
    data["reminders"].append(single)
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 21, 9))  # 周一
    pusher.run_due(datetime(2026, 12, 22, 9))  # 单次周二
    pusher.run_due(datetime(2026, 12, 24, 9))  # 周四
    assert pusher.send.call_count == 2


def test_timezone_conversion_and_expired_window(tmp_path):
    pusher = _pusher(tmp_path)
    pusher.run_due(datetime(2026, 12, 21, 0, tzinfo=timezone.utc))
    pusher.send.assert_called_once()
    pusher.run_due(datetime(2026, 12, 22, 9, 11))
    assert pusher.send.call_count == 1


def test_midnight_grace_uses_scheduled_date(tmp_path):
    data = _config()
    data["reminders"][0].update(time="23:59", date="2026-12-21")
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 22, 0, 1))
    pusher.send.assert_called_once_with("文件传输助手", "合成提醒：查看日程 2026-12-21 23:59 周一")


def test_independent_ids_at_same_time_do_not_collapse(tmp_path):
    data = _config()
    data["reminders"].append({**data["reminders"][0], "id": "second"})
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 21, 9))
    assert pusher.send.call_count == 2


@pytest.mark.parametrize("start_key", ["start_date", "start-date"])
def test_every_three_days_from_start_date_across_year_and_restart(tmp_path, start_key):
    data = _config()
    data["reminders"][0].update({start_key: "2026-12-30", "interval_days": 3})
    pusher = _pusher(tmp_path, data)
    for at in (
        datetime(2026, 12, 27, 9),  # 起始日之前，即使差值是间隔整数倍也不发
        datetime(2026, 12, 30, 9),
        datetime(2026, 12, 31, 9),
        datetime(2027, 1, 1, 9),
        datetime(2027, 1, 2, 9),
    ):
        pusher.run_due(at)
    assert [call.args[1] for call in pusher.send.call_args_list] == [
        "合成提醒：查看日程 2026-12-30 09:00 周三",
        "合成提醒：查看日程 2027-01-02 09:00 周六",
    ]
    restarted = PersonalReminderPusher(pusher.send, pusher.config_path, pusher.state_path)
    restarted.run_due(datetime(2027, 1, 2, 9, 1))
    assert pusher.send.call_count == 2
    restarted.run_due(datetime(2027, 1, 5, 9))
    assert pusher.send.call_count == 3


def test_interval_includes_leap_day_and_does_not_drift_after_missed_send(tmp_path):
    data = _config()
    data["reminders"][0].update(start_date="2028-02-27", interval_days=2)
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2028, 2, 27, 9))
    pusher.run_due(datetime(2028, 2, 29, 9, 11))  # 超出发送窗口，跳过这次
    pusher.run_due(datetime(2028, 3, 1, 9))  # 不会顺延到次日
    pusher.run_due(datetime(2028, 3, 2, 9))
    assert pusher.send.call_count == 2
    assert "2028-03-02" in pusher.send.call_args.args[1]


def test_interval_schedule_uses_due_date_during_midnight_grace(tmp_path):
    data = _config()
    data["reminders"][0].update(start_date="2026-12-21", interval_days=3, time="23:59")
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 22, 0, 1))
    pusher.send.assert_called_once()
    assert "2026-12-21 23:59" in pusher.send.call_args.args[1]
    pusher.run_due(datetime(2026, 12, 23, 0, 1))
    assert pusher.send.call_count == 1


def test_interval_one_is_daily_and_respects_configured_timezone(tmp_path):
    data = _config()
    data["reminders"][0].update(start_date="2026-12-21", interval_days=1)
    pusher = _pusher(tmp_path, data)
    for day in (20, 21, 22):
        pusher.run_due(datetime(2026, 12, day, 0, tzinfo=timezone.utc))
    assert pusher.send.call_count == 2


@pytest.mark.parametrize("fields", [
    {"start_date": "2026-12-21"},
    {"interval_days": 3},
    {"start_date": "2026-12-21", "interval_days": 0},
    {"start_date": "2026-12-21", "interval_days": -1},
    {"start_date": "2026-12-21", "interval_days": True},
    {"start_date": "2026-12-21", "interval_days": 2.5},
    {"start_date": "2026-12-21", "interval_days": "3"},
    {"start_date": "2026-02-30", "interval_days": 3},
    {"start_date": "", "interval_days": 3},
    {"start_date": "2026-12-21", "interval_days": 3, "weekdays": [1]},
    {"start_date": "2026-12-21", "interval_days": 3, "date": "2026-12-21"},
    {"start_date": "2026-12-21", "start-date": "2026-12-22", "interval_days": 3},
])
def test_invalid_interval_configuration_does_not_fall_back_to_daily(tmp_path, fields):
    data = _config()
    data["reminders"][0].update(fields)
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 21, 9))
    assert not pusher.config.enabled
    pusher.send.assert_not_called()


def test_parallel_schedulers_claim_only_once(tmp_path):
    first = _pusher(tmp_path)
    second = PersonalReminderPusher(first.send, first.config_path, first.state_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(p.run_due, datetime(2026, 12, 21, 9)) for p in (first, second)]
        for future in futures:
            future.result(timeout=10)
    first.send.assert_called_once()


@pytest.mark.parametrize("result, status", [
    (ActionResult(False, error="失败"), "failed"),
    (ActionResult(False, awaiting_confirmation=True), "uncertain"),
    (RuntimeError("模拟异常"), "failed"),
])
def test_failed_or_uncertain_send_is_not_repeated(tmp_path, result, status):
    send = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
    pusher = _pusher(tmp_path, send=send)
    pusher.run_due(datetime(2026, 12, 21, 9))
    restarted = PersonalReminderPusher(send, pusher.config_path, pusher.state_path)
    restarted.run_due(datetime(2026, 12, 21, 9, 1))
    send.assert_called_once()
    with sqlite3.connect(pusher.state_path) as db:
        assert db.execute("SELECT status FROM reminders").fetchone()[0] == status


def test_unwritable_state_never_sends(tmp_path):
    pusher = _pusher(tmp_path)
    pusher.state_path.mkdir()
    pusher.run_due(datetime(2026, 12, 21, 9))
    pusher.send.assert_not_called()


def test_configuration_changes_reload_and_invalid_config_disables(tmp_path):
    pusher = _pusher(tmp_path, {"enabled": False})
    pusher.run_due(datetime(2026, 12, 21, 9))
    pusher.send.assert_not_called()
    pusher.config_path.write_text(json.dumps(_config()))
    pusher.run_due(datetime(2026, 12, 21, 9, 1))
    pusher.send.assert_called_once()
    pusher.config_path.write_text('{"enabled":true, "bad":')
    pusher.run_due(datetime(2026, 12, 22, 9))
    assert not pusher.config.enabled
    assert pusher.send.call_count == 1


@pytest.mark.parametrize("change", [
    lambda d: d.update(enabled="false"),
    lambda d: d.update(target=""),
    lambda d: d.update(timezone="not-a-zone"),
    lambda d: d.update(grace_minutes=True),
    lambda d: d.update(templates={"standard": "{missing}"}),
    lambda d: d.update(templates={"standard": "{title.__class__}"}),
    lambda d: d.update(templates={"standard": "{title!r}"}),
    lambda d: d["reminders"][0].update(time="25:00"),
    lambda d: d["reminders"][0].update(weekdays=[True]),
    lambda d: d["reminders"][0].update(date="2026-02-30"),
    lambda d: d["reminders"].append(d["reminders"][0]),
])
def test_invalid_configuration_never_sends(tmp_path, change):
    data = _config()
    change(data)
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 21, 9))
    pusher.send.assert_not_called()
    assert not pusher.config.enabled


def test_disabled_entries_and_missing_file_do_not_send(tmp_path):
    data = _config()
    data["reminders"][0]["enabled"] = False
    pusher = _pusher(tmp_path, data)
    pusher.run_due(datetime(2026, 12, 21, 9))
    pusher.send.assert_not_called()
    assert not load_config(tmp_path / "missing.json").enabled


def _bot(monkeypatch):
    bot = WeChatBot.__new__(WeChatBot)
    bot._window_lock = RLock()
    bot.perception = Mock()
    bot.sender = Mock(silent_mode=True, _silent_whitelist={"模拟群"})
    bot.personal_reminder_pusher = SimpleNamespace(config=SimpleNamespace(enabled=True, target="文件传输助手"))
    bot._personal_reminder_sender = None
    opener = Mock()
    opener.open.return_value = True
    opener._titles.return_value = ["文件传输助手"]
    monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", Mock(return_value=opener))
    personal_sender = Mock()
    personal_sender.send.return_value = ActionResult(True)
    constructor = Mock(return_value=personal_sender)
    monkeypatch.setattr("src.bot.wechat_bot.WeChatMessageSender", constructor)
    return bot, opener, personal_sender, constructor


def test_private_reminder_does_not_change_group_sender_whitelist(monkeypatch):
    bot, opener, sender, constructor = _bot(monkeypatch)
    assert bot._send_personal_reminder("文件传输助手", "模拟提醒").success
    opener.open.assert_called_once_with("文件传输助手")
    sender.send.assert_called_once_with("模拟提醒", chat_name="文件传输助手")
    assert sender._silent_whitelist == {"文件传输助手"}
    assert bot.sender._silent_whitelist == {"模拟群"}
    bot.sender.send.assert_not_called()
    assert constructor.call_args.kwargs["window_lock"] is bot._window_lock


def test_reminder_attachment_uses_same_target_validation_and_separate_sender(monkeypatch, tmp_path):
    bot, opener, sender, constructor = _bot(monkeypatch)
    sender.send_file.return_value = ActionResult(True)
    path = tmp_path / "photo.png"
    assert bot._send_personal_reminder_file("文件传输助手", path).success
    sender.send_file.assert_called_once_with(str(path), chat_name="文件传输助手")
    sender.send.assert_not_called()
    bot.sender.send_file.assert_not_called()
    opener.open.assert_called_once_with("文件传输助手")


@pytest.mark.parametrize("target, opened, titles", [
    ("其他会话", True, ["其他会话"]),
    ("文件传输助手", False, []),
    ("文件传输助手", True, ["文件传输助"]),
])
def test_wrong_or_unverified_target_never_sends(monkeypatch, target, opened, titles):
    bot, opener, sender, constructor = _bot(monkeypatch)
    opener.open.return_value = opened
    opener._titles.return_value = titles
    assert not bot._send_personal_reminder(target, "模拟提醒").success
    constructor.assert_not_called()
    sender.send.assert_not_called()
