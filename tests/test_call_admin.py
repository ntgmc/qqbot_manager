from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import GroupMessageEvent, MessageEvent
from nonebot.exception import FinishedException


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from plugins.call_admin import (
    call_admin,
    cooldowns,
    handle_call_admin,
    match_keyword,
    match_reminder,
    plugin_config,
    reminder_cooldowns,
    sending_calls,
)
from plugins.call_admin.config import DEFAULT_REMINDER_PATTERNS
from plugins.bot_core.interaction import HELP_CATEGORY_BY_WORD, build_help_text
from plugins.bot_core.utils import bot_command_handled


def make_event(
    text: str,
    *,
    group_id: int = 2_101,
    sender_id: int = 30,
    to_me: bool = False,
    segments: list[MessageSegment] | None = None,
    scene: str = "group",
) -> MessageEvent:
    event = MessageEvent.model_validate(
        {
            "type": "message_receive",
            "self_id": 99,
            "time": 1,
            "data": {
                "message_scene": scene,
                "peer_id": group_id,
                "message_seq": 1,
                "sender_id": sender_id,
                "time": 1,
                "segments": [
                    segment.dump()
                    for segment in (segments or [MessageSegment.text(text)])
                ],
            },
        }
    ).convert()
    event.to_me = to_me
    return event


