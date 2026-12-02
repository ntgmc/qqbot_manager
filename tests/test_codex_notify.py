from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from urllib.error import HTTPError, URLError

import nonebot
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from pydantic import SecretStr, ValidationError
from PIL import Image


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from plugins.codex_notify import start_codex_notify, stop_codex_notify
from plugins.codex_notify.config import Config
from plugins.codex_notify.database import NotificationDatabase
from plugins.codex_notify.models import Notification, NotificationPreferences, format_notification
from plugins.codex_notify.service import CodexNotificationService, MAX_BODY_BYTES
from plugins.bot_core import public_docs, web_admin
from plugins.bot_core.database import Database, plugin_config
from plugins.bot_core.interaction import (
    CommandContext,
    HELP_CATEGORY_BY_WORD,
    build_help_text,
    parse_flat_command,
    PermissionDenied,
)
from plugins.manager_suite.management import (
    confirmations,
    execute_confirmation,
    handle_runtime_config,
    handle_web_admin,
    handle_help,
)
from plugins.bot_core.plugin_settings import (
    PLUGIN_DEFAULTS,
    PluginSettings,
    plugin_settings,
)
from plugins.bot_core import messages
from plugins.bot_core.markdown import render_markdown_to_pngs
from scripts import codex_notify as forwarder


TOKEN = "t" * 32
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
NOTIFY_PATH = "/integrations/codex/notify"
REMOTE_NOTIFY_URL = f"https://admin.example.com{NOTIFY_PATH}"
LOCAL_NOTIFY_URL = f"http://127.0.0.1:8080{NOTIFY_PATH}"


def payload(**values: object) -> dict[str, object]:
    return {
        "type": "agent-turn-complete",
        "thread-id": "thread-1",
        "turn-id": "turn-1",
        "cwd": "/tmp/project",
        "last-assistant-message": "已完成修改，验证通过。",
        **values,
    }


def enabled_config(**values: object) -> Config:
    return Config(
        codex_notify_enabled=True,
        codex_notify_token=SecretStr(TOKEN),
        codex_notify_group_ids={2_101, 2_102},
        **values,
    )


