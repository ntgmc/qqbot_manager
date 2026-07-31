from __future__ import annotations

import difflib
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from .utils import format_timestamp, parse_datetime


SESSION_TTL_SECONDS = 15 * 60
TIME_RANGE_PATTERN = re.compile(
    r"^(?P<start>.+?)\s+(?:至|到|~)\s+(?P<end>.+?)$"
)


class ManagementError(RuntimeError):
    """Base class for expected management-console failures."""

    status = "未完成"

    def __init__(
        self,
        message: str,
        *,
        next_steps: Sequence[str] = (),
        reference: str | None = None,
    ) -> None:
        super().__init__(message)
        self.next_steps = tuple(next_steps)
        self.reference = reference


class InputError(ManagementError):
    pass


class PermissionDenied(ManagementError):
    pass


class ConflictError(ManagementError):
    status = "需注意"


class DependencyUnavailable(ManagementError):
    status = "需注意"


@dataclass(frozen=True, slots=True)
class CommandSpec:
    action: str
    path: tuple[str, ...]
    roles: frozenset[str]
    summary: str
    usage: str
    handler: str
    aliases: tuple[tuple[str, ...], ...] = ()
    dangerous: bool = False

    @property
    def display_path(self) -> str:
        return " ".join(("管理", *self.path)).strip()


@dataclass(frozen=True, slots=True)
class CommandIntent:
    action: str
    arguments: str
    raw: str
    matched_path: tuple[str, ...]


@dataclass(slots=True)
class ManagementSession:
    bot_id: str
    management_group_id: int
    actor_id: int
    selected_group_id: int | None = None
    menu: str = "global"
    draft: dict[str, Any] = field(default_factory=dict)
    last_active: float = field(default_factory=time.monotonic)

    def touch(self, now: float | None = None) -> None:
        self.last_active = time.monotonic() if now is None else now

    def reset_view(self) -> None:
        self.menu = "group" if self.selected_group_id is not None else "global"
        self.draft.clear()
        self.touch()


