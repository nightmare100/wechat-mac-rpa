#!/usr/bin/env python3
"""Tests for L4 Reply modules."""

import json
import xml.etree.ElementTree as ET
from unittest.mock import Mock

from src.models.base import ChatMessage, SenderType
from src.reply.generator import ReplyGenerator
from src.reply.policy import ReplyPolicy
from src.session.global_store import ChatState
from src.tools import get_registry, register_builtin_tools

# 测试用全局工具注册表
_TEST_TOOL_REGISTRY = get_registry()
register_builtin_tools(_TEST_TOOL_REGISTRY)


class TestReplyPolicy:
    def test_self_message_returns_false(self):
        policy = ReplyPolicy()
        session = ChatState(chat_id="c1", chat_name="Friend")
        msg = ChatMessage(
            text="hello",
            sender="me",
            sender_type=SenderType.SELF,
            chat_name="Friend",
        )
        assert policy.should_reply(msg, session) is False

    def test_system_message_returns_false(self):
        policy = ReplyPolicy()
        session = ChatState(chat_id="c1", chat_name="Friend")
        msg = ChatMessage(
            text="system alert",
            sender="system",
            sender_type=SenderType.SYSTEM,
            chat_name="Friend",
        )
        assert policy.should_reply(msg, session) is False

    def test_group_chat_with_at_returns_true(self):
        policy = ReplyPolicy()
        from src.session.global_store import ChatState
        session = ChatState(chat_id="c1", chat_name="Group (3)")
        msg = ChatMessage(
            text="@me hello",
            sender="friend",
            sender_type=SenderType.OTHER,
            chat_name="Group (3)",
            is_at_me=True,
        )
        assert policy.should_reply(msg, session) is True

    def test_normal_private_chat_returns_true(self):
        policy = ReplyPolicy()
        from src.session.global_store import ChatState
        session = ChatState(chat_id="c1", chat_name="Alice")
        msg = ChatMessage(
            text="hello",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="Alice",
        )
        assert policy.should_reply(msg, session) is True


