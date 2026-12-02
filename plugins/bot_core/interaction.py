from __future__ import annotations

import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from plugins.bot_core.utils import parse_datetime


CONFIRM_TTL_SECONDS = 120
ROLE_RANK = {
    "member": 0,
    "admin": 1,
    "group_owner": 2,
    "super_admin": 3,
    "owner": 4,
}
ROLE_LABEL = {
    "member": "普通成员",
    "admin": "管理",
    "group_owner": "群主",
    "super_admin": "超管",
    "owner": "所有者",
}


class ManagementError(RuntimeError):
    """Expected command error that can be returned to the group."""

    outcome = "parameter_error"

    def __init__(
        self,
        message: str,
        *,
        example: str | None = None,
        action: str | None = None,
    ) -> None:
        super().__init__(message)
        self.example = example
        self.action = action


class InputError(ManagementError):
    pass


class PermissionDenied(ManagementError):
    outcome = "permission_denied"


class PlatformFailure(ManagementError):
    outcome = "platform_failure"


class ConfigApplyError(PlatformFailure):
    def __init__(self) -> None:
        super().__init__(
            "配置已保存，但应用失败。请重发原配置命令，或在管理后台重新保存以重试。"
        )


@dataclass(frozen=True, slots=True)
class CommandSpec:
    word: str
    scope: Literal["group", "global"]
    minimum_role: str
    target_type: Literal["none", "member", "qq", "reply", "flexible"]
    confirmation: bool
    handler: str
    usage: str
    description: str
    management_only: bool = False
    private_only: bool = False
    direct_management_entry: bool = False


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    spec: CommandSpec
    arguments: str
    target_group_id: int | None
    target_group_token: str | None
    is_management_entry: bool

    @property
    def action(self) -> str:
        return self.spec.word


@dataclass(slots=True)
class CommandContext:
    bot_id: int
    chat_group_id: int
    actor_id: int
    actor_role: str
    command: ParsedCommand
    target_group_id: int | None
    operation_id: str
    target_user_id: int | None = None
    target_role: str | None = None
    reply_message_seq: int | None = None
    command_message_seq: int | None = None
    mentions: tuple[int, ...] = ()
    parameters: dict[str, Any] = field(default_factory=dict)
    reply_sender_id: int | None = None


@dataclass(slots=True)
class ConfirmationDraft:
    bot_id: int
    chat_group_id: int
    actor_id: int
    action: str
    target_group_id: int | None
    target_user_id: int | None
    payload: dict[str, Any]
    created_at: float


