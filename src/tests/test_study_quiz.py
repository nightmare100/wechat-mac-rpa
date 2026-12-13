from pathlib import Path

import pytest

from src.bot.study_quiz import StudyQuizFlow, study_quiz_enabled
from src.bot.group_config import GroupConfig
from src.models.base import ActionResult, ChatMessage, SenderType
from src.study_quiz import QuizError, QuizResult, parse_command
from src.study_quiz.bank import _Line, _paper_questions, _subject_pdfs


def test_command_accepts_multiple_subjects_and_fullwidth_variants():
    requests = parse_command("出题：数学－１×２， 高中物理-2X1")
    assert [(r.subject, r.difficulty, r.count, r.level) for r in requests] == [
        ("数学", 1, 2, "初中"), ("物理", 2, 1, "高中"),
    ]
    assert parse_command("他说出题：数学-1x2") is None
    for text in ("出题：数学-3x1", "出题：数学-1x0", "出题：数学-1x2,", "出题：../数学-1x1"):
        with pytest.raises(QuizError):
            parse_command(text)


@pytest.mark.parametrize("colon", ["：", ":"])
def test_command_accepts_both_colons_with_optional_bot_mention(monkeypatch, colon):
    monkeypatch.setenv("BOT_AT_KEYWORD", "糯米")
    text = f"出题{colon}数学-1x2，英语-1x2，物理-1x2，化学-1x2"
    requests = parse_command(text)
    assert requests and sum(request.count for request in requests) == 8
    assert parse_command(f"@ʚ小糯米ɞ\u2005{text}") == requests
    assert parse_command(f"@其他人 {text}") is None


def test_require_global_and_group_switch(tmp_path, monkeypatch):
    cfg_path = tmp_path / "groups.json"
    cfg_path.write_text('{"defaults":{"study_quiz":true},"groups":{"题群":{"study_quiz":true}}}')
    cfg = GroupConfig(cfg_path)
    monkeypatch.delenv("ENABLE_STUDY_QUIZ", raising=False)
    assert not study_quiz_enabled(cfg, "题群")
    monkeypatch.setenv("ENABLE_STUDY_QUIZ", "1")
    assert study_quiz_enabled(cfg, "题群 (3)")
    assert not study_quiz_enabled(cfg, "其他群")


def test_file_filter_handles_answer_directories_and_mixed_container(tmp_path):
    names = [
        "数学试卷及答案/2026初三数学原卷.pdf",
        "数学试卷及答案/2026初三数学参考答案.pdf",
        "数学试卷及答案/2026初三数学原卷+答案.pdf",
        "数学/答案/数学.pdf",
        "数学/高三数学试卷.pdf",
        "数学/物理试卷.pdf",
    ]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    request, = parse_command("出题：数学-1x1")
    assert [p.name for p in _subject_pdfs(tmp_path, request)] == ["2026初三数学原卷.pdf"]


def test_question_intervals_stop_before_answers_and_keep_diagram_space():
    lines = [
        _Line(0, .1, .10, .12, "一、选择题"),
        _Line(0, .1, .15, .17, "1. 如图计算周长。"),
        _Line(0, .1, .40, .42, "2. 计算面积。"),
        _Line(0, .1, .48, .50, "二、解答题"),
        _Line(0, .1, .51, .53, "3.（12分）求证明。"),
        _Line(0, .1, .70, .72, "4.（12分）函数综合题。"),
        _Line(0, .1, .85, .87, "参考答案"),
        _Line(0, .1, .90, .92, "1. 第一题选 A。"),
    ]
    questions = _paper_questions(Path("数学.pdf"), lines, "数学")
    assert [(q.number, q.difficulty) for q in questions] == [(1, 1), (2, 1), (3, 2), (4, 2)]
    assert .35 < questions[0].bottom < .40
    assert questions[-1].bottom < .85


def test_shared_passage_stays_with_each_question_and_stops_at_inline_answer():
    lines = [
        _Line(0, .1, .12, .14, "阅读下列材料，回答第 4～6 题。"),
        _Line(0, .1, .25, .28, "题目共用的材料及图片"),
        _Line(0, .1, .40, .42, "4. 请填写材料中的地名。"),
        _Line(0, .1, .51, .53, "5. 根据材料一说明理由。"),
        _Line(0, .1, .70, .72, "6. 另一个题目。"),
        _Line(0, .1, .76, .78, "6. 【答案】答案在这里。"),
        _Line(0, .1, .85, .87, "7. 不应入库。"),
    ]
    questions = _paper_questions(Path("跨学科.pdf"), lines, "跨学科")
    assert [(q.number, q.difficulty) for q in questions] == [(4, 1), (5, 2), (6, 1)]
    assert all(q.context == (lines[0], lines[2]) for q in questions)
    assert questions[-1].bottom < lines[5].top


