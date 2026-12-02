"""MAA release lookups, mirrored downloads, and automatic group file uploads."""

from nonebot import require
from nonebot.plugin import PluginMetadata


require("plugins.bot_core")


__plugin_meta__ = PluginMetadata(
    name="MAA 下载",
    description="查询 MAA 版本和镜像链接，自动上传安装包与资源包并清理群文件夹内旧版",
    usage=(
        "@Bot MAA版本 [稳定|公测|内测]；@Bot MAA下载 [稳定|公测|内测|资源] [平台]；"
        "@Bot MAA上传测试 [正式|公测|资源|全部] [覆盖]；@Bot MAA上传状态；"
        "@Bot MAA暂停上传；@Bot MAA恢复上传；"
        "@Bot MAA清理旧版 [正式|公测|资源|全部]（上传和清理命令仅所有者）"
    ),
)


from . import commands as commands
