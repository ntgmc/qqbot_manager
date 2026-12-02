from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from plugins.arknights_reminders.config import Config
from plugins.arknights_reminders.client import PrtsClient, ReminderSourceError
from plugins.arknights_reminders import runtime as reminder_runtime
from plugins.arknights_reminders.commands import (
    _handle_admin_command,
    _handle_member_command,
    _recognized_command,
    reminder_command_rule,
)
from plugins.arknights_reminders.database import ReminderDatabase
from plugins.arknights_reminders.models import (
    CATEGORIES,
    DEFAULT_LEAD_SECONDS,
    LEAD_PRESETS,
    Delivery,
    OfficialNewsItem,
    SourceObservation,
    SyncSummary,
    canonical_event_key,
)
from plugins.arknights_reminders.parsing import (
    extract_prts_announcement_title,
    parse_deadline_from_text,
    parse_official_article,
    parse_official_news_list,
    parse_prts_announcement,
    parse_prts_ask,
    parse_prts_yellow_shop_rotations,
)
from plugins.arknights_reminders.service import (
    DELIVERY_SCHEDULE_REVISION,
    ReminderService,
    _scheduled_at,
)
from plugins.arknights_reminders.today import build_today_text
from plugins.bot_core.interaction import build_help_text


class DummySourceClient:
    pass


class PrtsClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_failure_reports_status(self) -> None:
        config = Config(arknights_reminder_request_retries=0)
        transport = httpx.MockTransport(
            lambda request: httpx.Response(503, text="Backend fetch failed")
        )
        async with httpx.AsyncClient(transport=transport) as http_client:
            with self.assertRaises(ReminderSourceError):
                await PrtsClient(config, http_client).fetch_activities()

    async def test_api_failure_reports_error_code(self) -> None:
        config = Config(arknights_reminder_request_retries=0)
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"error": {"code": "maxlag"}})
        )
        async with httpx.AsyncClient(transport=transport) as http_client:
            with self.assertRaises(ReminderSourceError):
                await PrtsClient(config, http_client).fetch_activities()

    async def test_503_respects_retry_after_and_recovers(self) -> None:
        config = Config(arknights_reminder_request_retries=1)
        responses = iter(
            (
                httpx.Response(503, headers={"Retry-After": "5"}),
                httpx.Response(200, json={"query": {"results": {}}}),
            )
        )
        transport = httpx.MockTransport(lambda request: next(responses))
        async with httpx.AsyncClient(transport=transport) as http_client:
            with patch(
                "plugins.arknights_reminders.client.asyncio.sleep", new_callable=AsyncMock
            ) as sleep:
                result = await PrtsClient(config, http_client).fetch_activities()

        self.assertEqual(result, {"query": {"results": {}}})
        sleep.assert_awaited_once_with(5)


YELLOW_SHOP_POOL_WIKITEXT = """
==常驻标准寻访==
{|class="wikitable"
|-
|191
|[[文件:干员轮换卡池191.png|link=寻访模拟/干员轮换卡池191]]
|2026-08-13 04:00~<br/>2026-08-27 03:59
|{{干员头像|逻各斯|shop=1}}{{干员头像|鸿雪}}
|{{干员头像|晓歌|shop=1}}{{干员头像|铎铃}}{{干员头像|撷英调香师}}
|}
==常驻中坚寻访&中坚甄选==
{|class="wikitable"
|-
|72
|[[文件:中坚干员轮换卡池72.jpg|link=寻访模拟/中坚干员轮换卡池72]]
|2026-08-06 04:00~<br/>2026-08-20 03:59
|{{干员头像|远牙|shop2=1}}{{干员头像|森蚺}}
|{{干员头像|雷蛇|shop2=1}}{{干员头像|巫恋}}{{干员头像|崖心}}
|}
==新人特惠寻访==
"""


class ConfigTests(unittest.TestCase):
    def test_plugin_scope_is_not_environment_configurable(self) -> None:
        self.assertNotIn("arknights_reminders_enabled", Config.model_fields)
        self.assertNotIn("arknights_reminder_group_ids", Config.model_fields)

    def test_local_http_and_limits_are_validated(self) -> None:
        config = Config(
            arknights_prts_api_url="http://localhost:8080/api.php/",
            arknights_reminder_max_mentions_per_message=2,
        )
        self.assertEqual(config.arknights_prts_api_url, "http://localhost:8080/api.php")
        self.assertEqual(config.arknights_reminder_max_mentions_per_message, 2)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabling_last_group_cancels_pending_deliveries(self) -> None:
        service = SimpleNamespace(cancel_refresh=AsyncMock())
        with (
            patch.object(reminder_runtime, "reminder_service", service),
            patch.object(reminder_runtime, "http_client", None),
            patch.object(reminder_runtime, "refresh_loop_task", None),
            patch.object(reminder_runtime, "dispatch_loop_task", None),
            patch.object(
                reminder_runtime.plugin_settings,
                "group_ids",
                return_value=set(),
            ),
            patch.object(
                reminder_runtime.plugin_settings,
                "allowed_group_ids",
                return_value={2_101},
            ),
            patch.object(
                reminder_runtime.database,
                "cancel_pending_deliveries",
                AsyncMock(),
            ) as cancel_deliveries,
        ):
            await reminder_runtime.sync_arknights_reminders()

            cancel_deliveries.assert_awaited_once_with(group_id=2_101)
            service.cancel_refresh.assert_awaited_once()
            self.assertIsNone(reminder_runtime.reminder_service)