class ConfirmationStore:
    def __init__(self, ttl_seconds: int = CONFIRM_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._drafts: dict[tuple[int, int, int], ConfirmationDraft] = {}

    @staticmethod
    def key(bot_id: int, chat_group_id: int, actor_id: int) -> tuple[int, int, int]:
        return bot_id, chat_group_id, actor_id

    def _prune(self, now: float) -> None:
        expired = [
            key
            for key, draft in self._drafts.items()
            if now - draft.created_at >= self.ttl_seconds
        ]
        for key in expired:
            self._drafts.pop(key, None)

    def put(self, draft: ConfirmationDraft) -> None:
        self._prune(draft.created_at)
        self._drafts[self.key(draft.bot_id, draft.chat_group_id, draft.actor_id)] = draft

    def pop(
        self,
        bot_id: int,
        chat_group_id: int,
        actor_id: int,
        *,
        now: float | None = None,
    ) -> ConfirmationDraft | None:
        current = time.monotonic() if now is None else now
        self._prune(current)
        return self._drafts.pop(self.key(bot_id, chat_group_id, actor_id), None)

    def clear(self, bot_id: int, chat_group_id: int, actor_id: int) -> None:
        self._drafts.pop(self.key(bot_id, chat_group_id, actor_id), None)

    def clear_all(self) -> None:
        self._drafts.clear()


COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("撤回", "group", "admin", "flexible", False, "recall", "撤回 [<QQ号|@成员> [更多目标]] <每人数量>", "撤回消息"),
    CommandSpec("禁言", "group", "admin", "member", False, "mute", "禁言 <QQ号|@成员> [更多目标] [分钟]", "禁言或解除禁言"),
    CommandSpec("踢", "group", "admin", "member", False, "kick", "踢 <QQ号|@成员> [更多目标]", "踢出成员"),
    CommandSpec(
        "拉黑",
        "group",
        "super_admin",
        "qq",
        True,
        "blacklist_add",
        "拉黑 <QQ号|@成员> [原因]",
        "将成员加入分组黑名单，并从组内群踢出",
        direct_management_entry=True,
    ),
    CommandSpec("设管", "group", "group_owner", "member", True, "set_admin", "设管 <QQ号|@成员>", "设置群管理员"),
    CommandSpec("撤管", "group", "group_owner", "member", True, "unset_admin", "撤管 <QQ号|@成员>", "撤销群管理员"),
    CommandSpec("申请头衔", "group", "member", "none", False, "title_request", "申请头衔 <头衔>", "向群主申请头衔，需先由群主开放申请"),
    CommandSpec("警告", "group", "admin", "member", False, "warn", "警告 <QQ号|@成员> [更多目标] [原因]", "记录警告，跨群累计 2 次自动踢出"),
    CommandSpec("违规", "group", "admin", "member", False, "violations", "违规 <QQ号|@成员>", "查看成员在各群的警告记录"),
    CommandSpec("撤警", "group", "admin", "member", False, "revoke_warning", "撤警 <QQ号|@成员> [次数|全部]", "撤销成员的警告记录"),
    CommandSpec("违禁词", "group", "group_owner", "none", False, "forbidden_words", "违禁词 [+|- <词>]", "管理本群违禁词"),
    CommandSpec("白名单", "group", "group_owner", "flexible", False, "whitelist", "白名单 [+|- <QQ号|@成员>]", "管理检测白名单"),
    CommandSpec("锁群", "group", "group_owner", "none", False, "lock_group", "锁群 <分钟>", "定时全员禁言"),
    CommandSpec("解锁群", "group", "group_owner", "none", False, "unlock_group", "解锁群", "解除本群全员禁言"),
    CommandSpec("清理", "group", "group_owner", "none", True, "cleanup", "清理 [未发言天数] [最高等级]", "按未发言天数和等级清理成员"),
    CommandSpec("自动清理", "group", "super_admin", "none", True, "auto_cleanup", "自动清理 [开 天数 等级|关]", "设置定期清理条件，保留最低群人数"),
    CommandSpec("入群验证", "group", "group_owner", "none", True, "join_verification", "入群验证 [群聊 [分钟]|私聊 [分钟]|关|重入 允许|拒绝]", "设置新成员答题验证"),
    CommandSpec("加群审核", "group", "admin", "none", True, "join_review", "加群审核 [开|关|答案 <正则>|未通过 <忽略|提醒 <QQ号|@成员>|提醒 群主|拒绝|分组拉黑>]", "按答案自动审核加群申请"),
    CommandSpec("头衔申请", "group", "group_owner", "none", False, "title_request_settings", "头衔申请 [开 [等级 N] [入群 N] [连续 N]|关]", "管理成员头衔申请"),
    CommandSpec("欢迎", "group", "group_owner", "none", False, "welcome", "欢迎 [文本|开|关|继承]", "设置本群欢迎语"),
    CommandSpec("风控强度", "group", "group_owner", "none", False, "risk_settings", "风控强度 [宽松|标准|严格|辅助设置]", "设置自动撤回后是否禁言或踢人"),
    CommandSpec("运行状态", "group", "admin", "none", False, "runtime_status", "运行状态", "查看机器人运行信息"),
    CommandSpec("状态", "group", "admin", "none", False, "status", "状态", "查看群状态"),
    CommandSpec("关闭所有发言", "group", "owner", "none", False, "message_sending_disable", "关闭所有发言", "停止 Bot 的全部群聊、私聊及文件发送，重启后保持"),
    CommandSpec("开启所有发言", "group", "owner", "none", False, "message_sending_enable", "开启所有发言", "恢复 Bot 的全部消息发送"),
    CommandSpec("成员", "group", "admin", "none", False, "members", "成员 [未发言天数]", "查看成员活跃度"),
    CommandSpec("发言", "group", "admin", "member", False, "recent_speech", "发言 <QQ号|@成员> [数量]", "查看成员最近的发言"),
    CommandSpec("扫描", "group", "admin", "none", False, "scan", "扫描", "实时扫描本群"),
    CommandSpec("分析", "group", "admin", "none", False, "analysis", "分析 <半小时|X分钟|X小时|今|昨|起始时间 至 结束时间>", "用 AI 分析指定时间内的聊天记录"),
    CommandSpec("导出", "group", "admin", "none", False, "export", "导出 <半小时|X分钟|X小时|今|昨|起始时间 至 结束时间>", "将指定时间内的聊天记录导出为 CSV"),
    CommandSpec("问答", "group", "admin", "none", False, "qa", "问答 [列表|加|改|改问|改答|删|权限 ...]", "管理本群问答与触发范围"),
    CommandSpec("设置", "group", "admin", "none", False, "settings", "设置", "查看群设置"),
    CommandSpec("审计", "group", "admin", "none", False, "audit", "审计 [数量|操作编号]", "查看群审计"),
    CommandSpec("帮助", "group", "member", "none", False, "help", "帮助 [分类|命令]", "查看群命令帮助"),
    CommandSpec("解黑", "global", "super_admin", "qq", True, "blacklist_remove", "解黑 [分组] <QQ号|@成员>", "移出分组黑名单"),
    CommandSpec("全局问答", "global", "super_admin", "none", False, "global_qa", "全局问答 [分组] [列表|加|改|改问|改答|删 ...]", "管理分组全局问答"),
    CommandSpec("全局违禁词", "global", "super_admin", "none", False, "global_forbidden_words", "全局违禁词 [分组] [+|- <词>]", "管理分组统一违禁词"),
    CommandSpec("全局同步", "global", "super_admin", "none", False, "global_sync", "全局同步 [分组] [开|关]", "管理分组违禁词同步"),
    CommandSpec("全局锁群", "global", "super_admin", "none", True, "global_lock", "全局锁群 [分组] <分钟>", "锁定分组内目标群"),
    CommandSpec("全局解锁", "global", "super_admin", "none", False, "global_unlock", "全局解锁 [分组]", "解除分组内目标群锁定"),
    CommandSpec("全局欢迎", "global", "super_admin", "none", False, "global_welcome", "全局欢迎 [分组] [文本|开|关]", "设置分组欢迎语"),
    CommandSpec("全局统计", "global", "super_admin", "none", False, "global_stats", "全局统计 [分组]", "查看分组跨群统计"),
    CommandSpec("群容量", "global", "owner", "none", False, "group_capacity", "群容量 [分组]", "查看分组人数分布、总空位及最优接收群"),
    CommandSpec("全扫", "global", "super_admin", "none", False, "scan_all", "全扫 [分组]", "扫描分组内全部目标群"),
    CommandSpec("群组", "global", "admin", "none", False, "groups", "群组", "查看有权管理的群"),
    CommandSpec("黑名单", "global", "super_admin", "none", False, "blacklist", "黑名单 [分组] [数量]", "查看分组黑名单"),
    CommandSpec("清空黑名单", "global", "owner", "none", True, "blacklist_clear", "清空黑名单 [分组]", "清空分组黑名单"),
    CommandSpec("群别名", "global", "super_admin", "none", True, "group_alias", "群别名 [<群号> <别名>|删 <群号>]", "管理群别名"),
    CommandSpec("管理分组", "global", "super_admin", "none", False, "management_groups", "管理分组 [主分组 [名称]|新建 <名称>|删除 <名称>|加群 <名称> <群>|移群 <群>]", "管理项目分组及群归属，设置主分组限主人"),
    CommandSpec("超管", "global", "super_admin", "none", True, "super_admins", "超管 [加|删 <QQ号|@成员>]", "查看超管列表，所有者可增删超管"),
    CommandSpec("屏蔽对象", "global", "super_admin", "none", True, "response_blocked_users", "屏蔽对象 [加|删 <QQ号|@成员>]", "管理全局响应屏蔽对象"),
    CommandSpec("运行状态", "global", "admin", "none", False, "runtime_status", "运行状态", "查看机器人运行信息"),
    CommandSpec("审计", "global", "super_admin", "none", False, "audit", "审计 [数量|操作编号]", "查看全局审计"),
    CommandSpec("配置", "global", "owner", "none", False, "runtime_config", "配置 [群聊 [群] [开|关]|插件 [群] [插件 开|关]|查看 [模块]|设置 <模块.键> <值>|重置 <模块.键>]", "管理群聊、插件及运行时配置"),
    CommandSpec("发言设置", "global", "super_admin", "none", False, "recent_speech_setting", "发言设置 [默认条数]", "查看或设置发言查询默认条数"),
    CommandSpec("管理后台", "global", "member", "none", False, "web_admin", "管理后台", "获取后台登录链接"),
    CommandSpec("关闭所有发言", "global", "owner", "none", False, "message_sending_disable", "关闭所有发言", "停止 Bot 的全部群聊、私聊及文件发送，重启后保持"),
    CommandSpec("开启所有发言", "global", "owner", "none", False, "message_sending_enable", "开启所有发言", "恢复 Bot 的全部消息发送"),
    CommandSpec("更新插件", "global", "owner", "none", False, "update_plugin", "更新插件", "更新代码、依赖和后台页面，完成后重启"),
    CommandSpec("重启插件", "global", "owner", "none", False, "restart_plugin", "重启插件", "重启 NoneBot 服务"),
    CommandSpec("帮助", "global", "member", "none", False, "help", "帮助 [分类|命令]", "查看可用命令和用法"),
)

