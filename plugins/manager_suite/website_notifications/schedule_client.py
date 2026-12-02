from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from datetime import datetime
from typing import Literal
from urllib.parse import urlparse, urlunsplit

import httpx
from pydantic import BaseModel, Field, StrictBool, field_validator

from plugins.bot_core.config import Config
from . import _parse_retry_after


class ScheduleApiError(RuntimeError):
    def __init__(self, status: int, code: str = "", *, retry_after: float | None = None):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.code = code
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status in {0, 429} or self.status >= 500 or self.code == "operation_in_progress"


class Profile(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    display_name: str
    status: str


class BindingStatus(BaseModel):
    schema_version: Literal[1]
    binding_id: str = Field(min_length=1, max_length=128)
    notifications_enabled: StrictBool


class Account(BindingStatus):
    profiles: list[Profile]


class Notification(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    binding_id: str = Field(min_length=1, max_length=128)
    qq_number: str = Field(pattern=r"^[1-9][0-9]{4,11}$")
    profile_id: str = Field(min_length=1, max_length=128)
    profile_name: str
    result_id: str = Field(min_length=1, max_length=128)
    title: str
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("created_at must include a timezone")
        return value


class NotificationPage(BaseModel):
    schema_version: Literal[1]
    notifications: list[Notification] = Field(max_length=100)
    has_more: StrictBool
    next_cursor: str | None


class MaaExport(BaseModel):
    result: dict
    result_id: str
    filename: str
    consumed_coupon: StrictBool

    def content(self, expected_result_id: str) -> bytes:
        if (
            self.result_id != expected_result_id
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,180}\.json", self.filename)
            or not isinstance(self.result.get("plans"), list)
            or not self.result["plans"]
            or any(not isinstance(plan, dict) for plan in self.result["plans"])
        ):
            raise ScheduleApiError(422, "maa_export_result_invalid")
        try:
            return json.dumps(self.result, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
        except (ValueError, TypeError) as error:
            raise ScheduleApiError(422, "maa_export_result_invalid") from error


class ScheduleClient:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        parsed = urlparse(config.website_events_url)
        self.base_url = urlunsplit((parsed.scheme, parsed.netloc, "/api/integrations/qqbot/", "", ""))
        self._requests: deque[float] = deque()
        self._budget_lock = asyncio.Lock()
        self._blocked_until = 0.0

    async def request(self, method: str, path: str, **kwargs: object) -> dict:
        # Polling and commands share the website's 120 requests/minute quota.
        async with self._budget_lock:
            now = time.monotonic()
            while self._requests and self._requests[0] <= now - 60:
                self._requests.popleft()
            delay = self._blocked_until - now
            if len(self._requests) >= 100:
                delay = max(delay, self._requests[0] + 60 - now)
            if delay > 0:
                raise ScheduleApiError(429, "rate_limited", retry_after=delay)
            self._requests.append(now)
        assert self.config.website_qqbot_token is not None
        try:
            response = await self.client.request(
                method, self.base_url + path,
                headers={"Authorization": f"Bearer {self.config.website_qqbot_token.get_secret_value()}"},
                **kwargs,
            )
        except httpx.HTTPError as error:
            raise ScheduleApiError(0, "network_error") from error
        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            if retry_after is None:
                retry_after = 60
            self._blocked_until = max(self._blocked_until, time.monotonic() + retry_after)
            raise ScheduleApiError(429, "rate_limited", retry_after=retry_after)
        try:
            data = response.json()
        except ValueError as error:
            if not response.is_success:
                raise ScheduleApiError(response.status_code) from error
            raise ScheduleApiError(502, "invalid_response") from error
        if not response.is_success:
            code = str(data.get("code", "")) if isinstance(data, dict) else ""
            if not code and isinstance(data, dict) and "轮班" in str(data.get("error", "")):
                code = "rotation_result"
            raise ScheduleApiError(response.status_code, code)
        if not isinstance(data, dict):
            raise ScheduleApiError(502, "invalid_response")
        return data

    async def account(self, user_id: int) -> Account:
        data = await self.request("GET", "account", params={"qq_number": str(user_id)})
        try:
            return Account.model_validate(data)
        except ValueError as error:
            raise ScheduleApiError(502, "invalid_response") from error

    async def binding_status(self, method: str, path: str, body: dict) -> BindingStatus:
        data = await self.request(method, path, json=body)
        try:
            return BindingStatus.model_validate(data)
        except ValueError as error:
            raise ScheduleApiError(502, "invalid_response") from error

    async def export(self, user_id: int, binding_id: str, profile_id: str, result_id: str,
                     key: str, *, automatic: bool = False, use_coupon: bool = False) -> MaaExport:
        body = dict(qq_number=str(user_id), binding_id=binding_id, profile_id=profile_id,
                    result_id=result_id, idempotency_key=key, automatic=automatic)
        if use_coupon:
            if automatic:
                raise ValueError("Automatic exports cannot consume coupons")
            body["use_coupon"] = True
        data = await self.request("POST", "maa-export", json=body)
        try:
            result = MaaExport.model_validate(data)
        except ValueError as error:
            raise ScheduleApiError(502, "invalid_response") from error
        result.content(result_id)
        if result.consumed_coupon and not use_coupon:
            raise ScheduleApiError(502, "unexpected_coupon_consumption")
        return result
