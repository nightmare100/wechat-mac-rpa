"""配置驱动的个人微信任务；支持纯文本提醒或后台子命令准备素材后推送。"""

import json
import logging
import re
import sqlite3
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from string import Formatter
from threading import Event
from typing import Callable
from zoneinfo import ZoneInfo

from src.models.base import ActionResult
from src.bot.reminder_commands import CommandOutput, ReminderCommand, ReminderCommandError, parse_command, run_command

_logger = logging.getLogger("src.personal_reminders")
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = PROJECT_ROOT / "data" / "personal_reminders.json"
STATE_PATH = PROJECT_ROOT / "data" / "personal_reminders.sqlite3"


@dataclass(frozen=True)
class Reminder:
    id: str
    time: str
    template: str
    variables: dict
    weekdays: frozenset[int] = frozenset()
    day: date | None = None
    start_date: date | None = None
    interval_days: int | None = None
    command: ReminderCommand | None = None


@dataclass
class _PendingCommand:
    future: Future
    text: str


@dataclass(frozen=True)
class ReminderConfig:
    enabled: bool = False
    target: str = ""
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("Asia/Tokyo"))
    grace_minutes: int = 10
    templates: dict = field(default_factory=dict)
    reminders: tuple[Reminder, ...] = ()


def _boolean(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} 必须为 true/false")
    return value


def _text(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须为非空文本")
    return value.strip()


def load_config(path: Path) -> ReminderConfig:
    """不存在或格式错误时停止提醒；配置错误由调用方记录。"""
    if not path.exists():
        return ReminderConfig()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("提醒配置必须为 JSON 对象")
    if not _boolean(data.get("enabled", False), "enabled"):
        return ReminderConfig()
    target = _text(data.get("target"), "target（自己的微信会话名）")
    zone = ZoneInfo(_text(data.get("timezone", "Asia/Tokyo"), "timezone"))
    grace = data.get("grace_minutes", 10)
    if type(grace) is not int or not 1 <= grace <= 120:
        raise ValueError("grace_minutes 必须为 1～120 的整数")
    templates = data.get("templates", {})
    if not isinstance(templates, dict):
        raise ValueError("templates 必须为模板名到文本的映射")
    for key, text in templates.items():
        _text(key, "模板名")
        _text(text, "模板正文")
        for _, name, spec, conversion in Formatter().parse(text):
            if name is not None and (not re.fullmatch(r"[A-Za-z_]\w*", name) or spec or conversion):
                raise ValueError("模板仅支持 {变量名}，不支持属性、索引或格式修饰")
    raw_items = data.get("reminders", [])
    if not isinstance(raw_items, list):
        raise ValueError("reminders 必须为列表")
    reminders = []
    seen = set()
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("每条提醒必须为对象")
        if not _boolean(item.get("enabled", True), "提醒 enabled"):
            continue
        reminder_id = _text(item.get("id"), "提醒 id")
        if reminder_id in seen:
            raise ValueError("提醒 id 不可重复")
        seen.add(reminder_id)
        at = _text(item.get("time"), "time")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at):
            raise ValueError("time 必须为 HH:MM")
        template = _text(item.get("template"), "template")
        if template not in templates:
            raise ValueError("提醒引用的模板不存在")
        variables = item.get("variables", {})
        if not isinstance(variables, dict) or any(
            not isinstance(k, str) or not isinstance(v, (str, int, float, bool))
            for k, v in variables.items()
        ):
            raise ValueError("variables 必须为简单文本或数字的映射")
        days = item.get("weekdays", [])
        if not isinstance(days, list) or any(type(d) is not int or not 1 <= d <= 7 for d in days):
            raise ValueError("weekdays 必须为 1～7 的列表，1=周一")
        day = date.fromisoformat(item["date"]) if item.get("date") else None
        if day and days:
            raise ValueError("单次日期提醒不能同时指定 weekdays")
        start_day = None
        interval = None
        if any(key in item for key in ("start_date", "start-date", "interval_days")):
            interval = item.get("interval_days")
            if type(interval) is not int or interval < 1:
                raise ValueError("interval_days 必须为正整数，并同时配置 start_date")
            if "start_date" in item and "start-date" in item and item["start_date"] != item["start-date"]:
                raise ValueError("start_date 与 start-date 不可设置不同的日期")
            start_day = date.fromisoformat(_text(item.get("start_date", item.get("start-date")), "start_date"))
            if day or days:
                raise ValueError("每 N 日提醒不能同时指定 date 或 weekdays")
        # 提前验证缺少变量，错误配置不会消耗发送记录。
        values = {**variables, "date": "2000-01-01", "time": at, "weekday": "周一"}
        try:
            templates[template].format_map(values)
        except KeyError as exc:
            raise ValueError(f"模板缺少变量 {exc.args[0]}") from None
        reminders.append(Reminder(
            reminder_id, at, template, dict(variables), frozenset(days), day, start_day, interval,
            parse_command(item.get("command"), PROJECT_ROOT),
        ))
    return ReminderConfig(True, target, zone, grace, dict(templates), tuple(reminders))