class SessionStore:
    def __init__(self, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._sessions: dict[tuple[str, int, int], ManagementSession] = {}

    def _prune_expired(self, current: float) -> None:
        expired_keys = [
            key
            for key, session in self._sessions.items()
            if current - session.last_active >= self.ttl_seconds
        ]
        for key in expired_keys:
            self._sessions.pop(key, None)

    @staticmethod
    def key(
        bot_id: str | int,
        management_group_id: int,
        actor_id: int,
    ) -> tuple[str, int, int]:
        return str(bot_id), management_group_id, actor_id

    def get(
        self,
        bot_id: str | int,
        management_group_id: int,
        actor_id: int,
        *,
        now: float | None = None,
        touch: bool = True,
    ) -> ManagementSession | None:
        current = time.monotonic() if now is None else now
        self._prune_expired(current)
        key = self.key(bot_id, management_group_id, actor_id)
        session = self._sessions.get(key)
        if session is None:
            return None
        if touch:
            session.touch(current)
        return session

    def get_or_create(
        self,
        bot_id: str | int,
        management_group_id: int,
        actor_id: int,
        *,
        now: float | None = None,
    ) -> ManagementSession:
        session = self.get(
            bot_id,
            management_group_id,
            actor_id,
            now=now,
        )
        if session is not None:
            return session
        current = time.monotonic() if now is None else now
        session = ManagementSession(
            bot_id=str(bot_id),
            management_group_id=management_group_id,
            actor_id=actor_id,
            last_active=current,
        )
        self._sessions[self.key(bot_id, management_group_id, actor_id)] = session
        return session

    def end(
        self,
        bot_id: str | int,
        management_group_id: int,
        actor_id: int,
    ) -> bool:
        key = self.key(bot_id, management_group_id, actor_id)
        return self._sessions.pop(key, None) is not None

    def clear(self) -> None:
        self._sessions.clear()


@dataclass(frozen=True, slots=True)
class MessageView:
    module: str
    status: str
    summary: str
    target: str | None = None
    facts: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()
    reference: str | None = None
    body: str = ""

    def render(self) -> str:
        lines = [f"【{self.module} · {self.status}】", f"结论：{self.summary}"]
        lines.append(f"目标：{self.target or '未选择目标群'}")
        for label, value in self.facts:
            lines.append(f"{label}：{value}")
        if self.warnings:
            lines.append("\n注意：")
            lines.extend(f"- {warning}" for warning in self.warnings)
        if self.body:
            lines.extend(("", self.body.strip()))
        if self.next_steps:
            lines.append("\n下一步：")
            lines.extend(f"- {step}" for step in self.next_steps)
        if self.reference:
            lines.append(f"\n参考编号：{self.reference}")
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ParsedTimeRange:
    start_time: int
    end_time: int
    label: str


COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("home", (), frozenset({"owner", "admin"}), "打开管理台", "@Bot 管理", "home"),
    CommandSpec("status", ("状态",), frozenset({"owner", "admin"}), "查看全局状态", "@Bot 管理 状态", "status"),
    CommandSpec("todos", ("待办",), frozenset({"owner", "admin"}), "查看跨群待办", "@Bot 管理 待办", "todos"),
    CommandSpec("select_group", ("群",), frozenset({"owner", "admin"}), "选择目标群", "@Bot 管理 群 <编号|群号|唯一群名>", "select_group"),
    CommandSpec("incidents", ("事件",), frozenset({"owner", "admin"}), "查看事件列表", "@Bot 管理 事件 [未处理|全部] [数量]", "incidents"),
    CommandSpec("incident_show", ("事件", "查看"), frozenset({"owner", "admin"}), "查看事件详情", "@Bot 管理 事件 查看 <事件ID>", "incident_show"),
    CommandSpec("incident_ack", ("事件", "接手"), frozenset({"owner", "admin"}), "接手事件", "@Bot 管理 事件 接手 <事件ID> [备注]", "incident_transition"),
    CommandSpec("incident_resolve", ("事件", "解决"), frozenset({"owner", "admin"}), "解决事件", "@Bot 管理 事件 解决 <事件ID> [备注]", "incident_transition"),
    CommandSpec("incident_false_positive", ("事件", "误报"), frozenset({"owner", "admin"}), "标记误报", "@Bot 管理 事件 误报 <事件ID> [原因]", "incident_transition"),
    CommandSpec("incident_reopen", ("事件", "重开"), frozenset({"owner", "admin"}), "重新打开事件", "@Bot 管理 事件 重开 <事件ID> <原因>", "incident_transition"),
    CommandSpec("members", ("成员",), frozenset({"owner", "admin"}), "查看成员统计", "@Bot 管理 成员 [未发言天数]", "members"),
    CommandSpec("scan", ("扫描",), frozenset({"owner", "admin"}), "扫描成员信息", "@Bot 管理 扫描 [当前|全部]", "scan"),
    CommandSpec("cleanup_preview", ("清理", "预览"), frozenset({"owner", "admin"}), "预览清理候选", "@Bot 管理 清理 预览 [未发言天数] [最高等级]", "cleanup_preview"),
    CommandSpec("cleanup_request", ("清理", "发起"), frozenset({"owner", "admin"}), "发起清理审批", "@Bot 管理 清理 发起 [未发言天数] [最高等级]", "cleanup_request"),
    CommandSpec("cleanup_confirm", ("清理", "确认"), frozenset({"owner"}), "主人确认清理", "@Bot 管理 清理 确认 <群号>", "cleanup_confirm", dangerous=True),
    CommandSpec("approvals", ("审批",), frozenset({"owner", "admin"}), "查看清理审批", "@Bot 管理 审批", "approvals"),
    CommandSpec("approval_show", ("审批", "查看"), frozenset({"owner", "admin"}), "查看审批详情", "@Bot 管理 审批 查看 <请求ID>", "approval_show"),
    CommandSpec("approval_approve", ("审批", "同意"), frozenset({"owner", "admin"}), "批准并执行清理", "@Bot 管理 审批 同意 <请求ID>", "approval_review", dangerous=True),
    CommandSpec("approval_reject", ("审批", "拒绝"), frozenset({"owner", "admin"}), "拒绝清理审批", "@Bot 管理 审批 拒绝 <请求ID> [原因]", "approval_review"),
    CommandSpec("analysis", ("分析",), frozenset({"owner", "admin"}), "分析消息", "@Bot 管理 分析 <时间范围>", "analysis"),
    CommandSpec("export", ("导出",), frozenset({"owner", "admin"}), "导出消息 CSV", "@Bot 管理 导出 <时间范围>", "export"),
    CommandSpec("settings", ("设置", "查看"), frozenset({"owner", "admin"}), "查看群设置", "@Bot 管理 设置 查看", "settings", aliases=(("设置",),)),
    CommandSpec("capacity_setting", ("设置", "容量"), frozenset({"owner", "admin"}), "设置容量阈值", "@Bot 管理 设置 容量 <人数阈值>", "capacity_setting"),
    CommandSpec("entry_setting", ("设置", "入口群"), frozenset({"owner", "admin"}), "设置当前群为入口群", "@Bot 管理 设置 入口群 当前", "entry_setting"),
    CommandSpec("approval_setting", ("设置", "审批"), frozenset({"owner"}), "设置双人审批", "@Bot 管理 设置 审批 <开启|关闭>", "approval_setting"),
    CommandSpec("auto_cleanup_setting", ("设置", "自动清理"), frozenset({"owner"}), "设置自动清理", "@Bot 管理 设置 自动清理 <开启 天数 等级|关闭>", "auto_cleanup_setting", dangerous=True),
    CommandSpec("switch_advice", ("换群建议",), frozenset({"owner", "admin"}), "获取入口换群建议", "@Bot 管理 换群建议", "switch_advice"),
    CommandSpec("audit", ("审计",), frozenset({"owner", "admin"}), "查看审计日志", "@Bot 管理 审计 [数量]", "audit"),
    CommandSpec("help", ("帮助",), frozenset({"owner", "admin"}), "查看帮助", "@Bot 管理 帮助 [主题]", "help"),
    CommandSpec("exit", ("退出",), frozenset({"owner", "admin"}), "退出管理台", "@Bot 管理 退出", "exit"),
)