# These commands are handled outside the manager parser while still being
# exposed through the shared help menu.
HELP_ONLY_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("这次刷什么", "group", "member", "none", False, "arknights_farming", "这次刷什么", "查看当前活动刷图推荐"),
    CommandSpec("活动刷图", "group", "member", "none", False, "arknights_farming", "活动刷图", "这次刷什么的别名，查看活动刷图推荐图片"),
    CommandSpec("去哪刷", "group", "member", "none", False, "arknights_farming", "去哪刷 <材料名>", "查询材料推荐刷取关卡"),
    CommandSpec("材料掉落", "group", "member", "none", False, "arknights_farming", "材料掉落 <材料名>", "查询材料推荐关卡，与“去哪刷”相同"),
    CommandSpec(
        "呼叫管理",
        "group",
        "member",
        "none",
        False,
        "call_admin",
        "呼叫管理 [说明]",
        "向管理群发送求助",
    ),
    CommandSpec(
        "关卡难度",
        "group",
        "member",
        "none",
        False,
        "prts_stage_difficulty",
        "关卡难度 <关卡代号或名称> [综合|普通|突袭]",
        "查询 PRTS 关卡难度、低配要求和常用干员",
    ),
    CommandSpec(
        "活动难度排行",
        "group",
        "member",
        "none",
        False,
        "prts_event_ranking",
        "活动难度排行 [页码]",
        "查看 PRTS 活动难度排行",
    ),
    CommandSpec(
        "难度排行",
        "group",
        "member",
        "none",
        False,
        "prts_stage_ranking",
        "难度排行 [综合|普通|突袭] [分类] [页码]",
        "查看 PRTS 关卡难度排行",
    ),
    CommandSpec(
        "低配排行",
        "group",
        "member",
        "none",
        False,
        "prts_low_ranking",
        "低配排行 [综合|普通|突袭] [分类] [页码]",
        "查看 PRTS 关卡低配排行",
    ),
    CommandSpec(
        "干员排行",
        "group",
        "member",
        "none",
        False,
        "prts_operator_ranking",
        "干员排行 [出场|关联] [综合|普通|突袭] [分类] [页码]",
        "查看 PRTS 干员出场或难度关联排行",
    ),
    CommandSpec(
        "干员统计",
        "group",
        "member",
        "none",
        False,
        "prts_operator_stats",
        "干员统计 <干员名> [综合|普通|突袭] [分类]",
        "查询 PRTS 干员统计",
    ),
    CommandSpec(
        "作业数据状态",
        "group",
        "member",
        "none",
        False,
        "prts_sync_status",
        "作业数据状态",
        "查看 PRTS 作业数据同步状态",
    ),
    CommandSpec(
        "刷新作业数据",
        "group",
        "super_admin",
        "none",
        False,
        "prts_refresh",
        "刷新作业数据",
        "刷新 PRTS 作业数据",
    ),
    CommandSpec(
        "MAA版本",
        "group",
        "member",
        "none",
        False,
        "maa_version",
        "MAA版本 [稳定|公测|内测]",
        "查看 MAA 最新版本信息；内测版需群管理员以上权限",
    ),
    CommandSpec(
        "MAA下载",
        "group",
        "member",
        "none",
        False,
        "maa_download",
        "MAA下载 [稳定|公测|内测|资源] [平台]",
        "获取 MAA 安装包或资源包下载链接",
    ),
    CommandSpec(
        "MAA镜像状态",
        "group",
        "member",
        "none",
        False,
        "maa_mirror_status",
        "MAA镜像状态",
        "实时检测 MAA 下载镜像",
    ),
    CommandSpec(
        "MAA上传状态", "group", "owner", "none", False, "maa_upload_status",
        "MAA上传状态", "查看上传进度和最近结果",
    ),
    CommandSpec(
        "MAA上传状态", "global", "owner", "none", False, "maa_upload_status",
        "MAA上传状态", "查看上传进度和最近结果",
    ),
    CommandSpec(
        "MAA暂停上传", "group", "owner", "none", False, "maa_upload_pause",
        "MAA暂停上传", "立即暂停所有群的自动上传，保留接收群和上传记录",
    ),
    CommandSpec(
        "MAA暂停上传", "global", "owner", "none", False, "maa_upload_pause",
        "MAA暂停上传", "立即暂停所有群的自动上传，保留接收群和上传记录",
    ),
    CommandSpec(
        "MAA恢复上传", "group", "owner", "none", False, "maa_upload_resume",
        "MAA恢复上传", "恢复自动上传，按原接收群继续核对和补传",
    ),
    CommandSpec(
        "MAA恢复上传", "global", "owner", "none", False, "maa_upload_resume",
        "MAA恢复上传", "恢复自动上传，按原接收群继续核对和补传",
    ),
    CommandSpec(
        "MAA上传测试", "group", "owner", "none", False, "maa_upload_test",
        "MAA上传测试 [正式|公测|资源|全部] [覆盖]",
        "立即下载最新文件并上传到接收群",
    ),
    CommandSpec(
        "MAA上传测试", "global", "owner", "none", False, "maa_upload_test",
        "MAA上传测试 [正式|公测|资源|全部] [覆盖]",
        "立即下载最新文件并上传到接收群",
    ),
    CommandSpec(
        "MAA清理旧版", "group", "owner", "none", False, "maa_cleanup",
        "MAA清理旧版 [正式|公测|资源|全部]",
        "清理接收群中早于 Bot 最新上传的文件",
    ),
    CommandSpec(
        "MAA清理旧版", "global", "owner", "none", False, "maa_cleanup",
        "MAA清理旧版 [正式|公测|资源|全部]",
        "清理接收群中早于 Bot 最新上传的文件",
    ),
    CommandSpec(
        "猜干员",
        "group",
        "member",
        "none",
        False,
        "operator_guess_start",
        "猜干员 [初级|困难|极难|噩梦|中级|立绘|困难立绘|极难立绘|噩梦立绘|技能]",
        "开始立绘或技能猜干员游戏",
    ),
    CommandSpec(
        "猜干员成员开始",
        "group",
        "admin",
        "none",
        False,
        "operator_guess_member_start",
        "猜干员成员开始 开启|关闭",
        "设置是否允许普通群成员发起游戏",
    ),
    CommandSpec(
        "猜干员排行",
        "group",
        "member",
        "none",
        False,
        "operator_guess_ranking",
        "猜干员排行",
        "查看本群当前赛季积分榜",
    ),
    CommandSpec(
        "猜干员积分",
        "group",
        "member",
        "none",
        False,
        "operator_guess_score",
        "猜干员积分",
        "查看自己的当前赛季积分与答题统计",
    ),
    CommandSpec(
        "猜干员状态",
        "group",
        "member",
        "none",
        False,
        "operator_guess_status",
        "猜干员状态",
        "查看对局或本地资源缓存状态",
    ),
    CommandSpec(
        "猜干员别名",
        "group",
        "member",
        "none",
        False,
        "operator_guess_alias_view",
        "猜干员别名 查看 <干员名>",
        "查看答题时可用的干员别名",
    ),
    CommandSpec(
        "猜干员别名",
        "group",
        "admin",
        "none",
        False,
        "operator_guess_alias_add",
        "猜干员别名 添加 <干员名> <别名1> [别名2 ...]",
        "为干员添加一个或多个全局自定义别名",
    ),
    CommandSpec(
        "猜干员别名",
        "group",
        "admin",
        "none",
        False,
        "operator_guess_alias_delete",
        "猜干员别名 删除 <别名>",
        "删除全局猜干员自定义别名",
    ),
    CommandSpec(
        "今日方舟",
        "group",
        "member",
        "none",
        False,
        "arknights_today",
        "今日方舟",
        "查看未来 7 天的截止事项、商店和周常",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 列表 [分类] [页码]",
        "查看未截止事项",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 分类",
        "查看可订阅分类",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 订阅 <分类...|全部> [7天 3天 1天 12小时 3小时 1小时]",
        "按分类订阅，默认提前 3天、1天、12小时提醒，避开 22:00–09:00",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 取消订阅 <分类...|全部>",
        "取消指定分类或全部订阅",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 我的",
        "查看我的分类订阅",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 候选 [页码|#候选ID]",
        "查看待审核提醒及发布、驳回命令",
    ),
    CommandSpec(
        "提醒管理", "global", "super_admin", "none", False,
        "arknights_reminder_admin", "提醒管理 <发布|驳回> <候选ID>",
        "发布或驳回同步得到的提醒候选",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 新建 <模板> <YYYY-MM-DD HH:MM> <全部|群号|别名> | <标题> | <内容>",
        "新建截止事项",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 修改 <ID> <截止|标题|内容|分类|范围> <值>",
        "修改截止事项",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 <暂停|恢复|删除|同步源> <ID>",
        "管理截止事项状态",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 刷新 [全部|PRTS|官网]",
        "刷新指定来源",
    ),
    CommandSpec(
        "提醒管理", "global", "owner", "none", False,
        "arknights_reminder_admin", "提醒管理 <暂停拉取|继续拉取> [全部|PRTS|官网]",
        "暂停或继续定时拉取来源数据",
    ),
    CommandSpec(
        "提醒管理", "global", "super_admin", "none", False,
        "arknights_reminder_admin", "提醒管理 <状态|确认>",
        "查看服务状态或确认待执行操作",
    ),
    CommandSpec(
        "请求管理",
        "global",
        "owner",
        "none",
        False,
        "request_manager",
        "请求管理 [好友|入群|待审|同意|拒绝 ...]",
        "处理好友请求和 Bot 入群邀请",
    ),
    CommandSpec(
        "网站状态",
        "group",
        "member",
        "none",
        False,
        "website_status",
        "网站状态",
        "在网站通知群查看官网服务状态",
    ),
    CommandSpec(
        "服务状态",
        "group",
        "member",
        "none",
        False,
        "website_status",
        "服务状态",
        "在网站通知群查看官网服务状态（网站状态的别名）",
    ),
    CommandSpec(
        "内测注册",
        "global",
        "member",
        "none",
        False,
        "website_registration",
        "内测注册",
        "私聊获取网站内测注册邀请码",
        private_only=True,
    ),
    CommandSpec("网站活动", "group", "member", "none", False, "website_rewards", "网站活动 [活动编号]", "查看本群活动、奖励与领取条件"),
    CommandSpec("网站绑定确认", "group", "member", "none", False, "website_rewards", "网站绑定确认 <验证口令>", "发送网站生成的消息后自动撤回并静默核验，结果在网站显示"),
    CommandSpec("网站奖励", "group", "member", "none", False, "website_rewards", "网站奖励", "查看自己最近 20 条奖励和到账状态"),
    CommandSpec("补发网站奖励", "group", "member", "none", False, "website_rewards", "补发网站奖励", "重试自己最近 20 条记录中未到账的奖励"),
    CommandSpec("发放网站道具", "group", "member", "member", False, "website_reward_manager", "发放网站道具 <QQ号|@成员> <道具代码> <数量> <有效天数|永久> <发放编号>", "群主或网站维护者发奖，未绑定时保留并自动补发"),
    CommandSpec("查询网站账号", "group", "member", "member", False, "website_reward_manager", "查询网站账号 <QQ号|@成员>", "群主或网站维护者查询本群成员的网站账号 ID"),
    CommandSpec("网站道具", "group", "member", "none", False, "website_reward_manager", "网站道具", "群主或网站维护者查询可发放道具代码"),
    CommandSpec("网站账号", "global", "member", "none", False, "website_schedule", "网站账号", "查看绑定、通知状态和档案 ID", private_only=True),
    CommandSpec("开启排班通知", "global", "member", "none", False, "website_schedule", "开启排班通知", "接收后续排班的私聊提醒和 MAA JSON", private_only=True),
    CommandSpec("关闭排班通知", "global", "member", "none", False, "website_schedule", "关闭排班通知", "关闭排班私聊通知并取消待发提醒", private_only=True),
    CommandSpec("解绑网站", "global", "member", "none", True, "website_schedule", "解绑网站", "确认后解除网站账号绑定", private_only=True),
    CommandSpec("排班结果", "global", "member", "none", False, "website_schedule", "排班结果 <档案ID> [翻页码]", "查看自己的排班结果及结果 ID", private_only=True),
    CommandSpec("下载排班", "global", "member", "none", False, "website_schedule", "下载排班 <档案ID> <结果ID>", "下载排班的 MAA JSON 文件", private_only=True),
    CommandSpec("确认解绑网站", "global", "member", "none", False, "website_schedule", "确认解绑网站", "确认当前私聊中待处理的解绑操作", private_only=True),
    CommandSpec("确认下载排班", "global", "member", "none", False, "website_schedule", "确认下载排班", "确认用券并下载排班", private_only=True),
)

