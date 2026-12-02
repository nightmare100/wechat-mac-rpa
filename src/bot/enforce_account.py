"""EnforceCli 账号登录服务封装与菜单命令处理器（直连 --http，不泄露 AccessToken）。"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from src.bot.menu_flow import CommandResult, MenuContext, MenuHandlerRegistry

_LOG = logging.getLogger(__name__)

DEFAULT_ENFORCE_CLI_DLL = Path(
    "/Users/li-j/project/agent-ai/reaArch2/client/src/EnforceCli/bin/Debug/net9.0/EnforceCli.dll"
)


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
        if dll_path is None:
            env_dll = os.environ.get("ENFORCE_CLI_DLL", "").strip()
            self.dll_path = Path(env_dll).expanduser() if env_dll else DEFAULT_ENFORCE_CLI_DLL
        else:
            self.dll_path = Path(dll_path).expanduser()
        self.dotnet_bin = (dotnet_bin or os.environ.get("DOTNET_BIN", "").strip() or "dotnet")
        self.timeout = timeout
        self._runner = runner or subprocess.run

    def run(self, args: list[str]) -> EnforceCliResult:
        if not self.dll_path.exists():
            return EnforceCliResult(
                returncode=-1,
                payload={"ok": False, "error": f"EnforceCli 未找到: {self.dll_path}"},
                raw_stdout="",
                raw_stderr="",
            )
        cmd = [self.dotnet_bin, str(self.dll_path), *args]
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


def register_account_handlers(
    registry: MenuHandlerRegistry,
    client: EnforceCliClient | None = None,
) -> None:
    """向菜单注册表登记账号登录相关的 Python 命令。"""
    cli = client or EnforceCliClient()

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
                data={"uid": uid, "nick_name": nick},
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
                data={"uid": uid, "nick_name": nick},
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

    registry.register("account.check_status", check_status)
    registry.register("account.login_token", login_token)
    registry.register("account.send_sms", send_sms)
    registry.register("account.login_phone", login_phone)
