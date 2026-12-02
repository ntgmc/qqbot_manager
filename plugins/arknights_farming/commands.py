from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
from nonebot import get_driver, get_plugin_config, logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent, MessageEvent
from nonebot.rule import Rule
from nonebot.typing import T_State

from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.runtime_config import runtime_settings

from .config import Config
from .matching import DEFAULT_MATERIAL_PATTERNS, DEFAULT_OVERVIEW_PATTERNS, match_patterns
from .renderer import render_farming_message
from .service import FarmingError, FarmingService


OVERVIEW_COMMANDS = ("这次刷什么", "活动刷图")
MATERIAL_COMMANDS = ("去哪刷", "材料掉落")
service: FarmingService | None = None
plugin_config = get_plugin_config(Config)
runtime_settings.register("farming", plugin_config)
_regex_slots = asyncio.Semaphore(2)


def parse_command(text: str) -> tuple[str, str] | None:
    value = text.strip()
    if value in OVERVIEW_COMMANDS:
        return value, ""
    for word in MATERIAL_COMMANDS:
        if value.startswith(word):
            return word, value[len(word):].strip()
    return None


async def parse_regex_command(text: str) -> tuple[str, str] | None:
    value = text.strip()
    if not value or len(value) > 256:
        return None
    overview = plugin_config.arknights_farming_overview_patterns
    materials = plugin_config.arknights_farming_material_patterns
    if not overview and not materials:
        return None
    if tuple(overview) == DEFAULT_OVERVIEW_PATTERNS and tuple(materials) == DEFAULT_MATERIAL_PATTERNS:
        return match_patterns(overview, materials, value)
    try:
        return await asyncio.wait_for(_match_custom_patterns(overview, materials, value), 0.25)
    except (asyncio.TimeoutError, OSError, ValueError):
        logger.warning("方舟刷图自定义正则匹配超时或不可用，跳过本条消息")
        return None


async def _match_custom_patterns(overview: list[str], materials: list[str], text: str) -> tuple[str, str] | None:
    async with _regex_slots:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).with_name("matching.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await process.communicate(json.dumps([overview, materials, text]).encode())
            if process.returncode != 0:
                return None
            result = json.loads(output)
            return (result[0], result[1]) if result is not None else None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


def _mentions_bot(bot: Bot, event: GroupMessageEvent) -> bool:
    for attribute in ("original_message", "message"):
        for segment in getattr(event, attribute, ()) or ():
            kind = segment.get("type") if isinstance(segment, dict) else getattr(segment, "type", None)
            data = segment.get("data", {}) if isinstance(segment, dict) else getattr(segment, "data", {})
            if kind == "mention" and isinstance(data, dict):
                for key in ("user_id", "qq", "id"):
                    if str(data.get(key, "")) == str(bot.self_id):
                        return True
    reply = getattr(event, "reply", None)
    sender = reply.get("sender_id") if isinstance(reply, dict) else getattr(reply, "sender_id", None)
    return str(sender) == str(bot.self_id) or bool(getattr(event, "to_me", False))


async def farming_rule(bot: Bot, event: MessageEvent, state: T_State) -> bool:
    if not isinstance(event, GroupMessageEvent):
        return False
    if not plugin_settings.is_enabled("arknights_farming", int(event.data.peer_id)):
        return False
    regex_enabled = plugin_config.arknights_farming_regex_enabled
    if not regex_enabled and not _mentions_bot(bot, event):
        return False
    if not await response_blocks.allows_response(bot, event):
        return False
    if regex_enabled:
        parsed = await parse_regex_command(event.get_plaintext())
    else:
        parsed = parse_command(event.get_plaintext())
    if parsed is None:
        return False
    state["farming_command"] = parsed
    return True


farming_commands = on_message(rule=Rule(farming_rule), priority=7, block=True)


@farming_commands.handle()
async def handle_farming(state: T_State) -> None:
    word, material = state["farming_command"]
    if word in MATERIAL_COMMANDS and (not material or len(material) > 40):
        await farming_commands.finish("请填写材料名，例如：去哪刷 固源岩组（也可发送 去哪刷固源岩组）。")
    if service is None:
        await farming_commands.finish("刷图查询正在启动，请稍后重试。")
    try:
        report = await service.query(material)
    except FarmingError as error:
        await farming_commands.finish(str(error))
    except Exception:
        logger.exception("查询方舟掉落数据失败")
        await farming_commands.finish("掉落查询暂时不可用，请稍后重试。")
    await farming_commands.finish(await render_farming_message(report))


@get_driver().on_startup
async def start_farming() -> None:
    global service
    service = FarmingService(httpx.AsyncClient(
        timeout=20, follow_redirects=False,
        headers={"User-Agent": "qqbot-manager/arknights-farming", "Accept": "application/json"},
    ))


@get_driver().on_shutdown
async def stop_farming() -> None:
    global service
    if service is not None:
        await service.client.aclose()
        service = None
