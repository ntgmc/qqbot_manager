from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    FriendRequestEvent,
    GroupJoinRequestEvent,
    GroupMessageEvent,
    GroupMuteEvent,
)
from pydantic import BaseModel

from framework import (
    ChatKind,
    CommandDefinition,
    CommandRegistry,
    Dispatcher,
    EventBus,
    EventKind,
    ReplyTarget,
    Role,
    StandardEvent,
)
from framework.milky import (
    MilkyNoneBotBridge,
    MilkyBotService,
    MilkyReplySink,
    adapt_milky_event,
    install_nonebot_entrypoint,
)


def _message_event(
    event_type: type[GroupMessageEvent] | type[FriendMessageEvent],
    *,
    text: str,
    self_id: int = 99,
    peer_id: int = 123,
    sender_id: int = 10,
) -> GroupMessageEvent | FriendMessageEvent:
    scene = "group" if event_type is GroupMessageEvent else "friend"
    return event_type.model_validate(
        {
            "type": "message_receive",
            "self_id": self_id,
            "time": 1,
            "data": {
                "message_scene": scene,
                "peer_id": peer_id,
                "message_seq": 1,
                "sender_id": sender_id,
                "time": 1,
                "segments": [MessageSegment.text(text).dump()],
            },
        }
    )


class FakeBot:
    self_id = "99"

    def __init__(self) -> None:
        self.sent_groups: list[tuple[int, object]] = []
        self.sent_private: list[tuple[int, object]] = []
        self.roles = {(123, 10): "owner", (123, 99): "admin"}
        self.lookups: list[tuple[int, int, bool]] = []

    async def send_group_message(self, *, group_id: int, message: object) -> None:
        self.sent_groups.append((group_id, message))

    async def send_private_message(self, *, user_id: int, message: object) -> None:
        self.sent_private.append((user_id, message))

    async def get_group_member_info(
        self,
        *,
        group_id: int,
        user_id: int,
        no_cache: bool,
    ) -> SimpleNamespace:
        self.lookups.append((group_id, user_id, no_cache))
        return SimpleNamespace(role=self.roles.get((group_id, user_id), "member"))


class MatcherRegistrationStub:
    def __init__(self) -> None:
        self.handlers = []

    def handle(self):
        def register(handler):
            self.handlers.append(handler)
            return handler

        return register


class MatcherFactoryStub:
    def __init__(self) -> None:
        self.calls = []
        self.matchers = []

    def __call__(self, **kwargs):
        matcher = MatcherRegistrationStub()
        self.calls.append(kwargs)
        self.matchers.append(matcher)
        return matcher


class RunningMatcherStub:
    def __init__(self) -> None:
        self.blocked = False

    def stop_propagation(self) -> None:
        self.blocked = True


class MilkyAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_service_handles_platform_requests(self) -> None:
        params_by_method = {
            "accept_friend_request": {"initiator_uid": "uid-10"},
            "reject_friend_request": {
                "initiator_uid": "uid-11",
                "reason": "no",
            },
            "accept_group_request": {
                "group_id": 123,
                "notification_seq": 8,
                "notification_type": "join_request",
            },
            "reject_group_request": {
                "group_id": 123,
                "notification_seq": 9,
                "notification_type": "invited_join_request",
                "reason": "拒绝",
            },
            "accept_group_invitation": {"group_id": 456, "invitation_seq": 10},
            "reject_group_invitation": {"group_id": 456, "invitation_seq": 11},
        }
        bot = SimpleNamespace(
            **{method: AsyncMock() for method in params_by_method}
        )
        service = MilkyBotService(lambda _bot_id: bot)

        for method, params in params_by_method.items():
            await service.request(
                bot_id=99,
                method=method,
                params=params,
            )
            getattr(bot, method).assert_awaited_once_with(**params)

        with self.assertRaisesRegex(PermissionError, "unsupported"):
            await service.request(bot_id=99, method="send_group_message")

    async def test_bot_service_handles_group_management(self) -> None:
        class Result(BaseModel):
            value: int

        params_by_method = {
            "get_group_info": {"group_id": 123, "no_cache": True},
            "get_group_member_info": {
                "group_id": 123,
                "user_id": 10,
                "no_cache": True,
            },
            "get_group_member_list": {"group_id": 123, "no_cache": True},
            "kick_group_member": {"group_id": 123, "user_id": 10},
            "set_group_member_admin": {
                "group_id": 123,
                "user_id": 10,
                "is_set": True,
            },
            "set_group_member_mute": {
                "group_id": 123,
                "user_id": 10,
                "duration": 60,
            },
            "set_group_whole_mute": {"group_id": 123, "is_mute": True},
        }
        returns = {
            "get_group_info": Result(value=1),
            "get_group_member_info": Result(value=2),
            "get_group_member_list": [Result(value=3)],
        }
        bot = SimpleNamespace(
            **{
                method: AsyncMock(return_value=returns.get(method))
                for method in params_by_method
            }
        )
        service = MilkyBotService(lambda _bot_id: bot)

        results = {}
        for method, params in params_by_method.items():
            results[method] = await service.group(
                bot_id=99,
                method=method,
                params=params,
            )
            getattr(bot, method).assert_awaited_once_with(**params)

        self.assertEqual(results["get_group_info"], {"value": 1})
        self.assertEqual(results["get_group_member_info"], {"value": 2})
        self.assertEqual(results["get_group_member_list"], [{"value": 3}])
        with self.assertRaisesRegex(PermissionError, "unsupported"):
            await service.group(bot_id=99, method="quit_group")

    async def test_nonebot_entrypoint_only_blocks_matched_events(self) -> None:
        async def handler(ctx: object) -> None:
            return None

        registry = CommandRegistry()
        registry.register(
            CommandDefinition("ping", "ping", handler, order=1, regex=False)
        )
        message_factory = MatcherFactoryStub()
        with (
            patch("framework.milky.on_message", message_factory),
            patch("framework.milky.on_request", MatcherFactoryStub()),
            patch("framework.milky.on_notice", MatcherFactoryStub()),
        ):
            install_nonebot_entrypoint(
                EventBus(Dispatcher(registry)),
                lifecycle=False,
            )

        self.assertFalse(message_factory.calls[0]["block"])
        callback = message_factory.matchers[0].handlers[0]
        matched = RunningMatcherStub()
        unmatched = RunningMatcherStub()

        await callback(
            matched,
            FakeBot(),
            _message_event(GroupMessageEvent, text="ping"),
        )
        await callback(
            unmatched,
            FakeBot(),
            _message_event(GroupMessageEvent, text="other"),
        )

        self.assertTrue(matched.blocked)
        self.assertFalse(unmatched.blocked)

    async def test_adapts_group_and_private_messages(self) -> None:
        group = adapt_milky_event(
            _message_event(GroupMessageEvent, text="状态", peer_id=123)
        )
        private = adapt_milky_event(
            _message_event(FriendMessageEvent, text="状态", peer_id=10)
        )

        self.assertEqual(group.kind, EventKind.MESSAGE)
        self.assertEqual(group.chat_kind, ChatKind.GROUP)
        self.assertEqual(group.group_id, 123)
        self.assertEqual(group.actor_id, 10)
        self.assertEqual(private.chat_kind, ChatKind.PRIVATE)
        self.assertIsNone(private.group_id)
        self.assertEqual(private.chat_id, 10)

    async def test_adapts_requests_and_notices_with_stable_event_text(self) -> None:
        friend_request = FriendRequestEvent.model_validate(
            {
                "type": "friend_request",
                "self_id": 99,
                "time": 1,
                "data": {
                    "initiator_id": 10,
                    "initiator_uid": "uid-10",
                    "comment": "你好",
                    "via": "search",
                },
            }
        )
        group_request = GroupJoinRequestEvent.model_validate(
            {
                "type": "group_join_request",
                "self_id": 99,
                "time": 1,
                "data": {
                    "group_id": 123,
                    "notification_seq": 8,
                    "is_filtered": False,
                    "initiator_id": 10,
                    "comment": "请通过",
                },
            }
        )
        notice = GroupMuteEvent.model_validate(
            {
                "type": "group_mute",
                "self_id": 99,
                "time": 1,
                "data": {
                    "group_id": 123,
                    "user_id": 10,
                    "duration": 60,
                    "operator_id": 99,
                },
            }
        )

        friend_standard = adapt_milky_event(friend_request)
        group_standard = adapt_milky_event(group_request)
        notice_standard = adapt_milky_event(notice)

        self.assertEqual(friend_standard.kind, EventKind.REQUEST)
        self.assertEqual(friend_standard.text, "friend_request")
        self.assertEqual(friend_standard.chat_kind, ChatKind.PRIVATE)
        self.assertEqual(group_standard.chat_kind, ChatKind.GROUP)
        self.assertEqual(group_standard.permission_group_id, 123)
        self.assertEqual(notice_standard.kind, EventKind.NOTICE)
        self.assertEqual(notice_standard.text, "group_mute")
        self.assertEqual(notice_standard.actor_id, 99)

    async def test_request_event_dispatches_without_message_text(self) -> None:
        called = False

        async def handler(ctx: object) -> str:
            nonlocal called
            called = True
            return ctx.event.data["comment"]

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "join-request",
                "group_join_request",
                handler,
                order=1,
                regex=False,
                event_kinds=frozenset({EventKind.REQUEST}),
                chat_kinds=frozenset({ChatKind.GROUP}),
            )
        )
        bus = EventBus(Dispatcher(registry))
        bridge = MilkyNoneBotBridge(bus)
        event = GroupJoinRequestEvent.model_validate(
            {
                "type": "group_join_request",
                "self_id": 99,
                "time": 1,
                "data": {
                    "group_id": 123,
                    "notification_seq": 8,
                    "is_filtered": False,
                    "initiator_id": 10,
                    "comment": "请通过",
                },
            }
        )

        outcome = await bridge.publish(FakeBot(), event)  # type: ignore[arg-type]

        self.assertTrue(called)
        self.assertEqual(outcome.result, "请通过")

    async def test_live_roles_and_reply_sink_route_to_group_and_private(self) -> None:
        bot = FakeBot()

        async def handler(ctx: object) -> None:
            self.assertEqual(ctx.actor_role, Role.GROUP_OWNER.value)
            self.assertEqual(ctx.bot_role, Role.ADMIN.value)
            await ctx.reply("群内回复")
            await ctx.reply("私聊回复", ReplyTarget.actor_private())

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "ping",
                "ping",
                handler,
                order=1,
                regex=False,
            )
        )
        dispatcher = Dispatcher(
            registry,
            reply_sink=MilkyReplySink(lambda _bot_id: bot),  # type: ignore[arg-type]
        )
        bus = EventBus(dispatcher)
        bridge = MilkyNoneBotBridge(bus)

        outcome = await bridge.publish(
            bot,  # type: ignore[arg-type]
            _message_event(GroupMessageEvent, text="ping"),
        )

        self.assertEqual(outcome.status.value, "executed")
        self.assertEqual(bot.sent_groups, [(123, "群内回复")])
        self.assertEqual(bot.sent_private, [(10, "私聊回复")])
        self.assertEqual(
            bot.lookups,
            [(123, 10, False), (123, 99, False)],
        )

    async def test_group_message_uses_sender_role_without_member_lookup(self) -> None:
        bot = FakeBot()
        event = _message_event(GroupMessageEvent, text="ping")
        event.data = event.data.__class__.model_validate(
            {
                **event.data.model_dump(),
                "group_member": {
                    "user_id": 10, "group_id": 123, "role": "admin",
                    "nickname": "管理员", "sex": "unknown", "card": "",
                    "title": "", "level": 0, "join_time": 0,
                    "last_sent_time": 0,
                },
            }
        )
        standard = adapt_milky_event(event)
        actor_role, bot_role = await MilkyNoneBotBridge(
            EventBus(Dispatcher(CommandRegistry()))
        ).role_resolver(bot, standard)

        self.assertEqual(actor_role, Role.ADMIN)
        self.assertEqual(bot_role, Role.ADMIN)
        self.assertEqual(bot.lookups, [(123, 99, False)])

    async def test_bot_role_is_reused_until_cache_expires(self) -> None:
        bot = FakeBot()
        resolver = MilkyNoneBotBridge(
            EventBus(Dispatcher(CommandRegistry()))
        ).role_resolver
        event = adapt_milky_event(_message_event(GroupMessageEvent, text="ping"))
        with patch("framework.milky.time.monotonic", side_effect=[0, 0, 10, 31, 31]):
            await resolver(bot, event)
            await resolver(bot, event)
            await resolver(bot, event)
        self.assertEqual(
            bot.lookups,
            [(123, 10, False), (123, 99, False),
             (123, 10, False), (123, 10, False), (123, 99, False)],
        )

    async def test_explicit_standard_event_keeps_unrelated_reply_targets(self) -> None:
        replies = []

        async def sink(reply: object) -> None:
            replies.append(reply)

        async def handler(ctx: object) -> None:
            await ctx.reply("指定群", ReplyTarget.group(456))

        registry = CommandRegistry()
        registry.register(
            CommandDefinition("reply", "回复", handler, order=1, regex=False)
        )
        outcome = await Dispatcher(registry, reply_sink=sink).dispatch(
            StandardEvent(
                kind=EventKind.MESSAGE,
                text="回复",
                bot_id=99,
                actor_id=10,
                chat_id=123,
                chat_kind=ChatKind.GROUP,
                group_id=123,
            )
        )

        self.assertEqual(outcome.status.value, "executed")
        self.assertEqual(replies[0].target, ReplyTarget.group(456))
        self.assertEqual(replies[0].bot_id, 99)
