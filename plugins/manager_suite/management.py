from __future__ import annotations

import asyncio
import csv
import json
import time
from pathlib import Path
from typing import Any, Sequence

from nonebot import logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent

from .database import plugin_config, store
from .interaction import (
    COMMAND_SPECS,
    ConflictError,
    DependencyUnavailable,
    InputError,
    ManagementError,
    ManagementSession,
    MessageView,
    PermissionDenied,
    SessionStore,
    build_help_text,
    format_group_target,
    get_command_spec,
    legacy_migration_hint,
    new_operation_id,
    normalize_command_text,
    parse_management_command,
    parse_time_range,
    role_label,
    split_management_text,
    suggest_commands,
)
from .llm_client import LLMClient, LLMNotConfiguredError, LLMResponseError
from .member_stats import (
    build_switch_advice,
    ensure_bot_can_cleanup,
    execute_member_cleanup,
    get_cleanup_candidates,
    get_inactive_members,
    get_protected_user_ids,
    resolve_capacity_threshold,
    scan_group,
    select_cleanup_batch,
)
from .utils import compact_text, format_timestamp


sessions = SessionStore()
llm_client = LLMClient(plugin_config)

INCIDENT_STATUS_LABELS = {
    "open": "待处理",
    "acknowledged": "已接手",
    "resolved": "已解决",
    "false_positive": "误报",
}

AUDIT_ACTION_LABELS = {
    "incident_acknowledged": "接手事件",
    "incident_resolved": "解决事件",
    "incident_false_positive": "标记事件误报",
    "incident_reopened": "重开事件",
    "member_cleanup_requested": "发起成员清理",
    "member_cleanup_rejected": "拒绝成员清理",
    "member_cleanup_approved_and_executed": "批准并执行成员清理",
    "member_cleanup_approval_failed": "清理审批执行失败",
    "manual_member_cleanup_owner_confirmed": "主人确认成员清理",
    "manual_member_cleanup_owner_failed": "主人确认清理失败",
    "automatic_member_cleanup": "自动成员清理",
    "automatic_member_cleanup_failed": "自动成员清理失败",
    "auto_cleanup_setting_changed": "修改自动清理",
    "cleanup_approval_setting_changed": "修改清理审批",
    "capacity_alert_setting_changed": "修改容量阈值",
    "website_entry_group_changed": "修改官网入口群",
    "analyze_messages": "分析群消息",
    "analyze_messages_failed": "分析群消息失败",
    "export_messages": "导出群消息",
    "member_scan": "成员扫描",
}

COMMAND_HANDLER_NAMES = frozenset(
    {
        "home",
        "status",
        "todos",
        "select_group",
        "incidents",
        "incident_show",
        "incident_transition",
        "members",
        "scan",
        "cleanup_preview",
        "cleanup_request",
        "cleanup_confirm",
        "approvals",
        "approval_show",
        "approval_review",
        "analysis",
        "export",
        "settings",
        "capacity_setting",
        "entry_setting",
        "approval_setting",
        "auto_cleanup_setting",
        "switch_advice",
        "audit",
        "help",
        "exit",
    }
)


def resolve_owner_user_id() -> int | None:
    if plugin_config.owner_user_id is not None:
        return plugin_config.owner_user_id
    if len(plugin_config.admin_user_ids) == 1:
        return next(iter(plugin_config.admin_user_ids))
    return None


def get_management_role(actor_id: int, group_id: int) -> str | None:
    if group_id != plugin_config.management_group_id:
        return None
    if actor_id == resolve_owner_user_id():
        return "owner"
    return "admin"


def can_execute_action(role: str | None, action: str) -> bool:
    spec = get_command_spec(action)
    return spec is not None and role in spec.roles


def ensure_managed_group(group_id: int) -> None:
    if group_id not in plugin_config.managed_group_ids:
        raise InputError(
            f"群 {group_id} 不在受管群列表中。",
            next_steps=("@Bot 管理 群",),
        )


def validate_cleanup_criteria(inactive_days: int, max_level: int) -> None:
    if inactive_days < 1 or inactive_days > 3_650:
        raise InputError("未发言天数必须在 1 到 3650 之间。")
    if max_level < 0 or max_level > 100:
        raise InputError("群等级上限必须在 0 到 100 之间。")


async def cleanup_approval_required(group_id: int) -> bool:
    setting = await store.get_group_setting(group_id)
    if setting is None or setting["cleanup_two_person_approval"] is None:
        return plugin_config.cleanup_two_person_approval_default
    return bool(setting["cleanup_two_person_approval"])


async def audit_action(
    *,
    actor_id: int,
    action: str,
    target_group_id: int | None,
    detail: str = "",
) -> None:
    try:
        await store.record_audit(
            actor_id=actor_id,
            action=action,
            target_group_id=target_group_id,
            detail=detail,
        )
    except Exception:
        logger.exception("记录管理操作审计日志失败：action={}", action)


async def send_text(bot: Bot, event: MessageEvent, text: str) -> None:
    for chunk in split_management_text(text):
        await bot.send(event, chunk)


async def send_view(bot: Bot, event: MessageEvent, view: MessageView) -> None:
    await send_text(bot, event, view.render())


async def list_managed_groups(bot: Bot) -> list[Any]:
    groups = await bot.get_group_list(no_cache=True)
    return sorted(
        (
            group
            for group in groups
            if int(group.group_id) in plugin_config.managed_group_ids
        ),
        key=lambda group: int(group.group_id),
    )


async def get_selected_group(bot: Bot, session: ManagementSession) -> Any:
    group_id = session.selected_group_id
    if group_id is None:
        raise InputError(
            "尚未选择目标群。",
            next_steps=("@Bot 管理 群 <编号|群号|群名>",),
        )
    ensure_managed_group(group_id)
    return await bot.get_group_info(group_id=group_id, no_cache=True)


def resolve_group_selection(groups: Sequence[Any], value: str) -> Any:
    token = value.strip()
    if not token:
        raise InputError("请回复群编号、群号或唯一群名。")

    if token.isdigit():
        numeric = int(token)
        by_id = [group for group in groups if int(group.group_id) == numeric]
        if by_id:
            return by_id[0]
        if 1 <= numeric <= len(groups):
            return groups[numeric - 1]

    by_name = [group for group in groups if group.group_name == token]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise InputError("存在重名群，请使用列表编号或群号选择。")
    raise InputError(
        f"找不到“{token}”对应的受管群。",
        next_steps=("@Bot 管理 群",),
    )


async def show_group_selector(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
) -> None:
    groups = await list_managed_groups(bot)
    if not groups:
        raise DependencyUnavailable("Bot 当前没有获取到任何受管群信息。")
    session.menu = "select_group"
    session.draft.clear()
    body = "\n".join(
        f"{index}. {group.group_name}（{int(group.group_id)}） "
        f"{group.member_count}/{group.max_member_count} 人"
        for index, group in enumerate(groups, 1)
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="选择目标群",
            status="处理中",
            summary="请选择本次要管理的群。",
            target="全部受管群",
            body=body,
            next_steps=("回复群编号、群号或唯一群名", "发送“退出”结束管理台"),
        ),
    )


async def show_global_home(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    role: str,
) -> None:
    counts = await store.workflow_counts()
    selected = (
        str(session.selected_group_id)
        if session.selected_group_id is not None
        else "未选择"
    )
    session.menu = "global"
    session.draft.clear()
    await send_view(
        bot,
        event,
        MessageView(
            module="QQ 管理台",
            status="完成",
            summary="管理台已打开，可先处理待办或选择目标群。",
            target="全部受管群",
            facts=(
                ("当前角色", role_label(role)),
                ("当前目标群", selected),
                ("活动事件", str(counts["active_incidents"])),
                ("待审批清理", str(counts["pending_cleanup_requests"])),
                ("自动清理已开启", f"{counts['automatic_cleanup_groups']} 个群"),
            ),
            body=(
                "1. 待办\n"
                "2. 选择群\n"
                "3. 全局状态\n"
                "4. 审计日志\n"
                "5. 帮助\n"
                "0. 退出"
            ),
            next_steps=("回复数字，或发送层级快捷命令",),
        ),
    )


async def show_group_home(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
) -> None:
    group = await get_selected_group(bot, session)
    counts = await store.workflow_counts(group_id=int(group.group_id))
    session.menu = "group"
    session.draft.clear()
    await send_view(
        bot,
        event,
        MessageView(
            module="群管理",
            status="完成",
            summary="目标群已锁定，15 分钟内无需重复输入群号。",
            target=format_group_target(group),
            facts=(
                ("当前人数", f"{group.member_count}/{group.max_member_count}"),
                ("活动事件", str(counts["active_incidents"])),
                ("待审批清理", str(counts["pending_cleanup_requests"])),
            ),
            body=(
                "1. 群总览\n"
                "2. 事件\n"
                "3. 成员与清理\n"
                "4. 分析与导出\n"
                "5. 自动化与设置\n"
                "6. 审计日志\n"
                "9. 切换群\n"
                "0. 返回全局主页"
            ),
            next_steps=("回复数字；发送“退出”结束管理台",),
        ),
    )


