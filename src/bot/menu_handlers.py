"""菜单命令默认注册入口：在此将 JSON 中的 handler 名称映射到 Python 方法。"""

from __future__ import annotations

from src.bot.enforce_account import register_account_handlers
from src.bot.menu_flow import CommandResult, MenuContext, MenuHandlerRegistry


def _demo_check_service(ctx: MenuContext) -> CommandResult:
    service = str(ctx.params.get("service", "game"))
    status = str(ctx.params.get("simulate", "ok"))
    return CommandResult(
        outcome=status,
        data={"service": service, "status": status},
    )


def _demo_service_ready(ctx: MenuContext) -> CommandResult:
    service = ctx.state.get("service", "game")
    return CommandResult(
        outcome="done",
        reply=f"【{service}】服务正常，可执行后续指令。",
    )


def _demo_service_fallback(ctx: MenuContext) -> CommandResult:
    service = ctx.state.get("service", "game")
    return CommandResult(
        outcome="done",
        reply=f"【{service}】服务当前降级，请稍后再试。",
    )


def build_default_registry(*, group_config=None) -> MenuHandlerRegistry:
    """构建默认命令注册表；新增业务指令可在此注册。"""
    registry = MenuHandlerRegistry()
    registry.register("demo.check_service", _demo_check_service)
    registry.register("demo.service_ready", _demo_service_ready)
    registry.register("demo.service_fallback", _demo_service_fallback)
    register_account_handlers(registry, group_config=group_config)
    return registry
