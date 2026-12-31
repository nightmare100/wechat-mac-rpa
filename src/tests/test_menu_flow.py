"""菜单式响应（MenuFlow）核心状态机、注册表、热加载与会话互斥测试。"""
import json
import os
from pathlib import Path
from threading import Barrier, Event

import pytest

from src.bot.menu_flow import (
    CommandResult,
    MenuConfig,
    MenuContext,
    MenuFlow,
    MenuHandlerRegistry,
)
from src.models.base import ActionResult, ChatMessage, SenderType


def make_msg(
    local_id: int,
    text: str = "",
    sender: str = "甲",
    wxid: str = "wx_a",
    chat_name: str = "测试群",
    chatroom_id: str = "room@chatroom",
    kind: str = "text",
    sender_type: SenderType = SenderType.OTHER,
    created: int | None = None,
) -> ChatMessage:
    return ChatMessage(
        text=text,
        sender=sender,
        sender_type=sender_type,
        chat_name=chat_name,
        chatroom_id=chatroom_id,
        sender_wxid=wxid,
        message_type=kind,
        create_time=created if created is not None else local_id,
        local_id=local_id,
        server_id=str(local_id),
    )


def make_harness(tmp_path: Path, config_data: dict, registry: MenuHandlerRegistry | None = None, clock=None):
    cfg_path = tmp_path / "menu_config.json"
    cfg_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")
    sent_texts: list[tuple[str, str]] = []
    sent_images: list[tuple[str, Path]] = []
    marked: list[tuple[str, int | None, str]] = []

    def send_text(chat_name: str, text: str) -> ActionResult:
        sent_texts.append((chat_name, text))
        return ActionResult(success=True)

    def send_image(chat_name: str, path) -> ActionResult:
        sent_images.append((chat_name, Path(path)))
        return ActionResult(success=True)

    def mark_replied(chat_name: str, msg: ChatMessage, reply: str) -> None:
        marked.append((chat_name, msg.local_id, reply))

    now_holder = [100.0]
    clk = clock if clock is not None else (lambda: now_holder[0])
    flow = MenuFlow(
        config=MenuConfig(cfg_path),
        registry=registry or MenuHandlerRegistry(),
        send_text=send_text,
        send_image=send_image,
        mark_replied=mark_replied,
        clock=clk,
    )
    return flow, cfg_path, sent_texts, sent_images, marked, now_holder


@pytest.mark.parametrize("second_nickname", ["乙", "甲"])
def test_concurrent_sessions_and_jobs_reply_to_their_own_nicknames(tmp_path, second_nickname):
    both_running = Barrier(3)
    finish = Event()
    registry = MenuHandlerRegistry()

    @registry.command("test.work")
    def work(ctx):
        owner = ctx.sender_key[1]

        def run():
            both_running.wait(timeout=3)
            assert finish.wait(timeout=3)
            return f"{owner}的任务已完成"

        return CommandResult(reply="任务已开始", background=run)

    flow, _, sent, _, _, _ = make_harness(tmp_path, {
        "settings": {"max_concurrent_sessions": 2, "busy_reply": "当前已满"},
        "triggers": {"游戏服务": "menu"},
        "nodes": {
            "menu": {"type": "menu", "title": "开始", "items": [{"key": "1", "next": "work"}]},
            "work": {"type": "command", "handler": "test.work"},
        },
    }, registry)
    a = {"sender": "甲", "wxid": "a"}
    b = {"sender": second_nickname, "wxid": "b"}
    flow.handle("测试群", [make_msg(1, "游戏服务", **a), make_msg(2, "游戏服务", **b)])
    assert sent == [("测试群", "@甲 开始"), ("测试群", f"@{second_nickname} 开始")]
    flow.handle("测试群", [make_msg(3, "1", **b), make_msg(4, "1", **a)])
    try:
        both_running.wait(timeout=3)
        flow.handle("测试群", [make_msg(5, "游戏服务", sender="丙", wxid="c")])
        assert sent[-1] == ("测试群", "@丙 当前已满")
        assert not flow.poll("别的群", "other@chatroom", allowed=True)
    finally:
        finish.set()
    for pending in flow._pending_commands.values():
        pending.future.result(timeout=3)
    assert flow.poll("测试群", "room@chatroom", allowed=True)
    assert sent[-2:] == [("测试群", f"@{second_nickname} b的任务已完成"), ("测试群", "@甲 a的任务已完成")]
    flow.handle("测试群", [make_msg(6, "游戏服务", sender="丙", wxid="c")])
    assert sent[-1] == ("测试群", "@丙 开始")


