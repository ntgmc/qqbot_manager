from __future__ import annotations

import asyncio
import contextlib

import httpx
from nonebot import get_bots, get_driver, get_plugin_config, logger
from nonebot.adapters.milky import Bot

from plugins.manager_suite.database import plugin_config as manager_config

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


def get_service() -> ReminderService | None:
    return reminder_service


def get_active_bot() -> Bot | None:
    return next(
        (bot for bot in get_bots().values() if isinstance(bot, Bot)),
        None,
    )


async def refresh_loop(service: ReminderService) -> None:
    service.schedule_refresh("全部")
    while True:
        await asyncio.sleep(
            plugin_config.arknights_reminder_refresh_interval_minutes * 60
        )
        try:
            if not service.schedule_refresh("全部"):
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


@driver.on_startup
async def start_arknights_reminders() -> None:
    global http_client, reminder_service, refresh_loop_task, dispatch_loop_task

    if not plugin_config.arknights_reminders_enabled:
        logger.info("明日方舟截止提醒插件未启用")
        return

    managed_groups = {int(value) for value in manager_config.managed_group_ids}
    invalid_groups = set(plugin_config.arknights_reminder_group_ids) - managed_groups
    if invalid_groups:
        raise RuntimeError(
            "ARKNIGHTS_REMINDER_GROUP_IDS 必须是 MANAGED_GROUP_IDS 的子集："
            + ",".join(str(value) for value in sorted(invalid_groups))
        )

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
        len(plugin_config.arknights_reminder_group_ids),
        plugin_config.arknights_reminder_refresh_interval_minutes,
        plugin_config.arknights_reminder_dispatch_interval_seconds,
    )


@driver.on_shutdown
async def stop_arknights_reminders() -> None:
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
