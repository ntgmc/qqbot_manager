from __future__ import annotations

import asyncio
import contextlib
import math
import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlparse

import httpx
from markdown_it import MarkdownIt
from nonebot import get_bots, get_driver, logger, on_message
from nonebot.adapters.milky import Bot, Message
from nonebot.adapters.milky.event import GroupMessageEvent
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from plugins.bot_core.messages import Markdown, render_message, render_text_panel

from plugins.bot_core.config import Config
from plugins.bot_core.database import Database, plugin_config, store
from plugins.bot_core.notifications import send_owner_alert
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import (
    build_group_user_reply,
    format_date,
    format_timestamp,
    mark_bot_command_handled,
)


EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CURSOR_PATTERN = re.compile(r"^\d+$")
SUMMARY_TRUNCATION_SUFFIX = "……（完整内容见网站更新日志）"
STATUS_FAILURE_ALERT_THRESHOLD = 3
WEBSITE_STATUS_COMMANDS = frozenset({"网站状态", "服务状态"})
STATUS_PRESENTATION = {
    "available": (
        "状态：正常",
        "服务资源充足，可正常处理请求。",
    ),
    "scaling": (
        "状态：正在扩容",
        "服务正在自动扩容，新增 Worker 将继续处理排队任务。",
    ),
    "busy": (
        "状态：可用，处理较慢",
        "服务可用，处理能力略有下降。",
    ),
    "congested": (
        "状态：服务繁忙",
        "服务可用，处理时间可能延长。",
    ),
    "overloaded": (
        "状态：排队过多",
        "排队任务已超过 20 个，等待时间明显增加。",
    ),
    "unavailable": (
        "状态：不可用",
        "服务暂不可用。",
    ),
}


class WebsiteFeedError(RuntimeError):
    def __init__(self, reason: str, *, retry_after: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class WebsiteStatusError(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class WebsiteEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=128)
    type: Literal["announcement.published", "release.published"]
    title: str = Field(min_length=1, max_length=120)
    summary: str | None = Field(default=None, max_length=500)
    markdown: str | None = Field(default=None, max_length=5000)
    url: str
    published_at: datetime
    version: str | None = Field(default=None, max_length=64)

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        value = value.strip()
        if not EVENT_ID_PATTERN.fullmatch(value):
            raise ValueError("invalid event id")
        return value

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("empty event title")
        return value

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("markdown")
    @classmethod
    def validate_markdown(cls, value: str | None) -> str | None:
        if value is not None and re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value):
            raise ValueError("invalid Markdown control character")
        return value if value and value.strip() else None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("event URL must be an absolute HTTPS URL")
        return value

    @field_validator("published_at", mode="before")
    @classmethod
    def require_rfc3339_timestamp(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("published_at must be an RFC 3339 string")
        return value

    @field_validator("published_at")
    @classmethod
    def validate_published_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("published_at must include a timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_version(self) -> "WebsiteEvent":
        if self.type == "release.published":
            if self.version is None or not self.version.strip():
                raise ValueError("release event requires version")
            self.version = self.version.strip()
        elif self.version is not None:
            raise ValueError("announcement event must not include version")
        return self

    def as_database_record(self) -> dict[str, object]:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "summary": self.summary,
            "markdown": self.markdown,
            "url": self.url,
            "version": self.version,
            "published_at": int(self.published_at.timestamp()),
        }


class WebsiteFeedPage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1]
    events: list[WebsiteEvent] = Field(max_length=100)
    next_cursor: str
    has_more: bool

    @field_validator("next_cursor")
    @classmethod
    def validate_cursor(cls, value: str) -> str:
        if not CURSOR_PATTERN.fullmatch(value):
            raise ValueError("invalid next cursor")
        return value

    @model_validator(mode="after")
    def validate_page(self) -> "WebsiteFeedPage":
        ids = [event.id for event in self.events]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate event id in page")
        if self.has_more and not self.events:
            raise ValueError("has_more page must contain events")
        return self


class WebsiteStatusQueue(BaseModel):
    model_config = ConfigDict(extra="ignore")

    queued: int = Field(ge=0)
    running: int = Field(ge=0)
    queue_limit: int = Field(ge=0)
    worker_concurrency: int = Field(ge=0)
    worker_instances: int = Field(ge=0)


class WebsiteStatusIncident(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1, max_length=160)
    impact: Literal["minor", "major", "critical"]
    status: Literal["investigating", "identified", "monitoring", "resolved"]


