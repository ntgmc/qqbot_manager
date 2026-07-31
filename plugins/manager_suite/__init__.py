"""QQ group management suite.

The imported modules register their own matchers and lifecycle hooks.
"""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="QQ 群管理套件",
    description="消息归档、事件处置、管理分析、成员统计和容量建议",
    usage="在管理群中发送 @Bot 管理",
)


from . import archive as archive
from . import commands as commands
from . import member_stats as member_stats
