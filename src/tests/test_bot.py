#!/usr/bin/env python3
"""L5 Bot Orchestrator 单元测试"""

import json
import os
from unittest.mock import Mock

import pytest

from src.action.login_recovery import LoginRecoveryResult, LoginRecoveryStatus
from src.bot.wechat_bot import WeChatBot
from src.capture.window_capture import WeChatNotReadyError
from src.layout.profile import PROFILE_WECHAT_MAC_1760X1280
from src.models.base import ActionResult, ChatListItem, ChatMessage, PerceptionResult, Rect, SenderType
from src.reply.generator import ReplyGenerator
from src.session.global_store import ChatState, GlobalStore


def _configure_group_reply_simulation(bot, monkeypatch, model, batch):
    group = batch[0].chat_name
    for key, value in {
        "ENABLE_DIRECT_GROUP_REPLY": "1", "ENABLE_CHIME_IN": "1",
        "CHIME_IN_COOLDOWN_MINUTES": "10", "CHIME_IN_QUIET_HOURS": "off",
        "ENABLE_SELF_REFINE": "0", "ENABLE_GAME_KNOWLEDGE": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("src.reply.generator.AT_KEEP_RATE", 0)
    monkeypatch.setattr("src.bot.wechat_bot.time.sleep", Mock())
    bot.group_config = None
    bot.generator = ReplyGenerator(llm_client=model)
    bot.generator.enable_skills = bot.generator.enable_react_tools = False
    bot.generator._started_at = 0
    bot.voice_policy = bot.sticker_policy = bot.memory_engine = None
    bot._wait_for_burst = Mock(return_value=False)
    bot.policy = Mock()
    bot.policy.should_reply.return_value = True
    bot.relationship_engine = Mock()
    bot.sender = Mock(silent_mode=False)
    bot.sender.send.return_value = ActionResult(success=True)
    bot.perception.perceive.return_value = PerceptionResult(group, batch, [], "", is_group=True)
    state = ChatState(group, group, is_group=True, messages=list(batch))
    store = bot.global_store
    store.chats[group] = state
    store._dirty = set()
    store.mark_replied.side_effect = lambda *args: GlobalStore.mark_replied(store, *args)
    store.merge_tick.side_effect = lambda *args, **kwargs: (state, [m for m in batch if not m.replied])
    return state


class TestWeChatBot:
    @pytest.fixture
    def bot(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("scripts.sync_knowledge.sync", lambda: False)
        monkeypatch.setattr("src.bot.wechat_bot.GlobalStore", Mock)
        monkeypatch.setattr("src.bot.wechat_bot.MemoryEngine", Mock)
        db = Mock()
        db._get_conn.return_value = Mock()
        monkeypatch.setattr("src.badcase.case_db.get_db", lambda: db)
        bot = WeChatBot(PROFILE_WECHAT_MAC_1760X1280, llm_client=Mock(), perception=Mock())
        bot.global_store.chats = {}
        bot.memory_engine.get_user_memory.return_value = ""
        bot.debug_logger = Mock(current=None)
        return bot

    def test_direct_reply_off_skips_keyword_flow_and_model(self, bot, monkeypatch):
        from src.bot.fixed_flow import FixedFlow

        monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
        bot.generator.enable_direct_group_reply = False
        bot.fixed_flow = FixedFlow(("符文",))
        msg = ChatMessage(text="@囡囡 符文", sender="甲", sender_type=SenderType.OTHER, chat_name="测试群")
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群", messages=[msg], chat_list_items=[], screenshot_path="", is_group=True,
        )
        bot.global_store.merge_tick.return_value = (Mock(messages=[msg]), [msg])
        bot.sender = Mock(silent_mode=False)
        bot._handle_fixed_flow = Mock()
        bot.generator.generate = Mock()

        bot.tick()

        bot._handle_fixed_flow.assert_not_called()
        bot.generator.generate.assert_not_called()
        bot.sender.send.assert_not_called()
        bot.global_store.mark_replied.assert_called_once_with("测试群", msg, "")

    def test_guild_excel_delivers_when_group_has_no_unread(self, bot):
        bot.guild_excel_flow = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群", messages=[], chat_list_items=[], screenshot_path="", is_group=True,
        )
        bot.global_store.merge_tick.return_value = (Mock(), [])
        bot.sender = Mock(silent_mode=False)

        bot.tick()

        bot.guild_excel_flow.poll.assert_called_once_with("测试群")

    def test_excel_help_and_another_users_menu_input_are_handled_in_the_same_tick(
        self, bot, monkeypatch, tmp_path,
    ):
        from src.bot.guild_excel import GuildExcelFlow
        from src.bot.menu_flow import MenuConfig, MenuFlow, MenuHandlerRegistry

        monkeypatch.setenv("ENABLE_GUILD_MONSTER_EXCEL", "1")
        monkeypatch.setenv("ENABLE_MENU_FLOW", "1")
        bot.group_config = None
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.sender = Mock(silent_mode=False)
        bot.sender.send.return_value = ActionResult(success=True)
        bot.generator.generate = Mock()
        group = "测试群"
        group_id = "test@chatroom"
        config = tmp_path / "menus.json"
        config.write_text(
            '{"triggers":{"游戏服务":"game"},"nodes":{'
            '"game":{"type":"menu","items":[{"key":"1","label":"开始","next":"done"}]},'
            '"done":{"type":"reply","text":"已处理游戏输入"}}}',
            encoding="utf-8",
        )
        bot.guild_excel_flow = GuildExcelFlow(bot.perception, bot._send_text, bot._send_file_to_chat)
        bot.menu_flow = MenuFlow(
            MenuConfig(config), MenuHandlerRegistry(), bot._send_text, bot._send_image,
            bot.global_store.mark_replied,
        )

        def msg(text, sender, id_):
            return ChatMessage(
                text=text, sender=sender, sender_wxid=f"wx_{sender}", sender_type=SenderType.OTHER,
                chat_name=group, chatroom_id=group_id, message_type="text", create_time=id_, local_id=id_,
            )

        trigger, help_msg, selection = msg("游戏服务", "甲", 1), msg("Excel帮助", "乙", 2), msg("1", "甲", 3)
        batches = [[trigger], [help_msg, selection]]
        bot.perception.perceive.side_effect = [
            PerceptionResult(group, batch, [], "", is_group=True, chatroom_id=group_id)
            for batch in batches
        ]
        bot.global_store.merge_tick.side_effect = [(Mock(messages=batch), batch) for batch in batches]

        bot.tick()
        bot.tick()

        sent = [call.args[0] for call in bot.sender.send.call_args_list]
        assert any("公会 Excel 指令" in text for text in sent)
        assert "@甲 已处理游戏输入" in sent
        assert [call.args[1] for call in bot.global_store.mark_replied.call_args_list] == [
            trigger, help_msg, selection,
        ]
        bot.generator.generate.assert_not_called()

    def test_study_quiz_uses_group_command_and_delivers_on_empty_tick(self, bot, monkeypatch, tmp_path):
        from src.bot.group_config import GroupConfig
        from src.bot.study_quiz import StudyQuizFlow
        from src.study_quiz import QuizResult

        monkeypatch.setenv("ENABLE_STUDY_QUIZ", "1")
        config = tmp_path / "study-groups.json"
        config.write_text('{"groups":{"测试群":{"study_quiz":true}}}')
        bot.group_config = GroupConfig(config)
        bot.sender = Mock(silent_mode=False)
        bot.sender.send_file.return_value = ActionResult(success=True)
        bot.generator.generate = Mock()
        bank = Mock()
        bank.generate.return_value = QuizResult((b"png fixture",))
        bot.study_quiz_flow = StudyQuizFlow(bank, bot._send_text, bot._send_image)
        group_id = "study@chatroom"
        msg = ChatMessage(text="出题：数学-1x1", sender="甲", sender_type=SenderType.OTHER, chat_name="测试群")
        bot.perception.perceive.side_effect = [
            PerceptionResult("测试群", [msg], [], "", is_group=True, chatroom_id=group_id),
            PerceptionResult("测试群", [], [], "", is_group=True, chatroom_id=group_id),
        ]
        bot.global_store.merge_tick.side_effect = [(Mock(messages=[msg]), [msg]), (Mock(messages=[]), [])]

        bot.tick()
        bot.study_quiz_flow._job.result(timeout=2)
        bot.tick()

        bot.global_store.mark_replied.assert_called_once_with("测试群", msg, "")
        bot.generator.generate.assert_not_called()
        bot.sender.send_file.assert_called_once()
        assert bot.sender.send_file.call_args.kwargs["chat_name"] == "测试群"

    def test_tick_no_new_messages(self, bot, tmp_path):
        """没有新消息时不发送回复"""
        mock_result = PerceptionResult(
            chat_name="测试群",
            messages=[ChatMessage(text="旧消息", sender="A", sender_type=SenderType.OTHER, chat_name="测试群")],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "1.png")
        )
        bot.perception = Mock()
        bot.perception.perceive.return_value = mock_result
        bot.policy = Mock()
        bot.policy.should_reply.return_value = False

        # mock global_store 返回空未回复列表
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (Mock(), [])

        bot.tick()

        bot.perception.perceive.assert_called_once()
        bot.global_store.merge_tick.assert_called_once()
        bot.global_store.mark_replied.assert_not_called()

    def test_tick_replies_to_new_message(self, bot, tmp_path):
        """有新消息且 policy 允许时发送回复"""
        msg = ChatMessage(text="在吗", sender="A", sender_type=SenderType.OTHER, chat_name="测试群")
        mock_result = PerceptionResult(
            chat_name="测试群",
            messages=[msg],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "2.png")
        )
        bot.perception = Mock()
        bot.perception.perceive.return_value = mock_result

        bot.policy = Mock()
        bot.policy.should_reply.return_value = True

        bot.generator = Mock()
        bot.generator.generate.return_value = ["在的"]

        bot.sender = Mock()
        bot.sender.send.return_value = ActionResult(success=True, sent_text="在的")

        mock_state = Mock()
        mock_state.pending_self_messages = []
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (mock_state, [msg])
        bot.global_store.chats = {"测试群": mock_state}

        bot.tick()

        bot.generator.generate.assert_called_once()
        bot.sender.send.assert_called_once_with("在的", chat_name="测试群")
        bot.global_store.mark_replied.assert_called_once()

    def test_tick_perception_none(self, bot):
        """perceive 返回 None 时直接跳过"""
        bot.perception = Mock()
        bot.perception.perceive.return_value = None
        bot.logger = Mock()

        bot.tick()

        bot.perception.perceive.assert_called_once()
        warning = bot.logger.warning.call_args.args[0]
        assert "实际启动 Bot 的应用" in warning
        assert "屏幕录制权限" in warning
        assert "自动化开发环境" in warning

    def test_tick_recovers_when_perception_reports_not_ready(self, bot, tmp_path):
        result = PerceptionResult(
            chat_name="测试群",
            messages=[],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "recovered.png"),
        )
        bot.perception = Mock()
        bot.perception.perceive.side_effect = [WeChatNotReadyError("需要登录"), result]
        bot._login_handler = Mock()
        bot._login_handler.handle.return_value = LoginRecoveryResult(
            LoginRecoveryStatus.SUCCESS, "已恢复"
        )
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (Mock(), [])

        bot.tick()

        assert bot.perception.perceive.call_count == 2
        bot._login_handler.handle.assert_called_once()

    def test_chat_switch_can_be_disabled(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("scripts.sync_knowledge.sync", lambda: False)
        monkeypatch.setattr("src.bot.wechat_bot.GlobalStore", Mock)
        monkeypatch.setattr("src.bot.wechat_bot.MemoryEngine", Mock)
        disabled_bot = WeChatBot(
            PROFILE_WECHAT_MAC_1760X1280,
            llm_client=Mock(),
            perception=Mock(),
            enable_chat_switch=False,
        )

        assert disabled_bot.enable_chat_switch is False
        assert disabled_bot._try_switch_to_unread_chat(Mock()) == ""

    def test_tick_policy_declines(self, bot, tmp_path):
        """policy 返回 False 时不生成回复"""
        msg = ChatMessage(text="在吗", sender="A", sender_type=SenderType.OTHER, chat_name="测试群")
        mock_result = PerceptionResult(
            chat_name="测试群",
            messages=[msg],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "3.png")
        )
        bot.perception = Mock()
        bot.perception.perceive.return_value = mock_result

        bot.policy = Mock()
        bot.policy.should_reply.return_value = False

        bot.generator = Mock()
        bot.sender = Mock()

        mock_state = Mock()
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (mock_state, [msg])

        bot.tick()

        bot.generator.generate.assert_not_called()
        bot.sender.send.assert_not_called()

    def test_on_message_callback(self, bot, tmp_path):
        """on_message 回调被正确触发"""
        callback = Mock()
        bot.on_message = callback

        msg = ChatMessage(text="hi", sender="A", sender_type=SenderType.OTHER, chat_name="测试群")
        mock_result = PerceptionResult(
            chat_name="测试群",
            messages=[msg],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "4.png")
        )
        bot.perception = Mock()
        bot.perception.perceive.return_value = mock_result

        bot.policy = Mock()
        bot.policy.should_reply.return_value = False
        mock_state = Mock()
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (mock_state, [msg])

        bot.tick()

        callback.assert_called_once_with(msg, mock_state)

    def test_send_to_chat(self, bot):
        """send_to_chat 主动发送接口"""
        bot.sender = Mock()
        bot.sender.send.return_value = ActionResult(success=True, sent_text="hello")

        result = bot.send_to_chat("测试群", "hello")

        assert result.success is True
        bot.sender.send.assert_called_once_with("hello", chat_name="测试群")

    def test_run_auto_keeps_fixed_interval(self, monkeypatch):
        """tick 耗时应从轮询间隔中扣除，避免周期持续漂移。"""
        bot = WeChatBot.__new__(WeChatBot)
        bot._tick_id = 1
        bot.logger = Mock()
        bot.tick = Mock(side_effect=lambda: setattr(bot, "running", False))
        monotonic = Mock(side_effect=[10.0, 12.0])
        sleep = Mock()
        monkeypatch.setattr("src.bot.wechat_bot.time.monotonic", monotonic)
        monkeypatch.setattr("src.bot.wechat_bot.time.sleep", sleep)

        bot.run_auto(interval=5.0)

        sleep.assert_called_once_with(3.0)

    def test_no_reply_chat_skips_llm_and_marks_processed(self, bot, tmp_path):
        msg = ChatMessage(text="推送", sender="公众号", sender_type=SenderType.OTHER, chat_name="公众号")
        bot.perception = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="公众号", messages=[msg], chat_list_items=[], screenshot_path=str(tmp_path / "skip.png")
        )
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock()
        bot.sender = Mock(silent_mode=False)
        state = Mock(messages=[msg])
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (state, [msg])

        bot.tick()

        bot.generator.generate.assert_not_called()
        bot.global_store.mark_replied.assert_called_once_with("公众号", msg, "")

    def test_partial_send_failure_does_not_retry_delivered_reply(self, bot, tmp_path, monkeypatch):
        bot._tick_id = 1
        msg = ChatMessage(text="分两条回", sender="A", sender_type=SenderType.OTHER, chat_name="测试群")
        bot.perception = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群", messages=[msg], chat_list_items=[], screenshot_path=str(tmp_path / "partial.png")
        )
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock()
        bot.generator.generate.return_value = ["第一条", "第二条"]
        bot.generator.text_for_logging.side_effect = lambda text: text
        bot.generator.messages_for_logging.side_effect = lambda messages: messages
        bot.sender = Mock(silent_mode=False)
        bot.sender.send.side_effect = [
            ActionResult(success=True, sent_text="第一条"),
            ActionResult(success=False, error="发送失败"),
        ]
        state = Mock(messages=[msg], pending_self_messages=[])
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (state, [msg])
        bot.global_store.chats = {"测试群": state}
        bot._update_tick_send_result = Mock()
        monkeypatch.setattr("src.bot.wechat_bot.time.sleep", Mock())

        bot.tick()

        bot.global_store.mark_replied.assert_called_once_with("测试群", msg, "第一条")
        bot._update_tick_send_result.assert_called_once_with(2, ["第一条"], success=False)

    @pytest.mark.parametrize("successes", [(False,), (True, False), (True, True)])
    def test_group_state_only_advances_for_successfully_delivered_replies(self, bot, monkeypatch, successes):
        monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
        model = Mock()
        model.chat.return_value = '{"replies":["@甲 在呀","@乙 欧皇"],"reply_to":[1,2],"chime_in":true}'
        group = "测试群"
        batch = [
            ChatMessage("@囡囡 在吗", "甲", SenderType.OTHER, group, sender_wxid="wx_a", create_time=100),
            ChatMessage("十连出红啦", "乙", SenderType.OTHER, group, sender_wxid="wx_b", create_time=101),
        ]
        state = _configure_group_reply_simulation(bot, monkeypatch, model, batch)
        bot.sender.send.side_effect = [ActionResult(success=success) for success in successes]

        bot.tick()

        assert bot.sender.send.call_count == len(successes)
        expected = {name for name, success in zip(("甲", "乙"), successes) if success}
        assert {name for name, _ in bot.generator.followup.candidates(group)} == expected
        assert (group in bot.generator.chime_in_last) == ("乙" in expected)
        assert [msg.reply_text for msg in batch] == [
            "在呀" if "甲" in expected else "",
            "欧皇" if "乙" in expected else "",
        ]
        assert [msg.replied for msg in batch] == [name in expected for name in ("甲", "乙")]
        if expected:
            recorded = bot.relationship_engine.record_replies.call_args
            assert recorded.kwargs["reply_source_messages"] == [m for m in batch if m.replied]

        if successes == (True, False):
            assert bot._in_send_backoff(group)
            bot._chat_send_backoff_until[group] = 0
            state.messages.extend(state.pending_self_messages)
            bot.generator._pending_group_replies.clear()
            model.chat.reset_mock()
            model.chat.return_value = '{"replies":[]}'
            bot.sender.send.side_effect = [ActionResult(success=True)]
            bot.sender.send.reset_mock()

            bot.tick()

            bot.sender.send.assert_called_once_with("欧皇", chat_name=group)
            model.chat.assert_not_called()
            assert [msg.reply_text for msg in batch] == ["在呀", "欧皇"]
            assert all(msg.replied for msg in batch)
            assert not bot._chat_send_failures

    def test_group_retries_the_unsent_part_of_the_same_message(self, bot, monkeypatch):
        monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
        model = Mock()
        model.chat.return_value = '{"replies":["第一条","第二条"],"reply_to":[1,1]}'
        msg = ChatMessage("@囡囡 讲一下", "甲", SenderType.OTHER, "测试群", is_at_me=True)
        _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        bot.sender.send.side_effect = [ActionResult(True), ActionResult(False), ActionResult(True)]

        bot.tick()
        assert not msg.replied

        bot.tick()
        assert bot.sender.send.call_count == 2
        bot._chat_send_backoff_until[msg.chat_name] = 0
        bot.tick()

        assert [call.args[0] for call in bot.sender.send.call_args_list] == ["第一条", "第二条", "第二条"]
        assert model.chat.call_count == 1
        assert msg.replied and msg.reply_text == "第一条 | 第二条"
        assert not bot._group_reply_retries

    @pytest.mark.parametrize("first_number", [1, 99])
    def test_invalid_reply_number_preserves_explicit_mentions(self, bot, monkeypatch, first_number):
        monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
        model = Mock()
        model.chat.return_value = json.dumps({"replies": ["@甲 在呀", "@乙 可以"], "reply_to": [first_number, 99]})
        group = "测试群"
        first = ChatMessage("@囡囡 在吗", "甲", SenderType.OTHER, group, create_time=100)
        second = ChatMessage("@囡囡 能说一下吗", "乙", SenderType.OTHER, group, create_time=101)
        state = _configure_group_reply_simulation(bot, monkeypatch, model, [first, second])

        bot.tick()

        assert first.replied == (first_number == 1)
        assert not second.replied
        state.messages.extend(state.pending_self_messages)
        model.chat.return_value = json.dumps({"replies": ["@乙 可以"], "reply_to": [1 if first.replied else 2]})
        bot.tick()

        assert 'handled="true"' not in bot.generator.last_user_prompt
        assert second.replied and second.reply_text == "可以"

    @pytest.mark.skipif(os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run")
    @pytest.mark.parametrize("scenario", ["send_failure", "invalid_number"])
    def test_live_group_reply_delivery(self, bot, monkeypatch, caplog, scenario):
        from src.tests.test_live_reply_addressing import _MODEL_SETTINGS, _check_model_response, _load_live_env
        from src.utils.qwen_client import QwenClient

        _load_live_env(monkeypatch, _MODEL_SETTINGS)
        monkeypatch.setenv("BOT_NAME", "团团")
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        monkeypatch.setenv("BUDDY_NAME", "阿序")
        monkeypatch.setenv("BUDDY_MATCH", "阿序")
        monkeypatch.setenv("ENABLE_PERSONA_FEW_SHOTS", "0")
        monkeypatch.setenv("ENABLE_FACT_CHECK", "0")
        client = QwenClient()
        assert "deepseek" in client.model.lower(), "请通过 LLM_MODEL 选择 DeepSeek 模型"
        real_chat = client.chat
        model_outputs = []

        def chat(*args, **kwargs):
            response = real_chat(*args, **kwargs)
            payload = ReplyGenerator._extract_json(response)
            if payload and payload.get("replies"):
                model_outputs.append(payload["replies"])
                if scenario == "invalid_number" and len(model_outputs) == 1:
                    payload["reply_to"] = [99] * len(payload["replies"])
                    return json.dumps(payload, ensure_ascii=False)
            return response

        model_spy = Mock(side_effect=chat)
        monkeypatch.setattr(client, "chat", model_spy)
        group = "模拟群"
        msg = ChatMessage("@团团 在吗？回我一句就好", "测试成员甲", SenderType.OTHER, group, is_at_me=True)
        _configure_group_reply_simulation(bot, monkeypatch, client, [msg])
        if scenario == "send_failure":
            bot.sender.send.side_effect = [ActionResult(False, error="模拟发送失败")]

        bot.tick()
        _check_model_response(bot.generator, caplog, scenario)
        assert model_outputs, "DeepSeek 没有生成非空的回复"
        assert not msg.replied
        if scenario == "send_failure":
            attempted = bot.sender.send.call_args.args[0]
            pending = bot._group_reply_retries[(group, None)].pending
            expected = [item.text for item in pending]
            assert expected[0] == attempted
            bot.sender.send.side_effect = None
            bot._chat_send_backoff_until[group] = 0
        else:
            bot.sender.send.assert_not_called()

        bot.tick()
        assert msg.replied and msg.reply_text
        if scenario == "send_failure":
            assert [call.args[0] for call in bot.sender.send.call_args_list] == [attempted, *expected]
            assert model_spy.call_count == 1
            assert msg.reply_text == " | ".join(expected)
        else:
            _check_model_response(bot.generator, caplog, scenario)
            assert len(model_outputs) == 2
            assert bot.sender.send.call_count >= 1
        print(f"{client.model} | {scenario} | {msg.reply_text}")

    def test_generation_failure_keeps_message_unreplied(self, bot, tmp_path):
        msg = ChatMessage(
            text="在吗",
            sender="A",
            sender_type=SenderType.OTHER,
            chat_name="测试群",
        )
        bot.perception = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群",
            messages=[msg],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "failed.png"),
        )
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock(last_generation_failed=True)
        bot.generator.generate.return_value = []
        bot.generator.text_for_logging.side_effect = lambda text: text
        bot.generator.messages_for_logging.side_effect = lambda messages: messages
        bot.sender = Mock(silent_mode=False)
        state = Mock(messages=[msg])
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (state, [msg])
        bot.global_store.chats = {"测试群": state}

        bot.tick()

        bot.global_store.mark_replied.assert_not_called()

    def test_explicit_no_reply_marks_message_replied(self, bot, tmp_path):
        msg = ChatMessage(
            text="不用回",
            sender="A",
            sender_type=SenderType.OTHER,
            chat_name="测试群",
        )
        bot.perception = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群",
            messages=[msg],
            chat_list_items=[],
            screenshot_path=str(tmp_path / "no_reply.png"),
        )
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock(last_generation_failed=False)
        bot.generator.generate.return_value = []
        bot.generator.text_for_logging.side_effect = lambda text: text
        bot.generator.messages_for_logging.side_effect = lambda messages: messages
        bot.sender = Mock(silent_mode=False)
        state = Mock(messages=[msg])
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (state, [msg])
        bot.global_store.chats = {"测试群": state}

        bot.tick()

        bot.global_store.mark_replied.assert_called_once_with(
            "测试群", msg, "(未回复)"
        )

    def test_chime_in_dropped_logs_cooldown_reason(self, bot, tmp_path):
        msg = ChatMessage(text="100 抽 5 件套", sender="A", sender_type=SenderType.OTHER, chat_name="测试群")
        bot.perception = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群", messages=[msg], chat_list_items=[], screenshot_path=str(tmp_path / "chime.png"),
        )
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock(last_generation_failed=False, last_chime_in_dropped=True)
        bot.generator.generate.return_value = []
        bot.generator.text_for_logging.side_effect = lambda text: text
        bot.generator.messages_for_logging.side_effect = lambda messages: messages
        bot.sender = Mock(silent_mode=False)
        state = Mock(messages=[msg])
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (state, [msg])
        bot.global_store.chats = {"测试群": state}
        bot.logger.log_decision = Mock()

        bot.tick()

        reasons = [c.kwargs.get("reason", "") for c in bot.logger.log_decision.call_args_list]
        assert any("主动插话冷却中" in r for r in reasons)
        bot.global_store.mark_replied.assert_called_once_with("测试群", msg, "(未回复)")


