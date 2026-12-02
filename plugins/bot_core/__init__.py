"""Shared infrastructure for first-party Bot plugins."""

from nonebot.plugin import PluginMetadata

from plugins.versions import PLUGIN_VERSIONS


__plugin_meta__ = PluginMetadata(
    name="Bot 公共核心",
    description="共用配置、存储、权限、插件开关、Web 后台和 Markdown 渲染",
    usage="随 Bot 常驻加载，不提供群级开关。",
    extra={"version": PLUGIN_VERSIONS["bot_core"]},
)


from . import runtime as runtime
from . import runtime_status as runtime_status
