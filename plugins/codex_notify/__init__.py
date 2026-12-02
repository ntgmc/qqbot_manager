from nonebot import get_plugin_config, require
from nonebot.plugin import PluginMetadata

require("plugins.bot_core")

from plugins.bot_core.database import store
from plugins.bot_core.plugin_settings import plugin_settings

from .config import Config
from .service import CodexNotificationService


__plugin_meta__ = PluginMetadata(
    name="Codex通知",
    description="发送 Codex / Pi 的完成、报错和非手动中断通知，附本轮耗时；等待操作授权或交互确认时提醒",
    usage="配置 CODEX_NOTIFY_ENABLED 后，由所有者在 Web 后台授权 QQ 号并设置投递群；用户发送“管理后台”领取个人 Token、查看接入教程。投递群从配置数据库读取，也可用 CODEX_NOTIFY_GROUP_IDS 补充",
)

notification_config = get_plugin_config(Config)
notification_service = CodexNotificationService(notification_config)
plugin_settings.register_reload(
    "codex_notify", notification_service.sync_group_settings
)


async def start_codex_notify() -> None:
    if not notification_config.codex_notify_enabled:
        return
    await store.initialize()
    await plugin_settings.load()
    await notification_service.start()


async def stop_codex_notify() -> None:
    await notification_service.stop()
