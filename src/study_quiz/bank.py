"""Find complete question crops in local exam PDFs using macOS PDFKit and Vision."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from . import ALIASES, SUBJECTS, QuizError, QuizRequest, QuizResult
from .topics import matches_topic

DEFAULT_ROOT = Path("/Volumes/MasonMovingStore/study_son")
_LOG = logging.getLogger(__name__)
_ANSWER_FILE = re.compile(r"答案|解析|详解|详析|解答版|教师[版用]|评分标准|评分细则|答题[卡纸卷]|听力|目录")
_ANSWER_DIR = re.compile(r"^\s*[【\[]?(?:参考答案|答案|解析|答题卡)(?:$|[】\]（(\s])")
_ANSWER_HEADING = re.compile(
    r"^\s*[【\[(]?(?:(?:.{0,24}(?:试卷|试题|考试)\s*)?(?:参考答案|试题答案|答案解析|评分标准|评分细则|听力原文|听力材料)"
    r"|(?:答案|解析|详解)\s*[:】\]])"
    r"|^\s*(?:\d{1,2}[.、)]\s*)?[【\[]\s*(?:答案|解析|详解)"
    r"|^\s*(?:答案|解析|答题卡|答题纸)\s*$"
)
_SECTION = re.compile(
    r"^(?:\(?[一二三四五六七八九十]+\s*[、.)]|第[一二三四五六七八九十]+部分"
    r"|Part\s+(?:[1-9]|[IVX]+)\b|[IVX]{1,5}[.、]\s+(?=[A-Za-z]))\s*(.*)",
    re.I,
)
_NUMBER = re.compile(r"^(\d{1,2})\s*(?:[、.)](?![\d%])|\s+(?=[\u4e00-\u9fff]))\s*(.*)")
_QUESTION_RANGE = re.compile(r"(\d{1,2})\s*[~—–\-至]\s*(\d{1,2})\s*(?:小?题|questions?)", re.I)
_CONTEXT_INTRO = re.compile(r"阅读|根据|回答|完成|材料|read|questions", re.I)
_MATERIAL_LABEL = re.compile(r"^(?:材料|资料)\s*[一二三四五六七八九十\d]+")
_AUDIO_SECTION = re.compile(r"听力|listening|listen to", re.I)
_ENGLISH_TASK = re.compile(
    r"[?？]|_{2,}|(?:连词成句|保持句意|改为|填空|写作|写一篇|划线部分提问)"
    r"|\b(?:write|rewrite|complete|fill in|rearrange|choose|translate)\b|\b[ABCD][.)]\s*",
    re.I,
)
_PAPER_FOOTER = re.compile(r"^(?:第\s*\d+\s*页|\d+\s*/\s*\d+|扫描全能王|本卷(?:试题)?到此结束)")
_HIGH_SCHOOL = re.compile(r"高[一二三]|高中|高考|高[123]年级")
_HARD_SECTION = re.compile(r"解答|综合|探究|实验|证明|论述|简答|写作|作文|阅读|writing|reading|comprehension", re.I)
_SHARED_SECTION = re.compile(r"阅读|文言文|古诗文|材料|听力|完形|cloze|listening|reading|comprehension", re.I)
_SHARED_STEM = re.compile(
    r"(?:根据|结合|依据|参照|阅读)(?:上述|以上|前文|上文|材料[一二三四五六七八九十\d]"
    r"|短文|文章|表格|对话|录音)|(?:以上|上述|下列)材料|材料\s*[一二三四五六七八九十\d]|(?:文章|文中|作者|选文|原文)"
    r"|第\s*[①②③④⑤⑥⑦⑧⑨⑩\d一二三四五六七八九十]+\s*段|划线句|画线句|承上题|接上题|听下面"
    r"|according to (?:the )?(?:passage|text|dialogue)",
    re.I,
)
_SOURCE_FONT = "/System/Library/Fonts/STHeiti Medium.ttc"
_IMAGE_WIDTH = 1450
_MAX_SCANNED_PAPERS_PER_SUBJECT = 24
_MAX_HISTORY_PER_GROUP = 500
_MIN_FUZZY_FINGERPRINT_LEN = 16
_DUPLICATE_SIMILARITY = 0.85


@dataclass(frozen=True)
class _Line:
    page: int
    x: float
    top: float
    bottom: float
    text: str


@dataclass(frozen=True)
class _Question:
    path: Path
    number: int
    difficulty: int
    page: int
    top: float
    last_page: int
    bottom: float
    context: tuple[_Line, _Line] | None = None
    text: str = ""
    fingerprint: str = ""


def _build_fingerprint(context_text: str, stem: str) -> str:
    body = re.sub(r"^\s*\d{1,2}\s*[.、)]\s*", "", unicodedata.normalize("NFKC", stem))
    combined = f"{unicodedata.normalize('NFKC', context_text)} {body}"
    return re.sub(r"[\W_]+", "", combined.lower())


def _question_fingerprint(question: _Question) -> str:
    fp = question.fingerprint or _build_fingerprint("", question.text)
    if len(fp) >= 12:
        return fp
    return f"loc:{question.path.name}:{question.page}:{round(question.top, 3)}"


def _is_duplicate_fingerprint(fp: str, seen_set: set[str], seen_list: list[str]) -> bool:
    if fp in seen_set:
        return True
    if fp.startswith("loc:") or len(fp) < _MIN_FUZZY_FINGERPRINT_LEN:
        return False
    fp_len = len(fp)
    for prev in seen_list:
        if prev.startswith("loc:") or len(prev) < _MIN_FUZZY_FINGERPRINT_LEN:
            continue
        prev_len = len(prev)
        lo, hi = (fp_len, prev_len) if fp_len <= prev_len else (prev_len, fp_len)
        if lo / hi < 0.80:
            continue
        if SequenceMatcher(None, fp, prev, autojunk=False).ratio() >= _DUPLICATE_SIMILARITY:
            return True
    return False


def _subject_pdfs(root: Path, request: QuizRequest) -> list[Path]:
    matches = []
    subject_tokens = (*SUBJECTS, *ALIASES)
    for path in root.rglob("*"):
        if path.suffix.lower() != ".pdf" or not path.is_file() or path.is_symlink() or path.name.startswith("."):
            continue
        parts = tuple(unicodedata.normalize("NFKC", part) for part in path.relative_to(root).parts)
        name, parents = parts[-1], parts[:-1]
        if _ANSWER_FILE.search(name) or any(_ANSWER_DIR.search(part) for part in parents):
            continue
        # The collection has a parent directory literally named “上海1500初中高中试卷”.
        grade_path = "/".join(part for part in parts if not ("初中" in part and "高中" in part))
        high = bool(_HIGH_SCHOOL.search(grade_path))
        if high != (request.level == "高中"):
            continue
        named = {ALIASES.get(token, token) for token in subject_tokens if token in name}
        if named:
            if named != {request.subject}:
                continue
        elif not any(request.subject in part for part in parents):
            continue
        matches.append(path)
    return matches


def _is_answer_line(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text).strip()
    compact = re.sub(r"\s+", "", text)
    return bool(
        _ANSWER_HEADING.search(text)
        or re.match(r"^(?:参考答案|答案解析|评分标准|答案及评分)", compact)
        or re.fullmatch(r".{0,28}(?:参考答案|试题答案|参考解答|答案[及与]评分标准)(?:[:：]|\([^)]{0,16}\))?", compact)
        or re.match(r"^(?:answer\s+keys?|answers?|keys?)\s*:(?:\s|\d|$)", text, re.I)
        or re.fullmatch(r"(?:answer\s+keys?|keys|answers)", text, re.I)
        or re.fullmatch(r"(?:\d{1,2}[.、):]\s*[A-H]{1,3}\s*){3,}", text, re.I)
        or re.search(r"[【\[]\s*(?:参考答案|答案|解析|详解)\s*[】\]]", text)
    )


def _join_section_headings(lines: list[_Line]) -> list[_Line]:
    joined = []
    for line in sorted(lines, key=lambda item: (item.page, item.top, item.x)):
        if joined and line.text.lstrip().startswith("、"):
            previous = joined[-1]
            if (
                previous.page == line.page and line.top - previous.top < .03
                and re.fullmatch(r"[一二三四五六七八九十]+", previous.text.strip())
            ):
                joined[-1] = _Line(line.page, min(line.x, previous.x), previous.top, max(line.bottom, previous.bottom),
                                   previous.text.strip() + line.text.lstrip())
                continue
        joined.append(line)
    return joined


def _paper_questions(
    path: Path, lines: list[_Line], subject: str, *, complete: bool = True,
) -> list[_Question]:
    """Only use numbered intervals with an observed end or a readable PDF end."""
    markers = []
    section = ""
    active = False
    start_page = -1
    start_y = 0.0
    previous_number = 0
    writing_prompt = False
    context_start = None
    context_end = None
    context_numbers = None
    section_start = None
    section_question_seen = False
    lines = _join_section_headings(lines)
    for line in lines:
        text = unicodedata.normalize("NFKC", line.text).strip()
        if _is_answer_line(text):
            markers.append((line, None, section, None))
            break
        heading = _SECTION.match(text)
        if heading:
            section = heading[1]
            active = True
            context_start = context_end = context_numbers = None
            section_start = line
            section_question_seen = False
            writing_prompt = False
        question_range = _QUESTION_RANGE.search(text)
        if question_range and _CONTEXT_INTRO.search(text):
            first_number, last_number = map(int, question_range.groups())
            if 0 < first_number < last_number:
                context_start, context_end = line, None
                context_numbers = range(first_number, last_number + 1)
                active = True
        if heading or context_start is line:
            markers.append((line, None, section, None))
            previous_number = 0
            continue
        if not active:
            continue
        if subject == "英语" and re.search(r"writing|写作|作文", section, re.I):
            if not writing_prompt and re.match(r"^write\b", text, re.I):
                markers.append((line, 0, section, None))
                writing_prompt = True
            if writing_prompt:
                continue
        if (
            subject in ("历史", "道法", "跨学科") and section_start is not None
            and not section_question_seen and context_start is None and _MATERIAL_LABEL.match(text)
        ):
            context_start = section_start
        number = _NUMBER.match(text)
        if number and line.x < .32:
            n = int(number[1])
            if previous_number > 5 and n <= 3:
                if line.page > start_page:
                    markers.append((_Line(start_page, 0, .99, 1, ""), None, section, None))
                    break
                continue
            # Two apparent starts on one row indicate a table or a multi-column layout.
            if line.page == start_page and abs(line.top - start_y) < .006:
                markers.append((line, None, section, None))
                continue
            section_question_seen = True
            context = None
            if context_start is not None and (context_numbers is None or n in context_numbers):
                if context_end is None and (context_numbers is None or n == context_numbers.start):
                    context_end = line
                if context_end is not None and context_end.page - context_start.page <= 2:
                    context = (context_start, context_end)
            markers.append((line, n, section, context))
            start_page, start_y = line.page, line.top
            previous_number = n
        elif _PAPER_FOOTER.match(text) and "到此结束" in text:
            markers.append((line, None, section, None))
            break
    else:
        if complete and lines and markers:
            last_page = max(line.page for line in lines)
            markers.append((_Line(last_page, 0, .99, 1, ""), None, section, None))

    numbers = [n for _, n, _, _ in markers if n is not None]
    if not numbers:
        return []
    max_number = max(numbers)
    min_number = min(numbers)
    questions = []
    for (first, number, section, context), (end, next_number, _, _) in zip(markers, markers[1:]):
        if number is None or (number != 0 and len(numbers) < 3):
            continue
        if next_number is not None and next_number != number + 1:
            continue
        if not 0 <= end.page - first.page <= 1:
            continue
        if first.page == end.page and end.top - first.bottom < .008:
            continue
        stem = " ".join(
            line.text.strip() for line in lines
            if (first.page, first.top) <= (line.page, line.top) < (end.page, end.top)
        )
        if _AUDIO_SECTION.search(section) or (
            number != 0 and not context and (_SHARED_SECTION.search(section) or _SHARED_STEM.search(stem))
        ):
            continue
        if subject == "英语" and (
            re.search(r"\blisten\b|\bhear\b|听", first.text, re.I) or not _ENGLISH_TASK.search(stem)
        ):
            continue
        # A change of section at the top of the next page is a clean page boundary.
        last_page, bottom = end.page, end.top - .004
        if end.page != first.page and (end.top < .10 or (_is_answer_line(end.text) and end.top < .22)):
            last_page, bottom = first.page, .975
        points = re.search(r"[（(]\s*(\d{1,2})\s*分", stem)
        late = number >= min_number + .80 * (max_number - min_number)
        difficult = bool(
            (points and int(points[1]) >= 8)
            or (not context and _HARD_SECTION.search(section))
            or (context and re.search(r"分析|论证|评价|探究|说明.*理由|说说.*理由|推理|总结|谈谈|explain|why", stem, re.I))
            or (late and not points and "选择" not in section and subject in ("数学", "物理", "化学"))
        )
        context_text = ""
        if context is not None:
            context_start_line, context_end_line = context
            context_text = " ".join(
                line.text.strip() for line in lines
                if (context_start_line.page, context_start_line.top)
                <= (line.page, line.top)
                < (context_end_line.page, context_end_line.top)
            )
        full_text = " ".join(part for part in (section, context_text, stem) if part)
        fingerprint = _build_fingerprint(context_text, stem)
        questions.append(
            _Question(
                path, number, 2 if difficult else 1, first.page, max(0, first.top - .004),
                last_page, bottom, context, full_text, fingerprint,
            )
        )
    return questions


def _open_pdf(path: Path):
    from Foundation import NSURL
    from Quartz import PDFDocument

    document = PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(str(path)))
    if document is None or document.isLocked():
        raise ValueError("无法打开 PDF")
    return document


def _page_image(page, width: int = _IMAGE_WIDTH) -> Image.Image:
    size = page.boundsForBox_(1).size  # kPDFDisplayBoxCropBox
    height = min(2600, round(width * size.height / size.width))
    thumb = page.thumbnailOfSize_forBox_((width, height), 1)
    return Image.open(BytesIO(bytes(thumb.TIFFRepresentation()))).convert("RGB")


def _text_lines(page, index: int) -> list[_Line]:
    text = str(page.string() or "")
    useful = re.sub(r"扫描全能王\s*创建|\s+", "", text)
    if len(useful) < 24:
        return []
    box = page.boundsForBox_(1)
    location = 0
    lines = []
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n\u2028\u2029")
        length = len(content.encode("utf-16-le", errors="surrogatepass")) // 2
        selection = page.selectionForRange_((location, length)) if length and content.strip() else None
        location += len(line.encode("utf-16-le", errors="surrogatepass")) // 2
        if selection is None:
            continue
        bounds = selection.boundsForPage_(page)
        x = (bounds.origin.x - box.origin.x) / box.size.width
        bottom = 1 - (bounds.origin.y - box.origin.y) / box.size.height
        top = bottom - bounds.size.height / box.size.height
        if 0 <= top < bottom <= 1:
            lines.append(_Line(index, x, top, bottom, content))
    return lines


def _scan_lines(page, index: int) -> list[_Line]:
    from Foundation import NSData
    import Quartz
    import Vision

    image = _page_image(page)
    with BytesIO() as buffer:
        image.save(buffer, format="PNG")
        data = buffer.getvalue()
    source = Quartz.CGImageSourceCreateWithData(NSData.dataWithBytes_length_(data, len(data)), None)
    if source is None:
        return []
    cg_image = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    if cg_image is None:
        return []
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setUsesLanguageCorrection_(False)
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
    ok, _ = handler.performRequests_error_([request], None)
    if not ok:
        return []
    lines = []
    for observation in request.results() or ():
        candidate = observation.topCandidates_(1)[0]
        bbox = observation.boundingBox()
        bottom = 1 - bbox.origin.y
        lines.append(_Line(index, bbox.origin.x, bottom - bbox.size.height, bottom, str(candidate.string())))
    return lines if sum(len(line.text) for line in lines) >= 24 else []


@lru_cache(maxsize=512)
def _index_pdf(
    path: Path, modified_ns: int, size: int, subject: str, allow_scan: bool,
) -> tuple[list[_Question], bool]:
    # PDFKit/Vision run on the quiz worker. Release accumulated native images after each page.
    from objc import autorelease_pool

    with autorelease_pool():
        document = _open_pdf(path)
        if document.pageCount() > 32:
            return [], False
        lines = []
        complete = True
        for index in range(document.pageCount()):
            with autorelease_pool():
                page = document.pageAtIndex_(index)
                if page is None or page.rotation() % 360:
                    complete = False
                    break
                page_lines = _text_lines(page, index)
                if not page_lines and not allow_scan:
                    return _paper_questions(path, lines, subject, complete=False), True
                if not page_lines:
                    page_lines = _scan_lines(page, index)
                if not page_lines:
                    complete = False
                    break
                lines.extend(page_lines)
                if any(_is_answer_line(line.text) for line in page_lines):
                    break
        return _paper_questions(path, lines, subject, complete=complete), False


def _render_strips(document, first_page: int, top: float, last_page: int, bottom: float) -> list[Image.Image]:
    strips = []
    for page_index in range(first_page, last_page + 1):
        image = _page_image(document.pageAtIndex_(page_index))
        start = top if page_index == first_page else .015
        stop = bottom if page_index == last_page else .99
        if (stop - start) * image.height < 12:
            continue
        strip = image.crop((0, int(start * image.height), image.width, int(stop * image.height)))
        ink = ImageChops.invert(strip.convert("L")).point(lambda value: 255 if value > 24 else 0).getbbox()
        if ink:
            strips.append(strip.crop((0, max(0, ink[1] - 12), strip.width, min(strip.height, ink[3] + 12))))
    return strips


def _render(question: _Question, ordinal: int | None = None) -> bytes:
    from objc import autorelease_pool

    with autorelease_pool():
        document = _open_pdf(question.path)
        strips = _render_strips(document, question.page, question.top, question.last_page, question.bottom)
        if not strips:
            raise ValueError("题目截图范围为空")
        if question.context:
            start, end = question.context
            context = _render_strips(document, start.page, max(0, start.top - .004), end.page, end.top - .004)
            if not context:
                raise ValueError("题干材料截图范围为空")
            strips = context + strips
        label = f"来源  {question.path.name}"
        if ordinal is not None:
            label = f"第 {ordinal} 题  {label}"
        return _source_image(strips, label)


def _source_image(strips: list[Image.Image], label: str) -> bytes:
    width = max(strip.width for strip in strips)
    font = ImageFont.truetype(_SOURCE_FONT, 27)
    labels = []
    row = ""
    for char in label:
        if row and font.getlength(row + char) > width - 44:
            labels.append(row)
            row = ""
        row += char
    labels.append(row)
    footer_height = 26 + 38 * len(labels)
    canvas = Image.new("RGB", (width, sum(strip.height for strip in strips) + footer_height), "white")
    y = 0
    for strip in strips:
        canvas.paste(strip, ((width - strip.width) // 2, y))
        y += strip.height
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, y, width, canvas.height), fill="#eef2f5")
    for index, row in enumerate(labels):
        draw.text((22, y + 12 + 38 * index), row, font=font, fill="#263244")
    with BytesIO() as output:
        canvas.save(output, format="PNG")
        return output.getvalue()


class QuestionBank:
    def __init__(self, root: Path = DEFAULT_ROOT, history_path: Path | None = None):
        self.root = root
        self.history_path = history_path
        self._history: dict[str, list[str]] = self._load_history()

    def _load_history(self) -> dict[str, list[str]]:
        if self.history_path is None or not self.history_path.is_file():
            return {}
        try:
            raw = json.loads(self.history_path.read_text(encoding="utf-8"))
        except Exception:
            _LOG.debug("读取历史出题记录失败: %s", self.history_path, exc_info=True)
            return {}
        if not isinstance(raw, dict):
            return {}
        history: dict[str, list[str]] = {}
        for key, values in raw.items():
            if isinstance(key, str) and isinstance(values, list):
                cleaned = [v for v in values if isinstance(v, str) and v]
                history[key] = cleaned[-_MAX_HISTORY_PER_GROUP:]
        return history

    def _save_history(self) -> None:
        if self.history_path is None:
            return
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.history_path.with_suffix(self.history_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._history, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.history_path)
        except Exception:
            _LOG.debug("保存历史出题记录失败: %s", self.history_path, exc_info=True)

    def _candidates(self, request: QuizRequest):
        paths = _subject_pdfs(self.root, request)
        random.shuffle(paths)
        scans = []

        def read(path, allow_scan):
            try:
                stat = path.stat()
                return _index_pdf(path, stat.st_mtime_ns, stat.st_size, request.subject, allow_scan)
            except Exception:
                _LOG.debug("读取试卷失败: %s", path.name, exc_info=True)
                return [], False

        for path in paths:
            candidates, needs_ocr = read(path, False)
            if needs_ocr:
                scans.append(path)
            suitable = [
                question for question in candidates
                if question.difficulty == request.difficulty
                and matches_topic(request.subject, request.topic, question.text, question.path.stem)
            ]
            random.shuffle(suitable)
            yield from suitable
        for path in scans[:_MAX_SCANNED_PAPERS_PER_SUBJECT]:
            candidates, _ = read(path, True)
            suitable = [
                question for question in candidates
                if question.difficulty == request.difficulty
                and matches_topic(request.subject, request.topic, question.text, question.path.stem)
            ]
            random.shuffle(suitable)
            yield from suitable

    def generate(self, requests: tuple[QuizRequest, ...], *, group_key: str = "") -> QuizResult:
        if not self.root.is_dir():
            raise QuizError("题库目录不可用，请检查本机文件。")
        from .answers import AnswerFinder

        finder = AnswerFinder(self.root)
        selected: set[tuple[Path, int, float]] = set()
        batch_fps: list[str] = []
        batch_fp_set: set[str] = set()
        history = self._history.setdefault(group_key, [])
        history_set = set(history)
        history_dirty = False
        images = []
        answers = []
        notices = []
        for request in requests:
            delivered = 0
            skipped_history = 0
            for question in self._candidates(request):
                key = (question.path, question.page, question.top)
                if key in selected:
                    continue
                fp = _question_fingerprint(question)
                if _is_duplicate_fingerprint(fp, batch_fp_set, batch_fps):
                    continue
                if _is_duplicate_fingerprint(fp, history_set, history):
                    skipped_history += 1
                    continue
                ordinal = len(images) + 1
                answer = finder.find(question, request.subject, ordinal)
                if answer is None:
                    continue
                try:
                    images.append(_render(question, ordinal))
                except Exception:
                    _LOG.debug("渲染题目失败: %s", question.path.name, exc_info=True)
                    continue
                answers.append(answer)
                selected.add(key)
                batch_fps.append(fp)
                batch_fp_set.add(fp)
                history.append(fp)
                history_set.add(fp)
                if len(history) > _MAX_HISTORY_PER_GROUP:
                    del history[:-_MAX_HISTORY_PER_GROUP]
                    history_set = set(history)
                history_dirty = True
                delivered += 1
                if delivered == request.count:
                    break
            if delivered != request.count:
                topic_label = f"（{request.topic}）" if request.topic else ""
                extra = f"（另有 {skipped_history} 道历史已出题已跳过）" if skipped_history else ""
                notices.append(
                    f"{request.level}{request.subject}{topic_label}难度 {request.difficulty}："
                    f"需要 {request.count} 道，找到 {delivered} 道有对应答案的题。{extra}"
                )
        if history_dirty:
            self._save_history()
        return QuizResult(tuple(images), tuple(notices), tuple(answers))