class NotificationConfigTests(unittest.TestCase):
    def test_default_service_is_disabled(self) -> None:
        self.assertFalse(Config().codex_notify_enabled)
        self.assertEqual(Config().codex_notify_detail, "simple")
        self.assertFalse(PLUGIN_DEFAULTS["codex_notify"])
        self.assertEqual(PluginSettings.resolve_plugin("Codex通知"), "codex_notify")
        self.assertEqual(PluginSettings.resolve_plugin("codex_notify"), "codex_notify")

    def test_mention_preferences_default_to_important_events_and_validate_input(self) -> None:
        self.assertEqual(NotificationPreferences().mention_events, [
            "agent-turn-failed", "agent-turn-interrupted", "agent-approval-required",
        ])
        for values in (
            {"mention_events": ["agent-turn-cancelled"]},
            {"mention_events": ["agent-turn-failed", "agent-turn-failed"]},
            {"mention_events": "agent-turn-failed"},
            {"message_mode": "unknown"},
            {"user_id": 9999},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                NotificationPreferences.model_validate(values)
        self.assertEqual(NotificationPreferences(mention_events=[]).mention_events, [])

    def test_event_and_duration_preferences_apply_strict_thresholds(self) -> None:
        preferences = NotificationPreferences(completion_mode="duration", min_duration_minutes=5)
        for duration, expected in ((None, False), (0, False), (299_999, False), (300_000, False), (300_001, True)):
            with self.subTest(duration=duration):
                notification = Notification.model_validate(payload(**{"duration-ms": duration}))
                self.assertEqual(preferences.should_notify(notification), expected)
                self.assertTrue(NotificationPreferences().should_notify(notification))
                self.assertFalse(NotificationPreferences(completion_mode="none").should_notify(notification))
        for event in ("agent-turn-failed", "agent-turn-interrupted", "agent-approval-required"):
            notification = Notification.model_validate(payload(**{
                "type": event, "request-id": "request-1", "tool-name": "bash",
            }))
            self.assertTrue(preferences.should_notify(notification))
            self.assertTrue(NotificationPreferences(completion_mode="none").should_notify(notification))
            self.assertFalse(NotificationPreferences(notify_events=[]).should_notify(notification))
            self.assertTrue(NotificationPreferences(notify_events=[event]).should_notify(notification))
        self.assertFalse(preferences.should_notify(Notification.model_validate(payload(type="agent-turn-cancelled"))))
        for values in (
            {"completion_mode": "unknown"}, {"min_duration_minutes": True},
            {"min_duration_minutes": 0}, {"min_duration_minutes": 1441},
            {"min_duration_minutes": 1.5}, {"min_duration_minutes": "5"},
            {"notify_events": ["agent-turn-complete"]},
            {"notify_events": ["agent-turn-failed", "agent-turn-failed"]},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                NotificationPreferences.model_validate(values)

    def test_enabled_service_rejects_invalid_shared_token(self) -> None:
        for values in (
            {
                "codex_notify_group_ids": [2_101],
                "codex_notify_token": "short",
            },
            {
                "codex_notify_group_ids": [2_101],
                "codex_notify_token": "t" * 32 + "\n",
            },
            {
                "codex_notify_group_ids": [2_101],
                "codex_notify_token": "字" * 32,
            },
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Config(codex_notify_enabled=True, **values)

    def test_database_targets_do_not_require_environment_targets_or_shared_token(self) -> None:
        config = Config(codex_notify_enabled=True)
        self.assertEqual(config.token(), "")
        self.assertEqual(config.codex_notify_group_ids, set())

    def test_group_ids_reject_duplicates_and_noninteger_targets(self) -> None:
        for groups in ([2_101, 2_101], [0], [-1], [True], [2.5], ["2101"]):
            with self.subTest(groups=groups), self.assertRaises(ValidationError):
                Config(codex_notify_group_ids=groups)

    def test_payload_requires_strict_complete_event_and_identifiers(self) -> None:
        for values in (
            {"type": "approval-requested"},
            {"thread-id": ""},
            {"thread-id": " \n"},
            {"thread-id": 123},
            {"turn-id": "turn\n1"},
            {"last-assistant-message": 123},
            {"thread-name": 123},
            {"thread-name": "字" * 257},
            {"source": "unknown"},
            {"source": None},
            {"error-message": None},
            {"error-message": 123},
            {"error-message": "x" * 4001},
            {"duration-ms": -1},
            {"duration-ms": True},
            {"duration-ms": 1.5},
            {"duration-ms": 2**63},
            {"type": "agent-approval-required"},
            {"type": "agent-approval-required", "request-id": "request-1", "tool-name": " "},
            {"type": "agent-approval-required", "request-id": "bad request", "tool-name": "Bash"},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Notification.model_validate(payload(**values))

    def test_message_uses_project_name_and_preserves_reply_for_rendering(self) -> None:
        notification = Notification.model_validate(
            payload(
                cwd=r"C:\work\项目",
                **{
                    "last-assistant-message": "结果" * 5000,
                    "input-messages": ["private prompt"],
                },
            )
        )
        message = format_notification(notification, 500)
        header, reply = message.split("\n\n", 1)
        self.assertLessEqual(len(header), 500)
        self.assertEqual(reply, "结果" * 5000)
        self.assertNotIn("thread-1", header)
        self.assertNotIn("turn-1", header)
        self.assertNotIn("C:\\work", message)
        self.assertNotIn("private prompt", message)

    def test_detail_modes_control_identifier_visibility(self) -> None:
        notification = Notification.model_validate(
            payload(**{"thread-name": " 修复通知\n\n显示 "})
        )
        for detail in ("simple", "full"):
            with self.subTest(detail=detail):
                config = Config(codex_notify_detail=detail)
                header, reply = format_notification(
                    notification, 500, detail=config.codex_notify_detail
                ).split("\n\n", 1)
                self.assertEqual(reply, notification.last_assistant_message)
                self.assertEqual("thread-1" in header, detail == "full")
                self.assertEqual("turn-1" in header, detail == "full")
        with self.assertRaises(ValidationError):
            Config(codex_notify_detail="invalid")



    def test_failure_and_interruption_bound_details_and_hide_ids(self) -> None:
        for source, event_type in (
            ("codex", "agent-turn-failed"),
            ("codex", "agent-turn-interrupted"),
            ("pi", "agent-turn-failed"),
            ("pi", "agent-turn-interrupted"),
        ):
            with self.subTest(source=source, event_type=event_type):
                document = payload(**{
                    "source": source, "type": event_type, "thread-name": "修复通知", "duration-ms": 61000,
                    "last-assistant-message": None, "error-message": "服务繁忙\n请稍后重试",
                })
                text = format_notification(Notification.model_validate(document), 3500)
                self.assertNotIn("thread-1", text)
                document["error-message"] = "错" * 4000
                text = format_notification(Notification.model_validate(document), 500)
                self.assertLessEqual(len(text), 500)


    def test_approval_message_is_bounded(self) -> None:
        approval = Notification.model_validate(payload(**{
            "type": "agent-approval-required", "request-id": "request-1",
            "tool-name": "Bash", "thread-name": "通知测试",
        }))
        approval.cwd = "p" * 120
        approval.thread_name = "n" * 120
        approval.tool_name = "t" * 128
        approval.thread_id = approval.turn_id = "i" * 256
        text = format_notification(approval, 500, detail="full")
        self.assertLessEqual(len(text), 500)


class NotificationHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        messages._render_cache.clear()
        self.addCleanup(messages._render_cache.clear)
        self.directory = tempfile.TemporaryDirectory()
        self.manager_database = Database(Path(self.directory.name) / "manager.sqlite3")
        await self.manager_database.initialize()
        self.enterContext(patch.object(web_admin, "store", self.manager_database))
        self.config = enabled_config(
            codex_notify_database_path=Path(self.directory.name) / "notify.sqlite3"
        )
        self.service = CodexNotificationService(self.config)
        self.enabled_groups = {2_101, 2_102}
        self.scope_patch = patch(
            "plugins.codex_notify.service.plugin_settings.is_enabled",
            side_effect=lambda plugin, group_id: (
                plugin == "codex_notify" and group_id in self.enabled_groups
            ),
        )
        self.scope_patch.start()
        for integration_patch in (
            patch.object(plugin_config, "web_admin_public_url", "http://127.0.0.1:8080"),
            patch("plugins.bot_core.web_admin.store.record_audit", AsyncMock()),
            patch("plugins.codex_notify.notification_service", self.service),
            patch("plugins.codex_notify.start_codex_notify", AsyncMock()),
        ):
            integration_patch.start()
            self.addCleanup(integration_patch.stop)
        await self.service.database.initialize()
        self.client = TestClient(TestServer(web_admin.create_app()))
        await self.client.start_server()
        self.bot = SimpleNamespace(send_group_message=AsyncMock())

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.service.stop()
        self.scope_patch.stop()
        self.directory.cleanup()

    async def submit(self, document: object | None = None):
        return await self.client.post(
            NOTIFY_PATH, json=payload() if document is None else document, headers=HEADERS
        )

    async def login(self, user_id: int) -> None:
        self.client.session.cookie_jar.clear()
        token = web_admin.access_tokens.issue(99, user_id)
        response = await self.client.post(
            "/api/session", json={"token": token},
            headers={"Origin": plugin_config.web_admin_public_url},
        )
        self.assertEqual(response.status, 200)

    async def test_super_admin_personal_page_uses_assigned_management_groups(self) -> None:
        await self.service.database.save_user(2_001, {2_101, 2_102})
        other = await self.manager_database.create_management_group("其他分组", 2000)
        await self.manager_database.set_group_management_group(group_id=2102, management_group_id=other, actor_id=2000)
        await self.manager_database.set_super_admin_management_groups(user_id=2001, management_group_ids=[1], actor_id=2000)
        with patch.object(web_admin.permissions, "effective_super_admin_ids", AsyncMock(return_value=frozenset({2_001}))):
            await self.login(2_001)
            response = await self.client.get("/api/codex-notify")
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual((await response.json())["group_ids"], [2_101])

    async def test_database_group_is_available_for_authorization_and_delivery_without_env(self) -> None:
        database = Database(Path(self.directory.name) / "manager.sqlite3")
        await database.initialize()
        settings = PluginSettings()
        self.config.codex_notify_group_ids = set()
        origin = {"Origin": plugin_config.web_admin_public_url}
        with (
            patch("plugins.bot_core.plugin_settings.store", database),
            patch("plugins.codex_notify.service.plugin_settings", settings),
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch.object(self.service, "_build_message", side_effect=lambda text, **kwargs: text),
        ):
            await settings.load()
            self.assertNotIn(2103, self.service.enabled_group_ids())
            await settings.set_group_enabled(group_id=2103, enabled=True, actor_id=2000)
            self.assertNotIn(2103, self.service.enabled_group_ids())
            await self.login(2000)
            response = await self.client.get("/api/codex-notify")
            self.assertNotIn(2103, (await response.json())["available_group_ids"])
            rejected = await self.client.post("/api/codex-notify/users", json={
                "action": "save", "user_id": 3001, "group_ids": [2103],
            }, headers=origin)
            self.assertEqual(rejected.status, 400)
            self.assertIsNone(await self.service.database.user_groups(3001))
            await settings.set_enabled(plugin="codex_notify", group_id=2103, enabled=True, actor_id=2000)
            response = await self.client.get("/api/codex-notify")
            self.assertIn(2103, (await response.json())["available_group_ids"])
            response = await self.client.post("/api/codex-notify/users", json={
                "action": "save", "user_id": 3001, "group_ids": [2103],
            }, headers=origin)
            self.assertEqual(response.status, 200)
            token = await self.service.database.rotate_token(3001)
            response = await self.client.post(NOTIFY_PATH, json=payload(), headers={
                "Authorization": f"Bearer {token}",
            })
            self.assertEqual(response.status, 202)
            self.assertEqual(await self.service.deliver_once(), 1)
            self.bot.send_group_message.assert_awaited_once_with(group_id=2103, message=ANY)
            response = await self.client.post("/api/codex-notify/users", json={
                "action": "save", "user_id": 2000, "group_ids": [2103],
            }, headers=origin)
            self.assertEqual(response.status, 200)
            owner_token = (await (await self.client.post("/api/codex-notify/token", json={}, headers=origin)).json())["access_token"]
            self.assertIn(2103, await self.service.database.user_groups(2000))
            response = await self.client.post(NOTIFY_PATH, json=payload(**{"turn-id": "owner"}), headers={
                "Authorization": f"Bearer {owner_token}",
            })
            self.assertEqual(response.status, 202)
            self.assertEqual(await self.service.deliver_once(), 1)
            self.assertEqual((await self.submit(payload(**{"turn-id": "pending"}))).status, 202)
            await settings.set_enabled(plugin="codex_notify", group_id=2103, enabled=False, actor_id=2000)
            self.assertIn(2103, settings.allowed_group_ids())
            self.assertNotIn(2103, self.service.enabled_group_ids())
            response = await self.client.get("/api/codex-notify")
            self.assertNotIn(2103, (await response.json())["available_group_ids"])
            rejected = await self.client.post("/api/codex-notify/users", json={
                "action": "save", "user_id": 3001, "group_ids": [2103],
            }, headers=origin)
            self.assertEqual(rejected.status, 400)
            self.assertEqual(await self.service.deliver_once(), 0)
            self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])
            await settings.set_group_enabled(group_id=2103, enabled=False, actor_id=2000)
            self.assertNotIn(2103, self.service.enabled_group_ids())

    async def test_env_groups_without_notification_plugin_are_not_selectable(self) -> None:
        self.enabled_groups.discard(2102)
        await self.login(2000)
        response = await self.client.get("/api/codex-notify")
        self.assertEqual((await response.json())["available_group_ids"], [2101])
        rejected = await self.client.post("/api/codex-notify/users", json={
            "action": "save", "user_id": 3001, "group_ids": [2102],
        }, headers={"Origin": plugin_config.web_admin_public_url})
        self.assertEqual(rejected.status, 400)
        await self.service.database.save_user(2000, {2101})
        response = await self.client.post("/api/codex-notify/token", json={}, headers={
            "Origin": plugin_config.web_admin_public_url,
        })
        self.assertEqual(response.status, 200)
        self.assertEqual(await self.service.database.user_groups(2000), {2101})

    async def test_owner_selects_groups_and_token_rotation_preserves_delivery_scope(self) -> None:
        origin = {"Origin": plugin_config.web_admin_public_url}
        await self.login(2000)
        settings = await (await self.client.get("/api/codex-notify")).json()
        self.assertEqual(settings["group_ids"], [])
        response = await self.client.post("/api/codex-notify/token", json={}, headers=origin)
        self.assertEqual(response.status, 400)
        self.assertIsNone(await self.service.database.user_groups(2000))
        response = await self.client.post("/api/codex-notify/users", json={
            "action": "save", "user_id": 2000, "group_ids": [2101],
        }, headers=origin)
        self.assertEqual(response.status, 200)
        settings = await (await self.client.get("/api/codex-notify")).json()
        self.assertEqual(settings["group_ids"], [2101])
        self.assertEqual(settings["users"], [{"user_id": 2000, "group_ids": [2101], "has_token": False}])
        token = (await (await self.client.post("/api/codex-notify/token", json={}, headers=origin)).json())["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        response = await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)
        self.assertEqual(response.status, 202)
        rows = await self.service.database.list_due(now=int(time.time()) + 1)
        self.assertEqual([(row.user_id, row.group_id) for row in rows], [(2000, 2101)])
        with patch.object(self.service, "_current_bot", return_value=self.bot), patch.object(
            self.service, "_build_message", side_effect=lambda text, **kwargs: text
        ):
            self.assertEqual(await self.service.deliver_once(), 1)
        self.bot.send_group_message.assert_awaited_once_with(group_id=2101, message=ANY)
        self.enabled_groups.add(2104)
        self.config.codex_notify_group_ids.add(2104)
        replacement = (await (await self.client.post("/api/codex-notify/token", json={}, headers=origin)).json())["access_token"]
        self.assertNotEqual(token, replacement)
        self.assertEqual(await self.service.database.user_groups(2000), {2101})
        self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)).status, 401)
        headers = {"Authorization": f"Bearer {replacement}"}
        self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)).status, 200)
        restored = CodexNotificationService(self.config)
        self.assertEqual(await restored.user_group_ids(2000), {2101})
        self.assertEqual(await restored.database.token_user(replacement), 2000)
        response = await self.client.post(NOTIFY_PATH, json=payload(**{"turn-id": "pending"}), headers=headers)
        self.assertEqual(response.status, 202)
        response = await self.client.post("/api/codex-notify/users", json={
            "action": "save", "user_id": 2000, "group_ids": [2102],
        }, headers=origin)
        self.assertEqual(response.status, 200)
        self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])
        self.assertEqual(await self.service.database.token_user(replacement), 2000)
        response = await self.client.post(NOTIFY_PATH, json=payload(**{"turn-id": "updated"}), headers=headers)
        self.assertEqual(response.status, 202)
        rows = await self.service.database.list_due(now=int(time.time()) + 1)
        self.assertEqual([(row.user_id, row.group_id) for row in rows], [(2000, 2102)])
        response = await self.client.post("/api/codex-notify/users", json={
            "action": "revoke", "user_id": 2000,
        }, headers=origin)
        self.assertEqual(response.status, 200)
        self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])
        self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)).status, 401)
        response = await self.client.get("/api/codex-notify")
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["group_ids"], [])
        response = await self.client.post("/api/codex-notify/token", json={}, headers=origin)
        self.assertEqual(response.status, 400)

    async def test_personal_preferences_api_is_scoped_validated_and_persistent(self) -> None:
        origin = {"Origin": plugin_config.web_admin_public_url}
        await self.service.database.save_user(3001, {2101})
        await self.service.database.save_user(3002, {2102})
        with patch("plugins.bot_core.web_admin.get_bots", return_value={}), patch(
            "plugins.bot_core.web_admin.permissions.effective_super_admin_ids", AsyncMock(return_value={2001})
        ):
            await self.login(3001)
            settings = await (await self.client.get("/api/codex-notify")).json()
            self.assertEqual(settings["preferences"], NotificationPreferences().model_dump())
            self.assertEqual((await self.client.post("/api/codex-notify", json={})).status, 403)
            for values in (
                {"mention_events": ["unknown"]},
                {"mention_events": ["agent-turn-failed", "agent-turn-failed"]},
                {"user_id": 3002, "mention_events": []},
            ):
                self.assertEqual((await self.client.post("/api/codex-notify", json=values, headers=origin)).status, 400)
            values = {
                "mention_events": ["agent-turn-complete"],
                "completion_mode": "duration", "min_duration_minutes": 7,
                "notify_events": ["agent-approval-required"], "message_mode": "auto",
            }
            result = await self.client.post("/api/codex-notify", json=values, headers=origin)
            self.assertEqual(result.status, 200)
            self.assertEqual((await result.json())["preferences"], NotificationPreferences(**values).model_dump())
            self.assertEqual(web_admin.store.record_audit.await_args.kwargs["action"], "web_codex_preferences")
            preview = await self.client.post("/api/codex-notify?preview_role=member", json=values, headers=origin)
            self.assertEqual(preview.status, 403)
            await self.service.database.save_user(3001, {2102})
            await self.service.database.rotate_token(3001)
            restored = NotificationDatabase(self.service.database.path)
            self.assertEqual((await restored.user_preferences(3001)).model_dump(), NotificationPreferences(**values).model_dump())
            self.assertEqual(await restored.user_preferences(3002), NotificationPreferences())
            await self.service.database.delete_user(3001)
            self.assertEqual((await self.client.post("/api/codex-notify", json=values, headers=origin)).status, 403)
            await self.login(2000)
            result = await self.client.post("/api/codex-notify", json=values, headers=origin)
            self.assertEqual(result.status, 400)

    async def test_personal_event_filtering_is_scoped_and_persisted(self) -> None:
        await self.service.database.save_user(3001, {2101})
        await self.service.database.save_user(3002, {2102})
        await self.service.database.save_preferences(3001, NotificationPreferences(completion_mode="duration"))
        await self.service.database.save_preferences(3002, NotificationPreferences(completion_mode="none", notify_events=[]))
        for user_id in (3001, 3002):
            token = await self.service.database.rotate_token(user_id)
            for source in ("codex", "pi"):
                for event, duration in (
                    ("agent-turn-complete", None), ("agent-turn-complete", 300_000),
                    ("agent-turn-complete", 300_001), ("agent-turn-failed", None),
                    ("agent-turn-interrupted", None), ("agent-approval-required", None),
                ):
                    document = payload(**{
                        "type": event, "source": source, "turn-id": f"{event}-{duration}",
                        "duration-ms": duration, "request-id": "request-1", "tool-name": "bash",
                    })
                    result = await self.client.post(NOTIFY_PATH, json=document, headers={"Authorization": f"Bearer {token}"})
                    self.assertEqual(result.status, 202)
        rows = await NotificationDatabase(self.service.database.path).list_due(now=int(time.time()) + 1)
        self.assertEqual(len(rows), 8)
        self.assertEqual({(row.user_id, row.group_id) for row in rows}, {(3001, 2101)})
        self.assertNotIn("agent-turn-complete-300000", {row.turn_id for row in rows})
        self.assertNotIn("agent-turn-complete-None", {row.turn_id for row in rows})

    async def test_filtered_completion_still_settles_approvals_and_deduplicates(self) -> None:
        await self.service.database.save_user(3001, {2101})
        token = await self.service.database.rotate_token(3001)
        headers = {"Authorization": f"Bearer {token}"}
        for source in ("codex", "pi"):
            await self.service.database.save_preferences(3001, NotificationPreferences(completion_mode="none"))
            approval = payload(**{
                "source": source, "type": "agent-approval-required",
                "request-id": "request-1", "tool-name": "bash",
            })
            self.assertEqual((await self.client.post(NOTIFY_PATH, json=approval, headers=headers)).status, 202)
            self.assertEqual(len(await self.service.database.list_due(now=int(time.time()) + 1)), 1)
            with patch("plugins.codex_notify.database.MAX_PENDING_DELIVERIES", 0):
                self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(source=source), headers=headers)).status, 202)
            self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])
            late = {**approval, "request-id": "late"}
            self.assertEqual((await self.client.post(NOTIFY_PATH, json=late, headers=headers)).status, 200)
            await self.service.database.save_preferences(3001, NotificationPreferences())
            duplicate = await self.client.post(NOTIFY_PATH, json=payload(source=source), headers=headers)
            self.assertEqual((await duplicate.json())["status"], "duplicate")
            self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])

    async def test_mentions_use_personal_identity_event_preferences_and_queue_snapshot(self) -> None:
        for user_id, groups in ((3001, {2101}), (3002, {2102})):
            await self.service.database.save_user(user_id, groups)
        await self.service.database.save_preferences(3002, NotificationPreferences(mention_events=[]))
        events = (
            "agent-turn-complete", "agent-turn-failed",
            "agent-turn-interrupted", "agent-approval-required",
        )
        for user_id in (3001, 3002, 0):
            token = await self.service.database.rotate_token(user_id) if user_id else TOKEN
            for source in ("codex", "pi"):
                for event in events:
                    document = payload(**{
                        "type": event, "source": source, "turn-id": event,
                        "request-id": "request-1", "tool-name": "bash",
                        "last-assistant-message": None, "mention_user_id": 9999,
                    })
                    result = await self.client.post(NOTIFY_PATH, json=document, headers={"Authorization": f"Bearer {token}"})
                    self.assertEqual(result.status, 202)
        await self.service.database.save_preferences(3001, NotificationPreferences(mention_events=[]))
        restored = CodexNotificationService(self.config)
        rows = await restored.database.list_due(now=int(time.time()) + 1)
        self.assertEqual(len(rows), 32)
        self.assertTrue(all(row.mention_user_id in (0, 3001) for row in rows))
        with patch.object(restored, "_current_bot", return_value=self.bot):
            self.assertEqual(await restored.deliver_once(), len(rows))
        for row, call in zip(rows, self.bot.send_group_message.await_args_list):
            mentions = call.kwargs["message"]["mention"]
            expected = row.user_id == 3001 and row.turn_id != "agent-turn-complete"
            self.assertEqual([segment.data["user_id"] for segment in mentions], [3001] if expected else [])
        await self.service.database.save_preferences(3001, NotificationPreferences(mention_events=["agent-turn-complete"]))
        token = await self.service.database.rotate_token(3001)
        await self.client.post(NOTIFY_PATH, json=payload(**{"turn-id": "opt-in", "last-assistant-message": None}), headers={"Authorization": f"Bearer {token}"})
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 1)
        self.assertEqual(self.bot.send_group_message.await_args.kwargs["message"]["mention"][0].data["user_id"], 3001)

    async def test_personal_tokens_isolate_routing_deduplication_and_survive_restart(self) -> None:
        tokens = {}
        for user_id, groups in ((3001, {2101}), (3002, {2102})):
            await self.service.database.save_user(user_id, groups)
            tokens[user_id] = await self.service.database.rotate_token(user_id)
        for user_id in tokens:
            headers = {"Authorization": f"Bearer {tokens[user_id]}"}
            response = await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)
            self.assertEqual(response.status, 202)
            duplicate = await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)
            self.assertEqual(duplicate.status, 200)
            pi = await self.client.post(NOTIFY_PATH, json=payload(source="pi"), headers=headers)
            self.assertEqual(pi.status, 202)
        restored = CodexNotificationService(self.config)
        self.assertEqual(await restored.database.token_user(tokens[3001]), 3001)
        rows = await restored.database.list_due(now=int(time.time()) + 1)
        self.assertEqual({(row.user_id, row.group_id) for row in rows}, {(3001, 2101), (3002, 2102)})
        self.assertEqual(len(rows), 4)
        with patch.object(restored, "_current_bot", return_value=self.bot), patch.object(
            restored, "_build_message", side_effect=lambda text, **kwargs: text
        ):
            self.assertEqual(await restored.deliver_once(), 4)
        self.assertEqual(
            [call.kwargs["group_id"] for call in self.bot.send_group_message.await_args_list].count(2101), 2
        )
        self.assertNotIn(tokens[3001].encode(), self.service.database.path.read_bytes())

    async def test_token_rotation_revocation_and_group_changes_cancel_pending_deliveries(self) -> None:
        await self.service.database.save_user(3001, {2101, 2102})
        old_token = await self.service.database.rotate_token(3001)
        headers = {"Authorization": f"Bearer {old_token}"}
        self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)).status, 202)
        new_token = await self.service.database.rotate_token(3001)
        self.assertNotEqual(old_token, new_token)
        self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)).status, 401)
        await self.service.database.save_user(3001, {2102})
        self.assertEqual([row.group_id for row in await self.service.database.list_due(now=int(time.time()) + 1)], [2102])
        await self.service.database.delete_user(3001)
        headers = {"Authorization": f"Bearer {new_token}"}
        self.assertEqual((await self.client.post(NOTIFY_PATH, json=payload(), headers=headers)).status, 401)
        self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])

    async def test_revoke_during_render_prevents_delivery(self) -> None:
        await self.service.database.save_user(3001, {2101})
        token = await self.service.database.rotate_token(3001)
        await self.client.post(NOTIFY_PATH, json=payload(), headers={"Authorization": f"Bearer {token}"})

        async def render(message, **kwargs):
            await self.service.database.delete_user(3001)
            return message

        with patch.object(self.service, "_current_bot", return_value=self.bot), patch.object(
            self.service, "_build_message", side_effect=render
        ):
            self.assertEqual(await self.service.deliver_once(), 0)
        self.bot.send_group_message.assert_not_awaited()

    async def test_owner_authorizes_users_and_member_backend_is_limited(self) -> None:
        origin = {"Origin": plugin_config.web_admin_public_url}
        with patch("plugins.bot_core.web_admin.get_bots", return_value={}), patch(
            "plugins.bot_core.web_admin.permissions.effective_super_admin_ids", AsyncMock(return_value={2001})
        ):
            await self.login(2000)
            for user_id, groups in ((3001, [2101]), (3002, [2102])):
                result = await self.client.post("/api/codex-notify/users", json={
                    "action": "save", "user_id": user_id, "group_ids": groups,
                }, headers=origin)
                self.assertEqual(result.status, 200)
            await self.login(3001)
            state = await (await self.client.get("/api/state")).json()
            self.assertEqual(state["actor_role"], "member")
            self.assertTrue(state["capabilities"]["codex_notify"])
            self.assertFalse(state["capabilities"]["group_management"])
            self.assertEqual(state["groups"], [])
            self.assertEqual(state["plugins"], [])
            self.assertEqual(state["runtime_config"], "")
            response = await self.client.get("/api/codex-notify")
            settings = await response.json()
            self.assertEqual(settings["group_ids"], [2101])
            self.assertEqual(settings["users"], [])
            self.assertEqual(settings["available_group_ids"], [])
            for path in ("/api/control-state", "/api/qa", "/api/codex-notify/users"):
                denied = await self.client.get(path)
                self.assertEqual(denied.status, 403)
            forged = await self.client.post("/api/codex-notify/users", json={
                "action": "save", "user_id": 3002, "group_ids": [2101],
            }, headers=origin)
            self.assertEqual(forged.status, 403)
            no_origin = await self.client.post("/api/codex-notify/token", json={})
            self.assertEqual(no_origin.status, 403)
            token_response = await self.client.post("/api/codex-notify/token", json={}, headers=origin)
            token = (await token_response.json())["access_token"]
            self.assertEqual(await self.service.database.token_user(token), 3001)
            for filename in ("codex_notify.py", "pi_notify.ts"):
                download = await self.client.get(f"/api/codex-notify/files/{filename}")
                self.assertEqual(download.status, 200)
                self.assertIn("attachment", download.headers["Content-Disposition"])
            notify_token_on_admin = await self.client.get("/api/state", headers={"Authorization": f"Bearer {token}"}, cookies={web_admin.COOKIE_NAME: "invalid"})
            self.assertEqual(notify_token_on_admin.status, 401)
            await self.login(3001)
            await self.service.database.delete_user(3001)
            revoked = await self.client.get("/api/state")
            self.assertEqual(revoked.status, 403)

    async def test_owner_api_validates_targets_and_keeps_tokens_private(self) -> None:
        origin = {"Origin": plugin_config.web_admin_public_url}
        await self.login(2000)
        for values in (
            {"user_id": True, "group_ids": [2101]},
            {"user_id": -1, "group_ids": [2101]},
            {"user_id": 2**63, "group_ids": [2101]},
            {"user_id": 2000, "group_ids": [9999]},
            {"user_id": 3001, "group_ids": []},
            {"user_id": 3001, "group_ids": [2101, 2101]},
            {"user_id": 3001, "group_ids": [True]},
            {"user_id": 3001, "group_ids": [9999]},
        ):
            with self.subTest(values=values):
                result = await self.client.post("/api/codex-notify/users", json={"action": "save", **values}, headers=origin)
                self.assertEqual(result.status, 400)
        await self.service.database.save_user(3001, {2101})
        token = await self.service.database.rotate_token(3001)
        settings = await (await self.client.get("/api/codex-notify")).json()
        self.assertTrue(settings["users"][0]["has_token"])
        self.assertNotIn(token, json.dumps(settings))
        await self.service.database.save_user(2000, {2101})
        owner_token = await (await self.client.post("/api/codex-notify/token", json={}, headers=origin)).json()
        self.assertEqual(await self.service.database.token_user(owner_token["access_token"]), 2000)
        audit = web_admin.store.record_audit.await_args.kwargs
        self.assertEqual(audit["action"], "web_codex_token")
        self.assertEqual(audit["detail"], "user_id=2000")
        self.assertNotIn(owner_token["access_token"], str(audit))
        preview = await self.client.get("/api/codex-notify?preview_role=super_admin")
        self.assertEqual(preview.status, 403)
        with patch("plugins.bot_core.web_admin._session_access", return_value=web_admin.SessionAccess(None, "super_admin", {})):
            denied = await self.client.post("/api/codex-notify/users", json={"action": "revoke", "user_id": 3001}, headers=origin)
            self.assertEqual(denied.status, 403)

    async def test_authorized_qq_can_get_login_link_without_admin_role(self) -> None:
        ctx = SimpleNamespace(
            actor_id=3001, actor_role="member", bot_id=99,
            command=SimpleNamespace(is_management_entry=False, arguments="Bot与网站服务"),
            target_group_id=None, parameters={"private_chat": True},
        )
        with self.assertRaises(PermissionDenied):
            await handle_web_admin(None, None, ctx)
        with self.assertRaises(PermissionDenied):
            await handle_help(None, None, ctx)
        await self.service.database.save_user(3001, {2101})
        self.assertIn("管理后台", await handle_help(None, None, ctx))
        with patch("plugins.bot_core.web_admin.issue_access_url", return_value="https://example.com/#token=example"):
            result = await handle_web_admin(None, None, ctx)
        self.assertIn("#token=example", result)
        ctx.parameters = {}
        bot = SimpleNamespace(send_private_message=AsyncMock())
        await handle_web_admin(bot, None, ctx)
        bot.send_private_message.assert_awaited_once()
        self.assertEqual(bot.send_private_message.await_args.kwargs["user_id"], 3001)

    async def test_authentication_runs_before_payload_processing(self) -> None:
        for headers in (
            {},
            {"Authorization": "Bearer incorrect"},
            {"Authorization": "Bearer 字" * 32},
        ):
            response = await self.client.post(
                NOTIFY_PATH, data=b"not json", headers=headers
            )
            self.assertEqual(response.status, 401)
            self.assertEqual(await response.json(), {"error": "unauthorized"})
        self.assertEqual(
            await self.service.database.list_due(now=int(time.time()) + 1), []
        )

    async def test_invalid_payloads_and_content_type_are_rejected(self) -> None:
        for document in (
            [],
            {"type": "agent-turn-complete"},
            payload(**{"turn-id": False}),
            payload(**{"type": "approval-requested"}),
        ):
            with self.subTest(document=document):
                response = await self.submit(document)
                self.assertEqual(response.status, 400)
        malformed = await self.client.post(
            NOTIFY_PATH,
            data=b"\xff",
            headers={**HEADERS, "Content-Type": "application/json"},
        )
        self.assertEqual(malformed.status, 400)
        text = await self.client.post(NOTIFY_PATH, data="{}", headers=HEADERS)
        self.assertEqual(text.status, 415)
        large = await self.client.post(
            NOTIFY_PATH,
            data=b" " * (MAX_BODY_BYTES + 1),
            headers={**HEADERS, "Content-Type": "application/json"},
        )
        self.assertEqual(large.status, 413)

    async def test_notification_token_does_not_authorize_admin_api(self) -> None:
        for method, path in (("GET", "/api/state"), ("POST", "/api/groups")):
            response = await self.client.request(method, path, headers=HEADERS)
            self.assertEqual(response.status, 401)
        notification = await self.submit()
        self.assertEqual(notification.status, 202)
        self.assertEqual(notification.headers["X-Content-Type-Options"], "nosniff")

    async def test_admin_session_does_not_authorize_notifications(self) -> None:
        tokens = web_admin.AccessTokens(link_ttl=10, session_ttl=20)
        exchanged = tokens.exchange(tokens.issue(99, 2_000))
        assert exchanged is not None
        session_id, _ = exchanged
        with patch.object(web_admin, "access_tokens", tokens):
            response = await self.client.post(
                NOTIFY_PATH,
                json=payload(),
                headers={"Cookie": f"{web_admin.COOKIE_NAME}={session_id}"},
            )
        self.assertEqual(response.status, 401)
        self.assertEqual(await response.json(), {"error": "unauthorized"})

    async def test_larger_notifications_preserve_admin_body_limit(self) -> None:
        notification = await self.submit(
            payload(**{"last-assistant-message": "a" * 20_000})
        )
        self.assertEqual(notification.status, 202)
        origin = str(self.client.make_url("")).rstrip("/")
        with patch.object(plugin_config, "web_admin_public_url", origin):
            admin_request = await self.client.post(
                "/api/session",
                json={"token": "a" * 20_000},
                headers={"Origin": origin, **HEADERS},
            )
            below_limit = await self.client.post(
                "/api/session",
                json={"token": "a" * 10_000},
                headers={"Origin": origin, **HEADERS},
            )
        self.assertEqual(admin_request.status, 400)
        self.assertEqual(below_limit.status, 401)

    async def test_old_notification_path_is_not_exposed(self) -> None:
        response = await self.client.post("/notify", json=payload(), headers=HEADERS)
        self.assertEqual(response.status, 404)

    async def test_no_enabled_targets_rejects_without_consuming_event(self) -> None:
        self.enabled_groups.clear()
        self.assertEqual((await self.submit()).status, 409)
        self.enabled_groups.add(2_101)
        self.assertEqual((await self.submit()).status, 202)
        self.service.config.codex_notify_enabled = False
        self.assertEqual((await self.submit()).status, 503)

    async def test_concurrent_duplicates_are_only_queued_once(self) -> None:
        responses = await asyncio.gather(*(self.submit() for _ in range(6)))
        self.assertEqual(sorted(response.status for response in responses), [200] * 5 + [202])
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 2)
            self.assertEqual(await self.service.deliver_once(), 0)
        self.assertEqual(
            [call.kwargs["group_id"] for call in self.bot.send_group_message.await_args_list],
            [2_101, 2_102],
        )
        self.assertEqual((await self.submit()).status, 200)

    async def test_approvals_are_deduplicated_and_cancelled_when_the_turn_finishes(self) -> None:
        approval = payload(**{
            "type": "agent-approval-required", "request-id": "request-1", "tool-name": "Bash",
        })
        self.assertEqual((await self.submit(approval)).status, 202)
        self.assertEqual((await self.submit(approval)).status, 200)
        approval["request-id"] = "request-2"
        self.assertEqual((await self.submit(approval)).status, 202)
        due = await self.service.database.list_due(now=int(time.time()) + 1)
        self.assertEqual(len(due), 4)
        self.assertEqual((await self.submit()).status, 202)
        approval["request-id"] = "delayed-request"
        self.assertEqual((await self.submit(approval)).status, 200)
        due = await self.service.database.list_due(now=int(time.time()) + 1)
        self.assertEqual(len(due), 2)
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 2)

    async def test_manual_stop_silently_cancels_queued_and_delayed_approvals(self) -> None:
        approval = payload(**{
            "type": "agent-approval-required", "request-id": "request-1", "tool-name": "Bash",
        })
        self.assertEqual((await self.submit(approval)).status, 202)
        cancelled = payload(**{"type": "agent-turn-cancelled", "last-assistant-message": None})
        self.assertEqual((await self.submit(cancelled)).status, 202)
        self.assertEqual((await self.submit(cancelled)).status, 200)
        approval["request-id"] = "late-request"
        self.assertEqual((await self.submit(approval)).status, 200)
        self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 0)
        self.bot.send_group_message.assert_not_awaited()

    async def test_approval_cancellation_is_scoped_to_user_source_and_turn(self) -> None:
        database = self.service.database
        for user_id in (3001, 3002):
            for source in ("codex", "pi"):
                for turn in ("turn-1", "turn-2"):
                    notification = Notification.model_validate(payload(source=source, **{
                        "type": "agent-approval-required", "request-id": "request-1",
                        "tool-name": "Bash", "turn-id": turn,
                    }))
                    self.assertTrue(await database.enqueue(notification, "approval", {2101}, user_id=user_id, now=1))
        notification = Notification.model_validate(payload())
        self.assertTrue(await database.enqueue(notification, "complete", {2101}, user_id=3001, now=2))
        due = await database.list_due(now=3)
        self.assertEqual(len(due), 8)
        self.assertEqual(sum(row.message == "approval" for row in due), 7)
        self.assertEqual(sum(row.user_id == 3002 for row in due), 4)

    async def test_approval_cancelled_during_message_build_is_not_sent(self) -> None:
        self.assertEqual((await self.submit(payload(**{
            "type": "agent-approval-required", "request-id": "request-1", "tool-name": "Bash",
        }))).status, 202)

        async def build(message, **kwargs):
            response = await self.submit(payload(**{"type": "agent-turn-cancelled"}))
            self.assertEqual(response.status, 202)
            return message

        with (
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch.object(self.service, "_build_message", side_effect=build),
        ):
            self.assertEqual(await self.service.deliver_once(), 0)
        self.bot.send_group_message.assert_not_awaited()

    async def test_direct_http_errors_are_redacted_before_persistence(self) -> None:
        response = await self.submit(payload(**{
            "type": "agent-turn-failed", "last-assistant-message": None,
            "error-message": "HTTP 401 HTTPS://user:secret@example.com/api?key=secret Bearer secret",
        }))
        self.assertEqual(response.status, 202)
        rows = await self.service.database.list_due(now=int(time.time()) + 1)
        self.assertTrue(all("secret" not in row.message for row in rows))
        self.assertTrue(all("HTTP 401" in row.message for row in rows))

    async def test_failure_and_interruption_are_persisted_delivered_and_deduplicated(self) -> None:
        for event_type in ("agent-turn-failed", "agent-turn-interrupted"):
            document = payload(**{
                "type": event_type, "turn-id": event_type,
                "error-message": "服务暂时不可用", "last-assistant-message": None,
            })
            self.assertEqual((await self.submit(document)).status, 202)
            self.assertEqual((await self.submit(document)).status, 200)
            # A conflicting completion for the same turn must not create another message.
            self.assertEqual((await self.submit(payload(**{"turn-id": event_type}))).status, 200)
        restarted = CodexNotificationService(self.config)
        await restarted.database.initialize()
        with patch.object(restarted, "_current_bot", return_value=self.bot):
            self.assertEqual(await restarted.deliver_once(), 4)
            self.assertEqual(await restarted.deliver_once(), 0)
        messages = [call.kwargs["message"] for call in self.bot.send_group_message.await_args_list]
        self.assertTrue(all([segment.type for segment in message] == ["text"] for message in messages))
        self.assertTrue(all("服务暂时不可用" in message.extract_plain_text() for message in messages))

    async def test_pi_and_existing_codex_events_have_separate_persistent_deduplication(self) -> None:
        self.assertEqual((await self.submit()).status, 202)
        # Even a Codex ID resembling the Pi namespace remains a separate key.
        self.assertEqual((await self.submit(payload(**{"thread-id": "pi:thread-1"}))).status, 202)
        document = payload(source="pi", **{"thread-name": "Pi 会话"})
        self.assertEqual((await self.submit(document)).status, 202)
        self.assertEqual((await self.submit(document)).status, 200)
        restored = CodexNotificationService(self.config)
        await restored.database.initialize()
        pending = await restored.database.list_due(now=int(time.time()) + 1)
        self.assertEqual(len(pending), 6)
        with patch.object(restored, "_current_bot", return_value=self.bot):
            self.assertEqual(await restored.deliver_once(), 6)
        self.assertEqual(await restored.database.list_due(now=int(time.time()) + 60), [])
        self.assertEqual((await self.submit(document)).status, 200)
        self.assertEqual((await self.submit()).status, 200)

    async def test_markdown_reply_is_sent_as_png_with_key_information(self) -> None:
        reply = "# 修改结果\n\n**已完成**\n\n| 检查 | 结果 |\n| --- | --- |\n| 测试 | 通过 |"
        self.assertEqual(
            (await self.submit(payload(**{
                "last-assistant-message": reply, "thread-name": "修复通知显示"
            }))).status, 202
        )
        with (
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch.object(
                self.service, "_build_message", wraps=self.service._build_message
            ) as build,
            patch(
                "plugins.bot_core.messages.render_markdown_to_pngs",
                wraps=render_markdown_to_pngs,
            ) as render,
        ):
            self.assertEqual(await self.service.deliver_once(), 2)
        build.assert_awaited_once()
        self.assertFalse(render.call_args.args[1].parent.exists())
        message = self.bot.send_group_message.await_args.kwargs["message"]
        self.assertNotIn("thread-1", message.extract_plain_text())
        self.assertNotIn("turn-1", message.extract_plain_text())
        self.assertNotIn(reply, message.extract_plain_text())
        self.assertEqual([segment.type for segment in message], ["text", "image"])
        uri = message[1].data["uri"]
        self.assertTrue(uri.startswith("base64://"))
        self.assertEqual(message.to_elements()[1]["data"]["uri"], uri)
        with Image.open(io.BytesIO(base64.b64decode(uri.removeprefix("base64://")))) as image:
            self.assertEqual(image.format, "PNG")
            self.assertGreater(image.height, 100)

    async def test_full_detail_is_persisted_and_delivered_with_both_ids(self) -> None:
        self.service.config.codex_notify_detail = "full"
        await self.submit(payload(**{
            "thread-name": "修复通知显示", "last-assistant-message": None
        }))
        restored = CodexNotificationService(self.config)
        await restored.database.initialize()
        with patch.object(restored, "_current_bot", return_value=self.bot):
            self.assertEqual(await restored.deliver_once(), 2)

    async def test_long_reply_survives_restart_and_sends_all_png_pages(self) -> None:
        reply = "\n\n".join(f"## 第 {index} 节\n" + "内容" * 60 for index in range(24))
        self.service.config.codex_notify_max_message_chars = 500
        self.assertEqual(
            (await self.submit(payload(**{"last-assistant-message": reply}))).status, 202
        )
        restored = CodexNotificationService(self.config)
        await restored.database.initialize()
        pending = await restored.database.list_due(now=int(time.time()) + 1)
        self.assertEqual(pending[0].message.split("\n\n", 1)[1], reply)
        with patch.object(restored, "_current_bot", return_value=self.bot):
            self.assertEqual(await restored.deliver_once(), 2)
        message = self.bot.send_group_message.await_args.kwargs["message"]
        self.assertLessEqual(len(message.extract_plain_text()), 500)
        self.assertGreater(len(message["image"]), 1)
        for segment in message["image"]:
            with Image.open(io.BytesIO(base64.b64decode(segment.data["uri"][9:]))) as image:
                self.assertLessEqual(image.height, 4096)

    async def test_empty_reply_is_sent_as_text_without_rendering(self) -> None:
        await self.submit(payload(**{"last-assistant-message": None}))
        with (
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch("plugins.bot_core.messages.render_markdown_to_pngs") as render,
        ):
            self.assertEqual(await self.service.deliver_once(), 2)
        render.assert_not_called()
        message = self.bot.send_group_message.await_args.kwargs["message"]
        self.assertEqual([segment.type for segment in message], ["text"])

    async def test_personal_display_modes_use_length_limits_and_survive_restart(self) -> None:
        self.config.codex_notify_max_message_chars = 500
        await self.service.database.save_user(3001, {2101, 2102})
        token = await self.service.database.rotate_token(3001)
        headers = {"Authorization": f"Bearer {token}"}
        for mode in ("text", "image", "auto"):
            await self.service.database.save_preferences(3001, NotificationPreferences(
                message_mode=mode, mention_events=["agent-turn-complete"],
            ))
            for size in (499, 500):
                document = payload(source="pi" if mode == "auto" else "codex", **{"turn-id": f"{mode}-{size}"})
                header = format_notification(Notification.model_validate(document), 500).split("\n\n", 1)[0]
                document["last-assistant-message"] = "字" * (size - len(header) - 2)
                self.assertEqual((await self.client.post(NOTIFY_PATH, json=document, headers=headers)).status, 202)
        await self.service.database.save_preferences(3001, NotificationPreferences())
        restored = CodexNotificationService(self.config)
        rows = await restored.database.list_due(now=int(time.time()) + 1)
        self.assertEqual(len(rows), 12)
        self.assertEqual({row.message_mode for row in rows}, {"text", "image", "auto"})
        with (
            patch.object(restored, "_current_bot", return_value=self.bot),
            patch("plugins.bot_core.messages.render_markdown_to_pngs", wraps=render_markdown_to_pngs) as render,
        ):
            self.assertEqual(await restored.deliver_once(), 12)
        self.assertEqual(render.call_count, 3)
        for row, call in zip(rows, self.bot.send_group_message.await_args_list):
            message = call.kwargs["message"]
            self.assertEqual([segment.data["user_id"] for segment in message["mention"]], [3001])
            uses_image = row.message_mode == "image" or row.turn_id == "auto-500"
            self.assertEqual(bool(message["image"]), uses_image)
            text = message.extract_plain_text()
            self.assertLessEqual(len(text), 500)
            if not uses_image:
                self.assertEqual(len(text), 500)

    async def test_image_failure_fallback_still_retries_failed_qq_sends(self) -> None:
        await self.submit()
        self.bot.send_group_message.side_effect = [TimeoutError(), None, None]
        now = int(time.time()) + 1
        with (
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch("plugins.bot_core.messages.render_markdown_to_pngs", side_effect=OSError),
        ):
            self.assertEqual(await self.service.deliver_once(now=now), 1)
            self.assertEqual(await self.service.deliver_once(now=now + 4), 0)
            self.assertEqual(await self.service.deliver_once(now=now + 5), 1)
        self.assertEqual([call.kwargs["group_id"] for call in self.bot.send_group_message.await_args_list], [2101, 2102, 2101])
        self.assertTrue(all(not call.kwargs["message"]["image"] for call in self.bot.send_group_message.await_args_list))

    async def test_render_failure_delivers_bounded_text_and_settles_queue(self) -> None:
        self.config.codex_notify_max_message_chars = 500
        await self.submit(payload(**{"last-assistant-message": "# 修改结果\n\n" + "结果" * 2000}))
        now = int(time.time()) + 1
        with (
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch("plugins.bot_core.messages.render_markdown_to_pngs", side_effect=OSError) as render,
        ):
            self.assertEqual(await self.service.deliver_once(now=now), 2)
            self.assertEqual(await self.service.deliver_once(now=now + 5), 0)
        render.assert_called_once()
        for call in self.bot.send_group_message.await_args_list:
            message = call.kwargs["message"]
            self.assertEqual([segment.type for segment in message], ["text"])
            text = message.extract_plain_text()
            self.assertEqual(len(text), 500)
            self.assertIn("# 修改结果", text)
        self.assertEqual(await self.service.database.list_due(now=now + 5), [])

    async def test_client_cannot_override_group_scope_or_forward_user_input(self) -> None:
        response = await self.submit(
            payload(
                group_id=9_999,
                group_ids=[9_999],
                **{"input-messages": ["private prompt"]},
            )
        )
        self.assertEqual(response.status, 202)
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            await self.service.deliver_once()
        for call in self.bot.send_group_message.await_args_list:
            self.assertIn(call.kwargs["group_id"], {2_101, 2_102})
            self.assertNotIn("private prompt", call.kwargs["message"])

    async def test_offline_queue_survives_reopening_database(self) -> None:
        self.assertEqual((await self.submit()).status, 202)
        with patch.object(self.service, "_current_bot", return_value=None):
            self.assertEqual(await self.service.deliver_once(), 0)
        restored = CodexNotificationService(self.config)
        await restored.database.initialize()
        with patch.object(restored, "_current_bot", return_value=self.bot):
            self.assertEqual(await restored.deliver_once(), 2)
        reopened = NotificationDatabase(self.config.codex_notify_database_path)
        self.assertEqual(
            await reopened.list_due(now=int(time.time()) + 1), []
        )
        self.assertEqual((await self.submit()).status, 200)

    async def test_partial_failure_retries_only_failed_group_after_backoff(self) -> None:
        self.assertEqual((await self.submit()).status, 202)
        failures = {2_102}

        async def send(*, group_id, message):
            if group_id in failures:
                failures.remove(group_id)
                raise TimeoutError("private error detail")

        self.bot.send_group_message.side_effect = send
        now = int(time.time()) + 1
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(now=now), 1)
            self.assertEqual(await self.service.deliver_once(now=now + 4), 0)
            self.assertEqual(await self.service.deliver_once(now=now + 5), 1)
        self.assertEqual(
            [call.kwargs["group_id"] for call in self.bot.send_group_message.await_args_list],
            [2_101, 2_102, 2_102],
        )

    async def test_disabling_group_cancels_pending_delivery(self) -> None:
        await self.submit()
        self.enabled_groups.remove(2_102)
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 1)
            self.enabled_groups.add(2_102)
            self.assertEqual(await self.service.deliver_once(), 0)
        self.assertEqual((await self.submit()).status, 200)
        self.bot.send_group_message.assert_awaited_once()

    async def test_group_scope_is_rechecked_between_sends(self) -> None:
        await self.submit()

        async def send(**_kwargs):
            self.enabled_groups.clear()

        self.bot.send_group_message.side_effect = send
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 1)
        self.bot.send_group_message.assert_awaited_once()

    async def test_group_disabled_during_render_is_not_sent(self) -> None:
        await self.submit()
        build_message = self.service._build_message

        async def build(stored_message, **kwargs):
            message = await build_message(stored_message, **kwargs)
            self.enabled_groups.clear()
            return message

        with (
            patch.object(self.service, "_current_bot", return_value=self.bot),
            patch.object(self.service, "_build_message", side_effect=build),
        ):
            self.assertEqual(await self.service.deliver_once(), 0)
        self.bot.send_group_message.assert_not_awaited()
        self.enabled_groups.update({2_101, 2_102})
        self.assertEqual(await self.service.database.list_due(now=int(time.time()) + 1), [])

    async def test_explicit_management_group_works_without_managed_group_switch(self) -> None:
        self.service.config.codex_notify_group_ids = {1_000}
        self.enabled_groups.clear()
        self.assertEqual((await self.submit()).status, 202)
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 1)
        self.bot.send_group_message.assert_awaited_once()
        call = self.bot.send_group_message.await_args
        self.assertEqual(call.kwargs["group_id"], 1_000)
        self.assertEqual(len(call.kwargs["message"]["image"]), 1)

    async def test_queue_full_rolls_back_event_so_it_can_be_retried(self) -> None:
        with patch("plugins.codex_notify.database.MAX_PENDING_DELIVERIES", 1):
            self.assertEqual((await self.submit()).status, 503)
        self.assertEqual((await self.submit()).status, 202)
        self.assertEqual((await self.submit()).status, 200)

    async def test_storage_failure_returns_retryable_status(self) -> None:
        import sqlite3

        with patch.object(
            self.service.database,
            "enqueue",
            AsyncMock(side_effect=sqlite3.OperationalError("private details")),
        ):
            response = await self.submit()
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"error": "storage_unavailable"})

    async def test_sender_and_http_service_end_to_end(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "CODEX_NOTIFY_URL": str(self.client.make_url(NOTIFY_PATH)),
                    "CODEX_NOTIFY_TOKEN": TOKEN,
                },
            ),
            patch.object(forwarder, "read_thread_name", return_value="修复通知显示"),
        ):
            result = await asyncio.to_thread(
                forwarder.main, [json.dumps(payload(), ensure_ascii=False)]
            )
            duplicate = await asyncio.to_thread(
                forwarder.main, [json.dumps(payload(), ensure_ascii=False)]
            )
        self.assertEqual(result, 0)
        self.assertEqual(duplicate, 0)
        with patch.object(self.service, "_current_bot", return_value=self.bot):
            self.assertEqual(await self.service.deliver_once(), 2)
        text = self.bot.send_group_message.await_args.kwargs["message"].extract_plain_text()
        self.assertNotIn("thread-1", text)
        self.assertNotIn("turn-1", text)

    async def test_sender_does_not_follow_redirects_or_forward_credentials(self) -> None:
        destination = AsyncMock()

        async def redirect(_request):
            raise web.HTTPTemporaryRedirect(location="/destination")

        async def receive_destination(request):
            await destination(request.headers.get("Authorization"))
            return web.json_response({"status": "accepted"}, status=202)

        app = web.Application()
        app.router.add_post("/redirect", redirect)
        app.router.add_post("/destination", receive_destination)
        async with TestClient(TestServer(app)) as client:
            with self.assertRaises(forwarder.NotificationError):
                await asyncio.to_thread(
                    forwarder.send_notification,
                    payload(),
                    str(client.make_url("/redirect")),
                    TOKEN,
                    5,
                )
        destination.assert_not_awaited()


class NotificationLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_write_finishes_before_releasing_database_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = NotificationDatabase(Path(directory) / "notify.sqlite3")
            await database.initialize()
            started, finish = threading.Event(), threading.Event()

            def write(connection):
                started.set()
                if not finish.wait(timeout=5):
                    raise TimeoutError("test writer was not released")
                connection.execute(
                    "INSERT INTO notification_users (user_id, group_ids) VALUES (3001, '[2101]')"
                )

            task = asyncio.create_task(database._run(write))
            await asyncio.to_thread(started.wait, 5)
            task.cancel()
            try:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertTrue(database._write_lock.locked())
            finally:
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(await database.user_groups(3001), {2101})

    async def test_old_database_migrates_and_preserves_existing_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notify.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                connection.executescript("""
                    CREATE TABLE notifications (
                        thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                        message TEXT NOT NULL, received_at INTEGER NOT NULL,
                        PRIMARY KEY(thread_id, turn_id)
                    );
                    INSERT INTO notifications VALUES ('thread-1', 'turn-1', 'old reply', 0);
                    CREATE TABLE notification_users (
                        user_id INTEGER PRIMARY KEY, group_ids TEXT NOT NULL, token_hash TEXT UNIQUE
                    );
                    INSERT INTO notification_users VALUES (3001, '[2101]', 'old-hash');
                """)
            database = NotificationDatabase(path)
            await database.initialize()
            self.assertEqual(await database.user_preferences(3001), NotificationPreferences())
            self.assertEqual(await database.user_groups(3001), {2101})
            self.assertTrue((await database.list_users())[0]["has_token"])
            self.assertFalse(await database.enqueue(
                Notification.model_validate(payload()), "new reply", {2101}, now=1,
            ))
            self.assertTrue(await database.enqueue(
                Notification.model_validate(payload()), "personal reply", {2101}, now=1, user_id=3001,
            ))
            rows = await database.list_due(now=1)
            self.assertEqual([(row.user_id, row.message) for row in rows], [(3001, "personal reply")])
            self.assertEqual(rows[0].message_mode, "image")
            await database.initialize()

    async def test_disabled_service_creates_no_database_or_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notify.sqlite3"
            service = CodexNotificationService(Config(codex_notify_database_path=path))
            await service.start()
            await service.stop()
            self.assertFalse(path.exists())
            self.assertIsNone(service._worker)

    async def test_worker_starts_once_without_a_separate_listener(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = enabled_config(
                codex_notify_database_path=Path(directory) / "notify.sqlite3"
            )
            service = CodexNotificationService(config)
            with (
                patch.object(service, "_current_bot", return_value=None),
                patch("plugins.codex_notify.service.web.TCPSite") as site,
                patch(
                    "plugins.codex_notify.service.plugin_settings.is_enabled",
                    return_value=True,
                ),
            ):
                try:
                    await service.start()
                    worker = service._worker
                    await service.start()
                    self.assertIs(service._worker, worker)
                    await service.sync_group_settings()
                finally:
                    await service.stop()
                assert worker is not None
                self.assertTrue(worker.done())
                self.assertIsNone(service._worker)
                site.assert_not_called()

    async def test_shared_listener_and_worker_are_closed_together(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = enabled_config(
                codex_notify_database_path=Path(directory) / "notify.sqlite3"
            )
            service = CodexNotificationService(config)
            with (
                patch("plugins.codex_notify.notification_config", config),
                patch("plugins.codex_notify.notification_service", service),
                patch("plugins.codex_notify.store.initialize", AsyncMock()),
                patch("plugins.codex_notify.plugin_settings.load", AsyncMock()),
                patch.object(service, "_current_bot", return_value=None),
                patch.object(plugin_config, "web_admin_public_url", "https://admin.example.com"),
                patch.object(plugin_config, "web_admin_port", 0),
                patch.object(plugin_config, "web_admin_host", "127.0.0.1"),
                patch(
                    "plugins.bot_core.web_admin.web.TCPSite", wraps=web.TCPSite
                ) as site,
                patch(
                    "plugins.codex_notify.service.plugin_settings.is_enabled",
                    return_value=True,
                ),
            ):
                try:
                    await web_admin.start_web_admin()
                    runner = web_admin.runner
                    worker = service._worker
                    assert runner is not None
                    self.assertEqual(site.call_count, 1)
                    address = runner.addresses[0]
                    async with ClientSession() as client:
                        response = await client.post(
                            f"http://127.0.0.1:{address[1]}{NOTIFY_PATH}",
                            json=payload(),
                            headers=HEADERS,
                        )
                        self.assertEqual(response.status, 202)
                        await response.read()
                finally:
                    await web_admin.stop_web_admin()
                assert worker is not None
                self.assertTrue(worker.done())
                self.assertIsNone(service._worker)
                self.assertIsNone(web_admin.runner)

    async def test_shared_listener_failure_cleans_up_notification_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = CodexNotificationService(
                enabled_config(
                    codex_notify_database_path=Path(directory) / "notify.sqlite3"
                )
            )
            with (
                patch("plugins.codex_notify.notification_config", service.config),
                patch("plugins.codex_notify.notification_service", service),
                patch("plugins.codex_notify.store.initialize", AsyncMock()),
                patch("plugins.codex_notify.plugin_settings.load", AsyncMock()),
                patch.object(plugin_config, "web_admin_public_url", "https://admin.example.com"),
                patch(
                    "plugins.bot_core.web_admin.web.TCPSite.start",
                    AsyncMock(side_effect=OSError("port busy")),
                ),
                patch.object(service, "stop", wraps=service.stop) as stop,
            ):
                with self.assertRaises(OSError):
                    await web_admin.start_web_admin()
                stop.assert_awaited_once()
            self.assertIsNone(web_admin.runner)
            self.assertIsNone(service._worker)

    async def test_enabled_notifications_require_web_admin(self) -> None:
        with (
            patch("plugins.codex_notify.notification_config", enabled_config()),
            patch.object(plugin_config, "web_admin_public_url", ""),
            patch("plugins.bot_core.web_admin.web.TCPSite") as site,
        ):
            with self.assertRaises(ValueError):
                await web_admin.start_web_admin()
        site.assert_not_called()
        self.assertIsNone(web_admin.runner)

    async def test_plugin_lifecycle_initializes_scope_and_stops_service(self) -> None:
        with (
            patch("plugins.codex_notify.notification_config", enabled_config()),
            patch("plugins.codex_notify.store.initialize", AsyncMock()) as initialize,
            patch("plugins.codex_notify.plugin_settings.load", AsyncMock()) as load,
            patch("plugins.codex_notify.notification_service.start", AsyncMock()) as start,
            patch("plugins.codex_notify.notification_service.stop", AsyncMock()) as stop,
        ):
            await start_codex_notify()
            await stop_codex_notify()
        initialize.assert_awaited_once()
        load.assert_awaited_once()
        start.assert_awaited_once()
        stop.assert_awaited_once()


class ForwarderTests(unittest.TestCase):
    def test_approval_hook_does_not_forward_tool_arguments_or_make_a_decision(self) -> None:
        event = {
            "hook_event_name": "PermissionRequest", "session_id": "thread-1",
            "turn_id": "turn-1", "cwd": "/tmp/project", "tool_name": "Bash",
            "tool_input": {"command": "private command", "description": "private reason"},
        }
        documents = []
        for tool_input in (event["tool_input"], dict(reversed(list(event["tool_input"].items()))), {"command": "different private command"}):
            event["tool_input"] = tool_input
            with (
                patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps(event))),
                patch.object(forwarder.sys, "stdout", io.StringIO()) as output,
                patch.object(forwarder, "load_settings", return_value=(REMOTE_NOTIFY_URL, TOKEN, 10)),
                patch.object(forwarder, "read_thread_name", return_value="通知测试"),
                patch.object(forwarder, "send_notification") as send,
            ):
                self.assertEqual(forwarder.main(["--hook"]), 0)
            self.assertEqual(output.getvalue(), "")
            document = send.call_args.args[0]
            self.assertEqual(document["type"], "agent-approval-required")
            self.assertEqual(document["turn-id"], "turn-1")
            self.assertEqual(document["tool-name"], "Bash")
            self.assertNotIn("private", json.dumps(document))
            documents.append(document)
        self.assertEqual(documents[0]["request-id"], documents[1]["request-id"])
        self.assertNotEqual(documents[0]["request-id"], documents[2]["request-id"])

    def test_new_fields_validate_at_the_forwarder_boundary(self) -> None:
        for value in (True, -1, 1.5, "1", 2**63):
            with self.subTest(duration=value), self.assertRaises(forwarder.NotificationError):
                forwarder.normalize_notification(payload(**{"duration-ms": value}))
        for fields in ({}, {"request-id": " "}, {"request-id": "request-1", "tool-name": 123}):
            with self.subTest(fields=fields), self.assertRaises(forwarder.NotificationError):
                forwarder.normalize_notification(payload(**{"type": "agent-approval-required", **fields}))

    def test_turn_watcher_uses_only_current_terminal_outcome(self) -> None:
        for kind, extra, expected_type in (
            ("task_complete", {}, "agent-turn-complete"),
            ("turn_complete", {}, "agent-turn-complete"),
            ("task_complete", {"error": {"message": "服务繁忙"}}, "agent-turn-failed"),
            ("turn_aborted", {"reason": "budget_limited"}, "agent-turn-interrupted"),
            ("turn_aborted", {"reason": "future_system_reason", "error": {"message": "连接失败"}}, "agent-turn-interrupted"),
            ("turn_aborted", {"reason": "interrupted"}, "agent-turn-cancelled"),
            ("turn_aborted", {"reason": "replaced"}, "agent-turn-cancelled"),
            ("turn_aborted", {"reason": "review_ended"}, "agent-turn-cancelled"),
        ):
            with self.subTest(kind=kind, extra=extra), tempfile.TemporaryDirectory() as directory:
                transcript = Path(directory) / "rollout.jsonl"
                prefix = [
                    [], {"type": "event_msg", "payload": []},
                    {"type": "response_item", "payload": {"text": "private prompt"}},
                    {"type": "event_msg", "payload": {"type": "stream_error", "turn_id": "turn-1", "message": "retrying"}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "old-turn", "error": {"message": "old failure"}}},
                    {"type": "event_msg", "payload": {
                        "type": kind, "turn_id": "turn-1", "last_agent_message": "已有回复", **extra,
                    }},
                ]
                transcript.write_text("invalid json\n" + "".join(json.dumps(row) + "\n" for row in prefix), encoding="utf-8")
                event = {
                    "hook_event_name": "UserPromptSubmit", "session_id": "thread-1",
                    "turn_id": "turn-1", "cwd": "/tmp/project",
                    "transcript_path": str(transcript), "prompt": "private prompt",
                }
                with (
                    patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps(event))),
                    patch.object(forwarder, "load_settings", return_value=(REMOTE_NOTIFY_URL, TOKEN, 10)),
                    patch.object(forwarder, "read_thread_name", return_value="修复通知"),
                    patch.object(forwarder, "send_notification") as send,
                ):
                    self.assertEqual(forwarder.main(["--hook"]), 0)
                if expected_type is None:
                    send.assert_not_called()
                else:
                    document = send.call_args.args[0]
                    self.assertEqual(document["type"], expected_type)
                    self.assertEqual(document["thread-name"], "修复通知")
                    self.assertEqual(document["last-assistant-message"], "已有回复")
                    self.assertEqual(document.get("error-message"), extra.get("error", {}).get("message"))
                    self.assertNotIn("private prompt", json.dumps(document))
                    self.assertNotIn("old failure", json.dumps(document))

    def test_turn_watcher_waits_for_complete_json_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            row = json.dumps({"type": "event_msg", "payload": {
                "type": "task_complete", "turn_id": "turn-1", "error": {"message": "繁忙"},
            }}, ensure_ascii=False).encode()
            split = row.index("繁".encode()) + 1
            transcript.write_bytes(row[:split])

            def append_remainder(_seconds):
                with transcript.open("ab") as stream:
                    stream.write(row[split:] + b"\n")

            with patch.object(forwarder.time, "sleep", side_effect=append_remainder) as sleep:
                document = forwarder.watch_turn({
                    "session_id": "thread-1", "turn_id": "turn-1", "transcript_path": str(transcript),
                })
            sleep.assert_called_once()
            self.assertEqual(document["error-message"], "繁忙")

    def test_turn_watcher_handles_creation_race_and_passes_recorded_duration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"

            def create_transcript(_seconds):
                transcript.write_text(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_complete", "turn_id": "turn-1", "duration_ms": 61000,
                }}) + "\n")

            with patch.object(forwarder.time, "sleep", side_effect=create_transcript) as sleep:
                document = forwarder.watch_turn({
                    "session_id": "thread-1", "turn_id": "turn-1", "transcript_path": str(transcript),
                })
            sleep.assert_called_once()
            self.assertEqual(document["duration-ms"], 61000)

    def test_turn_watcher_recovers_from_truncation_and_has_a_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            transcript.write_text(json.dumps({"type": "event_msg", "payload": {"padding": "x" * 1000}}) + "\n")

            def replace_transcript(_seconds):
                transcript.write_text(json.dumps({"type": "event_msg", "payload": {
                    "type": "task_complete", "turn_id": "turn-1",
                }}) + "\n")

            event = {"session_id": "thread-1", "turn_id": "turn-1", "transcript_path": str(transcript)}
            with patch.object(forwarder.time, "sleep", side_effect=replace_transcript):
                self.assertEqual(forwarder.watch_turn(event)["type"], "agent-turn-complete")
            transcript.write_text("")
            with patch.object(forwarder.time, "monotonic", side_effect=[0, 86400]), self.assertRaises(forwarder.NotificationError):
                forwarder.watch_turn(event)

    def test_turn_watcher_rejects_missing_or_unreadable_transcripts(self) -> None:
        for path in (None, 123, "", "relative.jsonl", "/nonexistent/qqbot-rollout.jsonl"):
            with (
                self.subTest(path=path),
                patch.object(forwarder.time, "sleep"),
                self.assertRaises(forwarder.NotificationError),
            ):
                forwarder.watch_turn({
                    "session_id": "thread-1", "turn_id": "turn-1", "transcript_path": path,
                })

    def test_failure_details_are_bounded_and_validated(self) -> None:
        document = forwarder.normalize_notification(payload(**{
            "type": "agent-turn-failed", "error-message": "错" * 5000,
        }))
        self.assertEqual(document["error-message"], "错" * 4000)
        document = forwarder.normalize_notification(payload(**{
            "type": "agent-turn-failed",
            "error-message": "HTTP 401 https://user:secret@example.com/api?token=secret Bearer secret",
        }))
        self.assertNotIn("secret", document["error-message"])
        self.assertIn("HTTP 401", document["error-message"])
        for value in (None, 123, []):
            with self.subTest(value=value), self.assertRaises(forwarder.NotificationError):
                forwarder.normalize_notification(payload(**{"error-message": value}))

    def test_pi_stdin_preserves_source_and_name_without_reading_codex_metadata(self) -> None:
        document = payload(source="pi", **{"thread-name": "Pi 会话"})
        with (
            patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps(document))),
            patch.object(forwarder, "load_settings", return_value=(REMOTE_NOTIFY_URL, TOKEN, 10)),
            patch.object(forwarder, "read_thread_name") as read,
            patch.object(forwarder, "send_notification") as send,
        ):
            self.assertEqual(forwarder.main(["--stdin"]), 0)
        read.assert_not_called()
        send.assert_called_once_with(document, REMOTE_NOTIFY_URL, TOKEN, 10)
        with (
            patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps(payload(source="pi")))),
            patch.object(forwarder, "load_settings", return_value=(REMOTE_NOTIFY_URL, TOKEN, 10)),
            patch.object(forwarder, "read_thread_name") as read,
            patch.object(forwarder, "send_notification"),
        ):
            self.assertEqual(forwarder.main(["--stdin"]), 0)
        read.assert_not_called()
        for value in (None, "unknown", []):
            with self.subTest(value=value), self.assertRaises(forwarder.NotificationError):
                forwarder.normalize_notification(payload(source=value))

    def test_invalid_stdin_fails_without_exposing_input(self) -> None:
        for value in ("private malformed input", "[]", json.dumps(payload(source="private source"))):
            with (
                self.subTest(value=value),
                patch.object(forwarder.sys, "stdin", io.StringIO(value)),
                patch.object(forwarder, "send_notification") as send,
                redirect_stderr(io.StringIO()) as output,
            ):
                self.assertEqual(forwarder.main(["--stdin"]), 1)
            send.assert_not_called()
            self.assertNotIn("private", output.getvalue())

    def test_database_name_lookup_uses_current_sqlite_home_and_read_only_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            codex_home = Path(directory) / "codex"
            sqlite_home = Path(directory) / "sqlite"
            codex_home.mkdir()
            sqlite_home.mkdir()
            for path, name in (
                (codex_home / "state_5.sqlite", "旧数据库标题"),
                (sqlite_home / "state_9.sqlite", "旧版本标题"),
                (sqlite_home / "state_10.sqlite", "自定义会话名"),
            ):
                with sqlite3.connect(path) as connection:
                    connection.execute("CREATE TABLE threads (id TEXT, title TEXT, name TEXT)")
                    connection.execute(
                        "INSERT INTO threads VALUES (?, ?, ?)",
                        ("thread-1", "原始标题", name),
                    )
            original = (sqlite_home / "state_10.sqlite").read_bytes()
            with (
                patch.dict(os.environ, {
                    "CODEX_HOME": str(codex_home), "CODEX_SQLITE_HOME": str(sqlite_home)
                }, clear=True),
                patch.object(forwarder.sqlite3, "connect", wraps=sqlite3.connect) as connect,
            ):
                self.assertEqual(forwarder.read_thread_name("thread-1"), "自定义会话名")
                self.assertEqual(forwarder.read_thread_name("' OR 1=1 --"), "")
            self.assertTrue(all("?mode=ro" in call.args[0] for call in connect.call_args_list))
            self.assertEqual((sqlite_home / "state_10.sqlite").read_bytes(), original)

    def test_title_lookup_supports_old_database_schema_and_bounds_names(self) -> None:
        for has_name, name in ((False, None), (True, None), (True, ""), (True, "   ")):
            with self.subTest(has_name=has_name, name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "state_5.sqlite"
                with sqlite3.connect(path) as connection:
                    if has_name:
                        connection.execute("CREATE TABLE threads (id TEXT, title TEXT, name TEXT)")
                        connection.execute(
                            "INSERT INTO threads VALUES (?, ?, ?)",
                            ("thread-1", "\n" + "字" * 300, name),
                        )
                    else:
                        connection.execute("CREATE TABLE threads (id TEXT, title TEXT)")
                        connection.execute(
                            "INSERT INTO threads VALUES (?, ?)",
                            ("thread-1", "\n" + "字" * 300),
                        )
                with patch.dict(os.environ, {"CODEX_HOME": directory}, clear=True):
                    self.assertEqual(forwarder.read_thread_name("thread-1"), "字" * 256)

    def test_index_fallback_uses_last_matching_name_and_tolerates_bad_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "state_5.sqlite").write_bytes(b"invalid database")
            index = home / "session_index.jsonl"
            index.write_text("\n".join((
                "invalid json", "[]",
                json.dumps({"id": "thread-1", "thread_name": "旧名称"}),
                json.dumps({"id": "other", "thread_name": "其他会话"}),
                json.dumps({"id": "thread-1", "thread_name": "新名称\n第二行"}),
                json.dumps({"id": "thread-1", "thread_name": None}),
            )), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": directory}, clear=True):
                self.assertEqual(forwarder.read_thread_name("thread-1"), "新名称 第二行")
                self.assertEqual(forwarder.read_thread_name("missing"), "")
                index.write_bytes(b"\xff")
                self.assertEqual(forwarder.read_thread_name("thread-1"), "")
        with patch.dict(os.environ, {"CODEX_HOME": directory}, clear=True):
            self.assertEqual(forwarder.read_thread_name("thread-1"), "")

    def test_normalization_removes_extra_fields_and_bounds_long_replies(self) -> None:
        document = forwarder.normalize_notification(
            payload(
                **{
                    "last-assistant-message": "字" * 50_000,
                    "input-messages": ["private prompt"],
                    "group_id": 9_999,
                }
            )
        )
        assert document is not None
        self.assertNotIn("input-messages", document)
        self.assertNotIn("group_id", document)
        self.assertLess(len(str(document["last-assistant-message"])), 40_100)

    def test_unknown_events_do_not_require_configuration_or_send(self) -> None:
        with patch.object(forwarder, "send_notification") as send:
            self.assertEqual(
                forwarder.main(['{"type":"approval-requested"}']), 0
            )
        send.assert_not_called()

    def test_stop_hook_maps_stdin_to_existing_notification(self) -> None:
        event = {
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "turn_id": "turn-1",
            "cwd": "/tmp/project",
            "last_assistant_message": "已完成修改，验证通过。",
            "stop_hook_active": False,
            "input_messages": ["private prompt"],
            "group_id": 9_999,
        }
        with (
            patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps(event))),
            patch.dict(
                os.environ,
                {"CODEX_NOTIFY_URL": REMOTE_NOTIFY_URL, "CODEX_NOTIFY_TOKEN": TOKEN},
                clear=True,
            ),
            patch.object(forwarder, "send_notification") as send,
            patch.object(forwarder, "read_thread_name", return_value="修复通知显示"),
        ):
            self.assertEqual(forwarder.main(["--hook"]), 0)
        send.assert_called_once_with(
            payload(**{"thread-name": "修复通知显示"}), REMOTE_NOTIFY_URL, TOKEN, 10
        )

    def test_explicit_name_is_preserved_and_invalid_names_are_rejected(self) -> None:
        document = payload(**{"thread-name": "  自定义\n名称  "})
        with (
            patch.object(forwarder, "load_settings", return_value=(REMOTE_NOTIFY_URL, TOKEN, 10)),
            patch.object(forwarder, "read_thread_name") as read,
            patch.object(forwarder, "send_notification") as send,
        ):
            self.assertEqual(forwarder.main([json.dumps(document)]), 0)
        read.assert_not_called()
        send.assert_called_once_with(
            payload(**{"thread-name": "自定义 名称"}), REMOTE_NOTIFY_URL, TOKEN, 10
        )
        for value in (None, 123, "字" * 257):
            with self.subTest(value=value), self.assertRaises(forwarder.NotificationError):
                forwarder.normalize_notification(payload(**{"thread-name": value}))

    def test_other_hooks_do_not_require_configuration_or_send(self) -> None:
        for event in ("SubagentStop", "Interrupt"):
            with (
                self.subTest(event=event),
                patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event}))),
                patch.object(forwarder, "send_notification") as send,
                patch.object(forwarder, "load_settings") as load,
            ):
                self.assertEqual(forwarder.main(["--hook"]), 0)
            send.assert_not_called()
            load.assert_not_called()

    def test_subagent_prompt_does_not_start_a_watcher(self) -> None:
        with (
            patch.object(forwarder.sys, "stdin", io.StringIO(json.dumps({
                "hook_event_name": "UserPromptSubmit", "agent_id": "child-thread",
            }))),
            patch.object(forwarder, "load_settings") as load,
            patch.object(forwarder, "watch_turn") as watch,
        ):
            self.assertEqual(forwarder.main(["--hook"]), 0)
        load.assert_not_called()
        watch.assert_not_called()

    def test_invalid_hook_input_fails_without_sending_or_exposing_input(self) -> None:
        for event in ("private malformed hook", "[]", '{"hook_event_name":"Stop"}'):
            with (
                self.subTest(event=event),
                patch.object(forwarder.sys, "stdin", io.StringIO(event)),
                patch.object(forwarder, "send_notification") as send,
                redirect_stderr(io.StringIO()) as output,
            ):
                self.assertEqual(forwarder.main(["--hook"]), 1)
            send.assert_not_called()
            self.assertNotIn("private malformed hook", output.getvalue())
            self.assertNotIn(TOKEN, output.getvalue())
            self.assertNotIn("Traceback", output.getvalue())

    def test_file_configuration_and_environment_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notify.json"
            path.write_text(
                json.dumps({"url": REMOTE_NOTIFY_URL, "token": TOKEN}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    forwarder.load_settings(path), (REMOTE_NOTIFY_URL, TOKEN, 10)
                )
            with patch.dict(
                os.environ,
                {
                    "CODEX_NOTIFY_URL": LOCAL_NOTIFY_URL,
                    "CODEX_NOTIFY_TOKEN": "u" * 32,
                    "CODEX_NOTIFY_TIMEOUT_SECONDS": "3",
                },
                clear=True,
            ):
                self.assertEqual(
                    forwarder.load_settings(path),
                    (LOCAL_NOTIFY_URL, "u" * 32, 3),
                )

    def test_invalid_urls_credentials_and_timeouts_are_rejected(self) -> None:
        for values in (
            {"CODEX_NOTIFY_URL": f"http://remote.example{NOTIFY_PATH}"},
            {"CODEX_NOTIFY_URL": f"https://user:pass@admin.example.com{NOTIFY_PATH}"},
            {"CODEX_NOTIFY_URL": f"{REMOTE_NOTIFY_URL}?token=private"},
            {"CODEX_NOTIFY_URL": f"https://admin.example.com:invalid{NOTIFY_PATH}"},
            {"CODEX_NOTIFY_TOKEN": "short"},
            {"CODEX_NOTIFY_TIMEOUT_SECONDS": "nan"},
            {"CODEX_NOTIFY_TIMEOUT_SECONDS": "inf"},
            {"CODEX_NOTIFY_TIMEOUT_SECONDS": "0"},
        ):
            with (
                self.subTest(values=values),
                patch.dict(
                    os.environ,
                    {
                        "CODEX_NOTIFY_URL": REMOTE_NOTIFY_URL,
                        "CODEX_NOTIFY_TOKEN": TOKEN,
                        **values,
                    },
                    clear=True,
                ),
                self.assertRaises(forwarder.NotificationError),
            ):
                forwarder.load_settings(None)

    @staticmethod
    def response(status: int, document: object) -> MagicMock:
        response = MagicMock()
        response.__enter__.return_value = SimpleNamespace(
            status=status, read=lambda _limit: json.dumps(document).encode()
        )
        return response

    def test_transient_errors_retry_and_duplicate_ack_is_success(self) -> None:
        opener = SimpleNamespace(
            open=MagicMock(
                side_effect=[
                    URLError("private detail"),
                    HTTPError(REMOTE_NOTIFY_URL, 503, "unavailable", None, None),
                    self.response(200, {"status": "duplicate"}),
                ]
            )
        )
        with (
            patch.object(forwarder, "build_opener", return_value=opener),
            patch.object(forwarder.time, "sleep") as sleep,
        ):
            forwarder.send_notification(payload(), REMOTE_NOTIFY_URL, TOKEN, 5)
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0])
        request = opener.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), payload())
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")

    def test_permanent_http_error_does_not_retry_or_expose_response(self) -> None:
        opener = SimpleNamespace(
            open=MagicMock(
                side_effect=HTTPError(
                    REMOTE_NOTIFY_URL, 401, "private detail", None, None
                )
            )
        )
        with (
            patch.object(forwarder, "build_opener", return_value=opener),
            self.assertRaises(forwarder.NotificationError),
        ):
            forwarder.send_notification(payload(), REMOTE_NOTIFY_URL, TOKEN, 5)
        opener.open.assert_called_once()

    def test_incomplete_http_responses_retry_without_exposing_partial_body(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = SimpleNamespace(
            status=202,
            read=MagicMock(side_effect=IncompleteRead(b"private response content", 10)),
        )
        opener = SimpleNamespace(open=MagicMock(return_value=response))
        output = io.StringIO()
        with (
            patch.object(forwarder, "build_opener", return_value=opener),
            patch.object(forwarder.time, "sleep") as sleep,
            patch.dict(
                os.environ,
                {
                    "CODEX_NOTIFY_URL": REMOTE_NOTIFY_URL,
                    "CODEX_NOTIFY_TOKEN": TOKEN,
                },
                clear=True,
            ),
            redirect_stderr(output),
        ):
            result = forwarder.main([json.dumps(payload(), ensure_ascii=False)])
        self.assertEqual(result, 1)
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0])
        self.assertNotIn("private response content", output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())

    def test_invalid_ack_is_not_reported_as_success(self) -> None:
        opener = SimpleNamespace(open=MagicMock(return_value=self.response(200, {"ok": True})))
        with (
            patch.object(forwarder, "build_opener", return_value=opener),
            self.assertRaises(forwarder.NotificationError),
        ):
            forwarder.send_notification(payload(), REMOTE_NOTIFY_URL, TOKEN, 5)

    def test_failure_diagnostics_never_print_invalid_payload(self) -> None:
        output = io.StringIO()
        with redirect_stderr(output):
            result = forwarder.main(["private malformed payload"])
        self.assertEqual(result, 1)
        self.assertNotIn("private malformed payload", output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())


