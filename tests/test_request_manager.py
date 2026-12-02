from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky.event import (
    FriendRequestEvent,
    GroupInvitationEvent,
    GroupJoinRequestEvent,
)


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import Database
from plugins.bot_core.interaction import HELP_CATEGORY_BY_WORD, build_help_text
from plugins.request_manager import (
    execute_request_command,
    parse_request_command,
    process_request_event,
)


class RequestCommandParsingTest(unittest.TestCase):
    def test_spaced_and_compact_forms_match(self) -> None:
        expected = ("好友", "审核")
        self.assertEqual(parse_request_command("请求管理 好友 审核"), expected)
        self.assertEqual(parse_request_command("请求管理好友 审核"), expected)
        for action in ("同意", "拒绝"):
            with self.subTest(action=action):
                self.assertEqual(parse_request_command(f"请求管理 {action} 7"), (action, "7"))
                self.assertEqual(parse_request_command(f"请求管理{action} 7"), (action, "7"))
                self.assertIsNone(parse_request_command(f"请求管理{action}7"))

    def test_additional_required_separator_is_not_removed(self) -> None:
        self.assertIsNone(parse_request_command("请求管理好友审核"))

    def test_longer_ordinary_text_is_not_a_command(self) -> None:
        self.assertIsNone(parse_request_command("请求管理员正在处理"))

    def test_help_visibility_and_category(self) -> None:
        category = HELP_CATEGORY_BY_WORD["请求管理"]
        for role in ("owner", "super_admin", "admin", "member"):
            with self.subTest(role=role):
                help_text = build_help_text(role, management_entry=True, topic=category)
                self.assertEqual("请求管理" in help_text, role == "owner")



class FakeBot:
    self_id = "99"

    def __init__(self) -> None:
        self.friend_accepts: list[dict[str, object]] = []
        self.friend_rejects: list[dict[str, object]] = []
        self.group_invitation_accepts: list[dict[str, object]] = []
        self.group_invitation_rejects: list[dict[str, object]] = []

    async def accept_friend_request(self, **kwargs: object) -> None:
        self.friend_accepts.append(kwargs)

    async def reject_friend_request(self, **kwargs: object) -> None:
        self.friend_rejects.append(kwargs)

    async def accept_group_invitation(self, **kwargs: object) -> None:
        self.group_invitation_accepts.append(kwargs)

    async def reject_group_invitation(self, **kwargs: object) -> None:
        self.group_invitation_rejects.append(kwargs)


class RequestManagerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(
            Path(self.temp_directory.name) / "request-manager.sqlite3"
        )
        await self.database.initialize()
        self.store_patch = patch("plugins.request_manager.store", self.database)
        self.store_patch.start()
        self.bot = FakeBot()

    async def asyncTearDown(self) -> None:
        self.store_patch.stop()
        self.temp_directory.cleanup()

    async def test_default_rules_and_updates_are_persisted(self) -> None:
        settings = await self.database.get_request_manager_settings()
        self.assertEqual(settings["friend"]["action"], "ignore")
        self.assertEqual(settings["invitation"]["action"], "ignore")
        self.assertTrue(settings["friend"]["notify"])
        self.assertTrue(settings["invitation"]["notify"])

        await execute_request_command(
            self.bot,
            ("好友", "同意"),
            actor_id=2_000,
        )
        await execute_request_command(
            self.bot,
            ("好友", "通知", "关"),
            actor_id=2_000,
        )
        settings = await self.database.get_request_manager_settings()
        self.assertEqual(settings["friend"]["action"], "accept")
        self.assertFalse(settings["friend"]["notify"])

    async def test_accept_rule_and_notification_switch_are_independent(self) -> None:
        await self.database.set_request_manager_action(
            kind="friend",
            action="accept",
            updated_by=2_000,
        )
        await self.database.set_request_manager_notify(
            kind="friend",
            enabled=False,
            updated_by=2_000,
        )
        event = FriendRequestEvent(
            time=100,
            self_id=99,
            data={
                "initiator_id": 123,
                "initiator_uid": "uid-123",
                "comment": "你好",
                "via": "搜索",
            },
        )
        accept = AsyncMock()
        with (
            patch.object(FriendRequestEvent, "accept", accept),
            patch("plugins.request_manager.send_owner_alert", new=AsyncMock()) as alert,
        ):
            await process_request_event(self.bot, event)
        accept.assert_awaited_once_with()
        alert.assert_not_awaited()

    async def test_ignore_rule_can_notify_without_processing(self) -> None:
        event = FriendRequestEvent(
            time=101,
            self_id=99,
            data={
                "initiator_id": 124,
                "initiator_uid": "uid-124",
                "comment": "",
                "via": "群聊",
            },
        )
        accept = AsyncMock()
        reject = AsyncMock()
        with (
            patch.object(FriendRequestEvent, "accept", accept),
            patch.object(FriendRequestEvent, "reject", reject),
            patch("plugins.request_manager.send_owner_alert", new=AsyncMock()) as alert,
        ):
            await process_request_event(self.bot, event)
        accept.assert_not_awaited()
        reject.assert_not_awaited()
        alert.assert_awaited_once()
        self.assertNotIn("请求管理 同意", alert.await_args.args[1])
        self.assertNotIn("请求管理 拒绝", alert.await_args.args[1])

    async def test_reject_rule_calls_platform_without_notification(self) -> None:
        await self.database.set_request_manager_action(
            kind="friend",
            action="reject",
            updated_by=2_000,
        )
        await self.database.set_request_manager_notify(
            kind="friend",
            enabled=False,
            updated_by=2_000,
        )
        event = FriendRequestEvent(
            time=103,
            self_id=99,
            data={
                "initiator_id": 126,
                "initiator_uid": "uid-126",
                "comment": "",
                "via": "搜索",
            },
        )
        reject = AsyncMock()
        with (
            patch.object(FriendRequestEvent, "reject", reject),
            patch("plugins.request_manager.send_owner_alert", new=AsyncMock()) as alert,
        ):
            await process_request_event(self.bot, event)
        reject.assert_awaited_once()
        alert.assert_not_awaited()

    async def test_already_handled_request_is_skipped(self) -> None:
        await self.database.set_request_manager_action(
            kind="friend",
            action="accept",
            updated_by=2_000,
        )
        event = FriendRequestEvent(
            time=104,
            self_id=99,
            data={
                "initiator_id": 127,
                "initiator_uid": "uid-127",
                "comment": "",
                "via": "群聊",
            },
        )
        setattr(event, "_request_handled", True)
        accept = AsyncMock()
        with patch.object(FriendRequestEvent, "accept", accept):
            await process_request_event(self.bot, event)
        accept.assert_not_awaited()

    async def test_review_is_deduplicated_and_can_be_approved(self) -> None:
        await self.database.set_request_manager_action(
            kind="friend",
            action="review",
            updated_by=2_000,
        )
        event = FriendRequestEvent(
            time=102,
            self_id=99,
            data={
                "initiator_id": 125,
                "initiator_uid": "uid-125",
                "comment": "加个好友",
                "via": "搜索",
            },
        )
        with patch(
            "plugins.request_manager.send_owner_alert",
            new=AsyncMock(),
        ) as alert:
            await process_request_event(self.bot, event)
            await process_request_event(self.bot, event)
        rows = await self.database.list_pending_request_reviews()
        self.assertEqual(len(rows), 1)
        alert.assert_awaited_once()
        request_id = rows[0]["id"]
        commands = f"请求管理 同意 {request_id} | 请求管理 拒绝 {request_id}"
        self.assertTrue(alert.await_args.args[1].endswith(commands))
        pending = await execute_request_command(self.bot, ("待审",), actor_id=2_000)
        self.assertTrue(pending.endswith(commands))
        self.assertNotIn("<编号>", pending)

        await execute_request_command(
            self.bot,
            parse_request_command(commands.split(" | ")[0]),
            actor_id=2_000,
        )
        self.assertEqual(
            self.bot.friend_accepts,
            [{"initiator_uid": "uid-125"}],
        )
        self.assertEqual(
            (await self.database.get_request_review(int(rows[0]["id"])))['status'],
            "accepted",
        )

    async def test_pending_list_uses_each_request_id(self) -> None:
        await self.database.set_request_manager_action(
            kind="friend", action="review", updated_by=2_000,
        )
        with patch("plugins.request_manager.send_owner_alert", new=AsyncMock()):
            for user_id in (301, 302):
                event = FriendRequestEvent(
                    time=user_id,
                    self_id=99,
                    data={
                        "initiator_id": user_id, "initiator_uid": f"uid-{user_id}",
                        "comment": "", "via": "搜索",
                    },
                )
                await process_request_event(self.bot, event)
        rows = await self.database.list_pending_request_reviews()
        self.assertEqual(len(rows), 2)
        listing = await execute_request_command(self.bot, ("待审",), actor_id=2_000)
        for row in rows:
            self.assertIn(
                f"请求管理 同意 {row['id']} | 请求管理 拒绝 {row['id']}", listing,
            )
        self.assertNotIn("<编号>", listing)

    async def test_member_group_join_request_is_ignored(self) -> None:
        await self.database.set_request_manager_action(
            kind="invitation",
            action="accept",
            updated_by=2_000,
        )
        event = GroupJoinRequestEvent(
            time=106,
            self_id=99,
            data={
                "group_id": 2_101,
                "notification_seq": 99,
                "is_filtered": False,
                "initiator_id": 129,
                "comment": "申请入群",
            },
        )
        accept = AsyncMock()
        with (
            patch.object(GroupJoinRequestEvent, "accept", accept),
            patch("plugins.request_manager.send_owner_alert", new=AsyncMock()) as alert,
        ):
            await process_request_event(self.bot, event)
        accept.assert_not_awaited()
        alert.assert_not_awaited()
        self.assertEqual(await self.database.list_pending_request_reviews(), [])

    async def test_bot_group_invitation_uses_invitation_rule(self) -> None:
        await self.database.set_request_manager_action(
            kind="invitation",
            action="review",
            updated_by=2_000,
        )
        event = GroupInvitationEvent(
            time=105,
            self_id=99,
            data={
                "group_id": 2_102,
                "invitation_seq": 88,
                "initiator_id": 128,
                "source_group_id": 2_101,
            },
        )
        with patch(
            "plugins.request_manager.send_owner_alert",
            new=AsyncMock(),
        ) as alert:
            await process_request_event(self.bot, event)
        row = (await self.database.list_pending_request_reviews())[0]
        commands = f"请求管理 同意 {row['id']} | 请求管理 拒绝 {row['id']}"
        self.assertTrue(alert.await_args.args[1].endswith(commands))
        await execute_request_command(
            self.bot,
            parse_request_command(commands.split(" | ")[1] + " 不加入"),
            actor_id=2_000,
        )
        self.assertEqual(
            self.bot.group_invitation_rejects,
            [{"group_id": 2_102, "invitation_seq": 88}],
        )


if __name__ == "__main__":
    unittest.main()