class WebsiteStatus(BaseModel):
    model_config = ConfigDict(extra="ignore")

    generated_at: datetime
    status: Literal[
        "available",
        "scaling",
        "busy",
        "congested",
        "overloaded",
        "unavailable",
    ]
    queue: WebsiteStatusQueue | None
    incidents: list[WebsiteStatusIncident] = Field(default_factory=list)

    @field_validator("generated_at", mode="before")
    @classmethod
    def require_rfc3339_timestamp(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("generated_at must be an RFC 3339 string")
        return value

    @field_validator("generated_at")
    @classmethod
    def validate_generated_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generated_at must include a timezone")
        return value.astimezone(timezone.utc)


def _compact_summary(
    value: str | None, limit: int = 300, *, preserve_whitespace: bool = False,
) -> str | None:
    if value is None:
        return None
    compacted = value.strip() if preserve_whitespace else re.sub(r"\s+", " ", value).strip()
    if len(compacted) <= limit:
        return compacted or None
    return compacted[:limit - len(SUMMARY_TRUNCATION_SUFFIX)] + SUMMARY_TRUNCATION_SUFFIX


def _format_announcement_url(value: object) -> str:
    url = str(value)
    parsed = urlparse(url)
    if (
        parsed.hostname == "maatool.com"
        and (
            parsed.path == "/announcements"
            or (
                parsed.path in {"", "/"}
                and parsed.fragment.startswith("announcement-")
            )
        )
    ):
        query = [("section", "announcements")]
        query.extend(
            (key, value)
            for key, value in parse_qsl(parsed.query)
            if key != "section"
        )
        return parsed._replace(path="/v2", query=urlencode(query)).geturl()
    return url


def format_website_notification(event: dict[str, object], timezone_name: str) -> str:
    summary = _compact_summary(
        None if event.get("summary") is None else str(event["summary"])
    )
    lines: list[str]
    if event["event_type"] == "announcement.published":
        lines = ["📢 【网站新公告】", str(event["title"])]
        if summary:
            lines.append(summary)
        published_at = format_timestamp(int(event["published_at"]), timezone_name)
        url = _format_announcement_url(event["url"])
        lines.extend([f"发布时间：{published_at}", f"详情：{url}"])
    else:
        lines = [
            f"📦 【网站新版本】{event['version']}",
            str(event["title"]),
        ]
        if summary:
            lines.append(summary)
        published_at = format_date(int(event["published_at"]), timezone_name)
        lines.extend([f"发布时间：{published_at}", f"更新日志：{event['url']}"])
    return "\n".join(lines)


def _format_plain_website_summary(summary: str) -> str:
    suffix = ""
    if summary.endswith(SUMMARY_TRUNCATION_SUFFIX):
        summary = summary.removesuffix(SUMMARY_TRUNCATION_SUFFIX)
        suffix = f"\n\n{SUMMARY_TRUNCATION_SUFFIX}"
    groups: dict[str | None, list[str]] = {}
    category: str | None = None
    for item in re.split(r"[\n；;]+", summary):
        item = item.strip()
        if not item:
            continue
        label = re.match(
            r"^(?:【([^】\n]+)】|([\u4e00-\u9fff][\u4e00-\u9fff A-Za-z0-9/-]{0,19})[：:])\s*(.*)$",
            item,
        )
        if label:
            category = (label[1] or label[2]).strip()
            item = label[3].strip()
        if item:
            # ponytail: 无标签时只按开头动词分组；复杂分类由网站提供 Markdown。
            inferred = next(
                (word for word in ("新增", "优化", "修复", "调整", "移除") if item.startswith(word)),
                None,
            )
            groups.setdefault(category or inferred, []).append(item)
    sections = []
    for heading, items in groups.items():
        lines = [f"### {heading}", ""] if heading else []
        lines.extend(f"- {item}" for item in items)
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + suffix


def format_website_notification_markdown(event: dict[str, object]) -> str:
    title = re.sub(r"([\\`*_{}\[\]<>()#+.!|~-])", r"\\\1", str(event["title"]))
    sections = [f"# {title}"]
    markdown = event.get("markdown")
    if isinstance(markdown, str) and markdown.strip():
        if event["event_type"] == "release.published":
            sections.append("## 更新内容")
        return "\n\n".join([*sections, markdown])
    summary = _compact_summary(
        None if event.get("summary") is None else str(event["summary"]),
        preserve_whitespace=True,
    )
    if summary:
        tokens = MarkdownIt("commonmark", {"html": False}).enable(
            ["table", "strikethrough"]
        ).parse(summary)
        plain_text = all(
            token.type in {"paragraph_open", "inline", "paragraph_close"}
            and all(
                child.type in {"text", "softbreak", "hardbreak"}
                for child in token.children or []
            )
            for token in tokens
        )
        if plain_text:
            summary = _format_plain_website_summary(summary)
        if event["event_type"] == "release.published":
            sections.append("## 更新内容")
        sections.append(summary)
    return "\n\n".join(sections)


def format_website_status(
    status: WebsiteStatus,
    timezone_name: str,
    *,
    heading: str = "🌐 【网站状态】",
) -> str:
    status_title, status_description = STATUS_PRESENTATION[status.status]
    lines = [
        heading,
        status_title,
        status_description,
    ]
    active_incidents = [
        incident for incident in status.incidents if incident.status != "resolved"
    ]
    if active_incidents:
        lines.append(
            "进行中事件："
            + "；".join(incident.title for incident in active_incidents[:3])
        )
    lines.append(
        "更新时间："
        + format_timestamp(int(status.generated_at.timestamp()), timezone_name)
    )
    return "\n".join(lines)


def get_active_bot() -> Bot | None:
    return next(
        (bot for bot in get_bots().values() if isinstance(bot, Bot)),
        None,
    )


async def website_user_is_member(bot: Bot, user_id: int, config: Config) -> bool:
    unknown = False
    for group_id in sorted(config.website_notification_group_ids):
        try:
            member = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=True)
            if int(member.user_id) == user_id:
                return True
        except Exception:
            try:
                members = await bot.get_group_member_list(group_id=group_id, no_cache=True)
            except Exception:
                unknown = True
            else:
                if any(int(member.user_id) == user_id for member in members):
                    return True
    if unknown:
        raise WebsiteFeedError("网站通知群成员状态暂时无法确认")
    return False


