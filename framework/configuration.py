from __future__ import annotations

import asyncio
import inspect
import json
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .dispatcher import CommandRegistry, Dispatcher
from .limits import InMemoryRateLimiter
from .models import (
    AddressMode,
    ChatKind,
    CommandDefinition,
    ConcurrencyMode,
    EventKind,
    RateLimitPolicy,
    RateWindow,
    ReplyTarget,
    Role,
    StandardEvent,
)
from .runner import ScriptRunner, validate_script
from .storage import MemoryStateStore, StateStore


COMMANDS_NAMESPACE = "framework.commands"
COMMANDS_KEY = "catalog"


class RevisionConflict(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class TimerSchedule:
    interval_seconds: float
    bot_id: int
    event_text: str
    initial_delay_seconds: float | None = None
    target_group_id: int | None = None

    def __post_init__(self) -> None:
        interval = _positive_number(self.interval_seconds, "timer.interval_seconds")
        delay = self.initial_delay_seconds
        if delay is not None:
            delay = _non_negative_number(delay, "timer.initial_delay_seconds")
        bot_id = _positive_integer(self.bot_id, "timer.bot_id")
        event_text = (
            self.event_text.strip()
            if isinstance(self.event_text, str)
            else ""
        )
        if not event_text:
            raise ValueError("timer.event_text cannot be empty")
        target_group_id = self.target_group_id
        if target_group_id is not None:
            target_group_id = _positive_integer(
                target_group_id,
                "timer.target_group_id",
            )
        object.__setattr__(self, "interval_seconds", interval)
        object.__setattr__(self, "initial_delay_seconds", delay)
        object.__setattr__(self, "bot_id", bot_id)
        object.__setattr__(self, "event_text", event_text)
        object.__setattr__(self, "target_group_id", target_group_id)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "interval_seconds": self.interval_seconds,
            "initial_delay_seconds": self.initial_delay_seconds,
            "bot_id": self.bot_id,
            "event_text": self.event_text,
            "target_group_id": self.target_group_id,
        }


