"""Local PDF question bank and the group command format."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from src.utils.identity import is_at_bot

SUBJECTS = (
    "语文", "数学", "英语", "物理", "化学", "道法", "历史", "跨学科",
    "生物", "地理", "政治", "科学",
)
ALIASES = {"道德与法治": "道法", "思想政治": "政治", "英文": "英语"}
MAX_QUESTIONS = 10


class QuizError(ValueError):
    """A problem that can be reported to the requesting group."""


@dataclass(frozen=True)
class QuizRequest:
    subject: str
    difficulty: int
    count: int
    level: str = "初中"


@dataclass(frozen=True)
class QuizResult:
    images: tuple[bytes, ...]
    notices: tuple[str, ...] = ()
    answers: tuple[bytes, ...] = ()


def is_answer_command(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text).strip()
    match = re.match(r"(@[^\s@]+)[^\S\r\n]+", text)
    return bool(match and is_at_bot(match[1]) and "答案" in text[match.end():])


def parse_command(text: str) -> tuple[QuizRequest, ...] | None:
    text = unicodedata.normalize("NFKC", text).strip()
    match = re.match(r"(?:(?P<mention>@[^\s@]+)[^\S\r\n]+)?出题\s*:\s*", text)
    if not match:
        return None
    mention = match["mention"]
    if mention and not is_at_bot(mention):
        return None
    requests = []
    for term in text[match.end():].split(","):
        spec = re.fullmatch(r"\s*(?:(初中|高中)\s*)?([\u4e00-\u9fff]+)\s*-\s*([12])\s*[xX×]\s*([1-9][0-9]?)\s*", term)
        if not spec:
            raise QuizError("格式示例：出题：数学-1x2,物理-2x1。难度为 1 或 2，数量为正整数。")
        level, name, difficulty, count = spec.groups()
        name = ALIASES.get(name, name)
        if name not in SUBJECTS:
            raise QuizError(f"暂不支持学科「{name}」。")
        requests.append(QuizRequest(name, int(difficulty), int(count), level or "初中"))
    if sum(request.count for request in requests) > MAX_QUESTIONS:
        raise QuizError(f"每次最多出 {MAX_QUESTIONS} 道题。")
    return tuple(requests)
