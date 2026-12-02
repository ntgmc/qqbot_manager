from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from nonebot import logger, on_message
from nonebot.adapters.milky import Bot, Message
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    GroupMessageEvent,
    MessageEvent,
)
from nonebot.rule import Rule
from nonebot.typing import T_State

from plugins.bot_core.database import plugin_config as manager_config
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import build_group_user_reply, parse_datetime

from .models import CATEGORIES, DEFAULT_LEAD_SECONDS, LEAD_LABELS, LEAD_PRESETS
from .runtime import get_service, plugin_config
from .today import TodayOverview, build_today_overview
from .today_renderer import render_today_message


COMMANDS = ("提醒管理", "提醒")
COMPACT_ARGUMENT_PREFIXES = {
    "提醒管理": (
        "暂停拉取",
        "继续拉取",
        "候选",
        "发布",
        "驳回",
        "新建",
        "修改",
        "暂停",
        "恢复",
        "删除",
        "同步源",
        "刷新",
        "状态",
        "确认",
        "帮助",
    ),
    "提醒": (
        "列表",
        "分类",
        "订阅事项",
        "订阅分类",
        "取消订阅",
        "取消分类",
        "订阅",
        "忽略",
        "恢复",
        "我的",
        "帮助",
    ),
}
PAGE_SIZE = 10
CONFIRM_TTL_SECONDS = 120


@dataclass(slots=True)
class PendingAdminAction:
    action: str
    data: tuple[Any, ...]
    created_at: float


pending_actions: dict[tuple[int, int, int], PendingAdminAction] = {}


def _segment_user_id(segment: object) -> int | None:
    data = segment.get("data") if isinstance(segment, dict) else getattr(segment, "data", None)
    if not isinstance(data, dict):
        return None
    for key in ("user_id", "qq", "id"):
        try:
            if data.get(key) is not None:
                return int(data[key])
        except (TypeError, ValueError):
            continue
    return None


def _mentions_bot(bot: Bot, event: GroupMessageEvent) -> bool:
    bot_id = int(bot.self_id)
    for attribute in ("original_message", "message"):
        for segment in getattr(event, attribute, ()) or ():
            segment_type = (
                segment.get("type")
                if isinstance(segment, dict)
                else getattr(segment, "type", None)
            )
            if segment_type == "mention" and _segment_user_id(segment) == bot_id:
                return True
    reply = getattr(event, "reply", None)
    if reply is not None:
        sender_id = reply.get("sender_id") if isinstance(reply, dict) else getattr(reply, "sender_id", None)
        try:
            if int(sender_id) == bot_id:
                return True
        except (TypeError, ValueError):
            pass
    return bool(getattr(event, "to_me", False))


def _recognized_command(text: str) -> str | None:
    normalized = re.sub(r"\s+", " ", text).strip()
    if normalized == "今日方舟":
        return normalized
    for command in COMMANDS:
        if normalized == command or normalized.startswith(f"{command} "):
            return normalized
        remainder = normalized[len(command) :] if normalized.startswith(command) else ""
        prefix = next(
            (
                candidate
                for candidate in COMPACT_ARGUMENT_PREFIXES[command]
                if remainder.startswith(candidate)
            ),
            None,
        )
        if prefix is None:
            continue
        if prefix in {"暂停拉取", "继续拉取"}:
            suffix = remainder[len(prefix) :]
            if suffix and (
                not suffix.startswith(" ")
                or suffix.strip() not in {"PRTS", "prts", "官网", "全部"}
            ):
                return None
        if command == "提醒" and prefix in {"订阅", "取消订阅"}:
            compact_value = remainder[len(prefix) :]
            if compact_value and not compact_value.startswith(
                (" ", "全部", *CATEGORIES)
            ):
                continue
        return normalized
    return None


async def _is_super_admin(actor_id: int) -> bool:
    return actor_id == int(manager_config.owner_user_id) or actor_id in (
        await permissions.effective_super_admin_ids()
    )


