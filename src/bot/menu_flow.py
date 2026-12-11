"""JSON 配置驱动的菜单式响应状态机，支持 Python 命令注册与按返回值链式跳转。"""

from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, Callable

from src.models.base import ActionResult, ChatMessage, SenderType
from src.utils.chat_utils import _normalize_chat_name

_LOG = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MENU_CONFIG_PATH = _PROJECT_ROOT / "data" / "menu_config.json"

DEFAULT_SESSION_TTL_SECONDS = 180.0
DEFAULT_MAX_TRANSITIONS = 8
DEFAULT_EXIT_KEYWORDS = ("退出", "取消", "0")
DEFAULT_BACK_KEYWORDS = ("返回", "上一级")
DEFAULT_EXIT_REPLY = "已退出菜单。"
DEFAULT_BUSY_REPLY = "当前有正在进行的会话，请等待当前会话结束或回复「退出」后再试。"


class _SafeFormatDict(dict):
    """格式化模板时保留缺失占位符，不抛 KeyError。"""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _delivered(result: ActionResult) -> bool:
    return bool(result.success or result.skipped or (result.error or "").startswith("静默模式"))


def _stamp(message: ChatMessage) -> tuple[int, int]:
    return (message.create_time or 0, message.local_id or 0)


def _person(chat_name: str, message: ChatMessage) -> tuple[str, str]:
    chat = message.chatroom_id or _normalize_chat_name(chat_name)
    sender = message.sender_wxid or message.sender
    return (chat, sender)


def _clean_text(message: ChatMessage) -> str | None:
    if message.sender_type != SenderType.OTHER or message.message_type not in ("text", ""):
        return None
    body = re.sub(r"@[^\s\u2005]+", "", message.text or "")
    return body.strip()


@dataclass
class CommandResult:
    """Python 命令方法的标准返回值，用于决定回复与后续跳转。"""

    outcome: str = "ok"
    reply: str | None = None
    data: dict[str, Any] | None = None
    background: Callable[[], str] | None = None


@dataclass
class MenuContext:
    """传入 Python 命令方法的执行上下文。"""

    chat_name: str
    message: ChatMessage
    sender_key: tuple[str, str]
    node_id: str
    params: dict[str, Any]
    state: dict[str, Any]
    send_text: Callable[[str, str], ActionResult]
    send_image: Callable[[str, Path | str], ActionResult]
    send_file: Callable[[str, Path | str], ActionResult] | None = None


@dataclass(frozen=True)
class _PendingCommand:
    chat_name: str
    chatroom_id: str | None
    future: Future[str]


def _normalize_result(raw: Any) -> CommandResult:
    if isinstance(raw, CommandResult):
        return raw
    if isinstance(raw, bool):
        return CommandResult(outcome="true" if raw else "false")
    if isinstance(raw, str):
        return CommandResult(outcome=raw)
    if raw is None:
        return CommandResult(outcome="default")
    return CommandResult(outcome=str(raw))


class MenuHandlerRegistry:
    """显式白名单命令注册表：将 JSON 中的 handler 名称映射到 Python 方法。"""

    def __init__(self) -> None:
        self._handlers: dict[str, Callable[[MenuContext], Any]] = {}

    def register(self, name: str, func: Callable[[MenuContext], Any]) -> None:
        key = (name or "").strip()
        if not key:
            raise ValueError("命令名不能为空")
        if key in self._handlers:
            raise ValueError(f"命令已注册: {key}")
        self._handlers[key] = func

    def command(self, name: str) -> Callable[[Callable[[MenuContext], Any]], Callable[[MenuContext], Any]]:
        def decorator(func: Callable[[MenuContext], Any]) -> Callable[[MenuContext], Any]:
            self.register(name, func)
            return func

        return decorator

    def get(self, name: str) -> Callable[[MenuContext], Any] | None:
        return self._handlers.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._handlers.keys())


@dataclass(frozen=True)
class MenuSettings:
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS
    max_transitions: int = DEFAULT_MAX_TRANSITIONS
    exit_keywords: tuple[str, ...] = DEFAULT_EXIT_KEYWORDS
    back_keywords: tuple[str, ...] = DEFAULT_BACK_KEYWORDS
    exit_reply: str = DEFAULT_EXIT_REPLY
    busy_reply: str = DEFAULT_BUSY_REPLY


@dataclass(frozen=True)
class MenuConfigSnapshot:
    settings: MenuSettings
    triggers: dict[str, str]
    nodes: dict[str, dict[str, Any]]