class NotificationHelpTests(unittest.IsolatedAsyncioTestCase):
    def test_authorized_member_help_shows_exact_backend_command_in_service_category(self) -> None:
        for role, authorized, visible in (("member", False, False), ("member", True, True), ("admin", False, True), ("owner", True, True)):
            text = build_help_text(role, management_entry=False, private_chat=True, topic="Bot与网站服务", codex_notify_access=authorized)
            self.assertEqual("管理后台" in text, visible)
        self.assertEqual(HELP_CATEGORY_BY_WORD["管理后台"], "Bot与网站服务")
        for text in ("帮助 Bot与网站服务", "帮助Bot与网站服务"):
            parsed = parse_flat_command(text, chat_group_id=2101, management_group_id=1000, managed_group_ids={2101}, is_private=True)
            self.assertEqual(parsed.spec.handler, "help")
            self.assertEqual(parsed.arguments, "Bot与网站服务")
        self.assertIsNone(parse_flat_command("需要帮助", chat_group_id=2101, management_group_id=1000, managed_group_ids={2101}, is_private=True))
        for text in ("管理后台123", "管理后台 现在"):
            self.assertIsNone(parse_flat_command(text, chat_group_id=2101, management_group_id=1000, managed_group_ids={2101}, is_private=True))

    def test_configuration_help_is_owner_only_and_in_visible_category(self) -> None:
        self.assertEqual(HELP_CATEGORY_BY_WORD["配置"], "Bot与网站服务")
        self.assertIn("Bot与网站服务", build_help_text("owner", management_entry=True))
        self.assertIn("配置", build_help_text("owner", management_entry=True, topic="Bot与网站服务"))
        owner = build_help_text("owner", management_entry=True, topic="配置")
        self.assertIn("Codex通知", owner)
        self.assertIn("Pi", owner)
        self.assertIn("后台“Codex 通知”", owner)
        self.assertIn("部署环境中设置", owner)
        for role in ("member", "admin", "group_owner", "super_admin"):
            self.assertNotIn(
                "Codex通知",
                build_help_text(role, management_entry=True, topic="配置"),
            )
            self.assertNotIn("Pi", build_help_text(role, management_entry=True, topic="配置"))
            self.assertNotIn(
                "配置：",
                build_help_text(role, management_entry=True, topic="Bot与网站服务"),
            )

    def test_spaced_and_compact_configuration_preserve_nested_separators(self) -> None:
        for text in (
            "配置 插件 2101 Codex通知 开",
            "配置插件 2101 Codex通知 开",
        ):
            parsed = parse_flat_command(
                text,
                chat_group_id=1_000,
                management_group_id=1_000,
                managed_group_ids={2_101},
            )
            assert parsed not in {None, "confirm"}
            self.assertEqual(parsed.arguments, "插件 2101 Codex通知 开")
            self.assertEqual(parsed.spec.minimum_role, "owner")
        for text in ("配置插件排行榜", "配置插件2101Codex通知开", "Codex通知123"):
            self.assertIsNone(
                parse_flat_command(
                    text,
                    chat_group_id=1_000,
                    management_group_id=1_000,
                    managed_group_ids={2_101},
                )
            )

    async def test_owner_configuration_uses_existing_confirmation_flow(self) -> None:
        parsed = parse_flat_command(
            "配置插件 2101 Codex通知 开",
            chat_group_id=1_000,
            management_group_id=1_000,
            managed_group_ids={2_101},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=1_000,
            actor_id=2_000,
            actor_role="owner",
            command=parsed,
            target_group_id=None,
            operation_id="CODEX-CONFIG",
        )
        confirmations.clear_all()
        self.addCleanup(confirmations.clear_all)
        with (
            patch(
                "plugins.manager_suite.management.store",
                SimpleNamespace(record_audit=AsyncMock(), update_audit=AsyncMock()),
            ),
            patch(
                "plugins.manager_suite.management.permissions.alias_map",
                AsyncMock(return_value={}),
            ),
            patch(
                "plugins.manager_suite.management.permissions.require_role",
                AsyncMock(return_value="owner"),
            ),
            patch.object(plugin_settings, "allowed_group_ids", return_value={2_101}),
            patch.object(plugin_settings, "is_group_enabled", return_value=True),
            patch.object(plugin_settings, "set_enabled", AsyncMock()) as enable,
        ):
            await handle_runtime_config(SimpleNamespace(), SimpleNamespace(), ctx)
            enable.assert_not_awaited()
            draft = confirmations.pop(99, 1_000, 2_000)
            assert draft is not None
            await execute_confirmation(SimpleNamespace(), SimpleNamespace(), draft)
        enable.assert_awaited_once_with(
            plugin="codex_notify", group_id=2_101, enabled=True, actor_id=2_000
        )

    def test_plugin_manual_is_published_with_resolving_links(self) -> None:
        self.assertIn(
            ("codex-notify", "Codex 通知", "plugins/codex_notify/README.md"),
            public_docs.MANUALS,
        )
        page, raw = public_docs.build_documentation()
        self.assertIn('id="codex-notify"', page)
        self.assertIn("scripts/pi_notify.ts", raw)
        self.assertIn("CODEX_NOTIFY_GROUP_IDS", raw)
