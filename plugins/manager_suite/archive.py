from __future__ import annotations

import asyncio
import contextlib
import time

from nonebot import get_driver, logger, on_type
from nonebot.adapters.milky.event import GroupMessageEvent, MessageRecallEvent

from .config import Config
from .database import plugin_config, store
from .plugin_settings import plugin_settings
from .runtime_config import runtime_settings
from .utils import serialize_segments


driver = get_driver()
maintenance_task: asyncio.Task[None] | None = None
archive_writer_task: asyncio.Task[None] | None = None
archive_queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=2_000)
ARCHIVE_BATCH_SIZE = 100
ARCHIVE_FLUSH_SECONDS = 0.05

archive_message = on_type(GroupMessageEvent, priority=1, block=False)
archive_recall = on_type(MessageRecallEvent, priority=1, block=False)


async def reload_manager_tasks() -> None:
    from .member_stats import restart_member_monitor
    from .qa import qa_cache
    from .website_notifications import restart_website_notification_task

    await plugin_settings.load()
    qa_cache.clear()
    await restart_member_monitor()
    await restart_website_notification_task()


runtime_settings.register(
    "manager",
    plugin_config,
    reload_callback=reload_manager_tasks,
)
plugin_settings.register_reload("manager_suite", reload_manager_tasks)


@driver.on_startup
async def initialize_message_store() -> None:
    global archive_writer_task, maintenance_task

    await store.initialize()
    await runtime_settings.load()
    await plugin_settings.load()
    archive_writer_task = asyncio.create_task(
        archive_writer_loop(),
        name="qqbot-manager-archive-writer",
    )
    maintenance_task = asyncio.create_task(
        maintenance_loop(plugin_config),
        name="qqbot-manager-maintenance",
    )
    logger.info("管理套件消息数据库初始化完成：{}", store.path)


@driver.on_shutdown
async def stop_message_store_maintenance() -> None:
    global archive_writer_task, maintenance_task

    if archive_writer_task is not None:
        await archive_queue.join()
        archive_writer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await archive_writer_task
        archive_writer_task = None
    if maintenance_task is not None:
        maintenance_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await maintenance_task
        maintenance_task = None


async def archive_writer_loop() -> None:
    while True:
        batch = [await archive_queue.get()]
        try:
            await asyncio.sleep(ARCHIVE_FLUSH_SECONDS)
            while len(batch) < ARCHIVE_BATCH_SIZE:
                try:
                    batch.append(archive_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            await store.save_messages(batch)
        except Exception:
            logger.exception("批量保存群消息失败：count={}", len(batch))
        finally:
            for _ in batch:
                archive_queue.task_done()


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
    if not plugin_settings.is_enabled("manager_suite", group_id):
        return

    event_time = int(getattr(event.data, "time", 0) or time.time())

    try:
        await archive_queue.put(
            {
                "bot_id": int(event.self_id),
                "group_id": group_id,
                "sender_id": int(event.data.sender_id),
                "message_seq": int(event.data.message_seq),
                "event_time": event_time,
                "plaintext": event.get_plaintext(),
                "segments_json": serialize_segments(event.original_message),
            }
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
    if not plugin_settings.is_enabled("manager_suite", group_id):
        return

    try:
        await archive_queue.join()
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
