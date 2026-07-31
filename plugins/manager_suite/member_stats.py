from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import Any

from nonebot import get_bots, get_driver, logger
from nonebot.adapters.milky import Bot

from .database import plugin_config, store
from .interaction import MessageView, new_operation_id
from .notifications import send_admin_alert
from .utils import format_timestamp


@dataclass(slots=True)
class GroupScanResult:
    group: Any
    members: list[Any]
    snapshot_at: int


@dataclass(slots=True)
class CleanupExecutionResult:
    candidates: list[Any]
    selected: list[Any]
    removed_user_ids: list[int]
    failures: list[tuple[int, str]]
    skipped_by_minimum: int
    skipped_reasons: dict[str, int]


driver = get_driver()
monitor_task: asyncio.Task[None] | None = None


def get_member_activity_time(member: Any) -> int:
    last_sent_time = int(getattr(member, "last_sent_time", 0) or 0)
    join_time = int(getattr(member, "join_time", 0) or 0)
    return max(last_sent_time, join_time)


def get_inactive_members(result: GroupScanResult, days: int) -> list[Any]:
    cutoff = result.snapshot_at - days * 86_400
    return [
        member
        for member in result.members
        if 0 < get_member_activity_time(member) <= cutoff
    ]


def get_removable_inactive_members(
    result: GroupScanResult,
    days: int,
) -> list[Any]:
    return [
        member
        for member in get_inactive_members(result, days)
        if member.role == "member"
    ]


def get_cleanup_candidates(
    result: GroupScanResult,
    *,
    days: int,
    max_level: int,
    protected_user_ids: set[int] | None = None,
) -> list[Any]:
    protected = protected_user_ids or set()
    candidates = [
        member
        for member in get_inactive_members(result, days)
        if (
            member.role == "member"
            and int(getattr(member, "level", 0) or 0) <= max_level
            and int(getattr(member, "user_id", 0) or 0) not in protected
        )
    ]
    return sorted(
        candidates,
        key=lambda member: (
            get_member_activity_time(member),
            int(getattr(member, "level", 0) or 0),
            int(getattr(member, "user_id", 0) or 0),
        ),
    )


def get_protected_user_ids(bot: Bot) -> set[int]:
    protected = {int(user_id) for user_id in plugin_config.admin_user_ids}
    if plugin_config.owner_user_id is not None:
        protected.add(int(plugin_config.owner_user_id))
    protected.add(int(bot.self_id))
    return protected


def ensure_bot_can_cleanup(bot: Bot, result: GroupScanResult) -> None:
    group_id = int(result.group.group_id)
    if group_id == plugin_config.management_group_id:
        raise ValueError("禁止对管理群执行成员清理。")

    bot_id = int(bot.self_id)
    bot_member = next(
        (
            member
            for member in result.members
            if int(getattr(member, "user_id", 0) or 0) == bot_id
        ),
        None,
    )
    if bot_member is None or bot_member.role not in {"admin", "owner"}:
        raise ValueError("Bot 不是目标群管理员或群主，不能执行成员清理。")


def select_cleanup_batch(
    result: GroupScanResult,
    candidates: list[Any],
    *,
    max_members: int,
    min_remaining_members: int,
) -> tuple[list[Any], int]:
    population_limit = max(
        int(result.group.member_count) - min_remaining_members,
        0,
    )
    selected_count = min(len(candidates), max_members, population_limit)
    selected = candidates[:selected_count]
    skipped_by_minimum = max(
        min(len(candidates), max_members) - selected_count,
        0,
    )
    return selected, skipped_by_minimum


async def scan_group(bot: Bot, group_id: int) -> GroupScanResult:
    group = await bot.get_group_info(group_id=group_id, no_cache=True)
    members = await bot.get_group_member_list(
        group_id=group_id,
        no_cache=True,
    )
    snapshot_at = int(time.time())
    await store.save_member_snapshot(
        group_id=group_id,
        group_name=group.group_name,
        member_count=group.member_count,
        max_member_count=group.max_member_count,
        members=members,
        snapshot_at=snapshot_at,
    )
    return GroupScanResult(
        group=group,
        members=members,
        snapshot_at=snapshot_at,
    )


