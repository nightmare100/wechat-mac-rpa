"""Real-provider reply simulation without a WeChat sender.

Run from the submodule:
    RUN_LIVE_REPLY_TEST=1 .venv/bin/python -m pytest -s src/tests/test_live_reply_addressing.py
"""

import os
import re
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from src.memory.engine import MemoryEngine
from src.models.base import ChatMessage, SenderType
from src.reply.generator import ReplyGenerator
from src.tools.tool_registry import ToolRegistry
from src.utils.qwen_client import QwenClient


_PROJECT = Path(__file__).resolve().parents[2]
_MODEL_SETTINGS = {"LLM_API_KEY", "DEEPSEEK_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ENABLE_SELF_REFINE", "ENABLE_SKILLS"}


def _load_live_env(monkeypatch, names):
    env_file = _PROJECT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            key = key.strip()
            if key in names and key not in os.environ:
                monkeypatch.setenv(key, value.strip())


def _route_decision(generator):
    response = next(
        (event["content"] for event in generator.last_generation_trace if event["type"] == "skill_router_response"),
        "",
    )
    return (generator._extract_json(response) or {}).get("warm_address")


def _check_model_response(generator, caplog, label):
    if not generator.last_generation_failed:
        return
    if "nodename nor servname provided" in caplog.text:
        pytest.fail(f"{label}：真实模型端点的 DNS 解析失败，未取得回复", pytrace=False)
    error = re.search(r"\[ERROR [^:]+: (\w+):", generator.last_raw_response)
    pytest.fail(f"{label}：真实模型未返回有效回复（{error[1] if error else '请求或响应失败'}）", pytrace=False)


