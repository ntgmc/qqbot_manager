from __future__ import annotations

import json
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from nonebot.adapters.milky.event import FriendMessageEvent, MessageEvent

from tests import test_manager_suite as manager_fixture  # noqa: F401
from plugins.manager_suite import website_notifications
from plugins.manager_suite.website_notifications import schedule as commands
from plugins.bot_core.config import Config
from plugins.bot_core.database import Database, MIGRATION_V19
from plugins.bot_core.interaction import build_help_text, HELP_CATEGORY_BY_WORD, HELP_ONLY_SPECS
from plugins.bot_core.response_blocks import response_blocks
from plugins.manager_suite.website_notifications.schedule_client import ScheduleApiError, ScheduleClient
from plugins.manager_suite.website_notifications.schedule_service import ScheduleService


USER = 123456789
TOKEN = "personal-schedule-test-token-with-32-bytes"
EVENT_TOKEN = "website-events-test-token-with-at-least-32-bytes"
CODE = "Abcdef0123456789_-ABCDEF"
MAA = {"title": "主号", "description": "排班", "plans": [{"name": "白班", "rooms": {}}]}


def config(**updates) -> Config:
    values = dict(management_group_id=1000, owner_user_id=2000, website_notifications_enabled=True,
                  website_events_url="https://example.com/api/integrations/qqbot/events",
                  website_notification_group_ids={2101, 2102}, website_events_token=EVENT_TOKEN,
                  website_qqbot_token=TOKEN)
    values.update(updates)
    return Config.model_validate(values)


def account(**updates) -> dict:
    result = dict(schema_version=1, binding_id="binding-1", notifications_enabled=True,
                  profiles=[dict(id="profile-1", display_name="主号", status="active")])
    result.update(updates)
    return result


def notification(notification_id="notification-1", **updates) -> dict:
    result = dict(id=notification_id, binding_id="binding-1", qq_number=str(USER),
                  profile_id="profile-1", profile_name="主号", result_id="result-1",
                  title="今日排班", created_at=datetime.now(timezone.utc).isoformat())
    result.update(updates)
    return result


def event(text: str, *, scene="friend", user_id=USER, seq=7) -> MessageEvent:
    cls = FriendMessageEvent if scene == "friend" else MessageEvent
    return cls.model_validate(dict(time=1, self_id=99, data=dict(
        message_scene=scene, peer_id=user_id, sender_id=user_id, message_seq=seq, time=1,
        segments=[dict(type="text", data=dict(text=text))],
    )))


class FakeBot:
    self_id = "99"

    def __init__(self):
        self.messages = []
        self.files = []
        self.file_failures = 0
        self.message_failures = 0
        self.after_text = None
        self.members = {USER, 987654321}
        self.website_groups = {2101, 2102}
        self.member_queries = []
        self.membership_unavailable = False

    async def get_group_member_info(self, **kwargs):
        self.member_queries.append(kwargs)
        if self.membership_unavailable or kwargs["group_id"] not in self.website_groups or kwargs["user_id"] not in self.members:
            raise RuntimeError("Member unavailable")
        return SimpleNamespace(user_id=kwargs["user_id"])

    async def get_group_member_list(self, **kwargs):
        if self.membership_unavailable:
            raise RuntimeError("Membership unavailable")
        return [SimpleNamespace(user_id=user_id) for user_id in self.members] if kwargs["group_id"] in self.website_groups else []

    async def send_private_message(self, **kwargs):
        if self.message_failures:
            self.message_failures -= 1
            raise TimeoutError("QQ timeout")
        self.messages.append(kwargs)
        if self.after_text:
            self.after_text()

    async def upload_private_file(self, **kwargs):
        if self.file_failures:
            self.file_failures -= 1
            raise TimeoutError("QQ timeout")
        self.files.append(kwargs)