GROUP_SPECS = {spec.word: spec for spec in COMMAND_SPECS if spec.scope == "group"}
GLOBAL_SPECS = {spec.word: spec for spec in COMMAND_SPECS if spec.scope == "global"}
DIRECT_MANAGEMENT_SPECS = {
    spec.word: spec for spec in COMMAND_SPECS if spec.direct_management_entry
}
CANONICAL_WORDS = frozenset({spec.word for spec in COMMAND_SPECS} | {"确认"})

HELP_CATEGORIES: tuple[str, ...] = (
    "群聊求助与头衔",
    "成员与消息管理",
    "入群审核与欢迎",
    "违禁检测与风控",
    "全员禁言",
    "黑名单管理",
    "群聊查询与分析",
    "问答管理",
    "PRTS作业",
    "方舟刷图",
    "MAA下载",
    "猜干员游戏",
    "截止提醒",
    "网站排班",
    "网站奖励",
    "群组与权限",
    "Bot与网站服务",
)

HELP_CATEGORY_BY_WORD: dict[str, str] = {
    "这次刷什么": "方舟刷图",
    "活动刷图": "方舟刷图",
    "去哪刷": "方舟刷图",
    "材料掉落": "方舟刷图",
    "呼叫管理": "群聊求助与头衔",
    "撤回": "成员与消息管理",
    "发言": "成员与消息管理",
    "禁言": "成员与消息管理",
    "踢": "成员与消息管理",
    "设管": "成员与消息管理",
    "撤管": "成员与消息管理",
    "警告": "成员与消息管理",
    "违规": "成员与消息管理",
    "撤警": "成员与消息管理",
    "清理": "成员与消息管理",
    "自动清理": "成员与消息管理",
    "违禁词": "违禁检测与风控",
    "白名单": "违禁检测与风控",
    "全局违禁词": "违禁检测与风控",
    "全局同步": "违禁检测与风控",
    "拉黑": "黑名单管理",
    "解黑": "黑名单管理",
    "黑名单": "黑名单管理",
    "清空黑名单": "黑名单管理",
    "锁群": "全员禁言",
    "解锁群": "全员禁言",
    "入群验证": "入群审核与欢迎",
    "加群审核": "入群审核与欢迎",
    "申请头衔": "群聊求助与头衔",
    "头衔申请": "群聊求助与头衔",
    "欢迎": "入群审核与欢迎",
    "风控强度": "违禁检测与风控",
    "全局锁群": "全员禁言",
    "全局解锁": "全员禁言",
    "全局欢迎": "入群审核与欢迎",
    "状态": "群聊查询与分析",
    "成员": "群聊查询与分析",
    "扫描": "群聊查询与分析",
    "分析": "群聊查询与分析",
    "导出": "群聊查询与分析",
    "设置": "群聊查询与分析",
    "审计": "群聊查询与分析",
    "全局统计": "群聊查询与分析",
    "群容量": "群聊查询与分析",
    "全扫": "群聊查询与分析",
    "群组": "群组与权限",
    "关卡难度": "PRTS作业",
    "活动难度排行": "PRTS作业",
    "难度排行": "PRTS作业",
    "低配排行": "PRTS作业",
    "干员排行": "PRTS作业",
    "干员统计": "PRTS作业",
    "作业数据状态": "PRTS作业",
    "刷新作业数据": "PRTS作业",
    "MAA版本": "MAA下载",
    "MAA下载": "MAA下载",
    "MAA镜像状态": "MAA下载",
    "MAA上传测试": "MAA下载",
    "MAA上传状态": "MAA下载",
    "MAA暂停上传": "MAA下载",
    "MAA恢复上传": "MAA下载",
    "MAA清理旧版": "MAA下载",
    "猜干员": "猜干员游戏",
    "猜干员成员开始": "猜干员游戏",
    "猜干员排行": "猜干员游戏",
    "猜干员积分": "猜干员游戏",
    "猜干员状态": "猜干员游戏",
    "猜干员别名": "猜干员游戏",
    "今日方舟": "截止提醒",
    "提醒": "截止提醒",
    "提醒管理": "截止提醒",
    "问答": "问答管理",
    "全局问答": "问答管理",
    "群别名": "群组与权限",
    "管理分组": "群组与权限",
    "超管": "群组与权限",
    "屏蔽对象": "群组与权限",
    "请求管理": "群组与权限",
    "运行状态": "Bot与网站服务",
    "网站状态": "Bot与网站服务",
    "服务状态": "Bot与网站服务",
    "配置": "Bot与网站服务",
    "发言设置": "Bot与网站服务",
    "管理后台": "Bot与网站服务",
    "关闭所有发言": "Bot与网站服务",
    "开启所有发言": "Bot与网站服务",
    "内测注册": "Bot与网站服务",
    "网站活动": "网站奖励",
    "网站绑定确认": "网站奖励",
    "网站奖励": "网站奖励",
    "补发网站奖励": "网站奖励",
    "发放网站道具": "网站奖励",
    "查询网站账号": "网站奖励",
    "网站道具": "网站奖励",
    "网站账号": "网站排班",
    "开启排班通知": "网站排班",
    "关闭排班通知": "网站排班",
    "解绑网站": "网站排班",
    "排班结果": "网站排班",
    "下载排班": "网站排班",
    "确认解绑网站": "网站排班",
    "确认下载排班": "网站排班",
    "更新插件": "Bot与网站服务",
    "重启插件": "Bot与网站服务",
    "帮助": "Bot与网站服务",
}