async def reminder_command_rule(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> bool:
    if not isinstance(event, (GroupMessageEvent, FriendMessageEvent)):
        return False
    if not await response_blocks.allows_response(bot, event):
        return False
    command = _recognized_command(event.get_plaintext())
    if command is None or not plugin_settings.group_ids("arknights_reminders"):
        return False
    actor_id = int(event.get_user_id())
    if isinstance(event, FriendMessageEvent):
        if not command.startswith("提醒管理") or not await _is_super_admin(actor_id):
            return False
    else:
        group_id = int(event.data.peer_id)
        if not _mentions_bot(bot, event):
            return False
        if command.startswith("提醒管理"):
            if group_id != int(manager_config.management_group_id):
                return False
        elif not plugin_settings.is_enabled("arknights_reminders", group_id):
            return False
    state["arknights_reminder_command"] = command
    return True


reminder_commands = on_message(
    rule=Rule(reminder_command_rule),
    priority=7,
    block=True,
)


async def _finish(bot: Bot, event: MessageEvent, message: str | Message) -> None:
    if isinstance(event, GroupMessageEvent):
        await reminder_commands.finish(
            build_group_user_reply(int(event.get_user_id()), message)
        )
    await reminder_commands.finish(message)


def _parse_event_id(value: str) -> int:
    normalized = value.strip().lstrip("#")
    if not normalized.isdecimal() or int(normalized) <= 0:
        raise ValueError("事项 ID 必须是正整数，例如 #12")
    return int(normalized)


def _parse_page(value: str) -> int:
    if not value:
        return 1
    if not value.isdecimal() or int(value) < 1:
        raise ValueError("页码必须是正整数")
    return int(value)


def _parse_leads(values: list[str]) -> tuple[int, ...]:
    if not values:
        return DEFAULT_LEAD_SECONDS
    unknown = [value for value in values if value not in LEAD_PRESETS]
    if unknown:
        raise ValueError(
            "未知提醒档位："
            + "、".join(unknown)
            + "；可用："
            + "、".join(LEAD_PRESETS)
        )
    return tuple(sorted({LEAD_PRESETS[value] for value in values}, reverse=True))


def _parse_categories(values: list[str]) -> tuple[str, ...]:
    if not values:
        raise ValueError("至少指定一个分类，或使用“全部”。")
    if "全部" in values:
        if len(values) != 1:
            raise ValueError("“全部”不能与具体分类同时使用")
        return tuple(CATEGORIES)
    unknown = [value for value in values if value not in CATEGORIES]
    if unknown:
        raise ValueError("未知事项分类：" + "、".join(unknown))
    return tuple(dict.fromkeys(values))


def _operation_arguments(value: str, operation: str) -> str | None:
    if value == operation:
        return ""
    if value.startswith(f"{operation} "):
        return value[len(operation) :].strip()
    compact = value[len(operation) :] if value.startswith(operation) else ""
    if compact.startswith(("全部", *CATEGORIES)):
        return compact
    return None


def _format_category_selection(categories: tuple[str, ...]) -> str:
    if len(categories) == 1:
        return f"分类“{categories[0]}”"
    if categories == tuple(CATEGORIES):
        return f"全部 {len(categories)} 个分类"
    return f"{len(categories)} 个分类（{'、'.join(categories)}）"


def _format_leads(values: list[int] | tuple[int, ...]) -> str:
    return "/".join(LEAD_LABELS.get(int(value), str(value)) for value in values)


def _format_deadline(value: int) -> str:
    return datetime.fromtimestamp(value, ZoneInfo(plugin_config.timezone)).strftime(
        "%Y-%m-%d %H:%M"
    )


async def _handle_member_command(
    bot: Bot, event: GroupMessageEvent, command: str
) -> str | TodayOverview:
    service = get_service()
    if service is None:
        return "提醒服务仍在启动。稍后再试。"
    group_id = int(event.data.peer_id)
    user_id = int(event.get_user_id())
    if command == "今日方舟":
        now = int(time.time())
        events = await service.database.list_events(
            group_id=group_id, now=now, limit=None
        )
        return build_today_overview(
            events,
            now=now,
            timezone_name=plugin_config.timezone,
            enabled_plugins={
                plugin
                for plugin in ("prts_difficulty", "maa_download")
                if plugin_settings.is_enabled(plugin, group_id)
            },
        )
    arguments = command[len("提醒") :].strip()
    if not arguments or arguments == "帮助":
        return "发送“帮助 提醒”查看提醒命令。"
    if arguments == "分类":
        return "可订阅分类：\n" + "\n".join(
            f"{index}. {category}" for index, category in enumerate(CATEGORIES, 1)
        )
    if arguments.startswith("列表"):
        parts = arguments.split()[1:]
        category: str | None = None
        page = 1
        if parts and parts[0] in CATEGORIES:
            category = parts.pop(0)
        if parts:
            page = _parse_page(parts.pop(0))
        if parts:
            raise ValueError("格式：提醒 列表 [分类] [页码]")
        events = await service.database.list_events(
            group_id=group_id,
            now=int(time.time()),
            category=category,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
        )
        if not events:
            return "没有符合条件的未截止事项。"
        lines = [f"📅 【截止事项｜第 {page} 页】"]
        for item in events:
            lines.append(
                f"#{item.id}｜{item.category}｜{item.title}\n"
                f"截止：{_format_deadline(item.deadline_at)}"
            )
        lines.append("发送“提醒 订阅 <分类...|全部> [档位...]”持续订阅同类事项。")
        return "\n".join(lines)
    if arguments == "订阅事项" or arguments.startswith("订阅事项 "):
        return "请按分类订阅，例如“提醒 订阅 寻访 3天 1天”。用“提醒 我的”查看订阅。"
    subscribe_arguments = _operation_arguments(arguments, "订阅")
    if subscribe_arguments is not None:
        parts = subscribe_arguments.split()
        unknown = [
            value
            for value in parts
            if value != "全部"
            and value not in CATEGORIES
            and value not in LEAD_PRESETS
        ]
        if unknown:
            raise ValueError("未知分类或提醒档位：" + "、".join(unknown))
        categories = _parse_categories(
            [value for value in parts if value == "全部" or value in CATEGORIES]
        )
        leads = _parse_leads([value for value in parts if value in LEAD_PRESETS])
        for category in categories:
            await service.subscribe_category(group_id, user_id, category, leads)
        return (
            f"已订阅{_format_category_selection(categories)}："
            f"{_format_leads(leads)}。提醒按大致提前时间安排，避开 22:00–09:00。"
        )
    unsubscribe_arguments = _operation_arguments(arguments, "取消订阅")
    if unsubscribe_arguments is not None:
        categories = _parse_categories(unsubscribe_arguments.split())
        removed: list[str] = []
        for category in categories:
            if await service.unsubscribe_category(group_id, user_id, category):
                removed.append(category)
        if len(categories) == 1:
            return "已取消分类订阅。" if removed else "你还没有订阅该分类。"
        if not removed:
            return "你还没有订阅这些分类。"
        if len(removed) == len(categories):
            return f"已取消{_format_category_selection(categories)}订阅。"
        return (
            f"已取消 {len(removed)} 个分类订阅；"
            f"另有 {len(categories) - len(removed)} 个分类原本未订阅。"
        )
    if arguments == "订阅分类" or arguments.startswith("订阅分类 "):
        return "订阅请用“提醒 订阅 <分类...|全部> [提前时间...]”。"
    if arguments == "取消分类" or arguments.startswith("取消分类 "):
        return "取消订阅请用“提醒 取消订阅 <分类...|全部>”。"
    if arguments == "忽略" or arguments.startswith("忽略 "):
        return "停止某类提醒请用“提醒 取消订阅 <分类...|全部>”。"
    if arguments == "恢复" or arguments.startswith("恢复 "):
        return "恢复某类提醒请用“提醒 订阅 <分类...|全部> [提前时间...]”。"
    if arguments == "我的":
        categories = await service.database.list_user_subscriptions(
            group_id, user_id
        )
        if not categories:
            return "当前没有提醒订阅。"
        lines = ["🔔 【我的提醒】", "提醒按大致提前时间安排，避开 22:00–09:00。"]
        for row in categories:
            leads = json.loads(str(row["lead_times_json"]))
            lines.append(f"分类｜{row['category']}｜{_format_leads(leads)}")
        return "\n".join(lines)
    raise ValueError("没有识别到提醒命令。发送“帮助 提醒”查看用法。")


def _scope_id(event: MessageEvent) -> int:
    peer_id = int(event.data.peer_id)
    return -peer_id if isinstance(event, FriendMessageEvent) else peer_id


async def _resolve_scope(value: str) -> int | None:
    if value == "全部":
        return None
    if value.isdecimal():
        group_id = int(value)
    else:
        group_id = (await permissions.alias_map()).get(value, 0)
    if not plugin_settings.is_enabled("arknights_reminders", group_id):
        raise ValueError("范围请填“全部”、已启用的群号或有效群别名")
    return group_id


async def _execute_pending(actor_id: int, pending: PendingAdminAction) -> str:
    service = get_service()
    if service is None:
        return "提醒服务仍在启动。稍后再试。"
    if pending.action == "delete":
        event_id = int(pending.data[0])
        return "已删除事项。" if await service.delete_event(actor_id=actor_id, event_id=event_id) else "事项不存在。"
    if pending.action == "deadline":
        event_id, deadline_at = map(int, pending.data)
        event_item = await service.modify_event(
            actor_id=actor_id,
            event_id=event_id,
            field="deadline_at",
            value=deadline_at,
        )
        return f"已将 #{event_item.id} 截止时间改为 {_format_deadline(event_item.deadline_at)}。"
    raise ValueError("未知待确认操作")


async def _handle_admin_command(
    bot: Bot, event: MessageEvent, command: str
) -> str:
    actor_id = int(event.get_user_id())
    if not await _is_super_admin(actor_id):
        return "此命令需要超管及以上权限。"
    service = get_service()
    if service is None:
        return "提醒服务仍在启动。稍后再试。"
    arguments = command[len("提醒管理") :].strip()
    key = (int(bot.self_id), _scope_id(event), actor_id)
    if arguments == "确认":
        pending = pending_actions.pop(key, None)
        if pending is None or time.monotonic() - pending.created_at >= CONFIRM_TTL_SECONDS:
            return "没有可确认的操作，或确认已超过 120 秒。"
        if not await _is_super_admin(actor_id):
            return "权限已变化，操作未执行。"
        return await _execute_pending(actor_id, pending)
    pending_actions.pop(key, None)
    if not arguments or arguments == "帮助":
        return "发送“帮助 提醒”查看提醒管理命令。"
    for operation, paused in (("暂停拉取", True), ("继续拉取", False)):
        if arguments == operation or arguments.startswith(operation + " "):
            if actor_id != int(manager_config.owner_user_id):
                return "只有 Bot 所有者可以设置来源的定时拉取。"
            source = arguments[len(operation) :].strip() or "全部"
            if source.casefold() == "prts":
                source = "PRTS"
            if source not in {"全部", "PRTS", "官网"}:
                raise ValueError("拉取来源只能是全部、PRTS 或官网")
            await service.set_refresh_paused(source, paused)
            return f"已{'暂停' if paused else '继续'}{source}来源的定时拉取。"
    if arguments.startswith("候选"):
        prefix = "" if isinstance(event, FriendMessageEvent) else "@Bot "
        value = arguments[len("候选") :].strip()
        if value.startswith("#"):
            candidate = await service.database.get_candidate(_parse_event_id(value))
            if candidate is None:
                return "候选不存在。"
            payload = json.loads(str(candidate["payload_json"]))
            observation = payload.get("observation", {})
            return (
                f"📝 【候选 #{candidate['id']}】{candidate['reason']}\n"
                f"{observation.get('category', '')}｜{observation.get('title', '')}\n"
                f"截止：{_format_deadline(int(observation.get('deadline_at', 0)))}\n"
                f"原文：{observation.get('excerpt', '')}\n"
                f"{prefix}提醒管理 发布 {candidate['id']} | {prefix}提醒管理 驳回 {candidate['id']}"
            )
        page = _parse_page(value)
        rows = await service.database.list_candidates(
            PAGE_SIZE, (page - 1) * PAGE_SIZE
        )
        if not rows:
            return "当前没有待审候选。"
        lines = [f"📝 【提醒候选｜第 {page} 页】"]
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            observation = payload.get("observation", {})
            lines.append(
                f"#{row['id']}｜{row['reason']}｜{observation.get('title', '')}｜"
                f"{_format_deadline(int(observation.get('deadline_at', 0)))}\n"
                f"{prefix}提醒管理 候选 #{row['id']} | "
                f"{prefix}提醒管理 发布 {row['id']} | {prefix}提醒管理 驳回 {row['id']}"
            )
        return "\n".join(lines)
    if arguments.startswith("发布 "):
        event_item = await service.publish_candidate(
            actor_id=actor_id,
            candidate_id=_parse_event_id(arguments[len("发布 ") :]),
        )
        return f"已发布为事项 #{event_item.id} {event_item.title}。"
    if arguments.startswith("驳回 "):
        resolved = await service.reject_candidate(
            actor_id=actor_id,
            candidate_id=_parse_event_id(arguments[len("驳回 ") :]),
        )
        return "已驳回候选。" if resolved else "候选不存在或已处理。"
    if arguments.startswith("新建 "):
        parts = [value.strip() for value in arguments[len("新建 ") :].split("|", 2)]
        if len(parts) != 3:
            raise ValueError("格式：提醒管理 新建 <模板> <时间> <范围> | <标题> | <内容>")
        left = parts[0].split()
        if len(left) < 4:
            raise ValueError("请填写模板、日期、时间和范围")
        category = left[0]
        deadline_at = parse_datetime(" ".join(left[1:-1]), plugin_config.timezone)
        scope_group_id = await _resolve_scope(left[-1])
        title, body = parts[1], parts[2]
        if not title or not body:
            raise ValueError("标题和内容不能为空")
        event_item = await service.create_manual_event(
            actor_id=actor_id,
            title=title,
            category=category,
            body=body,
            deadline_at=deadline_at,
            scope_group_id=scope_group_id,
        )
        return f"已创建事项 #{event_item.id}，截止 {_format_deadline(deadline_at)}。"
    if arguments.startswith("修改 "):
        match = re.match(r"修改\s+#?(\d+)\s+(截止|标题|内容|分类|范围)\s+(.+)$", arguments)
        if match is None:
            raise ValueError("格式：提醒管理 修改 <ID> <截止|标题|内容|分类|范围> <值>")
        event_id = int(match.group(1))
        field_name = match.group(2)
        raw_value = match.group(3).strip()
        fields = {
            "标题": "title",
            "内容": "body",
            "分类": "category",
            "范围": "scope_group_id",
            "截止": "deadline_at",
        }
        field = fields[field_name]
        value: Any = raw_value
        if field == "deadline_at":
            value = parse_datetime(raw_value, plugin_config.timezone)
            current = await service.database.get_event(event_id)
            if current is None:
                raise ValueError("事项不存在")
            if int(value) < current.deadline_at:
                pending_actions[key] = PendingAdminAction(
                    "deadline", (event_id, int(value)), time.monotonic()
                )
                return "提前截止可能立即触发提醒。请在 120 秒内发送“提醒管理 确认”。"
        elif field == "scope_group_id":
            value = await _resolve_scope(raw_value)
        event_item = await service.modify_event(
            actor_id=actor_id, event_id=event_id, field=field, value=value
        )
        return f"已修改事项 #{event_item.id}。"
    for action, status in (("暂停", "paused"), ("恢复", "active")):
        if arguments.startswith(f"{action} "):
            event_item = await service.set_event_status(
                actor_id=actor_id,
                event_id=_parse_event_id(arguments[len(action) + 1 :]),
                status=status,
            )
            return f"已{action}事项 #{event_item.id}。"
    if arguments.startswith("删除 "):
        event_id = _parse_event_id(arguments[len("删除 ") :])
        if await service.database.get_event(event_id) is None:
            return "事项不存在。"
        pending_actions[key] = PendingAdminAction(
            "delete", (event_id,), time.monotonic()
        )
        return "删除事项时会一并移除订阅和未发送的提醒。请在 120 秒内发送“提醒管理 确认”。"
    if arguments.startswith("同步源 "):
        event_item = await service.sync_source(
            actor_id=actor_id,
            event_id=_parse_event_id(arguments[len("同步源 ") :]),
        )
        return f"事项 #{event_item.id} 已恢复从来源自动同步。"
    if arguments.startswith("刷新"):
        source = arguments[len("刷新") :].strip() or "全部"
        if source not in {"全部", "PRTS", "prts", "官网"}:
            raise ValueError("刷新来源只能是全部、PRTS 或官网")
        normalized = "PRTS" if source.casefold() == "prts" else source
        if not service.schedule_refresh(normalized):
            return "刷新任务已在运行。"
        return f"已开始刷新{normalized}来源。"
    if arguments == "状态":
        status = service.status()
        lines = [
            "🔔 【明日方舟提醒状态】",
            f"刷新：{'运行中' if status['refresh_running'] else '空闲'}",
            f"暂停拉取：{'、'.join(status['paused_sources']) or '无'}",
            f"目标群：{len(plugin_settings.group_ids('arknights_reminders'))}",
        ]
        last_sync = status["last_sync"]
        if not last_sync:
            lines.append("最近同步：暂无")
        for name, row in last_sync.items():
            details = [f"同步记录 {row['observations']}"]
            if row['published']:
                details.append(f"新增 {row['published']}")
            if row['candidates']:
                details.append(f"候选 {row['candidates']}")
            if row['errors']:
                details.append(f"错误 {len(row['errors'])}")
            lines.append(f"{name}：" + "｜".join(details))
        return "\n".join(lines)
    raise ValueError("没有识别到提醒管理命令。发送“帮助 提醒”查看用法。")


@reminder_commands.handle()
async def handle_reminder_command(
    bot: Bot, event: MessageEvent, state: T_State
) -> None:
    command = str(state["arknights_reminder_command"])
    try:
        if command.startswith("提醒管理"):
            result = await _handle_admin_command(bot, event, command)
        elif isinstance(event, GroupMessageEvent):
            result = await _handle_member_command(bot, event, command)
        else:
            return
        if isinstance(result, TodayOverview):
            result = await render_today_message(result)
        else:
            result = await render_text_panel(result)
    except ValueError as error:
        result = str(error)
    except Exception:
        logger.exception("明日方舟提醒命令执行失败：actor={}", event.get_user_id())
        result = "提醒命令处理失败，请联系维护者查看日志。"
    await _finish(bot, event, result)
