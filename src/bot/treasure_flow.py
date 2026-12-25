"""藏宝图指令：先于关键词流程，按人和群各自接收接下来的 3 张图片。"""
import logging
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from src.models.base import ActionResult, ChatMessage, SenderType
from src.treasure_map.models import (
    CoverTemplateError,
    CoveredTreasureMapError,
    LowResolutionImageError,
    TreasureMapError,
)
from src.treasure_map.overlay import render_prediction_image
from src.utils.chat_utils import _normalize_chat_name

_LOG = logging.getLogger(__name__)
_UPLOAD_GRACE_SECONDS = 120
_SESSION_TTL_SECONDS = 180
COMMANDS = {"藏宝图预测": "predict", "藏宝图添加": "add"}
IMAGE_SLOTS = 3
ADD_IMAGE_SLOTS = 10
_SLOTS = {
    "predict": IMAGE_SLOTS,
    "add": ADD_IMAGE_SLOTS,
}


@dataclass
class _Session:
    mode: str
    remaining: int
    after: tuple[int, int]
    remaining_digs: int | None = None
    expires_at: float = 0.0


def _delivered(result: ActionResult) -> bool:
    return bool(result.success or result.skipped or (result.error or "").startswith("静默模式"))


def _stamp(message: ChatMessage) -> tuple[int, int]:
    return (message.create_time or 0, message.local_id or 0)


def _person(chat_name: str, message: ChatMessage) -> tuple[str, str]:
    chat = message.chatroom_id or _normalize_chat_name(chat_name)
    sender = message.sender_wxid or message.sender
    return (chat, sender)


def _command(message: ChatMessage) -> tuple[str, int | None] | None:
    if message.sender_type != SenderType.OTHER or message.message_type not in ("text", ""):
        return None
    body = re.sub(r"@[^\s\u2005]+", "", message.text or "")
    body = re.sub(r"\s+", "", body)
    if body in COMMANDS:
        return COMMANDS[body], None
    matched = re.fullmatch(r"藏宝图预测(\d{1,3})", body)
    if matched:
        digs = int(matched.group(1))
        if 1 <= digs <= 120:
            return "predict", digs
    return None


def _format_prediction_reply(board, prediction: dict, remaining_digs: int | None = None) -> str:
    recommended = prediction.get("recommendedCells") or []
    if not recommended:
        return "当前没有可推荐的格子"
    coords = "  ".join(
        f"{idx + 1}. 第{item['row'] + 1}行第{item['col'] + 1}列"
        for idx, item in enumerate(recommended)
    )
    method = prediction.get("method")
    posterior = prediction.get("templatePosterior")
    matched = prediction.get("matchedMapCount", 0)
    if method == "template_match":
        conf_text = f"，置信度 {posterior * 100:.0f}%" if isinstance(posterior, (int, float)) else ""
        detail = f"命中图库模板（相符布局 {matched} 组{conf_text}）"
    elif method == "template_blend":
        prob_text = f"，在库概率 {posterior * 100:.0f}%" if isinstance(posterior, (int, float)) else ""
        detail = f"模板匹配 + 空间推理融合（相符布局 {matched} 组{prob_text}）"
    elif method == "exact_cover_ipf":
        detail = "精确覆盖空间推理（结合已翻开物品与格局约束）"
    elif method == "historical_conditional":
        detail = f"历史条件匹配（相符布局 {matched} 组）"
    elif method == "experimental_constraints":
        detail = "空间约束推理（结合已翻开物品与空格）"
    else:
        detail = "相符布局不足，按位置先验排序"
    if remaining_digs == 1:
        detail += "；剩余 1 刀（单步最高概率）"
    elif remaining_digs is not None and remaining_digs > 1:
        detail += f"；剩余 {remaining_digs} 刀"
    if board.conflicts or (not board.cover_candidates and not board.complete):
        detail += "；部分格子识别有冲突，建议发原图"
    return f"推荐挖掘：{coords}\n{detail}"


@dataclass
class _AddOutcome:
    message: ChatMessage
    kind: str  # "added" | "duplicate" | "covered" | "error" | "unreadable"
    detail: str
    refreshed: bool = False


