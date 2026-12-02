from __future__ import annotations

import asyncio
import json
import time

from nonebot import logger
from nonebot.adapters.milky import Bot

from plugins.bot_core.config import Config
from plugins.bot_core.database import Database
from . import get_active_bot, website_user_is_member, WebsiteFeedError
from .schedule_client import Account, MaaExport, NotificationPage, ScheduleApiError, ScheduleClient


CANCEL_CODES = {"account_not_bound", "account_unavailable", "binding_changed", "notifications_disabled", "website_membership_required"}


async def require_website_membership(bot: Bot, user_id: int, config: Config) -> None:
    try:
        member = await website_user_is_member(bot, user_id, config)
    except WebsiteFeedError as error:
        raise ScheduleApiError(503, "website_membership_unavailable") from error
    if not member:
        raise ScheduleApiError(403, "website_membership_required")


def export_note(error: ScheduleApiError, profile_id: str, result_id: str) -> str | None:
    if error.retryable:
        return None
    if error.code == "maa_export_coupon_required":
        return f"下载 JSON 需要 1 张 MAA 导出体验券。发送 下载排班 {profile_id} {result_id}，按提示确认。"
    if error.code == "rotation_result":
        return "这是轮班制排班，请到网站查看。"
    if error.code == "maa_export_result_invalid" or error.status == 422:
        return "排班 JSON 校验未通过，请到网站查看或重新生成排班。"
    if error.status == 404:
        return "该排班结果或档案已不可用，请到网站查看。"
    if error.status in {400, 403, 409} and error.code not in CANCEL_CODES:
        if error.code in {"unauthorized", "forbidden"} or not error.code:
            return None
        return "当前档案暂不能下载 JSON，请到网站查看。"
    return None


