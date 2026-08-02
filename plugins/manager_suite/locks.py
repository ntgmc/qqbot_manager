from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterable
from dataclasses import dataclass

from nonebot import get_bots, get_driver, logger
from nonebot.adapters.milky import Bot

from .database import store
from .interaction import new_operation_id
from .permissions import target_group_ids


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
    await store.set_group_lock(group_id, unlock_at, actor_id)
    try:
        await bot.set_group_whole_mute(group_id=group_id, is_mute=True)
    except Exception:
        await store.delete_group_lock(group_id)
        raise
    return unlock_at


async def unlock_group(bot: Bot, *, group_id: int) -> None:
    await bot.set_group_whole_mute(group_id=group_id, is_mute=False)
    await store.delete_group_lock(group_id)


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
