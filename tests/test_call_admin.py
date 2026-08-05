from __future__ import annotations

import unittest
from types import SimpleNamespace

import nonebot


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.call_admin import get_management_group_mention_ids


class ManagementGroupMentionTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual(bot.request, (1_000, True))

    async def test_skips_mentions_when_member_lookup_fails(self) -> None:
        class BotStub:
            async def get_group_member_list(self, **kwargs: object) -> None:
                raise RuntimeError("lookup failed")

        mention_ids = await get_management_group_mention_ids(
            BotStub(),  # type: ignore[arg-type]
            [2_000, 2_001],
        )

        self.assertEqual(mention_ids, [])
