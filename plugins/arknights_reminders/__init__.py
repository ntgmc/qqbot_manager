"""Arknights CN deadline subscriptions and batched reminders."""

from nonebot import require
from nonebot.plugin import PluginMetadata


require("plugins.bot_core")


__plugin_meta__ = PluginMetadata(
    name="明日方舟截止提醒",
    description="聚合今日方舟事项，从 PRTS Wiki 和国服官网同步截止事项并按订阅提醒",
    usage="群内发送 @Bot 今日方舟 或 @Bot 帮助 提醒；超管及以上权限可查看管理命令",
)


from . import commands as commands
from . import runtime as runtime