def test_trigger_opens_menu_and_selects_item_by_key_or_alias(tmp_path):
    cfg = {
        "triggers": {"游戏服务": "root_menu"},
        "nodes": {
            "root_menu": {
                "type": "menu",
                "title": "【游戏服务】请选择：",
                "footer": "回复 0 退出",
                "items": [
                    {"key": "1", "aliases": ["帮助", "说明"], "label": "查看说明", "next": "help_reply"},
                ],
            },
            "help_reply": {"type": "reply", "text": "这里是说明文档"},
        },
    }
    flow, _, sent, _, marked, _ = make_harness(tmp_path, cfg)

    # 带 @Bot 也能精确触发
    assert flow.handle("测试群", [make_msg(1, "@囡囡 游戏服务")]) is True
    assert len(sent) == 1
    assert "【游戏服务】请选择：" in sent[0][1]
    assert "1. 查看说明" in sent[0][1]
    assert "回复 0 退出" in sent[0][1]
    assert marked[-1][1] == 1

    # 按别名选择
    assert flow.handle("测试群", [make_msg(2, "说明")]) is True
    assert sent[-1] == ("测试群", "@甲 这里是说明文档")
    assert marked[-1][1] == 2

    # 终结节点后会话已结束，再次发送「说明」不再拦截
    assert flow.handle("测试群", [make_msg(3, "说明")]) is False


def test_command_return_value_chains_to_next_command_with_shared_state(tmp_path):
    reg = MenuHandlerRegistry()
    calls: list[tuple[str, dict, dict]] = []

    @reg.command("game.step_a")
    def step_a(ctx: MenuContext):
        calls.append(("a", dict(ctx.params), dict(ctx.state)))
        return CommandResult(outcome="ok", reply="第一步完成", data={"val": 42})

    @reg.command("game.step_b")
    def step_b(ctx: MenuContext):
        calls.append(("b", dict(ctx.params), dict(ctx.state)))
        return CommandResult(outcome="done", reply=f"第二步收到:{ctx.state['val']}")

    cfg = {
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "菜单",
                "items": [{"key": "1", "label": "执行", "next": "cmd_a"}],
            },
            "cmd_a": {
                "type": "command",
                "handler": "game.step_a",
                "params": {"mode": "fast"},
                "on_return": {"ok": "cmd_b"},
            },
            "cmd_b": {
                "type": "command",
                "handler": "game.step_b",
            },
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg, reg)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert [t for _, t in sent[1:]] == ["@甲 第一步完成", "@甲 第二步收到:42"]
    assert calls[0] == ("a", {"mode": "fast"}, {})
    assert calls[1] == ("b", {}, {"val": 42})


def test_command_return_value_normalization_and_wildcard_fallback(tmp_path):
    reg = MenuHandlerRegistry()
    reg.register("ret.str", lambda ctx: "branch_x")
    reg.register("ret.bool_false", lambda ctx: False)
    reg.register("ret.none", lambda ctx: None)

    cfg = {
        "triggers": {"服务A": "cmd_str", "服务B": "cmd_bool", "服务C": "cmd_none"},
        "nodes": {
            "cmd_str": {
                "type": "command",
                "handler": "ret.str",
                "on_return": {"branch_x": "reply_x"},
            },
            "cmd_bool": {
                "type": "command",
                "handler": "ret.bool_false",
                "on_return": {"false": "reply_false"},
            },
            "cmd_none": {
                "type": "command",
                "handler": "ret.none",
                "on_return": {"*": "reply_wild"},
            },
            "reply_x": {"type": "reply", "text": "命中字符串分支"},
            "reply_false": {"type": "reply", "text": "命中布尔分支"},
            "reply_wild": {"type": "reply", "text": "命中通配符"},
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg, reg)

    assert flow.handle("测试群", [make_msg(1, "服务A")]) is True
    assert sent[-1][1] == "@甲 命中字符串分支"

    assert flow.handle("测试群", [make_msg(2, "服务B")]) is True
    assert sent[-1][1] == "@甲 命中布尔分支"

    assert flow.handle("测试群", [make_msg(3, "服务C")]) is True
    assert sent[-1][1] == "@甲 命中通配符"


def test_command_can_jump_to_submenu_and_support_back_and_exit(tmp_path):
    reg = MenuHandlerRegistry()
    reg.register("go.sub", lambda ctx: "need_sub")

    cfg = {
        "settings": {"exit_reply": "拜拜"},
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "主菜单",
                "items": [{"key": "1", "label": "进命令", "next": "cmd_route"}],
            },
            "cmd_route": {
                "type": "command",
                "handler": "go.sub",
                "on_return": {"need_sub": "sub_menu"},
            },
            "sub_menu": {
                "type": "menu",
                "title": "子菜单",
                "items": [{"key": "1", "label": "子项", "next": "leaf"}],
            },
            "leaf": {"type": "reply", "text": "完成"},
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg, reg)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert "主菜单" in sent[-1][1]

    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert "子菜单" in sent[-1][1]

    # 返回上一级 -> 回到主菜单
    assert flow.handle("测试群", [make_msg(3, "返回")]) is True
    assert "主菜单" in sent[-1][1]

    # 退出
    assert flow.handle("测试群", [make_msg(4, "0")]) is True
    assert sent[-1][1] == "@甲 拜拜"

    # 已退出后再发 1 不拦截
    assert flow.handle("测试群", [make_msg(5, "1")]) is False