@pytest.mark.parametrize("answer_heading", ["初三英语参考答案", "Keys:26-40 CBABD ABCDC ACCBD", "1.A 2.C 3.D"])
def test_answer_heading_ends_the_paper(answer_heading):
    lines = [
        _Line(0, .1, .10, .12, "II. Choose the best answer"),
        _Line(0, .1, .15, .17, "1. What comes first?"),
        _Line(0, .1, .30, .32, "2. What comes second?"),
        _Line(0, .1, .45, .47, "3. What comes third?"),
        _Line(1, .4, .09, .11, answer_heading),
        _Line(1, .1, .15, .17, "1. No, he didn't."),
        _Line(1, .1, .32, .34, "2. The answer."),
    ]
    questions = _paper_questions(Path("英语.pdf"), lines, "英语")
    assert [q.number for q in questions] == [1, 2, 3]
    assert all(q.last_page == 0 for q in questions)


def test_english_writing_guidance_is_kept_with_its_prompt():
    lines = [
        _Line(0, .1, .10, .12, "X. Writing"),
        _Line(0, .1, .15, .17, "Write at least 60 words about your favourite book."),
        _Line(0, .1, .30, .32, "1. When did you read it?"),
        _Line(0, .1, .45, .47, "2. Why did you like it?"),
        _Line(0, .1, .55, .57, "3. Who would you recommend it to?"),
        _Line(1, .4, .17, .19, "Keys:1-3"),
    ]
    questions = _paper_questions(Path("英语.pdf"), lines, "英语")
    assert len(questions) == 1
    question = questions[0]
    assert question.difficulty == 2
    assert question.top < lines[1].top and question.last_page == 0 and question.bottom > lines[4].bottom


def test_group_delivery_is_polled_in_origin_and_reports_shortage():
    class Bank:
        def generate(self, requests):
            return QuizResult((b"png with source",), ("数学难度 1：需要 2 道，找到 1 道",))

    sent = []

    def send_text(chat, text):
        sent.append((chat, text))
        return ActionResult(success=True)

    def send_image(chat, path):
        sent.append((chat, path.read_bytes()))
        return ActionResult(success=True)

    flow = StudyQuizFlow(Bank(), send_text, send_image)
    msg = ChatMessage(text="出题：数学-1x2", sender="同学", sender_type=SenderType.OTHER, chat_name="题群")
    assert flow.handle("题群", msg, "group-a@chatroom") == ""
    flow._job.result(timeout=2)
    flow.poll("其他群")
    flow.poll("题群", "group-b@chatroom")
    assert sent == []
    flow.poll("题群", "group-a@chatroom")
    flow.poll("题群", "group-a@chatroom")
    assert sent == [("题群", b"png with source"), ("题群", "数学难度 1：需要 2 道，找到 1 道")]


def test_answer_lookup_extracts_numbered_and_tabular_keys():
    from src.study_quiz.answers import answer_entries

    lines = [
        _Line(0, .1, .1, .12, "参考答案"),
        _Line(0, .1, .2, .22, "1 2 3"),
        _Line(0, .1, .25, .27, "C AB D"),
        _Line(0, .1, .4, .42, "4. 第一小问的证明与公式"),
        _Line(0, .1, .6, .62, "5. 第二道解答题的答案"),
        _Line(0, .1, .8, .82, "6. 结论"),
    ]
    direct, ranges = answer_entries(lines)
    assert direct[2] == "AB"
    assert ranges[4][0] is lines[3]
    assert ranges[4][1] is lines[4]


