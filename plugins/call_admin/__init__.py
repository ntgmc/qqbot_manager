from __future__ import annotations

import math
import time
from collections.abc import Iterable
from datetime import datetime
from zoneinfo import ZoneInfo

from nonebot import get_plugin_config, logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent
from nonebot.adapters.milky.message import MessageSegment

from .config import Config
from plugins.manager_suite.permissions import permissions
from plugins.manager_suite.plugin_settings import plugin_settings
from plugins.manager_suite.response_blocks import response_blocks
from plugins.manager_suite.runtime_config import runtime_settings
from plugins.manager_suite.utils import mark_bot_command_handled


plugin_config = get_plugin_config(Config)
runtime_settings.register("call_admin", plugin_config)

call_admin = on_message(priority=20, block=False)

# This in-memory cooldown is intentionally temporary. It will move to Redis
# when the service is deployed with multiple NoneBot instances.
cooldowns: dict[tuple[int, int], float] = {}


def match_keyword(text: str) -> str | None:
    """Match a configured management-call keyword at the start of a message."""

    command_text = text.strip().lstrip("，,。.!！?？:： ")
    keywords = sorted(plugin_config.call_admin_keywords, key=len, reverse=True)

    for keyword in keywords:
        if command_text == keyword or (
            command_text.startswith(keyword)
            and command_text[len(keyword)] in " \t\r\n，,。.!！?？:："
        ):
            return keyword

    return None


async def get_management_group_mention_ids(
    bot: Bot,
    candidate_ids: Iterable[int],
) -> list[int]:
    """Return mention candidates who are current management-group members."""

    management_group_id = int(plugin_config.management_group_id)
    try:
        members = await bot.get_group_member_list(
            group_id=management_group_id,
            no_cache=False,
        )
    except Exception:
        logger.warning(
            "获取管理群成员列表失败，跳过管理员 @：management_group={}",
            management_group_id,
        )
        return []

    member_ids = {int(member.user_id) for member in members}
    return sorted(member_ids.intersection(int(user_id) for user_id in candidate_ids))


@call_admin.handle()
async def handle_call_admin(bot: Bot, event: MessageEvent) -> None:
    """Forward a group member's management call to the management group."""

    if not await response_blocks.allows_response(bot, event):
        return
    if event.is_private or not event.to_me:
        return

    group_id = int(event.data.peer_id)
    if group_id == plugin_config.management_group_id:
        return
    if not plugin_settings.is_enabled("call_admin", group_id):
        return

    text = event.get_plaintext().strip()
    keyword = match_keyword(text)
    if keyword is None:
        return
    mark_bot_command_handled(event)

    sender_id = int(event.get_user_id())
    cooldown_key = (group_id, sender_id)
    now = time.monotonic()
    previous_time = cooldowns.get(cooldown_key)

    if previous_time is not None:
        elapsed = now - previous_time
        remaining = plugin_config.call_admin_cooldown_seconds - elapsed
        if remaining > 0:
            await call_admin.finish(
                f"重复召唤不会加快处理。约 {math.ceil(remaining)} 秒后再用。"
            )

    try:
        group = await bot.get_group_info(group_id=group_id)
        group_label = f"{group.group_name}（{group_id}）"
    except Exception:
        logger.warning("获取召唤来源群信息失败：group_id={}", group_id)
        group_label = str(group_id)

    event_time = datetime.now(ZoneInfo(plugin_config.timezone)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    content = text or "未提供文字说明"
    if len(content) > 500:
        content = f"{content[:500]}……"

    management_text = (
        "【管理召唤】\n"
        f"来源群：{group_label}\n"
        f"召唤者：{sender_id}\n"
        f"召唤时间：{event_time}\n"
        f"触发词：{keyword}\n"
        f"用户说明：{content}\n"
        f"消息序号：{event.data.message_seq}"
    )
    management_message: list[MessageSegment] = []
    mention_candidates = set(await permissions.effective_super_admin_ids())
    mention_candidates.add(int(plugin_config.owner_user_id))
    mention_ids = await get_management_group_mention_ids(bot, mention_candidates)
    for admin_id in mention_ids:
        management_message.extend(
            [
                MessageSegment.mention(admin_id),
                MessageSegment.text(" "),
            ]
        )
    management_message.append(
        MessageSegment.text(
            f"\n{management_text}" if management_message else management_text
        )
    )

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
            "通知没有送达。稍后再试，或改用其他方式联系管理员。"
        )

    cooldowns[cooldown_key] = now
    logger.info(
        "管理召唤发送成功：source_group={}, sender={}, management_group={}",
        group_id,
        sender_id,
        plugin_config.management_group_id,
    )
    await call_admin.finish("管理员已经收到通知。停止争执，保留相关消息，等待处理。")