HELP_PLUGIN_BY_WORD: dict[str, str] = {
    "这次刷什么": "arknights_farming",
    "活动刷图": "arknights_farming",
    "去哪刷": "arknights_farming",
    "材料掉落": "arknights_farming",
    "呼叫管理": "call_admin",
    "关卡难度": "prts_difficulty",
    "活动难度排行": "prts_difficulty",
    "难度排行": "prts_difficulty",
    "低配排行": "prts_difficulty",
    "干员排行": "prts_difficulty",
    "干员统计": "prts_difficulty",
    "作业数据状态": "prts_difficulty",
    "刷新作业数据": "prts_difficulty",
    "MAA版本": "maa_download",
    "MAA下载": "maa_download",
    "MAA镜像状态": "maa_download",
    "MAA上传测试": "maa_download",
    "MAA上传状态": "maa_download",
    "MAA暂停上传": "maa_download",
    "MAA恢复上传": "maa_download",
    "MAA清理旧版": "maa_download",
    "猜干员": "operator_guess",
    "猜干员成员开始": "operator_guess",
    "猜干员排行": "operator_guess",
    "猜干员积分": "operator_guess",
    "猜干员状态": "operator_guess",
    "猜干员别名": "operator_guess",
    "今日方舟": "arknights_reminders",
    "提醒": "arknights_reminders",
    "提醒管理": "arknights_reminders",
}