def test_active_session_blocks_new_session_until_finished(tmp_path):
    cfg = {
        "settings": {
            "session_ttl_seconds": 60,
            "busy_reply": "会话进行中，请先结束当前会话。",
        },
        "triggers": {"游戏服务": "root", "其他服务": "other"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "主菜单",
                "items": [{"key": "1", "label": "结束", "next": "done"}],
            },
            "other": {"type": "reply", "text": "其他服务已开启"},
            "done": {"type": "reply", "text": "主菜单完成"},
        },
    }
    flow, _, sent, _, _, now = make_harness(tmp_path, cfg)

    # 甲开启会话
    assert flow.handle("测试群", [make_msg(1, "游戏服务", sender="甲", wxid="wx_a")]) is True
    assert "主菜单" in sent[-1][1]

    # 甲在会话未结束前再次触发新会话 -> 拒绝并保持原会话
    assert flow.handle("测试群", [make_msg(2, "其他服务", sender="甲", wxid="wx_a")]) is True
    assert sent[-1][1] == "@甲 会话进行中，请先结束当前会话。"

    # 乙在甲会话未结束前触发新会话 -> 同样拒绝并保持原会话
    assert flow.handle("测试群", [make_msg(3, "游戏服务", sender="乙", wxid="wx_b")]) is True
    assert sent[-1][1] == "@乙 会话进行中，请先结束当前会话。"

    # 甲完成原会话
    assert flow.handle("测试群", [make_msg(4, "1", sender="甲", wxid="wx_a")]) is True
    assert sent[-1][1] == "@甲 主菜单完成"

    # 会话结束后，乙可以开启新会话
    assert flow.handle("测试群", [make_msg(5, "其他服务", sender="乙", wxid="wx_b")]) is True
    assert sent[-1][1] == "@乙 其他服务已开启"

    # 再次开启后模拟超时释放
    assert flow.handle("测试群", [make_msg(6, "游戏服务", sender="甲", wxid="wx_a")]) is True
    now[0] += 61.0
    assert flow.handle("测试群", [make_msg(7, "其他服务", sender="乙", wxid="wx_b")]) is True
    assert sent[-1][1] == "@乙 其他服务已开启"


def test_unrelated_messages_and_other_senders_pass_through(tmp_path):
    cfg = {
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "主菜单",
                "items": [{"key": "1", "label": "选项1", "next": "done"}],
            },
            "done": {"type": "reply", "text": "ok"},
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg)

    assert flow.handle("测试群", [make_msg(1, "游戏服务", sender="甲", wxid="wx_a")]) is True
    # 乙发 "1" 不应被甲的会话拦截
    assert flow.handle("测试群", [make_msg(2, "1", sender="乙", wxid="wx_b")]) is False
    # 甲发普通闲聊不应被拦截，且会话保持有效
    assert flow.handle("测试群", [make_msg(3, "今天天气不错", sender="甲", wxid="wx_a")]) is False
    # 甲随后发 "1" 仍可命中
    assert flow.handle("测试群", [make_msg(4, "1", sender="甲", wxid="wx_a")]) is True
    assert sent[-1][1] == "@甲 ok"