class ParsingTests(unittest.TestCase):
    def test_disabled_group_does_not_match_reminder_command(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 9_999,
                "time": 1,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 1,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        MessageSegment.mention(9_999).dump(),
                        MessageSegment.text("提醒 列表").dump(),
                    ],
                },
            }
        )
        with (
            patch(
                "plugins.arknights_reminders.commands.response_blocks.allows_response",
                AsyncMock(return_value=True),
            ),
            patch(
                "plugins.arknights_reminders.commands.plugin_settings.group_ids",
                return_value={2_102},
            ),
            patch(
                "plugins.arknights_reminders.commands.plugin_settings.is_enabled",
                return_value=False,
            ),
        ):
            matched = asyncio.run(
                reminder_command_rule(
                    SimpleNamespace(self_id="9999"),
                    event,
                    {},
                )
            )

        self.assertFalse(matched)

    def test_prts_ask_creates_activity_and_exchange_deadlines(self) -> None:
        payload = {
            "query": {
                "results": {
                    "直到大地变成一颗酸橙": {
                        "fulltext": "直到大地变成一颗酸橙",
                        "fullurl": "//prts.wiki/w/test",
                        "printouts": {
                            "活动开始时间cn": [{"timestamp": "1785585600"}],
                            "活动结束时间": [{"timestamp": "1787342340"}],
                            "兑换结束时间": [{"timestamp": "1787947140"}],
                        },
                    }
                }
            }
        }
        activities, observations = parse_prts_ask(payload)
        self.assertEqual(len(activities), 1)
        self.assertEqual(
            {observation.category for observation in observations},
            {"活动关卡", "活动商店"},
        )
        self.assertTrue(all(item.source_url.startswith("https://") for item in observations))

    def test_announcement_link_and_deadline_categories(self) -> None:
        wikitext = """
{{活动信息
|活动开始时间=2026-08-01 12:00
|公告=夏活2026/活动公告#夏日嘉年华活动 Part.1
}}
==「夏日嘉年华」，SideStory「直到大地变成一颗酸橙」活动开启==
活动说明：活动期间将开放「直到大地变成一颗酸橙」活动，玩家可通过活动关卡作战、安洁莉娜的旅行小记、活动任务以及活动商店来获取活动奖励
'''活动时间：'''08月01日 12:00 - 08月22日 03:59
开放关卡：【驶向大地尽头】
'''开放时间：'''08月01日 12:00 - 08月22日 03:59
开放关卡：【踏上归家长途】
'''开放时间：'''08月01日 12:00 - 08月22日 03:59
'''【旅行者的背包】'''
'''开放时间：'''08月01日 12:00 - 08月29日 03:59
==「夏日嘉年华」，【车辙与风的归所】限定寻访开启==
◆新增干员【时隙】仅在本次「直到大地变成一颗酸橙」活动中获取，暂不加入【车辙与风的归所】、任何【标准寻访】及【中坚寻访】
'''活动时间：'''08月01日 12:00 - 08月15日 03:59
'''寻访数据契约交换所开启时间：'''08月01日 12:00 - 08月18日 03:59
==「夏日嘉年华」，特别登录活动开启==
'''[搭车漫游寻访凭证]'''
◆[搭车漫游寻访凭证] 过期时间为：08月15日03:59
==「夏日嘉年华」，限定寻访每日赠送==
'''活动时间：'''08月01日 12:00 - 08月15日 03:59
==「夏日嘉年华」新干员登场，信赖获取提升==
◆新增干员【时隙】仅在本次「直到大地变成一颗酸橙」活动中获取，暂不加入【车辙与风的归所】、任何【标准寻访】及【中坚寻访】
◆08月01日 12:00 - 08月22日 03:59期间以上新增干员在活动关卡内信赖获取提升
"""
        self.assertEqual(
            extract_prts_announcement_title(wikitext),
            "夏活2026/活动公告#夏日嘉年华活动 Part.1",
        )
        observations = parse_prts_announcement(
            page_title="夏活2026/活动公告",
            wikitext=wikitext,
            activity_key="夏活2026",
            revision="410371",
            reference_at=int(
                datetime(2026, 8, 1, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
            ),
            timezone_name="Asia/Shanghai",
            api_url="https://prts.wiki/api.php",
        )
        categories = {observation.category for observation in observations}
        self.assertIn("活动商店", categories)
        self.assertIn("寻访", categories)
        self.assertIn("寻访交换所", categories)
        self.assertIn("限时物品", categories)
        self.assertIn("免费寻访", categories)
        shops = [item for item in observations if item.category == "活动商店"]
        stages = [item for item in observations if item.category == "活动关卡"]
        searches = [item for item in observations if item.category == "寻访"]
        exchanges = [
            item for item in observations if item.category == "寻访交换所"
        ]
        self.assertEqual(len(shops), 1)
        self.assertEqual(len(stages), 1)
        self.assertEqual(len(searches), 1)
        self.assertEqual(len(exchanges), 1)
        self.assertEqual(
            datetime.fromtimestamp(
                shops[0].deadline_at, ZoneInfo("Asia/Shanghai")
            ).strftime("%m-%d %H:%M"),
            "08-29 03:59",
        )
        self.assertEqual(stages[0].title, "直到大地变成一颗酸橙活动关卡")
        self.assertNotIn("新增干员", searches[0].title)
        self.assertNotIn("新增干员", exchanges[0].title)

    def test_deadline_parser_handles_cross_year(self) -> None:
        reference = int(
            datetime(2026, 12, 20, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        )
        result = parse_deadline_from_text(
            "活动时间：12月24日 16:00 - 01月07日 03:59",
            reference_at=reference,
            timezone_name="Asia/Shanghai",
        )
        parsed = datetime.fromtimestamp(result or 0, ZoneInfo("Asia/Shanghai"))
        self.assertEqual((parsed.year, parsed.month, parsed.day), (2027, 1, 7))

    def test_yellow_shop_extracts_standard_and_kernel_operators(self) -> None:
        observations = parse_prts_yellow_shop_rotations(
            wikitext=YELLOW_SHOP_POOL_WIKITEXT,
            revision="191",
            timezone_name="Asia/Shanghai",
            api_url="https://prts.wiki/api.php",
        )
        self.assertEqual(len(observations), 2)
        standard = next(row for row in observations if "（标准）" in row.title)
        kernel = next(row for row in observations if "（中坚）" in row.title)
        self.assertTrue(all(row.category == "黄票商店" for row in observations))
        self.assertEqual(standard.title, "180黄票干员刷新（标准）：逻各斯")
        self.assertNotIn("鸿雪", standard.title)
        self.assertEqual(kernel.title, "180黄票干员刷新（中坚）：远牙")
        for row in observations:
            self.assertNotIn("高级凭证区", row.section_key)
            self.assertNotIn("高级凭证区", row.body)
        self.assertNotIn("森蚺", kernel.title)
        self.assertEqual(
            datetime.fromtimestamp(
                standard.deadline_at, ZoneInfo("Asia/Shanghai")
            ),
            datetime(2026, 8, 27, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        self.assertEqual(
            datetime.fromtimestamp(
                kernel.deadline_at, ZoneInfo("Asia/Shanghai")
            ),
            datetime(2026, 8, 20, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        )

    def test_official_hydration_and_article_html(self) -> None:
        list_html = (
            '<script>self.__next_f.push([1,"{\\"cid\\":\\"8571\\",'
            '\\"title\\":\\"[活动预告]夏日嘉年华限时活动即将开启\\",'
            '\\"displayTime\\":1784982000}"])</script>'
        )
        items = parse_official_news_list(list_html, "https://ak.example/news")
        self.assertEqual([item.article_id for item in items], ["8571"])
        article = """
        <html><body>
        <h2>【车辙与风的归所】限定寻访开启</h2>
        <p><strong>活动时间：</strong>08月01日 12:00 - 08月15日 03:59</p>
        <h2>限定寻访每日赠送</h2>
        <p><strong>活动时间：</strong>08月01日 12:00 - 08月15日 03:59</p>
        </body></html>
        """
        observations = parse_official_article(
            article,
            item=OfficialNewsItem(
                "8571",
                "夏日嘉年华",
                int(datetime(2026, 7, 25, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()),
                "https://ak.example/news/8571",
            ),
            timezone_name="Asia/Shanghai",
        )
        self.assertEqual(
            {observation.category for observation in observations},
            {"寻访", "免费寻访"},
        )


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = ReminderDatabase(Path(self.temporary.name) / "reminders.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    async def test_admin_lists_all_event_states_and_subscriptions(self) -> None:
        now = int(time.time())
        active = await self.database.create_manual_event(
            canonical_key="active-event",
            title="进行中",
            category="活动商店",
            body="测试",
            deadline_at=now + 10_000,
            scope_group_id=None,
        )
        paused = await self.database.create_manual_event(
            canonical_key="paused-event",
            title="已暂停",
            category="活动关卡",
            body="测试",
            deadline_at=now + 20_000,
            scope_group_id=2_101,
        )
        expired = await self.database.create_manual_event(
            canonical_key="expired-event",
            title="已过期",
            category="自定义",
            body="测试",
            deadline_at=now - 1,
            scope_group_id=None,
        )
        await self.database.set_event_status(paused.id, "paused")
        await self.database.set_event_status(expired.id, "expired")
        await self.database.set_category_subscription(
            2_101, 10, "活动商店", (86_400, 3_600)
        )

        events = await self.database.list_admin_events()
        subscriptions = await self.database.list_subscriptions()

        self.assertEqual(
            {item.id: item.status for item in events},
            {active.id: "active", paused.id: "paused", expired.id: "expired"},
        )
        self.assertEqual(
            subscriptions,
            [
                {
                    "group_id": 2_101,
                    "user_id": 10,
                    "category": "活动商店",
                    "lead_times": (3_600, 86_400),
                    "updated_at": subscriptions[0]["updated_at"],
                }
            ],
        )

    async def test_event_preferences_migrate_to_category_subscriptions(self) -> None:
        now = int(time.time())
        first = await self.database.create_manual_event(
            canonical_key="event-one",
            title="测试活动商店",
            category="活动商店",
            body="及时兑换",
            deadline_at=now + 10_000,
            scope_group_id=None,
        )
        second = await self.database.create_manual_event(
            canonical_key="event-two",
            title="后续活动商店",
            category="活动商店",
            body="及时兑换",
            deadline_at=now + 20_000,
            scope_group_id=None,
        )
        await self.database.set_category_subscription(2_101, 11, "活动商店", (86_400,))
        await self.database.set_category_subscription(2_101, 12, "活动商店", (86_400,))

        def insert_legacy_preferences(connection):
            connection.executemany(
                """
                INSERT INTO event_preferences(
                    group_id, user_id, event_id, mode,
                    lead_times_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    (2_101, 11, first.id, "mute", "[]", now),
                    (2_101, 12, first.id, "subscribe", "[3600]", now),
                    (2_101, 13, first.id, "subscribe", "[43200]", now),
                ),
            )

        await self.database._write(insert_legacy_preferences)
        self.assertTrue(await self.database.initialize())

        expected = {
            11: (86_400,),
            12: (3_600, 86_400),
            13: (43_200,),
        }
        for event in (first, second):
            subscribers = await self.database.effective_subscribers(
                event, {2_101, 2_102}
            )
            self.assertEqual(subscribers[2_101], expected)
            self.assertEqual(subscribers[2_102], {})

        def count_preferences(connection):
            return int(
                connection.execute("SELECT COUNT(*) FROM event_preferences").fetchone()[0]
            )

        self.assertEqual(await self.database._read(count_preferences), 0)

    async def test_effective_subscribers_ignore_legacy_event_preferences(self) -> None:
        now = int(time.time())
        event = await self.database.create_manual_event(
            canonical_key="category-only",
            title="分类订阅测试",
            category="活动商店",
            body="及时兑换",
            deadline_at=now + 10_000,
            scope_group_id=None,
        )
        await self.database.set_category_subscription(2_101, 10, "活动商店", (86_400,))

        def insert_legacy_mute(connection):
            connection.execute(
                """
                INSERT INTO event_preferences(
                    group_id, user_id, event_id, mode,
                    lead_times_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (2_101, 10, event.id, "mute", "[]", now),
            )

        await self.database._write(insert_legacy_mute)
        subscribers = await self.database.effective_subscribers(event, {2_101})
        self.assertEqual(subscribers[2_101], {10: (86_400,)})

    async def test_claim_keeps_only_latest_missed_lead_per_user(self) -> None:
        now = int(time.time())
        event = await self.database.create_manual_event(
            canonical_key="event-two",
            title="测试截止",
            category="自定义",
            body="测试",
            deadline_at=now + 1_800,
            scope_group_id=None,
        )
        await self.database.insert_deliveries(
            event.id,
            (
                (2_101, 10, 7_200, now - 5_400),
                (2_101, 10, 3_600, now - 1_800),
            ),
        )
        batches = await self.database.claim_due_deliveries(
            now=now, grace_seconds=7_200
        )
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0].deliveries), 1)
        self.assertEqual(batches[0].lead_seconds, 3_600)

    async def test_failed_delivery_uses_all_retry_delays(self) -> None:
        now = int(time.time())
        event = await self.database.create_manual_event(
            canonical_key="retry-event",
            title="重试测试",
            category="自定义",
            body="测试",
            deadline_at=now + 100_000,
            scope_group_id=None,
        )
        delivery = Delivery(
            id=1,
            event_id=event.id,
            group_id=2_101,
            user_id=10,
            lead_seconds=3_600,
            scheduled_at=now,
            attempts=3,
            deadline_at=event.deadline_at,
        )
        await self.database.insert_deliveries(
            event.id,
            ((delivery.group_id, delivery.user_id, delivery.lead_seconds, now),),
        )
        final = await self.database.mark_deliveries_failed(
            (delivery,), now=now, error="send:RuntimeError"
        )
        self.assertEqual(final, 0)

        def read_retry(connection):
            return dict(
                connection.execute(
                    "SELECT status, attempts, next_attempt_at FROM deliveries"
                ).fetchone()
            )

        row = await self.database._read(read_retry)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 4)
        self.assertEqual(row["next_attempt_at"], now + 1_800)

    async def test_pruning_stale_page_observation_expires_auto_event(self) -> None:
        now = int(time.time())
        observation = SourceObservation(
            "official:old-shop",
            "old-shop",
            "official",
            "测试活动",
            "测试公告",
            "old",
            "活动商店",
            "错误活动说明",
            "错误活动说明 · 活动商店",
            "及时兑换",
            now + 10_000,
            "https://ak.example/news/1",
            "活动时间",
            "high",
        )
        await self.database.upsert_observation(observation)
        event = await self.database.create_manual_event(
            canonical_key=observation.canonical_key,
            title=observation.title,
            category=observation.category,
            body=observation.body,
            deadline_at=observation.deadline_at,
            scope_group_id=None,
            source_kind="official",
            source_url=observation.source_url,
            manual_locked=False,
        )
        await self.database.insert_deliveries(
            event.id, ((2_101, 10, 3_600, now + 6_400),)
        )

        removed = await self.database.prune_page_observations(
            source="official",
            page_title="测试公告",
            retained_source_keys={"official:new-shop"},
        )

        refreshed = await self.database.get_event(event.id)
        self.assertEqual(removed, 1)
        assert refreshed is not None
        self.assertEqual(refreshed.status, "expired")

        def read_delivery(connection):
            return str(
                connection.execute(
                    "SELECT status FROM deliveries WHERE event_id = ?", (event.id,)
                ).fetchone()["status"]
            )

        self.assertEqual(await self.database._read(read_delivery), "cancelled")


class ScheduleTests(unittest.TestCase):
    def test_presets_avoid_night_and_preserve_daytime(self) -> None:
        zone = ZoneInfo("Asia/Shanghai")
        cases = (
            ("2026-08-20 04:00", "7天", "2026-08-12 21:00"),
            ("2026-08-20 04:00", "3天", "2026-08-16 21:00"),
            ("2026-08-20 04:00", "1天", "2026-08-18 21:00"),
            ("2026-08-20 04:00", "12小时", "2026-08-19 16:00"),
            ("2026-08-20 04:00", "3小时", "2026-08-19 21:00"),
            ("2026-08-20 04:00", "1小时", "2026-08-19 21:00"),
            ("2026-08-20 10:00", "1小时", "2026-08-20 09:00"),
            ("2026-08-20 22:59", "1小时", "2026-08-20 21:59"),
            ("2026-08-20 23:00", "1小时", "2026-08-20 21:00"),
            ("2026-01-01 04:00", "1小时", "2025-12-31 21:00"),
        )
        for deadline, label, expected in cases:
            with self.subTest(deadline=deadline, label=label):
                timestamp = int(
                    datetime.fromisoformat(deadline).replace(tzinfo=zone).timestamp()
                )
                actual = datetime.fromtimestamp(
                    _scheduled_at(timestamp, LEAD_PRESETS[label], zone), zone
                )
                self.assertEqual(actual.strftime("%Y-%m-%d %H:%M"), expected)
                self.assertLess(actual.timestamp(), timestamp)

    def test_schedule_uses_local_timezone_across_dst_change(self) -> None:
        zone = ZoneInfo("America/New_York")
        deadline = int(datetime(2026, 11, 2, 4, tzinfo=zone).timestamp())
        scheduled = datetime.fromtimestamp(_scheduled_at(deadline, 86_400, zone), zone)
        self.assertEqual(scheduled, datetime(2026, 10, 31, 21, tzinfo=zone))


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.now = int(
            datetime(2026, 8, 15, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        )
        self.enterContext(patch(
            "plugins.arknights_reminders.service.time.time", return_value=self.now
        ))
        self.temporary = tempfile.TemporaryDirectory()
        self.plugin_groups = patch(
            "plugins.arknights_reminders.service.plugin_settings.group_ids",
            return_value={2_101},
        )
        self.plugin_groups.start()
        self.database = ReminderDatabase(Path(self.temporary.name) / "service.sqlite3")
        self.config = Config(
            arknights_reminder_database_path=Path(self.temporary.name) / "service.sqlite3",
            arknights_reminder_max_mentions_per_message=2,
        )
        self.service = ReminderService(
            self.config,
            self.database,
            DummySourceClient(),  # type: ignore[arg-type]
            DummySourceClient(),  # type: ignore[arg-type]
        )
        await self.service.initialize()

    async def asyncTearDown(self) -> None:
        self.plugin_groups.stop()
        self.temporary.cleanup()

    async def test_night_leads_merge_and_show_actual_remaining_time(self) -> None:
        zone = ZoneInfo(self.config.timezone)
        deadline = int(datetime(2026, 8, 20, 4, tzinfo=zone).timestamp())
        await self.service.subscribe_category(2_101, 10, "自定义", (10_800, 3_600))
        event = await self.service.create_manual_event(
            actor_id=2_000, title="凌晨截止", category="自定义", body="及时完成",
            deadline_at=deadline, scope_group_id=None,
        )
        await self.service.create_manual_event(
            actor_id=2_000, title="凌晨商店截止", category="自定义", body="及时兑换",
            deadline_at=deadline + 3_600, scope_group_id=None,
        )
        scheduled = int(datetime(2026, 8, 19, 21, tzinfo=zone).timestamp())
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT scheduled_at FROM deliveries WHERE event_id = ?", (event.id,)
        ).fetchall())
        self.assertEqual([row[0] for row in rows], [scheduled, scheduled])
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(return_value=[SimpleNamespace(user_id=10)]),
            send_group_message=AsyncMock(),
        )
        with patch("plugins.arknights_reminders.service.time.time", return_value=scheduled):
            self.assertEqual(await self.service.dispatch_due(bot), 2)
            self.assertEqual(await self.service.dispatch_due(bot), 0)
        bot.send_group_message.assert_awaited_once()
        message = bot.send_group_message.await_args.kwargs["message"]
        self.assertEqual(sum(segment.type == "mention" for segment in message), 1)
        text = "".join(segment.dump()["data"]["text"] for segment in message if segment.type == "text")
        self.assertIn("凌晨截止\n剩余约7小时", text)
        self.assertIn("凌晨商店截止\n剩余约8小时", text)
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT lead_seconds, status FROM deliveries WHERE event_id = ? ORDER BY lead_seconds",
            (event.id,),
        ).fetchall())
        self.assertEqual([tuple(row) for row in rows], [(3_600, "sent"), (10_800, "skipped")])
        bot.get_group_member_list.return_value.append(SimpleNamespace(user_id=11))
        with patch("plugins.arknights_reminders.service.time.time", return_value=scheduled + 1_800):
            await self.service.subscribe_category(2_101, 11, "自定义", (10_800, 3_600))
            self.assertEqual(await self.service.dispatch_due(bot), 2)
        mentions = [
            segment.dump()["data"]["user_id"]
            for segment in bot.send_group_message.await_args.kwargs["message"]
            if segment.type == "mention"
        ]
        self.assertEqual(mentions, [11])

    async def test_late_subscription_reminds_before_sleep(self) -> None:
        zone = ZoneInfo(self.config.timezone)
        now = int(datetime(2026, 8, 19, 21, 30, tzinfo=zone).timestamp())
        event = await self.database.create_manual_event(
            canonical_key="late-subscription", title="凌晨截止", category="自定义", body="及时完成",
            deadline_at=int(datetime(2026, 8, 20, 4, tzinfo=zone).timestamp()), scope_group_id=None,
        )
        with patch("plugins.arknights_reminders.service.time.time", return_value=now):
            await self.service.subscribe_category(2_101, 10, "自定义", (3_600,))
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT scheduled_at, status FROM deliveries WHERE event_id = ?", (event.id,)
        ).fetchall())
        self.assertEqual([tuple(row) for row in rows], [(now, "pending")])

    async def test_initialize_reschedules_once_and_preserves_sent_history(self) -> None:
        zone = ZoneInfo(self.config.timezone)
        deadline = int(datetime(2026, 8, 20, 4, tzinfo=zone).timestamp())
        event = await self.database.create_manual_event(
            canonical_key="old-schedule", title="旧排期", category="自定义", body="及时完成",
            deadline_at=deadline, scope_group_id=None,
        )
        await self.database.set_category_subscription(2_101, 10, "自定义", (604_800, 259_200))
        await self.database.insert_deliveries(event.id, (
            (2_101, 10, lead, deadline - lead) for lead in (604_800, 259_200)
        ))
        await self.database._write(lambda connection: connection.execute(
            "UPDATE deliveries SET status = 'sent', sent_at = ? WHERE lead_seconds = ?",
            (self.now - 86_400, 604_800),
        ))
        await self.database.set_meta("delivery_schedule_revision", "fixed")
        await self.service.initialize()
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT lead_seconds, scheduled_at, status, sent_at FROM deliveries "
            "WHERE event_id = ? ORDER BY lead_seconds", (event.id,)
        ).fetchall())
        self.assertEqual([tuple(row) for row in rows], [
            (259_200, int(datetime(2026, 8, 16, 21, tzinfo=zone).timestamp()), "pending", None),
            (604_800, deadline - 604_800, "sent", self.now - 86_400),
        ])
        self.assertEqual(
            await self.database.get_meta("delivery_schedule_revision"), DELIVERY_SCHEDULE_REVISION
        )
        with patch.object(self.service, "rebuild_event_deliveries", new_callable=AsyncMock) as rebuild:
            await self.service.initialize()
        rebuild.assert_not_awaited()

    async def test_retries_wait_until_morning_and_exclude_expired_events(self) -> None:
        zone = ZoneInfo(self.config.timezone)
        now = int(datetime(2026, 8, 19, 21, 59, tzinfo=zone).timestamp())
        self.config.arknights_reminder_catchup_grace_minutes = 1_440
        for hour in (4, 12):
            event = await self.database.create_manual_event(
                canonical_key=f"overnight-retry-{hour}", title="重试", category="自定义", body="及时完成",
                deadline_at=int(datetime(2026, 8, 20, hour, tzinfo=zone).timestamp()), scope_group_id=None,
            )
            await self.database.insert_deliveries(event.id, [(2_101, 10, 3_600, now)])
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(return_value=[SimpleNamespace(user_id=10)]),
            send_group_message=AsyncMock(side_effect=RuntimeError("send failed")),
        )
        with patch("plugins.arknights_reminders.service.time.time", return_value=now) as clock:
            self.assertEqual(await self.service.dispatch_due(bot), 0)
            self.assertEqual(bot.send_group_message.await_count, 1)
            for day, hour, minute in ((19, 22, 0), (19, 23, 0), (20, 0, 0), (20, 8, 59)):
                clock.return_value = int(datetime(2026, 8, day, hour, minute, tzinfo=zone).timestamp())
                self.assertEqual(await self.service.dispatch_due(bot), 0)
            self.assertEqual(bot.send_group_message.await_count, 1)
            clock.return_value = int(datetime(2026, 8, 20, 9, tzinfo=zone).timestamp())
            bot.send_group_message.side_effect = None
            self.assertEqual(await self.service.dispatch_due(bot), 1)
        self.assertEqual(bot.send_group_message.await_count, 2)

    async def test_prts_failure_alert_reports_http_status_without_mentions(self) -> None:
        bot = object()
        with (
            patch.object(
                self.service,
                "refresh_prts",
                AsyncMock(side_effect=ReminderSourceError("PRTS API 请求失败：HTTP 503")),
            ),
            patch.object(self.service, "_active_bot_for_alert", return_value=bot),
            patch("plugins.arknights_reminders.service.send_admin_alert", new_callable=AsyncMock) as alert,
        ):
            for _ in range(3):
                summaries = await self.service.refresh("prts")

        self.assertEqual(len(summaries[0].errors), 1)
        self.assertIn("HTTP 503", summaries[0].errors[0])
        alert.assert_awaited_once()
        args, kwargs = alert.await_args
        self.assertIs(args[0], bot)
        self.assertEqual(kwargs, {"mention_admins": False})
        self.assertIn("来源错误 1", args[1])
        self.assertNotIn("待审候选 0", args[1])

    async def test_candidate_alert_omits_zero_errors(self) -> None:
        with (
            patch.object(self.service, "refresh_prts", AsyncMock(return_value=SyncSummary("PRTS", 3, 1, 2, ()))),
            patch.object(self.service, "_active_bot_for_alert", return_value=object()),
            patch("plugins.arknights_reminders.service.send_admin_alert", AsyncMock()) as alert,
        ):
            await self.service.refresh("PRTS")
        self.assertEqual(alert.await_args.args[1], "明日方舟提醒同步完成：待审候选 2。")

    async def test_repeated_source_failure_alerts_once_until_recovery(self) -> None:
        with (
            patch.object(
                self.service,
                "refresh_prts",
                AsyncMock(side_effect=ReminderSourceError("HTTP 503")),
            ) as refresh,
            patch.object(self.service, "_active_bot_for_alert", return_value=object()),
            patch("plugins.arknights_reminders.service.send_admin_alert", new_callable=AsyncMock) as alert,
        ):
            for _ in range(6):
                await self.service.refresh("PRTS")
            self.assertEqual(alert.await_count, 1)
            refresh.side_effect = None
            refresh.return_value = SyncSummary("PRTS", 0, 0, 0, ())
            await self.service.refresh("PRTS")
            refresh.side_effect = ReminderSourceError("HTTP 503")
            for _ in range(3):
                await self.service.refresh("PRTS")
            self.assertEqual(alert.await_count, 2)

    async def test_pause_survives_restart_and_keeps_other_source_running(self) -> None:
        await self.service.set_refresh_paused("PRTS", True)
        scheduled = []
        with patch.object(self.service, "schedule_refresh", side_effect=lambda source: scheduled.append(source) or True):
            self.service.schedule_automatic_refresh()
        self.assertEqual(scheduled, ["官网"])
        restored = ReminderService(
            self.config, self.database, DummySourceClient(), DummySourceClient()
        )
        await restored.initialize()
        self.assertEqual(restored.status()["paused_sources"], ["PRTS"])
        await restored.set_refresh_paused("全部", True)
        with patch.object(restored, "schedule_refresh") as schedule:
            self.assertTrue(restored.schedule_automatic_refresh())
            schedule.assert_not_called()
        await restored.set_refresh_paused("PRTS", False)
        with patch.object(restored, "schedule_refresh", return_value=True) as schedule:
            restored.schedule_automatic_refresh()
            schedule.assert_called_once_with("PRTS")

    async def test_conflicting_observations_create_candidate(self) -> None:
        now = int(time.time())
        canonical = canonical_event_key("测试活动", "寻访", "测试寻访")
        first = SourceObservation(
            "prts:test",
            canonical,
            "prts",
            "测试活动",
            "测试公告",
            "1",
            "寻访",
            "测试寻访",
            "测试寻访",
            "寻访即将结束",
            now + 10_000,
            "https://prts.example/test",
            "活动时间",
            "high",
        )
        second = SourceObservation(
            "official:test",
            canonical,
            "official",
            "测试活动",
            "测试公告",
            "2",
            "寻访",
            "测试寻访",
            "测试寻访",
            "寻访即将结束",
            now + 20_000,
            "https://ak.example/test",
            "活动时间",
            "high",
        )
        self.assertEqual(await self.service._process_observation(first, now=now), (1, 0))
        self.assertEqual(await self.service._process_observation(second, now=now), (0, 1))
        candidates = await self.database.list_candidates(10)
        self.assertEqual(candidates[0]["reason"], "source_conflict")

    async def test_same_title_and_deadline_merge_across_source_keys(self) -> None:
        now = int(time.time())
        deadline = now + 10_000
        first = SourceObservation(
            "prts:exchange:first",
            "exchange-first",
            "prts",
            "夏活2026",
            "夏活2026/活动公告",
            "1",
            "寻访交换所",
            "寻访交换所",
            "★★★★★（75寻访数据契约）：嘉辛塔 · 寻访交换所",
            "及时兑换",
            deadline,
            "https://prts.example/notice",
            "交换所开启时间",
            "high",
        )
        second = SourceObservation(
            "official:exchange:second",
            "exchange-second",
            "official",
            "夏日嘉年华",
            "夏日嘉年华活动公告",
            "2",
            "寻访交换所",
            "寻访交换所",
            first.title,
            first.body,
            deadline,
            "https://ak.example/news/2",
            "交换所开启时间",
            "high",
        )

        self.assertEqual(await self.service._process_observation(first, now=now), (1, 0))
        self.assertEqual(await self.service._process_observation(second, now=now), (0, 0))
        events = await self.database.list_active_events(now=now, category="寻访交换所")
        self.assertEqual(len(events), 1)

    async def test_dispatch_batches_mentions_and_filters_departed_users(self) -> None:
        now = int(time.time())
        event = await self.database.create_manual_event(
            canonical_key="dispatch-event",
            title="批量提醒测试",
            category="自定义",
            body="请处理事项",
            deadline_at=now + 600,
            scope_group_id=None,
        )
        await self.database.insert_deliveries(
            event.id,
            [
                (2_101, user_id, 601, now - 1)
                for user_id in (10, 11, 12, 13, 99)
            ],
        )
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(
                return_value=[SimpleNamespace(user_id=value) for value in (10, 11, 12, 13)]
            ),
            send_group_message=AsyncMock(),
        )
        sent = await self.service.dispatch_due(bot)  # type: ignore[arg-type]
        self.assertEqual(sent, 4)
        self.assertEqual(bot.send_group_message.await_count, 2)

    async def test_dispatch_merges_events_and_leads_with_explicit_recipients(self) -> None:
        events = {}
        for category, remaining in (("奖励领取", 7_200), ("活动关卡", 600), ("活动商店", 3_600)):
            events[category] = await self.database.create_manual_event(
                canonical_key=f"merged-{category}", title=f"测试{category}",
                category=category, body=f"请完成{category}",
                deadline_at=self.now + remaining, scope_group_id=None,
                source_url=f"https://example.com/{remaining}",
            )
        await self.database.insert_deliveries(events["活动关卡"].id, [
            (2_101, 10, 601, self.now - 1),
            (2_101, 10, 602, self.now - 2),
            (2_101, 99, 601, self.now - 1),
            (2_102, 12, 601, self.now - 1),
        ])
        await self.database.insert_deliveries(events["活动商店"].id, [
            (2_101, 10, 3_601, self.now - 1),
            (2_101, 11, 3_602, self.now - 2),
        ])
        await self.database.insert_deliveries(events["奖励领取"].id, [
            (2_101, 10, 7_201, self.now - 1),
            (2_101, 13, 6_600, self.now + 600),
        ])
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(side_effect=lambda *, group_id, no_cache: [
                SimpleNamespace(user_id=user_id)
                for user_id in ({2_101: (10, 11, 13), 2_102: (12,)}[group_id])
            ]),
            send_group_message=AsyncMock(),
        )
        with patch("plugins.arknights_reminders.service.plugin_settings.group_ids", return_value={2_101, 2_102}):
            self.assertEqual(await self.service.dispatch_due(bot), 5)
            self.assertEqual(await self.service.dispatch_due(bot), 0)
        self.assertEqual(bot.send_group_message.await_count, 2)
        self.assertEqual(bot.get_group_member_list.await_count, 2)
        messages = {
            call.kwargs["group_id"]: "".join(
                segment.dump()["data"]["text"] if segment.type == "text"
                else f"@{segment.dump()['data']['user_id']}"
                for segment in call.kwargs["message"]
            )
            for call in bot.send_group_message.await_args_list
        }
        text = messages[2_101]
        self.assertIn("事项1、2、3：@10 \n事项2：@11 ", text)
        self.assertIn("1. 测试活动关卡\n剩余约10分钟｜截止：2026-08-15 12:10", text)
        self.assertIn("2. 测试活动商店\n剩余约1小时｜截止：2026-08-15 13:00", text)
        self.assertIn("3. 测试奖励领取\n剩余约2小时｜截止：2026-08-15 14:00", text)
        for category, remaining in (("活动关卡", 600), ("活动商店", 3_600), ("奖励领取", 7_200)):
            self.assertEqual(text.count(f"请完成{category}"), 1)
            self.assertEqual(text.count(f"来源：https://example.com/{remaining}"), 1)
        self.assertIn("提醒 订阅 活动关卡 活动商店 奖励领取", text)
        self.assertIn("停止同类提醒：@Bot 提醒 取消订阅 活动关卡 活动商店 奖励领取", text)
        self.assertNotIn("@99", text)
        self.assertNotIn("@13", text)
        self.assertNotIn("测试活动商店", messages[2_102])
        self.assertNotIn("测试奖励领取", messages[2_102])
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT user_id, status, last_error FROM deliveries ORDER BY id"
        ).fetchall())
        self.assertEqual(sum(row["status"] == "sent" for row in rows), 5)
        self.assertIn((10, "skipped", "catchup_superseded"), [tuple(row) for row in rows])
        self.assertIn((99, "skipped", "not_group_member"), [tuple(row) for row in rows])
        self.assertIn((13, "pending", ""), [tuple(row) for row in rows])

    async def test_dispatch_splits_by_unique_members_and_retries_only_failed_chunk(self) -> None:
        for number, users in enumerate(((10, 11, 12), (10, 11), (13,)), 1):
            event = await self.database.create_manual_event(
                canonical_key=f"split-{number}", title=f"拆分事项{number}",
                category="自定义", body="请处理", deadline_at=self.now + 600,
                scope_group_id=None,
            )
            await self.database.insert_deliveries(event.id, [
                (2_101, user_id, 601, self.now - 1) for user_id in users
            ])
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(return_value=[
                SimpleNamespace(user_id=user_id) for user_id in (10, 11, 12, 13)
            ]),
            send_group_message=AsyncMock(side_effect=[None, RuntimeError("send failed")]),
        )
        self.assertEqual(await self.service.dispatch_due(bot), 4)
        self.assertEqual(bot.send_group_message.await_count, 2)
        mentioned = []
        for call in bot.send_group_message.await_args_list:
            users = [
                segment.dump()["data"]["user_id"]
                for segment in call.kwargs["message"] if segment.type == "mention"
            ]
            self.assertEqual(len(users), 2)
            mentioned.extend(users)
        self.assertEqual(mentioned, [10, 11, 12, 13])
        first, second = [
            "".join(segment.dump()["data"]["text"] for segment in call.kwargs["message"]
                    if segment.type == "text")
            for call in bot.send_group_message.await_args_list
        ]
        self.assertIn("拆分事项1", first)
        self.assertIn("拆分事项2", first)
        self.assertNotIn("拆分事项3", first)
        self.assertIn("拆分事项1", second)
        self.assertNotIn("拆分事项2", second)
        self.assertIn("拆分事项3", second)
        bot.send_group_message.reset_mock(side_effect=True)
        with patch("plugins.arknights_reminders.service.time.time", return_value=self.now + 60):
            self.assertEqual(await self.service.dispatch_due(bot), 2)
            self.assertEqual(await self.service.dispatch_due(bot), 0)
        bot.send_group_message.assert_awaited_once()
        self.assertEqual([
            segment.dump()["data"]["user_id"]
            for segment in bot.send_group_message.await_args.kwargs["message"]
            if segment.type == "mention"
        ], [12, 13])
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT status, attempts FROM deliveries ORDER BY user_id"
        ).fetchall())
        self.assertEqual([tuple(row) for row in rows], [
            ("sent", 0), ("sent", 0), ("sent", 0), ("sent", 0), ("sent", 1), ("sent", 1),
        ])

    async def test_member_list_failure_retries_all_merged_deliveries(self) -> None:
        for number in (1, 2):
            event = await self.database.create_manual_event(
                canonical_key=f"member-failure-{number}", title=f"事项{number}",
                category="自定义", body="请处理", deadline_at=self.now + 600,
                scope_group_id=None,
            )
            await self.database.insert_deliveries(event.id, [(2_101, 10, 601, self.now - 1)])
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(side_effect=RuntimeError("members unavailable")),
            send_group_message=AsyncMock(),
        )
        self.assertEqual(await self.service.dispatch_due(bot), 0)
        bot.get_group_member_list.assert_awaited_once_with(group_id=2_101, no_cache=True)
        bot.send_group_message.assert_not_awaited()
        rows = await self.database._read(lambda connection: connection.execute(
            "SELECT status, attempts, last_error FROM deliveries"
        ).fetchall())
        self.assertEqual([tuple(row) for row in rows], [
            ("failed", 1, "member_list:RuntimeError"),
            ("failed", 1, "member_list:RuntimeError"),
        ])
        bot.get_group_member_list.side_effect = None
        bot.get_group_member_list.return_value = [SimpleNamespace(user_id=10)]
        with patch("plugins.arknights_reminders.service.time.time", return_value=self.now + 60):
            self.assertEqual(await self.service.dispatch_due(bot), 2)
        bot.send_group_message.assert_awaited_once()

    async def test_dispatch_cancels_deliveries_for_disabled_group(self) -> None:
        now = int(time.time())
        event = await self.database.create_manual_event(
            canonical_key="disabled-group-dispatch",
            title="停用群提醒测试",
            category="自定义",
            body="请处理事项",
            deadline_at=now + 600,
            scope_group_id=None,
        )
        await self.database.insert_deliveries(
            event.id,
            [(2_101, 10, 601, now - 1)],
        )
        bot = SimpleNamespace(
            get_group_member_list=AsyncMock(),
            send_group_message=AsyncMock(),
        )

        with patch(
            "plugins.arknights_reminders.service.plugin_settings.group_ids",
            return_value=set(),
        ):
            sent = await self.service.dispatch_due(bot)  # type: ignore[arg-type]

        def read_status(connection):
            return connection.execute(
                "SELECT status FROM deliveries WHERE event_id = ?",
                (event.id,),
            ).fetchone()["status"]

        self.assertEqual(sent, 0)
        self.assertEqual(await self.database._read(read_status), "cancelled")
        bot.get_group_member_list.assert_not_awaited()
        bot.send_group_message.assert_not_awaited()

    async def test_initialize_rebuilds_deliveries_after_preference_migration(self) -> None:
        now = int(time.time())
        events = [
            await self.database.create_manual_event(
                canonical_key=f"legacy-subscription-{index}",
                title=f"奖励领取 {index}",
                category="奖励领取",
                body="及时领取",
                deadline_at=now + 10_000 + index,
                scope_group_id=None,
            )
            for index in range(2)
        ]

        def insert_legacy_subscription(connection):
            connection.execute(
                """
                INSERT INTO event_preferences(
                    group_id, user_id, event_id, mode,
                    lead_times_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (2_101, 14, events[0].id, "subscribe", "[3600]", now),
            )

        await self.database._write(insert_legacy_subscription)
        await self.service.initialize()

        def read_deliveries(connection):
            return connection.execute(
                """
                SELECT event_id, lead_seconds, status FROM deliveries
                WHERE group_id = ? AND user_id = ?
                  AND event_id IN (?, ?)
                ORDER BY event_id
                """,
                (2_101, 14, events[0].id, events[1].id),
            ).fetchall()

        deliveries = await self.database._read(read_deliveries)
        self.assertEqual(
            [(row["event_id"], row["lead_seconds"], row["status"]) for row in deliveries],
            [
                (events[0].id, 3_600, "pending"),
                (events[1].id, 3_600, "pending"),
            ],
        )

    async def test_recurring_events_are_materialized(self) -> None:
        now = int(
            datetime(2026, 8, 17, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        )
        await self.service.ensure_recurring_events(now)
        weekly = await self.database.list_active_events(now=now, category="周常")
        monthly = await self.database.list_active_events(now=now, category="月常")
        yellow_shop = await self.database.list_active_events(
            now=now, category="黄票商店"
        )
        self.assertGreaterEqual(len(weekly), 8)
        self.assertGreaterEqual(len(monthly), 3)
        self.assertGreaterEqual(len(yellow_shop), 16)
        for item in yellow_shop:
            self.assertTrue(item.title.startswith("180黄票干员刷新（"))
            self.assertNotIn("高级凭证区", item.body)
        first_weekly = datetime.fromtimestamp(
            min(item.deadline_at for item in weekly), ZoneInfo("Asia/Shanghai")
        )
        self.assertEqual((first_weekly.weekday(), first_weekly.hour), (0, 4))
        await self.database.create_manual_event(
            canonical_key=monthly[0].canonical_key,
            title=monthly[0].title,
            category=monthly[0].category,
            body="旧月常提示",
            deadline_at=monthly[0].deadline_at,
            scope_group_id=None,
            source_kind="recurring",
            manual_locked=False,
        )
        for item in yellow_shop[:2]:
            await self.database.create_manual_event(
                canonical_key=item.canonical_key,
                title=f"高级凭证区{item.title}",
                category=item.category,
                body=item.body.replace("六星干员", "高级凭证区六星干员"),
                deadline_at=item.deadline_at,
                scope_group_id=None,
                source_kind="recurring",
                manual_locked=False,
            )
        await self.service.ensure_recurring_events(now)
        for item in yellow_shop[:2]:
            refreshed = await self.database.get_event(item.id)
            assert refreshed is not None
            self.assertEqual(refreshed.title, item.title)
            self.assertEqual(refreshed.body, item.body)
        refreshed_monthly = await self.database.get_event(monthly[0].id)
        assert refreshed_monthly is not None
        standard_rotations = sorted(
            datetime.fromtimestamp(item.deadline_at, ZoneInfo("Asia/Shanghai"))
            for item in yellow_shop
            if ":kernel:" not in item.canonical_key
        )
        kernel_rotations = sorted(
            datetime.fromtimestamp(item.deadline_at, ZoneInfo("Asia/Shanghai"))
            for item in yellow_shop
            if ":kernel:" in item.canonical_key
        )
        self.assertEqual(
            standard_rotations[0],
            datetime(2026, 8, 27, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        self.assertEqual(
            kernel_rotations[0],
            datetime(2026, 8, 20, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        self.assertEqual(
            (standard_rotations[1] - standard_rotations[0]).days, 14
        )
        self.assertEqual((kernel_rotations[1] - kernel_rotations[0]).days, 14)
        self.assertIn("180", yellow_shop[0].body)

    async def test_pool_data_updates_both_yellow_shop_events(self) -> None:
        now = int(
            datetime(2026, 8, 18, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        )
        await self.service.ensure_recurring_events(now)
        observations = parse_prts_yellow_shop_rotations(
            wikitext=YELLOW_SHOP_POOL_WIKITEXT,
            revision="191",
            timezone_name="Asia/Shanghai",
            api_url="https://prts.wiki/api.php",
        )
        for observation in observations:
            self.assertEqual(
                await self.service._process_observation(observation, now=now),
                (0, 0),
            )
        standard = await self.database.get_event_by_canonical(
            "recurring:yellow-shop:2026-08-27"
        )
        kernel = await self.database.get_event_by_canonical(
            "recurring:yellow-shop:kernel:2026-08-20"
        )
        assert standard is not None and kernel is not None
        await self.service.ensure_recurring_events(now)
        self.assertEqual(await self.database.get_event(standard.id), standard)
        self.assertEqual(await self.database.get_event(kernel.id), kernel)
        self.assertEqual(standard.title, "180黄票干员刷新（标准）：逻各斯")
        self.assertEqual(kernel.title, "180黄票干员刷新（中坚）：远牙")
        self.assertIn("逻各斯", standard.body)
        self.assertNotIn("鸿雪", standard.title)
        self.assertIn("远牙", kernel.title)
        self.assertIn("远牙", kernel.body)
        self.assertNotIn("森蚺", kernel.title)

    async def test_today_aggregates_scoped_events_and_next_resets(self) -> None:
        for observation in parse_prts_yellow_shop_rotations(
            wikitext=YELLOW_SHOP_POOL_WIKITEXT,
            revision="191",
            timezone_name="Asia/Shanghai",
            api_url="https://prts.wiki/api.php",
        ):
            await self.service._process_observation(observation, now=self.now)
        cases = (
            ("较晚活动", "活动关卡", 86_400, None, "active"),
            ("即将关店", "活动商店", 1_800, None, "active"),
            ("本群奖励", "奖励领取", 3_600, 2_101, "active"),
            ("其他群事项", "活动关卡", 3_600, 2_102, "active"),
            ("暂停事项", "活动关卡", 3_600, None, "paused"),
            ("刚好截止", "活动关卡", 0, None, "active"),
            ("已过期事项", "活动关卡", -1, None, "active"),
            ("七天边界", "免费寻访", 7 * 86_400, None, "active"),
            ("七天以外", "寻访", 7 * 86_400 + 1, None, "active"),
        )
        for title, category, offset, scope, status in cases:
            item = await self.database.create_manual_event(
                canonical_key=title,
                title=title,
                category=category,
                body="检查剩余奖励",
                deadline_at=self.now + offset,
                scope_group_id=scope,
            )
            if status != "active":
                await self.database.set_event_status(item.id, status)
        with (
            patch("plugins.arknights_reminders.commands.get_service", return_value=self.service),
            patch("plugins.arknights_reminders.commands.plugin_config", self.config),
            patch("plugins.arknights_reminders.commands.plugin_settings.is_enabled", return_value=True),
        ):
            result = await _handle_member_command(
                SimpleNamespace(),
                SimpleNamespace(data=SimpleNamespace(peer_id=2_101), get_user_id=lambda: "10"),
                "今日方舟",
            )
        result = build_today_text(result)
        for title in ("即将关店", "本群奖励", "较晚活动", "七天边界"):
            self.assertIn(title, result)
        self.assertLess(result.index("即将关店"), result.index("本群奖励"))
        self.assertLess(result.index("本群奖励"), result.index("较晚活动"))
        for title in ("其他群事项", "暂停事项", "刚好截止", "已过期事项", "七天以外"):
            self.assertNotIn(title, result)
        self.assertIn("剩余不足1小时", result)
        self.assertIn("剩余1小时", result)
        self.assertIn("剩余1天0小时", result)
        self.assertIn("剩余7天0小时", result)
        self.assertIn("今日方舟｜2026-08-15", result)
        self.assertIn("08-17 04:00", result)
        self.assertIn("08-20 04:00", result)
        self.assertIn("08-27 04:00", result)
        self.assertIn("09-01 04:00", result)
        self.assertNotIn("08-24 04:00", result)
        self.assertNotIn("09-03 04:00", result)
        self.assertEqual(result.count("明日方舟周常重置"), 1)
        self.assertEqual(result.count("明日方舟月常重置"), 1)
        self.assertIn("逻各斯", result)
        self.assertIn("远牙", result)
        self.assertNotIn("鸿雪", result)
        self.assertIn("每周任务、剿灭", result)
        self.assertIn("绿票商店、黄票商店", result)
        self.assertIn("关卡难度", result)
        self.assertIn("MAA版本", result)
        self.assertIn("Asia/Shanghai", result)
        self.assertEqual(await self.database.list_user_subscriptions(2_101, 10), [])

    async def test_today_limits_sections_without_losing_later_categories(self) -> None:
        for index in range(11):
            await self.database.create_manual_event(
                canonical_key=f"today:{index}",
                title=f"活动事项{index:02d}",
                category="活动关卡",
                body="活动结束",
                deadline_at=self.now + index + 1,
                scope_group_id=None,
            )
        with (
            patch("plugins.arknights_reminders.commands.get_service", return_value=self.service),
            patch("plugins.arknights_reminders.commands.plugin_config", self.config),
            patch("plugins.arknights_reminders.commands.plugin_settings.is_enabled", return_value=False),
        ):
            result = await _handle_member_command(
                SimpleNamespace(),
                SimpleNamespace(data=SimpleNamespace(peer_id=2_101), get_user_id=lambda: "10"),
                "今日方舟",
            )
        result = build_today_text(result)
        self.assertIn("活动事项07", result)
        self.assertNotIn("活动事项08", result)
        self.assertIn("另有 3 项", result)
        self.assertIn("提醒 列表", result)
        self.assertIn("明日方舟周常重置", result)
        self.assertIn("标准", result)
        self.assertIn("中坚", result)
        self.assertNotIn("关卡难度", result)
        self.assertNotIn("MAA版本", result)

    async def test_recurring_refresh_preserves_manual_override(self) -> None:
        now = int(
            datetime(2026, 8, 17, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        )
        await self.service.ensure_recurring_events(now)
        weekly = min(
            await self.database.list_active_events(now=now, category="周常"),
            key=lambda item: item.deadline_at,
        )
        changed_deadline = weekly.deadline_at + 3_600
        with patch("plugins.arknights_reminders.service.time.time", return_value=now):
            await self.service.modify_event(
                actor_id=2_000,
                event_id=weekly.id,
                field="deadline_at",
                value=changed_deadline,
            )

        await self.service.ensure_recurring_events(now)

        refreshed = await self.database.get_event(weekly.id)
        assert refreshed is not None
        self.assertEqual(refreshed.deadline_at, changed_deadline)
        self.assertTrue(refreshed.manual_locked)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_status_omits_zero_changes_but_keeps_errors(self) -> None:
        service = SimpleNamespace(status=lambda: {
            "refresh_running": False, "paused_sources": [], "last_sync": {
                "PRTS": {"observations": 3, "published": 0, "candidates": 0, "errors": []},
                "官网": {"observations": 4, "published": 1, "candidates": 2, "errors": ["HTTP 503"]},
            },
        })
        with (
            patch("plugins.arknights_reminders.commands.get_service", return_value=service),
            patch("plugins.arknights_reminders.commands._is_super_admin", AsyncMock(return_value=True)),
        ):
            message = await _handle_admin_command(
                SimpleNamespace(self_id="9999"),
                SimpleNamespace(get_user_id=lambda: "2000", data=SimpleNamespace(peer_id=1000)),
                "提醒管理 状态",
            )
        self.assertIn("PRTS：同步记录 3\n", message)
        self.assertIn("官网：同步记录 4｜新增 1｜候选 2｜错误 1", message)
        for redundant in ("新增 0", "候选 0", "错误 0"):
            self.assertNotIn(redundant, message)

    async def test_owner_can_pause_and_resume_source(self) -> None:
        service = SimpleNamespace(
            set_refresh_paused=AsyncMock(),
            status=lambda: {"refresh_running": False, "paused_sources": ["PRTS"], "last_sync": {}},
        )
        bot = SimpleNamespace(self_id="9999")
        owner = SimpleNamespace(get_user_id=lambda: "2000", data=SimpleNamespace(peer_id=1000))
        admin = SimpleNamespace(get_user_id=lambda: "2001", data=SimpleNamespace(peer_id=1000))
        with (
            patch("plugins.arknights_reminders.commands.get_service", return_value=service),
            patch("plugins.arknights_reminders.commands._is_super_admin", new_callable=AsyncMock, return_value=True),
        ):
            await _handle_admin_command(bot, owner, "提醒管理 暂停拉取 PRTS")
            await _handle_admin_command(bot, owner, "提醒管理继续拉取 PRTS")
            await _handle_admin_command(bot, admin, "提醒管理 暂停拉取 PRTS")
            await _handle_admin_command(bot, owner, "提醒管理 状态")
        self.assertEqual(
            [call.args for call in service.set_refresh_paused.await_args_list],
            [("PRTS", True), ("PRTS", False)],
        )

    def test_today_requires_exact_command(self) -> None:
        self.assertEqual(_recognized_command("  今日方舟  "), "今日方舟")
        for text in ("今日方舟123", "今日方舟 列表", "今日方舟排行榜", "看今日方舟"):
            with self.subTest(text=text):
                self.assertIsNone(_recognized_command(text))

    async def test_today_rule_respects_group_switch_mentions_and_response_blocks(self) -> None:
        bot = SimpleNamespace(self_id="9999")
        for enabled, mentioned, allowed in (
            (True, True, True),
            (False, True, True),
            (True, False, True),
            (True, True, False),
        ):
            with self.subTest(enabled=enabled, mentioned=mentioned, allowed=allowed):
                segments = [MessageSegment.text("今日方舟").dump()]
                if mentioned:
                    segments.insert(0, MessageSegment.mention(9_999).dump())
                event = GroupMessageEvent.model_validate(
                    {
                        "type": "message_receive",
                        "self_id": 9_999,
                        "time": 1,
                        "data": {
                            "message_scene": "group",
                            "peer_id": 2_101,
                            "message_seq": 1,
                            "sender_id": 30,
                            "time": 1,
                            "segments": segments,
                        },
                    }
                )
                with (
                    patch("plugins.arknights_reminders.commands.response_blocks.allows_response", AsyncMock(return_value=allowed)),
                    patch("plugins.arknights_reminders.commands.plugin_settings.group_ids", return_value={2_102, 2_101} if enabled else {2_102}),
                    patch("plugins.arknights_reminders.commands.plugin_settings.is_enabled", return_value=enabled),
                ):
                    state = {}
                    matched = await reminder_command_rule(bot, event, state)
                self.assertEqual(matched, enabled and mentioned and allowed)
                if matched:
                    self.assertEqual(state["arknights_reminder_command"], "今日方舟")

    def test_today_help_visibility_and_category(self) -> None:
        for role in ("member", "admin", "super_admin", "owner"):
            with self.subTest(role=role):
                options = dict(management_entry=False, enabled_plugins={"arknights_reminders"})
                self.assertIn("截止提醒", build_help_text(role, **options))
                self.assertIn("今日方舟", build_help_text(role, topic="截止提醒", **options))
                self.assertIn("@Bot 今日方舟", build_help_text(role, topic="今日方舟", **options))
                self.assertIn("没有找到分类或命令", build_help_text(role, private_chat=True, topic="今日方舟", **options))
                self.assertIn("没有找到分类或命令", build_help_text(role, management_entry=True, topic="今日方舟"))
        self.assertIn("没有找到分类或命令", build_help_text("member", management_entry=False, topic="今日方舟", enabled_plugins=set()))
        self.assertNotIn("@Bot 今日方舟", build_help_text("unknown", management_entry=False, topic="今日方舟"))

    async def test_today_empty_data_and_query_entries_follow_plugin_switches(self) -> None:
        service = SimpleNamespace(database=SimpleNamespace(list_events=AsyncMock(return_value=[])))
        event = SimpleNamespace(data=SimpleNamespace(peer_id=2_101), get_user_id=lambda: "10")
        now = int(datetime(2026, 8, 15, 0, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        for enabled in (set(), {"prts_difficulty"}, {"maa_download"}):
            with (
                self.subTest(enabled=enabled),
                patch("plugins.arknights_reminders.commands.get_service", return_value=service),
                patch("plugins.arknights_reminders.commands.time.time", return_value=now),
                patch("plugins.arknights_reminders.commands.plugin_config", SimpleNamespace(timezone="UTC")),
                patch("plugins.arknights_reminders.commands.plugin_settings.is_enabled", side_effect=lambda plugin, group_id: plugin in enabled) as is_enabled,
            ):
                overview = await _handle_member_command(SimpleNamespace(), event, "今日方舟")
                result = build_today_text(overview)
                self.assertIn("今日方舟｜2026-08-14", result)
                self.assertIn("暂无已收录的截止事项", result)
                self.assertIn("暂无已收录的商店轮换", result)
                self.assertIn("暂无已收录的周常重置", result)
                self.assertIn("提醒 订阅", result)
                self.assertEqual("关卡难度" in result, "prts_difficulty" in enabled)
                self.assertEqual("干员统计" in result, "prts_difficulty" in enabled)
                self.assertEqual("MAA版本" in result, "maa_download" in enabled)
                self.assertEqual("MAA下载" in result, "maa_download" in enabled)
                self.assertTrue(all(call.args[1] == 2_101 for call in is_enabled.call_args_list))
                service.database.list_events.assert_awaited_with(group_id=2_101, now=now, limit=None)
        with patch("plugins.arknights_reminders.commands.get_service", return_value=None):
            self.assertIn("仍在启动", await _handle_member_command(SimpleNamespace(), event, "今日方舟"))

    def test_recognizes_documented_compact_commands(self) -> None:
        self.assertEqual(_recognized_command("提醒列表"), "提醒列表")
        self.assertEqual(
            _recognized_command("提醒订阅 活动商店"),
            "提醒订阅 活动商店",
        )
        self.assertEqual(
            _recognized_command("提醒取消订阅 活动商店"),
            "提醒取消订阅 活动商店",
        )
        self.assertEqual(
            _recognized_command("提醒订阅活动商店 活动关卡"),
            "提醒订阅活动商店 活动关卡",
        )
        self.assertEqual(
            _recognized_command("提醒取消订阅活动商店 活动关卡"),
            "提醒取消订阅活动商店 活动关卡",
        )
        self.assertEqual(_recognized_command("提醒管理状态"), "提醒管理状态")
        self.assertEqual(_recognized_command("提醒管理发布 12"), "提醒管理发布 12")
        self.assertEqual(_recognized_command("提醒管理 暂停拉取 PRTS"), "提醒管理 暂停拉取 PRTS")
        self.assertEqual(_recognized_command("提醒管理暂停拉取 PRTS"), "提醒管理暂停拉取 PRTS")
        self.assertIsNone(_recognized_command("提醒管理暂停拉取PRTS"))
        self.assertEqual(_recognized_command("提醒管理继续拉取"), "提醒管理继续拉取")
        self.assertIsNone(_recognized_command("提醒管理暂停拉取排行榜"))
        self.assertIsNone(_recognized_command("提醒一下"))
        self.assertIsNone(_recognized_command("提醒订阅排行榜"))
        self.assertIsNone(_recognized_command("提醒取消订阅排行榜"))

    def test_shared_help_filters_reminder_commands_by_role(self) -> None:
        member_help = build_help_text("member", management_entry=False, topic="提醒")
        self.assertIn("提醒 订阅", member_help)
        self.assertIn("提醒 取消订阅", member_help)
        self.assertNotIn("提醒管理", member_help)
        owner_help = build_help_text("owner", management_entry=True, topic="提醒")
        self.assertIn("提醒管理", owner_help)
        self.assertNotIn("提醒 订阅", owner_help)
        for role, visible in (("member", False), ("admin", False), ("owner", True)):
            with self.subTest(role=role):
                category = build_help_text(role, management_entry=True, topic="截止提醒")
                self.assertEqual("提醒管理" in category, visible)

    async def test_candidate_detail_requires_hash_prefix(self) -> None:
        database = SimpleNamespace(
            get_candidate=AsyncMock(
                return_value={
                    "id": 3,
                    "reason": "source_conflict",
                    "payload_json": json.dumps(
                        {
                            "observation": {
                                "category": "活动关卡",
                                "title": "测试活动",
                                "deadline_at": 1_800_000_000,
                                "excerpt": "测试原文",
                            }
                        }
                    ),
                }
            ),
            list_candidates=AsyncMock(return_value=[]),
        )
        service = SimpleNamespace(database=database)
        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=1_000),
            get_user_id=lambda: "2_000",
        )
        bot = SimpleNamespace(self_id="99")
        with (
            patch(
                "plugins.arknights_reminders.commands._is_super_admin",
                AsyncMock(return_value=True),
            ),
            patch(
                "plugins.arknights_reminders.commands.get_service",
                return_value=service,
            ),
        ):
            detail = await _handle_admin_command(bot, event, "提醒管理 候选 #3")
            await _handle_admin_command(bot, event, "提醒管理 候选 3")
            database.get_candidate.assert_awaited_once_with(3)
            database.list_candidates.assert_awaited_once()
            self.assertTrue(detail.endswith("@Bot 提醒管理 发布 3 | @Bot 提醒管理 驳回 3"))

            private = FriendMessageEvent.model_validate({
                "time": 1, "self_id": 99,
                "data": {
                    "message_scene": "friend", "peer_id": 2000, "sender_id": 2000,
                    "message_seq": 1, "time": 1, "segments": [],
                },
            })
            database.list_candidates.return_value = [database.get_candidate.return_value]
            for separator in (" ", ""):
                detail = await _handle_admin_command(bot, private, f"提醒管理{separator}候选 #3")
                listing = await _handle_admin_command(bot, private, f"提醒管理{separator}候选")
                self.assertTrue(detail.endswith("提醒管理 发布 3 | 提醒管理 驳回 3"))
                self.assertIn("提醒管理 候选 #3 | 提醒管理 发布 3 | 提醒管理 驳回 3", listing)
                self.assertNotIn("@Bot", detail + listing)

    async def test_category_subscription_accepts_multiple_categories_and_all(
        self,
    ) -> None:
        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=2_101),
            get_user_id=lambda: "10",
        )
        service = SimpleNamespace(
            subscribe_category=AsyncMock(),
            unsubscribe_category=AsyncMock(
                side_effect=[True, True, False, *([True] * len(CATEGORIES))]
            ),
        )
        with patch(
            "plugins.arknights_reminders.commands.get_service",
            return_value=service,
        ):
            await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅 活动商店 1天"
            )
            await _handle_member_command(
                SimpleNamespace(), event, "提醒订阅活动商店 活动关卡 3天 1天"
            )
            await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅 全部"
            )
            await _handle_member_command(
                SimpleNamespace(), event, "提醒 取消订阅 活动商店"
            )
            await _handle_member_command(
                SimpleNamespace(), event, "提醒 取消订阅 活动商店 活动关卡"
            )
            await _handle_member_command(
                SimpleNamespace(), event, "提醒取消订阅全部"
            )
            with self.assertRaises(ValueError):
                await _handle_member_command(
                    SimpleNamespace(), event, "提醒 订阅 全部 活动商店"
                )

        calls = service.subscribe_category.await_args_list
        self.assertEqual(calls[0].args, (2_101, 10, "活动商店", (86_400,)))
        self.assertEqual(
            calls[1].args,
            (2_101, 10, "活动商店", (259_200, 86_400)),
        )
        self.assertEqual(
            calls[2].args,
            (2_101, 10, "活动关卡", (259_200, 86_400)),
        )
        self.assertEqual(
            [call.args for call in calls[3:]],
            [(2_101, 10, category, DEFAULT_LEAD_SECONDS) for category in CATEGORIES],
        )
        cancel_calls = service.unsubscribe_category.await_args_list
        self.assertEqual(cancel_calls[0].args, (2_101, 10, "活动商店"))
        self.assertEqual(
            [call.args for call in cancel_calls[1:3]],
            [(2_101, 10, "活动商店"), (2_101, 10, "活动关卡")],
        )
        self.assertEqual(
            [call.args for call in cancel_calls[3:]],
            [(2_101, 10, category) for category in CATEGORIES],
        )


if __name__ == "__main__":
    unittest.main()
