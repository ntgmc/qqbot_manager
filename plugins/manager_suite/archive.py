from __future__ import annotations

import asyncio
import contextlib
import time

from nonebot import get_driver, logger, on_type
from nonebot.adapters.milky.event import GroupMessageEvent, MessageRecallEvent

from .config import Config
from .database import plugin_config, store
from .utils import serialize_segments


driver = get_driver()
maintenance_task: asyncio.Task[None] | None = None

archive_message = on_type(GroupMessageEvent, priority=1, block=False)
archive_recall = on_type(MessageRecallEvent, priority=1, block=False)


@driver.on_startup
async def initialize_message_store() -> None:
    global maintenance_task

    await store.initialize()
    maintenance_task = asyncio.create_task(
        maintenance_loop(plugin_config),
        name="qqbot-manager-maintenance",
    )
    logger.info("管理套件消息数据库初始化完成：{}", store.path)


@driver.on_shutdown
async def stop_message_store_maintenance() -> None:
    if maintenance_task is None:
        return

    maintenance_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await maintenance_task


async def maintenance_loop(config: Config) -> None:
    while True:
        cutoff = int(time.time()) - config.message_retention_days * 86_400
        deleted = await store.purge_messages_before(cutoff)
        if deleted:
            logger.info("消息保留期清理完成：删除 {} 条过期消息", deleted)
        await asyncio.sleep(86_400)


@archive_message.handle()
async def handle_group_message(event: GroupMessageEvent) -> None:
    group_id = int(event.data.peer_id)
    if group_id not in plugin_config.managed_group_ids:
        return

    event_time = int(getattr(event.data, "time", 0) or time.time())

    try:
        await store.save_message(
            bot_id=int(event.self_id),
            group_id=group_id,
            sender_id=int(event.data.sender_id),
            message_seq=int(event.data.message_seq),
            event_time=event_time,
            plaintext=event.get_plaintext(),
            segments_json=serialize_segments(event.original_message),
        )
    except Exception:
        logger.exception(
            "保存群消息失败：group_id={}, message_seq={}",
            group_id,
            event.data.message_seq,
        )

@archive_recall.handle()
async def handle_message_recall(event: MessageRecallEvent) -> None:
    if event.data.message_scene != "group":
        return

    group_id = int(event.data.peer_id)
    if group_id not in plugin_config.managed_group_ids:
        return

    try:
        await store.mark_recalled(
            group_id=group_id,
            message_seq=int(event.data.message_seq),
            operator_id=int(event.data.operator_id),
        )
    except Exception:
        logger.exception(
            "更新撤回状态失败：group_id={}, message_seq={}",
            group_id,
            event.data.message_seq,
        )
