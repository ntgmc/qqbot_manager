from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import nonebot


nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from plugins.manager_suite import archive, qa
from plugins.bot_core import runtime_config, web_admin
from plugins.bot_core.config import Config
from plugins.bot_core.database import Database
from plugins.bot_core.interaction import ConfigApplyError, HELP_CATEGORY_BY_WORD, InputError, build_help_text
from plugins.bot_core.plugin_settings import PluginSettings
from plugins.bot_core.runtime_config import RuntimeSettings
from plugins.arknights_reminders import runtime as reminder_runtime
from plugins.arknights_reminders.config import Config as ReminderConfig
from plugins.arknights_reminders.database import ReminderDatabase
from plugins.arknights_reminders.service import ReminderService


async def cancel_task(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class RegexIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(patch.object(qa, "_regex_slots", asyncio.Semaphore(2)))
        self.enterContext(patch.object(qa, "_regex_pending", 0))
        self.slow = [{"id": 1, "match_mode": "regex", "question": "a+a+a+a+a+a+a+z"}]

    async def test_normal_patterns_keep_priority_flags_and_normalization(self) -> None:
        entries = [
            {"id": 4, "match_mode": "regex", "question": "(?i)hello.*世界"},
            {"id": 2, "match_mode": "regex", "question": "hello.*"},
            {"id": 1, "match_mode": "fuzzy", "normalized_question": "hello"},
            {"id": 8, "match_mode": "exact", "normalized_question": "hello 世界"},
        ]
        for text in ("  Ｈｅｌｌｏ\n世界 ", "hello there 世界", "say hello", "none"):
            with self.subTest(text=text):
                self.assertEqual(await qa.match_entry_async(entries, text), qa.match_entry(entries, text))
        with self.assertRaises(InputError):
            qa.compile_qa_regex("(a+)+z")

    async def test_slow_regex_has_hard_timeout_and_keeps_loop_responsive(self) -> None:
        processes = []
        spawn = asyncio.create_subprocess_exec
        ticks = []

        async def track_spawn(*args, **kwargs):
            process = await spawn(*args, **kwargs)
            processes.append(process)
            return process

        async def heartbeat():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        pulse = asyncio.create_task(heartbeat())
        self.addAsyncCleanup(cancel_task, pulse)
        started = time.monotonic()
        with patch.object(qa.asyncio, "create_subprocess_exec", track_spawn):
            result = await asyncio.wait_for(qa.match_entry_async(self.slow, "a" * 1000), 2)
        self.assertIsNone(result)
        self.assertLess(time.monotonic() - started, 1)
        self.assertGreater(len(ticks), 3)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode)
        self.assertEqual(qa._regex_pending, 0)

    async def test_concurrent_slow_messages_bound_children_and_pending_work(self) -> None:
        processes = []
        max_running = 0
        spawn = asyncio.create_subprocess_exec

        async def track_spawn(*args, **kwargs):
            nonlocal max_running
            process = await spawn(*args, **kwargs)
            processes.append(process)
            max_running = max(max_running, sum(child.returncode is None for child in processes))
            return process

        with patch.object(qa.asyncio, "create_subprocess_exec", track_spawn):
            results = await asyncio.wait_for(asyncio.gather(*(
                qa.match_entry_async(self.slow, "a" * 1000) for _ in range(20)
            )), 2)
        self.assertEqual(results, [None] * 20)
        self.assertLessEqual(max_running, 2)
        self.assertLessEqual(len(processes), qa.REGEX_MAX_PENDING)
        self.assertTrue(all(child.returncode is not None for child in processes))
        self.assertEqual(qa._regex_pending, 0)

    async def test_oversized_input_and_full_queue_do_not_spawn(self) -> None:
        with patch.object(qa.asyncio, "create_subprocess_exec", AsyncMock()) as spawn:
            self.assertIsNone(await qa.match_entry_async(self.slow, "a" * (qa.REGEX_MAX_INPUT_LENGTH + 1)))
            with patch.object(qa, "_regex_pending", qa.REGEX_MAX_PENDING):
                self.assertIsNone(await qa.match_entry_async(self.slow, "aaa"))
        spawn.assert_not_awaited()

    async def test_cancellation_during_spawn_reaps_child(self) -> None:
        spawned = asyncio.Event()
        release = asyncio.Event()
        processes = []
        spawn = asyncio.create_subprocess_exec

        async def delayed_spawn(*args, **kwargs):
            process = await spawn(*args, **kwargs)
            processes.append(process)
            spawned.set()
            await release.wait()
            return process

        with patch.object(qa.asyncio, "create_subprocess_exec", delayed_spawn):
            task = asyncio.create_task(qa.match_entry_async(self.slow, "a" * 1000))
            self.addAsyncCleanup(cancel_task, task)
            await asyncio.wait_for(spawned.wait(), 1)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(processes[0].returncode)
        self.assertEqual(qa._regex_pending, 0)


class StorageRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Database(Path(self.directory.name) / "messages.sqlite3")
        await self.database.initialize()
        self.queue = asyncio.Queue(maxsize=2000)
        self.pending = []
        self.enterContext(patch.object(archive, "archive_queue", self.queue))
        self.enterContext(patch.object(archive, "archive_pending_batch", self.pending))
        self.enterContext(patch.object(archive, "ARCHIVE_FLUSH_SECONDS", 0))
        self.enterContext(patch.object(archive, "ARCHIVE_RETRY_SECONDS", 0.001))
        self.enterContext(patch.object(archive, "ARCHIVE_RETRY_MAX_SECONDS", 0.004))
        self.enterContext(patch.object(archive, "logger"))
        self.alert = self.enterContext(patch.object(archive, "_storage_alert", AsyncMock()))
        self.enterContext(patch.object(archive, "archive_dropped_events", 0))
        self.enterContext(patch.object(archive, "archive_overflow_last_alert", None))
        self.enterContext(patch.object(archive, "archive_overflow_alert_task", None))

    async def asyncTearDown(self) -> None:
        if archive.archive_overflow_alert_task is not None:
            await cancel_task(archive.archive_overflow_alert_task)

    def start_writer(self):
        task = asyncio.create_task(archive.archive_writer_loop())
        self.addAsyncCleanup(cancel_task, task)
        return task

    async def test_full_queue_does_not_block_ingestion_or_recalls_and_throttles_alerts(self) -> None:
        self.queue = asyncio.Queue(maxsize=1)
        original = {"message_seq": 1}
        self.queue.put_nowait(original)
        self.database.archive_enqueue = lambda event: archive.enqueue_archive_event(self.queue, event)
        release_alert = asyncio.Event()
        alert_started = asyncio.Event()

        async def slow_alert(body):
            alert_started.set()
            await release_alert.wait()

        self.alert.side_effect = slow_alert
        event = SimpleNamespace(
            self_id=99, data=SimpleNamespace(peer_id=2101, sender_id=30, message_seq=2, time=100),
            get_plaintext=lambda: "状态", original_message=[],
        )
        with (
            patch.object(archive, "archive_queue", self.queue),
            patch.object(archive.plugin_settings, "is_enabled", return_value=True),
        ):
            for _ in range(3):
                await asyncio.wait_for(archive.handle_group_message(event), 0.1)
            await asyncio.wait_for(self.database.mark_recalled(
                group_id=2101, message_seq=2, operator_id=99,
            ), 0.1)
        self.assertEqual(archive.archive_dropped_events, 4)
        self.assertIs(self.queue.get_nowait(), original)
        self.queue.task_done()
        await asyncio.wait_for(alert_started.wait(), 0.1)
        self.alert.assert_awaited_once()
        release_alert.set()
        await archive.archive_overflow_alert_task
        self.queue.put_nowait(original)
        archive.enqueue_archive_event(self.queue, {"message_seq": 3})
        self.assertEqual(archive.archive_dropped_events, 5)
        self.alert.assert_awaited_once()
        with patch.object(archive, "archive_overflow_last_alert", time.monotonic() - 61):
            archive.enqueue_archive_event(self.queue, {"message_seq": 4})
            await archive.archive_overflow_alert_task
        self.assertEqual(self.alert.await_count, 2)

    async def test_full_queue_resumes_archiving_after_storage_recovers(self) -> None:
        queue = asyncio.Queue(maxsize=1)
        message = dict(bot_id=1, group_id=2101, sender_id=2, message_seq=1,
                       event_time=100, plaintext="first", segments_json="[]")
        queue.put_nowait(message)
        with (
            patch.object(archive, "archive_queue", queue),
            patch.object(archive, "store", self.database),
        ):
            archive.enqueue_archive_event(queue, {**message, "message_seq": 2})
            await archive.archive_overflow_alert_task
            task = self.start_writer()
            await asyncio.wait_for(queue.join(), 1)
            archive.enqueue_archive_event(queue, {**message, "message_seq": 3})
            await asyncio.wait_for(queue.join(), 1)
            await cancel_task(task)
        rows = await self.database.fetch_messages(group_id=2101, start_time=0, end_time=200, limit=10)
        self.assertEqual([row["message_seq"] for row in rows], [1, 3])
        self.assertEqual(archive.archive_dropped_events, 1)

    async def test_shutdown_cancels_background_overflow_alert(self) -> None:
        task = asyncio.create_task(asyncio.Event().wait())
        with (
            patch.object(archive, "archive_writer_task", None),
            patch.object(archive, "maintenance_task", None),
            patch.object(archive, "archive_overflow_alert_task", task),
        ):
            await archive.stop_message_store_maintenance()
            self.assertIsNone(archive.archive_overflow_alert_task)
        self.assertTrue(task.cancelled())

    async def test_failed_and_uncertain_writes_retry_same_batch_without_duplicates(self) -> None:
        for seq in range(3):
            await self.queue.put(dict(bot_id=1, group_id=2101, sender_id=2, message_seq=seq,
                                      event_time=100, plaintext=str(seq), segments_json="[]"))
        attempts = []

        async def save(batch):
            attempts.append(list(batch))
            if len(attempts) <= 2:
                raise OSError("temporarily unavailable")
            await self.database.save_archive_batch(batch)
            if len(attempts) == 3:
                raise OSError("commit outcome uncertain")

        with patch.object(archive, "store", SimpleNamespace(save_archive_batch=save)):
            task = self.start_writer()
            await asyncio.wait_for(self.queue.join(), 1)
            await cancel_task(task)
        rows = await self.database.fetch_messages(group_id=2101, start_time=0, end_time=200, limit=10)
        self.assertEqual([row["message_seq"] for row in rows], [0, 1, 2])
        self.assertEqual(len(attempts), 4)
        self.assertTrue(all(batch == attempts[0] for batch in attempts))
        self.assertEqual(self.pending, [])
        self.alert.assert_awaited_once()

    async def test_persistent_failure_preserves_batch_and_shutdown_is_bounded(self) -> None:
        self.queue.put_nowait({"message_seq": 1})
        save = AsyncMock(side_effect=OSError("offline"))
        with (
            patch.object(archive, "store", SimpleNamespace(save_archive_batch=save)),
            patch.object(archive, "maintenance_task", None),
            patch.object(archive, "ARCHIVE_SHUTDOWN_SECONDS", 0.03),
        ):
            task = self.start_writer()
            with patch.object(archive, "archive_writer_task", task):
                started = time.monotonic()
                await archive.stop_message_store_maintenance()
            self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(task.cancelled())
        self.assertGreater(save.await_count, 3)
        self.assertEqual(self.pending, [{"message_seq": 1}])
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.queue.join(), 0.01)
        self.alert.assert_awaited_once()
        # A replacement writer resumes the pending batch without false acknowledgements.
        with patch.object(archive, "store", SimpleNamespace(save_archive_batch=AsyncMock())):
            task = self.start_writer()
            await asyncio.wait_for(self.queue.join(), 1)
            await cancel_task(task)
        self.assertEqual(self.pending, [])

    async def test_maintenance_retries_with_backoff_then_resumes_daily_interval(self) -> None:
        purge = AsyncMock(side_effect=[OSError("offline")] * 5 + [2])
        delays = []

        async def sleep(delay):
            delays.append(delay)
            if delay == 86400:
                raise asyncio.CancelledError

        with (
            patch.object(archive, "store", SimpleNamespace(purge_messages_before=purge)),
            patch.object(archive.asyncio, "sleep", sleep),
            patch.object(archive, "MAINTENANCE_RETRY_SECONDS", 1),
            patch.object(archive, "MAINTENANCE_RETRY_MAX_SECONDS", 4),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await archive.maintenance_loop(SimpleNamespace(message_retention_days=90, data_retention_cleanup_enabled=False))
        self.assertEqual(purge.await_count, 6)
        self.assertEqual(delays, [1, 2, 4, 4, 4, 86400])
        self.alert.assert_awaited_once()


class ConfigurationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Database(Path(self.directory.name) / "config.sqlite3")
        await self.database.initialize()
        self.config = Config(management_group_id=1000, owner_user_id=2000, message_retention_days=90)
        self.settings = RuntimeSettings()
        self.settings.register("manager", self.config)
        self.enterContext(patch.object(runtime_config, "store", self.database))
        self.enterContext(patch.object(runtime_config, "logger"))

    async def test_concurrent_set_reset_and_failed_save_keep_memory_and_database_consistent(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        save = self.database.set_runtime_setting
        seen = []

        async def blocked_save(**kwargs):
            seen.append(self.config.message_retention_days)
            started.set()
            await release.wait()
            await save(**kwargs)

        with patch.object(self.database, "set_runtime_setting", blocked_save):
            first = asyncio.create_task(self.settings.set("manager.message_retention_days", "222", actor_id=2000))
            self.addAsyncCleanup(cancel_task, first)
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(self.settings.reset("manager.message_retention_days", actor_id=2000))
            self.addAsyncCleanup(cancel_task, second)
            self.assertEqual(self.config.message_retention_days, 90)
            release.set()
            await asyncio.gather(first, second)
        self.assertEqual(seen, [90])
        self.assertEqual(self.config.message_retention_days, 90)
        self.assertEqual(await self.database.list_runtime_settings(), [])
        await self.settings.set("manager.message_retention_days", "222", actor_id=2000)
        with patch.object(self.database, "delete_runtime_setting", AsyncMock(side_effect=OSError("offline"))):
            with self.assertRaises(OSError):
                await self.settings.reset("manager.message_retention_days", actor_id=2000)
        self.assertEqual(self.config.message_retention_days, 222)
        self.assertEqual((await self.database.list_runtime_settings())[0]["value"], "222")

    async def test_failed_concurrent_save_does_not_undo_later_success(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        real_save = self.database.set_runtime_setting
        calls = 0

        async def save(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                raise OSError("offline")
            await real_save(**kwargs)

        with patch.object(self.database, "set_runtime_setting", save):
            first = asyncio.create_task(self.settings.set("manager.message_retention_days", "111", actor_id=2000))
            self.addAsyncCleanup(cancel_task, first)
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(self.settings.set("manager.message_retention_days", "222", actor_id=2000))
            self.addAsyncCleanup(cancel_task, second)
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertIsInstance(results[0], OSError)
        self.assertFalse(isinstance(results[1], BaseException))
        self.assertEqual(self.config.message_retention_days, 222)
        self.assertEqual((await self.database.list_runtime_settings())[0]["value"], "222")

    async def test_reload_failure_keeps_saved_value_and_same_operation_retries(self) -> None:
        reload = AsyncMock(side_effect=[RuntimeError("reload"), None])
        self.settings.register("manager", self.config, reload_callback=reload)
        with self.assertRaises(ConfigApplyError):
            await self.settings.set("manager.message_retention_days", "222", actor_id=2000)
        self.assertEqual(self.config.message_retention_days, 222)
        self.assertEqual((await self.database.list_runtime_settings())[0]["value"], "222")
        await self.settings.set("manager.message_retention_days", "222", actor_id=2000)
        self.assertEqual(reload.await_count, 2)

    async def test_plugin_failure_does_not_skip_other_callbacks_and_can_retry(self) -> None:
        settings = PluginSettings()
        reload = AsyncMock(side_effect=[RuntimeError("reload"), None, None])
        other = AsyncMock()
        settings.register_reload("manager_suite", reload)
        settings.register_reload("call_admin", other)
        with patch("plugins.bot_core.plugin_settings.store", self.database):
            with self.assertRaises(ConfigApplyError):
                await settings.set_group_enabled(group_id=2101, enabled=True, actor_id=2000)
            self.assertTrue(settings.is_group_enabled(2101))
            other.assert_awaited_once()
            await settings.set_group_enabled(group_id=2101, enabled=True, actor_id=2000)
            await settings.set_enabled(plugin="manager_suite", group_id=2101, enabled=False, actor_id=2000)
        self.assertFalse(settings.is_enabled("manager_suite", 2101))
        self.assertEqual(other.await_count, 2)
        rows = await self.database.list_plugin_group_settings()
        row = next(row for row in rows if row["plugin"] == "manager_suite")
        self.assertFalse(row["enabled"])

    async def test_concurrent_plugin_updates_serialize_application_and_report_failure(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        settings = PluginSettings()
        states = []

        async def reload():
            states.append(settings.is_enabled("manager_suite", 2101))
            if len(states) == 1:
                entered.set()
                await release.wait()
                raise RuntimeError("reload")

        with patch("plugins.bot_core.plugin_settings.store", self.database):
            await settings.set_group_enabled(group_id=2101, enabled=True, actor_id=2000)
            settings.register_reload("manager_suite", reload)
            first = asyncio.create_task(settings.set_enabled(plugin="manager_suite", group_id=2101, enabled=False, actor_id=2000))
            self.addAsyncCleanup(cancel_task, first)
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(settings.set_enabled(plugin="manager_suite", group_id=2101, enabled=True, actor_id=2000))
            self.addAsyncCleanup(cancel_task, second)
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertIsInstance(results[0], ConfigApplyError)
        self.assertIsNone(results[1])
        self.assertEqual(states, [False, True])
        self.assertTrue(settings.is_enabled("manager_suite", 2101))
        rows = await self.database.list_plugin_group_settings()
        self.assertTrue(next(row for row in rows if row["plugin"] == "manager_suite")["enabled"])

    def test_configuration_help_is_owner_only_and_in_service_category(self) -> None:
        self.assertEqual(HELP_CATEGORY_BY_WORD["配置"], "Bot与网站服务")
        self.assertIn("@Bot 配置", build_help_text("owner", management_entry=True, topic="配置"))
        self.assertIn("@Bot 配置", build_help_text("owner", management_entry=True, topic="Bot与网站服务"))
        for role in ("member", "admin", "group_owner", "super_admin"):
            with self.subTest(role=role):
                self.assertNotIn("@Bot 配置", build_help_text(role, management_entry=True, topic="配置"))

    async def test_web_reports_saved_but_not_applied_for_all_configuration_routes(self) -> None:
        session = SimpleNamespace(actor_id=2000)
        request = {web_admin.ACCESS_KEY: object(), web_admin.SESSION_KEY: session}
        cases = [
            (web_admin.set_runtime_config, {"name": "manager.message_retention_days", "action": "set", "value": "222"}, "set"),
            (web_admin.set_plugin, {"group_id": 2101, "plugin": "manager_suite", "enabled": False}, "set_enabled"),
            (web_admin.set_group, {"group_id": 2101, "enabled": False}, "set_group_enabled"),
        ]
        for route, body, method in cases:
            with (
                self.subTest(route=route.__name__),
                patch.object(web_admin, "_require_access_role"),
                patch.object(web_admin, "_request_body", AsyncMock(return_value=body)),
                patch.object(web_admin.runtime_settings if method == "set" else web_admin.plugin_settings,
                             method, AsyncMock(side_effect=ConfigApplyError())),
            ):
                response = await route(request)
                self.assertEqual(response.status, 500)
                result = json.loads(response.text)
                self.assertTrue(result["saved"])


class ReminderCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = ReminderDatabase(Path(self.directory.name) / "reminders.sqlite3")
        await self.database.initialize()
        self.config = ReminderConfig(arknights_reminder_max_mentions_per_message=1)
        self.service = ReminderService(self.config, self.database, None, None)
        self.enterContext(patch("plugins.arknights_reminders.service.plugin_settings.group_ids", return_value={2101}))
        self.now = int(datetime(2026, 8, 15, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        self.enterContext(patch("plugins.arknights_reminders.service.time.time", return_value=self.now))
        self.event = await self.database.create_manual_event(
            canonical_key="cancel-test", title="测试", category="自定义", body="提醒",
            deadline_at=self.now + 600, scope_group_id=None,
        )
        await self.database.insert_deliveries(self.event.id, [(2101, user, 601, self.now - 1) for user in (10, 11)])
        self.bot = SimpleNamespace(
            get_group_member_list=AsyncMock(return_value=[SimpleNamespace(user_id=user) for user in (10, 11)]),
            send_group_message=AsyncMock(),
        )

    async def statuses(self):
        return await self.database._read(lambda conn: [row[0] for row in conn.execute("SELECT status FROM deliveries ORDER BY user_id")])

    async def test_cancellation_at_member_send_and_mark_releases_only_unfinished_rows(self) -> None:
        event = await self.database.create_manual_event(
            canonical_key="cancel-merged", title="合并事项", category="自定义", body="提醒",
            deadline_at=self.now + 600, scope_group_id=None,
        )
        await self.database.insert_deliveries(event.id, [(2101, user, 601, self.now - 1) for user in (10, 11)])
        for phase in ("member", "send", "mark"):
            with self.subTest(phase=phase):
                await self.database._write(lambda conn: conn.execute("UPDATE deliveries SET status='pending'"))
                entered = asyncio.Event()
                completed = 0
                real_mark = self.database.mark_deliveries_sent

                async def block(*args, **kwargs):
                    nonlocal completed
                    completed += 1
                    # At send/mark, let the first chunk finish; it must stay sent.
                    if phase != "member" and completed == 1:
                        if phase == "mark":
                            await real_mark(*args, **kwargs)
                        return
                    entered.set()
                    await asyncio.Event().wait()

                target = self.database if phase == "mark" else self.bot
                method = {"member": "get_group_member_list", "send": "send_group_message", "mark": "mark_deliveries_sent"}[phase]
                with patch.object(target, method, block):
                    task = asyncio.create_task(self.service.dispatch_due(self.bot))
                    self.addAsyncCleanup(cancel_task, task)
                    await asyncio.wait_for(entered.wait(), 1)
                    await cancel_task(task)
                expected = ["pending"] * 4 if phase == "member" else ["sent", "sent", "pending", "pending"]
                self.assertEqual(await self.statuses(), expected)
                sent = await self.service.dispatch_due(self.bot)
                self.assertEqual(sent, expected.count("pending"))
                self.assertEqual(await self.statuses(), ["sent"] * 4)
                self.assertEqual(await self.service.dispatch_due(self.bot), 0)

    async def test_cancellation_during_claim_waits_for_result_then_releases(self) -> None:
        committed, release = asyncio.Event(), asyncio.Event()
        real_claim = self.database.claim_due_deliveries

        async def claim(**kwargs):
            batches = await real_claim(**kwargs)
            committed.set()
            await release.wait()
            return batches

        with patch.object(self.database, "claim_due_deliveries", claim):
            task = asyncio.create_task(self.service.dispatch_due(self.bot))
            self.addAsyncCleanup(cancel_task, task)
            await asyncio.wait_for(committed.wait(), 1)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(await self.statuses(), ["pending", "pending"])
        self.assertEqual(await self.service.dispatch_due(self.bot), 2)

    async def test_release_respects_catchup_window_and_other_claims(self) -> None:
        batches = await self.database.claim_due_deliveries(now=self.now, grace_seconds=3600)
        ids = [delivery.id for batch in batches for delivery in batch.deliveries]
        await self.database.release_deliveries(ids[:1])
        self.assertEqual(await self.statuses(), ["pending", "in_progress"])
        recovered = await self.database.claim_due_deliveries(now=self.now + 120, grace_seconds=60)
        self.assertEqual(recovered, [])
        self.assertEqual(await self.statuses(), ["skipped", "in_progress"])

    async def test_cancelled_database_write_keeps_lock_until_commit_finishes(self) -> None:
        batches = await self.database.claim_due_deliveries(now=self.now, grace_seconds=3600)
        ids = [delivery.id for batch in batches for delivery in batch.deliveries]
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def write(connection):
            connection.execute("UPDATE deliveries SET status = 'sent'")
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(2):
                raise TimeoutError("test write not released")

        task = asyncio.create_task(self.database._write(write))
        self.addAsyncCleanup(cancel_task, task)
        try:
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            cleanup = asyncio.create_task(self.database.release_deliveries(ids))
            self.addAsyncCleanup(cancel_task, cleanup)
            await asyncio.sleep(0)
            self.assertTrue(self.database._write_lock.locked())
            self.assertFalse(cleanup.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await cleanup
        self.assertEqual(await self.statuses(), ["sent", "sent"])

    async def test_restart_waits_for_cleanup_before_starting_new_dispatch_loop(self) -> None:
        cancelling, release = asyncio.Event(), asyncio.Event()

        async def old_loop():
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await release.wait()

        old = asyncio.create_task(old_loop())
        self.addAsyncCleanup(cancel_task, old)
        await asyncio.sleep(0)
        with (
            patch.object(reminder_runtime, "reminder_service", self.service),
            patch.object(reminder_runtime, "refresh_loop_task", None),
            patch.object(reminder_runtime, "dispatch_loop_task", old),
            patch.object(reminder_runtime, "refresh_loop", AsyncMock()),
            patch.object(reminder_runtime, "dispatch_loop", AsyncMock()) as dispatch,
        ):
            restart = asyncio.create_task(reminder_runtime.restart_loops())
            self.addAsyncCleanup(cancel_task, restart)
            await asyncio.wait_for(cancelling.wait(), 1)
            self.assertFalse(restart.done())
            dispatch.assert_not_called()
            release.set()
            await restart
            await reminder_runtime.refresh_loop_task
            await reminder_runtime.dispatch_loop_task
            dispatch.assert_called_once_with(self.service)
