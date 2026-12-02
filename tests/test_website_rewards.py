from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from nonebot.adapters.milky.event import GroupMessageEvent

from tests import test_manager_suite as manager_fixture  # noqa: F401
from tests.test_website_schedule import config, TOKEN
from plugins.bot_core.database import Database, MIGRATION_V25
from plugins.bot_core.interaction import InputError, build_help_text, HELP_CATEGORY_BY_WORD
from plugins.manager_suite.website_notifications import rewards as commands
from plugins.manager_suite.website_notifications import schedule
from plugins.manager_suite.website_notifications.rewards_service import RewardService, delivery_message
from plugins.manager_suite.website_notifications.web_verification import verification_code, poll_membership_checks, process_verification_messages
from plugins.manager_suite.website_notifications.schedule_client import ScheduleApiError
from plugins.manager_suite.website_notifications.rewards_store import RewardStore
from plugins.manager_suite.website_notifications.schedule_client import ScheduleClient


OWNER, MEMBER, MAINTAINER, ADMIN = 123456789, 234567890, 345678901, 456789012
GROUP = 2101
ITEM = "maa_export_trial_coupon"


def event(text: str, user_id=MEMBER, group_id=GROUP, mentions=()) -> GroupMessageEvent:
    segments = [dict(type="text", data=dict(text=text))]
    segments.extend(dict(type="mention", data=dict(user_id=target)) for target in mentions)
    return GroupMessageEvent.model_validate(dict(time=1, self_id=99, data=dict(
        message_scene="group", peer_id=group_id, sender_id=user_id, message_seq=7, time=1, segments=segments,
    )))


class ParserAndHelpTests(unittest.TestCase):
    def test_maintainer_config_accepts_only_qq_numbers(self):
        self.assertEqual(config(website_reward_maintainer_ids={MAINTAINER}).website_reward_maintainer_ids, {MAINTAINER})
        for ids in [{-1}, {1234}, {1000000000000}]:
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                config(website_reward_maintainer_ids=ids)

    def test_spaced_compact_and_ambiguity_guards_for_every_parameter_command(self):
        arguments = {"网站活动": "event1", "查询网站账号": str(MEMBER),
                     "发放网站道具": f"{MEMBER} {ITEM} 2 30 award1"}
        self.assertEqual(set(arguments), commands.PARAMETER_COMMANDS)
        for word, args in arguments.items():
            with self.subTest(word=word):
                self.assertEqual(commands.parse_command(word + " " + args), commands.parse_command(word + args))
                self.assertIsNone(commands.parse_command(word + "排行榜"))
        for word in commands.COMMANDS - commands.PARAMETER_COMMANDS:
            self.assertEqual(commands.parse_command(word), (word, []))
            self.assertIsNone(commands.parse_command(word + "123"))
            self.assertIsNone(commands.parse_command(word + " 123"))

    def test_help_tracks_actual_permissions_and_group_availability(self):
        for word in commands.COMMANDS:
            self.assertEqual(HELP_CATEGORY_BY_WORD[word], "网站奖励")
        member = build_help_text("member", management_entry=False, website_rewards_available=True)
        manager = build_help_text("member", management_entry=False, website_rewards_available=True, website_reward_manager=True)
        for word in commands.MEMBER_COMMANDS:
            self.assertIn(word, member)
        for word in commands.MANAGER_COMMANDS:
            self.assertNotIn(word, member)
            self.assertIn(word, manager)
        for kwargs in [dict(website_rewards_available=False), dict(private_chat=True), dict(management_entry=True)]:
            options = dict(management_entry=False, website_rewards_available=True, website_reward_manager=True)
            options.update(kwargs)
            hidden = build_help_text("owner", **options)
            self.assertNotIn("网站奖励", hidden)

    def test_campaign_management_commands_are_removed_from_parser_and_help(self):
        help_text = build_help_text("owner", management_entry=False, website_rewards_available=True, website_reward_manager=True)
        for word in ["创建网站活动", "网站活动状态", "领取网站活动", "绑定网站"]:
            for suffix in ["", " event1", "event1"]:
                self.assertIsNone(commands.parse_command(word + suffix))
            self.assertNotIn(word, HELP_CATEGORY_BY_WORD)
            self.assertNotIn(word, help_text)


class RewardIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "manager.sqlite3"
        self.database = Database(self.path)
        await self.database.initialize()
        self.store = RewardStore(self.database)
        self.configuration = config(website_reward_maintainer_ids={MAINTAINER})
        self.members = {user: SimpleNamespace(user_id=user, role=role, join_time=int(time.time()) - 30 * 86400)
                        for user, role in [(OWNER, "owner"), (MEMBER, "member"), (MAINTAINER, "member"), (ADMIN, "admin")]}
        self.bot = SimpleNamespace(self_id="99", send=AsyncMock(), recall_group_message=AsyncMock(),
                                   get_group_member_info=AsyncMock(side_effect=self.member_info))
        self.requests = []
        self.bound = set()
        self.receipts = {}
        self.failures = []
        self.campaigns = {}
        self.web_checks = []
        self.catalog = [dict(code=ITEM, name="MAA 导出体验券", gift_pack_version_id=None),
                        dict(code="gift_pack_test", name="测试礼包", gift_pack_version_id="gift-v1")]
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.transport))
        self.api = ScheduleClient(self.configuration, self.client)
        self.service = RewardService(self.api, self.store)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.directory.cleanup()

    async def member_info(self, **kwargs):
        if kwargs["group_id"] not in {GROUP, 2102} or kwargs["user_id"] not in self.members:
            raise RuntimeError("not a member")
        self.assertTrue(kwargs["no_cache"])
        return self.members[kwargs["user_id"]]

    def transport(self, request):
        self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.url.path, body))
        if request.url.path.endswith("/verifications"):
            if request.method == "GET":
                return httpx.Response(200, json=dict(schema_version=1, checks=self.web_checks))
            return httpx.Response(200, json=dict(schema_version=1, status="verified"))
        if request.url.path.endswith("/reward-items"):
            return httpx.Response(200, json=dict(schema_version=1, items=self.catalog))
        if request.url.path.endswith("/reward-campaigns"):
            group = request.url.params["group_id"]
            campaign_id = request.url.params.get("campaign_id")
            return httpx.Response(200, json=dict(schema_version=1, campaigns=[row for row in self.campaigns.values()
                if row["group_id"] == group and (campaign_id is None or row["campaign_id"] == campaign_id)]))
        if request.url.path.endswith("/member-account"):
            return httpx.Response(200, json=dict(schema_version=1, user_id="website-user"))
        if request.url.path.endswith("/rewards"):
            if self.failures:
                failure = self.failures.pop(0)
                if isinstance(failure, Exception):
                    raise failure
                return httpx.Response(failure[0], json=dict(code=failure[1]))
            key = body["delivery_id"]
            if key in self.receipts:
                return httpx.Response(201, json=self.receipts[key])
            if int(body["qq_number"]) not in self.bound:
                return httpx.Response(404, json=dict(code="account_not_bound"))
            receipt = dict(schema_version=1, delivery_id=key, user_id="website-user", grant_id="grant-" + key)
            self.receipts[key] = receipt
            return httpx.Response(201, json=receipt)
        raise AssertionError(request.url.path)

    async def execute(self, text, user_id=OWNER, mentions=(), group_id=GROUP):
        message_event = event(text, user_id, group_id, mentions)
        with patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service):
            return await commands.execute(self.bot, message_event, *commands.parse_command(text))

    async def create(self, campaign_id="event1", **changes):
        self.campaigns[campaign_id] = dict(group_id=str(GROUP), campaign_id=campaign_id, enabled=True,
            item_code=ITEM, quantity=2, validity_days=30, gift_pack_version_id=None,
            min_join_days=0, joined_before=None, ends_at=None)
        self.campaigns[campaign_id].update(changes)

    async def claim(self, user_id=MEMBER, campaign_id="event1"):
        # Model a retained claim written by a previous bot version.
        campaign = self.campaigns[campaign_id]
        payload = {key: campaign[key] for key in ("item_code", "quantity", "validity_days", "gift_pack_version_id")}
        payload.update(delivery_id=f"claim:{GROUP}:{campaign_id}:{user_id}", qq_number=str(user_id),
                       group_id=str(GROUP), actor_qq=str(user_id), reason=f"群活动 {campaign_id}")
        row = await self.store.enqueue(payload, int(time.time()))
        return delivery_message(await self.service.deliver(row))

    async def test_migration_and_existing_rewards_survive_database_reinitialization(self):
        await self.create()
        await self.claim()
        await self.database.initialize()
        versions = await self.database._read(lambda connection: [row[0] for row in connection.execute("SELECT version FROM schema_migrations")])
        self.assertIn(MIGRATION_V25, versions)
        reloaded = RewardStore(Database(self.path))
        self.assertFalse(hasattr(reloaded, "create_campaign"))
        self.assertEqual(len(await reloaded.history(GROUP, MEMBER)), 1)

    async def test_only_real_group_owner_or_configured_maintainer_can_manage(self):
        for user_id in [MEMBER, ADMIN]:
            for text in [f"查询网站账号{MEMBER}",
                         f"发放网站道具{MEMBER} {ITEM} 1 永久 op1", "网站道具"]:
                with self.subTest(user_id=user_id, text=text), self.assertRaises(InputError):
                    await self.execute(text, user_id)
        self.assertEqual(self.requests, [])
        await self.execute("网站道具", MAINTAINER)
        await self.execute(f"查询网站账号{MEMBER}", OWNER)
        self.bot.get_group_member_info.side_effect = RuntimeError("unavailable")
        with self.assertRaises(InputError):
            await self.execute("网站道具", MAINTAINER)

    async def test_website_campaign_updates_are_read_live_and_cross_group_data_is_rejected(self):
        await self.create()
        self.assertIn("event1", await self.execute("网站活动", MEMBER))
        self.campaigns["event1"]["enabled"] = False
        self.assertIn("停用", await self.execute("网站活动", MEMBER))
        self.campaigns["event1"]["enabled"] = True
        self.assertIn("开启", await self.execute("网站活动", MEMBER))
        with patch.object(self.api, "request", AsyncMock(return_value=dict(schema_version=1, campaigns=[
            dict(self.campaigns["event1"], group_id="9999")
        ]))):
            with self.assertRaises(Exception) as caught:
                await self.service.campaigns(GROUP)
            self.assertEqual(caught.exception.code, "invalid_response")

    async def test_concurrent_claims_and_pause_resume_do_not_reset_receipt(self):
        await self.create()
        self.bound.add(MEMBER)
        replies = await asyncio.gather(*(self.claim() for _ in range(4)))
        self.assertTrue(all("已到账" in reply for reply in replies))
        self.assertEqual(len(self.receipts), 1)
        self.assertEqual(len(await self.store.history(GROUP, MEMBER)), 1)
        self.campaigns["event1"]["enabled"] = False
        self.assertIn("已到账", await self.claim())
        self.campaigns["event1"]["enabled"] = True
        self.assertIn("已到账", await self.claim())
        self.assertEqual(len(self.receipts), 1)

    async def test_unbound_rewards_are_retained_and_delivered_after_binding_and_restart(self):
        await self.create()
        self.assertIn("绑定后自动补发", await self.claim())
        self.bound.add(MEMBER)
        restarted = RewardService(ScheduleClient(self.configuration, self.client), RewardStore(Database(self.path)))
        ready = await restarted.store.ready(int(time.time()) + 61)
        self.assertEqual(len(ready), 1)
        self.assertEqual((await restarted.deliver(ready[0]))["status"], "sent")
        self.assertEqual(len(self.receipts), 1)
        self.assertIn("已到账", await self.claim())

    async def test_manual_grants_accept_qq_and_mentions_and_deduplicate_separate_messages(self):
        for suffix, mentions in [(str(MEMBER), ()), ("", (MEMBER,))]:
            text = f"发放网站道具{suffix} {ITEM} 3 永久 grant1"
            result = await self.execute(text, mentions=mentions)
            self.assertIn("奖励已保留", result)
        self.assertEqual(len(await self.store.history(GROUP, MEMBER)), 1)
        self.bound.add(MEMBER)
        self.assertIn("已到账", await self.execute(f"发放网站道具{MEMBER} {ITEM} 3 永久 grant1"))
        self.catalog.clear()
        self.assertIn("已到账", await self.execute(f"发放网站道具{MEMBER} {ITEM} 3 永久 grant1"))
        self.assertEqual(len(self.receipts), 1)
        for text in [f"发放网站道具{MEMBER} {ITEM} 4 永久 grant1", f"发放网站道具{ADMIN} {ITEM} 3 永久 grant1"]:
            with self.assertRaises(InputError):
                await self.execute(text)

    async def test_manual_grant_retries_compare_normalized_amounts(self):
        self.bound.add(MEMBER)
        for quantity, days in [("02", "030"), ("02", "030"), ("2", "30")]:
            reply = await self.execute(f"发放网站道具{MEMBER} {ITEM} {quantity} {days} grant1")
            self.assertIn("已到账", reply)
        self.assertEqual(len(self.receipts), 1)
        self.assertEqual(len(await self.store.history(GROUP, MEMBER)), 1)

    async def test_single_targets_reject_multiple_mixed_and_duplicate_mentions(self):
        for mentions, prefix in [((MEMBER, ADMIN), ""), ((MEMBER, MEMBER), ""), ((MEMBER,), str(MEMBER))]:
            for word, rest in [("查询网站账号", ""), ("发放网站道具", f" {ITEM} 1 永久 grant1")]:
                with self.subTest(mentions=mentions, word=word), self.assertRaises(InputError):
                    await self.execute(word + prefix + rest, mentions=mentions)
        for text in [f"查询网站账号{MEMBER} {ADMIN}", "查询网站账号111111111"]:
            with self.assertRaises(InputError):
                await self.execute(text)
        self.assertEqual(self.requests, [])

    async def test_account_id_query_accepts_qq_and_mention_and_never_returns_email(self):
        for suffix, mentions in [(str(MEMBER), ()), ("", (MEMBER,))]:
            result = await self.execute("查询网站账号" + suffix, mentions=mentions)
            self.assertIn("website-user", result)
            self.assertNotIn("@", result)
        self.assertTrue(all(path.endswith("/member-account") for path, _body in self.requests))

    async def test_transient_failure_and_lost_response_keep_original_payload(self):
        await self.create()
        self.bound.add(MEMBER)
        self.failures = [(503, "service_unavailable")]
        await self.claim()
        row = (await self.store.history(GROUP, MEMBER))[0]
        self.assertEqual(row["status"], "pending")
        payload = json.loads(row["payload"])
        self.receipts[row["id"]] = dict(schema_version=1, delivery_id=row["id"], user_id="original-user", grant_id="original-grant")
        result = await self.service.deliver(row)
        self.assertEqual(result["website_user_id"], "original-user")
        self.assertEqual(json.loads(result["payload"]), payload)
        self.assertEqual(len(self.receipts), 1)

    async def test_permanent_error_waits_for_manual_retry_and_rate_limit_is_deferred(self):
        await self.create()
        self.bound.add(MEMBER)
        self.failures = [(409, "item_issuance_disabled")]
        await self.claim()
        row = (await self.store.history(GROUP, MEMBER))[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(await self.store.ready(int(time.time()) + 100000), [])
        self.assertIn("已到账", await self.execute("补发网站奖励", MEMBER))
        await self.create(campaign_id="event2")
        self.failures = [(429, "rate_limited")]
        await self.claim(campaign_id="event2")
        row = await self.store.delivery(f"claim:{GROUP}:event2:{MEMBER}")
        self.assertEqual(row["status"], "pending")
        self.assertGreater(row["next_attempt_at"], int(time.time()))

    async def test_gift_pack_version_is_snapshotted_before_later_catalog_changes(self):
        await self.create(campaign_id="gift1", item_code="gift_pack_test", gift_pack_version_id="gift-v1")
        self.catalog[1]["gift_pack_version_id"] = "gift-v2"
        await self.claim(campaign_id="gift1")
        row = (await self.store.history(GROUP, MEMBER))[0]
        self.assertEqual(json.loads(row["payload"])["gift_pack_version_id"], "gift-v1")
        self.assertNotIn("创建网站活动", commands.COMMANDS)

    async def test_handler_limits_scope_response_blocks_and_help_by_actual_role(self):
        for enabled, group, allowed in [(False, GROUP, True), (True, 9999, True), (True, GROUP, False)]:
            with (patch.object(commands, "plugin_config", config(website_notifications_enabled=enabled)),
                  patch.object(commands, "reward_service", self.service),
                  patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=allowed))):
                await commands.handle_reward_command(self.bot, event("网站活动", group_id=group))
        self.bot.send.assert_not_awaited()
        for user, visible in [(MEMBER, False), (MAINTAINER, True), (OWNER, True), (ADMIN, False)]:
            message_event = event("帮助 发放网站道具", user)
            with (patch.object(commands, "plugin_config", self.configuration),
                  patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=True))):
                await commands.handle_reward_command(self.bot, message_event)
            self.assertTrue(getattr(message_event, "_website_rewards_handled"))
            message = str(self.bot.send.call_args.args[1])
            self.assertEqual("<发放编号>" in message, visible)

    async def test_binding_triggers_pending_delivery_without_notification_opt_in(self):
        await self.create()
        await self.claim()
        self.bound.add(MEMBER)
        self.requests.clear()
        with patch.object(commands, "reward_service", self.service):
            await commands.retry_bound_rewards(MEMBER)
        self.assertEqual(self.requests, [])
        ready = await self.store.ready(int(time.time()))
        self.assertEqual(len(ready), 1)
        await self.service.deliver(ready[0])
        self.assertEqual((await self.store.history(GROUP, MEMBER))[0]["status"], "sent")
        self.assertEqual(len(self.receipts), 1)

    async def test_group_verification_uses_sender_and_group_without_sending_any_reply(self):
        for text in ["网站绑定确认 A1B2C3-D4E5F6", "网站绑定确认a1b2c3-d4e5f6"]:
            message_event = event(text)
            with patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service):
                await commands.handle_reward_command(self.bot, message_event)
            self.assertTrue(getattr(message_event, "_website_rewards_handled"))
            self.assertEqual(self.requests[-1][1], dict(action="message", code="A1B2C3-D4E5F6", qq_number=str(MEMBER),
                group_id=str(GROUP), joined_at=self.members[MEMBER].join_time))
            self.bot.recall_group_message.assert_awaited_with(group_id=GROUP, message_seq=7)
        self.assertEqual(self.bot.recall_group_message.await_count, 2)
        await self.database.save_messages([dict(bot_id=99, group_id=GROUP, sender_id=MEMBER, message_seq=7,
            event_time=1, plaintext="网站绑定确认 A1B2C3-D4E5F6", segments_json="[]")])
        archived = await self.database.fetch_messages(group_id=GROUP, start_time=0, end_time=2, limit=10)
        self.assertEqual(archived[0]["recalled"], 1)
        self.bot.send.assert_not_awaited()
        self.bot.get_group_member_info.side_effect = RuntimeError("offline")
        with patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service):
            await commands.handle_reward_command(self.bot, event("网站绑定确认 A1B2C3-D4E5F6"))
            await commands.handle_reward_command(self.bot, event("网站绑定确认 A1B2C3-D4E5F6", group_id=9999))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.bot.recall_group_message.await_count, 3)
        self.bot.send.assert_not_awaited()

    async def test_recall_failure_keeps_verification_working_without_marking_archive(self):
        self.bot.recall_group_message.side_effect = RuntimeError("permission denied")
        with patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service):
            await commands.handle_reward_command(self.bot, event("网站绑定确认 A1B2C3-D4E5F6"))
        self.bot.recall_group_message.assert_awaited_once_with(group_id=GROUP, message_seq=7)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(await self.store.ready_verifications(int(time.time())), [])
        markers = await self.database._read(lambda connection: connection.execute("SELECT count(*) FROM message_recalls").fetchone()[0])
        self.assertEqual(markers, 0)
        self.bot.send.assert_not_awaited()

    async def test_archive_failure_after_recall_keeps_verification_working(self):
        with (patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service),
              patch.object(self.database, "mark_recalled", AsyncMock(side_effect=RuntimeError("archive unavailable")))):
            await commands.handle_reward_command(self.bot, event("网站绑定确认 A1B2C3-D4E5F6"))
        self.bot.recall_group_message.assert_awaited_once_with(group_id=GROUP, message_seq=7)
        self.assertEqual(len(self.requests), 1)
        self.bot.send.assert_not_awaited()

    async def test_verification_is_retained_before_recall_and_not_recalled_if_retention_fails(self):
        async def recall(**kwargs):
            rows = await self.database._read(lambda connection: list(connection.execute(
                "SELECT code, group_id, user_id FROM website_verification_messages"
            )))
            self.assertEqual([tuple(row) for row in rows], [("A1B2C3-D4E5F6", GROUP, MEMBER)])
            self.assertEqual(self.requests, [])

        self.bot.recall_group_message.side_effect = recall
        with patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service):
            await commands.handle_reward_command(self.bot, event("网站绑定确认 A1B2C3-D4E5F6"))
        self.bot.recall_group_message.assert_awaited_once_with(group_id=GROUP, message_seq=7)
        self.bot.recall_group_message.reset_mock()
        with (patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service),
              patch.object(self.store, "retain_verification", AsyncMock(side_effect=RuntimeError("disk full")))):
            await commands.handle_reward_command(self.bot, event("网站绑定确认 ABCDEF-123456"))
        self.bot.recall_group_message.assert_not_awaited()
        self.assertEqual(len(self.requests), 1)
        self.bot.send.assert_not_awaited()

    async def test_unrecognized_messages_and_disabled_groups_are_not_recalled(self):
        cases = [("网站绑定确认排行榜", self.configuration, GROUP),
                 ("网站绑定确认 A1B2C3-D4E5F6 extra", self.configuration, GROUP),
                 ("网站绑定确认 A1B2C3-D4E5F6", self.configuration, 9999),
                 ("网站绑定确认 A1B2C3-D4E5F6", config(website_notifications_enabled=False), GROUP)]
        for text, configuration, group in cases:
            with (patch.object(commands, "plugin_config", configuration), patch.object(commands, "reward_service", self.service)):
                await commands.handle_reward_command(self.bot, event(text, group_id=group))
        self.bot.recall_group_message.assert_not_awaited()
        self.assertEqual(self.requests, [])
        self.bot.send.assert_not_awaited()

    async def test_silent_proof_survives_rate_limit_and_restart_and_cleans_expired_messages(self):
        now = int(time.time())
        with (patch.object(commands, "plugin_config", self.configuration), patch.object(commands, "reward_service", self.service),
              patch.object(self.api, "request", AsyncMock(side_effect=ScheduleApiError(429, "rate_limited", retry_after=60)))):
            await commands.handle_reward_command(self.bot, event("网站绑定确认 A1B2C3-D4E5F6"))
        self.assertEqual(self.requests, [])
        self.bot.recall_group_message.assert_awaited_once_with(group_id=GROUP, message_seq=7)
        restarted = RewardStore(Database(self.path))
        self.assertEqual(await restarted.ready_verifications(now + 30), [])
        with patch("time.time", return_value=now + 61):
            await process_verification_messages(self.api, restarted, self.bot)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(await restarted.ready_verifications(now + 100), [])
        await restarted.retain_verification("ABCDEF-123456", GROUP, MEMBER, now - 600)
        self.assertEqual(await restarted.ready_verifications(now), [])
        remaining = await self.database._read(lambda connection: connection.execute("SELECT count(*) FROM website_verification_messages").fetchone()[0])
        self.assertEqual(remaining, 0)
        self.bot.recall_group_message.assert_awaited_once_with(group_id=GROUP, message_seq=7)
        self.bot.send.assert_not_awaited()

    async def test_membership_queue_uses_live_member_info_and_skips_other_groups(self):
        self.web_checks = [dict(id="00000000-0000-4000-8000-000000000001", qq_number=str(MEMBER), group_id=str(GROUP)),
                           dict(id="00000000-0000-4000-8000-000000000002", qq_number=str(MEMBER), group_id="9999")]
        await poll_membership_checks(self.api, self.bot)
        posts = [body for _path, body in self.requests if body]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0], dict(action="membership", verification_id=self.web_checks[0]["id"],
            qq_number=str(MEMBER), group_id=str(GROUP), member=True, joined_at=self.members[MEMBER].join_time))
        self.bot.send.assert_not_awaited()
        self.bot.get_group_member_info.side_effect = RuntimeError("temporary")
        await poll_membership_checks(self.api, self.bot)
        self.assertEqual(len([body for _path, body in self.requests if body]), 1)

    def test_verification_parser_and_help_scope(self):
        self.assertEqual(verification_code("网站绑定确认 A1B2C3-D4E5F6"), verification_code("网站绑定确认a1b2c3-d4e5f6"))
        for text in ["网站绑定确认排行榜", "网站绑定确认A1B2C3-D4E5F6extra", "网站绑定确认", "网站绑定确认 123"]:
            self.assertIsNone(verification_code(text))
        self.assertEqual(HELP_CATEGORY_BY_WORD["网站绑定确认"], "网站奖励")
        self.assertIn("自动撤回", build_help_text("member", management_entry=False, topic="网站绑定确认", website_rewards_available=True))
        self.assertNotIn("网站绑定确认", build_help_text("member", management_entry=False, website_rewards_available=False))

    async def test_schedule_lifecycle_shares_api_budget_and_stops_reward_task(self):
        with patch.object(schedule, "schedule_service", None), patch.object(schedule, "schedule_task", None):
            try:
                await schedule.start_website_schedule(self.configuration, self.database, self.client)
                self.assertIs(commands.reward_service.api, schedule.schedule_service.api)
                self.assertIsNotNone(commands.reward_task)
            finally:
                await schedule.stop_website_schedule()
        self.assertIsNone(commands.reward_task)
        self.assertIsNone(commands.reward_service)
