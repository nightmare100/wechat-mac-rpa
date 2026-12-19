"""子命令与素材回传：使用本地 Python 合成数据，绝不调用真实生图或发送微信。"""

import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from PIL import Image

from src.bot.personal_reminders import PersonalReminderPusher
from src.bot.reminder_commands import CommandOutput, ReminderCommand, ReminderCommandError, parse_command, run_command
from src.models.base import ActionResult
from src.tests.test_personal_reminders import _config


def test_real_subcommand_receives_context_and_stages_images_and_files(tmp_path):
    image = tmp_path / "reference.png"
    Image.new("RGB", (8, 8), "white").save(image)
    script = (
        "import json,sys; from pathlib import Path; c=json.load(sys.stdin); "
        "p=Path(c['output_dir']); (p/'caption.txt').write_text(c['variables']['title']); "
        f"print(json.dumps({{'text':c['id'], 'images':[{str(image)!r}], 'files':['caption.txt']}}))"
    )
    output = run_command(
        ReminderCommand((sys.executable, "-c", script), tmp_path),
        {"id": "test-task", "variables": {"title": "合成文案"}}, tmp_path / "output",
    )
    assert output.text == "test-task"
    assert output.images[0].parent.name == "delivery"
    assert output.images[0].read_bytes() == image.read_bytes()
    assert output.files[0].read_text() == "合成文案"


@pytest.mark.parametrize("script, expected", [
    ("import sys; sys.exit(2)", "退出码 2"),
    ("print('not json')", "合法 JSON"),
    ("print('[]')", "JSON 对象"),
    ("print('{}')", "结果为空"),
    ("print('{\"images\":[\"not-found.png\"]}')", "文件不存在"),
    ("print('{\"images\":\"wrong\"}')", "本地文件路径列表"),
    ("print('{\"error\":\"failed\"}')", "素材准备失败"),
])
def test_bad_subcommand_results_fail_before_delivery(tmp_path, script, expected):
    with pytest.raises(ReminderCommandError, match=expected):
        run_command(ReminderCommand((sys.executable, "-c", script), tmp_path), {}, tmp_path / "out")


def test_subcommand_timeout_is_reported(tmp_path):
    with pytest.raises(ReminderCommandError, match="执行超时"):
        run_command(
            ReminderCommand((sys.executable, "-c", "import time; time.sleep(30)"), tmp_path, 1),
            {}, tmp_path / "out",
        )


def test_stop_cancels_running_subcommand_without_waiting_for_its_timeout(tmp_path, monkeypatch):
    import subprocess

    started, stop = Event(), Event()
    original_popen = subprocess.Popen

    def popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        started.set()
        return process

    monkeypatch.setattr("src.bot.reminder_commands.subprocess.Popen", popen)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            run_command,
            ReminderCommand((sys.executable, "-c", "import time; time.sleep(30)"), tmp_path, 60),
            {}, tmp_path / "out", cancel_event=stop,
        )
        assert started.wait(2)
        stop.set()
        with pytest.raises(ReminderCommandError, match="任务已取消"):
            future.result(timeout=3)


def _pusher(tmp_path, monkeypatch, runner):
    config = _config()
    config["reminders"][0]["command"] = {"args": ["example-command"], "cwd": str(tmp_path)}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr("src.bot.personal_reminders.run_command", runner)
    return PersonalReminderPusher(
        Mock(return_value=ActionResult(True)), path, tmp_path / "state.sqlite3",
        send_file=Mock(return_value=ActionResult(True)),
    )


def _complete(pusher):
    for pending in pusher._pending.values():
        try:
            pending.future.result(timeout=3)
        except ReminderCommandError:
            pass
    pusher.run_due(datetime(2026, 12, 21, 10))  # 超过 grace 后仍然投递已完成任务


