from __future__ import annotations

import asyncio

from nonebot import get_driver
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import MessageEvent

from .database import plugin_config, store


class ResponseBlockService:
    """Cache the global accounts whose messages must not trigger replies."""

    def __init__(self) -> None:
        self._blocked_user_ids: frozenset[int] = frozenset()
        self._refresh_lock = asyncio.Lock()
        self._initialized = False

    async def initialize(self) -> None:
        async with self._refresh_lock:
            if self._initialized:
                return
            rows = await store.list_response_blocked_users()
            self._blocked_user_ids = frozenset(
                int(row["user_id"]) for row in rows
            )
            self._initialized = True

    async def ensure_initialized(self) -> None:
        if not self._initialized:
            await self.initialize()

    async def refresh(self) -> None:
        async with self._refresh_lock:
            rows = await store.list_response_blocked_users()
            self._blocked_user_ids = frozenset(
                int(row["user_id"]) for row in rows
            )
            self._initialized = True

    async def user_ids(self) -> tuple[int, ...]:
        await self.ensure_initialized()
        return tuple(sorted(self._blocked_user_ids))

    async def is_blocked(self, user_id: int) -> bool:
        await self.ensure_initialized()
        return int(user_id) in self._blocked_user_ids

    async def allows_response(self, bot: Bot, event: MessageEvent) -> bool:
        """Return whether a message may enter a reply-producing handler."""

        try:
            user_id = int(event.get_user_id())
        except (AttributeError, TypeError, ValueError):
            return True

        # Keep emergency control identities responsive even if stale or manual
        # database data contains one of them.
        if user_id in {int(plugin_config.owner_user_id), int(bot.self_id)}:
            return True

        if not self._initialized:
            return True
        return user_id not in self._blocked_user_ids


response_blocks = ResponseBlockService()
driver = get_driver()


@driver.on_startup
async def initialize_response_blocks() -> None:
    await store.initialize()
    await response_blocks.initialize()