def test_cycle_protection_stops_at_max_transitions(tmp_path):
    reg = MenuHandlerRegistry()
    reg.register("loop.a", lambda ctx: "next")
    reg.register("loop.b", lambda ctx: "next")
    cfg = {
        "settings": {"max_transitions": 4},
        "triggers": {"死循环": "node_a"},
        "nodes": {
            "node_a": {"type": "command", "handler": "loop.a", "on_return": {"next": "node_b"}},
            "node_b": {"type": "command", "handler": "loop.b", "on_return": {"next": "node_a"}},
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg, reg)

    assert flow.handle("测试群", [make_msg(1, "死循环")]) is True
    assert "跳转次数超限" in sent[-1][1]
    # 会话已清理，可以重新触发
    assert flow.handle("测试群", [make_msg(2, "死循环")]) is True


def test_missing_handler_or_node_fails_safely(tmp_path):
    cfg = {
        "triggers": {"缺方法": "bad_cmd", "缺节点": "missing_node"},
        "nodes": {
            "bad_cmd": {"type": "command", "handler": "not.registered"},
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg)

    assert flow.handle("测试群", [make_msg(1, "缺方法")]) is True
    assert "未注册" in sent[-1][1]

    assert flow.handle("测试群", [make_msg(2, "缺节点")]) is True
    assert "配置异常" in sent[-1][1]


def test_reply_template_missing_key_does_not_crash(tmp_path):
    cfg = {
        "triggers": {"模板": "r1"},
        "nodes": {"r1": {"type": "reply", "text": "你好 {missing_key}"}},
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg)

    assert flow.handle("测试群", [make_msg(1, "模板")]) is True
    assert sent[-1][1] == "@甲 你好 {missing_key}"


def test_session_expires_after_ttl(tmp_path):
    cfg = {
        "settings": {"session_ttl_seconds": 30},
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "菜单",
                "items": [{"key": "1", "label": "项1", "next": "r1"}],
            },
            "r1": {"type": "reply", "text": "ok"},
        },
    }
    flow, _, _, _, _, now = make_harness(tmp_path, cfg)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    now[0] += 31.0
    assert flow.handle("测试群", [make_msg(2, "1")]) is False


def test_config_hot_reload_and_invalid_json_keeps_previous_snapshot(tmp_path):
    cfg_v1 = {
        "triggers": {"游戏服务": "r1"},
        "nodes": {"r1": {"type": "reply", "text": "版本1"}},
    }
    flow, cfg_path, sent, _, _, _ = make_harness(tmp_path, cfg_v1)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert sent[-1][1] == "@甲 版本1"

    # 写入合法 v2 并确保 mtime 变化
    cfg_v2 = {
        "triggers": {"游戏服务": "r1"},
        "nodes": {"r1": {"type": "reply", "text": "版本2"}},
    }
    cfg_path.write_text(json.dumps(cfg_v2, ensure_ascii=False), encoding="utf-8")
    st = cfg_path.stat()
    os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    assert flow.handle("测试群", [make_msg(2, "游戏服务")]) is True
    assert sent[-1][1] == "@甲 版本2"

    # 写入非法 JSON -> 保留 v2 不崩溃
    cfg_path.write_text("{invalid json", encoding="utf-8")
    st2 = cfg_path.stat()
    os.utime(cfg_path, ns=(st2.st_atime_ns, st2.st_mtime_ns + 2_000_000))

    assert flow.handle("测试群", [make_msg(3, "游戏服务")]) is True
    assert sent[-1][1] == "@甲 版本2"


def test_registry_rejects_duplicate_command_name():
    reg = MenuHandlerRegistry()
    reg.register("game.ping", lambda ctx: "ok")
    with pytest.raises(ValueError, match="已注册"):
        reg.register("game.ping", lambda ctx: "ok2")


def test_default_menu_config_loads_and_triggers_game_service():
    from src.bot.menu_flow import DEFAULT_MENU_CONFIG_PATH
    from src.bot.menu_handlers import build_default_registry

    sent: list[tuple[str, str]] = []
    marked: list[tuple[str, int | None, str]] = []
    flow = MenuFlow(
        config=MenuConfig(DEFAULT_MENU_CONFIG_PATH),
        registry=build_default_registry(),
        send_text=lambda c, t: (sent.append((c, t)), ActionResult(success=True))[1],
        send_image=lambda c, p: ActionResult(success=True),
        mark_replied=lambda c, m, r: marked.append((c, m.local_id, r)),
    )

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert "11 位手机号" in sent[-1][1]

    # 回复退出结束会话
    assert flow.handle("测试群", [make_msg(2, "退出")]) is True
    assert sent[-1][1] == "@甲 已退出菜单。"