# ---- 回复语音 ----
from src.reply.voice_policy import DEFAULTS as VOICE_DEFAULTS  # noqa: E402
from src.reply.voice_policy import VoiceDecision  # noqa: E402

VOICE_YES = VoiceDecision(True, "概率命中", "被夸感谢", "哼，算你有眼光", "调皮", "带点笑意", 1.0)


class TestVoiceReply:
    @pytest.fixture
    def bot(self, monkeypatch, tmp_path):
        monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("scripts.sync_knowledge.sync", lambda: False)
        monkeypatch.setattr("src.bot.wechat_bot.GlobalStore", Mock)
        monkeypatch.setattr("src.bot.wechat_bot.MemoryEngine", Mock)
        monkeypatch.setattr("src.bot.wechat_bot.time.sleep", Mock())
        db = Mock()
        db._get_conn.return_value = Mock()
        monkeypatch.setattr("src.badcase.case_db.get_db", lambda: db)
        self.opener = Mock()
        self.opener.return_value.is_current.return_value = True
        monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", self.opener)
        bot = WeChatBot(PROFILE_WECHAT_MAC_1760X1280, llm_client=Mock(), perception=Mock())
        bot.debug_logger = Mock(current=None)
        bot.memory_engine = None
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock(last_voice_meta={"scene": "被夸感谢", "mood": "调皮"})
        bot.generator.generate.return_value = ["@A 哼，算你有眼光"]
        bot.generator.text_for_logging.side_effect = lambda text: text
        bot.generator.messages_for_logging.side_effect = lambda messages: messages
        bot.sender = Mock(silent_mode=False)
        bot.sender.send.return_value = ActionResult(success=True)
        bot._update_tick_send_result = Mock()
        bot.voice_policy = Mock()
        bot.voice_policy.decide.return_value = VOICE_YES
        bot.voice_reply_config = VOICE_DEFAULTS.__class__(**{**VOICE_DEFAULTS.__dict__, "dry_run": False})
        bot._voice_sender = Mock(last_pressed=False)
        bot._voice_sender.send.return_value = ActionResult(success=True)
        return bot

    def _tick(self, bot, tmp_path, chat="测试群", is_group=True):
        msg = ChatMessage(text="囡囡好可爱", sender="A", sender_type=SenderType.OTHER, chat_name=chat)
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name=chat, messages=[msg], chat_list_items=[], screenshot_path=str(tmp_path / "v.png"),
            is_group=is_group,
        )
        state = Mock(messages=[msg], pending_self_messages=[])
        bot.global_store = Mock()
        bot.global_store.merge_tick.return_value = (state, [msg])
        bot.global_store.chats = {chat: state}
        bot.tick()
        return msg, state

    def test_dry_run_logs_and_sends_text(self, bot, tmp_path, caplog):
        bot.voice_reply_config = VOICE_DEFAULTS
        with caplog.at_level("INFO"):
            msg, _ = self._tick(bot, tmp_path)
        bot._voice_sender.send.assert_not_called()
        bot.sender.send.assert_called_once_with("@A 哼，算你有眼光", chat_name="测试群")
        assert "[VoiceReply] 本会发语音" in caplog.text

    def test_voice_replaces_text_and_records_tag(self, bot, tmp_path):
        msg, state = self._tick(bot, tmp_path)
        bot._voice_sender.send.assert_called_once_with("哼，算你有眼光", "调皮", rate=1.0, style="带点笑意")
        bot.sender.send.assert_not_called()
        bot.global_store.mark_replied.assert_called_once_with("测试群", msg, "[语音] 哼，算你有眼光")
        assert state.pending_self_messages[0].text == "[语音] 哼，算你有眼光"
        bot.voice_policy.record_sent.assert_called_once_with("测试群", True)
        bot._update_tick_send_result.assert_called_once()
        assert bot._update_tick_send_result.call_args.kwargs["success"] is True

    def test_voice_failure_falls_back_to_text_once(self, bot, tmp_path):
        bot._voice_sender.send.return_value = ActionResult(success=False, error="合成失败")
        self._tick(bot, tmp_path)
        bot.sender.send.assert_called_once_with("@A 哼，算你有眼光", chat_name="测试群")  # 主动场合兜底保留原回复（含 @）
        bot.voice_policy.record_sent.assert_called_once_with("测试群", False)

    def test_chat_check_failure_falls_back_to_text(self, bot, tmp_path):
        self.opener.return_value.is_current.return_value = False
        self._tick(bot, tmp_path)
        self.opener.return_value.open.assert_not_called()  # 只读校验，绝不切换会话
        bot._voice_sender.send.assert_not_called()
        bot.sender.send.assert_called_once_with("@A 哼，算你有眼光", chat_name="测试群")

    def test_request_fallback_sends_accept_text(self, bot, tmp_path):
        bot.generator.generate.return_value = ["哼，才不给你听"]
        bot.voice_policy.decide.return_value = VoiceDecision(True, "答应", "要听语音", "好啦就一句哦", "不情愿", None, 0.95)
        bot._voice_sender.send.return_value = ActionResult(success=False, error="合成失败")
        self._tick(bot, tmp_path)
        bot.sender.send.assert_called_once_with("好啦就一句哦", chat_name="测试群")

    def test_silent_non_whitelist_never_voices(self, bot, tmp_path):
        bot.sender = Mock(silent_mode=True)
        bot.sender.in_silent_whitelist.return_value = False
        bot.sender.send.return_value = ActionResult(success=False, error="静默", skipped=True)
        self._tick(bot, tmp_path)
        bot._voice_sender.send.assert_not_called()

    def test_failure_after_recording_started_skips_text_fallback(self, bot, tmp_path):
        """已按下右 Option 后失败：微信已发出（半截）语音，不能再补文字。"""
        def send(*args, **kwargs):  # 真实情况：send 过程中按下了右 Option 后播放失败
            bot._voice_sender.last_pressed = True
            return ActionResult(success=False, error="播放失败")
        bot._voice_sender.send.side_effect = send
        msg, _ = self._tick(bot, tmp_path)
        bot.sender.send.assert_not_called()
        bot.global_store.mark_replied.assert_called_once_with("测试群", msg, "[语音] 哼，算你有眼光")
        bot.voice_policy.record_sent.assert_called_once_with("测试群", True)

    def test_stale_pressed_flag_does_not_block_fallback(self, bot, tmp_path):
        """上一次成功发送留下 last_pressed=True，本次在窗口校验就失败 → 仍要补文字。"""
        bot._voice_sender.last_pressed = True
        self.opener.return_value.is_current.return_value = False
        self._tick(bot, tmp_path)
        bot.sender.send.assert_called_once_with("@A 哼，算你有眼光", chat_name="测试群")

    def test_private_chat_skips_policy(self, bot, tmp_path):
        self._tick(bot, tmp_path, chat="Alice", is_group=False)
        bot.voice_policy.decide.assert_not_called()
        bot.sender.send.assert_called_once()

    def test_mock_generator_meta_ignored(self, bot, tmp_path):
        from src.reply.voice_policy import VoiceReplyPolicy
        bot.voice_policy = VoiceReplyPolicy(bot.voice_reply_config, {}, 0.0)
        bot.generator.last_voice_meta = Mock()
        self._tick(bot, tmp_path)
        bot._voice_sender.send.assert_not_called()
        bot.sender.send.assert_called_once_with("@A 哼，算你有眼光", chat_name="测试群")

    def test_sticker_replace_silent_skip_does_not_fallback_to_text(self, bot, tmp_path):
        """静默模式下 replace 发图返回 skipped=True：不回退发文字，避免误报发图失败。"""
        from src.reply.sticker_policy import StickerDecision, StickerReplyConfig

        bot.voice_policy = None
        bot.image_describer = None
        bot.generator.last_reply_targets = []
        bot.sticker_reply_config = StickerReplyConfig(
            dry_run=False,
            stickers_dir=tmp_path,
            append_probability=1.0,
            replace_probability=1.0,
            cooldown_replies=0,
            cooldown_minutes=0,
            recent_no_repeat=5,
            replace_max_chars=8,
        )
        bot.sticker_policy = Mock()
        bot.sticker_policy.decide.return_value = StickerDecision(
            send_sticker=True,
            mode="replace",
            image_path=tmp_path / "a.png",
            tag="谢谢",
            reason="命中发送",
        )
        bot.sender.send_file.return_value = ActionResult(
            success=False,
            sent_text="[文件] a.png",
            error="静默模式跳过发送文件",
            skipped=True,
        )
        self._tick(bot, tmp_path)
        bot.sender.send_file.assert_called_once()
        bot.sender.send.assert_not_called()
        bot.sticker_policy.record_sent.assert_not_called()


