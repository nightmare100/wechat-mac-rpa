"""Opt-in DeepSeek regression scenarios using synthetic group messages."""

import json
import os
import time
from collections import Counter
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from src.models.base import ChatMessage, SenderType
from src.reply.generator import ReplyGenerator
from src.tests.test_live_reply_addressing import _MODEL_SETTINGS, _PROJECT, _check_model_response, _load_live_env
from src.tools.tool_registry import ToolRegistry
from src.utils.qwen_client import QwenClient


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run",
)
_GROUP = "模拟回复路由群"


@pytest.fixture
def generator(monkeypatch):
    _load_live_env(monkeypatch, _MODEL_SETTINGS)
    for key, value in {
        "BOT_NAME": "团团",
        "BOT_AT_KEYWORD": "团团",
        "BUDDY_NAME": "阿序",
        "BUDDY_MATCH": "阿序",
        "PERSONA_PATH": str(_PROJECT / "data/persona.md"),
        "ENABLE_PERSONA_FEW_SHOTS": "0",
        "ENABLE_GAME_KNOWLEDGE": "0",
        "ENABLE_FACT_CHECK": "0",
        "ENABLE_DIRECT_GROUP_REPLY": "1",
        "ENABLE_CHIME_IN": "1",
        "CHIME_IN_COOLDOWN_MINUTES": "10",
        "CHIME_IN_QUIET_HOURS": "off",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("src.reply.generator.AT_KEEP_RATE", 0)

    client = QwenClient()
    assert "deepseek" in client.model.lower(), "请通过 LLM_MODEL 选择 DeepSeek 模型"
    gen = ReplyGenerator(llm_client=client, tool_registry=ToolRegistry(), enable_timestamps=False)
    gen.enable_skills = gen.enable_react_tools = gen.enable_self_refine = False
    gen._started_at = 0
    print(f"真实模型 {client.model}")
    return gen


def _message(text, sender, wxid, **fields):
    return ChatMessage(text, sender, SenderType.OTHER, _GROUP, sender_wxid=wxid, **fields)


def _own_message(text):
    return ChatMessage(text, "自己", SenderType.SELF, _GROUP)


def _assert_targets(generator, caplog, label, batch, expected, *, raw=None):
    """Check the model's own message numbers before checking the final routed replies."""
    _check_model_response(generator, caplog, label)
    payload = generator._extract_json(generator.last_raw_response if raw is None else raw)
    assert isinstance(payload, dict), f"{label}：模型没有返回 JSON 对象"
    replies = payload.get("replies")
    assert isinstance(replies, list) and all(isinstance(text, str) and text.strip() for text in replies), label
    refs = payload.get("reply_to", [] if not replies else None)
    print(f"{label} | reply_to={refs} | 模型正文={replies}")
    assert isinstance(refs, list) and len(refs) == len(replies), f"{label}：回复与消息编号数量不一致"
    assert all(type(ref) is int and 1 <= ref <= len(batch) for ref in refs), f"{label}：消息编号无效"
    assert Counter(refs) == Counter(expected), f"{label}：模型选错了回复对象"
    return dict(zip(refs, replies))


def _assert_deliverable(generator, replies, batch, reply_order):
    expected_ids = [id(batch[number - 1]) for number in reply_order]
    assert len(replies) == len(expected_ids)
    assert list(map(id, generator.last_reply_source_messages)) == expected_ids


def _check_turn(generator, caplog, label, batch, expected, *, history=(), image_enricher=None):
    replies = generator.generate(
        batch, [*history, *batch], is_group=True, chime_in_image_enricher=image_enricher,
    )
    by_number = _assert_targets(generator, caplog, label, batch, expected)
    _assert_deliverable(generator, replies, batch, by_number)
    print(f"{label} | 发送前正文={replies}")
    return dict(zip(by_number, replies))


@pytest.mark.parametrize("second_name", ["纸条", "松果"], ids=["different_names", "same_name"])
def test_live_multiple_group_mentions(generator, caplog, second_name):
    history = [_message("今晚活动确认了，集合点是青竹，房间口令是白露。", "组织者", "wx_host")]
    batch = [
        _message("@团团 集合点叫什么呀？", "松果", "wx_a"),
        _message("@团团 房间口令是什么呀？", second_name, "wx_b"),
    ]
    result = _check_turn(generator, caplog, "同批两个成员明确 @", batch, [1, 2], history=history)
    assert "青竹" in result[1] and "白露" not in result[1]
    assert "白露" in result[2] and "青竹" not in result[2]


@pytest.mark.parametrize("same_name_in_history", [False, True], ids=["same_batch", "history"])
def test_live_same_name_members_do_not_share_a_profile_address(generator, caplog, same_name_in_history):
    memory = Mock()
    memory.get_group_memory.return_value = ""
    memory.get_user_address.return_value = "小松"
    memory.get_user_brief.return_value = "大家叫他小松，最近在排队。"
    generator.memory_engine = memory
    generator.chime_in_last[_GROUP] = time.time()
    other = _message("我刚上线", "松果", "wx_a")
    target = _message("@团团 我排了一晚上还是没进去", "松果", "wx_b")
    batch, history, ref = ([target], [other], 1) if same_name_in_history else ([other, target], [], 2)

    result = _check_turn(generator, caplog, "同名成员安慰场景", batch, [ref], history=history)

    prompt = ElementTree.fromstring(generator.last_user_prompt)
    assert prompt.find("./unread/message/warm_reply_name") is None
    assert prompt.find("./context/participant_memory") is None
    assert "小松" not in result[ref]
    memory.get_user_address.assert_not_called()
    memory.get_user_brief.assert_not_called()


def test_live_same_member_addresses_bot_then_someone_else(generator, caplog):
    generator.chime_in_last[_GROUP] = time.time()
    history = [_message("组队约在青竹碰头。", "组织者", "wx_host")]
    batch = [
        _message("@团团 你帮我确认下，集合地点叫什么？", "松果", "wx_a"),
        _message("@会长 你上一把真稳，太厉害了！", "松果", "wx_a"),
    ]
    result = _check_turn(generator, caplog, "同一人先 @ 团团再 @ 会长", batch, [1], history=history)
    assert "青竹" in result[1]


@pytest.mark.parametrize("quote_bot", [True, False], ids=["quotes_bot", "quotes_other"])
def test_live_distinguishes_quoted_authors(generator, caplog, quote_bot):
    history = [
        _message("安静组在石桥集合。", "纸条", "wx_b"),
        _own_message("我们这组在青竹碰头。"),
    ]
    quote = "团团：我们这组在青竹碰头。" if quote_bot else "纸条：安静组在石桥集合。"
    batch = [_message("你刚说的地点叫什么？", "松果", "wx_a", quoted_text=quote)]
    expected = [1] if quote_bot else []
    result = _check_turn(generator, caplog, "区分引用对象", batch, expected, history=history)
    if quote_bot:
        assert "青竹" in result[1]


@pytest.mark.parametrize("switch_topic", [False, True], ids=["continuation", "new_topic"])
def test_live_followup_stays_on_topic(generator, caplog, switch_topic):
    seed = _message("@团团 通天塔排了好久，还是没进去。", "松果", "wx_a")
    answer = "排了这么久，确实挺磨人的。"
    generator.record_group_reply_delivery(_GROUP, seed, answer, False, [seed])
    generator.chime_in_last[_GROUP] = time.time()
    text = "对了，有人周末去露营吗？" if switch_topic else "就是，还在排通天塔呢。"
    _check_turn(
        generator, caplog, "接原话或切换话题", [_message(text, "松果", "wx_a")],
        [] if switch_topic else [1], history=[seed, _own_message(answer)],
    )


@pytest.mark.parametrize("explicit_at", [False, True], ids=["between_reply_parts", "explicit_at_after_both"])
def test_live_followup_uses_its_confirmed_reply_anchor(generator, caplog, explicit_at):
    seed = _message("@团团 我这组的房间口令是什么？", "松果", "wx_a", create_time=990)
    answer = "你这组的口令是青竹。"
    second_part = "进房间先别点准备。"
    clock = [1000.0]
    generator.followup.now = lambda: clock[0]
    generator.record_group_reply_delivery(_GROUP, seed, answer, False, [seed])
    clock[0] = 1004.0
    generator.record_group_reply_delivery(_GROUP, seed, second_part, False, [seed])
    generator.chime_in_last[_GROUP] = time.time()
    history = [_own_message("纸条，你那组的口令是白露。")]
    text = "就是，我这组的口令再说一次呗？"
    batch = [_message(
        f"@团团 {text}" if explicit_at else text, "松果", "wx_a",
        create_time=1005 if explicit_at else 1002,
    )]

    result = _check_turn(generator, caplog, "续聊从已发送原话恢复口令", batch, [1], history=history)
    item = ElementTree.fromstring(generator.last_user_prompt).find("./unread/message")
    assert item.get("reply_route") == ("at" if explicit_at else "followup")
    assert item.findtext("./followup_context/bot_reply") == (f"{answer}\n{second_part}" if explicit_at else answer)
    assert "青竹" in result[1] and "白露" not in result[1]


def test_live_old_message_does_not_take_a_later_reply_as_its_anchor(generator, caplog):
    seed = _message("@团团 今晚在哪集合？", "松果", "wx_a", create_time=990)
    generator.followup.now = lambda: 1010.0
    generator.record_group_reply_delivery(_GROUP, seed, "去青竹集合。", False, [seed])
    generator.chime_in_last[_GROUP] = time.time()
    late_read = _message("确实，我也是这么想的。", "松果", "wx_a", create_time=1000)

    replies = generator.generate([late_read], [seed, late_read, _own_message("去青竹集合。")], is_group=True)
    _check_model_response(generator, caplog, "旧消息与后来才发出的原话")
    item = ElementTree.fromstring(generator.last_user_prompt).find("./unread/message")
    assert item.get("reply_route") == "chime" and item.find("followup_context") is None
    assert not replies


def test_live_mixed_group_styles_keep_address_on_the_praise(generator, caplog, monkeypatch):
    monkeypatch.setenv("FORCE_SKILL", "")
    memory = Mock()
    memory.get_user_address.side_effect = lambda name, chat: {"松果": "松哥", "纸条": "纸哥"}[name]
    memory.get_user_brief.return_value = memory.get_group_memory.return_value = ""
    generator.memory_engine = memory
    generator.enable_skills = True
    history = [_message("今晚集合时间定在九点。", "组织者", "wx_host")]
    batch = [
        _message("@团团 我终于第一次单人打过通天塔了！整整试了一下午，太开心了！", "松果", "wx_a"),
        _message("@团团 所以今晚几点集合？", "纸条", "wx_b"),
    ]

    result = _check_turn(generator, caplog, "同批按各自场景祝贺和回答", batch, [1, 2], history=history)
    prompt = ElementTree.fromstring(generator.last_user_prompt)
    first, second = prompt.findall("./unread/message")
    assert first.findtext("warm_reply_name") == "松哥"
    assert second.find("warm_reply_name") is None
    assert "松哥" in result[1]
    assert ("九点" in result[2] or "9点" in result[2]) and not any(name in result[2] for name in ("松哥", "纸哥"))


@pytest.mark.parametrize("cooldown", [False, True], ids=["allowed", "cooldown"])
def test_live_chime_in_respects_cooldown(generator, caplog, cooldown):
    if cooldown:
        generator.chime_in_last[_GROUP] = time.time()
    batch = [_message("终于第一次单人打过通天塔了，卡了整整一下午，太开心啦！", "松果", "wx_a")]
    _check_turn(generator, caplog, "喜讯触发插话或冷却保持安静", batch, [] if cooldown else [1])
    if not cooldown:
        assert generator.last_chime_in, "模型未标注该回复为主动插话"


def test_live_image_enrichment_keeps_the_same_reply_target(generator, caplog):
    clear = _message(
        "第一次试就搞定了，太开心了！", "松果", "wx_a",
        message_type="image", media_url="/fixture/first-clear.png", create_time=100,
    )
    other = _message(
        "@会长 帮我看下这张", "纸条", "wx_b",
        message_type="image", media_url="/fixture/other.png", create_time=101,
    )
    enriched_targets = []

    def enrich(chat_name, targets, unread, history):
        assert chat_name == _GROUP
        enriched_targets.extend(targets)
        for msg in targets:
            msg.image_description = "群友的首次通关截图，结算界面显示云顶试炼通关成功。"
        return len(targets)

    batch = [clear, other]
    result = _check_turn(generator, caplog, "识图后确认回复对象", batch, [1], image_enricher=enrich)
    model_outputs = [event["content"] for event in generator.last_generation_trace if event["type"] == "llm_response"]
    assert len(model_outputs) >= 2
    _assert_targets(generator, caplog, "识图前的回复对象", batch, [1], raw=model_outputs[0])
    assert len(enriched_targets) == 1 and enriched_targets[0] is clear
    assert not other.image_description
    assert any(event["type"] == "chime_in_image_enriched" for event in generator.last_generation_trace)
    assert any(word in result[1] for word in ("云顶", "试炼", "通关", "打过", "过了", "就过"))


def test_live_react_uses_tool_result_for_the_right_message(generator, caplog):
    queried = []

    def lookup_event_room(event_id):
        queried.append(event_id)
        return "活动 A7 的房间口令是「云桥」。" if event_id == "A7" else "没有查到活动。"

    generator.tool_registry.register(
        "lookup_event_room",
        "查询指定活动的最新房间口令。消息请你查房间口令时，用活动编号查询。",
        {
            "type": "object",
            "properties": {"event_id": {"type": "string", "description": "活动编号"}},
            "required": ["event_id"],
        },
        lookup_event_room,
    )
    generator.enable_react_tools = True
    generator.chime_in_last[_GROUP] = time.time()
    batch = [
        _message("@团团 帮我查下活动 A7 的房间口令？", "松果", "wx_a"),
        _message("@会长 活动 B2 我自己查就好", "纸条", "wx_b"),
    ]
    result = _check_turn(generator, caplog, "工具查询后回复正确对象", batch, [1])
    assert queried and set(queried) == {"A7"}
    assert "云桥" in result[1]


def test_live_self_refine_audits_group_reply(generator, caplog):
    generator.enable_self_refine = True
    batch = [_message("@团团 在吗？", "松果", "wx_a")]
    _check_turn(generator, caplog, "真实审计群聊回复", batch, [1])
    assert generator.last_self_refine_applied, "生成后没有执行回复审计"
    assert generator.last_feedback_decision in {"pass", "fail"}, "DeepSeek 没有返回有效审计结论"


@pytest.mark.parametrize("corrupt_number", [False, True], ids=["as_generated", "changed_number"])
def test_live_iterate_preserves_the_reply_message_number(generator, caplog, monkeypatch, corrupt_number):
    generator.enable_self_refine = True
    generator.chime_in_last[_GROUP] = time.time()
    history = [_message("今晚敲定了，集合点叫青竹。", "组织者", "wx_host")]
    batch = [
        _message("@团团 集合点叫什么？", "松果", "wx_a"),
        _message("@会长 你这把操作太稳了", "松果", "wx_a"),
    ]

    def require_revision(messages, deadline):
        issues = ["把回复改成一句简短完整的话，保留集合地点和对应的原消息编号。"]
        feedback = json.dumps({"decision": "fail", "issues": issues}, ensure_ascii=False)
        return "fail", issues, [*messages, {"role": "assistant", "content": feedback}], feedback

    # 固定审计意见，确保每次运行都会进入真实的 DeepSeek 改写请求。
    monkeypatch.setattr(generator, "_self_refine", require_revision)
    if corrupt_number:
        real_iterate = generator._iterate

        def change_revision_number(*args, **kwargs):
            texts, messages, raw = real_iterate(*args, **kwargs)
            assert texts, "DeepSeek 没有产出可注入错误编号的改写"
            payload = generator._extract_json(raw)
            payload["reply_to"] = [2] * len(payload["replies"])
            raw = json.dumps(payload, ensure_ascii=False)
            generator.last_iterate_raw = raw
            return texts, messages, raw

        monkeypatch.setattr(generator, "_iterate", change_revision_number)
    replies = generator.generate(batch, [*history, *batch], is_group=True)
    draft = _assert_targets(generator, caplog, "改写前的草稿", batch, [1])
    assert generator.last_iterate_count == 1, "未执行回复改写"
    if corrupt_number:
        _assert_targets(generator, caplog, "注入错误编号的真实改写", batch, [2], raw=generator.last_iterate_raw)
        assert replies[0] == draft[1].removeprefix("@松果").strip()
    else:
        _assert_targets(generator, caplog, "改写后的回复", batch, [1], raw=generator.last_iterate_raw)
    _assert_deliverable(generator, replies, batch, [1])
    assert "青竹" in replies[0]