class ScheduleService:
    def __init__(self, api: ScheduleClient, database: Database):
        self.api = api
        self.database = database
        self._delivery_lock = asyncio.Lock()
        self._cursor: str | None = None

    async def poll_once(self) -> None:
        await self.database.prune_schedule_notifications(now=int(time.time()))
        seen: set[str] = set()
        for _ in range(10):
            params: dict[str, object] = {"limit": 50}
            if self._cursor:
                params["cursor"] = self._cursor
            data = await self.api.request("GET", "notifications", params=params)
            try:
                page = NotificationPage.model_validate(data)
            except ValueError as error:
                raise ScheduleApiError(502, "invalid_response") from error
            items = []
            for notification in page.notifications:
                item = notification.model_dump(mode="json")
                item["created_at"] = int(notification.created_at.timestamp())
                items.append(item)
            await self.database.ingest_schedule_notifications(items)
            if not page.has_more:
                self._cursor = None
                return
            if not page.next_cursor or page.next_cursor == self._cursor or page.next_cursor in seen:
                self._cursor = None
                raise ScheduleApiError(502, "invalid_cursor")
            seen.add(page.next_cursor)
            self._cursor = page.next_cursor

    async def check_account(self, bot: Bot, user_id: int, binding_id: str, profile_id: str) -> Account:
        await require_website_membership(bot, user_id, self.api.config)
        account = await self.api.account(user_id)
        if account.binding_id != binding_id:
            raise ScheduleApiError(409, "binding_changed")
        if not account.notifications_enabled:
            raise ScheduleApiError(403, "notifications_disabled")
        if not any(profile.id == profile_id and profile.status == "active" for profile in account.profiles):
            raise ScheduleApiError(403, "account_unavailable")
        return account

    async def upload(self, bot: Bot, user_id: int, result: MaaExport) -> None:
        if not self.api.config.website_schedule_enabled:
            raise ScheduleApiError(503, "feature_disabled")
        await require_website_membership(bot, user_id, self.api.config)
        await asyncio.wait_for(
            bot.upload_private_file(user_id=user_id, raw=result.content(result.result_id), file_name=result.filename),
            timeout=max(30, self.api.config.website_request_timeout_seconds),
        )

    async def _deliver(self, bot: Bot, row: dict) -> None:
        item = json.loads(row["payload"])
        notification_id = item["id"]
        user_id = int(item["qq_number"])
        profile_id, result_id = item["profile_id"], item["result_id"]
        binding_id = item["binding_id"]
        note = row["export_note"]
        exported = None
        complete = row["text_sent"] and (row["file_sent"] or note is not None)
        if not complete:
            await self.check_account(bot, user_id, binding_id, profile_id)
            if not row["file_sent"] and note is None:
                try:
                    exported = await self.api.export(
                        user_id, binding_id, profile_id, result_id,
                        f"notify:{notification_id}", automatic=True,
                    )
                except ScheduleApiError as error:
                    if error.code in CANCEL_CODES:
                        raise
                    note = export_note(error, profile_id, result_id)
                    if note is None:
                        raise
                    await self.database.update_schedule_delivery(notification_id, export_note=note, text_sent=0)
                    row["text_sent"] = 0
            if not row["text_sent"]:
                await self.check_account(bot, user_id, binding_id, profile_id)
                message = (
                    f"📋 {item['profile_name'][:200]}排班已生成。\n{item['title'][:500]}\n"
                    f"档案 ID：{profile_id}\n结果 ID：{result_id}"
                )
                if note is not None:
                    message += f"\n{note}"
                else:
                    message += f"\n下载排班 {profile_id} {result_id}"
                message += "\n网站账号 | 关闭排班通知"
                await asyncio.wait_for(bot.send_private_message(user_id=user_id, message=message), timeout=30)
                await self.database.update_schedule_delivery(notification_id, text_sent=1)
            if not row["file_sent"] and note is None:
                await self.check_account(bot, user_id, binding_id, profile_id)
                assert exported is not None
                await self.upload(bot, user_id, exported)
                await self.database.update_schedule_delivery(notification_id, file_sent=1)
        try:
            data = await self.api.request("POST", "notifications/ack", json={
                "qq_number": str(user_id), "notification_id": notification_id,
            })
            if data.get("schema_version") != 1 or data.get("status") != "acknowledged":
                raise ScheduleApiError(502, "invalid_response")
        except ScheduleApiError as error:
            if error.status == 404 or error.code in CANCEL_CODES:
                await self.database.update_schedule_delivery(notification_id, status="cancelled")
                return
            raise
        await self.database.update_schedule_delivery(notification_id, status="sent")

    async def deliver_once(self, bot: Bot | None = None, *, now: int | None = None) -> None:
        async with self._delivery_lock:
            if not self.api.config.website_schedule_enabled:
                return
            bot = bot or get_active_bot()
            if bot is None:
                return
            current = int(time.time()) if now is None else now
            for row in await self.database.ready_schedule_notifications(now=current):
                try:
                    await self._deliver(bot, row)
                except Exception as error:
                    if isinstance(error, ScheduleApiError) and error.code in CANCEL_CODES:
                        await self.database.update_schedule_delivery(row["id"], status="cancelled")
                        continue
                    delay = min(1800, 5 * 2 ** min(row["attempts"], 9))
                    if isinstance(error, ScheduleApiError) and error.retry_after is not None:
                        delay = max(delay, error.retry_after)
                    await self.database.update_schedule_delivery(
                        row["id"], attempts=row["attempts"] + 1,
                        next_attempt_at=int(time.time() + delay),
                    )
                    logger.warning("个人排班投递失败：error_type={}", type(error).__name__)

    async def run(self) -> None:
        failures = 0
        while True:
            delay = self.api.config.website_qqbot_poll_interval_seconds
            try:
                await self.poll_once()
                failures = 0
            except Exception as error:
                failures += 1
                delay = min(900, 15 * 2 ** min(failures - 1, 6))
                if isinstance(error, ScheduleApiError) and error.retry_after is not None:
                    delay = max(delay, error.retry_after)
                logger.warning("个人排班通知轮询失败：error_type={}", type(error).__name__)
            try:
                await self.deliver_once()
            except Exception as error:
                logger.warning("个人排班队列处理失败：error_type={}", type(error).__name__)
            await asyncio.sleep(delay)