LEGACY_COMMANDS: dict[str, str] = {
    "帮助": "@Bot 管理 帮助",
    "状态": "@Bot 管理 状态",
    "权限状态": "@Bot 管理 状态",
    "分析": "先选择群，再发送“@Bot 管理 分析 <时间范围>”",
    "导出": "先选择群，再发送“@Bot 管理 导出 <时间范围>”",
    "事件列表": "@Bot 管理 事件",
    "群统计": "@Bot 管理 成员 [未发言天数]",
    "清理模拟": "@Bot 管理 清理 预览 [未发言天数] [最高等级]",
    "清理执行": "@Bot 管理 清理 发起 [未发言天数] [最高等级]",
    "清理审批查看": "@Bot 管理 审批",
    "清理同意": "@Bot 管理 审批 同意 <请求ID>",
    "清理拒绝": "@Bot 管理 审批 拒绝 <请求ID> [原因]",
    "清理审批设置": "@Bot 管理 设置 审批 <开启|关闭>",
    "自动清理设置": "@Bot 管理 设置 自动清理 <开启 天数 等级|关闭>",
    "自动清理查看": "@Bot 管理 设置 查看",
    "扫描成员": "@Bot 管理 扫描 [当前|全部]",
    "告警设置": "@Bot 管理 设置 容量 <人数阈值>",
    "告警查看": "@Bot 管理 设置 查看",
    "入口群设置": "选择目标群后发送“@Bot 管理 设置 入口群 当前”",
    "换群建议": "@Bot 管理 换群建议",
}


def normalize_command_text(text: str) -> str:
    value = text.strip().lstrip("，,。.!！?？:： ")
    return re.sub(r"^管理(?:\s|[，,:：、])+", "管理 ", value)


def parse_management_command(text: str) -> CommandIntent | None:
    value = normalize_command_text(text)
    if value == "管理":
        return CommandIntent("home", "", text, ())
    if not value.startswith("管理 "):
        return None

    remainder = value[len("管理 ") :].strip()
    tokens = remainder.split()
    candidates: list[tuple[tuple[str, ...], CommandSpec]] = []
    for spec in COMMAND_SPECS:
        if spec.path:
            candidates.append((spec.path, spec))
        candidates.extend((alias, spec) for alias in spec.aliases)
    candidates.sort(key=lambda item: len(item[0]), reverse=True)

    for path, spec in candidates:
        if tuple(tokens[: len(path)]) != path:
            continue
        arguments = " ".join(tokens[len(path) :])
        return CommandIntent(spec.action, arguments, text, path)
    return CommandIntent("unknown", remainder, text, ())


