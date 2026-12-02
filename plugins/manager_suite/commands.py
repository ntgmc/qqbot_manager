from __future__ import annotations

from nonebot import logger, on_message
from nonebot.typing import T_State
from nonebot.adapters.milky import Bot, Message
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    GroupMessageEvent,
    MessageEvent,
)
from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import (
    CommandContext,
    InputError,
    ManagementError,
    ParsedCommand,
    new_operation_id,
    parse_flat_command,
)
from .management import (
    confirmations,
    consume_qa_conversation,
    execute_command,
    execute_confirmation,
)
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.permissions import map_group_role, permissions, target_group_ids
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import build_group_user_reply, mark_bot_command_handled


admin_commands = on_message(priority=8, block=False)


def _message_mentions(message: Message) -> tuple[int, ...]:
    values: list[int] = []
    for segment in message:
        if segment.type != "mention":
            continue
        user_id = segment.data.get("user_id")
        if user_id is not None:
            values.append(int(user_id))
    return tuple(values)


def _reply_sender_id(event: MessageEvent) -> int | None:
    reply = getattr(event, "reply", None)
    if (
        reply is None
        or reply.message_scene != event.data.message_scene
        or reply.peer_id != event.data.peer_id
    ):
        return None
    return int(reply.sender_id)


def _reply_message_seq(event: MessageEvent) -> int | None:
    reply = getattr(event, "reply", None)
    if reply is None:
        return None
    return int(reply.message_seq)


def _chat_scope_id(event: MessageEvent) -> int:
    """Return a collision-safe confirmation scope for the current chat."""

    peer_id = int(event.data.peer_id)
    # Friend peer IDs are user IDs, which can numerically overlap with a group
    # ID. A negative value keeps private and group confirmation drafts apart.
    return -peer_id if isinstance(event, FriendMessageEvent) else peer_id


def _uses_text_panel(command: ParsedCommand) -> bool:
    handler = command.spec.handler
    arguments = command.arguments.strip()
    if handler in {
        "help", "status", "runtime_status", "members", "scan", "settings",
        "violations", "audit", "global_stats", "group_capacity", "groups", "blacklist",
    }:
        return True
    if handler in {
        "forbidden_words", "risk_settings", "join_verification", "join_review", "management_groups",
        "group_alias", "super_admins", "qa",
    }:
        return not arguments or (handler == "qa" and arguments == "列表")
    if handler == "global_qa":
        parts = arguments.split()
        return not parts or (len(parts) == 1 and parts[0] != "加") or (
            len(parts) == 2 and parts[1] == "列表"
        )
    if handler == "runtime_config":
        parts = arguments.split()
        return not parts or parts[0] == "查看" or (
            parts[0] in {"群聊", "插件"} and len(parts) <= 2
        )
    return False


async def _send_command_reply(
    bot: Bot,
    event: MessageEvent,
    *,
    user_id: int,
    message: str | Message,
) -> None:
    if not plugin_config.message_sending_enabled:
        return
    if isinstance(event, GroupMessageEvent):
        await bot.send(event, build_group_user_reply(user_id, message))
        return
    await bot.send(event, message)


async def _audit_error(
    *,
    operation_id: str,
    actor_id: int,
    actor_role: str | None,
    parsed: ParsedCommand | None,
    error: ManagementError,
    target_user_id: int | None = None,
    already_started: bool = False,
) -> None:
    try:
        message = str(error).replace("\n", " ").strip()
        detail = f"error={type(error).__name__};message={message[:200]}"
        if already_started:
            await store.update_audit(
                operation_id,
                outcome=error.outcome,
                detail=detail,
            )
        elif parsed is not None or error.action is not None:
            await store.record_audit(
                operation_id=operation_id,
                actor_id=actor_id,
                actor_role=actor_role,
                action=(
                    parsed.spec.handler
                    if parsed is not None
                    else str(error.action)
                ),
                target_group_id=(
                    parsed.target_group_id if parsed is not None else None
                ),
                target_user_id=target_user_id,
                outcome=error.outcome,
                detail=detail,
            )
    except Exception:
        logger.exception("记录命令失败审计失败：operation_id={}", operation_id)