HELP_DETAILS_BY_TOPIC: dict[str, tuple[str, ...]] = {
    "群容量": (
        "示例：群容量 项目A，也可使用紧凑形式“群容量项目A”；省略分组名查询主分组。仅主人可用。",
        "按每 300 人统计群数量，并按剩余空位推荐最多 3 个群。仅统计已开启群管理且 Bot 已加入的群。",
        "查询失败时使用最近数据；从未取得容量的群与未加入的预设群单独列出。",
    ),
    "管理分组": (
        "发送“管理分组 主分组”查看当前主分组；仅主人可用“管理分组 主分组 <名称>”设置。",
        "主分组也决定群容量及其他省略分组名的跨群命令范围，可在后台“分组管理”设置。",
    ),
    "加群审核": (
        "先将 QQ 加群方式设为“回答问题并由管理员审核”；Bot 需为群管理员或群主。",
        "示例：加群审核 答案 是|同意|已阅读；保存后发送“加群审核 开”，按提示确认。",
        "答案不匹配时默认保留申请，也可设置提醒管理、拒绝或分组拉黑；分组拉黑需超管权限。",
    ),
    "方舟刷图": (
        "发送“@Bot 这次刷什么”查看活动推荐，或“@Bot 去哪刷 固源岩组”查询材料。",
        "结果对比活动与常驻关卡的单件理智消耗，并标注样本数和活动截止时间。",
        "本群开启自然问法后，可直接问“这次活动刷哪关”“固源岩组去哪刷”。",
    ),
    "今日方舟": (
        "发送“@Bot 今日方舟”，查看未来 7 天的截止事项、黄票商店轮换和周常、月常重置时间。",
        "完整事项用“提醒 列表”查看，订阅方法见“帮助 提醒”。",
    ),
    "呼叫管理": (
        "示例：@Bot 呼叫管理 有人刷屏。Bot 会将群名、发起人和说明转发到管理群。",
        "默认也支持“管理”“举报”“召唤管理”；召唤词可由所有者设置。",
    ),
    "网站奖励": (
        "仅在网站通知群可用。管理命令限本群群主或配置的网站维护者，群管理员不自动获得发奖权限。",
        "活动由网站管理后台创建、开启或停用。入群天数按满 24 小时计算；日期按北京时间当天 00:00 截止。",
        "同一活动每个 QQ 限领一次；活动停用再开启不会重置领取记录。",
        "同一发放编号只发一次，再次奖励需使用新编号。未绑定奖励保留，绑定后自动补发，有效期从到账开始。",
        "活动通过网站链接领取。首次在群内发送网站生成的验证消息，无需 @Bot；返回网站确认绑定，Bot 不回复。",
    ),
    "网站排班": (
        "网站通知群成员可用。需要排班私聊推送时，添加 Bot 为好友。",
        "先在网站完成 QQ 验证并确认绑定；排班私聊通知默认关闭，可按需开启。",
        "用“网站账号”查看档案，用“排班结果 <档案ID>”查看排班。",
    ),
    "解绑网站": ("在 120 秒内发送 确认解绑网站，或发送 取消。",),
    "下载排班": ("需要体验券时，Bot 会先提示消耗 1 张券；在 120 秒内发送 确认下载排班，或发送 取消。",),
    "MAA下载": (
        "示例：MAA下载 公测 linux-x64；下载资源包发送“MAA下载 资源”。",
        "默认下载稳定版 Windows x64；内测版需群管理员及以上权限。",
        "资源包为最新 MaaResource 源码 ZIP；有活动信息时按活动名命名，无需选择平台。",
    ),
    "MAA清理旧版": (
        "示例：MAA清理旧版 公测。省略类型时清理全部接收群的正式版、公测版和资源包文件夹。",
        "删除早于 Bot 最新上传的文件，保留最新文件、之后加入的文件和子文件夹。",
        "Bot 可删除自己上传的文件；删除其他成员的文件需群管理员或群主权限。",
    ),
    "MAA上传状态": (
        "查看当前步骤、文件、接收群和耗时，任务结束后可查看最近结果。",
        "显示“上传结果待确认”时，查询会重新核对群文件。",
    ),
    "MAA暂停上传": (
        "立即暂停所有接收群的自动上传，无需再次确认；接收群、上传记录和待确认记录保留。",
        "暂停状态重启后保持。发送“MAA恢复上传”继续；暂停期间仍可手动上传测试。",
        "QQ 端已经接收的上传请求可能继续完成，恢复后会先核对结果。",
    ),
    "MAA恢复上传": (
        "恢复所有接收群的自动上传，继续核对待确认结果并补传最新版本，无需再次确认。",
        "接收群需开启群聊和 MAA 插件；发送“MAA上传状态”查看当前状态。",
    ),
    "MAA上传测试": (
        "示例：MAA上传测试 正式。省略类型时上传全部类型，接收群需开启群聊和 MAA 插件。",
        "已有文件会直接复用；末尾加“覆盖”可先删除同名文件再上传，Bot 需有删除权限。",
        "发送“MAA上传状态”查看进度。",
    ),
    "配置": (
        "示例：配置 群聊 123456789 开；配置 插件 123456789 猜干员 开。",
        "用“配置 查看 <模块>”查看设置，修改后按提示确认。",
        "MAA 自动上传可在后台“群聊管理”设置；Codex / Pi 通知可在后台“Codex 通知”设置。",
        "AI 连接可在后台设置；其他密钥、连接信息和数据目录在部署环境中设置。",
    ),
    "更新插件": (
        "更新完成后自动重启，重新上线后私聊报告结果和版本变化。",
        "失败时可凭操作编号查看服务端 update_logs/<操作编号>.jsonl 日志。",
    ),
    "撤回": (
        "撤回一条：回复目标消息，发送“@Bot 撤回”。",
        "批量撤回：发送“撤回 10”，或“撤回 @成员 10”撤回该成员最近 10 条消息。",
    ),
    "分析": (
        "示例：分析 半小时；分析 6小时；分析 2026-08-01 10:00 至 2026-08-01 12:00。",
        "聊天记录会发送到已配置的 AI 服务。结果附分析范围；提示超出上限时，可缩短时间范围。",
    ),
    "导出": (
        "示例：导出 昨；导出 30分钟。返回 CSV 文件和导出范围。",
        "提示超出上限时，可缩短时间范围。",
    ),
    "禁言": (
        "示例：禁言 @成员 10；禁言 123456789 0 解除禁言。默认 10 分钟，最多 43200 分钟。",
        "在目标群内，也可回复该成员的消息，发送“@Bot 禁言 10”。",
        "批量操作用逗号分隔 QQ 号，或连续 @ 多位成员，最后填写分钟数。",
    ),
    "警告": (
        "示例：警告 @成员 刷屏；警告 123456789 广告。",
        "在目标群内，也可回复该成员的消息，发送“@Bot 警告 刷屏”。",
        "第二次起显示首次警告的群、时间和原因；踢出失败时提醒手动踢出。已撤销的警告不计数。",
    ),
    "违规": (
        "示例：违规 @成员。显示未撤销警告的总数，以及最近记录的群、时间、警告人和原因。",
    ),
    "撤警": (
        "示例：撤警 @成员 1；撤警 123456789 全部。默认撤销 1 条。",
        "可撤销自己发出的警告，或由权限低于自己的人发出的警告。撤销后，全局警告次数减少。",
    ),
    "发言": (
        "示例：发言 @成员 20。返回该成员最近的聊天记录，单次最多 100 条。",
        "在目标群内，也可回复该成员的消息，发送“@Bot 发言 20”。默认条数由“发言设置”决定。",
    ),
    "清理": (
        "示例：清理 60 10，筛选至少 60 天未发言且等级不高于 10 的成员，查看名单后确认。",
        "手动清理不设最低保留人数。被清理成员重新入群时，会提示上次清理原因。",
    ),
    "自动清理": (
        "示例：自动清理 开 60 10；自动清理 关。修改后按提示确认。",
        "定期清理同时满足天数和等级条件的成员，保留配置的最低群人数。结果汇总发送到管理群。",
        "被清理成员重新入群时，会提示上次清理原因。",
    ),
    "入群验证": (
        "示例：入群验证 群聊 5；入群验证 私聊 5；入群验证 关。修改后按提示确认。",
        "Bot 需为群管理员或群主。答题时限可设为 1–60 分钟，超时会被踢出；私聊验证需新人主动联系 Bot。",
    ),
    "欢迎": (
        "示例：欢迎 欢迎加入群聊；欢迎 关；欢迎 继承。",
        "启用入群验证时，通过验证后发送欢迎语。被清理成员重新入群时附上上次清理原因。",
    ),
    "锁群": (
        "锁群时长为 1 至 1440 分钟；提前解除可发送“解锁群”。",
    ),
    "超管": (
        "超管及以上可查看；仅 Bot 所有者可以增删数据库超管。",
    ),
    "猜干员": (
        "",
        "游戏规则：",
        "- 开局后直接发送干员名答题，无需 @Bot。普通成员能否开局由群管理设置。",
        "- 发送“提示”或“不知道”获取提示，“下一题”“放弃”或“跳过”揭晓答案。",
        "- 普通提示使本题和结算倍率减少 2%，终极提示减少 10%；跳过使结算倍率减少 5%。",
        "- 默认每局 30 题，完成至少 15 题结算名次积分；单题积分直接计入赛季。",
        "- 困难为局部立绘，极难为 4×4 拼图，噩梦为错色、勾线或配色立绘。",
        "- 困难、极难、噩梦和技能模式的积分倍率分别为 2、3、4、2 倍。",
        "- 群管理可结束游戏，并通过“猜干员别名”维护全局别名。",
    ),
    "问答管理": (
        "",
        "子命令说明：",
        "- 列表：查看规则编号、匹配方式和答案。",
        "- 加：按提示填写，或用“问题 => 答案”一次添加。",
        "- 改：替换整条问答；改问、改答：只修改对应内容；删：按编号删除。",
        "- 权限：设置全员、仅管理或关闭，默认为全员。",
        "- 分步添加时可连续发送文字和图片，用“完成”保存、“取消”放弃。",
        "- 优先使用本群规则，再使用分组规则。",
    ),
}
HELP_DETAILS_BY_TOPIC["猜干员游戏"] = HELP_DETAILS_BY_TOPIC["猜干员"]
for _website_word in ("网站账号", "开启排班通知", "关闭排班通知", "解绑网站", "排班结果", "下载排班", "确认解绑网站", "确认下载排班"):
    HELP_DETAILS_BY_TOPIC[_website_word] = (
        "网站通知群成员可在好友私聊中使用。",
        *HELP_DETAILS_BY_TOPIC.get(_website_word, ()),
    )

HELP_USAGES_BY_WORD: dict[str, tuple[str, ...]] = {
    "请求管理": (
        "请求管理",
        "请求管理 好友 <不处理|同意|审核|拒绝>",
        "请求管理 好友 通知 <开|关>",
        "请求管理 入群 <不处理|同意|审核|拒绝>",
        "请求管理 入群 通知 <开|关>",
        "请求管理 待审 [数量]",
        "请求管理 同意 <编号>",
        "请求管理 拒绝 <编号> [理由]",
    ),
    "入群验证": (
        "入群验证",
        "入群验证 群聊 [1–60分钟]",
        "入群验证 私聊 [1–60分钟]",
        "入群验证 重入 允许|拒绝",
        "入群验证 关",
    ),
    "加群审核": (
        "加群审核",
        "加群审核 答案 <正则，例如 是|同意|已阅读>",
        "加群审核 未通过 忽略|拒绝",
        "加群审核 未通过 提醒 <QQ号|@成员>",
        "加群审核 未通过 提醒 群主",
        "加群审核 未通过 分组拉黑（需超管）",
        "加群审核 开",
        "加群审核 关",
    ),
    "欢迎": (
        "欢迎",
        "欢迎 <文本>",
        "欢迎 开",
        "欢迎 关",
        "欢迎 继承",
    ),
    "风控强度": (
        "风控强度",
        "风控强度 宽松|标准|严格",
        "风控强度 禁言分钟 <1–43200>",
        "风控强度 处置分数 <7–100>",
        "风控强度 违禁词处置 <开|关>",
        "风控强度 踢出拒绝再加 <开|关>",
        "风控强度 重置",
    ),
    "问答": (
        "问答",
        "问答 列表",
        "问答 加 [精确|模糊|正则]",
        "问答 加 <精确|模糊|正则> <问题> => <答案>",
        "问答 改 <ID> <精确|模糊|正则> <问题> => <答案>",
        "问答 改问 <ID> [精确|模糊|正则] <新问题>",
        "问答 改答 <ID> <新答案>",
        "问答 删 <ID>",
        "问答 权限 <全员|仅管理|关闭> [仅管理拦截提示]",
    ),
    "全局问答": (
        "全局问答 [分组]",
        "全局问答 [分组] 列表",
        "全局问答 [分组] 加 [精确|模糊|正则]",
        "全局问答 [分组] 加 <精确|模糊|正则> <问题> => <答案>",
        "全局问答 [分组] 改 <ID> <精确|模糊|正则> <问题> => <答案>",
        "全局问答 [分组] 改问 <ID> [精确|模糊|正则] <新问题>",
        "全局问答 [分组] 改答 <ID> <新答案>",
        "全局问答 [分组] 删 <ID>",
    ),
    "配置": (
        "配置 群聊 [群号或别名]",
        "配置 群聊 <群号或别名> <开|关>",
        "配置 插件 [群号或别名]",
        "配置 插件 <群号或别名> <插件> <开|关>",
        "配置 插件 <群号或别名> Codex通知 <开|关>",
        "配置 查看 [模块]",
        "配置 设置 <模块.键> <值>",
        "配置 设置 maa.maa_auto_upload_enabled <开|关>",
        "配置 设置 maa.maa_auto_upload_group_ids <群号列表|->",
        "配置 设置 maa.maa_auto_upload_interval_seconds <秒数>",
        "配置 设置 maa.maa_auto_upload_notify_management <开|关>",
        "配置 设置 manager.website_operations_alerts_enabled <开|关>",
        "配置 设置 manager.website_status_alerts_enabled <开|关>",
        "配置 设置 manager.website_failure_alert_delay_seconds <秒数>",
        "配置 重置 <模块.键>",
    ),
}