class MenuConfig:
    """读取并按 mtime 热加载菜单 JSON 配置；格式错误时保留上次有效配置。"""

    def __init__(self, path: Path | str | None = None) -> None:
        if path is None:
            configured = os.environ.get("MENU_CONFIG_PATH", "").strip()
            if configured:
                resolved = Path(configured)
                if not resolved.is_absolute():
                    resolved = _PROJECT_ROOT / resolved
                self.path = resolved
            else:
                self.path = DEFAULT_MENU_CONFIG_PATH
        else:
            self.path = Path(path)
        self._mtime_ns: int = -1
        self._snapshot: MenuConfigSnapshot | None = None

    def snapshot(self) -> MenuConfigSnapshot | None:
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            if self._mtime_ns != -1:
                self._mtime_ns = -1
                self._snapshot = None
            return None
        if mtime_ns == self._mtime_ns:
            return self._snapshot
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            parsed = self._parse(raw)
            self._snapshot = parsed
            self._mtime_ns = mtime_ns
        except Exception as exc:
            _LOG.warning("[MenuConfig] 读取 %s 失败，保留上次有效配置: %s", self.path, exc)
            self._mtime_ns = mtime_ns
        return self._snapshot

    @staticmethod
    def _parse(raw: Any) -> MenuConfigSnapshot:
        if not isinstance(raw, dict):
            raise ValueError("顶层必须是 JSON 对象")
        triggers_raw = raw.get("triggers") or {}
        nodes_raw = raw.get("nodes") or {}
        settings_raw = raw.get("settings") or {}
        if not isinstance(triggers_raw, dict) or not isinstance(nodes_raw, dict) or not isinstance(settings_raw, dict):
            raise ValueError("triggers、nodes、settings 必须是 JSON 对象")

        ttl = float(settings_raw.get("session_ttl_seconds", DEFAULT_SESSION_TTL_SECONDS))
        max_trans = max(1, int(settings_raw.get("max_transitions", DEFAULT_MAX_TRANSITIONS)))
        exit_kw = tuple(str(k).strip() for k in settings_raw.get("exit_keywords", DEFAULT_EXIT_KEYWORDS) if str(k).strip())
        back_kw = tuple(str(k).strip() for k in settings_raw.get("back_keywords", DEFAULT_BACK_KEYWORDS) if str(k).strip())
        exit_reply = str(settings_raw.get("exit_reply", DEFAULT_EXIT_REPLY))
        busy_reply = str(settings_raw.get("busy_reply", DEFAULT_BUSY_REPLY))

        triggers = {str(k).strip(): str(v).strip() for k, v in triggers_raw.items() if str(k).strip() and str(v).strip()}
        nodes = {str(k).strip(): dict(v) for k, v in nodes_raw.items() if str(k).strip() and isinstance(v, dict)}
        return MenuConfigSnapshot(
            settings=MenuSettings(
                session_ttl_seconds=max(1.0, ttl),
                max_transitions=max_trans,
                exit_keywords=exit_kw,
                back_keywords=back_kw,
                exit_reply=exit_reply,
                busy_reply=busy_reply,
            ),
            triggers=triggers,
            nodes=nodes,
        )


@dataclass
class _Session:
    owner: tuple[str, str]
    node_id: str
    history: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    after: tuple[int, int] = (0, 0)
    expires_at: float = 0.0


def _render_menu(node: dict[str, Any], state: dict[str, Any]) -> str:
    if isinstance(node.get("text"), str) and node["text"].strip():
        return node["text"].format_map(_SafeFormatDict(state))
    lines: list[str] = []
    title = node.get("title")
    if isinstance(title, str) and title.strip():
        lines.append(title.format_map(_SafeFormatDict(state)))
    for item in node.get("items") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()
        label = str(item.get("label", "")).strip()
        if key and label:
            lines.append(f"{key}. {label}")
        elif label:
            lines.append(label)
    footer = node.get("footer")
    if isinstance(footer, str) and footer.strip():
        lines.append(footer.format_map(_SafeFormatDict(state)))
    return "\n".join(lines)


def _match_menu_item(node: dict[str, Any], body: str) -> dict[str, Any] | None:
    for item in node.get("items") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()
        if key and body == key:
            return item
        aliases = item.get("aliases") or []
        if any(body == str(alias).strip() for alias in aliases if str(alias).strip()):
            return item
    return None


