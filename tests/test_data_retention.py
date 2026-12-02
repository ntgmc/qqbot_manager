from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot

nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
nonebot.require("plugins.bot_core")

from plugins.manager_suite import archive
from plugins.bot_core.config import Config
from plugins.bot_core.database import Database
from plugins.manager_suite.retention import purge_generated_files
from plugins.codex_notify import service as notify_service
from plugins.codex_notify.config import Config as NotifyConfig
from plugins.codex_notify.database import NotificationDatabase
from plugins.codex_notify.models import Notification


DAY = 86400
NOW = 100 * DAY


def notification(turn: str, **fields) -> Notification:
    return Notification.model_validate({
        "type": "agent-turn-complete", "thread-id": "thread", "turn-id": turn, **fields,
    })


class GeneratedDataRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = Config(
            management_group_id=1000, owner_user_id=2000,
            export_directory=self.directory / "exports",
            analysis_report_directory=self.directory / "reports",
        )
        self.database = Database(self.directory / "manager.sqlite3")
        await self.database.initialize()

    def file(self, directory: Path, name: str, modified: int) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text("private derived content", encoding="utf-8")
        os.utime(path, (modified, modified))
        return path

    async def test_only_old_generated_regular_files_in_configured_roots_are_removed(self):
        cutoff = NOW - 30 * DAY
        old = cutoff - 1
        export, reports = self.config.export_directory, self.config.analysis_report_directory
        expired = [
            self.file(export, f"messages_2101_0_100_{old}.csv", old),
            self.file(reports, f"analysis_2101_0_100_{old}.md", old),
            self.file(reports, f"analysis_2101_0_100_{old}.png", old),
            self.file(reports, f"analysis_2101_0_100_{old}_2.png", old),
            self.file(reports, f"analysis_2101_0_100_{old}_12.png", old),
        ]
        kept = [
            self.file(export, f"messages_2102_0_100_{old}.csv", cutoff),
            self.file(export, f"messages_2101_0_100_{cutoff}.csv", old),
            self.file(reports, f"analysis_2101_0_100_{NOW}.md", old),
            self.file(reports, "backup.md", old),
            self.file(export, "messages_2101_0_100_invalid.csv", old),
            self.file(export, f"messages_2101_0_100_{old}.tmp", old),
            self.file(reports / "backups", f"analysis_2101_0_100_{old}.md", old),
        ]
        target = self.file(self.directory / "outside", "keep.txt", old)
        link = export / f"messages_2103_0_100_{old}.csv"
        link.symlink_to(target)
        kept.extend([target, link])
        self.assertEqual(purge_generated_files(self.config, cutoff=cutoff), len(expired))
        self.assertTrue(all(not path.exists() for path in expired))
        self.assertTrue(all(path.exists() for path in kept))
        self.assertEqual(purge_generated_files(self.config, cutoff=cutoff), 0)

    async def test_missing_directories_and_symlink_roots_are_not_traversed(self):
        self.assertEqual(purge_generated_files(self.config, cutoff=NOW), 0)
        self.assertFalse(self.config.export_directory.exists())
        target = self.file(self.directory / "backup", "messages_2101_0_100_1.csv", 1)
        self.config.export_directory.symlink_to(target.parent, target_is_directory=True)
        self.assertEqual(purge_generated_files(self.config, cutoff=NOW), 0)
        self.assertTrue(target.exists())

    async def test_database_reports_use_creation_time_and_keep_cutoff_boundary(self):
        ids = []
        for created in (NOW - 31 * DAY, NOW - 30 * DAY, NOW):
            report_id = await self.database.save_analysis_report(
                group_id=2101, requested_by=2000, start_time=0, end_time=1,
                model="test", message_count=1, report="private report",
            )
            await self.database._write(lambda conn: conn.execute(
                "UPDATE analysis_reports SET created_at = ? WHERE id = ?", (created, report_id),
            ))
            ids.append(report_id)
        self.assertEqual(await self.database.purge_analysis_reports_before(NOW - 30 * DAY), 1)
        remaining = await self.database._read(lambda conn: [row[0] for row in conn.execute(
            "SELECT id FROM analysis_reports ORDER BY id"
        )])
        self.assertEqual(remaining, ids[1:])

    async def test_new_cleanup_is_disabled_by_default_and_existing_message_cleanup_still_runs(self):
        self.assertFalse(self.config.data_retention_cleanup_enabled)
        store = SimpleNamespace(purge_messages_before=AsyncMock(return_value=0),
                                purge_analysis_reports_before=AsyncMock())
        with (
            patch.object(archive, "store", store),
            patch.object(archive, "purge_generated_files") as purge_files,
            patch.object(archive.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await archive.maintenance_loop(self.config)
        store.purge_messages_before.assert_awaited_once()
        store.purge_analysis_reports_before.assert_not_awaited()
        purge_files.assert_not_called()

    async def test_enabled_maintenance_cleans_files_and_database_in_one_round(self):
        self.config.data_retention_cleanup_enabled = True
        cutoff = NOW - 30 * DAY
        expired = self.file(self.config.export_directory, f"messages_2101_0_1_{cutoff - 1}.csv", cutoff - 1)
        fresh = self.file(self.config.analysis_report_directory, f"analysis_2101_0_1_{NOW}.md", NOW)
        with (
            patch.object(archive, "store", self.database),
            patch.object(self.database, "purge_analysis_reports_before", AsyncMock(return_value=1)) as purge_reports,
            patch("plugins.codex_notify.notification_service.cleanup_once", AsyncMock()) as purge_notifications,
            patch.object(archive.time, "time", return_value=NOW),
            patch.object(archive.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await archive.maintenance_loop(self.config)
        purge_reports.assert_awaited_once_with(cutoff)
        purge_notifications.assert_awaited_once_with(now=NOW)
        self.assertFalse(expired.exists())
        self.assertTrue(fresh.exists())


class NotificationRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = NotificationDatabase(self.directory / "notify.sqlite3")
        await self.database.initialize()

    async def enqueue(self, turn, groups={2101}, *, at=DAY, notify=True, user_id=0, **fields):
        event = notification(turn, **fields)
        await self.database.enqueue(event, "private full reply", groups, now=at, notify=notify, user_id=user_id)
        return event

    async def sent(self, turn, *, at):
        for row in await self.database.list_due(now=NOW):
            if row.turn_id == turn:
                await self.database.mark_sent(row, now=at)

    async def rows(self):
        return await self.database._run(lambda conn: {
            row["turn_id"]: dict(row) for row in conn.execute("SELECT * FROM notifications")
        }, write=False)

    async def purge(self, now=NOW):
        return await self.database.purge_completed(now=now, content_retention_days=7, dedup_retention_days=30)

    async def test_payload_expiry_preserves_dedup_pending_partial_and_recent_completion(self):
        completed = await self.enqueue("completed", {2101, 2102})
        await self.sent("completed", at=NOW - 8 * DAY)
        await self.enqueue("pending")
        await self.enqueue("partial", {2101, 2102})
        first = next(row for row in await self.database.list_due(now=NOW) if row.turn_id == "partial")
        await self.database.mark_sent(first, now=10 * DAY)
        await self.enqueue("recently-completed")
        await self.sent("recently-completed", at=NOW - DAY)
        await self.enqueue("boundary")
        await self.sent("boundary", at=NOW - 7 * DAY)
        self.assertEqual(await self.purge(), (1, 0))
        rows = await self.rows()
        self.assertEqual(rows["completed"]["message"], "")
        for turn in ("pending", "partial", "recently-completed", "boundary"):
            self.assertEqual(rows[turn]["message"], "private full reply")
        self.assertIsNone(rows["partial"]["completed_at"])
        self.assertEqual(rows["recently-completed"]["completed_at"], NOW - DAY)
        self.assertFalse(await self.database.enqueue(completed, "new private reply", {2101}, now=NOW))
        self.assertEqual((await self.rows())["completed"]["message"], "")
        deliveries = await self.database._run(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM deliveries")], write=False)
        self.assertFalse(any(row["turn_id"] == "completed" for row in deliveries))
        self.assertEqual(sum(row["turn_id"] == "partial" for row in deliveries), 2)
        self.assertEqual(await self.purge(), (0, 0))

    async def test_dedup_expiry_uses_terminal_time_and_preserves_exact_boundary(self):
        old = await self.enqueue("old")
        await self.sent("old", at=NOW - 31 * DAY)
        await self.enqueue("boundary")
        await self.sent("boundary", at=NOW - 30 * DAY)
        self.assertEqual(await self.purge(), (2, 1))
        self.assertNotIn("old", await self.rows())
        self.assertIn("boundary", await self.rows())
        self.assertEqual(await self.purge(now=NOW + 1), (0, 1))
        # Replay after the documented dedup window is a new acceptance.
        self.assertTrue(await self.database.enqueue(old, "replayed", {2101}, now=NOW + 1))

    async def test_cancelled_and_filtered_records_age_from_completion_without_pending_deletion(self):
        await self.enqueue("cancelled", user_id=8)
        await self.database.cancel_user(8, set(), now=NOW - 8 * DAY)
        await self.enqueue("filtered", at=NOW - 8 * DAY, notify=False)
        await self.enqueue("disabled", user_id=9)
        await self.database.cancel_disabled(set(), now=NOW - DAY)
        self.assertEqual(await self.purge(), (2, 0))
        rows = await self.rows()
        self.assertEqual(rows["cancelled"]["message"], "")
        self.assertEqual(rows["filtered"]["message"], "")
        self.assertEqual(rows["disabled"]["message"], "private full reply")

    async def test_nonterminal_rows_are_protected_even_with_stale_completion_metadata(self):
        for turn in ("pending", "unknown-state"):
            await self.enqueue(turn)
        await self.database._run(lambda conn: conn.execute("UPDATE notifications SET completed_at = 1"))
        await self.database._run(lambda conn: conn.execute(
            "UPDATE deliveries SET status = 'in_progress' WHERE turn_id = 'unknown-state'"
        ))
        self.assertEqual(await self.purge(), (0, 0))
        self.assertEqual(len(await self.rows()), 2)
        self.assertTrue(all(row["message"] for row in (await self.rows()).values()))

    async def test_legacy_terminal_rows_receive_a_new_retention_window_on_migration(self):
        path = self.directory / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript("""
                CREATE TABLE notifications (
                    thread_id TEXT, turn_id TEXT, message TEXT, received_at INTEGER,
                    PRIMARY KEY(thread_id, turn_id)
                );
                CREATE TABLE deliveries (
                    thread_id TEXT, turn_id TEXT, group_id INTEGER, status TEXT,
                    attempts INTEGER DEFAULT 0, next_attempt_at INTEGER, sent_at INTEGER,
                    last_error TEXT DEFAULT '', PRIMARY KEY(thread_id, turn_id, group_id)
                );
                INSERT INTO notifications VALUES ('thread', 'legacy-sent', 'private', 1);
                INSERT INTO notifications VALUES ('thread', 'legacy-pending', 'private', 1);
                INSERT INTO deliveries(thread_id, turn_id, group_id, status, next_attempt_at)
                    VALUES ('thread', 'legacy-sent', 2101, 'sent', 1);
                INSERT INTO deliveries(thread_id, turn_id, group_id, status, next_attempt_at)
                    VALUES ('thread', 'legacy-pending', 2101, 'pending', 1);
            """)
        database = NotificationDatabase(path)
        with patch("plugins.codex_notify.database.time.time", return_value=NOW):
            await database.initialize()
        self.assertEqual(await database.purge_completed(now=NOW + 7 * DAY - 1, content_retention_days=7, dedup_retention_days=30), (0, 0))
        self.assertEqual(await database.purge_completed(now=NOW + 7 * DAY + 1, content_retention_days=7, dedup_retention_days=30), (1, 0))
        due = await database.list_due(now=NOW)
        self.assertEqual([row.turn_id for row in due], ["legacy-pending"])
        self.assertEqual(due[0].message, "private")

    async def test_invalid_retention_windows_are_rejected(self):
        for content, dedup in ((0, 30), (7, 6), (-1, 30)):
            with self.subTest(content=content, dedup=dedup):
                with self.assertRaises(ValueError):
                    await self.database.purge_completed(now=NOW, content_retention_days=content, dedup_retention_days=dedup)
                with self.assertRaises(ValueError):
                    NotifyConfig(codex_notify_content_retention_days=content, codex_notify_dedup_retention_days=dedup)


class RetentionSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_notification_cleanup_requires_explicit_enablement(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service = notify_service.CodexNotificationService(NotifyConfig(codex_notify_database_path=directory / "notify.sqlite3"))
        await service.database.initialize()
        self.assertFalse(service.config.codex_notify_enabled)
        with (
            patch.object(notify_service.plugin_config, "data_retention_cleanup_enabled", False),
            patch.object(service.database, "purge_completed", AsyncMock(return_value=(0, 0))) as purge,
        ):
            await service.cleanup_once(now=NOW)
            purge.assert_not_awaited()
            with patch.object(notify_service.plugin_config, "data_retention_cleanup_enabled", True):
                await service.cleanup_once(now=NOW)
        purge.assert_awaited_once_with(now=NOW, content_retention_days=7, dedup_retention_days=30)

    async def test_unused_notification_database_is_not_created_by_cleanup(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service = notify_service.CodexNotificationService(NotifyConfig(codex_notify_database_path=directory / "missing.sqlite3"))
        with (
            patch.object(notify_service.plugin_config, "data_retention_cleanup_enabled", True),
            patch.object(service.database, "initialize", AsyncMock()) as initialize,
        ):
            await service.cleanup_once(now=NOW)
        initialize.assert_not_awaited()
        self.assertFalse(service.database.path.exists())

    async def test_cleanup_failure_retries_without_stopping_maintenance(self):
        config = Config(management_group_id=1000, owner_user_id=2000, data_retention_cleanup_enabled=True)
        store = SimpleNamespace(purge_messages_before=AsyncMock(return_value=0),
                                purge_analysis_reports_before=AsyncMock(return_value=0))
        delays = []

        async def sleep(delay):
            delays.append(delay)
            if delay == 86400:
                raise asyncio.CancelledError

        with (
            patch.object(archive, "store", store),
            patch.object(archive, "purge_generated_files", return_value=0),
            patch("plugins.codex_notify.notification_service.cleanup_once", AsyncMock(side_effect=[OSError("offline"), None])) as cleanup,
            patch.object(archive.asyncio, "sleep", sleep),
            patch.object(archive, "logger"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await archive.maintenance_loop(config)
        self.assertEqual(cleanup.await_count, 2)
        self.assertEqual(store.purge_messages_before.await_count, 2)
        self.assertEqual(delays, [60, 86400])
