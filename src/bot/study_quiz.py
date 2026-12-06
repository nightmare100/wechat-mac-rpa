"""Run PDF work off the UI thread and deliver results in the requesting group."""

import inspect
import logging
import os
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from src.models.base import SenderType
from src.study_quiz import QuizError, QuizResult, is_answer_command, parse_command

_LOG = logging.getLogger(__name__)
_UPLOAD_GRACE_SECONDS = 120


def study_quiz_enabled(group_config, chat_name: str) -> bool:
    return bool(
        group_config is not None
        and os.environ.get("ENABLE_STUDY_QUIZ", "0").strip() == "1"
        and group_config.is_group_opted_in(chat_name, "study_quiz")
    )


class StudyQuizFlow:
    def __init__(self, bank, send_text, send_image):
        self._bank = bank
        self._send_text = send_text
        self._send_image = send_image
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="study-quiz")
        self._job: Future[QuizResult] | None = None
        self._origin: tuple[str, str | None] | None = None
        self._last_answers: dict[str, tuple[bytes, ...]] = {}
        self._uploads: deque[tuple[float, TemporaryDirectory]] = deque()

    def handle(self, chat_name, message, chatroom_id: str | None = None):
        if message.message_type != "text" or message.sender_type in (SenderType.SELF, SenderType.SYSTEM):
            return None
        try:
            requests = parse_command(message.text)
        except QuizError as exc:
            return self._reply(chat_name, str(exc))
        group_key = chatroom_id or chat_name
        if requests is None:
            if is_answer_command(message.text):
                if self._origin == (chat_name, chatroom_id):
                    return self._reply(chat_name, "这一组题还在准备，请等题目发完再取答案。")
                answers = self._last_answers.get(group_key)
                if not answers:
                    return self._reply(chat_name, "本群还没有最近一组题目的答案。")
                self._send_batch(chat_name, answers, "答案")
                return ""
            return None
        if self._job is not None:
            return self._reply(chat_name, "上一组题还在处理，请稍后再试。")
        self._last_answers.pop(group_key, None)
        self._origin = (chat_name, chatroom_id)
        if "group_key" in inspect.signature(self._bank.generate).parameters:
            self._job = self._worker.submit(self._bank.generate, requests, group_key=group_key)
        else:
            self._job = self._worker.submit(self._bank.generate, requests)
        return ""

    def pending_for(self, chat_name: str) -> bool:
        """Keep the Vision UI on the requesting group while its work is pending."""
        return self._origin == (chat_name, None)

    def _reply(self, chat_name: str, text: str) -> str:
        result = self._send_text(chat_name, text)
        return text if result.success and not result.skipped else ""

    def poll(self, chat_name: str, chatroom_id: str | None = None, *, allowed: bool = True) -> None:
        now = time.monotonic()
        while self._uploads and self._uploads[0][0] <= now:
            _, folder = self._uploads.popleft()
            folder.cleanup()
        job = self._job
        if job is None or self._origin != (chat_name, chatroom_id):
            return
        if not allowed:
            if job.cancel() or job.done():
                self._job = self._origin = None
            return
        if not job.done():
            return
        self._job = self._origin = None
        try:
            result = job.result()
        except QuizError as exc:
            self._reply(chat_name, str(exc))
            return
        except Exception:
            _LOG.exception("生成题目截图失败")
            self._reply(chat_name, "生成题目截图失败，请稍后再试。")
            return

        sent_count = self._send_batch(chat_name, result.images, "题目")
        answers = result.answers[:sent_count]
        if answers:
            self._last_answers[chatroom_id or chat_name] = answers
        if result.notices and sent_count == len(result.images):
            self._reply(chat_name, "\n".join(result.notices))

    def _send_batch(self, chat_name: str, images: tuple[bytes, ...], label: str) -> int:
        if not images:
            return 0
        folder = TemporaryDirectory(prefix="study-quiz-")
        delivered = 0
        try:
            for i, image in enumerate(images, start=1):
                path = Path(folder.name) / f"{label}-{i:02d}.png"
                path.write_bytes(image)
                sent = self._send_image(chat_name, path)
                if not sent.success or sent.skipped:
                    _LOG.warning("%s截图发送中断: %s", label, sent.error)
                    self._reply(chat_name, f"{label}发送中断，已发送 {delivered} 张。")
                    break
                delivered += 1
        finally:
            # WeChat may still be reading the pasted file after Return.
            self._uploads.append((time.monotonic() + _UPLOAD_GRACE_SECONDS, folder))
        return delivered