def test_disabled_config_no_prompt(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("scripts.sync_knowledge.sync", lambda: False)
    monkeypatch.setattr("src.bot.wechat_bot.GlobalStore", Mock)
    monkeypatch.setattr("src.bot.wechat_bot.MemoryEngine", Mock)
    monkeypatch.setattr("src.bot.wechat_bot.load_voice_reply_config", lambda: None)
    bot = WeChatBot(PROFILE_WECHAT_MAC_1760X1280, llm_client=Mock(), perception=Mock())
    assert bot.voice_policy is None and bot.voice_reply_config is None
    assert bot.generator.voice_prompt == ""



class TestSwitchRespectsSilentWhitelist:
    """静默模式下，切换未读聊天只切到白名单里的聊天。"""

    @pytest.fixture
    def bot(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("scripts.sync_knowledge.sync", lambda: False)
        monkeypatch.setattr("src.bot.wechat_bot.GlobalStore", Mock)
        monkeypatch.setattr("src.bot.wechat_bot.MemoryEngine", Mock)
        self.clicked = []
        clicker = Mock()
        clicker.click_item.side_effect = lambda item: self.clicked.append(item.nickname) or True
        monkeypatch.setattr("src.bot.wechat_bot.ChatListClicker", lambda *a, **k: clicker)
        bot = WeChatBot(PROFILE_WECHAT_MAC_1760X1280, llm_client=Mock(), perception=Mock())
        bot._weflow_mode = "ocr"
        bot.debug_logger = Mock(current=None)
        bot.sender = Mock(silent_mode=True)
        bot.sender.in_silent_whitelist.side_effect = lambda name: name.startswith("人格测试")
        self.item = lambda name, unread: ChatListItem(name, "", unread, "", Rect(0, 0, 10, 10))
        return bot

    def _result(self, items):
        return PerceptionResult(chat_name="其他群", messages=[], chat_list_items=items, screenshot_path="",
                                window_rect=Rect(0, 0, 880, 640), scale_factor=2.0)

    def test_skips_non_whitelisted_chat_with_more_unread(self, bot):
        result = self._result([self.item("弓箭2战神公会", "8"), self.item("人格测试", "2")])
        assert bot._try_switch_to_unread_chat(result) == "人格测试"
        assert self.clicked == ["人格测试"]

    def test_no_switch_when_only_non_whitelisted_unread(self, bot):
        result = self._result([self.item("弓箭2战神公会", "8")])
        assert bot._try_switch_to_unread_chat(result) == ""
        assert self.clicked == []

    def test_switches_freely_when_not_silent(self, bot):
        bot.sender.silent_mode = False
        result = self._result([self.item("弓箭2战神公会", "8"), self.item("人格测试", "2")])
        assert bot._try_switch_to_unread_chat(result) == "弓箭2战神公会"

    @pytest.mark.parametrize('success', [True, False])
    def test_fixed_flow_bypasses_generator(self, bot, monkeypatch, success):
        from src.bot.fixed_flow import FixedFlow
        monkeypatch.setenv('BOT_AT_KEYWORD', '囡囡')
        bot.fixed_flow = FixedFlow(('宝藏',))
        monkeypatch.setattr(FixedFlow, 'reply', lambda self, message, keyword: '收到，已进入固定处理流程（关键词：宝藏）')
        fixed = ChatMessage(text='@囡囡 看宝藏', sender='A', sender_type=SenderType.OTHER, chat_name='测试群')
        normal = ChatMessage(text='普通聊天', sender='B', sender_type=SenderType.OTHER, chat_name='测试群')
        state = Mock(messages=[fixed, normal], pending_self_messages=[])
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name='测试群', messages=[fixed, normal], chat_list_items=[], screenshot_path='')
        bot.global_store.merge_tick.return_value = (state, [fixed, normal])
        bot.global_store.chats = {'测试群': state}
        bot.policy = Mock()
        bot.policy.should_reply.return_value = True
        bot.generator = Mock()
        bot.sender = Mock(silent_mode=False)
        bot.no_reply_chats = []
        bot._filter_online_silence = lambda chat, unread, replies: replies
        bot._send_text = Mock(return_value=ActionResult(success=success, error=None if success else 'failed'))
        bot.tick()
        bot.generator.generate.assert_not_called()
        bot._send_text.assert_called_once_with('测试群', '收到，已进入固定处理流程（关键词：宝藏）')
        if success:
            bot.global_store.mark_replied.assert_called_once_with('测试群', fixed, '收到，已进入固定处理流程（关键词：宝藏）')
            assert len(state.pending_self_messages) == 1
        else:
            bot.global_store.mark_replied.assert_not_called()
            assert not state.pending_self_messages
