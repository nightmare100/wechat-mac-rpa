"""EnforceCli 账号登录服务与 MenuFlow 集成测试（全部 mock 子进程，不发真实短信）。"""
import json
from pathlib import Path

from src.bot.enforce_account import EnforceCliClient, EnforceCliResult, register_account_handlers
from src.bot.menu_flow import MenuConfig, MenuFlow, MenuHandlerRegistry
from src.models.base import ActionResult, ChatMessage, SenderType


def make_msg(local_id: int, text: str, sender: str = "甲", wxid: str = "wx_a") -> ChatMessage:
    return ChatMessage(
        text=text,
        sender=sender,
        sender_type=SenderType.OTHER,
        chat_name="测试群",
        chatroom_id="room@chatroom",
        sender_wxid=wxid,
        message_type="text",
        create_time=local_id,
        local_id=local_id,
        server_id=str(local_id),
    )


ACCOUNT_LOGIN_CONFIG = {
    "settings": {
        "session_ttl_seconds": 180,
        "max_transitions": 8,
        "exit_keywords": ["退出", "取消", "0"],
        "back_keywords": ["返回", "上一级"],
        "exit_reply": "已退出菜单。",
        "busy_reply": "当前有正在进行的会话，请等待当前会话结束或回复「退出」后再试。",
    },
    "triggers": {"游戏服务": "game_service_menu"},
    "nodes": {
        "game_service_menu": {
            "type": "menu",
            "title": "【游戏服务】请回复序号或名称选择：",
            "footer": "回复「退出」或「0」结束菜单。",
            "items": [
                {"key": "1", "aliases": ["账号登录", "登录"], "label": "账号登录", "next": "input_phone"},
            ],
        },
        "input_phone": {
            "type": "input",
            "prompt": "请输入要登录的 11 位手机号（回复「退出」可取消）：",
            "field": "phone",
            "pattern": "^1\\d{10}$",
            "invalid_reply": "手机号格式不正确，请输入 11 位手机号，或回复「退出」取消。",
            "next": "cmd_account_status",
        },
        "cmd_account_status": {
            "type": "command",
            "handler": "account.check_status",
            "on_return": {
                "has_token": "cmd_account_login_token",
                "need_sms": "cmd_account_send_sms",
            },
        },
        "cmd_account_login_token": {
            "type": "command",
            "handler": "account.login_token",
            "on_return": {
                "need_sms": "cmd_account_send_sms",
            },
        },
        "cmd_account_send_sms": {
            "type": "command",
            "handler": "account.send_sms",
            "on_return": {
                "sent": "input_captcha",
            },
        },
        "input_captcha": {
            "type": "input",
            "prompt": "验证码已发送至 {phone}，请回复收到的短信验证码（回复「退出」可取消）：",
            "field": "captcha",
            "pattern": "^\\d{4,8}$",
            "invalid_reply": "验证码格式不正确，请输入 4～8 位数字验证码，或回复「退出」取消。",
            "next": "cmd_account_login_phone",
        },
        "cmd_account_login_phone": {
            "type": "command",
            "handler": "account.login_phone",
            "on_return": {
                "captcha_invalid": "input_captcha",
            },
        },
    },
}


class FakeCli:
    def __init__(self, responses: list[EnforceCliResult]):
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def run(self, args: list[str]) -> EnforceCliResult:
        self.calls.append(list(args))
        return self.responses.pop(0)

    def status(self, phone: str) -> EnforceCliResult:
        return self.run(["status", "--phone", phone])

    def login_token(self, account: str) -> EnforceCliResult:
        return self.run(["login-token", "--account", account, "--http"])

    def send_sms(self, phone: str) -> EnforceCliResult:
        return self.run(["send-sms", "--phone", phone, "--http"])

    def login_phone(self, phone: str, captcha: str) -> EnforceCliResult:
        return self.run(["login-phone", "--phone", phone, "--captcha", captcha, "--http"])


def make_flow(tmp_path: Path, cli: FakeCli):
    cfg_path = tmp_path / "menu_config.json"
    cfg_path.write_text(json.dumps(ACCOUNT_LOGIN_CONFIG, ensure_ascii=False), encoding="utf-8")
    reg = MenuHandlerRegistry()
    register_account_handlers(reg, client=cli)
    sent: list[str] = []
    flow = MenuFlow(
        config=MenuConfig(cfg_path),
        registry=reg,
        send_text=lambda c, t: (sent.append(t), ActionResult(success=True))[1],
        send_image=lambda c, p: ActionResult(success=True),
        mark_replied=lambda c, m, r: None,
    )
    return flow, sent