def matches_website_status_request(bot_id: int, event: object) -> bool:
    del bot_id
    get_plaintext = getattr(event, "get_plaintext", None)
    if not callable(get_plaintext):
        return False
    command = re.sub(r"\s+", "", str(get_plaintext())).strip()
    return command in WEBSITE_STATUS_COMMANDS


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, retry_at.timestamp() - time.time())


def _backoff(attempt: int, *, maximum: float) -> float:
    exponent = min(max(attempt - 1, 0), 10)
    base = min(30.0 * (2 ** exponent), maximum)
    return min(maximum, max(1.0, base * random.uniform(0.9, 1.1)))


class WebsiteNotificationService:
    def __init__(
        self,
        config: Config,
        database: Database,
        client: httpx.AsyncClient,
    ):
        self.config = config
        self.database = database
        self.client = client
        self.feed_failures = 0
        self.feed_failure_started_at: float | None = None
        self.feed_alerted = False
        self.feed_alert_failure_count = 0
        self.status_failures = 0
        self.status_alerted_group_ids: set[int] = set()

    async def fetch_page(self, cursor: str) -> WebsiteFeedPage:
        assert self.config.website_events_token is not None
        try:
            response = await self.client.get(
                self.config.website_events_url,
                params={"cursor": cursor, "limit": 100},
                headers={
                    "Authorization": (
                        "Bearer "
                        f"{self.config.website_events_token.get_secret_value()}"
                    )
                },
            )
        except httpx.HTTPError as error:
            raise WebsiteFeedError(type(error).__name__) from error

        if response.status_code == 429:
            raise WebsiteFeedError(
                "HTTP 429",
                retry_after=_parse_retry_after(response.headers.get("Retry-After")),
            )
        if response.status_code >= 500:
            raise WebsiteFeedError(f"HTTP {response.status_code}")
        if response.status_code != 200:
            raise WebsiteFeedError(f"HTTP {response.status_code}")

        try:
            page = WebsiteFeedPage.model_validate(response.json())
        except (ValueError, TypeError) as error:
            raise WebsiteFeedError("invalid response payload") from error

        if cursor == "latest":
            if page.events or page.has_more:
                raise WebsiteFeedError("latest cursor returned historical events")
            return page

        if not CURSOR_PATTERN.fullmatch(cursor):
            raise WebsiteFeedError("stored cursor is invalid")
        current_value = int(cursor)
        next_value = int(page.next_cursor)
        if next_value < current_value:
            raise WebsiteFeedError("next cursor moved backwards")
        if page.events and next_value == current_value:
            raise WebsiteFeedError("event page did not advance cursor")
        if not page.events and next_value != current_value:
            raise WebsiteFeedError("empty page advanced cursor")
        return page

    async def fetch_status(self) -> WebsiteStatus:
        try:
            response = await self.client.get(self.config.website_status_url)
        except httpx.HTTPError as error:
            raise WebsiteStatusError(type(error).__name__) from error

        if response.status_code not in {200, 503}:
            raise WebsiteStatusError(f"HTTP {response.status_code}")
        try:
            status = WebsiteStatus.model_validate(response.json())
        except (ValueError, TypeError) as error:
            raise WebsiteStatusError("invalid response payload") from error
        if (response.status_code == 503) != (status.status == "unavailable"):
            raise WebsiteStatusError("status response mismatch")
        return status

    async def poll_once(self) -> bool:
        cursor = await self.database.get_website_feed_cursor()
        request_cursor = "latest" if cursor is None else cursor
        page = await self.fetch_page(request_cursor)

        if cursor is None:
            await self.database.initialize_website_feed_cursor(page.next_cursor)
            return False

        await self.database.ingest_website_event_page(
            expected_cursor=cursor,
            next_cursor=page.next_cursor,
            events=[event.as_database_record() for event in page.events],
            group_ids=set(self.config.website_notification_group_ids),
        )
        return page.has_more

    async def _try_owner_alert(self, body: str) -> bool:
        if not self.config.website_operations_alerts_enabled:
            return False
        bot = get_active_bot()
        if bot is None:
            return False
        try:
            await send_owner_alert(bot, body)
        except Exception as error:
            logger.warning(
                "私聊主人发送网站通知运维告警失败：error_type={}",
                type(error).__name__,
            )
            return False
        return True

    async def record_feed_failure(self, error: WebsiteFeedError) -> float:
        self.feed_failures += 1
        now = time.monotonic()
        if self.feed_failure_started_at is None:
            self.feed_failure_started_at = now
        logger.warning(
            "拉取网站通知失败：attempt={}, reason={}",
            self.feed_failures,
            error.reason,
        )
        if not self.config.website_operations_alerts_enabled:
            self.feed_alerted = False
            self.feed_alert_failure_count = 0
        elif (
            self.feed_failures >= 5
            and not self.feed_alerted
            and now - self.feed_failure_started_at
            >= self.config.website_failure_alert_delay_seconds
        ):
            self.feed_alerted = await self._try_owner_alert(
                f"网站通知暂时无法同步，已连续重试 {self.feed_failures} 次。"
                f"Bot 到通知接口的访问异常，原因：{error.reason}。"
                "系统将继续重试，恢复后补发通知。"
            )
            if self.feed_alerted:
                self.feed_alert_failure_count = self.feed_failures

        delay = _backoff(self.feed_failures, maximum=900)
        if error.retry_after is not None:
            delay = min(900, max(delay, error.retry_after))
        return delay

    async def record_feed_success(self) -> None:
        had_failures = self.feed_failures
        self.feed_failures = 0
        self.feed_failure_started_at = None
        if not self.config.website_operations_alerts_enabled:
            self.feed_alerted = False
            self.feed_alert_failure_count = 0
        if self.feed_alerted:
            failure_count = max(had_failures, self.feed_alert_failure_count)
            recovered = await self._try_owner_alert(
                f"网站通知事件流已恢复，之前连续失败 {failure_count} 次。"
            )
            if recovered:
                self.feed_alerted = False
                self.feed_alert_failure_count = 0

    async def _send_status_group_message(
        self,
        group_ids: set[int],
        message: str,
    ) -> set[int]:
        bot = get_active_bot()
        if bot is None:
            return set()

        sent: set[int] = set()
        for group_id in sorted(group_ids):
            try:
                await bot.send_group_message(group_id=group_id, message=message)
            except Exception as error:
                logger.warning(
                    "发送网站状态告警失败：group_id={}, error_type={}",
                    group_id,
                    type(error).__name__,
                )
                continue
            sent.add(group_id)
        return sent

    async def _alert_status_groups(self, message: str) -> None:
        configured_group_ids = set(self.config.website_notification_group_ids)
        self.status_alerted_group_ids.intersection_update(configured_group_ids)
        pending = configured_group_ids - self.status_alerted_group_ids
        self.status_alerted_group_ids.update(
            await self._send_status_group_message(pending, message)
        )

    async def _recover_status_groups(self, status: WebsiteStatus) -> None:
        targets = self.status_alerted_group_ids & set(
            self.config.website_notification_group_ids
        )
        if not targets:
            return
        message = format_website_status(
            status,
            self.config.timezone,
            heading="✅ 【网站服务已恢复】",
        )
        self.status_alerted_group_ids.difference_update(
            await self._send_status_group_message(targets, message)
        )

    async def monitor_status_once(self) -> WebsiteStatus | None:
        if not self.config.website_status_alerts_enabled:
            self.status_failures = 0
            self.status_alerted_group_ids.clear()
        try:
            status = await self.fetch_status()
        except WebsiteStatusError as error:
            self.status_failures = 0
            logger.warning("获取网站状态失败：reason={}", error.reason)
            return None

        if not self.config.website_status_alerts_enabled:
            return status
        if status.status == "unavailable":
            self.status_failures += 1
            if self.status_failures >= STATUS_FAILURE_ALERT_THRESHOLD:
                await self._alert_status_groups(
                    format_website_status(
                        status,
                        self.config.timezone,
                        heading="⚠️ 【网站服务不可用】",
                    )
                )
        else:
            self.status_failures = 0
            await self._recover_status_groups(status)
        return status

    async def poll_loop(self) -> None:
        delay = 0.0
        while True:
            if delay:
                await asyncio.sleep(delay)
            try:
                has_more = await self.poll_once()
            except WebsiteFeedError as error:
                delay = await self.record_feed_failure(error)
                continue
            except Exception as error:
                delay = await self.record_feed_failure(
                    WebsiteFeedError(type(error).__name__)
                )
                continue

            await self.record_feed_success()
            delay = 0.0 if has_more else self.config.website_poll_interval_seconds

    async def status_loop(self) -> None:
        while True:
            await self.monitor_status_once()
            await asyncio.sleep(self.config.website_poll_interval_seconds)

    async def _build_message(self, event: dict[str, object]) -> Message:
        text = format_website_notification(event, self.config.timezone)

        lines = text.splitlines()
        return await render_message(
            "\n".join([lines[0], *lines[-2:]]) + "\n",
            Markdown(format_website_notification_markdown(event)),
            font_path=self.config.analysis_report_font_path,
            fallback=text,
        )

    async def deliver_once(self) -> int:
        bot = get_active_bot()
        if bot is None:
            return 0

        delivered = 0
        now = int(time.time())
        rows = await self.database.list_ready_website_deliveries(now=now)
        messages: dict[str, Message] = {}
        for row in rows:
            event_id = str(row["event_id"])
            group_id = int(row["group_id"])
            try:
                if event_id not in messages:
                    messages[event_id] = await self._build_message(row)
                await bot.send_group_message(
                    group_id=group_id,
                    message=messages[event_id],
                )
            except Exception as error:
                attempt = int(row["attempts"]) + 1
                delay = _backoff(attempt, maximum=1_800)
                attempts = await self.database.mark_website_delivery_failed(
                    event_id=event_id,
                    group_id=group_id,
                    next_attempt_at=now + int(delay),
                    error=type(error).__name__,
                )
                logger.warning(
                    "发送网站通知失败：event_id={}, group_id={}, attempt={}, "
                    "error_type={}",
                    event_id,
                    group_id,
                    attempts,
                    type(error).__name__,
                )
                if attempts == 5:
                    await self._try_owner_alert(
                        f"网站通知 {event_id} 已连续 5 次无法发送到群 "
                        f"{group_id}，系统将继续重试。"
                    )
                continue

            if await self.database.mark_website_delivery_sent(
                event_id=event_id,
                group_id=group_id,
                sent_at=now,
            ):
                delivered += 1
                logger.info(
                    "网站通知已发送：event_id={}, group_id={}",
                    event_id,
                    group_id,
                )
        return delivered

    async def delivery_loop(self) -> None:
        while True:
            try:
                await self.deliver_once()
            except Exception as error:
                logger.warning(
                    "处理网站通知投递队列失败：error_type={}",
                    type(error).__name__,
                )
            await asyncio.sleep(5)

    async def run(self) -> None:
        poll_task = asyncio.create_task(
            self.poll_loop(), name="qqbot-website-notification-poll"
        )
        delivery_task = asyncio.create_task(
            self.delivery_loop(), name="qqbot-website-notification-delivery"
        )
        status_task = asyncio.create_task(
            self.status_loop(), name="qqbot-website-status-monitor"
        )
        tasks = (poll_task, delivery_task, status_task)
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task


