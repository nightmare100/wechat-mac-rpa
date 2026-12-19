"""提醒子命令：通过 stdin/stdout JSON 交换上下文和产物，不执行 shell 拼接。"""

import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from PIL import Image


class ReminderCommandError(ValueError):
    pass


@dataclass(frozen=True)
class ReminderCommand:
    args: tuple[str, ...]
    cwd: Path
    timeout_seconds: int = 300


@dataclass(frozen=True)
class CommandOutput:
    text: str = ""
    images: tuple[Path, ...] = ()
    files: tuple[Path, ...] = ()


def parse_command(raw, project_root: Path) -> ReminderCommand | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("command 必须为对象")
    args = raw.get("args")
    if not isinstance(args, list) or not args or any(not isinstance(a, str) or not a.strip() for a in args):
        raise ValueError("command.args 必须为非空命令参数列表")
    timeout = raw.get("timeout_seconds", 300)
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("command.timeout_seconds 必须为 1～3600 的整数")
    cwd = raw.get("cwd", str(project_root))
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("command.cwd 必须为目录")
    folder = Path(cwd).expanduser()
    if not folder.is_absolute():
        folder = project_root / folder
    if not folder.is_dir():
        raise ValueError("command.cwd 目录不存在")
    return ReminderCommand(tuple(args), folder.resolve(), timeout)


def run_command(
    command: ReminderCommand, context: dict, output_dir: Path, *, cancel_event: Event | None = None,
) -> CommandOutput:
    """在工作线程调用，只准备文件，不操作微信。产物副本保留在发送目录中。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    context = {**context, "output_dir": str(output_dir.resolve())}
    try:
        proc = subprocess.Popen(
            command.args, cwd=command.cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", shell=False, start_new_session=True,
        )
        deadline = time.monotonic() + command.timeout_seconds
        stdin = json.dumps(context, ensure_ascii=False)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise ReminderCommandError("任务已取消")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command.args, command.timeout_seconds)
                try:
                    stdout, _ = proc.communicate(stdin, timeout=min(1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    stdin = None
        except (subprocess.TimeoutExpired, ReminderCommandError, UnicodeError):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
    except subprocess.TimeoutExpired:
        raise ReminderCommandError(f"执行超时（{command.timeout_seconds} 秒）") from None
    except (OSError, UnicodeError):
        raise ReminderCommandError("无法启动命令或读取命令输出") from None
    if proc.returncode:
        raise ReminderCommandError(f"命令退出失败（退出码 {proc.returncode}）")
    try:
        data = json.loads(stdout)
    except ValueError:
        raise ReminderCommandError("命令未返回合法 JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("text", ""), str):
        raise ReminderCommandError("结果必须为包含 text/images/files 的 JSON 对象")
    if data.get("error"):
        raise ReminderCommandError("命令报告素材准备失败")
    attachments = {}
    delivery = output_dir / "delivery"
    delivery.mkdir(exist_ok=True)
    index = 0
    for kind in ("images", "files"):
        entries = data.get(kind, [])
        if not isinstance(entries, list) or any(not isinstance(p, str) or not p.strip() for p in entries):
            raise ReminderCommandError(f"{kind} 必须为本地文件路径列表")
        copied = []
        for raw in entries:
            source = Path(raw).expanduser()
            if not source.is_absolute():
                source = output_dir / source
            if not source.is_file():
                raise ReminderCommandError(f"{kind} 中有文件不存在，未发送任何素材")
            try:
                if kind == "images":
                    with Image.open(source) as image:
                        image.verify()
                index += 1
                target = delivery / f"{index:03d}_{source.name}"
                shutil.copy2(source, target)
            except (OSError, ValueError, Image.DecompressionBombError):
                raise ReminderCommandError(f"{kind} 中有文件无法读取，未发送任何素材") from None
            copied.append(target)
        attachments[kind] = tuple(copied)
    text = data.get("text", "").strip()
    if not text and not attachments["images"] and not attachments["files"]:
        raise ReminderCommandError("命令结果为空")
    return CommandOutput(text, attachments["images"], attachments["files"])