def test_account_login_uses_cached_token_when_valid(tmp_path):
    cli = FakeCli([
        EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
        EnforceCliResult(
            0,
            {
                "ok": True,
                "account": {"NickName": "阿弓", "Uid": "u_1", "AccessToken": "SECRET_TOKEN"},
            },
            "",
            "",
        ),
    ])
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True

    assert cli.calls == [
        ["status", "--phone", "13800138000"],
        ["login-token", "--account", "13800138000", "--http"],
    ]
    assert "阿弓" in sent[-1]
    assert "登录成功" in sent[-1]
    assert "SECRET_TOKEN" not in sent[-1]
    # 会话已结束，允许开启新会话
    assert flow._active_session is None


def test_account_login_expired_token_falls_back_to_sms_and_succeeds(tmp_path):
    cli = FakeCli([
        EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
        EnforceCliResult(2, {"ok": False, "code": 20008, "requiresPhoneVerification": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "code": 0, "remaining": 60}, "", ""),
        EnforceCliResult(
            0,
            {
                "ok": True,
                "state": "LoggedIn",
                "requiresRealName": False,
                "account": {"NickName": "新弓手", "Uid": "u_2", "AccessToken": "SECRET_TOK_2"},
            },
            "",
            "",
        ),
    ])
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True
    assert "验证码已发送至 13800138000" in sent[-1]

    # 等待验证码期间，别人触发新会话被拒绝
    assert flow.handle("测试群", [make_msg(4, "游戏服务", sender="乙", wxid="wx_b")]) is True
    assert "正在进行的会话" in sent[-1]

    # 甲输入验证码完成登录
    assert flow.handle("测试群", [make_msg(5, "654321")]) is True
    assert "新弓手" in sent[-1]
    assert "登录成功" in sent[-1]
    assert "SECRET_TOK_2" not in sent[-1]
    assert cli.calls[-2] == ["send-sms", "--phone", "13800138000", "--http"]
    assert cli.calls[-1] == ["login-phone", "--phone", "13800138000", "--captcha", "654321", "--http"]
    assert flow._active_session is None


def test_account_login_requires_realname_ends_session_without_service(tmp_path):
    cli = FakeCli([
        EnforceCliResult(2, {"found": False, "loggedIn": False, "requiresPhoneVerification": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "code": 0}, "", ""),
        EnforceCliResult(
            0,
            {
                "ok": True,
                "state": "NeedRealName",
                "requiresRealName": True,
                "account": {"NickName": "未实名", "Uid": "u_3"},
            },
            "",
            "",
        ),
    ])
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True
    assert flow.handle("测试群", [make_msg(4, "123456")]) is True

    assert "实名认证" in sent[-1]
    assert "暂不提供" in sent[-1]
    # 会话必须已结束，可以开启新会话
    assert flow._active_session is None
    assert flow.handle("测试群", [make_msg(5, "游戏服务")]) is True


def test_account_login_invalid_captcha_allows_retry(tmp_path):
    cli = FakeCli([
        EnforceCliResult(2, {"found": False, "loggedIn": False, "requiresPhoneVerification": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "code": 0}, "", ""),
        EnforceCliResult(1, {"ok": False, "code": 20022, "error": "CaptchaInvalid"}, "", ""),
        EnforceCliResult(
            0,
            {"ok": True, "state": "LoggedIn", "requiresRealName": False, "account": {"NickName": "重输成功"}},
            "",
            "",
        ),
    ])
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True
    assert flow.handle("测试群", [make_msg(4, "000000")]) is True
    assert any("验证码无效或已过期" in t for t in sent[-2:])
    assert flow._active_session is not None

    assert flow.handle("测试群", [make_msg(5, "123456")]) is True
    assert "重输成功" in sent[-1]
    assert flow._active_session is None


def test_enforce_cli_client_parses_json_and_handles_missing_dll(tmp_path):
    missing = EnforceCliClient(dll_path=tmp_path / "nope.dll")
    res = missing.status("13800138000")
    assert res.returncode == -1
    assert "未找到" in res.payload["error"]

    fake_dll = tmp_path / "EnforceCli.dll"
    fake_dll.write_bytes(b"")
    recorded = {}

    class Completed:
        returncode = 0
        stdout = '{"ok": true, "mode": "http"}'
        stderr = ""

    def fake_runner(cmd, **kwargs):
        recorded["cmd"] = cmd
        recorded["kwargs"] = kwargs
        return Completed()

    client = EnforceCliClient(dll_path=fake_dll, runner=fake_runner)
    out = client.send_sms("13800138000")
    assert out.returncode == 0
    assert out.payload == {"ok": True, "mode": "http"}
    assert recorded["cmd"] == ["dotnet", str(fake_dll), "send-sms", "--phone", "13800138000", "--http"]