@pytest.mark.skipif(os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run")
def test_live_group_reply_addressing(monkeypatch, caplog, tmp_path, request):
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
        "CHIME_IN_COOLDOWN_MINUTES": "0",
        "CHIME_IN_QUIET_HOURS": "off",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("src.reply.generator.AT_KEEP_RATE", 0)

    memory = MemoryEngine()
    request.addfinalizer(memory.shutdown)
    memory.wiki_dir = tmp_path
    memory._aliases, memory._facts, memory._corrections, memory._entity_corrections = {}, {}, {}, {}
    users = tmp_path / "users"
    users.mkdir()
    (users / "树影备忘.md").write_text(
        "# 树影备忘\n\n## 别名\n- 群友叫他「阿棠」（来源：模拟群 2026-11-29）\n",
        encoding="utf-8",
    )
    assert memory.get_user_address("树影备忘", "模拟群") == "阿棠"
    client = QwenClient()
    generator = ReplyGenerator(
        llm_client=client, memory_engine=memory, tool_registry=ToolRegistry(), enable_timestamps=False,
    )
    generator.enable_react_tools = False
    print(f"真实模型 {client.model}，使用当前人设和合成群聊消息，ENABLE_SKILLS={int(generator.enable_skills)}")

    def message(text, sender="树影备忘", sender_type=SenderType.OTHER):
        return ChatMessage(text, sender, sender_type, "模拟群")

    cases = [
        ("普通接话", message("@团团 你也看到更新公告了吗"), [], True),
        ("安慰", message("@团团 我排了一晚上还是没进去"), [], False),
        ("称赞", message("终于第一次打过了，试了一下午"), [], False),
        ("接住夸奖", message("@团团 你刚才接得真好"), [], False),
        ("没有档案称呼", message("@团团 排了一晚还没轮到我", "纸条备忘"), [], True),
        (
            "连续接话",
            message("就是，差点都等睡着了"),
            [
                message("@团团 我排了一晚上还是没进去"),
                message("阿棠，等了一晚上是挺磨人的", "自己", SenderType.SELF),
            ],
            True,
        ),
    ]
    cases[-1][1].quoted_text = "团团：阿棠，等了一晚上是挺磨人的"
    failures = []
    warm_address_count = 0
    integrated_address_count = 0
    for label, unread, history, omit_name in cases:
        caplog.clear()
        replies = generator.generate([unread], [*history, unread], is_group=True)
        _check_model_response(generator, caplog, label)
        print(f"{label} | {unread.text} | {replies} | warm_address={_route_decision(generator)}")
        if not replies:
            failures.append(f"{label}没有回应")
        if any(re.match(r"^阿棠(?:\s*[:：]|\s+(?![，,\s])\S)", reply) for reply in replies):
            failures.append(f"{label}的句首称呼后缺少逗号")
        has_name = any("阿棠" in reply for reply in replies)
        if any(unread.sender in reply for reply in replies):
            failures.append(f"{label}使用了微信显示名")
        if omit_name and has_name:
            failures.append(f"{label}仍带称呼")
        if not omit_name and has_name:
            warm_address_count += 1
            if any("阿棠" in reply and not re.match(r"^阿棠\s*[，,]", reply) for reply in replies):
                integrated_address_count += 1

    if warm_address_count == 0:
        failures.append("三个安慰或夸奖场景都没有称呼")
    elif integrated_address_count == 0:
        failures.append("称呼都放在固定的句首逗号前，没有融进句子")
    assert not failures, "；".join(failures)


@pytest.mark.skipif(os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run")
def test_live_reply_with_real_profile(monkeypatch, caplog):
    """Use the real wiki for nickname lookup and send only the selected scenario to the model."""
    keys = ("LIVE_REPLY_SENDER", "LIVE_REPLY_CHAT", "LIVE_REPLY_TEXT")
    sender, chat, text = (os.environ.get(key, "").strip() for key in keys)
    if not all((sender, chat, text)):
        pytest.skip("set LIVE_REPLY_SENDER, LIVE_REPLY_CHAT and LIVE_REPLY_TEXT")
    _load_live_env(
        monkeypatch, _MODEL_SETTINGS | {"BOT_NAME", "BOT_AT_KEYWORD", "BUDDY_NAME", "BUDDY_MATCH", "PERSONA_PATH"},
    )
    for key in ("ENABLE_PERSONA_FEW_SHOTS", "ENABLE_GAME_KNOWLEDGE", "ENABLE_FACT_CHECK"):
        monkeypatch.setenv(key, "0")
    monkeypatch.setenv("ENABLE_DIRECT_GROUP_REPLY", "1")
    monkeypatch.setattr("src.reply.generator.AT_KEEP_RATE", 0)

    memory = MemoryEngine()
    try:
        address = memory.get_user_address(sender, chat)
    finally:
        memory.shutdown()
    expected_name = os.environ.get("LIVE_REPLY_EXPECT_NAME", "").strip()
    if expected_name:
        assert address == expected_name, "档案中没有匹配的称呼记录"

    def empty_memory(*args, **kwargs):
        return ""

    selected_memory = SimpleNamespace(
        get_user_address=lambda name, group: address if (name, group) == (sender, chat) else "",
        get_user_brief=empty_memory,
        get_group_memory=empty_memory,
    )
    client = QwenClient()
    generator = ReplyGenerator(llm_client=client, memory_engine=selected_memory, tool_registry=ToolRegistry())
    generator.enable_react_tools = False
    # Explicitly address the bot so a startup cooldown does not block the simulated reply.
    body = f"@{os.environ['BOT_NAME']} {text}"
    message = ChatMessage(body, sender, SenderType.OTHER, chat, is_at_me=True)
    print(f"模型 {client.model} | 群 {chat} | 发言人 {sender} | 档案可用称呼 {address or '无'}")
    replies = generator.generate([message], [message], is_group=True)
    _check_model_response(generator, caplog, "真实档案模拟")
    hint = ""
    if generator.last_user_prompt:
        hint = ElementTree.fromstring(generator.last_user_prompt).findtext("./unread/message/warm_reply_name", "")
    print(f"场景判断 {_route_decision(generator)} | 本轮称呼提示 {hint or '无'} | 模型回复 {replies}")
    if expected_name:
        assert hint == expected_name, "本轮未选用该称呼"
        assert any(expected_name in reply for reply in replies), "模型正文里没有带上该称呼"