def format_group_statistics(result: GroupScanResult, inactive_days: int) -> str:
    inactive = get_inactive_members(result, inactive_days)
    removable = get_removable_inactive_members(result, inactive_days)
    never_spoken = [member for member in result.members if member.last_sent_time == 0]
    active = len(result.members) - len(inactive)
    free_slots = max(result.group.max_member_count - result.group.member_count, 0)

    return (
        "【群成员统计】\n"
        f"群：{result.group.group_name}（{result.group.group_id}）\n"
        f"扫描时间：{format_timestamp(result.snapshot_at, plugin_config.timezone)}\n"
        f"当前人数：{result.group.member_count}/{result.group.max_member_count}\n"
        f"剩余名额：{free_slots}\n"
        f"最近 {inactive_days} 天活跃：{active}\n"
        f"最近 {inactive_days} 天未发言：{len(inactive)}\n"
        f"从未发言：{len(never_spoken)}\n"
        f"排除群主和管理员后可清理候选：{len(removable)}"
    )


def format_cleanup_simulation(
    result: GroupScanResult,
    inactive_days: int,
    max_level: int | None = None,
    *,
    protected_user_ids: set[int] | None = None,
) -> str:
    level_limit = (
        plugin_config.cleanup_max_level_default
        if max_level is None
        else max_level
    )
    inactive = get_inactive_members(result, inactive_days)
    low_level_inactive = [
        member
        for member in inactive
        if int(getattr(member, "level", 0) or 0) <= level_limit
    ]
    candidates = get_cleanup_candidates(
        result,
        days=inactive_days,
        max_level=level_limit,
        protected_user_ids=protected_user_ids,
    )
    selected, skipped_by_minimum = select_cleanup_batch(
        result,
        candidates,
        max_members=plugin_config.cleanup_max_members_per_run,
        min_remaining_members=plugin_config.cleanup_min_remaining_members,
    )
    protected = len(low_level_inactive) - len(candidates)
    projected_count = max(result.group.member_count - len(selected), 0)
    sample_lines = []
    for member in candidates[:10]:
        label = member.card or member.nickname or str(member.user_id)
        sample_lines.append(
            f"- {label}（{member.user_id}），等级 "
            f"{int(getattr(member, 'level', 0) or 0)}，最后活动 "
            f"{format_timestamp(get_member_activity_time(member), plugin_config.timezone)}"
        )
    samples = "\n".join(sample_lines) if sample_lines else "无"

    return (
        "【清理模拟】\n"
        f"群：{result.group.group_name}（{result.group.group_id}）\n"
        f"组合条件：至少 {inactive_days} 天未发言且群等级 ≤ {level_limit}\n"
        f"沉默成员：{len(inactive)}\n"
        f"同时满足等级条件：{len(low_level_inactive)}\n"
        f"角色或保护名单排除：{protected}\n"
        f"最终候选：{len(candidates)}\n"
        f"单批上限：{plugin_config.cleanup_max_members_per_run}\n"
        f"最低保留人数：{plugin_config.cleanup_min_remaining_members}\n"
        f"本次最多可清理：{len(selected)}\n"
        f"受最低人数限制跳过：{skipped_by_minimum}\n"
        f"清理前人数：{result.group.member_count}\n"
        f"模拟清理后人数：{projected_count}\n"
        "候选示例（最多 10 人）：\n"
        f"{samples}\n\n"
        "这只是预览，尚未移除任何成员。确认条件无误后可发送：\n"
        f"@Bot 管理 清理 发起 {inactive_days} {level_limit}"
    )


