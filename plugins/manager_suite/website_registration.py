from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlparse

import httpx
from nonebot import get_driver, logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from plugins.bot_core.config import Config
from plugins.bot_core.database import plugin_config
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import format_timestamp, mark_bot_command_handled


WEBSITE_REGISTRATION_COMMAND = "内测注册"


class WebsiteRegistrationError(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class WebsiteRegistrationInvitation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1]
    status: Literal["created", "active", "renewed", "bound"]
    invitation_code: str | None = Field(default=None, min_length=1, max_length=128)
    expires_at: datetime | None = None
    registration_url: str | None = None

    @field_validator("invitation_code")
    @classmethod
    def normalize_invitation_code(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("expires_at", mode="before")
    @classmethod
    def require_rfc3339_timestamp(cls, value: object) -> object:
        if value is None:
            return value
        if not isinstance(value, str):
            raise ValueError("expires_at must be an RFC 3339 string")
        return value

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must include a timezone")
        return value.astimezone(timezone.utc)

    @field_validator("registration_url")
    @classmethod
    def validate_registration_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or any(character.isspace() for character in value)
        ):
            raise ValueError("registration_url must be an HTTPS URL")
        return value

    @model_validator(mode="after")
    def validate_payload(self) -> "WebsiteRegistrationInvitation":
        if self.status == "bound":
            if any(value is not None for value in (self.invitation_code, self.expires_at, self.registration_url)):
                raise ValueError("bound response must not expose invitation data")
            return self
        if self.invitation_code is None or self.expires_at is None or self.registration_url is None:
            raise ValueError("active response is incomplete")
        parsed = urlparse(self.registration_url)
        if parsed.query or parsed.fragment != f"invite={self.invitation_code}":
            raise ValueError("registration_url must carry the invitation in its fragment")
        return self


