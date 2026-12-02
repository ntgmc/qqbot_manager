from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from nonebot import logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent

from plugins.bot_core.database import Database, plugin_config
from plugins.bot_core.interaction import InputError, build_help_text
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import build_group_user_reply, mark_bot_command_handled
from .rewards_service import RewardService, delivery_message, parse_reward_amounts
from .rewards_store import RewardStore
from .schedule_client import ScheduleApiError, ScheduleClient
from .web_verification import handle_group_verification


MEMBER_COMMANDS = {"网站活动", "网站奖励", "补发网站奖励"}
MANAGER_COMMANDS = {"发放网站道具", "查询网站账号", "网站道具"}
COMMANDS = MEMBER_COMMANDS | MANAGER_COMMANDS
PARAMETER_COMMANDS = COMMANDS - {"网站奖励", "补发网站奖励", "网站道具"}
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
reward_commands = on_message(priority=7, block=False)
reward_service: RewardService | None = None
reward_task: asyncio.Task[None] | None = None


def parse_command(text: str) -> tuple[str, list[str]] | None:
    value = text.strip()
    for word in COMMANDS:
        if value == word:
            return word, []
        if word in PARAMETER_COMMANDS and value.startswith(word):
            rest = value[len(word):]
            if rest[:1].isspace() or re.match(r"[A-Za-z0-9]", rest):
                return word, rest.split()
    return None


async def current_member(bot: Bot, group_id: int, user_id: int):
    try:
        member = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=True)
    except Exception as error:
        raise InputError("暂时无法确认群成员身份，请稍后再试。") from error
    if int(member.user_id) != user_id:
        raise InputError("目标不是本群当前成员。")
    return member


async def is_reward_manager(bot: Bot, group_id: int, user_id: int) -> bool:
    member = await current_member(bot, group_id, user_id)
    return user_id in plugin_config.website_reward_maintainer_ids or str(member.role) == "owner"


def single_target(bot: Bot, event: GroupMessageEvent, args: list[str]) -> tuple[int, list[str]]:
    mentions = [int(segment.data["user_id"]) for segment in event.get_message()
                if segment.type == "mention" and int(segment.data["user_id"]) != int(bot.self_id)]
    if mentions:
        if len(mentions) != 1 or (args and re.fullmatch(r"[1-9][0-9]{4,11}", args[0])):
            raise InputError("请只指定一个 QQ 号或一个 @成员，不要混用。")
        return mentions[0], args
    if not args or not re.fullmatch(r"[1-9][0-9]{4,11}", args[0]):
        raise InputError("请指定一个 <QQ号|@成员>。")
    return int(args[0]), args[1:]


def require_id(value: str) -> str:
    if not ID_PATTERN.fullmatch(value):
        raise InputError("编号须为 1 到 64 位英文字母、数字、下划线或短横线，以字母或数字开头。")
    return value