async def execute_member_cleanup(
    bot: Bot,
    result: GroupScanResult,
    *,
    inactive_days: int,
    max_level: int,
    allowed_user_ids: set[int] | None = None,
) -> CleanupExecutionResult:
    group_id = int(result.group.group_id)
    ensure_bot_can_cleanup(bot, result)

    protected_user_ids = get_protected_user_ids(bot)
    candidates = get_cleanup_candidates(
        result,
        days=inactive_days,
        max_level=max_level,
        protected_user_ids=protected_user_ids,
    )
    skipped_reasons: dict[str, int] = {}
    if allowed_user_ids is not None:
        eligible_ids = {int(member.user_id) for member in candidates}
        members_by_id = {int(member.user_id): member for member in result.members}
        cutoff = result.snapshot_at - inactive_days * 86_400
        for user_id in allowed_user_ids - eligible_ids:
            member = members_by_id.get(user_id)
            if member is None:
                reason = "已离群"
            elif str(member.role) != "member":
                reason = "角色已变化"
            elif user_id in protected_user_ids:
                reason = "进入保护名单"
            elif int(getattr(member, "level", 0) or 0) > max_level:
                reason = "等级已超出"
            elif not 0 < get_member_activity_time(member) <= cutoff:
                reason = "已恢复活跃"
            else:
                reason = "不再满足条件"
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
        candidates = [
            member
            for member in candidates
            if int(member.user_id) in allowed_user_ids
        ]
    skipped_by_batch_limit = max(
        len(candidates) - plugin_config.cleanup_max_members_per_run,
        0,
    )
    if skipped_by_batch_limit:
        skipped_reasons["单批上限"] = skipped_by_batch_limit
    selected, skipped_by_minimum = select_cleanup_batch(
        result,
        candidates,
        max_members=plugin_config.cleanup_max_members_per_run,
        min_remaining_members=plugin_config.cleanup_min_remaining_members,
    )
    if skipped_by_minimum:
        skipped_reasons["最低人数限制"] = skipped_by_minimum
    removed_user_ids: list[int] = []
    failures: list[tuple[int, str]] = []

    for index, member in enumerate(selected):
        user_id = int(member.user_id)
        try:
            await bot.kick_group_member(
                group_id=group_id,
                user_id=user_id,
                reject_add_request=False,
            )
        except Exception as error:
            failures.append((user_id, type(error).__name__))
            logger.exception(
                "移除沉默成员失败：group_id={}, user_id={}",
                group_id,
                user_id,
            )
        else:
            removed_user_ids.append(user_id)

        if index + 1 < len(selected):
            await asyncio.sleep(
                max(plugin_config.cleanup_action_delay_seconds, 0.0)
            )

    return CleanupExecutionResult(
        candidates=candidates,
        selected=selected,
        removed_user_ids=removed_user_ids,
        failures=failures,
        skipped_by_minimum=skipped_by_minimum,
        skipped_reasons=skipped_reasons,
    )


def format_cleanup_execution(
    result: GroupScanResult,
    execution: CleanupExecutionResult,
    *,
    inactive_days: int,
    max_level: int,
    mode: str,
    reference: str | None = None,
) -> str:
    failure_ids = "、".join(str(item[0]) for item in execution.failures)
    return MessageView(
        module=f"{mode}成员清理",
        status="完成" if not execution.failures else "需注意",
        summary=(
            f"本批成功移除 {len(execution.removed_user_ids)} 人，"
            f"失败 {len(execution.failures)} 人。"
        ),
        target=f"{result.group.group_name}（{result.group.group_id}）",
        facts=(
            ("组合条件", f"至少 {inactive_days} 天未发言，且等级 ≤ {max_level}"),
            ("实时符合", str(len(execution.candidates))),
            ("本次尝试", str(len(execution.selected))),
            ("成功移除", str(len(execution.removed_user_ids))),
            ("失败", str(len(execution.failures))),
            ("最低人数限制跳过", str(execution.skipped_by_minimum)),
            ("失败 QQ", failure_ids or "无"),
        )
        + tuple(
            (f"跳过：{reason}", str(count))
            for reason, count in sorted(execution.skipped_reasons.items())
        ),
        warnings=("被移除成员仍可重新申请入群；Bot 未屏蔽后续加群请求。",),
        next_steps=(f"@Bot 管理 群 {result.group.group_id}", "@Bot 管理 成员"),
        reference=reference,
    ).render()


async def resolve_capacity_threshold(group: Any) -> int:
    setting = await store.get_group_setting(int(group.group_id))
    if setting and setting["capacity_alert_threshold"] is not None:
        return int(setting["capacity_alert_threshold"])
    return max(group.max_member_count - plugin_config.group_capacity_reserve, 1)


