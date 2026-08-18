from __future__ import annotations

import asyncio
import csv
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from nonebot import logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent, MessageEvent
from nonebot.adapters.milky.message import MessageSegment

from .database import (
    DEFAULT_MANAGEMENT_GROUP_ID,
    DEFAULT_MANAGEMENT_GROUP_NAME,
    plugin_config,
    store,
)
from .interaction import (
    CommandContext,
    ConfirmationDraft,
    ConfirmationStore,
    InputError,
    ManagementError,
    PermissionDenied,
    PlatformFailure,
    build_help_text,
    new_operation_id,
    parse_time_range,
    role_allows,
    role_is_above,
    role_label,
    validate_alias,
)
from .llm_client import LLMClient, LLMNotConfiguredError, LLMResponseError
from .locks import lock_all_groups, lock_group, unlock_all_groups, unlock_group
from .member_stats import (
    build_switch_advice,
    execute_member_cleanup,
    format_cleanup_execution,
    format_cleanup_simulation,
    format_group_statistics,
    get_cleanup_candidates,
    get_protected_user_ids,
    monitor_capacity,
    scan_group,
    select_cleanup_batch,
)
from .permissions import permissions, target_group_ids
from .policy import normalize_forbidden_text, policy_cache
from .qa import (
    ACCESS_MODE_LABELS,
    ACCESS_MODES,
    MATCH_MODES,
    MATCH_MODE_LABELS,
    cleanup_image_filenames,
    image_filenames,
    normalize_qa_text,
    save_uploaded_images,
    validate_qa_payload,
)
from .report_renderer import render_markdown_to_png
from .response_blocks import response_blocks
from .utils import format_timestamp


confirmations = ConfirmationStore()
llm_client = LLMClient(plugin_config)
Handler = Callable[[Bot, MessageEvent, CommandContext], Awaitable[str]]
GROUP_TITLE_MAX_UTF16_UNITS = 6


async def send_text(bot: Bot, event: MessageEvent, text: str) -> None:
    await bot.send(event, text)


def _parse_int(
    value: str,
    *,
    name: str,
    minimum: int,
    maximum: int,
    example: str | None = None,
) -> int:
    if not value.isdecimal():
        raise InputError(f"{name}必须是整数。", example=example)
    number = int(value)
    if number < minimum or number > maximum:
        raise InputError(f"{name}必须在 {minimum}–{maximum} 之间。", example=example)
    return number


def _title_request_condition_text(setting: dict[str, Any] | None) -> str:
    if setting is None:
        return "无"
    conditions: list[str] = []
    if setting.get("title_request_min_level") is not None:
        conditions.append(f"群等级 ≥ {int(setting['title_request_min_level'])}")
    if setting.get("title_request_min_join_days") is not None:
        conditions.append(f"入群 ≥ {int(setting['title_request_min_join_days'])} 天")
    if setting.get("title_request_min_streak_days") is not None:
        conditions.append(f"连续发言 ≥ {int(setting['title_request_min_streak_days'])} 天")
    return "、".join(conditions) if conditions else "无"


def _group_title_utf16_units(title: str) -> int:
    return len(title.encode("utf-16-le")) // 2


def _parse_title_request_settings(
    arguments: str,
) -> tuple[bool, int | None, int | None, int | None]:
    parts = arguments.split()
    example = "@Bot 头衔申请 开 等级 20 入群 30 连续 7"
    if not parts or parts[0] not in {"开", "关"}:
        raise InputError("参数须以“开”或“关”开始。", example=example)
    if parts[0] == "关":
        if len(parts) != 1:
            raise InputError("关闭头衔申请时不接受其他参数。", example="@Bot 头衔申请 关")
        return False, None, None, None
    if len(parts) % 2 == 0:
        raise InputError("活跃度条件必须按“名称 数值”成对填写。", example=example)

    limits = {
        "等级": (0, 100),
        "入群": (0, 36_500),
        "连续": (0, max(0, int(plugin_config.message_retention_days))),
    }
    values: dict[str, int | None] = {key: None for key in limits}
    for index in range(1, len(parts), 2):
        name = parts[index]
        if name not in limits:
            raise InputError(f"不支持的活跃度条件：{name}。", example=example)
        if values[name] is not None:
            raise InputError(f"活跃度条件重复：{name}。", example=example)
        minimum, maximum = limits[name]
        values[name] = _parse_int(
            parts[index + 1],
            name=f"{name}条件",
            minimum=minimum,
            maximum=maximum,
            example=example,
        )
    return True, values["等级"], values["入群"], values["连续"]


async def _consecutive_speaking_days(
    *,
    group_id: int,
    user_id: int,
    now: int,
    include_today: bool = False,
) -> int:
    zone = ZoneInfo(plugin_config.timezone)
    today = datetime.fromtimestamp(now, zone).date()
    retained_days = max(1, int(plugin_config.message_retention_days))
    first_date = today - timedelta(days=retained_days - 1)
    start_time = int(
        datetime(
            first_date.year,
            first_date.month,
            first_date.day,
            tzinfo=zone,
        ).timestamp()
    )
    message_times = await store.fetch_member_message_times(
        group_id=group_id,
        sender_id=user_id,
        start_time=start_time,
        end_time=now,
    )
    active_dates = {
        datetime.fromtimestamp(timestamp, zone).date()
        for timestamp in message_times
    }
    if include_today:
        active_dates.add(today)
    streak = 0
    cursor = today
    while cursor in active_dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


async def _split_management_scope(
    value: str,
) -> tuple[dict[str, Any], str]:
    text = value.strip()
    head, separator, remainder = text.partition(" ")
    if head:
        selected = await store.get_management_group_by_name(head)
        if selected is not None:
            return selected, remainder.strip() if separator else ""
    try:
        primary = await store.get_primary_management_group()
    except RuntimeError as error:
        raise PlatformFailure("主分组不存在。") from error
    return primary, text


def _management_group_targets(management_group_id: int) -> set[int]:
    return target_group_ids(management_group_id)


def _validate_management_group_name(value: str) -> str:
    name = value.strip()
    reserved = {
        DEFAULT_MANAGEMENT_GROUP_NAME,
        "主分组",
        "新建",
        "删除",
        "加群",
        "移群",
        "开",
        "关",
        "+",
        "-",
    }
    if (
        not name
        or len(name) > 20
        or any(character.isspace() for character in name)
        or name.isdecimal()
        or name in reserved
    ):
        raise InputError("分组名须为 1–20 个无空白非纯数字字符，且不能使用保留词。")
    return name


async def _resolve_managed_group_token(token: str) -> int:
    if token.isdecimal():
        group_id = int(token)
    else:
        group_id = (await permissions.alias_map()).get(token, 0)
    if group_id not in target_group_ids():
        raise InputError("群别名或群号不在受管目标群中。")
    return group_id


async def _entry_group_for_target(group_id: int) -> tuple[int, int | None]:
    management_group_id = await store.management_group_for_group(group_id)
    entry_group_id = await store.get_website_entry_group(management_group_id)
    if (
        entry_group_id is None
        and management_group_id == DEFAULT_MANAGEMENT_GROUP_ID
        and plugin_config.website_entry_group_id
        in target_group_ids(DEFAULT_MANAGEMENT_GROUP_ID)
    ):
        entry_group_id = plugin_config.website_entry_group_id
    return management_group_id, entry_group_id


def _member_target(
    ctx: CommandContext,
    *,
    allow_remainder: bool,
) -> tuple[int, str]:
    arguments = ctx.command.arguments.strip()
    if len(ctx.mentions) > 1:
        raise InputError(
            "必须且只能指定一名目标成员。",
            example=f"@Bot {ctx.command.spec.usage}",
        )
    if ctx.mentions:
        if not allow_remainder and arguments:
            raise InputError("此命令不接受额外参数。")
        return ctx.mentions[0], arguments

    head, separator, remainder = arguments.partition(" ")
    if not head.isdecimal():
        prefix = "@Bot <群> " if ctx.command.is_management_entry else "@Bot "
        raise InputError(
            "缺少目标 QQ 号或 @成员。",
            example=f"{prefix}{ctx.command.spec.usage}",
        )
    if not allow_remainder and remainder.strip():
        raise InputError("此命令不接受额外参数。")
    return int(head), remainder.strip() if separator else ""


def _qq_target(
    ctx: CommandContext,
    value: str,
    *,
    example: str,
) -> int:
    if len(ctx.mentions) > 1:
        raise InputError("必须且只能指定一个 QQ 号或 @成员。", example=example)
    if ctx.mentions:
        if value.strip():
            raise InputError("QQ 号和 @成员只能选择一种。", example=example)
        return ctx.mentions[0]
    return _parse_int(
        value.strip(),
        name="QQ号",
        minimum=1,
        maximum=9_223_372_036_854_775_807,
        example=example,
    )


async def _validate_target(
    bot: Bot,
    ctx: CommandContext,
    target_user_id: int,
) -> str:
    if ctx.target_group_id is None:
        raise InputError("缺少目标群。")
    target_role = await permissions.require_lower_target(
        bot,
        actor_id=ctx.actor_id,
        actor_role=ctx.actor_role,
        target_user_id=target_user_id,
        group_id=ctx.target_group_id,
    )
    ctx.target_user_id = target_user_id
    ctx.target_role = target_role
    return target_role


async def _validate_blacklist_target(
    bot: Bot,
    ctx: CommandContext,
    target_user_id: int,
) -> None:
    if target_user_id == int(bot.self_id):
        raise InputError("不能操作 Bot 自身。")
    if target_user_id == ctx.actor_id:
        raise InputError("不能操作自己。")
    if target_user_id == int(plugin_config.owner_user_id):
        raise InputError("不能操作主人。")
    if (
        target_user_id in await permissions.effective_super_admin_ids()
        and not role_is_above(ctx.actor_role, "super_admin")
    ):
        raise PermissionDenied("只能操作权限低于自己的成员。")
    try:
        target_role = await permissions.role_for_group(
            bot,
            user_id=target_user_id,
            group_id=ctx.target_group_id,
        )
    except PermissionDenied:
        target_role = None
    if target_role is not None and not role_is_above(ctx.actor_role, target_role):
        raise PermissionDenied("只能操作权限低于自己的成员。")
    ctx.target_user_id = target_user_id


async def _start_write(ctx: CommandContext, action: str | None = None) -> None:
    try:
        await store.record_audit(
            operation_id=ctx.operation_id,
            actor_id=ctx.actor_id,
            actor_role=ctx.actor_role,
            action=action or ctx.command.spec.handler,
            target_group_id=ctx.target_group_id,
            target_user_id=ctx.target_user_id,
            outcome="pending",
        )
    except Exception as error:
        raise PlatformFailure("审计存储不可用，写操作未执行。") from error
    ctx.parameters["audit_started"] = True


async def _finish_write(
    ctx: CommandContext,
    *,
    outcome: str,
    detail: str = "",
) -> None:
    try:
        await store.update_audit(
            ctx.operation_id,
            outcome=outcome,
            detail=detail,
        )
    except Exception:
        logger.exception("更新写操作审计失败：operation_id={}", ctx.operation_id)


async def _audit_read(ctx: CommandContext, detail: str = "") -> None:
    if ctx.parameters.get("audit_started"):
        return
    await store.record_audit(
        operation_id=ctx.operation_id,
        actor_id=ctx.actor_id,
        actor_role=ctx.actor_role,
        action=ctx.command.spec.handler,
        target_group_id=ctx.target_group_id,
        target_user_id=ctx.target_user_id,
        outcome="success",
        detail=detail,
    )


async def _save_draft(
    ctx: CommandContext,
    *,
    action: str,
    payload: dict[str, Any],
    prompt: str,
) -> str:
    await store.record_audit(
        operation_id=ctx.operation_id,
        actor_id=ctx.actor_id,
        actor_role=ctx.actor_role,
        action=action,
        target_group_id=ctx.target_group_id,
        target_user_id=ctx.target_user_id,
        outcome="awaiting_confirmation",
        detail="expires_in=120",
    )
    confirmations.put(
        ConfirmationDraft(
            bot_id=ctx.bot_id,
            chat_group_id=ctx.chat_group_id,
            actor_id=ctx.actor_id,
            action=action,
            target_group_id=ctx.target_group_id,
            target_user_id=ctx.target_user_id,
            payload=payload,
            created_at=time.monotonic(),
        )
    )
    ctx.parameters["audit_started"] = True
    return f"{prompt}；120 秒内发送 @Bot 确认"