class ScheduleConfigAndParserTests(unittest.TestCase):
    def test_config_reuses_website_enable_groups_and_origin_with_separate_token(self):
        for updates in [dict(website_events_url="http://example.com/api/integrations/qqbot/events"),
                        dict(website_events_url="https://user:password@example.com/api/integrations/qqbot/events"),
                        dict(website_qqbot_token="short"),
                        dict(website_events_token=TOKEN)]:
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                config(**updates)
        self.assertTrue(config(website_events_url="http://localhost:3000/api/integrations/qqbot/events").website_schedule_enabled)
        self.assertFalse(config(website_notifications_enabled=False).website_schedule_enabled)
        self.assertFalse(config(website_qqbot_token=None).website_schedule_enabled)

    def test_parameter_commands_support_compact_form_and_keep_nested_separator(self):
        for word, args in [("排班结果", "profile-1"),
                           ("下载排班", "profile-1 result-1")]:
            with self.subTest(word=word):
                self.assertEqual(commands.parse_command(word + " " + args),
                                 commands.parse_command(word + args))
                self.assertIsNone(commands.parse_command(word + "排行榜"))
        self.assertEqual(commands.parse_command("下载排班profile-1result-1")[1], ["profile-1result-1"])

    def test_no_argument_commands_require_exact_match(self):
        for word in commands.COMMANDS - commands.PARAMETER_COMMANDS:
            self.assertEqual(commands.parse_command(word), (word, []))
            self.assertIsNone(commands.parse_command(word + "123"))
            self.assertIsNone(commands.parse_command(word + " 123"))

    def test_help_visible_only_in_authorized_private_context_when_available(self):
        for word in commands.COMMANDS | commands.CONFIRM_COMMANDS:
            self.assertEqual(HELP_CATEGORY_BY_WORD[word], "网站排班")
            spec = next(spec for spec in HELP_ONLY_SPECS if spec.word == word)
            self.assertTrue(spec.private_only)
            self.assertEqual(spec.minimum_role, "member")
        private = build_help_text("member", management_entry=False, private_chat=True, topic="网站排班")
        for word in commands.COMMANDS | commands.CONFIRM_COMMANDS:
            self.assertIn(word, private)
        for kwargs in [dict(private_chat=False), dict(private_chat=True, website_schedule_available=False)]:
            hidden = build_help_text("owner", management_entry=True, **kwargs)
            self.assertNotIn("网站排班", hidden)
        self.assertIn("网站排班", build_help_text("member", management_entry=False, private_chat=True))
        self.assertNotIn("网站排班", build_help_text("unknown", management_entry=False, private_chat=True))


class ScheduleIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.directory.name) / "manager.sqlite3")
        await self.database.initialize()
        self.bot = FakeBot()
        self.requests = []
        self.current_account = account()
        self.export_error = None
        self.ack_failures = 0
        self.charges = set()
        self.use_coupon_required = False
        self.pages = {}
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.transport))
        self.api = ScheduleClient(config(), self.client)
        self.service = ScheduleService(self.api, self.database)
        commands.confirmations.clear_all()

    async def asyncTearDown(self):
        commands.confirmations.clear_all()
        await self.client.aclose()
        self.directory.cleanup()

    def transport(self, request):
        self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.method, path, body, dict(request.url.params)))
        if path == "account":
            if request.method == "PATCH":
                self.current_account["notifications_enabled"] = body["notifications_enabled"]
            if isinstance(self.current_account, tuple):
                status, payload = self.current_account
                return httpx.Response(status, json=payload)
            return httpx.Response(200, json=self.current_account)
        if path == "notifications":
            cursor = request.url.params.get("cursor", "")
            return httpx.Response(200, json=self.pages.get(cursor, dict(
                schema_version=1, notifications=[notification()], next_cursor=None, has_more=False,
            )))
        if path == "maa-export":
            if self.export_error:
                status, payload = self.export_error
                return httpx.Response(status, json=payload)
            if self.use_coupon_required and body.get("use_coupon") is not True:
                return httpx.Response(403, json={"code": "maa_export_coupon_required"})
            if body.get("use_coupon") is True:
                self.charges.add(body["idempotency_key"])
            return httpx.Response(200, json=dict(result=MAA, result_id=body["result_id"],
                filename=f"maa_schedule_{body['result_id']}.json", consumed_coupon=bool(body.get("use_coupon"))))
        if path == "ack":
            if self.ack_failures:
                self.ack_failures -= 1
                return httpx.Response(503, json={"error": "temporary"})
            return httpx.Response(200, json={"schema_version": 1, "status": "acknowledged"})
        if path == "binding":
            if request.method == "DELETE":
                return httpx.Response(200, json={"schema_version": 1, "status": "unbound"})
            return httpx.Response(201 if request.method == "POST" else 200, json={
                "schema_version": 1, "binding_id": "binding-1", "notifications_enabled": False,
            })
        if path == "results":
            return httpx.Response(200, json=dict(items=[dict(id="result-1", name="今日排班")],
                                               has_more=True, next_cursor="page-2"))
        self.fail(f"Unexpected path: {path}")

    async def handle(self, text, **kwargs):
        message_event = event(text, **kwargs)
        with (patch.object(commands, "plugin_config", config()),
              patch.object(commands, "schedule_service", self.service),
              patch.object(response_blocks, "allows_response", AsyncMock(return_value=True))):
            await commands.handle_schedule_command(self.bot, message_event)
        return message_event

    async def row(self, notification_id="notification-1"):
        return await self.database._read(lambda connection: dict(connection.execute(
            "SELECT * FROM website_schedule_deliveries WHERE id = ?", (notification_id,),
        ).fetchone()))

    def exports(self):
        return [record[2] for record in self.requests if record[1] == "maa-export"]

    async def test_old_binding_command_is_removed_and_group_and_temp_cannot_trigger(self):
        for scene in ("friend", "group", "temp"):
            handled = await self.handle("绑定网站" + CODE, scene=scene)
            self.assertFalse(getattr(handled, "_website_schedule_handled", False))
        for scene in ("group", "temp"):
            for text in ("下载排班 profile-1 result-1", "网站账号"):
                await self.handle(text, scene=scene)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.bot.messages, [])

    async def test_user_cannot_supply_another_qq_in_binding_or_download(self):
        await self.handle(f"绑定网站 {CODE} 987654321")
        await self.handle("下载排班 987654321 profile-1 result-1")
        self.assertEqual(self.exports(), [])
        self.assertFalse(any(request[1] == "binding" for request in self.requests))

    async def test_notifications_switch_and_profile_and_result_query(self):
        await self.handle("关闭排班通知")
        self.assertFalse(self.current_account["notifications_enabled"])
        await self.handle("开启排班通知")
        self.assertTrue(self.current_account["notifications_enabled"])
        await self.handle("网站账号")
        self.assertIn("profile-1", self.bot.messages[-1]["message"])
        await self.handle("排班结果profile-1")
        await self.handle("排班结果 profile-1 page-2")
        self.assertEqual(self.requests[-1][3]["cursor"], "page-2")

    async def test_private_help_entry_works_for_member(self):
        with patch.object(commands.permissions, "role_for_global", AsyncMock(return_value="member")):
            await self.handle("帮助")
            self.assertTrue(self.bot.messages[-1]["message"]["image"])
            await self.handle("帮助 网站排班")
            self.assertTrue(self.bot.messages[-1]["message"]["image"])

    async def test_response_block_and_disabled_config_prevent_operations(self):
        for enabled, allowed in [(False, True), (True, False)]:
            with (patch.object(commands, "plugin_config", config(website_notifications_enabled=enabled)),
                  patch.object(commands, "schedule_service", self.service),
                  patch.object(response_blocks, "allows_response", AsyncMock(return_value=allowed))):
                await commands.handle_schedule_command(self.bot, event("网站账号"))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.bot.messages, [])

    async def test_private_commands_and_confirmation_require_notification_group_membership(self):
        self.use_coupon_required = True
        await self.handle("下载排班 profile-1 result-1")
        self.requests.clear()
        self.bot.members.discard(USER)
        for text in ("绑定网站 " + CODE, "网站账号", "开启排班通知", "确认下载排班"):
            await self.handle(text)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.bot.files, [])
        self.assertEqual(self.charges, set())
        self.bot.messages.clear()
        with patch.object(commands.permissions, "role_for_global", AsyncMock(return_value="member")):
            await self.handle("帮助 网站排班")
        self.assertEqual(self.bot.messages, [])

    async def test_cancel_without_website_draft_does_not_handle_other_operations(self):
        self.bot.members.discard(USER)
        message_event = await self.handle("取消")
        self.assertFalse(getattr(message_event, "_website_schedule_handled", False))
        self.assertEqual(self.bot.messages, [])
        self.assertEqual(self.bot.member_queries, [])
        self.assertEqual(self.requests, [])

    async def test_left_member_can_cancel_existing_website_draft_without_api_request(self):
        await self.handle("解绑网站")
        self.bot.members.discard(USER)
        self.requests.clear()
        message_event = await self.handle("取消")
        self.assertTrue(getattr(message_event, "_website_schedule_handled", False))
        self.assertIsNone(commands.confirmations.pop(99, -USER, USER))
        self.assertEqual(self.requests, [])

    async def test_either_notification_group_membership_is_sufficient(self):
        self.bot.website_groups = {2102}
        await self.handle("网站账号")
        self.assertEqual([query["group_id"] for query in self.bot.member_queries], [2101, 2102])
        self.assertTrue(all(query["no_cache"] for query in self.bot.member_queries))

    async def test_manual_download_rechecks_membership_after_export_before_upload(self):
        original = self.transport
        def transport(request):
            response = original(request)
            if request.url.path.endswith("/maa-export"):
                self.bot.members.discard(USER)
            return response
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            service = ScheduleService(ScheduleClient(config(), client), self.database)
            with patch.object(self, "service", service):
                await self.handle("下载排班 profile-1 result-1")
        self.assertEqual(self.bot.files, [])

    async def test_unbind_requires_specific_confirmation_and_revalidates_binding(self):
        await self.handle("解绑网站")
        await self.handle("确认")
        self.assertFalse(any(record[0] == "DELETE" for record in self.requests))
        self.current_account["binding_id"] = "new-binding"
        await self.handle("确认解绑网站")
        self.assertFalse(any(record[0] == "DELETE" for record in self.requests))
        await self.handle("解绑网站")
        await self.handle("确认解绑网站")
        self.assertTrue(any(record[0] == "DELETE" for record in self.requests))

    async def test_manual_coupon_confirmation_retry_keeps_key_after_upload_failure(self):
        self.use_coupon_required = True
        await self.handle("下载排班 profile-1 result-1")
        self.assertEqual(len(self.charges), 0)
        await self.handle("确认下载排班", user_id=987654321)
        self.assertEqual(len(self.charges), 0)
        self.bot.file_failures = 1
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 1)
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(len(self.bot.files), 1)
        exports = self.exports()
        self.assertNotIn("use_coupon", exports[0])
        self.assertTrue(exports[1]["use_coupon"])
        self.assertEqual({body["idempotency_key"] for body in exports}, {exports[0]["idempotency_key"]})

    async def test_repeated_download_and_account_query_preserve_pending_coupon_key(self):
        self.use_coupon_required = True
        await self.handle("下载排班 profile-1 result-1")
        self.bot.file_failures = 1
        await self.handle("确认下载排班")
        await self.handle("网站账号")
        await self.handle("下载排班 profile-1 result-1", seq=8)
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(len(self.bot.files), 1)
        self.assertEqual(len({body["idempotency_key"] for body in self.exports()}), 1)

    async def test_startup_creates_one_worker_and_shutdown_closes_client(self):
        running = asyncio.Event()
        async def run(_service):
            await running.wait()
        settings = config()
        with (patch.object(website_notifications, "plugin_config", settings),
              patch.object(website_notifications, "store", self.database),
              patch.object(website_notifications, "website_notification_client", None),
              patch.object(website_notifications, "website_notification_service", None),
              patch.object(website_notifications, "website_notification_task", None),
              patch.object(website_notifications.WebsiteNotificationService, "run", run),
              patch.object(commands, "schedule_service", None),
              patch.object(commands, "schedule_task", None),
              patch.object(ScheduleService, "run", run)):
            try:
                await website_notifications.start_website_notifications()
                task = commands.schedule_task
                client = website_notifications.website_notification_client
                self.assertIs(commands.schedule_service.api.client, client)
                await website_notifications.start_website_notifications()
                self.assertIs(commands.schedule_task, task)
            finally:
                await website_notifications.stop_website_notifications()
            self.assertTrue(client.is_closed)
            self.assertTrue(task.cancelled())
            self.assertIsNone(commands.schedule_service)
            self.assertIsNone(commands.schedule_task)

    async def test_parent_restart_disable_stops_personal_worker_and_group_worker(self):
        running = asyncio.Event()
        async def run(_service):
            await running.wait()
        settings = config()
        with (patch.object(website_notifications, "plugin_config", settings),
              patch.object(website_notifications, "store", self.database),
              patch.object(website_notifications, "website_notification_client", None),
              patch.object(website_notifications, "website_notification_service", None),
              patch.object(website_notifications, "website_notification_task", None),
              patch.object(website_notifications.WebsiteNotificationService, "run", run),
              patch.object(commands, "schedule_service", None),
              patch.object(commands, "schedule_task", None),
              patch.object(ScheduleService, "run", run)):
            try:
                await website_notifications.start_website_notifications()
                personal_task = commands.schedule_task
                group_task = website_notifications.website_notification_task
                settings.website_notifications_enabled = False
                await website_notifications.restart_website_notification_task()
                self.assertTrue(personal_task.cancelled())
                self.assertTrue(group_task.cancelled())
                self.assertIsNone(commands.schedule_task)
                self.assertIsNone(website_notifications.website_notification_task)
            finally:
                await website_notifications.stop_website_notifications()

    async def test_confirmation_cancel_expiry_and_binding_change_do_not_consume(self):
        self.use_coupon_required = True
        await self.handle("下载排班profile-1 result-1")
        await self.handle("取消")
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 0)
        await self.handle("下载排班profile-1 result-1")
        draft = commands.confirmations.pop(99, -USER, USER)
        draft.created_at -= 121
        commands.confirmations.put(draft)
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 0)
        await self.handle("下载排班profile-1 result-1")
        self.current_account["binding_id"] = "new-binding"
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 0)

    async def test_manual_download_allowed_when_notifications_disabled(self):
        self.current_account["notifications_enabled"] = False
        await self.handle("下载排班profile-1 result-1")
        self.assertEqual(json.loads(self.bot.files[0]["raw"]), MAA)
        self.assertFalse(self.exports()[0]["automatic"])

    async def test_notification_persisted_before_delivery_and_only_result_sent(self):
        await self.service.poll_once()
        self.assertEqual(self.bot.messages, [])
        self.assertEqual((await self.row())["status"], "pending")
        await self.service.deliver_once(self.bot)
        self.assertEqual((await self.row())["status"], "sent")
        self.assertEqual(len(self.bot.messages), 1)
        message = self.bot.messages[0]["message"]
        self.assertIn("下载排班 profile-1 result-1", message)
        self.assertTrue(message.endswith("网站账号 | 关闭排班通知"))
        self.assertNotIn("@Bot", message)
        self.assertEqual(json.loads(self.bot.files[0]["raw"]), MAA)
        self.assertEqual(self.bot.files[0]["file_name"], "maa_schedule_result-1.json")
        self.assertEqual(self.bot.files[0]["user_id"], USER)
        self.assertEqual(self.exports()[0]["idempotency_key"], "notify:notification-1")
        self.assertTrue(self.exports()[0]["automatic"])
        self.assertNotIn("use_coupon", self.exports()[0])
        await self.service.poll_once()
        await self.service.deliver_once(self.bot)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(len(self.bot.files), 1)
        applied = await self.database._read(lambda connection: connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?", (MIGRATION_V19,),
        ).fetchone() is not None)
        self.assertTrue(applied)

    async def test_file_failure_then_restart_skips_already_sent_text(self):
        self.bot.file_failures = 1
        await self.service.poll_once()
        await self.service.deliver_once(self.bot)
        row = await self.row()
        self.assertEqual(row["text_sent"], 1)
        self.assertEqual(row["file_sent"], 0)
        self.assertFalse(any(record[1] == "ack" for record in self.requests))
        restarted = ScheduleService(self.api, Database(self.database.path))
        await restarted.poll_once()
        await restarted.deliver_once(self.bot, now=int(time.time()) + 60)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(len(self.bot.files), 1)
        self.assertEqual((await self.row())["status"], "sent")

    async def test_text_failure_does_not_send_file_or_ack(self):
        self.bot.message_failures = 1
        await self.service.poll_once()
        await self.service.deliver_once(self.bot)
        self.assertEqual(self.bot.files, [])
        self.assertFalse(any(record[1] == "ack" for record in self.requests))
        await self.service.deliver_once(self.bot, now=int(time.time()) + 60)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(len(self.bot.files), 1)

    async def test_ack_failure_retries_only_ack_after_restart(self):
        self.ack_failures = 1
        await self.service.poll_once()
        await self.service.deliver_once(self.bot)
        self.assertEqual((await self.row())["file_sent"], 1)
        self.requests.clear()
        restarted = ScheduleService(self.api, Database(self.database.path))
        await restarted.deliver_once(self.bot, now=int(time.time()) + 60)
        self.assertEqual([record[1] for record in self.requests], ["ack"])
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(len(self.bot.files), 1)

    async def test_ack_deleted_notification_finishes_local_task(self):
        original = self.transport
        def transport(request):
            if request.url.path.endswith("/ack"):
                return httpx.Response(404, json={"code": "notification_not_found"})
            return original(request)
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            service = ScheduleService(ScheduleClient(config(), client), self.database)
            await service.poll_once()
            await service.deliver_once(self.bot)
        self.assertEqual((await self.row())["status"], "cancelled")
        self.assertEqual(len(self.bot.files), 1)

    async def test_coupon_operation_in_progress_can_retry_same_confirmation(self):
        self.use_coupon_required = True
        await self.handle("下载排班 profile-1 result-1")
        self.export_error = (409, {"code": "operation_in_progress"})
        await self.handle("确认下载排班")
        self.export_error = None
        await self.handle("确认下载排班")
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(len(self.bot.files), 1)
        self.assertEqual(len({body["idempotency_key"] for body in self.exports()}), 1)

    async def test_disabled_rebound_unavailable_and_archived_profiles_cancel(self):
        states = [account(notifications_enabled=False), account(binding_id="new-binding"),
                  account(profiles=[]), account(profiles=[dict(id="profile-1", display_name="主号", status="expired")]),
                  (403, {"code": "account_unavailable"}), (404, {"code": "account_not_bound"})]
        for index, state in enumerate(states):
            notification_id = f"notification-{index}"
            payload = notification(notification_id)
            payload["created_at"] = int(time.time())
            await self.database.ingest_schedule_notifications([payload])
            self.current_account = state
            await self.service.deliver_once(self.bot)
            self.assertEqual((await self.row(notification_id))["status"], "cancelled")
        self.assertEqual(self.bot.files, [])
        self.assertEqual(self.bot.messages, [])

    async def test_close_between_text_and_file_prevents_file_send(self):
        self.bot.after_text = lambda: self.current_account.update(notifications_enabled=False)
        await self.service.poll_once()
        await self.service.deliver_once(self.bot)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(self.bot.files, [])
        self.assertEqual((await self.row())["status"], "cancelled")

    async def test_left_or_removed_notification_group_cancels_pending_delivery(self):
        for index in range(2):
            item = notification(f"scope-{index}")
            item["created_at"] = int(time.time())
            await self.database.ingest_schedule_notifications([item])
            if index == 0:
                self.bot.members.discard(USER)
            else:
                self.bot.members.add(USER)
                self.api.config.website_notification_group_ids = {9999}
            await self.service.deliver_once(self.bot)
            self.assertEqual((await self.row(item["id"]))["status"], "cancelled")
        self.assertEqual(self.bot.messages, [])
        self.assertEqual(self.bot.files, [])
        self.assertEqual(self.requests, [])

    async def test_membership_query_failure_retries_instead_of_cancelling(self):
        await self.service.poll_once()
        self.bot.membership_unavailable = True
        await self.service.deliver_once(self.bot)
        self.assertEqual((await self.row())["status"], "pending")
        self.assertEqual(self.bot.messages, [])
        self.bot.membership_unavailable = False
        await self.service.deliver_once(self.bot, now=int(time.time()) + 60)
        self.assertEqual((await self.row())["status"], "sent")

    async def test_leave_between_text_and_file_prevents_upload(self):
        self.bot.after_text = lambda: self.bot.members.discard(USER)
        await self.service.poll_once()
        await self.service.deliver_once(self.bot)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertEqual(self.bot.files, [])
        self.assertEqual((await self.row())["status"], "cancelled")

    async def test_disabled_parent_switch_prevents_personal_delivery(self):
        await self.service.poll_once()
        self.api.config.website_notifications_enabled = False
        await self.service.deliver_once(self.bot)
        self.assertEqual(self.bot.messages, [])
        self.assertEqual(self.bot.files, [])
        self.assertEqual((await self.row())["status"], "pending")

    async def test_non_exportable_results_send_only_actionable_text_and_ack(self):
        errors = [(403, {"code": "maa_export_coupon_required"}, "体验券"),
                  (409, {"error": "轮班制结果不能导出为 MAA JSON。"}, "轮班制"),
                  (422, {"code": "maa_export_result_invalid"}, "校验"),
                  (404, {"error": "排班结果不存在。"}, "不可用")]
        for index, (status, payload, expected) in enumerate(errors):
            notification_id = f"fallback-{index}"
            item = notification(notification_id)
            item["created_at"] = int(time.time())
            await self.database.ingest_schedule_notifications([item])
            self.export_error = status, payload
            await self.service.deliver_once(self.bot)
            self.assertEqual((await self.row(notification_id))["status"], "sent")
            self.assertIn(expected, self.bot.messages[-1]["message"])
        self.assertEqual(self.bot.files, [])
        self.assertEqual(len(self.charges), 0)

    async def test_failing_notification_does_not_block_other_users(self):
        items = [notification("one"), notification("two", qq_number="987654321")]
        for item in items:
            item["created_at"] = int(time.time())
        await self.database.ingest_schedule_notifications(items)
        self.bot.file_failures = 1
        await self.service.deliver_once(self.bot)
        self.assertEqual((await self.row("one"))["status"], "pending")
        self.assertEqual((await self.row("two"))["status"], "sent")
        self.assertEqual(self.bot.files[0]["user_id"], 987654321)

    async def test_feed_pages_restart_from_first_and_deduplicate(self):
        self.pages = {
            "": dict(schema_version=1, notifications=[notification("one")], has_more=True, next_cursor="next"),
            "next": dict(schema_version=1, notifications=[notification("two")], has_more=False, next_cursor=None),
        }
        await self.service.poll_once()
        await self.service.poll_once()
        self.assertEqual([record[3].get("cursor", "") for record in self.requests], ["", "next", "", "next"])
        self.assertEqual(len(await self.database.ready_schedule_notifications(now=int(time.time()))), 2)

    async def test_expired_records_pruned_and_duplicate_does_not_reset_delivery(self):
        item = notification()
        item["created_at"] = int(time.time())
        await self.database.ingest_schedule_notifications([item])
        await self.database.update_schedule_delivery(item["id"], text_sent=1)
        await self.database.ingest_schedule_notifications([item])
        self.assertEqual((await self.row())["text_sent"], 1)
        item = notification("expired")
        item["created_at"] = int(time.time()) - 8 * 86400
        await self.database.ingest_schedule_notifications([item])
        self.assertEqual(len(await self.database.ready_schedule_notifications(now=int(time.time()))), 1)
        await self.database.prune_schedule_notifications(now=int(time.time()))
        count = await self.database._read(lambda connection: connection.execute(
            "SELECT COUNT(*) FROM website_schedule_deliveries",
        ).fetchone()[0])
        self.assertEqual(count, 1)

    async def test_local_budget_and_server_retry_after_shared_by_all_requests(self):
        self.api._requests.extend([time.monotonic()] * 100)
        with self.assertRaises(ScheduleApiError) as caught:
            await self.api.account(USER)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(self.requests, [])
        self.api._requests.clear()
        def transport(_request):
            return httpx.Response(429, headers={"Retry-After": "90"}, json={"code": "rate_limited"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            api = ScheduleClient(config(), client)
            with self.assertRaises(ScheduleApiError) as caught:
                await api.account(USER)
            self.assertEqual(caught.exception.retry_after, 90)
            with self.assertRaises(ScheduleApiError) as caught:
                await api.request("GET", "notifications")
            self.assertGreater(caught.exception.retry_after, 80)

    async def test_export_rejects_response_shell_unsafe_filename_and_foreign_result(self):
        invalids = [dict(result=MAA, result_id="foreign", filename="maa.json", consumed_coupon=False),
                    dict(result=MAA, result_id="result-1", filename="../maa.json", consumed_coupon=False),
                    dict(result={"plans": []}, result_id="result-1", filename="maa.json", consumed_coupon=False)]
        for data in invalids:
            with self.subTest(data=data):
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _request: httpx.Response(200, json=data),
                )) as client:
                    api = ScheduleClient(config(), client)
                    with self.assertRaises(ScheduleApiError):
                        await api.export(USER, "binding-1", "profile-1", "result-1", "test")


if __name__ == "__main__":
    unittest.main()
