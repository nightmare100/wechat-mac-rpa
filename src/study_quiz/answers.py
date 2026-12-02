"""Match an exam to its local answer key and isolate the requested question."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import ALIASES, SUBJECTS
from .bank import (
    _Line, _Question, _PAPER_FOOTER, _SECTION, _SOURCE_FONT, _is_answer_line,
    _open_pdf, _render_strips, _scan_lines, _source_image, _text_lines,
)

_LOG = logging.getLogger(__name__)
_KEY_FILE = re.compile(r"答案|解析|详解|详析|解答版|教师[版用]|评分标准|评分细则|答案卷")
_NOT_A_KEY = re.compile(r"答题[卡纸]|听力(?:原文|材料|音频)|目录")
_MIXED_FILE = re.compile(r"含答案|附答案|(?:原卷|试卷|试题)\s*[+＋及和与&]\s*(?:参考)?答案")
_VARIANT = re.compile(r"参考答案|答案及解析|试题及答案|试卷及答案|答案|解析|试卷|试题|教师[版用]|评分标准|原卷|手写|高清|扫描|参考版|学生版|官方版|解答版|pdf版", re.I)
_DISTRICT = re.compile(r"浦东|黄浦|徐汇|长宁|静安|普陀|虹口|杨浦|闵行|宝山|嘉定|金山|松江|青浦|奉贤|崇明")
_YEAR = re.compile(r"(?<!\d)20\d{2}(?!\d)")
_EXAM = re.compile(r"一模|二模|三模|期中|期末|月考|高考")
_TRACK = re.compile(r"文科|理科|[AB]卷")
_GRADE = {
    "初一": 7, "七年级": 7, "初二": 8, "八年级": 8, "初三": 9, "九年级": 9,
    "高一": 10, "高二": 11, "高三": 12,
}
_SUBJECTS = (*SUBJECTS, *ALIASES)
_INLINE_KEY = re.compile(r"(?<!\d)(\d{1,2})\s*[.、:)]+\s*([A-H]{1,4})(?![A-Za-z])")
_RANGE_KEY = re.compile(r"(?<!\d)(\d{1,2})\s*[-~—–至]\s*(\d{1,2})[.、:\s]+([A-H\s]+)$")
_ENTRY = re.compile(r"^(\d{1,2})\s*[.、:)]+\s*(?![\d.]\d)\S")
_OTHER_ENTRIES = re.compile(r"(?<![\d(])\s+\d{1,2}\s*[.、)](?!\d)")


def _text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def _canonical(path: Path) -> str:
    return re.sub(r"[\W_]+", "", _VARIANT.sub("", _text(path.stem)))


def _anchor(regex, path: Path) -> str:
    for part in (path.name, *(p.name for p in path.parents)):
        values = set(regex.findall(_text(part)))
        if len(values) == 1:
            return values.pop()
    return ""


def _grade(path: Path) -> int:
    for part in (path.name, *(p.name for p in path.parents)):
        grades = {value for name, value in _GRADE.items() if name in part}
        if len(grades) == 1:
            return grades.pop()
    return 0


def _subjects(name: str) -> set[str]:
    return {ALIASES.get(token, token) for token in _SUBJECTS if token in name}


def _key_score(question: Path, answer: Path, subject: str) -> float:
    known = _subjects(answer.stem)
    if known and subject not in known:
        return 0
    if len(known) > 1:
        return 0
    qyear, ayear = _anchor(_YEAR, question), _anchor(_YEAR, answer)
    qexam, aexam = _anchor(_EXAM, question), _anchor(_EXAM, answer)
    qdistrict, adistrict = _anchor(_DISTRICT, question), _anchor(_DISTRICT, answer)
    qgrade, agrade = _grade(question), _grade(answer)
    qtrack, atrack = _anchor(_TRACK, question), _anchor(_TRACK, answer)
    if any(a and b and a != b for a, b in (
        (qyear, ayear), (qexam, aexam), (qdistrict, adistrict), (qgrade, agrade), (qtrack, atrack),
    )):
        return 0
    same_dir = question.parent == answer.parent or question.parent == answer.parent.parent
    qname, aname = _canonical(question), _canonical(answer)
    if qname and qname == aname and (same_dir or len(qname) >= 10):
        return 10 + int(same_dir)
    similarity = SequenceMatcher(None, qname, aname, autojunk=False).ratio()
    if same_dir and similarity >= .65:
        return 6 + similarity
    if (
        subject in known and qyear and qyear == ayear and qexam and qexam == aexam
        and qdistrict and qdistrict == adistrict and similarity >= .28
        and qexam in ("一模", "二模", "三模")
    ):
        return 4 + similarity + int(same_dir)
    return 0


def answer_entries(
    lines: list[_Line], *, complete: bool = True,
) -> tuple[dict[int, str], dict[int, tuple[_Line, _Line]]]:
    """Identify exact choice keys and spatial intervals for worked answers."""
    lines = sorted(lines, key=lambda line: (line.page, line.top, line.x))
    choices = defaultdict(set)
    markers: list[tuple[_Line, int | None]] = []

    def record(pairs):
        for number, value in pairs:
            choices[number].add(value)

    for index, line in enumerate(lines):
        text = _text(line.text)
        if _SECTION.match(text):
            markers.append((line, None))
        if index + 1 < len(lines) and re.fullmatch(r"\d{1,2}(?:\s+\d{1,2}){2,}", text):
            columns = [int(value) for value in text.split()]
            next_line = lines[index + 1]
            values = _text(next_line.text).split()
            if (
                line.page == next_line.page and next_line.top - line.top < .075
                and columns == list(range(columns[0], columns[-1] + 1))
                and len(columns) == len(values) and all(re.fullmatch(r"[A-H]{1,4}", value) for value in values)
            ):
                record(zip(columns, values))
        range_match = _RANGE_KEY.search(text)
        if range_match:
            first, last = map(int, range_match.group(1, 2))
            values = re.sub(r"\s+", "", range_match[3])
            if last > first and len(values) == last - first + 1:
                record(zip(range(first, last + 1), values))
        if re.fullmatch(r"(?:\d{1,2}[.、:)]+\s*[A-H]{1,4}\s*)+", text):
            record((int(number), value) for number, value in _INLINE_KEY.findall(text))
        entry = _ENTRY.match(text)
        if entry and line.x < .55 and not _OTHER_ENTRIES.search(text[entry.end():]):
            markers.append((line, int(entry[1])))
    if complete and lines:
        markers.append((_Line(lines[-1].page, 0, .99, 1, ""), None))
    occurrences = Counter(number for _, number in markers if number is not None)
    keys = {number: next(iter(values)) for number, values in choices.items() if len(values) == 1}
    ranges = {}
    for (first, number), (end, following) in zip(markers, markers[1:]):
        if (
            occurrences[number] == 1 and number not in choices
            and (following is None or following == number + 1)
            and 0 <= end.page - first.page <= 1
            and (end.page > first.page or end.top > first.bottom)
        ):
            ranges[number] = (first, end)
    return keys, ranges


class AnswerFinder:
    def __init__(self, root: Path):
        self.root = root
        self._cache = {}
        self._key_paths: list[Path] | None = None
        self._companions: dict[tuple[Path, str], list[Path]] = {}

    def _sources(self, question: Path, subject: str) -> list[Path]:
        key = question, subject
        if key in self._companions:
            return self._companions[key]
        if self._key_paths is None:
            self._key_paths = [
                path for path in self.root.rglob("*")
                if path.suffix.lower() == ".pdf" and not path.is_symlink()
                and (_KEY_FILE.search(path.name) or re.search(r"^\s*[【\[]?(?:答案|解析)(?:[】\]\s]|$)", path.parent.name))
                and not _NOT_A_KEY.search(path.name)
            ]
        ranked = []
        for path in self._key_paths:
            if path != question and (score := _key_score(question, path, subject)):
                ranked.append((score, path))
        ranked.sort(key=lambda item: (-item[0], str(item[1])))
        paths = [path for _, path in ranked[:4]]
        self._companions[key] = paths
        return paths

    def _read(self, path: Path, *, separate: bool, scan: bool):
        from objc import autorelease_pool

        key = path, separate, scan
        if key in self._cache:
            return self._cache[key]
        lines = []
        allow_standalone = separate and not _MIXED_FILE.search(path.name)
        answer_start = None
        complete = True
        with autorelease_pool():
            document = _open_pdf(path)
            if document.pageCount() > 32:
                return {}, {}
            for index in range(document.pageCount()):
                with autorelease_pool():
                    page = document.pageAtIndex_(index)
                    if page is None or page.rotation() % 360:
                        complete = False
                        break
                    page_lines = _text_lines(page, index)
                    if scan and not page_lines:
                        page_lines = _scan_lines(page, index)
                    if not page_lines:
                        complete = False
                        if allow_standalone or answer_start is not None:
                            break
                        continue
                    for line in sorted(page_lines, key=lambda line: (line.top, line.x)):
                        if answer_start is None and _is_answer_line(line.text):
                            answer_start = len(lines)
                        if allow_standalone or answer_start is not None:
                            lines.append(line)
        result = answer_entries(lines[answer_start or 0:], complete=complete)
        self._cache[key] = result
        return result

    def find(self, question: _Question, subject: str, ordinal: int) -> bytes | None:
        from objc import autorelease_pool

        number = question.number
        if not number:
            return None
        # Try text-bearing keys across all likely sources before running Vision OCR.
        paths = [question.path, *self._sources(question.path, subject)]
        for scan in (False, True):
            for path in paths:
                try:
                    keys, ranges = self._read(path, separate=path != question.path, scan=scan)
                    if number not in keys and number not in ranges:
                        continue
                    with autorelease_pool():
                        if number in keys:
                            strip = Image.new("RGB", (1000, 110), "white")
                            font = ImageFont.truetype(_SOURCE_FONT, 44)
                            ImageDraw.Draw(strip).text((22, 25), keys[number], font=font, fill="#263244")
                            strips = [strip]
                        else:
                            start, end = ranges[number]
                            document = _open_pdf(path)
                            last_page, bottom = end.page, end.top - .004
                            if last_page != start.page and end.top < .12:
                                last_page, bottom = start.page, .98
                            strips = _render_strips(
                                document, start.page, max(0, start.top - .005), last_page, bottom,
                            )
                        if strips:
                            label = f"第 {ordinal} 题答案（原卷第 {number} 题）  来源  {path.name}"
                            return _source_image(strips, label)
                except Exception:
                    _LOG.debug("读取对应答案失败: %s", path.name, exc_info=True)
        return None
