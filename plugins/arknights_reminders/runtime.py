from __future__ import annotations

import asyncio
import contextlib

import httpx
from nonebot import get_bots, get_driver, get_plugin_config, logger
from nonebot.adapters.milky import Bot

from plugins.bot_core.database import store as manager_store
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.runtime_config import runtime_settings

from .client import OfficialClient, PrtsClient
from .config import Config
from .database import ReminderDatabase
from .service import RefreshAlreadyRunning, ReminderService


plugin_config = get_plugin_config(Config)
driver = get_driver()
database = ReminderDatabase(plugin_config.arknights_reminder_database_path)

http_client: httpx.AsyncClient | None = None
reminder_service: ReminderService | None = None
refresh_loop_task: asyncio.Task[None] | None = None
dispatch_loop_task: asyncio.Task[None] | None = None
service_lock = asyncio.Lock()


async def restart_loops() -> None:
    global refresh_loop_task, dispatch_loop_task

    async with service_lock:
        if reminder_service is None:
            return
        for task in (refresh_loop_task, dispatch_loop_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        refresh_loop_task = asyncio.create_task(
            refresh_loop(reminder_service),
            name="qqbot-arknights-reminder-refresh-loop",
        )
        dispatch_loop_task = asyncio.create_task(
            dispatch_loop(reminder_service),
            name="qqbot-arknights-reminder-dispatch-loop",
        )


runtime_settings.register("arknights", plugin_config, reload_callback=restart_loops)


def get_service() -> ReminderService | None:
    return reminder_service


def get_active_bot() -> Bot | None:
    return next(
        (bot for bot in get_bots().values() if isinstance(bot, Bot)),
        None,
    )


async def refresh_loop(service: ReminderService) -> None:
    service.schedule_automatic_refresh()
    while True:
        await asyncio.sleep(
            plugin_config.arknights_reminder_refresh_interval_minutes * 60
        )
        try:
            if not service.schedule_automatic_refresh():
                logger.info("明日方舟截止事项刷新仍在运行，跳过本轮")
        except Exception:
            logger.exception("安排明日方舟截止事项刷新失败")


async def dispatch_loop(service: ReminderService) -> None:
    while True:
        try:
            bot = get_active_bot()
            if bot is not None:
                await service.dispatch_due(bot)
        except Exception:
            logger.exception("明日方舟截止提醒投递循环异常")
        await asyncio.sleep(
            plugin_config.arknights_reminder_dispatch_interval_seconds
        )


async def _stop_arknights_reminder_service() -> None:
    global http_client, reminder_service, refresh_loop_task, dispatch_loop_task

    for task in (refresh_loop_task, dispatch_loop_task):
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    refresh_loop_task = None
    dispatch_loop_task = None
    if reminder_service is not None:
        await reminder_service.cancel_refresh()
        reminder_service = None
    if http_client is not None:
        await http_client.aclose()
        http_client = None


async def sync_arknights_reminders() -> None:
    global http_client, reminder_service, refresh_loop_task, dispatch_loop_task

    async with service_lock:
        group_ids = plugin_settings.group_ids("arknights_reminders")
        if reminder_service is not None:
            for group_id in plugin_settings.allowed_group_ids() - group_ids:
                await database.cancel_pending_deliveries(group_id=group_id)
        if not group_ids:
            await _stop_arknights_reminder_service()
            logger.info("明日方舟截止提醒插件没有启用群")
            return
        if reminder_service is not None:
            return
        http_client = httpx.AsyncClient(
            timeout=plugin_config.arknights_reminder_request_timeout_seconds,
            follow_redirects=False,
            headers={
                "Accept": "application/json, text/html;q=0.9",
                "User-Agent": "qqbot-manager/arknights-reminders",
            },
        )
        reminder_service = ReminderService(
            plugin_config,
            database,
            PrtsClient(plugin_config, http_client),
            OfficialClient(plugin_config, http_client),
        )
        await reminder_service.initialize()
        refresh_loop_task = asyncio.create_task(
            refresh_loop(reminder_service),
            name="qqbot-arknights-reminder-refresh-loop",
        )
        dispatch_loop_task = asyncio.create_task(
            dispatch_loop(reminder_service),
            name="qqbot-arknights-reminder-dispatch-loop",
        )
        logger.info(
            "明日方舟截止提醒已启动：groups={};refresh={}m;dispatch={}s",
            len(group_ids),
            plugin_config.arknights_reminder_refresh_interval_minutes,
            plugin_config.arknights_reminder_dispatch_interval_seconds,
        )


plugin_settings.register_reload(
    "arknights_reminders",
    sync_arknights_reminders,
)


@driver.on_startup
async def start_arknights_reminders() -> None:
    await manager_store.initialize()
    await runtime_settings.load()
    await plugin_settings.load()
    await sync_arknights_reminders()


@driver.on_shutdown
async def stop_arknights_reminders() -> None:
    async with service_lock:
        await _stop_arknights_reminder_service()
