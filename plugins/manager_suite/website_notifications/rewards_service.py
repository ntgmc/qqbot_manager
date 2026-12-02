from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from nonebot import logger
from pydantic import BaseModel, Field

from plugins.bot_core.interaction import InputError
from .rewards_store import RewardStore
from .schedule_client import ScheduleApiError, ScheduleClient


class RewardItem(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{1,120}$")
    name: str = Field(min_length=1, max_length=200)
    gift_pack_version_id: str | None = Field(max_length=128)


class RewardCampaign(BaseModel):
    group_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    campaign_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    item_code: str = Field(pattern=r"^[A-Za-z0-9_-]{1,120}$")
    quantity: int = Field(ge=1, le=10000)
    validity_days: int = Field(ge=0, le=3650)
    gift_pack_version_id: str | None = Field(max_length=128)
    min_join_days: int = Field(ge=0, le=36500)
    joined_before: datetime | None
    ends_at: datetime | None
    enabled: bool


def parse_reward_amounts(quantity: str, validity: str) -> tuple[int, int]:
    if not quantity.isascii() or not quantity.isdecimal() or not 1 <= int(quantity) <= 10000:
        raise InputError("数量必须为 1 到 10000 的整数。")
    if validity == "永久":
        days = 0
    elif validity.isascii() and validity.isdecimal() and 1 <= int(validity) <= 3650:
        days = int(validity)
    else:
        raise InputError("有效期请填写 1 到 3650 的天数，或填写 永久。")
    return int(quantity), days


class RewardService:
    def __init__(self, api: ScheduleClient, store: RewardStore):
        self.api = api
        self.store = store

    async def items(self) -> list[RewardItem]:
        data = await self.api.request("GET", "reward-items")
        try:
            if data.get("schema_version") != 1 or not isinstance(data.get("items"), list):
                raise ValueError("invalid items")
            return [RewardItem.model_validate(item) for item in data["items"]]
        except (ValueError, TypeError) as error:
            raise ScheduleApiError(502, "invalid_response") from error

    async def campaigns(self, group_id: int, campaign_id: str | None = None) -> list[dict]:
        params = {"group_id": str(group_id)}
        if campaign_id is not None:
            params["campaign_id"] = campaign_id
        data = await self.api.request("GET", "reward-campaigns", params=params)
        try:
            if data.get("schema_version") != 1 or not isinstance(data.get("campaigns"), list):
                raise ValueError("invalid campaigns")
            result = []
            for value in data["campaigns"]:
                campaign = RewardCampaign.model_validate(value)
                if campaign.group_id != str(group_id) or (campaign_id and campaign.campaign_id != campaign_id):
                    raise ValueError("campaign outside requested group")
                row = campaign.model_dump(exclude={"item_code", "quantity", "validity_days", "gift_pack_version_id"})
                row["reward"] = campaign.model_dump(include={"item_code", "quantity", "validity_days", "gift_pack_version_id"})
                for field in ("joined_before", "ends_at"):
                    date = getattr(campaign, field)
                    if date is not None and date.tzinfo is None:
                        raise ValueError("missing timezone")
                    row[field] = int(date.timestamp()) if date is not None else None
                result.append(row)
            return result
        except (ValueError, TypeError) as error:
            raise ScheduleApiError(502, "invalid_response") from error

    async def reward(self, code: str, quantity: str, validity: str) -> dict:
        count, days = parse_reward_amounts(quantity, validity)
        item = next((item for item in await self.items() if item.code == code), None)
        if item is None:
            raise InputError("道具不存在或当前不可发放。发送 网站道具 查看可用代码。")
        return dict(item_code=item.code, quantity=count, validity_days=days,
                    gift_pack_version_id=item.gift_pack_version_id)

    async def deliver(self, row: dict) -> dict:
        if row["status"] == "sent":
            return row
        if int(row["group_id"]) not in self.api.config.website_notification_group_ids:
            return row
        try:
            data = await self.api.request("POST", "rewards", json=json.loads(row["payload"]))
            if (data.get("schema_version") != 1 or data.get("delivery_id") != row["id"]
                    or not isinstance(data.get("user_id"), str) or not data["user_id"]
                    or not isinstance(data.get("grant_id"), str) or not data["grant_id"]):
                raise ScheduleApiError(502, "invalid_response")
        except ScheduleApiError as error:
            retryable = error.retryable or error.code in {"account_not_bound", "account_unavailable", "binding_changed"}
            delay = max(15, int(error.retry_after or min(3600, 15 * 2 ** min(row["attempts"], 8))))
            # Unbound QQs are checked each minute so new bindings receive their rewards promptly.
            if error.code == "account_not_bound":
                delay = 60
            await self.store.update(row["id"], status="pending" if retryable else "failed",
                                    next_attempt_at=int(time.time()) + delay, error_code=error.code or f"http_{error.status}")
        else:
            await self.store.update(row["id"], status="sent", next_attempt_at=0, website_user_id=data["user_id"])
        return await self.store.delivery(row["id"])

    async def retry_user(self, group_id: int, user_id: int) -> list[dict]:
        rows = await self.store.history(group_id, user_id)
        return [await self.deliver(row) for row in rows if row["status"] != "sent"]

    async def run(self) -> None:
        from .web_verification import poll_membership_checks, process_verification_messages

        while True:
            try:
                await process_verification_messages(self.api, self.store)
                await poll_membership_checks(self.api)
            except Exception as error:
                logger.warning("网站领取资格轮询失败：error_type={}", type(error).__name__)
            try:
                for row in await self.store.ready(int(time.time())):
                    if int(row["group_id"]) in self.api.config.website_notification_group_ids:
                        await self.deliver(row)
                    else:
                        await self.store.update(row["id"], status="pending", next_attempt_at=int(time.time()) + 3600,
                                                error_code="group_disabled")
            except Exception as error:
                logger.warning("网站奖励补发失败：error_type={}", type(error).__name__)
            await asyncio.sleep(self.api.config.website_qqbot_poll_interval_seconds)


def delivery_message(row: dict) -> str:
    if row["status"] == "sent":
        return f"已到账，网站账号 ID：{row['website_user_id']}"
    if row["error_code"] == "account_not_bound":
        return "奖励已保留，请在网站完成 QQ 验证并绑定，绑定后自动补发。"
    if row["status"] == "failed":
        return f"发放未完成（{row['error_code']}），请联系维护者核对后发送 补发网站奖励。"
    return "奖励已保留，网站恢复可用后自动补发。发送 网站奖励 可查看记录。"
