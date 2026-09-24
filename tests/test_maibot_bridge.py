from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from pydantic import SecretStr, ValidationError
from websockets.datastructures import Headers


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from nonebot.adapters.milky.event import GroupMessageEvent

from plugins.maibot_bridge import forward_group_message
from plugins.maibot_bridge.config import Config
from plugins.maibot_bridge.protocol import (
    group_message_event_payload,
    message_from_onebot,
)
from plugins.maibot_bridge.service import MaiBotBridgeService
from plugins.manager_suite import commands as manager_commands
from plugins.manager_suite.utils import mark_ai_response_suppressed


def group_event(
    *,
    group_id: int = 2_101,
    sender_id: int = 3_001,
    message_seq: int = 10,
) -> GroupMessageEvent:
    return GroupMessageEvent.model_validate(
        {
            "time": 1_788_000_000,
            "self_id": 9_999,
            "data": {
                "message_scene": "group",
                "peer_id": group_id,
                "message_seq": message_seq,
                "sender_id": sender_id,
                "time": 1_788_000_000,
                "segments": [
                    {"type": "mention", "data": {"user_id": 9_999}},
                    {"type": "text", "data": {"text": " 你好"}},
                    {
                        "type": "image",
                        "data": {
                            "resource_id": "resource-1",
                            "temp_url": "https://example.com/a.png",
                            "width": 10,
                            "height": 10,
                            "sub_type": "normal",
                        },
                    },
                ],
            },
        }
    )


def enabled_config(**values: object) -> Config:
    return Config(
        maibot_bridge_enabled=True,
        maibot_bridge_token=SecretStr("t" * 32),
        **values,
    )


class MaiBotBridgeConfigTests(unittest.TestCase):
    def test_enabled_bridge_requires_a_long_token(self) -> None:
        with self.assertRaises(ValidationError):
            Config(maibot_bridge_enabled=True)
        with self.assertRaises(ValidationError):
            Config(
                maibot_bridge_enabled=True,
                maibot_bridge_token=SecretStr("short"),
            )
        self.assertEqual(enabled_config().token(), "t" * 32)


class MaiBotBridgeProtocolTests(unittest.TestCase):
    def test_converts_text_mentions_and_images_to_onebot(self) -> None:
        payload = group_message_event_payload(group_event(), bot_id=9_999)

        self.assertEqual(payload["post_type"], "message")
        self.assertEqual(payload["message_type"], "group")
        self.assertEqual(payload["group_id"], 2_101)
        self.assertEqual(payload["message_id"], 10)
        self.assertEqual(
            payload["message"],
            [
                {"type": "at", "data": {"qq": "9999"}},
                {"type": "text", "data": {"text": " 你好"}},
                {
                    "type": "image",
                    "data": {
                        "file": "resource-1",
                        "url": "https://example.com/a.png",
                        "summary": "",
                        "sub_type": 0,
                    },
                },
            ],
        )

    def test_converts_safe_outbound_segments(self) -> None:
        message = message_from_onebot(
            [
                {"type": "reply", "data": {"id": "10"}},
                {"type": "at", "data": {"qq": "3001"}},
                {"type": "text", "data": {"text": "收到"}},
                {"type": "face", "data": {"id": "14"}},
                {
                    "type": "image",
                    "data": {"file": "base64://aGVsbG8="},
                },
            ],
            group_id=2_101,
            message_groups={"10": 2_101},
        )

        self.assertEqual([segment.type for segment in message], [
            "reply",
            "mention",
            "text",
            "face",
            "image",
        ])

    def test_rejects_at_all_cross_group_reply_and_local_files(self) -> None:
        cases = (
            ([{"type": "at", "data": {"qq": "all"}}], {}),
            ([{"type": "reply", "data": {"id": "10"}}], {}),
            ([{"type": "reply", "data": {"id": "10"}}], {"10": 2_102}),
            ([{"type": "image", "data": {"file": "file:///tmp/a.png"}}], {}),
        )
        for message, groups in cases:
            with self.subTest(message=message):
                with self.assertRaises(ValueError):
                    message_from_onebot(
                        message,
                        group_id=2_101,
                        message_groups=groups,
                    )


class MaiBotBridgeServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_group_requires_an_explicit_group_switch(self) -> None:
        service = MaiBotBridgeService(enabled_config())
        with patch(
            "plugins.maibot_bridge.service.plugin_settings.is_enabled",
            side_effect=lambda plugin, group_id: (
                plugin == "maibot_bridge" and group_id == 2_101
            ),
        ):
            self.assertTrue(service.group_configured(2_101))
            self.assertFalse(service.group_configured(2_102))
            self.assertFalse(service.group_configured(1_000))
        with patch(
            "plugins.maibot_bridge.service.plugin_settings.is_enabled",
            side_effect=lambda plugin, group_id: (
                plugin == "maibot_bridge" and group_id == 2_102
            ),
        ):
            self.assertTrue(service.group_configured(2_102))
            self.assertFalse(service.group_configured(2_101))

    async def test_bearer_authentication_and_single_client_guard(self) -> None:
        service = MaiBotBridgeService(enabled_config())
        unauthorized = service._authorize(
            SimpleNamespace(),
            SimpleNamespace(headers=Headers()),
        )
        assert unauthorized is not None
        self.assertEqual(unauthorized.status_code, 401)

        authorized = service._authorize(
            SimpleNamespace(),
            SimpleNamespace(
                headers=Headers({"Authorization": f"Bearer {'t' * 32}"})
            ),
        )
        self.assertIsNone(authorized)

        service._connection = SimpleNamespace()
        duplicate = service._authorize(
            SimpleNamespace(),
            SimpleNamespace(
                headers=Headers({"Authorization": f"Bearer {'t' * 32}"})
            ),
        )
        assert duplicate is not None
        self.assertEqual(duplicate.status_code, 503)

    async def test_echo_is_preserved_and_unsupported_actions_fail_closed(self) -> None:
        service = MaiBotBridgeService(enabled_config())
        with patch.object(
            service,
            "_execute_action",
            new=AsyncMock(return_value={"user_id": 9_999}),
        ):
            response = await service._handle_action_text(
                json.dumps(
                    {"action": "get_login_info", "params": {}, "echo": "e1"}
                )
            )
        self.assertEqual(response["status"], "ok")
        self.assertEqual(response["echo"], "e1")

        with patch.object(service, "_current_bot", return_value=SimpleNamespace()):
            response = await service._handle_action_text(
                json.dumps(
                    {"action": "set_group_admin", "params": {}, "echo": "e2"}
                )
            )
        self.assertEqual(response["status"], "failed")
        self.assertEqual(response["retcode"], 1403)
        self.assertEqual(response["echo"], "e2")

    async def test_private_and_disabled_group_sends_are_rejected(self) -> None:
        service = MaiBotBridgeService(enabled_config())
        fake_bot = SimpleNamespace()
        with (
            patch.object(service, "_current_bot", return_value=fake_bot),
            patch(
                "plugins.maibot_bridge.service.plugin_settings.is_enabled",
                side_effect=lambda _plugin, group_id: group_id == 2_101,
            ),
        ):
            with self.assertRaisesRegex(ValueError, "私聊"):
                await service._execute_action("send_private_msg", {})
            with self.assertRaisesRegex(ValueError, "未启用"):
                await service._execute_action(
                    "send_group_msg",
                    {
                        "group_id": 2_102,
                        "message": [{"type": "text", "data": {"text": "x"}}],
                    },
                )

    async def test_send_group_message_rechecks_scope_and_returns_message_id(self) -> None:
        service = MaiBotBridgeService(enabled_config())
        fake_bot = SimpleNamespace(
            self_id="9999",
            send_group_message=AsyncMock(
                return_value=SimpleNamespace(message_seq=88, time=1_788_000_001)
            ),
        )
        with (
            patch.object(service, "_current_bot", return_value=fake_bot),
            patch(
                "plugins.maibot_bridge.service.plugin_settings.is_enabled",
                return_value=True,
            ),
        ):
            result = await service._execute_action(
                "send_group_msg",
                {
                    "group_id": "2101",
                    "message": [{"type": "text", "data": {"text": "你好"}}],
                },
            )

        self.assertEqual(result, {"message_id": 88, "time": 1_788_000_001})
        fake_bot.send_group_message.assert_awaited_once()
        self.assertEqual(service._message_groups["88"], 2_101)

    async def test_send_poke_rechecks_scope_and_targets_group_member(self) -> None:
        service = MaiBotBridgeService(enabled_config())
        fake_bot = SimpleNamespace(send_group_nudge=AsyncMock(return_value=None))
        with (
            patch.object(service, "_current_bot", return_value=fake_bot),
            patch(
                "plugins.maibot_bridge.service.plugin_settings.is_enabled",
                side_effect=lambda _plugin, group_id: group_id == 2_101,
            ),
        ):
            result = await service._execute_action(
                "send_poke",
                {
                    "group_id": "2101",
                    "user_id": "3001",
                    "target_id": "3001",
                },
            )

            with self.assertRaisesRegex(ValueError, "未启用"):
                await service._execute_action(
                    "send_poke",
                    {"group_id": "2102", "user_id": "3001"},
                )
            with self.assertRaisesRegex(ValueError, "target_id"):
                await service._execute_action(
                    "send_poke",
                    {
                        "group_id": "2101",
                        "user_id": "3001",
                        "target_id": "3002",
                    },
                )

        self.assertEqual(result, {})
        fake_bot.send_group_nudge.assert_awaited_once_with(
            group_id=2_101,
            user_id=3_001,
        )

    async def test_send_poke_rejects_private_and_read_only_requests(self) -> None:
        fake_bot = SimpleNamespace(send_group_nudge=AsyncMock(return_value=None))
        with patch(
            "plugins.maibot_bridge.service.plugin_settings.is_enabled",
            return_value=True,
        ):
            service = MaiBotBridgeService(enabled_config())
            with patch.object(service, "_current_bot", return_value=fake_bot):
                with self.assertRaisesRegex(ValueError, "group_id"):
                    await service._execute_action(
                        "send_poke",
                        {"user_id": "3001"},
                    )

            read_only_service = MaiBotBridgeService(
                enabled_config(maibot_bridge_outbound_enabled=False)
            )
            with patch.object(
                read_only_service,
                "_current_bot",
                return_value=fake_bot,
            ):
                with self.assertRaisesRegex(ValueError, "只读"):
                    await read_only_service._execute_action(
                        "send_poke",
                        {"group_id": "2101", "user_id": "3001"},
                    )

        fake_bot.send_group_nudge.assert_not_awaited()


class MaiBotBridgeRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_matcher_forwards_only_unsuppressed_messages(self) -> None:
        from plugins.maibot_bridge import bridge_service

        event = group_event()
        bot = SimpleNamespace(self_id="9999")
        with (
            patch.object(bridge_service, "group_configured", return_value=True),
            patch.object(
                bridge_service,
                "publish_group_message",
                new=AsyncMock(return_value=True),
            ) as publish,
            patch(
                "plugins.maibot_bridge.response_blocks.allows_response",
                new=AsyncMock(return_value=True),
            ),
        ):
            await forward_group_message(bot, event)
            publish.assert_awaited_once_with(event, bot_id=9_999)

            publish.reset_mock()
            mark_ai_response_suppressed(event)
            await forward_group_message(bot, event)
            publish.assert_not_awaited()

    async def test_addressed_unknown_message_is_handed_to_ready_maibot(self) -> None:
        event = group_event()
        bot = SimpleNamespace(self_id="9999", send=AsyncMock())
        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "plugins.manager_suite.qa.qa_trigger_will_respond",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "plugins.maibot_bridge.maibot_group_state",
                return_value=(True, True),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        bot.send.assert_not_awaited()

    async def test_addressed_unknown_message_reports_offline_maibot(self) -> None:
        event = group_event()
        bot = SimpleNamespace(self_id="9999", send=AsyncMock())
        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "plugins.manager_suite.qa.qa_trigger_will_respond",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "plugins.maibot_bridge.maibot_group_state",
                return_value=(True, False),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        bot.send.assert_awaited_once()
        self.assertIn("暂时不可用", str(bot.send.await_args.args[1]))
