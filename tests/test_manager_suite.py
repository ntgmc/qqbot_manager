from __future__ import annotations

import asyncio
import gc
import json
import tempfile
import time
import unittest
import sqlite3
import warnings
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    managed_group_ids={1_000, 2_001, 2_002},
)

from plugins.manager_suite.commands import (
    can_execute_command,
    get_management_role,
    parse_command,
    resolve_owner_user_id,
)
from plugins.manager_suite.database import Database
from plugins.manager_suite.llm_client import LLMClient
from plugins.manager_suite.member_stats import (
    GroupScanResult,
    execute_member_cleanup,
    format_cleanup_simulation,
    format_group_statistics,
    get_cleanup_candidates,
    get_inactive_members,
    select_cleanup_batch,
)
from plugins.manager_suite.interaction import (
    InputError,
    MessageView,
    ManagementSession,
    PermissionDenied,
    SessionStore,
    build_help_text,
    legacy_migration_hint,
    parse_management_command,
    parse_time_range,
    split_management_text,
    suggest_commands,
)
from plugins.manager_suite.management import (
    command_registry_is_valid,
    dispatch_intent,
    handle_management_message,
    handle_export,
    sessions,
)
from plugins.manager_suite.notifications import send_admin_alert
from plugins.manager_suite.utils import parse_group_time_range, split_text