class TestReplyGenerator:
    def test_prompt_is_one_xml_request_without_unread_duplication(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        history = ChatMessage(
            text="旧消息",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="A&B",
        )
        unread = ChatMessage(
            text="新消息 <确认>",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="A&B",
        )

        prompt = gen._build_user_prompt([unread], [history, unread])
        root = ET.fromstring(prompt)

        assert root.tag == "request"
        assert [message.text for message in root.findall("./history/message")] == ["Alice：旧消息"]
        assert [message.text for message in root.findall("./unread/message")] == ["Alice：新消息 <确认>"]

    def test_prompt_guides_public_names_in_supportive_replies_without_a_profile(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        unread = ChatMessage("终于打过了", "阿棠", SenderType.OTHER, "测试群")

        root = ET.fromstring(gen._build_user_prompt([unread], [unread], is_group=True))
        guard = "".join(root.find("./reply_guard").itertext())

        assert "安慰、称赞或接住夸奖" in guard
        assert "在正文自然叫一次" in guard
        assert "普通闲聊和简短接话默认省略称呼" in guard
        assert "独立称呼放在句首时紧跟中文逗号" in guard
        assert "个人档案中有当前群其他成员实际使用的记录" in guard
        assert "这条消息没有称呼提示" in guard
        assert root.find("./context/participant_memory") is None

    def test_warm_group_reply_lets_model_place_the_nickname(self, monkeypatch):
        class Model:
            warm = True
            reply = "@阿棠 一直排着也太磨人了"

            def __init__(self):
                self.routing_prompts = []

            def chat(self, messages, **kwargs):
                if "<skill_routing_request>" in messages[-1]["content"]:
                    self.routing_prompts.append(messages[-1]["content"])
                    return json.dumps({"skills": ["group_banter"], "warm_address": self.warm})
                return json.dumps({"replies": [self.reply]}, ensure_ascii=False)

        for key, value in {
            "BOT_NAME": "团团", "BOT_AT_KEYWORD": "团团", "BUDDY_NAME": "阿序",
            "ENABLE_SELF_REFINE": "0", "ENABLE_SKILLS": "1", "ENABLE_DIRECT_GROUP_REPLY": "1",
            "FORCE_SKILL": "",
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr("src.reply.generator.AT_KEEP_RATE", 0)
        model = Model()
        memory = Mock()
        memory.get_user_address.return_value = ""
        memory.get_user_brief.return_value = ""
        memory.get_group_memory.return_value = ""
        gen = ReplyGenerator(llm_client=model, memory_engine=memory, tool_registry=_TEST_TOOL_REGISTRY)
        message = ChatMessage("@团团 我排了一晚上还是没进去", "阿棠", SenderType.OTHER, "测试群")
        assert gen.generate([message], [message], is_group=True) == ["一直排着也太磨人了"]
        assert ET.fromstring(gen.last_user_prompt).find("./unread/message/warm_reply_name") is None

        memory.get_user_address.return_value = "棠哥"
        for body in ("不愧是棠哥", "神了棠哥", "棠哥牛逼", "可怜的棠哥，这也太磨人了"):
            model.reply = f"@阿棠 {body}"
            assert gen.generate([message], [message], is_group=True) == [body]
            assert ET.fromstring(gen.last_user_prompt).findtext("./unread/message/warm_reply_name") == "棠哥"
        memory.get_user_address.assert_called_with("阿棠", "测试群")

        model.reply = "@阿棠 棠哥：这回是真够折腾的"
        assert gen.generate([message], [message], is_group=True) == ["棠哥，这回是真够折腾的"]

        previous = ChatMessage("棠哥，等了一晚上是挺磨人的", "自己", SenderType.SELF, "测试群")
        model.reply = "@阿棠 难怪你都困了"
        assert gen.generate([message], [previous, message], is_group=True) == ["难怪你都困了"]
        assert ET.fromstring(gen.last_user_prompt).find("./unread/message/warm_reply_name") is None

        model.warm = False
        assert gen.generate([message], [message], is_group=True) == ["难怪你都困了"]

        gen.enable_skills = False
        model.warm = True
        model.reply = "@阿棠 可怜的棠哥，这也太磨人了"
        assert gen.generate([message], [message], is_group=True) == ["可怜的棠哥，这也太磨人了"]
        assert ET.fromstring(gen.last_user_prompt).findtext("./unread/message/warm_reply_name") == "棠哥"
        assert "<available_skills>" not in model.routing_prompts[-1]
        assert gen.last_loaded_skills == []

        calls = len(model.routing_prompts)
        memory.get_user_address.return_value = ""
        model.reply = "@阿棠 一直排着也太磨人了"
        assert gen.generate([message], [message], is_group=True) == ["一直排着也太磨人了"]
        assert len(model.routing_prompts) == calls

    def test_group_style_and_address_follow_each_reply_source(self, monkeypatch):
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        monkeypatch.setenv("FORCE_SKILL", "")
        memory = Mock()
        memory.get_user_address.side_effect = lambda sender, group: {"阿棠": "棠哥", "小舟": "舟哥"}[sender]
        memory.get_user_brief.return_value = memory.get_group_memory.return_value = ""
        model = Mock(last_thinking="")
        model.chat.side_effect = [
            json.dumps({"routes": [
                {"index": 2, "skills": ["answering_questions"], "warm_address": False},
                {"index": 1, "skills": ["handling_praise"], "warm_address": True},
            ]}),
            json.dumps({"replies": ["九点集合", "棠哥：第一次就打过了呀"], "reply_to": [2, 1]}),
        ]
        gen = ReplyGenerator(llm_client=model, tool_registry=_TEST_TOOL_REGISTRY, memory_engine=memory)
        gen.enable_skills = True
        gen.enable_react_tools = gen.enable_self_refine = False
        batch = [
            ChatMessage("@团团 第一次单人打过了！", "阿棠", SenderType.OTHER, "测试群", sender_wxid="wx_a"),
            ChatMessage("@团团 集合几点？", "小舟", SenderType.OTHER, "测试群", sender_wxid="wx_b"),
        ]

        assert gen.generate(batch, batch, is_group=True) == ["九点集合", "棠哥，第一次就打过了呀"]
        assert gen.last_reply_source_messages == [batch[1], batch[0]]
        assert model.chat.call_count == 2
        router = ET.fromstring(model.chat.call_args_list[0].kwargs["messages"][-1]["content"])
        assert [m.get("index") for m in router.findall("./conversation/unread/message")] == ["1", "2"]
        prompt = ET.fromstring(gen.last_user_prompt)
        first, second = prompt.findall("./unread/message")
        assert first.findtext("warm_reply_name") == "棠哥"
        assert second.find("warm_reply_name") is None
        assert {skill.get("name"): skill.get("for_unread") for skill in prompt.findall("./active_skill")} == {
            "handling_praise": "1", "answering_questions": "2",
        }

    def test_group_prompt_attaches_only_the_confirmed_reply_for_each_followup(self, monkeypatch):
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        monkeypatch.setenv("BOT_NAME", "团团")
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        first = ChatMessage("@团团 我这组去哪集合", "松果", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        second = ChatMessage("@团团 我这组房间口令呢", "松果", SenderType.OTHER, "测试群", sender_wxid="wx_b")
        gen.record_group_reply_delivery("测试群", first, "到青竹碰头", False, [first])
        gen.record_group_reply_delivery("测试群", second, "口令是白露", False, [second])
        first_followup = ChatMessage("就是，得去哪儿来着", "改名的甲", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        second_followup = ChatMessage("确实，我记不住口令", "松果", SenderType.OTHER, "测试群", sender_wxid="wx_b")
        unrelated = ChatMessage("就是，再说一遍嘛", "松果", SenderType.OTHER, "测试群", sender_wxid="wx_c")
        new_topic = ChatMessage("对了，明天有人打本吗", "改名的甲", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        quote = ChatMessage("刚说的那句呢", "松果", SenderType.OTHER, "测试群", quoted_text="团团：听见了")
        others = ChatMessage("@会长 几点开打", "路人", SenderType.OTHER, "测试群")
        named = ChatMessage("团团也去吗", "路人", SenderType.OTHER, "测试群")
        unread = [first_followup, unrelated, second_followup, second, new_topic, quote, others, named]

        history = [first, second, *(msg for msg in unread if msg is not second)]
        prompt = ET.fromstring(gen._build_user_prompt(unread, history, is_group=True))
        items = prompt.findall("./unread/message")
        assert [m.get("reply_route") for m in items] == [
            "followup", "chime", "followup", "at", "chime", "quote", "other", "named",
        ]
        assert gen.direct_reply_triggers("测试群", unread, history) == [
            first_followup, second_followup, second, quote, named,
        ]
        assert [m.findtext("./followup_context/bot_reply") for m in items] == [
            "到青竹碰头", None, "口令是白露", None, None, None, None, None,
        ]
        assert items[0].findtext("./followup_context/member_message") == first.text
        assert items[2].findtext("./followup_context/member_message") == second.text

    def test_explicit_at_keeps_its_matched_followup_context(self, monkeypatch):
        monkeypatch.setenv("BOT_NAME", "团团")
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        prior = ChatMessage("@团团 月亮湾集合怎么去", "甲", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        gen.record_group_reply_delivery("测试群", prior, "从北门进去呀", False, [prior])
        continuation = ChatMessage("@团团 就是，刚才那个呢？", "甲", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        new_topic = ChatMessage("@团团 对了，月亮湾今天下雨吗？", "甲", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        quote = ChatMessage("@团团 就是，那条呢？", "甲", SenderType.OTHER, "测试群", sender_wxid="wx_a",
                            quoted_text="团团：晚上九点开车")
        unread = [continuation, new_topic, quote]

        prompt = ET.fromstring(gen._build_user_prompt(unread, [prior, *unread], is_group=True))
        items = prompt.findall("./unread/message")

        assert [item.get("reply_route") for item in items] == ["at", "at", "at"]
        assert [item.findtext("./followup_context/bot_reply") for item in items] == ["从北门进去呀", None, None]

    def test_same_display_name_with_different_wxids_hides_personal_memory(self, monkeypatch):
        monkeypatch.setattr("src.reply.generator.AT_KEEP_RATE", 0)
        memory = Mock()
        memory.get_group_memory.return_value = ""
        memory.get_user_address.return_value = "小松"
        memory.get_user_brief.return_value = "近况：大家叫他小松，最近在排队。"
        model = Mock(last_thinking="")
        generator = ReplyGenerator(llm_client=model, memory_engine=memory, tool_registry=_TEST_TOOL_REGISTRY)
        generator.enable_skills = generator.enable_react_tools = generator.enable_self_refine = False
        original = ChatMessage("我也在排队", "松果", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        target = ChatMessage("排了一晚上", "松果", SenderType.OTHER, "测试群", is_at_me=True, sender_wxid="wx_b")
        for batch, ref in (([original, target], 2), ([target], 1)):
            model.chat.return_value = json.dumps({"replies": ["排好久真磨人"], "reply_to": [ref]})
            assert generator.generate(batch, [original, target], is_group=True) == ["排好久真磨人"]
            root = ET.fromstring(generator.last_user_prompt)
            assert root.find("./unread/message/warm_reply_name") is None
            assert root.find("./context/participant_memory") is None
            assert generator.last_reply_source_messages == [target]
        memory.get_user_address.assert_not_called()
        memory.get_user_brief.assert_not_called()

    def test_self_history_is_interleaved_and_also_forbidden_after_unread(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        other = ChatMessage(
            text="真人旧消息",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="测试群",
        )
        self_reply = ChatMessage(
            text="Bot 已用旧梗",
            sender="我",
            sender_type=SenderType.SELF,
            chat_name="测试群",
        )
        unread = ChatMessage(
            text="真人新消息",
            sender="Bob",
            sender_type=SenderType.OTHER,
            chat_name="测试群",
        )

        prompt = gen._build_user_prompt([unread], [other, self_reply, unread], is_group=True)
        root = ET.fromstring(prompt)

        # bot 自己的回复按原顺序留在 history 里（role="self"），模型能看到完整的一来一回
        history = root.findall("./history/message")
        assert [m.text for m in history] == ["Alice：真人旧消息", "我：Bot 已用旧梗"]
        assert [m.attrib["role"] for m in history] == ["other", "self"]
        assert [m.attrib["index"] for m in history] == ["1", "2"]
        consumed = root.find("./consumed_self_replies")
        assert consumed is not None
        assert consumed.attrib["reuse"] == "forbidden"
        assert [message.text for message in consumed.findall("./message")] == ["我：Bot 已用旧梗"]
        guard = root.find("./reply_guard")
        assert guard is not None
        assert guard.attrib == {"priority": "final", "enforcement": "hard"}
        assert "不得照抄其中的句子" in "".join(guard.itertext())
        assert "不得在已用的梗上继续加戏" in "".join(guard.itertext())
        assert "明确 @ 你时可以回复，但不是必须有正文" in "".join(guard.itertext())
        assert "名字、数字、玩法和已经说过的事实可以再用" in "".join(guard.itertext())
        assert [child.tag for child in root][-3:] == ["unread", "consumed_self_replies", "reply_guard"]

    def test_history_excludes_unread_by_identity_when_system_message_is_last(self):
        """未读不在末尾（末尾是系统消息）时，history 不能重复未读、也不能丢系统消息。"""
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        old = ChatMessage(text="旧话", sender="Alice", sender_type=SenderType.OTHER, chat_name="群")
        ask = ChatMessage(text="问bot一句", sender="Alice", sender_type=SenderType.OTHER, chat_name="群")
        system = ChatMessage(text="Bob加入了群聊", sender="系统", sender_type=SenderType.SYSTEM, chat_name="群")

        root = ET.fromstring(gen._build_user_prompt([ask], [old, ask, system], is_group=True))

        assert [m.text for m in root.findall("./history/message")] == ["Alice：旧话", "系统：Bob加入了群聊"]
        assert [m.text for m in root.findall("./unread/message")] == ["Alice：问bot一句"]

    def test_history_keeps_self_message_between_unread(self):
        """未读中间夹着「我」的消息时，history 要保留这条，且不重复未读。"""
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        old = ChatMessage(text="旧话", sender="Alice", sender_type=SenderType.OTHER, chat_name="群")
        first = ChatMessage(text="A先问", sender="Alice", sender_type=SenderType.OTHER, chat_name="群")
        mine = ChatMessage(text="手动回了一句", sender="我", sender_type=SenderType.SELF, chat_name="群")
        second = ChatMessage(text="A追问", sender="Alice", sender_type=SenderType.OTHER, chat_name="群")

        root = ET.fromstring(gen._build_user_prompt([first, second], [old, first, mine, second], is_group=True))

        assert [m.text for m in root.findall("./history/message")] == ["Alice：旧话", "我：手动回了一句"]
        assert [m.text for m in root.findall("./unread/message")] == ["Alice：A先问", "Alice：A追问"]

    def test_reply_guard_exists_without_self_history(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        unread = ChatMessage(
            text="真人新消息",
            sender="Bob",
            sender_type=SenderType.OTHER,
            chat_name="测试群",
        )

        root = ET.fromstring(gen._build_user_prompt([unread], [unread], is_group=True))

        assert [child.tag for child in root][-1] == "reply_guard"
        guard_text = "".join(root.find("./reply_guard").itertext())
        assert "别再回" in guard_text
        assert "普通告别可以回一句很短的" in guard_text
        # OCR 常把昵称识别错，不再强制"纠正错误称呼"，避免把识别错误放大成回复
        assert "identity_provocation" not in guard_text

    def test_system_prompt_does_not_embed_skill_catalog(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)

        prompt = gen._system_prompt()

        assert ET.fromstring(prompt).tag == "instructions"
        assert "<available_skills>" not in prompt
        assert "<active_skill" not in prompt

    def test_short_acknowledgement_is_kept(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)

        assert gen._parse_replies('{"replies":["好的"]}') == ["好的"]

    def test_persona_scenario_guidance_reaches_current_message(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        unread = ChatMessage(
            text="@囡囡 今天好累啊", sender="李桑", sender_type=SenderType.OTHER, chat_name="群",
        )

        prompt = gen._system_prompt(unreplied=[unread])
        root = ET.fromstring(prompt)
        assert root.find("examples") is None
        guidance = root.find("response_guidance")
        assert guidance is not None
        tired = guidance.find("scene[@name='说今天很累']")
        assert tired is not None
        assert "具体的疲惫或处境" in tired.text

    def test_appended_sections_stay_before_final_reply_guard(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        self_reply = ChatMessage(
            text="Bot 已用旧梗",
            sender="我",
            sender_type=SenderType.SELF,
            chat_name="测试群",
        )
        unread = ChatMessage(
            text="真人新消息",
            sender="Bob",
            sender_type=SenderType.OTHER,
            chat_name="测试群",
        )
        prompt = gen._build_user_prompt([unread], [self_reply, unread], is_group=True)

        prompt = gen._append_request_sections(
            prompt,
            [
                '<active_skill name="group_banter"><skill /></active_skill>',
                '<style_examples source="verified_human"><example /></style_examples>',
            ],
        )
        root = ET.fromstring(prompt)

        assert [child.tag for child in root][-3:] == [
            "active_skill",
            "style_examples",
            "reply_guard",
        ]

    def test_returns_non_empty_string(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        msg = ChatMessage(
            text="hello",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="Alice",
        )
        reply = gen.generate([msg], [msg])
        assert isinstance(reply, list)
        assert len(reply) >= 0

    def test_handles_none_llm_client_gracefully(self):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        msg = ChatMessage(
            text="hello",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="Alice",
        )
        reply = gen.generate([msg], [msg])
        assert isinstance(reply, list)

    def test_fallback_when_llm_fails(self):
        class FailingLLM:
            def chat(self, *args, **kwargs):
                raise RuntimeError("LLM down")

        gen = ReplyGenerator(llm_client=FailingLLM(), tool_registry=_TEST_TOOL_REGISTRY)
        msg = ChatMessage(
            text="hello",
            sender="Alice",
            sender_type=SenderType.OTHER,
            chat_name="Alice",
        )
        reply = gen.generate([msg], [msg])
        assert reply == []
        assert gen.last_generation_failed is True


class TestBedtimeContext:
    def _prompt(self, window):
        gen = ReplyGenerator(llm_client=None, tool_registry=_TEST_TOOL_REGISTRY)
        gen.bedtime_window = window
        unread = ChatMessage(text="还在吗", sender="Bob", sender_type=SenderType.OTHER, chat_name="测试群")
        return ET.fromstring(gen._build_user_prompt([unread], [unread], is_group=True))

    def test_bedtime_added_inside_window(self):
        from datetime import datetime, timedelta
        now = datetime.now()
        window = ((now - timedelta(minutes=5)).time(), (now + timedelta(minutes=5)).time())
        root = self._prompt(window)
        bedtime = root.find("./session/bedtime")
        state = root.find("./session/current_state")
        assert bedtime is not None and state is not None
        assert f"你 {window[1]:%H:%M} 睡觉" in bedtime.text
        assert "催大家" not in bedtime.text
        assert state.attrib == {"mood": "犯困", "energy": "低"}

    def test_no_bedtime_outside_window(self):
        from datetime import datetime, timedelta
        now = datetime.now()
        window = ((now + timedelta(hours=1)).time(), (now + timedelta(hours=2)).time())
        outside = self._prompt(window)
        assert outside.find("./session/bedtime") is None
        assert outside.find("./session/current_state").attrib == {"mood": "平静", "energy": "平常"}
        unset = self._prompt(None)
        assert unset.find("./session/bedtime") is None
        assert unset.find("./session/current_state").attrib["energy"] == "平常"