class MenuFlow:
    """菜单状态机执行器：同一时刻仅允许一个活跃会话，结束后才可开启新会话。"""

    def __init__(
        self,
        config: MenuConfig,
        registry: MenuHandlerRegistry,
        send_text: Callable[[str, str], ActionResult],
        send_image: Callable[[str, Path | str], ActionResult],
        mark_replied: Callable[[str, ChatMessage, str], None],
        clock: Callable[[], float] = monotonic,
        send_file: Callable[[str, Path | str], ActionResult] | None = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.send_text = send_text
        self.send_image = send_image
        self.send_file = send_file or send_image
        self.mark_replied = mark_replied
        self._clock = clock
        self._active_session: _Session | None = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="menu-command")
        self._pending_command: _PendingCommand | None = None

    def poll(
        self, chat_name: str, chatroom_id: str | None, *, allowed: bool,
    ) -> bool:
        """Deliver a finished command in the originating conversation, on the Bot thread."""
        pending = self._pending_command
        if pending is None or not pending.future.done():
            return False
        origin = pending.chatroom_id or _normalize_chat_name(pending.chat_name)
        if (chatroom_id or _normalize_chat_name(chat_name)) != origin:
            return False
        if not allowed:
            self._pending_command = None
            return False
        try:
            reply = pending.future.result()
        except Exception:
            _LOG.exception("菜单后台命令执行失败")
            reply = "后台命令执行失败，请稍后再试。"
        if not self._deliver_text(pending.chat_name, reply):
            return False
        self._pending_command = None
        return True

    def _expire_if_needed(self, now: float) -> None:
        if self._active_session is not None and now > self._active_session.expires_at:
            self._active_session = None

    def handle(self, chat_name: str, messages: list[ChatMessage]) -> bool:
        snapshot = self.config.snapshot()
        if snapshot is None:
            return False

        now = self._clock()
        self._expire_if_needed(now)

        handled = False
        settings = snapshot.settings
        for message in sorted(messages, key=_stamp):
            body = _clean_text(message)
            if not body:
                continue
            key = _person(chat_name, message)
            stamp = _stamp(message)

            # 1) 入口触发词匹配：若已有未结束会话，则拒绝开启新会话并保持原会话不变
            trigger_target = snapshot.triggers.get(body)
            if trigger_target is not None:
                if self._pending_command is not None:
                    reply = "当前游戏任务还未结束，请等待结果。"
                    if not self._deliver_text(chat_name, reply):
                        return True
                    self.mark_replied(chat_name, message, reply)
                    handled = True
                    continue
                if self._active_session is not None:
                    if not self._deliver_text(chat_name, settings.busy_reply):
                        return True
                    self.mark_replied(chat_name, message, settings.busy_reply)
                    handled = True
                    continue
                session = _Session(
                    owner=key,
                    node_id=trigger_target,
                    after=stamp,
                    expires_at=now + settings.session_ttl_seconds,
                )
                self._active_session = session
                if not self._execute_from(chat_name, message, snapshot, trigger_target, session):
                    return True
                handled = True
                continue

            # 2) 当前活跃会话交互（仅匹配发起者本人在触发之后的消息）
            session = self._active_session
            if session is None or session.owner != key or stamp <= session.after:
                continue
            current_node = snapshot.nodes.get(session.node_id)
            if not isinstance(current_node, dict):
                continue
            current_type = str(current_node.get("type", "")).strip()
            if current_type not in ("menu", "input"):
                continue

            if body in settings.exit_keywords:
                self._active_session = None
                if not self._deliver_text(chat_name, settings.exit_reply):
                    return True
                self.mark_replied(chat_name, message, settings.exit_reply)
                handled = True
                continue

            if body in settings.back_keywords:
                if not session.history:
                    continue
                prev_id = session.history.pop()
                session.after = stamp
                session.expires_at = now + settings.session_ttl_seconds
                if not self._execute_from(chat_name, message, snapshot, prev_id, session):
                    return True
                handled = True
                continue

            if current_type == "input":
                pattern = current_node.get("pattern")
                if isinstance(pattern, str) and pattern.strip():
                    if re.fullmatch(pattern.strip(), body) is None:
                        invalid_reply = str(
                            current_node.get("invalid_reply") or "输入格式不正确，请重新输入或回复「退出」取消。"
                        )
                        session.after = stamp
                        session.expires_at = now + settings.session_ttl_seconds
                        if not self._deliver_text(chat_name, invalid_reply):
                            return True
                        self.mark_replied(chat_name, message, invalid_reply)
                        handled = True
                        continue
                field_name = str(current_node.get("field", "")).strip()
                if field_name:
                    session.state[field_name] = body
                next_id = str(current_node.get("next", "")).strip()
                if not next_id:
                    self._active_session = None
                    continue
                session.after = stamp
                session.expires_at = now + settings.session_ttl_seconds
                if not self._execute_from(chat_name, message, snapshot, next_id, session):
                    return True
                handled = True
                continue

            matched = _match_menu_item(current_node, body)
            if matched is None:
                continue
            next_id = str(matched.get("next", "")).strip()
            if not next_id:
                continue
            session.history.append(session.node_id)
            session.after = stamp
            session.expires_at = now + settings.session_ttl_seconds
            if not self._execute_from(chat_name, message, snapshot, next_id, session):
                return True
            handled = True
        return handled

    def _execute_from(
        self,
        chat_name: str,
        message: ChatMessage,
        snapshot: MenuConfigSnapshot,
        start_node_id: str,
        session: _Session,
    ) -> bool:
        replies: list[str] = []
        current_id: str | None = start_node_id
        max_steps = snapshot.settings.max_transitions

        for _ in range(max_steps):
            if not current_id:
                self._active_session = None
                break
            node = snapshot.nodes.get(current_id)
            if not isinstance(node, dict):
                _LOG.warning("[MenuFlow] 未找到节点配置: %s", current_id)
                self._active_session = None
                if not self._send_and_record(chat_name, "菜单配置异常，已结束本次会话。", replies):
                    return False
                break

            node_type = str(node.get("type", "")).strip()
            if node_type == "menu":
                text = _render_menu(node, session.state)
                if text and not self._send_and_record(chat_name, text, replies):
                    return False
                session.node_id = current_id
                self._active_session = session
                break

            if node_type == "input":
                raw_prompt = str(node.get("prompt", ""))
                prompt = raw_prompt.format_map(_SafeFormatDict(session.state)) if raw_prompt else ""
                if prompt and not self._send_and_record(chat_name, prompt, replies):
                    return False
                session.node_id = current_id
                self._active_session = session
                break

            if node_type == "reply":
                raw_text = str(node.get("text", ""))
                text = raw_text.format_map(_SafeFormatDict(session.state)) if raw_text else ""
                if text and not self._send_and_record(chat_name, text, replies):
                    return False
                next_id = node.get("next")
                if isinstance(next_id, str) and next_id.strip():
                    current_id = next_id.strip()
                    continue
                self._active_session = None
                break

            if node_type == "command":
                handler_name = str(node.get("handler", "")).strip()
                handler = self.registry.get(handler_name)
                if handler is None:
                    _LOG.warning("[MenuFlow] 命令未注册: %s (node=%s)", handler_name, current_id)
                    self._active_session = None
                    if not self._send_and_record(chat_name, f"命令未注册（{handler_name}），已结束本次会话。", replies):
                        return False
                    break

                params = dict(node.get("params") or {})
                ctx = MenuContext(
                    chat_name=chat_name,
                    message=message,
                    sender_key=session.owner,
                    node_id=current_id,
                    params=params,
                    state=session.state,
                    send_text=self.send_text,
                    send_image=self.send_image,
                    send_file=self.send_file,
                )
                try:
                    result = _normalize_result(handler(ctx))
                except Exception:
                    _LOG.exception("[MenuFlow] 命令执行失败: %s (node=%s)", handler_name, current_id)
                    self._active_session = None
                    if not self._send_and_record(chat_name, "命令执行失败，已结束本次会话。", replies):
                        return False
                    break

                if result.data:
                    session.state.update(result.data)
                if result.reply:
                    if not self._send_and_record(chat_name, result.reply, replies):
                        return False

                if result.background is not None:
                    self._pending_command = _PendingCommand(
                        chat_name, message.chatroom_id, self._worker.submit(result.background),
                    )
                    self._active_session = None
                    break

                on_return = node.get("on_return") or {}
                next_target = None
                if isinstance(on_return, dict):
                    if result.outcome in on_return:
                        next_target = on_return[result.outcome]
                    elif "*" in on_return:
                        next_target = on_return["*"]

                if isinstance(next_target, str) and next_target.strip():
                    current_id = next_target.strip()
                    continue
                if not node.get("keep_session"):
                    self._active_session = None
                break

            _LOG.warning("[MenuFlow] 不支持的节点类型: %s (node=%s)", node_type, current_id)
            self._active_session = None
            if not self._send_and_record(chat_name, "菜单配置异常，已结束本次会话。", replies):
                return False
            break
        else:
            _LOG.warning("[MenuFlow] 节点跳转次数超过上限 %d，中止会话 (node=%s)", max_steps, current_id)
            self._active_session = None
            if not self._send_and_record(chat_name, "命令跳转次数超限，已中止本次会话。", replies):
                return False

        self.mark_replied(chat_name, message, "\n".join(replies))
        return True

    def _send_and_record(self, chat_name: str, text: str, replies: list[str]) -> bool:
        if not self._deliver_text(chat_name, text):
            return False
        replies.append(text)
        return True

    def _deliver_text(self, chat_name: str, text: str) -> bool:
        return _delivered(self.send_text(chat_name, text))
