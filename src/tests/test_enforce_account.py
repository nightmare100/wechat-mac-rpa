"""EnforceCli 账号登录服务与 MenuFlow 集成测试（全部 mock 子进程，不发真实短信）。"""
import json
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

from src.bot.enforce_account import EnforceCliClient, EnforceCliResult, register_account_handlers
from src.bot.group_config import GroupConfig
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

    def guild_report(self, account: str) -> EnforceCliResult:
        return self.run(["guild-report", "--account", account, "--http"])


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


def test_enforce_cli_client_requires_env_var_and_reads_from_env(tmp_path, monkeypatch):
    monkeypatch.delenv("ENFORCE_CLI_DLL", raising=False)
    monkeypatch.delenv("DOTNET_BIN", raising=False)

    unconfigured = EnforceCliClient()
    res = unconfigured.status("13800138000")
    assert res.returncode == -1
    assert "ENFORCE_CLI_DLL" in res.payload["error"]

    fake_dll = tmp_path / "EnforceCli.dll"
    fake_dll.write_bytes(b"")
    monkeypatch.setenv("ENFORCE_CLI_DLL", str(fake_dll))
    monkeypatch.setenv("DOTNET_BIN", "/custom/dotnet")
    recorded = {}

    class Completed:
        returncode = 0
        stdout = '{"found": true, "loggedIn": true, "requiresPhoneVerification": false}'
        stderr = ""

    def fake_runner(cmd, **kwargs):
        recorded["cmd"] = cmd
        return Completed()

    client = EnforceCliClient(runner=fake_runner)
    out = client.status("13800138000")
    assert out.returncode == 0
    assert recorded["cmd"] == ["/custom/dotnet", str(fake_dll), "status", "--phone", "13800138000"]


def test_menu_config_example_loads_and_matches_game_service():
    example_path = Path(__file__).resolve().parents[2] / "data" / "menu_config.json.example"
    assert example_path.exists()
    cfg = MenuConfig(example_path).snapshot()
    assert cfg is not None
    assert cfg.triggers.get("游戏服务") == "game_service_menu"
    assert "game_service_menu" in cfg.nodes
    assert "business_menu" in cfg.nodes
    assert "cmd_guild_report" in cfg.nodes
    assert cfg.nodes["cmd_account_login_token"]["on_return"]["logged_in"] == "business_menu"


def _make_example_flow(cli: FakeCli, tmp_path: Path, *, group_config=None, now_dt: datetime | None = None):
    example_path = Path(__file__).resolve().parents[2] / "data" / "menu_config.json.example"
    reg = MenuHandlerRegistry()
    register_account_handlers(
        reg,
        client=cli,
        outbox=tmp_path / "guild_excel" / "outbox",
        group_config=group_config,
        now_fn=(lambda: now_dt) if now_dt is not None else None,
    )
    sent: list[str] = []
    sent_files: list[tuple[str, Path]] = []
    flow = MenuFlow(
        config=MenuConfig(example_path),
        registry=reg,
        send_text=lambda c, t: (sent.append(t), ActionResult(success=True))[1],
        send_image=lambda c, p: ActionResult(success=True),
        send_file=lambda c, p: (sent_files.append((c, Path(p))), ActionResult(success=True))[1],
        mark_replied=lambda c, m, r: None,
    )
    return flow, sent, sent_files


def test_login_token_shows_nickname_then_business_menu_and_exports_guild_excel(tmp_path):
    cli = FakeCli([
        EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
        EnforceCliResult(
            0,
            {"ok": True, "account": {"NickName": "星火弓手", "Uid": "u_9", "AccessToken": "SECRET_TOK"}},
            "",
            "",
        ),
        EnforceCliResult(
            0,
            {
                "ok": True,
                "guildId": 50001,
                "guildName": "星火骑士团",
                "memberCount": 3,
                "bossRankTotalCount": 2,
                "selfBossRank": 1,
                "members": [
                    {"userId": 20001, "nickName": "星火弓手", "battlePower": 27160000},
                    {"userId": 20002, "nickName": "夜风", "battlePower": 18500000},
                    {"userId": 20003, "nickName": "摸鱼侠", "battlePower": 9200000},
                ],
                "bossScores": [
                    {"rank": 1, "userId": 20001, "nickName": "星火弓手", "score": 2500000000000, "battlePower": 27160000},
                    {"rank": 2, "userId": 20002, "nickName": "夜风", "score": 861390000000, "battlePower": 18500000},
                ],
            },
            "",
            "",
        ),
    ])
    flow, sent, sent_files = _make_example_flow(cli, tmp_path, now_dt=datetime(2026, 12, 2, 23, 15))

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "1")]) is True
    assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True

    # 登录成功回复（含昵称、不含 Token）之后紧跟业务菜单
    assert "星火弓手" in sent[-2]
    assert "登录成功" in sent[-2]
    assert "SECRET_TOK" not in sent[-2]
    assert "业务菜单" in sent[-1]
    assert "工会魔物信息获取" in sent[-1]
    assert "刷图(指定关卡)" in sent[-1]
    assert "结束会话" in sent[-1]
    assert flow._active_session is not None

    # 选择 1：调用 guild-report 写入 12-02.xlsx 并回发
    assert flow.handle("测试群", [make_msg(4, "1")]) is True
    assert cli.calls[-1] == ["guild-report", "--account", "13800138000", "--http"]
    assert "12-02.xlsx" in sent[-1]
    assert "星火骑士团" in sent[-1]
    assert flow._active_session is None

    assert len(sent_files) == 1
    chat_target, excel_path = sent_files[0]
    assert chat_target == "测试群"
    assert excel_path.name == "12-02.xlsx"
    book = load_workbook(excel_path)
    try:
        assert book.sheetnames == ["星火骑士团"]
        rows = list(book["星火骑士团"].iter_rows(values_only=True))
        assert rows == [
            ("名称", "战力", "魔物得分"),
            ("星火弓手", "27.16m", "2.50t"),
            ("夜风", "18.50m", "861.39b"),
            ("摸鱼侠", "9.20m", None),
        ]
    finally:
        book.close()


