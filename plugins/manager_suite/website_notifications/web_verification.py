from __future__ import annotations

import re
import time

from nonebot import logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent
from pydantic import BaseModel, Field

from plugins.bot_core.utils import mark_bot_command_handled
from .schedule_client import ScheduleApiError, ScheduleClient
from .rewards_store import RewardStore


class MembershipCheck(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    qq_number: str = Field(pattern=r"^[1-9][0-9]{4,11}$")
    group_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")


def verification_code(text: str) -> str | None:
    match = re.fullmatch(r"网站绑定确认\s*([A-Fa-f0-9]{6}-[A-Fa-f0-9]{6})", text.strip())
    return match[1].upper() if match else None


async def handle_group_verification(bot: Bot, event: GroupMessageEvent, api: ScheduleClient, store: RewardStore) -> bool:
    code = verification_code(event.get_plaintext())
    if code is None:
        return False
    mark_bot_command_handled(event)
    setattr(event, "_website_rewards_handled", True)
    try:
        await store.retain_verification(code, int(event.data.peer_id), int(event.get_user_id()), int(time.time()))
        try:
            await bot.recall_group_message(group_id=int(event.data.peer_id), message_seq=int(event.data.message_seq))
            await store.database.mark_recalled(group_id=int(event.data.peer_id), message_seq=int(event.data.message_seq),
                                               operator_id=int(bot.self_id))
        except Exception as error:
            logger.warning("网站验证消息撤回处理未完成：group_id={}, message_seq={}, error_type={}",
                           event.data.peer_id, event.data.message_seq, type(error).__name__)
        await process_verification_messages(api, store, bot)
    except Exception as error:
        logger.warning("网站验证消息暂存未完成：error_type={}", type(error).__name__)
    return True


async def process_verification_messages(api: ScheduleClient, store: RewardStore, bot: Bot | None = None) -> None:
    from . import get_active_bot

    bot = bot or get_active_bot()
    if bot is None:
        return
    for row in await store.ready_verifications(int(time.time())):
        if row["group_id"] not in api.config.website_notification_group_ids:
            await store.finish_verification(row)
            continue
        try:
            member = await bot.get_group_member_info(group_id=row["group_id"], user_id=row["user_id"], no_cache=True)
            if int(member.user_id) != row["user_id"]:
                await store.finish_verification(row)
                continue
            await api.request("POST", "verifications", json=dict(
                action="message", code=row["code"], qq_number=str(row["user_id"]), group_id=str(row["group_id"]),
                joined_at=max(0, int(getattr(member, "join_time", 0) or 0)),
            ))
        except Exception as error:
            if isinstance(error, ScheduleApiError) and error.status in {400, 404, 409}:
                await store.finish_verification(row)
            else:
                delay = max(30, int(getattr(error, "retry_after", 0) or 0))
                await store.finish_verification(row, int(time.time()) + delay)
            # Results and errors belong to the website; never echo a public challenge.
            logger.warning("网站群内静默验证未完成：error_type={}", type(error).__name__)
        else:
            await store.finish_verification(row)


async def poll_membership_checks(api: ScheduleClient, bot: Bot | None = None) -> None:
    from . import get_active_bot

    bot = bot or get_active_bot()
    if bot is None:
        return
    data = await api.request("GET", "verifications")
    try:
        if data.get("schema_version") != 1 or not isinstance(data.get("checks"), list):
            raise ValueError("invalid checks")
        checks = [MembershipCheck.model_validate(value) for value in data["checks"]]
    except (ValueError, TypeError) as error:
        raise ScheduleApiError(502, "invalid_response") from error
    for check in checks:
        group_id, user_id = int(check.group_id), int(check.qq_number)
        if group_id not in api.config.website_notification_group_ids:
            continue
        try:
            member = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=True)
            await api.request("POST", "verifications", json=dict(
                action="membership", verification_id=check.id, group_id=check.group_id, qq_number=check.qq_number,
                member=int(member.user_id) == user_id, joined_at=max(0, int(getattr(member, "join_time", 0) or 0)),
            ))
        except Exception as error:
            logger.warning("网站领取资格核验未完成：error_type={}", type(error).__name__)