class PersonalReminderPusher:
    def __init__(
        self,
        send: Callable[[str, str], ActionResult],
        config_path: Path = CONFIG_PATH,
        state_path: Path = STATE_PATH,
        *,
        send_file: Callable[[str, Path], ActionResult] | None = None,
    ):
        self.send = send
        self.config_path = config_path
        self.state_path = state_path
        self.send_file = send_file
        self._executor: ThreadPoolExecutor | None = None
        self._command_stop = Event()
        self._pending: dict[tuple[str, str, str], _PendingCommand] = {}
        self.config = ReminderConfig()
        self._signature = object()
        self._reload()

    def _reload(self) -> None:
        try:
            stat = self.config_path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            signature = None
        except OSError:
            self.config = ReminderConfig()
            _logger.error("[PersonalReminder] 无法读取配置，暂停提醒")
            return
        if signature == self._signature:
            return
        self._signature = signature
        try:
            self.config = load_config(self.config_path)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.config = ReminderConfig()
            _logger.error("[PersonalReminder] 配置无效，暂停提醒：%s", exc)
        if self.config.enabled:
            _logger.info("[PersonalReminder] 已加载 %d 条提醒，时区 %s", len(self.config.reminders), self.config.timezone)

    def _connect(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.state_path, timeout=5)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS reminders ("
            "id TEXT, target TEXT, due_at TEXT, status TEXT, "
            "PRIMARY KEY (id, target, due_at))"
        )
        return conn

    def run_due(self, now: datetime | None = None) -> None:
        self._reload()
        self._poll_commands()
        config = self.config
        if not config.enabled:
            return
        now = now or datetime.now(config.timezone)
        now = now.replace(tzinfo=config.timezone) if now.tzinfo is None else now.astimezone(config.timezone)
        for reminder in config.reminders:
            hour, minute = map(int, reminder.time.split(":"))
            due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if due > now:
                due -= timedelta(days=1)
            if reminder.day and reminder.day != due.date():
                continue
            if reminder.weekdays and due.isoweekday() not in reminder.weekdays:
                continue
            if reminder.start_date is not None and reminder.interval_days is not None:
                elapsed = (due.date() - reminder.start_date).days
                if elapsed < 0 or elapsed % reminder.interval_days != 0:
                    continue
            if not due <= now <= due + timedelta(minutes=config.grace_minutes):
                continue
            values = {
                **reminder.variables, "date": due.date().isoformat(), "time": reminder.time,
                "weekday": "周" + "一二三四五六日"[due.isoweekday() - 1],
            }
            text = config.templates[reminder.template].format_map(values)
            if not text.strip():
                _logger.error("[PersonalReminder] %s 模板展开后为空，跳过", reminder.id)
                continue
            key = (reminder.id, config.target, due.isoformat())
            try:
                # 提交占位后才能发送。跨进程、重启和发送异常都不会再次提交同一提醒。
                conn = self._connect()
                try:
                    with conn:
                        claimed = conn.execute(
                            "INSERT OR IGNORE INTO reminders VALUES (?, ?, ?, 'claimed')", key,
                        ).rowcount
                    if not claimed:
                        continue
                    if reminder.command is not None:
                        if self._executor is None:
                            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reminder-command")
                        context = {"id": reminder.id, "due_at": due.isoformat(), "variables": values}
                        folder = self.state_path.parent / "personal_reminder_results" / uuid.uuid4().hex
                        future = self._executor.submit(
                            run_command, reminder.command, context, folder, cancel_event=self._command_stop,
                        )
                        self._pending[key] = _PendingCommand(future, text)
                        with conn:
                            conn.execute(
                                "UPDATE reminders SET status='preparing' WHERE id=? AND target=? AND due_at=?", key,
                            )
                        _logger.info("[PersonalReminder] %s 子命令已进入后台准备", reminder.id)
                        continue
                    try:
                        result = self.send(config.target, text)
                        status = "sent" if result.success else "uncertain" if result.awaiting_confirmation else "failed"
                    except Exception:
                        status = "failed"
                        _logger.exception("[PersonalReminder] %s 发送异常", reminder.id)
                    with conn:
                        conn.execute("UPDATE reminders SET status=? WHERE id=? AND target=? AND due_at=?", (status, *key))
                    if status == "sent":
                        _logger.info("[PersonalReminder] %s 已发送（%s）", reminder.id, reminder.time)
                    else:
                        _logger.error("[PersonalReminder] %s 发送未成功（%s），不自动重发", reminder.id, status)
                finally:
                    conn.close()
            except (OSError, sqlite3.Error):
                _logger.exception("[PersonalReminder] %s 发送记录不可用，停止本轮提醒", reminder.id)
                return

    def _deliver(self, target: str, text: str, output: CommandOutput) -> str:
        """文案和附件按顺序发送；中途失败后停止，已发部分不重发。"""
        delivered = 0
        try:
            result = self.send(target, text)
            if not result.success:
                return "uncertain" if result.awaiting_confirmation else "failed"
            delivered += 1
            for path in (*output.images, *output.files):
                if self.send_file is None:
                    return "partial"
                result = self.send_file(target, path)
                if not result.success:
                    return "uncertain" if result.awaiting_confirmation else "partial"
                delivered += 1
            return "sent"
        except Exception:
            _logger.exception("[PersonalReminder] 素材发送异常")
            return "partial" if delivered else "failed"

    def _poll_commands(self) -> None:
        for key, pending in list(self._pending.items()):
            if not pending.future.done():
                continue
            reminder_id, target, _ = key
            enabled_ids = {item.id for item in self.config.reminders}
            try:
                conn = self._connect()
                try:
                    if not self.config.enabled or self.config.target != target or reminder_id not in enabled_ids:
                        status = "cancelled"
                    else:
                        command_failed = False
                        try:
                            output = pending.future.result()
                        except Exception as exc:
                            detail = str(exc) if isinstance(exc, ReminderCommandError) else "素材准备异常"
                            output = CommandOutput(f"子命令执行失败：{detail}")
                            command_failed = True
                        text = pending.text + ("\n\n" + output.text if output.text else "")
                        status = self._deliver(target, text, output)
                        if command_failed and status == "sent":
                            status = "command_failed"
                    with conn:
                        conn.execute("UPDATE reminders SET status=? WHERE id=? AND target=? AND due_at=?", (status, *key))
                    self._pending.pop(key, None)
                    _logger.info("[PersonalReminder] %s 子命令结果处理完成（%s）", reminder_id, status)
                finally:
                    conn.close()
            except (OSError, sqlite3.Error):
                # 已开始发送后不能再次投递；数据库暂时不可写也保留原来的占位。
                self._pending.pop(key, None)
                _logger.exception("[PersonalReminder] %s 子命令发送记录不可用，不重复投递", reminder_id)

    def close(self) -> None:
        self._command_stop.set()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