class WebsiteRegistrationService:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client

    async def user_is_test_group_member(self, bot: Bot, user_id: int) -> bool:
        group_id = self.config.website_registration_group_id
        if group_id is None:
            raise WebsiteRegistrationError("内测群配置缺失。联系维护者处理。")

        checked = False
        try:
            member = await bot.get_group_member_info(
                group_id=group_id,
                user_id=user_id,
                no_cache=True,
            )
        except Exception:
            pass
        else:
            checked = True
            if int(getattr(member, "user_id", -1)) == user_id:
                return True

        try:
            members = await bot.get_group_member_list(
                group_id=group_id,
                no_cache=True,
            )
        except Exception as error:
            if not checked:
                raise WebsiteRegistrationError("暂时无法确认你是否仍在内测群。稍后再试。") from error
        else:
            checked = True
            if any(int(getattr(member, "user_id", -1)) == user_id for member in members):
                return True

        if not checked:
            raise WebsiteRegistrationError("暂时无法确认你是否仍在内测群。稍后再试。")
        return False

    async def issue_invitation(self, user_id: int) -> WebsiteRegistrationInvitation:
        token = self.config.website_events_token
        if token is None:
            raise WebsiteRegistrationError("网站内测注册尚未配置完成。联系维护者处理。")
        try:
            response = await self.client.post(
                self.config.website_registration_url,
                headers={
                    "Authorization": f"Bearer {token.get_secret_value()}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json={"qq_number": str(user_id)},
            )
        except httpx.HTTPError as error:
            raise WebsiteRegistrationError("暂时无法连接网站内测注册服务。稍后再试。") from error

        if response.status_code == 429:
            raise WebsiteRegistrationError("网站内测注册请求过于频繁。稍后再试。")
        if response.status_code in {401, 403}:
            logger.error(
                "网站内测注册鉴权失败：status_code={}",
                response.status_code,
            )
            raise WebsiteRegistrationError("网站内测注册服务暂不可用。联系维护者处理。")
        if response.status_code >= 500:
            raise WebsiteRegistrationError("网站内测注册服务暂不可用。稍后再试。")
        if response.status_code not in {200, 201}:
            raise WebsiteRegistrationError("网站内测注册请求被拒绝。联系维护者核查。")

        try:
            return WebsiteRegistrationInvitation.model_validate(response.json())
        except (TypeError, ValueError) as error:
            raise WebsiteRegistrationError("网站内测注册服务返回了无效结果。联系维护者核查。") from error


def format_registration_result(
    result: WebsiteRegistrationInvitation,
    timezone_name: str,
) -> str:
    if result.status == "bound":
        return "你的 QQ 已绑定网站账号，无需重复注册。"
    assert result.invitation_code is not None
    assert result.expires_at is not None
    assert result.registration_url is not None
    status_text = {
        "created": "已生成",
        "active": "仍在有效期内，已取回",
        "renewed": "已重新生成",
    }[result.status]
    expires_at = format_timestamp(
        int(result.expires_at.timestamp()),
        timezone_name,
    )
    return (
        f"内测注册邀请码{status_text}。\n"
        f"注册链接（有效期至 {expires_at}）：\n{result.registration_url}\n"
        f"邀请码：{result.invitation_code}\n"
        "请使用此邀请码注册网站账号，注册成功后会自动绑定 QQ 并发放新人内测道具。"
    )


driver = get_driver()
website_registration_commands = on_message(priority=7, block=False)
website_registration_client: httpx.AsyncClient | None = None
website_registration_service: WebsiteRegistrationService | None = None


def _is_registration_request(event: MessageEvent) -> bool:
    return event.get_plaintext().strip() == WEBSITE_REGISTRATION_COMMAND


@website_registration_commands.handle()
async def handle_website_registration_command(
    bot: Bot,
    event: MessageEvent,
) -> None:
    if getattr(event.data, "message_scene", None) not in {"friend", "temp"}:
        return
    if not plugin_config.website_registration_enabled or not _is_registration_request(event):
        return
    if not await response_blocks.allows_response(bot, event):
        return
    mark_bot_command_handled(event)
    setattr(event, "_website_registration_handled", True)

    service = website_registration_service
    if service is None:
        await bot.send_private_message(
            user_id=int(event.get_user_id()),
            message="网站内测注册服务仍在启动。稍后再试。",
        )
        return

    user_id = int(event.get_user_id())
    try:
        if not await service.user_is_test_group_member(bot, user_id):
            message = "只有指定内测群的当前成员才能申请注册邀请码。"
        else:
            result = await service.issue_invitation(user_id)
            message = format_registration_result(result, plugin_config.timezone)
    except WebsiteRegistrationError as error:
        logger.warning(
            "处理网站内测注册失败：user_id={}, reason={}",
            user_id,
            error.reason,
        )
        message = error.reason
    except Exception:
        logger.exception("处理网站内测注册失败：user_id={}", user_id)
        message = "网站内测注册处理失败。稍后再试。"
    await bot.send_private_message(user_id=user_id, message=message)


@driver.on_startup
async def start_website_registration() -> None:
    global website_registration_client, website_registration_service

    if not plugin_config.website_registration_enabled:
        logger.info("网站内测注册未启用")
        return
    website_registration_client = httpx.AsyncClient(
        timeout=plugin_config.website_request_timeout_seconds,
        follow_redirects=False,
        headers={
            "Accept": "application/json",
            "User-Agent": "qqbot-manager/website-registration",
        },
    )
    website_registration_service = WebsiteRegistrationService(
        plugin_config,
        website_registration_client,
    )
    logger.info(
        "网站内测注册已启动：group_id={}",
        plugin_config.website_registration_group_id,
    )


@driver.on_shutdown
async def stop_website_registration() -> None:
    global website_registration_client, website_registration_service

    if website_registration_client is not None:
        await website_registration_client.aclose()
        website_registration_client = None
    website_registration_service = None
