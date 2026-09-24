from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from collections.abc import Iterable
from typing import Any, AsyncIterator, Awaitable, Callable

from .api import FrameworkAPI
from .context import CommandContext
from .limits import InMemoryRateLimiter
from .models import (
    AddressMode,
    CommandDefinition,
    ConcurrencyMode,
    Denial,
    DispatchOutcome,
    DispatchStatus,
    Role,
    StandardEvent,
    normalize_role,
    role_allows,
)
from .services import ServiceRegistry
from .storage import MemoryStateStore, StateStore


class CommandRegistry:
    def __init__(self) -> None:
        self._commands: dict[str, CommandDefinition] = {}

    def register(self, command: CommandDefinition) -> None:
        if command.name in self._commands:
            raise ValueError(f"duplicate command name: {command.name}")
        if any(item.order == command.order for item in self._commands.values()):
            raise ValueError(f"duplicate command order: {command.order}")
        self._commands[command.name] = command

    def get(self, name: str) -> CommandDefinition | None:
        return self._commands.get(name)

    def ordered(self) -> tuple[CommandDefinition, ...]:
        return tuple(sorted(self._commands.values(), key=lambda item: item.order))

    def replace_all(self, commands: Iterable[CommandDefinition]) -> None:
        replacement: dict[str, CommandDefinition] = {}
        orders: set[int] = set()
        for command in commands:
            if command.name in replacement:
                raise ValueError(f"duplicate command name: {command.name}")
            if command.order in orders:
                raise ValueError(f"duplicate command order: {command.order}")
            replacement[command.name] = command
            orders.add(command.order)
        self._commands = replacement


class _ConcurrencyRejected(RuntimeError):
    pass


class _Gate:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiters = 0


ReplySink = Callable[[Any], Awaitable[None]]


