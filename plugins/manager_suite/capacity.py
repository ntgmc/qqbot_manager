from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from nonebot.adapters.milky import Bot

from plugins.bot_core.database import DEFAULT_MANAGEMENT_GROUP_ID, plugin_config, store
from plugins.bot_core.interaction import InputError, PlatformFailure
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.utils import format_timestamp


@dataclass(frozen=True, slots=True)
class GroupCapacity:
    group_id: int
    name: str
    alias: str
    member_count: int
    max_member_count: int
    free_slots: int


@dataclass(frozen=True, slots=True)
class CapacityBucket:
    start: int
    end: int
    count: int


@dataclass(frozen=True, slots=True)
class CapacityReport:
    management_group_id: int
    name: str
    queried_at: int
    group_count: int
    total_members: int
    total_free_slots: int
    distribution: list[CapacityBucket]
    recommendations: list[GroupCapacity]
    unavailable_group_ids: list[int]
    unjoined_group_ids: list[int]


async def query_group_capacity(bot: Bot | None, management_group_id: int | None = None) -> CapacityReport:
    selected = (await store.get_primary_management_group() if management_group_id is None
                else await store.get_management_group(management_group_id))
    if selected is None:
        raise InputError("管理分组不存在。")
    if bot is None:
        raise PlatformFailure("Bot 当前离线，无法查询群容量。")
    assignments, aliases = await asyncio.gather(
        store.list_management_group_assignments(), store.list_group_aliases(),
    )
    group_ids = {
        group_id for group_id in plugin_settings.allowed_group_ids()
        if assignments.get(group_id, DEFAULT_MANAGEMENT_GROUP_ID) == int(selected["id"])
    }
    try:
        joined = await asyncio.wait_for(bot.get_group_list(no_cache=True), timeout=10)
    except Exception as error:
        raise PlatformFailure("无法获取 Bot 已加入的群，请稍后重试。") from error
    joined_ids = {int(group.group_id) for group in joined}
    targets = sorted(group_ids & joined_ids)
    latest = await store.latest_group_snapshots(targets)
    alias_by_id = {int(row["group_id"]): str(row["alias"]) for row in aliases}
    semaphore = asyncio.Semaphore(5)

    async def fetch(group_id: int) -> GroupCapacity | None:
        async with semaphore:
            try:
                group = await asyncio.wait_for(bot.get_group_info(group_id=group_id, no_cache=True), timeout=10)
                members, maximum = int(group.member_count), int(group.max_member_count)
                if members < 0 or maximum <= 0:
                    raise ValueError("invalid group capacity")
                name = str(group.group_name)
            except Exception:
                previous = latest.get(group_id)
                if previous is None:
                    return None
                members, maximum = int(previous["member_count"]), int(previous["max_member_count"])
                name = str(previous["group_name"])
            else:
                await store.save_group_snapshot(
                    group_id=group_id, group_name=name, member_count=members,
                    max_member_count=maximum, snapshot_at=int(time.time()),
                )
            return GroupCapacity(group_id, name, alias_by_id.get(group_id, ""), members, maximum,
                                 max(maximum - members, 0))

    results = await asyncio.gather(*(fetch(group_id) for group_id in targets))
    groups = [group for group in results if group is not None]
    buckets = Counter(group.member_count // 300 * 300 for group in groups)
    return CapacityReport(
        management_group_id=int(selected["id"]), name=str(selected["name"]),
        queried_at=int(time.time()), group_count=len(groups),
        total_members=sum(group.member_count for group in groups),
        total_free_slots=sum(group.free_slots for group in groups),
        distribution=[CapacityBucket(start, start + 299, count) for start, count in sorted(buckets.items())],
        recommendations=sorted((group for group in groups if group.free_slots > 0),
                               key=lambda group: (-group.free_slots, group.group_id))[:3],
        unavailable_group_ids=[group_id for group_id, result in zip(targets, results) if result is None],
        unjoined_group_ids=sorted(group_ids - joined_ids),
    )


def format_group_capacity(report: CapacityReport) -> str:
    lines = [f"群容量：{report.name}",
             f"查询时间：{format_timestamp(report.queried_at, plugin_config.timezone)}",
             f"已获取容量：{report.group_count} 个群 · 总人数 {report.total_members} · 总空位 {report.total_free_slots}"]
    lines.extend(f"{bucket.start}–{bucket.end} 人：{bucket.count} 个群" for bucket in report.distribution)
    if report.recommendations:
        lines.append("最优接收群：")
        for index, group in enumerate(report.recommendations, 1):
            label = group.name or group.alias or "未命名群"
            alias = f" · {group.alias}" if group.alias and group.alias != label else ""
            lines.append(f"{index}. {label}{alias}（{group.group_id}）"
                         f"\n   {group.member_count}/{group.max_member_count} 人 · 剩余 {group.free_slots} 个空位")
    else:
        lines.append("暂无可接收群")
    if report.unavailable_group_ids:
        lines.append("未获取容量：" + "、".join(map(str, report.unavailable_group_ids)))
    if report.unjoined_group_ids:
        lines.append("未加入的预设群：" + "、".join(map(str, report.unjoined_group_ids)))
    return "\n".join(lines)