async def show_status(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    role: str,
) -> None:
    status = await store.system_status()
    counts = await store.workflow_counts()
    await send_view(
        bot,
        event,
        MessageView(
            module="管理套件状态",
            status="完成",
            summary="管理套件运行状态已汇总。",
            target="全部受管群",
            facts=(
                ("当前角色", role_label(role)),
                ("受管群", f"{len(plugin_config.managed_group_ids)} 个"),
                ("主人", "已配置" if resolve_owner_user_id() is not None else "未配置"),
                ("消息记录", str(status["messages"])),
                ("活动事件", str(counts["active_incidents"])),
                ("分析报告", str(status["analysis_reports"])),
                ("群快照", str(status["group_snapshots"])),
                ("成员快照", str(status["member_snapshots"])),
                ("大模型", "已配置" if llm_client.configured else "未配置"),
                ("待审批清理", str(counts["pending_cleanup_requests"])),
            ),
            next_steps=("@Bot 管理 待办", "@Bot 管理 群 <群号>"),
        ),
    )


async def show_todos(bot: Bot, event: MessageEvent) -> None:
    now = int(time.time())
    incidents = await store.list_incidents(
        statuses={"open", "acknowledged"},
        limit=10,
    )
    requests = await store.list_pending_cleanup_requests(now=now)
    lines: list[str] = []
    if requests:
        lines.append("待审批清理：")
        lines.extend(
            f"- #{request['id']} 群 {request['group_id']}，"
            f"发起人 {request['requested_by']}，到期 "
            f"{format_timestamp(int(request['expires_at']), plugin_config.timezone)}"
            for request in requests[:10]
        )
    if incidents:
        if lines:
            lines.append("")
        lines.append("活动事件：")
        lines.extend(
            f"- #{incident['id']} 群 {incident['group_id']}，"
            f"{INCIDENT_STATUS_LABELS.get(incident['status'], incident['status'])}，"
            f"来源评分 {incident['score']}"
            for incident in incidents
        )
    await send_view(
        bot,
        event,
        MessageView(
            module="管理待办",
            status="完成",
            summary=(
                "当前没有需要处理的待办。"
                if not lines
                else f"共有 {len(requests)} 条清理审批和 {len(incidents)} 条活动事件。"
            ),
            target="全部受管群",
            body="\n".join(lines),
            next_steps=("@Bot 管理 审批", "选择群后发送“@Bot 管理 事件”"),
        ),
    )


async def show_group_overview(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
) -> None:
    group = await get_selected_group(bot, session)
    group_id = int(group.group_id)
    threshold = await resolve_capacity_threshold(group)
    setting = await store.get_group_setting(group_id)
    counts = await store.workflow_counts(group_id=group_id)
    latest_scan = await store.latest_member_snapshot_at(group_id)
    approval_enabled = (
        plugin_config.cleanup_two_person_approval_default
        if setting is None or setting["cleanup_two_person_approval"] is None
        else bool(setting["cleanup_two_person_approval"])
    )
    auto_enabled = bool(setting and setting["auto_cleanup_enabled"])
    remaining = max(group.max_member_count - group.member_count, 0)
    if group.member_count >= threshold:
        summary = "群容量已达到告警阈值，建议检查成员情况或换群建议。"
    elif counts["active_incidents"]:
        summary = "当前存在未闭环事件，建议优先核实上下文。"
    else:
        summary = "当前未发现需要立即处理的容量或事件问题。"
    await send_view(
        bot,
        event,
        MessageView(
            module="群总览",
            status="需注意" if group.member_count >= threshold or counts["active_incidents"] else "完成",
            summary=summary,
            target=format_group_target(group),
            facts=(
                ("当前人数", f"{group.member_count}/{group.max_member_count}"),
                ("剩余名额", str(remaining)),
                ("容量阈值", str(threshold)),
                ("最近成员扫描", format_timestamp(latest_scan, plugin_config.timezone) if latest_scan else "从未"),
                ("双人审批", "开启" if approval_enabled else "关闭"),
                ("自动清理", "开启" if auto_enabled else "关闭"),
                ("活动事件", str(counts["active_incidents"])),
                ("待审批清理", str(counts["pending_cleanup_requests"])),
            ),
            next_steps=(
                "@Bot 管理 事件",
                "@Bot 管理 成员",
                "@Bot 管理 换群建议",
            ),
        ),
    )


def parse_incident_list_arguments(arguments: str) -> tuple[set[str] | None, int]:
    parts = arguments.split()
    statuses: set[str] | None = {"open", "acknowledged"}
    limit = 10
    if parts and parts[0] in {"未处理", "全部"}:
        statuses = None if parts.pop(0) == "全部" else statuses
    if parts:
        try:
            limit = int(parts.pop(0))
        except ValueError as error:
            raise InputError("事件数量必须是整数。") from error
    if parts:
        raise InputError("事件列表格式无效。", next_steps=("@Bot 管理 事件 [未处理|全部] [数量]",))
    return statuses, max(1, min(limit, 30))


async def show_incidents(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    arguments: str,
) -> None:
    group = await get_selected_group(bot, session)
    statuses, limit = parse_incident_list_arguments(arguments)
    incidents = await store.list_incidents(
        group_id=int(group.group_id),
        statuses=statuses,
        limit=limit,
    )
    body = "\n".join(
        f"#{incident['id']} "
        f"{INCIDENT_STATUS_LABELS.get(incident['status'], incident['status'])} · "
        f"{format_timestamp(int(incident['created_at']), plugin_config.timezone)} · "
        f"来源评分 {incident['score']}\n  {compact_text(str(incident['summary']), 120)}"
        for incident in incidents
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="事件列表",
            status="完成",
            summary=("当前没有符合条件的事件。" if not incidents else f"已显示 {len(incidents)} 条事件。"),
            target=format_group_target(group),
            body=body,
            next_steps=("@Bot 管理 事件 查看 <事件ID>",),
        ),
    )


async def incident_view(incident: dict[str, Any], group: Any) -> MessageView:
    messages = await store.fetch_incident_messages(
        group_id=int(incident["group_id"]),
        first_message_seq=incident["first_message_seq"],
        last_message_seq=incident["last_message_seq"],
        limit=20,
    )
    context = "\n".join(
        f"- [{format_timestamp(int(message['event_time']), plugin_config.timezone)}] "
        f"{message['sender_id']}: {compact_text(str(message['plaintext']))}"
        for message in messages
    )
    event_summary = str(incident["summary"])
    status_label = INCIDENT_STATUS_LABELS.get(
        str(incident["status"]),
        str(incident["status"]),
    )
    if incident["status"] == "open":
        next_steps = (
            f"@Bot 管理 事件 接手 {incident['id']}",
            f"@Bot 管理 事件 解决 {incident['id']} [备注]",
            f"@Bot 管理 事件 误报 {incident['id']} [原因]",
        )
    elif incident["status"] == "acknowledged":
        next_steps = (
            f"@Bot 管理 事件 解决 {incident['id']} [备注]",
            f"@Bot 管理 事件 误报 {incident['id']} [原因]",
        )
    else:
        next_steps = (f"@Bot 管理 事件 重开 {incident['id']} <原因>",)
    return MessageView(
        module="事件详情",
        status=(
            "完成"
            if incident["status"] in {"resolved", "false_positive"}
            else "需注意"
        ),
        summary=f"事件当前为“{status_label}”，请结合有限上下文核实处置记录。",
        target=format_group_target(group),
        facts=(
            ("事件时间", format_timestamp(int(incident["created_at"]), plugin_config.timezone)),
            ("事件状态", status_label),
            ("事件来源", str(incident["detector"])),
            ("来源评分", str(incident["score"])),
            ("事件摘要", compact_text(event_summary, 240)),
            ("消息序号", f"{incident['first_message_seq']} 至 {incident['last_message_seq']}"),
            ("处理人", str(incident["handled_by"]) if incident.get("handled_by") else "未分配"),
            (
                "处理时间",
                format_timestamp(int(incident["handled_at"]), plugin_config.timezone)
                if incident.get("handled_at")
                else "未处理",
            ),
            ("处理备注", str(incident.get("resolution_note") or "无")),
        ),
        body=f"相关消息：\n{context or '未找到已归档的相关消息。'}",
        warnings=("事件记录仅供管理员核实，请结合完整上下文人工判断。",),
        next_steps=next_steps,
        reference=f"事件 #{incident['id']}",
    )


async def show_incident(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    arguments: str,
) -> None:
    try:
        incident_id = int(arguments.strip())
    except ValueError as error:
        raise InputError("事件 ID 必须是整数。", next_steps=("@Bot 管理 事件 查看 <事件ID>",)) from error
    incident = await store.get_incident(incident_id)
    if incident is None:
        raise InputError(f"找不到事件 #{incident_id}。")
    ensure_managed_group(int(incident["group_id"]))
    session.selected_group_id = int(incident["group_id"])
    session.menu = "group"
    group = await bot.get_group_info(group_id=session.selected_group_id, no_cache=True)
    await send_view(bot, event, await incident_view(incident, group))


