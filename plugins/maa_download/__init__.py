"""MAA release information and mirrored download links."""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="MAA 下载",
    description="查询 MAA 最新版本并动态筛选无需直连 GitHub 的镜像下载链接",
    usage="@Bot MAA版本 [稳定|公测|内测]；@Bot MAA下载 [稳定|公测|内测] [平台]",
)


from . import commands as commands