@dataclass(frozen=True, slots=True)
class CommandConfig:
    name: str
    pattern: str
    source: str
    order: int
    check_source: str | None = None
    event_kinds: tuple[str, ...] = (EventKind.MESSAGE.value,)
    chat_kinds: tuple[str, ...] = (
        ChatKind.PRIVATE.value,
        ChatKind.GROUP.value,
    )
    regex: bool = True
    address_mode: str = AddressMode.ANY.value
    minimum_role: str = Role.MEMBER.value
    bot_minimum_role: str | None = None
    intercept: str | None = None
    default_reply_target: ReplyTarget = field(
        default_factory=ReplyTarget.current_chat
    )
    rate_limit: RateLimitPolicy = field(default_factory=RateLimitPolicy)
    concurrency: str = ConcurrencyMode.PARALLEL.value
    queue_limit: int = 0
    timer: TimerSchedule | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("command name cannot be empty")
        if not isinstance(self.pattern, str) or not self.pattern:
            raise ValueError("command pattern cannot be empty")
        if not isinstance(self.source, str):
            raise ValueError("command source must be a string")
        if not isinstance(self.order, int) or self.order < 0:
            raise ValueError("command order must be a non-negative integer")
        _enum_set(self.event_kinds, EventKind, "event_kinds")
        _enum_set(self.chat_kinds, ChatKind, "chat_kinds")
        _enum_value(self.address_mode, AddressMode, "address_mode")
        _enum_value(self.minimum_role, Role, "minimum_role")
        if self.bot_minimum_role is not None:
            _enum_value(self.bot_minimum_role, Role, "bot_minimum_role")
            if self.bot_minimum_role not in {
                Role.ADMIN.value,
                Role.GROUP_OWNER.value,
            }:
                raise ValueError("bot_minimum_role must be admin or group_owner")
        _enum_value(self.concurrency, ConcurrencyMode, "concurrency")
        if not isinstance(self.queue_limit, int) or self.queue_limit < 0:
            raise ValueError("queue_limit must be a non-negative integer")
        if self.intercept is not None and not isinstance(self.intercept, str):
            raise ValueError("intercept must be a string or null")
        if not isinstance(self.rate_limit.key, str):
            raise ValueError("rate_limit.key must be a string")
        if self.timer is not None:
            if EventKind.TIMER.value not in self.event_kinds:
                raise ValueError("timer schedule requires the timer event kind")
            if self.address_mode != AddressMode.ANY.value:
                raise ValueError("timer schedule requires address_mode 'any'")
            if (
                self.timer.target_group_id is not None
                and ChatKind.GROUP.value not in self.chat_kinds
            ):
                raise ValueError("group timer requires the group chat kind")
        if self.check_source is not None:
            if not isinstance(self.check_source, str):
                raise ValueError("check_source must be a string or null")
            validate_script(self.check_source, "check")
        validate_script(self.source)
        _validate_reply_target(self.default_reply_target)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> CommandConfig:
        allowed = {
            "name",
            "pattern",
            "source",
            "order",
            "check_source",
            "event_kinds",
            "chat_kinds",
            "regex",
            "address_mode",
            "minimum_role",
            "bot_minimum_role",
            "intercept",
            "default_reply_target",
            "rate_limit",
            "concurrency",
            "queue_limit",
            "timer",
            "enabled",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise ValueError(f"unknown command fields: {', '.join(sorted(unknown))}")
        target = _reply_target(payload.get("default_reply_target"))
        rate_limit = _rate_limit(payload.get("rate_limit"))
        return cls(
            name=str(payload.get("name", "")),
            pattern=payload.get("pattern", ""),
            source=payload.get("source", ""),
            order=payload.get("order", 0),
            check_source=payload.get("check_source"),
            event_kinds=_string_tuple(
                payload.get("event_kinds", (EventKind.MESSAGE.value,)),
                "event_kinds",
            ),
            chat_kinds=_string_tuple(
                payload.get(
                    "chat_kinds",
                    (ChatKind.PRIVATE.value, ChatKind.GROUP.value),
                ),
                "chat_kinds",
            ),
            regex=_bool_value(payload.get("regex", True), "regex"),
            address_mode=str(payload.get("address_mode", AddressMode.ANY.value)),
            minimum_role=str(payload.get("minimum_role", Role.MEMBER.value)),
            bot_minimum_role=(
                None
                if payload.get("bot_minimum_role") is None
                else str(payload["bot_minimum_role"])
            ),
            intercept=payload.get("intercept"),
            default_reply_target=target,
            rate_limit=rate_limit,
            concurrency=str(
                payload.get("concurrency", ConcurrencyMode.PARALLEL.value)
            ),
            queue_limit=payload.get("queue_limit", 0),
            timer=_timer_schedule(payload.get("timer")),
            enabled=_bool_value(payload.get("enabled", True), "enabled"),
        )

    def to_mapping(self) -> dict[str, Any]:
        target = self.default_reply_target
        return {
            "name": self.name,
            "pattern": self.pattern,
            "source": self.source,
            "order": self.order,
            "check_source": self.check_source,
            "event_kinds": list(self.event_kinds),
            "chat_kinds": list(self.chat_kinds),
            "regex": self.regex,
            "address_mode": self.address_mode,
            "minimum_role": self.minimum_role,
            "bot_minimum_role": self.bot_minimum_role,
            "intercept": self.intercept,
            "default_reply_target": {
                "kind": target.kind,
                "target_id": target.target_id,
            },
            "rate_limit": {
                "interval_seconds": self.rate_limit.interval_seconds,
                "windows": [
                    {
                        "max_calls": window.max_calls,
                        "seconds": window.seconds,
                    }
                    for window in self.rate_limit.windows
                ],
                "key": self.rate_limit.key,
            },
            "concurrency": self.concurrency,
            "queue_limit": self.queue_limit,
            "timer": None if self.timer is None else self.timer.to_mapping(),
            "enabled": self.enabled,
        }

    def to_definition(self, runner: ScriptRunner) -> CommandDefinition:
        return CommandDefinition(
            name=self.name,
            pattern=self.pattern,
            handler=runner.handler(self.source),
            order=self.order,
            event_kinds=frozenset(EventKind(value) for value in self.event_kinds),
            chat_kinds=frozenset(ChatKind(value) for value in self.chat_kinds),
            regex=self.regex,
            address_mode=AddressMode(self.address_mode),
            minimum_role=Role(self.minimum_role),
            bot_minimum_role=(
                None
                if self.bot_minimum_role is None
                else Role(self.bot_minimum_role)
            ),
            check=(
                None
                if self.check_source is None
                else runner.checker(self.check_source)
            ),
            intercept=self.intercept,
            default_reply_target=self.default_reply_target,
            rate_limit=self.rate_limit,
            concurrency=ConcurrencyMode(self.concurrency),
            queue_limit=self.queue_limit,
            enabled=self.enabled,
        )


@dataclass(frozen=True, slots=True)
class CommandSnapshot:
    revision: int
    drafts: tuple[CommandConfig, ...]
    published: tuple[CommandConfig, ...]


PublishHook = Callable[[CommandSnapshot], Awaitable[None] | None]


class CommandRepository:
    def __init__(
        self,
        store: StateStore | None = None,
        *,
        namespace: str = COMMANDS_NAMESPACE,
    ) -> None:
        self.store = store or MemoryStateStore()
        self.namespace = namespace
        self._lock = asyncio.Lock()

    async def snapshot(self) -> CommandSnapshot:
        async with self._lock:
            return await self._snapshot_unlocked()

    async def save_draft(
        self,
        command: CommandConfig,
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        async with self._lock:
            current = await self._snapshot_unlocked()
            _check_revision(current.revision, expected_revision)
            drafts = _upsert(current.drafts, command)
            _validate_catalog(drafts)
            return await self._write_unlocked(
                current.revision + 1,
                drafts,
                current.published,
            )

    async def delete_draft(
        self,
        name: str,
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        async with self._lock:
            current = await self._snapshot_unlocked()
            _check_revision(current.revision, expected_revision)
            drafts = tuple(command for command in current.drafts if command.name != name)
            if len(drafts) == len(current.drafts):
                raise KeyError(name)
            return await self._write_unlocked(
                current.revision + 1,
                drafts,
                current.published,
            )

    async def publish(
        self,
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        async with self._lock:
            current = await self._snapshot_unlocked()
            _check_revision(current.revision, expected_revision)
            _validate_catalog(current.drafts)
            return await self._write_unlocked(
                current.revision + 1,
                current.drafts,
                current.drafts,
            )

    async def reorder(
        self,
        names: Iterable[str],
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        async with self._lock:
            current = await self._snapshot_unlocked()
            _check_revision(current.revision, expected_revision)
            ordered_names = tuple(names)
            if len(set(ordered_names)) != len(ordered_names):
                raise ValueError("command order contains duplicate names")
            drafts = {command.name: command for command in current.drafts}
            if set(ordered_names) != set(drafts):
                raise ValueError("command order must include every draft exactly once")
            reordered = tuple(
                replace(drafts[name], order=index)
                for index, name in enumerate(ordered_names)
            )
            return await self._write_unlocked(
                current.revision + 1,
                reordered,
                current.published,
            )

    async def _snapshot_unlocked(self) -> CommandSnapshot:
        raw = await self.store.get(
            self.namespace,
            COMMANDS_KEY,
            {"revision": 0, "drafts": [], "published": []},
        )
        if not isinstance(raw, Mapping):
            raise ValueError("command catalog is invalid")
        revision = raw.get("revision", 0)
        if not isinstance(revision, int) or revision < 0:
            raise ValueError("command catalog revision is invalid")
        drafts = _configs(raw.get("drafts", raw.get("published", [])))
        published = _configs(raw.get("published", []))
        _validate_catalog(drafts)
        _validate_catalog(published)
        return CommandSnapshot(revision, drafts, published)

    async def _write_unlocked(
        self,
        revision: int,
        drafts: Iterable[CommandConfig],
        published: Iterable[CommandConfig],
    ) -> CommandSnapshot:
        payload = {
            "revision": revision,
            "drafts": [command.to_mapping() for command in drafts],
            "published": [command.to_mapping() for command in published],
        }
        json.dumps(payload, ensure_ascii=False)
        await self.store.set(self.namespace, COMMANDS_KEY, payload)
        return CommandSnapshot(
            revision,
            tuple(_sort_commands(drafts)),
            tuple(_sort_commands(published)),
        )


class CommandManager:
    def __init__(
        self,
        dispatcher: Dispatcher,
        *,
        repository: CommandRepository | None = None,
        runner: ScriptRunner | None = None,
        on_publish: PublishHook | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.repository = repository or CommandRepository(dispatcher.state_store)
        self.runner = runner or ScriptRunner()
        self.on_publish = on_publish

    async def load(self) -> CommandSnapshot:
        snapshot = await self.repository.snapshot()
        self.dispatcher.registry.replace_all(
            command.to_definition(self.runner) for command in snapshot.published
        )
        return snapshot

    async def validate(
        self,
        document: CommandConfig | Mapping[str, Any],
    ) -> CommandConfig:
        command = _as_config(document)
        command.to_definition(self.runner)
        return command

    async def save_draft(
        self,
        document: CommandConfig | Mapping[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        command = await self.validate(document)
        return await self.repository.save_draft(
            command,
            expected_revision=expected_revision,
        )

    async def delete_draft(
        self,
        name: str,
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        return await self.repository.delete_draft(
            name,
            expected_revision=expected_revision,
        )

    async def publish(self, *, expected_revision: int | None = None) -> CommandSnapshot:
        snapshot = await self.repository.publish(expected_revision=expected_revision)
        self.dispatcher.registry.replace_all(
            command.to_definition(self.runner) for command in snapshot.published
        )
        if self.on_publish is not None:
            result = self.on_publish(snapshot)
            if inspect.isawaitable(result):
                await result
        return snapshot

    async def reorder(
        self,
        names: Iterable[str],
        *,
        expected_revision: int | None = None,
    ) -> CommandSnapshot:
        return await self.repository.reorder(
            names,
            expected_revision=expected_revision,
        )

    async def execute(
        self,
        document: CommandConfig | Mapping[str, Any],
        event: StandardEvent,
        *,
        actor_role: Role | str = Role.MEMBER,
        bot_role: Role | str = Role.MEMBER,
    ):
        command = await self.validate(document)
        snapshot = await self.repository.snapshot()
        source_commands = snapshot.drafts or snapshot.published
        definitions = [
            command.to_definition(self.runner)
            if item.name == command.name
            else item.to_definition(self.runner)
            for item in source_commands
        ]
        if all(item.name != command.name for item in source_commands):
            definitions.append(command.to_definition(self.runner))
        registry = CommandRegistry()
        registry.replace_all(definitions)
        preview = Dispatcher(
            registry,
            limiter=InMemoryRateLimiter(),
            max_nested_depth=self.dispatcher.max_nested_depth,
            state_store=self.dispatcher.state_store,
            services=self.dispatcher.services,
        )
        return await preview.dispatch(
            event,
            actor_role=actor_role,
            bot_role=bot_role,
            emit=False,
        )


def _as_config(document: CommandConfig | Mapping[str, Any]) -> CommandConfig:
    if isinstance(document, CommandConfig):
        return document
    if not isinstance(document, Mapping):
        raise ValueError("command document must be an object")
    return CommandConfig.from_mapping(document)


def _configs(value: Any) -> tuple[CommandConfig, ...]:
    if not isinstance(value, list):
        raise ValueError("command catalog entries must be a list")
    return tuple(CommandConfig.from_mapping(item) for item in value)


def _sort_commands(commands: Iterable[CommandConfig]) -> tuple[CommandConfig, ...]:
    return tuple(sorted(commands, key=lambda command: command.order))


def _upsert(
    commands: Iterable[CommandConfig],
    replacement: CommandConfig,
) -> tuple[CommandConfig, ...]:
    result = [command for command in commands if command.name != replacement.name]
    result.append(replacement)
    return _sort_commands(result)


def _validate_catalog(commands: Iterable[CommandConfig]) -> None:
    names: set[str] = set()
    orders: set[int] = set()
    for command in commands:
        if command.name in names:
            raise ValueError(f"duplicate command name: {command.name}")
        if command.order in orders:
            raise ValueError(f"duplicate command order: {command.order}")
        names.add(command.name)
        orders.add(command.order)


def _check_revision(current: int, expected: int | None) -> None:
    if expected is not None and expected != current:
        raise RevisionConflict(
            f"command catalog changed: expected {expected}, current {current}"
        )


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field_name} must be a list")
    if any(not isinstance(item, str) for item in value):
        raise ValueError(f"{field_name} entries must be strings")
    return tuple(dict.fromkeys(value))


def _enum_set(value: Iterable[str], enum_type: type[Any], field_name: str) -> None:
    for item in value:
        _enum_value(item, enum_type, field_name)


def _enum_value(value: Any, enum_type: type[Any], field_name: str) -> Any:
    try:
        return enum_type(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid {field_name}: {value!r}") from error


def _bool_value(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be boolean")
    return value


def _timer_schedule(value: Any) -> TimerSchedule | None:
    if value is None:
        return None
    if isinstance(value, TimerSchedule):
        return value
    if not isinstance(value, Mapping):
        raise ValueError("timer must be an object or null")
    allowed = {
        "interval_seconds",
        "initial_delay_seconds",
        "bot_id",
        "event_text",
        "target_group_id",
    }
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"unknown timer fields: {', '.join(sorted(unknown))}")
    return TimerSchedule(
        interval_seconds=value.get("interval_seconds", 0),
        initial_delay_seconds=value.get("initial_delay_seconds"),
        bot_id=value.get("bot_id", 0),
        event_text=value.get("event_text", ""),
        target_group_id=value.get("target_group_id"),
    )


def _non_negative_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field_name} must be a number") from error
    if not math.isfinite(result):
        raise ValueError(f"{field_name} must be finite")
    if result < 0:
        raise ValueError(f"{field_name} cannot be negative")
    return result


def _positive_number(value: Any, field_name: str) -> float:
    result = _non_negative_number(value, field_name)
    if result <= 0:
        raise ValueError(f"{field_name} must be positive")
    return result


def _positive_integer(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{field_name} must be an integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field_name} must be an integer") from error
    if result <= 0:
        raise ValueError(f"{field_name} must be positive")
    return result


def _reply_target(value: Any) -> ReplyTarget:
    if value is None:
        return ReplyTarget.current_chat()
    if isinstance(value, ReplyTarget):
        target = value
    elif isinstance(value, Mapping) and "kind" in value:
        kind = str(value["kind"])
        target_id = value.get("target_id")
        if kind in {ReplyTarget.GROUP, ReplyTarget.PRIVATE}:
            if target_id is None:
                raise ValueError("concrete reply target requires target_id")
            target_id = int(target_id)
        target = ReplyTarget(kind, target_id)
    else:
        raise ValueError("default_reply_target must be an object")
    _validate_reply_target(target)
    return target


def _validate_reply_target(target: ReplyTarget) -> None:
    kinds = {
        ReplyTarget.CURRENT_CHAT,
        ReplyTarget.CURRENT_GROUP,
        ReplyTarget.ACTOR_PRIVATE,
        ReplyTarget.GROUP,
        ReplyTarget.PRIVATE,
    }
    if target.kind not in kinds:
        raise ValueError(f"invalid reply target: {target.kind}")
    if target.kind in {ReplyTarget.GROUP, ReplyTarget.PRIVATE}:
        if target.target_id is None or int(target.target_id) <= 0:
            raise ValueError("concrete reply target requires a positive target_id")


def _rate_limit(value: Any) -> RateLimitPolicy:
    if value is None:
        return RateLimitPolicy()
    if not isinstance(value, Mapping):
        raise ValueError("rate_limit must be an object")
    windows_value = value.get("windows", [])
    if not isinstance(windows_value, list):
        raise ValueError("rate_limit.windows must be a list")
    windows_list: list[RateWindow] = []
    for item in windows_value:
        if not isinstance(item, Mapping):
            raise ValueError("rate_limit.windows entries must be objects")
        try:
            windows_list.append(
                RateWindow(
                    max_calls=item["max_calls"],
                    seconds=item["seconds"],
                )
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("rate_limit window is invalid") from error
    windows = tuple(windows_list)
    key = value.get("key", RateLimitPolicy().key)
    if not isinstance(key, str):
        raise ValueError("rate_limit.key must be a string")
    return RateLimitPolicy(
        interval_seconds=value.get("interval_seconds", 0.0),
        windows=windows,
        key=key,
    )
