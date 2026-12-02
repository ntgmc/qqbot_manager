from __future__ import annotations

import asyncio
import csv
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot

nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000, managed_group_ids={2101, 2102})
nonebot.require("plugins.bot_core")

from nonebot.adapters.milky.event import GroupMessageEvent
from plugins.manager_suite import archive, management, policy, verification
from plugins.bot_core.config import Config
from plugins.bot_core.database import Database, MIGRATION_V20
from plugins.bot_core.interaction import (
    CommandContext, HELP_CATEGORY_BY_WORD, InputError, build_help_text, parse_flat_command,
)
from plugins.manager_suite.llm_client import LLMClient


def message(group_id=2101, seq=1, timestamp=100, text="test"):
    return dict(bot_id=99, group_id=group_id, sender_id=30, message_seq=seq,
                event_time=timestamp, plaintext=text, segments_json="[]")


def context(word, arguments="", operation_id="TEST"):
    command = parse_flat_command(f"{word} {arguments}".strip(), chat_group_id=2101,
                                 management_group_id=1000, managed_group_ids={2101, 2102})
    return CommandContext(bot_id=99, chat_group_id=2101, actor_id=20, actor_role="admin",
                          command=command, target_group_id=2101, operation_id=operation_id)


async def stop(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class RecallArchiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Database(Path(self.directory) / "messages.sqlite3")
        await self.database.initialize()
        self.queue = asyncio.Queue(maxsize=2000)
        self.enterContext(patch.object(archive, "store", self.database))
        self.enterContext(patch.object(archive, "archive_queue", self.queue))
        self.enterContext(patch.object(archive, "archive_pending_batch", []))
        self.enterContext(patch.object(archive, "ARCHIVE_FLUSH_SECONDS", 0))

    def start_writer(self):
        task = asyncio.create_task(archive.archive_writer_loop())
        self.addAsyncCleanup(stop, task)
        return task

    async def rows(self):
        return await self.database._read(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM messages ORDER BY group_id, message_seq"
        )])

    async def test_recall_before_save_survives_restart_and_duplicate_events(self):
        await self.database.mark_recalled(group_id=2101, message_seq=1, operator_id=99)
        self.assertEqual(await self.rows(), [])
        restored = Database(self.database.path)
        await restored.initialize()
        await restored.save_messages([message()])
        first = (await self.rows())[0]
        self.assertEqual(first["recalled"], 1)
        await restored.mark_recalled(group_id=2101, message_seq=1, operator_id=888)
        await restored.save_messages([message(text="replayed")])
        final = (await self.rows())[0]
        self.assertEqual(final["recalled"], 1)
        self.assertEqual(final["plaintext"], "replayed")
        self.assertEqual(final["recall_operator_id"], 99)
        self.assertEqual(final["recalled_at"], first["recalled_at"])
        self.assertEqual(await restored.fetch_member_speech(group_id=2101, sender_id=30, limit=10), [])

    async def test_batch_order_and_retries_preserve_monotonic_recall(self):
        recall = dict(kind="recall", group_id=2101, message_seq=1, operator_id=99, recalled_at=100)
        for events in ([recall, message()], [message(), recall], [recall, recall, message(), recall]):
            with self.subTest(events=len(events)):
                await self.database.save_archive_batch(events)
                await self.database.save_archive_batch(events)
                rows = await self.rows()
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]["recalled"], rows[0]["recalled_at"]), (1, 100))

    async def test_milky_recall_does_not_wait_for_other_groups_to_drain(self):
        self.database.archive_enqueue = lambda event: archive.enqueue_archive_event(self.queue, event)
        self.queue.put_nowait(message(group_id=2102))
        event = SimpleNamespace(data=SimpleNamespace(message_scene="group", peer_id=2101,
                                                     message_seq=1, operator_id=99))
        with (
            patch.object(archive.plugin_settings, "is_enabled", return_value=True),
            patch.object(self.queue, "join", AsyncMock(side_effect=AssertionError("global drain"))),
        ):
            await asyncio.wait_for(archive.handle_message_recall(event), 0.1)
        self.assertEqual(self.queue.qsize(), 2)
        self.queue.put_nowait(message())
        task = self.start_writer()
        await asyncio.wait_for(self.queue.join(), 1)
        # Delayed duplicate platform events must not change the first recall metadata.
        with patch.object(archive.plugin_settings, "is_enabled", return_value=True):
            await archive.handle_message_recall(event)
        await asyncio.wait_for(self.queue.join(), 1)
        await stop(task)
        rows = await self.rows()
        self.assertEqual([(row["group_id"], row["recalled"]) for row in rows], [(2101, 1), (2102, 0)])

    async def test_manual_moderation_and_verification_recall_share_active_queue(self):
        self.database.archive_enqueue = lambda event: archive.enqueue_archive_event(self.queue, event)
        bot = SimpleNamespace(self_id=99, recall_group_message=AsyncMock())
        ctx = context("撤回", operation_id="MANUAL")
        ctx.reply_message_seq = 1
        ctx.parameters["bot_mentioned"] = True
        with patch.object(management, "store", self.database):
            await management.handle_recall(bot, object(), ctx)

        event = GroupMessageEvent.model_validate({
            "time": 100, "self_id": 99,
            "data": {"message_scene": "group", "peer_id": 2101, "message_seq": 2,
                     "sender_id": 30, "time": 100,
                     "segments": [{"type": "text", "data": {"text": "bad"}}]},
        })
        cache = SimpleNamespace(
            ensure_initialized=AsyncMock(), matching_rule_ids=lambda *_: [1],
            snapshot=SimpleNamespace(whitelist=set(), risk_policy_for=lambda _: SimpleNamespace(strength="loose")),
        )
        with (
            patch.object(policy, "store", self.database),
            patch.object(policy, "target_group_ids", return_value={2101}),
            patch.object(policy, "policy_cache", cache),
            patch.object(policy, "_forward_text", AsyncMock(return_value=None)),
            patch.object(policy, "_safe_auto_audit", AsyncMock()),
            patch.object(policy.permissions, "effective_super_admin_ids", AsyncMock(return_value=set())),
            patch.object(policy.behavior_risk_tracker, "consume_first_message", return_value=(False, False)),
        ):
            await policy.handle_forbidden_message(bot, event)

        with (
            patch.object(verification, "store", self.database),
            patch.object(self.database, "list_verification_messages", AsyncMock(return_value=[
                {"id": 1, "group_id": 2101, "message_seq": 3},
            ])),
            patch.object(self.database, "mark_verification_message_recalled", AsyncMock()),
        ):
            self.assertEqual(await verification._recall_group_messages(bot, 1), 0)

        self.assertEqual(bot.recall_group_message.await_count, 3)
        self.assertEqual(await self.rows(), [])
        self.assertEqual(self.queue.qsize(), 3)
        for seq in range(1, 4):
            self.queue.put_nowait(message(seq=seq))
        task = self.start_writer()
        await asyncio.wait_for(self.queue.join(), 1)
        await stop(task)
        self.assertEqual([row["recalled"] for row in await self.rows()], [1, 1, 1])

    async def test_concurrent_groups_and_delayed_duplicates_do_not_cross_targets(self):
        self.database.archive_enqueue = lambda event: archive.enqueue_archive_event(self.queue, event)

        async def produce(group_id):
            for seq in range(1, 6):
                if group_id % 2:
                    await self.database.mark_recalled(group_id=group_id, message_seq=seq, operator_id=99)
                await self.queue.put(message(group_id=group_id, seq=seq))
                if not group_id % 2 and seq % 2:
                    await self.database.mark_recalled(group_id=group_id, message_seq=seq, operator_id=99)

        task = self.start_writer()
        await asyncio.gather(*(produce(group_id) for group_id in range(2101, 2105)))
        await asyncio.wait_for(self.queue.join(), 1)
        await self.database.mark_recalled(group_id=2101, message_seq=1, operator_id=88)
        await self.queue.put(message(group_id=2101, seq=1))
        await asyncio.wait_for(self.queue.join(), 1)
        await stop(task)
        rows = await self.rows()
        self.assertEqual(len(rows), 20)
        for row in rows:
            self.assertEqual(row["recalled"], int(bool(row["group_id"] % 2 or row["message_seq"] % 2)))

    async def test_migration_backfills_existing_recalls_and_retention_prunes_markers(self):
        await self.database.save_messages([message()])

        def legacy(connection):
            connection.execute("DELETE FROM schema_migrations WHERE version = ?", (MIGRATION_V20,))
            connection.execute("UPDATE messages SET recalled=1, recalled_at=110, recall_operator_id=99")

        await self.database._write(legacy)
        await self.database.initialize()
        await self.database.initialize()
        marker = await self.database._read(lambda conn: dict(conn.execute("SELECT * FROM message_recalls").fetchone()))
        self.assertEqual(marker["recalled_at"], 110)
        self.assertEqual(marker["operator_id"], 99)
        self.assertEqual(await self.database.purge_messages_before(120), 1)
        self.assertEqual(await self.database._read(lambda conn: conn.execute("SELECT COUNT(*) FROM message_recalls").fetchone()[0]), 0)
        # Keep a marker while its message remains inside the retention window.
        await self.database.save_archive_batch([
            dict(kind="recall", group_id=2101, message_seq=2, operator_id=99, recalled_at=100),
            message(seq=2, timestamp=200),
            dict(kind="recall", group_id=2102, message_seq=9, operator_id=99, recalled_at=100),
        ])
        self.assertEqual(await self.database.purge_messages_before(150), 0)
        markers = await self.database._read(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM message_recalls")])
        self.assertEqual([(row["group_id"], row["message_seq"]) for row in markers], [(2101, 2)])


class CoverageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = Database(self.directory / "messages.sqlite3")
        await self.database.initialize()
        self.enterContext(patch.object(management, "store", self.database))
        self.enterContext(patch.object(management, "parse_time_range", return_value=(0, 200, "测试范围")))
        self.enterContext(patch.object(management.plugin_config, "analysis_max_messages", 2))
        self.enterContext(patch.object(management.plugin_config, "export_max_messages", 2))
        self.enterContext(patch.object(management.plugin_config, "timezone", "UTC"))
        self.enterContext(patch.object(management.plugin_config, "export_directory", self.directory / "exports"))
        self.enterContext(patch.object(management.plugin_config, "analysis_report_directory", self.directory / "reports"))
        self.send = self.enterContext(patch.object(management, "send_text", AsyncMock()))
        self.bot = SimpleNamespace(upload_group_file=AsyncMock())
        self.client = SimpleNamespace(configured=True, analyze=AsyncMock(return_value="# 结论\n\n测试结果"))
        self.enterContext(patch.object(management, "llm_client", self.client))

    async def test_analysis_limits_messages_and_preserves_the_report(self):
        # The image-only record counts against the archive limit; it must not hide truncation.
        await self.database.save_messages([message(seq=1, timestamp=100),
                                           message(seq=2, timestamp=101, text=" "),
                                           message(seq=3, timestamp=102, text="later context")])
        with (
            patch.object(self.database, "fetch_messages", wraps=self.database.fetch_messages) as fetch,
            patch.object(management, "render_markdown_to_pngs", return_value=[]) as render,
            patch.object(management, "_send_report_files", AsyncMock()),
        ):
            await management.handle_analysis(self.bot, object(), context("分析", "半小时"))
        self.assertEqual(fetch.await_args.kwargs["limit"], 3)
        self.assertEqual(len(self.client.analyze.await_args.kwargs["messages"]), 1)
        note = self.client.analyze.await_args.kwargs["coverage_note"]
        report = await self.database._read(lambda conn: dict(conn.execute("SELECT * FROM analysis_reports").fetchone()))
        self.assertIn(note, report["report"])
        self.assertEqual(report["report"], render.call_args.args[0])
        self.assertEqual(report["message_count"], 1)
        self.assertNotIn("later context", report["report"])
        self.assertEqual(next((self.directory / "reports").glob("*.md")).read_text(), report["report"])

    async def test_export_preserves_limit_and_csv_schema(self):
        await self.database.save_messages([message(seq=seq, timestamp=99 + seq) for seq in range(1, 4)])
        with patch.object(self.database, "fetch_messages", wraps=self.database.fetch_messages) as fetch:
            await management.handle_export(self.bot, object(), context("导出", "半小时"))
        self.assertEqual(fetch.await_args.kwargs["limit"], 3)
        raw = self.bot.upload_group_file.await_args.kwargs["raw"].decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(raw)))
        self.assertEqual([row["message_seq"] for row in rows], ["1", "2"])
        self.assertEqual(list(rows[0]), ["group_id", "sender_id", "message_seq", "event_time", "recalled", "plaintext", "segments_json"])

    async def test_export_neutralizes_formula_prefixes_without_changing_archived_text(self):
        dangerous = [
            "=1+1", "+SUM(1,2)", "-1+2", "@SUM(1,2)",
            "\tplain text", "\rplain text", "\nplain text",
            "  =1+1", "\t @SUM(1,2)", "\u3000+1+1", " \r\n-1+2",
        ]
        safe = ["", "ordinary text", '逗号,与"引号"\n第二行', "1+1", "'=1+1", "   "]
        texts = dangerous + safe
        await self.database.save_messages([
            message(seq=seq, text=text) for seq, text in enumerate(texts, start=1)
        ])
        with patch.object(management.plugin_config, "export_max_messages", len(texts)):
            await management.handle_export(self.bot, object(), context("导出", "半小时"))
        raw = self.bot.upload_group_file.await_args.kwargs["raw"].decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(raw)))
        self.assertEqual([row["plaintext"] for row in rows], ["'" + text for text in dangerous] + safe)
        self.assertEqual([row["sender_id"] for row in rows], ["30"] * len(texts))
        self.assertEqual([row["segments_json"] for row in rows], ["[]"] * len(texts))
        archived = await self.database.fetch_messages(group_id=2101, start_time=0, end_time=200, limit=len(texts))
        self.assertEqual([row["plaintext"] for row in archived], texts)

    async def test_query_boundaries_include_equal_timestamps_and_exclude_outside_records(self):
        await self.database.save_messages([
            message(seq=1, timestamp=-1), message(seq=2, timestamp=0),
            message(seq=3, timestamp=200), message(seq=4, timestamp=201),
        ])
        await management.handle_export(self.bot, object(), context("导出", "半小时", operation_id="BOUNDARY1"))
        await self.database.save_messages([message(seq=5, timestamp=200)])
        await management.handle_export(self.bot, object(), context("导出", "半小时", operation_id="BOUNDARY2"))
        rows = list(csv.DictReader(io.StringIO(self.bot.upload_group_file.await_args.kwargs["raw"].decode("utf-8-sig"))))
        self.assertEqual([row["message_seq"] for row in rows], ["2", "3"])

    async def test_text_beyond_archive_limit_is_not_mistaken_for_no_text_in_entire_range(self):
        await self.database.save_messages([message(seq=1, text=" "), message(seq=2, text=" "), message(seq=3)])
        with self.assertRaises(InputError):
            await management.handle_analysis(self.bot, object(), context("分析", "半小时"))
        self.client.analyze.assert_not_awaited()

    async def test_model_receives_coverage_for_both_single_and_chunked_analysis(self):
        config = Config(management_group_id=1000, owner_user_id=2000, llm_api_key="test", llm_model="test")
        for chunk_count in (1, 2):
            with self.subTest(chunks=chunk_count):
                client = LLMClient(config)
                client._chat = AsyncMock(return_value="evidence")
                with patch.object(client, "_make_chunks", return_value=["evidence"] * chunk_count):
                    await client.analyze(group_id=2101, start_time=0, end_time=200,
                                         messages=[], coverage_note="coverage-data")
                self.assertIn("coverage-data", client._chat.await_args.args[1])

    def test_changed_commands_keep_compact_forms_and_visible_help_categories(self):
        for word in ("分析", "导出"):
            with self.subTest(word=word):
                options = dict(chat_group_id=2101, management_group_id=1000, managed_group_ids={2101, 2102})
                spaced = parse_flat_command(f"{word} 半小时", **options)
                compact = parse_flat_command(f"{word}半小时", **options)
                self.assertEqual(spaced, compact)
                self.assertIsNone(parse_flat_command(f"消息{word}结果", **options))
                self.assertEqual(HELP_CATEGORY_BY_WORD[word], "群聊查询与分析")
                self.assertIn(word, build_help_text("admin", management_entry=False, topic="群聊查询与分析"))
