"""EnforceCli 账号登录服务封装与菜单命令处理器（直连 --http，不泄露 AccessToken）。"""

from __future__ import annotations

import json
import logging
import os
import random
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Callable

from src.bot.guild_excel import GuildExcelError, _OUTBOX, write_guild_report_to_workbook
from src.bot.menu_flow import CommandResult, MenuContext, MenuHandlerRegistry

_LOG = logging.getLogger(__name__)

ENFORCE_CLI_DLL_ENV = "ENFORCE_CLI_DLL"
DOTNET_BIN_ENV = "DOTNET_BIN"


@dataclass(frozen=True)
class EnforceCliResult:
    returncode: int
    payload: dict[str, Any]
    raw_stdout: str
    raw_stderr: str


class EnforceCliClient:
    """无交互调用 EnforceCli（纯 JSON stdout），账号网络命令固定使用 --http。"""

    def __init__(
        self,
        dll_path: Path | str | None = None,
        dotnet_bin: str | None = None,
        timeout: float = 30.0,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self._explicit_dll_path: Path | None = (
            Path(dll_path).expanduser() if dll_path is not None and str(dll_path).strip() else None
        )
        self._explicit_dotnet_bin: str | None = (
            dotnet_bin.strip() if dotnet_bin is not None and dotnet_bin.strip() else None
        )
        self.timeout = timeout
        self._runner = runner or subprocess.run
        self._account_lock = Lock()
        self._farming_accounts: set[str] = set()

    @property
    def dll_path(self) -> Path | None:
        if self._explicit_dll_path is not None:
            return self._explicit_dll_path
        env_dll = os.environ.get(ENFORCE_CLI_DLL_ENV, "").strip()
        return Path(env_dll).expanduser() if env_dll else None

    @property
    def dotnet_bin(self) -> str:
        if self._explicit_dotnet_bin is not None:
            return self._explicit_dotnet_bin
        return os.environ.get(DOTNET_BIN_ENV, "").strip() or "dotnet"

    def run(self, args: list[str], *, long_running: bool = False) -> EnforceCliResult:
        dll_path = self.dll_path
        if dll_path is None:
            return EnforceCliResult(
                returncode=-1,
                payload={"ok": False, "error": f"未配置环境变量 {ENFORCE_CLI_DLL_ENV}"},
                raw_stdout="",
                raw_stderr="",
            )
        if not dll_path.exists():
            return EnforceCliResult(
                returncode=-1,
                payload={"ok": False, "error": f"EnforceCli 未找到: {dll_path}"},
                raw_stdout="",
                raw_stderr="",
            )
        cmd = [self.dotnet_bin, str(dll_path), *args]
        try:
            proc = self._runner(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=None if long_running else self.timeout,
            )
        except subprocess.TimeoutExpired:
            _LOG.warning("[EnforceCli] 执行超时: %s", args[:2])
            return EnforceCliResult(
                returncode=-1,
                payload={"ok": False, "error": "账号服务请求超时"},
                raw_stdout="",
                raw_stderr="",
            )
        except OSError as exc:
            _LOG.warning("[EnforceCli] 启动失败: %s", exc)
            return EnforceCliResult(
                returncode=-1,
                payload={"ok": False, "error": f"无法启动 dotnet/EnforceCli: {exc}"},
                raw_stdout="",
                raw_stderr="",
            )

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        payload: dict[str, Any]
        try:
            parsed = json.loads(stdout) if stdout.strip() else {}
            payload = parsed if isinstance(parsed, dict) else {"raw": parsed}
        except ValueError:
            payload = {"ok": False, "error": stderr.strip() or "CLI 输出不是合法 JSON"}
        return EnforceCliResult(
            returncode=int(proc.returncode),
            payload=payload,
            raw_stdout=stdout,
            raw_stderr=stderr,
        )

    def _run_account(self, account: str, args: list[str]) -> EnforceCliResult:
        with self._account_lock:
            if account in self._farming_accounts:
                return EnforceCliResult(1, {
                    "ok": False, "errorCode": "ACCOUNT_BUSY", "error": "这个游戏账号正在刷图",
                }, "", "")
            return self.run(args)

    def status(self, phone: str) -> EnforceCliResult:
        return self._run_account(phone, ["status", "--phone", phone])

    def login_token(self, account: str) -> EnforceCliResult:
        return self._run_account(account, ["login-token", "--account", account, "--http"])

    def send_sms(self, phone: str) -> EnforceCliResult:
        return self._run_account(phone, ["send-sms", "--phone", phone, "--http"])

    def login_phone(self, phone: str, captcha: str) -> EnforceCliResult:
        return self._run_account(phone, ["login-phone", "--phone", phone, "--captcha", captcha, "--http"])

    def game_login(self, account: str) -> EnforceCliResult:
        return self._run_account(account, ["game-login", "--account", account, "--http"])

    def guild_report(self, account: str) -> EnforceCliResult:
        return self._run_account(account, ["guild-report", "--account", account, "--http"])

    def daily_mission(self, account: str) -> EnforceCliResult:
        return self._run_account(account, ["daily-mission", "--account", account, "--http"])

    def ichiban_info(self, account: str) -> EnforceCliResult:
        return self._run_account(account, ["ichiban-info", "--account", account, "--http"])

    def battle_chapters(self) -> EnforceCliResult:
        return self.run(["battle-chapters"])

    def batch_combat(self, account: str, chapter: int, runs: int | None) -> EnforceCliResult:
        with self._account_lock:
            if account in self._farming_accounts:
                return EnforceCliResult(1, {"ok": False, "errorCode": "ACCOUNT_BUSY"}, "", "")
            cached = self.run(["status", "--account", account])
            if cached.returncode != 0:
                return cached
            session = cached.payload.get("session")
            token = _session_token(session)
            if not token:
                return EnforceCliResult(2, {"requiresPhoneReauth": True}, "", "")
            self._farming_accounts.add(account)

        args = ["batch-combat", "--account", account, "--http", "--chapter", str(chapter)]
        if runs is not None:
            args.extend(["--runs", str(runs)])
        try:
            # The CLI can invalidate a token by rewriting its entire session file.
            # Give each long-running process a private copy of just its account.
            with TemporaryDirectory(prefix="enforce-combat-") as folder:
                isolated = Path(folder) / "session.json"
                isolated.write_text(json.dumps(session), encoding="utf-8")
                result = self.run([*args, "--session", str(isolated)], long_running=True)
            if result.payload.get("requiresPhoneReauth") is True:
                with self._account_lock:
                    current = self.run(["status", "--account", account])
                    if _session_token(current.payload.get("session")) == token:
                        self.run(["invalidate-token", "--account", account])
            return result
        finally:
            with self._account_lock:
                self._farming_accounts.remove(account)


def _session_token(session: Any) -> str:
    account = session.get("Account") if isinstance(session, dict) else None
    token = account.get("AccessToken") if isinstance(account, dict) else None
    return token if isinstance(token, str) else ""


def _safe_account_info(payload: dict[str, Any]) -> tuple[str, str]:
    acct = payload.get("account")
    if not isinstance(acct, dict):
        session = payload.get("session")
        if isinstance(session, dict):
            acct = session.get("Account")
    if not isinstance(acct, dict):
        return ("", "")
    nick = str(acct.get("NickName") or acct.get("nickName") or "").strip()
    uid = str(acct.get("Uid") or acct.get("uid") or "").strip()
    return (nick, uid)


def _farm_result(result: EnforceCliResult, chapter: int) -> str:
    payload = result.payload
    if payload.get("errorCode") == "ACCOUNT_BUSY":
        return "这个游戏账号正在刷图，请等待当前任务结束。"
    if result.returncode == 2 or payload.get("requiresPhoneReauth") is True:
        return "游戏登录凭证已失效，请重新发送「游戏服务」进行手机验证码登录。"
    if result.returncode == 0 and payload.get("ok") is True:
        reply = f"关卡 {chapter} 刷图完成。"
    elif result.returncode == 3 or payload.get("code") == 132:
        reply = f"关卡 {chapter} 体力不足，每次需要 5 点。"
    else:
        reply = f"关卡 {chapter} 刷图中断。"

    completed, planned = payload.get("completedRuns"), payload.get("plannedRuns")
    if type(completed) is int and type(planned) is int and planned > 0:
        reply += f"\n完成 {completed}/{planned} 次。"
    remaining = payload.get("remainingVitality", payload.get("startVitality"))
    maximum = payload.get("maxVitality")
    if type(remaining) is int and type(maximum) is int:
        reply += f"\n剩余体力 {remaining}/{maximum}。"
    return reply


_DAILY_MISSION_STEP_LABELS = {
    "HangUpReceive": "领取挂机收益",
    "HangUpQuick": "快速游猎",
    "GuildSearch(joinable)": "查询可加入公会",
    "GuildSearch(all)": "查询全部公会",
}

_DAILY_MISSION_SKIP_REASONS = {
    "no_hangup_rewards": "无可领挂机奖励",
    "quick_hunt_ticket_not_enough": "快速游猎券不足",
}


def _format_daily_mission_result(result: EnforceCliResult, role_name: str = "") -> tuple[str, str]:
    payload = result.payload
    if payload.get("errorCode") == "ACCOUNT_BUSY":
        return ("error", "这个游戏账号正在刷图，请等待当前任务结束。")
    if result.returncode == 2 or payload.get("requiresPhoneReauth") is True:
        return (
            "need_reauth",
            "清理每日任务失败：账号登录凭证已失效，请重新发送「游戏服务」进行手机验证码登录。",
        )

    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps:
        if result.returncode == 0 and payload.get("ok") is True:
            name = " ".join(str(payload.get("nickName") or role_name or "").split())
            role = f"角色「{name}」" if name else "当前账号"
            return ("ok", f"{role} 每日任务执行完成。")
        err = payload.get("error") or f"错误码 {payload.get('code', result.returncode)}"
        return ("error", f"清理每日任务失败：{err}。")

    step_lines: list[str] = []
    succeeded = 0
    skipped = 0
    failed = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        op = str(step.get("Operation") or step.get("operation") or "").strip()
        label = _DAILY_MISSION_STEP_LABELS.get(op, op or "未知步骤")
        is_skipped = bool(step.get("Skipped") if "Skipped" in step else step.get("skipped", False))
        code = step.get("Code") if "Code" in step else step.get("code", 0)
        skip_reason = str(step.get("SkipReason") or step.get("skipReason") or "").strip()
        detail = str(step.get("Detail") or step.get("detail") or "").strip()

        if is_skipped:
            skipped += 1
            reason_text = _DAILY_MISSION_SKIP_REASONS.get(skip_reason, skip_reason)
            suffix = f"（{reason_text}）" if reason_text else ""
            step_lines.append(f"- {label}：已跳过{suffix}")
        elif code == 0:
            succeeded += 1
            suffix = f"（{detail}）" if detail else ""
            step_lines.append(f"- {label}：成功{suffix}")
        else:
            failed += 1
            detail_part = f"，{detail}" if detail else ""
            step_lines.append(f"- {label}：失败（错误码 {code}{detail_part}）")

    if type(payload.get("succeededCount")) is int:
        succeeded = payload["succeededCount"]
    if type(payload.get("skippedCount")) is int:
        skipped = payload["skippedCount"]
    if type(payload.get("failedCount")) is int:
        failed = payload["failedCount"]

    name = " ".join(str(payload.get("nickName") or role_name or "").split())
    role = f"角色「{name}」" if name else "当前账号"
    ok = result.returncode == 0 and payload.get("ok") is True and failed == 0
    header = (
        f"{role} 每日任务执行完成（成功 {succeeded} / 跳过 {skipped} / 失败 {failed}）："
        if ok
        else f"{role} 每日任务部分失败（成功 {succeeded} / 跳过 {skipped} / 失败 {failed}）："
    )
    lines = [header, *step_lines]
    ticket_before = payload.get("quickHuntTicketBefore")
    ticket_after = payload.get("quickHuntTicketAfter")
    if type(ticket_before) is int and type(ticket_after) is int:
        lines.append(f"快速游猎券：{ticket_before} -> {ticket_after}")
    return ("ok" if ok else "error", "\n".join(lines))


def _format_ichiban_info_result(result: EnforceCliResult, role_name: str = "") -> tuple[str, str]:
    payload = result.payload
    if payload.get("errorCode") == "ACCOUNT_BUSY":
        return ("error", "这个游戏账号正在刷图，请等待当前任务结束。")
    if result.returncode == 2 or payload.get("requiresPhoneReauth") is True:
        return (
            "need_reauth",
            "获取夺宝数据失败：账号登录凭证已失效，请重新发送「游戏服务」进行手机验证码登录。",
        )

    boxes = payload.get("boxes")
    if not isinstance(boxes, list) or not boxes:
        err = payload.get("error") or f"错误码 {payload.get('code', result.returncode)}"
        return ("error", f"获取夺宝数据失败：{err}。")

    box_lines: list[str] = []
    failed = 0
    for entry in boxes:
        if not isinstance(entry, dict):
            continue
        box_id = entry.get("boxId")
        item_name = str(entry.get("itemName") or "").strip() or (f"奖池 {box_id}" if box_id is not None else "未知奖池")
        label = f"{item_name}（奖池 {box_id}）" if box_id is not None and item_name != f"奖池 {box_id}" else item_name
        code = entry.get("code", 0)
        if code != 0:
            failed += 1
            box_lines.append(f"- {label}：查询失败（错误码 {code}）")
            continue

        progress = str(entry.get("normalProgress") or "").strip()
        if not progress:
            left = entry.get("normalLeftCount")
            maximum = entry.get("normalMaxCount")
            if type(left) is int and type(maximum) is int:
                progress = f"{left} / {maximum}"
        parts: list[str] = []
        if progress:
            parts.append(f"余量 {progress}")
        server_id = entry.get("serverId")
        server_box_num = entry.get("serverBoxNum")
        if type(server_id) is int and type(server_box_num) is int and server_box_num > 0:
            parts.append(f"第 {server_id}/{server_box_num} 箱")
        elif type(server_box_num) is int and server_box_num > 0:
            parts.append(f"总箱数 {server_box_num}")

        remaining = entry.get("remainingDiamondCost")
        single = entry.get("singleDrawDiamondCost")
        full = entry.get("fullBoxDiamondCost")
        if type(remaining) is int:
            cost_detail: list[str] = []
            if type(single) is int:
                cost_detail.append(f"单抽 {single:,}")
            if type(full) is int:
                cost_detail.append(f"满箱 {full:,}")
            suffix = f"（{' / '.join(cost_detail)}）" if cost_detail else ""
            parts.append(f"清箱 {remaining:,} 钻{suffix}")

        summary = "，".join(parts) if parts else "查询成功"
        box_lines.append(f"- {label}：{summary}")

    name = " ".join(str(payload.get("nickName") or role_name or "").split())
    role = f"角色「{name}」" if name else "当前账号"
    ok = result.returncode == 0 and payload.get("ok") is True and failed == 0
    header = (
        f"{role} 钻石夺宝实时数据（共 {len(box_lines)} 个奖池）："
        if ok
        else f"{role} 钻石夺宝实时数据（部分奖池查询失败）："
    )
    return ("ok" if ok else "error", "\n".join([header, *box_lines]))


def _resolve_excel_delivery_policy(group_config, origin_chat: str) -> tuple[int, str, str]:
    if group_config is None or not origin_chat:
        return 1, origin_chat, ""
    raw_min = group_config.get(origin_chat, "guild_excel_min_sheets", 1)
    min_sheets = raw_min if isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min >= 1 else 1
    raw_target = group_config.get(origin_chat, "guild_excel_target_chat", "")
    target_chat = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else origin_chat

    target_message = ""
    raw_parts = group_config.get(origin_chat, "guild_excel_target_message_parts", None)
    if isinstance(raw_parts, list) and raw_parts:
        groups = [
            [item.strip() for item in group if isinstance(item, str) and item.strip()]
            for group in raw_parts
            if isinstance(group, list)
        ]
        groups = [g for g in groups if g]
        if groups:
            target_message = "".join(random.choice(options) for options in groups)
    if not target_message:
        raw_msg = group_config.get(origin_chat, "guild_excel_target_message", "")
        target_message = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else ""
    return min_sheets, target_chat, target_message


def register_account_handlers(
    registry: MenuHandlerRegistry,
    client: EnforceCliClient | None = None,
    *,
    outbox: Path | str | None = None,
    group_config=None,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """向菜单注册表登记账号登录相关的 Python 命令。"""
    cli = client or EnforceCliClient()
    excel_outbox = Path(outbox) if outbox is not None else _OUTBOX

    def _build_logged_in_result(
        phone: str,
        nick: str,
        uid: str,
        game: EnforceCliResult,
        *,
        cached: bool = False,
    ) -> CommandResult:
        display = f"{nick}（{phone}）" if nick else phone
        status = "登录成功（本地凭证有效）。" if cached else "登录成功！"
        profile = game.payload.get("gameSession")
        role_name = ""
        if game.returncode == 0 and game.payload.get("ok") is True and isinstance(profile, dict) and profile:
            role_name = " ".join(str(profile.get("NickName") or "").split())
            power = profile.get("BattlePower")
            battle_power = f"{power:,}" if type(power) is int else "未知"
            details = (
                f"角色昵称：{role_name or '未知'}\n"
                f"等级：{profile.get('Level', '未知')}\n"
                f"公会：{profile.get('GuildName') or '无'}\n"
                f"战力：{battle_power}\n"
                f"体力：{profile.get('Vitality', '未知')}/{profile.get('MaxVitality', '未知')}"
            )
        else:
            details = "暂未获取到游戏角色信息。"
        return CommandResult(
            outcome="logged_in",
            reply=f"账号 {display} {status}\n{details}",
            data={
                "uid": uid,
                "nick_name": nick,
                "display_name": nick or role_name or phone,
                "role_name": role_name,
            },
        )

    def finish_login(phone: str, payload: dict[str, Any], *, cached: bool = False) -> CommandResult:
        game = cli.game_login(phone)
        if game.returncode == 2 or game.payload.get("requiresPhoneReauth") is True:
            return CommandResult(
                outcome="need_reauth",
                reply="游戏登录凭证已失效，请重新发送「游戏服务」进行手机验证码登录。",
            )
        nick, uid = _safe_account_info(payload)
        return _build_logged_in_result(phone, nick, uid, game, cached=cached)

    def check_status(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="缺少手机号，本次会话已结束。")
        res = cli.status(phone)
        payload = res.payload
        if res.returncode == 0 and payload.get("loggedIn") is True and not payload.get("requiresPhoneVerification"):
            nick, uid = _safe_account_info(payload)
            return CommandResult(
                outcome="has_token",
                data={"cached_nick_name": nick, "cached_uid": uid},
            )
        if res.returncode == 2 or payload.get("requiresPhoneVerification") or payload.get("loggedIn") is False:
            return CommandResult(outcome="need_sms")
        err = payload.get("error") or f"退出码 {res.returncode}"
        return CommandResult(outcome="error", reply=f"检查账号状态失败：{err}，本次会话已结束。")

    def login_token(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="缺少手机号，本次会话已结束。")
        # 与 EnforceCli 一站式 login 对齐：命中本地缓存时跳过账号服 login-token，
        # 直接走游戏登录 10101；仅鉴权失效（requiresPhoneReauth / 退出码 2）才回退短信登录，
        # 网络或维护等非鉴权错误保留本地凭证并直接报错，不触发发短信。
        game = cli.game_login(phone)
        payload = game.payload
        if payload.get("errorCode") == "ACCOUNT_BUSY":
            return CommandResult(
                outcome="error",
                reply="这个游戏账号正在刷图，请等待当前任务结束。",
            )
        if game.returncode == 2 or payload.get("requiresPhoneReauth") is True:
            return CommandResult(outcome="need_sms")
        if game.returncode != 0 or payload.get("ok") is not True:
            code = payload.get("code")
            detail = f"（错误码 {code}）" if type(code) is int and code != 0 else ""
            return CommandResult(
                outcome="error",
                reply=f"账号续登失败{detail}，已保留本地凭证，请稍后再试。",
            )
        cached_nick = str(ctx.state.get("cached_nick_name", "")).strip()
        cached_uid = str(ctx.state.get("cached_uid", "")).strip()
        return _build_logged_in_result(phone, cached_nick, cached_uid, game, cached=True)

    def send_sms(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        res = cli.send_sms(phone)
        payload = res.payload
        if res.returncode == 0 and payload.get("ok") is True:
            return CommandResult(outcome="sent")
        if payload.get("code") == 20021:
            return CommandResult(
                outcome="rate_limited",
                reply="短信验证码发送次数已达上限，请稍后再试，本次会话已结束。",
            )
        err = payload.get("error") or f"错误码 {payload.get('code', res.returncode)}"
        return CommandResult(outcome="error", reply=f"短信验证码发送失败：{err}，本次会话已结束。")

    def login_phone(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        captcha = str(ctx.state.get("captcha", "")).strip()
        res = cli.login_phone(phone, captcha)
        payload = res.payload
        if res.returncode == 0 and payload.get("ok") is True:
            if payload.get("requiresRealName") is True or payload.get("state") == "NeedRealName":
                return CommandResult(
                    outcome="need_realname",
                    reply=f"账号 {phone} 尚未完成实名认证，当前暂不提供实名认证服务，本次会话已结束。",
                )
            return finish_login(phone, payload)
        if payload.get("code") == 20022:
            return CommandResult(
                outcome="captcha_invalid",
                reply="短信验证码无效或已过期，请核对后重新输入。",
            )
        if payload.get("code") == 20021:
            return CommandResult(
                outcome="rate_limited",
                reply="验证码尝试次数超限，请稍后再试，本次会话已结束。",
            )
        err = payload.get("error") or f"错误码 {payload.get('code', res.returncode)}"
        return CommandResult(outcome="error", reply=f"登录失败：{err}，本次会话已结束。")

    def farm_stage(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="缺少已登录账号，请重新发送「游戏服务」。")
        values = str(ctx.state.get("farm_request", "")).split()
        if not 1 <= len(values) <= 2 or any(
            not value.isascii() or not value.isdecimal() or len(value) > 10 for value in values
        ):
            return CommandResult(outcome="retry", reply="请用空格分隔关卡编号和次数，两项都须为正整数。")
        numbers = [int(value) for value in values]
        if any(not 0 < number <= 2_147_483_647 for number in numbers):
            return CommandResult(outcome="retry", reply="请输入有效的正整数关卡编号和次数。")
        chapter = numbers[0]
        runs = numbers[1] if len(numbers) == 2 else None

        catalog = cli.battle_chapters()
        chapters = catalog.payload.get("chapters")
        if catalog.returncode != 0 or not isinstance(chapters, list) or not chapters:
            return CommandResult(outcome="error", reply="暂时无法读取 6 分钟关卡列表，请稍后再试。")
        if not any(isinstance(entry, dict) and entry.get("id") == chapter for entry in chapters):
            return CommandResult(outcome="retry", reply=f"关卡 {chapter} 不在 6 分钟关卡列表中，请重新输入。")

        mode = f"刷 {runs} 次" if runs is not None else "刷完可用体力"
        role = f"角色「{ctx.state.get('role_name') or '未知'}」"
        return CommandResult(
            reply=f"{role} 开始刷图，关卡 {chapter}，{mode}。完成后会回复结果。",
            background=lambda: f"{role} {_farm_result(cli.batch_combat(phone, chapter, runs), chapter)}",
        )

    def guild_report(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="获取工会魔物信息失败：缺少已登录账号信息，本次会话已结束。")
        res = cli.guild_report(phone)
        payload = res.payload
        if res.returncode == 2 or payload.get("requiresPhoneReauth") is True:
            return CommandResult(
                outcome="need_reauth",
                reply="获取工会魔物信息失败：账号登录凭证已失效，请重新发送「游戏服务」进行手机验证码登录。",
            )
        if payload.get("code") == 455:
            return CommandResult(
                outcome="error",
                reply="获取工会魔物信息失败：当前角色尚未加入公会。",
            )
        if res.returncode != 0 or payload.get("ok") is not True:
            err = payload.get("error") or f"错误码 {payload.get('code', res.returncode)}"
            return CommandResult(
                outcome="error",
                reply=f"获取工会魔物信息失败：{err}。",
            )

        group_scope = (ctx.message.chatroom_id or ctx.chat_name or "").strip()
        try:
            delivery_file, actual_sheet, sheet_count, members_count, matched_count = (
                write_guild_report_to_workbook(
                    payload,
                    group_scope,
                    outbox=excel_outbox,
                    now=now_fn() if now_fn is not None else None,
                )
            )
        except GuildExcelError as exc:
            return CommandResult(outcome="empty", reply=f"{exc}")
        except Exception:
            _LOG.exception("[EnforceCli] 导出工会魔物 Excel 失败")
            return CommandResult(
                outcome="error",
                reply="获取工会魔物信息成功，但写入 Excel 失败，请检查 Bot 日志。",
            )

        filename = delivery_file.name
        stats = f"共 {members_count} 人 / 匹配魔物得分 {matched_count} 人"
        min_sheets, delivery_chat, target_message = _resolve_excel_delivery_policy(group_config, ctx.chat_name)
        delivery_chat = delivery_chat or ctx.chat_name
        if min_sheets > 1 and sheet_count < min_sheets:
            return CommandResult(
                outcome="ok",
                reply=f"已将「{actual_sheet}」写入 {filename}（{stats}），当前进度 {sheet_count}/{min_sheets}。",
                data={"guild_name": actual_sheet, "excel_file": filename},
            )

        sender = ctx.send_file or ctx.send_image
        send_res = sender(delivery_chat, delivery_file)
        if not send_res.success:
            if delivery_chat != ctx.chat_name:
                reply = f"已将「{actual_sheet}」写入 {filename}（{stats}），但未能发到「{delivery_chat}」。"
            else:
                reply = f"已将「{actual_sheet}」写入 {filename}（{stats}），但发送文件失败，已保存在本机。"
            return CommandResult(
                outcome="error",
                reply=reply,
                data={"guild_name": actual_sheet, "excel_file": filename},
            )

        if target_message:
            ctx.send_text(delivery_chat, target_message)
        if delivery_chat != ctx.chat_name:
            reply = f"已将「{actual_sheet}」写入 {filename}（{stats}），Excel 已发送到「{delivery_chat}」。"
        else:
            reply = f"已将「{actual_sheet}」写入 {filename}（{stats}），Excel 已发送。"
        return CommandResult(
            outcome="ok",
            reply=reply,
            data={"guild_name": actual_sheet, "excel_file": filename},
        )

    def daily_mission(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="清理每日任务失败：缺少已登录账号信息，本次会话已结束。")
        res = cli.daily_mission(phone)
        role_name = str(ctx.state.get("role_name") or "").strip()
        outcome, reply = _format_daily_mission_result(res, role_name=role_name)
        return CommandResult(outcome=outcome, reply=reply)

    def ichiban_info(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="获取夺宝数据失败：缺少已登录账号信息，本次会话已结束。")
        res = cli.ichiban_info(phone)
        role_name = str(ctx.state.get("role_name") or "").strip()
        outcome, reply = _format_ichiban_info_result(res, role_name=role_name)
        return CommandResult(outcome=outcome, reply=reply)

    registry.register("account.check_status", check_status)
    registry.register("account.login_token", login_token)
    registry.register("account.send_sms", send_sms)
    registry.register("account.login_phone", login_phone)
    registry.register("game.guild_report", guild_report)
    registry.register("game.farm_stage", farm_stage)
    registry.register("game.daily_mission", daily_mission)
    registry.register("game.ichiban_info", ichiban_info)
