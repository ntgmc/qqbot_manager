from __future__ import annotations

import time

from nonebot import logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent, MessageEvent
from nonebot.rule import Rule
from nonebot.typing import T_State

from plugins.bot_core.interaction import PermissionDenied
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks

from .game import (
    DISABLED_CHOICES,
    END_WORDS,
    GameInput,
    MODE_CHOICES,
    UNAVAILABLE_CHOICES,
)
from .runtime import get_service, plugin_config


QUERY_COMMANDS = {"猜干员排行", "猜干员积分", "猜干员状态"}
ALIAS_COMMAND = "猜干员别名"
ALIAS_ACTIONS = ("查看", "添加", "删除")
ALIAS_USAGE = (
    "用法：@Bot 猜干员别名 查看 <干员名>｜"
    "添加 <干员名> <别名1> [别名2 ...]｜删除 <别名>"
)
MEMBER_START_COMMAND = "猜干员成员开始"
MEMBER_START_ACTIONS = {"开启": True, "关闭": False}
MEMBER_START_USAGE = "用法：@Bot 猜干员成员开始 开启|关闭"


def _parse_member_start_command(text: str) -> bool | None:
    normalized = text.strip()
    if not normalized.startswith(MEMBER_START_COMMAND):
        return None
    tail = normalized[len(MEMBER_START_COMMAND) :]
    stripped = tail.strip()
    if stripped not in MEMBER_START_ACTIONS:
        return None
    if tail[:1].isspace() or tail == stripped:
        return MEMBER_START_ACTIONS[stripped]
    return None


def _parse_alias_command(text: str) -> tuple[str, tuple[str, ...]] | None:
    normalized = text.strip()
    if normalized == ALIAS_COMMAND:
        return "", ()
    if not normalized.startswith(ALIAS_COMMAND):
        return None
    tail = normalized[len(ALIAS_COMMAND) :]
    stripped = tail.strip()
    for action in ALIAS_ACTIONS:
        if stripped == action:
            return action, ()
        if stripped.startswith(action):
            remainder = stripped[len(action) :]
            if remainder[:1].isspace():
                return action, tuple(remainder.split())
    return None


def _segment_user_id(segment: object) -> int | None:
    data = segment.get("data") if isinstance(segment, dict) else getattr(segment, "data", None)
    if not isinstance(data, dict):
        return None
    for key in ("user_id", "qq", "id"):
        try:
            if data.get(key) is not None:
                return int(data[key])
        except (TypeError, ValueError):
            continue
    return None


def _mentions_bot(bot: Bot, event: GroupMessageEvent) -> bool:
    bot_id = int(bot.self_id)
    for attribute in ("original_message", "message"):
        for segment in getattr(event, attribute, ()) or ():
            segment_type = (
                segment.get("type")
                if isinstance(segment, dict)
                else getattr(segment, "type", None)
            )
            if segment_type == "mention" and _segment_user_id(segment) == bot_id:
                return True
    reply = getattr(event, "reply", None)
    if reply is not None:
        try:
            sender_id = reply.get("sender_id") if isinstance(reply, dict) else reply.sender_id
            if int(sender_id) == bot_id:
                return True
        except (AttributeError, TypeError, ValueError):
            pass
    return bool(getattr(event, "to_me", False))


def _recognized_command(text: str) -> str | None:
    normalized = text.strip()
    if normalized in QUERY_COMMANDS:
        return normalized
    if normalized == MEMBER_START_COMMAND:
        return normalized
    if _parse_member_start_command(normalized) is not None:
        return normalized
    if _parse_alias_command(normalized) is not None:
        return normalized
    command = "猜干员"
    if normalized == command:
        return normalized
    if not normalized.startswith(command):
        return None
    tail = normalized[len(command) :]
    stripped = tail.strip()
    if not stripped:
        return None
    choices = {*MODE_CHOICES, *DISABLED_CHOICES, *UNAVAILABLE_CHOICES}
    if tail[:1].isspace() and stripped in choices:
        return normalized
    if not tail[:1].isspace() and tail in choices:
        return normalized
    return None


