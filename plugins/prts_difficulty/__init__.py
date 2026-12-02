"""PRTS Plus homework difficulty analysis plugin."""

from nonebot import require
from nonebot.plugin import PluginMetadata


require("plugins.bot_core")


__plugin_meta__ = PluginMetadata(
    name="PRTS Plus 关卡难度",
    description="根据公开作业估计通关要求，并显示数据参考度和待确认条件",
    usage=(
        "@Bot 关卡难度 <关卡> [普通|突袭]；"
        "@Bot 难度排行 [模式] [分类] [页码]；"
        "@Bot 低配排行 [模式] [分类] [页码]"
    ),
)


from . import commands as commands
from . import runtime as runtime
