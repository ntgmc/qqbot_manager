from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import Any

from nonebot import get_bots, get_driver, logger
from nonebot.adapters.milky import Bot

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import new_operation_id
from plugins.bot_core.notifications import send_admin_alert, send_owner_alert
from plugins.bot_core.permissions import permissions, target_group_ids
from plugins.bot_core.utils import format_timestamp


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
    protected = {int(user_id) for user_id in permissions.cached_super_admin_ids()}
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
    min_remaining_members: int,
) -> tuple[list[Any], int]:
    population_limit = max(
        int(result.group.member_count) - min_remaining_members,
        0,
    )
    selected_count = min(len(candidates), population_limit)
    selected = candidates[:selected_count]
    skipped_by_minimum = max(
        len(candidates) - selected_count,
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
        "👥 【群成员统计】\n"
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
    protected = len(low_level_inactive) - len(candidates)
    projected_count = max(result.group.member_count - len(candidates), 0)
    sample_lines = []
    for member in candidates[:10]:
        label = member.card or member.nickname or str(member.user_id)
        sample_lines.append(
            f"- {label}（{member.user_id}），等级 "
            f"{int(getattr(member, 'level', 0) or 0)}，最后活动 "
            f"{format_timestamp(get_member_activity_time(member), plugin_config.timezone)}"
        )
    lines = [
        "🧹 【清理预览】",
        f"群：{result.group.group_name}（{result.group.group_id}）",
        f"清理条件：至少 {inactive_days} 天未发言且群等级 ≤ {level_limit}",
    ]
    if len(inactive) != len(low_level_inactive):
        lines.append(f"符合未发言条件：{len(inactive)}，同时满足等级条件：{len(low_level_inactive)}")
    if protected:
        lines.append(f"因角色或保护名单排除：{protected}")
    lines.extend([
        f"本次可清理人数：{len(candidates)}",
        f"群人数：{result.group.member_count} → {projected_count}",
    ])
    if sample_lines:
        lines.extend(["候选示例（最多 10 人）：", *sample_lines])
    lines.extend(["", "尚未移除任何成员，请核对以上预览。"])
    return "\n".join(lines)


async def execute_member_cleanup(
    bot: Bot,
    result: GroupScanResult,
    *,
    inactive_days: int,
    max_level: int,
    allowed_user_ids: set[int] | None = None,
    respect_minimum_population: bool = True,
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
    if respect_minimum_population:
        selected, skipped_by_minimum = select_cleanup_batch(
            result,
            candidates,
            min_remaining_members=plugin_config.cleanup_min_remaining_members,
        )
    else:
        selected, skipped_by_minimum = candidates, 0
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
            await store.record_member_cleanup(
                group_id=group_id,
                user_id=user_id,
                reason=f"至少 {inactive_days} 天未发言且群等级 ≤ {max_level}",
            )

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
    lines = [
        f"{mode}清理完成：{_cleanup_counts(execution)}",
        f"群：{result.group.group_name}（{result.group.group_id}）",
        f"条件：未发言 {inactive_days} 天且等级 ≤ {max_level}",
        *_cleanup_details(execution, reference=reference),
    ]
    return "\n".join(lines)


def _cleanup_counts(execution: CleanupExecutionResult) -> str:
    counts = f"成功 {len(execution.removed_user_ids)}"
    if execution.failures:
        counts += f"，失败 {len(execution.failures)}"
    return counts


def _cleanup_details(
    execution: CleanupExecutionResult, *, reference: str | None = None,
) -> list[str]:
    lines: list[str] = []
    if len(execution.candidates) != len(execution.selected):
        lines.append(f"当前符合条件/实际尝试：{len(execution.candidates)}/{len(execution.selected)}")
    if execution.failures:
        lines.append("失败 QQ：" + "、".join(str(item[0]) for item in execution.failures))
    skipped_reasons = {
        **execution.skipped_reasons,
        "最低人数限制": execution.skipped_by_minimum,
    }
    for reason, count in sorted(skipped_reasons.items()):
        if count:
            lines.append(f"跳过 {reason}：{count}")
    if reference and lines:
        lines.append(f"操作编号：{reference}")
    return lines


def _format_automatic_cleanup_summary(
    summaries: dict[tuple[int, int], list[str]], *, title: str,
) -> str:
    sections = [title]
    for (days, level), groups in summaries.items():
        sections.append(f"条件：未发言 {days} 天且等级 ≤ {level}\n" + "\n".join(groups))
    return "\n\n".join(sections)


async def run_full_member_scan(bot: Bot) -> None:
    for group_id in sorted(target_group_ids()):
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
    summaries: dict[tuple[int, int], list[str]] = {}
    failure_summaries: dict[tuple[int, int], list[str]] = {}

    for setting in settings:
        group_id = int(setting["group_id"])
        if (
            group_id not in target_group_ids()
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

        completed = False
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
                f"failed_ids={[item[0] for item in execution.failures[:10]]};"
                f"operation_id={operation_id}"
            )
            await store.record_audit(
                operation_id=operation_id,
                actor_id=int(bot.self_id),
                actor_role="bot",
                action="automatic_member_cleanup",
                target_group_id=group_id,
                outcome=(
                    "success" if not execution.failures else "platform_failure"
                ),
                detail=detail,
            )
            if execution.selected or execution.failures:
                lines = [
                    f"{result.group.group_name}（{group_id}）：{_cleanup_counts(execution)}",
                    *_cleanup_details(execution, reference=operation_id),
                ]
                target_summaries = failure_summaries if execution.failures else summaries
                target_summaries.setdefault((inactive_days, max_level), []).append("\n".join(lines))
            completed = not execution.failures
        except Exception as error:
            logger.exception("自动清理执行失败：group_id={}", group_id)
            await store.record_audit(
                operation_id=operation_id,
                actor_id=int(bot.self_id),
                actor_role="bot",
                action="automatic_member_cleanup_failed",
                target_group_id=group_id,
                outcome="platform_failure",
                detail=f"error={type(error).__name__};operation_id={operation_id}",
            )
            failure_summaries.setdefault((inactive_days, max_level), []).append(
                f"群 {group_id}：清理失败（{type(error).__name__}）\n操作编号：{operation_id}"
            )
        finally:
            if completed:
                await store.mark_auto_cleanup_run(
                    group_id=group_id,
                    run_at=now,
                )
            await asyncio.sleep(1)

    if summaries:
        try:
            await send_admin_alert(
                bot, _format_automatic_cleanup_summary(summaries, title="自动清理完成"),
                mention_admins=False,
            )
        except Exception:
            logger.exception("发送自动清理汇总失败")
    if failure_summaries:
        try:
            await send_owner_alert(bot, _format_automatic_cleanup_summary(
                failure_summaries, title="自动清理结果（含异常）",
            ))
        except Exception:
            logger.exception("私聊主人发送自动清理异常汇总失败")


async def member_monitor_loop(*, initial_delay: bool = True) -> None:
    if initial_delay:
        await asyncio.sleep(plugin_config.member_scan_initial_delay_seconds)

    while True:
        bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
        if not bots:
            await asyncio.sleep(60)
            continue

        bot = bots[0]
        try:
            await run_full_member_scan(bot)
            await run_automatic_cleanups(bot)
        except Exception:
            logger.exception("定时成员扫描任务失败")

        await asyncio.sleep(max(plugin_config.member_scan_interval_hours, 1) * 3_600)


@driver.on_startup
async def start_member_monitor() -> None:
    global monitor_task

    monitor_task = asyncio.create_task(
        member_monitor_loop(),
        name="qqbot-member-monitor",
    )


async def restart_member_monitor() -> None:
    global monitor_task

    if monitor_task is None:
        return
    monitor_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await monitor_task
    monitor_task = asyncio.create_task(
        member_monitor_loop(initial_delay=False),
        name="qqbot-member-monitor",
    )


@driver.on_shutdown
async def stop_member_monitor() -> None:
    if monitor_task is None:
        return

    monitor_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await monitor_task