async def transition_incident(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    action: str,
    arguments: str,
) -> None:
    parts = arguments.split(maxsplit=1)
    if not parts:
        raise InputError("缺少事件 ID。")
    try:
        incident_id = int(parts[0])
    except ValueError as error:
        raise InputError("事件 ID 必须是整数。") from error
    note = parts[1].strip() if len(parts) > 1 else ""
    transitions = {
        "incident_ack": ({"open"}, "acknowledged", "incident_acknowledged"),
        "incident_resolve": ({"open", "acknowledged"}, "resolved", "incident_resolved"),
        "incident_false_positive": ({"open", "acknowledged"}, "false_positive", "incident_false_positive"),
        "incident_reopen": ({"resolved", "false_positive"}, "open", "incident_reopened"),
    }
    expected, new_status, audit_name = transitions[action]
    if action == "incident_reopen" and not note:
        raise InputError("重新打开事件时必须填写原因。")
    current = await store.get_incident(incident_id)
    if current is None:
        raise InputError(f"找不到事件 #{incident_id}。")
    ensure_managed_group(int(current["group_id"]))
    updated = await store.transition_incident(
        incident_id=incident_id,
        expected_statuses=expected,
        new_status=new_status,
        handled_by=actor_id,
        resolution_note=note,
    )
    if updated is None:
        latest = await store.get_incident(incident_id)
        label = INCIDENT_STATUS_LABELS.get(str(latest["status"]), str(latest["status"])) if latest else "未知"
        raise ConflictError(f"事件状态已变为“{label}”，当前操作未执行。")
    session.selected_group_id = int(updated["group_id"])
    session.menu = "group"
    await audit_action(
        actor_id=actor_id,
        action=audit_name,
        target_group_id=session.selected_group_id,
        detail=f"incident_id={incident_id};status={new_status};note={note}",
    )
    group = await bot.get_group_info(group_id=session.selected_group_id, no_cache=True)
    await send_view(bot, event, await incident_view(updated, group))


async def show_members(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    arguments: str,
) -> None:
    group = await get_selected_group(bot, session)
    try:
        inactive_days = int(arguments) if arguments else plugin_config.inactive_days_default
    except ValueError as error:
        raise InputError("未发言天数必须是整数。") from error
    if not 1 <= inactive_days <= 3_650:
        raise InputError("未发言天数必须在 1 到 3650 之间。")
    result = await scan_group(bot, int(group.group_id))
    inactive = get_inactive_members(result, inactive_days)
    removable = [member for member in inactive if member.role == "member"]
    never_spoken = [member for member in result.members if member.last_sent_time == 0]
    await send_view(
        bot,
        event,
        MessageView(
            module="成员统计",
            status="完成",
            summary=f"最近 {inactive_days} 天有 {len(inactive)} 名成员未发言。",
            target=format_group_target(result.group),
            facts=(
                ("扫描时间", format_timestamp(result.snapshot_at, plugin_config.timezone)),
                ("当前人数", f"{result.group.member_count}/{result.group.max_member_count}"),
                ("最近活跃", str(len(result.members) - len(inactive))),
                ("未发言", str(len(inactive))),
                ("从未发言", str(len(never_spoken))),
                ("排除群主和管理员后", f"{len(removable)} 名普通成员"),
            ),
            next_steps=("@Bot 管理 清理 预览",),
        ),
    )


def parse_cleanup_arguments(arguments: str) -> tuple[int, int]:
    value = arguments.strip()
    if not value or value == "默认":
        return (
            plugin_config.cleanup_inactive_days_default,
            plugin_config.cleanup_max_level_default,
        )
    parts = value.split()
    if len(parts) not in {1, 2}:
        raise InputError(
            "清理条件格式无效。",
            next_steps=("@Bot 管理 清理 预览 [未发言天数] [最高等级]",),
        )
    try:
        inactive_days = int(parts[0])
        max_level = int(parts[1]) if len(parts) == 2 else plugin_config.cleanup_max_level_default
    except ValueError as error:
        raise InputError("未发言天数和最高等级必须是整数。") from error
    validate_cleanup_criteria(inactive_days, max_level)
    return inactive_days, max_level


async def prepare_cleanup(
    bot: Bot,
    session: ManagementSession,
    arguments: str,
) -> tuple[Any, list[Any], list[Any], int, int, int]:
    group = await get_selected_group(bot, session)
    group_id = int(group.group_id)
    if group_id == plugin_config.management_group_id:
        raise InputError("禁止对管理群执行成员清理。")
    inactive_days, max_level = parse_cleanup_arguments(arguments)
    result = await scan_group(bot, group_id)
    try:
        ensure_bot_can_cleanup(bot, result)
    except ValueError as error:
        raise DependencyUnavailable(str(error)) from error
    candidates = get_cleanup_candidates(
        result,
        days=inactive_days,
        max_level=max_level,
        protected_user_ids=get_protected_user_ids(bot),
    )
    selected, skipped = select_cleanup_batch(
        result,
        candidates,
        max_members=plugin_config.cleanup_max_members_per_run,
        min_remaining_members=plugin_config.cleanup_min_remaining_members,
    )
    session.draft["cleanup"] = {
        "group_id": group_id,
        "inactive_days": inactive_days,
        "max_level": max_level,
        "snapshot_at": result.snapshot_at,
        "candidate_count": len(candidates),
        "selected_user_ids": [int(member.user_id) for member in selected],
        "selected_count": len(selected),
    }
    return result, candidates, selected, skipped, inactive_days, max_level


async def show_cleanup_preview(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    arguments: str,
) -> None:
    result, candidates, selected, skipped, inactive_days, max_level = await prepare_cleanup(
        bot,
        session,
        arguments,
    )
    session.menu = "cleanup_preview"
    projected = max(int(result.group.member_count) - len(selected), 0)
    samples = "\n".join(
        f"- {member.card or member.nickname or member.user_id}（{member.user_id}），"
        f"等级 {int(getattr(member, 'level', 0) or 0)}，最后活动 "
        f"{format_timestamp(max(int(member.last_sent_time or 0), int(member.join_time or 0)), plugin_config.timezone)}"
        for member in candidates[:10]
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="成员清理预览",
            status="完成",
            summary="预览已生成，尚未移除任何成员。",
            target=format_group_target(result.group),
            facts=(
                ("组合条件", f"至少 {inactive_days} 天未发言，且等级 ≤ {max_level}"),
                ("最终候选", str(len(candidates))),
                ("本批预计", str(len(selected))),
                ("最低人数限制跳过", str(skipped)),
                ("清理前人数", str(result.group.member_count)),
                ("预计清理后人数", str(projected)),
                ("单批上限", str(plugin_config.cleanup_max_members_per_run)),
                ("最低保留人数", str(plugin_config.cleanup_min_remaining_members)),
            ),
            body=f"候选示例（最多 10 人）：\n{samples or '无'}",
            warnings=("群主、群管理员、Bot、主人和保护名单账号不会进入批准批次。",),
            next_steps=(
                "回复“发起”创建审批请求",
                f"@Bot 管理 清理 发起 {inactive_days} {max_level}",
            ),
        ),
    )