def test_preparation_is_background_and_results_sent_in_order_once(tmp_path, monkeypatch):
    started, release = Event(), Event()
    image, file = tmp_path / "photo.png", tmp_path / "caption.txt"
    operations = []

    def runner(command, context, folder, **kwargs):
        started.set()
        assert release.wait(3)
        return CommandOutput("朋友圈文案", (image,), (file,))

    pusher = _pusher(tmp_path, monkeypatch, runner)
    pusher.send.side_effect = lambda target, text: operations.append(("text", target, text)) or ActionResult(True)
    pusher.send_file.side_effect = lambda target, path: operations.append(("file", target, path)) or ActionResult(True)
    try:
        pusher.run_due(datetime(2026, 12, 21, 9))
        assert started.wait(2)
        pusher.send.assert_not_called()  # 未准备完成，主循环已经返回
        release.set()
        _complete(pusher)
        assert [op[0] for op in operations] == ["text", "file", "file"]
        assert operations[0][2].endswith("\n\n朋友圈文案")
        assert [op[2] for op in operations[1:]] == [image, file]
        restarted = PersonalReminderPusher(pusher.send, pusher.config_path, pusher.state_path, send_file=pusher.send_file)
        restarted.run_due(datetime(2026, 12, 21, 9, 1))
        assert len(operations) == 3
    finally:
        release.set()
        pusher.close()


def test_failed_command_sends_failure_notice_without_images(tmp_path, monkeypatch):
    pusher = _pusher(tmp_path, monkeypatch, Mock(side_effect=ReminderCommandError("执行超时")))
    try:
        pusher.run_due(datetime(2026, 12, 21, 9))
        _complete(pusher)
        assert "子命令执行失败：执行超时" in pusher.send.call_args.args[1]
        pusher.send_file.assert_not_called()
        with sqlite3.connect(pusher.state_path) as conn:
            assert conn.execute("SELECT status FROM reminders").fetchone()[0] == "command_failed"
    finally:
        pusher.close()


@pytest.mark.parametrize("change", ["disabled", "target_changed", "task_disabled"])
def test_finished_task_does_not_send_after_configuration_cancels_it(tmp_path, monkeypatch, change):
    pusher = _pusher(tmp_path, monkeypatch, Mock(return_value=CommandOutput("已生成")))
    try:
        pusher.run_due(datetime(2026, 12, 21, 9))
        for pending in pusher._pending.values():
            pending.future.result(timeout=3)
        config = json.loads(pusher.config_path.read_text())
        if change == "disabled":
            config["enabled"] = False
        elif change == "target_changed":
            config["target"] = "另一个会话"
        else:
            config["reminders"][0]["enabled"] = False
        pusher.config_path.write_text(json.dumps(config))
        _complete(pusher)
        pusher.send.assert_not_called()
        pusher.send_file.assert_not_called()
    finally:
        pusher.close()


def test_partial_attachment_delivery_is_not_retried(tmp_path, monkeypatch):
    output = CommandOutput("文案", (Path("1.png"), Path("2.png"), Path("3.png")))
    pusher = _pusher(tmp_path, monkeypatch, Mock(return_value=output))
    pusher.send_file.side_effect = [ActionResult(True), ActionResult(False)]
    try:
        pusher.run_due(datetime(2026, 12, 21, 9))
        _complete(pusher)
        assert pusher.send_file.call_count == 2
        pusher.run_due(datetime(2026, 12, 21, 10))
        assert pusher.send_file.call_count == 2
        with sqlite3.connect(pusher.state_path) as conn:
            assert conn.execute("SELECT status FROM reminders").fetchone()[0] == "partial"
    finally:
        pusher.close()


@pytest.mark.parametrize("raw", [
    "command", {"args": []}, {"args": ["python"], "timeout_seconds": True},
    {"args": ["python"], "cwd": "/no-such-directory-reminder-test"},
])
def test_invalid_command_config_is_rejected(tmp_path, raw):
    with pytest.raises(ValueError):
        parse_command(raw, tmp_path)
