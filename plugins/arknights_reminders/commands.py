from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from nonebot import logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    GroupMessageEvent,
    MessageEvent,
)
from nonebot.rule import Rule
from nonebot.typing import T_State

from plugins.manager_suite.database import plugin_config as manager_config
from plugins.manager_suite.permissions import permissions
from plugins.manager_suite.response_blocks import response_blocks
from plugins.manager_suite.utils import build_group_user_reply, parse_datetime

from .models import CATEGORIES, DEFAULT_LEAD_SECONDS, LEAD_LABELS, LEAD_PRESETS
from .runtime import get_service, plugin_config


COMMANDS = ("提醒管理", "提醒")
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
    for command in COMMANDS:
        if normalized == command or normalized.startswith(f"{command} "):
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
    if command is None or not plugin_config.arknights_reminders_enabled:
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
        elif group_id not in plugin_config.arknights_reminder_group_ids:
            return False
    state["arknights_reminder_command"] = command
    return True


reminder_commands = on_message(
    rule=Rule(reminder_command_rule),
    priority=7,
    block=True,
)


async def _finish(bot: Bot, event: MessageEvent, message: str) -> None:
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


def _format_leads(values: list[int] | tuple[int, ...]) -> str:
    return "/".join(LEAD_LABELS.get(int(value), str(value)) for value in values)


def _format_deadline(value: int) -> str:
    return datetime.fromtimestamp(value, ZoneInfo(plugin_config.timezone)).strftime(
        "%Y-%m-%d %H:%M"
    )


def _member_help() -> str:
    return (
        "【明日方舟提醒】\n"
        "提醒 列表 [分类] [页码]\n"
        "提醒 订阅事项 <ID> [7天 3天 1天 12小时 3小时 1小时]\n"
        "提醒 订阅分类 <分类> [档位...]\n"
        "提醒 忽略 <ID>｜提醒 恢复 <ID>\n"
        "提醒 取消分类 <分类>｜提醒 我的"
    )


async def _handle_member_command(
    bot: Bot, event: GroupMessageEvent, command: str
) -> str:
    service = get_service()
    if service is None:
        return "提醒服务正在启动，请稍后再试。"
    group_id = int(event.data.peer_id)
    user_id = int(event.get_user_id())
    arguments = command[len("提醒") :].strip()
    if not arguments or arguments == "帮助":
        return _member_help()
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
            return "当前没有符合条件的未截止事项。"
        lines = [f"【截止事项｜第 {page} 页】"]
        for item in events:
            lines.append(
                f"#{item.id}｜{item.category}｜{item.title}\n"
                f"截止：{_format_deadline(item.deadline_at)}"
            )
        lines.append("发送“提醒 订阅事项 <ID> [档位...]”加入提醒。")
        return "\n".join(lines)
    if arguments == "订阅事项" or arguments.startswith("订阅事项 "):
        parts = arguments[len("订阅事项") :].split()
        if not parts:
            raise ValueError("格式：提醒 订阅事项 <ID> [档位...]")
        event_id = _parse_event_id(parts[0])
        leads = _parse_leads(parts[1:])
        event_item = await service.subscribe_event(group_id, user_id, event_id, leads)
        return f"已订阅 #{event_item.id} {event_item.title}：{_format_leads(leads)}。"
    if arguments == "订阅分类" or arguments.startswith("订阅分类 "):
        parts = arguments[len("订阅分类") :].split()
        if not parts or parts[0] not in CATEGORIES:
            raise ValueError("格式：提醒 订阅分类 <分类> [档位...]")
        category = parts[0]
        leads = _parse_leads(parts[1:])
        await service.subscribe_category(group_id, user_id, category, leads)
        return f"已订阅分类“{category}”：{_format_leads(leads)}。"
    if arguments.startswith("取消分类 "):
        category = arguments[len("取消分类 ") :].strip()
        if category not in CATEGORIES:
            raise ValueError("未知事项分类")
        removed = await service.unsubscribe_category(group_id, user_id, category)
        return "已取消分类订阅。" if removed else "你尚未订阅该分类。"
    if arguments == "忽略" or arguments.startswith("忽略 "):
        event_item = await service.mute_event(
            group_id, user_id, _parse_event_id(arguments[len("忽略") :])
        )
        return f"已忽略 #{event_item.id} {event_item.title}。"
    if arguments == "恢复" or arguments.startswith("恢复 "):
        event_item = await service.restore_event(
            group_id, user_id, _parse_event_id(arguments[len("恢复") :])
        )
        return f"已恢复 #{event_item.id} 的分类继承；未订阅对应分类时将不再提醒。"
    if arguments == "我的":
        categories, events = await service.database.list_user_subscriptions(
            group_id, user_id
        )
        if not categories and not events:
            return "你还没有任何提醒订阅。"
        lines = ["【我的提醒】"]
        for row in categories:
            leads = json.loads(str(row["lead_times_json"]))
            lines.append(f"分类｜{row['category']}｜{_format_leads(leads)}")
        for row in events:
            mode = "忽略" if row["mode"] == "mute" else "事项"
            leads = json.loads(str(row["lead_times_json"]))
            suffix = "" if mode == "忽略" else f"｜{_format_leads(leads)}"
            lines.append(f"{mode}｜#{row['event_id']} {row['title']}{suffix}")
        return "\n".join(lines)
    raise ValueError("提醒命令未识别；发送“提醒 帮助”查看用法")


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
    if group_id not in plugin_config.arknights_reminder_group_ids:
        raise ValueError("范围必须是全部、启用群号或有效群别名")
    return group_id


