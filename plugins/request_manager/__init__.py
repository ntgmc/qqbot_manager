"""Friend request and bot group-invitation policy management."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import Any

from nonebot import get_driver, logger, on_message, on_type, require
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    FriendRequestEvent,
    GroupInvitationEvent,
    GroupMessageEvent,
    MessageEvent,
    RequestEvent,
)
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule
from nonebot.typing import T_State

require("plugins.bot_core")

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import new_operation_id
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.notifications import send_owner_alert
from plugins.bot_core.utils import (
    build_group_user_reply,
    compact_text,
    format_timestamp,
    mark_bot_command_handled,
)


__plugin_meta__ = PluginMetadata(
    name="请求管理",
    description="按 Bot 所有者的规则处理好友请求和 Bot 入群邀请",
    usage="Bot 所有者发送 请求管理 查看规则，或发送 帮助 请求管理 查看完整用法",
)


COMMAND = "请求管理"
STATE_KEY = "request_manager_command"
ACTIONS = {
    "不处理": "ignore",
    "同意": "accept",
    "审核": "review",
    "拒绝": "reject",
}
ACTION_LABELS = {value: key for key, value in ACTIONS.items()}
KINDS = {"好友": "friend", "入群": "invitation"}
KIND_LABELS = {value: key for key, value in KINDS.items()}
NOTIFY_CHOICES = {"开": True, "关": False}
COMPACT_HEADS = ("好友", "入群", "待审", "同意", "拒绝")
USAGE = "\n".join(
    (
        "用法：",
        "请求管理",
        "请求管理 好友 <不处理|同意|审核|拒绝>",
        "请求管理 好友 通知 <开|关>",
        "请求管理 入群 <不处理|同意|审核|拒绝>",
        "请求管理 入群 通知 <开|关>",
        "请求管理 待审 [数量]",
        "请求管理 同意 <编号>",
        "请求管理 拒绝 <编号> [理由]",
    )
)


driver = get_driver()
# ponytail: one lock is enough for owner-only reviews; split by request if this
# ever becomes a high-throughput multi-reviewer workflow.
_review_lock = asyncio.Lock()


def parse_request_command(text: str) -> tuple[str, ...] | None:
    value = unicodedata.normalize("NFKC", text).strip()
    value = re.sub(r"\s+", " ", value)
    if value == COMMAND:
        return ()
    if not value.startswith(COMMAND):
        return None

    tail = value[len(COMMAND) :]
    if not tail:
        return ()
    if tail[:1].isspace():
        arguments = tail.strip()
    else:
        arguments = ""
        for head in COMPACT_HEADS:
            if tail == head or tail.startswith(f"{head} "):
                arguments = tail
                break
        if not arguments:
            return None
    return tuple(arguments.split())


async def request_command_rule(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> bool:
    if not isinstance(event, (FriendMessageEvent, GroupMessageEvent)):
        return False
    if int(event.get_user_id()) != int(plugin_config.owner_user_id):
        return False
    if isinstance(event, GroupMessageEvent) and (
        int(event.data.peer_id) != int(plugin_config.management_group_id)
        or not event.is_tome()
    ):
        return False
    parsed = parse_request_command(event.get_plaintext())
    if parsed is None:
        return False
    state[STATE_KEY] = parsed
    return True


request_commands = on_message(
    rule=Rule(request_command_rule),
    priority=5,
    block=True,
)
friend_requests = on_type(FriendRequestEvent, priority=3, block=False)
group_invitations = on_type(GroupInvitationEvent, priority=3, block=False)


@driver.on_startup
async def start_request_manager() -> None:
    await store.initialize()


async def _safe_owner_alert(bot: Bot, body: str) -> None:
    try:
        await send_owner_alert(bot, body)
    except Exception:
        logger.exception("请求管理通知主人失败")


async def _safe_audit(
    *,
    actor_id: int,
    actor_role: str,
    action: str,
    target_group_id: int | None,
    target_user_id: int | None,
    outcome: str = "success",
    detail: str = "",
) -> None:
    try:
        await store.record_audit(
            operation_id=new_operation_id(),
            actor_id=actor_id,
            actor_role=actor_role,
            action=action,
            target_group_id=target_group_id,
            target_user_id=target_user_id,
            outcome=outcome,
            detail=detail,
        )
    except Exception:
        logger.exception("记录请求管理审计失败：action={}", action)


def _request_payload(event: RequestEvent) -> dict[str, Any]:
    if isinstance(event, FriendRequestEvent):
        comment = compact_text(str(event.data.comment), 300)
        via = compact_text(str(event.data.via), 100)
        if via:
            comment = f"{comment}；来源：{via}" if comment else f"来源：{via}"
        return {
            "request_key": (
                f"friend:{event.data.initiator_uid}:{int(event.time)}"
            ),
            "kind": "friend",
            "request_type": "friend_request",
            "group_id": None,
            "initiator_id": int(event.data.initiator_id),
            "initiator_uid": str(event.data.initiator_uid),
            "request_seq": None,
            "comment": comment,
            "created_at": int(event.time),
        }
    if isinstance(event, GroupInvitationEvent):
        source_group_id = event.data.source_group_id
        return {
            "request_key": (
                f"group-invitation:{int(event.data.group_id)}:"
                f"{int(event.data.invitation_seq)}"
            ),
            "kind": "invitation",
            "request_type": "group_invitation",
            "group_id": int(event.data.group_id),
            "initiator_id": int(event.data.initiator_id),
            "initiator_uid": None,
            "request_seq": int(event.data.invitation_seq),
            "comment": (
                ""
                if source_group_id is None
                else f"来源群：{int(source_group_id)}"
            ),
            "created_at": int(event.time),
        }
    raise TypeError(f"unsupported request event: {type(event).__name__}")


def _review_commands(request_id: int) -> str:
    return f"请求管理 同意 {request_id} | 请求管理 拒绝 {request_id}"


def _request_text(
    payload: dict[str, Any], result: str, *, review_id: int | None = None,
) -> str:
    if payload["kind"] == "friend":
        lines = [
            "📨 收到好友请求",
            f"申请人：{payload['initiator_id']}",
        ]
    elif payload["request_type"] == "group_invitation":
        lines = [
            "📨 收到 Bot 入群邀请",
            f"目标群：{payload['group_id']}",
            f"邀请人：{payload['initiator_id']}",
        ]
    if payload["comment"]:
        lines.append(f"附言：{payload['comment']}")
    lines.append(f"处理：{result}")
    if review_id is not None:
        lines.append(_review_commands(review_id))
    return "\n".join(lines)


async def process_request_event(bot: Bot, event: RequestEvent) -> None:
    if getattr(event, "_request_handled", False):
        return
    try:
        payload = _request_payload(event)
    except TypeError:
        return
    try:
        settings = await store.get_request_manager_settings()
        setting = settings[payload["kind"]]
    except Exception:
        logger.exception("读取请求管理规则失败")
        await _safe_owner_alert(bot, _request_text(payload, "规则读取失败，未处理"))
        return

    action = str(setting["action"])
    notify = bool(setting["notify"])
    result = ACTION_LABELS.get(action, action)
    audit_action: str | None = None
    review_id: int | None = None

    if action == "review":
        try:
            row, created = await store.enqueue_request_review(**payload)
        except Exception:
            logger.exception("保存待审核请求失败")
            await _safe_owner_alert(
                bot,
                _request_text(payload, "保存待审核记录失败，未处理"),
            )
            return
        if not created:
            return
        review_id = int(row["id"])
        result = f"待审核 #{review_id}"
        audit_action = "request_review_queued"
        setattr(event, "_request_handled", True)
    elif action in {"accept", "reject"}:
        try:
            if action == "accept":
                await event.accept()
            else:
                await event.reject("根据 Bot 的请求处理规则自动拒绝")
        except Exception as error:
            logger.exception(
                "自动处理请求失败：kind={}, action={}",
                payload["kind"],
                action,
            )
            await _safe_audit(
                actor_id=int(bot.self_id),
                actor_role="bot",
                action=f"request_auto_{action}",
                target_group_id=payload["group_id"],
                target_user_id=payload["initiator_id"],
                outcome="platform_failure",
                detail=f"type={payload['request_type']};error={type(error).__name__}",
            )
            await _safe_owner_alert(
                bot,
                _request_text(payload, f"自动{result}失败，未完成处理"),
            )
            return
        result = f"已自动{result}"
        audit_action = f"request_auto_{action}"
        setattr(event, "_request_handled", True)

    if audit_action is not None:
        await _safe_audit(
            actor_id=int(bot.self_id),
            actor_role="bot",
            action=audit_action,
            target_group_id=payload["group_id"],
            target_user_id=payload["initiator_id"],
            detail=f"type={payload['request_type']}",
        )
    if notify:
        await _safe_owner_alert(bot, _request_text(payload, result, review_id=review_id))


@friend_requests.handle()
async def handle_friend_request(bot: Bot, event: FriendRequestEvent) -> None:
    await process_request_event(bot, event)


@group_invitations.handle()
async def handle_group_invitation(bot: Bot, event: GroupInvitationEvent) -> None:
    await process_request_event(bot, event)


def _settings_text(settings: dict[str, dict[str, Any]]) -> str:
    lines = ["⚙️ 请求管理规则："]
    for kind in ("friend", "invitation"):
        setting = settings[kind]
        lines.append(
            f"{KIND_LABELS[kind]}：{ACTION_LABELS[str(setting['action'])]}"
            f" · 通知{'开' if bool(setting['notify']) else '关'}"
        )
    lines.append("发送 帮助 请求管理 查看完整用法。")
    return "\n".join(lines)


def _pending_text(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "没有待审核请求。"
    lines = ["📋 待审核请求："]
    for row in rows:
        kind = KIND_LABELS[str(row["kind"])]
        if row["request_type"] == "group_invitation":
            subject = f"Bot 加入群 {row['group_id']} · 邀请人 {row['initiator_id']}"
        else:
            subject = str(row["initiator_id"])
        comment = compact_text(str(row["comment"]), 80)
        suffix = f" · {comment}" if comment else ""
        created = format_timestamp(int(row["created_at"]), plugin_config.timezone)
        lines.append(f"#{row['id']} {kind} · {subject} · {created}{suffix}")
        lines.append(_review_commands(int(row["id"])))
    return "\n".join(lines)


async def _apply_review(
    bot: Bot,
    *,
    request_id: int,
    accept: bool,
    reason: str = "",
) -> str:
    async with _review_lock:
        row = await store.get_request_review(request_id)
        if row is None:
            return f"待审核请求 #{request_id} 不存在。"
        if row["status"] != "pending":
            status = "已同意" if row["status"] == "accepted" else "已拒绝"
            return f"待审核请求 #{request_id} {status}。"
        try:
            if row["request_type"] == "friend_request":
                if accept:
                    await bot.accept_friend_request(
                        initiator_uid=str(row["initiator_uid"]),
                    )
                else:
                    await bot.reject_friend_request(
                        initiator_uid=str(row["initiator_uid"]),
                        reason=reason or None,
                    )
            elif row["request_type"] == "group_invitation":
                if accept:
                    await bot.accept_group_invitation(
                        group_id=int(row["group_id"]),
                        invitation_seq=int(row["request_seq"]),
                    )
                else:
                    await bot.reject_group_invitation(
                        group_id=int(row["group_id"]),
                        invitation_seq=int(row["request_seq"]),
                    )
            else:
                return f"待审核请求 #{request_id} 类型无效。"
        except Exception as error:
            logger.exception(
                "处理待审核请求失败：request_id={}, accept={}",
                request_id,
                accept,
            )
            await _safe_audit(
                actor_id=int(plugin_config.owner_user_id),
                actor_role="owner",
                action="request_review_accept" if accept else "request_review_reject",
                target_group_id=row["group_id"],
                target_user_id=int(row["initiator_id"]),
                outcome="platform_failure",
                detail=f"request_id={request_id};error={type(error).__name__}",
            )
            return f"未能处理待审核请求 #{request_id}：平台未接受操作。"

        status = "accepted" if accept else "rejected"
        try:
            saved = await store.mark_request_review_processed(
                request_id=request_id,
                status=status,
            )
        except Exception:
            logger.exception("保存待审核请求处理结果失败：request_id={}", request_id)
            return f"平台已{'同意' if accept else '拒绝'}请求，但未能保存处理状态。请勿重复操作。"
        if not saved:
            return f"待审核请求 #{request_id} 已被其他操作处理。"
        await _safe_audit(
            actor_id=int(plugin_config.owner_user_id),
            actor_role="owner",
            action="request_review_accept" if accept else "request_review_reject",
            target_group_id=row["group_id"],
            target_user_id=int(row["initiator_id"]),
            detail=f"request_id={request_id};type={row['request_type']}",
        )
        return f"已{'同意' if accept else '拒绝'}待审核请求 #{request_id}。"


def _positive_int(value: str, *, name: str, maximum: int | None = None) -> int:
    if not value.isdecimal() or int(value) <= 0:
        raise ValueError(f"{name}必须是正整数。")
    number = int(value)
    if maximum is not None and number > maximum:
        raise ValueError(f"{name}不能大于 {maximum}。")
    return number


async def execute_request_command(
    bot: Bot,
    arguments: tuple[str, ...],
    *,
    actor_id: int,
) -> str:
    if not arguments:
        return _settings_text(await store.get_request_manager_settings())

    head = arguments[0]
    if head in KINDS:
        kind = KINDS[head]
        if len(arguments) == 1:
            settings = await store.get_request_manager_settings()
            setting = settings[kind]
            return (
                f"{head}：{ACTION_LABELS[str(setting['action'])]}"
                f" · 通知{'开' if bool(setting['notify']) else '关'}"
            )
        if len(arguments) == 2 and arguments[1] in ACTIONS:
            action = ACTIONS[arguments[1]]
            await store.set_request_manager_action(
                kind=kind,
                action=action,
                updated_by=actor_id,
            )
            await _safe_audit(
                actor_id=actor_id,
                actor_role="owner",
                action="request_rule_update",
                target_group_id=None,
                target_user_id=None,
                detail=f"kind={kind};action={action}",
            )
            return f"{head}请求处理方式已设为：{arguments[1]}。"
        if (
            len(arguments) == 3
            and arguments[1] == "通知"
            and arguments[2] in NOTIFY_CHOICES
        ):
            enabled = NOTIFY_CHOICES[arguments[2]]
            await store.set_request_manager_notify(
                kind=kind,
                enabled=enabled,
                updated_by=actor_id,
            )
            await _safe_audit(
                actor_id=actor_id,
                actor_role="owner",
                action="request_notification_update",
                target_group_id=None,
                target_user_id=None,
                detail=f"kind={kind};enabled={int(enabled)}",
            )
            return f"{head}请求的私聊通知已设为：{arguments[2]}。"
        return USAGE

    if head == "待审":
        if len(arguments) > 2:
            return USAGE
        try:
            limit = (
                20
                if len(arguments) == 1
                else _positive_int(arguments[1], name="数量", maximum=50)
            )
        except ValueError as error:
            return str(error)
        return _pending_text(await store.list_pending_request_reviews(limit=limit))

    if head == "同意":
        if len(arguments) != 2:
            return USAGE
        try:
            request_id = _positive_int(arguments[1], name="编号")
        except ValueError as error:
            return str(error)
        return await _apply_review(bot, request_id=request_id, accept=True)

    if head == "拒绝":
        if len(arguments) < 2:
            return USAGE
        try:
            request_id = _positive_int(arguments[1], name="编号")
        except ValueError as error:
            return str(error)
        reason = " ".join(arguments[2:]).strip()
        if len(reason) > 200:
            return "拒绝理由不能超过 200 个字符。"
        return await _apply_review(
            bot,
            request_id=request_id,
            accept=False,
            reason=reason,
        )

    return USAGE


@request_commands.handle()
async def handle_request_command(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> None:
    arguments = state[STATE_KEY]
    mark_bot_command_handled(event)
    try:
        result = await execute_request_command(
            bot,
            arguments,
            actor_id=int(event.get_user_id()),
        )
        if not arguments or arguments[0] == "待审":
            result = await render_text_panel(result)
    except Exception:
        logger.exception("执行请求管理命令失败")
        result = "请求管理暂不可用。稍后再试。"
    if isinstance(event, GroupMessageEvent):
        await request_commands.finish(
            build_group_user_reply(int(event.get_user_id()), result)
        )
    await request_commands.finish(result)