async def create_cleanup_request(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    role: str,
    arguments: str,
) -> None:
    draft = session.draft.get("cleanup")
    if arguments or not draft or draft.get("group_id") != session.selected_group_id:
        result, candidates, selected, _, inactive_days, max_level = await prepare_cleanup(
            bot,
            session,
            arguments,
        )
        draft = session.draft["cleanup"]
    else:
        inactive_days = int(draft["inactive_days"])
        max_level = int(draft["max_level"])
        result = await scan_group(bot, int(draft["group_id"]))
        candidates = get_cleanup_candidates(
            result,
            days=inactive_days,
            max_level=max_level,
            protected_user_ids=get_protected_user_ids(bot),
        )
        approved = set(int(value) for value in draft["selected_user_ids"])
        selected = [member for member in candidates if int(member.user_id) in approved]
        draft["snapshot_at"] = result.snapshot_at
        draft["candidate_count"] = len(candidates)
        draft["selected_user_ids"] = [int(member.user_id) for member in selected]
        draft["selected_count"] = len(selected)

    if not selected:
        raise ConflictError("当前没有可进入本批批准快照的候选成员。")
    group_id = int(draft["group_id"])
    if not await cleanup_approval_required(group_id):
        if role != "owner":
            raise PermissionDenied(
                "该群已关闭双人审批，只有主人可以在预览后确认执行。",
                next_steps=("请主人发送 @Bot 管理 清理 预览",),
            )
        session.draft["owner_cleanup"] = dict(draft)
        await send_view(
            bot,
            event,
            MessageView(
                module="成员清理",
                status="需注意",
                summary="双人审批已关闭；本次预览尚未移除成员。",
                target=format_group_target(result.group),
                facts=(
                    ("组合条件", f"至少 {inactive_days} 天未发言，且等级 ≤ {max_level}"),
                    ("批准批次", f"{len(selected)} 人"),
                ),
                warnings=("只有主人可以确认，且必须明确包含目标群号。",),
                next_steps=(f"@Bot 管理 清理 确认 {group_id}",),
            ),
        )
        return

    previous = await store.get_pending_cleanup_request(group_id)
    now = int(time.time())
    expires_at = now + max(plugin_config.cleanup_approval_expires_minutes, 1) * 60
    request_id = await store.create_cleanup_request(
        group_id=group_id,
        requested_by=actor_id,
        inactive_days=inactive_days,
        max_level=max_level,
        expires_at=expires_at,
        snapshot_at=int(draft["snapshot_at"]),
        candidate_count=int(draft["candidate_count"]),
        selected_count=len(selected),
        approved_user_ids=[int(member.user_id) for member in selected],
    )
    session.menu = "group"
    session.draft.clear()
    await audit_action(
        actor_id=actor_id,
        action="member_cleanup_requested",
        target_group_id=group_id,
        detail=(
            f"request_id={request_id};days={inactive_days};max_level={max_level};"
            f"candidates={len(candidates)};selected={len(selected)}"
        ),
    )
    warnings = ["审批时会重新扫描，只会处理发起时批准且届时仍符合条件的成员。"]
    if previous is not None:
        warnings.append(f"同群旧请求 #{previous['id']} 已被本请求替代。")
    await send_view(
        bot,
        event,
        MessageView(
            module="成员清理",
            status="待审批",
            summary=f"已创建请求 #{request_id}，目前尚未移除任何成员。",
            target=format_group_target(result.group),
            facts=(
                ("发起人", str(actor_id)),
                ("组合条件", f"至少 {inactive_days} 天未发言，且等级 ≤ {max_level}"),
                ("发起时候选", str(len(candidates))),
                ("批准批次", str(len(selected))),
                ("有效期至", format_timestamp(expires_at, plugin_config.timezone)),
            ),
            warnings=tuple(warnings),
            next_steps=(f"另一名管理员发送 @Bot 管理 审批 同意 {request_id}",),
            reference=f"审批 #{request_id}",
        ),
    )


def decode_approved_user_ids(request: dict[str, Any]) -> set[int]:
    try:
        values = json.loads(str(request.get("approved_user_ids_json") or "[]"))
        if not isinstance(values, list):
            raise TypeError("approved snapshot is not a list")
        return {int(value) for value in values}
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise ConflictError("审批请求的批准快照损坏，请重新发起。") from error


async def cleanup_request_view(bot: Bot, request: dict[str, Any]) -> MessageView:
    group = await bot.get_group_info(group_id=int(request["group_id"]), no_cache=True)
    approved_ids = sorted(decode_approved_user_ids(request))
    samples = "、".join(str(value) for value in approved_ids[:10])
    if len(approved_ids) > 10:
        samples += f" 等 {len(approved_ids)} 人"
    status_labels = {
        "pending": "待审批",
        "executing": "处理中",
        "executed": "完成",
        "rejected": "未完成",
        "superseded": "需注意",
        "failed": "未完成",
    }
    return MessageView(
        module="清理审批",
        status=status_labels.get(str(request["status"]), "需注意"),
        summary=(
            "该请求等待另一名管理员处理，尚未移除成员。"
            if request["status"] == "pending"
            else "该请求已离开待审批状态。"
        ),
        target=format_group_target(group),
        facts=(
            ("发起人", str(request["requested_by"])),
            ("组合条件", f"至少 {request['inactive_days']} 天未发言，且等级 ≤ {request['max_level']}"),
            ("发起时候选", str(request.get("candidate_count", 0))),
            ("批准批次", str(request.get("selected_count", 0))),
            ("批准成员", samples or "旧请求无批准快照"),
            ("发起时间", format_timestamp(int(request["created_at"]), plugin_config.timezone)),
            ("有效期至", format_timestamp(int(request["expires_at"]), plugin_config.timezone)),
        ),
        warnings=("同意后会立即实时重扫并执行；新增候选不会进入本批。",),
        next_steps=(
            f"@Bot 管理 审批 同意 {request['id']}",
            f"@Bot 管理 审批 拒绝 {request['id']} [原因]",
        ),
        reference=f"审批 #{request['id']}",
    )


async def show_approvals(bot: Bot, event: MessageEvent) -> None:
    requests = await store.list_pending_cleanup_requests(now=int(time.time()))
    body = "\n".join(
        f"#{request['id']} 群 {request['group_id']} · 发起人 {request['requested_by']} · "
        f"批准批次 {request.get('selected_count', 0)} 人 · 到期 "
        f"{format_timestamp(int(request['expires_at']), plugin_config.timezone)}"
        for request in requests[:20]
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="清理审批",
            status="完成",
            summary=("当前没有未过期的清理审批。" if not requests else f"当前有 {len(requests)} 条待审批请求。"),
            target="全部受管群",
            body=body,
            next_steps=("@Bot 管理 审批 查看 <请求ID>",),
        ),
    )


async def show_approval(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    arguments: str,
) -> None:
    try:
        request_id = int(arguments.strip())
    except ValueError as error:
        raise InputError("审批请求 ID 必须是整数。") from error
    request = await store.get_cleanup_request(request_id)
    if request is None:
        raise InputError(f"找不到清理审批 #{request_id}。")
    ensure_managed_group(int(request["group_id"]))
    session.selected_group_id = int(request["group_id"])
    session.menu = "group"
    await send_view(bot, event, await cleanup_request_view(bot, request))


def cleanup_result_detail(
    *,
    inactive_days: int,
    max_level: int,
    candidate_count: int,
    attempted_count: int,
    removed_user_ids: list[int],
    failure_count: int,
) -> str:
    return (
        f"days={inactive_days};max_level={max_level};"
        f"candidates={candidate_count};attempted={attempted_count};"
        f"removed={len(removed_user_ids)};failed={failure_count};"
        f"removed_ids={removed_user_ids}"
    )


async def execute_approved_cleanup(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    request_id: int,
) -> None:
    request = await store.get_cleanup_request(request_id)
    if request is None:
        raise InputError(f"找不到清理审批 #{request_id}。")
    group_id = int(request["group_id"])
    ensure_managed_group(group_id)
    session.selected_group_id = group_id
    session.menu = "group"
    now = int(time.time())
    if request["status"] != "pending":
        raise ConflictError(f"该请求当前状态为 {request['status']}，不能重复处理。")
    if int(request["expires_at"]) <= now:
        raise ConflictError("该清理审批已过期，请重新发起。")
    if int(request["requested_by"]) == actor_id:
        raise PermissionDenied("发起人不能批准自己的清理请求。")
    approved_ids = decode_approved_user_ids(request)
    if request.get("snapshot_at") is None or not approved_ids:
        raise ConflictError("该请求来自旧版本且没有批准快照，请重新发起。")
    claimed = await store.claim_cleanup_request(
        request_id=request_id,
        reviewer_id=actor_id,
        now=now,
    )
    if claimed is None:
        raise ConflictError("请求已过期、已处理，或审批人与发起人相同。")
    operation_id = new_operation_id()
    try:
        await send_view(
            bot,
            event,
            MessageView(
                module="成员清理",
                status="处理中",
                summary=f"审批 #{request_id} 已同意，正在实时重扫并执行批准批次。",
                target=f"群 {group_id}",
                reference=operation_id,
            ),
        )
        result = await scan_group(bot, group_id)
        execution = await execute_member_cleanup(
            bot,
            result,
            inactive_days=int(claimed["inactive_days"]),
            max_level=int(claimed["max_level"]),
            allowed_user_ids=approved_ids,
        )
    except Exception as error:
        await store.finish_cleanup_request(
            request_id=request_id,
            status="failed",
            detail=type(error).__name__,
        )
        await audit_action(
            actor_id=actor_id,
            action="member_cleanup_approval_failed",
            target_group_id=group_id,
            detail=f"request_id={request_id};operation_id={operation_id};error={type(error).__name__}",
        )
        logger.exception(
            "清理审批执行失败：request_id={}, operation_id={}",
            request_id,
            operation_id,
        )
        if isinstance(error, ValueError):
            raise DependencyUnavailable(
                str(error),
                reference=operation_id,
            ) from error
        raise DependencyUnavailable(
            "审批已停止，执行失败；请维护者根据参考编号检查日志。",
            reference=operation_id,
        ) from error
    detail = cleanup_result_detail(
        inactive_days=int(claimed["inactive_days"]),
        max_level=int(claimed["max_level"]),
        candidate_count=len(execution.candidates),
        attempted_count=len(execution.selected),
        removed_user_ids=execution.removed_user_ids,
        failure_count=len(execution.failures),
    )
    await store.finish_cleanup_request(request_id=request_id, status="executed", detail=detail)
    await audit_action(
        actor_id=actor_id,
        action="member_cleanup_approved_and_executed",
        target_group_id=group_id,
        detail=f"request_id={request_id};requested_by={claimed['requested_by']};{detail}",
    )
    changed = max(int(claimed.get("selected_count", 0)) - len(execution.candidates), 0)
    failures = "、".join(str(item[0]) for item in execution.failures) or "无"
    await send_view(
        bot,
        event,
        MessageView(
            module="成员清理",
            status="完成" if not execution.failures else "需注意",
            summary=f"本批成功移除 {len(execution.removed_user_ids)} 人，失败 {len(execution.failures)} 人。",
            target=format_group_target(result.group),
            facts=(
                ("批准批次", str(claimed.get("selected_count", 0))),
                ("实时仍符合", str(len(execution.candidates))),
                ("状态变化跳过", str(changed)),
                ("本次尝试", str(len(execution.selected))),
                ("成功移除", str(len(execution.removed_user_ids))),
                ("失败", str(len(execution.failures))),
                ("最低人数限制跳过", str(execution.skipped_by_minimum)),
                ("失败 QQ", failures),
            )
            + tuple(
                (f"跳过：{reason}", str(count))
                for reason, count in sorted(execution.skipped_reasons.items())
            ),
            warnings=("被移除成员仍可重新申请入群；Bot 未屏蔽后续加群请求。",),
            reference=f"审批 #{request_id} / 操作 {operation_id}",
        ),
    )


