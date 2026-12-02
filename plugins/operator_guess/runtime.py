from __future__ import annotations

import asyncio
import contextlib

import httpx
from nonebot import get_driver, get_plugin_config, logger

from plugins.bot_core.database import store as manager_store
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.runtime_config import runtime_settings

from .catalog import OperatorCatalog
from .config import Config
from .database import GuessDatabase
from .game import GuessGameService
from .media import AssetStore


plugin_config = get_plugin_config(Config)
driver = get_driver()
database = GuessDatabase(plugin_config.operator_guess_database_path)

http_client: httpx.AsyncClient | None = None
game_service: GuessGameService | None = None
catalog_task: asyncio.Task[None] | None = None
service_lock = asyncio.Lock()


runtime_settings.register("operator_guess", plugin_config)


def get_service() -> GuessGameService | None:
    return game_service


async def _initialize_catalog(catalog: OperatorCatalog) -> None:
    try:
        await catalog.initialize()
        catalog.apply_custom_aliases(await database.list_operator_aliases())
    except Exception as error:
        catalog.ready = False
        catalog.last_error = f"资源初始化异常：{type(error).__name__}"
        logger.exception("猜干员资源初始化异常")
    if catalog.ready:
        logger.info(
            "猜干员本地资源池加载完成：operators={};assets={};skipped={}",
            len(catalog.operators),
            catalog.cache_completed,
            catalog.cache_skipped,
        )
    else:
        logger.error("猜干员资源加载失败：{}", catalog.last_error or "未知错误")


async def _stop_operator_guess_service() -> None:
    global http_client, game_service, catalog_task

    if catalog_task is not None:
        if not catalog_task.done():
            catalog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await catalog_task
        catalog_task = None
    if game_service is not None:
        await game_service.shutdown()
        game_service = None
    if http_client is not None:
        await http_client.aclose()
        http_client = None


async def sync_operator_guess() -> None:
    global http_client, game_service, catalog_task

    async with service_lock:
        group_ids = plugin_settings.group_ids("operator_guess")
        if not group_ids:
            await _stop_operator_guess_service()
            logger.info("猜干员插件没有启用群")
            return
        if game_service is not None:
            await game_service.retain_groups(group_ids)
            return
        await database.initialize()
        proxy = (
            plugin_config.operator_guess_http_proxy.get_secret_value()
            if plugin_config.operator_guess_http_proxy is not None
            else None
        )
        http_client = httpx.AsyncClient(
            timeout=plugin_config.operator_guess_request_timeout_seconds,
            proxy=proxy,
            follow_redirects=False,
            headers={
                "Accept": "application/json,image/*",
                "User-Agent": "qqbot-manager/operator-guess",
            },
        )
        assets = AssetStore(plugin_config, http_client)
        catalog = OperatorCatalog(plugin_config, http_client, assets)
        game_service = GuessGameService(plugin_config, database, catalog)
        catalog_task = asyncio.create_task(
            _initialize_catalog(catalog),
            name="operator-guess-catalog",
        )
        logger.info(
            "猜干员插件已启动：groups={};"
            "modes=portrait,portrait_hard,portrait_extreme,portrait_nightmare,skill",
            len(group_ids),
        )


async def clear_operator_guess_cache() -> int:
    async with service_lock:
        if plugin_settings.group_ids("operator_guess"):
            raise ValueError("请先在全部群停用猜干员。")
        await _stop_operator_guess_service()

        def remove() -> int:
            directory = plugin_config.operator_guess_cache_directory
            paths = [
                directory / name
                for name in (
                    "catalog_snapshot.json", "catalog_snapshot.tmp",
                    "asset_inventory.json", "asset_inventory.tmp",
                )
            ]
            for pattern in ("*.bin", "*.tmp"):
                paths.extend((directory / "images").glob(pattern))
            freed = 0
            for path in paths:
                if path.is_file():
                    size = path.lstat().st_size
                    path.unlink()
                    freed += size
            return freed

        return await asyncio.to_thread(remove)


plugin_settings.register_reload("operator_guess", sync_operator_guess)
plugin_settings.register_cache_cleanup("operator_guess", clear_operator_guess_cache)


@driver.on_startup
async def start_operator_guess() -> None:
    await manager_store.initialize()
    await runtime_settings.load()
    await plugin_settings.load()
    await sync_operator_guess()


@driver.on_shutdown
async def stop_operator_guess() -> None:
    async with service_lock:
        await _stop_operator_guess_service()
