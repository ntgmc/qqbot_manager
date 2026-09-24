from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import GroupMessageEvent


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.call_admin import (
    get_management_group_mention_ids,
    handle_call_admin,
    match_keyword,
)


class KeywordTests(unittest.TestCase):
    def test_keyword_requires_a_message_boundary(self) -> None:
        self.assertEqual(match_keyword("管理 有人刷屏"), "管理")
        self.assertEqual(match_keyword("管理：有人刷屏"), "管理")
        self.assertIsNone(match_keyword("管理学讨论"))


class ManagementGroupMentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_group_does_not_call_admin(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 99,
                "time": 1,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 1,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [MessageSegment.text("管理 有人刷屏").dump()],
                },
            }
        )
        event.to_me = True
        bot = SimpleNamespace(send_group_message=AsyncMock())
        with (
            patch(
                "plugins.call_admin.response_blocks.allows_response",
                AsyncMock(return_value=True),
            ),
            patch(
                "plugins.call_admin.plugin_settings.is_enabled",
                return_value=False,
            ),
        ):
            await handle_call_admin(bot, event)

        bot.send_group_message.assert_not_awaited()

    async def test_only_mentions_current_management_group_members(self) -> None:
        class BotStub:
            async def get_group_member_list(
                self,
                *,
                group_id: int,
                no_cache: bool,
            ) -> list[SimpleNamespace]:
                self.request = (group_id, no_cache)
                return [
                    SimpleNamespace(user_id=2_000),
                    SimpleNamespace(user_id=2_002),
                ]

        bot = BotStub()

        mention_ids = await get_management_group_mention_ids(
            bot,  # type: ignore[arg-type]
            [2_002, 2_001, 2_000, 2_000],
        )

        self.assertEqual(mention_ids, [2_000, 2_002])
        self.assertEqual(bot.request, (1_000, False))

    async def test_skips_mentions_when_member_lookup_fails(self) -> None:
        class BotStub:
            async def get_group_member_list(self, **kwargs: object) -> None:
                raise RuntimeError("lookup failed")

        mention_ids = await get_management_group_mention_ids(
            BotStub(),  # type: ignore[arg-type]
            [2_000, 2_001],
        )

        self.assertEqual(mention_ids, [])
