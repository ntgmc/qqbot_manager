"""QQ group management suite.

The imported modules register their own matchers and lifecycle hooks.
"""

from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="QQ 群管理套件",
    description="多群统一的扁平短命令、自动策略、统计与审计",
    usage="受管群发送 @Bot <动作>；管理群或好友私聊发送 <群> <动作>，全局命令可直接发送",
)


from . import archive as archive
from . import commands as commands
from . import locks as locks
from . import member_stats as member_stats
from . import policy as policy
from . import qa as qa
from . import runtime_status as runtime_status
from . import verification as verification
from . import web_admin as web_admin
from . import website_notifications as website_notifications
from . import website_registration as website_registration
