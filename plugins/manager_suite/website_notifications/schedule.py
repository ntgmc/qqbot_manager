from __future__ import annotations

import asyncio
import contextlib
import re
import time

import httpx
from nonebot import logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import FriendMessageEvent, MessageEvent

from plugins.bot_core.config import Config
from plugins.bot_core.database import Database, plugin_config
from plugins.bot_core.interaction import ConfirmationDraft, ConfirmationStore, build_help_text
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import PLUGIN_LABELS, plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import mark_bot_command_handled
from .schedule_client import ScheduleApiError, ScheduleClient
from .schedule_service import ScheduleService, require_website_membership
from . import rewards


COMMANDS = {"网站账号", "开启排班通知", "关闭排班通知", "解绑网站", "排班结果", "下载排班"}
CONFIRM_COMMANDS = {"确认解绑网站", "确认下载排班"}
PARAMETER_COMMANDS = {"排班结果", "下载排班"}
confirmations = ConfirmationStore()
schedule_commands = on_message(priority=7, block=False)
schedule_service: ScheduleService | None = None
schedule_task: asyncio.Task[None] | None = None


def parse_command(text: str) -> tuple[str, list[str]] | None:
    value = text.strip()
    for word in COMMANDS:
        if value == word:
            return word, []
        if word not in PARAMETER_COMMANDS or not value.startswith(word):
            continue
        rest = value[len(word):]
        if rest[:1].isspace() or re.match(r"[A-Za-z0-9_-]", rest):
            return word, rest.split()
    return None


def error_message(error: ScheduleApiError) -> str:
    messages = {
        "binding_code_invalid": "验证已失效，请在网站重新发起 QQ 验证。",
        "binding_conflict": "QQ 或网站账号已绑定，请发送“网站账号”查询，或到网站账号安全页查看。",
        "account_not_bound": "尚未绑定网站，请打开网站活动页或账号设置，完成群内静默验证并确认绑定。",
        "account_unavailable": "网站账号或档案暂不可用。请到网站查看账号状态。",
        "binding_changed": "网站绑定已变化，请重新发送“网站账号”查询。",
        "notifications_disabled": "排班通知已关闭。发送 开启排班通知 可再次开启。",
        "rotation_result": "这是轮班制排班，请到网站查看。",
        "maa_export_result_invalid": "排班 JSON 校验未通过，请到网站查看或重新生成排班。",
        "website_membership_required": "网站排班只向网站通知群的当前成员开放。请先加入网站通知群。",
        "website_membership_unavailable": "暂时无法确认网站通知群成员状态，请稍后再试。",
    }
    if error.code in messages:
        return messages[error.code]
    if error.status == 429:
        return f"请求较多，请在 {max(1, int(error.retry_after or 60))} 秒后再试。"
    if error.retryable:
        return "网站服务暂不可用，请稍后再试。"
    if error.status == 404:
        return "档案或排班结果不存在，请查询网站账号和排班结果后重试。"
    return "网站操作未完成，请到网站查看或联系维护者处理。"


def save_confirmation(bot: Bot, user_id: int, action: str, payload: dict) -> None:
    confirmations.put(ConfirmationDraft(
        int(bot.self_id), -user_id, user_id, action, None, None, payload, time.monotonic(),
    ))


async def execute(bot: Bot, event: FriendMessageEvent, word: str, args: list[str]) -> str:
    assert schedule_service is not None
    service, user_id = schedule_service, int(event.get_user_id())
    api = service.api
    account = await api.account(user_id)
    if word == "网站账号":
        lines = ["🔗 网站账号已绑定。", f"排班通知：{'已开启' if account.notifications_enabled else '已关闭'}"]
        lines.extend(f"{profile.display_name[:200]} · {profile.id}（{profile.status}）" for profile in account.profiles)
        if not account.profiles:
            lines.append("尚无可用档案，请到网站添加。")
        lines.append("发送 排班结果 <档案ID> 查看排班。")
        return "\n".join(lines)
    if word in {"开启排班通知", "关闭排班通知"}:
        enabled = word == "开启排班通知"
        binding = await api.binding_status("PATCH", "account", {"qq_number": str(user_id), "notifications_enabled": enabled})
        return "排班通知已开启，后续生成的排班会私聊发送提醒和 MAA JSON。" if binding.notifications_enabled else "排班通知已关闭，待发送的提醒已取消。"
    if word == "解绑网站":
        save_confirmation(bot, user_id, "unbind", {"binding_id": account.binding_id})
        return "⚠️ 将解除网站绑定并关闭排班通知。在 120 秒内发送 确认解绑网站，发送 取消 放弃。"
    if word == "排班结果":
        if not 1 <= len(args) <= 2 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args[0]):
            return "发送 排班结果 <档案ID> [翻页码]。档案 ID 可用 网站账号 查询。"
        params = {"qq_number": str(user_id), "profile_id": args[0], "limit": 10}
        if len(args) == 2:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", args[1]):
                return "翻页码无效，请重新查询排班结果。"
            params["cursor"] = args[1]
        data = await api.request("GET", "results", params=params)
        items = data.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in items):
            raise ScheduleApiError(502, "invalid_response")
        lines = [f"📋 档案 {args[0]} 的排班结果："]
        lines.extend(f"{item['id']} · {str(item.get('name', '排班'))[:200]}" for item in items)
        if not items:
            lines.append("尚无排班结果，请到网站生成。")
        else:
            lines.append(f"发送 下载排班 {args[0]} <结果ID> 获取 MAA JSON。")
        if data.get("has_more") and data.get("next_cursor"):
            lines.append(f"下一页：排班结果 {args[0]} {data['next_cursor']}")
        return "\n".join(lines)
    if len(args) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) for value in args):
        return "发送 下载排班 <档案ID> <结果ID>。用 网站账号 和 排班结果 查询 ID。"
    draft = confirmations.pop(int(bot.self_id), -user_id, user_id)
    if (
        draft is not None and draft.action == "coupon"
        and draft.payload["binding_id"] == account.binding_id
        and draft.payload["profile_id"] == args[0] and draft.payload["result_id"] == args[1]
    ):
        confirmations.put(draft)
        return "此排班已有待确认或重试的下载。发送 确认下载排班 继续原请求，发送 取消 放弃。"
    key = f"manual:{bot.self_id}:{user_id}:{event.data.message_seq}:{event.data.time}"
    try:
        result = await api.export(user_id, account.binding_id, args[0], args[1], key)
    except ScheduleApiError as error:
        if error.code != "maa_export_coupon_required":
            raise
        save_confirmation(bot, user_id, "coupon", dict(
            binding_id=account.binding_id, profile_id=args[0], result_id=args[1], key=key,
        ))
        return "🎫 下载此排班需要消耗 1 张 MAA 导出体验券。在 120 秒内发送 确认下载排班，发送 取消 放弃。"
    await service.upload(bot, user_id, result)
    return "📄 MAA 排班 JSON 已发送。"