def _format_add_batch(outcomes: list[_AddOutcome], sample_stats: dict[str, int] | None = None) -> str:
    refreshed = any(item.refreshed for item in outcomes)
    added = sum(1 for item in outcomes if item.kind == "added")
    threshold = int((sample_stats or {}).get("refresh_threshold") or 50)
    if refreshed:
        suffix = f"（新增满 {threshold} 张，已触发 SQLite 采样数据更新）"
    elif added > 0 and sample_stats:
        pending = int(sample_stats.get("pending_refresh") or 0)
        suffix = f"（待更新 {pending}/{threshold}）" if threshold > 0 else ""
    else:
        suffix = ""
    if len(outcomes) == 1:
        only = outcomes[0]
        if only.kind == "added":
            return f"已加入 1 张藏宝图{suffix}"
        return only.detail
    counts = {
        kind: sum(1 for item in outcomes if item.kind == kind)
        for kind in ("added", "duplicate", "covered", "low_res", "error", "unreadable")
    }
    labels = (
        ("added", "已加入", "张藏宝图"),
        ("duplicate", "已重复", "张"),
        ("covered", "未全开", "张"),
        ("low_res", "缩略图跳过", "张"),
        ("error", "处理失败", "张"),
        ("unreadable", "读取失败", "张"),
    )
    parts = [f"{label} {counts[kind]} {unit}" for kind, label, unit in labels if counts[kind]]
    if len(parts) == 1:
        return f"{parts[0]}{suffix}"
    return f"处理完成（共 {len(outcomes)} 张）：{'，'.join(parts)}{suffix}"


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
        expired = [key for key, session in self.sessions.items() if session.expires_at <= now]
        for key in expired:
            self.sessions.pop(key, None)
        handled = False
        pending_adds: dict[tuple[str, str], list[_AddOutcome]] = {}
        for message in sorted(messages, key=_stamp):
            parsed = _command(message)
            key = _person(chat_name, message)
            if parsed:
                command, remaining_digs = parsed
                if key in pending_adds:
                    if not self._flush_add_batch(chat_name, key, pending_adds.pop(key)):
                        return True
                    handled = True
                self.sessions[key] = _Session(
                    command, _SLOTS[command], _stamp(message), remaining_digs, now + _SESSION_TTL_SECONDS
                )
                self.mark_replied(chat_name, message, "")
                handled = True
                continue
            session = self.sessions.get(key)
            if session is None or message.message_type != "image" or _stamp(message) <= session.after:
                continue
            if session.mode == "add":
                batch = pending_adds.setdefault(key, [])
                if len(batch) >= session.remaining:
                    continue
                batch.append(self._process_add_image(chat_name, message))
                continue
            if not self._consume_image(chat_name, message, session):
                return True
            handled = True
            if session.remaining <= 0:
                self.sessions.pop(key, None)
        for key, outcomes in pending_adds.items():
            if not self._flush_add_batch(chat_name, key, outcomes):
                return True
            handled = True
        return handled

    def _consume_image(self, chat_name: str, message: ChatMessage, session: _Session) -> bool:
        path = None
        low_res = False
        try:
            fetched = self.fetch_image(message)
            path = Path(fetched) if fetched else None
            if path is None:
                reply = "这张图片读不到"
                sent = self._deliver_text(chat_name, reply)
            else:
                reply, sent = self._predict(chat_name, path, session.remaining_digs)
        except LowResolutionImageError as exc:
            low_res = True
            reply = str(exc)
            sent = self._deliver_text(chat_name, reply)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        if not sent:
            return False
        self.mark_replied(chat_name, message, reply)
        if not low_res:
            session.remaining -= 1
        session.expires_at = monotonic() + _SESSION_TTL_SECONDS
        return True

    def _process_add_image(self, chat_name: str, message: ChatMessage) -> _AddOutcome:
        path = None
        try:
            fetched = self.fetch_image(message)
            path = Path(fetched) if fetched else None
            if path is None:
                return _AddOutcome(message, "unreadable", "这张图片读不到")
            if hasattr(self.service, "add_image"):
                notify = lambda text: self._deliver_text(chat_name, text)
                try:
                    result, refreshed = self.service.add_image(path, on_refresh_complete=notify)
                except TypeError:
                    result, refreshed = self.service.add_image(path)
            else:
                result, refreshed = self.service.add(path), False
        except LowResolutionImageError as exc:
            return _AddOutcome(message, "low_res", str(exc))
        except CoveredTreasureMapError as exc:
            return _AddOutcome(message, "covered", str(exc))
        except CoverTemplateError as exc:
            return _AddOutcome(message, "error", str(exc))
        except TreasureMapError as exc:
            _LOG.warning("藏宝图添加处理失败（msg=%s）：%s", message.server_id or message.local_id, exc)
            return _AddOutcome(message, "error", "这张藏宝图处理失败")
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        if result.status == "duplicate":
            return _AddOutcome(message, "duplicate", "已重复")
        return _AddOutcome(message, "added", "已加入", refreshed=refreshed)

    def _flush_add_batch(self, chat_name: str, key: tuple[str, str], outcomes: list[_AddOutcome]) -> bool:
        if not outcomes:
            return True
        sample_stats = None
        if any(item.kind == "added" for item in outcomes) and hasattr(self.service, "sample_stats"):
            try:
                sample_stats = self.service.sample_stats()
            except Exception:
                _LOG.warning("读取藏宝图样本统计失败", exc_info=True)
        reply = _format_add_batch(outcomes, sample_stats=sample_stats)
        if not self._deliver_text(chat_name, reply):
            return False
        for item in outcomes:
            self.mark_replied(chat_name, item.message, reply)
        session = self.sessions.get(key)
        if session is not None:
            session.remaining -= len(outcomes)
            if session.remaining <= 0:
                self.sessions.pop(key, None)
            else:
                session.expires_at = monotonic() + _SESSION_TTL_SECONDS
        return True

    def _predict(self, chat_name: str, path: Path, remaining_digs: int | None = None) -> tuple[str, bool]:
        try:
            try:
                pixels, board, prediction = self.service.predict_image(path, remaining_digs=remaining_digs)
            except TypeError:
                pixels, board, prediction = self.service.predict_image(path)
        except CoverTemplateError as exc:
            reply = str(exc)
            return reply, self._deliver_text(chat_name, reply)
        except TreasureMapError as exc:
            message = str(exc)
            reply = message if "build-model" in message else f"{message}（建议发原图重试）"
            return reply, self._deliver_text(chat_name, reply)

        reply = _format_prediction_reply(board, prediction, remaining_digs)
        if not self._deliver_text(chat_name, reply):
            return reply, False
        if not (prediction.get("recommendedCells") or []):
            return reply, True
        return self._deliver_prediction_image(chat_name, pixels, board, prediction, reply)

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
