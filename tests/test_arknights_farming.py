from __future__ import annotations

import asyncio
import copy
import json
import unittest
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import GroupMessageEvent, FriendMessageEvent
from nonebot.exception import FinishedException
from PIL import Image, ImageDraw
from pydantic import ValidationError


nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
nonebot.require("plugins.bot_core")

from plugins.arknights_farming import commands
from plugins.arknights_farming.config import Config
from plugins.arknights_farming.icons import RESOURCES, load_material_icons
from plugins.arknights_farming.matching import DEFAULT_MATERIAL_PATTERNS, DEFAULT_OVERVIEW_PATTERNS
from plugins.arknights_farming.renderer import build_farming_text, render_farming_message, render_farming_png, recommendation
from plugins.arknights_farming.service import CACHE_SECONDS, MAX_STALE_SECONDS, FarmingError, FarmingService
from plugins.bot_core.interaction import InputError, build_help_text
from plugins.bot_core.plugin_settings import PLUGIN_DEFAULTS, plugin_settings
from plugins.bot_core.runtime_config import RuntimeSettings


NOW = 1_790_000_000


def existence(start=None, end=None, exists=True):
    cn = {"exist": exists}
    if start is not None:
        cn["openTime"] = start * 1000
    if end is not None:
        cn["closeTime"] = end * 1000
    return {"CN": cn}


def fixture():
    def item(item_id, name, aliases=()):
        return {"itemId": item_id, "name": name, "itemType": "MATERIAL", "rarity": 2,
                "alias": {"zh": list(aliases)}, "existence": existence()}

    def stage(stage_id, code, zone, kind="MAIN", start=None, end=None, item_id="30013", ap=20):
        return {"stageId": stage_id, "code": code, "zoneId": zone, "stageType": kind, "apCost": ap,
                "existence": existence(start, end), "dropInfos": [{"itemId": item_id, "dropType": "NORMAL_DROP"}]}

    def stat(stage_id, quantity, *, item_id="30013", times=1000, start=NOW-10000, end=None):
        return {"stageId": stage_id, "itemId": item_id, "times": times, "quantity": quantity,
                "start": start * 1000, "end": end * 1000 if end is not None else None}

    return {
        "items": [item("30013", "固源岩组", ["石头"]), item("30012", "固源岩", ["石头"]),
                  item("30063", "全新装置", ["装置"]), item("30053", "糖组")],
        "zones": [
            {"zoneId": "main", "zoneName": "主线", "existence": existence()},
            {"zoneId": "event", "zoneName": "测试活动", "existence": existence(NOW-1000, NOW+1000)},
            {"zoneId": "permanent_side_zone1", "zoneName": "活动常驻版", "existence": existence(NOW-1000)},
            {"zoneId": "expired", "zoneName": "过期活动", "existence": existence(NOW-2000, NOW-1000)},
            {"zoneId": "future", "zoneName": "未来活动", "existence": existence(NOW+1000, NOW+2000)},
        ],
        "stages": [
            stage("main1", "1-7", "main", ap=6), stage("main2", "4-6", "main"),
            stage("main_device", "7-9", "main", item_id="30063"),
            stage("event1", "EV-6", "event", "ACTIVITY", NOW-1000, NOW+1000),
            stage("event2", "EV-7", "event", "ACTIVITY", NOW-1000, NOW+1000, "30063"),
            stage("old", "OLD-6", "expired", "ACTIVITY", NOW-2000, NOW-1000),
            stage("future", "NEW-6", "future", "ACTIVITY", NOW+1000, NOW+2000),
            stage("perm", "EV-6", "permanent_side_zone1", "ACTIVITY", NOW-1000),
            stage("tough_1", "1-7", "main"), stage("box", "抽奖箱", "event", "ACTIVITY", ap=0),
        ],
        "matrix": [stat("main1", 120), stat("main2", 200), stat("perm", 100),
                   stat("event1", 800), stat("event2", 600, item_id="30063"),
                   stat("main_device", 200, item_id="30063"), stat("event1", 5, item_id="30053"),
                   stat("old", 100000), stat("future", 100000), stat("tough_1", 100000),
                   stat("main1", 100000, start=NOW-20000, end=NOW),
                   stat("main1", 100000, start=NOW+1000)],
    }