async def confirm(bot: Bot, user_id: int, action: str) -> str | None:
    draft = confirmations.pop(int(bot.self_id), -user_id, user_id)
    if draft is None:
        return None
    if action == "取消":
        return "已取消网站操作。"
    expected = "确认解绑网站" if draft.action == "unbind" else "确认下载排班"
    if action != expected:
        confirmations.put(draft)
        return None
    assert schedule_service is not None
    service = schedule_service
    try:
        account = await service.api.account(user_id)
        if account.binding_id != draft.payload["binding_id"]:
            raise ScheduleApiError(409, "binding_changed")
        if draft.action == "unbind":
            data = await service.api.request("DELETE", "binding", json={"qq_number": str(user_id)})
            if data.get("schema_version") != 1 or data.get("status") != "unbound":
                raise ScheduleApiError(502, "invalid_response")
            return "网站账号已解绑，排班通知已关闭。"
        result = await service.api.export(
            user_id, account.binding_id, draft.payload["profile_id"], draft.payload["result_id"],
            draft.payload["key"], use_coupon=True,
        )
        await service.upload(bot, user_id, result)
        return "📄 MAA 排班 JSON 已发送。" + ("已消耗 1 张体验券。" if result.consumed_coupon else "")
    except Exception as error:
        if not isinstance(error, ScheduleApiError) or error.retryable:
            confirmations.put(draft)
        raise


@schedule_commands.handle()
async def handle_schedule_command(bot: Bot, event: MessageEvent) -> None:
    if not isinstance(event, FriendMessageEvent) or not plugin_config.website_schedule_enabled:
        return
    if not await response_blocks.allows_response(bot, event):
        return
    value = event.get_plaintext().strip()
    help_match = re.fullmatch(r"帮助(?:\s*(网站排班|" + "|".join(COMMANDS | CONFIRM_COMMANDS) + r"))?", value)
    if help_match:
        try:
            await require_website_membership(bot, int(event.get_user_id()), plugin_config)
        except ScheduleApiError:
            return
        role = await permissions.role_for_global(bot, int(event.get_user_id()))
        if help_match[1] or role == "member":
            mark_bot_command_handled(event)
            setattr(event, "_website_schedule_handled", True)
            help_text = build_help_text(
                role, management_entry=False, private_chat=True, topic=help_match[1] or "",
                enabled_plugins={name for name in PLUGIN_LABELS if plugin_settings.group_ids(name)},
                website_status_available=False, website_schedule_available=True,
            )
            await bot.send_private_message(
                user_id=int(event.get_user_id()), message=await render_text_panel(help_text),
            )
            return
    parsed = parse_command(value)
    is_confirmation = value in CONFIRM_COMMANDS | {"取消"}
    if not parsed and not is_confirmation:
        return
    if schedule_service is None:
        if not parsed:
            return
        message = "网站排班服务仍在启动，请稍后再试。"
    else:
        try:
            if value != "取消":
                await require_website_membership(bot, int(event.get_user_id()), plugin_config)
            if parsed:
                message = await execute(bot, event, *parsed)
            else:
                message = await confirm(bot, int(event.get_user_id()), value)
                if message is None:
                    if value == "取消":
                        return
                    message = "没有待确认的网站操作，或已超过 120 秒。请重新发送原命令。"
        except ScheduleApiError as error:
            message = error_message(error)
        except Exception as error:
            logger.warning("网站排班私聊操作失败：error_type={}", type(error).__name__)
            message = "网站操作未完成，请稍后重试；用券确认仍在有效期内时，可再次发送“确认下载排班”。"
    mark_bot_command_handled(event)
    setattr(event, "_website_schedule_handled", True)
    await bot.send_private_message(user_id=int(event.get_user_id()), message=message)


async def start_website_schedule(config: Config, database: Database, client: httpx.AsyncClient) -> None:
    global schedule_service, schedule_task
    if not config.website_schedule_enabled or schedule_task is not None:
        return
    schedule_service = ScheduleService(ScheduleClient(config, client), database)
    await rewards.start_website_rewards(schedule_service.api, database)
    schedule_task = asyncio.create_task(schedule_service.run(), name="qqbot-website-schedule")
    logger.info("个人网站排班通知已启动")


async def stop_website_schedule() -> None:
    global schedule_service, schedule_task
    await rewards.stop_website_rewards()
    if schedule_task is not None:
        schedule_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await schedule_task
        schedule_task = None
    schedule_service = None
    confirmations.clear_all()
