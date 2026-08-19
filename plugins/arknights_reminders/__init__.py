"""Arknights CN deadline subscriptions and batched reminders."""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="明日方舟截止提醒",
    description="从 PRTS Wiki 与国服官网同步截止事项并向订阅成员批量提醒",
    usage="群内发送 @Bot 帮助 提醒；超管及以上权限可查看同一帮助中的管理命令",
)


from . import commands as commands
from . import runtime as runtime
