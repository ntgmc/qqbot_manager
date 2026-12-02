from __future__ import annotations

import base64
import threading
import unittest
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

from tests import test_arknights_reminders as reminder_fixture  # noqa: F401
from plugins.arknights_reminders import commands, today_renderer
from plugins.arknights_reminders.models import ReminderEvent
from plugins.arknights_reminders.today import build_today_overview, build_today_text
from tests.test_reply_panels import ReplyFinished, event


def sample_overview():
    now = int(datetime(2026, 8, 18, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    rows = (
        ("活动关卡", "SideStory「直到大地变成一颗酸橙」活动关卡", 7_200, "activity"),
        ("免费寻访", "限定寻访 · 每日免费单抽", 28_800, "free"),
        ("活动商店", "旅行者的背包 · 活动代币兑换", 2 * 86_400, "exchange"),
        ("黄票商店", "180黄票干员刷新（中坚）：远牙", 2 * 86_400 - 8 * 3_600, "recurring:yellow-shop:kernel:2026-08-20"),
        ("周常", "明日方舟周常重置", 6 * 86_400 - 8 * 3_600, "recurring:weekly:2026-08-24"),
        ("黄票商店", "180黄票干员刷新（标准）：逻各斯", 9 * 86_400 - 8 * 3_600, "recurring:yellow-shop:2026-08-27"),
        ("月常", "明日方舟月常重置", 14 * 86_400 - 8 * 3_600, "recurring:monthly:2026-09-01"),
    )
    items = [
        ReminderEvent(
            id=index, canonical_key=key, source_kind="prts", title=title,
            category=category, body=(
                "检查每周任务、剿灭作战报酬，以及可能过期的周期限理智药剂。"
                if category == "周常" else "检查绿票商店、黄票商店和肉鸽月度小队。"
            ), deadline_at=now + offset, scope_group_id=None, status="active",
            manual_locked=False, source_url="", updated_at=now,
        )
        for index, (category, title, offset, key) in enumerate(rows, 1)
    ]
    return build_today_overview(
        items, now=now, timezone_name="Asia/Shanghai",
        enabled_plugins={"prts_difficulty", "maa_download"},
    )


class TodayRendererTests(unittest.TestCase):
    def render_and_record(self, overview):
        drawn = []
        original = ImageDraw.ImageDraw.text

        def record(draw, xy, value, **kwargs):
            bounds = draw.textbbox(xy, value, font=kwargs["font"], anchor=kwargs["anchor"])
            self.assertGreaterEqual(bounds[0], 0, value)
            self.assertGreaterEqual(bounds[1], 0, value)
            self.assertLessEqual(bounds[2], draw._image.width, value)
            self.assertLessEqual(bounds[3], draw._image.height, value)
            drawn.append(value)
            return original(draw, xy, value, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", record):
            content = today_renderer.render_today_png(overview)
        with Image.open(BytesIO(content)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.width, today_renderer.WIDTH)
            self.assertEqual(image.getpixel((0, 0)), (245, 207, 88))
        return content, "".join(drawn)

    def test_custom_cards_render_all_sections_without_markdown(self):
        overview = sample_overview()
        content, text = self.render_and_record(overview)
        with Image.open(BytesIO(content)) as image:
            self.assertLess(image.height, 2500)
        for value in ("今日方舟", "近期截止", "商店轮换", "周常提醒", "常用查询", "远牙", "逻各斯", "24小时内"):
            self.assertIn(value, text)
        for command, description in overview.entries:
            self.assertIn(command, text)
            self.assertIn(description, text)
        self.assertEqual(text.count("提及或回复 Bot"), 1)
        self.assertNotIn("01 / 01", text)
        self.assertNotIn("今日方舟 / 常用查询", text)

    def test_long_titles_notes_and_queries_preserve_text_in_one_long_image(self):
        overview = sample_overview()
        first = overview.sections[0]
        title = "很长的活动标题 [TEST]「直到大地变成一颗酸橙」" * 18
        items = tuple(replace(first.items[0], id=index, title=title) for index in range(11))
        note = "检查任务与奖励领取，不要遗漏剩余活动代币。" * 100
        command, description = ("很长的查询命令" * 12, "很长的查询说明" * 12)
        overview = replace(
            overview, sections=(replace(first, items=items, note=note), *overview.sections[1:]),
            entries=(*overview.entries, (command, description)),
        )
        content, text = self.render_and_record(overview)
        with Image.open(BytesIO(content)) as image:
            self.assertGreater(image.height, 2400)
        self.assertEqual(text.count(title), 8)
        self.assertIn(note, text)
        self.assertIn(command, text)
        self.assertIn(description, text)
        self.assertIn("另有 3 项", text)
        self.assertIn("常用查询", text)
        self.assertNotIn(" /  续", text)

    def test_empty_sections_and_timezone_are_visible(self):
        overview = build_today_overview(
            [], now=sample_overview().now, timezone_name="UTC", enabled_plugins=set()
        )
        _, text = self.render_and_record(overview)
        for section in overview.sections:
            self.assertIn(section.empty_text, text)
        self.assertIn("UTC", text)
        self.assertNotIn("MAA版本", text)
        self.assertNotIn("关卡难度", text)


class TodayMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_rendering_runs_off_event_loop_and_returns_one_png_segment(self):
        main_thread = threading.get_ident()
        render = today_renderer.render_today_png

        def check_thread(overview):
            self.assertNotEqual(threading.get_ident(), main_thread)
            return render(overview)

        with patch.object(today_renderer, "render_today_png", side_effect=check_thread):
            message = await today_renderer.render_today_message(sample_overview())
        self.assertEqual(len(message), 1)
        self.assertEqual(message[0].type, "image")
        self.assertTrue(base64.b64decode(message[0].data["uri"][9:]).startswith(b"\x89PNG"))

    async def test_failure_returns_the_complete_text(self):
        overview = sample_overview()
        with patch.object(today_renderer, "render_today_png", side_effect=OSError):
            message = await today_renderer.render_today_message(overview)
        self.assertFalse(message["image"])
        self.assertEqual(message.extract_plain_text(), build_today_text(overview))

    async def test_today_command_uses_custom_renderer_and_preserves_member_mention(self):
        overview = sample_overview()
        with (
            patch.object(commands, "_handle_member_command", AsyncMock(return_value=overview)),
            patch.object(commands, "render_text_panel", AsyncMock()) as markdown,
            patch.object(commands.reminder_commands, "finish", AsyncMock(side_effect=ReplyFinished)) as finish,
        ):
            with self.assertRaises(ReplyFinished):
                await commands.handle_reminder_command(
                    SimpleNamespace(self_id="99"), event("今日方舟"),
                    {"arknights_reminder_command": "今日方舟"},
                )
        markdown.assert_not_called()
        message = finish.await_args.args[0]
        self.assertEqual(message[0].type, "mention")
        self.assertEqual(message[0].data["user_id"], 2000)
        self.assertEqual(len(message["image"]), 1)