driver = get_driver()
website_status_commands = on_message(priority=7, block=False)
website_notification_task: asyncio.Task[None] | None = None
website_notification_client: httpx.AsyncClient | None = None
website_notification_service: WebsiteNotificationService | None = None


@website_status_commands.handle()
async def handle_website_status_command(
    bot: Bot,
    event: GroupMessageEvent,
) -> None:
    if not await response_blocks.allows_response(bot, event):
        return
    group_id = int(event.data.peer_id)
    if (
        not plugin_config.website_notifications_enabled
        or group_id not in plugin_config.website_notification_group_ids
        or not matches_website_status_request(int(bot.self_id), event)
    ):
        return
    mark_bot_command_handled(event)
    setattr(event, "_website_status_handled", True)

    service = website_notification_service
    if service is None:
        await bot.send(
            event,
            build_group_user_reply(
                int(event.get_user_id()),
                "网站状态监控仍在启动。稍后再试。",
            ),
        )
        return
    try:
        status = await service.fetch_status()
    except WebsiteStatusError as error:
        logger.warning(
            "群消息查询网站状态失败：group_id={}, reason={}",
            group_id,
            error.reason,
        )
        await bot.send(
            event,
            build_group_user_reply(
                int(event.get_user_id()),
                "暂时无法获取网站状态，请稍后再试。",
            ),
        )
        return
    await bot.send(
        event,
        build_group_user_reply(
            int(event.get_user_id()),
            await render_text_panel(format_website_status(status, plugin_config.timezone)),
        ),
    )


