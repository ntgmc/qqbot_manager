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
    "owner": "主人",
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
    CommandSpec("撤回", "group", "admin", "flexible", False, "recall", "撤回 [QQ号|@成员] <数量>", "撤回回复消息或最近消息"),
    CommandSpec("禁言", "group", "admin", "member", False, "mute", "禁言 <QQ号|@成员> [分钟]", "禁言或解禁成员"),
    CommandSpec("踢", "group", "admin", "member", False, "kick", "踢 <QQ号|@成员>", "踢出成员"),
    CommandSpec("拉黑", "group", "super_admin", "qq", True, "blacklist_add", "拉黑 <QQ号|@成员> [原因]", "全局拉黑成员"),
    CommandSpec("设管", "group", "group_owner", "member", True, "set_admin", "设管 <QQ号|@成员>", "设置群管理员"),
    CommandSpec("撤管", "group", "group_owner", "member", True, "unset_admin", "撤管 <QQ号|@成员>", "撤销群管理员"),
    CommandSpec("申请头衔", "group", "member", "none", False, "title_request", "申请头衔 <头衔>", "向群主申请群头衔"),
    CommandSpec("警告", "group", "admin", "member", False, "warn", "警告 <QQ号|@成员> [原因]", "记录一次违规"),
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
    CommandSpec("状态", "group", "admin", "none", False, "status", "状态", "查看群状态"),
    CommandSpec("成员", "group", "admin", "none", False, "members", "成员 [未发言天数]", "查看成员活跃度"),
    CommandSpec("扫描", "group", "admin", "none", False, "scan", "扫描", "实时扫描本群"),
    CommandSpec("分析", "group", "admin", "none", False, "analysis", "分析 <时间范围>", "分析归档消息"),
    CommandSpec("导出", "group", "admin", "none", False, "export", "导出 <时间范围>", "导出归档消息"),
    CommandSpec("问答", "group", "admin", "none", False, "qa", "问答 [列表|加|改|改问|改答|删|权限 ...]", "管理本群问答"),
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
    CommandSpec("审计", "global", "super_admin", "none", False, "audit", "审计 [数量|操作编号]", "查看全局审计"),
    CommandSpec("帮助", "global", "admin", "none", False, "help", "帮助 [分类|命令]", "查看可用命令"),
)

# These commands are owned by other plugins. Keep them out of the manager
# parser while still exposing them through the shared help menu.
HELP_ONLY_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec(
        "关卡难度",
        "group",
        "member",
        "none",
        False,
        "prts_stage_difficulty",
        "关卡难度 <关卡代号或名称> [综合|普通|突袭]",
        "查询 PRTS 关卡难度",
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
        "查看 PRTS 典型难度排行",
    ),
    CommandSpec(
        "低配排行",
        "group",
        "member",
        "none",
        False,
        "prts_low_ranking",
        "低配排行 [综合|普通|突袭] [分类] [页码]",
        "查看 PRTS 可信低配排行",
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
        "猜干员",
        "group",
        "admin",
        "none",
        False,
        "operator_guess_start",
        "猜干员 [初级|困难|噩梦|中级|立绘|困难立绘|噩梦立绘|技能]",
        "发起普通、困难、噩梦立绘或技能猜干员；省略模式时由群内选择",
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
        "查看自己的当前赛季积分",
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
        "提醒 订阅 <分类> [7天 3天 1天 12小时 3小时 1小时]",
        "持续订阅同类事项；档位支持一个或多个，省略时使用默认档位",
    ),
    CommandSpec(
        "提醒",
        "group",
        "member",
        "none",
        False,
        "arknights_reminders",
        "提醒 取消订阅 <分类>",
        "取消分类订阅",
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
        "提醒",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 候选 [页码|ID]｜发布|驳回 <候选ID>",
        "审核来源候选",
    ),
    CommandSpec(
        "提醒",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 新建 <模板> <时间> <全部|群> | <标题> | <内容>",
        "新建截止事项",
    ),
    CommandSpec(
        "提醒",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 修改 <ID> <截止|标题|内容|分类|范围> <值>",
        "修改截止事项",
    ),
    CommandSpec(
        "提醒",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 暂停|恢复|删除|同步源 <ID>",
        "管理截止事项状态",
    ),
    CommandSpec(
        "提醒",
        "global",
        "super_admin",
        "none",
        False,
        "arknights_reminder_admin",
        "提醒管理 刷新 [全部|PRTS|官网]｜状态｜确认",
        "刷新来源或查看服务状态",
    ),
)

