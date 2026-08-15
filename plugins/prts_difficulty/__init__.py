"""PRTS Plus homework difficulty analysis plugin."""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="PRTS Plus 关卡难度",
    description="抓取公开作业并计算关卡典型难度与可信低配难度",
    usage=(
        "@Bot 关卡难度 <关卡> [普通|突袭]；"
        "@Bot 难度排行 [模式] [分类] [页码]；"
        "@Bot 低配排行 [模式] [分类] [页码]"
    ),
)


from . import commands as commands
from . import runtime as runtime
