from __future__ import annotations

import asyncio
import contextlib
import hmac
import sqlite3
import time

from aiohttp import web
from nonebot import get_bots, logger
from nonebot.adapters.milky import Bot, Message, MessageSegment

from plugins.bot_core.messages import Markdown, render_message
from plugins.bot_core.database import plugin_config
from plugins.bot_core.plugin_settings import plugin_settings

from .config import Config
from .database import NotificationDatabase, QueueFull
from .models import MessageMode, Notification, format_notification


MAX_BODY_BYTES = 256 * 1024
POLL_SECONDS = 5


class CodexNotificationService:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.database = NotificationDatabase(config.codex_notify_database_path)
        self._worker: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._delivery_lock = asyncio.Lock()

    def enabled_group_ids(self) -> set[int]:
        return {
            group_id
            for group_id in plugin_settings.allowed_group_ids() | self.config.codex_notify_group_ids
            if group_id == int(plugin_config.management_group_id)
            or plugin_settings.is_enabled("codex_notify", group_id)
        } if self.config.codex_notify_enabled else set()

    async def user_has_access(self, user_id: int) -> bool:
        return self.config.codex_notify_enabled and (
            user_id == int(plugin_config.owner_user_id)
            or await self.database.user_groups(user_id) is not None
        )

    async def user_group_ids(self, user_id: int) -> set[int]:
        groups = self.enabled_group_ids()
        if user_id == 0:
            return groups
        return groups & (await self.database.user_groups(user_id) or set())

    async def receive(self, request: web.Request) -> web.Response:
        if not self.config.codex_notify_enabled:
            return web.json_response({"error": "service_disabled"}, status=503)
        authorization = request.headers.get("Authorization", "")
        user_id = 0
        legacy_token = self.config.token()
        if not legacy_token or not hmac.compare_digest(
            authorization.encode("utf-8"), f"Bearer {legacy_token}".encode("utf-8")
        ):
            if not authorization.startswith("Bearer ") or not 32 <= len(authorization[7:]) <= 200:
                return web.json_response({"error": "unauthorized"}, status=401)
            try:
                user_id = await self.database.token_user(authorization[7:])
            except sqlite3.Error:
                return web.json_response({"error": "storage_unavailable"}, status=503)
            if user_id is None:
                return web.json_response({"error": "unauthorized"}, status=401)
        if request.content_type != "application/json":
            return web.json_response({"error": "expected_json"}, status=415)
        request = request.clone(client_max_size=MAX_BODY_BYTES)
        try:
            notification = Notification.model_validate(await request.json())
        except ValueError:
            return web.json_response({"error": "invalid_notification"}, status=400)
        try:
            group_ids = await self.user_group_ids(user_id)
            if not group_ids:
                return web.json_response({"error": "no_enabled_groups"}, status=409)
            preferences = await self.database.user_preferences(user_id)
            accepted = await self.database.enqueue(
                notification,
                format_notification(
                    notification,
                    self.config.codex_notify_max_message_chars,
                    detail=self.config.codex_notify_detail,
                ),
                group_ids,
                now=int(time.time()),
                user_id=user_id,
                mention_user_id=user_id if notification.type in preferences.mention_events else 0,
                notify=preferences.should_notify(notification),
                message_mode=preferences.message_mode,
            )
        except QueueFull:
            return web.json_response({"error": "queue_full"}, status=503)
        except sqlite3.Error as error:
            logger.warning(
                "保存 Codex 通知失败：error_type={}", type(error).__name__
            )
            return web.json_response({"error": "storage_unavailable"}, status=503)
        self._wake.set()
        return web.json_response(
            {"status": "accepted" if accepted else "duplicate"},
            status=202 if accepted else 200,
        )

    @staticmethod
    def _current_bot() -> Bot | None:
        return next(
            (bot for bot in get_bots().values() if isinstance(bot, Bot)), None
        )

    async def sync_group_settings(self) -> None:
        if self._worker is not None:
            await self.database.cancel_disabled(self.enabled_group_ids())
            self._wake.set()

    @staticmethod
    async def _build_message(
        stored_message: str, *, message_mode: MessageMode = "image", max_chars: int = 3500
    ) -> Message:
        header, _, reply = stored_message.partition("\n\n")
        text = stored_message
        if len(text) > max_chars:
            suffix = "\n（回复已截断）"
            text = text[:max_chars - len(suffix)] + suffix
        if not reply.strip() or message_mode == "text" or (
            message_mode == "auto" and len(stored_message) <= max_chars
        ):
            return Message(text)

        return await render_message(
            header[:max_chars],
            Markdown(reply),
            font_path=plugin_config.analysis_report_font_path,
            fallback=text,
        )

    async def deliver_once(self, *, now: int | None = None) -> int:
        async with self._delivery_lock:
            await self.database.cancel_disabled(self.enabled_group_ids())
            bot = self._current_bot()
            if bot is None:
                return 0
            current = int(time.time()) if now is None else now
            delivered = 0
            messages: dict[tuple[str, str], Message] = {}
            for row in await self.database.list_due(now=current):
                if row.group_id not in await self.user_group_ids(row.user_id):
                    await self.database.cancel_user(row.user_id, await self.user_group_ids(row.user_id))
                    continue
                try:
                    key = (row.thread_id, row.turn_id)
                    if key not in messages:
                        messages[key] = await self._build_message(
                            row.message, message_mode=row.message_mode,
                            max_chars=self.config.codex_notify_max_message_chars - bool(row.mention_user_id),
                        )
                    if row.group_id not in await self.user_group_ids(row.user_id):
                        await self.database.cancel_user(row.user_id, await self.user_group_ids(row.user_id))
                        continue
                    if not await self.database.is_pending(row):
                        continue
                    message = messages[key]
                    if row.mention_user_id:
                        message = Message([
                            MessageSegment.mention(row.mention_user_id),
                            MessageSegment.text("\n"),
                        ]) + message
                    await asyncio.wait_for(
                        bot.send_group_message(
                            group_id=row.group_id, message=message
                        ),
                        timeout=self.config.codex_notify_send_timeout_seconds,
                    )
                except Exception as error:
                    delay = min(1800, 5 * 2 ** min(row.attempts, 9))
                    await self.database.mark_failed(
                        row,
                        next_attempt_at=current + delay,
                        error_type=type(error).__name__,
                    )
                    logger.warning(
                        "投递 Codex 通知失败：group_id={}, attempt={}, error_type={}",
                        row.group_id, row.attempts + 1, type(error).__name__,
                    )
                    continue
                await self.database.mark_sent(row, now=current)
                delivered += 1
            return delivered

    async def cleanup_once(self, *, now: int | None = None) -> None:
        if not plugin_config.data_retention_cleanup_enabled or not self.database.path.is_file():
            return
        await self.database.initialize()
        cleared, deleted = await self.database.purge_completed(
            now=int(time.time()) if now is None else now,
            content_retention_days=self.config.codex_notify_content_retention_days,
            dedup_retention_days=self.config.codex_notify_dedup_retention_days,
        )
        if cleared or deleted:
            logger.info("Codex 通知清理完成：清除正文 {} 条，删除去重记录 {} 条", cleared, deleted)

    async def _delivery_loop(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.deliver_once()
            except Exception as error:
                logger.warning(
                    "Codex 通知投递循环异常：error_type={}", type(error).__name__
                )
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=POLL_SECONDS)

    async def start(self) -> None:
        if not self.config.codex_notify_enabled or self._worker is not None:
            return
        await self.database.initialize()
        await self.database.cancel_disabled(self.enabled_group_ids())
        self._worker = asyncio.create_task(
            self._delivery_loop(), name="qqbot-codex-notify-delivery"
        )
        logger.info("Codex 通知投递已启动，复用 Web 管理后台接收接口")

    async def stop(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