def test_guild_report_merges_multiple_guilds_into_same_day_workbook_with_min_sheets(tmp_path):
    gcfg_path = tmp_path / "group_config.json"
    gcfg_path.write_text(
        json.dumps(
            {
                "groups": {
                    "管理群": {
                        "guild_excel_min_sheets": 2,
                        "guild_excel_target_chat": "公会大群",
                        "guild_excel_target_message": "今日战报来啦",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    gcfg = GroupConfig(gcfg_path)
    cli = FakeCli([
        # 第一轮：一队
        EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
        EnforceCliResult(0, {"ok": True, "account": {"NickName": "队长A", "Uid": "u_1"}}, "", ""),
        EnforceCliResult(
            0,
            {
                "ok": True,
                "guildName": "一队",
                "members": [{"userId": 1, "nickName": "队长A", "battlePower": 50000000}],
                "bossScores": [{"userId": 1, "nickName": "队长A", "score": 1200000000}],
            },
            "",
            "",
        ),
        # 第二轮：二队
        EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
        EnforceCliResult(0, {"ok": True, "account": {"NickName": "队长B", "Uid": "u_2"}}, "", ""),
        EnforceCliResult(
            0,
            {
                "ok": True,
                "guildName": "二队",
                "members": [{"userId": 2, "nickName": "队长B", "battlePower": 30000000}],
                "bossScores": [{"userId": 2, "nickName": "队长B", "score": 500000000}],
            },
            "",
            "",
        ),
    ])
    flow, sent, sent_files = _make_example_flow(
        cli, tmp_path, group_config=gcfg, now_dt=datetime(2026, 12, 2, 23, 20)
    )

    for base_id, phone in ((1, "13800138001"), (10, "13800138002")):
        assert flow.handle("管理群", [make_msg(base_id, "游戏服务")]) is True
        assert flow.handle("管理群", [make_msg(base_id + 1, "1")]) is True
        assert flow.handle("管理群", [make_msg(base_id + 2, phone)]) is True
        assert flow.handle("管理群", [make_msg(base_id + 3, "1")]) is True

    # 第一轮未达 min_sheets=2 不外发，第二轮凑齐后发往「公会大群」
    assert any("当前进度 1/2" in msg for msg in sent)
    assert "今日战报来啦" in sent
    assert "公会大群" in sent[-1]
    assert len(sent_files) == 1
    target_chat, excel_path = sent_files[0]
    assert target_chat == "公会大群"
    book = load_workbook(excel_path)
    try:
        assert book.sheetnames == ["一队", "二队"]
    finally:
        book.close()


def test_business_menu_option_2_and_3_end_session(tmp_path):
    for choice in ("2", "3"):
        cli = FakeCli([
            EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
            EnforceCliResult(0, {"ok": True, "account": {"NickName": "阿弓", "Uid": "u_1"}}, "", ""),
        ])
        flow, sent, sent_files = _make_example_flow(cli, tmp_path)
        assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
        assert flow.handle("测试群", [make_msg(2, "1")]) is True
        assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True
        assert flow._active_session is not None

        assert flow.handle("测试群", [make_msg(4, choice)]) is True
        assert "结束" in sent[-1]
        assert not sent_files
        assert flow._active_session is None


def test_guild_report_error_and_empty_responses_give_clear_error_reply(tmp_path):
    cases = [
        (
            EnforceCliResult(1, {"ok": False, "code": 455, "error": "GuildNotJoined"}, "", ""),
            "尚未加入公会",
        ),
        (
            EnforceCliResult(2, {"ok": False, "requiresPhoneReauth": True}, "", ""),
            "凭证已失效",
        ),
        (
            EnforceCliResult(0, {"ok": True, "guildName": "", "members": [], "bossScores": []}, "", ""),
            "未获取到工会魔物信息",
        ),
        (
            EnforceCliResult(-1, {"ok": False, "error": "账号服务请求超时"}, "", ""),
            "账号服务请求超时",
        ),
    ]
    for idx, (cli_res, expected_substr) in enumerate(cases):
        cli = FakeCli([
            EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
            EnforceCliResult(0, {"ok": True, "account": {"NickName": "阿弓", "Uid": "u_1"}}, "", ""),
            cli_res,
        ])
        flow, sent, sent_files = _make_example_flow(cli, tmp_path / f"case_{idx}")
        assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
        assert flow.handle("测试群", [make_msg(2, "1")]) is True
        assert flow.handle("测试群", [make_msg(3, "13800138000")]) is True
        assert flow.handle("测试群", [make_msg(4, "1")]) is True
        assert expected_substr in sent[-1]
        assert not sent_files
        assert flow._active_session is None