async def guess_rule(bot: Bot, event: MessageEvent, state: T_State) -> bool:
    if not isinstance(event, GroupMessageEvent):
        return False
    group_id = int(event.data.peer_id)
    if not plugin_settings.is_enabled("operator_guess", group_id):
        return False
    service = get_service()
    command = _recognized_command(event.get_plaintext())
    mentioned_command = command is not None and _mentions_bot(bot, event)
    if mentioned_command:
        state["operator_guess_command"] = command
        if (
            command in QUERY_COMMANDS
            or command == MEMBER_START_COMMAND
            or _parse_member_start_command(command) is not None
            or _parse_alias_command(command) is not None
        ):
            return True
    if service is not None:
        if service.is_active(group_id):
            return True
        starter_id = service.pending_starter_id(group_id)
        if starter_id is not None:
            if int(event.get_user_id()) == starter_id:
                return True
            return event.get_plaintext().strip() in END_WORDS
    if not mentioned_command:
        return False
    return True


operator_guess = on_message(rule=Rule(guess_rule), priority=6, block=True)


def _nickname(event: GroupMessageEvent) -> str:
    member = getattr(event.data, "group_member", None)
    card = str(getattr(member, "card", "") or "").strip()
    nickname = str(getattr(member, "nickname", "") or "").strip()
    return card or nickname or str(event.get_user_id())


async def _can_end_game(
    bot: Bot,
    event: GroupMessageEvent,
    group_id: int,
) -> bool:
    try:
        await permissions.require_role(
            bot,
            user_id=int(event.get_user_id()),
            minimum_role="admin",
            group_id=group_id,
        )
    except PermissionDenied:
        return False
    except Exception:
        logger.exception(
            "猜干员结束权限检查失败：group_id={}, user_id={}",
            group_id,
            event.get_user_id(),
        )
        return False
    return True


async def _handle_alias_command(
    bot: Bot,
    event: GroupMessageEvent,
    group_id: int,
    command: str,
) -> str:
    service = get_service()
    if service is None:
        return "猜干员服务仍在启动。稍后再试。"
    parsed = _parse_alias_command(command)
    if parsed is None:
        return ALIAS_USAGE
    action, arguments = parsed
    if action == "查看" and len(arguments) == 1:
        return service.operator_alias_text(arguments[0])
    if action not in {"添加", "删除"}:
        return ALIAS_USAGE
    if (action == "添加" and len(arguments) < 2) or (
        action == "删除" and len(arguments) != 1
    ):
        return ALIAS_USAGE
    try:
        await permissions.require_role(
            bot,
            user_id=int(event.get_user_id()),
            minimum_role="admin",
            group_id=group_id,
        )
    except PermissionDenied as error:
        return str(error)
    except Exception:
        logger.exception(
            "猜干员别名权限检查失败：group_id={}, user_id={}",
            group_id,
            event.get_user_id(),
        )
        return "暂时无法确认你的群权限。稍后再试。"
    try:
        if action == "添加":
            return await service.add_operator_aliases(
                arguments[0],
                arguments[1:],
                int(event.get_user_id()),
            )
        return await service.delete_operator_alias(arguments[0])
    except Exception:
        logger.exception(
            "猜干员别名更新失败：group_id={}, user_id={}, action={}",
            group_id,
            event.get_user_id(),
            action,
        )
        return "猜干员别名更新失败。稍后再试。"


async def _handle_member_start_command(
    bot: Bot,
    event: GroupMessageEvent,
    group_id: int,
    command: str,
) -> str:
    enabled = _parse_member_start_command(command)
    if enabled is None:
        return MEMBER_START_USAGE
    try:
        await permissions.require_role(
            bot,
            user_id=int(event.get_user_id()),
            minimum_role="admin",
            group_id=group_id,
        )
    except PermissionDenied as error:
        return str(error)
    except Exception:
        logger.exception(
            "猜干员成员开始模式权限检查失败：group_id={}, user_id={}",
            group_id,
            event.get_user_id(),
        )
        return "暂时无法确认你的群权限。稍后再试。"
    service = get_service()
    if service is None:
        return "猜干员服务仍在启动。稍后再试。"
    return await service.set_member_start_enabled(group_id, enabled)


