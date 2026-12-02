from __future__ import annotations

from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.message import MessageSegment

from plugins.bot_core.database import plugin_config
from plugins.bot_core.permissions import permissions


async def send_owner_alert(bot: Bot, body: str) -> None:
    """Send an operational error directly to the bot owner."""

    await bot.send_private_message(
        user_id=int(plugin_config.owner_user_id),
        message=body,
    )


async def send_admin_alert(
    bot: Bot,
    body: str,
    *,
    mention_admins: bool = True,
) -> None:
    """Send an operational alert to the management group."""

    message: list[MessageSegment] = []
    if mention_admins:
        mention_ids = set(await permissions.effective_super_admin_ids())
        mention_ids.add(int(plugin_config.owner_user_id))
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
