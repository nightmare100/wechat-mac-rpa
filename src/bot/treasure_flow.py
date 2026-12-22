"""藏宝图指令：先于关键词流程，按人和群各自接收接下来的 3 张图片。"""
import logging
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from src.models.base import ActionResult, ChatMessage, SenderType
from src.treasure_map.models import CoverTemplateError, CoveredTreasureMapError, TreasureMapError
from src.treasure_map.overlay import render_prediction_image
from src.utils.chat_utils import _normalize_chat_name

_LOG = logging.getLogger(__name__)
_UPLOAD_GRACE_SECONDS = 120
COMMANDS = {"藏宝图预测": "predict", "藏宝图添加": "add"}
IMAGE_SLOTS = 3
ADD_IMAGE_SLOTS = 5
_SLOTS = {
    "predict": IMAGE_SLOTS,
    "add": ADD_IMAGE_SLOTS,
}
_ACK = {
    "predict": f"收到，请发送接下来的 {IMAGE_SLOTS} 张藏宝图（建议发原图）",
    "add": f"收到，请发送接下来的 {ADD_IMAGE_SLOTS} 张要收录的藏宝图",
}


@dataclass
class _Session:
    mode: str
    remaining: int
    after: tuple[int, int]


def _delivered(result: ActionResult) -> bool:
    return bool(result.success or result.skipped or (result.error or "").startswith("静默模式"))


def _stamp(message: ChatMessage) -> tuple[int, int]:
    return (message.create_time or 0, message.local_id or 0)


def _person(chat_name: str, message: ChatMessage) -> tuple[str, str]:
    chat = message.chatroom_id or _normalize_chat_name(chat_name)
    sender = message.sender_wxid or message.sender
    return (chat, sender)


def _command(message: ChatMessage) -> str | None:
    if message.sender_type != SenderType.OTHER or message.message_type not in ("text", ""):
        return None
    body = re.sub(r"@[^\s\u2005]+", "", message.text or "")
    body = re.sub(r"\s+", "", body)
    return COMMANDS.get(body)


def _format_prediction_reply(board, prediction: dict) -> str:
    recommended = prediction.get("recommendedCells") or []
    if not recommended:
        return "当前没有可推荐的格子"
    coords = "  ".join(
        f"{idx + 1}. 第{item['row'] + 1}行第{item['col'] + 1}列"
        for idx, item in enumerate(recommended)
    )
    if prediction.get("method") == "historical_conditional":
        detail = f"历史条件匹配（相符布局 {prediction.get('matchedMapCount', 0)} 组）"
    else:
        detail = "相符布局不足，按位置先验排序"
    if board.conflicts or (not board.cover_candidates and not board.complete):
        detail += "；部分格子识别有冲突，建议发原图"
    return f"推荐挖掘：{coords}\n{detail}"


class TreasureFlow:
    def __init__(self, service, fetch_image, send_text, send_image, mark_replied):
        self.service = service
        self.fetch_image = fetch_image
        self.send_text = send_text
        self.send_image = send_image
        self.mark_replied = mark_replied
        self.sessions: dict[tuple[str, str], _Session] = {}
        self._uploads: deque[tuple[float, TemporaryDirectory]] = deque()

    def handle(self, chat_name: str, messages: list[ChatMessage]) -> bool:
        now = monotonic()
        while self._uploads and self._uploads[0][0] <= now:
            _, folder = self._uploads.popleft()
            folder.cleanup()
        handled = False
        for message in sorted(messages, key=_stamp):
            command = _command(message)
            key = _person(chat_name, message)
            if command:
                self.sessions[key] = _Session(command, _SLOTS[command], _stamp(message))
                if not self._deliver_text(chat_name, _ACK[command]):
                    return True
                self.mark_replied(chat_name, message, _ACK[command])
                handled = True
                continue
            session = self.sessions.get(key)
            if session is None or message.message_type != "image" or _stamp(message) <= session.after:
                continue
            if not self._consume_image(chat_name, message, session):
                return True
            handled = True
            if session.remaining <= 0:
                self.sessions.pop(key, None)
        return handled

    def _consume_image(self, chat_name: str, message: ChatMessage, session: _Session) -> bool:
        fetched = self.fetch_image(message)
        path = Path(fetched) if fetched else None
        try:
            if path is None:
                reply = "这张图片读不到"
                sent = self._deliver_text(chat_name, reply)
            elif session.mode == "predict":
                reply, sent = self._predict(chat_name, path)
            else:
                reply, sent = self._add(chat_name, path)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        if not sent:
            return False
        self.mark_replied(chat_name, message, reply)
        session.remaining -= 1
        return True

    def _predict(self, chat_name: str, path: Path) -> tuple[str, bool]:
        try:
            pixels, board, prediction = self.service.predict_image(path)
        except CoverTemplateError as exc:
            reply = str(exc)
            return reply, self._deliver_text(chat_name, reply)
        except TreasureMapError as exc:
            message = str(exc)
            reply = message if "build-model" in message else f"{message}（建议发原图重试）"
            return reply, self._deliver_text(chat_name, reply)

        reply = _format_prediction_reply(board, prediction)
        if not self._deliver_text(chat_name, reply):
            return reply, False
        if not (prediction.get("recommendedCells") or []):
            return reply, True
        return self._deliver_prediction_image(chat_name, pixels, board, prediction, reply)

    def _add(self, chat_name: str, path: Path) -> tuple[str, bool]:
        try:
            if hasattr(self.service, "add_image"):
                result, refreshed = self.service.add_image(path)
            else:
                result, refreshed = self.service.add(path), False
        except (CoveredTreasureMapError, CoverTemplateError) as exc:
            reply = str(exc)
            return reply, self._deliver_text(chat_name, reply)
        except TreasureMapError:
            reply = "这张藏宝图处理失败"
            return reply, self._deliver_text(chat_name, reply)
        if result.status == "duplicate":
            reply = "已重复"
        elif refreshed:
            reply = "已加入（新增满 10 张，已触发 SQLite 采样数据更新）"
        else:
            reply = "已加入"
        return reply, self._deliver_text(chat_name, reply)

    def _deliver_text(self, chat_name: str, text: str) -> bool:
        return _delivered(self.send_text(chat_name, text))

    def _deliver_prediction_image(
        self, chat_name: str, pixels, board, prediction: dict, reply: str
    ) -> tuple[str, bool]:
        try:
            folder = TemporaryDirectory(prefix="treasure-map-")
            target = Path(folder.name) / "藏宝图预测.png"
            render_prediction_image(pixels, board, prediction, target)
        except (OSError, TreasureMapError):
            _LOG.exception("藏宝图预测回图生成失败")
            fallback = "藏宝图预测回图生成失败"
            return fallback, self._deliver_text(chat_name, fallback)
        try:
            return reply, _delivered(self.send_image(chat_name, target))
        finally:
            # WeChat can still be reading the pasted file after the send call returns.
            self._uploads.append((monotonic() + _UPLOAD_GRACE_SECONDS, folder))