class UtilityTests(unittest.TestCase):
    def test_parse_group_time_range(self) -> None:
        group_id, start_time, end_time = parse_group_time_range(
            "518779858 2026-07-30 12:00 至 2026-07-30 13:00",
            "Asia/Shanghai",
        )
        self.assertEqual(group_id, 518779858)
        self.assertEqual(end_time - start_time, 3_600)

    def test_reject_reversed_time_range(self) -> None:
        with self.assertRaises(ValueError):
            parse_group_time_range(
                "518779858 2026-07-30 13:00 至 2026-07-30 12:00",
                "Asia/Shanghai",
            )

    def test_parse_command(self) -> None:
        self.assertEqual(
            parse_command("管理 分析 最近1小时"),
            ("analysis", "最近1小时"),
        )
        self.assertEqual(parse_command("，管理 状态"), ("status", ""))
        self.assertEqual(parse_command("管理，状态"), ("status", ""))
        self.assertEqual(parse_command("管理　状态"), ("status", ""))
        self.assertEqual(
            parse_command("管理 事件 查看 12"),
            ("incident_show", "12"),
        )
        self.assertIsNone(parse_command("普通聊天"))
        self.assertEqual(parse_command("管理 不存在"), ("unknown", "不存在"))

    def test_management_group_permission_hierarchy(self) -> None:
        from plugins.manager_suite.database import plugin_config

        owner_id = resolve_owner_user_id()
        self.assertIsNotNone(owner_id)
        assert owner_id is not None
        management_group_id = plugin_config.management_group_id
        self.assertEqual(
            get_management_role(owner_id, management_group_id),
            "owner",
        )
        self.assertEqual(
            get_management_role(owner_id + 1, management_group_id),
            "admin",
        )
        self.assertIsNone(
            get_management_role(owner_id, management_group_id + 1)
        )
        self.assertTrue(can_execute_command("admin", "设置 容量"))
        self.assertTrue(can_execute_command("admin", "设置 入口群"))
        self.assertTrue(can_execute_command("owner", "设置 容量"))
        self.assertTrue(can_execute_command("admin", "清理 发起"))
        self.assertTrue(can_execute_command("admin", "审批 同意"))
        self.assertFalse(can_execute_command("admin", "设置 自动清理"))
        self.assertFalse(can_execute_command("admin", "设置 审批"))
        self.assertTrue(can_execute_command("owner", "设置 自动清理"))
        self.assertTrue(can_execute_command("owner", "设置 审批"))
        self.assertFalse(can_execute_command(None, "设置 容量"))

    def test_split_text(self) -> None:
        chunks = split_text("a" * 25, limit=10)
        self.assertEqual([len(chunk) for chunk in chunks], [10, 10, 5])

    def test_v2_registry_parser_and_legacy_migration(self) -> None:
        self.assertTrue(command_registry_is_valid())
        intent = parse_management_command("管理 设置 自动清理 开启 60 10")
        self.assertIsNotNone(intent)
        assert intent is not None
        self.assertEqual(intent.action, "auto_cleanup_setting")
        self.assertEqual(intent.arguments, "开启 60 10")
        self.assertEqual(
            legacy_migration_hint("清理模拟 2001 60 10"),
            (
                "清理模拟",
                "先发送“@Bot 管理 群 2001”，再发送“@Bot 管理 清理 预览 60 10”",
            ),
        )
        self.assertIsNone(legacy_migration_hint("管理 清理 预览"))

    def test_management_sessions_are_isolated_and_expire(self) -> None:
        store = SessionStore(ttl_seconds=900)
        first = store.get_or_create("bot", 1000, 2000, now=100.0)
        second = store.get_or_create("bot", 1000, 2001, now=100.0)
        first.selected_group_id = 3000
        self.assertIsNone(second.selected_group_id)
        self.assertIs(
            first,
            store.get("bot", 1000, 2000, now=999.9, touch=False),
        )
        self.assertIsNotNone(
            store.get("bot", 1000, 2001, now=999.9, touch=False)
        )
        self.assertIsNone(store.get("bot", 1000, 2000, now=1000.0))
        self.assertIsNone(store.get("bot", 1000, 2001, now=1000.0))

    def test_registry_drives_help_and_dangerous_commands_are_not_fuzzy(self) -> None:
        admin_help = build_help_text("admin", "清理")
        self.assertIn("【管理帮助 · 完成】", admin_help)
        self.assertIn("@Bot 管理 清理 预览", admin_help)
        self.assertNotIn("@Bot 管理 清理 确认", admin_help)
        self.assertEqual(
            parse_management_command("管理 清里 同意 12").action,
            "unknown",
        )
        self.assertTrue(suggest_commands("清里 预览"))

    def test_atmosphere_command_has_been_removed(self) -> None:
        intent = parse_management_command("管理 气氛")
        self.assertIsNotNone(intent)
        assert intent is not None
        self.assertEqual(intent.action, "unknown")
        self.assertNotIn("气氛", build_help_text("admin"))
        self.assertIsNone(legacy_migration_hint("气氛状态 2001"))

    def test_operational_alerts_remain_available(self) -> None:
        class FakeBot:
            def __init__(self) -> None:
                self.sent: dict[str, object] | None = None

            async def send_group_message(self, **kwargs: object) -> None:
                self.sent = kwargs

        bot = FakeBot()
        asyncio.run(send_admin_alert(bot, "测试通知"))
        self.assertIsNotNone(bot.sent)
        assert bot.sent is not None
        self.assertEqual(bot.sent["group_id"], 1000)
        self.assertTrue(bot.sent["message"])

    def test_first_management_entry_opens_group_selector(self) -> None:
        class FakeBot:
            self_id = "99"

            def __init__(self) -> None:
                self.messages: list[str] = []

            async def get_group_list(self, *, no_cache: bool) -> list[SimpleNamespace]:
                self.assert_no_cache = no_cache
                return [
                    SimpleNamespace(
                        group_id=2001,
                        group_name="测试一群",
                        member_count=100,
                        max_member_count=500,
                    )
                ]

            async def send(self, event: object, text: str) -> None:
                self.messages.append(text)

        bot = FakeBot()
        session = ManagementSession("99", 1000, 2000)
        asyncio.run(
            dispatch_intent(
                bot,
                object(),
                session,
                2000,
                "owner",
                "home",
                "",
            )
        )
        self.assertEqual(session.menu, "select_group")
        self.assertIn("1. 测试一群（2001）", "\n".join(bot.messages))

    def test_full_command_cancels_form_and_role_is_recalculated(self) -> None:
        class FakeBot:
            self_id = "98"

            def __init__(self) -> None:
                self.messages: list[str] = []

            async def send(self, event: object, text: str) -> None:
                self.messages.append(text)

        class FakeEvent:
            data = SimpleNamespace(peer_id=1000)

            def __init__(self, text: str) -> None:
                self.text = text

            def get_user_id(self) -> str:
                return "2001"

            def get_plaintext(self) -> str:
                return self.text

        bot = FakeBot()
        session = sessions.get_or_create("98", 1000, 2001)
        session.selected_group_id = 2001
        session.menu = "cleanup_criteria"
        session.draft["cleanup"] = {"group_id": 2001}
        try:
            asyncio.run(handle_management_message(bot, FakeEvent("管理 帮助")))
            self.assertEqual(session.menu, "group")
            self.assertEqual(session.draft, {})
            with self.assertRaises(PermissionDenied):
                asyncio.run(
                    handle_management_message(
                        bot,
                        FakeEvent("管理 设置 审批 关闭"),
                    )
                )
        finally:
            sessions.end("98", 1000, 2001)

    def test_time_range_presets_and_exact_range(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        now = int(
            datetime(
                2026,
                7,
                31,
                18,
                0,
                tzinfo=ZoneInfo("Asia/Shanghai"),
            ).timestamp()
        )
        recent = parse_time_range("最近6小时", "Asia/Shanghai", now=now)
        self.assertEqual(recent.end_time - recent.start_time, 6 * 3600)
        today = parse_time_range("今天", "Asia/Shanghai", now=now)
        self.assertEqual(today.end_time - today.start_time, 18 * 3600)
        yesterday = parse_time_range("昨天", "Asia/Shanghai", now=now)
        self.assertEqual(yesterday.end_time - yesterday.start_time, 24 * 3600)
        exact = parse_time_range(
            "2026-07-30 12:00 至 2026-07-30 13:00",
            "Asia/Shanghai",
            now=now,
        )
        self.assertEqual(exact.end_time - exact.start_time, 3600)
        with self.assertRaises(InputError):
            parse_time_range(
                "2026-07-30 下午 至 2026-07-30 13:00",
                "Asia/Shanghai",
                now=now,
            )

    def test_management_message_view_and_numbered_chunks(self) -> None:
        view = MessageView(
            module="测试",
            status="完成",
            summary="已完成。",
            target="测试群（2001）",
            body="\n".join(f"第 {index} 行：" + "x" * 30 for index in range(20)),
            next_steps=("@Bot 管理 状态",),
            reference="abc123",
        )
        rendered = view.render()
        self.assertIn("结论：已完成。", rendered)
        self.assertIn("目标：测试群（2001）", rendered)
        chunks = split_management_text(rendered, limit=180)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[0].startswith("【测试 · 完成】（1/"))
        self.assertNotIn("下一步：", "\n".join(chunks[:-1]))
        self.assertIn("下一步：", chunks[-1])

    def test_csv_upload_failure_does_not_expose_server_path(self) -> None:
        class FakeBot:
            self_id = "99"

            def __init__(self) -> None:
                self.messages: list[str] = []

            async def get_group_info(
                self,
                *,
                group_id: int,
                no_cache: bool,
            ) -> SimpleNamespace:
                return SimpleNamespace(
                    group_id=group_id,
                    group_name="测试群",
                    member_count=100,
                    max_member_count=500,
                )

            async def send(self, event: object, text: str) -> None:
                self.messages.append(text)

            async def upload_group_file(self, **kwargs: object) -> None:
                raise RuntimeError("upload failed")

        message = {
            "group_id": 2001,
            "sender_id": 3001,
            "message_seq": 1,
            "event_time": 1_722_320_400,
            "recalled": 0,
            "plaintext": "测试",
            "segments_json": "[]",
        }
        bot = FakeBot()
        session = ManagementSession("99", 1000, 2001, selected_group_id=2001)
        secret_path = Path("/srv/private/exports/messages.csv")
        with (
            patch(
                "plugins.manager_suite.management.store.fetch_messages",
                new=AsyncMock(return_value=[message]),
            ),
            patch(
                "plugins.manager_suite.management.store.record_audit",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "plugins.manager_suite.management.write_csv_export",
                new=AsyncMock(return_value=secret_path),
            ),
            patch("plugins.manager_suite.management.logger.exception"),
        ):
            asyncio.run(
                handle_export(
                    bot,
                    object(),
                    session,
                    2001,
                    "2024-07-30 12:00 至 2024-07-30 13:00",
                )
            )
        rendered = "\n".join(bot.messages)
        self.assertIn("文件名：messages.csv", rendered)
        self.assertIn("上传管理群失败", rendered)
        self.assertNotIn("/srv/private", rendered)


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_directory.name) / "test.sqlite3"
        self.database = Database(self.path)
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    async def test_message_recall_incident_and_status(self) -> None:
        now = int(time.time())
        await self.database.save_message(
            bot_id=10,
            group_id=20,
            sender_id=30,
            message_seq=40,
            event_time=now,
            plaintext="测试消息",
            segments_json='[{"type":"text"}]',
        )
        await self.database.mark_recalled(
            group_id=20,
            message_seq=40,
            operator_id=30,
        )
        messages = await self.database.fetch_messages(
            group_id=20,
            start_time=now - 1,
            end_time=now + 1,
            limit=10,
        )
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["recalled"], 1)

        incident_id = await self.database.create_incident(
            group_id=20,
            detector="test",
            score=8,
            summary="test incident",
            first_message_seq=40,
            last_message_seq=40,
        )
        self.assertGreater(incident_id, 0)

        await self.database.set_capacity_threshold(20, 480)
        setting = await self.database.get_group_setting(20)
        self.assertIsNotNone(setting)
        assert setting is not None
        self.assertEqual(setting["capacity_alert_threshold"], 480)

        status = await self.database.system_status()
        self.assertEqual(status["messages"], 1)
        self.assertEqual(status["incidents"], 1)

    async def test_cleanup_settings_and_two_person_approval(self) -> None:
        await self.database.set_auto_cleanup_setting(
            group_id=20,
            enabled=True,
            inactive_days=60,
            max_level=10,
        )
        await self.database.set_cleanup_approval_setting(
            group_id=20,
            enabled=True,
        )
        setting = await self.database.get_group_setting(20)
        self.assertIsNotNone(setting)
        assert setting is not None
        self.assertEqual(setting["auto_cleanup_enabled"], 1)
        self.assertEqual(setting["cleanup_inactive_days"], 60)
        self.assertEqual(setting["cleanup_max_level"], 10)
        self.assertEqual(setting["cleanup_two_person_approval"], 1)

        now = int(time.time())
        request_id = await self.database.create_cleanup_request(
            group_id=20,
            requested_by=100,
            inactive_days=60,
            max_level=10,
            expires_at=now + 600,
            snapshot_at=now - 5,
            candidate_count=3,
            selected_count=2,
            approved_user_ids=[302, 301, 302],
        )
        request = await self.database.get_cleanup_request(request_id)
        self.assertIsNotNone(request)
        assert request is not None
        self.assertEqual(request["snapshot_at"], now - 5)
        self.assertEqual(request["candidate_count"], 3)
        self.assertEqual(request["selected_count"], 2)
        self.assertEqual(json.loads(request["approved_user_ids_json"]), [301, 302])
        self.assertIsNone(
            await self.database.claim_cleanup_request(
                request_id=request_id,
                reviewer_id=100,
                now=now,
            )
        )
        claimed = await self.database.claim_cleanup_request(
            request_id=request_id,
            reviewer_id=200,
            now=now,
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed["status"], "executing")
        self.assertEqual(claimed["requested_by"], 100)
        self.assertEqual(claimed["reviewed_by"], 200)

        await self.database.finish_cleanup_request(
            request_id=request_id,
            status="executed",
            detail="removed=2",
        )
        finished = await self.database.get_cleanup_request(request_id)
        self.assertIsNotNone(finished)
        assert finished is not None
        self.assertEqual(finished["status"], "executed")

    async def test_incident_transitions_audit_filters_and_counts(self) -> None:
        incident_id = await self.database.create_incident(
            group_id=20,
            detector="test",
            score=9,
            summary="需要处置",
            first_message_seq=1,
            last_message_seq=2,
        )
        acknowledged = await self.database.transition_incident(
            incident_id=incident_id,
            expected_statuses={"open"},
            new_status="acknowledged",
            handled_by=100,
            resolution_note="正在核实",
        )
        self.assertIsNotNone(acknowledged)
        assert acknowledged is not None
        self.assertEqual(acknowledged["status"], "acknowledged")

        stale_update = await self.database.transition_incident(
            incident_id=incident_id,
            expected_statuses={"open"},
            new_status="resolved",
            handled_by=200,
            resolution_note="过期写入",
        )
        self.assertIsNone(stale_update)
        resolved = await self.database.transition_incident(
            incident_id=incident_id,
            expected_statuses={"acknowledged"},
            new_status="resolved",
            handled_by=200,
            resolution_note="已沟通解决",
        )
        self.assertIsNotNone(resolved)

        with self.assertRaises(ValueError):
            await self.database.transition_incident(
                incident_id=incident_id,
                expected_statuses={"resolved"},
                new_status="open",
                handled_by=100,
            )
        reopened = await self.database.transition_incident(
            incident_id=incident_id,
            expected_statuses={"resolved"},
            new_status="open",
            handled_by=100,
            resolution_note="出现新证据",
        )
        self.assertIsNotNone(reopened)
        false_positive = await self.database.transition_incident(
            incident_id=incident_id,
            expected_statuses={"open"},
            new_status="false_positive",
            handled_by=100,
            resolution_note="上下文为玩笑",
        )
        self.assertIsNotNone(false_positive)
        filtered = await self.database.list_incidents(
            group_id=20,
            statuses={"false_positive"},
            limit=10,
        )
        self.assertEqual([row["id"] for row in filtered], [incident_id])

        concurrent_id = await self.database.create_incident(
            group_id=20,
            detector="test",
            score=8,
            summary="并发处置",
            first_message_seq=3,
            last_message_seq=4,
        )
        concurrent_results = await asyncio.gather(
            self.database.transition_incident(
                incident_id=concurrent_id,
                expected_statuses={"open"},
                new_status="acknowledged",
                handled_by=100,
            ),
            self.database.transition_incident(
                incident_id=concurrent_id,
                expected_statuses={"open"},
                new_status="resolved",
                handled_by=200,
            ),
        )
        self.assertEqual(sum(result is not None for result in concurrent_results), 1)
        concurrent_incident = await self.database.get_incident(concurrent_id)
        self.assertIsNotNone(concurrent_incident)
        assert concurrent_incident is not None

        await self.database.record_audit(
            actor_id=100,
            action="incident_reopened",
            target_group_id=20,
            detail="internal detail",
        )
        await self.database.record_audit(
            actor_id=200,
            action="capacity_alert_setting_changed",
            target_group_id=21,
        )
        logs = await self.database.list_audit_logs(
            group_id=20,
            actor_id=100,
            action="incident_reopened",
            limit=20,
        )
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["target_group_id"], 20)
        counts = await self.database.workflow_counts(group_id=20)
        self.assertEqual(
            counts["active_incidents"],
            int(concurrent_incident["status"] == "acknowledged"),
        )

    async def test_cleanup_request_replacement_expiry_and_concurrent_claim(self) -> None:
        now = int(time.time())
        first_id = await self.database.create_cleanup_request(
            group_id=20,
            requested_by=100,
            inactive_days=60,
            max_level=10,
            expires_at=now + 600,
            snapshot_at=now,
            candidate_count=2,
            selected_count=2,
            approved_user_ids=[301, 302],
        )
        second_id = await self.database.create_cleanup_request(
            group_id=20,
            requested_by=100,
            inactive_days=90,
            max_level=5,
            expires_at=now + 600,
            snapshot_at=now,
            candidate_count=1,
            selected_count=1,
            approved_user_ids=[303],
        )
        first = await self.database.get_cleanup_request(first_id)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first["status"], "superseded")

        claims = await asyncio.gather(
            self.database.claim_cleanup_request(
                request_id=second_id,
                reviewer_id=200,
                now=now,
            ),
            self.database.claim_cleanup_request(
                request_id=second_id,
                reviewer_id=300,
                now=now,
            ),
        )
        self.assertEqual(sum(claim is not None for claim in claims), 1)

        expired_id = await self.database.create_cleanup_request(
            group_id=21,
            requested_by=100,
            inactive_days=60,
            max_level=10,
            expires_at=now,
            approved_user_ids=[401],
        )
        self.assertIsNone(
            await self.database.claim_cleanup_request(
                request_id=expired_id,
                reviewer_id=200,
                now=now,
            )
        )
        self.assertFalse(
            await self.database.reject_cleanup_request(
                request_id=expired_id,
                reviewer_id=200,
                now=now,
            )
        )

    async def test_sqlite_connections_are_explicitly_closed(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for _ in range(3):
                await self.database.system_status()
            gc.collect()
        sqlite_warnings = [
            warning
            for warning in caught
            if warning.category is ResourceWarning
            and "sqlite" in str(warning.message).lower()
        ]
        self.assertEqual(sqlite_warnings, [])

    async def test_old_database_schema_is_migrated(self) -> None:
        legacy_path = Path(self.temp_directory.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as connection:
            connection.executescript(
                """
                CREATE TABLE member_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    nickname TEXT NOT NULL,
                    card TEXT NOT NULL,
                    role TEXT NOT NULL,
                    join_time INTEGER NOT NULL,
                    last_sent_time INTEGER NOT NULL,
                    snapshot_at INTEGER NOT NULL,
                    UNIQUE(group_id, user_id, snapshot_at)
                );
                CREATE TABLE group_settings (
                    group_id INTEGER PRIMARY KEY,
                    capacity_alert_threshold INTEGER,
                    is_website_entry INTEGER NOT NULL DEFAULT 0,
                    last_capacity_alert_at INTEGER,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    detector TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    first_message_seq INTEGER,
                    last_message_seq INTEGER,
                    status TEXT NOT NULL DEFAULT 'open'
                );
                CREATE TABLE cleanup_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    requested_by INTEGER NOT NULL,
                    inactive_days INTEGER NOT NULL,
                    max_level INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reviewed_by INTEGER,
                    reviewed_at INTEGER,
                    detail TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO incidents (
                    group_id, created_at, detector, score, summary, status
                ) VALUES (20, 1, 'legacy', 8, '保留事件', 'open');
                INSERT INTO cleanup_requests (
                    group_id, requested_by, inactive_days, max_level,
                    created_at, expires_at, status
                ) VALUES (20, 100, 60, 10, 1, 9999999999, 'pending');
                """
            )
            connection.commit()

        legacy_database = Database(legacy_path)
        await legacy_database.initialize()
        with closing(sqlite3.connect(legacy_path)) as connection:
            member_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(member_snapshots)"
                )
            }
            setting_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(group_settings)"
                )
            }
            incident_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(incidents)")
            }
            request_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(cleanup_requests)"
                )
            }
            incident_summary = connection.execute(
                "SELECT summary FROM incidents WHERE id = 1"
            ).fetchone()[0]
            request_status = connection.execute(
                "SELECT status FROM cleanup_requests WHERE id = 1"
            ).fetchone()[0]

        self.assertIn("level", member_columns)
        self.assertIn("auto_cleanup_enabled", setting_columns)
        self.assertIn("cleanup_two_person_approval", setting_columns)
        self.assertIn("handled_by", incident_columns)
        self.assertIn("handled_at", incident_columns)
        self.assertIn("resolution_note", incident_columns)
        self.assertIn("snapshot_at", request_columns)
        self.assertIn("approved_user_ids_json", request_columns)
        self.assertEqual(incident_summary, "保留事件")
        self.assertEqual(request_status, "pending")