def normalize_spacing(text: str) -> str:
    value = unicodedata.normalize("NFKC", text)
    value = value.strip().lstrip("，,。.!！?？:：、 ")
    return re.sub(r"\s+", " ", value)


def _split_head(value: str) -> tuple[str, str]:
    match = re.match(r"^([^\s,，:：、]+)(?:[\s,，:：、]+(.*))?$", value)
    if match is None:
        return value, ""
    return match.group(1), (match.group(2) or "").strip()


def _match_command(
    value: str,
    specs: dict[str, CommandSpec],
) -> tuple[CommandSpec | None, str]:
    head, arguments = _split_head(value)
    spec = specs.get(head)
    if spec is not None:
        if (
            spec.word == "配置"
            and arguments
            and arguments.split(maxsplit=1)[0]
            not in {"群聊", "插件", "查看", "设置", "重置"}
        ):
            return None, ""
        if arguments and spec.usage == spec.word:
            return None, ""
        return spec, arguments

    candidates = [
        candidate
        for word, candidate in specs.items()
        if candidate.usage != candidate.word
        and value.startswith(word)
        and value[len(word) :]
        and (
            not candidate.direct_management_entry
            or candidate.target_type not in {"member", "qq"}
            or value[len(word)].isdecimal()
        )
        and (
            candidate.word != "配置"
            or any(
                value[len(word) :] == action
                or value[len(word) :].startswith(f"{action} ")
                for action in ("群聊", "插件", "查看", "设置", "重置")
            )
        )
        and (
            candidate.word != "发言"
            or value[len(word) :][:1].isdecimal()
            or value[len(word) :].startswith("@")
        )
        and (candidate.word != "发言设置" or value[len(word) :].isdecimal())
        and (
            candidate.word != "清理"
            or re.match(r"[+-]?\d+(?:\s|$)", value[len(word) :]) is not None
        )
        and (
            candidate.word != "自动清理"
            or value[len(word) :] in {"开", "关"}
            or value[len(word) :].startswith("开 ")
        )
        and (
            candidate.word != "加群审核"
            or any(
                value[len(word) :] == action
                or value[len(word) :].startswith(f"{action} ")
                for action in ("开", "关", "答案", "未通过")
            )
        )
        and (
            candidate.word != "风控强度"
            or any(
                value[len(word) :] == action
                or value[len(word) :].startswith(f"{action} ")
                for action in (
                    "宽松",
                    "标准",
                    "严格",
                    "禁言分钟",
                    "处置分数",
                    "违禁词处置",
                    "踢出拒绝再加",
                    "重置",
                )
            )
        )
    ]
    if not candidates:
        return None, ""
    spec = max(candidates, key=lambda candidate: len(candidate.word))
    return spec, value[len(spec.word) :].strip()


def _match_natural_title_request(value: str) -> str | None:
    match = re.fullmatch(
        r"我(?:想)?要\s*(?P<title>.+?)\s*(?:的)?头衔[。.!！]?",
        value,
    )
    if match is None:
        return None
    title = match.group("title").strip()
    return title or None


def parse_flat_command(
    text: str,
    *,
    chat_group_id: int,
    management_group_id: int,
    managed_group_ids: set[int],
    aliases: dict[str, int] | None = None,
    is_private: bool = False,
) -> ParsedCommand | Literal["confirm"] | None:
    """Parse only canonical V3 commands; private chat is a management entry."""

    value = normalize_spacing(text)
    if not value:
        return None
    if value == "确认":
        return "confirm"
    alias_map = aliases or {}

    if is_private or chat_group_id == management_group_id:
        head, arguments = _split_head(value)
        global_spec, global_arguments = _match_command(value, GLOBAL_SPECS)
        if global_spec is not None:
            return ParsedCommand(global_spec, global_arguments, None, None, True)
        direct_spec, direct_arguments = _match_command(
            value,
            DIRECT_MANAGEMENT_SPECS,
        )
        if direct_spec is not None:
            return ParsedCommand(direct_spec, direct_arguments, None, None, True)

        group_token = head
        spec, remainder = _match_command(arguments, GROUP_SPECS)
        if spec is None:
            return None
        if group_token.isdecimal():
            target_group_id = int(group_token)
        else:
            target_group_id = alias_map.get(group_token)
        if target_group_id is None or target_group_id not in managed_group_ids:
            raise InputError(
                "群别名或群号无效。",
                example=f"@Bot <群别名或群号> {spec.usage}",
                action=spec.handler,
            )
        if target_group_id == management_group_id:
            raise InputError("专用管理群不能作为管理目标。")
        return ParsedCommand(spec, remainder, target_group_id, group_token, True)

    if chat_group_id not in managed_group_ids:
        return None
    web_admin_spec, web_admin_arguments = _match_command(
        value,
        {"管理后台": GLOBAL_SPECS["管理后台"]},
    )
    if web_admin_spec is not None:
        return ParsedCommand(
            web_admin_spec,
            web_admin_arguments,
            None,
            None,
            False,
        )
    natural_title = _match_natural_title_request(value)
    if natural_title is not None:
        return ParsedCommand(
            GROUP_SPECS["申请头衔"],
            natural_title,
            chat_group_id,
            None,
            False,
        )
    spec, arguments = _match_command(value, GROUP_SPECS)
    if spec is None or spec.management_only:
        return None
    return ParsedCommand(spec, arguments, chat_group_id, None, False)


def role_allows(actual_role: str, minimum_role: str) -> bool:
    return ROLE_RANK.get(actual_role, -1) >= ROLE_RANK[minimum_role]


def role_is_above(actor_role: str, target_role: str) -> bool:
    return ROLE_RANK.get(actor_role, -1) > ROLE_RANK.get(target_role, -1)


def role_label(role: str | None) -> str:
    return ROLE_LABEL.get(role or "", "无权限")


