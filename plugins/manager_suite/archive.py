from __future__ import annotations

import asyncio
import contextlib
import time

from nonebot import get_bots, get_driver, logger, on_type
from nonebot.adapters.milky.event import GroupMessageEvent, MessageRecallEvent

from plugins.bot_core.config import Config
from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.notifications import send_owner_alert
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.runtime_config import runtime_settings
from .retention import purge_generated_files
from plugins.bot_core.utils import serialize_segments


driver = get_driver()
maintenance_task: asyncio.Task[None] | None = None
archive_writer_task: asyncio.Task[None] | None = None
archive_queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=2_000)
ARCHIVE_BATCH_SIZE = 100
ARCHIVE_FLUSH_SECONDS = 0.05
ARCHIVE_SHUTDOWN_SECONDS = 30
ARCHIVE_RETRY_SECONDS = 1
ARCHIVE_RETRY_MAX_SECONDS = 60
MAINTENANCE_RETRY_SECONDS = 60
MAINTENANCE_RETRY_MAX_SECONDS = 3600
STORAGE_ALERT_FAILURES = 3
archive_pending_batch: list[dict[str, object]] = []
archive_dropped_events = 0
archive_overflow_last_alert: float | None = None
archive_overflow_alert_task: asyncio.Task[None] | None = None
ARCHIVE_OVERFLOW_ALERT_SECONDS = 60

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
    store.archive_enqueue = lambda event: enqueue_archive_event(archive_queue, event)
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
    global archive_writer_task, maintenance_task, archive_overflow_alert_task

    if maintenance_task is not None:
        maintenance_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await maintenance_task
        maintenance_task = None
    if archive_writer_task is not None:
        try:
            await asyncio.wait_for(archive_queue.join(), timeout=ARCHIVE_SHUTDOWN_SECONDS)
        except asyncio.TimeoutError:
            logger.error(
                "消息归档关闭等待超时：待重试 {} 条，队列 {} 条；未写入消息仅保存在内存中",
                len(archive_pending_batch), archive_queue.qsize(),
            )
        archive_writer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await archive_writer_task
        archive_writer_task = None
    if archive_overflow_alert_task is not None:
        archive_overflow_alert_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await archive_overflow_alert_task
        archive_overflow_alert_task = None
    store.archive_enqueue = None


def enqueue_archive_event(
    queue: asyncio.Queue[dict[str, object]], event: dict[str, object],
) -> None:
    global archive_dropped_events, archive_overflow_last_alert, archive_overflow_alert_task

    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:
        archive_dropped_events += 1
        now = time.monotonic()
        if (
            archive_overflow_last_alert is not None
            and now - archive_overflow_last_alert < ARCHIVE_OVERFLOW_ALERT_SECONDS
        ) or (
            archive_overflow_alert_task is not None
            and not archive_overflow_alert_task.done()
        ):
            return
        archive_overflow_last_alert = now
        body = (
            f"消息归档队列已满（容量 {queue.maxsize}），累计丢弃 {archive_dropped_events} 条新事件"
            "（消息或撤回标记）；风控和命令继续处理，请检查数据库和磁盘。"
        )
        logger.error(body)
        archive_overflow_alert_task = asyncio.create_task(
            _storage_alert(body), name="qqbot-manager-archive-overflow-alert",
        )


async def _storage_alert(body: str) -> None:
    bot = next(iter(get_bots().values()), None)
    if bot is None:
        logger.error(body)
        return
    try:
        await asyncio.wait_for(send_owner_alert(bot, body), timeout=10)
    except Exception:
        logger.exception("发送消息存储故障告警失败")


async def archive_writer_loop() -> None:
    failures = 0
    retry_seconds = ARCHIVE_RETRY_SECONDS
    while True:
        if not archive_pending_batch:
            archive_pending_batch.append(await archive_queue.get())
            await asyncio.sleep(ARCHIVE_FLUSH_SECONDS)
            while len(archive_pending_batch) < ARCHIVE_BATCH_SIZE:
                try:
                    archive_pending_batch.append(archive_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
        try:
            await store.save_archive_batch(list(archive_pending_batch))
        except Exception:
            failures += 1
            logger.exception("批量保存群消息失败：count={}，将重试", len(archive_pending_batch))
            if failures == STORAGE_ALERT_FAILURES:
                await _storage_alert("消息归档连续写入失败，正在重试；请检查数据库和磁盘。")
            await asyncio.sleep(retry_seconds)
            retry_seconds = min(retry_seconds * 2, ARCHIVE_RETRY_MAX_SECONDS)
            continue
        for _ in archive_pending_batch:
            archive_queue.task_done()
        archive_pending_batch.clear()
        failures = 0
        retry_seconds = ARCHIVE_RETRY_SECONDS


async def maintenance_loop(config: Config) -> None:
    failures = 0
    retry_seconds = MAINTENANCE_RETRY_SECONDS
    while True:
        try:
            now = int(time.time())
            cutoff = now - config.message_retention_days * 86_400
            deleted = await store.purge_messages_before(cutoff)
            if deleted:
                logger.info("消息保留期清理完成：删除 {} 条过期消息", deleted)
            if config.data_retention_cleanup_enabled:
                from plugins.codex_notify import notification_service

                cutoff = now - config.export_report_retention_days * 86_400
                reports = await store.purge_analysis_reports_before(cutoff)
                files = await asyncio.to_thread(purge_generated_files, config, cutoff=cutoff)
                if reports or files:
                    logger.info("派生数据清理完成：报告 {} 条，文件 {} 个", reports, files)
                await notification_service.cleanup_once(now=now)
        except Exception:
            failures += 1
            logger.exception("数据保留期清理失败，将重试")
            if failures == STORAGE_ALERT_FAILURES:
                await _storage_alert("数据保留期清理连续失败，正在重试；请检查数据库和磁盘。")
            await asyncio.sleep(retry_seconds)
            retry_seconds = min(retry_seconds * 2, MAINTENANCE_RETRY_MAX_SECONDS)
            continue
        failures = 0
        retry_seconds = MAINTENANCE_RETRY_SECONDS
        await asyncio.sleep(86_400)


@archive_message.handle()
async def handle_group_message(event: GroupMessageEvent) -> None:
    group_id = int(event.data.peer_id)
    if not plugin_settings.is_enabled("manager_suite", group_id):
        return

    event_time = int(getattr(event.data, "time", 0) or time.time())

    try:
        enqueue_archive_event(
            archive_queue,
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
