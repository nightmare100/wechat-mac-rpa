#!/usr/bin/env python3
"""L5 Bot Orchestrator 单元测试"""

import json
import os
import time
from collections import Counter
from dataclasses import replace
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from src.action.login_recovery import LoginRecoveryResult, LoginRecoveryStatus
from src.bot.group_config import GroupConfig
from src.bot.wechat_bot import WeChatBot
from src.capture.window_capture import WeChatNotReadyError
from src.layout.profile import PROFILE_WECHAT_MAC_1760X1280
from src.models.base import ActionResult, ChatListItem, ChatMessage, PerceptionResult, Rect, SenderType
from src.reply.generator import ReplyGenerator
from src.reply.sticker_policy import DEFAULTS as STICKER_DEFAULTS, StickerPolicy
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
    bot.relationship_engine.record_replies.return_value = {}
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


def _configure_group_sticker_simulation(bot, tmp_path):
    root = tmp_path / "stickers"
    image = root / "安慰" / "fixture.png"
    image.parent.mkdir(parents=True)
    image.touch()
    bot.sticker_reply_config = replace(STICKER_DEFAULTS, stickers_dir=root, dry_run=False, replace_probability=1)
    bot.sticker_policy = StickerPolicy(bot.sticker_reply_config, rng=lambda: 0)
    bot.generator.sticker_prompt = "表情标签：{{STICKER_TAGS}}"
    bot.generator.sticker_tags_provider = bot.sticker_policy.available_tags
    bot._send_image = Mock(return_value=ActionResult(True))