@admin_commands.handle()
async def handle_admin_command(
    bot: Bot, event: MessageEvent, state: T_State
) -> None:
    if not isinstance(event, (GroupMessageEvent, FriendMessageEvent)):
        return
    if not await response_blocks.allows_response(bot, event):
        return
    is_private = isinstance(event, FriendMessageEvent)
    chat_scope_id = _chat_scope_id(event)
    chat_group_id = int(event.data.peer_id)
    if not is_private:
        allowed_groups = plugin_settings.allowed_group_ids() | {
            int(plugin_config.management_group_id)
        }
        if chat_group_id not in allowed_groups:
            return
        if (
            chat_group_id != int(plugin_config.management_group_id)
            and not plugin_settings.is_enabled("manager_suite", chat_group_id)
        ):
            return

    mentions = _message_mentions(event.original_message)
    bot_mentioned = int(bot.self_id) in mentions
    replying_to_bot = _reply_sender_id(event) == int(bot.self_id)
    target_mentions = tuple(
        user_id for user_id in _message_mentions(event.get_message())
        if user_id != int(bot.self_id)
    )
    actor_id = int(event.get_user_id())
    operation_id = new_operation_id()
    if getattr(event, "_verification_answer_handled", False) or getattr(
        event, "_website_status_handled", False
    ) or getattr(event, "_website_registration_handled", False) or getattr(
        event, "_website_schedule_handled", False
    ) or getattr(event, "_website_rewards_handled", False):
        return
    parsed: ParsedCommand | None = None
    ctx: CommandContext | None = None

    def parse_with_aliases(
        aliases: dict[str, int],
    ) -> ParsedCommand | str | None:
        return parse_flat_command(
            event.get_plaintext(),
            chat_group_id=chat_group_id,
            management_group_id=int(plugin_config.management_group_id),
            managed_group_ids=target_group_ids(),
            aliases=aliases,
            is_private=is_private,
        )

    try:
        conversation_reply = await consume_qa_conversation(
            bot,
            event,
            chat_group_id=chat_scope_id,
            actor_id=actor_id,
        )
        if conversation_reply is not None:
            mark_bot_command_handled(event)
            await _send_command_reply(
                bot,
                event,
                user_id=actor_id,
                message=conversation_reply,
            )
            return
        if is_private and not event.get_plaintext().strip():
            return
        if not is_private and not bot_mentioned and not replying_to_bot:
            return
        if is_private:
            try:
                parsed_value = parse_with_aliases({})
            except InputError:
                # An explicit alias looks like a command before its target can
                # be resolved. Load aliases only for that command-shaped case.
                parsed_value = parse_with_aliases(
                    await permissions.alias_map()
                )
        else:
            parsed_value = parse_with_aliases(await permissions.alias_map())
        if parsed_value is None:
            if isinstance(event, GroupMessageEvent):
                from .qa import qa_trigger_will_respond

                if await qa_trigger_will_respond(bot, event):
                    return
                from plugins.maibot_bridge import maibot_group_state

                maibot_configured, maibot_ready = maibot_group_state(
                    chat_group_id
                )
                if maibot_ready:
                    return
                if maibot_configured:
                    mark_bot_command_handled(event)
                    await _send_command_reply(
                        bot,
                        event,
                        user_id=actor_id,
                        message="MaiBot 群聊服务暂时不可用，请稍后再试。",
                    )
                    return
            if not await permissions.can_use_help_hint(
                bot,
                user_id=actor_id,
                group_id=None if is_private else chat_group_id,
                management_entry=(
                    not is_private
                    and chat_group_id == int(plugin_config.management_group_id)
                ),
            ):
                return
            await _send_command_reply(
                bot,
                event,
                user_id=actor_id,
                message="未识别到命令，请发送“@Bot 帮助”查看可用命令。",
            )
            return
        if parsed_value == "confirm":
            mark_bot_command_handled(event)
            draft = confirmations.pop(
                int(bot.self_id), chat_scope_id, actor_id
            )
            if draft is None:
                await store.record_audit(
                    operation_id=operation_id,
                    actor_id=actor_id,
                    actor_role=None,
                    action="confirm",
                    target_group_id=None,
                    outcome="confirmation_expired",
                )
                await _send_command_reply(
                    bot,
                    event,
                    user_id=actor_id,
                    message="没有可确认的操作，或确认已超过 120 秒。",
                )
                return
            result = await execute_confirmation(bot, event, draft)
            await _send_command_reply(
                bot,
                event,
                user_id=actor_id,
                message=result,
            )
            return

        parsed = parsed_value
        mark_bot_command_handled(event)
        logger.info(
            "管理命令已识别：operation_id={}, action={}, actor_id={}, private={}",
            operation_id,
            parsed.action,
            actor_id,
            is_private,
        )
        confirmations.clear(int(bot.self_id), chat_scope_id, actor_id)
        management_entry = (
            isinstance(event, GroupMessageEvent)
            and chat_group_id == int(plugin_config.management_group_id)
            and parsed.is_management_entry
        )
        permission_group_id = (
            chat_group_id if management_entry else parsed.target_group_id
        )
        known_role = None
        group_member = getattr(event.data, "group_member", None)
        if (
            isinstance(event, GroupMessageEvent)
            and permission_group_id == chat_group_id
            and group_member is not None
            and int(group_member.user_id) == actor_id
        ):
            known_role = map_group_role(group_member.role)
            if management_entry:
                known_role = await permissions.role_for_management_entry(
                    bot,
                    actor_id,
                    target_group_id=parsed.target_group_id,
                    known_role=known_role,
                )
        elif management_entry and hasattr(bot, "get_group_member_info"):
            known_role = await permissions.role_for_management_entry(
                bot,
                actor_id,
                target_group_id=parsed.target_group_id,
            )
        role_kwargs = {
            "user_id": actor_id,
            "minimum_role": parsed.spec.minimum_role,
            "group_id": permission_group_id,
        }
        if known_role is not None:
            role_kwargs["known_role"] = known_role
        actor_role = await permissions.require_role(bot, **role_kwargs)
        ctx = CommandContext(
            bot_id=int(bot.self_id),
            chat_group_id=chat_scope_id,
            actor_id=actor_id,
            actor_role=actor_role,
            command=parsed,
            target_group_id=parsed.target_group_id,
            operation_id=operation_id,
            reply_message_seq=_reply_message_seq(event),
            reply_sender_id=_reply_sender_id(event),
            command_message_seq=int(event.data.message_seq),
            mentions=target_mentions,
            parameters={
                "bot_mentioned": bot_mentioned,
                "private_chat": is_private,
                "reply_present": any(segment.type == "reply" for segment in event.original_message),
            },
        )
        result = await execute_command(bot, event, ctx)
        if _uses_text_panel(parsed):
            result = await render_text_panel(result)
        await _send_command_reply(
            bot,
            event,
            user_id=actor_id,
            message=result,
        )
        logger.info(
            "管理命令执行成功：operation_id={}, action={}",
            operation_id,
            ctx.command.action,
        )
    except ManagementError as error:
        mark_bot_command_handled(event)
        actor_role = ctx.actor_role if ctx is not None else None
        await _audit_error(
            operation_id=operation_id,
            actor_id=actor_id,
            actor_role=actor_role,
            parsed=parsed,
            error=error,
            target_user_id=ctx.target_user_id if ctx is not None else None,
            already_started=bool(ctx and ctx.parameters.get("audit_started")),
        )
        suffix = f" 示例：{error.example}" if error.example else ""
        await _send_command_reply(
            bot,
            event,
            user_id=actor_id,
            message=f"⚠️ {error}{suffix}",
        )
    except Exception:
        mark_bot_command_handled(event)
        logger.exception(
            "V3 管理命令执行失败：actor_id={}, operation_id={}",
            actor_id,
            operation_id,
        )
        from plugins.bot_core.interaction import PlatformFailure

        error = PlatformFailure("处理失败，请将操作编号交给维护者核查。")
        await _audit_error(
            operation_id=operation_id,
            actor_id=actor_id,
            actor_role=ctx.actor_role if ctx is not None else None,
            parsed=parsed,
            error=error,
            target_user_id=ctx.target_user_id if ctx is not None else None,
            already_started=bool(ctx and ctx.parameters.get("audit_started")),
        )
        await _send_command_reply(
            bot,
            event,
            user_id=actor_id,
            message=f"⚠️ 处理失败，请联系维护者核查。操作编号：{operation_id}",
        )