@driver.on_startup
async def start_website_notifications() -> None:
    global website_notification_client, website_notification_service
    global website_notification_task

    if website_notification_task is not None:
        return
    if not plugin_config.website_notifications_enabled:
        logger.info("网站公告与版本通知未启用")
        return

    await store.initialize()
    cancelled = await store.cancel_website_deliveries_outside_groups(
        set(plugin_config.website_notification_group_ids)
    )
    if cancelled:
        logger.info("已取消 {} 条不再属于目标群的网站通知投递", cancelled)

    website_notification_client = httpx.AsyncClient(
        timeout=plugin_config.website_request_timeout_seconds,
        follow_redirects=False,
        headers={
            "Accept": "application/json",
            "User-Agent": "qqbot-manager/website-notifications",
        },
    )
    website_notification_service = WebsiteNotificationService(
        plugin_config,
        store,
        website_notification_client,
    )
    await schedule.start_website_schedule(plugin_config, store, website_notification_client)
    website_notification_task = asyncio.create_task(
        website_notification_service.run(), name="qqbot-website-notifications"
    )
    logger.info(
        "网站公告、版本通知与状态监控已启动：target_groups={}, interval={}s",
        len(plugin_config.website_notification_group_ids),
        plugin_config.website_poll_interval_seconds,
    )


async def restart_website_notification_task() -> None:
    global website_notification_task

    if website_notification_service is None:
        return
    if website_notification_task is not None:
        website_notification_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await website_notification_task
    await store.cancel_website_deliveries_outside_groups(
        set(plugin_config.website_notification_group_ids)
    )
    if not plugin_config.website_notifications_enabled:
        await schedule.stop_website_schedule()
        website_notification_task = None
        return
    if website_notification_client is not None:
        await schedule.start_website_schedule(plugin_config, store, website_notification_client)
    website_notification_task = asyncio.create_task(
        website_notification_service.run(),
        name="qqbot-website-notifications",
    )


@driver.on_shutdown
async def stop_website_notifications() -> None:
    global website_notification_client, website_notification_service
    global website_notification_task

    await schedule.stop_website_schedule()
    if website_notification_task is not None:
        website_notification_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await website_notification_task
        website_notification_task = None
    if website_notification_client is not None:
        await website_notification_client.aclose()
        website_notification_client = None
    website_notification_service = None


from . import schedule as schedule
