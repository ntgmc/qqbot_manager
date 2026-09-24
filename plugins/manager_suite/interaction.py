from __future__ import annotations

import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .utils import parse_datetime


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
    CommandSpec("撤回", "group", "admin", "flexible", False, "recall", "撤回 [<QQ号|@成员> [更多目标]] <每人数量>", "按回复或归档消息直接尝试撤回"),
    CommandSpec("禁言", "group", "admin", "member", False, "mute", "禁言 <QQ号|@成员> [更多目标] [分钟]", "禁言或解禁成员"),
    CommandSpec("踢", "group", "admin", "member", False, "kick", "踢 <QQ号|@成员> [更多目标]", "踢出成员"),
    CommandSpec(
        "拉黑",
        "group",
        "super_admin",
        "qq",
        True,
        "blacklist_add",
        "拉黑 <QQ号|@成员> [原因]",
        "全局拉黑成员",
        direct_management_entry=True,
    ),
    CommandSpec("设管", "group", "group_owner", "member", True, "set_admin", "设管 <QQ号|@成员>", "设置群管理员"),
    CommandSpec("撤管", "group", "group_owner", "member", True, "unset_admin", "撤管 <QQ号|@成员>", "撤销群管理员"),
    CommandSpec("申请头衔", "group", "member", "none", False, "title_request", "申请头衔 <头衔>", "向群主申请群头衔，反馈回显申请内容"),
    CommandSpec("警告", "group", "admin", "member", False, "warn", "警告 <QQ号|@成员> [更多目标] [原因]", "记录一次或批量违规"),
    CommandSpec("违规", "group", "admin", "member", False, "violations", "违规 <QQ号|@成员>", "查询有效违规"),
    CommandSpec("撤警", "group", "admin", "member", False, "revoke_warning", "撤警 <QQ号|@成员> [次数|全部]", "撤销有权撤销的警告"),
    CommandSpec("违禁词", "group", "group_owner", "none", False, "forbidden_words", "违禁词 [+|- <词>]", "管理本群违禁词"),
    CommandSpec("白名单", "group", "group_owner", "flexible", False, "whitelist", "白名单 [+|- <QQ号|@成员>]", "管理检测白名单"),
    CommandSpec("锁群", "group", "group_owner", "none", False, "lock_group", "锁群 <分钟>", "定时全员禁言"),
    CommandSpec("解锁群", "group", "group_owner", "none", False, "unlock_group", "解锁群", "解除本群全员禁言"),
    CommandSpec("清理", "group", "group_owner", "none", True, "cleanup", "清理 [未发言天数] [最高等级]", "预览并确认清理"),
    CommandSpec("自动清理", "group", "super_admin", "none", True, "auto_cleanup", "自动清理 [开 天数 等级|关]", "管理自动清理"),
    CommandSpec("入群验证", "group", "group_owner", "none", True, "join_verification", "入群验证 [群聊 [分钟]|私聊 [分钟]|关|重入 允许|拒绝]", "管理新人入群验证"),
    CommandSpec("头衔申请", "group", "group_owner", "none", False, "title_request_settings", "头衔申请 [开 [等级 N] [入群 N] [连续 N]|关]", "管理成员头衔申请"),
    CommandSpec("欢迎", "group", "group_owner", "none", False, "welcome", "欢迎 [文本|开|关|继承]", "管理本群欢迎语"),
    CommandSpec("风控强度", "group", "group_owner", "none", False, "risk_settings", "风控强度 [宽松|标准|严格|辅助设置]", "管理自动撤回后的处置"),
    CommandSpec("运行状态", "group", "admin", "none", False, "runtime_status", "运行状态", "查看机器人运行信息"),
    CommandSpec("状态", "group", "admin", "none", False, "status", "状态", "查看群状态"),
    CommandSpec("成员", "group", "admin", "none", False, "members", "成员 [未发言天数]", "查看成员活跃度"),
    CommandSpec("发言", "group", "admin", "member", False, "recent_speech", "发言 <QQ号|@成员> [数量]", "合并转发成员最近发言"),
    CommandSpec("扫描", "group", "admin", "none", False, "scan", "扫描", "实时扫描本群"),
    CommandSpec("分析", "group", "admin", "none", False, "analysis", "分析 <半小时|X分钟|X小时|今|昨|起始时间 至 结束时间>", "按指定时间范围分析归档消息"),
    CommandSpec("导出", "group", "admin", "none", False, "export", "导出 <半小时|X分钟|X小时|今|昨|起始时间 至 结束时间>", "按指定时间范围导出归档消息"),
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
    CommandSpec("全局欢迎", "global", "super_admin", "none", False, "global_welcome", "全局欢迎 [分组] [文本|开|关]", "管理分组统一欢迎语"),
    CommandSpec("全局统计", "global", "super_admin", "none", False, "global_stats", "全局统计 [分组]", "查看分组跨群统计"),
    CommandSpec("全扫", "global", "super_admin", "none", False, "scan_all", "全扫 [分组]", "扫描分组内全部目标群"),
    CommandSpec("群组", "global", "admin", "none", False, "groups", "群组", "查看有权管理的群"),
    CommandSpec("黑名单", "global", "super_admin", "none", False, "blacklist", "黑名单 [分组] [数量]", "查看分组黑名单"),
    CommandSpec("清空黑名单", "global", "owner", "none", True, "blacklist_clear", "清空黑名单 [分组]", "清空分组黑名单"),
    CommandSpec("群别名", "global", "super_admin", "none", True, "group_alias", "群别名 [<群号> <别名>|删 <群号>]", "管理群别名"),
    CommandSpec("管理分组", "global", "super_admin", "none", False, "management_groups", "管理分组 [主分组 [名称]|新建 <名称>|删除 <名称>|加群 <名称> <群>|移群 <群>]", "管理项目分组及群归属"),
    CommandSpec("超管", "global", "super_admin", "none", True, "super_admins", "超管 [加|删 <QQ号|@成员>]", "管理动态超管"),
    CommandSpec("屏蔽对象", "global", "super_admin", "none", True, "response_blocked_users", "屏蔽对象 [加|删 <QQ号|@成员>]", "管理全局响应屏蔽对象"),
    CommandSpec("运行状态", "global", "admin", "none", False, "runtime_status", "运行状态", "查看机器人运行信息"),
    CommandSpec("审计", "global", "super_admin", "none", False, "audit", "审计 [数量|操作编号]", "查看全局审计"),
    CommandSpec("配置", "global", "owner", "none", False, "runtime_config", "配置 [群聊 [群] [开|关]|插件 [群] [插件 开|关]|查看 [模块]|设置 <模块.键> <值>|重置 <模块.键>]", "管理 QQ 运行时配置"),
    CommandSpec("发言设置", "global", "super_admin", "none", False, "recent_speech_setting", "发言设置 [默认条数]", "查看或设置发言查询默认条数"),
    CommandSpec("管理后台", "global", "admin", "none", False, "web_admin", "管理后台", "管理及以上权限获取一次性 Web 管理链接"),
    CommandSpec("更新插件", "global", "owner", "none", False, "update_plugin", "更新插件", "拉取代码、同步依赖并重启 NoneBot 服务"),
    CommandSpec("重启插件", "global", "owner", "none", False, "restart_plugin", "重启插件", "重启 NoneBot 服务"),
    CommandSpec("帮助", "global", "admin", "none", False, "help", "帮助 [分类|命令]", "查看可用命令"),
)