def make_service(data, *, calls=None, failed=None):
    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        if calls is not None:
            calls.append(path)
        if failed is not None and failed[0]:
            return httpx.Response(503)
        return httpx.Response(200, json={"matrix": data["matrix"]} if path == "matrix" else data[path])
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return FarmingService(client)


class FarmingServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_target_compares_only_open_active_periods_and_keeps_permanent_side_story(self):
        service = make_service(fixture())
        async with service.client:
            report = await service.query("固源岩组", now=NOW)
        self.assertEqual([drop.stage for drop in report.activity], ["EV-6"])
        self.assertEqual([drop.stage for drop in report.permanent], ["1-7", "4-6", "EV-6"])
        self.assertEqual([drop.sanity_per_item for drop in report.permanent], [50, 100, 200])
        self.assertEqual(report.activity[0].sanity_per_item, 25)
        self.assertEqual(report.activity[0].yield_per_run, .8)
        self.assertEqual(report.active_events, ("测试活动",))
        self.assertIn("优先刷 EV-6", recommendation(report))

    async def test_exact_names_win_over_aliases_and_ambiguity_is_reported(self):
        service = make_service(fixture())
        async with service.client:
            self.assertEqual((await service.query("装置", now=NOW)).material, "全新装置")
            self.assertEqual((await service.query("固源岩", now=NOW)).material, "固源岩")
            self.assertEqual((await service.query("30013", now=NOW)).material, "固源岩组")
            with self.assertRaisesRegex(FarmingError, "找到多个材料.*固源岩组.*固源岩"):
                await service.query("石头", now=NOW)
            with self.assertRaisesRegex(FarmingError, "没有找到材料"):
                await service.query("未知材料", now=NOW)

    async def test_overview_uses_primary_blue_materials_and_matching_permanent_comparisons(self):
        service = make_service(fixture())
        async with service.client:
            report = await service.query(now=NOW)
        self.assertEqual({drop.material for drop in report.activity}, {"固源岩组", "全新装置"})
        self.assertEqual({drop.material for drop in report.permanent}, {"固源岩组", "全新装置"})
        self.assertEqual(len(report.permanent), 2)
        self.assertNotIn("糖组", {drop.material for drop in report.activity})

    async def test_no_activity_and_no_direct_drop_are_useful_results(self):
        service = make_service(fixture())
        async with service.client:
            report = await service.query(now=NOW+10000)
            missing = await service.query("糖组", now=NOW+10000)
        self.assertEqual(report.activity, ())
        self.assertTrue(report.permanent)
        self.assertIn("常见材料", recommendation(report))
        self.assertEqual(missing.activity, ())
        self.assertEqual(missing.permanent, ())
        self.assertIn("加工站", recommendation(missing))

    async def test_insufficient_samples_and_missing_stats_never_create_false_efficiency(self):
        data = fixture()
        data["matrix"] = [row for row in data["matrix"] if row["stageId"] != "event2"]
        for row in data["matrix"]:
            if row["stageId"] == "event1":
                row["times"] = 10
        service = make_service(data)
        async with service.client:
            report = await service.query(now=NOW)
        self.assertEqual(len(report.activity), 2)
        self.assertTrue(all(drop.sanity_per_item is None for drop in report.activity))
        self.assertIn("收集中", build_farming_text(report))

    async def test_activity_can_inherit_zone_deadline_and_uses_earlier_close(self):
        data = fixture()
        data["stages"][3]["existence"] = existence(NOW-1000)
        data["stages"][4]["existence"] = existence(NOW-1000, NOW+2000)
        service = make_service(data)
        async with service.client:
            report = await service.query(now=NOW)
        self.assertEqual(len(report.activity), 2)
        self.assertTrue(all(drop.closes_at == NOW+1000 for drop in report.activity))

    async def test_latest_period_is_not_averaged_with_older_period(self):
        data = fixture()
        row = copy.deepcopy(data["matrix"][0])
        row.update(start=(NOW-50)*1000, quantity=60)
        data["matrix"].append(row)
        service = make_service(data)
        async with service.client:
            report = await service.query("固源岩组", now=NOW)
        self.assertEqual(report.permanent[0].sanity_per_item, 100)

    async def test_zone_and_stage_boundaries_and_unavailable_cn_are_filtered(self):
        for changed in ("stage_start", "stage_end", "stage_cn", "zone_cn", "zone_end"):
            data = fixture()
            if changed == "stage_start":
                data["stages"][3]["existence"] = existence(NOW+1, NOW+1000)
            elif changed == "stage_end":
                data["stages"][3]["existence"] = existence(NOW-1000, NOW)
            elif changed == "stage_cn":
                data["stages"][3]["existence"] = existence(exists=False)
            elif changed == "zone_cn":
                data["zones"][1]["existence"] = existence(exists=False)
            else:
                data["zones"][1]["existence"] = existence(NOW-1000, NOW)
            service = make_service(data)
            async with service.client:
                report = await service.query("固源岩组", now=NOW)
            self.assertEqual(report.activity, (), changed)

    async def test_cache_coalesces_requests_and_rechecks_deadlines(self):
        calls = []
        service = make_service(fixture(), calls=calls)
        async with service.client:
            await asyncio.gather(*(service.query("固源岩组", now=NOW) for _ in range(4)))
            report = await service.query("固源岩组", now=NOW+1000)
        self.assertEqual(len(calls), 4)
        self.assertEqual([drop.stage for drop in report.activity], ["NEW-6"])

    async def test_refresh_failure_uses_labelled_bounded_cache_and_retry_backoff(self):
        calls, failed = [], [False]
        service = make_service(fixture(), calls=calls, failed=failed)
        async with service.client:
            await service.query(now=NOW)
            failed[0] = True
            report = await service.query(now=NOW+CACHE_SECONDS)
            self.assertTrue(report.stale)
            self.assertEqual(report.fetched_at, NOW)
            self.assertEqual([drop.stage for drop in report.activity], ["NEW-6"])
            await service.query(now=NOW+CACHE_SECONDS+1)
            self.assertEqual(len(calls), 8)
            with self.assertRaisesRegex(FarmingError, "暂时无法获取"):
                await service.query(now=NOW+MAX_STALE_SECONDS+1)

    async def test_unavailable_or_malformed_initial_data_never_looks_like_empty_activity(self):
        for value in ({}, [], {"matrix": []}, {"matrix": [None]}):
            client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=value)))
            async with client:
                with self.assertRaises(FarmingError):
                    await FarmingService(client).query(now=NOW)

    async def test_nonfinite_numbers_are_not_ranked(self):
        data = fixture()
        data["matrix"][0]["quantity"] = "NaN"
        service = make_service(data)
        async with service.client:
            report = await service.query("固源岩组", now=NOW)
        self.assertNotIn("1-7", {drop.stage for drop in report.permanent})


class FarmingCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_all_aliases_support_spaced_compact_or_exact_forms(self):
        for word in commands.MATERIAL_COMMANDS:
            self.assertEqual(commands.parse_command(f"{word} 固源岩组"), (word, "固源岩组"))
            self.assertEqual(commands.parse_command(f"{word}固源岩组"), (word, "固源岩组"))
        for word in commands.OVERVIEW_COMMANDS:
            self.assertEqual(commands.parse_command(word), (word, ""))
            for suffix in ("123", "排行", " 固源岩组"):
                self.assertIsNone(commands.parse_command(word+suffix))
        for text in ("我去哪刷材料", "难度排行榜", "状态123"):
            self.assertIsNone(commands.parse_command(text))

    async def test_rule_requires_enabled_group_mention_and_response_permission(self):
        for enabled, mentioned, allowed in ((True, True, True), (False, True, True), (True, False, True), (True, True, False)):
            segments = [MessageSegment.text("去哪刷固源岩组").dump()]
            if mentioned:
                segments.insert(0, MessageSegment.mention(9999).dump())
            event = GroupMessageEvent.model_validate({
                "type": "message_receive", "self_id": 9999, "time": 1,
                "data": {"message_scene": "group", "peer_id": 2101, "message_seq": 1,
                         "sender_id": 30, "time": 1, "segments": segments},
            })
            with patch.object(commands.plugin_settings, "is_enabled", return_value=enabled), patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=allowed)):
                state = {}
                self.assertEqual(await commands.farming_rule(SimpleNamespace(self_id="9999"), event, state), enabled and mentioned and allowed)
                if enabled and mentioned and allowed:
                    self.assertEqual(state["farming_command"], ("去哪刷", "固源岩组"))

    async def test_handler_returns_image_and_validation_or_source_errors(self):
        service = make_service(fixture())
        async with service.client:
            await service.query(now=NOW)
            with patch.object(commands, "service", service), patch("plugins.arknights_farming.service.time.time", return_value=NOW):
                for word, material, expected in (("去哪刷", "固源岩组", "image"), ("去哪刷", "", "请填写"), ("材料掉落", "不存在", "没有找到")):
                    with patch.object(commands.farming_commands, "finish", AsyncMock(side_effect=FinishedException)) as finish:
                        with self.assertRaises(FinishedException):
                            await commands.handle_farming({"farming_command": (word, material)})
                        result = finish.call_args.args[0]
                        if expected == "image":
                            self.assertEqual(result[0].type, "image")
                        else:
                            self.assertIn(expected, result)

    async def test_service_lifecycle_closes_http_client(self):
        await commands.start_farming()
        service = commands.service
        self.assertIsNotNone(service)
        await commands.stop_farming()
        self.assertTrue(service.client.is_closed)
        self.assertIsNone(commands.service)

    def test_reply_and_original_mentions_are_accepted(self):
        bot = SimpleNamespace(self_id="9999")
        self.assertTrue(commands._mentions_bot(bot, SimpleNamespace(original_message=[{"type": "mention", "data": {"user_id": 9999}}])))
        self.assertTrue(commands._mentions_bot(bot, SimpleNamespace(reply={"sender_id": 9999})))
        self.assertFalse(commands._mentions_bot(bot, SimpleNamespace(reply={"sender_id": 1})))

    async def test_private_messages_are_not_an_entrypoint(self):
        event = FriendMessageEvent.model_validate({
            "type": "message_receive", "self_id": 9999, "time": 1,
            "data": {"message_scene": "friend", "peer_id": 2000, "message_seq": 1,
                     "sender_id": 2000, "time": 1, "segments": [MessageSegment.text("这次刷什么").dump()]},
        })
        self.assertFalse(await commands.farming_rule(SimpleNamespace(self_id="9999"), event, {}))

    def test_help_covers_aliases_roles_category_and_availability(self):
        for role in ("member", "admin", "group_owner", "super_admin", "owner"):
            options = dict(management_entry=False, enabled_plugins={"arknights_farming"})
            self.assertIn("方舟刷图", build_help_text(role, **options))
            category = build_help_text(role, topic="方舟刷图", **options)
            self.assertIn("本群开启自然问法后", category)
            self.assertIn("固源岩组去哪刷", category)
            for word in (*commands.MATERIAL_COMMANDS, *commands.OVERVIEW_COMMANDS):
                self.assertIn(word, category)
                self.assertIn(word, build_help_text(role, topic=word, **options))
                self.assertIn("没有找到", build_help_text(role, topic=word, management_entry=False, enabled_plugins=set()))
                self.assertIn("没有找到", build_help_text(role, topic=word, private_chat=True, **options))
                self.assertIn("没有找到", build_help_text(role, topic=word, management_entry=True, enabled_plugins={"arknights_farming"}))
        self.assertNotIn("@Bot 去哪刷", build_help_text("unknown", topic="去哪刷", management_entry=False))
        self.assertFalse(PLUGIN_DEFAULTS["arknights_farming"])
        self.assertEqual(plugin_settings.resolve_plugin("方舟刷图"), "arknights_farming")


class FarmingRegexTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(arknights_farming_regex_enabled=True)
        patcher = patch.object(commands, "plugin_config", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_default_activity_questions_and_original_aliases_match(self):
        for text in ("这次活动刷哪关", "这次活动刷什么材料？", "本次活动刷什么？", "当前活动推荐刷哪个关卡", "活动刷什么", "这次刷什么", "活动刷图", "今天刷啥好", "  这次活动刷哪个图？  "):
            with self.subTest(text=text):
                self.assertEqual(await commands.parse_regex_command(text), ("这次刷什么", ""))

    async def test_default_material_patterns_extract_names_in_both_orders(self):
        for text in ("去哪刷 固源岩组", "去哪刷固源岩组", "材料掉落 固源岩组", "材料掉落固源岩组", "固源岩组去哪刷？", "固源岩组在哪里刷", "固源岩组在哪刷", "固源岩组怎么刷", "RMA70-12去哪里刷？"):
            expected = "RMA70-12" if text.startswith("RMA") else "固源岩组"
            with self.subTest(text=text):
                self.assertEqual(await commands.parse_regex_command(text), ("去哪刷", expected))
        self.assertEqual(await commands.parse_regex_command("去哪刷"), ("去哪刷", ""))

    async def test_defaults_reject_noncommands_and_oversized_or_multiline_text(self):
        for text in ("", "今天刷完了", "我刚刷了活动", "这次活动已经刷完了", "状态123", "难度排行榜", "活动刷图排行", "这次刷什么123", "固源岩组", "我去刷材料了", "这次活动刷哪关\n我已经知道了", "去哪刷" + "岩"*257):
            with self.subTest(text=text):
                self.assertIsNone(await commands.parse_regex_command(text))

    async def test_regex_mode_does_not_require_mentions_but_keeps_group_and_block_checks(self):
        for enabled, allowed in ((True, True), (False, True), (True, False)):
            event = GroupMessageEvent.model_validate({
                "type": "message_receive", "self_id": 9999, "time": 1,
                "data": {"message_scene": "group", "peer_id": 2101, "message_seq": 1,
                         "sender_id": 30, "time": 1, "segments": [MessageSegment.text("这次活动刷哪关").dump()]},
            })
            with patch.object(commands.plugin_settings, "is_enabled", return_value=enabled), patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=allowed)):
                state = {}
                self.assertEqual(await commands.farming_rule(SimpleNamespace(self_id="9999"), event, state), enabled and allowed)
                if enabled and allowed:
                    self.assertEqual(state["farming_command"], ("这次刷什么", ""))
        self.config.arknights_farming_regex_enabled = False
        with patch.object(commands.plugin_settings, "is_enabled", return_value=True), patch.object(commands, "parse_regex_command", AsyncMock()) as parse:
            self.assertFalse(await commands.farming_rule(SimpleNamespace(self_id="9999"), event, {}))
            parse.assert_not_awaited()

    async def test_custom_patterns_replace_defaults_and_extract_material(self):
        self.config.arknights_farming_overview_patterns = [r"活动求推荐[？?]*"]
        self.config.arknights_farming_material_patterns = [r"(?P<material>.+?)刷哪里[？?]*"]
        self.assertEqual(await commands.parse_regex_command("活动求推荐？"), ("这次刷什么", ""))
        self.assertEqual(await commands.parse_regex_command("固源岩组刷哪里？"), ("去哪刷", "固源岩组"))
        self.assertIsNone(await commands.parse_regex_command("这次刷什么"))
        self.assertIsNone(await commands.parse_regex_command("去哪刷固源岩组"))
        self.config.arknights_farming_overview_patterns = []
        self.config.arknights_farming_material_patterns = []
        self.assertIsNone(await commands.parse_regex_command("活动求推荐"))

    async def test_slow_custom_regex_is_killed_without_blocking_other_tasks(self):
        self.config.arknights_farming_overview_patterns = [r"(a+)+$"]
        self.config.arknights_farming_material_patterns = []
        processes = []
        original = asyncio.create_subprocess_exec
        async def launch(*args, **kwargs):
            process = await original(*args, **kwargs)
            processes.append(process)
            return process
        with patch.object(commands.asyncio, "create_subprocess_exec", side_effect=launch):
            task = asyncio.create_task(commands.parse_regex_command("a"*200+"!"))
            await asyncio.sleep(.03)
            self.assertFalse(task.done())
            self.assertIsNone(await asyncio.wait_for(task, 2))
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode)

    async def test_unavailable_regex_worker_skips_matching(self):
        self.config.arknights_farming_overview_patterns = [r"活动求推荐"]
        with patch.object(commands.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("unavailable"))):
            self.assertIsNone(await commands.parse_regex_command("活动求推荐"))


class FarmingConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = Config()
        self.settings = RuntimeSettings()
        self.settings.register("farming", self.config)
        self.store = SimpleNamespace(set_runtime_setting=AsyncMock(), delete_runtime_setting=AsyncMock(), list_runtime_settings=AsyncMock(return_value=[]))

    def test_config_rejects_invalid_patterns_and_missing_material_capture(self):
        for key, patterns in (
            ("overview", ["("]), ("overview", ["x"*501]), ("overview", ["a\nb"]),
            ("overview", ["x"]*21), ("material", ["(.*)去哪刷"]),
        ):
            with self.subTest(key=key, patterns=patterns), self.assertRaises(ValidationError):
                Config(**{f"arknights_farming_{key}_patterns": patterns})
        self.assertFalse(self.config.arknights_farming_regex_enabled)

    async def test_runtime_set_load_reset_and_describe(self):
        enabled = "farming.arknights_farming_regex_enabled"
        overview = "farming.arknights_farming_overview_patterns"
        materials = "farming.arknights_farming_material_patterns"
        with patch("plugins.bot_core.runtime_config.store", self.store):
            spec = await self.settings.set(enabled, "开", actor_id=2000)
            self.assertFalse(spec.restart_required)
            self.assertTrue(self.config.arknights_farming_regex_enabled)
            await self.settings.set(overview, "活动求推荐\n本次活动推荐", actor_id=2000)
            await self.settings.set(materials, json.dumps([r"(?P<material>.+?)刷哪里"]), actor_id=2000)
            self.assertEqual(self.config.arknights_farming_overview_patterns, ["活动求推荐", "本次活动推荐"])
            self.assertEqual(self.config.arknights_farming_material_patterns, [r"(?P<material>.+?)刷哪里"])
            description = await self.settings.describe("farming")
            self.assertIn(enabled + " = 开", description)
            self.assertIn("material", description)
            self.store.list_runtime_settings.return_value = [{"module": "farming", "key": "arknights_farming_regex_enabled", "value": "关"}]
            await self.settings.load()
            self.assertFalse(self.config.arknights_farming_regex_enabled)
            for name in (enabled, overview, materials):
                await self.settings.reset(name, actor_id=2000)
            self.assertEqual(tuple(self.config.arknights_farming_overview_patterns), DEFAULT_OVERVIEW_PATTERNS)
            self.assertEqual(tuple(self.config.arknights_farming_material_patterns), DEFAULT_MATERIAL_PATTERNS)
        self.store.delete_runtime_setting.assert_any_await(module="farming", key="arknights_farming_regex_enabled")

    async def test_invalid_runtime_patterns_never_reach_storage(self):
        with patch("plugins.bot_core.runtime_config.store", self.store):
            for name, value in (
                ("regex_enabled", "也许"),
                ("overview_patterns", '"not a list"'), ("overview_patterns", "[123]"),
                ("overview_patterns", "("), ("material_patterns", '["无命名组"]'),
            ):
                with self.subTest(name=name, value=value), self.assertRaises(InputError):
                    await self.settings.set(f"farming.arknights_farming_{name}", value, actor_id=2000)
        self.store.set_runtime_setting.assert_not_awaited()

    async def test_persist_failure_does_not_switch_matching_mode(self):
        self.store.set_runtime_setting.side_effect = OSError("write failed")
        with patch("plugins.bot_core.runtime_config.store", self.store), self.assertRaises(OSError):
            await self.settings.set("farming.arknights_farming_regex_enabled", "开", actor_id=2000)
        self.assertFalse(self.config.arknights_farming_regex_enabled)