async def reject_cleanup(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    parts = arguments.split(maxsplit=1)
    if not parts:
        raise InputError("缺少审批请求 ID。")
    try:
        request_id = int(parts[0])
    except ValueError as error:
        raise InputError("审批请求 ID 必须是整数。") from error
    reason = parts[1].strip() if len(parts) > 1 else "未填写原因"
    request = await store.get_cleanup_request(request_id)
    if request is None:
        raise InputError(f"找不到清理审批 #{request_id}。")
    group_id = int(request["group_id"])
    ensure_managed_group(group_id)
    session.selected_group_id = group_id
    session.menu = "group"
    if int(request["requested_by"]) == actor_id:
        raise PermissionDenied("发起人不能拒绝自己的清理请求。")
    rejected = await store.reject_cleanup_request(
        request_id=request_id,
        reviewer_id=actor_id,
        now=int(time.time()),
    )
    if not rejected:
        raise ConflictError("请求已过期或已被其他管理员处理。")
    await audit_action(
        actor_id=actor_id,
        action="member_cleanup_rejected",
        target_group_id=group_id,
        detail=f"request_id={request_id};reason={reason}",
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="清理审批",
            status="完成",
            summary=f"已拒绝请求 #{request_id}，没有移除成员。",
            target=f"群 {request['group_id']}",
            facts=(("拒绝原因", reason),),
            reference=f"审批 #{request_id}",
        ),
    )


async def owner_confirm_cleanup(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    draft = session.draft.get("owner_cleanup")
    if not draft:
        raise ConflictError("没有等待主人确认的清理预览，请先重新预览并发起。")
    try:
        confirmed_group_id = int(arguments.strip())
    except ValueError as error:
        raise InputError("主人确认时必须明确填写目标群号。") from error
    if confirmed_group_id != int(draft["group_id"]):
        raise ConflictError("确认群号与刚才的预览目标不一致，操作已停止。")
    operation_id = new_operation_id()
    await send_view(
        bot,
        event,
        MessageView(
            module="成员清理",
            status="处理中",
            summary="主人确认已收到，正在实时重扫并执行预览批准批次。",
            target=f"群 {confirmed_group_id}",
            reference=operation_id,
        ),
    )
    try:
        result = await scan_group(bot, confirmed_group_id)
        execution = await execute_member_cleanup(
            bot,
            result,
            inactive_days=int(draft["inactive_days"]),
            max_level=int(draft["max_level"]),
            allowed_user_ids={int(value) for value in draft["selected_user_ids"]},
        )
    except Exception as error:
        logger.exception(
            "主人确认清理失败：group_id={}, operation_id={}",
            confirmed_group_id,
            operation_id,
        )
        await audit_action(
            actor_id=actor_id,
            action="manual_member_cleanup_owner_failed",
            target_group_id=confirmed_group_id,
            detail=f"operation_id={operation_id};error={type(error).__name__}",
        )
        if isinstance(error, ValueError):
            raise DependencyUnavailable(
                str(error),
                reference=operation_id,
            ) from error
        raise DependencyUnavailable(
            "清理已停止，执行失败；请维护者根据参考编号检查日志。",
            reference=operation_id,
        ) from error
    detail = cleanup_result_detail(
        inactive_days=int(draft["inactive_days"]),
        max_level=int(draft["max_level"]),
        candidate_count=len(execution.candidates),
        attempted_count=len(execution.selected),
        removed_user_ids=execution.removed_user_ids,
        failure_count=len(execution.failures),
    )
    await audit_action(
        actor_id=actor_id,
        action="manual_member_cleanup_owner_confirmed",
        target_group_id=confirmed_group_id,
        detail=f"{detail};operation_id={operation_id}",
    )
    session.draft.clear()
    session.menu = "group"
    await send_view(
        bot,
        event,
        MessageView(
            module="成员清理",
            status="完成" if not execution.failures else "需注意",
            summary=f"主人确认批次已执行，成功 {len(execution.removed_user_ids)} 人，失败 {len(execution.failures)} 人。",
            target=format_group_target(result.group),
            facts=(
                ("实时仍符合", str(len(execution.candidates))),
                ("本次尝试", str(len(execution.selected))),
                ("最低人数限制跳过", str(execution.skipped_by_minimum)),
            )
            + tuple(
                (f"跳过：{reason}", str(count))
                for reason, count in sorted(execution.skipped_reasons.items())
            ),
            warnings=("仅处理了预览时已批准且执行时仍符合条件的成员。",),
            reference=operation_id,
        ),
    )


async def handle_scan(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    mode = arguments.strip() or "当前"
    if mode not in {"当前", "全部"}:
        raise InputError("扫描范围只能是“当前”或“全部”。")
    if mode == "全部":
        group_ids = sorted(plugin_config.managed_group_ids)
        target = "全部受管群"
    else:
        group = await get_selected_group(bot, session)
        group_ids = [int(group.group_id)]
        target = format_group_target(group)
    operation_id = new_operation_id()
    await send_view(
        bot,
        event,
        MessageView(
            module="成员扫描",
            status="处理中",
            summary=f"开始扫描 {len(group_ids)} 个群。",
            target=target,
            reference=operation_id,
        ),
    )
    succeeded = 0
    failures: list[int] = []
    for index, group_id in enumerate(group_ids, 1):
        try:
            await scan_group(bot, group_id)
            succeeded += 1
        except Exception:
            failures.append(group_id)
            logger.exception("手动成员扫描失败：group_id={}", group_id)
        if len(group_ids) > 5 and index % 5 == 0 and index < len(group_ids):
            await bot.send(event, f"【成员扫描 · 处理中】已完成 {index}/{len(group_ids)} 个群。")
        if index < len(group_ids):
            await asyncio.sleep(1)
    await audit_action(
        actor_id=actor_id,
        action="member_scan",
        target_group_id=(
            session.selected_group_id if mode == "当前" else None
        ),
        detail=(
            f"mode={mode};total={len(group_ids)};succeeded={succeeded};"
            f"failed={len(failures)};operation_id={operation_id}"
        ),
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="成员扫描",
            status="完成" if not failures else "需注意",
            summary=f"扫描完成：成功 {succeeded} 个，失败 {len(failures)} 个。",
            target=target,
            facts=(("失败群号", "、".join(map(str, failures)) if failures else "无"),),
            reference=operation_id,
        ),
    )


async def show_settings(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
) -> None:
    group = await get_selected_group(bot, session)
    group_id = int(group.group_id)
    setting = await store.get_group_setting(group_id)
    threshold = await resolve_capacity_threshold(group)
    entry_group_id = await store.get_website_entry_group()
    if entry_group_id is None:
        entry_group_id = plugin_config.website_entry_group_id
    approval_enabled = (
        plugin_config.cleanup_two_person_approval_default
        if setting is None or setting["cleanup_two_person_approval"] is None
        else bool(setting["cleanup_two_person_approval"])
    )
    auto_enabled = bool(setting and setting["auto_cleanup_enabled"])
    inactive_days = int(
        setting["cleanup_inactive_days"]
        if setting and setting["cleanup_inactive_days"] is not None
        else plugin_config.cleanup_inactive_days_default
    )
    max_level = int(
        setting["cleanup_max_level"]
        if setting and setting["cleanup_max_level"] is not None
        else plugin_config.cleanup_max_level_default
    )
    last_run = (
        format_timestamp(int(setting["last_auto_cleanup_at"]), plugin_config.timezone)
        if setting and setting["last_auto_cleanup_at"] is not None
        else "从未"
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="群设置",
            status="完成",
            summary="当前群的容量、审批和自动化设置已汇总。",
            target=format_group_target(group),
            facts=(
                ("容量告警阈值", str(threshold)),
                ("官网入口群", "是" if entry_group_id == group_id else f"否（当前为 {entry_group_id or '未设置'}）"),
                ("双人清理审批", "开启" if approval_enabled else "关闭"),
                ("自动清理", "开启" if auto_enabled else "关闭"),
                ("自动清理条件", f"至少 {inactive_days} 天未发言，且等级 ≤ {max_level}"),
                ("自动清理上次运行", last_run),
                ("自动清理周期", f"每 {plugin_config.cleanup_auto_interval_hours} 小时最多一次"),
            ),
            next_steps=(
                "@Bot 管理 设置 容量 <人数阈值>",
                "@Bot 管理 设置 入口群 当前",
                "主人可使用 @Bot 管理 设置 审批 或 设置 自动清理",
            ),
        ),
    )