async def stop_task(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class KeywordTests(unittest.IsolatedAsyncioTestCase):
    def test_spaced_compact_and_punctuated_calls(self) -> None:
        for text, keyword in (
            ("管理", "管理"),
            ("管理 有人刷屏", "管理"),
            ("管理有人刷屏", "管理"),
            ("管理：有人刷屏", "管理"),
            ("管理\u3000有人刷屏", "管理"),
            ("管理在吗？有人刷屏", "管理"),
            ("呼叫管理 有人刷屏", "呼叫管理"),
            ("呼叫管理有人刷屏", "呼叫管理"),
            ("举报 有人发广告", "举报"),
            ("举报有人发广告", "举报"),
            ("召唤管理 请查看消息", "召唤管理"),
            ("召唤管理请查看消息", "召唤管理"),
        ):
            with self.subTest(text=text):
                self.assertEqual(match_keyword(text), keyword)

    def test_ordinary_words_and_quoted_examples_do_not_match(self) -> None:
        for text in (
            "管理学讨论", "管理员今天不在", "管理后台", "举报机制",
            "举报奖励", "来人", "来人帮忙", "来人间凑数", "来人啊的歌词",
            "呼叫管理器", "呼叫管理学讨论",
            "我想找管理", "“管理 有人刷屏”", "> 管理 有人刷屏",
            "`管理 有人刷屏`", "状态123", "难度排行榜",
        ):
            with self.subTest(text=text):
                self.assertIsNone(match_keyword(text))

    def test_custom_keywords_and_longest_match(self) -> None:
        with patch.object(plugin_config, "call_admin_keywords", {"值班", "值班管理"}):
            for text in ("值班管理 有人刷屏", "值班管理有人刷屏"):
                self.assertEqual(match_keyword(text), "值班管理")
            self.assertEqual(match_keyword("值班"), "值班")
            self.assertIsNone(match_keyword("值班表"))
            self.assertIsNone(match_keyword("管理 有人刷屏"))

    def test_fixed_call_works_with_custom_keywords_and_regex_metacharacters(self) -> None:
        with patch.object(plugin_config, "call_admin_keywords", {"值班+"}):
            for text in ("呼叫管理 有人刷屏", "呼叫管理有人刷屏"):
                self.assertEqual(match_keyword(text), "呼叫管理")
            self.assertEqual(match_keyword("值班+ 有人刷屏"), "值班+")
            self.assertIsNone(match_keyword("值班班 有人刷屏"))

    async def test_conflict_reminder_patterns(self) -> None:
        for text in (
            "再说群要没了", "再说下去这群就要没了！", "再聊群就没了",
            "再发本群就要被封了", "再吵群要炸了", "管理呢管一下",
            "管理员呢，处理一下", "管理在吗？看一下", "群管理赶紧管一下",
            "管理管一下", "别吵了，叫管理员", "别再骂了，管理",
            "管理 有人刷屏", "管理有人刷屏", "举报：有人发广告",
        ):
            with self.subTest(text=text):
                self.assertTrue(await match_reminder(text))
        for text in (
            "来人", "来人帮忙", "来人啊", "管理员今天不在", "管理学讨论",
            "管理后台", "举报机制", "再说群要没了的歌词", "再说群还在",
            "管理呢的歌词", "别吵了我们继续", "“再说群要没了”",
            "> 管理呢管一下", "`管理呢管一下`", "状态123", "难度排行榜",
        ):
            with self.subTest(text=text):
                self.assertFalse(await match_reminder(text))
        with patch.object(plugin_config, "call_admin_keywords", {"来人", "值班+"}):
            self.assertFalse(await match_reminder("来人帮忙"))
            self.assertTrue(await match_reminder("值班+ 有人刷屏"))
            self.assertFalse(await match_reminder("值班班 有人刷屏"))

    async def test_custom_reminder_patterns_replace_defaults_and_can_be_disabled(self) -> None:
        with patch.object(plugin_config, "call_admin_reminder_patterns", [r"(?:别再|不要)刷屏[！!]*$"]):
            self.assertTrue(await match_reminder("不要刷屏！"))
            self.assertTrue(await match_reminder("别再刷屏"))
            self.assertFalse(await match_reminder("再说群要没了"))
            self.assertFalse(await match_reminder("不要刷屏的歌词"))
        with patch.object(plugin_config, "call_admin_reminder_patterns", []):
            self.assertFalse(await match_reminder("管理呢管一下"))
            self.assertTrue(await match_reminder("呼叫管理 有人刷屏"))

    async def test_slow_custom_regex_times_out_without_blocking_other_messages(self) -> None:
        with patch.object(plugin_config, "call_admin_reminder_patterns", [r"(a+)+$"]):
            task = asyncio.create_task(match_reminder("a" * 1000 + "!"))
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            self.assertTrue(await match_reminder("呼叫管理 有人刷屏"))
            self.assertFalse(await asyncio.wait_for(task, 2))

    async def test_unavailable_regex_worker_skips_custom_hint(self) -> None:
        with (
            patch.object(plugin_config, "call_admin_reminder_patterns", [r"别再刷屏$"]),
            patch("plugins.call_admin.asyncio.create_subprocess_exec", AsyncMock(side_effect=OSError("unavailable"))),
        ):
            self.assertFalse(await match_reminder("别再刷屏"))
            self.assertTrue(await match_reminder("呼叫管理 有人刷屏"))

    def test_help_visibility_and_category(self) -> None:
        word = "呼叫管理"
        self.assertEqual(HELP_CATEGORY_BY_WORD[word], "群聊求助与头衔")
        for role in ("member", "admin", "owner"):
            with self.subTest(role=role):
                self.assertIn("群聊求助与头衔", build_help_text(
                    role, management_entry=False, enabled_plugins={"call_admin"},
                ))
                self.assertIn(word, build_help_text(
                    role, management_entry=False, topic="群聊求助与头衔",
                    enabled_plugins={"call_admin"},
                ))
                command_help = build_help_text(
                    role, management_entry=False, topic=word,
                    enabled_plugins={"call_admin"},
                )
                self.assertIn("@Bot 呼叫管理 [说明]", command_help)
                self.assertIn("转发到管理群", command_help)
        for options in (
            {"management_entry": False, "enabled_plugins": set()},
            {"management_entry": True},
            {"management_entry": True, "private_chat": True},
        ):
            with self.subTest(options=options):
                self.assertNotIn(word, build_help_text(
                    "owner", topic="群聊求助与头衔", **options,
                ))


class CallReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        sending_calls.clear()
        self.addCleanup(sending_calls.clear)
        self.bot = SimpleNamespace(
            self_id="99",
            get_group_info=AsyncMock(return_value=SimpleNamespace(group_name="测试群")),
            get_group_member_list=AsyncMock(return_value=[]),
            send_group_message=AsyncMock(),
        )
        for patcher in (
            patch.dict(cooldowns, {}, clear=True),
            patch.dict(reminder_cooldowns, {}, clear=True),
            patch.object(plugin_config, "call_admin_cooldown_seconds", 60),
            patch.object(plugin_config, "call_admin_reminder_patterns", list(DEFAULT_REMINDER_PATTERNS)),
            patch("plugins.call_admin.response_blocks.allows_response", AsyncMock(return_value=True)),
            patch("plugins.call_admin.plugin_settings.is_enabled", return_value=True),
            patch("plugins.call_admin.time", SimpleNamespace(monotonic=lambda: 100.0)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(call_admin, "finish", AsyncMock(side_effect=FinishedException))
        self.finish = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_unaddressed_calls_and_conflicts_get_fixed_hint_without_forwarding(self) -> None:
        for text in (
            "管理", "管理 有人刷屏", "管理有人刷屏", "举报：有人发广告",
            "再说群要没了", "管理呢管一下",
        ):
            with self.subTest(text=text):
                reminder_cooldowns.clear()
                event = make_event(text)
                with self.assertRaises(FinishedException):
                    await handle_call_admin(self.bot, event)
                message = self.finish.call_args.args[0]
                self.assertEqual(message[0].type, "reply")
                self.assertEqual(message[0].data["message_seq"], event.data.message_seq)
                self.assertEqual(
                    message.extract_plain_text(),
                    "联系管理员请发送：@Bot 呼叫管理 [说明]。",
                )
                self.assertTrue(bot_command_handled(event))
        self.bot.get_group_info.assert_not_awaited()
        self.bot.get_group_member_list.assert_not_awaited()
        self.bot.send_group_message.assert_not_awaited()
        self.assertEqual(cooldowns, {})

    async def test_reminder_backoff_is_shared_by_group_and_resets_after_quiet(self) -> None:
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, make_event("管理"))
        self.assertEqual(reminder_cooldowns[2_101], (100.0, 160.0, 60))
        for now, text in ((110.0, "举报"), (159.0, "管理呢管一下")):
            with patch("plugins.call_admin.time.monotonic", return_value=now):
                event = make_event(text, sender_id=31)
                await handle_call_admin(self.bot, event)
                self.assertTrue(bot_command_handled(event))
        self.assertEqual(self.finish.await_count, 1)
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, make_event("举报", group_id=2_102))
        for now, interval in (
            (160.0, 120), (280.0, 240), (520.0, 480), (1000.0, 900), (1900.0, 900),
        ):
            with patch("plugins.call_admin.time.monotonic", return_value=now):
                with self.assertRaises(FinishedException):
                    await handle_call_admin(self.bot, make_event("再说群要没了", sender_id=31))
            self.assertEqual(reminder_cooldowns[2_101], (now, now + interval, interval))
        # Suppressed matches keep an active conversation from resetting the backoff.
        with patch("plugins.call_admin.time.monotonic", return_value=2799.0):
            await handle_call_admin(self.bot, make_event("管理"))
        with patch("plugins.call_admin.time.monotonic", return_value=3700.0):
            with self.assertRaises(FinishedException):
                await handle_call_admin(self.bot, make_event("管理"))
        self.assertEqual(reminder_cooldowns[2_101], (3700.0, 4600.0, 900))
        with patch("plugins.call_admin.time.monotonic", return_value=5500.0):
            with self.assertRaises(FinishedException):
                await handle_call_admin(self.bot, make_event("管理"))
        self.assertEqual(reminder_cooldowns[2_101], (5500.0, 5560.0, 60))
        self.assertEqual(self.finish.await_count, 9)
        self.assertEqual(cooldowns, {})

    async def test_reminder_backoff_respects_custom_base_cooldown(self) -> None:
        for base, second_interval in ((10, 20), (3600, 3600)):
            with self.subTest(base=base), patch.object(
                plugin_config, "call_admin_cooldown_seconds", base,
            ):
                reminder_cooldowns.clear()
                with self.assertRaises(FinishedException):
                    await handle_call_admin(self.bot, make_event("管理"))
                with patch("plugins.call_admin.time.monotonic", return_value=100.0 + base - 1):
                    await handle_call_admin(self.bot, make_event("管理", sender_id=31))
                with patch("plugins.call_admin.time.monotonic", return_value=100.0 + base):
                    with self.assertRaises(FinishedException):
                        await handle_call_admin(self.bot, make_event("管理"))
                self.assertEqual(reminder_cooldowns[2_101][2], second_interval)

    async def test_reminder_does_not_block_spaced_or_compact_addressed_calls(self) -> None:
        for text in ("呼叫管理 有人刷屏", "呼叫管理有人刷屏"):
            with self.subTest(text=text):
                cooldowns.clear()
                reminder_cooldowns[2_101] = (100.0, 1000.0, 900)
                with self.assertRaises(FinishedException):
                    await handle_call_admin(self.bot, make_event(text, to_me=True))
                self.assertEqual(cooldowns[(2_101, 30)], 100.0)
                self.assertEqual(reminder_cooldowns[2_101], (100.0, 1000.0, 900))
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, make_event("举报 有人发广告", to_me=True))
        self.assertEqual(self.bot.send_group_message.await_count, 2)

    async def test_concurrent_calls_for_same_member_send_only_once(self) -> None:
        for stage in ("get_group_info", "send_group_message"):
            with self.subTest(stage=stage):
                cooldowns.clear()
                self.bot.send_group_message.reset_mock()
                entered, release = asyncio.Event(), asyncio.Event()

                async def delayed(**kwargs):
                    entered.set()
                    await release.wait()
                    return SimpleNamespace(group_name="测试群")

                with patch.object(self.bot, stage, AsyncMock(side_effect=delayed)):
                    first = asyncio.create_task(handle_call_admin(
                        self.bot, make_event("管理 有人刷屏", to_me=True),
                    ))
                    self.addAsyncCleanup(stop_task, first)
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertEqual(sending_calls, {(2_101, 30)})
                    # A pending send still excludes duplicates after the cooldown duration.
                    with patch("plugins.call_admin.time.monotonic", return_value=200.0):
                        with self.assertRaises(FinishedException):
                            await handle_call_admin(self.bot, make_event("举报有人发广告", to_me=True))
                    self.assertFalse(first.done())
                    release.set()
                    with self.assertRaises(FinishedException):
                        await asyncio.wait_for(first, 1)
                    self.bot.send_group_message.assert_awaited_once()
                self.assertEqual(sending_calls, set())
                self.assertEqual(cooldowns, {(2_101, 30): 100.0})

    async def test_pending_call_does_not_block_other_members_or_groups(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(**kwargs):
            if not entered.is_set():
                entered.set()
                await release.wait()

        self.bot.send_group_message.side_effect = delayed
        first = asyncio.create_task(handle_call_admin(
            self.bot, make_event("管理 有人刷屏", to_me=True),
        ))
        self.addAsyncCleanup(stop_task, first)
        await asyncio.wait_for(entered.wait(), 1)
        for event in (
            make_event("管理 有人刷屏", sender_id=31, to_me=True),
            make_event("管理 有人刷屏", group_id=2_102, to_me=True),
        ):
            with self.assertRaises(FinishedException):
                await handle_call_admin(self.bot, event)
        self.assertEqual(self.bot.send_group_message.await_count, 3)
        self.assertEqual(sending_calls, {(2_101, 30)})
        release.set()
        with self.assertRaises(FinishedException):
            await asyncio.wait_for(first, 1)
        self.assertEqual(sending_calls, set())
        self.assertEqual(set(cooldowns), {(2_101, 30), (2_101, 31), (2_102, 30)})

    async def test_failed_send_releases_member_for_immediate_retry(self) -> None:
        self.bot.send_group_message.side_effect = [OSError("offline"), None]
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, make_event("管理 有人刷屏", to_me=True))
        self.assertEqual(cooldowns, {})
        self.assertEqual(sending_calls, set())
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, make_event("管理有人刷屏", to_me=True))
        self.assertEqual(self.bot.send_group_message.await_count, 2)
        self.assertEqual(cooldowns, {(2_101, 30): 100.0})
        self.assertEqual(sending_calls, set())

    async def test_preparation_failure_releases_member_for_retry(self) -> None:
        with patch("plugins.call_admin.ZoneInfo", side_effect=RuntimeError("timezone unavailable")):
            with self.assertRaises(RuntimeError):
                await handle_call_admin(self.bot, make_event("管理 有人刷屏", to_me=True))
            self.assertEqual(sending_calls, set())
            self.assertEqual(cooldowns, {})
            self.bot.send_group_message.assert_not_awaited()
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, make_event("管理 有人刷屏", to_me=True))
        self.bot.send_group_message.assert_awaited_once()
        self.assertEqual(sending_calls, set())

    async def test_cancelled_call_releases_member_for_retry(self) -> None:
        for stage in ("get_group_info", "send_group_message"):
            with self.subTest(stage=stage):
                cooldowns.clear()
                entered = asyncio.Event()

                async def delayed(**kwargs):
                    entered.set()
                    await asyncio.Event().wait()

                with patch.object(self.bot, stage, AsyncMock(side_effect=delayed)):
                    task = asyncio.create_task(handle_call_admin(
                        self.bot, make_event("管理 有人刷屏", to_me=True),
                    ))
                    self.addAsyncCleanup(stop_task, task)
                    await asyncio.wait_for(entered.wait(), 1)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertEqual(sending_calls, set())
                self.assertEqual(cooldowns, {})
                with self.assertRaises(FinishedException):
                    await handle_call_admin(self.bot, make_event("管理有人刷屏", to_me=True))
                self.assertEqual(cooldowns, {(2_101, 30): 100.0})

    async def test_cooldown_starts_when_forwarding_succeeds(self) -> None:
        with patch("plugins.call_admin.time.monotonic", side_effect=[100.0, 200.0]):
            with self.assertRaises(FinishedException):
                await handle_call_admin(self.bot, make_event("管理 有人刷屏", to_me=True))
        self.assertEqual(cooldowns, {(2_101, 30): 200.0})

    async def test_ordinary_chat_and_messages_directed_to_others_are_ignored(self) -> None:
        reply_event = make_event("管理 有人刷屏")
        reply_event.reply = reply_event.data.model_copy(update={"sender_id": 42})
        events = [
            make_event("管理学讨论"),
            make_event("举报机制"),
            make_event("来人帮忙"),
            make_event("呼叫管理器"),
            make_event("再说群要没了", to_me=True),
            make_event("管理呢管一下", to_me=True),
            make_event("我想找管理"),
            make_event("“管理 有人刷屏”"),
            make_event("管理", sender_id=99),
            reply_event,
            make_event("", segments=[MessageSegment.reply(42), MessageSegment.text("管理")]),
            make_event("", segments=[MessageSegment.text(" "), MessageSegment.mention(42), MessageSegment.text("管理")]),
            make_event("", segments=[MessageSegment.text("管理 "), MessageSegment.mention(99), MessageSegment.text("有人刷屏")]),
        ]
        for event in events:
            with self.subTest(message=str(event.get_message())):
                await handle_call_admin(self.bot, event)
                self.assertFalse(bot_command_handled(event))
        self.finish.assert_not_awaited()
        self.bot.send_group_message.assert_not_awaited()
        self.assertEqual(reminder_cooldowns, {})

    async def test_forwarded_calls_are_plain_text_without_member_lookup(self) -> None:
        for group_lookup_fails in (False, True):
            with self.subTest(group_lookup_fails=group_lookup_fails):
                cooldowns.clear()
                self.bot.get_group_info.side_effect = OSError("offline") if group_lookup_fails else None
                event = make_event("", to_me=True, segments=[
                    MessageSegment.text("呼叫管理 "), MessageSegment.mention(42),
                    MessageSegment.text(" 有人刷屏"),
                ])
                with self.assertRaises(FinishedException):
                    await handle_call_admin(self.bot, event)
                forwarded = self.bot.send_group_message.call_args.kwargs
                self.assertEqual(forwarded["group_id"], 1000)
                self.assertEqual([segment.type for segment in forwarded["message"]], ["text"])
                content = forwarded["message"][0].data["text"]
                self.assertIn("来源群：2101" if group_lookup_fails else "来源群：测试群（2101）", content)
                self.assertIn("召唤者：30", content)
                self.assertIn("触发词：呼叫管理", content)
                self.assertIn("有人刷屏", content)
                self.assertIn("消息序号：1", content)
        self.bot.get_group_member_list.assert_not_awaited()

    async def test_report_target_mentions_are_preserved(self) -> None:
        event = make_event("", segments=[
            MessageSegment.text("举报 "), MessageSegment.mention(42),
            MessageSegment.text(" 发广告"),
        ])
        with self.assertRaises(FinishedException):
            await handle_call_admin(self.bot, event)
        self.bot.send_group_message.assert_not_awaited()

    async def test_reminders_respect_plugin_scope_and_response_blocks(self) -> None:
        for event in (
            make_event("管理", group_id=1_000),
            make_event("管理", scene="friend"),
            make_event("管理", scene="temp"),
        ):
            await handle_call_admin(self.bot, event)
        with patch("plugins.call_admin.plugin_settings.is_enabled", return_value=False):
            await handle_call_admin(self.bot, make_event("管理"))
        with patch("plugins.call_admin.response_blocks.allows_response", AsyncMock(return_value=False)):
            await handle_call_admin(self.bot, make_event("管理"))
        self.finish.assert_not_awaited()
        self.bot.send_group_message.assert_not_awaited()
        self.assertEqual(reminder_cooldowns, {})


class CallScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_group_does_not_call_admin(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 99,
                "time": 1,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 1,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [MessageSegment.text("管理 有人刷屏").dump()],
                },
            }
        )
        event.to_me = True
        bot = SimpleNamespace(send_group_message=AsyncMock())
        with (
            patch(
                "plugins.call_admin.response_blocks.allows_response",
                AsyncMock(return_value=True),
            ),
            patch(
                "plugins.call_admin.plugin_settings.is_enabled",
                return_value=False,
            ),
        ):
            await handle_call_admin(bot, event)

        bot.send_group_message.assert_not_awaited()
