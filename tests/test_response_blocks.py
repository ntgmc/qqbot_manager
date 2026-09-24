from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky.event import GroupMessageEvent
from nonebot.adapters.milky.message import MessageSegment


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.call_admin import handle_call_admin
from plugins.manager_suite import commands as manager_commands
from plugins.manager_suite.database import Database, MIGRATION_V10
from plugins.manager_suite.interaction import (
    CommandContext,
    InputError,
    build_help_text,
    parse_flat_command,
)
from plugins.manager_suite.management import (
    confirmations,
    confirm_response_block_add,
    handle_response_blocked_users,
)
from plugins.manager_suite.qa import handle_qa_trigger
from plugins.manager_suite.response_blocks import ResponseBlockService, response_blocks
from plugins.manager_suite.verification import (
    handle_group_verification_answer,
    handle_private_verification_message,
)
from plugins.manager_suite.website_notifications import handle_website_status_command
from plugins.prts_difficulty.commands import prts_command_rule


class ResponseBlockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "response_blocks.sqlite3")
        await self.database.initialize()
        self.store_patch = patch(
            "plugins.manager_suite.response_blocks.store", self.database
        )
        self.management_store_patch = patch(
            "plugins.manager_suite.management.store", self.database
        )
        self.store_patch.start()
        self.management_store_patch.start()
        response_blocks._initialized = False
        response_blocks._blocked_user_ids = frozenset()
        confirmations.clear_all()

    async def asyncTearDown(self) -> None:
        response_blocks._initialized = False
        response_blocks._blocked_user_ids = frozenset()
        confirmations.clear_all()
        self.management_store_patch.stop()
        self.store_patch.stop()
        self.temp_directory.cleanup()

    async def test_migration_and_crud(self) -> None:
        versions = await self.database._read(
            lambda connection: {
                str(row["version"])
                for row in connection.execute("SELECT version FROM schema_migrations")
            }
        )
        self.assertIn(MIGRATION_V10, versions)
        self.assertEqual(await self.database.list_response_blocked_users(), [])
        self.assertTrue(await self.database.add_response_blocked_user(3_001, 2_001))
        self.assertFalse(await self.database.add_response_blocked_user(3_001, 2_001))
        self.assertTrue(await self.database.add_response_blocked_user(3_002, 2_001))
        self.assertEqual(
            [row["user_id"] for row in await self.database.list_response_blocked_users()],
            [3_001, 3_002],
        )
        self.assertTrue(await self.database.remove_response_blocked_user(3_001))
        self.assertFalse(await self.database.remove_response_blocked_user(3_001))

    async def test_parser_help_and_service_scope(self) -> None:
        parsed = parse_flat_command(
            "屏蔽对象 加 3001",
            chat_group_id=1_000,
            management_group_id=1_000,
            managed_group_ids={2_101},
        )
        self.assertIsNotNone(parsed)
        assert parsed not in {None, "confirm"}
        self.assertEqual(parsed.spec.handler, "response_blocked_users")
        self.assertEqual(parsed.spec.minimum_role, "super_admin")
        self.assertTrue(parsed.spec.confirmation)
        global_help = build_help_text(
            "owner", management_entry=True, topic="全局管理"
        )
        self.assertIn("@Bot 屏蔽对象 — 管理全局响应屏蔽对象", global_help)
        command_help = build_help_text(
            "owner", management_entry=True, topic="屏蔽对象"
        )
        self.assertIn("屏蔽对象 [加|删 <QQ号|@成员>]", command_help)

        await self.database.add_response_blocked_user(3_001, 2_001)
        service = ResponseBlockService()
        with patch("plugins.manager_suite.response_blocks.store", self.database):
            await service.initialize()
            bot = SimpleNamespace(self_id="9_999")
            blocked_event = SimpleNamespace(get_user_id=lambda: "3001")
            normal_event = SimpleNamespace(get_user_id=lambda: "3002")
            owner_event = SimpleNamespace(get_user_id=lambda: "2000")
            self.assertFalse(await service.allows_response(bot, blocked_event))
            self.assertTrue(await service.allows_response(bot, normal_event))
            self.assertTrue(await service.allows_response(bot, owner_event))

    async def test_confirmed_add_refreshes_cache_and_protects_identities(self) -> None:
        parsed = parse_flat_command(
            "屏蔽对象 加 3001",
            chat_group_id=1_000,
            management_group_id=1_000,
            managed_group_ids={2_101},
        )
        assert parsed not in {None, "confirm"}
        bot = SimpleNamespace(self_id="9_999")
        event = SimpleNamespace()
        context = CommandContext(
            bot_id=9_999,
            chat_group_id=1_000,
            actor_id=2_001,
            actor_role="super_admin",
            command=parsed,
            target_group_id=None,
            operation_id="BLOCK-ADD",
        )
        prompt = await handle_response_blocked_users(bot, event, context)
        self.assertIn("120 秒", prompt)
        draft = confirmations.pop(9_999, 1_000, 2_001)
        self.assertIsNotNone(draft)
        assert draft is not None
        confirm_context = CommandContext(
            bot_id=draft.bot_id,
            chat_group_id=draft.chat_group_id,
            actor_id=draft.actor_id,
            actor_role="super_admin",
            command=parsed,
            target_group_id=None,
            operation_id="BLOCK-ADD-CONFIRMED",
            target_user_id=3_001,
            parameters=dict(draft.payload),
        )
        result = await confirm_response_block_add(bot, event, confirm_context)
        self.assertIn("已添加", result)
        self.assertEqual(
            [row["user_id"] for row in await self.database.list_response_blocked_users()],
            [3_001],
        )
        audit = (
            await self.database.list_audit_logs(
                operation_id="BLOCK-ADD-CONFIRMED",
                limit=1,
            )
        )[0]
        self.assertEqual(audit["action"], "response_block_add")
        self.assertEqual(audit["target_user_id"], 3_001)
        self.assertEqual(audit["outcome"], "success")
        blocked_event = SimpleNamespace(get_user_id=lambda: "3001")
        self.assertFalse(await response_blocks.allows_response(bot, blocked_event))

        for target, actor in ((2_000, 2_001), (2_001, 2_001), (9_999, 2_001)):
            protected = parse_flat_command(
                f"屏蔽对象 加 {target}",
                chat_group_id=1_000,
                management_group_id=1_000,
                managed_group_ids={2_101},
            )
            assert protected not in {None, "confirm"}
            protected_context = CommandContext(
                bot_id=9_999,
                chat_group_id=1_000,
                actor_id=actor,
                actor_role="super_admin",
                command=protected,
                target_group_id=None,
                operation_id=f"BLOCK-{target}",
            )
            with self.assertRaises(InputError):
                await handle_response_blocked_users(bot, event, protected_context)

    async def test_reply_handlers_are_silent_for_blocked_accounts(self) -> None:
        bot = SimpleNamespace(self_id="9_999")
        event = SimpleNamespace()
        message_event = GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 9_999,
                "time": 1,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 1,
                    "sender_id": 3_001,
                    "time": 1,
                    "segments": [
                        MessageSegment.mention(9_999).dump(),
                        MessageSegment.text("状态").dump(),
                    ],
                },
            }
        )
        blocked = AsyncMock(return_value=False)
        with patch.object(response_blocks, "allows_response", blocked):
            await manager_commands.handle_admin_command(bot, message_event, {})
            await handle_call_admin(bot, event)
            await handle_qa_trigger(bot, event)
            await handle_website_status_command(bot, event)
            await handle_group_verification_answer(bot, event, {})
            await handle_private_verification_message(bot, event, {})
            self.assertFalse(await prts_command_rule(bot, message_event, {}))
        self.assertEqual(blocked.await_count, 7)