class Dispatcher:
    def __init__(
        self,
        registry: CommandRegistry,
        *,
        limiter: InMemoryRateLimiter | None = None,
        reply_sink: ReplySink | None = None,
        max_nested_depth: int = 8,
        state_store: StateStore | None = None,
        services: ServiceRegistry | None = None,
    ) -> None:
        self.registry = registry
        self.limiter = limiter or InMemoryRateLimiter()
        self.reply_sink = reply_sink
        self.max_nested_depth = max_nested_depth
        self.state_store = state_store or MemoryStateStore()
        self.services = services or ServiceRegistry()
        self._gates: dict[tuple[str, str], _Gate] = {}
        self._gates_lock = asyncio.Lock()

    async def dispatch(
        self,
        event: StandardEvent,
        *,
        actor_role: Role | str = Role.MEMBER,
        bot_role: Role | str = Role.MEMBER,
        parent: CommandContext | None = None,
        emit: bool = True,
    ) -> DispatchOutcome:
        actor_role = normalize_role(actor_role)
        bot_role = normalize_role(bot_role)
        for command in self.registry.ordered():
            match = command.matches(event)
            if match is None:
                continue

            call_stack = () if parent is None else parent.call_stack
            captures = {
                **{str(index): value for index, value in enumerate(match.groups(), 1)},
                **{
                    name: value
                    for name, value in match.groupdict().items()
                    if value is not None
                },
            }
            context = CommandContext(
                self,
                event,
                command,
                captures=captures,
                actor_role=actor_role.value,
                bot_role=bot_role.value,
                call_stack=call_stack + (command.name,),
                api=FrameworkAPI(
                    command.name,
                    self.state_store,
                    self.services,
                ),
            )

            denial = self._precondition_denial(
                command,
                event,
                actor_role,
                bot_role,
                call_stack,
            )
            if denial is not None:
                return await self._intercept(context, denial, emit=emit)

            if command.check is not None:
                try:
                    check_result = await command.check(context)
                except Exception as error:
                    return await self._intercept(
                        context,
                        Denial("condition", "命令前置条件执行失败。"),
                        error=error,
                        emit=emit,
                    )
                if check_result is not True:
                    detail = check_result if isinstance(check_result, str) else None
                    return await self._intercept(
                        context,
                        Denial("condition", detail),
                        emit=emit,
                    )

            key = self._rate_key(context)
            try:
                async with self._enter(command, key):
                    if not await self.limiter.acquire(
                        command.name,
                        key,
                        command.rate_limit,
                    ):
                        return await self._intercept(
                            context,
                            Denial("rate_limit"),
                            emit=emit,
                        )
                    try:
                        result = await command.handler(context)
                        if emit and isinstance(result, str) and not context.replies:
                            await context.reply(result)
                    except Exception as error:
                        if emit:
                            await context.reply("命令执行失败，请稍后重试。")
                        if emit:
                            await self._emit(context)
                        return DispatchOutcome(
                            DispatchStatus.ERROR,
                            command=command.name,
                            replies=context.replies,
                            error=error,
                        )
            except _ConcurrencyRejected:
                return await self._intercept(
                    context,
                    Denial("concurrency"),
                    emit=emit,
                )

            if emit:
                await self._emit(context)
            return DispatchOutcome(
                DispatchStatus.EXECUTED,
                command=command.name,
                result=result,
                replies=context.replies,
            )

        return DispatchOutcome(DispatchStatus.NOT_MATCHED)

    def _precondition_denial(
        self,
        command: CommandDefinition,
        event: StandardEvent,
        actor_role: Role,
        bot_role: Role,
        call_stack: tuple[str, ...],
    ) -> Denial | None:
        if len(call_stack) >= self.max_nested_depth:
            return Denial("nested_depth")
        if command.name in call_stack:
            return Denial("nested_cycle")
        if (
            command.chat_kinds
            and event.chat_kind is not None
            and event.chat_kind not in command.chat_kinds
        ):
            return Denial("chat_scope")
        if command.address_mode is AddressMode.MENTION and not event.bot_mentioned:
            return Denial("bot_address")
        if command.address_mode is AddressMode.REPLY and not event.replying_to_bot:
            return Denial("bot_address")
        if (
            command.address_mode is AddressMode.MENTION_OR_REPLY
            and not (event.bot_mentioned or event.replying_to_bot)
        ):
            return Denial("bot_address")
        if not role_allows(actor_role, command.minimum_role):
            return Denial("user_role")
        if (
            command.bot_minimum_role is not None
            and not role_allows(bot_role, command.bot_minimum_role)
        ):
            return Denial("bot_role")
        return None

    def _rate_key(self, context: CommandContext) -> str:
        key = context.command.rate_limit.key
        if callable(key):
            return str(key(context))
        values = {
            "command": context.command.name,
            "bot_id": context.event.bot_id,
            "chat_id": context.event.chat_id,
            "group_id": context.group_id,
            "target_group_id": context.event.target_group_id,
            "actor_id": context.event.actor_id,
        }
        return key.format(**values)

    @asynccontextmanager
    async def _enter(
        self,
        command: CommandDefinition,
        key: str,
    ) -> AsyncIterator[None]:
        if command.concurrency is ConcurrencyMode.PARALLEL:
            yield
            return

        gate_key = (command.name, key)
        async with self._gates_lock:
            gate = self._gates.setdefault(gate_key, _Gate())
            if (
                command.concurrency is ConcurrencyMode.DROP
                and gate.lock.locked()
            ):
                raise _ConcurrencyRejected
            if (
                command.concurrency is ConcurrencyMode.SERIAL
                and gate.lock.locked()
                and gate.waiters >= command.queue_limit
            ):
                raise _ConcurrencyRejected
            gate.waiters += 1

        acquired = False
        try:
            await gate.lock.acquire()
            acquired = True
            async with self._gates_lock:
                gate.waiters -= 1
            yield
        finally:
            if not acquired:
                async with self._gates_lock:
                    gate.waiters -= 1
            if acquired:
                gate.lock.release()
            async with self._gates_lock:
                if gate.waiters == 0 and not gate.lock.locked():
                    self._gates.pop(gate_key, None)

    async def _intercept(
        self,
        context: CommandContext,
        denial: Denial,
        *,
        error: Exception | None = None,
        emit: bool = True,
    ) -> DispatchOutcome:
        message = await self._intercept_message(context, denial)
        if emit and message:
            await context.reply(message)
            await self._emit(context)
        return DispatchOutcome(
            DispatchStatus.INTERCEPTED,
            command=context.command.name,
            replies=context.replies,
            denial=denial,
            error=error,
        )

    async def _intercept_message(
        self,
        context: CommandContext,
        denial: Denial,
    ) -> str:
        custom = context.command.intercept
        if isinstance(custom, str):
            return custom
        if custom is not None:
            try:
                result = custom(context, denial)
                if inspect.isawaitable(result):
                    result = await result
                if result:
                    return str(result)
            except Exception:
                pass
        if denial.reason == "condition" and denial.detail:
            return denial.detail
        defaults = {
            "nested_depth": "嵌套命令层级过深。",
            "nested_cycle": "检测到嵌套命令循环。",
            "chat_scope": "此命令不支持当前会话。",
            "bot_address": "请按此命令要求提及或回复 Bot。",
            "user_role": "你的权限不足，无法使用此命令。",
            "bot_role": "Bot 在目标群的权限不足。",
            "condition": "当前条件不满足，无法执行此命令。",
            "rate_limit": "命令触发过于频繁，请稍后再试。",
            "concurrency": "此命令正在执行，请稍后再试。",
        }
        return defaults.get(denial.reason, "当前条件不满足，无法执行此命令。")

    async def _emit(self, context: CommandContext) -> None:
        if self.reply_sink is None:
            return
        for reply in context.replies:
            await self.reply_sink(reply)
