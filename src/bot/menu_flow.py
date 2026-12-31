"""JSON 配置驱动的菜单式响应状态机，支持 Python 命令注册与按返回值链式跳转。"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock
from time import monotonic, time as wall_time
from typing import Any, Callable

from src.models.base import ActionResult, ChatMessage, SenderType
from src.utils.chat_utils import _normalize_chat_name

_LOG = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MENU_CONFIG_PATH = _PROJECT_ROOT / "data" / "menu_config.json"

DEFAULT_SESSION_TTL_SECONDS = 180.0
DEFAULT_MAX_TRANSITIONS = 8
DEFAULT_MAX_CONCURRENT_SESSIONS = 1
DEFAULT_EXIT_KEYWORDS = ("退出", "取消", "0")
DEFAULT_BACK_KEYWORDS = ("返回", "上一级")
DEFAULT_EXIT_REPLY = "已退出菜单。"
DEFAULT_BUSY_REPLY = "当前有正在进行的会话，请等待当前会话结束或回复「退出」后再试。"


class _SafeFormatDict(dict):
    """格式化模板时保留缺失占位符，不抛 KeyError。"""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _delivered(result: ActionResult) -> bool:
    return bool(
        result.success
        or result.skipped
        or result.awaiting_confirmation
        or (result.error or "").startswith("静默模式")
    )


def _stamp(message: ChatMessage) -> tuple[int, int]:
    return (message.create_time or 0, message.local_id or 0)


def _person(chat_name: str, message: ChatMessage) -> tuple[str, str]:
    chat = message.chatroom_id or _normalize_chat_name(chat_name)
    sender = message.sender_wxid or message.sender
    return (chat, sender)


def _address(nickname: str, text: str) -> str:
    name = " ".join(nickname.split())
    return f"@{name} {text}" if name else text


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
    background_stream: Callable[[Callable[[str], None], Event], str] | None = None
    cancel_keywords: tuple[str, ...] = ()
    cancel_reply: str = "已取消当前任务。"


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


@dataclass
class _PendingCommand:
    chat_name: str
    nickname: str
    future: Future[str]
    after: tuple[int, int] = (0, 0)
    outbox: deque[str] = field(default_factory=deque)
    outbox_lock: Lock = field(default_factory=Lock)
    cancel_event: Event | None = None
    cancel_keywords: tuple[str, ...] = ()
    cancel_reply: str = "已取消当前任务。"
    on_notify: Callable[[], None] | None = None

    def enqueue(self, text: str) -> None:
        if not text:
            return
        with self.outbox_lock:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return
            self.outbox.append(text)
        if self.on_notify is not None:
            self.on_notify()

    def has_outbox(self) -> bool:
        with self.outbox_lock:
            return bool(self.outbox)

    def pop_message(self) -> str | None:
        with self.outbox_lock:
            return self.outbox.popleft() if self.outbox else None

    def requeue_front(self, text: str) -> None:
        with self.outbox_lock:
            self.outbox.appendleft(text)

    def clear_outbox(self) -> None:
        with self.outbox_lock:
            self.outbox.clear()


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
    max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS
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
        max_concurrent = settings_raw.get("max_concurrent_sessions", DEFAULT_MAX_CONCURRENT_SESSIONS)
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent_sessions 必须是正整数")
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
                max_concurrent_sessions=max_concurrent,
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
    prompted_at: int = 0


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
    """Keep independent menu sessions and background commands by chat and sender."""

    def __init__(
        self,
        config: MenuConfig,
        registry: MenuHandlerRegistry,
        send_text: Callable[[str, str], ActionResult],
        send_image: Callable[[str, Path | str], ActionResult],
        mark_replied: Callable[[str, ChatMessage, str], None],
        clock: Callable[[], float] = monotonic,
        send_file: Callable[[str, Path | str], ActionResult] | None = None,
        wall_clock: Callable[[], float] = wall_time,
    ) -> None:
        self.config = config
        self.registry = registry
        self.send_text = send_text
        self.send_image = send_image
        self.send_file = send_file or send_image
        self.mark_replied = mark_replied
        self._clock = clock
        self._wall_clock = wall_clock
        self._sessions: dict[tuple[str, str], _Session] = {}
        self._pending_commands: dict[tuple[str, str], _PendingCommand] = {}
        self._outbound_event = Event()
        self._worker: ThreadPoolExecutor | None = None
        self._worker_limit = 0

    def _submit(self, work: Callable[[], str], limit: int) -> Future[str]:
        if self._worker is None or self._worker_limit != limit:
            if self._worker is not None:
                self._worker.shutdown(wait=False)
            self._worker = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="menu-command")
            self._worker_limit = limit
        return self._worker.submit(work)

    def has_pending_outbound(self) -> bool:
        return any(
            pending.has_outbox() or (pending.future is not None and pending.future.done())
            for pending in list(self._pending_commands.values())
        )

    def wait_for_outbound(self, timeout: float) -> bool:
        """Sleep up to timeout seconds, waking immediately when a background command has output."""
        if self.has_pending_outbound():
            self._outbound_event.clear()
            return True
        if timeout <= 0:
            return False
        triggered = self._outbound_event.wait(timeout)
        if triggered:
            self._outbound_event.clear()
        return self.has_pending_outbound()

    def _poll_entry(self, key: tuple[str, str], pending: _PendingCommand, *, allowed: bool) -> bool:
        delivered = False
        if not allowed:
            if pending.cancel_event is not None:
                pending.cancel_event.set()
            pending.clear_outbox()
            if pending.future is not None and pending.future.done():
                self._pending_commands.pop(key, None)
            return False
        while True:
            update = pending.pop_message()
            if update is None:
                break
            if self._deliver_text(pending.chat_name, _address(pending.nickname, update)):
                delivered = True
            else:
                pending.requeue_front(update)
                break
        if pending.future is None or not pending.future.done():
            return delivered
        try:
            reply = pending.future.result()
        except Exception:
            _LOG.exception("菜单后台命令执行失败")
            reply = "后台命令执行失败，请稍后再试。"
        if not reply:
            self._pending_commands.pop(key, None)
            return delivered
        if self._deliver_text(pending.chat_name, _address(pending.nickname, reply)):
            self._pending_commands.pop(key, None)
            delivered = True
        return delivered

    def poll(
        self, chat_name: str, chatroom_id: str | None, *, allowed: bool,
    ) -> bool:
        """Deliver queued progress updates and finished commands for one chat on the Bot thread."""
        origin = chatroom_id or _normalize_chat_name(chat_name)
        delivered = False
        for key, pending in list(self._pending_commands.items()):
            if key[0] != origin:
                continue
            if self._poll_entry(key, pending, allowed=allowed):
                delivered = True
        return delivered

    def poll_all(self, is_allowed: Callable[[str], bool]) -> bool:
        """Deliver queued progress updates and finished commands for all chats on the Bot thread."""
        delivered = False
        for key, pending in list(self._pending_commands.items()):
            if not (pending.has_outbox() or (pending.future is not None and pending.future.done())):
                continue
            if self._poll_entry(key, pending, allowed=bool(is_allowed(pending.chat_name))):
                delivered = True
        return delivered

    def shutdown(self) -> None:
        """Cancel all active cancellable background watchers and release worker threads."""
        for pending in list(self._pending_commands.values()):
            if pending.cancel_event is not None:
                pending.cancel_event.set()
            pending.clear_outbox()
        self._outbound_event.set()
        if self._worker is not None:
            self._worker.shutdown(wait=False)
            self._worker = None
            self._worker_limit = 0

    def _expire_if_needed(self, now: float) -> None:
        expired = [key for key, session in self._sessions.items() if now > session.expires_at]
        for key in expired:
            del self._sessions[key]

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

            trigger_target = snapshot.triggers.get(body)
            if trigger_target is not None:
                reply = None
                if key in self._pending_commands:
                    reply = "当前游戏任务还未结束，请等待结果。"
                elif key in self._sessions or (
                    len(self._sessions) + len(self._pending_commands) >= settings.max_concurrent_sessions
                ):
                    reply = settings.busy_reply
                if reply is not None:
                    addressed = _address(message.sender, reply)
                    if not self._deliver_text(chat_name, addressed):
                        return True
                    self.mark_replied(chat_name, message, addressed)
                    handled = True
                    continue
                session = _Session(
                    owner=key,
                    node_id=trigger_target,
                    after=stamp,
                    expires_at=now + settings.session_ttl_seconds,
                )
                self._sessions[key] = session
                if not self._execute_from(chat_name, message, snapshot, trigger_target, session):
                    self._sessions.pop(key, None)
                    return True
                handled = True
                continue

            # 1.5) 允许取消正在运行的可取消后台监听任务（仅响应启动之后的新消息）
            pending = self._pending_commands.get(key)
            if (
                pending is not None
                and pending.cancel_event is not None
                and stamp > pending.after
                and body in pending.cancel_keywords
            ):
                pending.cancel_event.set()
                pending.clear_outbox()
                reply = _address(message.sender, pending.cancel_reply)
                if not self._deliver_text(chat_name, reply):
                    return True
                self._pending_commands.pop(key, None)
                self.mark_replied(chat_name, message, reply)
                handled = True
                continue

            # 2) 当前活跃会话交互（仅匹配发起者本人在触发之后的消息）
            session = self._sessions.get(key)
            if session is None or stamp <= session.after:
                continue
            if (
                session.prompted_at > 0
                and message.create_time is not None
                and message.create_time >= 1_000_000_000
                and message.create_time < session.prompted_at
            ):
                session.after = max(session.after, stamp)
                self.mark_replied(chat_name, message, "")
                handled = True
                continue
            current_node = snapshot.nodes.get(session.node_id)
            if not isinstance(current_node, dict):
                continue
            current_type = str(current_node.get("type", "")).strip()
            if current_type not in ("menu", "input"):
                continue

            if body in settings.exit_keywords:
                reply = _address(message.sender, settings.exit_reply)
                if not self._deliver_text(chat_name, reply):
                    return True
                self._sessions.pop(key, None)
                self.mark_replied(chat_name, message, reply)
                handled = True
                continue

            if body in settings.back_keywords:
                if not session.history:
                    continue
                saved = (
                    session.node_id, list(session.history), dict(session.state),
                    session.after, session.expires_at, session.prompted_at,
                )
                prev_id = session.history.pop()
                session.after = stamp
                session.expires_at = now + settings.session_ttl_seconds
                if not self._execute_from(chat_name, message, snapshot, prev_id, session):
                    (
                        session.node_id, session.history, session.state,
                        session.after, session.expires_at, session.prompted_at,
                    ) = saved
                    self._sessions[key] = session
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
                        invalid_reply = _address(message.sender, invalid_reply)
                        if not self._deliver_text(chat_name, invalid_reply):
                            return True
                        session.after = stamp
                        session.expires_at = now + settings.session_ttl_seconds
                        session.prompted_at = int(self._wall_clock())
                        self.mark_replied(chat_name, message, invalid_reply)
                        handled = True
                        continue
                saved = (
                    session.node_id, list(session.history), dict(session.state),
                    session.after, session.expires_at, session.prompted_at,
                )
                field_name = str(current_node.get("field", "")).strip()
                if field_name:
                    session.state[field_name] = body
                next_id = str(current_node.get("next", "")).strip()
                if not next_id:
                    del self._sessions[key]
                    continue
                session.after = stamp
                session.expires_at = now + settings.session_ttl_seconds
                if not self._execute_from(chat_name, message, snapshot, next_id, session):
                    (
                        session.node_id, session.history, session.state,
                        session.after, session.expires_at, session.prompted_at,
                    ) = saved
                    self._sessions[key] = session
                    return True
                handled = True
                continue

            matched = _match_menu_item(current_node, body)
            if matched is None:
                continue
            next_id = str(matched.get("next", "")).strip()
            if not next_id:
                continue
            saved = (
                session.node_id, list(session.history), dict(session.state),
                session.after, session.expires_at, session.prompted_at,
            )
            session.history.append(session.node_id)
            session.after = stamp
            session.expires_at = now + settings.session_ttl_seconds
            if not self._execute_from(chat_name, message, snapshot, next_id, session):
                (
                    session.node_id, session.history, session.state,
                    session.after, session.expires_at, session.prompted_at,
                ) = saved
                self._sessions[key] = session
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
                self._sessions.pop(session.owner, None)
                break
            node = snapshot.nodes.get(current_id)
            if not isinstance(node, dict):
                _LOG.warning("[MenuFlow] 未找到节点配置: %s", current_id)
                self._sessions.pop(session.owner, None)
                if not self._send_and_record(chat_name, message.sender, "菜单配置异常，已结束本次会话。", replies):
                    return False
                break

            node_type = str(node.get("type", "")).strip()
            if node_type == "menu":
                text = _render_menu(node, session.state)
                if text and not self._send_and_record(chat_name, message.sender, text, replies):
                    return False
                session.node_id = current_id
                session.prompted_at = int(self._wall_clock())
                break

            if node_type == "input":
                raw_prompt = str(node.get("prompt", ""))
                prompt = raw_prompt.format_map(_SafeFormatDict(session.state)) if raw_prompt else ""
                if prompt and not self._send_and_record(chat_name, message.sender, prompt, replies):
                    return False
                session.node_id = current_id
                session.prompted_at = int(self._wall_clock())
                break

            if node_type == "reply":
                raw_text = str(node.get("text", ""))
                text = raw_text.format_map(_SafeFormatDict(session.state)) if raw_text else ""
                if text and not self._send_and_record(chat_name, message.sender, text, replies):
                    return False
                next_id = node.get("next")
                if isinstance(next_id, str) and next_id.strip():
                    current_id = next_id.strip()
                    continue
                self._sessions.pop(session.owner, None)
                break

            if node_type == "command":
                handler_name = str(node.get("handler", "")).strip()
                handler = self.registry.get(handler_name)
                if handler is None:
                    _LOG.warning("[MenuFlow] 命令未注册: %s (node=%s)", handler_name, current_id)
                    self._sessions.pop(session.owner, None)
                    if not self._send_and_record(chat_name, message.sender, f"命令未注册（{handler_name}），已结束本次会话。", replies):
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
                    self._sessions.pop(session.owner, None)
                    if not self._send_and_record(chat_name, message.sender, "命令执行失败，已结束本次会话。", replies):
                        return False
                    break

                if result.data:
                    session.state.update(result.data)
                if result.reply:
                    if not self._send_and_record(chat_name, message.sender, result.reply, replies):
                        return False

                if result.background_stream is not None:
                    cancel_event = Event()
                    pending = _PendingCommand(
                        chat_name=chat_name,
                        nickname=message.sender,
                        future=None,  # type: ignore[arg-type]
                        after=_stamp(message),
                        cancel_event=cancel_event,
                        cancel_keywords=result.cancel_keywords or settings.exit_keywords,
                        cancel_reply=result.cancel_reply,
                        on_notify=self._outbound_event.set,
                    )
                    stream_fn = result.background_stream
                    fut = self._submit(
                        lambda: stream_fn(pending.enqueue, cancel_event),
                        snapshot.settings.max_concurrent_sessions,
                    )
                    pending.future = fut
                    self._pending_commands[session.owner] = pending
                    fut.add_done_callback(lambda _: self._outbound_event.set())
                    self._sessions.pop(session.owner, None)
                    break

                if result.background is not None:
                    fut = self._submit(result.background, snapshot.settings.max_concurrent_sessions)
                    self._pending_commands[session.owner] = _PendingCommand(
                        chat_name, message.sender, fut,
                        on_notify=self._outbound_event.set,
                    )
                    fut.add_done_callback(lambda _: self._outbound_event.set())
                    self._sessions.pop(session.owner, None)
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
                    self._sessions.pop(session.owner, None)
                break

            _LOG.warning("[MenuFlow] 不支持的节点类型: %s (node=%s)", node_type, current_id)
            self._sessions.pop(session.owner, None)
            if not self._send_and_record(chat_name, message.sender, "菜单配置异常，已结束本次会话。", replies):
                return False
            break
        else:
            _LOG.warning("[MenuFlow] 节点跳转次数超过上限 %d，中止会话 (node=%s)", max_steps, current_id)
            self._sessions.pop(session.owner, None)
            if not self._send_and_record(chat_name, message.sender, "命令跳转次数超限，已中止本次会话。", replies):
                return False

        self.mark_replied(chat_name, message, "\n".join(replies))
        return True

    def _send_and_record(self, chat_name: str, nickname: str, text: str, replies: list[str]) -> bool:
        text = _address(nickname, text)
        if not self._deliver_text(chat_name, text):
            return False
        replies.append(text)
        return True

    def _deliver_text(self, chat_name: str, text: str) -> bool:
        return _delivered(self.send_text(chat_name, text))