async def _start_permission_error(
    bot: Bot,
    event: GroupMessageEvent,
    group_id: int,
) -> str | None:
    try:
        await permissions.require_role(
            bot,
            user_id=int(event.get_user_id()),
            minimum_role="admin",
            group_id=group_id,
        )
        return None
    except PermissionDenied:
        service = get_service()
        if service is None:
            return "猜干员服务仍在启动。稍后再试。"
        return await service.claim_member_start(group_id, int(event.time))
    except Exception:
        logger.exception(
            "猜干员发起权限检查失败：group_id={}, user_id={}",
            group_id,
            event.get_user_id(),
        )
        return "暂时无法确认你的群权限。稍后再试。"


@operator_guess.handle()
async def handle_operator_guess(
    bot: Bot,
    event: GroupMessageEvent,
    state: T_State,
) -> None:
    received_at = time.monotonic()
    service = get_service()
    if service is None:
        await operator_guess.finish("猜干员服务仍在启动。稍后再试。")
    group_id = int(event.data.peer_id)
    if not await response_blocks.allows_response(bot, event):
        return

    command = str(state.get("operator_guess_command") or "")
    if (alias_command := _parse_alias_command(command)) is not None:
        result = await _handle_alias_command(bot, event, group_id, command)
        if alias_command[0] == "查看":
            result = await render_text_panel(result)
        await operator_guess.finish(result)
    if command == MEMBER_START_COMMAND or _parse_member_start_command(command) is not None:
        await operator_guess.finish(
            await _handle_member_start_command(bot, event, group_id, command)
        )

    if command == "猜干员排行":
        await operator_guess.finish(
            await render_text_panel(await service.leaderboard_text(group_id))
        )
    if command == "猜干员积分":
        await operator_guess.finish(
            await render_text_panel(
                await service.player_text(group_id, int(event.get_user_id()))
            )
        )
    if command == "猜干员状态":
        await operator_guess.finish(await render_text_panel(service.status_text(group_id)))

    if command:
        permission_error = await _start_permission_error(bot, event, group_id)
        if permission_error:
            await operator_guess.finish(permission_error)
        if service.is_engaged(group_id):
            await operator_guess.finish("本群已有一局猜干员正在进行。")

    if service.is_active(group_id):
        text = event.get_plaintext()
        end_requested = text.strip() in END_WORDS
        can_end = end_requested and await _can_end_game(bot, event, group_id)
        if end_requested and not can_end:
            return
        await service.enqueue(
            group_id,
            GameInput(
                message_seq=int(event.data.message_seq),
                timestamp=int(event.time),
                user_id=int(event.get_user_id()),
                nickname=_nickname(event),
                text=text,
                can_end=can_end,
                received_at=received_at,
            ),
        )
        return

    if service.is_engaged(group_id):
        text = event.get_plaintext()
        end_requested = text.strip() in END_WORDS
        can_end = end_requested and await _can_end_game(bot, event, group_id)
        if end_requested and not can_end:
            return
        response = await service.choose_pending(
            bot,
            group_id,
            text,
            user_id=int(event.get_user_id()),
            can_end=can_end,
        )
        if response:
            await operator_guess.finish(response)
        return

    tail = command[len("猜干员") :].strip()
    if not tail:
        await operator_guess.finish(
            await service.begin_selection(group_id, int(event.get_user_id()))
        )
    if tail in DISABLED_CHOICES:
        await operator_guess.finish("像素立绘模式已禁用。")
    if tail in UNAVAILABLE_CHOICES:
        await operator_guess.finish("语音和档案模式暂未开放。")
    mode = MODE_CHOICES.get(tail)
    if mode is None:
        await operator_guess.finish(
            "用法：@Bot 猜干员 "
            "[初级|困难|极难|噩梦|中级|立绘|困难立绘|极难立绘|噩梦立绘|技能]"
        )
    error = await service.start_game(bot, group_id, mode)
    if error:
        await operator_guess.finish(error)
