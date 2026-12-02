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

    def run(self, args: list[str]) -> EnforceCliResult:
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
                timeout=self.timeout,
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

    def check_status(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        if not phone:
            return CommandResult(outcome="error", reply="缺少手机号，本次会话已结束。")
        res = cli.status(phone)
        payload = res.payload
        if res.returncode == 0 and payload.get("loggedIn") is True and not payload.get("requiresPhoneVerification"):
            return CommandResult(outcome="has_token")
        if res.returncode == 2 or payload.get("requiresPhoneVerification") or payload.get("loggedIn") is False:
            return CommandResult(outcome="need_sms")
        err = payload.get("error") or f"退出码 {res.returncode}"
        return CommandResult(outcome="error", reply=f"检查账号状态失败：{err}，本次会话已结束。")

    def login_token(ctx: MenuContext) -> CommandResult:
        phone = str(ctx.state.get("phone", "")).strip()
        res = cli.login_token(phone)
        payload = res.payload
        if res.returncode == 0 and payload.get("ok") is not False:
            nick, uid = _safe_account_info(payload)
            display = f"{nick}（{phone}）" if nick else phone
            return CommandResult(
                outcome="logged_in",
                reply=f"账号 {display} 登录成功（本地凭证有效）。",
                data={"uid": uid, "nick_name": nick, "display_name": nick or phone},
            )
        if res.returncode == 2 and payload.get("requiresPhoneVerification") is True:
            return CommandResult(outcome="need_sms")
        err = payload.get("error") or f"错误码 {payload.get('code', res.returncode)}"
        return CommandResult(outcome="error", reply=f"账号续登失败：{err}，本次会话已结束。")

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
            nick, uid = _safe_account_info(payload)
            display = f"{nick}（{phone}）" if nick else phone
            return CommandResult(
                outcome="logged_in",
                reply=f"账号 {display} 登录成功！",
                data={"uid": uid, "nick_name": nick, "display_name": nick or phone},
            )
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
                reply="获取工会魔物信息失败：当前角色尚未加入公会，本次会话已结束。",
            )
        if res.returncode != 0 or payload.get("ok") is not True:
            err = payload.get("error") or f"错误码 {payload.get('code', res.returncode)}"
            return CommandResult(
                outcome="error",
                reply=f"获取工会魔物信息失败：{err}，本次会话已结束。",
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
            return CommandResult(outcome="empty", reply=f"{exc} 本次会话已结束。")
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

    registry.register("account.check_status", check_status)
    registry.register("account.login_token", login_token)
    registry.register("account.send_sms", send_sms)
    registry.register("account.login_phone", login_phone)
    registry.register("game.guild_report", guild_report)
