from __future__ import annotations

from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.message import MessageSegment

from .database import plugin_config


async def send_admin_alert(bot: Bot, body: str) -> None:
    """Send an operational alert to the management group."""

    message: list[MessageSegment] = []
    mention_ids = set(plugin_config.admin_user_ids)
    if plugin_config.owner_user_id is not None:
        mention_ids.add(plugin_config.owner_user_id)
    for admin_id in sorted(mention_ids):
        message.extend(
            [
                MessageSegment.mention(admin_id),
                MessageSegment.text(" "),
            ]
        )
    message.append(MessageSegment.text(f"\n{body}" if message else body))

    await bot.send_group_message(
        group_id=plugin_config.management_group_id,
        message=message,
    )
