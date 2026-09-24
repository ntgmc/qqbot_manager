from __future__ import annotations

import asyncio
import unittest

from framework import (
    CommandManager,
    CommandRegistry,
    Dispatcher,
    EventBus,
    Reply,
    Role,
    StandardEvent,
    TimerScheduler,
)


class TimerSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_starts_timer_with_group_context_and_live_roles(self) -> None:
        replies: list[Reply] = []
        replied = asyncio.Event()
        resolved_events: list[StandardEvent] = []

        async def reply_sink(reply: Reply) -> None:
            replies.append(reply)
            replied.set()

        async def resolve_roles(event: StandardEvent) -> tuple[Role, Role]:
            resolved_events.append(event)
            return Role.OWNER, Role.ADMIN

        dispatcher = Dispatcher(CommandRegistry(), reply_sink=reply_sink)
        event_bus = EventBus(dispatcher)
        manager = CommandManager(dispatcher)
        scheduler = TimerScheduler(
            event_bus,
            manager.repository,
            role_resolver=resolve_roles,
        )
        manager.on_publish = scheduler.reload
        await scheduler.start()
        try:
            document = {
                "name": "daily-notice",
                "pattern": "daily-notice",
                "source": (
                    "async def run(ctx):\n"
                    "    await ctx.reply('自动通知')"
                ),
                "order": 0,
                "event_kinds": ["timer"],
                "chat_kinds": ["group"],
                "regex": False,
                "default_reply_target": {
                    "kind": "current_group",
                    "target_id": None,
                },
                "timer": {
                    "interval_seconds": 60,
                    "initial_delay_seconds": 0,
                    "bot_id": 99,
                    "event_text": "daily-notice",
                    "target_group_id": 123,
                },
            }
            draft = await manager.save_draft(
                document,
                expected_revision=0,
            )
            published = await manager.publish(expected_revision=draft.revision)
            await asyncio.wait_for(replied.wait(), timeout=2)

            self.assertEqual(scheduler.scheduled_names, ("daily-notice",))
            self.assertEqual(replies[0].payload, "自动通知")
            self.assertEqual(replies[0].target.target_id, 123)
            self.assertEqual(replies[0].bot_id, 99)
            self.assertEqual(resolved_events[0].target_group_id, 123)

            disabled = await manager.save_draft(
                {**document, "enabled": False},
                expected_revision=published.revision,
            )
            await manager.publish(expected_revision=disabled.revision)
            self.assertEqual(scheduler.scheduled_names, ())
        finally:
            await scheduler.stop()

        self.assertFalse(scheduler.active)
        self.assertEqual(scheduler.scheduled_names, ())