GROUP_SPECS = {spec.word: spec for spec in COMMAND_SPECS if spec.scope == "group"}
GLOBAL_SPECS = {spec.word: spec for spec in COMMAND_SPECS if spec.scope == "global"}
CANONICAL_WORDS = frozenset({spec.word for spec in COMMAND_SPECS} | {"确认"})

HELP_CATEGORIES: tuple[str, ...] = (
    "群管理",
    "内容管理",
    "黑名单管理",
    "群设置",
    "查询分析",
    "问答管理",
    "PRTS作业",
    "猜干员游戏",
    "截止提醒",
    "全局管理",
    "系统",
)

HELP_CATEGORY_BY_WORD: dict[str, str] = {
    "撤回": "群管理",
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
    "猜干员": "猜干员游戏",
    "猜干员排行": "猜干员游戏",
    "猜干员积分": "猜干员游戏",
    "猜干员状态": "猜干员游戏",
    "猜干员别名": "猜干员游戏",
    "提醒": "截止提醒",
    "问答": "问答管理",
    "全局问答": "问答管理",
    "群别名": "全局管理",
    "管理分组": "全局管理",
    "超管": "全局管理",
    "屏蔽对象": "全局管理",
    "帮助": "系统",
}

HELP_DETAILS_BY_TOPIC: dict[str, tuple[str, ...]] = {
    "猜干员": (
        "",
        "游戏规则：",
        "- 当前开放普通立绘、困难立绘、噩梦立绘和技能模式；像素立绘已禁用，语音和档案暂未开放。",
        "- 开局后所有成员直接发送干员名答题，无需 @Bot。",
        "- 发送 提示 或 不知道 获取提示；普通提示使本题和整局结算倍率 -2%，终极提示 -10%。",
        "- 发送 下一题、放弃 或 跳过会揭晓答案，整局结算倍率 -5%。",
        "- 发起和结束游戏需要管理及以上权限；默认等级为 管理 < 群主 < 超管 < 主人。",
        "- 默认每局 30 题；完成至少 15 题才发放名次积分，已获得的答题积分始终计入赛季。",
        "- 困难立绘优先展示角色外缘的小视野，积分倍率为 3 倍。",
        "- 噩梦立绘在外缘裁剪上增加伪彩错色、双色转色或黑白勾线，积分倍率为 4 倍；技能为 2 倍。",
        "- 同批答案只结算第一条有效正确答案；未知、重复答案和重复消息不消耗机会。",
        "- 每位干员可有多个别名；管理及以上权限可添加或删除全局自定义别名。",
    ),
}
HELP_DETAILS_BY_TOPIC["猜干员游戏"] = HELP_DETAILS_BY_TOPIC["猜干员"]

HELP_USAGES_BY_WORD: dict[str, tuple[str, ...]] = {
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
        return spec, arguments

    candidates = [
        candidate
        for word, candidate in specs.items()
        if candidate.usage != candidate.word
        and value.startswith(word)
        and value[len(word) :]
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
) -> str:
    help_specs = tuple(
        spec
        for spec in COMMAND_SPECS + HELP_ONLY_SPECS
        if spec.handler != "help"
    )
    specs = [
        spec
        for spec in help_specs
        if role_allows(role, spec.minimum_role)
        and (management_entry or spec.scope == "group")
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
    word_specs = [spec for spec in unique.values() if spec.word == topic]
    if category_specs:
        command_specs: dict[tuple[str, str], CommandSpec] = {}
        for spec in category_specs:
            command_specs.setdefault((spec.scope, spec.word), spec)
        lines = [f"{topic}："]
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
    else:
        lines.extend(command_line(spec) for spec in word_specs)
    descriptions = list(dict.fromkeys(spec.description for spec in word_specs))
    lines.extend(f"说明：{description}" for description in descriptions)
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
        raise InputError("缺少时间范围。", example="@Bot 分析 6时")
    zone = ZoneInfo(timezone_name)
    current = datetime.fromtimestamp(now or int(time.time()), zone)
    duration_match = re.fullmatch(r"(\d+)(?:时|h)", text, re.IGNORECASE)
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
            example="@Bot 分析 6时 或 @Bot 分析 2026-08-01 10:00 至 2026-08-01 12:00",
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
