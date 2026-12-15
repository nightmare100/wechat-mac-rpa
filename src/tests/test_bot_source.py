"""Source selection and UI routing without starting the bot."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import run_bot
from src.bot.wechat_bot import WeChatBot
from src.models.base import ChatMessage, SenderType


def test_cli_source_default_and_explicit_modes():
    assert run_bot.parse_args([]).source == "tracememo"
    assert run_bot.parse_args(["--source", "vision"]).source == "vision"
    assert run_bot.parse_args(["--source", "tracememo"]).source == "tracememo"
    with pytest.raises(SystemExit):
        run_bot.parse_args(["--source", "typo"])


def bot_stub(source="tracememo"):
    bot = WeChatBot.__new__(WeChatBot)
    bot.perception = SimpleNamespace(source_name=source, started_at=1000)
    bot._window_lock = RLock()
    bot.sender = Mock(silent_mode=False)
    bot.global_store = Mock(chats={})
    bot.logger = Mock()
    return bot


def test_failed_target_check_blocks_external_send(monkeypatch):
    bot = bot_stub()
    opener = Mock()
    opener.open.return_value = False
    monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", Mock(return_value=opener))
    result = bot.send_to_chat("群甲", "回复")
    assert not result.success
    bot.sender.send.assert_not_called()


def test_target_opened_before_send_and_exception_blocks(monkeypatch):
    bot = bot_stub()
    opener = Mock()
    monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", Mock(return_value=opener))
    calls = []
    opener.open.side_effect = lambda name: calls.append(("open", name)) or True
    bot.sender.send.side_effect = lambda text, chat_name: calls.append(("send", chat_name)) or SimpleNamespace(success=False)
    bot.send_to_chat("群乙", "回复")
    assert calls == [("open", "群乙"), ("send", "群乙")]
    opener.open.side_effect = RuntimeError("窗口不可用")
    assert not bot._prepare_send_target("群乙")


def test_vision_send_preserves_existing_flow(monkeypatch):
    bot = bot_stub("vision")
    opener = Mock()
    monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", opener)
    bot.sender.send.return_value = SimpleNamespace(success=False)
    bot.send_to_chat("群甲", "回复")
    opener.assert_not_called()
    bot.sender.send.assert_called_once()


def test_parallel_text_and_file_sends_keep_their_opened_chat(monkeypatch):
    from src.models.base import ActionResult

    bot = bot_stub()
    about_to_send = Event()
    other_started = Event()
    other_opened = Event()
    resume = Event()
    operations = []
    current_chat = None

    def open_chat(name):
        nonlocal current_chat
        current_chat = name
        operations.append(("open", name))
        if name == "乙群":
            other_opened.set()
        return True

    def send_text(text, chat_name):
        about_to_send.set()
        assert resume.wait(3)
        operations.append(("text", current_chat, text))
        return ActionResult(True)

    def send_file(path, chat_name):
        operations.append(("file", current_chat, path))
        return ActionResult(True)

    def second_send():
        other_started.set()
        return bot._send_file_to_chat("乙群", "表.xlsx")

    monkeypatch.setattr("src.bot.wechat_bot.ChatOpener", Mock(return_value=SimpleNamespace(open=open_chat)))
    bot.sender.send.side_effect = send_text
    bot.sender.send_file.side_effect = send_file
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(bot.send_to_chat, "甲群", "给甲群")
        try:
            assert about_to_send.wait(3)
            second = pool.submit(second_send)
            assert other_started.wait(3)
            assert not other_opened.wait(0.1)
            assert operations == [("open", "甲群")]
        finally:
            resume.set()
        assert first.result(3).success and second.result(3).success

    assert operations == [
        ("open", "甲群"), ("text", "甲群", "给甲群"),
        ("open", "乙群"), ("file", "乙群", "表.xlsx"),
    ]


def test_discards_preexisting_db_backlog_without_skipping_new_messages():
    bot = bot_stub()
    old = ChatMessage("旧", "甲", SenderType.OTHER, "群甲", create_time=999)
    new = ChatMessage("新", "甲", SenderType.OTHER, "群甲", create_time=1001)
    legacy = ChatMessage("旧 OCR", "甲", SenderType.OTHER, "群甲")
    assert bot._skip_source_startup_backlog("群甲", [old, new, legacy]) == [new]
    assert bot.global_store.mark_replied.call_count == 2


def test_tracememo_send_snapshot_counts_only_matching_outgoing_ids():
    bot = bot_stub()
    lookup = bot.perception.recent_group_messages_by_name = Mock(return_value=[
        ChatMessage("在呀", "自己", SenderType.SELF, "群甲", local_id=1, server_id="23", create_time=1000),
        ChatMessage("在呀", "自己", SenderType.SELF, "群甲", server_id="24", create_time=1001),
        ChatMessage("在呀", "甲", SenderType.OTHER, "群甲", local_id=2, create_time=1001),
        ChatMessage("在呀", "自己", SenderType.SELF, "群甲", local_id=3, create_time=1001, message_type="image"),
        ChatMessage("好的", "自己", SenderType.SELF, "群甲", local_id=4, create_time=1001),
        ChatMessage("在呀", "自己", SenderType.SELF, "群甲", local_id=5, create_time=999),
    ])

    snapshot = bot._outgoing_text_snapshot("群甲", "在呀", 1000)

    assert snapshot == Counter({("local", 1): 1, ("server", "24"): 1})
    lookup.assert_called_once_with("群甲", 1000)


def test_vision_send_snapshot_counts_own_text_in_the_expected_chat(monkeypatch):
    bot = bot_stub("vision")
    layout = SimpleNamespace(chat_name="群甲（25）")
    bot.perception.capture = Mock()
    bot.perception.ocr = Mock()
    bot.perception.layout = Mock()
    bot.perception.layout.parse.return_value = layout
    extractor = Mock()
    extractor.extract.return_value = [
        ChatMessage("在\n呀", "自己", SenderType.SELF, "群甲"),
        ChatMessage("在呀", "甲", SenderType.OTHER, "群甲"),
    ]
    monkeypatch.setattr("src.message.extractor.MessageExtractor", Mock(return_value=extractor))

    assert bot._outgoing_text_snapshot("群甲", "在呀", 1000) == Counter({"visible": 1})
    layout.chat_name = "群乙（25）"
    with pytest.raises(RuntimeError, match="无法确认"):
        bot._outgoing_text_snapshot("群甲", "在呀", 1000)
    extractor.extract.assert_called_once_with(layout)


def test_visible_confirmation_accepts_same_title_tolerance_as_chat_opener(monkeypatch):
    bot = bot_stub()
    bot.perception.capture = Mock()
    bot.perception.ocr = Mock()
    bot.perception.layout = Mock()
    layout = SimpleNamespace(chat_name="箭2战神公会（143）")
    bot.perception.layout.parse.return_value = layout
    extractor = Mock()
    extractor.extract.return_value = [ChatMessage("在呀", "自己", SenderType.SELF, "弓箭2战神公会")]
    monkeypatch.setattr("src.message.extractor.MessageExtractor", Mock(return_value=extractor))

    assert bot._visible_outgoing_text_snapshot("弓箭2战神公会", "在呀") == Counter({"visible": 1})
    layout.chat_name = "别的公会"
    with pytest.raises(RuntimeError, match="无法确认"):
        bot._visible_outgoing_text_snapshot("弓箭2战神公会", "在呀")


def test_visible_send_snapshot_tolerates_ocr_punctuation_and_minor_typos(monkeypatch):
    bot = bot_stub("tracememo")
    layout = SimpleNamespace(chat_name="人格测试（3）")
    bot.perception.capture = Mock()
    bot.perception.ocr = Mock()
    bot.perception.layout = Mock()
    bot.perception.layout.parse.return_value = layout
    extractor = Mock()
    extractor.extract.return_value = [
        ChatMessage(
            "@李桑 [游戏服务]请回复序号或名称选择:\n1. 账号登录\n2. 使用说明\n回复「退出」或「O」结束菜单.",
            "自己", SenderType.SELF, "人格测试",
        ),
        ChatMessage("@李桑 已退出菜单.", "自己", SenderType.SELF, "人格测试"),
        ChatMessage(
            "@李桑 请输入要登录的 11 位手机号（回复「退出」可取消）：",
            "自己", SenderType.SELF, "人格测试",
        ),
    ]
    monkeypatch.setattr("src.message.extractor.MessageExtractor", Mock(return_value=extractor))

    menu_text = "@李桑 【游戏服务】请回复序号或名称选择：\n1. 账号登录\n2. 使用说明\n回复「退出」或「0」结束菜单。"
    assert bot._visible_outgoing_text_snapshot("人格测试", menu_text) == Counter({"visible": 1})
    assert bot._visible_outgoing_text_snapshot("人格测试", "@李桑 已退出菜单。") == Counter({"visible": 1})
    assert bot._visible_outgoing_text_snapshot(
        "人格测试", "@李桑 当前有正在进行的会话，请等待当前会话结束或回复「退出」后再试。"
    ) == Counter()


def test_source_factory_selects_only_requested_receiver(monkeypatch):
    tm_factory, vision_factory = Mock(), Mock()
    monkeypatch.setattr("src.perception.tracememo_pipeline.TraceMemoPipeline", tm_factory)
    monkeypatch.setattr("src.perception.smart_pipeline.SmartPerceptionPipeline", vision_factory)
    profile = object()
    assert run_bot.create_perception("tracememo", profile) is tm_factory.return_value
    vision_factory.assert_not_called()
    assert run_bot.create_perception("vision", profile) is vision_factory.return_value
