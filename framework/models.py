from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping, TYPE_CHECKING


if TYPE_CHECKING:
    from .context import CommandContext


class EventKind(str, Enum):
    MESSAGE = "message"
    REQUEST = "request"
    NOTICE = "notice"
    TIMER = "timer"
    STARTUP = "startup"
    SHUTDOWN = "shutdown"


class ChatKind(str, Enum):
    PRIVATE = "private"
    GROUP = "group"
    OTHER = "other"


class AddressMode(str, Enum):
    ANY = "any"
    MENTION = "mention"
    REPLY = "reply"
    MENTION_OR_REPLY = "mention_or_reply"


class Role(str, Enum):
    MEMBER = "member"
    ADMIN = "admin"
    GROUP_OWNER = "group_owner"
    SUPER_ADMIN = "super_admin"
    OWNER = "owner"


class ConcurrencyMode(str, Enum):
    PARALLEL = "parallel"
    SERIAL = "serial"
    DROP = "drop"


class DispatchStatus(str, Enum):
    NOT_MATCHED = "not_matched"
    EXECUTED = "executed"
    INTERCEPTED = "intercepted"
    ERROR = "error"


RoleValue = Role | str
HandlerResult = Any
CheckResult = bool | str | None
Handler = Callable[["CommandContext"], Awaitable[HandlerResult]]
CheckHandler = Callable[["CommandContext"], Awaitable[CheckResult]]
KeyFactory = Callable[["CommandContext"], str]
InterceptHandler = Callable[
    ["CommandContext", "Denial"], Awaitable[str | None] | str | None
]


def normalize_role(value: RoleValue) -> Role:
    return value if isinstance(value, Role) else Role(str(value))


def role_allows(actual: RoleValue, minimum: RoleValue) -> bool:
    ranks = {
        Role.MEMBER: 0,
        Role.ADMIN: 1,
        Role.GROUP_OWNER: 2,
        Role.SUPER_ADMIN: 3,
        Role.OWNER: 4,
    }
    return ranks[normalize_role(actual)] >= ranks[normalize_role(minimum)]


def normalize_text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


@dataclass(frozen=True, slots=True)
class StandardEvent:
    kind: EventKind | str
    text: str = ""
    bot_id: int = 0
    actor_id: int | None = None
    chat_id: int | None = None
    chat_kind: ChatKind | str | None = None
    group_id: int | None = None
    target_group_id: int | None = None
    bot_mentioned: bool = False
    replying_to_bot: bool = False
    data: Mapping[str, Any] = field(default_factory=dict)

    @property
    def permission_group_id(self) -> int | None:
        return self.target_group_id or self.group_id

    def with_text(self, text: str) -> StandardEvent:
        return StandardEvent(
            kind=self.kind,
            text=text,
            bot_id=self.bot_id,
            actor_id=self.actor_id,
            chat_id=self.chat_id,
            chat_kind=self.chat_kind,
            group_id=self.group_id,
            target_group_id=self.target_group_id,
            bot_mentioned=self.bot_mentioned,
            replying_to_bot=self.replying_to_bot,
            data=self.data,
        )


@dataclass(frozen=True, slots=True)
class ReplyTarget:
    kind: str
    target_id: int | None = None

    CURRENT_CHAT = "current_chat"
    CURRENT_GROUP = "current_group"
    ACTOR_PRIVATE = "actor_private"
    GROUP = "group"
    PRIVATE = "private"

    @classmethod
    def current_chat(cls) -> ReplyTarget:
        return cls(cls.CURRENT_CHAT)

    @classmethod
    def current_group(cls) -> ReplyTarget:
        return cls(cls.CURRENT_GROUP)

    @classmethod
    def actor_private(cls) -> ReplyTarget:
        return cls(cls.ACTOR_PRIVATE)

    @classmethod
    def group(cls, group_id: int) -> ReplyTarget:
        return cls(cls.GROUP, int(group_id))

    @classmethod
    def private(cls, user_id: int) -> ReplyTarget:
        return cls(cls.PRIVATE, int(user_id))


@dataclass(frozen=True, slots=True)
class Reply:
    target: ReplyTarget
    payload: Any
    bot_id: int | None = None


@dataclass(frozen=True, slots=True)
class RateWindow:
    max_calls: int
    seconds: float

    def __post_init__(self) -> None:
        if self.max_calls <= 0:
            raise ValueError("max_calls must be positive")
        if self.seconds <= 0:
            raise ValueError("seconds must be positive")


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    interval_seconds: float = 0.0
    windows: tuple[RateWindow, ...] = ()
    key: str | KeyFactory = "{command}:{bot_id}:{chat_id}:{actor_id}"

    def __post_init__(self) -> None:
        if self.interval_seconds < 0:
            raise ValueError("interval_seconds cannot be negative")

    @property
    def enabled(self) -> bool:
        return self.interval_seconds > 0 or bool(self.windows)


@dataclass(frozen=True, slots=True)
class Denial:
    reason: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    status: DispatchStatus
    command: str | None = None
    result: Any = None
    replies: tuple[Reply, ...] = ()
    denial: Denial | None = None
    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class CommandDefinition:
    name: str
    pattern: str
    handler: Handler
    order: int
    event_kinds: frozenset[EventKind | str] = frozenset({EventKind.MESSAGE})
    chat_kinds: frozenset[ChatKind | str] = frozenset(
        {ChatKind.PRIVATE, ChatKind.GROUP}
    )
    regex: bool = True
    address_mode: AddressMode = AddressMode.ANY
    minimum_role: Role = Role.MEMBER
    bot_minimum_role: Role | None = None
    check: CheckHandler | None = None
    intercept: str | InterceptHandler | None = None
    default_reply_target: ReplyTarget = field(
        default_factory=ReplyTarget.current_chat
    )
    rate_limit: RateLimitPolicy = field(default_factory=RateLimitPolicy)
    concurrency: ConcurrencyMode = ConcurrencyMode.PARALLEL
    queue_limit: int = 0
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("command name cannot be empty")
        if not self.pattern:
            raise ValueError("command pattern cannot be empty")
        if self.order < 0:
            raise ValueError("command order cannot be negative")
        if self.queue_limit < 0:
            raise ValueError("queue_limit cannot be negative")
        if self.bot_minimum_role not in (None, Role.ADMIN, Role.GROUP_OWNER):
            raise ValueError("bot_minimum_role must be admin or group_owner")
        if self.regex:
            re.compile(self.pattern)

    def matches(self, event: StandardEvent) -> re.Match[str] | None:
        if not self.enabled:
            return None
        if event.kind not in self.event_kinds:
            return None
        if (
            self.chat_kinds
            and event.chat_kind is not None
            and event.chat_kind not in self.chat_kinds
        ):
            return None
        pattern = self.pattern if self.regex else re.escape(self.pattern)
        return re.fullmatch(pattern, normalize_text(event.text))