def format_campaign(campaign: dict) -> str:
    reward = campaign["reward"]
    lines = [f"{campaign['campaign_id']} · {'开启' if campaign['enabled'] else '停用'}",
             f"奖励：{reward['item_code']} × {reward['quantity']}（到账后 {str(reward['validity_days']) + ' 天有效' if reward['validity_days'] else '永久有效'}）"]
    if campaign["min_join_days"]:
        lines.append(f"入群满 {campaign['min_join_days']} 天")
    for key, label in [("joined_before", "入群早于"), ("ends_at", "活动结束于")]:
        if campaign[key] is not None:
            date = datetime.fromtimestamp(campaign[key], ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
            lines.append(f"{label} {date}（北京时间）")
    lines.append("请打开群公告中的网站活动链接领取。")
    return "\n".join(lines)


async def execute(bot: Bot, event: GroupMessageEvent, word: str, args: list[str]) -> str:
    assert reward_service is not None
    service = reward_service
    group_id, user_id = int(event.data.peer_id), int(event.get_user_id())
    member = await current_member(bot, group_id, user_id)
    if word in MANAGER_COMMANDS and not (
        user_id in plugin_config.website_reward_maintainer_ids or str(member.role) == "owner"
    ):
        raise InputError("此命令仅供本群群主或网站维护者使用。")
    now = int(time.time())
    if word == "网站道具":
        items = await service.items()
        return "可发放的网站道具：\n" + "\n".join(f"{item.code} · {item.name}" for item in items)
    if word == "网站活动":
        if len(args) > 1:
            raise InputError("用法：网站活动 [活动编号]")
        rows = await service.campaigns(group_id, require_id(args[0]) if args else None)
        return "\n\n".join(format_campaign(row) for row in rows) or "本群暂无网站活动。"
    if word in {"查询网站账号", "发放网站道具"}:
        target, remaining = single_target(bot, event, args)
        if word == "查询网站账号" and remaining:
            raise InputError("用法：查询网站账号 <QQ号|@成员>")
        await current_member(bot, group_id, target)
        if word == "查询网站账号":
            data = await service.api.request("GET", "member-account", params={"qq_number": str(target)})
            if data.get("schema_version") != 1 or not isinstance(data.get("user_id"), str) or not data["user_id"]:
                raise ScheduleApiError(502, "invalid_response")
            return f"QQ {target} 的网站账号 ID：{data['user_id']}"
        if len(remaining) != 4:
            raise InputError("用法：发放网站道具 <QQ号|@成员> <道具代码> <数量> <有效天数|永久> <发放编号>")
        code, quantity, validity, operation = remaining
        delivery_id = f"grant:{group_id}:{require_id(operation)}"
        existing = await service.store.delivery(delivery_id)
        if existing:
            payload = json.loads(existing["payload"])
            count, days = parse_reward_amounts(quantity, validity)
            if (payload["qq_number"], payload["actor_qq"], payload["item_code"], payload["quantity"], payload["validity_days"]) != (
                str(target), str(user_id), code, count, days,
            ):
                raise InputError("发放编号已用于其他奖励，请核对原记录；再次奖励请使用新编号。")
            row = existing
        else:
            reward = await service.reward(code, quantity, validity)
            row = await service.store.enqueue(dict(reward, delivery_id=delivery_id, qq_number=str(target),
                                                   group_id=str(group_id), actor_qq=str(user_id), reason=f"群内发放 {operation}"), now)
        return f"{delivery_id}\n" + delivery_message(await service.deliver(row))
    if word == "补发网站奖励":
        rows = await service.retry_user(group_id, user_id)
        return "\n".join(f"{row['id']}：{delivery_message(row)}" for row in rows) or "没有待补发的网站奖励。"
    rows = await service.store.history(group_id, user_id)
    return "\n".join(f"{row['id']}：{delivery_message(row)}" for row in rows) or "你在本群暂无网站奖励记录。"


@reward_commands.handle()
async def handle_reward_command(bot: Bot, event: GroupMessageEvent) -> None:
    if (not isinstance(event, GroupMessageEvent) or not plugin_config.website_schedule_enabled
            or int(event.data.peer_id) not in plugin_config.website_notification_group_ids):
        return
    if reward_service is not None and await handle_group_verification(bot, event, reward_service.api, reward_service.store):
        return
    parsed = parse_command(event.get_plaintext())
    help_match = re.fullmatch(r"帮助\s*(网站奖励|" + "|".join(COMMANDS) + r")", event.get_plaintext().strip())
    if not parsed and not help_match:
        return
    if not await response_blocks.allows_response(bot, event):
        return
    mark_bot_command_handled(event)
    setattr(event, "_website_rewards_handled", True)
    try:
        if help_match:
            manager = await is_reward_manager(bot, int(event.data.peer_id), int(event.get_user_id()))
            message = build_help_text("member", management_entry=False, topic=help_match[1],
                                      website_rewards_available=True, website_reward_manager=manager)
        elif reward_service is None:
            message = "网站奖励服务仍在启动，请稍后再试。"
        else:
            message = await execute(bot, event, *parsed)
    except InputError as error:
        message = str(error)
    except ScheduleApiError as error:
        if error.code == "account_not_bound":
            message = "该群成员尚未绑定网站账号。"
        elif error.status == 429:
            message = f"请求较多，请在 {max(1, int(error.retry_after or 60))} 秒后再试。"
        else:
            message = "网站暂时不可用，请稍后重试。已保留的奖励可发送 网站奖励 查询。"
    except Exception as error:
        logger.warning("网站群奖励操作失败：error_type={}", type(error).__name__)
        message = "操作未完成，请使用原活动编号或发放编号重试。发送 网站奖励 查看记录。"
    await bot.send(event, build_group_user_reply(int(event.get_user_id()), message))


async def start_website_rewards(api: ScheduleClient, database: Database) -> None:
    global reward_service, reward_task
    if reward_task is not None:
        return
    reward_service = RewardService(api, RewardStore(database))
    reward_task = asyncio.create_task(reward_service.run(), name="qqbot-website-rewards")


async def stop_website_rewards() -> None:
    global reward_service, reward_task
    if reward_task is not None:
        reward_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reward_task
        reward_task = None
    reward_service = None


async def retry_bound_rewards(user_id: int) -> None:
    if reward_service is None:
        return
    try:
        await reward_service.store.wake_user(user_id)
    except Exception as error:
        logger.warning("绑定后唤醒网站奖励补发失败：error_type={}", type(error).__name__)
