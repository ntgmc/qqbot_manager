"""Arknights operator guessing game with seasonal scoring."""

from nonebot import require
from nonebot.plugin import PluginMetadata


require("plugins.bot_core")


__plugin_meta__ = PluginMetadata(
    name="猜干员",
    description="立绘与技能猜干员，多人竞速并按赛季累计积分",
    usage="群内发送 @Bot 帮助 猜干员 查看可用命令和游戏规则",
)


from . import commands as commands
from . import runtime as runtime
