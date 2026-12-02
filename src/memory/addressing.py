"""Read conversation-specific forms of address from personal wiki evidence."""

import re

from src.memory.evidence import strip_unverified_lines
from src.utils.chat_utils import _normalize_chat_name

_SOURCE = re.compile(r"[（(]\s*来源\s*[:：]\s*([^）)]+)[）)]")
_SECTIONS = {"基本信息", "别名", "偏好 & 兴趣", "交互风格", "与其他人的关系", "与 Bot 的关系"}
_USAGE = re.compile(
    r"(?:被(?:群友|别人|其他人)?(?:称呼[为作]|称[为作]|叫[作做])"
    r"|(?:群友|大家|别人|其他人)(?:平时|常常|通常|常|都|也)*(?:称呼|叫|喊)(?:他|她|其)(?:[为作])?"
    r"|称呼(?:他|她|其)为)\s*"
    r"(?:[「『“\"]([^」』”\"]+)[」』”\"]|([^\W_]{1,12})(?=$|[\s，,。；;（(]))"
)
_ALIAS_WITH_USAGE = re.compile(r"^[-*]\s*别名[:：]\s*([^（(]+)[（(][^）)]*对其(?:的)?称呼")
_UNSUITABLE = re.compile(r"玩笑称呼|戏称|占位|仅自称|待核实|并非|不再(?:叫|称呼)|拒绝(?:被)?称呼|别叫|禁止")
_INTENTION = re.compile(r"(?:偏好|希望|要求|想|喜欢|倾向|愿意|可以)\s*$")
_RELATION = re.compile(r"^[-*]\s*([^:：]+)[:：]")
_PLACEHOLDERS = {"对方", "自己", "未知", "匿名", "群友", "群成员", "本人"}


def _source_matches(source: str, chat_name: str) -> bool:
    source = re.sub(r"^群聊\s*[:：]?\s*", "", source.strip())
    quoted = re.match(r'^[「『“"]([^」』”"]+)[」』”"]', source)
    label = quoted[1] if quoted else re.split(r"[,，;；]|\s+(?=\d{4}[-/]\d{1,2})", source, maxsplit=1)[0]
    return _normalize_chat_name(label.strip()) == _normalize_chat_name(chat_name)


def recorded_address(wiki: str, chat_name: str) -> str:
    """Return a nickname explicitly used by other members of this chat."""
    if not chat_name:
        return ""
    section = ""
    for line in strip_unverified_lines(wiki).splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        if section not in _SECTIONS or _UNSUITABLE.search(line):
            continue
        sources = list(_SOURCE.finditer(line))
        if len(sources) != 1 or not _source_matches(sources[0][1], chat_name):
            continue
        evidence = line[:sources[0].start()]
        match = _USAGE.search(evidence)
        if match:
            prefix = evidence[:match.start()]
            if _INTENTION.search(prefix):
                continue
            if section == "与其他人的关系" or match[0].startswith("称呼"):
                relation = _RELATION.match(evidence) if section == "与其他人的关系" else None
                caller = re.split(r"[:：,，;；。]", prefix)[-1].strip()
                if not relation or not match[0].startswith("称呼") or caller != relation[1].strip():
                    continue
        alias = _ALIAS_WITH_USAGE.match(evidence) if section == "别名" else None
        candidate = ((match[1] or match[2]) if match else (alias[1] if alias else "")).strip(" 「」『』“”\"")
        if (
            re.fullmatch(r"[^\W_]{1,12}", candidate)
            and not candidate.isnumeric() and candidate not in _PLACEHOLDERS
        ):
            return candidate
    return ""
