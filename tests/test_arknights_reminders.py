from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import nonebot


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
    arknights_reminders_enabled=False,
)

from plugins.arknights_reminders.config import Config
from plugins.arknights_reminders.commands import _handle_member_command, _recognized_command
from plugins.arknights_reminders.database import ReminderDatabase
from plugins.arknights_reminders.models import (
    DEFAULT_LEAD_SECONDS,
    Delivery,
    OfficialNewsItem,
    SourceObservation,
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
from plugins.arknights_reminders.service import ReminderService
from plugins.manager_suite.interaction import build_help_text


class DummySourceClient:
    pass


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
    def test_enabled_plugin_requires_groups(self) -> None:
        with self.assertRaisesRegex(ValueError, "目标群"):
            Config(arknights_reminders_enabled=True)

    def test_local_http_and_limits_are_validated(self) -> None:
        config = Config(
            arknights_reminders_enabled=True,
            arknights_reminder_group_ids={123},
            arknights_prts_api_url="http://localhost:8080/api.php/",
            arknights_reminder_max_mentions_per_message=2,
        )
        self.assertEqual(config.arknights_prts_api_url, "http://localhost:8080/api.php")
        self.assertEqual(config.arknights_reminder_max_mentions_per_message, 2)


class ParsingTests(unittest.TestCase):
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
        self.assertIn("逻各斯", standard.title)
        self.assertNotIn("鸿雪", standard.title)
        self.assertIn("远牙", kernel.title)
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
        self.assertIsNotNone(refreshed)
        assert refreshed is not None
        self.assertEqual(refreshed.status, "expired")

        def read_delivery(connection):
            return str(
                connection.execute(
                    "SELECT status FROM deliveries WHERE event_id = ?", (event.id,)
                ).fetchone()["status"]
            )

        self.assertEqual(await self.database._read(read_delivery), "cancelled")


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = ReminderDatabase(Path(self.temporary.name) / "service.sqlite3")
        self.config = Config(
            arknights_reminders_enabled=True,
            arknights_reminder_group_ids={2_101},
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
        self.temporary.cleanup()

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
        first_weekly = datetime.fromtimestamp(
            min(item.deadline_at for item in weekly), ZoneInfo("Asia/Shanghai")
        )
        self.assertEqual((first_weekly.weekday(), first_weekly.hour), (0, 4))
        self.assertIn("每周任务", weekly[0].body)
        self.assertIn("剿灭", weekly[0].body)
        self.assertIn("绿票商店", monthly[0].body)
        self.assertIn("黄票商店", monthly[0].body)
        self.assertIn("保全派驻", monthly[0].body)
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
        self.assertIsNotNone(standard)
        self.assertIsNotNone(kernel)
        assert standard is not None and kernel is not None
        self.assertIn("逻各斯", standard.title)
        self.assertIn("逻各斯", standard.body)
        self.assertNotIn("鸿雪", standard.title)
        self.assertIn("远牙", kernel.title)
        self.assertIn("远牙", kernel.body)
        self.assertNotIn("森蚺", kernel.title)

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
        await self.service.modify_event(
            actor_id=2_000,
            event_id=weekly.id,
            field="deadline_at",
            value=changed_deadline,
        )

        await self.service.ensure_recurring_events(now)

        refreshed = await self.database.get_event(weekly.id)
        self.assertIsNotNone(refreshed)
        assert refreshed is not None
        self.assertEqual(refreshed.deadline_at, changed_deadline)
        self.assertTrue(refreshed.manual_locked)


class CommandTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual(_recognized_command("提醒管理状态"), "提醒管理状态")
        self.assertEqual(_recognized_command("提醒管理发布 12"), "提醒管理发布 12")
        self.assertIsNone(_recognized_command("提醒一下"))

    async def test_shared_help_lists_reminder_commands_by_role(self) -> None:
        help_text = build_help_text(
            "member", management_entry=False, topic="提醒"
        )
        self.assertIn("提醒 列表", help_text)
        self.assertIn("提醒 订阅 <分类>", help_text)
        self.assertIn("提醒 取消订阅 <分类>", help_text)
        self.assertIn("一个或多个", help_text)
        self.assertNotIn("提醒 订阅分类", help_text)
        self.assertNotIn("提醒 取消分类", help_text)
        self.assertNotIn("提醒 订阅事项", help_text)
        self.assertNotIn("提醒 忽略", help_text)
        self.assertNotIn("提醒管理", help_text)

        owner_help = build_help_text(
            "owner", management_entry=True, topic="提醒"
        )
        self.assertIn("提醒 订阅 <分类>", owner_help)
        self.assertIn("提醒 取消订阅 <分类>", owner_help)
        self.assertIn("提醒管理 候选", owner_help)
        self.assertIn("提醒管理 刷新", owner_help)

    async def test_category_subscription_accepts_one_multiple_or_default_leads(
        self,
    ) -> None:
        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=2_101),
            get_user_id=lambda: "10",
        )
        service = SimpleNamespace(
            subscribe_category=AsyncMock(),
            unsubscribe_category=AsyncMock(return_value=True),
        )
        with patch(
            "plugins.arknights_reminders.commands.get_service",
            return_value=service,
        ):
            one = await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅 活动商店 1天"
            )
            multiple = await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅 活动商店 3天 1天 12小时"
            )
            default = await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅 活动商店"
            )
            cancelled = await _handle_member_command(
                SimpleNamespace(), event, "提醒 取消订阅 活动商店"
            )

        calls = service.subscribe_category.await_args_list
        self.assertEqual(calls[0].args, (2_101, 10, "活动商店", (86_400,)))
        self.assertEqual(
            calls[1].args,
            (2_101, 10, "活动商店", (259_200, 86_400, 43_200)),
        )
        self.assertEqual(
            calls[2].args,
            (2_101, 10, "活动商店", DEFAULT_LEAD_SECONDS),
        )
        service.unsubscribe_category.assert_awaited_once_with(
            2_101, 10, "活动商店"
        )
        self.assertIn("1天", one)
        self.assertIn("3天/1天/12小时", multiple)
        self.assertIn("3天/1天/12小时", default)
        self.assertEqual(cancelled, "已取消分类订阅。")

    async def test_legacy_commands_explain_category_subscription(self) -> None:
        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=2_101),
            get_user_id=lambda: "10",
        )
        with patch(
            "plugins.arknights_reminders.commands.get_service",
            return_value=SimpleNamespace(),
        ):
            subscribe = await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅事项 12"
            )
            mute = await _handle_member_command(
                SimpleNamespace(), event, "提醒 忽略 12"
            )
            restore = await _handle_member_command(
                SimpleNamespace(), event, "提醒 恢复 12"
            )
            legacy_help = await _handle_member_command(
                SimpleNamespace(), event, "提醒 帮助"
            )
            renamed_subscribe = await _handle_member_command(
                SimpleNamespace(), event, "提醒 订阅分类 活动商店"
            )
            renamed_cancel = await _handle_member_command(
                SimpleNamespace(), event, "提醒 取消分类 活动商店"
            )
        self.assertIn("不支持单次事项订阅", subscribe)
        self.assertIn("提醒 订阅 <分类>", subscribe)
        self.assertIn("提醒 取消订阅 <分类>", mute)
        self.assertIn("提醒 订阅 <分类>", restore)
        self.assertIn("帮助 提醒", legacy_help)
        self.assertIn("提醒 订阅 <分类>", renamed_subscribe)
        self.assertIn("提醒 取消订阅 <分类>", renamed_cancel)


if __name__ == "__main__":
    unittest.main()
