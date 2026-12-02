from __future__ import annotations

import asyncio

from nonebot import get_driver, logger

from . import message_sending as message_sending
from .ai_settings import load_ai_settings
from .database import plugin_config, store
from .markdown import RENDER_EXECUTOR
from .plugin_settings import plugin_settings
from .response_blocks import response_blocks
from .runtime_config import runtime_settings


runtime_settings.register("core", plugin_config)
driver = get_driver()


async def initialize_core() -> None:
    await store.initialize()
    await load_ai_settings(plugin_config)
    await runtime_settings.load()
    await plugin_settings.load()
    await response_blocks.initialize()
    logger.info("Bot 公共核心初始化完成：{}", store.path)


@driver.on_startup
async def start_web_admin() -> None:
    from .web_admin import start_web_admin as start

    await initialize_core()
    await start()


@driver.on_shutdown
async def stop_web_admin() -> None:
    from .web_admin import stop_web_admin as stop

    try:
        await stop()
    finally:
        await asyncio.to_thread(RENDER_EXECUTOR.shutdown, wait=True, cancel_futures=True)
