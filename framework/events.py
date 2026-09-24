from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, Awaitable

from .dispatcher import Dispatcher
from .models import DispatchOutcome, EventKind, Role, StandardEvent


EventAdapter = Callable[[Any], StandardEvent | Awaitable[StandardEvent]]


class EventAdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[type[Any], EventAdapter] = {}

    def register(self, source_type: type[Any], adapter: EventAdapter) -> None:
        if source_type in self._adapters:
            raise ValueError(f"duplicate event adapter: {source_type!r}")
        self._adapters[source_type] = adapter

    async def adapt(self, source: Any) -> StandardEvent:
        if isinstance(source, StandardEvent):
            return source
        for source_type in type(source).__mro__:
            adapter = self._adapters.get(source_type)
            if adapter is None:
                continue
            event = adapter(source)
            if inspect.isawaitable(event):
                event = await event
            if not isinstance(event, StandardEvent):
                raise TypeError("event adapter must return StandardEvent")
            return event
        raise TypeError(f"no event adapter for {type(source).__name__}")


class EventBus:
    def __init__(
        self,
        dispatcher: Dispatcher,
        *,
        adapters: EventAdapterRegistry | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.adapters = adapters or EventAdapterRegistry()

    def register_adapter(self, source_type: type[Any], adapter: EventAdapter) -> None:
        self.adapters.register(source_type, adapter)

    async def publish(
        self,
        source: Any,
        *,
        actor_role: Role | str = Role.MEMBER,
        bot_role: Role | str = Role.MEMBER,
    ) -> DispatchOutcome:
        event = await self.adapters.adapt(source)
        return await self.dispatcher.dispatch(
            event,
            actor_role=actor_role,
            bot_role=bot_role,
        )

    async def startup(self) -> DispatchOutcome:
        return await self.publish(StandardEvent(kind=EventKind.STARTUP))

    async def shutdown(self) -> DispatchOutcome:
        return await self.publish(StandardEvent(kind=EventKind.SHUTDOWN))
