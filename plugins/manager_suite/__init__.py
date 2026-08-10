"""QQ group management suite.

The imported modules register their own matchers and lifecycle hooks.
"""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="QQ 群管理套件",
    description="多群统一的扁平短命令、自动策略、统计与审计",
    usage="受管群发送 @Bot <动作>；管理群发送 @Bot <群> <动作>",
)


from . import archive as archive
from . import commands as commands
from . import locks as locks
from . import member_stats as member_stats
from . import policy as policy
from . import qa as qa
from . import verification as verification