# These commands are handled outside the manager parser while still being
# exposed through the shared help menu.
HELP_ONLY_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec(
        "<管理召唤词>",
        "group",
        "member",
        "none",
        False,
        "call_admin",
        "<管理召唤词> [说明]",
        "使用本群配置的召唤词联系管理员",
    ),
    CommandSpec(
        "关卡难度",
        "group",
        "member",
        "none",
        False,
        "prts_stage_difficulty",
        "关卡难度 <关卡代号或名称> [综合|普通|突袭]",
        "查询 PRTS 通关门槛、独立支持和代表解法",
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
        "查看 PRTS 独立样本支持的通关门槛排行",
    ),
    CommandSpec(
        "低配排行",
        "group",
        "member",
        "none",
        False,
        "prts_low_ranking",
        "低配排行 [综合|普通|突袭] [分类] [页码]",
        "查看 PRTS 正式关卡的最低已观察门槛排行",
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
        "MAA下载 [稳定|公测|内测] [平台]",
        "获取 MAA 最新版本的 GitHub 镜像下载链接；内测版需群管理员以上权限",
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
        "猜干员",
        "group",
        "member",
        "none",
        False,
        "operator_guess_start",
        "猜干员 [初级|困难|极难|噩梦|中级|立绘|困难立绘|极难立绘|噩梦立绘|技能]",
        "发起立绘或技能猜干员；普通成员能否发起由本群设置决定",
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
        "查看用于猜干员答题匹配的别名",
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
        "同时订阅一个或多个分类；填写全部可订阅所有分类；档位可多选或省略",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 取消订阅 <分类...|全部>",
        "同时取消一个或多个分类；填写全部可取消所有分类",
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
        "提醒管理 候选 [页码|#候选ID]｜发布|驳回 <候选ID>",
        "审核来源候选",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 新建 <模板> <时间> <全部|群> | <标题> | <内容>",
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
        "提醒管理 暂停|恢复|删除|同步源 <ID>",
        "管理截止事项状态",
    ),
    CommandSpec(
        "提醒管理",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 刷新 [全部|PRTS|官网]｜状态｜确认",
        "刷新来源或查看服务状态",
    ),
    CommandSpec(
        "请求管理",
        "global",
        "owner",
        "none",
        False,
        "request_manager",
        "请求管理 [好友|入群|待审|同意|拒绝 ...]",
        "管理好友请求与 Bot 入群邀请的处理和通知规则",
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
)