def build_help_text(
    role: str,
    *,
    management_entry: bool,
    private_chat: bool = False,
    topic: str = "",
    enabled_plugins: set[str] | None = None,
    unavailable_words: set[str] | None = None,
    website_status_available: bool = True,
    website_schedule_available: bool = True,
    website_rewards_available: bool = False,
    website_reward_manager: bool = False,
    codex_notify_access: bool = False,
) -> str:
    def plugin_is_available(spec: CommandSpec) -> bool:
        plugin = HELP_PLUGIN_BY_WORD.get(spec.word)
        return enabled_plugins is None or plugin is None or plugin in enabled_plugins

    help_specs = tuple(
        spec
        for spec in COMMAND_SPECS + HELP_ONLY_SPECS
        if spec.handler != "help"
        and spec.word not in (unavailable_words or ())
        and (private_chat or not spec.private_only)
        and plugin_is_available(spec)
        and (spec.handler != "web_admin" or role_allows(role, "admin") or codex_notify_access)
        and (spec.handler != "website_status" or website_status_available)
        and (spec.handler != "website_schedule" or website_schedule_available)
        and (not spec.handler.startswith("website_reward") or (website_rewards_available and not private_chat and not management_entry))
        and (spec.handler != "website_reward_manager" or website_reward_manager)
        and (
            spec not in HELP_ONLY_SPECS
            or spec.scope == "global"
            or (
                private_chat
                and spec.handler.startswith("prts_")
                and role == "owner"
            )
            or (not private_chat and not management_entry)
        )
    )
    specs = [
        spec
        for spec in help_specs
        if role_allows(role, spec.minimum_role)
        and (
            private_chat
            or management_entry
            or spec.scope == "group"
            or spec.handler == "web_admin"
        )
    ]
    if not specs:
        return "当前账号在此会话中没有可用命令。"
    unique: dict[tuple[str, str, str], CommandSpec] = {
        (spec.scope, spec.word, spec.usage): spec for spec in specs
    }

    def command_prefix(spec: CommandSpec) -> str:
        prefix = "" if private_chat else "@Bot "
        if (
            management_entry
            and spec.scope == "group"
            and not spec.direct_management_entry
            and spec not in HELP_ONLY_SPECS
        ):
            prefix += "<群> "
        return prefix

    def command_line(spec: CommandSpec) -> str:
        return f"{command_prefix(spec)}{spec.usage}"

    if not topic:
        categories: list[str] = []
        for category in HELP_CATEGORIES:
            words = dict.fromkeys(
                spec.word
                for spec in unique.values()
                if HELP_CATEGORY_BY_WORD.get(spec.word, "其他") == category
            )
            if words:
                categories.append(f"{category}：{'、'.join(words)}")
        if not categories:
            return "当前账号在此会话中没有可用的命令分类。"
        lines = ["📖 可用命令（按用途分组）："]
        lines.extend(f"{index}. {category}" for index, category in enumerate(categories, 1))
        prefix = "" if private_chat else "@Bot "
        lines.append(f"发送 {prefix}帮助 <命令> 查看参数与示例，或发送 {prefix}帮助 <分类> 查看分类说明。")
        return "\n".join(lines)

    category_specs = [
        spec
        for spec in unique.values()
        if HELP_CATEGORY_BY_WORD.get(spec.word, "其他") == topic
    ]
    topic_words = {topic}
    if topic == "提醒":
        topic_words.add("提醒管理")
    word_specs = [spec for spec in unique.values() if spec.word in topic_words]
    if category_specs:
        command_specs: dict[tuple[str, str], CommandSpec] = {}
        for spec in category_specs:
            command_specs.setdefault((spec.scope, spec.word), spec)
        lines = [f"📖 {topic}："]
        if topic == "问答管理":
            for spec in command_specs.values():
                lines.extend(
                    f"{command_prefix(spec)}{usage}"
                    for usage in HELP_USAGES_BY_WORD[spec.word]
                )
                lines.append(spec.description)
            lines.extend(HELP_DETAILS_BY_TOPIC[topic])
            return "\n".join(lines)
        lines.extend(
            f"{command_prefix(spec)}{spec.word}：{spec.description}"
            for spec in command_specs.values()
        )
        hint = "帮助 <命令>" if private_chat else "@Bot 帮助 <命令>"
        lines.append(f"发送 {hint} 查看具体用法。")
        lines.extend(HELP_DETAILS_BY_TOPIC.get(topic, ()))
        return "\n".join(lines)

    if not word_specs:
        hint = "帮助" if private_chat else "@Bot 帮助"
        return f"没有找到分类或命令：{topic}；发送 {hint} 查看可用分类。"

    lines = [f"📖 {topic}："]
    detailed_usages = HELP_USAGES_BY_WORD.get(topic)
    if detailed_usages:
        spec = word_specs[0]
        lines.extend(
            f"{command_prefix(spec)}{usage}"
            for usage in detailed_usages
        )
        descriptions = list(dict.fromkeys(spec.description for spec in word_specs))
        lines.extend(descriptions)
    else:
        for spec in word_specs:
            lines.append(command_line(spec))
            lines.append(spec.description)
    lines.extend(HELP_DETAILS_BY_TOPIC.get(topic, ()))
    return "\n".join(lines)


def validate_alias(alias: str) -> str:
    normalized = normalize_spacing(alias)
    if (
        not normalized
        or len(normalized) > 12
        or any(character.isspace() for character in normalized)
        or normalized.isdecimal()
        or normalized in CANONICAL_WORDS
    ):
        raise InputError("别名长度为 1 至 12 个字符，不能含空白、只用数字或与命令词冲突。")
    return normalized


def parse_time_range(
    value: str,
    timezone_name: str,
    *,
    now: int | None = None,
) -> tuple[int, int, str]:
    text = normalize_spacing(value)
    if not text:
        raise InputError("缺少时间范围。", example="@Bot 分析 30分钟")
    zone = ZoneInfo(timezone_name)
    current = datetime.fromtimestamp(now or int(time.time()), zone)
    minute_match = re.fullmatch(r"(\d+)(?:分钟|分|min|m)", text, re.IGNORECASE)
    if text == "半小时" or minute_match:
        minutes = 30 if text == "半小时" else int(minute_match.group(1))
        if minutes < 1:
            raise InputError("分钟数必须大于 0。")
        end = int(current.timestamp())
        return end - minutes * 60, end, f"最近 {minutes} 分钟"
    duration_match = re.fullmatch(r"(\d+)(?:小时|时|h)", text, re.IGNORECASE)
    if duration_match:
        hours = int(duration_match.group(1))
        if hours < 1:
            raise InputError("小时数必须大于 0。")
        end = int(current.timestamp())
        return end - hours * 3600, end, f"最近 {hours} 小时"
    if text in {"今", "今天"}:
        start = current.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(start.timestamp()), int(current.timestamp()), "今天"
    if text in {"昨", "昨天"}:
        end = current.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=1)
        return int(start.timestamp()), int(end.timestamp()) - 1, "昨天"
    match = re.fullmatch(r"(.+?)\s*(?:至|到|~)\s*(.+)", text)
    if not match:
        raise InputError(
            "时间范围格式无效。",
            example=(
                "@Bot 分析 半小时、@Bot 分析 30分钟、@Bot 分析 6小时，"
                "或 @Bot 分析 2026-08-01 10:00 至 2026-08-01 12:00"
            ),
        )
    try:
        start = parse_datetime(match.group(1), timezone_name)
        end = parse_datetime(match.group(2), timezone_name)
    except ValueError as error:
        raise InputError(str(error)) from error
    if end <= start:
        raise InputError("结束时间必须晚于开始时间。")
    return start, end, f"{match.group(1)} 至 {match.group(2)}"


def new_operation_id() -> str:
    return secrets.token_hex(6).upper()
