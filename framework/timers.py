from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from .configuration import CommandRepository, CommandSnapshot, TimerSchedule
from .events import EventBus
from .models import ChatKind, EventKind, Role, StandardEvent


TimerRoleResolver = Callable[
    [StandardEvent],
    Awaitable[tuple[Role | str, Role | str]],
]


class TimerScheduler:
    def __init__(
        self,
        event_bus: EventBus,
        repository: CommandRepository,
        *,
        role_resolver: TimerRoleResolver | None = None,
    ) -> None:
        self.event_bus = event_bus
        self.repository = repository
        self.role_resolver = role_resolver
        self._jobs: dict[str, tuple[TimerSchedule, asyncio.Task[None]]] = {}
        self._lock = asyncio.Lock()
        self._running = False

    @property
    def active(self) -> bool:
        return self._running

    @property
    def scheduled_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._jobs))

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        try:
            await self.reload()
        except Exception:
            self._running = False
            raise

    async def reload(self, snapshot: CommandSnapshot | None = None) -> None:
        if not self._running:
            return
        snapshot = snapshot or await self.repository.snapshot()
        desired = {
            command.name: command.timer
            for command in snapshot.published
            if command.enabled
            and command.timer is not None
            and EventKind.TIMER.value in command.event_kinds
        }
        async with self._lock:
            obsolete = [
                name
                for name, (schedule, _) in self._jobs.items()
                if desired.get(name) != schedule
            ]
            tasks = [self._jobs.pop(name)[1] for name in obsolete]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if not self._running:
                return
            for name, schedule in desired.items():
                if name in self._jobs:
                    continue
                task = asyncio.create_task(
                    self._run(name, schedule),
                    name=f"framework-timer-{name}",
                )
                self._jobs[name] = (schedule, task)

    async def stop(self) -> None:
        if not self._running and not self._jobs:
            return
        self._running = False
        async with self._lock:
            tasks = [task for _, task in self._jobs.values()]
            self._jobs.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, name: str, schedule: TimerSchedule) -> None:
        delay = schedule.initial_delay_seconds
        if delay is None:
            delay = schedule.interval_seconds
        if delay:
            await asyncio.sleep(delay)
        while self._running:
            try:
                await self._fire(name, schedule)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.getLogger(__name__).exception(
                    "framework timer failed: %s",
                    name,
                )
            await asyncio.sleep(schedule.interval_seconds)

    async def _fire(self, name: str, schedule: TimerSchedule) -> None:
        group_id = schedule.target_group_id
        event = StandardEvent(
            kind=EventKind.TIMER,
            text=schedule.event_text,
            bot_id=schedule.bot_id,
            chat_id=group_id,
            chat_kind=ChatKind.GROUP if group_id is not None else None,
            group_id=group_id,
            target_group_id=group_id,
            data={"timer_name": name},
        )
        actor_role: Role | str = Role.OWNER
        bot_role: Role | str = Role.MEMBER
        if self.role_resolver is not None:
            actor_role, bot_role = await self.role_resolver(event)
        await self.event_bus.publish(
            event,
            actor_role=actor_role,
            bot_role=bot_role,
        )