GROUP_SPECS = {spec.word: spec for spec in COMMAND_SPECS if spec.scope == "group"}
GLOBAL_SPECS = {spec.word: spec for spec in COMMAND_SPECS if spec.scope == "global"}
DIRECT_MANAGEMENT_SPECS = {
    spec.word: spec for spec in COMMAND_SPECS if spec.direct_management_entry
}
CANONICAL_WORDS = frozenset({spec.word for spec in COMMAND_SPECS} | {"确认"})

HELP_CATEGORIES: tuple[str, ...] = (
    "群管理",
    "内容管理",
    "黑名单管理",
    "群设置",
    "查询分析",
    "问答管理",
    "PRTS作业",
    "MAA下载",
    "猜干员游戏",
    "截止提醒",
    "全局管理",
    "系统",
)

HELP_CATEGORY_BY_WORD: dict[str, str] = {
    "<管理召唤词>": "群管理",
    "撤回": "群管理",
    "发言": "群管理",
    "禁言": "群管理",
    "踢": "群管理",
    "设管": "群管理",
    "撤管": "群管理",
    "警告": "群管理",
    "违规": "群管理",
    "撤警": "群管理",
    "清理": "群管理",
    "自动清理": "群管理",
    "违禁词": "内容管理",
    "白名单": "内容管理",
    "全局违禁词": "内容管理",
    "全局同步": "内容管理",
    "拉黑": "黑名单管理",
    "解黑": "黑名单管理",
    "黑名单": "黑名单管理",
    "清空黑名单": "黑名单管理",
    "锁群": "群设置",
    "解锁群": "群设置",
    "入群验证": "群设置",
    "申请头衔": "群设置",
    "头衔申请": "群设置",
    "欢迎": "群设置",
    "风控强度": "群设置",
    "全局锁群": "群设置",
    "全局解锁": "群设置",
    "全局欢迎": "群设置",
    "状态": "查询分析",
    "成员": "查询分析",
    "扫描": "查询分析",
    "分析": "查询分析",
    "导出": "查询分析",
    "设置": "查询分析",
    "审计": "查询分析",
    "全局统计": "查询分析",
    "全扫": "查询分析",
    "群组": "查询分析",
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
    "猜干员": "猜干员游戏",
    "猜干员成员开始": "猜干员游戏",
    "猜干员排行": "猜干员游戏",
    "猜干员积分": "猜干员游戏",
    "猜干员状态": "猜干员游戏",
    "猜干员别名": "猜干员游戏",
    "提醒": "截止提醒",
    "提醒管理": "截止提醒",
    "问答": "问答管理",
    "全局问答": "问答管理",
    "群别名": "全局管理",
    "管理分组": "全局管理",
    "超管": "全局管理",
    "屏蔽对象": "全局管理",
    "请求管理": "全局管理",
    "运行状态": "系统",
    "网站状态": "系统",
    "服务状态": "系统",
    "配置": "系统",
    "发言设置": "系统",
    "管理后台": "系统",
    "内测注册": "系统",
    "更新插件": "系统",
    "重启插件": "系统",
    "帮助": "系统",
}

HELP_PLUGIN_BY_WORD: dict[str, str] = {
    "<管理召唤词>": "call_admin",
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
    "猜干员": "operator_guess",
    "猜干员成员开始": "operator_guess",
    "猜干员排行": "operator_guess",
    "猜干员积分": "operator_guess",
    "猜干员状态": "operator_guess",
    "猜干员别名": "operator_guess",
    "提醒": "arknights_reminders",
    "提醒管理": "arknights_reminders",
}