def legacy_migration_hint(text: str) -> tuple[str, str] | None:
    value = normalize_command_text(text)
    parts = value.split()
    first = parts[0] if parts else ""
    replacement = LEGACY_COMMANDS.get(first)
    if replacement is None:
        return None
    arguments = parts[1:]

    def select_then(command: str, command_arguments: Sequence[str] = ()) -> str:
        if not arguments or not arguments[0].isdigit():
            return replacement
        suffix = f" {' '.join(command_arguments)}" if command_arguments else ""
        return (
            f"先发送“@Bot 管理 群 {arguments[0]}”，"
            f"再发送“@Bot 管理 {command}{suffix}”"
        )

    if first in {"分析", "导出"}:
        replacement = select_then(first, arguments[1:])
    elif first == "事件列表":
        event_arguments = ("全部", *arguments[1:])
        replacement = select_then("事件", event_arguments)
    elif first == "群统计":
        replacement = select_then("成员", arguments[1:])
    elif first in {"清理模拟", "清理执行"}:
        cleanup_action = "清理 预览" if first == "清理模拟" else "清理 发起"
        cleanup_arguments = tuple(
            argument for argument in arguments[1:] if argument != "确认"
        )
        replacement = select_then(cleanup_action, cleanup_arguments)
    elif first == "清理同意" and arguments:
        replacement = f"@Bot 管理 审批 同意 {arguments[0]}"
    elif first == "清理拒绝" and arguments:
        replacement = f"@Bot 管理 审批 拒绝 {' '.join(arguments)}"
    elif first == "清理审批设置":
        replacement = select_then("设置 审批", arguments[1:])
    elif first == "自动清理设置":
        replacement = select_then("设置 自动清理", arguments[1:])
    elif first == "扫描成员":
        replacement = (
            "@Bot 管理 扫描 全部"
            if arguments == ["全部"]
            else select_then("扫描 当前")
        )
    elif first == "告警设置":
        replacement = select_then("设置 容量", arguments[1:])
    elif first == "入口群设置":
        replacement = select_then("设置 入口群 当前")
    return first, replacement


def get_command_spec(action: str) -> CommandSpec | None:
    return next((spec for spec in COMMAND_SPECS if spec.action == action), None)


def suggest_commands(value: str, *, limit: int = 3) -> list[str]:
    query = normalize_command_text(value).removeprefix("管理").strip()
    if not query:
        return []
    scored: list[tuple[float, str]] = []
    for spec in COMMAND_SPECS:
        if not spec.path:
            continue
        candidate = " ".join(spec.path)
        score = difflib.SequenceMatcher(None, query, candidate).ratio()
        if score >= 0.58:
            scored.append((score, spec.usage))
    scored.sort(key=lambda item: (-item[0], item[1]))
    result: list[str] = []
    for _, usage in scored:
        if usage not in result:
            result.append(usage)
        if len(result) >= limit:
            break
    return result


def build_help_text(role: str, topic: str = "") -> str:
    normalized_topic = topic.strip()
    visible = [spec for spec in COMMAND_SPECS if role in spec.roles and spec.path]
    if normalized_topic:
        visible = [
            spec
            for spec in visible
            if normalized_topic in spec.path
            or normalized_topic in spec.summary
            or normalized_topic in spec.action
        ]
        if not visible:
            raise InputError(
                f"没有名为“{normalized_topic}”的帮助主题。",
                next_steps=("@Bot 管理 帮助",),
            )

    lines = [
        "【管理帮助 · 完成】",
        "结论：以下命令均来自当前命令注册表，只需记住 @Bot 管理。",
        "目标：全部受管群",
        "",
    ]
    for spec in visible:
        owner_mark = "（主人）" if spec.roles == frozenset({"owner"}) else ""
        lines.append(f"- {spec.usage}：{spec.summary}{owner_mark}")
    lines.extend(
        (
            "",
            "时间范围：最近1小时、最近6小时、最近24小时、今天、昨天，或精确起止时间。",
            "",
            "下一步：",
            "- 发送 @Bot 管理 进入管理台",
        )
    )
    return "\n".join(lines)


