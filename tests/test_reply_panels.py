from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky import Message
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent


nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    managed_group_ids={2101, 2102}, super_admin_user_ids={2001},
)
nonebot.require("plugins.bot_core")

from plugins.arknights_reminders import commands as reminders
from plugins.maa_download import commands as maa
from plugins.manager_suite import commands as manager
from plugins.operator_guess import commands as guess
from plugins.prts_difficulty import commands as prts
from plugins import request_manager


PANEL_TEXT = "查询结果\n第一项：正常\n第二项：待处理"


def event(text: str, *, private: bool = False):
    event_type = FriendMessageEvent if private else GroupMessageEvent
    return event_type.model_validate({
        "time": 1, "self_id": 99,
        "data": {
            "message_scene": "friend" if private else "group",
            "peer_id": 2000 if private else 2101,
            "message_seq": 6, "sender_id": 2000, "time": 1,
            "segments": [{"type": "mention", "data": {"user_id": 99}},
                         {"type": "text", "data": {"text": text}}],
        },
    })


class ReplyFinished(Exception):
    pass


class ReplyPanelTests(unittest.IsolatedAsyncioTestCase):
    async def finish_reply(self, matcher, handler, bot, message_event, state):
        with patch.object(matcher, "finish", AsyncMock(side_effect=ReplyFinished)) as finish:
            with self.assertRaises(ReplyFinished):
                await handler(bot, message_event, state)
        finish.assert_awaited_once()
        return finish.await_args.args[0]

    def assert_panel(self, message, *, mention: bool = False):
        self.assertIsInstance(message, Message)
        self.assertTrue(message["image"])
        self.assertEqual(bool(message["mention"]), mention)
        if mention:
            self.assertEqual(message[0].data["user_id"], 2000)

    async def test_manager_group_and_private_queries_use_images_but_writes_keep_text(self):
        bot = SimpleNamespace(self_id="99", send=AsyncMock())
        with (
            patch.object(manager.response_blocks, "allows_response", AsyncMock(return_value=True)),
            patch.object(manager.plugin_settings, "allowed_group_ids", return_value={2101}),
            patch.object(manager.plugin_settings, "is_enabled", return_value=True),
            patch.object(manager.permissions, "alias_map", AsyncMock(return_value={})),
            patch.object(manager.permissions, "require_role", AsyncMock(return_value="owner")),
            patch.object(manager, "execute_command", AsyncMock(return_value=PANEL_TEXT)),
        ):
            for private in (False, True):
                await manager.handle_admin_command(bot, event("2101 状态" if private else "状态", private=private), {})
                self.assert_panel(bot.send.await_args.args[1], mention=not private)
            await manager.handle_admin_command(bot, event("禁言123 1"), {})
            message = bot.send.await_args.args[1]
            self.assertFalse(message["image"])
            self.assertEqual(message.extract_plain_text(), " " + PANEL_TEXT)

    async def test_prts_queries_and_sync_status_use_images_and_errors_stay_text(self):
        bot = SimpleNamespace(self_id="99")
        handlers = {
            "关卡难度TO-S-1": "_handle_stage_query",
            "活动难度排行1": "_handle_event_ranking",
            "难度排行普通": "_handle_ranking",
            "低配排行普通": "_handle_ranking",
            "干员排行出场": "_handle_operator_ranking",
            "干员统计能天使": "_handle_operator_query",
        }
        for command, handler in handlers.items():
            with self.subTest(command=command), patch.object(prts, handler, AsyncMock(return_value=PANEL_TEXT)):
                message = await self.finish_reply(prts.prts_commands, prts.handle_prts_command, bot, event(command), {"prts_command": command})
                self.assert_panel(message)
        service = SimpleNamespace(get_sync_status=AsyncMock())
        with (
            patch.object(prts, "get_service", return_value=service),
            patch.object(prts, "_format_status", return_value=PANEL_TEXT),
        ):
            message = await self.finish_reply(prts.prts_commands, prts.handle_prts_command, bot, event("作业数据状态"), {"prts_command": "作业数据状态"})
            self.assert_panel(message)
        with patch.object(prts, "get_service", return_value=None):
            message = await self.finish_reply(prts.prts_commands, prts.handle_prts_command, bot, event("作业数据状态"), {"prts_command": "作业数据状态"})
            self.assertIsInstance(message, str)

    async def test_reminder_queries_preserve_group_mention_and_confirmations_stay_text(self):
        bot = SimpleNamespace(self_id="99")
        with patch.object(reminders, "_handle_member_command", AsyncMock(return_value=PANEL_TEXT)):
            message = await self.finish_reply(reminders.reminder_commands, reminders.handle_reminder_command, bot, event("提醒列表"), {"arknights_reminder_command": "提醒列表"})
            self.assert_panel(message, mention=True)
        prompt = "请在 120 秒内发送“提醒管理 确认”。"
        with patch.object(reminders, "_handle_admin_command", AsyncMock(return_value=prompt)):
            message = await self.finish_reply(reminders.reminder_commands, reminders.handle_reminder_command, bot, event("提醒管理 删除 #12"), {"arknights_reminder_command": "提醒管理 删除 #12"})
            self.assertFalse(message["image"])
            self.assertIn(prompt, message.extract_plain_text())

    async def test_request_queries_use_images_and_review_results_stay_text(self):
        bot = SimpleNamespace(self_id="99")
        with patch.object(request_manager, "execute_request_command", AsyncMock(return_value=PANEL_TEXT)):
            for private in (False, True):
                for arguments in ((), ("待审", "10")):
                    message = await self.finish_reply(request_manager.request_commands, request_manager.handle_request_command, bot, event("请求管理", private=private), {request_manager.STATE_KEY: arguments})
                    self.assert_panel(message, mention=not private)
            message = await self.finish_reply(request_manager.request_commands, request_manager.handle_request_command, bot, event("请求管理 同意 12", private=True), {request_manager.STATE_KEY: ("同意", "12")})
            self.assertEqual(message, PANEL_TEXT)

    async def test_maa_panels_keep_download_urls_as_clickable_text(self):
        bot = SimpleNamespace(self_id="99")
        client = SimpleNamespace(fetch_release=AsyncMock(), select_asset=lambda *args: object(), resolve_mirrors=AsyncMock(return_value=(object(), (SimpleNamespace(available=True),))), config=SimpleNamespace(maa_mirror_max_links=1))
        url_text = "MAA 下载\nhttps://example.com/MAA.zip"
        with (
            patch.object(maa, "get_release_client", return_value=client),
            patch.object(maa, "_format_release", return_value=PANEL_TEXT),
            patch.object(maa, "_format_download", return_value=url_text),
            patch.object(maa, "_require_channel_permission", AsyncMock()),
        ):
            message = await self.finish_reply(maa.maa_commands, maa.handle_maa_command, bot, event("MAA版本"), {"maa_command": "MAA版本"})
            self.assert_panel(message)
            message = await self.finish_reply(maa.maa_commands, maa.handle_maa_command, bot, event("MAA下载"), {"maa_command": "MAA下载"})
            self.assertEqual(message, url_text)

    async def test_guess_statistics_use_images(self):
        bot = SimpleNamespace(self_id="99")
        service = SimpleNamespace(leaderboard_text=AsyncMock(return_value=PANEL_TEXT), player_text=AsyncMock(return_value=PANEL_TEXT), status_text=lambda _: PANEL_TEXT)
        with (
            patch.object(guess, "get_service", return_value=service),
            patch.object(guess.response_blocks, "allows_response", AsyncMock(return_value=True)),
        ):
            for command in ("猜干员排行", "猜干员积分", "猜干员状态"):
                message = await self.finish_reply(guess.operator_guess, guess.handle_operator_guess, bot, event(command), {"operator_guess_command": command})
                self.assert_panel(message)
