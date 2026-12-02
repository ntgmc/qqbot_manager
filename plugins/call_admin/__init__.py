from __future__ import annotations

import asyncio
import json
import math
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from nonebot import get_plugin_config, logger, on_message, require
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent
from nonebot.adapters.milky.message import MessageSegment

require("plugins.bot_core")

from .config import Config, DEFAULT_REMINDER_PATTERNS
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.runtime_config import runtime_settings
from plugins.bot_core.utils import mark_bot_command_handled


plugin_config = get_plugin_config(Config)
runtime_settings.register("call_admin", plugin_config)

call_admin = on_message(priority=20, block=False)

# This in-memory cooldown is intentionally temporary. It will move to Redis
# when the service is deployed with multiple NoneBot instances.
cooldowns: dict[tuple[int, int], float] = {}
# Group-wide reminders track the last match, next allowed reminder, and backoff.
reminder_cooldowns: dict[int, tuple[float, float, int]] = {}
sending_calls: set[tuple[int, int]] = set()

_CALL_PUNCTUATION = "，,。.!！?？:："
# Free-text arguments need an explicit request prefix to be unambiguous when compact.
_COMPACT_CALL_ARGUMENT = re.compile(
    r"(?:有人|有成员|帮忙|帮我|麻烦|请(?:帮|查看|看|处理|协助)|救命|求助|看看|看一下|处理一下)"
    r"|(?:在吗|在么|在不在|[啊呀呢]+)(?=$|[\s，,。.!！?？:：])"
)

_regex_slots = asyncio.Semaphore(2)


def match_keyword(text: str) -> str | None:
    """Match a literal management-call keyword with an unambiguous boundary."""

    command_text = text.strip().lstrip(_CALL_PUNCTUATION + " \t\r\n")
    keywords = sorted(plugin_config.call_admin_keywords | {"呼叫管理"}, key=len, reverse=True)
    match = re.match(keyword_pattern(keywords), command_text)
    return match[1] if match else None


def keyword_pattern(keywords: list[str]) -> str:
    alternatives = "|".join(re.escape(keyword) for keyword in keywords)
    return rf"({alternatives})(?=$|[\s{re.escape(_CALL_PUNCTUATION)}]|{_COMPACT_CALL_ARGUMENT.pattern})"


async def match_reminder(text: str) -> bool:
    """Recognize reminder rules; isolate custom regexes from message handling."""

    if match_keyword(text) not in {None, "来人"}:
        return True
    patterns = plugin_config.call_admin_reminder_patterns
    if not patterns:
        return False
    command_text = text.strip().lstrip(_CALL_PUNCTUATION + " \t\r\n")[:16_384]
    if tuple(patterns) == DEFAULT_REMINDER_PATTERNS:
        return any(re.match(pattern, command_text) for pattern in patterns)
    try:
        return await asyncio.wait_for(_match_custom_patterns(patterns, command_text), 0.25)
    except asyncio.TimeoutError:
        logger.warning("管理召唤提示正则匹配超时，已终止匹配进程")
        return False
    except OSError:
        logger.warning("管理召唤提示正则匹配进程不可用，跳过本次提示")
        return False


async def _match_custom_patterns(patterns: list[str], text: str) -> bool:
    async with _regex_slots:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).with_name("regex_worker.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await process.communicate(json.dumps([patterns, text]).encode())
            return process.returncode == 0 and output == b"1"
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


@call_admin.handle()
async def handle_call_admin(bot: Bot, event: MessageEvent) -> None:
    """Forward a group member's management call to the management group."""

    if not await response_blocks.allows_response(bot, event):
        return
    if event.data.message_scene != "group":
        return

    group_id = int(event.data.peer_id)
    if group_id == plugin_config.management_group_id:
        return
    if not plugin_settings.is_enabled("call_admin", group_id):
        return

    text = event.get_plaintext().strip()
    keyword = match_keyword(text)
    if event.to_me:
        if keyword is None:
            return
    sender_id = int(event.get_user_id())
    cooldown_key = (group_id, sender_id)
    now = time.monotonic()

    if not event.to_me:
        message = event.get_message()
        if sender_id == int(event.self_id) or event.reply is not None or any(
            segment.type == "reply"
            or (
                segment.type == "mention"
                and str(segment.data["user_id"]) == str(event.self_id)
            )
            for segment in message
        ):
            return
        first_segment = next(
            (
                segment
                for segment in message
                if segment.type != "text" or segment.data["text"].strip()
            ),
            None,
        )
        if first_segment is None or first_segment.type != "text":
            return
        if not await match_reminder(text):
            return
        now = time.monotonic()

        mark_bot_command_handled(event)
        interval = plugin_config.call_admin_cooldown_seconds
        previous_reminder = reminder_cooldowns.get(group_id)
        if previous_reminder is not None:
            last_match, next_reminder, previous_interval = previous_reminder
            if now - last_match < max(1800, interval * 2):
                reminder_cooldowns[group_id] = (now, next_reminder, previous_interval)
                if now < next_reminder:
                    return
                interval = min(previous_interval * 2, max(900, interval))
        reminder_cooldowns[group_id] = (now, now + interval, interval)
        await call_admin.finish(
            MessageSegment.reply(event.data.message_seq)
            + MessageSegment.text("联系管理员请发送：@Bot 呼叫管理 [说明]。")
        )
        return

    mark_bot_command_handled(event)
    if cooldown_key in sending_calls:
        await call_admin.finish("通知正在发送，请稍候。")
        return
    previous_time = cooldowns.get(cooldown_key)

    if previous_time is not None:
        elapsed = now - previous_time
        remaining = plugin_config.call_admin_cooldown_seconds - elapsed
        if remaining > 0:
            await call_admin.finish(
                f"刚发送过通知，约 {math.ceil(remaining)} 秒后可再次召唤。"
            )
            return

    sending_calls.add(cooldown_key)
    try:
        try:
            group = await bot.get_group_info(group_id=group_id)
            group_label = f"{group.group_name}（{group_id}）"
        except Exception:
            logger.warning("获取召唤来源群信息失败：group_id={}", group_id)
            group_label = str(group_id)

        event_time = datetime.now(ZoneInfo(plugin_config.timezone)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        content = text or "未填写说明"
        if len(content) > 500:
            content = f"{content[:500]}……"

        management_text = (
            "📣 【管理召唤】\n"
            f"来源群：{group_label}\n"
            f"召唤者：{sender_id}\n"
            f"召唤时间：{event_time}\n"
            f"触发词：{keyword}\n"
            f"用户说明：{content}\n"
            f"消息序号：{event.data.message_seq}"
        )
        management_message = [MessageSegment.text(management_text)]

        try:
            await bot.send_group_message(
                group_id=plugin_config.management_group_id,
                message=management_message,
            )
        except Exception:
            logger.exception(
                "发送管理召唤失败：source_group={}, sender={}",
                group_id,
                sender_id,
            )
            await call_admin.finish(
                "⚠️ 通知没有送达。稍后再试，或改用其他方式联系管理员。"
            )
            return

        cooldowns[cooldown_key] = time.monotonic()
    finally:
        sending_calls.discard(cooldown_key)
    logger.info(
        "管理召唤发送成功：source_group={}, sender={}, management_group={}",
        group_id,
        sender_id,
        plugin_config.management_group_id,
    )
    await call_admin.finish("✅ 通知已发送到管理群。请保留相关消息，等待管理员处理。")
