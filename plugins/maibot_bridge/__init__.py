from __future__ import annotations

from nonebot import get_driver, get_plugin_config, logger, on_type
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent
from nonebot.plugin import PluginMetadata

from plugins.manager_suite.database import plugin_config, store
from plugins.manager_suite.plugin_settings import plugin_settings
from plugins.manager_suite.response_blocks import response_blocks
from plugins.manager_suite.utils import ai_response_suppressed

from .config import Config
from .service import MaiBotBridgeService


__plugin_meta__ = PluginMetadata(
    name="MaiBot 群聊桥接",
    description="将受控群消息桥接到独立 MaiBot，并限制其只能安全发送群消息",
    usage="由主人通过“配置 插件 <群> MaiBot群聊 开|关”按群启停",
)


bridge_config = get_plugin_config(Config)
bridge_service = MaiBotBridgeService(bridge_config)
driver = get_driver()
maibot_messages = on_type(GroupMessageEvent, priority=90, block=False)


def maibot_group_state(group_id: int) -> tuple[bool, bool]:
    """Return whether the group is configured and whether replies are ready."""

    configured = bridge_service.group_configured(group_id)
    return configured, configured and bridge_service.can_reply(group_id)


@driver.on_startup
async def start_maibot_bridge() -> None:
    await store.initialize()
    await plugin_settings.load()
    await bridge_service.start()


@driver.on_shutdown
async def stop_maibot_bridge() -> None:
    await bridge_service.stop()


@maibot_messages.handle()
async def forward_group_message(bot: Bot, event: GroupMessageEvent) -> None:
    group_id = int(event.data.peer_id)
    sender_id = int(event.data.sender_id)
    if group_id == int(plugin_config.management_group_id):
        return
    if sender_id == int(bot.self_id):
        return
    if not bridge_service.group_configured(group_id):
        return
    if ai_response_suppressed(event):
        return
    if not await response_blocks.allows_response(bot, event):
        return
    try:
        await bridge_service.publish_group_message(event, bot_id=int(bot.self_id))
    except Exception:
        logger.exception(
            "转发群消息到 MaiBot 失败：group_id={}, message_id={}",
            group_id,
            event.data.message_seq,
        )
