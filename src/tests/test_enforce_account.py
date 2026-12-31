"""EnforceCli 账号登录服务与 MenuFlow 集成测试（全部 mock 子进程，不发真实短信）。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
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
    "triggers": {"游戏服务": "input_phone"},
    "nodes": {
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
    def __init__(
        self,
        responses: list[EnforceCliResult],
        *,
        game_response: EnforceCliResult | None = None,
        game_responses: list[EnforceCliResult] | None = None,
    ):
        self.responses = list(responses)
        self.calls: list[list[str]] = []
        default_game = EnforceCliResult(0, {
            "ok": True,
            "gameSession": {
                "NickName": "角色弓手", "Level": 45, "GuildName": "休闲养老院",
                "BattlePower": 1280000, "Vitality": 0, "MaxVitality": 50,
                "GameAccessToken": "SECRET_GAME_TOKEN",
            },
        }, "", "")
        self.game_response = game_response or default_game
        self.game_responses = list(game_responses) if game_responses is not None else None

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

    def game_login(self, account: str) -> EnforceCliResult:
        self.calls.append(["game-login", "--account", account, "--http"])
        if self.game_responses:
            return self.game_responses.pop(0)
        return self.game_response

    def guild_report(self, account: str) -> EnforceCliResult:
        return self.run(["guild-report", "--account", account, "--http"])

    def daily_mission(self, account: str) -> EnforceCliResult:
        return self.run(["daily-mission", "--account", account, "--http"])

    def ichiban_info(self, account: str, box_ids=None) -> EnforceCliResult:
        args = ["ichiban-info", "--account", account, "--http"]
        if box_ids:
            args.extend(["--box-ids", ",".join(str(bid) for bid in box_ids)])
        return self.run(args)

    def battle_chapters(self) -> EnforceCliResult:
        return self.run(["battle-chapters"])

    def batch_combat(self, account: str, chapter: int, runs: int | None) -> EnforceCliResult:
        args = ["batch-combat", "--account", account, "--http", "--chapter", str(chapter)]
        if runs is not None:
            args.extend(["--runs", str(runs)])
        return self.run(args)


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
        EnforceCliResult(
            0,
            {
                "found": True,
                "loggedIn": True,
                "requiresPhoneVerification": False,
                "session": {"Account": {"NickName": "阿弓", "Uid": "u_1", "AccessToken": "SECRET_TOKEN"}},
            },
            "",
            "",
        ),
    ])
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert "11 位手机号" in sent[-1]
    assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True

    assert cli.calls == [
        ["status", "--phone", "13800138000"],
        ["game-login", "--account", "13800138000", "--http"],
    ]
    assert "阿弓" in sent[-1]
    assert "登录成功" in sent[-1]
    assert "SECRET_TOKEN" not in sent[-1]
    assert "SECRET_GAME_TOKEN" not in sent[-1]
    assert sent[-1].splitlines()[1:] == [
        "角色昵称：角色弓手", "等级：45", "公会：休闲养老院", "战力：1,280,000", "体力：0/50",
    ]
    # 会话已结束，允许开启新会话
    assert not flow._sessions


def test_account_login_expired_token_falls_back_to_sms_and_succeeds(tmp_path):
    cli = FakeCli(
        [
            EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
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
        ],
        game_responses=[
            EnforceCliResult(1, {"ok": False, "code": 104, "requiresPhoneReauth": True}, "", ""),
        ],
    )
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True
    assert "验证码已发送至 13800138000" in sent[-1]

    # 等待验证码期间，别人触发新会话被拒绝
    assert flow.handle("测试群", [make_msg(3, "游戏服务", sender="乙", wxid="wx_b")]) is True
    assert "正在进行的会话" in sent[-1]

    # 甲输入验证码完成登录
    assert flow.handle("测试群", [make_msg(4, "654321")]) is True
    assert "新弓手" in sent[-1]
    assert "登录成功" in sent[-1]
    assert "SECRET_TOK_2" not in sent[-1]
    assert "角色昵称：角色弓手" in sent[-1]
    assert cli.calls == [
        ["status", "--phone", "13800138000"],
        ["game-login", "--account", "13800138000", "--http"],
        ["send-sms", "--phone", "13800138000", "--http"],
        ["login-phone", "--phone", "13800138000", "--captcha", "654321", "--http"],
        ["game-login", "--account", "13800138000", "--http"],
    ]
    assert not flow._sessions


def test_cached_game_login_non_auth_error_keeps_token_and_skips_sms(tmp_path):
    cli = FakeCli(
        [
            EnforceCliResult(0, {"found": True, "loggedIn": True, "requiresPhoneVerification": False}, "", ""),
        ],
        game_response=EnforceCliResult(
            1,
            {"ok": False, "code": 101, "requiresPhoneReauth": False, "error": "raw maintenance detail"},
            "",
            "",
        ),
    )
    flow, sent = make_flow(tmp_path, cli)

    assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
    assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True

    assert cli.calls == [
        ["status", "--phone", "13800138000"],
        ["game-login", "--account", "13800138000", "--http"],
    ]
    assert "已保留本地凭证" in sent[-1]
    assert "101" in sent[-1]
    assert "raw maintenance detail" not in sent[-1]
    assert not flow._sessions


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
    assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True
    assert flow.handle("测试群", [make_msg(3, "123456")]) is True

    assert "实名认证" in sent[-1]
    assert "暂不提供" in sent[-1]
    assert all(call[0] != "game-login" for call in cli.calls)
    # 会话必须已结束，可以开启新会话
    assert not flow._sessions
    assert flow.handle("测试群", [make_msg(4, "游戏服务")]) is True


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
    assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True
    assert flow.handle("测试群", [make_msg(3, "000000")]) is True
    assert any("验证码无效或已过期" in t for t in sent[-2:])
    assert flow._sessions

    assert flow.handle("测试群", [make_msg(4, "123456")]) is True
    assert "重输成功" in sent[-1]
    assert not flow._sessions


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
        if cmd[2] == "status":
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "session": {"Account": {"PhoneNumber": "13800138000", "AccessToken": "mock_token"}},
            }), stderr="")
        if cmd[2] == "batch-combat":
            isolated = Path(cmd[-1])
            recorded["session"] = json.loads(isolated.read_text())
        return Completed()

    client = EnforceCliClient(dll_path=fake_dll, runner=fake_runner)
    out = client.send_sms("13800138000")
    assert out.returncode == 0
    assert out.payload == {"ok": True, "mode": "http"}
    assert recorded["cmd"] == ["dotnet", str(fake_dll), "send-sms", "--phone", "13800138000", "--http"]
    client.game_login("13800138000")
    assert recorded["cmd"] == ["dotnet", str(fake_dll), "game-login", "--account", "13800138000", "--http"]
    client.battle_chapters()
    assert recorded["cmd"] == ["dotnet", str(fake_dll), "battle-chapters"]
    client.batch_combat("13800138000", 69, None)
    assert recorded["cmd"][:-1] == [
        "dotnet", str(fake_dll), "batch-combat", "--account", "13800138000", "--http", "--chapter", "69",
        "--session",
    ]
    assert recorded["kwargs"]["timeout"] is None
    assert recorded["session"]["Account"]["PhoneNumber"] == "13800138000"
    assert not Path(recorded["cmd"][-1]).exists()


def test_concurrent_cli_farms_isolate_account_files_and_reject_duplicate_account(tmp_path):
    dll = tmp_path / "EnforceCli.dll"
    dll.touch()
    both_running = Barrier(3)
    finish = Event()
    accounts = ("13800138000", "13800138001")
    snapshots = {}

    def runner(cmd, **kwargs):
        command, _, account, *_ = cmd[2:]
        if command == "status":
            payload = {"session": {"Account": {"PhoneNumber": account, "AccessToken": "mock_" + account}}}
        else:
            assert command == "batch-combat"
            path = Path(cmd[-1])
            assert json.loads(path.read_text())["Account"]["PhoneNumber"] == account
            snapshots[account] = path
            both_running.wait(timeout=3)
            assert finish.wait(timeout=3)
            payload = {"ok": True}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    client = EnforceCliClient(dll_path=dll, runner=runner)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(client.batch_combat, account, 69, 1) for account in accounts]
        try:
            both_running.wait(timeout=3)
            assert client.batch_combat(accounts[0], 69, 1).payload["errorCode"] == "ACCOUNT_BUSY"
            assert client.game_login(accounts[0]).payload["errorCode"] == "ACCOUNT_BUSY"
            assert len(set(snapshots.values())) == 2
        finally:
            finish.set()
        assert all(job.result(timeout=3).returncode == 0 for job in jobs)
    assert all(not path.exists() for path in snapshots.values())


@pytest.mark.parametrize("renewed", [False, True])
def test_farm_reauth_invalidates_only_the_token_used_by_the_task(tmp_path, renewed):
    dll = tmp_path / "EnforceCli.dll"
    dll.touch()
    calls = []

    def runner(cmd, **kwargs):
        command = cmd[2]
        calls.append(command)
        if command == "batch-combat":
            return SimpleNamespace(returncode=1, stdout='{"requiresPhoneReauth": true}', stderr="")
        token = "new_token" if renewed and calls.count("status") > 1 else "old_token"
        payload = {"session": {"Account": {"AccessToken": token}}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    client = EnforceCliClient(dll_path=dll, runner=runner)
    assert client.batch_combat("13800138000", 69, 1).payload["requiresPhoneReauth"]
    expected = ["status", "batch-combat", "status"]
    if not renewed:
        expected.append("invalidate-token")
    assert calls == expected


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
    assert cfg.triggers.get("游戏服务") == "input_phone"
    assert "input_phone" in cfg.nodes
    assert "game_service_menu" not in cfg.nodes
    assert "business_menu" in cfg.nodes
    assert "cmd_guild_report" in cfg.nodes
    assert cfg.nodes["cmd_account_login_token"]["on_return"]["logged_in"] == "business_menu"


def _make_example_flow(
    cli: FakeCli,
    tmp_path: Path,
    *,
    group_config=None,
    now_dt: datetime | None = None,
    **handler_kwargs,
):
    example_path = Path(__file__).resolve().parents[2] / "data" / "menu_config.json.example"
    reg = MenuHandlerRegistry()
    register_account_handlers(
        reg,
        client=cli,
        outbox=tmp_path / "guild_excel" / "outbox",
        group_config=group_config,
        now_fn=(lambda: now_dt) if now_dt is not None else None,
        **handler_kwargs,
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
        EnforceCliResult(
            0,
            {
                "found": True,
                "loggedIn": True,
                "requiresPhoneVerification": False,
                "session": {"Account": {"NickName": "星火弓手", "Uid": "u_9", "AccessToken": "SECRET_TOK"}},
            },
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
    assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True

    # 登录成功回复（含昵称、不含 Token）之后紧跟业务菜单
    assert "星火弓手" in sent[-2]
    assert "登录成功" in sent[-2]
    assert "SECRET_TOK" not in sent[-2]
    assert "业务菜单" in sent[-1]
    assert "工会KPI获取" in sent[-1]
    assert "刷图(指定关卡) -高危封号" in sent[-1]
    assert "结束会话" in sent[-1]
    assert flow._sessions

    # 选择 1：调用 guild-report 写入 12-02.xlsx 并回发，完成后回到业务菜单
    assert flow.handle("测试群", [make_msg(3, "1")]) is True
    assert cli.calls[-1] == ["guild-report", "--account", "13800138000", "--http"]
    assert "12-02.xlsx" in sent[-2]
    assert "星火骑士团" in sent[-2]
    assert "业务菜单" in sent[-1]
    assert flow._sessions

    assert len(sent_files) == 1
    chat_target, excel_path = sent_files[0]
    assert chat_target == "测试群"
    assert excel_path.name == "12-02.xlsx"
    book = load_workbook(excel_path)
    try:
        assert book.sheetnames == ["星火骑士团", "KPI异常"]
        rows = list(book["星火骑士团"].iter_rows(values_only=True))
        assert rows == [
            ("名称", "战力", "魔物得分"),
            ("星火弓手", "27.16m", "2.50t"),
            ("夜风", "18.50m", "861.39b"),
            ("摸鱼侠", "9.20m", None),
        ]
        kpi_sheet = book["KPI异常"]
        kpi_rows = list(kpi_sheet.iter_rows(values_only=True))
        assert kpi_rows == [
            ("公会", "人员", "异常原因", "魔物得分", "今日活跃度", "本周活跃度", "距上次上线"),
            ("星火骑士团", "摸鱼侠", "未打魔物", None, None, None, None),
        ]
        assert kpi_sheet.cell(2, 2).font.bold is True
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
        EnforceCliResult(
            0,
            {
                "found": True,
                "loggedIn": True,
                "requiresPhoneVerification": False,
                "session": {"Account": {"NickName": "队长A", "Uid": "u_1"}},
            },
            "",
            "",
        ),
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
        EnforceCliResult(
            0,
            {
                "found": True,
                "loggedIn": True,
                "requiresPhoneVerification": False,
                "session": {"Account": {"NickName": "队长B", "Uid": "u_2"}},
            },
            "",
            "",
        ),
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
        assert flow.handle("管理群", [make_msg(base_id + 1, phone)]) is True
        assert flow.handle("管理群", [make_msg(base_id + 2, "1")]) is True
        assert flow.handle("管理群", [make_msg(base_id + 3, "5")]) is True

    # 第一轮未达 min_sheets=2 不外发，第二轮凑齐后发往「公会大群」
    assert any("当前进度 1/2" in msg for msg in sent)
    assert "今日战报来啦" in sent
    assert any("公会大群" in msg for msg in sent)
    assert len(sent_files) == 1
    target_chat, excel_path = sent_files[0]
    assert target_chat == "公会大群"
    book = load_workbook(excel_path)
    try:
        assert book.sheetnames == ["一队", "二队", "KPI异常"]
    finally:
        book.close()


def test_guild_report_kpi_sheet_lists_missing_boss_and_offline_over_24h_bold(tmp_path):
    ref_now = datetime(2026, 12, 31, 23, 0, 0)
    ref_ts = int(ref_now.timestamp())
    payload = {
        "ok": True,
        "guildName": "战神一队",
        "members": [
            {
                "userId": 1,
                "nickName": "活跃主力",
                "battlePower": 50_000_000,
                "dailyActive": 600,
                "weekActive": 4200,
                "activeTime": ref_ts - 3600,
            },
            {
                "userId": 2,
                "nickName": "失联已打",
                "battlePower": 40_000_000,
                "dailyActive": 0,
                "weekActive": 300,
                "activeTime": ref_ts - (26 * 3600),
            },
            {
                "userId": 3,
                "nickName": "在线摸鱼",
                "battlePower": 35_000_000,
                "dailyActive": 500,
                "weekActive": 3500,
                "activeTime": ref_ts - 1800,
            },
            {
                "userId": 4,
                "nickName": "双项异常",
                "battlePower": 20_000_000,
                "dailyActive": 0,
                "weekActive": 100,
                "activeTime": ref_ts - (50 * 3600),
            },
            {
                "userId": 5,
                "nickName": "低活跃已打",
                "battlePower": 30_000_000,
                "dailyActive": 200,
                "weekActive": 1500,
                "activeTime": ref_ts - 7200,
            },
        ],
        "bossScores": [
            {"userId": 1, "nickName": "活跃主力", "score": 2_500_000_000_000},
            {"userId": 2, "nickName": "失联已打", "score": 800_000_000_000},
            {"userId": 5, "nickName": "低活跃已打", "score": 600_000_000_000},
        ],
    }

    from src.bot.guild_excel import write_guild_report_to_workbook

    outbox = tmp_path / "outbox"
    delivery_file, actual_sheet, sheet_count, members_count, matched_count = write_guild_report_to_workbook(
        payload,
        "room@chatroom",
        outbox=outbox,
        now=ref_now,
    )
    assert actual_sheet == "战神一队"
    assert sheet_count == 1
    assert members_count == 5
    assert matched_count == 3

    book = load_workbook(delivery_file)
    try:
        assert book.sheetnames == ["战神一队", "KPI异常"]
        kpi = book["KPI异常"]
        rows = list(kpi.iter_rows(values_only=True))
        assert rows == [
            ("公会", "人员", "异常原因", "魔物得分", "今日活跃度", "本周活跃度", "距上次上线"),
            ("战神一队", "双项异常", "未打魔物、离线超24小时、活跃度不足(<400)", None, 0, 100, "2天2小时"),
            ("战神一队", "失联已打", "离线超24小时、活跃度不足(<400)", "800.00b", 0, 300, "1天2小时"),
            ("战神一队", "在线摸鱼", "未打魔物", None, 500, 3500, "30分钟"),
            ("战神一队", "低活跃已打", "活跃度不足(<400)", "600.00b", 200, 1500, "2小时"),
        ]
        # 人员列全部加粗
        for row_idx in range(2, len(rows) + 1):
            assert kpi.cell(row_idx, 2).font.bold is True
    finally:
        book.close()


def test_business_menu_daily_mission_reports_steps_and_tickets(tmp_path):
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {
            "ok": True,
            "nickName": "测试小号",
            "quickHuntTicketBefore": 2,
            "quickHuntTicketAfter": 2,
            "executedCount": 3,
            "skippedCount": 1,
            "succeededCount": 3,
            "failedCount": 0,
            "steps": [
                {
                    "RequestMsgId": 10443,
                    "Operation": "HangUpReceive",
                    "Code": 0,
                    "Skipped": False,
                    "SkipReason": None,
                    "Detail": "rewards=3, begin_ts=1796173000",
                },
                {
                    "RequestMsgId": 10445,
                    "Operation": "HangUpQuick",
                    "Code": 0,
                    "Skipped": True,
                    "SkipReason": "quick_hunt_ticket_not_enough",
                    "Detail": "item_id=137, count=0, required=1",
                },
                {
                    "RequestMsgId": 30105,
                    "Operation": "GuildSearch(joinable)",
                    "Code": 0,
                    "Skipped": False,
                    "SkipReason": None,
                    "Detail": "is_only_joinable=true, count=5",
                },
                {
                    "RequestMsgId": 30105,
                    "Operation": "GuildSearch(all)",
                    "Code": 0,
                    "Skipped": False,
                    "SkipReason": None,
                    "Detail": "is_only_joinable=false, count=20",
                },
            ],
        }, "", ""),
    ])
    flow, sent, sent_files = _make_example_flow(cli, tmp_path)
    assert flow.handle("测试群", [
        make_msg(1, "游戏服务"), make_msg(2, "13800138000"),
    ])
    menu = sent[-1]
    assert (
        menu.index("2. 刷图(指定关卡) -高危封号")
        < menu.index("3. 清理每日任务-小号稳定性测试")
        < menu.index("4. 获取夺宝数据")
        < menu.index("5. 结束会话")
    )
    assert flow.handle("测试群", [make_msg(3, "3")])
    assert ["daily-mission", "--account", "13800138000", "--http"] in cli.calls
    reply = sent[-2]
    assert "角色「测试小号」 每日任务执行完成（成功 3 / 跳过 1 / 失败 0）" in reply
    assert "- 领取挂机收益：成功（rewards=3, begin_ts=1796173000）" in reply
    assert "- 快速游猎：已跳过（快速游猎券不足）" in reply
    assert "- 查询可加入公会：成功（is_only_joinable=true, count=5）" in reply
    assert "- 查询全部公会：成功（is_only_joinable=false, count=20）" in reply
    assert "快速游猎券：2 -> 2" in reply
    assert sent[-1] == menu
    assert flow._sessions
    assert not sent_files


def test_business_menu_daily_mission_handles_partial_failure_reauth_and_exit(tmp_path):
    # 1) 部分步骤失败时回报失败明细与错误码
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(1, {
            "ok": False,
            "nickName": "测试小号",
            "succeededCount": 1,
            "skippedCount": 1,
            "failedCount": 1,
            "steps": [
                {"RequestMsgId": 10443, "Operation": "HangUpReceive", "Code": 0, "Skipped": True, "SkipReason": "no_hangup_rewards"},
                {"RequestMsgId": 10445, "Operation": "HangUpQuick", "Code": 1802, "Skipped": False, "Detail": "hangup_error"},
                {"RequestMsgId": 30105, "Operation": "GuildSearch(all)", "Code": 0, "Skipped": False, "Detail": "count=10"},
            ],
        }, "", ""),
    ])
    flow, sent, _ = _make_example_flow(cli, tmp_path)
    assert flow.handle("测试群", [make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "3")])
    assert "每日任务部分失败（成功 1 / 跳过 1 / 失败 1）" in sent[-2]
    assert "- 领取挂机收益：已跳过（无可领挂机奖励）" in sent[-2]
    assert "- 快速游猎：失败（错误码 1802，hangup_error）" in sent[-2]
    assert "业务菜单" in sent[-1]
    assert flow._sessions

    # 2) Token 失效提示重新手机验证
    cli_reauth = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(2, {"ok": False, "requiresPhoneReauth": True}, "", ""),
    ])
    flow_reauth, sent_reauth, _ = _make_example_flow(cli_reauth, tmp_path)
    assert flow_reauth.handle("测试群", [make_msg(10, "游戏服务"), make_msg(11, "13800138000"), make_msg(12, "3")])
    assert "凭证已失效" in sent_reauth[-1]
    assert not flow_reauth._sessions

    # 3) 业务菜单选 5 结束会话
    cli_exit = FakeCli([EnforceCliResult(0, {"loggedIn": True}, "", "")])
    flow_exit, sent_exit, _ = _make_example_flow(cli_exit, tmp_path)
    assert flow_exit.handle("测试群", [make_msg(20, "游戏服务"), make_msg(21, "13800138000"), make_msg(22, "5")])
    assert "已结束本次会话" in sent_exit[-1]
    assert not flow_exit._sessions


def test_business_menu_ichiban_info_reports_boxes_and_errors(tmp_path):
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {
            "ok": True,
            "nickName": "夺宝小号",
            "boxes": [
                {
                    "code": 0,
                    "boxId": 38,
                    "itemName": "神铸石",
                    "serverId": 12,
                    "serverBoxNum": 30,
                    "singleDrawDiamondCost": 150,
                    "remainingDiamondCost": 6150,
                    "fullBoxDiamondCost": 12000,
                    "normalLeftCount": 41,
                    "normalMaxCount": 80,
                    "normalProgress": "41 / 80",
                },
                {
                    "code": 0,
                    "boxId": 41,
                    "itemName": "星辰核心",
                    "serverId": 5,
                    "serverBoxNum": 20,
                    "singleDrawDiamondCost": 300,
                    "remainingDiamondCost": 9000,
                    "fullBoxDiamondCost": 24000,
                    "normalLeftCount": 30,
                    "normalMaxCount": 80,
                    "normalProgress": "30 / 80",
                },
            ],
        }, "", ""),
    ])
    flow, sent, _ = _make_example_flow(cli, tmp_path)
    assert flow.handle("测试群", [make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "4")])
    assert ["ichiban-info", "--account", "13800138000", "--http"] in cli.calls
    reply = sent[-2]
    assert "角色「夺宝小号」 钻石夺宝实时数据（共 2 个奖池）" in reply
    assert "- [box_id=38] 神铸石：余量 41 / 80，第 12/30 箱，清箱 6,150 钻（单抽 150 / 满箱 12,000）" in reply
    assert "- [box_id=41] 星辰核心：余量 30 / 80，第 5/20 箱，清箱 9,000 钻（单抽 300 / 满箱 24,000）" in reply
    assert "box_id" in sent[-1] and "10 分钟" in sent[-1]
    assert flow._sessions
    # 回复「返回」回到业务菜单
    assert flow.handle("测试群", [make_msg(4, "返回")])
    assert "业务菜单" in sent[-1]
    assert flow._sessions

    # 未找到活动等错误直接回报错误原因并回到业务菜单
    cli_err = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(1, {"ok": False, "error": "当前活动列表中未找到钻石夺宝活动 (ActivityType_Ichiban=33)"}, "", ""),
    ])
    flow_err, sent_err, _ = _make_example_flow(cli_err, tmp_path)
    assert flow_err.handle("测试群", [make_msg(10, "游戏服务"), make_msg(11, "13800138000"), make_msg(12, "获取夺宝数据")])
    assert "未找到钻石夺宝活动" in sent_err[-2]
    assert "业务菜单" in sent_err[-1]
    assert flow_err._sessions

    # 同一会话内连续执行 3（清理每日任务）再执行 4（获取夺宝数据），最后选 5 结束
    cli_chain = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {
            "ok": True, "nickName": "连招小号", "succeededCount": 1, "skippedCount": 0, "failedCount": 0,
            "steps": [{"RequestMsgId": 10443, "Operation": "HangUpReceive", "Code": 0, "Skipped": False}],
        }, "", ""),
        EnforceCliResult(0, {
            "ok": True, "nickName": "连招小号",
            "boxes": [{"code": 0, "boxId": 38, "itemName": "神铸石", "normalProgress": "10 / 80", "serverId": 1, "serverBoxNum": 10, "remainingDiamondCost": 1500, "singleDrawDiamondCost": 150, "fullBoxDiamondCost": 12000}],
        }, "", ""),
    ])
    flow_chain, sent_chain, _ = _make_example_flow(cli_chain, tmp_path)
    assert flow_chain.handle("测试群", [make_msg(30, "游戏服务"), make_msg(31, "13800138000")])
    assert flow_chain.handle("测试群", [make_msg(32, "3")])
    assert "每日任务执行完成" in sent_chain[-2] and "业务菜单" in sent_chain[-1]
    assert flow_chain.handle("测试群", [make_msg(33, "4")])
    assert "神铸石" in sent_chain[-2] and "box_id" in sent_chain[-1]
    assert flow_chain.handle("测试群", [make_msg(34, "返回")])
    assert "业务菜单" in sent_chain[-1]
    assert flow_chain.handle("测试群", [make_msg(35, "5")])
    assert "已结束本次会话" in sent_chain[-1]
    assert not flow_chain._sessions

    # Token 失效提示重新手机验证
    cli_reauth = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(2, {"ok": False, "requiresPhoneReauth": True}, "", ""),
    ])
    flow_reauth, sent_reauth, _ = _make_example_flow(cli_reauth, tmp_path)
    assert flow_reauth.handle("测试群", [make_msg(20, "游戏服务"), make_msg(21, "13800138000"), make_msg(22, "4")])
    assert "凭证已失效" in sent_reauth[-1]
    assert not flow_reauth._sessions


def test_ichiban_watch_polls_notifies_on_change_and_ends_after_10_minutes(tmp_path):
    now = [0.0]
    delays: list[float] = []

    def fake_sleep(cancel_event: Event, sec: float) -> bool:
        delays.append(sec)
        now[0] += sec
        return cancel_event.is_set()

    box38_init = {
        "code": 0, "boxId": 38, "itemName": "神铸石", "serverId": 12, "serverBoxNum": 30,
        "singleDrawDiamondCost": 150, "remainingDiamondCost": 6150, "fullBoxDiamondCost": 12000,
        "normalLeftCount": 41, "normalMaxCount": 80, "normalProgress": "41 / 80", "lastRewardLeft": 1,
    }
    box41_init = {
        "code": 0, "boxId": 41, "itemName": "星辰核心", "serverId": 5, "serverBoxNum": 20,
        "singleDrawDiamondCost": 300, "remainingDiamondCost": 9000, "fullBoxDiamondCost": 24000,
        "normalLeftCount": 30, "normalMaxCount": 80, "normalProgress": "30 / 80", "lastRewardLeft": 1,
    }
    box38_changed = {
        **box38_init,
        "normalLeftCount": 39,
        "normalProgress": "39 / 80",
        "remainingDiamondCost": 5850,
    }

    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "nickName": "夺宝小号", "boxes": [box38_init, box41_init]}, "", ""),
        # 轮询 1：无变化
        EnforceCliResult(0, {"ok": True, "nickName": "夺宝小号", "boxes": [box38_init, box41_init]}, "", ""),
        # 轮询 2：box 38 余量 41 -> 39
        EnforceCliResult(0, {"ok": True, "nickName": "夺宝小号", "boxes": [box38_changed, box41_init]}, "", ""),
    ])
    # 持续 9s、每次轮询 2~4s，确保跑完 2 次轮询后自然到期
    flow, sent, _ = _make_example_flow(
        cli,
        tmp_path,
        watch_duration_seconds=9.0,
        watch_poll_range=(3.5, 3.5),
        watch_clock=lambda: now[0],
        watch_sleep=fake_sleep,
    )
    assert flow.handle("测试群", [make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "4")])
    assert flow.handle("测试群", [make_msg(4, "38， 41")])
    assert "已开启夺宝监听（box_id：38,41）" in sent[-1]
    assert not flow._sessions
    pending = next(iter(flow._pending_commands.values()))
    pending.future.result(timeout=2)

    assert flow.poll("测试群", "room@chatroom", allowed=True) is True
    assert not flow._pending_commands
    assert cli.calls.count(["ichiban-info", "--account", "13800138000", "--http", "--box-ids", "38,41"]) == 2
    assert any("夺宝奖池变化提醒" in msg and "余量 41 -> 39 / 80" in msg and "5,850" in msg for msg in sent)
    assert "夺宝监听已满 10 分钟（box_id：38,41），监听已结束。" in sent[-1]
    assert all(2.0 <= d <= 4.0 or d <= 3.5 for d in delays)


def test_ichiban_watch_can_be_cancelled_by_user(tmp_path):
    entered_wait = Event()

    def blocking_sleep(cancel_event: Event, sec: float) -> bool:
        entered_wait.set()
        return cancel_event.wait(timeout=5.0)

    box38 = {
        "code": 0, "boxId": 38, "itemName": "神铸石", "serverId": 12, "serverBoxNum": 30,
        "singleDrawDiamondCost": 150, "remainingDiamondCost": 6150, "fullBoxDiamondCost": 12000,
        "normalLeftCount": 41, "normalMaxCount": 80, "normalProgress": "41 / 80", "lastRewardLeft": 1,
    }
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "nickName": "夺宝小号", "boxes": [box38]}, "", ""),
    ])
    flow, sent, _ = _make_example_flow(
        cli,
        tmp_path,
        watch_duration_seconds=600.0,
        watch_poll_range=(2.0, 4.0),
        watch_sleep=blocking_sleep,
    )
    assert flow.handle("测试群", [make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "4")])
    assert flow.handle("测试群", [make_msg(4, "38")])
    pending = next(iter(flow._pending_commands.values()))
    assert entered_wait.wait(timeout=2)

    assert flow.handle("测试群", [make_msg(5, "取消监听")]) is True
    assert sent[-1] == "@甲 已取消夺宝监听。"
    assert not flow._pending_commands
    assert pending.future.result(timeout=2) == ""
    assert flow.poll("测试群", "room@chatroom", allowed=True) is False


def test_ichiban_watch_wakes_wait_for_outbound_immediately(tmp_path):
    release_poll = Event()
    finish_watch = Event()
    polls = [0]

    def gated_sleep(cancel_event: Event, sec: float) -> bool:
        if polls[0] == 0:
            release_poll.wait(timeout=2.0)
            polls[0] += 1
            return cancel_event.is_set()
        finish_watch.wait(timeout=2.0)
        return True

    box38_init = {
        "code": 0, "boxId": 38, "itemName": "神铸石", "serverId": 12, "serverBoxNum": 30,
        "singleDrawDiamondCost": 150, "remainingDiamondCost": 6150, "fullBoxDiamondCost": 12000,
        "normalLeftCount": 41, "normalMaxCount": 80, "normalProgress": "41 / 80", "lastRewardLeft": 1,
    }
    box38_changed = {**box38_init, "normalLeftCount": 40, "normalProgress": "40 / 80", "remainingDiamondCost": 6000}
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "nickName": "秒推小号", "boxes": [box38_init]}, "", ""),
        EnforceCliResult(0, {"ok": True, "nickName": "秒推小号", "boxes": [box38_changed]}, "", ""),
    ])
    flow, sent, _ = _make_example_flow(
        cli,
        tmp_path,
        watch_duration_seconds=600.0,
        watch_poll_range=(2.0, 4.0),
        watch_sleep=gated_sleep,
    )
    assert flow.handle("测试群", [make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "4")])
    assert flow.handle("测试群", [make_msg(4, "38")])

    from time import monotonic as _mono
    release_poll.set()
    t0 = _mono()
    assert flow.wait_for_outbound(timeout=5.0) is True
    assert _mono() - t0 < 1.0
    assert flow.poll_all(lambda chat: chat == "测试群") is True
    assert "余量 41 -> 40 / 80" in sent[-1]
    finish_watch.set()
    flow._pending_commands[next(iter(flow._pending_commands))].future.result(timeout=2)


def test_ichiban_watch_rejects_unknown_box_id_and_allows_retry(tmp_path):
    entered_wait = Event()

    def blocking_sleep(cancel_event: Event, sec: float) -> bool:
        entered_wait.set()
        return cancel_event.wait(timeout=5.0)

    box38 = {
        "code": 0, "boxId": 38, "itemName": "神铸石", "serverId": 12, "serverBoxNum": 30,
        "singleDrawDiamondCost": 150, "remainingDiamondCost": 6150, "fullBoxDiamondCost": 12000,
        "normalLeftCount": 41, "normalMaxCount": 80, "normalProgress": "41 / 80", "lastRewardLeft": 1,
    }
    box41 = {
        "code": 0, "boxId": 41, "itemName": "星辰核心", "serverId": 5, "serverBoxNum": 20,
        "singleDrawDiamondCost": 300, "remainingDiamondCost": 9000, "fullBoxDiamondCost": 24000,
        "normalLeftCount": 30, "normalMaxCount": 80, "normalProgress": "30 / 80", "lastRewardLeft": 1,
    }
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "nickName": "夺宝小号", "boxes": [box38, box41]}, "", ""),
    ])
    flow, sent, _ = _make_example_flow(
        cli,
        tmp_path,
        watch_duration_seconds=600.0,
        watch_poll_range=(2.0, 4.0),
        watch_sleep=blocking_sleep,
    )
    assert flow.handle("测试群", [make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "4")])
    # 误输入菜单序号 4（不在当前奖池列表 38,41 中），应拒绝开启监听并停留在输入页
    assert flow.handle("测试群", [make_msg(4, "4")])
    assert "未找到 box_id：4" in sent[-2]
    assert "38,41" in sent[-2]
    assert not flow._pending_commands
    assert flow._sessions

    # 重新输入有效 box_id 38，正常开启监听
    assert flow.handle("测试群", [make_msg(5, "38")])
    assert "已开启夺宝监听（box_id：38）" in sent[-1]
    assert entered_wait.wait(timeout=2)
    flow.shutdown()


@pytest.mark.parametrize(("selection", "runs_args"), [("69 2", ["--runs", "2"]), ("69", [])])
def test_game_menu_farms_only_a_six_minute_chapter_and_reports_result(tmp_path, selection, runs_args):
    cli = FakeCli([
        EnforceCliResult(0, {"loggedIn": True}, "", ""),
        EnforceCliResult(0, {"chapters": [{"id": 69}, {"id": 129}]}, "", ""),
        EnforceCliResult(0, {"chapters": [{"id": 69}, {"id": 129}]}, "", ""),
        EnforceCliResult(0, {
            "ok": True, "completedRuns": 2, "plannedRuns": 2, "remainingVitality": 3, "maxVitality": 50,
        }, "", ""),
    ])
    flow, sent, _ = _make_example_flow(cli, tmp_path)
    assert flow.handle("测试群", [
        make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "2"),
    ])
    assert "不填次数" in sent[-1] and "清空体力" in sent[-1]
    assert flow.handle("测试群", [make_msg(4, "69 0")])
    assert "正整数" in sent[-1]
    assert flow.handle("测试群", [make_msg(5, "70")])
    assert any("6 分钟关卡" in reply for reply in sent[-2:])
    assert not any(call[0] == "batch-combat" for call in cli.calls)
    assert flow.handle("测试群", [make_msg(6, selection)])
    assert "开始刷图" in sent[-1]
    assert sent[-1].startswith("@甲 角色「角色弓手」")
    next(iter(flow._pending_commands.values())).future.result(timeout=2)
    assert not flow.poll("别的群", "other@chatroom", allowed=True)
    assert flow.handle("测试群", [make_msg(7, "游戏服务")])
    assert "任务还未结束" in sent[-1]
    assert flow.poll("测试群", "room@chatroom", allowed=True)
    assert not flow.poll("测试群", "room@chatroom", allowed=True)
    assert cli.calls[-1] == [
        "batch-combat", "--account", "13800138000", "--http", "--chapter", "69", *runs_args,
    ]
    assert "完成 2/2 次" in sent[-1]
    assert "剩余体力 3/50" in sent[-1]
    assert sent[-1].startswith("@甲 角色「角色弓手」")


def test_game_profile_fetch_error_reports_unavailable_and_opens_business_menu(tmp_path):
    cli = FakeCli([
        EnforceCliResult(2, {"found": False, "loggedIn": False, "requiresPhoneVerification": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "code": 0}, "", ""),
        EnforceCliResult(0, {"ok": True, "state": "LoggedIn", "requiresRealName": False}, "", ""),
    ], game_response=EnforceCliResult(-1, {"ok": False, "error": "raw error"}, "", ""))
    flow, sent, _ = _make_example_flow(cli, tmp_path)
    assert flow.handle("测试群", [
        make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "123456"),
    ])
    assert "暂未获取到游戏角色信息" in sent[-2]
    assert "raw error" not in sent[-2]
    assert "业务菜单" in sent[-1]


def test_game_profile_reauth_ends_session_before_opening_business_menu(tmp_path):
    cli = FakeCli([
        EnforceCliResult(2, {"found": False, "loggedIn": False, "requiresPhoneVerification": True}, "", ""),
        EnforceCliResult(0, {"ok": True, "code": 0}, "", ""),
        EnforceCliResult(0, {"ok": True, "state": "LoggedIn", "requiresRealName": False}, "", ""),
    ], game_response=EnforceCliResult(1, {"ok": False, "requiresPhoneReauth": True}, "", ""))
    flow, sent, _ = _make_example_flow(cli, tmp_path)
    assert flow.handle("测试群", [
        make_msg(1, "游戏服务"), make_msg(2, "13800138000"), make_msg(3, "123456"),
    ])
    assert "凭证已失效" in sent[-1]
    assert not flow._sessions


def test_guild_report_error_and_empty_responses_give_clear_error_reply(tmp_path):
    cases = [
        (
            EnforceCliResult(1, {"ok": False, "code": 455, "error": "GuildNotJoined"}, "", ""),
            "尚未加入公会",
            True,
        ),
        (
            EnforceCliResult(2, {"ok": False, "requiresPhoneReauth": True}, "", ""),
            "凭证已失效",
            False,
        ),
        (
            EnforceCliResult(0, {"ok": True, "guildName": "", "members": [], "bossScores": []}, "", ""),
            "未获取到工会魔物信息",
            True,
        ),
        (
            EnforceCliResult(-1, {"ok": False, "error": "账号服务请求超时"}, "", ""),
            "账号服务请求超时",
            True,
        ),
    ]
    for idx, (cli_res, expected_substr, stays_in_menu) in enumerate(cases):
        cli = FakeCli([
            EnforceCliResult(
                0,
                {
                    "found": True,
                    "loggedIn": True,
                    "requiresPhoneVerification": False,
                    "session": {"Account": {"NickName": "阿弓", "Uid": "u_1"}},
                },
                "",
                "",
            ),
            cli_res,
        ])
        flow, sent, sent_files = _make_example_flow(cli, tmp_path / f"case_{idx}")
        assert flow.handle("测试群", [make_msg(1, "游戏服务")]) is True
        assert flow.handle("测试群", [make_msg(2, "13800138000")]) is True
        assert flow.handle("测试群", [make_msg(3, "1")]) is True
        if stays_in_menu:
            assert expected_substr in sent[-2]
            assert "业务菜单" in sent[-1]
            assert flow._sessions
        else:
            assert expected_substr in sent[-1]
            assert not flow._sessions
        assert not sent_files