class LLMFormattingTests(unittest.TestCase):
    def test_long_context_is_chunked(self) -> None:
        from plugins.manager_suite.database import plugin_config

        client = LLMClient(plugin_config)
        original_limit = client.config.llm_chunk_chars
        client.config.llm_chunk_chars = 20
        try:
            chunks = client._make_chunks(["a" * 15, "b" * 15])
        finally:
            client.config.llm_chunk_chars = original_limit
        self.assertEqual(len(chunks), 2)

    def test_multichunk_analysis_builds_final_report(self) -> None:
        from plugins.manager_suite.database import plugin_config

        class FakeLLMClient(LLMClient):
            def __init__(self):
                config = plugin_config.model_copy(deep=True)
                config.llm_chunk_chars = 140
                super().__init__(config)
                self.calls: list[str] = []

            async def _chat(self, system: str, user: str) -> str:
                self.calls.append(user)
                return f"mock response {len(self.calls)}"

        async def run() -> tuple[str, int]:
            client = FakeLLMClient()
            messages = [
                {
                    "event_time": 1_722_316_800 + index,
                    "message_seq": index,
                    "sender_id": index % 2 + 1,
                    "recalled": 0,
                    "plaintext": "测试冲突消息" * 8,
                }
                for index in range(1, 5)
            ]
            report = await client.analyze(
                group_id=518779858,
                start_time=1_722_316_800,
                end_time=1_722_320_400,
                messages=messages,
            )
            return report, len(client.calls)

        report, call_count = __import__("asyncio").run(run())
        self.assertEqual(report, f"mock response {call_count}")
        self.assertGreaterEqual(call_count, 3)


class MemberStatisticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_722_320_400
        self.result = GroupScanResult(
            group=SimpleNamespace(
                group_id=518779858,
                group_name="测试群",
                member_count=105,
                max_member_count=500,
            ),
            members=[
                SimpleNamespace(
                    user_id=1,
                    nickname="活跃成员",
                    card="",
                    last_sent_time=self.now - 86_400,
                    join_time=self.now - 100 * 86_400,
                    level=5,
                    role="member",
                ),
                SimpleNamespace(
                    user_id=2,
                    nickname="从未发言老成员",
                    card="",
                    last_sent_time=0,
                    join_time=self.now - 40 * 86_400,
                    level=5,
                    role="member",
                ),
                SimpleNamespace(
                    user_id=3,
                    nickname="沉默低等级成员",
                    card="",
                    last_sent_time=self.now - 40 * 86_400,
                    join_time=self.now - 100 * 86_400,
                    level=10,
                    role="member",
                ),
                SimpleNamespace(
                    user_id=4,
                    nickname="沉默管理员",
                    card="",
                    last_sent_time=self.now - 40 * 86_400,
                    join_time=self.now - 100 * 86_400,
                    level=1,
                    role="admin",
                ),
                SimpleNamespace(
                    user_id=5,
                    nickname="刚入群未发言",
                    card="",
                    last_sent_time=0,
                    join_time=self.now - 86_400,
                    level=1,
                    role="member",
                ),
            ],
            snapshot_at=self.now,
        )

    def test_group_statistics_count_inactive_members(self) -> None:
        text = format_group_statistics(self.result, 30)
        self.assertIn("最近 30 天未发言：3", text)
        self.assertIn("可清理候选：2", text)

    def test_cleanup_simulation_protects_admins(self) -> None:
        text = format_cleanup_simulation(self.result, 30, 10)
        self.assertIn("角色或保护名单排除：1", text)
        self.assertIn("最终候选：2", text)
        self.assertIn("模拟清理后人数：103", text)

    def test_new_never_spoken_member_is_not_inactive(self) -> None:
        inactive_ids = {
            member.user_id
            for member in get_inactive_members(self.result, 30)
        }
        self.assertNotIn(5, inactive_ids)
        self.assertIn(2, inactive_ids)

    def test_exact_inactivity_boundary_is_included(self) -> None:
        boundary_result = GroupScanResult(
            group=self.result.group,
            members=[
                SimpleNamespace(
                    user_id=6,
                    last_sent_time=self.now - 30 * 86_400,
                    join_time=self.now - 100 * 86_400,
                    level=10,
                    role="member",
                )
            ],
            snapshot_at=self.now,
        )
        self.assertEqual(
            [
                member.user_id
                for member in get_inactive_members(boundary_result, 30)
            ],
            [6],
        )

    def test_cleanup_candidates_apply_level_and_protection(self) -> None:
        candidates = get_cleanup_candidates(
            self.result,
            days=30,
            max_level=10,
            protected_user_ids={2},
        )
        self.assertEqual([member.user_id for member in candidates], [3])

        lower_level_candidates = get_cleanup_candidates(
            self.result,
            days=30,
            max_level=4,
        )
        self.assertEqual(lower_level_candidates, [])

    def test_cleanup_batch_respects_minimum_population(self) -> None:
        candidates = get_cleanup_candidates(
            self.result,
            days=30,
            max_level=10,
        )
        constrained_result = GroupScanResult(
            group=SimpleNamespace(
                group_id=518779858,
                group_name="测试群",
                member_count=101,
                max_member_count=500,
            ),
            members=self.result.members,
            snapshot_at=self.result.snapshot_at,
        )
        selected, skipped = select_cleanup_batch(
            constrained_result,
            candidates,
            max_members=20,
            min_remaining_members=100,
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(skipped, 1)

    def test_execute_cleanup_uses_milky_kick_api(self) -> None:
        class FakeBot:
            self_id = "999"

            def __init__(self) -> None:
                self.calls: list[tuple[int, int, bool]] = []

            async def kick_group_member(
                self,
                *,
                group_id: int,
                user_id: int,
                reject_add_request: bool,
            ) -> None:
                self.calls.append(
                    (group_id, user_id, reject_add_request)
                )

        members = list(self.result.members) + [
            SimpleNamespace(
                user_id=999,
                nickname="Bot",
                card="",
                last_sent_time=self.now,
                join_time=self.now - 100 * 86_400,
                level=100,
                role="admin",
            )
        ]
        result = GroupScanResult(
            group=SimpleNamespace(
                group_id=518779858,
                group_name="测试群",
                member_count=103,
                max_member_count=500,
            ),
            members=members,
            snapshot_at=self.now,
        )
        bot = FakeBot()

        from plugins.manager_suite.database import plugin_config

        original_delay = plugin_config.cleanup_action_delay_seconds
        plugin_config.cleanup_action_delay_seconds = 0
        try:
            execution = __import__("asyncio").run(
                execute_member_cleanup(
                    bot,
                    result,
                    inactive_days=30,
                    max_level=10,
                )
            )
        finally:
            plugin_config.cleanup_action_delay_seconds = original_delay

        self.assertEqual(execution.removed_user_ids, [2, 3])
        self.assertEqual(
            bot.calls,
            [
                (518779858, 2, False),
                (518779858, 3, False),
            ],
        )

    def test_approved_cleanup_uses_snapshot_and_live_candidate_intersection(self) -> None:
        class FakeBot:
            self_id = "999"

            def __init__(self) -> None:
                self.calls: list[int] = []

            async def kick_group_member(
                self,
                *,
                group_id: int,
                user_id: int,
                reject_add_request: bool,
            ) -> None:
                self.calls.append(user_id)

        inactive_time = self.now - 90 * 86_400
        result = GroupScanResult(
            group=SimpleNamespace(
                group_id=518779858,
                group_name="测试群",
                member_count=110,
                max_member_count=500,
            ),
            members=[
                SimpleNamespace(user_id=999, last_sent_time=self.now, join_time=inactive_time, level=100, role="admin"),
                SimpleNamespace(user_id=11, last_sent_time=inactive_time, join_time=inactive_time, level=5, role="member"),
                SimpleNamespace(user_id=12, last_sent_time=inactive_time, join_time=inactive_time, level=5, role="member"),
                SimpleNamespace(user_id=13, last_sent_time=self.now, join_time=inactive_time, level=5, role="member"),
                SimpleNamespace(user_id=14, last_sent_time=inactive_time, join_time=inactive_time, level=5, role="admin"),
                SimpleNamespace(user_id=2000, last_sent_time=inactive_time, join_time=inactive_time, level=5, role="member"),
            ],
            snapshot_at=self.now,
        )
        bot = FakeBot()

        from plugins.manager_suite.database import plugin_config

        original_delay = plugin_config.cleanup_action_delay_seconds
        plugin_config.cleanup_action_delay_seconds = 0
        try:
            execution = asyncio.run(
                execute_member_cleanup(
                    bot,
                    result,
                    inactive_days=60,
                    max_level=10,
                    allowed_user_ids={11, 13, 14, 2000},
                )
            )
        finally:
            plugin_config.cleanup_action_delay_seconds = original_delay

        self.assertEqual(execution.removed_user_ids, [11])
        self.assertEqual(bot.calls, [11])
        self.assertEqual(
            [member.user_id for member in execution.candidates],
            [11],
        )
        self.assertEqual(
            execution.skipped_reasons,
            {
                "已恢复活跃": 1,
                "角色已变化": 1,
                "进入保护名单": 1,
            },
        )


if __name__ == "__main__":
    unittest.main()