def parse_time_range(
    value: str,
    timezone: str,
    *,
    now: int | None = None,
) -> ParsedTimeRange:
    text = value.strip()
    if not text:
        raise InputError(
            "缺少时间范围。",
            next_steps=("例如：@Bot 管理 分析 最近1小时",),
        )

    current = int(time.time()) if now is None else now
    zone = ZoneInfo(timezone)
    now_dt = datetime.fromtimestamp(current, tz=zone)
    relative_seconds = {
        "最近1小时": 3_600,
        "最近6小时": 6 * 3_600,
        "最近24小时": 24 * 3_600,
    }
    if text in relative_seconds:
        start = current - relative_seconds[text]
        return ParsedTimeRange(start, current, text)

    if text == "今天":
        start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        return ParsedTimeRange(int(start_dt.timestamp()), current, "今天 00:00 至现在")
    if text == "昨天":
        today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt = today - timedelta(days=1)
        return ParsedTimeRange(
            int(start_dt.timestamp()),
            int(today.timestamp()),
            f"{start_dt:%Y-%m-%d} 全天",
        )

    match = TIME_RANGE_PATTERN.fullmatch(text)
    if match is None:
        raise InputError(
            "时间范围无法识别。支持最近1小时、最近6小时、最近24小时、今天、昨天或精确起止时间。",
            next_steps=(
                "例如：@Bot 管理 分析 最近6小时",
                "例如：@Bot 管理 分析 2026-07-30 12:00 至 2026-07-30 13:00",
            ),
        )
    try:
        start = parse_datetime(match.group("start"), timezone)
        end = parse_datetime(match.group("end"), timezone)
    except ValueError as error:
        raise InputError(str(error)) from error
    if start >= end:
        raise InputError("结束时间必须晚于开始时间。")
    return ParsedTimeRange(
        start,
        end,
        f"{format_timestamp(start, timezone)} 至 {format_timestamp(end, timezone)}",
    )


def split_management_text(text: str, limit: int = 3_500) -> list[str]:
    if len(text) <= limit:
        return [text]
    lines = text.splitlines()
    header = lines[0] if lines else "【管理消息】"
    payload = "\n".join(lines[1:])
    next_marker = "\n下一步："
    if next_marker in payload:
        main_payload, next_payload = payload.rsplit(next_marker, 1)
        tail = f"下一步：{next_payload}"
    elif payload.startswith("下一步："):
        main_payload = ""
        tail = payload
    else:
        main_payload = payload
        tail = ""
    body_lines = main_payload.splitlines()
    body_limit = max(limit - len(header) - 16, 40)
    chunks: list[str] = []
    current: list[str] = []
    current_length = 0

    for line in body_lines:
        pieces = [line[index : index + body_limit] for index in range(0, len(line), body_limit)] or [""]
        for piece in pieces:
            addition = len(piece) + 1
            if current and current_length + addition > body_limit:
                chunks.append("\n".join(current).strip())
                current = []
                current_length = 0
            current.append(piece)
            current_length += addition
    if current:
        chunks.append("\n".join(current).strip())
    if tail:
        if chunks and len(chunks[-1]) + len(tail) + 1 <= body_limit:
            chunks[-1] = f"{chunks[-1]}\n{tail}"
        else:
            chunks.append(tail)

    total = len(chunks)
    return [f"{header}（{index}/{total}）\n{chunk}" for index, chunk in enumerate(chunks, 1)]


def new_operation_id() -> str:
    return secrets.token_hex(3)


def role_label(role: str | None) -> str:
    if role == "owner":
        return "主人（最高权限）"
    if role == "admin":
        return "Bot 管理员"
    return "无管理权限"


def format_group_target(group: Any) -> str:
    return f"{group.group_name}（{int(group.group_id)}）"


def join_ints(values: Iterable[int]) -> str:
    return "、".join(str(value) for value in values)
