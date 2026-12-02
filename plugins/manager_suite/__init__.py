"""QQ group management suite.

The imported modules register their own matchers and lifecycle hooks.
"""

from nonebot import require
from nonebot.plugin import PluginMetadata


require("plugins.bot_core")


__plugin_meta__ = PluginMetadata(
    name="QQ 群管理套件",
    description="用短命令管理多个群，支持自动处置、统计和操作审计",
    usage="受管群发送 @Bot <动作>；专用管理群发送 @Bot <群> <动作>，好友私聊发送 <群> <动作>；全局命令无需指定群",
)


from . import archive as archive
from . import commands as commands
from . import locks as locks
from . import member_stats as member_stats
from . import policy as policy
from . import qa as qa
from . import verification as verification
from . import website_notifications as website_notifications
from . import website_registration as website_registration
