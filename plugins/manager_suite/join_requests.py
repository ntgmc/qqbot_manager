from __future__ import annotations

import re
from typing import Any

from nonebot import logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupJoinRequestEvent, MessageEvent
from nonebot.adapters.milky.message import MessageSegment

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import (
    CommandContext,
    InputError,
    PermissionDenied,
    PlatformFailure,
    new_operation_id,
    role_allows,
)
from plugins.bot_core.permissions import permissions
from .qa import compile_qa_regex, match_answer_regex


FAILURE_ACTIONS = {
    "忽略": "ignore",
    "提醒": "notify",
    "拒绝": "reject",
    "分组拉黑": "blacklist",
}
FAILURE_LABELS = {value: key for key, value in FAILURE_ACTIONS.items()}


async def handle_join_review(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    from .management import _qq_target, _save_draft

    group_id = int(ctx.target_group_id)
    setting = await store.get_join_review_setting(group_id)
    value = ctx.command.arguments.strip()
    if not value:
        notify = setting["notify_user_id"] or "群主"
        failure = FAILURE_LABELS[setting["failure_action"]]
        if setting["failure_action"] == "notify":
            failure += f" {notify}"
        return (
            f"加群审核：{'开' if setting['enabled'] else '关'}\n"
            f"答案正则：{setting['answer_pattern'] or '未设置'}\n"
            f"未通过：{failure}\n"
            "匹配答案后自动同意；请先在 QQ 设置回答问题并由管理员审核。"
        )

    action, _, arguments = value.partition(" ")
    arguments = arguments.strip()
    if action in {"开", "关"} and not arguments and not ctx.mentions:
        setting["enabled"] = action == "开"
    elif action == "答案" and arguments and not ctx.mentions:
        setting["answer_pattern"] = _validate_pattern(arguments)
    elif action == "未通过":
        failure, _, target = arguments.partition(" ")
        if failure not in FAILURE_ACTIONS:
            raise InputError("未通过策略可选：忽略、提醒、拒绝、分组拉黑。")
        setting["failure_action"] = FAILURE_ACTIONS[failure]
        setting["notify_user_id"] = None
        if failure == "提醒":
            if target.strip() != "群主" or ctx.mentions:
                setting["notify_user_id"] = _qq_target(
                    ctx, target, example="@Bot 加群审核 未通过 提醒 <QQ号|@成员>",
                )
            await _validate_notify_target(bot, group_id, setting["notify_user_id"])
        elif target.strip() or ctx.mentions:
            raise InputError("此未通过策略不接受额外目标。")
    else:
        raise InputError(
            "加群审核参数无效。",
            example="@Bot 加群审核 [开|关|答案 <正则>|未通过 <忽略|提醒 <QQ号|@成员>|提醒 群主|拒绝|分组拉黑>]",
        )

    requires_super_admin = setting["failure_action"] == "blacklist" and value != "关"
    if requires_super_admin and not role_allows(ctx.actor_role, "super_admin"):
        raise PermissionDenied("配置分组拉黑或修改使用分组拉黑的审核规则需要超管权限。")
    if setting["enabled"]:
        _validate_pattern(setting["answer_pattern"])
    failure_label = FAILURE_LABELS[setting["failure_action"]]
    if setting["failure_action"] == "notify":
        failure_label += f" {setting['notify_user_id'] or '群主'}"
    summary = (
        f"将把群 {group_id} 的加群审核设为{'开' if setting['enabled'] else '关'}\n"
        f"答案正则：{setting['answer_pattern'] or '未设置'}\n"
        f"未通过：{failure_label}"
    )
    if requires_super_admin:
        summary += "；黑名单影响本群所属管理分组中的其他群"
    return await _save_draft(
        ctx,
        action="join_review_update",
        payload={
            "command": ctx.command,
            "enabled": bool(setting["enabled"]),
            "answer_pattern": setting["answer_pattern"],
            "failure_action": setting["failure_action"],
            "notify_user_id": setting["notify_user_id"],
            "requires_super_admin": requires_super_admin,
        },
        prompt=summary,
    )


async def confirm_join_review(bot: Bot, event: MessageEvent, ctx: CommandContext) -> str:
    from .management import _finish_write, _start_write

    group_id = int(ctx.target_group_id)
    if ctx.parameters["requires_super_admin"]:
        await permissions.require_role(
            bot, user_id=ctx.actor_id, minimum_role="super_admin",
            group_id=group_id, no_cache=True,
        )
    if ctx.parameters["enabled"]:
        _validate_pattern(ctx.parameters["answer_pattern"])
        member = await bot.get_group_member_info(
            group_id=group_id, user_id=int(bot.self_id), no_cache=True,
        )
        if member.role not in {"admin", "owner"}:
            raise PermissionDenied("Bot 必须是目标群管理员或群主，才能启用加群审核。")
    if ctx.parameters["enabled"] and ctx.parameters["failure_action"] == "notify":
        await _validate_notify_target(bot, group_id, ctx.parameters["notify_user_id"])
    await _start_write(ctx, "join_review_update")
    await store.set_join_review_setting(
        group_id,
        enabled=ctx.parameters["enabled"],
        answer_pattern=ctx.parameters["answer_pattern"],
        failure_action=ctx.parameters["failure_action"],
        notify_user_id=ctx.parameters["notify_user_id"],
        updated_by=ctx.actor_id,
    )
    await _finish_write(
        ctx, outcome="success",
        detail=f"enabled={ctx.parameters['enabled']};failure_action={ctx.parameters['failure_action']}",
    )
    return f"已更新加群审核：{'开' if ctx.parameters['enabled'] else '关'}，未通过时{FAILURE_LABELS[ctx.parameters['failure_action']]}"


def _validate_pattern(value: str) -> str:
    if not value or len(value) > int(plugin_config.qa_max_regex_length):
        raise InputError(f"请设置答案正则，长度不超过 {plugin_config.qa_max_regex_length} 字。")
    try:
        return compile_qa_regex(value).pattern
    except re.error as error:
        raise InputError("答案正则无效。") from error


async def _validate_notify_target(bot: Bot, group_id: int, user_id: int | None) -> int:
    if user_id is None:
        members = await bot.get_group_member_list(group_id=group_id, no_cache=True)
        owner = next((member for member in members if member.role == "owner"), None)
        if owner is None:
            raise PlatformFailure("无法找到目标群群主。")
        return int(owner.user_id)
    member = await bot.get_group_member_info(
        group_id=group_id, user_id=user_id, no_cache=True,
    )
    if member.role not in {"admin", "owner"}:
        raise InputError("提醒对象必须是目标群的管理员或群主。")
    return user_id


def extract_join_answer(comment: str) -> str:
    # QQ may include both the question and answer in the request comment.
    match = re.fullmatch(r"问题[:：][\s\S]*?\n答案[:：]([\s\S]*)", comment.strip())
    return (match.group(1) if match else comment).strip()


async def review_join_request(bot: Bot, event: GroupJoinRequestEvent) -> None:
    from .policy import _safe_auto_audit, policy_cache

    group_id = int(event.data.group_id)
    user_id = int(event.data.initiator_id)
    operation_id = new_operation_id()
    detail = ""
    outcome = "success"
    try:
        setting = await store.get_join_review_setting(group_id)
        if not setting["enabled"]:
            return
        matched = await match_answer_regex(
            setting["answer_pattern"], extract_join_answer(event.data.comment),
        )
        action = "accept" if matched else setting["failure_action"]
        detail = f"action={action};notification_seq={event.data.notification_seq}"
        params: dict[str, Any] = {
            "group_id": group_id,
            "notification_seq": int(event.data.notification_seq),
            "notification_type": "join_request",
            "is_filtered": bool(event.data.is_filtered),
        }
        if matched:
            await bot.accept_group_request(**params)
        elif action == "notify":
            target = await _validate_notify_target(bot, group_id, setting["notify_user_id"])
            await bot.send_group_message(
                group_id=group_id,
                message=[
                    MessageSegment.mention(target),
                    MessageSegment.text(
                        f" 加群申请 {user_id} 的答案未通过，请人工审核。\n"
                        f"申请附言：{event.data.comment[:1000]}\n"
                        "请打开 QQ 群通知，选择该申请后同意或拒绝。"
                    ),
                ],
            )
        elif action in {"reject", "blacklist"}:
            if action == "blacklist":
                if user_id in {
                    int(bot.self_id), int(plugin_config.owner_user_id),
                    *await permissions.effective_super_admin_ids(),
                }:
                    raise PermissionDenied("受保护账号的申请留待人工审核。")
                management_group_id = await store.management_group_for_group(group_id)
                await store.add_blacklist(
                    user_id, "加群答案未通过", int(bot.self_id),
                    management_group_id=management_group_id,
                )
                await policy_cache.safe_refresh(bot)
                detail += f";management_group_id={management_group_id}"
            await bot.reject_group_request(**params, reason="加群答案未通过")
    except Exception as error:
        logger.exception("加群审核失败：group_id={}, user_id={}", group_id, user_id)
        outcome = "platform_failure"
        detail += f";error={type(error).__name__}"
    await _safe_auto_audit(
        bot,
        operation_id=operation_id,
        actor_id=int(bot.self_id), actor_role="bot", action="join_review",
        target_group_id=group_id, target_user_id=user_id,
        outcome=outcome, detail=detail,
    )
