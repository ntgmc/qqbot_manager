from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from nonebot import get_driver, get_plugin_config, logger

from .client import PrtsClient
from .config import Config
from .database import DifficultyDatabase
from .service import DifficultyService, RefreshAlreadyRunning


plugin_config = get_plugin_config(Config)
driver = get_driver()
database = DifficultyDatabase(plugin_config.prts_difficulty_database_path)

http_client: httpx.AsyncClient | None = None
difficulty_service: DifficultyService | None = None
schedule_task: asyncio.Task[None] | None = None


def get_service() -> DifficultyService | None:
    return difficulty_service


def seconds_until_refresh(config: Config, now: datetime | None = None) -> float:
    timezone = ZoneInfo(config.timezone)
    current = now.astimezone(timezone) if now is not None else datetime.now(timezone)
    hour, minute = config.refresh_hour_minute
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return max(1.0, (target - current).total_seconds())


async def daily_refresh_loop(service: DifficultyService, config: Config) -> None:
    while True:
        await asyncio.sleep(seconds_until_refresh(config))
        try:
            await service.refresh(force=True)
        except RefreshAlreadyRunning:
            logger.info("PRTS 定时刷新触发时已有刷新任务运行，已跳过")
        except Exception:
            logger.exception("PRTS 定时刷新任务异常")


@driver.on_startup
async def start_prts_difficulty() -> None:
    global http_client, difficulty_service, schedule_task

    if not plugin_config.prts_difficulty_enabled:
        logger.info("PRTS Plus 关卡难度插件未启用")
        return

    await database.initialize()
    http_client = httpx.AsyncClient(
        timeout=plugin_config.prts_request_timeout_seconds,
        follow_redirects=False,
        headers={
            "Accept": "application/json",
            "User-Agent": "qqbot-manager/prts-difficulty",
        },
    )
    api_client = PrtsClient(plugin_config, http_client)
    package_directory = Path(__file__).resolve().parent
    difficulty_service = DifficultyService(
        plugin_config,
        database,
        api_client,
        package_directory / "resources" / "operators.json",
        plugin_config.prts_difficulty_database_path.parent / "prts_operators.json",
    )
    schedule_task = asyncio.create_task(
        daily_refresh_loop(difficulty_service, plugin_config),
        name="qqbot-prts-difficulty-schedule",
    )
    if await database.is_stale(plugin_config.prts_stale_hours):
        difficulty_service.schedule_refresh(force=True)
    logger.info(
        "PRTS Plus 关卡难度插件已启动：groups={};refresh_time={}",
        len(plugin_config.prts_difficulty_group_ids),
        plugin_config.prts_refresh_time,
    )


@driver.on_shutdown
async def stop_prts_difficulty() -> None:
    global http_client, difficulty_service, schedule_task

    if schedule_task is not None:
        schedule_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await schedule_task
        schedule_task = None
    if difficulty_service is not None:
        await difficulty_service.cancel_refresh()
        difficulty_service = None
    if http_client is not None:
        await http_client.aclose()
        http_client = None
