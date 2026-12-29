#!/usr/bin/env python3
"""L5 Bot Orchestrator - 主循环编排"""

import logging as _logging
import os
import random
import re
import time
import unicodedata
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from threading import RLock
from typing import Callable, Optional

from src.action.chat_list_clicker import ChatListClicker
from src.action.chat_opener import ChatOpener, title_matches
from src.action.login_recovery import LoginRecoveryStatus, WeChatLoginHandler
from src.action.message_sender import WeChatMessageSender
from src.bot.fixed_flow import FixedFlow
from src.bot.scheduled_push import ScheduledPusher, load_mood_styles, load_rate_jitter
from src.bot.personal_reminders import PersonalReminderPusher
from src.utils.time_window import in_sleep_window, parse_sleep_hours
from src.capture.window_capture import WeChatNotReadyError
from src.logging.bot_logger import BotLogger, get_logger
from src.memory import MemoryEngine
from src.models.base import ActionResult, ChatMessage, PerceptionResult, SenderType, TextSendReceipt
from src.perception.vision_pipeline import VisionPipeline
from src.perception.tracememo_pipeline import TraceMemoError
from src.reply.generator import ReplyGenerator, _UNKNOWN_SENDERS, _get_judge_worker, _sender_key
from src.reply.policy import ReplyPolicy
from src.reply.voice_policy import VoiceDecision, VoiceReplyPolicy, load_voice_reply_config
from src.session.global_store import GlobalStore
from src.tools import get_registry, register_builtin_tools
from src.utils.chat_utils import _is_group_chat_name, _normalize_chat_name
from src.utils.debug_logger import DebugLogger
from src.utils.identity import is_at_bot, is_buddy, mentions_bot

SLEEP_CHECK_SECONDS = 30  # 休眠中多久检查一次是否到点醒来
WAKE_BACKLOG_SECONDS = 1800  # 醒来后多长时间内，聊天第一次看到的未回复消息算夜里积压
ONLINE_SILENCE_MINUTES = (20, 30)  # 答应朧月上线后静默多少分钟（随机）
BURST_QUIET_SECONDS = 10  # 群里没 @ 我的消息：最新一条出现后这么久没新消息再回，把连发的几条合并成一次回复
BURST_MAX_WAIT_SECONDS = 90  # 最早一条出现后最多等这么久，一直有人说话也照回
GENERATION_BACKOFF_SECONDS = (15.0, 30.0, 60.0, 120.0)


_REPLY_CANCELLATION_RE = re.compile(
    r"(?:(?:算了|收到|没事了)[\s，,。]+)?(?:请\s*)?"
    r"(?P<reference>(?:刚才|刚刚|前面|上面|这次|这|那)(?:的)?(?:那|这)?(?:条|个|件)?"
    r"(?:问题|消息|事)?[\s，,、]*)?"
    r"(?P<all>都|全部)?"
    r"(?:(?:先)?(?:不用|不必|不需要|别|不要|请勿)(?P<again>再)?(?:回复|回|补发)"
    r"(?P<object>我|这条|那条)?|(?:取消|(?P<stop>停止))(?:补发|回复))"
    r"(?:了|啦|哈|哦|呀|吧)?[\s，,。.!！~～]*"
)


@dataclass(frozen=True)
class _PendingReplyText:
    text: str
    source: ChatMessage
    chime_in: bool
    receipt: TextSendReceipt | None = None


@dataclass
class _GroupReplyRetry:
    pending: list[_PendingReplyText]
    delivered: dict[int, list[str]]


def _visible_text_matches(expected: str, observed: str) -> bool:
    exp_compact = "".join(expected.split())
    obs_compact = "".join(observed.split())
    if not exp_compact or not obs_compact:
        return False
    if exp_compact == obs_compact:
        return True
    exp_norm = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", expected).lower())
    obs_norm = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", observed).lower())
    if not exp_norm or not obs_norm:
        return False
    if exp_norm == obs_norm:
        return True
    if len(exp_norm) >= 8 and len(obs_norm) >= 8:
        lo, hi = (len(exp_norm), len(obs_norm)) if len(exp_norm) <= len(obs_norm) else (len(obs_norm), len(exp_norm))
        if lo / hi >= 0.80 and SequenceMatcher(None, exp_norm, obs_norm, autojunk=False).ratio() >= 0.85:
            return True
    return False


def _raw_with_thinking(raw_response: str, thinking: str) -> str:
    """将思考过程合并到 raw_response 前，前端可以直接展示。"""
    if not thinking:
        return raw_response
    return f"[思考过程]\n{thinking}\n\n[回复]\n{raw_response}"


def _reply_cancellation_scope(text: str) -> Optional[str]:
    text = (text or "").strip()
    if text.startswith("@"):
        names = {os.environ.get(key, "").strip() for key in ("BOT_NAME", "BOT_AT_KEYWORD")}
        alternatives = "|".join(re.escape(name) for name in sorted(names - {""}, key=len, reverse=True))
        mention = re.match(rf"^@(?:{alternatives})[\s，,：:]+", text) if alternatives else None
        if not mention:
            return None
        text = text[mention.end():]
    match = _REPLY_CANCELLATION_RE.fullmatch(text)
    if not match:
        return None
    if match.group("reference") or match.group("object") in {"这条", "那条"}:
        return "latest"
    if match.group("all") or match.group("again") or match.group("stop"):
        return "all"
    return "latest"


def _cancellation_matches_quote(cancellation: ChatMessage, source: ChatMessage) -> bool:
    quote = " ".join((cancellation.quoted_text or "").split())
    if not quote:
        return True
    text = " ".join((source.text or "").split())
    if not text:
        return False
    if quote == text:
        return True
    match = re.match(r"^([^:：]+)[:：]\s*(.*)$", quote)
    return bool(match and match.group(1).strip() == source.sender and match.group(2) == text)


def _try_create_openclaw_client():
    """尝试创建 OpenClaw 客户端，失败时返回 None（退化为单模型模式）"""
    try:
        from src.llm.openclaw_client import OpenClawClient
        return OpenClawClient.from_openclaw_config()
    except Exception as e:
        _logging.warning("[bot] OpenClaw 客户端创建失败，退化为单模型模式: %s", e)
        return None