async def set_capacity(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    group = await get_selected_group(bot, session)
    try:
        threshold = int(arguments.strip())
    except ValueError as error:
        raise InputError("人数阈值必须是整数。") from error
    if threshold < 1 or threshold > group.max_member_count:
        raise InputError(f"人数阈值必须在 1 到群上限 {group.max_member_count} 之间。")
    await store.set_capacity_threshold(int(group.group_id), threshold)
    await audit_action(
        actor_id=actor_id,
        action="capacity_alert_setting_changed",
        target_group_id=int(group.group_id),
        detail=f"threshold={threshold}",
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="容量设置",
            status="完成",
            summary=f"容量告警阈值已设置为 {threshold} 人。",
            target=format_group_target(group),
        ),
    )


async def set_entry_group(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    if arguments.strip() != "当前":
        raise InputError("入口群设置必须明确发送“当前”。")
    group = await get_selected_group(bot, session)
    await store.set_website_entry_group(int(group.group_id))
    await audit_action(
        actor_id=actor_id,
        action="website_entry_group_changed",
        target_group_id=int(group.group_id),
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="入口群设置",
            status="完成",
            summary="当前目标群已设为官网入口群。",
            target=format_group_target(group),
            warnings=("Bot 只记录入口群设置，不会自动修改官网页面。",),
        ),
    )


async def set_approval(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    value = arguments.strip()
    if value not in {"开启", "关闭"}:
        raise InputError("审批设置只能是“开启”或“关闭”。")
    group = await get_selected_group(bot, session)
    if int(group.group_id) == plugin_config.management_group_id:
        raise InputError("管理群不能设置成员清理。")
    enabled = value == "开启"
    await store.set_cleanup_approval_setting(group_id=int(group.group_id), enabled=enabled)
    await audit_action(
        actor_id=actor_id,
        action="cleanup_approval_setting_changed",
        target_group_id=int(group.group_id),
        detail=f"enabled={enabled}",
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="清理审批设置",
            status="完成",
            summary=f"双人清理审批已{value}。",
            target=format_group_target(group),
            warnings=(
                ("关闭后普通管理员不能单人清理，只有主人可在预览后明确确认。",)
                if not enabled
                else ("清理请求必须由不同管理员审批。",)
            ),
        ),
    )


async def set_auto_cleanup(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    parts = arguments.split()
    if not parts or parts[0] not in {"开启", "关闭"}:
        raise InputError("自动清理格式为“开启 天数 最高等级”或“关闭”。")
    group = await get_selected_group(bot, session)
    group_id = int(group.group_id)
    if group_id == plugin_config.management_group_id:
        raise InputError("禁止对管理群开启自动清理。")
    enabled = parts[0] == "开启"
    if enabled:
        if len(parts) != 3:
            raise InputError("开启自动清理时必须填写未发言天数和最高等级。")
        try:
            inactive_days, max_level = map(int, parts[1:])
        except ValueError as error:
            raise InputError("未发言天数和最高等级必须是整数。") from error
        validate_cleanup_criteria(inactive_days, max_level)
    else:
        if len(parts) != 1:
            raise InputError("关闭自动清理时不应附加其他参数。")
        setting = await store.get_group_setting(group_id)
        inactive_days = int(
            setting["cleanup_inactive_days"]
            if setting and setting["cleanup_inactive_days"] is not None
            else plugin_config.cleanup_inactive_days_default
        )
        max_level = int(
            setting["cleanup_max_level"]
            if setting and setting["cleanup_max_level"] is not None
            else plugin_config.cleanup_max_level_default
        )
    await store.set_auto_cleanup_setting(
        group_id=group_id,
        enabled=enabled,
        inactive_days=inactive_days,
        max_level=max_level,
    )
    await audit_action(
        actor_id=actor_id,
        action="auto_cleanup_setting_changed",
        target_group_id=group_id,
        detail=f"enabled={enabled};days={inactive_days};max_level={max_level}",
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="自动清理设置",
            status="完成",
            summary=f"自动清理已{'开启' if enabled else '关闭'}。",
            target=format_group_target(group),
            facts=(
                ("组合条件", f"至少 {inactive_days} 天未发言，且等级 ≤ {max_level}"),
                ("单批上限", str(plugin_config.cleanup_max_members_per_run)),
                ("最低保留人数", str(plugin_config.cleanup_min_remaining_members)),
                ("执行周期", f"每 {plugin_config.cleanup_auto_interval_hours} 小时最多一次"),
            ),
        ),
    )


async def show_switch_advice(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
) -> None:
    requested = session.selected_group_id
    try:
        advice = await build_switch_advice(bot, requested)
    except ValueError as error:
        raise InputError(
            str(error),
            next_steps=("选择目标群后发送 @Bot 管理 设置 入口群 当前",),
        ) from error
    await send_view(
        bot,
        event,
        MessageView(
            module="入口换群建议",
            status="完成",
            summary="已根据受管群实时容量生成建议。",
            target="全部受管群",
            body=advice,
            warnings=("Bot 只提供建议，不会自动修改官网入口。",),
        ),
    )


async def show_audit(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    arguments: str,
) -> None:
    try:
        limit = int(arguments) if arguments else 20
    except ValueError as error:
        raise InputError("审计数量必须是整数。") from error
    limit = max(1, min(limit, 50))
    logs = await store.list_audit_logs(
        group_id=session.selected_group_id,
        limit=limit,
    )
    body = "\n".join(
        f"#{log['id']} {format_timestamp(int(log['created_at']), plugin_config.timezone)} · "
        f"{AUDIT_ACTION_LABELS.get(str(log['action']), str(log['action']))} · "
        f"操作者 {log['actor_id']}"
        for log in logs
    )
    target = f"群 {session.selected_group_id}" if session.selected_group_id is not None else "全部受管群"
    await send_view(
        bot,
        event,
        MessageView(
            module="审计日志",
            status="完成",
            summary=("当前没有审计记录。" if not logs else f"已显示最近 {len(logs)} 条审计记录。"),
            target=target,
            body=body,
            warnings=("群内仅展示管理摘要；技术详情保留在数据库和服务器日志中。",),
        ),
    )


def resolve_export_directory() -> Path:
    directory = plugin_config.export_directory
    if not directory.is_absolute():
        directory = Path.cwd() / directory
    directory.mkdir(parents=True, exist_ok=True)
    return directory


async def write_csv_export(
    *,
    group_id: int,
    start_time: int,
    end_time: int,
    messages: list[dict[str, Any]],
) -> Path:
    directory = resolve_export_directory()
    path = directory / f"messages_{group_id}_{start_time}_{end_time}_{int(time.time())}.csv"

    def write() -> None:
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(
                [
                    "group_id",
                    "sender_id",
                    "message_seq",
                    "event_time",
                    "event_time_text",
                    "recalled",
                    "plaintext",
                    "segments_json",
                ]
            )
            for message in messages:
                writer.writerow(
                    [
                        message["group_id"],
                        message["sender_id"],
                        message["message_seq"],
                        message["event_time"],
                        format_timestamp(int(message["event_time"]), plugin_config.timezone),
                        bool(message["recalled"]),
                        message["plaintext"],
                        message["segments_json"],
                    ]
                )

    await asyncio.to_thread(write)
    return path


