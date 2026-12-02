from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterable
from dataclasses import dataclass

from nonebot import get_bots, get_driver, logger, on_type
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupWholeMuteEvent

from plugins.bot_core.database import store
from plugins.bot_core.interaction import new_operation_id
from plugins.bot_core.permissions import target_group_ids


@dataclass(frozen=True, slots=True)
class BulkResult:
    succeeded: tuple[int, ...]
    failed: tuple[int, ...]


async def lock_group(
    bot: Bot,
    *,
    group_id: int,
    minutes: int,
    actor_id: int,
) -> int:
    unlock_at = int(time.time()) + minutes * 60
    setting = await store.get_verification_setting(group_id)
    changed = await store.downgrade_group_verification_to_private(
        group_id=group_id,
        updated_by=actor_id,
    )
    try:
        await store.set_group_lock(group_id, unlock_at, actor_id)
        await store.set_group_whole_mute_state(
            group_id=group_id,
            is_mute=True,
            operator_id=actor_id,
            verification_mode_before_mute="group" if changed else None,
        )
        await bot.set_group_whole_mute(group_id=group_id, is_mute=True)
    except Exception:
        with contextlib.suppress(Exception):
            await store.delete_group_lock(group_id)
        with contextlib.suppress(Exception):
            await store.set_group_whole_mute_state(
                group_id=group_id,
                is_mute=False,
                operator_id=actor_id,
            )
        if changed:
            with contextlib.suppress(Exception):
                await store.set_verification_setting(
                    group_id=group_id,
                    mode="group",
                    timeout_seconds=int(setting["timeout_seconds"]),
                    reject_add_request=bool(setting["reject_add_request"]),
                    updated_by=int(setting["updated_by"]),
                )
        raise
    if changed:
        logger.info(
            "全群禁言期间自动将入群验证切换为私聊模式：group_id={}",
            group_id,
        )
    return unlock_at


async def unlock_group(bot: Bot, *, group_id: int) -> None:
    await bot.set_group_whole_mute(group_id=group_id, is_mute=False)
    await store.delete_group_lock(group_id)
    restored = await store.restore_group_verification_from_whole_mute(
        group_id=group_id,
        updated_by=int(bot.self_id),
    )
    await store.set_group_whole_mute_state(
        group_id=group_id,
        is_mute=False,
        operator_id=int(bot.self_id),
    )
    if restored:
        logger.info(
            "全群禁言结束，自动恢复群聊模式入群验证：group_id={}",
            group_id,
        )


whole_mute_events = on_type(GroupWholeMuteEvent, priority=2, block=False)


@whole_mute_events.handle()
async def handle_group_whole_mute_event(
    bot: Bot,
    event: GroupWholeMuteEvent,
) -> None:
    group_id = int(event.data.group_id)
    if group_id not in target_group_ids():
        return
    operator_id = int(event.data.operator_id)
    is_mute = bool(event.data.is_mute)
    if not is_mute:
        await store.delete_group_lock(group_id)
        restored = await store.restore_group_verification_from_whole_mute(
            group_id=group_id,
            updated_by=operator_id,
        )
        await store.set_group_whole_mute_state(
            group_id=group_id,
            is_mute=False,
            operator_id=operator_id,
        )
        if restored:
            logger.info(
                "全群禁言结束，自动恢复群聊模式入群验证：group_id={}",
                group_id,
            )
        return
    changed = await store.downgrade_group_verification_to_private(
        group_id=group_id,
        updated_by=operator_id,
    )
    await store.set_group_whole_mute_state(
        group_id=group_id,
        is_mute=True,
        operator_id=operator_id,
        verification_mode_before_mute="group" if changed else None,
    )
    if changed:
        logger.info(
            "检测到全群禁言，自动将入群验证切换为私聊模式：group_id={}",
            group_id,
        )


async def lock_all_groups(
    bot: Bot,
    *,
    minutes: int,
    actor_id: int,
    group_ids: Iterable[int] | None = None,
) -> BulkResult:
    succeeded: list[int] = []
    failed: list[int] = []
    for group_id in sorted(target_group_ids() if group_ids is None else group_ids):
        try:
            await lock_group(
                bot,
                group_id=group_id,
                minutes=minutes,
                actor_id=actor_id,
            )
        except Exception:
            failed.append(group_id)
            logger.exception("全局锁群失败：group_id={}", group_id)
        else:
            succeeded.append(group_id)
    return BulkResult(tuple(succeeded), tuple(failed))


async def unlock_all_groups(
    bot: Bot,
    *,
    group_ids: Iterable[int] | None = None,
) -> BulkResult:
    succeeded: list[int] = []
    failed: list[int] = []
    for group_id in sorted(target_group_ids() if group_ids is None else group_ids):
        try:
            await unlock_group(bot, group_id=group_id)
        except Exception:
            failed.append(group_id)
            logger.exception("全局解锁失败：group_id={}", group_id)
        else:
            succeeded.append(group_id)
    return BulkResult(tuple(succeeded), tuple(failed))


async def unlock_expired_groups(bot: Bot, *, now: int | None = None) -> None:
    current = int(time.time()) if now is None else now
    for lock in await store.list_group_locks():
        group_id = int(lock["group_id"])
        if group_id not in target_group_ids():
            await store.delete_group_lock(group_id)
            continue
        if int(lock["unlock_at"]) > current:
            continue
        operation_id = new_operation_id()
        try:
            await unlock_group(bot, group_id=group_id)
        except Exception as error:
            logger.exception("定时解锁失败：group_id={}", group_id)
            outcome = "platform_failure"
            detail = f"error={type(error).__name__}"
        else:
            outcome = "success"
            detail = "expired=true"
        try:
            await store.record_audit(
                operation_id=operation_id,
                actor_id=int(bot.self_id),
                actor_role="bot",
                action="scheduled_group_unlock",
                target_group_id=group_id,
                outcome=outcome,
                detail=detail,
            )
        except Exception:
            logger.exception("记录定时解锁审计失败：operation_id={}", operation_id)


driver = get_driver()
lock_task: asyncio.Task[None] | None = None


async def lock_monitor_loop() -> None:
    while True:
        bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
        if bots:
            try:
                await unlock_expired_groups(bots[0])
            except Exception:
                logger.exception("定时锁群恢复任务失败")
        await asyncio.sleep(10)


@driver.on_startup
async def start_lock_monitor() -> None:
    global lock_task

    lock_task = asyncio.create_task(
        lock_monitor_loop(), name="qqbot-group-lock-monitor"
    )


@driver.on_shutdown
async def stop_lock_monitor() -> None:
    if lock_task is None:
        return
    lock_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await lock_task