def test_answer_sources_exclude_other_papers(tmp_path):
    from src.study_quiz.answers import AnswerFinder

    question = tmp_path / "2026年上海二模" / "崇明" / "2026届崇明区初三二模数学试卷.pdf"
    correct = question.with_name("崇明数学手写参考答案.pdf")
    for path in (
        correct,
        question.with_name("崇明物理参考答案.pdf"),
        question.with_name("2025届崇明区初三二模数学答案.pdf"),
        question.with_name("2026届崇明区初三一模数学答案.pdf"),
        question.with_name("2026届奉贤区初三二模数学答案.pdf"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert AnswerFinder(tmp_path)._sources(question, "数学") == [correct]


def test_answers_stay_private_until_mentioned_and_only_latest_batch_is_sent(monkeypatch):

    monkeypatch.setenv("BOT_AT_KEYWORD", "糯米")

    class Bank:
        def generate(self, requests):
            label = str(requests[0].difficulty).encode()
            return QuizResult((b"question-" + label,), answers=(b"answer-" + label,))

    emitted = []
    paths = []

    def send_image(chat, path):
        paths.append(path)
        emitted.append((chat, path.read_bytes()))
        return ActionResult(success=True)

    def send_text(chat, text):
        emitted.append((chat, text))
        return ActionResult(success=True)

    def message(text):
        return ChatMessage(text, "甲", SenderType.OTHER, "题群")

    flow = StudyQuizFlow(Bank(), send_text, send_image)
    for difficulty in (1, 2):
        assert flow.handle("题群", message(f"出题：数学-{difficulty}x1"), "a@chatroom") == ""
        flow._job.result(timeout=2)
        flow.poll("题群", "a@chatroom")

    assert emitted == [("题群", b"question-1"), ("题群", b"question-2")]
    assert all(path.exists() for path in paths)
    assert flow.handle("题群", message("答案"), "a@chatroom") is None
    assert flow.handle("题群", message("@其他人 答案"), "a@chatroom") is None
    flow.handle("题群", message("@糯米 答案"), "b@chatroom")
    assert emitted[-1] == ("题群", "本群还没有最近一组题目的答案。")
    flow.handle("题群", message("@糯米\u2005发一下答案"), "a@chatroom")
    assert emitted[-1] == ("题群", b"answer-2")
    assert flow._last_answers == {"a@chatroom": (b"answer-2",)}
    expiry = flow._uploads[-1][0]
    monkeypatch.setattr("src.bot.study_quiz.time.monotonic", lambda: expiry + 1)
    flow.poll("题群", "a@chatroom")
    assert all(not path.exists() for path in paths)


def test_command_supports_topic_format_a_and_b():
    requests = parse_command(
        "出题：数学-二次函数-2x2，物理(浮力)-1x2，高中化学（酸碱盐）-2×1，化学-pH计算-1X1，英语-1x1"
    )
    assert [(r.subject, r.topic, r.difficulty, r.count, r.level) for r in requests] == [
        ("数学", "二次函数", 2, 2, "初中"),
        ("物理", "浮力", 1, 2, "初中"),
        ("化学", "酸碱盐", 2, 1, "高中"),
        ("化学", "pH计算", 1, 1, "初中"),
        ("英语", "", 1, 1, "初中"),
    ]
    for bad in ("出题：数学()-1x1", "出题：数学--1x1", "出题：数学-!!!-1x1", "出题：数学-二次函数-3x1"):
        with pytest.raises(QuizError):
            parse_command(bad)


def test_topic_matching_direct_lexicon_and_patterns():
    from src.study_quiz.topics import matches_topic

    assert matches_topic("数学", "", "任意题目")
    assert matches_topic("数学", "二次函数", "已知抛物线的顶点坐标为(1, 2)")
    assert matches_topic("数学", "二次函数", "已知函数 y = 2x^2 - 4x + 1")
    assert matches_topic("物理", "浮力", "将木块浸没在水中，求排开水的重力")
    assert matches_topic("化学", "酸碱盐", "测得某溶液的 pH 为 12，滴加酚酞")
    assert matches_topic("化学", "酸碱盐", "向氢氧化钠溶液中滴加稀盐酸")
    assert matches_topic("数学", "手拉手模型", "本题考察手拉手模型证明")
    assert matches_topic("数学", "二次函数", "求最值", filename="2026二次函数专题.pdf")

    assert not matches_topic("物理", "浮力", "求串联电路中的总电阻")
    assert not matches_topic("数学", "手拉手模型", "求圆的周长")
    assert not matches_topic("物理", "二次函数", "已知抛物线运动轨迹")


def test_question_bank_filters_by_topic_and_reports_topic_in_shortage(tmp_path, monkeypatch):
    from src.study_quiz import bank as bank_mod
    from src.study_quiz.answers import AnswerFinder

    pdf = tmp_path / "2026初三数学试卷.pdf"
    pdf.touch()
    lines = [
        _Line(0, .1, .10, .12, "一、选择题"),
        _Line(0, .1, .15, .17, "1. 已知抛物线 y = x^2 - 2x + 3 的顶点坐标为（ ）。"),
        _Line(0, .1, .35, .37, "2. 如图，在圆 O 中，AB 为直径，求弦长。"),
        _Line(0, .1, .55, .57, "3. 已知三角形 ABC 相似于三角形 DEF，求相似比。"),
        _Line(0, .1, .80, .82, "参考答案"),
    ]
    parsed = _paper_questions(pdf, lines, "数学")
    assert len(parsed) == 3

    monkeypatch.setattr(bank_mod, "_index_pdf", lambda *args, **kwargs: (parsed, False))
    monkeypatch.setattr(bank_mod, "_render", lambda q, ordinal: f"q-{q.number}-{ordinal}".encode())
    monkeypatch.setattr(AnswerFinder, "find", lambda self, q, subj, ordinal: f"a-{q.number}-{ordinal}".encode())

    result = bank_mod.QuestionBank(tmp_path).generate(parse_command("出题：数学-二次函数-1x2"))
    assert result.images == (b"q-1-1",)
    assert result.answers == (b"a-1-1",)
    assert result.notices == ("初中数学（二次函数）难度 1：需要 2 道，找到 1 道有对应答案的题。",)


def test_question_bank_deduplicates_duplicate_pdfs_and_persists_group_history(tmp_path, monkeypatch):
    from src.study_quiz import bank as bank_mod
    from src.study_quiz.answers import AnswerFinder

    pdf_a = tmp_path / "嘉定区二模数学试卷.pdf"
    pdf_b = tmp_path / "2026届嘉定初三数学二模试卷.pdf"
    pdf_a.touch()
    pdf_b.touch()

    lines_a = [
        _Line(0, .1, .10, .12, "一、选择题"),
        _Line(0, .1, .15, .17, "1. 已知抛物线 y = x^2 - 2x + 3 的顶点坐标为（ ）。"),
        _Line(0, .1, .35, .37, "2. 已知抛物线 y = -x^2 + 4x - 1 与 x 轴交于 A、B 两点，求 AB 的长。"),
        _Line(0, .1, .55, .57, "3. 已知三角形 ABC 相似于三角形 DEF，求相似比。"),
        _Line(0, .1, .80, .82, "参考答案"),
    ]
    # Second copy of the same exam with slight punctuation/OCR difference on Q1.
    lines_b = [
        _Line(0, .1, .10, .12, "一. 选择题"),
        _Line(0, .1, .15, .17, "1、已知抛物线 y=x^2-2x+3 的顶点坐标为( )."),
        _Line(0, .1, .35, .37, "2、已知抛物线 y=-x^2+4x-1 与x轴交于A、B两点，求AB的长。"),
        _Line(0, .1, .55, .57, "3、已知三角形 ABC 相似于三角形 DEF，求相似比。"),
        _Line(0, .1, .80, .82, "参考答案"),
    ]
    parsed_by_path = {
        pdf_a: _paper_questions(pdf_a, lines_a, "数学"),
        pdf_b: _paper_questions(pdf_b, lines_b, "数学"),
    }

    monkeypatch.setattr(bank_mod, "_index_pdf", lambda path, *args, **kwargs: (parsed_by_path[path], False))
    monkeypatch.setattr(bank_mod, "_render", lambda q, ordinal: f"{q.number}".encode())
    monkeypatch.setattr(AnswerFinder, "find", lambda self, q, subj, ordinal: f"ans-{q.number}".encode())

    history_file = tmp_path / "history.json"
    bank = bank_mod.QuestionBank(tmp_path, history_path=history_file)

    # First batch asks for 1 question -> gets either Q1 or Q2.
    first = bank.generate(parse_command("出题：数学-二次函数-1x1"), group_key="group-a")
    assert len(first.images) == 1

    # Reload bank from persisted history; second batch must get the other question, not a duplicate from pdf_b.
    reloaded = bank_mod.QuestionBank(tmp_path, history_path=history_file)
    second = reloaded.generate(parse_command("出题：数学-二次函数-1x2"), group_key="group-a")
    assert len(second.images) == 1
    assert second.images[0] != first.images[0]
    assert {first.images[0], second.images[0]} == {b"1", b"2"}
    assert "历史已出题已跳过" in second.notices[0]

    # Another group has its own independent history and can still receive 2 distinct questions (never duplicating across pdf_a/pdf_b).
    other_group = reloaded.generate(parse_command("出题：数学-二次函数-1x2"), group_key="group-b")
    assert set(other_group.images) == {b"1", b"2"}
    assert other_group.notices == ()
