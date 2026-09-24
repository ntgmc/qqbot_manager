from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.adapters.milky.event import FriendMessageEvent, MessageEvent


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
    recall_max_messages=100,
)

from plugins.manager_suite import website_registration
from plugins.manager_suite.config import Config
from plugins.manager_suite.interaction import build_help_text
from plugins.manager_suite.response_blocks import response_blocks


TOKEN = "qqbot-integration-token-that-is-at-least-32-bytes"


def make_config(**values: object) -> Config:
    settings: dict[str, object] = {
        "management_group_id": 1_000,
        "owner_user_id": 2_000,
        "website_registration_enabled": True,
        "website_registration_url": (
            "https://maatool.com/api/integrations/qqbot/registration-invitations"
        ),
        "website_registration_group_id": 2_101,
        "website_events_token": TOKEN,
    }
    settings.update(values)
    return Config.model_validate(settings)


def make_event(
    text: str = "内测注册",
    message_scene: str = "friend",
) -> MessageEvent:
    event_type = FriendMessageEvent if message_scene == "friend" else MessageEvent
    return event_type.model_validate(
        {
            "time": 1,
            "self_id": 99,
            "data": {
                "message_scene": message_scene,
                "peer_id": 3_000,
                "message_seq": 7,
                "sender_id": 3_000,
                "time": 1,
                "segments": [{"type": "text", "data": {"text": text}}],
            },
        }
    )


class FakeBot:
    self_id = "99"

    def __init__(self) -> None:
        self.private_messages: list[dict[str, object]] = []

    async def send_private_message(self, **kwargs: object) -> None:
        self.private_messages.append(kwargs)


class WebsiteRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_issue_invitation_uses_real_response_contract(self) -> None:
        def transport(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(
                request.headers["Authorization"], f"Bearer {TOKEN}"
            )
            self.assertEqual(json.loads(request.content), {"qq_number": "3000"})
            return httpx.Response(
                201,
                json={
                    "schema_version": 1,
                    "status": "created",
                    "invitation_code": "12AB34CD5E6F7G8H",
                    "expires_at": "2026-09-02T00:00:00.000Z",
                    "registration_url": (
                        "https://maatool.com/tool/profiles#invite=12AB34CD5E6F7G8H"
                    ),
                },
                request=request,
            )

        config = make_config()
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            result = await website_registration.WebsiteRegistrationService(
                config, client
            ).issue_invitation(3_000)

        self.assertEqual(result.status, "created")
        self.assertEqual(result.invitation_code, "12AB34CD5E6F7G8H")
        self.assertIn("#invite=12AB34CD5E6F7G8H", result.registration_url or "")

    async def test_membership_check_falls_back_to_member_list(self) -> None:
        class MemberListBot:
            async def get_group_member_info(self, **_kwargs: object) -> object:
                raise RuntimeError("cache miss")

            async def get_group_member_list(self, **_kwargs: object) -> list[object]:
                return [SimpleNamespace(user_id=3_000)]

        service = website_registration.WebsiteRegistrationService(
            make_config(), AsyncMock()
        )
        self.assertTrue(await service.user_is_test_group_member(MemberListBot(), 3_000))

    async def test_private_command_sends_bound_result_and_marks_event(self) -> None:
        bot = FakeBot()
        service = AsyncMock()
        service.user_is_test_group_member.return_value = True
        service.issue_invitation.return_value = website_registration.WebsiteRegistrationInvitation(
            schema_version=1,
            status="bound",
        )
        event = make_event()
        with (
            patch.object(website_registration, "plugin_config", make_config()),
            patch.object(website_registration, "website_registration_service", service),
            patch.object(
                response_blocks,
                "allows_response",
                new=AsyncMock(return_value=True),
            ),
        ):
            await website_registration.handle_website_registration_command(bot, event)

        self.assertTrue(getattr(event, "_website_registration_handled"))
        self.assertEqual(
            bot.private_messages,
            [{"user_id": 3_000, "message": "你的 QQ 已绑定网站账号，无需重复注册。"}],
        )
        service.issue_invitation.assert_awaited_once_with(3_000)

    async def test_private_command_rejects_non_member_without_requesting_invitation(
        self,
    ) -> None:
        bot = FakeBot()
        service = AsyncMock()
        service.user_is_test_group_member.return_value = False
        event = make_event()
        with (
            patch.object(website_registration, "plugin_config", make_config()),
            patch.object(website_registration, "website_registration_service", service),
            patch.object(
                response_blocks,
                "allows_response",
                new=AsyncMock(return_value=True),
            ),
        ):
            await website_registration.handle_website_registration_command(bot, event)

        self.assertIn("仍在指定内测群", str(bot.private_messages[0]["message"]))
        service.issue_invitation.assert_not_awaited()

    async def test_temporary_private_command_sends_registration_result(self) -> None:
        bot = FakeBot()
        service = AsyncMock()
        service.user_is_test_group_member.return_value = True
        service.issue_invitation.return_value = website_registration.WebsiteRegistrationInvitation(
            schema_version=1,
            status="bound",
        )
        event = make_event(message_scene="temp")
        with (
            patch.object(website_registration, "plugin_config", make_config()),
            patch.object(website_registration, "website_registration_service", service),
            patch.object(
                response_blocks,
                "allows_response",
                new=AsyncMock(return_value=True),
            ),
        ):
            await website_registration.handle_website_registration_command(bot, event)

        self.assertEqual(
            bot.private_messages,
            [{"user_id": 3_000, "message": "你的 QQ 已绑定网站账号，无需重复注册。"}],
        )
        service.issue_invitation.assert_awaited_once_with(3_000)

    async def test_command_requires_exact_match(self) -> None:
        bot = FakeBot()
        service = AsyncMock()
        event = make_event("内测注册123")
        with (
            patch.object(website_registration, "plugin_config", make_config()),
            patch.object(website_registration, "website_registration_service", service),
            patch.object(
                response_blocks,
                "allows_response",
                new=AsyncMock(return_value=True),
            ),
        ):
            await website_registration.handle_website_registration_command(bot, event)

        self.assertEqual(bot.private_messages, [])
        service.user_is_test_group_member.assert_not_awaited()

    def test_registration_config_requires_group_and_url(self) -> None:
        with self.assertRaisesRegex(ValueError, "WEBSITE_REGISTRATION_URL"):
            make_config(website_registration_url="")
        with self.assertRaisesRegex(ValueError, "WEBSITE_REGISTRATION_GROUP_ID"):
            make_config(website_registration_group_id=None)

    def test_registration_help_is_private_only(self) -> None:
        self.assertIn(
            "内测注册",
            build_help_text(
                "member",
                management_entry=False,
                private_chat=True,
                topic="内测注册",
            ),
        )
        self.assertNotIn(
            "内测注册",
            build_help_text("owner", management_entry=True, private_chat=False),
        )


if __name__ == "__main__":
    unittest.main()