async def execute_command(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    handler = HANDLERS[ctx.command.spec.handler]
    result = await handler(bot, event, ctx)
    await _audit_read(ctx)
    return result


async def execute_confirmation(
    bot: Bot,
    event: MessageEvent,
    draft: ConfirmationDraft,
) -> str:
    operation_id = new_operation_id()
    action_minimum = {
        "blacklist_add": "super_admin",
        "blacklist_remove": "super_admin",
        "cleanup": "group_owner",
        "set_admin": "group_owner",
        "unset_admin": "group_owner",
        "entry_group": "super_admin",
        "auto_cleanup_enable": "super_admin",
        "group_alias_set": "super_admin",
        "group_alias_delete": "super_admin",
        "super_admin_add": "owner",
        "super_admin_delete": "owner",
        "response_block_add": "super_admin",
        "response_block_remove": "super_admin",
        "global_lock": "super_admin",
        "blacklist_clear": "owner",
        "join_verification_update": "group_owner",
    }
    minimum = action_minimum[draft.action]
    try:
        role = await permissions.require_role(
            bot,
            user_id=draft.actor_id,
            minimum_role=minimum,
            group_id=draft.target_group_id,
        )
    except ManagementError as error:
        await store.record_audit(
            operation_id=operation_id,
            actor_id=draft.actor_id,
            actor_role=None,
            action=draft.action,
            target_group_id=draft.target_group_id,
            target_user_id=draft.target_user_id,
            outcome=error.outcome,
            detail="confirmation_revalidation_failed=true",
        )
        raise
    ctx = CommandContext(
        bot_id=draft.bot_id,
        chat_group_id=draft.chat_group_id,
        actor_id=draft.actor_id,
        actor_role=role,
        command=draft.payload["command"],
        target_group_id=draft.target_group_id,
        target_user_id=draft.target_user_id,
        operation_id=operation_id,
        parameters=dict(draft.payload),
    )
    executor = CONFIRM_HANDLERS[draft.action]
    try:
        return await executor(bot, event, ctx)
    except ManagementError as error:
        if ctx.parameters.get("audit_started"):
            await _finish_write(
                ctx,
                outcome=error.outcome,
                detail=f"confirmation_error={type(error).__name__}",
            )
        else:
            await store.record_audit(
                operation_id=operation_id,
                actor_id=draft.actor_id,
                actor_role=role,
                action=draft.action,
                target_group_id=draft.target_group_id,
                target_user_id=draft.target_user_id,
                outcome=error.outcome,
                detail="confirmation_failed=true",
            )
        raise
    except Exception as error:
        if ctx.parameters.get("audit_started"):
            await _finish_write(
                ctx,
                outcome="platform_failure",
                detail=f"confirmation_error={type(error).__name__}",
            )
        else:
            await store.record_audit(
                operation_id=operation_id,
                actor_id=draft.actor_id,
                actor_role=role,
                action=draft.action,
                target_group_id=draft.target_group_id,
                target_user_id=draft.target_user_id,
                outcome="platform_failure",
                detail=f"confirmation_error={type(error).__name__}",
            )
        raise


async def handle_recall(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    arguments = ctx.command.arguments.strip()
    if ctx.reply_message_seq is not None and not arguments and not ctx.mentions:
        if ctx.command.is_management_entry:
            raise InputError(
                "管理群不支持按回复跨群撤回，请回到原群回复目标消息。"
            )
        if not bool(ctx.parameters.get("bot_mentioned")):
            raise InputError("回复撤回必须同时 @Bot。", example="回复目标消息后发送：@Bot 撤回")
        ctx.target_user_id = None
        await _start_write(ctx, "recall_message")
        try:
            await bot.recall_group_message(
                group_id=int(ctx.target_group_id),
                message_seq=ctx.reply_message_seq,
            )
            await store.mark_recalled(
                group_id=int(ctx.target_group_id),
                message_seq=ctx.reply_message_seq,
                operator_id=ctx.actor_id,
            )
        except Exception as error:
            await _finish_write(ctx, outcome="platform_failure", detail=f"error={type(error).__name__}")
            raise PlatformFailure("平台拒绝撤回该消息。") from error
        await _finish_write(ctx, outcome="success", detail=f"message_seq={ctx.reply_message_seq}")
        return "已撤回该消息"

    target_user_id: int | None = None
    if ctx.command.is_management_entry:
        parts = arguments.split()
        if len(ctx.mentions) > 1:
            raise InputError("批量撤回最多指定一名成员。")
        if ctx.mentions:
            if len(parts) != 1:
                raise InputError("批量撤回格式无效。", example="@Bot <群> 撤回 [QQ号|@成员] <数量>")
            target_user_id = ctx.mentions[0]
            count_text = parts[0]
        elif len(parts) == 1:
            count_text = parts[0]
        elif len(parts) == 2 and parts[0].isdecimal():
            target_user_id = int(parts[0])
            count_text = parts[1]
        else:
            raise InputError("批量撤回格式无效。", example="@Bot <群> 撤回 [QQ号|@成员] <数量>")
    else:
        if len(ctx.mentions) > 1:
            raise InputError("批量撤回最多指定一名成员。")
        if ctx.mentions:
            target_user_id = ctx.mentions[0]
            count_text = arguments
        else:
            parts = arguments.split()
            if len(parts) == 2 and parts[0].isdecimal():
                target_user_id = int(parts[0])
                count_text = parts[1]
            else:
                count_text = arguments
    count = _parse_int(
        count_text,
        name="撤回数量",
        minimum=1,
        maximum=max(1, plugin_config.recall_max_messages),
        example="@Bot 撤回 10",
    )
    if target_user_id is not None:
        await _validate_target(bot, ctx, target_user_id)
    await _start_write(ctx, "batch_recall")
    succeeded = 0
    failed = 0
    skipped = 0
    attempted = 0
    before_seq = (
        int(ctx.command_message_seq)
        if not ctx.command.is_management_entry and ctx.command_message_seq is not None
        else 9_223_372_036_854_775_807
    )
    role_cache: dict[int, str] = {}
    exhausted = False
    while attempted < count and not exhausted:
        rows = await store.fetch_recent_messages(
            group_id=int(ctx.target_group_id),
            before_message_seq=before_seq,
            sender_id=target_user_id,
            limit=max(200, count * 2),
        )
        if not rows:
            break
        for row in rows:
            before_seq = int(row["message_seq"])
            author_id = int(row["sender_id"])
            if author_id == int(bot.self_id):
                skipped += 1
                continue
            author_role = role_cache.get(author_id)
            if author_role is None:
                try:
                    author_role = await permissions.role_for_group(
                        bot, author_id, int(ctx.target_group_id)
                    )
                except Exception:
                    skipped += 1
                    continue
                role_cache[author_id] = author_role
            if not role_is_above(ctx.actor_role, author_role):
                skipped += 1
                continue
            attempted += 1
            try:
                await bot.recall_group_message(
                    group_id=int(ctx.target_group_id),
                    message_seq=int(row["message_seq"]),
                )
            except Exception:
                failed += 1
            else:
                succeeded += 1
                await store.mark_recalled(
                    group_id=int(ctx.target_group_id),
                    message_seq=int(row["message_seq"]),
                    operator_id=ctx.actor_id,
                )
            if attempted >= count:
                break
        exhausted = len(rows) < max(200, count * 2)
    outcome = "success" if failed == 0 else "platform_failure"
    await _finish_write(
        ctx,
        outcome=outcome,
        detail=f"requested={count};succeeded={succeeded};failed={failed};skipped={skipped}",
    )
    return f"已撤回 {succeeded}/{count} 条：{failed}条平台拒绝，{skipped}条因权限跳过"


async def handle_mute(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, remainder = _member_target(ctx, allow_remainder=True)
    await _validate_target(bot, ctx, user_id)
    minutes = 10 if not remainder else _parse_int(
        remainder,
        name="禁言分钟数",
        minimum=0,
        maximum=43_200,
        example="@Bot 禁言 @成员 10",
    )
    await _start_write(ctx)
    try:
        await bot.set_group_member_mute(
            group_id=int(ctx.target_group_id), user_id=user_id, duration=minutes * 60
        )
    except Exception as error:
        await _finish_write(ctx, outcome="platform_failure", detail=f"error={type(error).__name__}")
        raise PlatformFailure("平台拒绝修改该成员禁言状态。") from error
    await _finish_write(ctx, outcome="success", detail=f"minutes={minutes}")
    return f"已{'解禁' if minutes == 0 else f'禁言 {user_id} {minutes}分钟'}"


async def handle_kick(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, _ = _member_target(ctx, allow_remainder=False)
    await _validate_target(bot, ctx, user_id)
    await _start_write(ctx)
    try:
        await bot.kick_group_member(
            group_id=int(ctx.target_group_id),
            user_id=user_id,
            reject_add_request=False,
        )
    except Exception as error:
        await _finish_write(ctx, outcome="platform_failure", detail=f"error={type(error).__name__}")
        raise PlatformFailure("平台拒绝踢出该成员。") from error
    await _finish_write(ctx, outcome="success")
    return f"已踢出 {user_id}"


async def handle_blacklist_add(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, reason = _member_target(ctx, allow_remainder=True)
    await _validate_blacklist_target(bot, ctx, user_id)
    management_group_id = await store.management_group_for_group(
        int(ctx.target_group_id)
    )
    management_group = await store.get_management_group(management_group_id)
    management_group_name = (
        str(management_group["name"])
        if management_group is not None
        else DEFAULT_MANAGEMENT_GROUP_NAME
    )
    return await _save_draft(
        ctx,
        action="blacklist_add",
        payload={
            "command": ctx.command,
            "reason": reason or "未填写原因",
            "management_group_id": management_group_id,
            "management_group_name": management_group_name,
        },
        prompt=f"将在分组 {management_group_name} 拉黑 {user_id} 并尝试从组内群踢出",
    )


async def handle_set_admin(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, _ = _member_target(ctx, allow_remainder=False)
    await _validate_target(bot, ctx, user_id)
    return await _save_draft(
        ctx,
        action="set_admin",
        payload={"command": ctx.command},
        prompt=f"将设置 {user_id} 为群管理员",
    )


async def handle_unset_admin(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, _ = _member_target(ctx, allow_remainder=False)
    await _validate_target(bot, ctx, user_id)
    return await _save_draft(
        ctx,
        action="unset_admin",
        payload={"command": ctx.command},
        prompt=f"将撤销 {user_id} 的群管理员",
    )


async def handle_warn(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, reason = _member_target(ctx, allow_remainder=True)
    await _validate_target(bot, ctx, user_id)
    await _start_write(ctx)
    try:
        await store.add_violation(
            group_id=int(ctx.target_group_id),
            user_id=user_id,
            issuer_id=ctx.actor_id,
            issuer_role=ctx.actor_role,
            reason=reason or "未填写原因",
        )
        count = await store.count_active_violations(
            group_id=int(ctx.target_group_id), user_id=user_id
        )
    except Exception as error:
        await _finish_write(ctx, outcome="storage_failure", detail=f"error={type(error).__name__}")
        raise PlatformFailure("违规记录保存失败，未执行后续动作。") from error
    kick_failed = False
    if count >= 3:
        try:
            await bot.kick_group_member(
                group_id=int(ctx.target_group_id),
                user_id=user_id,
                reject_add_request=False,
            )
        except Exception:
            kick_failed = True
            logger.exception("违规累计自动踢出失败：group_id={}, user_id={}", ctx.target_group_id, user_id)
    await _finish_write(
        ctx,
        outcome="platform_failure" if kick_failed else "success",
        detail=f"active_count={count};auto_kick={count >= 3};kick_failed={kick_failed}",
    )
    if count < 3:
        return f"已警告 {user_id}：当前有效违规 {count}/3"
    if kick_failed:
        return f"已警告 {user_id}：有效违规 {count} 次，自动踢出失败"
    return f"已警告并踢出 {user_id}：有效违规 {count} 次"


async def handle_violations(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, _ = _member_target(ctx, allow_remainder=False)
    await _validate_target(bot, ctx, user_id)
    rows = await store.list_violations(
        group_id=int(ctx.target_group_id), user_id=user_id, limit=10
    )
    total = await store.count_active_violations(
        group_id=int(ctx.target_group_id), user_id=user_id
    )
    if total == 0:
        return f"{user_id} 在本群没有有效违规"
    lines = [f"{user_id} 当前有效违规 {total} 次（最近 {len(rows)} 条）："]
    lines.extend(
        f"#{row['id']} {format_timestamp(int(row['created_at']), plugin_config.timezone)} "
        f"签发人 {row['issuer_id']}：{row['reason']}"
        for row in rows
    )
    return "\n".join(lines)


async def handle_revoke_warning(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id, remainder = _member_target(ctx, allow_remainder=True)
    await _validate_target(bot, ctx, user_id)
    all_requested = remainder == "全部"
    count = 1 if not remainder else (
        1 if all_requested else _parse_int(remainder, name="撤警次数", minimum=1, maximum=1000)
    )
    rows = await store.list_violations(
        group_id=int(ctx.target_group_id), user_id=user_id, limit=1000
    )
    eligible: list[int] = []
    skipped = 0
    for row in rows:
        allowed = int(row["issuer_id"]) == ctx.actor_id or role_is_above(
            ctx.actor_role, str(row["issuer_role"])
        )
        if allowed and (all_requested or len(eligible) < count):
            eligible.append(int(row["id"]))
        elif not allowed:
            skipped += 1
    await _start_write(ctx)
    revoked = await store.revoke_violations(eligible, revoked_by=ctx.actor_id)
    await _finish_write(ctx, outcome="success", detail=f"revoked={revoked};skipped={skipped}")
    return f"已撤销 {revoked} 条警告，因权限跳过 {skipped} 条"


async def handle_forbidden_words(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    value = ctx.command.arguments.strip()
    if not value:
        rows = await store.list_forbidden_words(int(ctx.target_group_id))
        local = [str(row["word"]) for row in rows if int(row["group_id"]) != 0]
        global_words = [str(row["word"]) for row in rows if int(row["group_id"]) == 0]
        return f"本群词：{'、'.join(local) or '无'}\n全局词：{'、'.join(global_words) or '无'}"
    operator, separator, word = value.partition(" ")
    if operator not in {"+", "-"} or not separator or not word.strip():
        raise InputError("违禁词格式无效。", example="@Bot 违禁词 + 广告")
    word = word.strip()
    normalized = normalize_forbidden_text(word)
    if not normalized:
        raise InputError("违禁词归一化后不能为空。")
    await policy_cache.ensure_initialized()
    target_group_id = int(ctx.target_group_id)
    management_group_id = policy_cache.snapshot.management_group_id_for(
        target_group_id
    )
    sync_enabled = policy_cache.snapshot.settings_for(
        target_group_id
    ).forbidden_sync_enabled
    await _start_write(ctx)
    if operator == "+":
        scope = 0 if sync_enabled else target_group_id
        await store.add_forbidden_word(
            group_id=scope,
            word=word,
            normalized_word=normalized,
            added_by=ctx.actor_id,
            management_group_id=management_group_id,
        )
        message = f"已添加{'分组' if scope == 0 else '本群'}违禁词：{word}"
    else:
        deleted = await store.delete_forbidden_word(
            group_id=0 if sync_enabled else target_group_id,
            normalized_word=normalized,
            management_group_id=management_group_id,
        )
        message = f"已删除违禁词：{word}（{deleted} 条规则）"
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success", detail=f"operation={operator};normalized_length={len(normalized)}")
    return message


async def handle_whitelist(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    value = ctx.command.arguments.strip()
    if not value:
        rows = await store.list_whitelist(int(ctx.target_group_id))
        return "检测白名单：" + ("、".join(str(row["user_id"]) for row in rows) or "无")
    operator, separator, remainder = value.partition(" ")
    if operator not in {"+", "-"}:
        raise InputError("白名单格式无效。", example="@Bot 白名单 + <QQ号|@成员>")
    prefix = "@Bot <群>" if ctx.command.is_management_entry else "@Bot"
    user_id = _qq_target(
        ctx,
        remainder if separator else "",
        example=f"{prefix} 白名单 + <QQ号|@成员>",
    )
    await _validate_target(bot, ctx, user_id)
    await _start_write(ctx)
    if operator == "+":
        await store.add_whitelist(int(ctx.target_group_id), user_id, ctx.actor_id)
        message = f"已加入检测白名单：{user_id}"
    else:
        removed = await store.remove_whitelist(int(ctx.target_group_id), user_id)
        message = f"已移出检测白名单：{user_id}" if removed else f"{user_id} 不在检测白名单中"
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success")
    return message


async def handle_lock_group(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    minutes = _parse_int(ctx.command.arguments.strip(), name="锁群分钟数", minimum=1, maximum=1440, example="@Bot 锁群 10")
    await _start_write(ctx)
    try:
        unlock_at = await lock_group(
            bot, group_id=int(ctx.target_group_id), minutes=minutes, actor_id=ctx.actor_id
        )
    except Exception as error:
        await _finish_write(ctx, outcome="platform_failure", detail=f"error={type(error).__name__}")
        raise PlatformFailure("平台拒绝锁群。") from error
    await _finish_write(ctx, outcome="success", detail=f"unlock_at={unlock_at}")
    return f"已锁群 {minutes} 分钟"


async def handle_unlock_group(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    if ctx.command.arguments.strip():
        raise InputError("解锁群不接受参数。")
    await _start_write(ctx)
    try:
        await unlock_group(bot, group_id=int(ctx.target_group_id))
    except Exception as error:
        await _finish_write(ctx, outcome="platform_failure", detail=f"error={type(error).__name__}")
        raise PlatformFailure("平台拒绝解锁群。") from error
    await _finish_write(ctx, outcome="success")
    return "已解锁群"


def _cleanup_arguments(value: str) -> tuple[int, int]:
    parts = value.split()
    if len(parts) > 2:
        raise InputError("清理最多接受未发言天数和最高等级两个参数。")
    try:
        days = int(parts[0]) if parts else plugin_config.cleanup_inactive_days_default
        level = int(parts[1]) if len(parts) > 1 else plugin_config.cleanup_max_level_default
    except ValueError as error:
        raise InputError("清理天数和等级必须是整数。") from error
    if days < 1 or level < 0:
        raise InputError("未发言天数必须大于 0，最高等级不能小于 0。")
    return days, level


async def handle_cleanup(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    days, max_level = _cleanup_arguments(ctx.command.arguments.strip())
    result = await scan_group(bot, int(ctx.target_group_id))
    candidates = get_cleanup_candidates(
        result,
        days=days,
        max_level=max_level,
        protected_user_ids=get_protected_user_ids(bot),
    )
    selected, _ = select_cleanup_batch(
        result,
        candidates,
        min_remaining_members=plugin_config.cleanup_min_remaining_members,
    )
    preview = format_cleanup_simulation(
        result,
        days,
        max_level,
        protected_user_ids=get_protected_user_ids(bot),
    )
    return await _save_draft(
        ctx,
        action="cleanup",
        payload={
            "command": ctx.command,
            "days": days,
            "max_level": max_level,
            "candidate_ids": [int(member.user_id) for member in selected],
        },
        prompt=preview,
    )


async def handle_auto_cleanup(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    parts = ctx.command.arguments.split()
    setting = await store.get_group_setting(int(ctx.target_group_id))
    if not parts:
        enabled = bool(setting and setting["auto_cleanup_enabled"])
        days = int(setting["cleanup_inactive_days"] or plugin_config.cleanup_inactive_days_default) if setting else plugin_config.cleanup_inactive_days_default
        level = int(setting["cleanup_max_level"] if setting and setting["cleanup_max_level"] is not None else plugin_config.cleanup_max_level_default)
        return f"自动清理：{'开' if enabled else '关'}；条件 {days} 天、等级 ≤ {level}；最低保留 {plugin_config.cleanup_min_remaining_members} 人"
    if parts == ["关"]:
        days = int(setting["cleanup_inactive_days"] or plugin_config.cleanup_inactive_days_default) if setting else plugin_config.cleanup_inactive_days_default
        level = int(setting["cleanup_max_level"] if setting and setting["cleanup_max_level"] is not None else plugin_config.cleanup_max_level_default)
        await _start_write(ctx)
        await store.set_auto_cleanup_setting(group_id=int(ctx.target_group_id), enabled=False, inactive_days=days, max_level=level)
        await _finish_write(ctx, outcome="success", detail=f"days={days};max_level={level}")
        return "已关闭自动清理"
    if len(parts) != 3 or parts[0] != "开":
        raise InputError("自动清理格式无效。", example="@Bot 自动清理 开 60 10")
    days, level = _cleanup_arguments(" ".join(parts[1:]))
    return await _save_draft(
        ctx,
        action="auto_cleanup_enable",
        payload={"command": ctx.command, "days": days, "max_level": level},
        prompt=f"将开启自动清理：{days} 天未发言且等级 ≤ {level}",
    )


async def handle_title_request_settings(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    group_id = int(ctx.target_group_id)
    arguments = ctx.command.arguments.strip()
    current = await store.get_group_setting(group_id)
    if not arguments:
        enabled = bool(current and current["title_request_enabled"])
        return (
            f"头衔申请：{'开' if enabled else '关'}；"
            f"条件：{_title_request_condition_text(current)}"
        )

    enabled, min_level, min_join_days, min_streak_days = (
        _parse_title_request_settings(arguments)
    )
    await _start_write(ctx)
    await store.set_title_request_setting(
        group_id=group_id,
        enabled=enabled,
        min_level=min_level,
        min_join_days=min_join_days,
        min_streak_days=min_streak_days,
    )
    await _finish_write(
        ctx,
        outcome="success",
        detail=(
            f"enabled={int(enabled)};min_level={min_level};"
            f"min_join_days={min_join_days};min_streak_days={min_streak_days}"
        ),
    )
    if not enabled:
        return "已关闭头衔申请。"
    setting = {
        "title_request_min_level": min_level,
        "title_request_min_join_days": min_join_days,
        "title_request_min_streak_days": min_streak_days,
    }
    return f"已开启头衔申请；条件：{_title_request_condition_text(setting)}"


async def handle_title_request(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    title = ctx.command.arguments.strip()
    if not title:
        raise InputError("请填写希望申请的头衔。", example="@Bot 申请头衔 热心群友")
    if _group_title_utf16_units(title) > GROUP_TITLE_MAX_UTF16_UNITS:
        raise InputError("申请头衔最多为 6 个汉字或 3 个 emoji。")

    group_id = int(ctx.target_group_id)
    setting = await store.get_group_setting(group_id)
    if setting is None or not bool(setting["title_request_enabled"]):
        raise InputError("本群未开启头衔申请。")

    try:
        applicant = await bot.get_group_member_info(
            group_id=group_id,
            user_id=ctx.actor_id,
            no_cache=True,
        )
    except Exception as error:
        raise PlatformFailure("无法读取你的实时群成员信息，请稍后重试。") from error

    event_data = getattr(event, "data", None)
    now = int(getattr(event_data, "time", 0) or time.time())
    level = int(getattr(applicant, "level", 0) or 0)
    join_time = int(getattr(applicant, "join_time", 0) or 0)
    join_days = max(0, (now - join_time) // 86_400) if join_time > 0 else 0
    streak_days = await _consecutive_speaking_days(
        group_id=group_id,
        user_id=ctx.actor_id,
        now=now,
        include_today=ctx.chat_group_id == group_id,
    )

    unmet: list[str] = []
    min_level = setting["title_request_min_level"]
    if min_level is not None and level < int(min_level):
        required = int(min_level)
        unmet.append(
            f"群等级还差 {required - level} 级（当前 {level}，需 ≥ {required}）"
        )
    min_join_days = setting["title_request_min_join_days"]
    if min_join_days is not None and join_days < int(min_join_days):
        required = int(min_join_days)
        unmet.append(
            f"入群时间还差 {required - join_days} 天（当前 {join_days} 天，需 ≥ {required} 天）"
        )
    min_streak_days = setting["title_request_min_streak_days"]
    if min_streak_days is not None and streak_days < int(min_streak_days):
        required = int(min_streak_days)
        unmet.append(
            f"连续发言还差 {required - streak_days} 天"
            f"（当前 {streak_days} 天，需 ≥ {required} 天）"
        )
    if unmet:
        return "暂不满足头衔申请条件：\n" + "\n".join(
            f"- {condition}" for condition in unmet
        )

    try:
        members = await bot.get_group_member_list(group_id=group_id, no_cache=True)
    except Exception as error:
        raise PlatformFailure("无法获取群主信息，申请未转发，请稍后重试。") from error
    owner = next(
        (member for member in members if str(getattr(member, "role", "")) == "owner"),
        None,
    )
    if owner is None:
        raise PlatformFailure("未找到群主信息，申请未转发，请稍后重试。")

    try:
        group = await bot.get_group_info(group_id=group_id, no_cache=True)
        group_label = f"{group.group_name}（{group_id}）"
    except Exception:
        group_label = str(group_id)
    applicant_name = (
        str(
            getattr(applicant, "card", "")
            or getattr(applicant, "nickname", "")
        ).strip()
        or str(ctx.actor_id)
    )
    message = (
        "【群头衔申请】\n"
        f"群：{group_label}\n"
        f"申请人：{applicant_name}（{ctx.actor_id}）\n"
        f"申请头衔：{title}\n"
        f"当前活跃度：群等级 {level}，入群 {join_days} 天，"
        f"连续发言 {streak_days} 天\n"
        f"放行条件：{_title_request_condition_text(setting)}\n"
        "请群主自行决定是否授予。"
    )
    try:
        await bot.send_private_message(
            user_id=int(owner.user_id),
            message=message,
        )
    except Exception as error:
        raise PlatformFailure("私聊群主失败，申请未转发，请稍后重试。") from error
    return "已将头衔申请私聊转发给群主，请等待群主处理。"


async def handle_status(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    group = await bot.get_group_info(group_id=int(ctx.target_group_id), no_cache=True)
    setting = await store.get_group_setting(int(ctx.target_group_id))
    last_scan = await store.latest_member_snapshot_at(int(ctx.target_group_id))
    _, entry = await _entry_group_for_target(int(ctx.target_group_id))
    threshold = setting["capacity_alert_threshold"] if setting else None
    auto = bool(setting and setting["auto_cleanup_enabled"])
    return (
        f"群状态：{group.group_name}（{group.group_id}）\n"
        f"人数：{group.member_count}/{group.max_member_count}\n"
        f"入口群：{'是' if entry == int(ctx.target_group_id) else '否'}\n"
        f"容量阈值：{threshold if threshold is not None else '自动'}\n"
        f"最近扫描：{format_timestamp(last_scan, plugin_config.timezone) if last_scan else '从未'}\n"
        f"自动清理：{'开' if auto else '关'}"
    )


async def handle_members(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    value = ctx.command.arguments.strip()
    days = plugin_config.inactive_days_default if not value else _parse_int(value, name="未发言天数", minimum=1, maximum=3650)
    result = await scan_group(bot, int(ctx.target_group_id))
    return format_group_statistics(result, days)


async def handle_scan(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    if ctx.command.arguments.strip():
        raise InputError("扫描不接受参数。")
    result = await scan_group(bot, int(ctx.target_group_id))
    return f"扫描完成：{result.group.group_name}，成员 {len(result.members)} 人"


async def handle_analysis(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    start, end, label = parse_time_range(ctx.command.arguments, plugin_config.timezone)
    if end - start > plugin_config.analysis_max_range_days * 86_400:
        raise InputError(f"单次分析不能超过 {plugin_config.analysis_max_range_days} 天。")
    if not llm_client.configured:
        raise PlatformFailure("大模型尚未配置。")
    messages = await store.fetch_messages(
        group_id=int(ctx.target_group_id), start_time=start, end_time=end,
        limit=plugin_config.analysis_max_messages,
    )
    if not messages:
        raise InputError("指定时间范围内没有归档消息。")
    try:
        report = await llm_client.analyze(
            group_id=int(ctx.target_group_id), start_time=start, end_time=end, messages=messages
        )
    except (LLMNotConfiguredError, LLMResponseError) as error:
        logger.exception(
            "大模型分析失败：operation_id={};error={}",
            ctx.operation_id,
            type(error).__name__,
        )
        message = str(error).rstrip("。")
        raise PlatformFailure(f"{message}；操作编号 {ctx.operation_id}") from error
    report_id = await store.save_analysis_report(
        group_id=int(ctx.target_group_id), requested_by=ctx.actor_id,
        start_time=start, end_time=end, model=plugin_config.llm_model,
        message_count=len(messages), report=report,
    )
    timestamp = int(time.time())
    markdown_path = (
        _analysis_report_directory()
        / f"analysis_{ctx.target_group_id}_{start}_{end}_{timestamp}.md"
    )
    png_path = markdown_path.with_suffix(".png")
    try:
        await asyncio.to_thread(markdown_path.write_text, report, encoding="utf-8")
        await asyncio.to_thread(
            render_markdown_to_png,
            report,
            png_path,
            font_path=plugin_config.analysis_report_font_path,
        )
        await _send_report_files(bot, event, markdown_path, png_path)
    except Exception as error:
        logger.exception(
            "分析报告发送失败：operation_id={};error={}",
            ctx.operation_id,
            type(error).__name__,
        )
        raise PlatformFailure(
            f"分析报告已生成但发送失败；操作编号 {ctx.operation_id}"
        ) from error

    return f"分析报告 #{report_id}（{label}，{len(messages)} 条）已生成：Markdown 文件和 PNG 已发送。"


def _export_directory() -> Path:
    path = plugin_config.export_directory
    directory = path if path.is_absolute() else Path.cwd() / path
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _analysis_report_directory() -> Path:
    path = plugin_config.analysis_report_directory
    directory = path if path.is_absolute() else Path.cwd() / path
    directory.mkdir(parents=True, exist_ok=True)
    return directory


async def _send_report_files(
    bot: Bot,
    event: MessageEvent,
    markdown_path: Path,
    png_path: Path,
) -> None:
    content = await asyncio.to_thread(markdown_path.read_bytes)
    if isinstance(event, GroupMessageEvent):
        await bot.upload_group_file(
            group_id=int(event.data.peer_id),
            raw=content,
            file_name=markdown_path.name,
        )
    else:
        await bot.upload_private_file(
            user_id=int(event.get_user_id()),
            raw=content,
            file_name=markdown_path.name,
        )
    await bot.send(event, MessageSegment.image(path=str(png_path)))


async def handle_export(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    start, end, label = parse_time_range(ctx.command.arguments, plugin_config.timezone)
    messages = await store.fetch_messages(
        group_id=int(ctx.target_group_id), start_time=start, end_time=end,
        limit=plugin_config.export_max_messages,
    )
    if not messages:
        raise InputError("指定时间范围内没有归档消息。")
    await _start_write(ctx, "export")
    path = _export_directory() / f"messages_{ctx.target_group_id}_{start}_{end}_{int(time.time())}.csv"

    def write() -> None:
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(("group_id", "sender_id", "message_seq", "event_time", "recalled", "plaintext", "segments_json"))
            for message in messages:
                writer.writerow(tuple(message[key] for key in ("group_id", "sender_id", "message_seq", "event_time", "recalled", "plaintext", "segments_json")))

    await asyncio.to_thread(write)
    try:
        content = await asyncio.to_thread(path.read_bytes)
        await bot.upload_group_file(
            group_id=plugin_config.management_group_id,
            raw=content,
            file_name=path.name,
        )
    except Exception as error:
        logger.exception("CSV 上传失败：operation_id={}", ctx.operation_id)
        await _finish_write(
            ctx,
            outcome="platform_failure",
            detail=f"message_count={len(messages)};error={type(error).__name__}",
        )
        raise PlatformFailure(f"CSV 已生成但上传失败；操作编号 {ctx.operation_id}") from error
    await _finish_write(
        ctx,
        outcome="success",
        detail=(
            f"message_count={len(messages)};file_name={path.name};"
            f"file_size={len(content)}"
        ),
    )
    return f"已导出 {len(messages)} 条消息（{label}）：{path.name}"


async def handle_settings(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    group = await bot.get_group_info(group_id=int(ctx.target_group_id), no_cache=True)
    setting = await store.get_group_setting(int(ctx.target_group_id))
    _, entry = await _entry_group_for_target(int(ctx.target_group_id))
    threshold = setting["capacity_alert_threshold"] if setting else None
    auto = bool(setting and setting["auto_cleanup_enabled"])
    days = int(
        setting["cleanup_inactive_days"]
        if setting and setting["cleanup_inactive_days"] is not None
        else plugin_config.cleanup_inactive_days_default
    )
    max_level = int(
        setting["cleanup_max_level"]
        if setting and setting["cleanup_max_level"] is not None
        else plugin_config.cleanup_max_level_default
    )
    title_requests_enabled = bool(setting and setting["title_request_enabled"])
    title_request_conditions = _title_request_condition_text(setting)
    verification = await store.get_verification_setting(int(ctx.target_group_id))
    question_count = await store.count_verification_questions(int(ctx.target_group_id))
    pending_count = await store.count_verification_challenges(int(ctx.target_group_id))
    mode_label = {"off": "关", "group": "群聊", "private": "私聊"}[
        str(verification["mode"])
    ]
    return (
        f"群设置：{group.group_name}（{group.group_id}）\n"
        f"容量阈值：{threshold if threshold is not None else '自动'}\n"
        f"入口群：{'是' if entry == int(ctx.target_group_id) else '否'}\n"
        f"自动清理：{'开' if auto else '关'}（{days} 天，等级 ≤ {max_level}）\n"
        f"头衔申请：{'开' if title_requests_enabled else '关'}"
        f"（条件：{title_request_conditions}）\n"
        f"入群验证：{mode_label}（{int(verification['timeout_seconds']) // 60} 分钟，"
        f"重入{'拒绝' if verification['reject_add_request'] else '允许'}，"
        f"自定义题 {question_count}，待验证 {pending_count}）"
    )


def _qa_image_count(event: MessageEvent) -> int:
    return sum(
        1
        for segment in getattr(event, "original_message", ())
        if segment.type == "image"
    )


def _qa_list_text(
    rows: list[dict[str, Any]],
    *,
    scope_label: str,
) -> str:
    if not rows:
        return f"{scope_label}问答：暂无规则"
    lines = [f"{scope_label}问答："]
    for row in rows:
        try:
            image_count = len(image_filenames(str(row["answer_images_json"])))
        except ValueError:
            image_count = 0
        answer_preview = str(row["answer_text"]).replace("\n", " ").strip()
        if len(answer_preview) > 80:
            answer_preview = f"{answer_preview[:80]}……"
        if not answer_preview:
            answer_preview = "（图片答案）"
        lines.append(
            f"#{row['id']} {MATCH_MODE_LABELS.get(str(row['match_mode']), row['match_mode'])} "
            f"问：{row['question']} → {answer_preview}"
            f"{'；图片 ' + str(image_count) + ' 张' if image_count else ''}"
        )
    return "\n".join(lines)


def _parse_qa_upsert_arguments(
    value: str,
    *,
    update: bool,
) -> tuple[int | None, str | None, str | None, str | None, str]:
    parts = value.strip().split(maxsplit=3 if update else 2)
    if not parts:
        raise InputError(
            "问答格式无效。",
            example=(
                "@Bot 问答 改 <ID> 精确 <问题> => <答案>"
                if update
                else "@Bot 问答 加 精确 <问题> => <答案>"
            ),
        )
    action = parts[0]
    if not update:
        if action != "加" or len(parts) != 3:
            raise InputError("问答新增格式无效。")
        entry_id = None
        mode_label = parts[1]
        remainder = parts[2]
        update_part = "add"
    elif action == "改":
        if len(parts) != 4 or not parts[1].isdecimal():
            raise InputError("问答修改格式无效。")
        entry_id = int(parts[1])
        mode_label = parts[2]
        remainder = parts[3]
        update_part = "all"
    elif action == "改问":
        question_parts = value.strip().split(maxsplit=2)
        if len(question_parts) != 3 or not question_parts[1].isdecimal():
            raise InputError(
                "问答问题修改格式无效。",
                example="@Bot 问答 改问 <ID> [精确|模糊|正则] <新问题>",
            )
        entry_id = int(question_parts[1])
        question_value = question_parts[2].strip()
        mode_label, separator, remainder = question_value.partition(" ")
        match_mode = MATCH_MODES.get(mode_label) if separator else None
        question = remainder.strip() if match_mode is not None else question_value
        return entry_id, match_mode, question, None, "question"
    elif action == "改答":
        answer_parts = value.strip().split(maxsplit=2)
        if len(answer_parts) < 2 or not answer_parts[1].isdecimal():
            raise InputError(
                "问答答案修改格式无效。",
                example="@Bot 问答 改答 <ID> <新答案>",
            )
        entry_id = int(answer_parts[1])
        answer_text = answer_parts[2].strip() if len(answer_parts) == 3 else ""
        return entry_id, None, None, answer_text, "answer"
    else:
        raise InputError("问答修改格式无效。")
    match_mode = MATCH_MODES.get(mode_label)
    if match_mode is None:
        raise InputError("匹配模式必须是精确、模糊或正则。")
    question, separator, answer_text = remainder.partition("=>")
    if not separator:
        raise InputError("问答答案必须使用 => 分隔。")
    return entry_id, match_mode, question.strip(), answer_text.strip(), update_part


async def _qa_upsert(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
    *,
    scope_type: str,
    scope_id: int,
    scope_label: str,
    update: bool,
    value: str,
) -> str:
    entry_id, parsed_match_mode, parsed_question, parsed_answer_text, update_part = (
        _parse_qa_upsert_arguments(
            value,
            update=update,
        )
    )

    previous: dict[str, Any] | None = None
    if update:
        assert entry_id is not None
        previous = await store.get_qa_entry(entry_id)
        if (
            previous is None
            or str(previous["scope_type"]) != scope_type
            or int(previous["scope_id"]) != scope_id
        ):
            raise InputError("问答规则不存在，或不属于当前作用域。")

    match_mode = (
        str(previous["match_mode"])
        if parsed_match_mode is None and previous is not None
        else str(parsed_match_mode)
    )
    question = (
        str(previous["question"])
        if parsed_question is None and previous is not None
        else str(parsed_question)
    )
    answer_text = (
        str(previous["answer_text"])
        if parsed_answer_text is None and previous is not None
        else str(parsed_answer_text)
    )
    incoming_image_count = _qa_image_count(event)
    preserve_images = update_part == "question" or (
        update_part == "answer" and incoming_image_count == 0
    )
    preserved_images: list[str] = []
    if update_part == "question":
        if incoming_image_count:
            raise InputError("只修改问题时不能附带图片。")
    if preserve_images:
        assert previous is not None
        try:
            preserved_images = image_filenames(str(previous["answer_images_json"]))
        except ValueError as error:
            raise InputError("现有问答图片记录无效，无法执行部分修改。") from error
        image_count = len(preserved_images)
    else:
        image_count = incoming_image_count
    _, question, answer_text = validate_qa_payload(
        match_mode=match_mode,
        question=question,
        answer_text=answer_text,
        image_count=image_count,
    )
    normalized_question = normalize_qa_text(question)

    action = {
        "add": "qa_add",
        "all": "qa_update",
        "question": "qa_update_question",
        "answer": "qa_update_answer",
    }[update_part]
    await _start_write(ctx, action)
    new_images: list[str] = []
    try:
        if preserve_images:
            assert previous is not None
            images_json = str(previous["answer_images_json"])
            final_image_count = len(preserved_images)
        else:
            new_images = await save_uploaded_images(bot, event)
            images_json = json.dumps(new_images, ensure_ascii=False)
            final_image_count = len(new_images)
        if update:
            assert entry_id is not None
            replaced = await store.update_qa_entry(
                entry_id=entry_id,
                scope_type=scope_type,
                scope_id=scope_id,
                match_mode=match_mode,
                question=question,
                normalized_question=normalized_question,
                answer_text=answer_text,
                answer_images_json=images_json,
                actor_id=ctx.actor_id,
            )
            if replaced is None:
                cleanup_image_filenames(new_images)
                raise InputError("问答规则不存在，或不属于当前作用域。")
            previous = replaced
        else:
            entry_id = await store.add_qa_entry(
                scope_type=scope_type,
                scope_id=scope_id,
                match_mode=match_mode,
                question=question,
                normalized_question=normalized_question,
                answer_text=answer_text,
                answer_images_json=images_json,
                actor_id=ctx.actor_id,
            )
    except ManagementError as error:
        cleanup_image_filenames(new_images)
        await _finish_write(
            ctx,
            outcome=error.outcome,
            detail=f"scope={scope_type}:{scope_id};error={type(error).__name__}",
        )
        raise
    except ValueError as error:
        cleanup_image_filenames(new_images)
        await _finish_write(
            ctx,
            outcome="parameter_error",
            detail=f"scope={scope_type}:{scope_id};error={type(error).__name__}",
        )
        raise InputError(str(error)) from error
    except Exception as error:
        cleanup_image_filenames(new_images)
        await _finish_write(
            ctx,
            outcome="platform_failure",
            detail=f"scope={scope_type}:{scope_id};error={type(error).__name__}",
        )
        raise PlatformFailure(f"问答写入失败；操作编号 {ctx.operation_id}") from error

    if update and previous is not None and not preserve_images:
        try:
            cleanup_image_filenames(image_filenames(str(previous["answer_images_json"])))
        except ValueError:
            logger.warning("旧问答图片记录无效：id={}", entry_id)
    await _finish_write(
        ctx,
        outcome="success",
        detail=(
            f"scope={scope_type}:{scope_id};entry_id={entry_id};"
            f"match_mode={match_mode};update_part={update_part};"
            f"image_count={final_image_count}"
        ),
    )
    operation = "修改" if update else "新增"
    return (
        f"已{operation}{scope_label}问答 #{entry_id}：{question}"
        f"（{MATCH_MODE_LABELS[match_mode]}，图片 {final_image_count} 张）"
    )


async def _qa_delete(
    ctx: CommandContext,
    *,
    scope_type: str,
    scope_id: int,
    scope_label: str,
    value: str,
) -> str:
    parts = value.strip().split()
    if len(parts) != 2 or parts[0] != "删" or not parts[1].isdecimal():
        raise InputError("问答删除格式无效。", example="@Bot 问答 删 <ID>")
    entry_id = int(parts[1])
    current = await store.get_qa_entry(entry_id)
    if (
        current is None
        or str(current["scope_type"]) != scope_type
        or int(current["scope_id"]) != scope_id
    ):
        raise InputError("问答规则不存在，或不属于当前作用域。")

    await _start_write(ctx, "qa_delete")
    try:
        deleted = await store.delete_qa_entry(
            entry_id=entry_id,
            scope_type=scope_type,
            scope_id=scope_id,
        )
        if deleted is None:
            raise InputError("问答规则不存在，或不属于当前作用域。")
        try:
            cleanup_image_filenames(
                image_filenames(str(deleted["answer_images_json"]))
            )
        except ValueError:
            logger.warning("被删除问答的图片记录无效：id={}", entry_id)
    except ManagementError as error:
        await _finish_write(
            ctx,
            outcome=error.outcome,
            detail=f"scope={scope_type}:{scope_id};entry_id={entry_id}",
        )
        raise
    except Exception as error:
        await _finish_write(
            ctx,
            outcome="platform_failure",
            detail=f"scope={scope_type}:{scope_id};entry_id={entry_id};error={type(error).__name__}",
        )
        raise PlatformFailure(f"问答删除失败；操作编号 {ctx.operation_id}") from error
    await _finish_write(
        ctx,
        outcome="success",
        detail=f"scope={scope_type}:{scope_id};entry_id={entry_id}",
    )
    return f"已删除{scope_label}问答 #{entry_id}"


async def _qa_permission(
    bot: Bot,
    ctx: CommandContext,
    *,
    group_id: int,
    value: str,
) -> str:
    await permissions.require_role(
        bot,
        user_id=ctx.actor_id,
        minimum_role="super_admin",
        group_id=group_id,
    )
    parts = value.strip().split(maxsplit=2)
    current = await store.get_qa_group_setting(group_id)
    if len(parts) == 1:
        label = ACCESS_MODE_LABELS[str(current["access_mode"])]
        message = str(current["restricted_message"]).strip() or "（静默）"
        return f"问答权限：{label}；拦截提示：{message}"
    mode = ACCESS_MODES.get(parts[1])
    if mode is None:
        raise InputError("问答权限只接受“仅管理”或“全员”。")
    if mode == "all":
        if len(parts) != 2:
            raise InputError("全员模式不需要拦截提示。")
        restricted_message = ""
    else:
        if len(parts) == 2:
            restricted_message = "仅管理可用。"
        else:
            restricted_message = parts[2].strip()
            if restricted_message == "-":
                restricted_message = ""
        if len(restricted_message) > int(plugin_config.qa_max_restricted_message_length):
            raise InputError("问答拦截提示过长。")
    await _start_write(ctx, "qa_permission")
    try:
        await store.update_qa_group_setting(
            group_id=group_id,
            access_mode=mode,
            restricted_message=restricted_message,
            actor_id=ctx.actor_id,
        )
    except Exception as error:
        await _finish_write(
            ctx,
            outcome="platform_failure",
            detail=f"group_id={group_id};error={type(error).__name__}",
        )
        raise PlatformFailure(f"问答权限保存失败；操作编号 {ctx.operation_id}") from error
    await _finish_write(
        ctx,
        outcome="success",
        detail=f"group_id={group_id};access_mode={mode}",
    )
    label = ACCESS_MODE_LABELS[mode]
    return f"已将群 {group_id} 问答权限设为{label}"


async def handle_qa(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    group_id = int(ctx.target_group_id)
    value = ctx.command.arguments.strip()
    if not value or value == "列表":
        rows = await store.list_qa_entries(scope_type="group", scope_id=group_id)
        return _qa_list_text(rows, scope_label=f"群 {group_id} ")
    if value == "权限" or value.startswith("权限 "):
        return await _qa_permission(bot, ctx, group_id=group_id, value=value)
    if value == "加" or value.startswith("加 "):
        return await _qa_upsert(
            bot,
            event,
            ctx,
            scope_type="group",
            scope_id=group_id,
            scope_label=f"群 {group_id} ",
            update=False,
            value=value,
        )
    if any(
        value == action or value.startswith(f"{action} ")
        for action in ("改", "改问", "改答")
    ):
        return await _qa_upsert(
            bot,
            event,
            ctx,
            scope_type="group",
            scope_id=group_id,
            scope_label=f"群 {group_id} ",
            update=True,
            value=value,
        )
    if value == "删" or value.startswith("删 "):
        return await _qa_delete(
            ctx,
            scope_type="group",
            scope_id=group_id,
            scope_label=f"群 {group_id} ",
            value=value,
        )
    raise InputError("问答参数无效。", example="@Bot 问答 加 精确 <问题> => <答案>")


async def handle_global_qa(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(ctx.command.arguments)
    management_group_id = int(management_group["id"])
    scope_label = f"分组 {management_group['name']} "
    if not value or value == "列表":
        rows = await store.list_qa_entries(
            scope_type="management_group",
            scope_id=management_group_id,
        )
        return _qa_list_text(rows, scope_label=scope_label)
    if value == "加" or value.startswith("加 "):
        return await _qa_upsert(
            bot,
            event,
            ctx,
            scope_type="management_group",
            scope_id=management_group_id,
            scope_label=scope_label,
            update=False,
            value=value,
        )
    if any(
        value == action or value.startswith(f"{action} ")
        for action in ("改", "改问", "改答")
    ):
        return await _qa_upsert(
            bot,
            event,
            ctx,
            scope_type="management_group",
            scope_id=management_group_id,
            scope_label=scope_label,
            update=True,
            value=value,
        )
    if value == "删" or value.startswith("删 "):
        return await _qa_delete(
            ctx,
            scope_type="management_group",
            scope_id=management_group_id,
            scope_label=scope_label,
            value=value,
        )
    raise InputError(
        "全局问答参数无效。",
        example="@Bot 全局问答 项目A 加 精确 <问题> => <答案>",
    )


async def handle_join_verification(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    group_id = int(ctx.target_group_id)
    setting = await store.get_verification_setting(group_id)
    question_count = await store.count_verification_questions(group_id)
    pending_count = await store.count_verification_challenges(group_id)
    value = ctx.command.arguments.strip()
    mode_labels = {"off": "关", "group": "群聊", "private": "私聊"}
    if not value:
        return (
            f"入群验证：{mode_labels[str(setting['mode'])]}\n"
            f"超时：{int(setting['timeout_seconds']) // 60} 分钟\n"
            f"超时重入：{'拒绝' if setting['reject_add_request'] else '允许'}\n"
            f"自定义题：{question_count}（为空时使用随机算术题）\n"
            f"当前待验证：{pending_count}"
        )

    parts = value.split()
    mode = str(setting["mode"])
    timeout_seconds = int(setting["timeout_seconds"])
    reject_add_request = bool(setting["reject_add_request"])
    if parts[0] in {"群聊", "私聊"}:
        if len(parts) > 2:
            raise InputError(
                "入群验证模式格式无效。",
                example="@Bot 入群验证 群聊 5",
            )
        mode = "group" if parts[0] == "群聊" else "private"
        if mode == "group" and await store.is_group_whole_muted(group_id):
            raise InputError(
                "全群禁言期间不允许启用群聊模式入群验证，请改用私聊模式。"
            )
        if len(parts) == 2:
            timeout_seconds = _parse_int(
                parts[1],
                name="验证分钟数",
                minimum=1,
                maximum=60,
                example="@Bot 入群验证 私聊 5",
            ) * 60
        prompt = f"将入群验证设为{parts[0]}模式，超时 {timeout_seconds // 60} 分钟"
    elif parts == ["关"]:
        mode = "off"
        prompt = f"将关闭群 {group_id} 的入群验证，并放行 {pending_count} 名待验证成员"
    elif len(parts) == 2 and parts[0] == "重入" and parts[1] in {"允许", "拒绝"}:
        reject_add_request = parts[1] == "拒绝"
        prompt = f"将验证超时后的重新申请设为{parts[1]}"
    else:
        raise InputError(
            "入群验证参数无效。",
            example="@Bot 入群验证 [群聊 5|私聊 5|关|重入 允许]",
        )

    return await _save_draft(
        ctx,
        action="join_verification_update",
        payload={
            "command": ctx.command,
            "mode": mode,
            "timeout_seconds": timeout_seconds,
            "reject_add_request": reject_add_request,
        },
        prompt=prompt,
    )


async def handle_capacity(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    group = await bot.get_group_info(group_id=int(ctx.target_group_id), no_cache=True)
    threshold = _parse_int(
        ctx.command.arguments.strip(), name="容量阈值", minimum=1,
        maximum=int(group.max_member_count), example="@Bot 容量 480",
    )
    await _start_write(ctx)
    await store.set_capacity_threshold(int(ctx.target_group_id), threshold)
    await _finish_write(ctx, outcome="success", detail=f"threshold={threshold}")
    management_group_id, entry_group_id = await _entry_group_for_target(
        int(ctx.target_group_id)
    )
    if entry_group_id == int(ctx.target_group_id):
        await monitor_capacity(
            bot,
            requested_group_id=int(ctx.target_group_id),
            management_group_id=management_group_id,
        )
    return f"已设置容量阈值为 {threshold} 人"


async def handle_entry_group(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    if ctx.command.arguments.strip():
        raise InputError("入口命令不接受参数。")
    return await _save_draft(
        ctx,
        action="entry_group",
        payload={"command": ctx.command},
        prompt=f"将群 {ctx.target_group_id} 设为唯一入口群",
    )


async def handle_audit(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    value = ctx.command.arguments.strip()
    if value and len(value) == 12 and all(c in "0123456789ABCDEFabcdef" for c in value):
        rows = await store.list_audit_logs(operation_id=value.upper(), limit=1)
        if not rows:
            return "没有找到该操作编号的审计记录。"
        row = rows[0]
        detail = str(row.get("detail") or "").strip()
        return "\n".join(
            (
                f"操作编号：{row['operation_id']}",
                f"动作：{row['action']} · 结果：{row['outcome']}",
                f"操作者：{row['actor_id']} · 目标群：{row['target_group_id'] or '无'}",
                f"时间：{format_timestamp(int(row['created_at']), plugin_config.timezone)}",
                f"详情：{detail or '无'}",
            )
        )
    limit = 20 if not value else _parse_int(value, name="审计数量", minimum=1, maximum=50)
    rows = await store.list_audit_logs(group_id=ctx.target_group_id, limit=limit)
    if not rows:
        return "没有审计记录"
    return "\n".join(
        f"#{row['id']} {format_timestamp(int(row['created_at']), plugin_config.timezone)} "
        f"{row['action']} · {row['outcome']} · 操作者 {row['actor_id']}"
        for row in rows
    )


async def handle_help(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    return build_help_text(
        ctx.actor_role,
        management_entry=ctx.command.is_management_entry,
        private_chat=bool(ctx.parameters.get("private_chat")),
        topic=ctx.command.arguments.strip(),
    )


async def handle_blacklist_remove(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    user_id = _qq_target(
        ctx,
        value,
        example="@Bot 解黑 <QQ号|@成员>",
    )
    ctx.target_user_id = user_id
    return await _save_draft(
        ctx,
        action="blacklist_remove",
        payload={
            "command": ctx.command,
            "management_group_id": int(management_group["id"]),
            "management_group_name": str(management_group["name"]),
        },
        prompt=f"将从分组 {management_group['name']} 的黑名单移除 {user_id}",
    )


async def _global_word_operation(bot: Bot, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    management_group_id = int(management_group["id"])
    if not value:
        rows = [
            row
            for row in await store.list_forbidden_words(
                management_group_id=management_group_id
            )
            if int(row["group_id"]) == 0
        ]
        return f"分组 {management_group['name']} 统一违禁词：" + (
            "、".join(str(row["word"]) for row in rows) or "无"
        )
    operator, separator, word = value.partition(" ")
    if operator not in {"+", "-"} or not separator or not word.strip():
        raise InputError("全局违禁词格式无效。", example="@Bot 全局违禁词 + 广告")
    word = word.strip()
    normalized = normalize_forbidden_text(word)
    if not normalized:
        raise InputError("违禁词归一化后不能为空。")
    await _start_write(ctx)
    if operator == "+":
        await store.add_forbidden_word(
            group_id=0,
            word=word,
            normalized_word=normalized,
            added_by=ctx.actor_id,
            management_group_id=management_group_id,
        )
        result = f"已为分组 {management_group['name']} 添加统一违禁词：{word}"
    else:
        deleted = await store.delete_forbidden_word(
            group_id=0,
            normalized_word=normalized,
            management_group_id=management_group_id,
        )
        result = f"已删除分组统一违禁词：{word}（{deleted} 条规则）"
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success", detail=f"operation={operator};normalized_length={len(normalized)}")
    return result


async def handle_global_forbidden_words(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    return await _global_word_operation(bot, ctx)


async def handle_global_sync(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    management_group_id = int(management_group["id"])
    settings = await store.get_global_settings(management_group_id)
    if not value:
        return f"分组 {management_group['name']} 违禁词同步：{'开' if settings['forbidden_sync_enabled'] else '关'}"
    if value not in {"开", "关"}:
        raise InputError("全局同步只接受“开”或“关”。")
    await _start_write(ctx)
    await store.update_global_settings(
        management_group_id,
        forbidden_sync_enabled=value == "开",
    )
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success", detail=f"enabled={value == '开'}")
    return (
        f"已开启分组 {management_group['name']} 的违禁词同步"
        if value == "开"
        else f"已关闭分组 {management_group['name']} 的违禁词同步"
    )


async def handle_global_lock(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    management_group_id = int(management_group["id"])
    group_ids = _management_group_targets(management_group_id)
    minutes = _parse_int(value, name="锁群分钟数", minimum=1, maximum=1440, example="@Bot 全局锁群 [分组] 5")
    return await _save_draft(
        ctx,
        action="global_lock",
        payload={
            "command": ctx.command,
            "minutes": minutes,
            "management_group_id": management_group_id,
            "management_group_name": str(management_group["name"]),
        },
        prompt=f"将锁定分组 {management_group['name']} 的 {len(group_ids)} 个目标群 {minutes} 分钟",
    )


async def handle_global_unlock(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    if value:
        raise InputError("全局解锁只接受可选分组名。")
    group_ids = _management_group_targets(int(management_group["id"]))
    await _start_write(ctx)
    result = await unlock_all_groups(bot, group_ids=group_ids)
    outcome = "success" if not result.failed else "platform_failure"
    await _finish_write(ctx, outcome=outcome, detail=f"success={len(result.succeeded)};failed={len(result.failed)}")
    return f"已解锁分组 {management_group['name']}：{len(result.succeeded)}群成功，{len(result.failed)}群失败"


async def handle_global_welcome(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    management_group_id = int(management_group["id"])
    settings = await store.get_global_settings(management_group_id)
    if not value:
        return f"分组 {management_group['name']} 欢迎语：{'开' if settings['welcome_enabled'] else '关'}；正文：{settings['welcome_text'] or '未设置'}"
    await _start_write(ctx)
    if value == "关":
        await store.update_global_settings(management_group_id, welcome_enabled=False)
        result = f"已关闭分组 {management_group['name']} 的欢迎语"
    elif value == "开":
        if not str(settings["welcome_text"]):
            await _finish_write(ctx, outcome="parameter_error", detail="welcome_text_missing")
            raise InputError("尚未保存欢迎语正文。")
        await store.update_global_settings(management_group_id, welcome_enabled=True)
        result = f"已开启分组 {management_group['name']} 的欢迎语"
    else:
        if len(value) > 500:
            await _finish_write(ctx, outcome="parameter_error", detail="welcome_text_too_long")
            raise InputError("欢迎语正文不能超过 500 字。")
        await store.update_global_settings(
            management_group_id,
            welcome_text=value,
            welcome_enabled=True,
        )
        result = f"已更新并开启分组 {management_group['name']} 的欢迎语"
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success")
    return result


async def handle_entry_alert(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    management_group_id = int(management_group["id"])
    settings = await store.get_global_settings(management_group_id)
    entry = await store.get_website_entry_group(management_group_id)
    if (
        entry is None
        and management_group_id == DEFAULT_MANAGEMENT_GROUP_ID
        and plugin_config.website_entry_group_id
        in target_group_ids(DEFAULT_MANAGEMENT_GROUP_ID)
    ):
        entry = plugin_config.website_entry_group_id
    if not value:
        last = None
        threshold = None
        if entry is not None:
            group_setting = await store.get_group_setting(entry)
            if group_setting:
                last = group_setting["last_capacity_alert_at"]
                threshold = group_setting["capacity_alert_threshold"]
        return (
            f"入口告警：{'开' if settings['entry_alert_enabled'] else '关'}\n"
            f"入口群：{entry or '未设置'}\n"
            f"阈值：{threshold if threshold is not None else '自动'}\n"
            f"最近告警：{format_timestamp(int(last), plugin_config.timezone) if last else '从未'}"
        )
    if value not in {"开", "关"}:
        raise InputError("入口告警只接受“开”或“关”。")
    if value == "开" and entry is None:
        raise InputError("开启入口告警前必须先设置入口群。")
    await _start_write(ctx)
    await store.update_global_settings(
        management_group_id,
        entry_alert_enabled=value == "开",
    )
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success", detail=f"enabled={value == '开'}")
    if value == "开" and entry is not None:
        await monitor_capacity(
            bot,
            requested_group_id=entry,
            management_group_id=management_group_id,
        )
    return f"已{'开启' if value == '开' else '关闭'}分组 {management_group['name']} 的入口群容量告警"


async def handle_global_stats(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    if value:
        raise InputError("全局统计只接受可选分组名。")
    group_ids = _management_group_targets(int(management_group["id"]))
    total_members = 0
    succeeded = 0
    failed: list[int] = []
    for group_id in sorted(group_ids):
        try:
            group = await bot.get_group_info(group_id=group_id, no_cache=True)
        except Exception:
            failed.append(group_id)
        else:
            succeeded += 1
            total_members += int(group.member_count)
    violations = sum(
        [
            await store.count_active_violations(group_id=group_id)
            for group_id in group_ids
        ]
    )
    return (
        f"分组统计：{management_group['name']}\n目标群：{len(group_ids)}（成功 {succeeded}，失败 {len(failed)}）\n"
        f"已获取总人数：{total_members}\n有效违规总数：{violations}"
        + (f"\n失败群：{'、'.join(map(str, failed))}" if failed else "")
    )


async def handle_scan_all(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    if value:
        raise InputError("全扫只接受可选分组名。")
    group_ids = _management_group_targets(int(management_group["id"]))
    succeeded = 0
    failed: list[int] = []
    for group_id in sorted(group_ids):
        try:
            await scan_group(bot, group_id)
        except Exception:
            failed.append(group_id)
        else:
            succeeded += 1
    return f"分组 {management_group['name']} 全扫完成：{succeeded}群成功，{len(failed)}群失败" + (f"\n失败群：{'、'.join(map(str, failed))}" if failed else "")


async def handle_switch_advice(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    if value:
        raise InputError("换群只接受可选分组名。")
    try:
        return await build_switch_advice(
            bot,
            management_group_id=int(management_group["id"]),
        )
    except ValueError as error:
        raise InputError(str(error)) from error


async def handle_management_groups(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    parts = ctx.command.arguments.split()
    if not parts:
        groups = await store.list_management_groups()
        assignments = await store.list_management_group_assignments()
        aliases = {
            int(row["group_id"]): str(row["alias"])
            for row in await store.list_group_aliases()
        }
        members: dict[int, list[int]] = {
            int(group["id"]): [] for group in groups
        }
        for group_id in sorted(target_group_ids()):
            management_group_id = assignments.get(
                group_id,
                DEFAULT_MANAGEMENT_GROUP_ID,
            )
            members.setdefault(management_group_id, []).append(group_id)
        lines = ["管理分组："]
        for group in groups:
            management_group_id = int(group["id"])
            labels = [
                f"{aliases.get(group_id, '-')}({group_id})"
                for group_id in members.get(management_group_id, [])
            ]
            primary_label = "（主分组）" if bool(group["is_primary"]) else ""
            lines.append(
                f"{group['name']}{primary_label}：{'、'.join(labels) or '无群'}"
            )
        return "\n".join(lines)

    action = parts[0]
    if action == "主分组":
        if len(parts) == 1:
            primary = await store.get_primary_management_group()
            return f"当前主分组：{primary['name']}"
        if len(parts) != 2:
            raise InputError(
                "主分组格式无效。",
                example="@Bot 管理分组 主分组 <名称>",
            )
        selected = await store.get_management_group_by_name(parts[1])
        if selected is None:
            raise InputError("管理分组不存在。")
        await _start_write(ctx, "management_group_primary")
        await store.set_primary_management_group(int(selected["id"]))
        await _finish_write(
            ctx,
            outcome="success",
            detail=f"management_group_id={selected['id']}",
        )
        return f"已将 {selected['name']} 设为主分组；省略分组名的跨群命令将只作用于该分组"

    if action == "新建" and len(parts) == 2:
        name = _validate_management_group_name(parts[1])
        if await store.get_management_group_by_name(name) is not None:
            raise InputError("管理分组已存在。")
        await _start_write(ctx, "management_group_create")
        management_group_id = await store.create_management_group(name, ctx.actor_id)
        await permissions.refresh_management_groups()
        await policy_cache.safe_refresh(bot)
        await _finish_write(
            ctx,
            outcome="success",
            detail=f"management_group_id={management_group_id}",
        )
        return f"已新建管理分组：{name}"

    if action == "删除" and len(parts) == 2:
        selected = await store.get_management_group_by_name(parts[1])
        if selected is None:
            raise InputError("管理分组不存在。")
        management_group_id = int(selected["id"])
        if management_group_id == DEFAULT_MANAGEMENT_GROUP_ID:
            raise InputError("默认管理分组不能删除。")
        if bool(selected["is_primary"]):
            raise InputError("主分组不能删除，请先切换主分组。")
        if _management_group_targets(management_group_id):
            raise InputError("管理分组仍有受管群，请先移群。")
        await _start_write(ctx, "management_group_delete")
        assignments = await store.list_management_group_assignments()
        stale_group_ids = [
            group_id
            for group_id, assigned_management_group_id in assignments.items()
            if assigned_management_group_id == management_group_id
            and group_id not in target_group_ids()
        ]
        for group_id in stale_group_ids:
            await store.set_group_management_group(
                group_id=group_id,
                management_group_id=DEFAULT_MANAGEMENT_GROUP_ID,
                actor_id=ctx.actor_id,
            )
        deleted = await store.delete_management_group(management_group_id)
        await permissions.refresh_management_groups()
        await policy_cache.safe_refresh(bot)
        await _finish_write(
            ctx,
            outcome="success",
            detail=f"deleted={deleted};stale_assignments={len(stale_group_ids)}",
        )
        return f"已删除管理分组：{selected['name']}"

    if action == "加群" and len(parts) == 3:
        selected = await store.get_management_group_by_name(parts[1])
        if selected is None:
            raise InputError("管理分组不存在。")
        group_id = await _resolve_managed_group_token(parts[2])
        management_group_id = int(selected["id"])
        await _start_write(ctx, "management_group_assign")
        await store.set_group_management_group(
            group_id=group_id,
            management_group_id=management_group_id,
            actor_id=ctx.actor_id,
        )
        await permissions.refresh_management_groups()
        await policy_cache.safe_refresh(bot)
        await _finish_write(
            ctx,
            outcome="success",
            detail=f"management_group_id={management_group_id};group_id={group_id}",
        )
        return f"已将群 {group_id} 加入管理分组 {selected['name']}"

    if action == "移群" and len(parts) == 2:
        group_id = await _resolve_managed_group_token(parts[1])
        await _start_write(ctx, "management_group_unassign")
        await store.set_group_management_group(
            group_id=group_id,
            management_group_id=DEFAULT_MANAGEMENT_GROUP_ID,
            actor_id=ctx.actor_id,
        )
        await permissions.refresh_management_groups()
        await policy_cache.safe_refresh(bot)
        await _finish_write(
            ctx,
            outcome="success",
            detail=f"group_id={group_id}",
        )
        return f"已将群 {group_id} 移回默认管理分组"

    raise InputError(
        "管理分组格式无效。",
        example="@Bot 管理分组 主分组 项目A",
    )


async def handle_groups(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    aliases = {int(row["group_id"]): str(row["alias"]) for row in await store.list_group_aliases()}
    assignments = await store.list_management_group_assignments()
    management_group_names = {
        int(row["id"]): str(row["name"])
        for row in await store.list_management_groups()
    }
    groups = await bot.get_group_list(no_cache=True)
    visible = []
    for group in groups:
        group_id = int(group.group_id)
        if group_id not in target_group_ids():
            continue
        if ctx.actor_role not in {"owner", "super_admin"}:
            try:
                role = await permissions.role_for_group(
                    bot, ctx.actor_id, group_id
                )
            except Exception:
                continue
            if role not in {"group_owner", "admin"}:
                continue
        management_group_id = assignments.get(
            group_id,
            DEFAULT_MANAGEMENT_GROUP_ID,
        )
        management_group_name = management_group_names.get(
            management_group_id,
            DEFAULT_MANAGEMENT_GROUP_NAME,
        )
        visible.append(
            f"{management_group_name} · {aliases.get(group_id, '-')} · "
            f"{group.group_name}（{group_id}）"
        )
    return "可管理群：\n" + ("\n".join(visible) or "无")


async def handle_blacklist(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    limit = 20 if not value else _parse_int(value, name="数量", minimum=1, maximum=100)
    rows = await store.list_blacklist(
        limit,
        management_group_id=int(management_group["id"]),
    )
    if not rows:
        return f"分组 {management_group['name']} 的黑名单为空"
    return f"分组 {management_group['name']} 黑名单：\n" + "\n".join(
        f"{row['user_id']} · {row['reason'] or '未填写原因'} · 操作者 {row['added_by']} · "
        f"{format_timestamp(int(row['created_at']), plugin_config.timezone)}"
        for row in rows
    )


async def handle_blacklist_clear(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group, value = await _split_management_scope(
        ctx.command.arguments
    )
    if value:
        raise InputError("清空黑名单只接受可选分组名。")
    return await _save_draft(
        ctx,
        action="blacklist_clear",
        payload={
            "command": ctx.command,
            "management_group_id": int(management_group["id"]),
            "management_group_name": str(management_group["name"]),
        },
        prompt=f"将清空分组 {management_group['name']} 的全部黑名单规则（不会恢复成员）",
    )


async def handle_group_alias(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    parts = ctx.command.arguments.split()
    if not parts:
        rows = await store.list_group_aliases()
        return "群别名：\n" + ("\n".join(f"{row['group_id']} = {row['alias']}" for row in rows) or "无")
    if len(parts) == 2 and parts[0] == "删" and parts[1].isdecimal():
        group_id = int(parts[1])
        action = "group_alias_delete"
        payload = {"command": ctx.command, "group_id": group_id}
        prompt = f"将删除群 {group_id} 的别名"
    elif len(parts) == 2 and parts[0].isdecimal():
        group_id = int(parts[0])
        if group_id not in target_group_ids():
            raise InputError("群号不在受管目标群中。")
        alias = validate_alias(parts[1])
        action = "group_alias_set"
        payload = {"command": ctx.command, "group_id": group_id, "alias": alias}
        prompt = f"将群 {group_id} 的别名设为 {alias}"
    else:
        raise InputError("群别名格式无效。", example="@Bot 群别名 <群号> <别名>")
    return await _save_draft(ctx, action=action, payload=payload, prompt=prompt)


async def handle_super_admins(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    parts = ctx.command.arguments.split()
    if not parts and not ctx.mentions:
        database_ids = {int(row["user_id"]) for row in await store.list_super_admins()}
        baseline = {int(user_id) for user_id in plugin_config.super_admin_user_ids}
        effective = sorted(baseline | database_ids)
        return (
            f"有效超管：{'、'.join(map(str, effective)) or '无'}\n"
            f"配置基线：{'、'.join(map(str, sorted(baseline))) or '无'}\n"
            f"数据库增补：{'、'.join(map(str, sorted(database_ids))) or '无'}"
        )
    if ctx.actor_role != "owner":
        from .interaction import PermissionDenied

        raise PermissionDenied("只有主人可以增删数据库超管。")
    if len(parts) not in {1, 2} or not parts or parts[0] not in {"加", "删"}:
        raise InputError("超管格式无效。", example="@Bot 超管 加 <QQ号|@成员>")
    user_id = _qq_target(
        ctx,
        parts[1] if len(parts) == 2 else "",
        example="@Bot 超管 加 <QQ号|@成员>",
    )
    ctx.target_user_id = user_id
    if user_id == int(plugin_config.owner_user_id):
        raise InputError("不能修改主人身份。")
    if parts[0] == "删" and user_id in plugin_config.super_admin_user_ids:
        raise InputError("配置基线超管不能通过聊天删除。")
    action = "super_admin_add" if parts[0] == "加" else "super_admin_delete"
    return await _save_draft(
        ctx,
        action=action,
        payload={"command": ctx.command, "user_id": user_id},
        prompt=f"将{parts[0]}数据库超管 {user_id}",
    )


async def handle_response_blocked_users(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    parts = ctx.command.arguments.split()
    if not parts and not ctx.mentions:
        user_ids = await response_blocks.user_ids()
        return (
            "响应屏蔽对象："
            f"{'、'.join(map(str, user_ids)) if user_ids else '无'}"
        )
    if (
        len(parts) not in {1, 2}
        or not parts
        or parts[0] not in {"加", "删"}
    ):
        raise InputError(
            "屏蔽对象格式无效。",
            example="@Bot 屏蔽对象 加 <QQ号|@成员>",
        )

    user_id = _qq_target(
        ctx,
        parts[1] if len(parts) == 2 else "",
        example="@Bot 屏蔽对象 加 <QQ号|@成员>",
    )
    ctx.target_user_id = user_id
    if parts[0] == "加":
        if user_id == int(plugin_config.owner_user_id):
            raise InputError("不能屏蔽主人。")
        if user_id == ctx.actor_id:
            raise InputError("不能屏蔽自己。")
        if user_id == int(bot.self_id):
            raise InputError("不能屏蔽当前 Bot。")

    action = "response_block_add" if parts[0] == "加" else "response_block_remove"
    return await _save_draft(
        ctx,
        action=action,
        payload={"command": ctx.command, "user_id": user_id},
        prompt=f"将{parts[0]}响应屏蔽对象 {user_id}",
    )


async def confirm_blacklist_add(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id = int(ctx.target_user_id)
    await _validate_target(bot, ctx, user_id)
    management_group_id = int(ctx.parameters["management_group_id"])
    management_group_name = str(ctx.parameters["management_group_name"])
    current_management_group_id = await store.management_group_for_group(
        int(ctx.target_group_id)
    )
    if current_management_group_id != management_group_id:
        raise InputError("目标群的管理分组已变化，请重新发起拉黑操作。")
    await _start_write(ctx, "blacklist_add")
    reason = str(ctx.parameters["reason"])
    await store.add_blacklist(
        user_id,
        reason,
        ctx.actor_id,
        management_group_id=management_group_id,
    )
    await policy_cache.safe_refresh(bot)
    succeeded = 0
    failed = 0
    failed_groups: list[int] = []
    for group_id in sorted(_management_group_targets(management_group_id)):
        try:
            await bot.kick_group_member(group_id=group_id, user_id=user_id, reject_add_request=True)
        except Exception:
            failed += 1
            failed_groups.append(group_id)
        else:
            succeeded += 1
    outcome = "success" if not failed else "platform_failure"
    await _finish_write(ctx, outcome=outcome, detail=f"succeeded={succeeded};failed={failed};failed_groups={failed_groups[:10]}")
    return f"已在分组 {management_group_name} 拉黑 {user_id}：{succeeded}群成功，{failed}群失败"


async def confirm_blacklist_remove(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group_id = int(ctx.parameters["management_group_id"])
    management_group_name = str(ctx.parameters["management_group_name"])
    await _start_write(ctx, "blacklist_remove")
    removed = await store.remove_blacklist(
        int(ctx.target_user_id),
        management_group_id=management_group_id,
    )
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success", detail=f"removed={removed}")
    return (
        f"已从分组 {management_group_name} 黑名单移除：{ctx.target_user_id}"
        if removed
        else f"{ctx.target_user_id} 不在分组 {management_group_name} 的黑名单中"
    )


async def _confirm_admin_change(bot: Bot, ctx: CommandContext, *, is_set: bool) -> str:
    user_id = int(ctx.target_user_id)
    await _validate_target(bot, ctx, user_id)
    await _start_write(ctx, "set_admin" if is_set else "unset_admin")
    try:
        await bot.set_group_member_admin(group_id=int(ctx.target_group_id), user_id=user_id, is_set=is_set)
    except Exception as error:
        await _finish_write(ctx, outcome="platform_failure", detail=f"error={type(error).__name__}")
        raise PlatformFailure("平台拒绝修改管理员身份。") from error
    await _finish_write(ctx, outcome="success")
    return f"已{'设置' if is_set else '撤销'}管理员：{user_id}"


async def confirm_set_admin(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    return await _confirm_admin_change(bot, ctx, is_set=True)


async def confirm_unset_admin(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    return await _confirm_admin_change(bot, ctx, is_set=False)


async def confirm_cleanup(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    await _start_write(ctx, "cleanup")
    result = await scan_group(bot, int(ctx.target_group_id))
    execution = await execute_member_cleanup(
        bot,
        result,
        inactive_days=int(ctx.parameters["days"]),
        max_level=int(ctx.parameters["max_level"]),
        allowed_user_ids={int(value) for value in ctx.parameters["candidate_ids"]},
    )
    outcome = "success" if not execution.failures else "platform_failure"
    await _finish_write(ctx, outcome=outcome, detail=f"attempted={len(execution.selected)};removed={len(execution.removed_user_ids)};failed={len(execution.failures)}")
    return format_cleanup_execution(
        result,
        execution,
        inactive_days=int(ctx.parameters["days"]),
        max_level=int(ctx.parameters["max_level"]),
        mode="人工",
        reference=ctx.operation_id,
    )


async def confirm_entry_group(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group_id = await store.management_group_for_group(
        int(ctx.target_group_id)
    )
    await _start_write(ctx, "entry_group")
    await store.set_website_entry_group(
        int(ctx.target_group_id),
        management_group_id=management_group_id,
    )
    await _finish_write(ctx, outcome="success")
    await monitor_capacity(
        bot,
        requested_group_id=int(ctx.target_group_id),
        management_group_id=management_group_id,
    )
    return f"已将群 {ctx.target_group_id} 设为所在管理分组的入口群"


async def confirm_auto_cleanup(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    await _start_write(ctx, "auto_cleanup_enable")
    await store.set_auto_cleanup_setting(
        group_id=int(ctx.target_group_id), enabled=True,
        inactive_days=int(ctx.parameters["days"]), max_level=int(ctx.parameters["max_level"]),
    )
    await _finish_write(ctx, outcome="success")
    return f"已开启自动清理：{ctx.parameters['days']} 天、等级 ≤ {ctx.parameters['max_level']}"


async def confirm_join_verification(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    group_id = int(ctx.target_group_id)
    mode = str(ctx.parameters["mode"])
    timeout_seconds = int(ctx.parameters["timeout_seconds"])
    reject_add_request = bool(ctx.parameters["reject_add_request"])
    if mode != "off":
        if mode == "group" and await store.is_group_whole_muted(group_id):
            raise InputError(
                "全群禁言期间不允许启用群聊模式入群验证，请改用私聊模式。"
            )
        try:
            bot_member = await bot.get_group_member_info(
                group_id=group_id,
                user_id=int(bot.self_id),
                no_cache=True,
            )
        except Exception as error:
            raise PlatformFailure(
                "无法确认 Bot 在目标群的权限，未启用入群验证。"
            ) from error
        if str(getattr(bot_member, "role", "member")) not in {"owner", "admin"}:
            raise PermissionDenied(
                "Bot 必须是目标群管理员或群主，才能启用入群验证。"
            )
    await _start_write(ctx, "join_verification_update")
    await store.set_verification_setting(
        group_id=group_id,
        mode=mode,
        timeout_seconds=timeout_seconds,
        reject_add_request=reject_add_request,
        updated_by=ctx.actor_id,
    )
    cancelled = 0
    if mode == "off":
        from .verification import cancel_group_verifications

        cancelled = await cancel_group_verifications(bot, group_id)
    await _finish_write(
        ctx,
        outcome="success",
        detail=(
            f"mode={mode};timeout_seconds={timeout_seconds};"
            f"reject_add_request={reject_add_request};cancelled={cancelled}"
        ),
    )
    labels = {"off": "关闭", "group": "群聊", "private": "私聊"}
    if mode == "off":
        return f"已关闭入群验证，放行 {cancelled} 名待验证成员"
    return (
        f"已更新入群验证：{labels[mode]}模式，{timeout_seconds // 60} 分钟，"
        f"超时重入{'拒绝' if reject_add_request else '允许'}"
    )


async def confirm_group_alias_set(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    group_id = int(ctx.parameters["group_id"])
    alias = str(ctx.parameters["alias"])
    await _start_write(ctx, "group_alias_set")
    try:
        await store.set_group_alias(group_id, alias, ctx.actor_id)
    except Exception as error:
        await _finish_write(ctx, outcome="storage_failure", detail=f"error={type(error).__name__}")
        raise InputError("别名已被其他群使用。") from error
    await permissions.refresh_aliases()
    await _finish_write(ctx, outcome="success")
    return f"已设置群别名：{group_id} = {alias}"


async def confirm_group_alias_delete(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    group_id = int(ctx.parameters["group_id"])
    await _start_write(ctx, "group_alias_delete")
    deleted = await store.delete_group_alias(group_id)
    await permissions.refresh_aliases()
    await _finish_write(ctx, outcome="success", detail=f"deleted={deleted}")
    return f"已删除群 {group_id} 的别名" if deleted else f"群 {group_id} 没有别名"


async def confirm_super_admin_add(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id = int(ctx.parameters["user_id"])
    await _start_write(ctx, "super_admin_add")
    await store.add_super_admin(user_id, ctx.actor_id)
    await permissions.refresh_super_admins()
    await _finish_write(ctx, outcome="success")
    return f"已添加超管：{user_id}"


async def confirm_super_admin_delete(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    user_id = int(ctx.parameters["user_id"])
    if user_id in plugin_config.super_admin_user_ids:
        raise InputError("配置基线超管不能通过聊天删除。")
    await _start_write(ctx, "super_admin_delete")
    deleted = await store.remove_super_admin(user_id)
    await permissions.refresh_super_admins()
    await _finish_write(ctx, outcome="success", detail=f"deleted={deleted}")
    return f"已删除数据库超管：{user_id}" if deleted else f"{user_id} 不是数据库增补超管"


async def confirm_response_block_add(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    user_id = int(ctx.parameters["user_id"])
    if user_id == int(plugin_config.owner_user_id):
        raise InputError("不能屏蔽主人。")
    if user_id == ctx.actor_id:
        raise InputError("不能屏蔽自己。")
    if user_id == int(bot.self_id):
        raise InputError("不能屏蔽当前 Bot。")

    await _start_write(ctx, "response_block_add")
    added = await store.add_response_blocked_user(user_id, ctx.actor_id)
    await response_blocks.refresh()
    await _finish_write(ctx, outcome="success", detail=f"added={added}")
    if added:
        return f"已添加响应屏蔽对象：{user_id}"
    return f"响应屏蔽对象已存在：{user_id}"


async def confirm_response_block_remove(
    bot: Bot,
    event: MessageEvent,
    ctx: CommandContext,
) -> str:
    user_id = int(ctx.parameters["user_id"])
    await _start_write(ctx, "response_block_remove")
    removed = await store.remove_response_blocked_user(user_id)
    await response_blocks.refresh()
    await _finish_write(ctx, outcome="success", detail=f"removed={removed}")
    if removed:
        return f"已移除响应屏蔽对象：{user_id}"
    return f"响应屏蔽对象不存在：{user_id}"


async def confirm_global_lock(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group_id = int(ctx.parameters["management_group_id"])
    management_group_name = str(ctx.parameters["management_group_name"])
    await _start_write(ctx, "global_lock")
    result = await lock_all_groups(
        bot,
        minutes=int(ctx.parameters["minutes"]),
        actor_id=ctx.actor_id,
        group_ids=_management_group_targets(management_group_id),
    )
    outcome = "success" if not result.failed else "platform_failure"
    await _finish_write(ctx, outcome=outcome, detail=f"success={len(result.succeeded)};failed={len(result.failed)};failed_groups={list(result.failed)[:10]}")
    return f"已锁定分组 {management_group_name}：{len(result.succeeded)}群成功，{len(result.failed)}群失败"


async def confirm_blacklist_clear(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    management_group_id = int(ctx.parameters["management_group_id"])
    management_group_name = str(ctx.parameters["management_group_name"])
    await _start_write(ctx, "blacklist_clear")
    deleted = await store.clear_blacklist(management_group_id)
    await policy_cache.safe_refresh(bot)
    await _finish_write(ctx, outcome="success", detail=f"deleted={deleted}")
    return f"已清空分组 {management_group_name} 黑名单：删除 {deleted} 条规则"


HANDLERS: dict[str, Handler] = {
    "recall": handle_recall,
    "mute": handle_mute,
    "kick": handle_kick,
    "blacklist_add": handle_blacklist_add,
    "set_admin": handle_set_admin,
    "unset_admin": handle_unset_admin,
    "title_request": handle_title_request,
    "warn": handle_warn,
    "violations": handle_violations,
    "revoke_warning": handle_revoke_warning,
    "forbidden_words": handle_forbidden_words,
    "whitelist": handle_whitelist,
    "lock_group": handle_lock_group,
    "unlock_group": handle_unlock_group,
    "cleanup": handle_cleanup,
    "auto_cleanup": handle_auto_cleanup,
    "join_verification": handle_join_verification,
    "title_request_settings": handle_title_request_settings,
    "status": handle_status,
    "members": handle_members,
    "scan": handle_scan,
    "analysis": handle_analysis,
    "export": handle_export,
    "qa": handle_qa,
    "settings": handle_settings,
    "capacity": handle_capacity,
    "entry_group": handle_entry_group,
    "audit": handle_audit,
    "help": handle_help,
    "blacklist_remove": handle_blacklist_remove,
    "global_qa": handle_global_qa,
    "global_forbidden_words": handle_global_forbidden_words,
    "global_sync": handle_global_sync,
    "global_lock": handle_global_lock,
    "global_unlock": handle_global_unlock,
    "global_welcome": handle_global_welcome,
    "entry_alert": handle_entry_alert,
    "global_stats": handle_global_stats,
    "scan_all": handle_scan_all,
    "switch_advice": handle_switch_advice,
    "groups": handle_groups,
    "management_groups": handle_management_groups,
    "blacklist": handle_blacklist,
    "blacklist_clear": handle_blacklist_clear,
    "group_alias": handle_group_alias,
    "super_admins": handle_super_admins,
    "response_blocked_users": handle_response_blocked_users,
}

CONFIRM_HANDLERS: dict[str, Handler] = {
    "blacklist_add": confirm_blacklist_add,
    "blacklist_remove": confirm_blacklist_remove,
    "cleanup": confirm_cleanup,
    "set_admin": confirm_set_admin,
    "unset_admin": confirm_unset_admin,
    "entry_group": confirm_entry_group,
    "auto_cleanup_enable": confirm_auto_cleanup,
    "join_verification_update": confirm_join_verification,
    "group_alias_set": confirm_group_alias_set,
    "group_alias_delete": confirm_group_alias_delete,
    "super_admin_add": confirm_super_admin_add,
    "super_admin_delete": confirm_super_admin_delete,
    "response_block_add": confirm_response_block_add,
    "response_block_remove": confirm_response_block_remove,
    "global_lock": confirm_global_lock,
    "blacklist_clear": confirm_blacklist_clear,
}
