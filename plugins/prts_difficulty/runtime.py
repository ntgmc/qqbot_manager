from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from nonebot import get_driver, get_plugin_config, logger

from plugins.bot_core.database import store as manager_store
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.runtime_config import runtime_settings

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
service_lock = asyncio.Lock()


async def restart_schedule() -> None:
    global schedule_task

    if difficulty_service is None:
        return
    if schedule_task is not None:
        schedule_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await schedule_task
    schedule_task = asyncio.create_task(
        daily_refresh_loop(difficulty_service, plugin_config),
        name="qqbot-prts-difficulty-schedule",
    )


runtime_settings.register("prts", plugin_config, reload_callback=restart_schedule)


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


async def _stop_prts_difficulty_service() -> None:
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


async def sync_prts_difficulty() -> None:
    global http_client, difficulty_service, schedule_task

    async with service_lock:
        group_ids = plugin_settings.group_ids("prts_difficulty")
        if not group_ids:
            await _stop_prts_difficulty_service()
            logger.info("PRTS Plus 关卡难度插件没有启用群")
            return
        if difficulty_service is not None:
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
            len(group_ids),
            plugin_config.prts_refresh_time,
        )


async def clear_prts_cache() -> int:
    async with service_lock:
        if plugin_settings.group_ids("prts_difficulty"):
            raise ValueError("请先在全部群停用 PRTS 难度。")
        await _stop_prts_difficulty_service()
        freed = await database.clear_cache()

        def remove() -> int:
            directory = plugin_config.prts_difficulty_database_path.parent
            paths = [
                directory / name
                for name in (
                    "prts_operators.json", "prts_operator_statistics.json",
                    "prts_operator_releases.json",
                )
            ]
            for pattern in ("prts_costs_*.json", "prts_map_*.json"):
                paths.extend(directory.glob(pattern))
            removed = 0
            for path in paths:
                if path.is_file():
                    size = path.lstat().st_size
                    path.unlink()
                    removed += size
            return removed

        return freed + await asyncio.to_thread(remove)


plugin_settings.register_reload("prts_difficulty", sync_prts_difficulty)
plugin_settings.register_cache_cleanup("prts_difficulty", clear_prts_cache)


@driver.on_startup
async def start_prts_difficulty() -> None:
    await manager_store.initialize()
    await runtime_settings.load()
    await plugin_settings.load()
    await sync_prts_difficulty()


@driver.on_shutdown
async def stop_prts_difficulty() -> None:
    async with service_lock:
        await _stop_prts_difficulty_service()