def test_default_registry_handlers_cover_all_commands_in_default_config():
    from src.bot.menu_flow import DEFAULT_MENU_CONFIG_PATH
    from src.bot.menu_handlers import build_default_registry

    snapshot = MenuConfig(DEFAULT_MENU_CONFIG_PATH).snapshot()
    assert snapshot is not None
    assert "游戏服务" in snapshot.triggers
    reg = build_default_registry()
    for node_id, node in snapshot.nodes.items():
        if node.get("type") == "command":
            handler_name = node.get("handler")
            assert reg.get(handler_name) is not None, f"节点 {node_id} 的 handler 未注册: {handler_name}"


def test_wechat_bot_menu_flow_disabled_by_default(monkeypatch):
    from src.bot.wechat_bot import WeChatBot

    monkeypatch.delenv("ENABLE_MENU_FLOW", raising=False)
    bot = object.__new__(WeChatBot)
    bot.group_config = None
    assert bot._menu_flow_global_enabled() is False
    assert bot._build_menu_flow() is None


def test_wechat_bot_menu_flow_respects_group_config_override(monkeypatch, tmp_path):
    from src.bot.group_config import GroupConfig
    from src.bot.wechat_bot import WeChatBot

    monkeypatch.delenv("ENABLE_MENU_FLOW", raising=False)
    group_cfg_path = tmp_path / "group_config.json"
    group_cfg_path.write_text(
        json.dumps({"groups": {"允许群": {"menu_flow": True}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    menu_cfg_path = tmp_path / "menu_config.json"
    menu_cfg_path.write_text(
        json.dumps(
            {
                "triggers": {"游戏服务": "r1"},
                "nodes": {"r1": {"type": "reply", "text": "群内已开启菜单"}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MENU_CONFIG_PATH", str(menu_cfg_path))

    sent: list[tuple[str, str]] = []
    marked: list[tuple[str, int | None, str]] = []

    class DummyStore:
        def mark_replied(self, chat_name, msg, reply):
            marked.append((chat_name, msg.local_id, reply))

    class DummyLogger:
        def info(self, *args, **kwargs):
            pass

    bot = object.__new__(WeChatBot)
    bot.group_config = GroupConfig(group_cfg_path)
    bot.global_store = DummyStore()
    bot.logger = DummyLogger()
    bot._send_text = lambda c, t: (sent.append((c, t)), ActionResult(success=True))[1]
    bot._send_image = lambda c, p: ActionResult(success=True)
    bot.menu_flow = bot._build_menu_flow()

    assert bot.menu_flow is not None
    # 未开启群跳过
    assert bot._handle_menu_flow("未开启群", [make_msg(1, "游戏服务", chat_name="未开启群")], "t1") is False
    assert sent == []
    # 已开启群正常拦截回复
    assert bot._handle_menu_flow("允许群", [make_msg(2, "游戏服务", chat_name="允许群")], "t2") is True
    assert sent == [("允许群", "@甲 群内已开启菜单")]
    assert marked[-1][1] == 2


def test_input_node_collects_validated_value_and_passes_to_command(tmp_path):
    reg = MenuHandlerRegistry()
    received: list[str] = []

    @reg.command("demo.echo_phone")
    def echo_phone(ctx: MenuContext):
        phone = ctx.state.get("phone", "")
        received.append(phone)
        return CommandResult(outcome="ok", reply=f"收到手机号:{phone}")

    cfg = {
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "主菜单",
                "items": [{"key": "1", "label": "登录", "next": "ask_phone"}],
            },
            "ask_phone": {
                "type": "input",
                "prompt": "请输入11位手机号：",
                "field": "phone",
                "pattern": "^1\\d{10}$",
                "invalid_reply": "手机号格式不对，请重输或回复退出。",
                "next": "cmd_echo",
            },
            "cmd_echo": {
                "type": "command",
                "handler": "demo.echo_phone",
            },
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg, reg)

    assert flow.handle("测试群", [make_msg(1, "游戏服务", sender="甲", wxid="wx_a")]) is True
    assert flow.handle("测试群", [make_msg(2, "1", sender="甲", wxid="wx_a")]) is True
    assert sent[-1][1] == "@甲 请输入11位手机号："

    # 其他人消息放行
    assert flow.handle("测试群", [make_msg(3, "13800138000", sender="乙", wxid="wx_b")]) is False

    # 格式错误提示重输，会话不结束
    assert flow.handle("测试群", [make_msg(4, "12345", sender="甲", wxid="wx_a")]) is True
    assert sent[-1][1] == "@甲 手机号格式不对，请重输或回复退出。"

    # 正确手机号 -> 存入 state 并跳转到 command
    assert flow.handle("测试群", [make_msg(5, "13800138000", sender="甲", wxid="wx_a")]) is True
    assert received == ["13800138000"]
    assert sent[-1][1] == "@甲 收到手机号:13800138000"

    # 会话已结束
    assert flow.handle("测试群", [make_msg(6, "13800138000", sender="甲", wxid="wx_a")]) is False


def test_input_node_supports_back_and_exit(tmp_path):
    cfg = {
        "settings": {"exit_reply": "已取消"},
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {
                "type": "menu",
                "title": "主菜单",
                "items": [{"key": "1", "label": "登录", "next": "ask_phone"}],
            },
            "ask_phone": {
                "type": "input",
                "prompt": "请输入手机号：",
                "field": "phone",
                "next": "done",
            },
            "done": {"type": "reply", "text": "完成:{phone}"},
        },
    }
    flow, _, sent, _, _, _ = make_harness(tmp_path, cfg)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert sent[-1][1] == "@甲 请输入手机号："

    # 返回主菜单
    assert flow.handle("测试群", [make_msg(3, "返回")]) is True
    assert "主菜单" in sent[-1][1]

    # 再次进入 input 后退出
    assert flow.handle("测试群", [make_msg(4, "1")]) is True
    assert flow.handle("测试群", [make_msg(5, "退出")]) is True
    assert sent[-1][1] == "@甲 已取消"
    assert flow.handle("测试群", [make_msg(6, "13800138000")]) is False


def test_awaiting_confirmation_advances_session_and_marks_replied_without_busy_loop(tmp_path):
    reg = MenuHandlerRegistry()
    received: list[str] = []

    @reg.command("demo.echo_phone")
    def echo_phone(ctx: MenuContext):
        phone = ctx.state.get("phone", "")
        received.append(phone)
        return CommandResult(outcome="ok", reply=f"收到手机号:{phone}")

    cfg_path = tmp_path / "menu_config.json"
    cfg_path.write_text(json.dumps({
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {"type": "menu", "title": "主菜单", "items": [{"key": "1", "label": "登录", "next": "ask_phone"}]},
            "ask_phone": {
                "type": "input",
                "prompt": "请输入11位手机号：",
                "field": "phone",
                "pattern": "^1\\d{10}$",
                "next": "cmd_echo",
            },
            "cmd_echo": {"type": "command", "handler": "demo.echo_phone"},
        },
    }, ensure_ascii=False), encoding="utf-8")

    sent: list[str] = []
    marked: list[int | None] = []

    def send_text(chat: str, text: str) -> ActionResult:
        sent.append(text)
        return ActionResult(False, error="微信聊天记录尚未确认发出此消息", awaiting_confirmation=True)

    flow = MenuFlow(
        config=MenuConfig(cfg_path),
        registry=reg,
        send_text=send_text,
        send_image=lambda c, p: ActionResult(success=True),
        mark_replied=lambda c, m, r: marked.append(m.local_id),
    )

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert marked == [1]
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert marked == [1, 2]
    assert all("正在进行的会话" not in text for text in sent)
    assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True
    assert received == ["13800138000"]
    assert marked == [1, 2, 3]
    assert not flow._sessions


def test_true_send_failure_rolls_back_session_instead_of_triggering_busy_reply(tmp_path):
    cfg_path = tmp_path / "menu_config.json"
    cfg_path.write_text(json.dumps({
        "triggers": {"游戏服务": "root"},
        "nodes": {
            "root": {"type": "menu", "title": "主菜单", "items": [{"key": "1", "label": "登录", "next": "done"}]},
            "done": {"type": "reply", "text": "完成"},
        },
    }, ensure_ascii=False), encoding="utf-8")

    sent: list[str] = []
    marked: list[int | None] = []
    fail_once = [True]

    def send_text(chat: str, text: str) -> ActionResult:
        sent.append(text)
        if fail_once[0]:
            fail_once[0] = False
            return ActionResult(False, error="无法打开聊天", awaiting_confirmation=False)
        return ActionResult(True)

    flow = MenuFlow(
        config=MenuConfig(cfg_path),
        registry=MenuHandlerRegistry(),
        send_text=send_text,
        send_image=lambda c, p: ActionResult(success=True),
        mark_replied=lambda c, m, r: marked.append(m.local_id),
    )

    # 首次真正发送失败：不 mark_replied，且回滚会话，不残留幽灵会话
    msg1 = make_msg(1, "游戏服务")
    assert flow.handle("测试群", [msg1]) is True
    assert marked == []
    assert not flow._sessions

    # 下一轮重试同一条未读消息，正常打开菜单而不是报「正在进行的会话」
    assert flow.handle("测试群", [msg1]) is True
    assert marked == [1]
    assert "主菜单" in sent[-1]
    assert all("正在进行的会话" not in text for text in sent)


def test_stale_duplicate_menu_input_before_prompt_is_not_consumed_by_next_input_node(tmp_path):
    wall_now = [1798727900.0]
    received_box_ids: list[str] = []
    sent: list[str] = []
    marked: list[int | None] = []

    reg = MenuHandlerRegistry()

    @reg.command("game.ichiban_info")
    def ichiban_info(ctx: MenuContext):
        # 模拟命令查询 + 推送耗时 26 秒，到 1798727959 才发出下一步提示
        wall_now[0] = 1798727959.0
        return CommandResult(outcome="ok", reply="夺宝实时数据")

    @reg.command("game.ichiban_watch")
    def ichiban_watch(ctx: MenuContext):
        received_box_ids.append(str(ctx.state.get("ichiban_watch_box_ids", "")))
        return CommandResult(outcome="ok", reply=f"已监听:{received_box_ids[-1]}")

    cfg_path = tmp_path / "menu_config.json"
    cfg_path.write_text(json.dumps({
        "triggers": {"游戏服务": "business_menu"},
        "nodes": {
            "business_menu": {
                "type": "menu",
                "title": "业务菜单",
                "items": [{"key": "4", "label": "获取夺宝数据", "next": "cmd_ichiban_info"}],
            },
            "cmd_ichiban_info": {
                "type": "command",
                "handler": "game.ichiban_info",
                "on_return": {"ok": "input_ichiban_watch"},
            },
            "input_ichiban_watch": {
                "type": "input",
                "prompt": "请指定要监听的 box_id",
                "field": "ichiban_watch_box_ids",
                "pattern": "^\\d+(?:\\s*[,，]\\s*\\d+)*$",
                "next": "cmd_ichiban_watch",
            },
            "cmd_ichiban_watch": {
                "type": "command",
                "handler": "game.ichiban_watch",
            },
        },
    }, ensure_ascii=False), encoding="utf-8")

    flow = MenuFlow(
        config=MenuConfig(cfg_path),
        registry=reg,
        send_text=lambda c, t: (sent.append(t), ActionResult(success=True))[1],
        send_image=lambda c, p: ActionResult(success=True),
        mark_replied=lambda c, m, r: marked.append(m.local_id),
        wall_clock=lambda: wall_now[0],
    )

    # 1) 1798727900 打开业务菜单
    assert flow.handle("测试群", [make_msg(2023, "游戏服务", created=1798727895)]) is True
    # 2) 用户连发两次「4」（1798727930 与 1798727933），都在 1798727959 发出 box_id 提示之前
    assert flow.handle("测试群", [
        make_msg(2030, "4", created=1798727930),
        make_msg(2032, "4", created=1798727933),
    ]) is True
    assert received_box_ids == []
    assert marked == [2023, 2030, 2032]
    assert "请指定要监听的 box_id" in sent[-1]

    # 3) 跨 tick 又来一条早于提示发出时间的旧消息（1798727950），同样不应被当成 box_id
    assert flow.handle("测试群", [make_msg(2035, "4", created=1798727950)]) is True
    assert received_box_ids == []

    # 4) 用户在提示发出之后（1798727965）输入真正的 box_id，正常受理
    assert flow.handle("测试群", [make_msg(2036, "38,41", created=1798727965)]) is True
    assert received_box_ids == ["38,41"]
    assert sent[-1] == "@甲 已监听:38,41"




