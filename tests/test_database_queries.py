from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nonebot

nonebot.init(driver="~none", management_group_id=1_000, owner_user_id=2_000)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import Database


class DatabaseQueryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "queries.sqlite3")
        await self.database.initialize()

    async def test_batch_matches_individual_queries_including_defaults_and_shared_words(self) -> None:
        other = await self.database.create_management_group("other", 2_000)
        await self.database.set_group_management_group(
            group_id=21, management_group_id=other, actor_id=2_000,
        )
        await self.database.update_group_welcome(21, welcome_text="hello", welcome_enabled=True)
        await self.database.set_verification_setting(
            group_id=21, mode="private", timeout_seconds=600,
            reject_add_request=True, updated_by=2_000,
        )
        await self.database.add_verification_question(
            group_id=21, prompt="question", answer_hashes_json='["secret"]', added_by=2_000,
        )
        for group_id, scope, word in ((21, 1, "local"), (0, 1, "default"), (0, other, "other")):
            await self.database.add_forbidden_word(
                group_id=group_id, management_group_id=scope, word=word,
                normalized_word=word, added_by=2_000,
            )
        for user in (32, 31):
            await self.database.add_whitelist(21, user, 2_000)
        for scope_type, scope_id in (("group", 21), ("group", 21), ("management_group", other)):
            await self.database.add_qa_entry(
                scope_type=scope_type, scope_id=scope_id, match_mode="fuzzy",
                question="question", normalized_question="question", answer_text="large answer" * 100,
                answer_images_json="[]", actor_id=2_000,
            )
        for group_id in (21, 21, 22):
            violation = await self.database.add_violation(
                group_id=group_id, user_id=31, issuer_id=2_000, issuer_role="owner", reason="reason",
            )
        await self.database.revoke_violations([violation], revoked_by=2_000)
        actual = await self.database.list_group_management_snapshots([23, 21, 22, 21])
        self.assertEqual([item["group_id"] for item in actual], [21, 22, 23])
        for snapshot in actual:
            group_id = snapshot["group_id"]
            questions = await self.database.list_verification_questions(group_id)
            self.assertEqual(snapshot, {
                "group_id": group_id,
                "settings": await self.database.get_group_setting(group_id),
                "verification": await self.database.get_verification_setting(group_id),
                "verification_questions": [
                    {key: row[key] for key in ("id", "prompt", "created_at")}
                    for row in questions
                ],
                "forbidden_words": await self.database.list_forbidden_words(group_id),
                "whitelist": await self.database.list_whitelist(group_id),
                "qa_count": len(await self.database.list_qa_entries(scope_type="group", scope_id=group_id)),
                "active_violation_count": await self.database.count_active_violations(group_id=group_id),
            })
        self.assertEqual(actual[0]["qa_count"], 2)
        self.assertEqual(actual[0]["active_violation_count"], 2)
        self.assertNotIn("secret", str(actual))

    async def test_hundred_groups_use_seven_statements_and_one_connection(self) -> None:
        statements = []
        connect = self.database._connect

        def traced_connect() -> sqlite3.Connection:
            connection = connect()
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(self.database, "_connect", side_effect=traced_connect) as connections:
            self.assertEqual(await self.database.list_group_management_snapshots([]), [])
            connections.assert_not_called()
            for count in (1, 100):
                statements.clear()
                connections.reset_mock()
                snapshots = await self.database.list_group_management_snapshots(list(range(1, count + 1)))
                self.assertEqual(len(snapshots), count)
                connections.assert_called_once()
                self.assertEqual(len(statements), 7)
                self.assertEqual(sum("COUNT(*)" in sql for sql in statements), 2)
                self.assertFalse(any("SELECT * FROM qa_entries" in sql for sql in statements))

    async def test_audit_batch_filters_groups_before_applying_limit(self) -> None:
        for group_id in (21, 22, 23):
            await self.database.record_audit(
                actor_id=2_000, actor_role="owner", action="test", target_group_id=group_id,
                outcome="success", detail="test",
            )
        rows = await self.database.list_audit_logs(group_ids=[21, 22], limit=1)
        self.assertEqual(len(rows), 1)
        self.assertIn(rows[0]["target_group_id"], (21, 22))
        self.assertEqual(await self.database.list_audit_logs(group_ids=[]), [])
        self.assertEqual(len(await self.database.list_audit_logs()), 3)

    async def test_reopened_connections_share_wal_normal_and_foreign_keys(self) -> None:
        def pragmas(connection: sqlite3.Connection) -> tuple:
            return tuple(connection.execute(f"PRAGMA {key}").fetchone()[0] for key in (
                "journal_mode", "synchronous", "foreign_keys", "busy_timeout",
            ))

        self.assertEqual(await self.database._read(pragmas), ("wal", 1, 1, 30_000))
        self.assertEqual(await self.database._write(pragmas), ("wal", 1, 1, 30_000))

    async def test_existing_database_gets_indexes_for_member_reads_and_expiry(self) -> None:
        await self.database.save_message(
            bot_id=99, group_id=21, sender_id=31, message_seq=1,
            event_time=10, plaintext="keep", segments_json="[]",
        )
        await self.database._write(lambda connection: (
            connection.execute("DROP INDEX idx_messages_member_seq"),
            connection.execute("DROP INDEX idx_messages_event_time"),
        ))
        await self.database.initialize()
        await self.database.initialize()

        def plans(connection: sqlite3.Connection) -> list[str]:
            return [" ".join(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}", args))
                    for sql, args in (
                        ("SELECT sender_id, event_time, plaintext, segments_json FROM messages "
                         "WHERE group_id = ? AND sender_id = ? AND recalled = 0 "
                         "ORDER BY message_seq DESC LIMIT ?", (21, 31, 10)),
                        ("SELECT id FROM messages WHERE group_id = ? AND message_seq < ? "
                         "AND recalled = 0 AND sender_id = ? ORDER BY message_seq DESC LIMIT ?",
                         (21, 100, 31, 10)),
                        ("DELETE FROM messages WHERE event_time < ?", (10,)),
                    )]

        member, recent, expiry = await self.database._read(plans)
        for plan in (member, recent):
            self.assertIn("idx_messages_member_seq", plan)
            self.assertNotIn("TEMP B-TREE", plan)
        self.assertIn("idx_messages_event_time", expiry)
        self.assertEqual((await self.database.fetch_member_speech(group_id=21, sender_id=31, limit=1))[0]["plaintext"], "keep")