async def handle_analysis(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    group = await get_selected_group(bot, session)
    parsed = parse_time_range(arguments, plugin_config.timezone)
    if parsed.end_time - parsed.start_time > plugin_config.analysis_max_range_days * 86_400:
        raise InputError(f"单次分析时间范围不能超过 {plugin_config.analysis_max_range_days} 天。")
    if not llm_client.configured:
        raise DependencyUnavailable("大模型尚未配置，请联系服务器维护者完成配置并重启 NoneBot。")
    messages = await store.fetch_messages(
        group_id=int(group.group_id),
        start_time=parsed.start_time,
        end_time=parsed.end_time,
        limit=plugin_config.analysis_max_messages,
    )
    if not messages:
        raise InputError("指定时间范围内没有已缓存的消息。")
    operation_id = new_operation_id()
    chunks = llm_client._make_chunks(llm_client._format_messages(messages))
    await send_view(
        bot,
        event,
        MessageView(
            module="消息分析",
            status="处理中",
            summary=f"开始分析 {len(messages)} 条消息。",
            target=format_group_target(group),
            facts=(
                ("时间范围", parsed.label),
                ("证据分段", f"{len(chunks)} 段"),
                ("模型", plugin_config.llm_model),
            ),
            warnings=(("将分段提取证据后汇总，不会逐段刷屏。",) if len(chunks) > 1 else ()),
            reference=operation_id,
        ),
    )
    try:
        report = await llm_client.analyze(
            group_id=int(group.group_id),
            start_time=parsed.start_time,
            end_time=parsed.end_time,
            messages=messages,
        )
    except LLMNotConfiguredError as error:
        raise DependencyUnavailable(str(error), reference=operation_id) from error
    except LLMResponseError as error:
        await audit_action(
            actor_id=actor_id,
            action="analyze_messages_failed",
            target_group_id=int(group.group_id),
            detail=f"operation_id={operation_id};error={type(error).__name__}",
        )
        raise DependencyUnavailable(str(error), reference=operation_id) from error
    report_id = await store.save_analysis_report(
        group_id=int(group.group_id),
        requested_by=actor_id,
        start_time=parsed.start_time,
        end_time=parsed.end_time,
        model=plugin_config.llm_model,
        message_count=len(messages),
        report=report,
    )
    await audit_action(
        actor_id=actor_id,
        action="analyze_messages",
        target_group_id=int(group.group_id),
        detail=f"report_id={report_id};message_count={len(messages)};operation_id={operation_id}",
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="分析报告",
            status="完成",
            summary="消息证据分析已完成，请管理员结合完整上下文做最终判断。",
            target=format_group_target(group),
            facts=(
                ("时间范围", parsed.label),
                ("消息数量", str(len(messages))),
                ("模型", plugin_config.llm_model),
            ),
            body=report,
            warnings=("报告用于降低证据整理成本，不替代管理员裁决。",),
            reference=f"报告 #{report_id} / 操作 {operation_id}",
        ),
    )


async def handle_export(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    arguments: str,
) -> None:
    group = await get_selected_group(bot, session)
    parsed = parse_time_range(arguments, plugin_config.timezone)
    messages = await store.fetch_messages(
        group_id=int(group.group_id),
        start_time=parsed.start_time,
        end_time=parsed.end_time,
        limit=plugin_config.export_max_messages,
    )
    if not messages:
        raise InputError("指定时间范围内没有已缓存的消息。")
    operation_id = new_operation_id()
    await send_view(
        bot,
        event,
        MessageView(
            module="消息导出",
            status="处理中",
            summary=f"正在生成包含 {len(messages)} 条记录的 CSV。",
            target=format_group_target(group),
            facts=(("时间范围", parsed.label),),
            reference=operation_id,
        ),
    )
    path = await write_csv_export(
        group_id=int(group.group_id),
        start_time=parsed.start_time,
        end_time=parsed.end_time,
        messages=messages,
    )
    uploaded = True
    try:
        await bot.upload_group_file(
            group_id=plugin_config.management_group_id,
            path=path,
            file_name=path.name,
        )
    except Exception:
        uploaded = False
        logger.exception("CSV 已生成但上传管理群失败：operation_id={}", operation_id)
    await audit_action(
        actor_id=actor_id,
        action="export_messages",
        target_group_id=int(group.group_id),
        detail=f"message_count={len(messages)};file={path.name};uploaded={uploaded};operation_id={operation_id}",
    )
    await send_view(
        bot,
        event,
        MessageView(
            module="消息导出",
            status="完成" if uploaded else "需注意",
            summary=(
                "CSV 已生成并上传到管理群。"
                if uploaded
                else "CSV 已生成，但上传管理群失败；请维护者根据操作编号检查日志。"
            ),
            target=format_group_target(group),
            facts=(
                ("时间范围", parsed.label),
                ("记录数量", str(len(messages))),
                ("文件名", path.name),
            ),
            reference=operation_id,
        ),
    )


async def show_member_menu(bot: Bot, event: MessageEvent, session: ManagementSession) -> None:
    group = await get_selected_group(bot, session)
    session.menu = "members"
    session.draft.clear()
    await send_view(
        bot,
        event,
        MessageView(
            module="成员与清理",
            status="完成",
            summary="可查看成员统计、预览清理或处理审批。",
            target=format_group_target(group),
            body="1. 成员统计\n2. 清理预览\n3. 清理审批\n4. 扫描当前群\n0. 返回群管理",
            warnings=("普通数字回复不能直接移除成员。",),
        ),
    )


async def show_analysis_menu(bot: Bot, event: MessageEvent, session: ManagementSession) -> None:
    group = await get_selected_group(bot, session)
    session.menu = "analysis_menu"
    session.draft.clear()
    await send_view(
        bot,
        event,
        MessageView(
            module="分析与导出",
            status="完成",
            summary="请选择分析证据或导出原始记录。",
            target=format_group_target(group),
            body="1. 分析消息\n2. 导出 CSV\n0. 返回群管理",
            next_steps=("支持最近1小时、最近6小时、最近24小时、今天、昨天或精确时间。",),
        ),
    )


async def show_settings_menu(bot: Bot, event: MessageEvent, session: ManagementSession, role: str) -> None:
    group = await get_selected_group(bot, session)
    session.menu = "settings_menu"
    session.draft.clear()
    owner_items = "\n4. 设置双人审批\n5. 设置自动清理" if role == "owner" else ""
    await send_view(
        bot,
        event,
        MessageView(
            module="自动化与设置",
            status="完成",
            summary="可查看或修改当前群的持久设置。",
            target=format_group_target(group),
            body=f"1. 查看设置\n2. 设置容量阈值\n3. 设为官网入口群{owner_items}\n0. 返回群管理",
        ),
    )


async def handle_session_input(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    role: str,
    text: str,
) -> None:
    value = normalize_command_text(text)
    if value == "退出":
        sessions.end(bot.self_id, plugin_config.management_group_id, actor_id)
        await send_view(
            bot,
            event,
            MessageView("QQ 管理台", "完成", "已退出管理台，会话上下文已清除。"),
        )
        return

    if session.menu == "select_group":
        groups = await list_managed_groups(bot)
        group = resolve_group_selection(groups, value)
        session.selected_group_id = int(group.group_id)
        await show_group_home(bot, event, session)
        return

    if session.menu == "cleanup_criteria":
        await show_cleanup_preview(bot, event, session, value)
        return
    if session.menu == "cleanup_preview":
        if value == "发起":
            await create_cleanup_request(bot, event, session, actor_id, role, "")
            return
        if value == "0":
            await show_member_menu(bot, event, session)
            return
        raise InputError("当前预览只接受“发起”或“0”。")
    if session.menu == "time_range":
        action = str(session.draft.get("time_action", ""))
        if action == "analysis":
            await handle_analysis(bot, event, session, actor_id, value)
        elif action == "export":
            await handle_export(bot, event, session, actor_id, value)
        else:
            raise ConflictError("当前时间输入步骤已失效，请重新选择分析或导出。")
        session.reset_view()
        return
    if session.menu == "capacity_input":
        await set_capacity(bot, event, session, actor_id, value)
        session.reset_view()
        return
    if session.menu == "approval_setting_input":
        await set_approval(bot, event, session, actor_id, value)
        session.reset_view()
        return
    if session.menu == "auto_cleanup_input":
        await set_auto_cleanup(bot, event, session, actor_id, value)
        session.reset_view()
        return

    if session.menu == "global":
        actions = {
            "1": lambda: show_todos(bot, event),
            "2": lambda: show_group_selector(bot, event, session),
            "3": lambda: show_status(bot, event, session, role),
            "4": lambda: show_audit(bot, event, session, ""),
            "5": lambda: send_text(bot, event, build_help_text(role)),
        }
        if value == "0":
            sessions.end(bot.self_id, plugin_config.management_group_id, actor_id)
            await send_view(bot, event, MessageView("QQ 管理台", "完成", "已退出管理台。"))
            return
        action = actions.get(value)
        if action is None:
            raise InputError("全局主页只接受 0 至 5 的菜单编号。")
        await action()
        return

    if session.menu == "group":
        actions = {
            "1": lambda: show_group_overview(bot, event, session),
            "2": lambda: show_incidents(bot, event, session, "未处理"),
            "3": lambda: show_member_menu(bot, event, session),
            "4": lambda: show_analysis_menu(bot, event, session),
            "5": lambda: show_settings_menu(bot, event, session, role),
            "6": lambda: show_audit(bot, event, session, ""),
            "9": lambda: show_group_selector(bot, event, session),
            "0": lambda: show_global_home(bot, event, session, role),
        }
        action = actions.get(value)
        if action is None:
            raise InputError("群管理主页只接受 0、1、2、3、4、5、6 或 9。")
        await action()
        return

    if session.menu == "members":
        if value == "1":
            await show_members(bot, event, session, "")
        elif value == "2":
            session.menu = "cleanup_criteria"
            group = await get_selected_group(bot, session)
            await send_view(
                bot,
                event,
                MessageView(
                    "成员清理预览",
                    "处理中",
                    "请输入“未发言天数 最高等级”，或发送“默认”。",
                    target=format_group_target(group),
                    next_steps=("默认值为 60 天 / 10 级",),
                ),
            )
        elif value == "3":
            await show_approvals(bot, event)
        elif value == "4":
            await handle_scan(bot, event, session, actor_id, "当前")
        elif value == "0":
            await show_group_home(bot, event, session)
        else:
            raise InputError("成员菜单只接受 0、1、2、3 或 4。")
        return

    if session.menu == "analysis_menu":
        if value in {"1", "2"}:
            session.menu = "time_range"
            session.draft["time_action"] = "analysis" if value == "1" else "export"
            group = await get_selected_group(bot, session)
            await send_view(
                bot,
                event,
                MessageView(
                    "分析与导出",
                    "处理中",
                    "请输入时间范围。",
                    target=format_group_target(group),
                    next_steps=("最近1小时 / 最近6小时 / 最近24小时 / 今天 / 昨天",),
                ),
            )
        elif value == "0":
            await show_group_home(bot, event, session)
        else:
            raise InputError("分析与导出菜单只接受 0、1 或 2。")
        return

    if session.menu == "settings_menu":
        if value == "1":
            await show_settings(bot, event, session)
        elif value == "2":
            session.menu = "capacity_input"
            group = await get_selected_group(bot, session)
            await send_view(
                bot,
                event,
                MessageView(
                    "容量设置",
                    "处理中",
                    "请输入人数告警阈值。",
                    target=format_group_target(group),
                ),
            )
        elif value == "3":
            await set_entry_group(bot, event, session, actor_id, "当前")
        elif value == "4" and role == "owner":
            session.menu = "approval_setting_input"
            group = await get_selected_group(bot, session)
            await send_view(
                bot,
                event,
                MessageView(
                    "清理审批设置",
                    "处理中",
                    "请输入“开启”或“关闭”。",
                    target=format_group_target(group),
                ),
            )
        elif value == "5" and role == "owner":
            session.menu = "auto_cleanup_input"
            group = await get_selected_group(bot, session)
            await send_view(
                bot,
                event,
                MessageView(
                    "自动清理设置",
                    "处理中",
                    "请输入“开启 天数 最高等级”或“关闭”。",
                    target=format_group_target(group),
                ),
            )
        elif value == "0":
            await show_group_home(bot, event, session)
        else:
            raise InputError("当前角色不能执行该菜单项，或菜单编号无效。")
        return

    session.reset_view()
    raise ConflictError("当前会话步骤已失效，已返回主页。")