class MaterialIconsTests(unittest.TestCase):
    def test_bundled_materials_are_unique_visible_and_within_atlas(self):
        metadata = json.loads((RESOURCES / "material-icons.json").read_text(encoding="utf-8"))
        icons = load_material_icons()
        self.assertEqual(set(icons), set(metadata["materials"]))
        self.assertTrue({"30013", "30063", "31113"} <= set(icons))
        self.assertEqual(len(set(map(tuple, metadata["materials"].values()))), len(icons))
        self.assertIs(load_material_icons(), icons)
        with Image.open(RESOURCES / "material-icons.webp") as atlas:
            for item_id, (x, y) in metadata["materials"].items():
                self.assertLessEqual((x+1)*metadata["cell_size"], atlas.width)
                self.assertLessEqual((y+1)*metadata["cell_size"], atlas.height)
                self.assertEqual(icons[item_id].size, (96, 96))
                self.assertIsNotNone(icons[item_id].getchannel("A").getbbox())
        self.assertNotEqual(icons["30013"].tobytes(), icons["30063"].tobytes())


class FarmingRendererTests(unittest.IsolatedAsyncioTestCase):
    async def test_overview_material_empty_and_pending_reports_render_as_images(self):
        service = make_service(fixture())
        async with service.client:
            reports = [await service.query(now=NOW), await service.query("固源岩组", now=NOW), await service.query("糖组", now=NOW+10000)]
        pending = fixture()
        pending["matrix"] = [row for row in pending["matrix"] if row["stageId"] not in {"event1", "event2"}]
        service = make_service(pending)
        async with service.client:
            reports.append(await service.query(now=NOW))
        for report in reports:
            content = render_farming_png(report)
            with Image.open(BytesIO(content)) as image:
                self.assertEqual(image.width, 960)
                self.assertGreater(image.height, 700)
                self.assertLess(image.height, 5000)
                self.assertGreater(len(image.getcolors(maxcolors=1000000)), 100)
            message = await render_farming_message(report)
            self.assertEqual(message[0].type, "image")

    async def test_cards_use_artwork_and_samples_and_compare_best_permanent_stage(self):
        service = make_service(fixture())
        async with service.client:
            report = await service.query("固源岩组", now=NOW)
        labels = []
        draw_text = ImageDraw.ImageDraw.text
        def record_text(draw, position, text, *args, **kwargs):
            labels.append(text)
            return draw_text(draw, position, text, *args, **kwargs)
        icon = Image.new("RGBA", (183, 183), (33, 155, 70, 255))
        with patch.object(ImageDraw.ImageDraw, "text", record_text), patch("plugins.arknights_farming.renderer.load_material_icons", return_value={"30013": icon}):
            content = render_farming_png(report)
        with Image.open(BytesIO(content)) as image:
            self.assertGreater(sum(count for count, color in image.getcolors(maxcolors=1000000) if color == (33, 155, 70)), 20000)
        text = "\n".join(labels)
        self.assertIn("统计样本  1,000 次", text)
        self.assertIn("对照常驻 1-7（50.0 理智/件） · 节省 50.0%", text)
        self.assertNotIn("每 100 理智", text)
        self.assertNotIn("条形图", text)
        self.assertNotIn("图标缺失", text)

    async def test_pending_data_missing_icons_and_long_names_still_render(self):
        service = make_service(fixture())
        async with service.client:
            report = await service.query("固源岩组", now=NOW)
        drop = replace(report.activity[0], material="很长的材料名称用于检查换行后的布局"*2, stage="LONG-STAGE-123456", samples=0, quantity=0)
        report = replace(report, activity=(drop,), permanent=())
        with patch("plugins.arknights_farming.renderer.load_material_icons", return_value={}):
            content = render_farming_png(report)
        with Image.open(BytesIO(content)) as image:
            self.assertEqual(image.width, 960)
            self.assertGreater(image.height, 700)

    async def test_renderer_failure_falls_back_to_useful_text(self):
        service = make_service(fixture())
        async with service.client:
            report = await service.query("固源岩组", now=NOW)
        with patch("plugins.arknights_farming.renderer.render_farming_png", side_effect=OSError("font unavailable")):
            message = await render_farming_message(report)
        text = str(message)
        self.assertIn("EV-6", text)
        self.assertIn("常驻关卡", text)
        self.assertIn("企鹅物流", text)


if __name__ == "__main__":
    unittest.main()