def _configure_live_deepseek(monkeypatch):
    from src.tests.test_live_reply_addressing import _MODEL_SETTINGS, _load_live_env
    from src.utils.qwen_client import QwenClient

    _load_live_env(monkeypatch, _MODEL_SETTINGS)
    for key, value in {
        "BOT_NAME": "团团", "BOT_AT_KEYWORD": "团团", "BUDDY_NAME": "阿序", "BUDDY_MATCH": "阿序",
        "ENABLE_PERSONA_FEW_SHOTS": "0", "ENABLE_FACT_CHECK": "0",
    }.items():
        monkeypatch.setenv(key, value)
    client = QwenClient()
    assert "deepseek" in client.model.lower(), "请通过 LLM_MODEL 选择 DeepSeek 模型"
    return client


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

    @pytest.mark.parametrize("text", ["@团团 在吗", "终于通关了", "就是，排了好久"])
    def test_night_quiet_skips_chat_but_keeps_service_polling(self, bot, monkeypatch, text):
        model = Mock(last_thinking="")
        msg = ChatMessage(text, "甲", SenderType.OTHER, "模拟群", is_at_me=text.startswith("@"))
        _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        monkeypatch.setattr(bot.generator, "in_chime_in_quiet_hours", lambda *args, **kwargs: True)
        monkeypatch.setenv("ENABLE_GUILD_MONSTER_EXCEL", "1")
        bot.guild_excel_flow = Mock()
        bot.guild_excel_flow.handle.return_value = None
        retry_key = (msg.chat_name, None)
        bot._group_reply_retries[retry_key] = Mock()
        bot._retry_group_replies = Mock()
        bot.tick()
        model.chat.assert_not_called()
        bot.sender.send.assert_not_called()
        bot.guild_excel_flow.poll.assert_called_once_with(msg.chat_name)
        bot._retry_group_replies.assert_not_called()
        assert retry_key not in bot._group_reply_retries
        assert msg.replied and msg.reply_text == "(夜间静默)"

    def test_night_quiet_allows_keyword_function_before_chat_filter(self, bot, monkeypatch):
        model = Mock(last_thinking="")
        msg = ChatMessage("@团团 符文", "甲", SenderType.OTHER, "模拟群", is_at_me=True)
        _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        monkeypatch.setattr(bot.generator, "in_chime_in_quiet_hours", lambda *args, **kwargs: True)
        bot._handle_fixed_flow = Mock(return_value=True)

        bot.tick()

        bot._handle_fixed_flow.assert_called_once()
        assert bot._handle_fixed_flow.call_args.args[:2] == (msg.chat_name, [msg])
        model.chat.assert_not_called()
        bot.global_store.mark_replied.assert_not_called()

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

    @pytest.mark.parametrize("quiet", [False, True])
    def test_guild_excel_delivers_when_group_has_no_unread(self, bot, monkeypatch, quiet):
        monkeypatch.setattr(bot.generator, "in_chime_in_quiet_hours", lambda *args, **kwargs: quiet)
        monkeypatch.setenv("ENABLE_GUILD_MONSTER_EXCEL", "1")
        monkeypatch.setenv("ENABLE_MENU_FLOW", "1")
        bot.group_config = None
        bot.guild_excel_flow = Mock()
        bot.menu_flow = Mock()
        bot.perception.perceive.return_value = PerceptionResult(
            chat_name="测试群", messages=[], chat_list_items=[], screenshot_path="", is_group=True,
        )
        bot.global_store.merge_tick.return_value = (Mock(), [])
        bot.sender = Mock(silent_mode=False)

        bot.tick()

        bot.guild_excel_flow.poll.assert_called_once_with("测试群")
        bot.menu_flow.poll.assert_called_once_with("测试群", None, allowed=True)

    @pytest.mark.parametrize("quiet", [False, True])
    def test_excel_help_and_another_users_menu_input_are_handled_in_the_same_tick(
        self, bot, monkeypatch, tmp_path, quiet,
    ):
        from src.bot.guild_excel import GuildExcelFlow
        from src.bot.menu_flow import MenuConfig, MenuFlow, MenuHandlerRegistry

        monkeypatch.setattr(bot.generator, "in_chime_in_quiet_hours", lambda *args, **kwargs: quiet)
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

    @pytest.mark.parametrize("quiet", [False, True])
    def test_study_quiz_uses_group_command_and_delivers_on_empty_tick(self, bot, monkeypatch, tmp_path, quiet):
        from src.bot.group_config import GroupConfig
        from src.bot.study_quiz import StudyQuizFlow
        from src.study_quiz import QuizResult

        monkeypatch.setattr(bot.generator, "in_chime_in_quiet_hours", lambda *args, **kwargs: quiet)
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

    def test_followup_retry_keeps_both_sent_parts_and_spends_one_round(self, bot, monkeypatch):
        monkeypatch.setenv("BOT_AT_KEYWORD", "囡囡")
        group = "测试群"
        seed = ChatMessage("@囡囡 集合怎么走？", "甲", SenderType.OTHER, group, sender_wxid="wx_a", create_time=90)
        followup = replace(seed, text="就是，怎么走来着？", create_time=105)
        batch = [followup]
        model = Mock()
        model.chat.return_value = '{"replies":["在青竹集合","从南门进"],"reply_to":[1,1]}'
        state = _configure_group_reply_simulation(bot, monkeypatch, model, batch)
        clock = [100.0]
        bot.generator.followup.now = lambda: clock[0]
        bot.generator.followup.randint = lambda lo, hi: 2
        bot.generator.record_group_reply_delivery(group, seed, "去青竹集合吧", False, [seed])
        bot.sender.send.side_effect = [ActionResult(True), ActionResult(False), ActionResult(True)]

        clock[0] = 106.0
        bot.tick()
        assert not followup.replied
        assert bot.generator.followup.candidates(group) == [("甲", 1)]

        between = replace(seed, text="确实，在哪碰头来着？", create_time=107)
        batch.append(between)
        state.messages.append(between)
        clock[0] = 110.0
        bot._chat_send_backoff_until[group] = 0
        bot.tick()

        assert [call.args[0] for call in bot.sender.send.call_args_list] == ["在青竹集合", "从南门进", "从南门进"]
        assert model.chat.call_count == 1
        assert bot.generator.followup.candidates(group) == [("甲", 1)]
        assert followup.reply_text == "在青竹集合 | 从南门进"
        after = replace(seed, text="就是，走哪边来着？", create_time=111)
        prompt = ElementTree.fromstring(bot.generator._build_user_prompt(
            [between, after], [*state.messages, after], is_group=True,
        ))
        assert [m.findtext("./followup_context/bot_reply") for m in prompt.findall("./unread/message")] == [
            "在青竹集合", "在青竹集合\n从南门进",
        ]

    @pytest.mark.parametrize("live", [
        False,
        pytest.param(True, marks=pytest.mark.skipif(
            os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run",
        )),
    ], ids=["stub", "deepseek"])
    def test_text_delivery_waits_for_outgoing_message(self, bot, monkeypatch, caplog, live):
        from src.action.message_sender import WeChatMessageSender
        from src.tests.test_live_reply_addressing import _check_model_response
        from src.tests.test_message_sender import MockSystemAutomation

        model = _configure_live_deepseek(monkeypatch) if live else Mock(last_thinking="")
        if not live:
            model.chat.return_value = '{"replies":["在呀"],"reply_to":[1]}'
        group = "模拟群"
        msg = ChatMessage("@团团 在吗？只要回一句", "甲", SenderType.OTHER, group, is_at_me=True)
        state = _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        snapshot = Mock(return_value=Counter({("local", 1): 1}))
        sender = WeChatMessageSender(automation=MockSystemAutomation(), outgoing_text_snapshot=snapshot)
        pasted = []
        monkeypatch.setattr(sender, "_pbcopy", lambda text: (pasted.append(text) or 0, ""))
        monkeypatch.setattr(sender, "_verify", lambda: (pasted[-1], 0, 0))
        press_return = Mock(return_value=(0, ""))
        monkeypatch.setattr(sender, "_send_return", press_return)
        bot.sender = sender

        bot.tick()
        if live:
            _check_model_response(bot.generator, caplog, "微信确认前保持原请求未读")
        press_return.assert_called_once()
        assert not msg.replied and not state.pending_self_messages
        assert not bot.generator.followup.candidates(group)
        assert pasted and bot._group_reply_retries
        snapshot.return_value = Counter({("local", 1): 1, ("local", 2): 1})
        bot._chat_send_backoff_until[group] = 0

        bot.tick()

        press_return.assert_called_once()
        assert msg.replied and msg.reply_text == pasted[0]
        assert bot.generator.followup.candidates(group)
        assert not bot._group_reply_retries

    @pytest.mark.parametrize("live", [
        False,
        pytest.param(True, marks=pytest.mark.skipif(
            os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run",
        )),
    ], ids=["stub", "deepseek"])
    def test_tracememo_missing_outgoing_checks_window_without_resending(self, bot, monkeypatch, caplog, live):
        from src.action.message_sender import WeChatMessageSender
        from src.tests.test_live_reply_addressing import _check_model_response
        from src.tests.test_message_sender import MockSystemAutomation

        model = _configure_live_deepseek(monkeypatch) if live else Mock(last_thinking="")
        if not live:
            model.chat.return_value = '{"replies":["在呀"],"reply_to":[1]}'
        group = "模拟群"
        msg = ChatMessage("@团团 在吗？只要回一句", "甲", SenderType.OTHER, group, is_at_me=True, create_time=10)
        state = _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        bot.perception.source_name = "tracememo"
        bot.perception.started_at = 0
        bot.perception.recent_group_messages_by_name.return_value = []
        monkeypatch.setattr(bot, "_prepare_send_target", Mock(return_value=True))
        visible = Mock(return_value=Counter({"visible": 1}))
        clock = [100.0]
        monkeypatch.setattr("src.action.message_sender.time.monotonic", lambda: clock[0])
        sender = WeChatMessageSender(
            automation=MockSystemAutomation(),
            outgoing_text_snapshot=bot._outgoing_text_snapshot,
            visible_text_snapshot=visible,
            window_lock=bot._window_lock,
        )
        pasted = []
        monkeypatch.setattr(sender, "_pbcopy", lambda text: (pasted.append(text) or 0, ""))
        monkeypatch.setattr(sender, "_verify", lambda: (pasted[-1], 0, 0))
        press_return = Mock(return_value=(0, ""))
        monkeypatch.setattr(sender, "_send_return", press_return)
        bot.sender = sender

        bot.tick()
        if live:
            _check_model_response(bot.generator, caplog, "TraceMemo 缺少已发消息时检查聊天窗口")
        assert not msg.replied and not state.pending_self_messages
        assert bot._consecutive_send_failures == 0

        clock[0] += 16
        bot._chat_send_backoff_until[group] = 0
        bot.tick()
        press_return.assert_called_once()
        assert not msg.replied and len(pasted) == 1
        assert bot._consecutive_send_failures == 0
        assert bot._chat_send_failures[group] == 2

        visible.return_value = Counter({"visible": 2})
        bot._chat_send_backoff_until[group] = 0
        bot.tick()

        press_return.assert_called_once()
        assert msg.replied and msg.reply_text == pasted[0]
        assert len(state.pending_self_messages) == 1
        assert not bot._group_reply_retries

    def test_cancelled_text_receipt_cannot_confirm_another_users_identical_reply(self, bot, monkeypatch):
        from src.action.message_sender import WeChatMessageSender
        from src.tests.test_message_sender import MockSystemAutomation

        monkeypatch.setenv("BOT_NAME", "团团")
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        group = "模拟群"
        first = ChatMessage("@团团 第一件事", "甲", SenderType.OTHER, group, sender_wxid="wx_a")
        batch = [first]
        model = Mock(last_thinking="")
        model.chat.return_value = '{"replies":["收到"],"reply_to":[1]}'
        state = _configure_group_reply_simulation(bot, monkeypatch, model, batch)
        snapshot = Mock(return_value=Counter())
        sender = WeChatMessageSender(automation=MockSystemAutomation(), outgoing_text_snapshot=snapshot)
        monkeypatch.setattr(sender, "_verify", lambda: ("收到", 0, 0))
        press_return = Mock(return_value=(0, ""))
        monkeypatch.setattr(sender, "_send_return", press_return)
        bot.sender = sender

        bot.tick()
        retry = bot._group_reply_retries[(group, None)]
        assert retry.pending[0].receipt is not None and not first.replied
        cancellation = replace(first, text="@团团 刚才那个问题不用回了")
        batch.append(cancellation)
        state.messages.append(cancellation)
        bot.tick()
        assert first.replied and not first.reply_text and not bot._group_reply_retries

        # 甲的消息现在才出现在聊天记录里。乙的新发送应以它作为已存在的消息。
        snapshot.return_value = Counter({("local", 1): 1})
        second = replace(first, text="@团团 第二件事", sender="乙", sender_wxid="wx_b", replied=False)
        batch.append(second)
        state.messages.append(second)
        bot.tick()

        assert press_return.call_count == 2
        assert not second.replied and not second.reply_text
        retry = bot._group_reply_retries[(group, None)]
        assert retry.pending[0].source is second
        assert retry.pending[0].receipt.before == snapshot.return_value

        snapshot.return_value = Counter({("local", 1): 1, ("local", 2): 1})
        bot._chat_send_backoff_until[group] = 0
        bot.tick()
        assert press_return.call_count == 2
        assert second.replied and second.reply_text == "收到"

    @pytest.mark.parametrize("live", [
        False,
        pytest.param(True, marks=pytest.mark.skipif(
            os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run",
        )),
    ], ids=["stub", "deepseek"])
    def test_generation_backoff_keeps_unread_until_model_recovers(self, bot, monkeypatch, caplog, live):
        from src.tests.test_live_reply_addressing import _check_model_response

        model = _configure_live_deepseek(monkeypatch) if live else Mock(last_thinking="")
        recovered_chat = model.chat
        if not live:
            recovered_chat.return_value = '{"replies":["在呀"],"reply_to":[1]}'
        retrying_chat = Mock(side_effect=RuntimeError("模拟模型端点不可用"))
        monkeypatch.setattr(model, "chat", retrying_chat)
        group = "模拟群"
        msg = ChatMessage("@团团 在吗？只要回一句", "甲", SenderType.OTHER, group, is_at_me=True)
        _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        clock = [100.0]
        monkeypatch.setattr("src.bot.wechat_bot.time.monotonic", lambda: clock[0])

        bot.tick()
        assert retrying_chat.call_count == 3
        assert bot._generation_backoff[group] == (1, 115.0)
        for _ in range(3):
            bot.tick()
        assert retrying_chat.call_count == 3 and not msg.replied
        clock[0] = 115.0
        bot.tick()
        assert retrying_chat.call_count == 6
        assert bot._generation_backoff[group] == (2, 145.0)
        bot.sender.send.assert_not_called()

        monkeypatch.setattr(model, "chat", recovered_chat)
        clock[0] = 145.0
        bot.tick()

        if live:
            _check_model_response(bot.generator, caplog, "模型退避后恢复")
        assert msg.replied and msg.reply_text and msg.reply_text != "(未回复)"
        assert group not in bot._generation_backoff
        bot.sender.send.assert_called()

    def test_sender_can_cancel_a_pending_part_during_send_backoff(self, bot, monkeypatch):
        monkeypatch.setenv("BOT_NAME", "团团")
        group = "测试群"
        source = ChatMessage("讲一下", "甲", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a")
        cancellation = ChatMessage("@团团 刚才那个问题不用回了", "甲", SenderType.OTHER, group, sender_wxid="wx_a")
        batch = [source]
        model = Mock()
        model.chat.return_value = '{"replies":["第一条","第二条"],"reply_to":[1,1]}'
        state = _configure_group_reply_simulation(bot, monkeypatch, model, batch)
        bot.sender.send.side_effect = [ActionResult(True), ActionResult(False)]
        bot.tick()
        assert bot._in_send_backoff(group)

        batch.append(cancellation)
        state.messages.append(cancellation)
        bot.tick()

        assert [call.args[0] for call in bot.sender.send.call_args_list] == ["第一条", "第二条"]
        assert source.replied and source.reply_text == "第一条"
        assert cancellation.replied and not cancellation.reply_text
        assert not bot._group_reply_retries and not bot._in_send_backoff(group)
        assert model.chat.call_count == 1

    @pytest.mark.parametrize(("speaker_id", "text"), [
        ("wx_b", "@团团 刚才那个问题不用回了"),
        ("wx_a", "@会长 不用回了"),
        ("wx_a", "@团团那条 不用回了"),
        ("wx_a", "@团团 不用回了是什么意思？"),
    ], ids=["same_name_other_member", "addresses_someone_else", "bot_name_prefix", "asks_about_phrase"])
    def test_unrelated_cancellation_does_not_stop_group_retry(self, bot, monkeypatch, speaker_id, text):
        monkeypatch.setenv("BOT_NAME", "团团")
        group = "测试群"
        source = ChatMessage("在吗", "甲", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a")
        batch = [source]
        model = Mock()
        model.chat.return_value = '{"replies":["在呀"],"reply_to":[1]}'
        state = _configure_group_reply_simulation(bot, monkeypatch, model, batch)
        bot.sender.send.side_effect = [ActionResult(False), ActionResult(True)]
        bot.tick()

        message = ChatMessage(text, "甲", SenderType.OTHER, group, sender_wxid=speaker_id)
        batch.append(message)
        state.messages.append(message)
        bot._chat_send_backoff_until[group] = 0
        bot.tick()

        assert source.replied and source.reply_text == "在呀"
        assert not message.replied

    @pytest.mark.parametrize("text", ["算了，这条不用回了", "别再回我了"])
    def test_cancellation_quoting_a_pending_message_only_cancels_that_message(self, bot, monkeypatch, text):
        group = "测试群"
        older = ChatMessage("集合地点？", "甲", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a")
        newer = ChatMessage("集合时间？", "甲", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a")
        batch = [older, newer]
        model = Mock()
        model.chat.return_value = '{"replies":["青竹","九点"],"reply_to":[1,2]}'
        state = _configure_group_reply_simulation(bot, monkeypatch, model, batch)
        bot.sender.send.side_effect = [ActionResult(False), ActionResult(True)]
        bot.tick()

        cancellation = ChatMessage(
            text, "甲", SenderType.OTHER, group, sender_wxid="wx_a", quoted_text="甲：集合地点？",
        )
        batch.append(cancellation)
        state.messages.append(cancellation)
        bot._chat_send_backoff_until[group] = 0
        bot.tick()

        assert [call.args[0] for call in bot.sender.send.call_args_list] == ["青竹", "九点"]
        assert older.replied and not older.reply_text
        assert newer.replied and newer.reply_text == "九点"
        assert cancellation.replied

    def test_cancellation_before_generation_leaves_later_requests_eligible(self, bot, monkeypatch):
        monkeypatch.setenv("BOT_NAME", "团团")
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        older = ChatMessage("@团团 集合地点？", "甲", SenderType.OTHER, "测试群", sender_wxid="wx_a")
        cancellation = replace(older, text="@团团 刚才那个不用回了")
        newer = replace(older, text="@团团 集合时间？")
        model = Mock()
        model.chat.return_value = '{"replies":["九点"],"reply_to":[1]}'
        _configure_group_reply_simulation(bot, monkeypatch, model, [older, cancellation, newer])

        bot.tick()

        assert older.replied and not older.reply_text
        assert cancellation.replied and not cancellation.reply_text
        assert newer.replied and newer.reply_text == "九点"
        bot.sender.send.assert_called_once_with("九点", chat_name="测试群")

    @pytest.mark.parametrize("live", [
        False,
        pytest.param(True, marks=pytest.mark.skipif(
            os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run",
        )),
    ], ids=["stub", "deepseek"])
    @pytest.mark.parametrize("cancel_all", [True, False], ids=["all_pending", "latest_unqueued"])
    def test_group_reply_cancellation_scope(self, bot, monkeypatch, caplog, live, cancel_all):
        from src.tests.test_live_reply_addressing import _check_model_response

        monkeypatch.setenv("BOT_NAME", "团团")
        monkeypatch.setenv("BOT_AT_KEYWORD", "团团")
        group = "模拟群"
        older = ChatMessage("@团团 在吗？回我一句就好", "甲", SenderType.OTHER, group, sender_wxid="wx_a")
        second = replace(older, text="@团团 集合在哪？")
        other_member = replace(older, text="@团团 集合几点？", sender="乙", sender_wxid="wx_b")
        batch = [older]

        client = _configure_live_deepseek(monkeypatch) if live else Mock()
        chat = client.chat
        if not live:
            chat.return_value = '{"replies":["在呀"],"reply_to":[1]}'

        model_spy = Mock(wraps=chat)
        monkeypatch.setattr(client, "chat", model_spy)
        state = _configure_group_reply_simulation(bot, monkeypatch, client, batch)
        bot.sender.send.side_effect = [ActionResult(False, error="模拟发送失败"), ActionResult(True)]
        bot.tick()
        if live:
            _check_model_response(bot.generator, caplog, "取消范围")
        initial_model_calls = model_spy.call_count
        assert initial_model_calls >= 1

        attempted = bot.sender.send.call_args.args[0]
        retry = bot._group_reply_retries[(group, None)]
        assert retry.pending and all(item.source is older for item in retry.pending)
        assert bot._in_send_backoff(group)
        expected_texts = ["九点"] if cancel_all else [item.text for item in retry.pending]
        if cancel_all:
            # 保留真实草稿，追加两条已排队的模拟正文，固定同一成员和其他成员的队列结构。
            batch.extend([second, other_member])
            state.messages.extend([second, other_member])
            retry.pending.extend([
                replace(retry.pending[0], text="青竹", source=second),
                replace(retry.pending[0], text="九点", source=other_member),
            ])
        text = "别再回我了" if cancel_all else "@团团 刚才那个不用回了"
        cancellation = replace(older, text=text)
        unqueued = replace(older, text="@团团 集合要带什么？") if cancel_all else second
        incoming = [unqueued, cancellation]
        batch.extend(incoming)
        state.messages.extend(incoming)
        bot.tick()

        assert second.replied and not second.reply_text
        assert unqueued.replied and not unqueued.reply_text
        assert cancellation.replied and not cancellation.reply_text
        expected_source = other_member if cancel_all else older
        assert retry.pending and all(item.source is expected_source for item in retry.pending)
        bot.sender.send.assert_called_once_with(attempted, chat_name=group)
        if cancel_all:
            assert older.replied and not older.reply_text

        bot.sender.send.side_effect = None
        bot._chat_send_backoff_until[group] = 0
        bot.tick()

        assert [call.args[0] for call in bot.sender.send.call_args_list] == [attempted, *expected_texts]
        assert expected_source.replied and expected_source.reply_text == " | ".join(expected_texts)
        assert not bot._group_reply_retries
        assert model_spy.call_count == initial_model_calls
        if live:
            print(f"{client.model} | {text} | 保留补发：{expected_source.reply_text}")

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

    def test_partial_model_answer_keeps_the_other_same_name_mention(self, bot, monkeypatch):
        group = "测试群"
        first = ChatMessage("集合点叫什么？", "松果", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a")
        second = ChatMessage("房间口令是什么？", "松果", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_b")
        model = Mock()
        model.chat.side_effect = [
            '{"replies":["@松果 青竹呀 口令是白露"],"reply_to":[2]}',
            '{"replies":["@松果 青竹呀"],"reply_to":[1]}',
        ]
        _configure_group_reply_simulation(bot, monkeypatch, model, [first, second])

        bot.tick()

        messages = ElementTree.fromstring(bot.generator.last_user_prompt).findall("./unread/message")
        assert [m.get("member") for m in messages] == ["1", "2"]
        assert bot.generator.last_unanswered_requests == [first]
        assert not first.replied and second.reply_text == "青竹呀 口令是白露"

        bot.tick()

        assert first.replied and first.reply_text == "青竹呀"

    def test_partial_model_answer_keeps_unanswered_quote_of_bot(self, bot, monkeypatch):
        monkeypatch.setenv("BOT_NAME", "团团")
        group = "测试群"
        first = ChatMessage("集合点在哪？", "甲", SenderType.OTHER, group, is_at_me=True, create_time=100)
        quote = ChatMessage("你刚说的几点？", "乙", SenderType.OTHER, group, create_time=101, quoted_text="团团：九点集合。")
        model = Mock()
        model.chat.side_effect = [
            '{"replies":["青竹"],"reply_to":[1]}',
            '{"replies":["九点"],"reply_to":[1]}',
        ]
        state = _configure_group_reply_simulation(bot, monkeypatch, model, [first, quote])

        bot.tick()

        assert first.replied and not quote.replied
        assert bot.generator.last_unanswered_requests == [quote]
        state.messages.extend(state.pending_self_messages)

        bot.tick()

        unread = ElementTree.fromstring(bot.generator.last_user_prompt).find("./unread/message")
        assert unread.get("reply_route") == "quote" and unread.get("handled") == "false"
        assert quote.replied and quote.reply_text == "九点"

    def test_failed_image_enrichment_keeps_unanswered_mention(self, bot, monkeypatch):
        group = "测试群"
        direct = ChatMessage("集合点在哪？", "松果", SenderType.OTHER, group, is_at_me=True)
        image = ChatMessage("[图片]", "纸条", SenderType.OTHER, group, message_type="image", media_url="/fixture/b.png")
        model = Mock()
        model.chat.return_value = '{"replies":["@纸条 看着真厉害"],"reply_to":[2]}'
        _configure_group_reply_simulation(bot, monkeypatch, model, [direct, image])
        bot._enrich_chime_in_images = Mock(return_value=0)

        bot.tick()

        bot._enrich_chime_in_images.assert_called_once()
        bot.sender.send.assert_not_called()
        assert bot.generator.last_unanswered_requests == [direct]
        assert not direct.replied

    @pytest.mark.parametrize("chime", [False, True], ids=["direct", "chime"])
    def test_group_retry_rechecks_group_switch(self, bot, monkeypatch, tmp_path, chime):
        group = "测试群"
        msg = ChatMessage("在吗" if not chime else "终于出货啦", "甲", SenderType.OTHER, group, is_at_me=not chime)
        model = Mock()
        model.chat.return_value = '{"replies":["在呀"],"reply_to":[1]}'
        _configure_group_reply_simulation(bot, monkeypatch, model, [msg])
        config_path = tmp_path / "group.json"
        bot.group_config = bot.generator.group_config = GroupConfig(config_path)
        bot.sender.send.side_effect = [ActionResult(False), ActionResult(True)]

        bot.tick()

        setting = "chime_in" if chime else "direct_group_reply"
        config_path.write_text(json.dumps({"groups": {group: {setting: False}}}), encoding="utf-8")
        bot._chat_send_backoff_until[group] = 0
        bot.tick()

        bot.sender.send.assert_called_once_with("在呀", chat_name=group)
        assert msg.replied and not msg.reply_text
        assert not bot._group_reply_retries and not bot._chat_send_failures

    def test_filtered_chime_in_does_not_replace_a_direct_reply_with_its_sticker(self, bot, monkeypatch, tmp_path):
        group = "测试群"
        question = ChatMessage("集合点叫什么？", "甲", SenderType.OTHER, group, is_at_me=True)
        aside = ChatMessage("十连全歪了", "乙", SenderType.OTHER, group)
        model = Mock()
        model.chat.return_value = (
            '{"replies":["@甲 青竹","@乙 抱抱"],"reply_to":[1,2],"sticker":{"tag":"安慰","mode":"replace"}}'
        )
        _configure_group_reply_simulation(bot, monkeypatch, model, [question, aside])
        _configure_group_sticker_simulation(bot, tmp_path)
        bot.generator.chime_in_last[group] = time.time()

        bot.tick()

        bot._send_image.assert_not_called()
        bot.sender.send.assert_called_once_with("青竹", chat_name=group)
        assert question.reply_text == "青竹"

    @pytest.mark.skipif(os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run")
    @pytest.mark.parametrize("scenario", ["send_failure", "invalid_number", "switch_off_between_attempts", "cancelled"])
    def test_live_group_reply_delivery(self, bot, monkeypatch, caplog, tmp_path, scenario):
        from src.tests.test_live_reply_addressing import _check_model_response

        client = _configure_live_deepseek(monkeypatch)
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
        msg = ChatMessage(
            "@团团 在吗？回我一句就好", "测试成员甲", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a",
        )
        batch = [msg]
        state = _configure_group_reply_simulation(bot, monkeypatch, client, batch)
        retrying = scenario != "invalid_number"
        if retrying:
            bot.sender.send.side_effect = [ActionResult(False, error="模拟发送失败")]

        bot.tick()
        _check_model_response(bot.generator, caplog, scenario)
        assert model_outputs, "DeepSeek 没有生成非空的回复"
        assert not msg.replied
        if retrying:
            attempted = bot.sender.send.call_args.args[0]
            pending = bot._group_reply_retries[(group, None)].pending
            expected = [item.text for item in pending]
            assert expected[0] == attempted
            bot.sender.send.side_effect = None
            if scenario != "cancelled":
                bot._chat_send_backoff_until[group] = 0
        else:
            bot.sender.send.assert_not_called()

        if scenario == "switch_off_between_attempts":
            config_path = tmp_path / "group.json"
            config_path.write_text(json.dumps({"groups": {group: {"direct_group_reply": False}}}), encoding="utf-8")
            bot.generator.group_config = GroupConfig(config_path)
            bot.tick()
            bot.sender.send.assert_called_once_with(attempted, chat_name=group)
            assert model_spy.call_count == 1
            assert msg.replied and not msg.reply_text and not bot._group_reply_retries
            return
        if scenario == "cancelled":
            assert bot._in_send_backoff(group)
            cancellation = replace(msg, text="@团团 刚才那个问题不用回了")
            batch.append(cancellation)
            state.messages.append(cancellation)
            bot.tick()
            bot.sender.send.assert_called_once_with(attempted, chat_name=group)
            assert model_spy.call_count == 1
            assert msg.replied and cancellation.replied and not msg.reply_text
            assert not bot._group_reply_retries
            print(f"{client.model} | 模拟发送失败后按发起人请求取消：{attempted}")
            return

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

    @pytest.mark.skipif(os.environ.get("RUN_LIVE_REPLY_TEST") != "1", reason="requires explicit live model run")
    @pytest.mark.parametrize("scenario", ["omitted_mention", "omitted_quote", "filtered_sticker", "failed_image_enrichment"])
    def test_live_group_partial_candidate_routes(self, bot, monkeypatch, caplog, tmp_path, scenario):
        from src.tests.test_live_reply_addressing import _check_model_response

        client = _configure_live_deepseek(monkeypatch)
        real_chat = client.chat
        partial_sent = False

        def partial_response(*args, **kwargs):
            nonlocal partial_sent
            raw = real_chat(*args, **kwargs)
            payload = ReplyGenerator._extract_json(raw)
            if partial_sent or not payload or not payload.get("replies"):
                return raw
            partial_sent = True
            # Retain a genuine model answer. Force the omitted or invalid second branch.
            partial = {"replies": [payload["replies"][0]], "reply_to": [1]}
            if scenario == "filtered_sticker":
                partial["replies"].append("抱抱")
                partial["reply_to"].append(99)
                partial["sticker"] = {"tag": "安慰", "mode": "replace"}
            elif scenario == "failed_image_enrichment":
                partial["reply_to"] = [2]
            return json.dumps(partial, ensure_ascii=False)

        monkeypatch.setattr(client, "chat", partial_response)
        group = "模拟群"
        first = ChatMessage("@团团 在吗？", "松果", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_a")
        second = ChatMessage("@团团 你困不困？", "松果", SenderType.OTHER, group, is_at_me=True, sender_wxid="wx_b")
        if scenario == "failed_image_enrichment":
            second = replace(second, text="[图片]", is_at_me=False, message_type="image", media_url="/fixture/b.png")
        elif scenario == "omitted_quote":
            second = replace(second, text="你刚刚说几点？", is_at_me=False, quoted_text="团团：九点集合。")
        state = _configure_group_reply_simulation(bot, monkeypatch, client, [first, second])
        if scenario == "omitted_quote":
            state.messages[:0] = [
                ChatMessage("确认好了，九点集合。", "组织者", SenderType.OTHER, group),
                ChatMessage("九点集合。", "自己", SenderType.SELF, group),
            ]
        _configure_group_sticker_simulation(bot, tmp_path)
        bot._enrich_chime_in_images = Mock(return_value=0)

        bot.tick()
        _check_model_response(bot.generator, caplog, scenario)

        bot._send_image.assert_not_called()
        if scenario == "failed_image_enrichment":
            bot._enrich_chime_in_images.assert_called_once()
            bot.sender.send.assert_not_called()
            assert not first.replied
            return
        assert first.replied and first.reply_text
        bot.sender.send.assert_called_once_with(first.reply_text, chat_name=group)
        assert not second.replied
        print(f"{client.model} | 首条回复={first.reply_text} | 第二条待回={not second.replied}")
        if scenario == "omitted_quote":
            state.messages.extend(state.pending_self_messages)
            bot.tick()
            _check_model_response(bot.generator, caplog, "补回引用 Bot 的问题")
            assert bot.generator.last_reply_source_messages == [second]
            assert second.replied and any(part in second.reply_text for part in ("九点", "9点"))
            assert not any(part in second.reply_text for part in ("没说过", "不是九点", "不是9点", "看串了"))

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