async def dispatch_intent(
    bot: Bot,
    event: MessageEvent,
    session: ManagementSession,
    actor_id: int,
    role: str,
    action: str,
    arguments: str,
) -> None:
    handlers = {
        "status": lambda: show_status(bot, event, session, role),
        "todos": lambda: show_todos(bot, event),
        "incidents": lambda: show_incidents(bot, event, session, arguments),
        "incident_show": lambda: show_incident(bot, event, session, arguments),
        "incident_transition": lambda: transition_incident(bot, event, session, actor_id, action, arguments),
        "members": lambda: show_members(bot, event, session, arguments),
        "scan": lambda: handle_scan(bot, event, session, actor_id, arguments),
        "cleanup_preview": lambda: show_cleanup_preview(bot, event, session, arguments),
        "cleanup_request": lambda: create_cleanup_request(bot, event, session, actor_id, role, arguments),
        "cleanup_confirm": lambda: owner_confirm_cleanup(bot, event, session, actor_id, arguments),
        "approvals": lambda: show_approvals(bot, event),
        "approval_show": lambda: show_approval(bot, event, session, arguments),
        "approval_review": lambda: (
            execute_approved_cleanup(bot, event, session, actor_id, int(arguments))
            if action == "approval_approve"
            else reject_cleanup(bot, event, session, actor_id, arguments)
        ),
        "analysis": lambda: handle_analysis(bot, event, session, actor_id, arguments),
        "export": lambda: handle_export(bot, event, session, actor_id, arguments),
        "settings": lambda: show_settings(bot, event, session),
        "capacity_setting": lambda: set_capacity(bot, event, session, actor_id, arguments),
        "entry_setting": lambda: set_entry_group(bot, event, session, actor_id, arguments),
        "approval_setting": lambda: set_approval(bot, event, session, actor_id, arguments),
        "auto_cleanup_setting": lambda: set_auto_cleanup(bot, event, session, actor_id, arguments),
        "switch_advice": lambda: show_switch_advice(bot, event, session),
        "audit": lambda: show_audit(bot, event, session, arguments),
        "help": lambda: send_text(bot, event, build_help_text(role, arguments)),
    }
    if action == "home":
        if session.selected_group_id is None:
            await show_group_selector(bot, event, session)
        else:
            await show_group_home(bot, event, session)
        return
    if action == "exit":
        sessions.end(bot.self_id, plugin_config.management_group_id, actor_id)
        await send_view(bot, event, MessageView("QQ 管理台", "完成", "已退出管理台，会话上下文已清除。"))
        return
    if action == "select_group":
        groups = await list_managed_groups(bot)
        if not arguments:
            await show_group_selector(bot, event, session)
            return
        group = resolve_group_selection(groups, arguments)
        session.selected_group_id = int(group.group_id)
        await show_group_home(bot, event, session)
        return
    spec = get_command_spec(action)
    if spec is None:
        raise InputError("命令注册信息缺失。", next_steps=("@Bot 管理 帮助",))
    if action == "approval_approve" and not arguments.strip().isdigit():
        raise InputError("审批请求 ID 必须是整数。")
    handler = handlers.get(spec.handler)
    if handler is None:
        raise InputError("命令尚未接入处理器。", next_steps=("@Bot 管理 帮助",))
    await handler()


async def handle_management_message(
    bot: Bot,
    event: MessageEvent,
) -> bool:
    actor_id = int(event.get_user_id())
    management_group_id = int(event.data.peer_id)
    role = get_management_role(actor_id, management_group_id)
    if role not in {"owner", "admin"}:
        return False
    text = event.get_plaintext()
    migration = legacy_migration_hint(text)
    if migration is not None:
        legacy, replacement = migration
        await send_view(
            bot,
            event,
            MessageView(
                module="命令升级",
                status="需注意",
                summary=f"旧命令“{legacy}”已停止执行，没有进行任何查询或变更。",
                next_steps=(replacement, "只需记住：@Bot 管理"),
            ),
        )
        return True

    intent = parse_management_command(text)
    existing = sessions.get(
        bot.self_id,
        management_group_id,
        actor_id,
        touch=False,
    )
    if intent is None:
        if existing is None:
            await send_view(
                bot,
                event,
                MessageView(
                    module="QQ 管理台",
                    status="未完成",
                    summary="未识别管理指令，且当前没有活动会话。",
                    next_steps=("@Bot 管理",),
                ),
            )
            return True
        existing.touch()
        await handle_session_input(bot, event, existing, actor_id, role, text)
        return True

    session = sessions.get_or_create(
        bot.self_id,
        management_group_id,
        actor_id,
    )
    if intent.action == "unknown":
        suggestions = suggest_commands(intent.arguments)
        raise InputError(
            f"无法识别“{intent.arguments}”。",
            next_steps=tuple(suggestions or ("@Bot 管理 帮助",)),
        )
    spec = get_command_spec(intent.action)
    if spec is None or role not in spec.roles:
        required = "主人" if spec and spec.roles == frozenset({"owner"}) else "管理员"
        raise PermissionDenied(
            f"当前角色为{role_label(role)}，该操作需要{required}权限。",
            next_steps=("@Bot 管理 状态",),
        )
    if intent.action != "cleanup_confirm":
        session.draft.clear()
        session.menu = (
            "group" if session.selected_group_id is not None else "global"
        )
    await dispatch_intent(
        bot,
        event,
        session,
        actor_id,
        role,
        intent.action,
        intent.arguments,
    )
    return True


def management_error_view(
    error: ManagementError,
    *,
    target: str | None = None,
) -> MessageView:
    return MessageView(
        module="管理操作",
        status=error.status,
        summary=str(error),
        target=target,
        next_steps=error.next_steps,
        reference=error.reference,
    )


def command_registry_is_valid() -> bool:
    actions = [spec.action for spec in COMMAND_SPECS]
    paths = [
        path
        for spec in COMMAND_SPECS
        for path in ((spec.path,) if not spec.aliases else (spec.path, *spec.aliases))
        if path
    ]
    return (
        len(actions) == len(set(actions))
        and len(paths) == len(set(paths))
        and all(spec.roles and spec.roles <= {"owner", "admin"} for spec in COMMAND_SPECS)
        and all(spec.summary and spec.usage for spec in COMMAND_SPECS)
        and all(spec.handler in COMMAND_HANDLER_NAMES for spec in COMMAND_SPECS)
    )