async def build_switch_advice(
    bot: Bot,
    requested_entry_group_id: int | None = None,
) -> str:
    all_groups = await bot.get_group_list(no_cache=True)
    groups = [
        group
        for group in all_groups
        if int(group.group_id) in plugin_config.managed_group_ids
    ]
    if not groups:
        raise ValueError("Bot 当前没有获取到任何受管群信息。")

    entry_group_id = requested_entry_group_id
    if entry_group_id is None:
        entry_group_id = await store.get_website_entry_group()
    if entry_group_id is None:
        entry_group_id = plugin_config.website_entry_group_id
    if entry_group_id is None:
        raise ValueError(
            "尚未设置官网入口群，请先选择目标群，再发送："
            "@Bot 管理 设置 入口群 当前"
        )

    group_map = {int(group.group_id): group for group in groups}
    entry = group_map.get(int(entry_group_id))
    if entry is None:
        raise ValueError("官网入口群不在 MANAGED_GROUP_IDS 中或 Bot 不在该群。")

    now = int(time.time())
    for group in groups:
        await store.save_group_snapshot(
            group_id=int(group.group_id),
            group_name=group.group_name,
            member_count=group.member_count,
            max_member_count=group.max_member_count,
            snapshot_at=now,
        )

    threshold = await resolve_capacity_threshold(entry)
    candidates = sorted(
        (group for group in groups if int(group.group_id) != int(entry.group_id)),
        key=lambda group: (
            group.max_member_count - group.member_count,
            -group.member_count,
        ),
        reverse=True,
    )
    usable_candidates = [
        group
        for group in candidates
        if group.max_member_count - group.member_count
        > plugin_config.group_capacity_reserve
    ]

    lines = [
        "【官网入口换群建议】",
        f"当前入口群：{entry.group_name}（{entry.group_id}）",
        f"当前人数：{entry.member_count}/{entry.max_member_count}",
        f"告警阈值：{threshold}",
    ]

    if entry.member_count < threshold:
        lines.append("结论：当前尚未达到换群阈值，可继续使用现入口群。")
    elif usable_candidates:
        recommended = usable_candidates[0]
        free_slots = recommended.max_member_count - recommended.member_count
        lines.extend(
            [
                "结论：入口群已达到或超过阈值，建议人工更换官网入口。",
                f"推荐目标：{recommended.group_name}（{recommended.group_id}）",
                f"目标人数：{recommended.member_count}/{recommended.max_member_count}",
                f"目标剩余名额：{free_slots}",
            ]
        )
    else:
        lines.append(
            "结论：入口群已达到阈值，但没有剩余名额充足的受管群，"
            "建议先清理沉默成员或准备新群。"
        )

    lines.append("说明：Bot 只给出建议，不会自动修改官网入口。")
    return "\n".join(lines)


async def monitor_capacity(bot: Bot) -> None:
    groups = await bot.get_group_list(no_cache=True)
    now = int(time.time())
    cooldown = plugin_config.capacity_alert_cooldown_hours * 3_600

    for group in groups:
        group_id = int(group.group_id)
        if group_id not in plugin_config.managed_group_ids:
            continue

        await store.save_group_snapshot(
            group_id=group_id,
            group_name=group.group_name,
            member_count=group.member_count,
            max_member_count=group.max_member_count,
            snapshot_at=now,
        )
        threshold = await resolve_capacity_threshold(group)
        if group.member_count < threshold:
            continue
        if not await store.should_send_capacity_alert(
            group_id=group_id,
            now=now,
            cooldown_seconds=cooldown,
        ):
            continue

        await send_admin_alert(
            bot,
            MessageView(
                module="群容量告警",
                status="需注意",
                summary="当前人数已达到容量告警阈值。",
                target=f"{group.group_name}（{group_id}）",
                facts=(
                    ("当前人数", f"{group.member_count}/{group.max_member_count}"),
                    ("告警阈值", str(threshold)),
                ),
                next_steps=(
                    f"@Bot 管理 群 {group_id}",
                    "@Bot 管理 成员",
                    "@Bot 管理 换群建议",
                ),
            ).render(),
        )
        await store.mark_capacity_alert_sent(group_id, now)


async def run_full_member_scan(bot: Bot) -> None:
    for group_id in sorted(plugin_config.managed_group_ids):
        try:
            await scan_group(bot, group_id)
        except Exception:
            logger.exception("定时成员扫描失败：group_id={}", group_id)
        await asyncio.sleep(1)