HELP_DETAILS_BY_TOPIC: dict[str, tuple[str, ...]] = {
    "猜干员": (
        "",
        "游戏规则：",
        "- 开局后所有成员直接发送干员名答题，无需 @Bot。",
        "- 发送 提示 或 不知道 获取提示；普通提示使本题和整局结算倍率 -2%，终极提示 -10%。",
        "- 发送 下一题、放弃 或 跳过会揭晓答案，整局结算倍率 -5%。",
        "- 普通群成员能否发起游戏由本群管理设置；群管理可结束游戏和维护全局自定义别名。",
        "- 默认每局 30 题；完成至少 15 题才发放名次积分，已获得的答题积分始终计入赛季。",
        "- 困难立绘优先展示角色外缘的小视野，积分倍率为 2 倍。",
        "- 极难立绘将小视野切成 4×4 碎片并打乱，提示会恢复部分拼图并扩大视野，积分倍率为 3 倍。",
        "- 噩梦立绘在外缘裁剪上增加错色、勾线或保留大致颜色位置的无轮廓色带与色块，积分倍率为 4 倍；技能为 2 倍。",
        "- 同批答案只结算第一条有效正确答案；未知、重复答案和重复消息不消耗机会。",
    ),
    "问答管理": (
        "",
        "子命令说明：",
        "- 不带参数或“列表”：查看规则、ID、匹配模式和答案摘要。",
        "- “加”：进入会话式新增；也可用 => 在一条命令中直接新增。",
        "- “改”：替换问题、匹配模式和答案；“改问”或“改答”只修改对应部分。",
        "- “删”：按 ID 删除规则；“权限”：将本群问答设为全员、仅管理或关闭，默认全员可触发。",
        "- 会话新增时，后续答案消息无需再次 @Bot，可分开发送文字和图片并按顺序混排；发送“完成”保存、“取消”放弃。",
        "- 单群规则优先于分组全局规则；同一作用域按精确、正则、模糊顺序匹配。",
    ),
}
HELP_DETAILS_BY_TOPIC["猜干员游戏"] = HELP_DETAILS_BY_TOPIC["猜干员"]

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
        "配置 查看 [模块]",
        "配置 设置 <模块.键> <值>",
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
    )
    specs = [
        spec
        for spec in help_specs
        if role_allows(role, spec.minimum_role)
        and (private_chat or management_entry or spec.scope == "group")
    ]
    if not specs:
        return "没有匹配且当前角色可执行的规范命令。"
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
            count = len(
                {
                    (spec.scope, spec.word)
                for spec in unique.values()
                if HELP_CATEGORY_BY_WORD.get(spec.word, "其他") == category
                }
            )
            if count:
                categories.append(f"{category}（{count} 条）")
        if not categories:
            return "没有匹配且当前角色可执行的命令分类。"
        lines = ["可用分类："]
        lines.extend(f"{index}. {category}" for index, category in enumerate(categories, 1))
        hint = "帮助 <分类>" if private_chat else "@Bot 帮助 <分类>"
        lines.append(f"发送 {hint} 查看分类下的命令。")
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
        lines = [f"{topic}："]
        if topic == "问答管理":
            for spec in command_specs.values():
                lines.extend(
                    f"{command_prefix(spec)}{usage}"
                    for usage in HELP_USAGES_BY_WORD[spec.word]
                )
                lines.append(f"说明：{spec.description}")
            lines.extend(HELP_DETAILS_BY_TOPIC[topic])
            return "\n".join(lines)
        lines.extend(
            f"{command_prefix(spec)}{spec.word} — {spec.description}"
            for spec in command_specs.values()
        )
        hint = "帮助 <命令>" if private_chat else "@Bot 帮助 <命令>"
        lines.append(f"发送 {hint} 查看具体用法。")
        lines.extend(HELP_DETAILS_BY_TOPIC.get(topic, ()))
        return "\n".join(lines)

    if not word_specs:
        hint = "帮助" if private_chat else "@Bot 帮助"
        return f"没有找到分类或命令：{topic}；发送 {hint} 查看可用分类。"

    lines = [f"{topic}："]
    detailed_usages = HELP_USAGES_BY_WORD.get(topic)
    if detailed_usages:
        spec = word_specs[0]
        lines.extend(
            f"{command_prefix(spec)}{usage}"
            for usage in detailed_usages
        )
        descriptions = list(dict.fromkeys(spec.description for spec in word_specs))
        lines.extend(f"说明：{description}" for description in descriptions)
    else:
        for spec in word_specs:
            lines.append(command_line(spec))
            lines.append(f"说明：{spec.description}")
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
        raise InputError("别名须为 1–12 个无空白非纯数字字符，且不能与动作词冲突。")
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
