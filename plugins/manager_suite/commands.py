from __future__ import annotations

from nonebot import logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent

from .database import plugin_config
from .interaction import (
    ManagementError,
    MessageView,
    get_command_spec,
    new_operation_id,
    parse_management_command,
)
from .management import (
    can_execute_action,
    get_management_role,
    handle_management_message,
    management_error_view,
    resolve_owner_user_id,
    send_view,
    sessions,
)


admin_commands = on_message(priority=8, block=False)


def parse_command(text: str) -> tuple[str, str] | None:
    """Compatibility wrapper exposing the V2 parser to integrations and tests."""

    intent = parse_management_command(text)
    if intent is None:
        return None
    return intent.action, intent.arguments


def can_execute_command(role: str | None, command: str) -> bool:
    """Return whether a role may execute a V2 action or exact display path."""

    spec = get_command_spec(command)
    if spec is not None:
        return can_execute_action(role, spec.action)
    intent = parse_management_command(f"管理 {command}")
    return bool(intent and intent.action != "unknown" and can_execute_action(role, intent.action))


@admin_commands.handle()
async def handle_admin_command(bot: Bot, event: MessageEvent) -> None:
    if event.is_private or not event.to_me:
        return

    group_id = int(event.data.peer_id)
    if group_id != plugin_config.management_group_id:
        return

    session = sessions.get(
        bot.self_id,
        group_id,
        int(event.get_user_id()),
        touch=False,
    )
    target = (
        f"群 {session.selected_group_id}"
        if session is not None and session.selected_group_id is not None
        else "未选择目标群"
    )
    try:
        await handle_management_message(bot, event)
    except ManagementError as error:
        await send_view(
            bot,
            event,
            management_error_view(error, target=target),
        )
    except Exception:
        operation_id = new_operation_id()
        logger.exception(
            "V2 管理命令执行失败：actor_id={}, operation_id={}",
            event.get_user_id(),
            operation_id,
        )
        await send_view(
            bot,
            event,
            MessageView(
                module="管理操作",
                status="未完成",
                summary="系统处理失败，错误已记录；请维护者根据参考编号检查日志。",
                target=target,
                next_steps=("稍后重试；若持续失败，请联系服务器维护者。",),
                reference=operation_id,
            ),
        )
