"""Activity farming and material drop queries."""

from nonebot import require
from nonebot.plugin import PluginMetadata

from plugins.versions import PLUGIN_VERSIONS


require("plugins.bot_core")

__plugin_meta__ = PluginMetadata(
    name="方舟刷图",
    description="以图片对照活动与常驻刷图推荐，可开启无需 @Bot 的正则问法匹配",
    usage="默认 @Bot 这次刷什么、@Bot 去哪刷 <材料名>；正则模式可直接发送 这次活动刷哪关、固源岩组去哪刷；帮助 方舟刷图",
    extra={"version": PLUGIN_VERSIONS["arknights_farming"]},
)

from . import commands as commands
