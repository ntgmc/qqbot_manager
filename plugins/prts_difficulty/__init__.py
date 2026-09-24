"""PRTS Plus homework difficulty analysis plugin."""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="PRTS Plus 关卡难度",
    description="根据公开解法计算通关门槛、最低已观察门槛和独立支持",
    usage=(
        "@Bot 关卡难度 <关卡> [普通|突袭]；"
        "@Bot 难度排行 [模式] [分类] [页码]；"
        "@Bot 低配排行 [模式] [分类] [页码]"
    ),
)


from . import commands as commands
from . import runtime as runtime