class WeChatBot:
    def _fixed_flow_addressed(self, chat_name, message, history):
        from src.reply.generator import _quotes_self
        if _quotes_self(message, history):
            return True
        followup = getattr(self.generator, "followup", None)
        allows = getattr(followup, "allows_keyword", None)
        return callable(allows) and allows(chat_name, message, history) is True

    def _handle_fixed_flow(self, chat_name, messages, tick_id):
        state = self.global_store.chats.get(chat_name)
        history = getattr(state, "messages", [])
        if not isinstance(history, list):
            history = []
        matched = [(msg, self.fixed_flow.match(
            msg, addressed=self._fixed_flow_addressed(chat_name, msg, history),
        )) for msg in messages]
        matched = [(msg, keyword) for msg, keyword in matched if keyword is not None]
        receipts = self._fixed_flow_receipts
        previous = receipts.get(chat_name)
        if previous is not None and not any(msg is previous[0] for msg, _ in matched):
            receipts.pop(chat_name, None)
            previous = None
        if not matched:
            return False
        for msg, keyword in matched:
            now = time.monotonic()
            recent = getattr(self, "_fixed_flow_recent", {})
            # 同群同关键词共享窗口；只从攻略真实发送成功时开始计时。
            recent = {key: sent_at for key, sent_at in recent.items() if now - sent_at < 300}
            self._fixed_flow_recent = recent
            repeat_key = (getattr(msg, "chatroom_id", None) or _normalize_chat_name(chat_name), keyword)
            is_repeat = repeat_key in recent
            reply = ("回复过啦，请看上面的消息" if is_repeat
                     else self.fixed_flow.reply(msg, keyword))
            self.logger.info("[FixedFlow] chat=%s keyword=%s", chat_name, keyword)
            receipt = None
            if previous is not None and msg is previous[0]:
                receipts.pop(chat_name, None)
                if previous[1].text == reply:
                    receipt = previous[1]
            result = self._send_text(chat_name, reply, receipt=receipt) if receipt else self._send_text(chat_name, reply)
            self.logger.log_send(tick_id, success=result.success, text=reply, error=result.error)
            self.debug_logger.log_action("fixed_flow", action_input=keyword,
                                         success=result.success, error=result.error or "")
            if not result.success and not result.skipped:
                if result.text_receipt is not None:
                    receipts[chat_name] = (msg, result.text_receipt)
                break  # 发送失败不标记，不回落模型，下一轮重试。
            self.global_store.mark_replied(chat_name, msg, reply if result.success else "")
            if result.success:
                followup = getattr(self.generator, "followup", None)
                if followup is not None:
                    followup.record(chat_name, [msg], [reply], history=history, sent_at=getattr(result, "sent_at", None))
                # 空结果或失败提示不算发过攻略；提醒本身也不延长窗口。
                if not is_repeat and any(url in reply for url in (
                    "https://archero2hub.com/", "https://archero.wiki/",
                )):
                    recent[repeat_key] = time.monotonic()
                state = self.global_store.chats.get(chat_name)
                if state is not None:
                    state.pending_self_messages.append(ChatMessage(
                        text=reply, sender="自己", sender_type=SenderType.SELF,
                        chat_name=chat_name, replied=True, reply_text=reply,
                        reply_time=time.time(), message_type="text",
                    ))
        return True

    def _treasure_map_global_enabled(self) -> bool:
        return os.environ.get("ENABLE_TREASURE_MAP", "0").strip().lower() in ("1", "true", "yes", "on")

    def _menu_flow_global_enabled(self) -> bool:
        return os.environ.get("ENABLE_MENU_FLOW", "0").strip().lower() in ("1", "true", "yes", "on")

    def _guild_excel_global_enabled(self) -> bool:
        return os.environ.get("ENABLE_GUILD_MONSTER_EXCEL", "0").strip() == "1"

    def _relationship_evaluator_global_enabled(self) -> bool:
        return os.environ.get("ENABLE_RELATIONSHIP_EVALUATOR", "1").strip().lower() in ("1", "true", "yes", "on")

    def _group_feature_enabled(self, chat_name: str, key: str, default: bool) -> bool:
        cfg = getattr(self, "group_config", None)
        if cfg is None or not chat_name:
            return default
        return cfg.is_enabled(chat_name, key, default=default)

    def _build_treasure_flow(self):
        global_enabled = self._treasure_map_global_enabled()
        cfg = getattr(self, "group_config", None)
        enabled = cfg.any_group_enabled("treasure_map", global_enabled) if cfg is not None else global_enabled
        if not enabled:
            return None
        from src.bot.treasure_flow import TreasureFlow
        from src.treasure_map.service import NewVersionTreasureService

        return TreasureFlow(
            NewVersionTreasureService(),
            self._fetch_treasure_image,
            self._send_text,
            self._send_image,
            self.global_store.mark_replied,
        )

    _TREASURE_MIN_SHORT_EDGE = 400
    _TREASURE_MIN_LONG_EDGE = 500
    _TREASURE_RETRY_WAITS = (2.0, 3.0, 5.0)

    def _focus_chat_for_media(self, chat_name: str) -> bool:
        """TraceMemo 模式下切微信窗口到目标群，触发微信客户端下载原图。"""
        if getattr(self.perception, "source_name", None) != "tracememo" or not chat_name:
            return False
        sender = getattr(self, "sender", None)
        if sender is not None and sender.silent_mode and not sender.in_silent_whitelist(chat_name):
            return False
        lock = getattr(self, "_window_lock", None)
        ctx = lock if lock is not None else nullcontext()
        try:
            with ctx:
                opener = ChatOpener(self.perception)
                if opener.is_current(chat_name):
                    return True
                opened = opener.open(chat_name)
                if hasattr(self, "logger"):
                    self.logger.info(
                        "[Media] 切换微信窗口到「%s」以触发原图下载: %s",
                        chat_name,
                        "成功" if opened else "失败",
                    )
                return opened
        except Exception as exc:
            if hasattr(self, "logger"):
                self.logger.warning("[Media] 切换微信窗口到「%s」失败: %s", chat_name, exc)
            return False

    @classmethod
    def _is_treasure_thumbnail(cls, data: bytes) -> tuple[bool, tuple[int, int] | None]:
        from io import BytesIO
        from PIL import Image

        try:
            with Image.open(BytesIO(data)) as img:
                width, height = img.size
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return False, None
        short_edge, long_edge = min(width, height), max(width, height)
        return (short_edge < cls._TREASURE_MIN_SHORT_EDGE or long_edge < cls._TREASURE_MIN_LONG_EDGE), (width, height)

    def _refresh_treasure_message(self, message: ChatMessage) -> ChatMessage:
        recent_fn = getattr(self.perception, "recent_group_messages", None)
        if not callable(recent_fn) or not message.chatroom_id:
            return message
        start_time = max(0, (message.create_time or 0) - 60)
        try:
            refreshed = recent_fn(message.chatroom_id, start_time)
        except Exception:
            return message
        for candidate in refreshed:
            if message.server_id not in (None, "", "0") and candidate.server_id == message.server_id:
                return candidate
            if message.local_id is not None and candidate.local_id == message.local_id:
                return candidate
        return message

    def _fetch_treasure_image(self, message: ChatMessage):
        from src.treasure_map.models import LowResolutionImageError

        client = getattr(self.perception, "client", None)
        if client is None or not hasattr(client, "read_bytes"):
            return None
        if not message.media_url and not message.chatroom_id:
            return None

        current = message
        data = None
        last_size: tuple[int, int] | None = None
        last_reason = ""
        waits = self._TREASURE_RETRY_WAITS
        for attempt in range(len(waits) + 1):
            if attempt > 0:
                self._focus_chat_for_media(current.chat_name or message.chat_name)
                wait_seconds = waits[attempt - 1]
                if hasattr(self, "logger"):
                    self.logger.info(
                        "[Treasure] %s，等待 %.0f 秒后重试拉取原图（第 %d/%d 次）",
                        last_reason,
                        wait_seconds,
                        attempt,
                        len(waits),
                    )
                time.sleep(wait_seconds)
                current = self._refresh_treasure_message(message)
            if not current.media_url:
                data = None
                last_reason = "图片尚未写入 TraceMemo"
                continue
            try:
                data = client.read_bytes(current.media_url)
            except TraceMemoError as exc:
                data = None
                last_reason = f"读取图片失败 ({exc})"
                continue
            if not data:
                data = None
                last_reason = "读取到空图片"
                continue
            is_thumb, last_size = self._is_treasure_thumbnail(data)
            if not is_thumb:
                break
            last_reason = f"检测到缩略图 ({last_size[0]}x{last_size[1]})" if last_size else "检测到缩略图"
        else:
            if data is None:
                if hasattr(self, "logger"):
                    self.logger.warning("[Treasure] 重试后仍无法读取图片（%s）", last_reason)
                return None
            if hasattr(self, "logger"):
                self.logger.warning(
                    "[Treasure] 重试后仍为缩略图 (%s)，停止处理",
                    f"{last_size[0]}x{last_size[1]}" if last_size else "unknown",
                )
            raise LowResolutionImageError("当前只读到缩略图，请稍等几秒或发送原图后重试")

        suffix = ".png"
        if data.startswith(b"\xff\xd8"):
            suffix = ".jpg"
        elif data.startswith(b"RIFF") and b"WEBP" in data[:16]:
            suffix = ".webp"
        folder = Path(__file__).resolve().parents[2] / "data" / "treasure_map" / "inbox"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{current.server_id or current.local_id or 'image'}{suffix}"
        target.write_bytes(data)
        return target

    def _send_image(self, chat_name: str, image_path) -> ActionResult:
        return self._send_file_to_chat(chat_name, image_path)

    def _send_file_to_chat(self, chat_name: str, file_path) -> ActionResult:
        with self._window_lock:
            if not self._prepare_send_target(chat_name):
                return ActionResult(success=False, error="无法打开或校验目标聊天")
            return self.sender.send_file(str(file_path), chat_name=chat_name)

    def _handle_treasure_flow(self, chat_name, messages, tick_id):
        flow = getattr(self, "treasure_flow", None)
        if flow is None:
            return False
        if not self._group_feature_enabled(chat_name, "treasure_map", self._treasure_map_global_enabled()):
            return False
        handled = flow.handle(chat_name, messages)
        if handled:
            self.logger.info("[Treasure] chat=%s", chat_name)
        return handled

    def _build_menu_flow(self):
        global_enabled = self._menu_flow_global_enabled()
        cfg = getattr(self, "group_config", None)
        enabled = cfg.any_group_enabled("menu_flow", global_enabled) if cfg is not None else global_enabled
        if not enabled:
            return None
        from src.bot.menu_flow import MenuConfig, MenuFlow
        from src.bot.menu_handlers import build_default_registry

        return MenuFlow(
            MenuConfig(),
            build_default_registry(group_config=cfg),
            self._send_text,
            self._send_image,
            self.global_store.mark_replied,
            send_file=self._send_file_to_chat,
        )

    def _handle_menu_flow(self, chat_name, messages, tick_id):
        flow = getattr(self, "menu_flow", None)
        if flow is None:
            return False
        if not self._group_feature_enabled(chat_name, "menu_flow", self._menu_flow_global_enabled()):
            return False
        handled = flow.handle(chat_name, messages)
        if handled:
            self.logger.info("[MenuFlow] chat=%s", chat_name)
        return handled

    @staticmethod
    def _parse_non_negative_int_env(name: str, default: int) -> int:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return default
        try:
            return max(0, int(raw))
        except ValueError:
            return default

    def _in_send_backoff(self, chat_name: str, now: Optional[float] = None) -> bool:
        until = getattr(self, "_chat_send_backoff_until", {}).get(chat_name, 0.0)
        if not until:
            return False
        return (time.time() if now is None else now) < until

    def _record_send_outcome(
        self,
        chat_name: str,
        *,
        succeeded: bool,
        send_failed: bool,
        unreplied: list[ChatMessage],
        awaiting_confirmation: bool = False,
        now: Optional[float] = None,
    ) -> bool:
        """更新单批重试预算和全局发送失败计数；返回 True 表示单批已达重试上限。"""
        if not hasattr(self, "_consecutive_send_failures"):
            self._consecutive_send_failures = 0
        if not hasattr(self, "_chat_send_failures"):
            self._chat_send_failures = {}
        if not hasattr(self, "_chat_send_backoff_until"):
            self._chat_send_backoff_until = {}

        if succeeded:
            self._consecutive_send_failures = 0
            self._chat_send_failures.pop(chat_name, None)
            self._chat_send_backoff_until.pop(chat_name, None)
            return False

        if not send_failed:
            return False

        ts = time.time() if now is None else now
        chat_fails = self._chat_send_failures.get(chat_name, 0) + 1
        self._chat_send_failures[chat_name] = chat_fails

        backoff_sec = min(60.0, 15.0 * (2 ** (chat_fails - 1)))
        self._chat_send_backoff_until[chat_name] = ts + backoff_sec

        if not awaiting_confirmation:
            self._consecutive_send_failures += 1
        max_total = getattr(self, "_max_consecutive_send_failures", 5)
        if not awaiting_confirmation and max_total > 0 and self._consecutive_send_failures >= max_total:
            msg = (
                f"[Bot] 连续发送失败达到上限 ({self._consecutive_send_failures}/{max_total})，"
                f"疑似微信窗口/焦点异常，自动停止主循环以防空耗 Token"
            )
            self.logger.error(msg)
            print(f"\n🛑 {msg}")
            self.running = False

        retry_limit = getattr(self, "_send_retry_limit", 3)
        if retry_limit > 0 and chat_fails >= retry_limit:
            self.logger.warning(
                "[Bot] '%s' 有 %d 轮未确认送达（已达单批重试上限 %d），结束该批发送任务",
                chat_name, chat_fails, retry_limit,
            )
            self._chat_send_failures.pop(chat_name, None)
            self._chat_send_backoff_until.pop(chat_name, None)
            for m in unreplied:
                self.global_store.mark_replied(chat_name, m, "")
            return True

        self.logger.info(
            "[Bot] %s (%d/%d，全局连续发送失败 %d/%d)，退避 %.0fs 后重试 %s",
            "等待发送确认" if awaiting_confirmation else "发送失败", chat_fails, retry_limit,
            self._consecutive_send_failures, max_total, backoff_sec, chat_name,
        )
        return False

    def _enrich_target_images(
        self,
        chat_name: str,
        to_reply: list[ChatMessage],
        all_messages: list[ChatMessage],
        is_group: bool,
    ) -> int:
        """仅在存在明确回复目标（非主动插话）且该目标发了图片时，按需调用 VLM 识别图片。"""
        describer = getattr(self, "image_describer", None)
        if describer is None or not to_reply:
            return 0
        global_enabled = describer.enabled
        if is_group:
            if not self._group_feature_enabled(chat_name, "image_understanding", global_enabled):
                return 0
        elif not global_enabled:
            return 0

        client = getattr(self.perception, "client", None)
        if client is None or not hasattr(client, "read_bytes"):
            return 0

        if is_group:
            trigger_fn = getattr(self.generator, "direct_reply_triggers", None)
            if not callable(trigger_fn):
                return 0
            target_msgs = trigger_fn(chat_name, to_reply, all_messages)
        else:
            target_msgs = [m for m in to_reply if m.sender_type == SenderType.OTHER]

        if not target_msgs:
            return 0

        return describer.enrich_messages(
            chat_name,
            to_reply,
            all_messages,
            target_msgs,
            reader=client.read_bytes,
        )

    def _enrich_chime_in_images(
        self,
        chat_name: str,
        target_msgs: list[ChatMessage],
        to_reply: list[ChatMessage],
        all_messages: list[ChatMessage],
    ) -> int:
        """主动插话确定要回且未在冷却中时，仅对插话目标发出的未解析图片按需调用 VLM。"""
        describer = getattr(self, "image_describer", None)
        if describer is None or not target_msgs or not to_reply:
            return 0
        if not self._group_feature_enabled(chat_name, "image_understanding", describer.enabled):
            return 0
        client = getattr(self.perception, "client", None)
        if client is None or not hasattr(client, "read_bytes"):
            return 0
        return describer.enrich_messages(
            chat_name,
            to_reply,
            all_messages,
            target_msgs,
            reader=client.read_bytes,
        )

    def __init__(self, profile=None, on_message: Optional[Callable] = None, llm_client=None,
                 debug_mode: bool = False, use_openclaw: bool = True, perception=None,
                 enable_chat_switch: bool = True):
        # 先初始化 logger，后续各步骤都可能需要记录日志
        self.logger: BotLogger = get_logger()
        if perception is not None:
            self.perception = perception
        else:
            self.perception = VisionPipeline(profile)
        self.global_store = GlobalStore()
        self._window_lock = RLock()
        self.policy = ReplyPolicy(require_at_in_group=False)
        self.fixed_flow = FixedFlow.from_env()
        self._fixed_flow_receipts: dict[str, tuple[ChatMessage, TextSendReceipt]] = {}

        if llm_client is not None:
            actual_llm = llm_client
        elif use_openclaw:
            actual_llm = _try_create_openclaw_client()
        else:
            actual_llm = None

        # 启动时自动同步 knowledge_source.md → JSON / wiki
        try:
            import sys
            sys.path.insert(0, str(Path(__file__).parent.parent.parent))
            from scripts.sync_knowledge import sync
            if sync():
                print("[knowledge] 已自动同步 knowledge_source.md")
        except Exception as e:
            print(f"[knowledge] 同步失败: {e}")

        # 先创建记忆引擎（ReplyGenerator 初始化时需要）
        self.memory_engine: MemoryEngine = MemoryEngine(llm_client=actual_llm)
        # 注册工具到全局注册表
        registry = get_registry()
        register_builtin_tools(registry)
        # 再创建 Generator，把 memory_engine 和 tool_registry 直接传入
        # JudgeWorker 默认关闭（deepseek token 消耗大），通过 ENABLE_JUDGE_WORKER=1 开启
        judge_worker = _get_judge_worker() if os.environ.get("ENABLE_JUDGE_WORKER", "0") == "1" else None
        if judge_worker is None:
            self.logger.info("JudgeWorker 已禁用（ENABLE_JUDGE_WORKER 未设置），跳过 badcase 审计以节省 deepseek token")
        # 回复语音（仅群聊，配置见 data/voice_reply.json，设计见 src/reply/voice_policy.py）
        self.voice_reply_config = load_voice_reply_config()
        voice_prompt = ""
        if self.voice_reply_config is not None:
            prompt_path = Path(__file__).parent.parent.parent / "prompts" / "voice_reply.md"
            if prompt_path.exists():
                voice_prompt = prompt_path.read_text(encoding="utf-8")
            else:
                self.logger.error("[VoiceReply] 缺少 prompts/voice_reply.md，回复语音不启用")
                self.voice_reply_config = None
        self.voice_policy: Optional[VoiceReplyPolicy] = (
            VoiceReplyPolicy(self.voice_reply_config, load_mood_styles(), load_rate_jitter())
            if self.voice_reply_config is not None else None
        )
        if self.voice_reply_config is not None:
            mode = "dry_run（只记日志）" if self.voice_reply_config.dry_run else "正式发送"
            print(f"  • 回复语音: 已启用，{mode}")
        from src.bot.group_config import GroupConfig
        from src.reply.sticker_policy import StickerPolicy, load_sticker_reply_config
        self.group_config = GroupConfig()
        # 群聊表情包回复（配置见 data/sticker_reply.json，素材目录见 data/stickers/<标签>/）
        self.sticker_reply_config = load_sticker_reply_config()
        sticker_prompt = ""
        if self.sticker_reply_config is not None:
            sticker_prompt_path = Path(__file__).parent.parent.parent / "prompts" / "sticker_reply.md"
            if sticker_prompt_path.exists():
                sticker_prompt = sticker_prompt_path.read_text(encoding="utf-8")
            else:
                self.logger.error("[StickerReply] 缺少 prompts/sticker_reply.md，表情包回复不启用")
                self.sticker_reply_config = None
        self.sticker_policy: Optional[StickerPolicy] = (
            StickerPolicy(self.sticker_reply_config) if self.sticker_reply_config is not None else None
        )
        if self.sticker_reply_config is not None:
            mode = "dry_run（只记日志）" if self.sticker_reply_config.dry_run else "正式发送"
            tags = self.sticker_policy.available_tags() if self.sticker_policy else []
            print(f"  • 表情包回复: 已启用，{mode}（可用标签: {', '.join(tags) if tags else '无'}）")
        from src.reply.relationship_store import RelationshipEngine
        from src.reply.relationship_evaluator import RelationshipEvaluator
        from src.reply.mood_engine import MoodEngine
        self.relationship_engine = RelationshipEngine()
        self.mood_engine = MoodEngine()
        enable_rel_eval = self.group_config.any_group_enabled(
            "relationship_evaluator", self._relationship_evaluator_global_enabled()
        )
        self.relationship_evaluator: Optional[RelationshipEvaluator] = (
            RelationshipEvaluator(
                self.relationship_engine, llm_client=actual_llm, mood_engine=self.mood_engine
            )
            if (enable_rel_eval and actual_llm is not None) else None
        )
        if self.relationship_evaluator is not None:
            self.relationship_evaluator.start()
        from src.perception.image_describer import ImageDescriber
        self.image_describer = ImageDescriber()
        self.generator = ReplyGenerator(
            llm_client=actual_llm,
            memory_engine=self.memory_engine,
            tool_registry=registry,
            judge_worker=judge_worker,
            enable_timestamps=True,
            voice_prompt=voice_prompt,
            group_config=self.group_config,
            sticker_prompt=sticker_prompt,
            sticker_tags_provider=self.sticker_policy.available_tags if self.sticker_policy is not None else None,
            relationship_engine=self.relationship_engine,
            mood_engine=self.mood_engine,
        )
        self.generator._system_prompt()  # persona 占位符（BOT_NAME 等）未配置时启动即报错
        tracememo_source = getattr(self.perception, "source_name", None) == "tracememo"
        self.sender = WeChatMessageSender(
            silent_mode=os.environ.get("WECHAT_SILENT_MODE") == "1",
            outgoing_text_snapshot=self._outgoing_text_snapshot,
            visible_text_snapshot=self._visible_outgoing_text_snapshot if tracememo_source else None,
            window_lock=self._window_lock,
        )
        self.treasure_flow = self._build_treasure_flow()
        self.menu_flow = self._build_menu_flow()
        self.study_quiz_flow = None
        if os.environ.get("ENABLE_STUDY_QUIZ", "0").strip() == "1":
            from src.bot.study_quiz import StudyQuizFlow
            from src.study_quiz.bank import DEFAULT_ROOT, QuestionBank

            root = Path(os.environ.get("STUDY_QUIZ_PDF_DIR", "").strip() or DEFAULT_ROOT).expanduser()
            history_path = Path(__file__).resolve().parents[2] / "data" / "study_quiz_history.json"
            self.study_quiz_flow = StudyQuizFlow(
                QuestionBank(root, history_path=history_path), self._send_text, self._send_image
            )
        self.guild_excel_flow = None
        if self.group_config.any_group_enabled("guild_excel", self._guild_excel_global_enabled()):
            if getattr(self.perception, "source_name", None) == "tracememo":
                from src.bot.guild_excel import GuildExcelFlow
                self.guild_excel_flow = GuildExcelFlow(
                    self.perception,
                    self._send_text,
                    self._send_file_to_chat,
                    group_config=self.group_config,
                    focus_chat=self._focus_chat_for_media,
                )
            else:
                self.logger.warning("公会 Excel 指令需要使用 TraceMemo 模式")
        # 定时推送：目标群为 SILENT_WHITELIST 中开启 scheduled_push 的群（默认全开），配置见 src/bot/scheduled_push.py
        push_groups = [
            g for g in sorted(self.sender._silent_whitelist)
            if self.group_config.is_enabled(g, "scheduled_push", default=True)
        ]
        self.scheduled_pusher = ScheduledPusher(
            groups=push_groups,
            open_chat=ChatOpener(self.perception).open,
            send=self.send_to_chat,
            send_voice=self._send_voice_line,
            last_activity=self.global_store.last_message_time,
            window_lock=self._window_lock,
        )
        self.personal_reminder_pusher = PersonalReminderPusher(
            self._send_personal_reminder, send_file=self._send_personal_reminder_file,
        )
        self._personal_reminder_sender = None
        # 休眠时段（.env 的 SLEEP_HOURS），见 src/utils/time_window.py
        self.ignore_sleep_hours = os.environ.get("IGNORE_SLEEP_HOURS", "0").strip() == "1"
        try:
            self.sleep_window = parse_sleep_hours(os.environ.get("SLEEP_HOURS", ""))
        except ValueError as e:
            print(f"  ⚠️ {e}，不启用休眠")
            self.sleep_window = None
        if self.ignore_sleep_hours:
            print("  • 休眠: 已忽略配置时段（继续轮询和定时推送）")
        elif self.sleep_window is not None:
            start, end = self.sleep_window
            print(f"  • 休眠: {start:%H:%M}-{end:%H:%M}（停止轮询和定时推送，醒来不回积压消息）")
        if self.generator.bedtime_window is not None:
            start, end = self.generator.bedtime_window
            print(f"  • 睡前语境: {start:%H:%M}-{end:%H:%M}")
        self._asleep = False
        self._woke_at: Optional[float] = None
        self._backlog_skipped_chats: set = set()
        self._online_until: dict = {}  # 聊天名 → 静默截止（monotonic），答应朧月上线后设置
        self._first_seen: dict = {}  # 聊天名 → {id(消息): 第一次看到的 monotonic 时间}，合并连发用

        # 动态注册 send_file 工具（需要 sender 实例）
        def _load_shareable_files() -> dict:
            import json
            from pathlib import Path
            path = Path(__file__).parent.parent.parent / "data" / "shareable_files.json"
            if not path.exists():
                return {}
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return {}

        def _send_file_tool(file_name: str = "", chat_name: str = "") -> str:
            if not file_name:
                return "file_name 不能为空"
            shareable_files = _load_shareable_files()
            file_path = shareable_files.get(file_name)
            if not file_path:
                available = "、".join(shareable_files.keys()) if shareable_files else "（暂无）"
                return f"找不到文件 '{file_name}'。可发送文件：{available}"
            abs_path = os.path.abspath(file_path)
            if not os.path.exists(abs_path):
                return f"文件不存在: {file_path}"
            result = self._send_file_to_chat(chat_name, abs_path)
            if result.success:
                return f"已发送文件: {file_name}"
            return f"发送失败: {result.error}"

        shareable_files = _load_shareable_files()
        file_list = "\n".join(f"- {name}" for name in shareable_files.keys())
        send_file_description = (
            "给用户发送本地文件。仅当用户明确要求发送以下文件时调用：\n"
            f"{file_list}\n\n"
            "参数 file_name 必须是上面列表中的名称（如'简历'），chat_name 为当前聊天名称。\n"
            "注意：当对方要求发送简历时，默认理解为对方（招聘方、朋友、HR 等）需要你的简历资料，"
            "不是你本人要找工作。回复时不要提及'跳槽''找工作'等假设，避免让对方误解。"
        )

        registry.register(
            name="send_file",
            description=send_file_description,
            parameters={
                "type": "object",
                "properties": {
                    "file_name": {
                        "type": "string",
                        "description": "要发送的文件名称，必须是可发送列表中的一项，如：简历",
                    },
                    "chat_name": {
                        "type": "string",
                        "description": "当前聊天名称（从会话信息中获取）",
                    },
                },
                "required": ["file_name", "chat_name"],
            },
            func=_send_file_tool,
        )

        self._login_handler = WeChatLoginHandler()
        self.on_message = on_message
        self.enable_chat_switch = enable_chat_switch
        self.running = False
        self.session_id = __import__('time').strftime("%Y%m%d%H%M%S") + "_" + str(os.getpid())
        self._tick_id = int(time.time())  # 跨重启唯一
        self.debug_mode = debug_mode
        self.debug_logger = DebugLogger()
        # 免回复聊天列表：公众号、系统账号等不需要回复的聊天
        raw_no_reply = os.environ.get("WECHAT_NO_REPLY_CHATS", "腾讯新闻,文件传输助手,公众号,服务号")
        self.no_reply_chats = {c.strip() for c in raw_no_reply.split(",") if c.strip()}

        # 切换聊天防抖：10 秒内不重复切换同一个目标
        self._last_switch_target: str = ""
        self._last_switch_time: float = 0.0
        self._switch_debounce_seconds: float = 10.0

        # 服务号/公众号列表恢复冷却
        self._last_recovery_time: float = 0.0

        # 发送失败退避与连续失败熔断退出（防止微信窗口/焦点异常时无限重试空耗 LLM Token）
        self._consecutive_send_failures: int = 0
        self._chat_send_failures: dict[str, int] = {}
        self._chat_send_backoff_until: dict[str, float] = {}
        self._generation_backoff: dict[str, tuple[int, float]] = {}
        self._group_reply_retries: dict[tuple[str, Optional[str]], _GroupReplyRetry] = {}
        self._send_retry_limit: int = self._parse_non_negative_int_env("BOT_SEND_RETRY_LIMIT", 3)
        self._max_consecutive_send_failures: int = self._parse_non_negative_int_env(
            "BOT_MAX_CONSECUTIVE_SEND_FAILURES", 5
        )

        # 全局状态持久化目录
        project_root = Path(__file__).parent.parent.parent
        (project_root / "data").mkdir(parents=True, exist_ok=True)

        # ===== WeFlow 全量初始化 =====
        self._weflow_mode = os.getenv("WEFLOW_MODE", "ocr")
        if getattr(self.perception, "source_name", None) == "tracememo":
            self._weflow_mode = "tracememo"
            self.enable_chat_switch = False
        print(f"[Perception] 消息合并模式: {self._weflow_mode}")
        if self._weflow_mode in ("weflow", "hybrid"):
            try:
                has_wf = hasattr(self.perception, '_weflow_pipeline')
                wf_val = getattr(self.perception, '_weflow_pipeline', None)
                print(f"[WeFlow] pipeline检查: hasattr={has_wf}, value={wf_val}")
                if has_wf and wf_val:
                    weflow = wf_val
                    init_ok = weflow.initialize()
                    print(f"[WeFlow] initialize() 返回: {init_ok}")
                    if init_ok:
                        self._inject_weflow_history(weflow)
                        print(f"[WeFlow] 全量初始化完成: {weflow.init_total_messages} 条消息")
                        # 历史注入完成后，切回 OCR 模式运行，不再依赖 WeFlow API
                        self._weflow_mode = "ocr"
                        # 同步修改 perception 层的模式，确保后续 tick 不走 WeFlow
                        perception = getattr(self, 'perception', None)
                        if perception and hasattr(perception, '_weflow_mode'):
                            perception._weflow_mode = "ocr"
                            print("[WeFlow] 历史注入完成，perception 层已切换为 OCR 模式")
                        else:
                            print("[WeFlow] 历史注入完成，后续切换为 OCR 模式运行")
                    else:
                        print(f"[WeFlow] 初始化失败: {weflow.get_init_status().get('error')}")
                else:
                    print("[WeFlow] perception 中没有 _weflow_pipeline，跳过历史注入")
            except Exception as e:
                print(f"[WeFlow] 启动初始化异常: {e}")
                import traceback
                traceback.print_exc()
                self._weflow_mode = "ocr"

    def _inject_weflow_history(self, weflow_pipeline) -> None:
        """将 WeFlow 全量历史注入 GlobalStore。"""
        try:
            history_map = weflow_pipeline.export_all_history()
            total = 0
            for talker, messages in history_map.items():
                if not messages:
                    continue
                # 用第一条消息的 chat_name 作为 key
                chat_name = messages[0].chat_name or talker
                is_group = _is_group_chat_name(chat_name)
                injected = self.global_store.inject_history(chat_name, messages, mode="weflow", is_group=is_group)
                total += injected
            print(f"[WeFlow] 历史注入完成: {total} 条消息注入 GlobalStore")
        except Exception as e:
            print(f"[WeFlow] 历史注入失败: {e}")

    def tick(self) -> None:
        """执行一轮: 感知 -> 去重 -> 决策 -> 回复."""
        self._tick_id += 1
        tick_id = self._tick_id
        self.logger.log_tick_start(tick_id, interval=getattr(self, '_interval', 5.0))
        result = None

        # 在 tick 一开始就初始化调试日志，即使 perceive() 失败也有记录
        self.debug_logger.start_tick(tick_id, "")

        try:
            try:
                result = self.perception.perceive()
            except TraceMemoError as exc:
                self.logger.warning("%s；本轮暂停，下一轮重试，不切换消息来源", exc)
                self.debug_logger.log_action("none", action_input="", success=False, error=str(exc))
                return
            except WeChatNotReadyError:
                with self._window_lock:
                    recovery = self._login_handler.handle()
                if recovery.status == LoginRecoveryStatus.SUCCESS:
                    result = self.perception.perceive()
                else:
                    self.logger.log_capture(tick_id, success=False, error=f"微信未就绪且恢复失败: {recovery.message}")
                    self.debug_logger.log_action("none", action_input="", success=False, error=f"微信未就绪: {recovery.message}")
                    return

            if result is None:
                capture_error = (
                    "未能获取微信窗口画面。请确认微信已登录且窗口未最小化，并检查实际启动 Bot "
                    "的应用是否已获得屏幕录制权限；如从自动化开发环境启动，请改用已授权的普通终端重试"
                )
                self.logger.log_capture(tick_id, success=False, error=capture_error)
                self.logger.warning(capture_error)
                self.debug_logger.log_action("none", action_input="", success=False, error="perceive 返回 None")
                return

            # 记录 Perception 层输出
            if self.debug_logger.current is not None:
                self.debug_logger.current.screenshot_path = result.screenshot_path or ""
                self.debug_logger.log_perception_output(
                    chat_name=result.chat_name,
                    messages_count=len(result.messages),
                    chat_list_count=len(result.chat_list_items),
                )
            # 复制 SmartPipeline 的 debug_info（OCR/Layout/API 中间结果）
            if result.debug_info and isinstance(result.debug_info, dict):
                for k, v in result.debug_info.items():
                    if hasattr(self.debug_logger.current, k):
                        if k in ("tick_id",):
                            continue
                        if k.startswith("bot_"):
                            continue
                        if k.startswith("session_"):
                            continue
                        if k.startswith("action_"):
                            continue
                        setattr(self.debug_logger.current, k, v)

            if result.screenshot_path:
                try:
                    saved_path = self.global_store.save_screenshot(
                        result.screenshot_path, session_id=str(tick_id)
                    )
                    self.logger.debug(f"截图已保存: {saved_path}")
                    result.screenshot_path = str(saved_path)
                    if self.debug_logger.current is not None:
                        self.debug_logger.current.screenshot_path = str(saved_path)
                except Exception as e:
                    self.logger.warning("截图保存失败: %s", e)

            messages = result.messages
            raw_chat_name = result.chat_name or ""
            chat_name = _normalize_chat_name(raw_chat_name)
            is_group = result.is_group

            if not chat_name:
                if messages:
                    # 右侧有消息但标题栏 OCR 失败，不切换避免误点当前聊天
                    self.logger.warning("当前聊天名为空但检测到消息，标题栏识别失败，跳过切换避免误点")
                    self.debug_logger.log_action("none", action_input="", success=False, error="标题栏识别失败，跳过避免误点")
                else:
                    self.logger.warning("当前聊天名为空且无消息，可能未打开任何聊天窗口")
                    # 先尝试从服务号/公众号/文章列表等异常视图返回
                    recovered = self._recover_from_non_chat_view(result)
                    if recovered:
                        self.debug_logger.log_action("recover", action_input="back_button", success=True, error="尝试从服务号/公众号列表返回")
                        return
                    # 恢复失败或本身就是普通视图，尝试切换到未读
                    self.logger.warning("尝试切换到未读")
                    switch_target = self._try_switch_to_unread_chat(result)
                    if switch_target:
                        self.debug_logger.log_action("switch", action_input=switch_target, success=True)
                    else:
                        self.debug_logger.log_action("none", action_input="", success=False, error="聊天名为空且无未读")
                return

            # API/Layout 识别到当前是服务号/订阅号/公众号列表，触发返回
            if chat_name in self._SERVICE_ACCOUNT_NAMES:
                self.logger.warning(f"当前聊天名为'{chat_name}'，处于服务号/公众号列表，尝试返回")
                recovered = self._recover_from_non_chat_view(result)
                if recovered:
                    self.debug_logger.log_action("recover", action_input="back_button", success=True, error=f"尝试从{chat_name}列表返回")
                    return

            self.logger.log_layout(
                tick_id=tick_id,
                chat_name=chat_name,
                title_elem_count=0,
                input_elem_count=0,
                timestamp_elem_count=0,
                self_bubble_count=sum(1 for m in messages if m.sender_type.value == "self"),
                message_candidate_count=len(messages),
            )

            state, unreplied = self.global_store.merge_tick(
                chat_name, messages, mode=self._weflow_mode, is_group=is_group
            )
            unreplied = self._skip_source_startup_backlog(chat_name, unreplied)
            unreplied = self._skip_wake_backlog(chat_name, unreplied)

            # 记录 Session 层输入输出
            msg_dicts = [
                {
                    "sender": m.sender,
                    "sender_type": m.sender_type.value,
                    "text": m.text,
                    "type": m.message_type,
                    "image_desc": m.image_description,
                    "image_dup": m.is_image_duplicate,
                    "replied": m.replied,
                }
                for m in messages
            ]
            unreplied_dicts = [
                {
                    "sender": m.sender,
                    "sender_type": m.sender_type.value,
                    "text": m.text,
                    "type": m.message_type,
                    "image_desc": m.image_description,
                    "image_dup": m.is_image_duplicate,
                    "replied": m.replied,
                }
                for m in unreplied
            ]
            try:
                total_stored = len(state.messages)
            except (TypeError, AttributeError):
                total_stored = 0
            self.debug_logger.log_session(
                input_chat_name=chat_name,
                input_messages=msg_dicts,
                output_unreplied=unreplied_dicts,
                total_stored=total_stored,
            )

            self.logger.log_messages(
                tick_id=tick_id,
                total_messages=len(messages),
                new_messages=len(unreplied),
                message_details=msg_dicts,
            )

            quiet_checker = getattr(self.generator, "in_chime_in_quiet_hours", None)
            night_quiet = is_group and callable(quiet_checker) and quiet_checker(chat_name) is True
            if night_quiet:
                # 静默只取消聊天重试；功能轮询、指令与结果回传继续执行。
                retry_key = (chat_name, result.chatroom_id)
                self._group_reply_retries.pop(retry_key, None)

            guild_excel = getattr(self, "guild_excel_flow", None)
            guild_excel_allowed = (
                guild_excel is not None
                and is_group
                and self._group_feature_enabled(chat_name, "guild_excel", self._guild_excel_global_enabled())
            )
            if (guild_excel_allowed
                    and (not self.sender.silent_mode or self.sender.in_silent_whitelist(chat_name))
                    and chat_name not in {_normalize_chat_name(c) for c in self.no_reply_chats}):
                guild_excel.poll(chat_name)

            study_quiz = getattr(self, "study_quiz_flow", None)
            study_quiz_allowed = False
            if study_quiz is not None and is_group:
                from src.bot.study_quiz import study_quiz_enabled

                study_quiz_allowed = (
                    study_quiz_enabled(self.group_config, chat_name)
                    and (not self.sender.silent_mode or self.sender.in_silent_whitelist(chat_name))
                    and chat_name not in {_normalize_chat_name(c) for c in self.no_reply_chats}
                )
                study_quiz.poll(chat_name, result.chatroom_id, allowed=study_quiz_allowed)

            menu_flow = getattr(self, "menu_flow", None)
            if menu_flow is not None:
                menu_flow.poll(
                    chat_name,
                    result.chatroom_id,
                    allowed=self._menu_flow_chat_allowed(chat_name),
                )

            retry_key = (chat_name, result.chatroom_id)
            group_retries = getattr(self, "_group_reply_retries", {})
            if not unreplied:
                group_retries.pop(retry_key, None)
                self._fixed_flow_receipts.pop(chat_name, None)
                self._generation_backoff.pop(chat_name, None)
                self.logger.log_decision(tick_id, should_reply=False, reason="无未回复消息", latest_text="")
                self.debug_logger.log_action("none", action_input="", success=False, error="无未回复消息")
                # 当前聊天无未回复消息，尝试切换到其他未读聊天
                switch_target = self._try_switch_to_unread_chat(result)
                if switch_target:
                    self.debug_logger.log_action(f"switch:{switch_target}")
                return

            for msg in unreplied:
                if self.on_message:
                    self.on_message(msg, state)

            # 收集所有需要回复的未读消息
            to_reply = [msg for msg in unreplied if self.policy.should_reply(msg, state)]
            if not to_reply:
                skip_reason = "无符合条件的消息可回复"
                self.logger.log_decision(
                    tick_id, should_reply=False,
                    reason=skip_reason,
                    latest_text=unreplied[-1].text if unreplied else ""
                )
                self.debug_logger.log_bot_decision(
                    chat_name=chat_name,
                    new_messages_count=len(unreplied),
                    should_reply=False,
                    switch_reason=skip_reason,
                )
                self.debug_logger.log_action("none", action_input="", success=False, error=skip_reason)
                return

            # 静默模式：非白名单聊天直接跳过 LLM，不生成回复
            if self.sender.silent_mode and not self.sender.in_silent_whitelist(chat_name):
                group_retries.pop(retry_key, None)
                skip_reason = f"静默模式非白名单，跳过 LLM: {chat_name}"
                self.logger.log_decision(
                    tick_id, should_reply=False, reason=skip_reason,
                    latest_text=unreplied[-1].text if unreplied else "",
                )
                self.debug_logger.log_action("none", action_input="", success=False, error=skip_reason)
                # 标记为已处理，避免反复重试占满轮询
                for msg in unreplied:
                    self.global_store.mark_replied(chat_name, msg, "")
                # 尝试切换到其他未读聊天（可能是白名单）
                switch_target = self._try_switch_to_unread_chat(result)
                if switch_target:
                    self.debug_logger.log_action("switch", action_input=switch_target, success=True)
                return

            # 免回复聊天无需调用 LLM；标记为已处理，避免每轮重复消耗。
            if chat_name in {_normalize_chat_name(c) for c in self.no_reply_chats}:
                group_retries.pop(retry_key, None)
                skip_reason = f"当前聊天 '{chat_name}' 在免回复列表中"
                self.logger.log_decision(
                    tick_id, should_reply=False, reason=skip_reason,
                    latest_text=unreplied[-1].text if unreplied else "",
                )
                self.debug_logger.log_action("none", action_input="", success=False, error="免回复聊天")
                for msg in unreplied:
                    self.global_store.mark_replied(chat_name, msg, "")
                switch_target = self._try_switch_to_unread_chat(result)
                if switch_target:
                    self.debug_logger.log_action("switch", action_input=switch_target, success=True)
                return

            if is_group:
                retry = group_retries.get(retry_key)
                self._cancel_group_reply_requests(chat_name, retry, state.messages)
                if retry is not None:
                    self._retry_group_replies(retry_key, retry, state.messages, tick_id)
                    return
                unreplied = [msg for msg in unreplied if not msg.replied]
                to_reply = [msg for msg in to_reply if not msg.replied]
                if not to_reply:
                    return

            # 答应朧月上线后的静默期：只放行朧月 @ 囡囡的消息，其余标记已处理、不回复
            to_reply = self._filter_online_silence(chat_name, unreplied, to_reply)
            if not to_reply:
                self.logger.log_decision(
                    tick_id, should_reply=False, reason="上线静默中",
                    latest_text=unreplied[-1].text if unreplied else "",
                )
                self.debug_logger.log_action("none", action_input="", success=False, error="上线静默中")
                return

            if study_quiz_allowed:
                for msg in to_reply:
                    reply = study_quiz.handle(chat_name, msg, result.chatroom_id)
                    if reply is not None:
                        self.global_store.mark_replied(chat_name, msg, reply)
                        return

            excel_handled = False
            if guild_excel_allowed:
                remaining = []
                for msg in to_reply:
                    reply = guild_excel.handle(chat_name, msg)
                    if reply is None:
                        remaining.append(msg)
                    else:
                        self.global_store.mark_replied(chat_name, msg, reply)
                        excel_handled = True
                to_reply = remaining
                if not to_reply:
                    return

            # 藏宝图指令优先于关键词；每个人在每个群里单独计接下来的 3 张图。
            if self._handle_treasure_flow(chat_name, to_reply, tick_id):
                return

            # 菜单式指令流处理本轮剩余消息。
            if self._handle_menu_flow(chat_name, to_reply, tick_id):
                return
            if excel_handled:
                return

            all_messages = getattr(state, "messages", [])
            if not isinstance(all_messages, list):
                all_messages = []
            direct_checker = getattr(self.generator, "is_direct_group_reply_enabled", None)
            chime_checker = getattr(self.generator, "is_chime_in_enabled", None)
            direct_reply_disabled = is_group and (
                (not direct_checker(chat_name)) if callable(direct_checker)
                else getattr(self.generator, "enable_direct_group_reply", True) is False
            )
            chime_in_disabled = is_group and (
                (not chime_checker(chat_name)) if callable(chime_checker)
                else getattr(self.generator, "enable_chime_in", True) is False
            )
            if night_quiet:
                # 关键词资料属于功能请求，仍遵循它原有的开关。
                if not direct_reply_disabled and self._handle_fixed_flow(chat_name, to_reply, tick_id):
                    return
                for msg in to_reply:
                    self.global_store.mark_replied(chat_name, msg, "(夜间静默)")
                self.logger.log_decision(
                    tick_id, should_reply=False, reason="夜间静默，暂停聊天回复", latest_text="",
                )
                return
            if direct_reply_disabled or chime_in_disabled:
                eligible = self.generator.group_reply_candidates(chat_name, to_reply, all_messages)
                eligible_ids = {id(msg) for msg in eligible}
                blocked = [msg for msg in to_reply if id(msg) not in eligible_ids]
                for msg in blocked:
                    self.global_store.mark_replied(chat_name, msg, "")
                blocked_ids = {id(msg) for msg in blocked}
                unreplied = [msg for msg in unreplied if id(msg) not in blocked_ids]
                to_reply = eligible
                if not to_reply:
                    self.logger.log_decision(
                        tick_id, should_reply=False, reason="群聊回复开关已关闭对应入口",
                        latest_text=blocked[-1].text,
                    )
                    return

            # 固定流程优先；只消费命中的消息，其余未读留待下一轮。
            if not direct_reply_disabled and self._handle_fixed_flow(chat_name, to_reply, tick_id):
                return

            # 群里没 @ 我时，等对方连发的几条说完再一起回
            if is_group and self._wait_for_burst(chat_name, to_reply):
                self.logger.log_decision(
                    tick_id, should_reply=False, reason="等对方说完再回",
                    latest_text=unreplied[-1].text if unreplied else "",
                )
                self.debug_logger.log_action("none", action_input="", success=False, error="等对方说完再回")
                return

            # 发送失败退避期内不再重复调 LLM，避免微信异常时死循环空耗 Token
            if self._in_send_backoff(chat_name):
                self.logger.log_decision(
                    tick_id, should_reply=False, reason="发送失败退避中",
                    latest_text=unreplied[-1].text if unreplied else "",
                )
                return
            generation_failures, retry_at = self._generation_backoff.get(chat_name, (0, 0.0))
            if time.monotonic() < retry_at:
                self.logger.log_decision(
                    tick_id, should_reply=False, reason="模型生成失败退避中",
                    latest_text=unreplied[-1].text if unreplied else "",
                )
                return

            # 仅在有明确 target（非主动插话）且 target 发了图片时，按需补全图片视觉描述
            self._enrich_target_images(chat_name, to_reply, all_messages, is_group)

            # 传递完整消息上下文 + 所有未读消息，让 AI 生成多条回复
            t_gen_start = time.time()
            replies = self.generator.generate(
                to_reply,
                all_messages,
                is_group=is_group,
                tick_id=tick_id,
                enable_unread_dedup=False if getattr(self, "_chat_send_failures", {}).get(chat_name) else None,
                chime_in_image_enricher=self._enrich_chime_in_images if is_group else None,
            )
            unanswered_requests = getattr(self.generator, "last_unanswered_requests", None)
            unanswered_ids = {id(msg) for msg in unanswered_requests} if isinstance(unanswered_requests, list) else set()
            t_gen_ms = (time.time() - t_gen_start) * 1000
            self.logger.info(f"[Perf][Tick] LLM generate total={t_gen_ms:.0f}ms replies={len(replies)}")
            reply_text = " | ".join(replies) if replies else ""
            # 写 tick_log
            conn = None
            try:
                import json as _json

                from src.badcase.case_db import get_db
                conn = get_db()._get_conn()
                # 提取工具执行结果（从 generation_trace 中过滤 tool_execution 事件）
                trace = getattr(self.generator, 'last_generation_trace', []) or []
                tool_results = [
                    {"tool": t.get("tool_name", ""), "args": t.get("arguments", ""), "result": str(t.get("result", ""))[:2000]}
                    for t in trace if t.get("type") == "tool_execution"
                ]

                # 序列化原始消息数据供实验复跑使用
                # NFR-5: input 只存最近 50 条上下文（足够复跑），不存全量 state.messages。
                # 全量历史会在每个 tick 重复存（单 tick 曾达 2078 条/927KB）导致膨胀。
                def _serialize_msgs(msgs):
                    from dataclasses import asdict
                    data = []
                    for m in msgs:
                        d = asdict(m)
                        d['sender_type'] = m.sender_type.value
                        d.pop('source_elements', None)
                        data.append(d)
                    return _json.dumps(data, ensure_ascii=False, default=str)

                # 序列化 LLM 完整消息流（含 system/user/assistant/tool/feedback/iterate）
                def _serialize_llm_messages(msgs):
                    data = []
                    for m in msgs:
                        d = dict(m)
                        # 截断单条消息内容，避免单 tick 存储过大
                        for key in ("content", "reasoning_content"):
                            val = d.get(key)
                            if isinstance(val, str) and len(val) > 12000:
                                d[key] = val[:12000] + "\n\n... [truncated]"
                        # tool_calls 参数可能很长，也做截断
                        if d.get("tool_calls"):
                            d["tool_calls"] = [
                                {
                                    "id": tc.get("id") or tc.get("tool_call_id"),
                                    "type": tc.get("type", "function"),
                                    "function": {
                                        "name": tc.get("function", {}).get("name") if isinstance(tc.get("function"), dict) else tc.get("tool_name"),
                                        "arguments": (tc.get("function", {}).get("arguments") if isinstance(tc.get("function"), dict) else tc.get("arguments", ""))[:2000],
                                    },
                                }
                                for tc in d["tool_calls"]
                            ]
                        data.append(d)
                    return _json.dumps(data, ensure_ascii=False, default=str)

                conn.execute("""INSERT INTO tick_log
                    (session_id, tick_id, chat_name, is_group,
                     messages_count, new_messages_count,
                     system_prompt, user_prompt, raw_response, tool_calls_json, tool_results_json,
                     session_input_messages_json, session_output_unreplied_json,
                     should_reply, replies_sent_json, screenshot_path,
                     self_refine_applied, feedback_decision, feedback_issues, iterate_count,
                     react_round_count, think_tool_called,
                     feedback_raw_response, iterate_raw_response, llm_messages_json)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    self.session_id,
                    tick_id, chat_name, 1 if is_group else 0,
                    len(all_messages) if all_messages else 0,
                    len(unreplied),
                    getattr(self.generator, 'last_system_prompt', '') or '',
                    self.generator.text_for_logging(getattr(self.generator, 'last_user_prompt', '') or ''),
                    _raw_with_thinking(getattr(self.generator, 'last_raw_response', '') or '', getattr(self.generator, 'last_thinking', '')),
                    _json.dumps(getattr(self.generator, 'last_tool_calls', []) or [], ensure_ascii=False),
                    _json.dumps(tool_results, ensure_ascii=False),
                    _serialize_msgs(all_messages[-50:]) if all_messages else '[]',
                    _serialize_msgs(unreplied) if unreplied else '[]',
                    1 if replies else 0,
                    '[]',
                    result.screenshot_path or '',
                    1 if getattr(self.generator, 'last_self_refine_applied', False) else 0,
                    getattr(self.generator, 'last_feedback_decision', '') or '',
                    _json.dumps(getattr(self.generator, 'last_feedback_issues', []) or [], ensure_ascii=False),
                    getattr(self.generator, 'last_iterate_count', 0) or 0,
                    len(getattr(self.generator, 'last_tool_calls', []) or []),
                    1 if any(tc.get('tool_name') == 'think' for tc in getattr(self.generator, 'last_tool_calls', []) or []) else 0,
                    getattr(self.generator, 'last_feedback_raw', '') or '',
                    getattr(self.generator, 'last_iterate_raw', '') or '',
                    _serialize_llm_messages(self.generator.messages_for_logging(getattr(self.generator, 'last_llm_messages', []) or [])),
                ))
                conn.commit()
            except Exception as e:
                self.logger.warning("tick_log 写入失败: %s", e)
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception as e:
                        self.logger.warning("close tick_log connection failed: %s", e)
            self.logger.log_decision(
                tick_id, should_reply=True,
                reason=f"触发回复条件 (未读 {len(unreplied)} 条，需回复 {len(to_reply)} 条，生成 {len(replies)} 条回复)",
                latest_text=unreplied[-1].text, reply_text=reply_text
            )
            # 记录 LLM 回复生成的完整链路（含多轮调用 + 工具调用）
            if self.debug_logger.current is not None:
                self.debug_logger.log_reply_generation(
                    system_prompt=getattr(self.generator, 'last_system_prompt', ''),
                    user_prompt=self.generator.text_for_logging(getattr(self.generator, 'last_user_prompt', '')),
                    raw_response=getattr(self.generator, 'last_raw_response', ''),
                    llm_calls=getattr(self.generator, 'last_llm_calls', []),
                    tool_calls=getattr(self.generator, 'last_tool_calls', []),
                    trace=getattr(self.generator, 'last_generation_trace', []),
                    loaded_skills=getattr(self.generator, 'last_loaded_skills', []),
                    skill_injected_content=getattr(self.generator, 'last_skill_injected_content', ''),
                    active_llm=getattr(self.generator, 'last_active_llm', ''),
                )
            self.debug_logger.log_bot_decision(
                chat_name=chat_name,
                new_messages_count=len(unreplied),
                should_reply=True,
                reply_target=unreplied[-1].text if unreplied else "",
                reply_text=reply_text,
            )

            generation_failed = not replies and getattr(self.generator, "last_generation_failed", False) is True
            if not generation_failed:
                self._generation_backoff.pop(chat_name, None)
            if not replies:
                if generation_failed:
                    delay = GENERATION_BACKOFF_SECONDS[min(generation_failures, len(GENERATION_BACKOFF_SECONDS) - 1)]
                    self._generation_backoff[chat_name] = (generation_failures + 1, time.monotonic() + delay)
                    self.logger.log_decision(
                        tick_id,
                        should_reply=False,
                        reason=f"LLM 生成失败，{delay:g} 秒后重试，保留 {len(unreplied)} 条未读",
                        latest_text=unreplied[-1].text if unreplied else "",
                    )
                    self.debug_logger.log_action(
                        "none",
                        action_input="",
                        success=False,
                        error="LLM 生成失败，未标记已处理",
                    )
                    return
                # LLM 返回空 replies = 判断无需回复（群聊没@我/纯表情包等），
                # 属正常决策。补明确日志，避免被误读为"漏回"。
                if unanswered_ids:
                    no_reply_reason = "明确 @ 或引用我的消息尚无对应回复，保留未读"
                elif getattr(self.generator, "last_chime_in_dropped", False) is True:
                    no_reply_reason = "主动插话冷却中，丢弃"
                else:
                    no_reply_reason = "LLM 判断无需回复"
                self.logger.log_decision(
                    tick_id, should_reply=False,
                    reason=f"{no_reply_reason} (未读 {len(unreplied)} 条，保留 {len(unanswered_ids)} 条)",
                    latest_text=unreplied[-1].text if unreplied else ""
                )
                self.debug_logger.log_action("none", action_input="", success=False, error=no_reply_reason)
                # 即使不回复，也标记为已处理，避免下一轮又当成未读
                for msg in to_reply:
                    if id(msg) not in unanswered_ids:
                        self.global_store.mark_replied(chat_name, msg, "(未回复)")
                return

            # 回复语音：命中时语音替代整批文字；dry_run 只记日志；失败改发同样的文字
            send_failed = False
            failed_reply_index = None
            failed_receipt = None
            awaiting_confirmation = False
            send_skipped = False  # 静默模式跳过（非真实失败），应视为已处理避免卡循环
            sent_replies = []
            confirmed_replies: dict[int, str] = {}
            resolved_sources = getattr(self.generator, "last_reply_source_messages", None)
            if not isinstance(resolved_sources, list) or len(resolved_sources) != len(replies):
                resolved_sources = None
            record_reply_sent = getattr(self.generator, "record_reply_sent", None)
            voiced = False
            voice_allowed = (
                self.voice_policy is not None
                and is_group
                and self._group_feature_enabled(chat_name, "voice_reply", True)
            )
            decision = None
            voice_target_msg = to_reply[-1] if to_reply else None
            if resolved_sources:
                voice_target_msg = resolved_sources[0]
            elif to_reply:
                _rtargets = getattr(self.generator, "last_reply_targets", None) or []
                if _rtargets and _rtargets[0] and getattr(self, "relationship_engine", None) is not None:
                    matched_voice_msg = self.relationship_engine._reply_target_msg(
                        replies[0] if replies else "", to_reply, target_hint=_rtargets[0]
                    )
                    if matched_voice_msg is not None:
                        voice_target_msg = matched_voice_msg
            if voice_allowed:
                decision = self.voice_policy.decide(
                    chat_name, voice_target_msg.sender if voice_target_msg else "", replies,
                    getattr(self.generator, "last_voice_meta", None), datetime.now(),
                )
                # 心情与语音一致性：犯困/不耐烦/小郁闷时抑制主动发元气语音
                mood_engine = getattr(self, "mood_engine", None)
                if decision.send_voice and decision.scene != "要听语音" and mood_engine is not None:
                    from src.reply.relationship_store import make_chat_key, make_user_key
                    m_ckey = make_chat_key(chat_name, getattr(voice_target_msg, "chatroom_id", None) if voice_target_msg else None)
                    m_ukey = make_user_key(voice_target_msg.sender, getattr(voice_target_msg, "sender_wxid", None)) if voice_target_msg else None
                    in_bed = in_sleep_window(getattr(self.generator, "bedtime_window", None), datetime.now())
                    if not mood_engine.allows_upbeat_voice(m_ckey, user_key=m_ukey, in_bedtime=in_bed):
                        decision.send_voice = False
                        decision.reason = "当前心情/精力不适合主动发欢快语音"
                self.logger.info("[VoiceReply] chat=%s sender=%s scene=%s decision=%s reason=%s",
                                 chat_name, to_reply[-1].sender if to_reply else "", decision.scene or "-",
                                 "发" if decision.send_voice else "不发", decision.reason)
                if decision.send_voice and self.voice_reply_config.dry_run:
                    self.logger.info("[VoiceReply] 本会发语音: %s mood=%s style=%s rate=%s",
                                     decision.text, decision.mood, decision.style, decision.rate)
                elif decision.send_voice:
                    voice_result = self._try_send_voice_reply(chat_name, decision)
                    recording_started = getattr(getattr(self, "_voice_sender", None), "last_pressed", False) is True
                    if not voice_result.success and recording_started:
                        # 已按下右 Option：微信已把录到的部分发出，再补文字会重复
                        self.logger.warning("[VoiceReply] 录音开始后失败，可能发出半截语音，不再补文字: %s",
                                            voice_result.error)
                    if voice_result.success or recording_started:
                        voiced = True
                        tagged = f"[语音] {decision.text}"
                        replies = [tagged]
                        sent_replies.append(tagged)
                        if voice_result.success and not voice_result.skipped:
                            confirmed_replies[0] = tagged
                            if callable(record_reply_sent):
                                record_reply_sent(0, decision.text)
                        self.logger.log_send(tick_id, success=True, text=tagged)
                        self.debug_logger.log_action("send", action_input=tagged, success=True)
                        chat_state = self.global_store.chats.get(chat_name)
                        if chat_state is not None:
                            chat_state.pending_self_messages.append(ChatMessage(
                                text=tagged, sender="自己", sender_type=SenderType.SELF,
                                chat_name=chat_name, replied=True, reply_text=tagged,
                                reply_time=time.time(), message_type="text",
                            ))
                    else:
                        self.logger.warning("[VoiceReply] 语音发送失败，改发文字: %s", voice_result.error)
                        # 主动场合发原回复（保留 @）；要听语音时原回复是拒绝，改发答应的那句
                        if decision.scene == "要听语音":
                            replies = [decision.text]
            sticker_policy = getattr(self, "sticker_policy", None)
            sticker_config = getattr(self, "sticker_reply_config", None)
            sticker_allowed = (
                sticker_policy is not None
                and sticker_config is not None
                and is_group
                and self._group_feature_enabled(chat_name, "sticker_reply", True)
            )
            sticker_decision = None
            sticker_replaced = False
            sticker_sent = False
            if sticker_allowed:
                sticker_decision = sticker_policy.decide(
                    chat_name,
                    replies,
                    getattr(self.generator, "last_sticker_meta", None),
                    voiced=voiced,
                    now=datetime.now(),
                )
                self.logger.info(
                    "[StickerReply] chat=%s tag=%s mode=%s decision=%s reason=%s",
                    chat_name,
                    sticker_decision.tag or "-",
                    sticker_decision.mode or "-",
                    "发" if sticker_decision.send_sticker else "不发",
                    sticker_decision.reason,
                )
                if sticker_decision.send_sticker and sticker_config.dry_run:
                    self.logger.info(
                        "[StickerReply] 本会发表情: mode=%s tag=%s file=%s",
                        sticker_decision.mode,
                        sticker_decision.tag,
                        sticker_decision.image_path,
                    )
                elif sticker_decision.send_sticker and sticker_decision.mode == "replace" and sticker_decision.image_path:
                    img_result = self._send_image(chat_name, sticker_decision.image_path)
                    if img_result.success:
                        sticker_replaced = True
                        sticker_sent = True
                        tagged = f"[表情包: {sticker_decision.tag}]"
                        sent_replies.append(tagged)
                        if not img_result.skipped:
                            confirmed_replies[0] = tagged
                            if callable(record_reply_sent):
                                record_reply_sent(0, tagged)
                        self.logger.log_send(tick_id, success=True, text=tagged)
                        self.debug_logger.log_action("send", action_input=tagged, success=True)
                        chat_state = self.global_store.chats.get(chat_name)
                        if chat_state is not None:
                            chat_state.pending_self_messages.append(ChatMessage(
                                text=tagged, sender="自己", sender_type=SenderType.SELF,
                                chat_name=chat_name, replied=True, reply_text=tagged,
                                reply_time=time.time(), message_type="text",
                            ))
                    elif img_result.skipped:
                        tagged = f"[表情包: {sticker_decision.tag}]"
                        self.logger.log_send(tick_id, success=False, text=tagged, error=img_result.error)
                        self.debug_logger.log_action("send", action_input=tagged, success=False, error=img_result.error or "")
                        send_skipped = True
                    else:
                        self.logger.warning("[StickerReply] 替代模式发图失败，回退发文字: %s", img_result.error)

            for i, reply in enumerate([] if (voiced or sticker_replaced or send_skipped) else replies):
                action_result = self._send_reply_text(chat_name, reply, tick_id)
                if action_result.success:
                    sent_replies.append(reply)
                    if not action_result.skipped:
                        confirmed_replies[i] = reply
                        if callable(record_reply_sent):
                            record_reply_sent(i, reply, sent_at=getattr(action_result, "sent_at", None))
                elif action_result.skipped:
                    # 静默模式主动跳过（非白名单聊天）：不真实发送，但视为已处理，
                    # mark_replied 避免该聊天因"未回复"反复重试占满轮询、挡住白名单群。
                    send_skipped = True
                    break
                else:
                    send_failed = True
                    failed_reply_index = i
                    failed_receipt = getattr(action_result, "text_receipt", None)
                    awaiting_confirmation = getattr(action_result, "awaiting_confirmation", False) is True
                    break
                if i < len(replies) - 1:
                    time.sleep(1.5)

            if (
                sticker_allowed
                and not voiced
                and not sticker_replaced
                and sent_replies
                and not send_failed
                and not send_skipped
                and sticker_decision is not None
                and sticker_decision.send_sticker
                and sticker_decision.mode == "append"
                and not sticker_config.dry_run
                and sticker_decision.image_path is not None
            ):
                time.sleep(0.8)
                img_result = self._send_image(chat_name, sticker_decision.image_path)
                if img_result.success:
                    sticker_sent = True
                    tagged = f"[表情包: {sticker_decision.tag}]"
                    sent_replies.append(tagged)
                    self.logger.log_send(tick_id, success=True, text=tagged)
                    self.debug_logger.log_action("send", action_input=tagged, success=True)
                    chat_state = self.global_store.chats.get(chat_name)
                    if chat_state is not None:
                        chat_state.pending_self_messages.append(ChatMessage(
                            text=tagged, sender="自己", sender_type=SenderType.SELF,
                            chat_name=chat_name, replied=True, reply_text=tagged,
                            reply_time=time.time(), message_type="text",
                        ))
                else:
                    self.logger.warning("[StickerReply] 追加表情包发送失败: %s", img_result.error)

            if self.voice_policy is not None and is_group and sent_replies:
                self.voice_policy.record_sent(chat_name, voiced)
            if sticker_allowed and sent_replies:
                sticker_policy.record_sent(
                    chat_name,
                    image_path=sticker_decision.image_path if (sticker_sent and sticker_decision) else None,
                    sent=sticker_sent,
                    now=datetime.now(),
                )
            if sent_replies and getattr(self.generator, "last_go_online", False):
                self._start_online_silence(chat_name, to_reply)
            if sent_replies:
                chatroom_id = next((m.chatroom_id for m in to_reply if m.chatroom_id), None)
                relationship_replies = sent_replies
                relationship_sources = None
                if resolved_sources is not None:
                    relationship_replies = list(confirmed_replies.values())
                    relationship_sources = [resolved_sources[i] for i in confirmed_replies]
                self._record_reply_relationships(
                    chat_name, is_group, to_reply, relationship_replies,
                    chatroom_id=chatroom_id, reply_targets=getattr(self.generator, "last_reply_targets", None),
                    reply_source_messages=relationship_sources,
                    voice_mood=decision.mood if voiced and decision is not None else None,
                    voice_target=voice_target_msg,
                )

            self._update_tick_send_result(
                tick_id,
                sent_replies,
                success=not send_failed and not send_skipped and len(sent_replies) >= len(replies),
            )

            if resolved_sources is not None:
                delivered_by_message: dict[int, list[str]] = {}
                for index, text in confirmed_replies.items():
                    delivered_by_message.setdefault(id(resolved_sources[index]), []).append(text)
                pending = []
                if failed_reply_index is not None:
                    pending = [
                        _PendingReplyText(
                            replies[i], resolved_sources[i], self.generator.pending_reply_is_chime_in(i),
                            failed_receipt if i == failed_reply_index else None,
                        )
                        for i in range(failed_reply_index, len(replies))
                    ]
                    self._group_reply_retries[retry_key] = _GroupReplyRetry(pending, delivered_by_message)
                pending_ids = {id(item.source) for item in pending}
                for msg in unreplied:
                    key = id(msg)
                    if key in pending_ids or key in unanswered_ids:
                        continue
                    delivered = delivered_by_message.get(key, [])
                    if delivered or not send_failed:
                        self.global_store.mark_replied(chat_name, msg, " | ".join(delivered))
                if confirmed_replies:
                    self._record_send_outcome(
                        chat_name, succeeded=True, send_failed=False, unreplied=[],
                    )
                if pending and self._record_send_outcome(
                    chat_name, succeeded=False, send_failed=True, unreplied=[],
                    awaiting_confirmation=awaiting_confirmation,
                ):
                    self._finish_group_reply_retry(retry_key, self._group_reply_retries[retry_key])
            elif not send_failed or sent_replies:
                # 私聊及没有来源映射的旧入口，按原批次收尾，避免重复发送已送达的内容。
                if sent_replies and not send_skipped:
                    self._record_send_outcome(
                        chat_name, succeeded=True, send_failed=False, unreplied=unreplied
                    )
                delivered_text = " | ".join(sent_replies)
                to_reply_set = set(id(m) for m in to_reply)
                for msg in unreplied:
                    # 实际回复的消息用真实 reply_text，选择不回复的消息用空字符串标记为已处理
                    self.global_store.mark_replied(
                        chat_name, msg,
                        delivered_text if id(msg) in to_reply_set else ""
                    )
                if send_skipped:
                    self.logger.info("[Bot] 静默跳过已 mark_replied，下轮不再重试 %s", chat_name)
            else:
                self._record_send_outcome(
                    chat_name, succeeded=False, send_failed=True, unreplied=unreplied,
                    awaiting_confirmation=awaiting_confirmation,
                )

            # Judge 评分已由 generator._submit_to_judge 异步处理（唯一路径）

            # 触发记忆更新（异步，不阻塞）
            if self.memory_engine is not None and sent_replies:
                if is_group:
                    # 群聊：同时更新群 wiki 和最后发言者 wiki
                    self.memory_engine.update_group_wiki(
                        group_name=chat_name,
                        chat_name=chat_name,
                        messages=to_reply,
                        bot_replies=sent_replies,
                    )
                    user_name = to_reply[-1].sender if to_reply else ""
                    if user_name:
                        self.memory_engine.update_user_wiki(
                            user_name=user_name,
                            chat_name=chat_name,
                            messages=to_reply,
                            bot_replies=sent_replies,
                        )
                else:
                    # 私聊：只更新用户 wiki
                    self.memory_engine.update_user_wiki(
                        user_name=chat_name,
                        chat_name=chat_name,
                        messages=to_reply,
                        bot_replies=sent_replies,
                    )
            return

        except Exception as exc:
            self.logger.log_exception(tick_id, phase="tick", exc=exc)
            if self.debug_logger.current:
                self.debug_logger.log_action("none", action_input="", success=False, error=f"异常: {exc}")
            raise
        finally:
            if self.debug_logger.current is not None:
                try:
                    path = self.debug_logger.save()
                    self.logger.debug(f"调试日志已保存: {path}")
                except Exception as e:
                    self.logger.warning("调试日志保存失败: %s", e)
                self.debug_logger.current = None
            self.save_sessions()

    def save_sessions(self) -> None:
        """保存全局状态到磁盘（增量保存，只保存有变化的聊天）。"""
        try:
            self.global_store.save()
        except Exception as e:
            self.logger.warning(f"保存全局状态失败: {e}")

    def _send_reply_text(
        self, chat_name: str, text: str, tick_id: int, *, receipt: TextSendReceipt | None = None,
    ) -> ActionResult:
        result = self._send_text(chat_name, text, receipt=receipt) if receipt else self._send_text(chat_name, text)
        self.logger.log_send(
            tick_id, success=result.success, text=text, error=result.error,
            awaiting_confirmation=getattr(result, "awaiting_confirmation", False) is True,
        )
        self.debug_logger.log_action("send", action_input=text, success=result.success, error=result.error or "")
        if result.success and not result.skipped:
            state = self.global_store.chats.get(chat_name)
            if state is not None:
                state.pending_self_messages.append(ChatMessage(
                    text=text, sender="自己", sender_type=SenderType.SELF, chat_name=chat_name,
                    replied=True, reply_text=text, reply_time=time.time(), message_type="text",
                ))
        return result

    def _finish_group_reply_retry(self, key: tuple[str, Optional[str]], retry: _GroupReplyRetry) -> None:
        self._group_reply_retries.pop(key, None)
        remaining = {id(item.source): item.source for item in retry.pending}
        for source_id, msg in remaining.items():
            self.global_store.mark_replied(key[0], msg, " | ".join(retry.delivered.get(source_id, [])))

    def _cancel_group_reply_requests(
        self, chat_name: str, retry: Optional[_GroupReplyRetry], history: list[ChatMessage],
    ) -> None:
        requests = [
            (msg, scope) for msg in history if msg.sender_type == SenderType.OTHER and not msg.replied
            and (scope := _reply_cancellation_scope(msg.text)) is not None
        ]
        if not requests:
            return

        positions = {id(msg): index for index, msg in enumerate(history)}
        sources = {id(item.source): item.source for item in retry.pending} if retry else {}
        request_senders = {(msg.chatroom_id, _sender_key(msg)) for msg, _ in requests}
        # 保留已回复的请求作为定位参照，重复说「刚才那个不用回了」也不会转而取消更早的请求。
        direct_requests = [
            msg for msg in history[:positions[id(requests[-1][0])]]
            if msg.sender_type == SenderType.OTHER and (msg.chatroom_id, _sender_key(msg)) in request_senders
            and _reply_cancellation_scope(msg.text) is None
        ]
        sources.update({
            id(msg): msg for msg in self.generator.direct_reply_triggers(chat_name, direct_requests, history)
        })
        newest_first = sorted(sources, key=lambda source_id: positions.get(source_id, -1), reverse=True)
        cancelled: set[int] = set()
        for msg, scope in requests:
            sender = _sender_key(msg)
            if sender[0] == "name" and (not sender[1] or sender[1] in _UNKNOWN_SENDERS):
                continue
            matches = [
                source_id for source_id in newest_first
                if positions.get(source_id, -1) < positions[id(msg)]
                and sources[source_id].chatroom_id == msg.chatroom_id
                and _sender_key(sources[source_id]) == sender
                and _cancellation_matches_quote(msg, sources[source_id])
            ]
            if not matches or (msg.quoted_text and len(matches) != 1):
                continue
            if msg.quoted_text or scope == "latest":
                matches = matches[:1]
            cancelled.update(source_id for source_id in matches if not sources[source_id].replied)
            self.global_store.mark_replied(chat_name, msg, "")

        for source_id in cancelled:
            delivered = retry.delivered.pop(source_id, []) if retry else []
            self.global_store.mark_replied(chat_name, sources[source_id], " | ".join(delivered))
        if cancelled:
            if retry:
                retry.pending = [item for item in retry.pending if id(item.source) not in cancelled]
            self.logger.info("[ReplyRetry] '%s' 收到发起人的取消请求，取消 %d 条消息的待回或补发", chat_name, len(cancelled))

    def _retry_group_replies(
        self, key: tuple[str, Optional[str]], retry: _GroupReplyRetry, history: list[ChatMessage], tick_id: int,
    ) -> None:
        chat_name, chatroom_id = key
        if retry.pending and self._in_send_backoff(chat_name):
            self.logger.info("[ReplyRetry] '%s' 发送失败退避中", chat_name)
            return

        sent = []
        while retry.pending:
            item = retry.pending[0]
            if item.chime_in:
                allowed = (
                    self.generator.is_chime_in_enabled(chat_name)
                    and not self.generator.in_chime_in_quiet_hours(chat_name)
                )
            else:
                allowed = self.generator.is_direct_group_reply_enabled(chat_name)
            if allowed:
                result = self._send_reply_text(chat_name, item.text, tick_id, receipt=item.receipt)
                if not result.success or result.skipped:
                    retry.pending[0] = replace(item, receipt=getattr(result, "text_receipt", None))
                    break
                sent.append(item)
                self.generator.record_group_reply_delivery(
                    chat_name, item.source, item.text, item.chime_in, history, sent_at=getattr(result, "sent_at", None),
                )
                retry.delivered.setdefault(id(item.source), []).append(item.text)
            else:
                self.logger.info("[ReplyRetry] '%s' 对应回复入口已关闭，取消待补发回复", chat_name)
            retry.pending.pop(0)
            if all(other.source is not item.source for other in retry.pending):
                delivered = retry.delivered.get(id(item.source), [])
                self.global_store.mark_replied(chat_name, item.source, " | ".join(delivered))
            if allowed and retry.pending:
                time.sleep(1.5)

        if sent:
            self._record_send_outcome(chat_name, succeeded=True, send_failed=False, unreplied=[])
            sources = [item.source for item in sent]
            self._record_reply_relationships(
                chat_name, True, sources, [item.text for item in sent],
                chatroom_id=chatroom_id, reply_source_messages=sources,
            )
        if not retry.pending or result.skipped:
            self._finish_group_reply_retry(key, retry)
            self._chat_send_failures.pop(chat_name, None)
            self._chat_send_backoff_until.pop(chat_name, None)
        elif self._record_send_outcome(
            chat_name, succeeded=False, send_failed=True, unreplied=[],
            awaiting_confirmation=getattr(result, "awaiting_confirmation", False) is True,
        ):
            self._finish_group_reply_retry(key, retry)

    def _record_reply_relationships(
        self, chat_name: str, is_group: bool, messages: list[ChatMessage], replies: list[str],
        *, chatroom_id: Optional[str] = None, reply_targets: Optional[list[Optional[str]]] = None,
        reply_source_messages: Optional[list[ChatMessage]] = None, voice_mood: Optional[str] = None,
        voice_target: Optional[ChatMessage] = None,
    ) -> None:
        relationship_engine = getattr(self, "relationship_engine", None)
        if relationship_engine is None:
            return
        try:
            negative_handled = relationship_engine.record_replies(
                chat_name, messages, replies, chatroom_id=chatroom_id, reply_targets=reply_targets,
                reply_source_messages=reply_source_messages,
            )
            evaluator = getattr(self, "relationship_evaluator", None)
            if evaluator is not None and (
                not is_group or self._group_feature_enabled(
                    chat_name, "relationship_evaluator", self._relationship_evaluator_global_enabled()
                )
            ):
                evaluator.enqueue_replies(
                    chat_name, messages, replies, chatroom_id=chatroom_id, reply_targets=reply_targets,
                    skip_user_keys=negative_handled, reply_source_messages=reply_source_messages,
                )
            mood_engine = getattr(self, "mood_engine", None)
            if mood_engine is not None:
                from src.reply.relationship_store import make_chat_key, make_user_key

                chat_key = make_chat_key(chat_name, chatroom_id)
                mood_engine.record_bot_reply(chat_key)
                for (event_chat, user_key), event in negative_handled.items():
                    mood_engine.apply_event(event_chat, event, user_key=user_key, summary="越界要求触发拒绝")
                if voice_mood:
                    user_key = make_user_key(voice_target.sender, voice_target.sender_wxid) if voice_target else None
                    mood_engine.apply_voice_mood(chat_key, voice_mood, user_key=user_key)
        except Exception as exc:
            self.logger.warning("[Relationship] 记录互动失败: %s", exc)

    def _update_tick_send_result(self, tick_id: int, replies_sent: list[str], success: bool) -> None:
        """用实际发送结果修正生成阶段预写的 tick 日志。"""
        conn = None
        try:
            import json

            from src.badcase.case_db import get_db
            conn = get_db()._get_conn()
            conn.execute(
                """UPDATE tick_log SET replies_sent_json=?, send_success=?
                   WHERE id=(SELECT MAX(id) FROM tick_log WHERE session_id=? AND tick_id=?)""",
                (json.dumps(replies_sent, ensure_ascii=False), 1 if success else 0, self.session_id, tick_id),
            )
            conn.commit()
        except Exception as e:
            self.logger.warning("tick_log 发送结果更新失败: %s", e)
        finally:
            if conn:
                try:
                    conn.close()
                except Exception as e:
                    self.logger.warning("close tick_log connection failed: %s", e)

    def run_auto(self, interval: float = 5.0) -> None:
        """自动运行主循环"""
        self.running = True
        self._interval = interval
        try:
            while self.running:
                # 个人提醒独立于角色休眠与群聊静默；休眠时也每轮检查。
                try:
                    reminders = getattr(self, "personal_reminder_pusher", None)
                    if reminders is not None:
                        reminders.run_due()
                except Exception as e:
                    self.logger.error(f"个人提醒异常: {e}", exc_info=True)
                if self._check_sleep(datetime.now()):
                    time.sleep(SLEEP_CHECK_SECONDS)
                    continue
                tick_started = time.monotonic()
                try:
                    pusher = getattr(self, "scheduled_pusher", None)
                    if pusher is not None:
                        pusher.run_due()
                except Exception as e:
                    self.logger.error(f"定时推送异常: {e}", exc_info=True)
                try:
                    self.tick()
                except Exception as e:
                    self.logger.error(f"Tick #{self._tick_id} 未捕获异常: {e}", exc_info=True)
                # 每 60 个 tick（约 15 分钟，按 15s 间隔）输出一次 DeepSeek token 统计
                if self._tick_id > 0 and self._tick_id % 60 == 0:
                    from src.utils.qwen_client import QwenClient
                    QwenClient.log_token_stats(self.logger.runtime_logger)
                self._sleep_with_menu_wakeup(max(0.0, interval - (time.monotonic() - tick_started)))
        finally:
            reminders = getattr(self, "personal_reminder_pusher", None)
            if reminders is not None:
                reminders.close()
            rel_eval = getattr(self, "relationship_evaluator", None)
            if rel_eval is not None:
                rel_eval.stop(flush=False)
            rel_engine = getattr(self, "relationship_engine", None)
            if rel_engine is not None:
                rel_engine.store.close()
            mood_engine = getattr(self, "mood_engine", None)
            if mood_engine is not None:
                mood_engine.store.close()
            menu_flow = getattr(self, "menu_flow", None)
            if menu_flow is not None and hasattr(menu_flow, "shutdown"):
                menu_flow.shutdown()

    def _menu_flow_chat_allowed(self, chat_name: str) -> bool:
        return (
            self._group_feature_enabled(chat_name, "menu_flow", self._menu_flow_global_enabled())
            and (not self.sender.silent_mode or self.sender.in_silent_whitelist(chat_name))
            and _normalize_chat_name(chat_name) not in {_normalize_chat_name(c) for c in self.no_reply_chats}
        )

    def _sleep_with_menu_wakeup(self, duration: float) -> None:
        """在主循环空闲等待期间响应菜单后台推流唤醒，第一时间在主线程发出微信消息。"""
        menu_flow = getattr(self, "menu_flow", None)
        if menu_flow is None or not hasattr(menu_flow, "wait_for_outbound"):
            if duration > 0:
                time.sleep(duration)
            return
        deadline = time.monotonic() + max(0.0, duration)
        while self.running:
            if menu_flow.has_pending_outbound():
                try:
                    delivered = menu_flow.poll_all(self._menu_flow_chat_allowed)
                except Exception as exc:
                    self.logger.error(f"菜单后台推流投递异常: {exc}", exc_info=True)
                    delivered = False
                if not delivered and menu_flow.has_pending_outbound():
                    # 发送失败时退避到下一轮 tick，避免在空闲等待里紧循环狂试微信 UI
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not menu_flow.wait_for_outbound(remaining):
                break

    def _check_sleep(self, now: datetime) -> bool:
        """返回当前是否休眠；进入/醒来时记日志，醒来时开始「积压消息不回复」。"""
        asleep = not getattr(self, "ignore_sleep_hours", False) and in_sleep_window(
            getattr(self, "sleep_window", None), now,
        )
        was_asleep = getattr(self, "_asleep", False)
        if asleep and not was_asleep:
            self.logger.info("💤 进入休眠，停止轮询和定时推送")
        elif not asleep and was_asleep:
            self.logger.info("☀️ 醒来，恢复轮询；各聊天第一次看到的积压消息不回复")
            self._woke_at = time.monotonic()
            self._woke_at_ts = now.timestamp()
            self._backlog_skipped_chats = set()
        self._asleep = asleep
        return asleep

    def _skip_wake_backlog(self, chat_name: str, unreplied: list) -> list:
        """醒来后 WAKE_BACKLOG_SECONDS 内，每个聊天第一次合并出的未回复消息视为夜里积压，标记已读不回复。

        识别出了时间（timestamp 非空）且 create_time 晚于醒来的消息保留，其余视为积压。
        没识别出时间时 create_time 是识别时刻（smart_pipeline 兜底），不能据此判断。
        """
        woke_at = getattr(self, "_woke_at", None)
        if (woke_at is None or not unreplied
                or chat_name in self._backlog_skipped_chats
                or time.monotonic() - woke_at > WAKE_BACKLOG_SECONDS):
            return unreplied
        self._backlog_skipped_chats.add(chat_name)
        woke_ts = getattr(self, "_woke_at_ts", None)
        backlog, keep = [], []
        for msg in unreplied:
            ct = getattr(msg, "create_time", None)
            is_new = (woke_ts is not None and bool(getattr(msg, "timestamp", None))
                      and isinstance(ct, (int, float)) and ct >= woke_ts)
            (keep if is_new else backlog).append(msg)
        for msg in backlog:
            self.global_store.mark_replied(chat_name, msg, "")
        if backlog:
            self.logger.info(f"☀️ 醒来后跳过 '{chat_name}' 的 {len(backlog)} 条积压消息")
        return keep

    _SERVICE_ACCOUNT_NAMES = {"服务号", "订阅号", "公众号"}

    def _recover_from_non_chat_view(self, result: PerceptionResult) -> bool:
        """当当前视图为服务号/订阅号/公众号列表时，点击左上角返回按钮回到聊天视图。

        检测依据：
        1. layout 层识别到标题栏包含"服务号/订阅号/公众号"字样；
        2. fallback：API/OCR 返回的 chat_name 本身就是这三个名称之一。
        只在明确识别为该视图时才点击返回，避免在其他非聊天视图误操作。
        """
        is_service = result.is_service_account_list
        if not is_service:
            # API 路径（如 SmartPipeline）可能更准确地识别出 chat_name='服务号'
            chat_name = _normalize_chat_name(result.chat_name or "")
            if chat_name in self._SERVICE_ACCOUNT_NAMES:
                is_service = True
        if not is_service:
            return False

        # 冷却：避免连续 tick 高频点击返回
        now = time.time()
        if getattr(self, '_last_recovery_time', 0) and now - self._last_recovery_time < 3.0:
            self.logger.info("[Recovery] 恢复冷却中，跳过本次返回")
            return False

        window_rect = result.window_rect
        scale_factor = result.scale_factor
        if window_rect is None:
            self.logger.warning("[Recovery] window_rect 为空，无法点击返回")
            return False

        self.logger.warning("[Recovery] 检测到服务号/公众号列表，点击左上角返回按钮")
        try:
            clicker = ChatListClicker(window_rect, scale_factor)
            with self._window_lock:
                clicked = clicker.click_back_button()
            if clicked:
                self._last_recovery_time = time.time()
                self.logger.info("[Recovery] 返回按钮已点击，等待下一轮重新感知")
                return True
            self.logger.warning("[Recovery] 点击返回按钮失败")
            return False
        except Exception as e:
            self.logger.warning(f"[Recovery] 点击返回按钮异常: {e}")
            return False

    def _wait_for_burst(self, chat_name: str, to_reply: list, now: Optional[float] = None) -> bool:
        """没 @、没提到我、没引用的群消息：最新一条看到不足 BURST_QUIET_SECONDS 秒、且最早一条不足 BURST_MAX_WAIT_SECONDS 秒时先不回。"""
        now = time.monotonic() if now is None else now
        first_seen = getattr(self, "_first_seen", None)
        if first_seen is None:
            first_seen = self._first_seen = {}
        seen = first_seen.get(chat_name, {})
        seen = {id(m): seen.get(id(m), now) for m in to_reply}
        first_seen[chat_name] = seen
        if not seen or any(mentions_bot(m.text) or getattr(m, "quoted_text", "") for m in to_reply):
            return False
        return now - max(seen.values()) < BURST_QUIET_SECONDS and now - min(seen.values()) < BURST_MAX_WAIT_SECONDS

    def _start_online_silence(self, chat_name: str, replied_to: list) -> None:
        """回复里答应了上线（go_online）且这批消息里有朧月发的话，开始随机 20–30 分钟静默。"""
        if not any(is_buddy(m.sender) for m in replied_to):
            self.logger.info("🎮 回复带 go_online 但本批没有朧月的消息，忽略")
            return
        minutes = random.uniform(*ONLINE_SILENCE_MINUTES)
        self._online_until[chat_name] = time.monotonic() + minutes * 60
        until = datetime.fromtimestamp(time.time() + minutes * 60)
        self.logger.info(f"🎮 答应朧月上线，'{chat_name}' 静默到 {until:%H:%M}（{minutes:.0f} 分钟）")

    def _filter_online_silence(self, chat_name: str, unreplied: list, to_reply: list) -> list:
        """静默期内只保留朧月 @ 囡囡的消息；其余未回复消息标记已处理，静默结束后也不补回。"""
        until = getattr(self, "_online_until", {}).get(chat_name)
        if until is None:
            return to_reply
        if time.monotonic() >= until:
            del self._online_until[chat_name]
            self.logger.info(f"🎮 '{chat_name}' 上线静默结束，恢复正常回复")
            return to_reply
        allowed = [m for m in to_reply if is_buddy(m.sender) and is_at_bot(m.text)]
        allowed_ids = {id(m) for m in allowed}
        skipped = [m for m in unreplied if id(m) not in allowed_ids]
        for msg in skipped:
            self.global_store.mark_replied(chat_name, msg, "")
        if skipped:
            self.logger.info(f"🎮 上线静默中，跳过 '{chat_name}' 的 {len(skipped)} 条消息")
        return allowed

    def _switch_allowed(self, name: str) -> bool:
        """免回复聊天不切换；静默模式下非白名单聊天也不切换（避免点开并上传无关聊天的截图）。"""
        if _normalize_chat_name(name) in {_normalize_chat_name(c) for c in self.no_reply_chats}:
            return False
        return not (self.sender.silent_mode and not self.sender.in_silent_whitelist(name))

    def _try_switch_to_unread_chat(self, result: PerceptionResult) -> str:
        """检测到其他聊天有未读时，切换到未读数最多的那个。

        WeFlow 模式下优先使用 API 轮询检测未读（比 OCR 识别角标更可靠）。
        防抖：10 秒内不重复切换同一个目标，防止反复点击导致右侧折叠。
        """
        if not getattr(self, 'enable_chat_switch', True):
            return ""

        current_chat = _normalize_chat_name(result.chat_name)
        study_quiz = getattr(self, "study_quiz_flow", None)
        if study_quiz is not None and study_quiz.pending_for(current_chat):
            return ""
        target_name = ""
        target_unread: int | str = 0

        # ===== WeFlow 模式：API 轮询检测未读 =====
        if self._weflow_mode in ("weflow", "hybrid"):
            try:
                weflow = getattr(self.perception, '_weflow_pipeline', None)
                self.logger.info(f"[WeFlow] 切换检测: weflow={weflow is not None}, initialized={getattr(weflow, '_initialized', False)}")
                if weflow and weflow._initialized:
                    unread_chats = weflow.check_unread_all()
                    self.logger.info(f"[WeFlow] check_unread_all 返回 {len(unread_chats)} 个未读")
                    # 过滤当前聊天和免回复列表
                    for item in unread_chats:
                        name = _normalize_chat_name(item["name"])
                        self.logger.info(f"[WeFlow] 未读候选: {name} ({item['unread_count']}条), current={current_chat}")
                        if name == current_chat:
                            continue
                        if not self._switch_allowed(item["name"]):
                            continue
                        target_name = item["name"]
                        target_unread = item["unread_count"]
                        break
                    if target_name:
                        self.logger.info(f"[WeFlow] 检测到未读: {target_name} ({target_unread}条)")
            except Exception as e:
                self.logger.warning(f"[WeFlow] 未读检测失败: {e}")

        # ===== OCR fallback：截图识别未读角标 =====
        # WeFlow 模式下：API 已经检测过未读，如果 API 返回空（没有未读），
        # 直接信任 API，不 fallback 到 OCR（OCR 在小窗口中误识别率太高，会导致无限切换）
        # 但仅在 WeFlow 实际已初始化且执行了检测时才信任结果
        if self._weflow_mode in ("weflow", "hybrid"):
            weflow = getattr(self.perception, '_weflow_pipeline', None)
            if weflow and weflow._initialized and not target_name:
                return ""

        if not target_name:
            chat_list_items = result.chat_list_items
            if not chat_list_items:
                return ""

            unread_items = [
                item for item in chat_list_items
                if item.unread_count
                and _normalize_chat_name(item.nickname) != current_chat
                and self._switch_allowed(item.nickname)
            ]
            if not unread_items:
                return ""

            # 优先选择未读数最多的
            unread_items.sort(key=lambda item: int(item.unread_count) if item.unread_count.isdigit() else 0, reverse=True)
            target = unread_items[0]
            target_name = target.nickname
            target_unread = target.unread_count

        if not target_name:
            return ""

        target_norm = _normalize_chat_name(target_name)

        # 防抖：10 秒内不重复切换同一个目标
        now = time.time()
        if target_norm == self._last_switch_target and (now - self._last_switch_time) < self._switch_debounce_seconds:
            self.logger.info(f"[WeFlow] 防抖: {target_name} 最近已切换，跳过")
            return ""

        window_rect = result.window_rect
        scale_factor = result.scale_factor
        if window_rect is None:
            self.logger.info("[WeFlow] window_rect 为 None，无法切换")
            return ""

        clicker = ChatListClicker(window_rect, scale_factor)

        # WeFlow 模式：在截图的 chat_list_items 中找匹配的 rect
        target_item = None
        if self._weflow_mode in ("weflow", "hybrid"):
            weflow = getattr(self.perception, '_weflow_pipeline', None)
            for item in result.chat_list_items:
                # 1) 直接昵称匹配
                if _normalize_chat_name(item.nickname) == target_norm:
                    target_item = item
                    self.logger.info(f"[WeFlow] chat_list_items 昵称匹配 '{target_name}'")
                    break
                # 2) talker 匹配（API 返回的是 talker/wxid，OCR 显示的是昵称）
                if weflow:
                    item_talker = weflow._resolve_talker(item.nickname)
                    if item_talker and _normalize_chat_name(item_talker) == target_norm:
                        target_item = item
                        self.logger.info(f"[WeFlow] chat_list_items talker 匹配 '{target_name}' via '{item.nickname}'")
                        break
            if target_item is None:
                self.logger.info(f"[WeFlow] chat_list_items 中无匹配 '{target_name}' 的项，共 {len(result.chat_list_items)} 个")

        # fallback 1: OCR 列表中的第一个未读项
        if target_item is None:
            unread_items = [
                item for item in result.chat_list_items
                if item.unread_count and _normalize_chat_name(item.nickname) != current_chat
                and self._switch_allowed(item.nickname)
            ]
            self.logger.info(f"[WeFlow] chat_list_items 未读项: {len(unread_items)}/{len(result.chat_list_items)}")
            if unread_items:
                target_item = unread_items[0]
                target_name = target_item.nickname
                target_unread = target_item.unread_count
            elif result.chat_list_items and self._weflow_mode in ("weflow", "hybrid"):
                # fallback 2: WeFlow 检测到未读但 OCR 列表中无未读标记，尝试点击列表第一项
                #（WeFlow 已知有未读，但 OCR 未识别到角标，可能是小窗口中角标太小）
                target_item = result.chat_list_items[0]
                self.logger.info(f"[WeFlow] 未读 '{target_name}' 无精确 rect，尝试点击列表第一项 '{target_item.nickname}'")

        if target_item is None:
            self.logger.info(f"[WeFlow] 无法找到可点击的列表项，chat_list_items={len(result.chat_list_items)}")
            return ""
        if not self._switch_allowed(target_item.nickname):
            self.logger.info(f"[WeFlow] '{target_item.nickname}' 不在白名单或属于免回复聊天，不切换")
            return ""

        self.logger.info(f"[WeFlow] 准备点击 '{target_item.nickname}' at ({target_item.rect.x},{target_item.rect.y})")
        with self._window_lock:
            clicked = clicker.click_item(target_item)
        if not clicked:
            self.logger.info(f"[WeFlow] 点击失败: '{target_item.nickname}'")
            return ""

        # 不再做点击后二次截图验证，依赖 5 秒 tick 兜底：
        # 若误点进服务号/公众号列表，下一轮 tick 会识别并触发返回按钮。
        self._last_switch_target = target_norm
        self._last_switch_time = now
        self.logger.info(f"🔄 切换聊天: {target_name!r} (未读 {target_unread})")
        self.debug_logger.log_bot_decision(switch_target=target_name, switch_reason=f"未读 {target_unread}")
        return target_name

    def _try_send_voice_reply(self, chat_name: str, decision: VoiceDecision) -> ActionResult:
        """回复语音：静默白名单检查 → 校验当前窗口就是该群 → 合成并发送。任一步失败返回失败，由调用方改发文字。"""
        if getattr(self, "_voice_sender", None) is not None:
            self._voice_sender.last_pressed = False  # 清掉上一次的标记，避免本次早退时被误判为已开始录音
        if self.sender.silent_mode and not self.sender.in_silent_whitelist(chat_name):
            return ActionResult(success=False, error="静默模式非白名单，不发语音")
        try:
            with self._window_lock:
                if not self._prepare_send_target(chat_name):
                    return ActionResult(success=False, error="无法校验目标聊天")
                if not ChatOpener(self.perception).is_current(chat_name):  # 只读校验，不切换会话
                    return ActionResult(success=False, error="当前窗口校验失败")
                if getattr(self, "_voice_sender", None) is None:
                    from src.action.voice_sender import VoiceSender
                    self._voice_sender = VoiceSender()
                tune = {"rate": decision.rate, "style": decision.style}
                return self._voice_sender.send(decision.text, decision.mood, **{k: v for k, v in tune.items() if v is not None})
        except Exception as e:  # 语音是附加能力，任何异常都改发文字
            return ActionResult(success=False, error=str(e))

    def _send_voice_line(self, line: dict) -> ActionResult:
        """定时推送的语音：合成并发到微信当前窗口（调用方已打开并校验群）。"""
        if getattr(self, "_voice_sender", None) is None:
            from src.action.voice_sender import VoiceSender
            self._voice_sender = VoiceSender()
        tune = {k: v for k, v in line.items() if k not in ("text", "mood")}
        return self._voice_sender.send(line["text"], line["mood"], **tune)

    def _skip_source_startup_backlog(self, chat_name, messages):
        """旧 DB 中遗留的未回复消息也不能在切换来源/重启时补回。"""
        if getattr(self.perception, "source_name", None) != "tracememo":
            return messages
        fresh = []
        for msg in messages:
            if msg.create_time is None or msg.create_time < self.perception.started_at:
                self.global_store.mark_replied(chat_name, msg, "(启动前历史，不补回)")
            else:
                fresh.append(msg)
        return fresh

    def _prepare_send_target(self, chat_name: str) -> bool:
        if getattr(self.perception, "source_name", None) != "tracememo":
            return True
        if not chat_name:
            return False
        if self.sender.silent_mode and not self.sender.in_silent_whitelist(chat_name):
            return False
        try:
            return ChatOpener(self.perception).open(chat_name)
        except Exception:
            self.logger.warning("无法打开或校验目标聊天，取消发送")
            return False

    def _send_personal_reminder_file(self, chat_name: str, path: Path) -> ActionResult:
        return self._send_personal_reminder(chat_name, "", file_path=path)

    def _send_personal_reminder(self, chat_name: str, text: str, *, file_path: Path | None = None) -> ActionResult:
        """仅向个人提醒配置的会话发送，使用独立白名单，不改变群聊发送规则。"""
        with self._window_lock:
            config = self.personal_reminder_pusher.config
            if not config.enabled or not config.target or chat_name != config.target:
                return ActionResult(False, error="不在个人提醒指定会话中")
            opener = ChatOpener(self.perception)
            if not opener.open(chat_name):
                return ActionResult(False, error="无法打开或校验个人提醒会话")
            # 对个人会话再做完整名称校验，不接受群标题的首尾缺字容错。
            if not any(_normalize_chat_name(title) == _normalize_chat_name(chat_name) for title in opener._titles()):
                return ActionResult(False, error="个人提醒会话名称不完全匹配")
            if self._personal_reminder_sender is None:
                self._personal_reminder_sender = WeChatMessageSender(
                    silent_mode=True, automation=self.sender.automation,
                    outgoing_text_snapshot=self._outgoing_text_snapshot,
                    visible_text_snapshot=self._visible_outgoing_text_snapshot,
                    window_lock=self._window_lock,
                )
            sender = self._personal_reminder_sender
            sender._silent_whitelist = {config.target}
            if file_path is not None:
                return sender.send_file(str(file_path), chat_name=chat_name)
            return sender.send(text, chat_name=chat_name)

    def _send_text(self, chat_name: str, text: str, *, receipt: TextSendReceipt | None = None) -> ActionResult:
        with self._window_lock:
            if not self._prepare_send_target(chat_name):
                return ActionResult(
                    False, error="无法打开或校验目标聊天", text_receipt=receipt,
                    awaiting_confirmation=receipt is not None and getattr(self.perception, "source_name", None) == "tracememo",
                )
            if receipt is not None:
                return self.sender.send(text, chat_name=chat_name, receipt=receipt)
            return self.sender.send(text, chat_name=chat_name)

    def _outgoing_text_snapshot(self, chat_name: str, text: str, since: int) -> Counter:
        """Count matching outgoing messages without consuming new incoming messages."""
        if getattr(self.perception, "source_name", None) == "tracememo":
            messages = self.perception.recent_group_messages_by_name(chat_name, since)
            if messages is not None:
                identities = {
                    ("local", msg.local_id) if msg.local_id is not None else ("server", msg.server_id)
                    for msg in messages if msg.sender_type == SenderType.SELF and msg.message_type == "text"
                    and msg.create_time is not None and msg.create_time >= since
                    and WeChatMessageSender._clipboard_text_matches(text, msg.text)
                }
                return Counter(identities)
        return self._visible_outgoing_text_snapshot(chat_name, text)

    def _visible_outgoing_text_snapshot(self, chat_name: str, text: str) -> Counter:
        from src.message.extractor import MessageExtractor

        capture = self.perception.capture.capture()
        layout_parser = self.perception.layout
        layout = layout_parser.parse(self.perception.ocr.recognize(capture.image_path), capture.image_path)
        if not title_matches(layout.chat_name or "", chat_name):
            raise RuntimeError("无法确认当前微信聊天")
        messages = MessageExtractor(layout_parser.profile).extract(layout)
        return Counter(
            "visible" for msg in messages if msg.sender_type == SenderType.SELF and msg.message_type == "text"
            and _visible_text_matches(text, msg.text)
        )

    def send_to_chat(self, chat_name: str, text: str, *, receipt: TextSendReceipt | None = None) -> ActionResult:
        """外部系统调用此接口主动发消息到指定聊天。"""
        result = self._send_text(chat_name, text, receipt=receipt) if receipt else self._send_text(chat_name, text)
        if result.success:
            norm = _normalize_chat_name(chat_name)
            # 创建一条虚拟的已回复消息记录，放入 pending 等感知层确认
            from src.models.base import ChatMessage, SenderType
            msg = ChatMessage(
                text=text, sender="自己", sender_type=SenderType.SELF,
                chat_name=norm, replied=True, reply_text=text, reply_time=time.time()
            )
            state = self.global_store.chats.get(norm)
            if state is not None:
                state.pending_self_messages.append(msg)
                self.logger.info("[Pending] %s 记录 pending self 消息 (pending 队列长度=%d): %.60s",
                                     norm, len(state.pending_self_messages), text)
        return result