async def run_automatic_cleanups(bot: Bot) -> None:
    settings = await store.list_auto_cleanup_settings(enabled_only=True)
    interval_seconds = max(
        plugin_config.cleanup_auto_interval_hours,
        1,
    ) * 3_600

    for setting in settings:
        group_id = int(setting["group_id"])
        if (
            group_id not in plugin_config.managed_group_ids
            or group_id == plugin_config.management_group_id
        ):
            logger.warning(
                "跳过无效自动清理设置：group_id={}",
                group_id,
            )
            continue

        now = int(time.time())
        if not await store.should_run_auto_cleanup(
            group_id=group_id,
            now=now,
            interval_seconds=interval_seconds,
        ):
            continue
        operation_id = new_operation_id()

        inactive_days = int(
            setting["cleanup_inactive_days"]
            or plugin_config.cleanup_inactive_days_default
        )
        max_level = int(
            setting["cleanup_max_level"]
            if setting["cleanup_max_level"] is not None
            else plugin_config.cleanup_max_level_default
        )

        try:
            result = await scan_group(bot, group_id)
            execution = await execute_member_cleanup(
                bot,
                result,
                inactive_days=inactive_days,
                max_level=max_level,
            )
            detail = (
                f"days={inactive_days};max_level={max_level};"
                f"candidates={len(execution.candidates)};"
                f"attempted={len(execution.selected)};"
                f"removed={len(execution.removed_user_ids)};"
                f"failed={len(execution.failures)};"
                f"removed_ids={execution.removed_user_ids};"
                f"operation_id={operation_id}"
            )
            await store.record_audit(
                actor_id=int(bot.self_id),
                action="automatic_member_cleanup",
                target_group_id=group_id,
                detail=detail,
            )
            if execution.selected or execution.failures:
                try:
                    await send_admin_alert(
                        bot,
                        format_cleanup_execution(
                            result,
                            execution,
                            inactive_days=inactive_days,
                            max_level=max_level,
                            mode="自动",
                            reference=operation_id,
                        ),
                    )
                except Exception:
                    logger.exception(
                        "发送自动清理结果失败：group_id={}",
                        group_id,
                    )
        except Exception as error:
            logger.exception("自动清理执行失败：group_id={}", group_id)
            await store.record_audit(
                actor_id=int(bot.self_id),
                action="automatic_member_cleanup_failed",
                target_group_id=group_id,
                detail=f"error={type(error).__name__};operation_id={operation_id}",
            )
            try:
                await send_admin_alert(
                    bot,
                    MessageView(
                        module="自动成员清理",
                        status="未完成",
                        summary="自动清理执行失败，未能完成本批操作。",
                        target=f"群 {group_id}",
                        warnings=("请检查 Bot 群管理员权限，并根据参考编号查看服务器日志。",),
                        next_steps=(f"@Bot 管理 群 {group_id}", "@Bot 管理 成员"),
                        reference=operation_id,
                    ).render(),
                )
            except Exception:
                logger.exception(
                    "发送自动清理失败通知失败：group_id={}",
                    group_id,
                )
        finally:
            await store.mark_auto_cleanup_run(
                group_id=group_id,
                run_at=now,
            )
            await asyncio.sleep(1)


async def member_monitor_loop() -> None:
    await asyncio.sleep(plugin_config.member_scan_initial_delay_seconds)

    while True:
        bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
        if not bots:
            await asyncio.sleep(60)
            continue

        bot = bots[0]
        try:
            await monitor_capacity(bot)
            await run_full_member_scan(bot)
            await run_automatic_cleanups(bot)
        except Exception:
            logger.exception("定时群容量/成员扫描任务失败")

        await asyncio.sleep(max(plugin_config.member_scan_interval_hours, 1) * 3_600)


@driver.on_startup
async def start_member_monitor() -> None:
    global monitor_task

    monitor_task = asyncio.create_task(
        member_monitor_loop(),
        name="qqbot-member-monitor",
    )


@driver.on_shutdown
async def stop_member_monitor() -> None:
    if monitor_task is None:
        return

    monitor_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await monitor_task