async def _execute_pending(actor_id: int, pending: PendingAdminAction) -> str:
    service = get_service()
    if service is None:
        return "提醒服务正在启动，请稍后再试。"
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
        return "此命令需要主人或超管权限。"
    service = get_service()
    if service is None:
        return "提醒服务正在启动，请稍后再试。"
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
        return (
            "【提醒管理】\n"
            "候选 [页码|ID]｜发布/驳回 <候选ID>\n"
            "新建 <模板> <时间> <全部|群> | <标题> | <内容>\n"
            "修改 <ID> <截止|标题|内容|分类|范围> <值>\n"
            "暂停/恢复/删除/同步源 <ID>｜刷新 [全部|PRTS|官网]｜状态"
        )
    if arguments.startswith("候选"):
        value = arguments[len("候选") :].strip()
        if value.startswith("#") or value.isdecimal() and int(value or 0) > 20:
            candidate = await service.database.get_candidate(_parse_event_id(value))
            if candidate is None:
                return "候选不存在。"
            payload = json.loads(str(candidate["payload_json"]))
            observation = payload.get("observation", {})
            return (
                f"【候选 #{candidate['id']}】{candidate['reason']}\n"
                f"{observation.get('category', '')}｜{observation.get('title', '')}\n"
                f"截止：{_format_deadline(int(observation.get('deadline_at', 0)))}\n"
                f"原文：{observation.get('excerpt', '')}"
            )
        page = _parse_page(value)
        rows = await service.database.list_candidates(
            PAGE_SIZE, (page - 1) * PAGE_SIZE
        )
        if not rows:
            return "当前没有待审候选。"
        lines = [f"【提醒候选｜第 {page} 页】"]
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            observation = payload.get("observation", {})
            lines.append(
                f"#{row['id']}｜{row['reason']}｜{observation.get('title', '')}｜"
                f"{_format_deadline(int(observation.get('deadline_at', 0)))}"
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
            raise ValueError("新建事项必须包含模板、日期、时间和范围")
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
                return "提前截止可能立即触发提醒；120 秒内发送“提醒管理 确认”。"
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
        return "删除后订阅和未发送投递会一并移除；120 秒内发送“提醒管理 确认”。"
    if arguments.startswith("同步源 "):
        event_item = await service.sync_source(
            actor_id=actor_id,
            event_id=_parse_event_id(arguments[len("同步源 ") :]),
        )
        return f"已恢复 #{event_item.id} 的自动源同步。"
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
            "【明日方舟提醒状态】",
            f"刷新：{'运行中' if status['refresh_running'] else '空闲'}",
            f"目标群：{len(plugin_config.arknights_reminder_group_ids)}",
        ]
        last_sync = status["last_sync"]
        if not last_sync:
            lines.append("最近同步：暂无")
        for name, row in last_sync.items():
            lines.append(
                f"{name}：观测 {row['observations']}｜新增 {row['published']}｜"
                f"候选 {row['candidates']}｜错误 {len(row['errors'])}"
            )
        return "\n".join(lines)
    raise ValueError("提醒管理命令未识别；发送“提醒管理 帮助”查看用法")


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
    except ValueError as error:
        result = str(error)
    except Exception:
        logger.exception("明日方舟提醒命令执行失败：actor={}", event.get_user_id())
        result = "提醒命令处理失败，请联系维护者查看日志。"
    await _finish(bot, event, result)
