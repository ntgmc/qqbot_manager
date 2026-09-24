from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from nonebot import get_driver, on_message, on_notice, on_request
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import Event, MessageEvent, NoticeEvent, RequestEvent
from nonebot.compat import model_dump
from nonebot.matcher import Matcher

from .events import EventBus
from .models import (
    ChatKind,
    DispatchStatus,
    EventKind,
    Reply,
    ReplyTarget,
    Role,
    StandardEvent,
)


BotResolver = Callable[[int], Bot | Awaitable[Bot]]
RoleResolver = Callable[
    [Bot, StandardEvent], Awaitable[tuple[Role | str, Role | str]]
]


class MilkyBotService:
    _REQUEST_METHODS = frozenset(
        {
            "accept_friend_request",
            "reject_friend_request",
            "accept_group_request",
            "reject_group_request",
            "accept_group_invitation",
            "reject_group_invitation",
        }
    )
    _GROUP_METHODS = frozenset(
        {
            "get_group_info",
            "get_group_member_info",
            "get_group_member_list",
            "kick_group_member",
            "set_group_member_admin",
            "set_group_member_mute",
            "set_group_whole_mute",
        }
    )

    def __init__(self, bot_resolver: BotResolver | None = None) -> None:
        self._bot_resolver = bot_resolver or _nonebot_bot_resolver

    async def request(
        self,
        *,
        bot_id: int,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        return await self._call(bot_id, method, params, self._REQUEST_METHODS)

    async def group(
        self,
        *,
        bot_id: int,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        return _api_result(
            await self._call(bot_id, method, params, self._GROUP_METHODS)
        )

    async def _call(
        self,
        bot_id: int,
        method: str,
        params: Mapping[str, Any] | None,
        allowed: frozenset[str],
    ) -> Any:
        if not isinstance(method, str) or method not in allowed:
            raise PermissionError(f"unsupported Milky API method: {method}")
        if params is not None and not isinstance(params, Mapping):
            raise ValueError("params must be an object")
        bot = await _resolve_bot(
            self._bot_resolver,
            _positive_integer(bot_id, "bot_id"),
        )
        return await getattr(bot, method)(**dict(params or {}))


def register_milky_adapters(event_bus: EventBus) -> None:
    event_bus.register_adapter(MessageEvent, adapt_milky_event)
    event_bus.register_adapter(RequestEvent, adapt_milky_event)
    event_bus.register_adapter(NoticeEvent, adapt_milky_event)
    event_bus.register_adapter(Event, adapt_milky_event)


def adapt_milky_event(event: Event) -> StandardEvent:
    data = _dump_data(event.data)
    group_id = _group_id(event)
    chat_id = _chat_id(event, group_id)
    chat_kind = _chat_kind(event, group_id, chat_id)
    if isinstance(event, MessageEvent):
        kind = EventKind.MESSAGE
        text = str(event.message)
        bot_mentioned = _bot_mentioned(event)
        replying_to_bot = _replying_to_bot(event)
    elif isinstance(event, RequestEvent):
        kind = EventKind.REQUEST
        text = event.event_type
        bot_mentioned = False
        replying_to_bot = False
    elif isinstance(event, NoticeEvent):
        kind = EventKind.NOTICE
        text = event.event_type
        bot_mentioned = False
        replying_to_bot = False
    else:
        kind = EventKind.NOTICE
        text = event.event_type
        bot_mentioned = False
        replying_to_bot = False

    data["event_type"] = event.event_type
    return StandardEvent(
        kind=kind,
        text=text,
        bot_id=int(event.self_id),
        actor_id=_actor_id(event),
        chat_id=chat_id,
        chat_kind=chat_kind,
        group_id=group_id,
        target_group_id=group_id,
        bot_mentioned=bot_mentioned,
        replying_to_bot=replying_to_bot,
        data=data,
    )


class MilkyReplySink:
    def __init__(self, bot_resolver: BotResolver | None = None) -> None:
        self.bot_resolver = bot_resolver or _nonebot_bot_resolver

    async def __call__(self, reply: Reply) -> None:
        if reply.bot_id is None:
            raise ValueError("reply is missing bot_id")
        bot = await _resolve_bot(self.bot_resolver, reply.bot_id)
        target = reply.target
        if target.kind == ReplyTarget.GROUP and target.target_id is not None:
            await bot.send_group_message(
                group_id=target.target_id,
                message=reply.payload,
            )
            return
        if target.kind == ReplyTarget.PRIVATE and target.target_id is not None:
            await bot.send_private_message(
                user_id=target.target_id,
                message=reply.payload,
            )
            return
        raise ValueError(f"unsupported reply target: {target!r}")


class MilkyRoleResolver:
    BOT_ROLE_CACHE_SECONDS = 30.0

    def __init__(
        self,
        *,
        owner_ids: Sequence[int] = (),
        super_admin_ids: Sequence[int] = (),
    ) -> None:
        self.owner_ids = frozenset(int(user_id) for user_id in owner_ids)
        self.super_admin_ids = frozenset(int(user_id) for user_id in super_admin_ids)
        self._bot_roles: dict[tuple[int, int], tuple[float, Role]] = {}

    async def __call__(
        self,
        bot: Bot,
        event: StandardEvent,
    ) -> tuple[Role, Role]:
        actor_role = self._global_role(event.actor_id)
        group_id = event.permission_group_id
        if group_id is not None:
            if actor_role is Role.MEMBER and event.actor_id is not None:
                member = event.data.get("group_member")
                if (
                    event.kind == EventKind.MESSAGE
                    and event.group_id == group_id
                    and isinstance(member, Mapping)
                    and _int_or_none(member.get("user_id")) == event.actor_id
                ):
                    actor_role = {
                        "owner": Role.GROUP_OWNER,
                        "admin": Role.ADMIN,
                    }.get(str(member.get("role")), Role.MEMBER)
                else:
                    actor_role = await self._group_role(bot, group_id, event.actor_id)
            key = (int(bot.self_id), group_id)
            now = time.monotonic()
            cached = self._bot_roles.get(key)
            if cached is not None and now - cached[0] < self.BOT_ROLE_CACHE_SECONDS:
                bot_role = cached[1]
            else:
                bot_role = await self._group_role(bot, group_id, int(bot.self_id))
                if len(self._bot_roles) >= 1_024:
                    self._bot_roles.clear()
                self._bot_roles[key] = (time.monotonic(), bot_role)
        else:
            bot_role = Role.MEMBER
        return actor_role, bot_role

    def _global_role(self, user_id: int | None) -> Role:
        if user_id in self.owner_ids:
            return Role.OWNER
        if user_id in self.super_admin_ids:
            return Role.SUPER_ADMIN
        return Role.MEMBER

    async def _group_role(self, bot: Bot, group_id: int, user_id: int) -> Role:
        try:
            member = await bot.get_group_member_info(
                group_id=group_id,
                user_id=user_id,
                no_cache=False,
            )
        except Exception:
            return Role.MEMBER
        return {
            "owner": Role.GROUP_OWNER,
            "admin": Role.ADMIN,
            "member": Role.MEMBER,
        }.get(str(member.role), Role.MEMBER)


class MilkyNoneBotBridge:
    def __init__(
        self,
        event_bus: EventBus,
        *,
        role_resolver: RoleResolver | None = None,
    ) -> None:
        self.event_bus = event_bus
        self.role_resolver = role_resolver or MilkyRoleResolver()
        register_milky_adapters(event_bus)

    async def publish(self, bot: Bot, event: Event):
        standard_event = await self.event_bus.adapters.adapt(event)
        actor_role, bot_role = await self.role_resolver(bot, standard_event)
        return await self.event_bus.publish(
            standard_event,
            actor_role=actor_role,
            bot_role=bot_role,
        )


def install_nonebot_entrypoint(
    event_bus: EventBus,
    *,
    role_resolver: RoleResolver | None = None,
    priority: int = 1,
    block: bool = True,
    lifecycle: bool = True,
) -> MilkyNoneBotBridge:
    bridge = MilkyNoneBotBridge(event_bus, role_resolver=role_resolver)
    if event_bus.dispatcher.reply_sink is None:
        event_bus.dispatcher.reply_sink = MilkyReplySink()

    async def publish(matcher: Matcher, bot: Bot, event: Event) -> None:
        outcome = await bridge.publish(bot, event)
        if block and outcome.status is not DispatchStatus.NOT_MATCHED:
            matcher.stop_propagation()

    message_matcher = on_message(priority=priority, block=False)

    @message_matcher.handle()
    async def _handle_message(
        matcher: Matcher,
        bot: Bot,
        event: MessageEvent,
    ) -> None:
        await publish(matcher, bot, event)

    request_matcher = on_request(priority=priority, block=False)

    @request_matcher.handle()
    async def _handle_request(
        matcher: Matcher,
        bot: Bot,
        event: RequestEvent,
    ) -> None:
        await publish(matcher, bot, event)

    notice_matcher = on_notice(priority=priority, block=False)

    @notice_matcher.handle()
    async def _handle_notice(
        matcher: Matcher,
        bot: Bot,
        event: NoticeEvent,
    ) -> None:
        await publish(matcher, bot, event)

    if lifecycle:
        driver = get_driver()

        @driver.on_startup
        async def _framework_startup() -> None:
            await event_bus.startup()

        @driver.on_shutdown
        async def _framework_shutdown() -> None:
            await event_bus.shutdown()

    return bridge


def _nonebot_bot_resolver(bot_id: int) -> Bot:
    from nonebot import get_bot

    return get_bot(str(bot_id))  # type: ignore[return-value]


async def _resolve_bot(resolver: BotResolver, bot_id: int) -> Bot:
    bot = resolver(bot_id)
    return await bot if inspect.isawaitable(bot) else bot


def _positive_integer(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be a positive integer") from error
    if result <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return result


def _api_result(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _api_result(item) for key, item in value.items()}
    if isinstance(value, Sequence):
        return [_api_result(item) for item in value]
    return _api_result(model_dump(value))


def _dump_data(value: Any) -> dict[str, Any]:
    dumped = model_dump(value) if not isinstance(value, Mapping) else dict(value)
    return dict(dumped) if isinstance(dumped, Mapping) else {"value": dumped}


def _data_value(event: Event, *names: str) -> Any:
    data = event.data
    for name in names:
        value = data.get(name) if isinstance(data, Mapping) else getattr(data, name, None)
        if value is not None:
            return value
    return None


def _group_id(event: Event) -> int | None:
    scene = _data_value(event, "message_scene")
    if scene == "group":
        return _int_or_none(_data_value(event, "peer_id"))
    return _int_or_none(_data_value(event, "group_id"))


def _chat_id(event: Event, group_id: int | None) -> int | None:
    if isinstance(event, MessageEvent):
        return _int_or_none(_data_value(event, "peer_id"))
    if group_id is not None:
        return group_id
    return _int_or_none(
        _data_value(event, "peer_id", "user_id", "initiator_id", "sender_id")
    )


def _chat_kind(
    event: Event,
    group_id: int | None,
    chat_id: int | None,
) -> ChatKind | None:
    scene = _data_value(event, "message_scene")
    if scene == "friend" or getattr(event, "is_private", False):
        return ChatKind.PRIVATE
    if group_id is not None:
        return ChatKind.GROUP
    if chat_id is not None and isinstance(event, RequestEvent):
        return ChatKind.PRIVATE
    return None


def _actor_id(event: Event) -> int | None:
    if isinstance(event, MessageEvent):
        return _int_or_none(_data_value(event, "sender_id"))
    return _int_or_none(
        _data_value(event, "operator_id", "initiator_id", "user_id", "sender_id")
    )


def _bot_mentioned(event: MessageEvent) -> bool:
    if _data_value(event, "message_scene") != "group":
        return False
    message = getattr(event, "original_message", event.message)
    return any(
        segment.type == "mention"
        and str(segment.data.get("user_id")) == str(event.self_id)
        for segment in message
    )


def _replying_to_bot(event: MessageEvent) -> bool:
    reply = getattr(event, "reply", None)
    return reply is not None and str(reply.sender_id) == str(event.self_id)


def _int_or_none(value: Any) -> int | None:
    return None if value is None else int(value)
