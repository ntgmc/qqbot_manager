from __future__ import annotations

import asyncio
import gc
import json
import sqlite3
import tempfile
import time
import unittest
import warnings
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    GroupMessageEvent,
    MessageEvent,
)


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
    recall_max_messages=100,
)

from plugins.manager_suite.database import (
    DEFAULT_MANAGEMENT_GROUP_ID,
    Database,
    plugin_config,
)
from plugins.manager_suite import commands as manager_commands
from plugins.manager_suite.config import Config
from plugins.manager_suite.interaction import (
    COMMAND_SPECS,
    CommandContext,
    ConfirmationDraft,
    ConfirmationStore,
    InputError,
    PlatformFailure,
    PermissionDenied,
    build_help_text,
    parse_flat_command,
    parse_time_range,
    role_allows,
    role_is_above,
    validate_alias,
)
from plugins.manager_suite.llm_client import LLMClient, LLMResponseError
from plugins.manager_suite.locks import (
    handle_group_whole_mute_event,
    lock_group,
    unlock_expired_groups,
)
from plugins.manager_suite.management import (
    _member_target,
    _qq_target,
    confirmations,
    execute_confirmation,
    handle_audit,
    handle_analysis,
    handle_export,
    handle_global_forbidden_words,
    handle_global_welcome,
    handle_join_verification,
    handle_management_groups,
    handle_mute,
    handle_recall,
    handle_title_request,
    handle_title_request_settings,
    handle_welcome,
    handle_warn,
)
from plugins.manager_suite.member_stats import (
    GroupScanResult,
    execute_member_cleanup,
    get_cleanup_candidates,
    get_inactive_members,
    run_automatic_cleanups,
    select_cleanup_batch,
)
from plugins.manager_suite.notifications import send_admin_alert, send_owner_alert
from plugins.manager_suite.policy import (
    GroupWelcomePolicy,
    ManagementGroupPolicy,
    PolicyCache,
    PolicySnapshot,
    handle_forbidden_message,
    handle_join_request,
    handle_member_increase,
    normalize_forbidden_text,
    policy_cache,
)
from plugins.manager_suite.permissions import (
    PermissionService,
    permissions,
    target_group_ids,
)
from plugins.manager_suite.verification import (
    calculate_325_easter_egg_threshold,
    cancel_group_verifications,
    choose_verification_question,
    generate_325_easter_egg_question,
    generate_arithmetic_question,
    handle_group_verification_answer,
    handle_private_verification_message,
    handle_verification_member_decrease,
    hash_verification_answer,
    normalize_verification_answer,
    process_verification_challenges,
    start_join_verification,
)
from plugins.manager_suite.utils import bot_command_handled


def get_spec(word: str, scope: str = "group"):
    return next(
        spec
        for spec in COMMAND_SPECS
        if spec.word == word and spec.scope == scope
    )


def make_policy_snapshot(
    *,
    blacklist: frozenset[int] = frozenset(),
    words: tuple[tuple[int, int, int | None, str], ...] = (),
    welcome_text: str = "",
    welcome_enabled: bool = False,
    welcome_overrides: dict[int, GroupWelcomePolicy] | None = None,
) -> PolicySnapshot:
    return PolicySnapshot(
        blacklists={DEFAULT_MANAGEMENT_GROUP_ID: blacklist},
        words=words,
        whitelist=frozenset(),
        settings={
            DEFAULT_MANAGEMENT_GROUP_ID: ManagementGroupPolicy(
                forbidden_sync_enabled=False,
                welcome_text=welcome_text,
                welcome_enabled=welcome_enabled,
            )
        },
        assignments={},
        welcome_overrides=welcome_overrides or {},
    )


class NotificationRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_alert_is_sent_by_private_message(self) -> None:
        bot = SimpleNamespace(
            send_private_message=AsyncMock(),
            send_group_message=AsyncMock(),
        )

        await send_owner_alert(bot, "运维告警")

        bot.send_private_message.assert_awaited_once_with(
            user_id=2_000,
            message="运维告警",
        )
        bot.send_group_message.assert_not_awaited()

    async def test_admin_alert_remains_in_management_group(self) -> None:
        bot = SimpleNamespace(
            send_private_message=AsyncMock(),
            send_group_message=AsyncMock(),
        )

        with patch.object(
            permissions,
            "effective_super_admin_ids",
            AsyncMock(return_value=frozenset({2_001})),
        ):
            await send_admin_alert(bot, "管理告警")

        bot.send_group_message.assert_awaited_once()
        self.assertEqual(
            bot.send_group_message.await_args.kwargs["group_id"],
            1_000,
        )
        bot.send_private_message.assert_not_awaited()

    async def test_automatic_cleanup_failure_is_sent_to_owner(self) -> None:
        store = SimpleNamespace(
            list_auto_cleanup_settings=AsyncMock(
                return_value=[
                    {
                        "group_id": 2_101,
                        "cleanup_inactive_days": None,
                        "cleanup_max_level": None,
                    }
                ]
            ),
            should_run_auto_cleanup=AsyncMock(return_value=True),
            record_audit=AsyncMock(),
            mark_auto_cleanup_run=AsyncMock(),
        )
        owner_alert = AsyncMock()
        admin_alert = AsyncMock()
        with (
            patch("plugins.manager_suite.member_stats.store", store),
            patch(
                "plugins.manager_suite.member_stats.scan_group",
                AsyncMock(side_effect=RuntimeError("scan failed")),
            ),
            patch(
                "plugins.manager_suite.member_stats.send_owner_alert",
                owner_alert,
            ),
            patch(
                "plugins.manager_suite.member_stats.send_admin_alert",
                admin_alert,
            ),
            patch(
                "plugins.manager_suite.member_stats.asyncio.sleep",
                AsyncMock(),
            ),
            patch("plugins.manager_suite.member_stats.logger.exception"),
        ):
            await run_automatic_cleanups(SimpleNamespace(self_id="99"))

        owner_alert.assert_awaited_once()
        admin_alert.assert_not_awaited()


class ParserTests(unittest.TestCase):
    def test_owner_is_required_configuration(self) -> None:
        with self.assertRaises(ValueError):
            Config.model_validate({"management_group_id": 1000})

    def test_managed_group_uses_current_group(self) -> None:
        parsed = parse_flat_command(
            "　禁言　10　",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        self.assertIsNotNone(parsed)
        assert parsed not in {None, "confirm"}
        self.assertEqual(parsed.action, "禁言")
        self.assertEqual(parsed.arguments, "10")
        self.assertEqual(parsed.target_group_id, 2101)
        self.assertFalse(parsed.is_management_entry)

    def test_commands_accept_unambiguous_compact_arguments(self) -> None:
        parsed = parse_flat_command(
            "禁言123 10",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        self.assertEqual(parsed.action, "禁言")
        self.assertEqual(parsed.arguments, "123 10")

        cross_group = parse_flat_command(
            "二群 禁言123 10",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
            aliases={"二群": 2102},
        )
        assert cross_group not in {None, "confirm"}
        self.assertEqual(cross_group.target_group_id, 2102)
        self.assertEqual(cross_group.arguments, "123 10")

        blacklist_remove = parse_flat_command(
            "解黑123",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert blacklist_remove not in {None, "confirm"}
        self.assertEqual(blacklist_remove.arguments, "123")

        for text, action, arguments in (
            ("锁群10", "锁群", "10"),
            ("分析6时", "分析", "6时"),
            ("问答列表", "问答", "列表"),
            ("帮助PRTS作业", "帮助", "PRTS作业"),
            ("欢迎欢迎新人", "欢迎", "欢迎新人"),
        ):
            compact = parse_flat_command(
                text,
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101, 2102},
            )
            assert compact not in {None, "confirm"}
            self.assertEqual(compact.action, action)
            self.assertEqual(compact.arguments, arguments)

        compact_global = parse_flat_command(
            "全局统计项目A",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert compact_global not in {None, "confirm"}
        self.assertEqual(compact_global.arguments, "项目A")

        self.assertIsNone(
            parse_flat_command(
                "状态123",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101, 2102},
            )
        )

    def test_removed_entry_commands_are_not_parsed(self) -> None:
        cases = (
            ("容量 480", 2101, None),
            ("二群 入口", 1000, {"二群": 2102}),
            ("入口告警 开", 1000, None),
            ("换群", 1000, None),
        )
        for command, chat_group_id, aliases in cases:
            with self.subTest(command=command):
                self.assertIsNone(
                    parse_flat_command(
                        command,
                        chat_group_id=chat_group_id,
                        management_group_id=1000,
                        managed_group_ids={2101, 2102},
                        aliases=aliases,
                    )
                )

    def test_title_request_matches_bounded_natural_language(self) -> None:
        cases = {
            "我要热心群友头衔": "热心群友",
            "我想要😀😀😀头衔！": "😀😀😀",
            "我要 群友 的头衔。": "群友",
        }
        for text, title in cases.items():
            parsed = parse_flat_command(
                text,
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101, 2102},
            )
            assert parsed not in {None, "confirm"}
            self.assertEqual(parsed.action, "申请头衔")
            self.assertEqual(parsed.arguments, title)
            self.assertEqual(parsed.target_group_id, 2101)

        self.assertIsNone(
            parse_flat_command(
                "我要头衔",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101, 2102},
            )
        )

    def test_management_group_requires_explicit_alias_or_group_id(self) -> None:
        by_alias = parse_flat_command(
            "二群 禁言 123456789 10",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
            aliases={"二群": 2102},
        )
        assert by_alias not in {None, "confirm"}
        self.assertEqual(by_alias.target_group_id, 2102)
        self.assertEqual(by_alias.arguments, "123456789 10")
        by_id = parse_flat_command(
            "2101 状态",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert by_id not in {None, "confirm"}
        self.assertEqual(by_id.target_group_id, 2101)

        punctuation = parse_flat_command(
            "二群，禁言，123456789 10",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
            aliases={"二群": 2102},
        )
        assert punctuation not in {None, "confirm"}
        self.assertEqual(punctuation.action, "禁言")
        self.assertEqual(punctuation.arguments, "123456789 10")

    def test_private_chat_is_management_entry_and_requires_target_group(self) -> None:
        global_command = parse_flat_command(
            "全局统计",
            chat_group_id=2_000,
            management_group_id=1_000,
            managed_group_ids={2_101},
            is_private=True,
        )
        assert global_command not in {None, "confirm"}
        self.assertTrue(global_command.is_management_entry)
        self.assertIsNone(global_command.target_group_id)

        group_command = parse_flat_command(
            "2101 状态",
            chat_group_id=2_000,
            management_group_id=1_000,
            managed_group_ids={2_101},
            is_private=True,
        )
        assert group_command not in {None, "confirm"}
        self.assertTrue(group_command.is_management_entry)
        self.assertEqual(group_command.target_group_id, 2_101)

        self.assertIsNone(
            parse_flat_command(
                "状态",
                chat_group_id=2_000,
                management_group_id=1_000,
                managed_group_ids={2_101},
                is_private=True,
            )
        )

    def test_global_commands_do_not_parse_in_managed_group(self) -> None:
        global_command = parse_flat_command(
            "全局统计",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert global_command not in {None, "confirm"}
        self.assertEqual(global_command.spec.scope, "global")
        self.assertIsNone(
            parse_flat_command(
                "全局统计",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            )
        )

    def test_old_menu_event_approval_and_natural_language_do_not_parse(self) -> None:
        for text in (
            "管理 状态",
            "事件 查看 1",
            "审批 同意 2",
            "帮我禁言小明",
            "解禁 123",
            "确",
        ):
            self.assertIsNone(
                parse_flat_command(
                    text,
                    chat_group_id=2101,
                    management_group_id=1000,
                    managed_group_ids={2101},
                ),
                text,
            )
        self.assertEqual(
            parse_flat_command(
                "确认",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            ),
            "confirm",
        )

    def test_management_group_rejects_unknown_group(self) -> None:
        with self.assertRaises(InputError):
            parse_flat_command(
                "不存在 状态",
                chat_group_id=1000,
                management_group_id=1000,
                managed_group_ids={2101},
            )

    def test_role_order_is_strict(self) -> None:
        self.assertTrue(role_is_above("admin", "member"))
        self.assertTrue(role_is_above("group_owner", "admin"))
        self.assertTrue(role_is_above("super_admin", "group_owner"))
        self.assertTrue(role_is_above("owner", "super_admin"))
        self.assertTrue(role_allows("owner", "super_admin"))
        self.assertTrue(role_allows("group_owner", "admin"))
        self.assertFalse(role_allows("admin", "group_owner"))
        self.assertFalse(role_is_above("admin", "admin"))

    def test_help_uses_category_and_command_detail_levels(self) -> None:
        group_help = build_help_text("admin", management_entry=False)
        self.assertIn("可用分类：", group_help)
        self.assertIn("群管理", group_help)
        self.assertIn("PRTS作业", group_help)
        self.assertIn("猜干员游戏", group_help)
        self.assertNotIn("消息管理", group_help)
        self.assertNotIn("成员管理", group_help)
        self.assertNotIn("系统", group_help)
        self.assertNotIn("@Bot 撤回 [", group_help)
        self.assertNotIn("@Bot 帮助 [分类|命令]", group_help)
        self.assertNotIn("全局锁群", group_help)
        self.assertNotIn("违禁词", group_help)

        group_system = build_help_text(
            "admin", management_entry=False, topic="系统"
        )
        self.assertNotIn("@Bot 帮助 [分类|命令]", group_system)

        group_management = build_help_text(
            "admin", management_entry=False, topic="群管理"
        )
        self.assertIn("@Bot 撤回 — 撤回回复消息或最近消息", group_management)
        self.assertIn("@Bot 禁言 — 禁言或解禁成员", group_management)
        self.assertIn("@Bot 踢 — 踢出成员", group_management)
        self.assertNotIn("<QQ号|@成员>", group_management)
        self.assertNotIn("全局锁群", group_management)

        mute_help = build_help_text(
            "admin", management_entry=False, topic="禁言"
        )
        self.assertIn("@Bot 禁言 <QQ号|@成员> [分钟]", mute_help)

        group_prts = build_help_text(
            "admin", management_entry=False, topic="PRTS作业"
        )
        self.assertIn("@Bot 关卡难度 — 查询 PRTS 关卡难度", group_prts)
        self.assertIn("@Bot 活动难度排行", group_prts)
        self.assertNotIn("刷新作业数据", group_prts)
        stage_help = build_help_text(
            "admin", management_entry=False, topic="关卡难度"
        )
        self.assertIn(
            "@Bot 关卡难度 <关卡代号或名称> [综合|普通|突袭]",
            stage_help,
        )

        group_guess = build_help_text(
            "admin", management_entry=False, topic="猜干员游戏"
        )
        self.assertIn("@Bot 猜干员 —", group_guess)
        self.assertIn("@Bot 猜干员排行", group_guess)
        guess_help = build_help_text(
            "admin", management_entry=False, topic="猜干员"
        )
        self.assertIn(
            "@Bot 猜干员 [初级|困难|噩梦|中级|立绘|困难立绘|噩梦立绘|技能]",
            guess_help,
        )
        self.assertIn("开局后所有成员直接发送干员名答题", guess_help)
        self.assertIn("发起和结束游戏需要管理及以上权限", guess_help)
        self.assertIn("管理 < 群主 < 超管 < 主人", guess_help)
        self.assertIn("困难立绘优先展示角色外缘的小视野", guess_help)
        self.assertIn("积分倍率为 3 倍", guess_help)
        self.assertIn(
            "噩梦立绘在外缘裁剪上增加伪彩错色、双色转色或黑白勾线",
            guess_help,
        )
        self.assertIn("积分倍率为 4 倍；技能为 2 倍", guess_help)
        self.assertIn("像素立绘已禁用", guess_help)

        member_guess = build_help_text(
            "member", management_entry=False, topic="猜干员游戏"
        )
        self.assertNotIn(
            "@Bot 猜干员 [初级|困难|噩梦|中级|立绘|困难立绘|噩梦立绘|技能]",
            member_guess,
        )
        self.assertIn("@Bot 猜干员排行", member_guess)
        self.assertNotIn("@Bot 猜干员别名 添加", member_guess)
        self.assertNotIn("@Bot 猜干员别名 删除", member_guess)
        self.assertIn("游戏规则：", member_guess)
        member_alias = build_help_text(
            "member", management_entry=False, topic="猜干员别名"
        )
        self.assertIn("@Bot 猜干员别名 查看 <干员名>", member_alias)
        self.assertNotIn("@Bot 猜干员别名 添加", member_alias)
        self.assertNotIn("@Bot 猜干员别名 删除", member_alias)

        owner_help = build_help_text("owner", management_entry=True)
        self.assertIn("可用分类：", owner_help)
        self.assertIn("全局管理", owner_help)
        self.assertNotIn("系统", owner_help)
        self.assertNotIn("@Bot 全局统计", owner_help)

        owner_query = build_help_text(
            "owner", management_entry=True, topic="查询分析"
        )
        self.assertIn("@Bot 全局统计", owner_query)
        owner_prts = build_help_text(
            "owner", management_entry=True, topic="PRTS作业"
        )
        self.assertIn("@Bot 关卡难度 — 查询 PRTS 关卡难度", owner_prts)
        self.assertIn("@Bot 刷新作业数据", owner_prts)
        self.assertNotIn("@Bot <群> 关卡难度", owner_prts)
        owner_management = build_help_text(
            "owner", management_entry=True, topic="群管理"
        )
        self.assertIn("@Bot <群> 清理", owner_management)
        owner_settings = build_help_text(
            "owner", management_entry=True, topic="群设置"
        )
        self.assertIn("@Bot <群> 欢迎 — 管理本群欢迎语", owner_settings)
        self.assertNotIn("入口", owner_settings)
        verification_help = build_help_text(
            "group_owner", management_entry=False, topic="入群验证"
        )
        self.assertEqual(
            verification_help.splitlines()[:6],
            [
                "入群验证：",
                "@Bot 入群验证",
                "@Bot 入群验证 群聊 [1–60分钟]",
                "@Bot 入群验证 私聊 [1–60分钟]",
                "@Bot 入群验证 重入 允许|拒绝",
                "@Bot 入群验证 关",
            ],
        )

        private_help = build_help_text(
            "owner", management_entry=True, private_chat=True
        )
        self.assertIn("帮助 <分类>", private_help)
        self.assertNotIn("@Bot", private_help)

        self.assertIsNone(
            parse_flat_command(
                "关卡难度 JT8-3",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            )
        )
        self.assertIsNone(
            parse_flat_command(
                "猜干员 立绘",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            )
        )

    def test_blacklist_accepts_qq_number_in_group(self) -> None:
        parsed = parse_flat_command(
            "拉黑 3937762649 广告",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        self.assertNotIn(parsed, (None, "confirm"))
        ctx = CommandContext(
            bot_id=9999,
            chat_group_id=2101,
            actor_id=2000,
            actor_role="super_admin",
            command=parsed,
            target_group_id=2101,
            operation_id="OP",
        )
        user_id, reason = _member_target(ctx, allow_remainder=True)
        self.assertEqual((user_id, reason), (3937762649, "广告"))

    def test_explicit_qq_arguments_accept_one_mention(self) -> None:
        parsed = parse_flat_command(
            "解黑",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=9999,
            chat_group_id=1000,
            actor_id=2000,
            actor_role="super_admin",
            command=parsed,
            target_group_id=None,
            operation_id="OP-MENTION",
            mentions=(3937762649,),
        )
        self.assertEqual(
            _qq_target(ctx, "", example="@Bot 解黑 <QQ号|@成员>"),
            3937762649,
        )
        with self.assertRaisesRegex(InputError, "只能选择一种"):
            _qq_target(ctx, "123", example="@Bot 解黑 <QQ号|@成员>")

    def test_join_verification_is_group_owner_confirmed_command(self) -> None:
        spec = get_spec("入群验证")
        self.assertEqual(spec.minimum_role, "group_owner")
        self.assertTrue(spec.confirmation)
        parsed = parse_flat_command(
            "入群验证 私聊 5",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert parsed not in {None, "confirm"}
        self.assertEqual(parsed.spec.handler, "join_verification")
        self.assertEqual(parsed.arguments, "私聊 5")

    def test_alias_validation(self) -> None:
        self.assertEqual(validate_alias("二群"), "二群")
        for value in ("", "123", "全局统计", "有 空格", "超过十二个字符的群别名测试值"):
            with self.assertRaises(InputError):
                validate_alias(value)

    def test_time_ranges(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        now = int(datetime(2026, 8, 1, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        start, end, label = parse_time_range("6时", "Asia/Shanghai", now=now)
        self.assertEqual(end - start, 6 * 3600)
        self.assertIn("6", label)
        today_start, today_end, _ = parse_time_range("今", "Asia/Shanghai", now=now)
        self.assertEqual(today_end - today_start, 12 * 3600)
        yesterday_start, yesterday_end, _ = parse_time_range("昨", "Asia/Shanghai", now=now)
        self.assertEqual(yesterday_end - yesterday_start + 1, 86_400)
        exact_start, exact_end, _ = parse_time_range(
            "2026-08-01 10:00 至 2026-08-01 11:00",
            "Asia/Shanghai",
        )
        self.assertEqual(exact_end - exact_start, 3600)


class AdminCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_target_mention_without_spaces_keeps_numeric_remainder(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 5,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "禁言"}},
                        {"type": "mention", "data": {"user_id": 30}},
                        {"type": "text", "data": {"text": "10"}},
                    ],
                },
            }
        )

        bot = SimpleNamespace(self_id="99", send=AsyncMock())
        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch.object(
                manager_commands.permissions,
                "require_role",
                new=AsyncMock(return_value="admin"),
            ),
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(return_value="已处理"),
            ) as execute,
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        context = execute.call_args.args[2]
        self.assertEqual(context.command.arguments, "10")
        self.assertEqual(context.mentions, (30,))

    async def test_group_command_reply_mentions_actor(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 6,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "状态"}},
                    ],
                },
            }
        )

        class GroupBot:
            self_id = "99"

            def __init__(self) -> None:
                self.sent: list[object] = []

            async def send(self, _event, message) -> None:
                self.sent.append(message)

        bot = GroupBot()
        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch.object(
                manager_commands.permissions,
                "require_role",
                new=AsyncMock(return_value="member"),
            ),
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(return_value="已处理"),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        self.assertEqual(
            [(segment.type, segment.data) for segment in bot.sent[0]],
            [
                ("mention", {"user_id": 30}),
                ("text", {"text": " "}),
                ("text", {"text": "已处理"}),
            ],
        )
        self.assertTrue(bot_command_handled(event))

    async def test_private_message_dispatches_without_mention(self) -> None:
        event = FriendMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "friend",
                    "peer_id": 2_000,
                    "message_seq": 7,
                    "sender_id": 2_000,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "全局统计"}}
                    ],
                },
            }
        )

        class PrivateBot:
            self_id = "99"

            def __init__(self) -> None:
                self.sent: list[object] = []

            async def send(self, _event, message) -> None:
                self.sent.append(message)

        bot = PrivateBot()
        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch.object(
                manager_commands.permissions,
                "require_role",
                new=AsyncMock(return_value="owner"),
            ),
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(return_value="已处理"),
            ) as execute,
        ):
            manager_commands.confirmations.clear_all()
            await manager_commands.handle_admin_command(bot, event, {})

        self.assertEqual(bot.sent, ["已处理"])
        context = execute.call_args.args[2]
        self.assertEqual(context.chat_group_id, -2_000)
        self.assertTrue(context.command.is_management_entry)
        self.assertTrue(context.parameters["private_chat"])

    async def test_unrecognized_private_text_is_left_for_other_handlers(self) -> None:
        event = FriendMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "friend",
                    "peer_id": 2_000,
                    "message_seq": 8,
                    "sender_id": 2_000,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "42"}}
                    ],
                },
            }
        )

        class PrivateBot:
            self_id = "99"

            async def send(self, *_args) -> None:
                raise AssertionError("unrecognized private text must be ignored")

        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ) as alias_map,
            patch.object(
                manager_commands.permissions,
                "can_use_help_hint",
                new=AsyncMock(return_value=False),
            ),
        ):
            await manager_commands.handle_admin_command(PrivateBot(), event, {})

    async def test_verification_handled_event_attr_skips_private_command(
        self,
    ) -> None:
        event = FriendMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "friend",
                    "peer_id": 2_000,
                    "message_seq": 9,
                    "sender_id": 2_000,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "15"}}
                    ],
                },
            }
        )
        setattr(event, "_verification_answer_handled", True)

        class PrivateBot:
            self_id = "99"

            async def send(self, *_args) -> None:
                raise AssertionError("verification answer must not be a command")

        with patch.object(
            manager_commands.permissions,
            "alias_map",
            new=AsyncMock(return_value={}),
        ) as alias_map:
            await manager_commands.handle_admin_command(
                PrivateBot(), event, {}
            )
        alias_map.assert_not_awaited()

    async def test_unrecognized_private_text_keeps_hint_for_owner(self) -> None:
        event = FriendMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "friend",
                    "peer_id": 2_000,
                    "message_seq": 11,
                    "sender_id": 2_000,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "42"}}
                    ],
                },
            }
        )

        class PrivateBot:
            self_id = "99"

            def __init__(self) -> None:
                self.sent: list[object] = []

            async def send(self, _event, message) -> None:
                self.sent.append(message)

        bot = PrivateBot()
        with patch.object(
            manager_commands.permissions,
            "can_use_help_hint",
            new=AsyncMock(return_value=True),
        ):
            await manager_commands.handle_admin_command(bot, event, {})
        self.assertEqual(bot.sent, ["命令未识别。示例：@Bot 帮助"])

    async def test_unrecognized_group_text_is_silent_without_admin(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2101,
                    "message_seq": 9,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "随便"}},
                    ],
                },
            }
        )

        class GroupBot:
            self_id = "99"

            async def send(self, *_args) -> None:
                raise AssertionError("unrecognized group text must be silent")

        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch.object(
                manager_commands.permissions,
                "can_use_help_hint",
                new=AsyncMock(return_value=False),
            ) as can_use,
        ):
            await manager_commands.handle_admin_command(GroupBot(), event, {})
        can_use.assert_awaited_once()

    async def test_unrecognized_group_text_keeps_hint_for_admin(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2101,
                    "message_seq": 10,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "随便"}},
                    ],
                },
            }
        )

        class GroupBot:
            self_id = "99"

            def __init__(self) -> None:
                self.sent: list[object] = []

            async def send(self, _event, message) -> None:
                self.sent.append(message)

        bot = GroupBot()
        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch.object(
                manager_commands.permissions,
                "can_use_help_hint",
                new=AsyncMock(return_value=True),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})
        self.assertEqual(
            [(segment.type, segment.data) for segment in bot.sent[0]],
            [
                ("mention", {"user_id": 20}),
                ("text", {"text": " "}),
                ("text", {"text": "命令未识别。示例：@Bot 帮助"}),
            ],
        )

class PermissionHintCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_hint_cache_reuses_role_result(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        role_for_group = AsyncMock(
            side_effect=lambda bot, user_id, group_id: (
                "admin" if user_id == 30 else "member"
            )
        )
        bot = SimpleNamespace(self_id="99")
        with patch.object(service, "role_for_group", role_for_group):
            self.assertTrue(
                await service.can_use_help_hint(
                    bot, user_id=30, group_id=2101
                )
            )
            self.assertTrue(
                await service.can_use_help_hint(
                    bot, user_id=30, group_id=2101
                )
            )
            self.assertFalse(
                await service.can_use_help_hint(
                    bot, user_id=31, group_id=2101
                )
            )
        self.assertEqual(role_for_group.await_count, 2)


class ConfirmationTests(unittest.TestCase):
    def test_drafts_are_isolated_replace_and_expire(self) -> None:
        store = ConfirmationStore(ttl_seconds=120)
        first = ConfirmationDraft(1, 10, 100, "one", 20, None, {}, 1.0)
        replacement = ConfirmationDraft(1, 10, 100, "two", 21, None, {}, 2.0)
        other = ConfirmationDraft(1, 10, 101, "three", 22, None, {}, 2.0)
        store.put(first)
        store.put(replacement)
        store.put(other)
        self.assertEqual(store.pop(1, 10, 100, now=121.9).action, "two")
        self.assertIsNone(store.pop(1, 10, 101, now=122.0))

    def test_wrong_chat_or_actor_cannot_confirm(self) -> None:
        store = ConfirmationStore()
        draft = ConfirmationDraft(1, 10, 100, "one", 20, None, {}, 1.0)
        store.put(draft)
        self.assertIsNone(store.pop(1, 11, 100, now=2.0))
        self.assertIsNone(store.pop(1, 10, 101, now=2.0))
        self.assertIs(store.pop(1, 10, 100, now=2.0), draft)


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "test.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    async def test_audit_lookup_by_operation_id(self) -> None:
        await self.database.record_audit(
            operation_id="FEA25F571E13",
            actor_id=200,
            actor_role="super_admin",
            action="analysis",
            target_group_id=2101,
            outcome="platform_failure",
            detail="error=LLMResponseError;message=连接大模型接口超时",
        )
        rows = await self.database.list_audit_logs(
            operation_id="FEA25F571E13",
            limit=1,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["operation_id"], "FEA25F571E13")
        self.assertIn("连接大模型接口超时", rows[0]["detail"])

    async def test_handle_audit_lookup_by_operation_id(self) -> None:
        await self.database.record_audit(
            operation_id="FEA25F571E13",
            actor_id=200,
            actor_role="super_admin",
            action="analysis",
            target_group_id=2101,
            outcome="platform_failure",
            detail="error=LLMResponseError;message=连接大模型接口超时",
        )
        parsed = parse_flat_command(
            "审计 FEA25F571E13",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        self.assertNotIn(parsed, (None, "confirm"))
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=2101,
            actor_id=200,
            actor_role="super_admin",
            command=parsed,
            target_group_id=2101,
            operation_id="OP",
        )
        with patch("plugins.manager_suite.management.store", self.database):
            result = await handle_audit(SimpleNamespace(), SimpleNamespace(), ctx)
        self.assertIn("FEA25F571E13", result)
        self.assertIn("连接大模型接口超时", result)

    async def test_v3_tables_and_settings_exist(self) -> None:
        with closing(sqlite3.connect(self.database.path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(audit_logs)")
            }
            management_group_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(management_groups)"
                )
            }
            group_setting_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(group_settings)"
                )
            }
            migrations = {
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations"
                )
            }
        self.assertTrue(
            {
                "schema_migrations",
                "super_admins",
                "group_aliases",
                "global_blacklist",
                "violations",
                "forbidden_words",
                "detection_whitelist",
                "group_locks",
                "group_whole_mute_states",
                "global_settings",
                "management_groups",
                "management_group_members",
                "management_group_settings",
                "management_group_blacklist",
                "management_group_forbidden_words",
                "join_verification_settings",
                "join_verification_questions",
                "join_verification_easter_egg_stats",
                "join_verification_challenges",
                "join_verification_messages",
            }
            <= tables
        )
        self.assertFalse({"incidents", "cleanup_requests"} & tables)
        self.assertTrue(
            {"operation_id", "actor_role", "target_user_id", "outcome"}
            <= columns
        )
        self.assertIn("is_primary", management_group_columns)
        self.assertTrue(
            {"welcome_text", "welcome_enabled"} <= group_setting_columns
        )
        settings = await self.database.get_global_settings()
        self.assertEqual(settings["forbidden_sync_enabled"], 0)
        self.assertEqual(settings["welcome_enabled"], 0)
        self.assertIn("0008_primary_management_group", migrations)
        self.assertIn("0011_group_welcome_overrides", migrations)
        self.assertEqual(
            int((await self.database.get_primary_management_group())["id"]),
            DEFAULT_MANAGEMENT_GROUP_ID,
        )

    async def test_messages_support_recent_query_and_recall(self) -> None:
        for seq, sender in ((1, 10), (2, 11), (3, 10), (4, 12)):
            await self.database.save_message(
                bot_id=99,
                group_id=20,
                sender_id=sender,
                message_seq=seq,
                event_time=100 + seq,
                plaintext=f"message {seq}",
                segments_json="[]",
            )
        recent = await self.database.fetch_recent_messages(
            group_id=20, before_message_seq=5, limit=10, sender_id=10
        )
        self.assertEqual([row["message_seq"] for row in recent], [3, 1])
        await self.database.mark_recalled(group_id=20, message_seq=3, operator_id=50)
        recent = await self.database.fetch_recent_messages(
            group_id=20, before_message_seq=5, limit=10, sender_id=10
        )
        self.assertEqual([row["message_seq"] for row in recent], [1])

    async def test_title_request_settings_default_disabled_and_persist(self) -> None:
        self.assertIsNone(await self.database.get_group_setting(20))
        await self.database.set_title_request_setting(
            group_id=20,
            enabled=True,
            min_level=30,
            min_join_days=60,
            min_streak_days=7,
        )
        setting = await self.database.get_group_setting(20)
        assert setting is not None
        self.assertEqual(setting["title_request_enabled"], 1)
        self.assertEqual(setting["title_request_min_level"], 30)
        self.assertEqual(setting["title_request_min_join_days"], 60)
        self.assertEqual(setting["title_request_min_streak_days"], 7)

    async def test_fetch_member_message_times_filters_sender_and_recall(self) -> None:
        for seq, sender, event_time in (
            (1, 30, 100),
            (2, 31, 110),
            (3, 30, 120),
            (4, 30, 130),
        ):
            await self.database.save_message(
                bot_id=99,
                group_id=20,
                sender_id=sender,
                message_seq=seq,
                event_time=event_time,
                plaintext="x",
                segments_json="[]",
            )
        await self.database.mark_recalled(
            group_id=20,
            message_seq=3,
            operator_id=10,
        )
        self.assertEqual(
            await self.database.fetch_member_message_times(
                group_id=20,
                sender_id=30,
                start_time=90,
                end_time=125,
            ),
            [100],
        )

    async def test_super_admin_alias_blacklist_and_audit(self) -> None:
        await self.database.add_super_admin(300, 200)
        self.assertEqual([row["user_id"] for row in await self.database.list_super_admins()], [300])
        await self.database.set_group_alias(20, "二群", 200)
        self.assertEqual((await self.database.list_group_aliases())[0]["alias"], "二群")
        await self.database.add_blacklist(400, "广告", 200)
        self.assertEqual(await self.database.get_blacklist_ids(), {400})
        await self.database.record_audit(
            operation_id="OP1",
            actor_id=200,
            actor_role="super_admin",
            action="blacklist_add",
            target_group_id=20,
            target_user_id=400,
            outcome="pending",
        )
        await self.database.update_audit("OP1", outcome="success", detail="done")
        row = (await self.database.list_audit_logs(limit=1))[0]
        self.assertEqual(row["outcome"], "success")
        self.assertEqual(row["target_user_id"], 400)

    async def test_violations_are_permanent_and_revoked_not_deleted(self) -> None:
        first = await self.database.add_violation(
            group_id=20,
            user_id=300,
            issuer_id=100,
            issuer_role="admin",
            reason="one",
        )
        second = await self.database.add_violation(
            group_id=20,
            user_id=300,
            issuer_id=101,
            issuer_role="group_owner",
            reason="two",
        )
        self.assertEqual(
            await self.database.count_active_violations(group_id=20, user_id=300),
            2,
        )
        self.assertEqual(
            await self.database.revoke_violations([first], revoked_by=100),
            1,
        )
        self.assertEqual(
            await self.database.count_active_violations(group_id=20, user_id=300),
            1,
        )
        history = await self.database.list_violations(
            group_id=20, user_id=300, active_only=False
        )
        self.assertEqual({row["id"] for row in history}, {first, second})
        self.assertEqual(sum(row["revoked"] for row in history), 1)

    async def test_words_whitelist_locks_and_global_settings(self) -> None:
        rule_id = await self.database.add_forbidden_word(
            group_id=0,
            word="广告",
            normalized_word="广告",
            added_by=100,
        )
        self.assertGreater(rule_id, 0)
        await self.database.add_forbidden_word(
            group_id=20,
            word="测试",
            normalized_word="测试",
            added_by=100,
        )
        self.assertEqual(len(await self.database.list_forbidden_words(20)), 2)
        await self.database.add_whitelist(20, 300, 100)
        self.assertEqual(await self.database.get_whitelist_pairs(), {(20, 300)})
        await self.database.set_group_lock(20, 999, 100)
        self.assertEqual((await self.database.list_group_locks())[0]["unlock_at"], 999)
        self.assertEqual((await self.database.get_group_lock(20))["actor_id"], 100)
        self.assertFalse(await self.database.is_group_whole_muted(20, now=999))
        await self.database.update_global_settings(
            forbidden_sync_enabled=True,
            welcome_text="欢迎",
            welcome_enabled=True,
        )
        settings = await self.database.get_global_settings()
        self.assertEqual(settings["welcome_text"], "欢迎")
        await self.database.update_group_welcome(
            20,
            welcome_text="本群欢迎",
            welcome_enabled=True,
        )
        local = (await self.database.list_group_welcome_settings())[20]
        self.assertEqual(local["welcome_text"], "本群欢迎")
        self.assertEqual(local["welcome_enabled"], 1)
        await self.database.update_group_welcome(
            20,
            welcome_text=None,
            welcome_enabled=None,
        )
        self.assertNotIn(20, await self.database.list_group_welcome_settings())

    async def test_management_groups_isolate_project_policies(self) -> None:
        project_a = await self.database.create_management_group("项目A", 100)
        project_b = await self.database.create_management_group("项目B", 100)
        await self.database.set_primary_management_group(project_a)
        await self.database.set_group_management_group(
            group_id=2101,
            management_group_id=project_a,
            actor_id=100,
        )
        await self.database.set_group_management_group(
            group_id=2102,
            management_group_id=project_b,
            actor_id=100,
        )
        self.assertEqual(
            await self.database.list_management_group_assignments(),
            {2101: project_a, 2102: project_b},
        )
        self.assertEqual(
            int((await self.database.get_primary_management_group())["id"]),
            project_a,
        )
        with self.assertRaisesRegex(ValueError, "primary"):
            await self.database.delete_management_group(project_a)

        await self.database.update_global_settings(
            project_a,
            forbidden_sync_enabled=True,
            welcome_text="欢迎来到 A",
            welcome_enabled=True,
        )
        settings_a = await self.database.get_global_settings(project_a)
        settings_b = await self.database.get_global_settings(project_b)
        self.assertEqual(settings_a["welcome_text"], "欢迎来到 A")
        self.assertEqual(settings_b["welcome_text"], "")
        self.assertEqual(settings_b["forbidden_sync_enabled"], 0)

        await self.database.add_blacklist(
            300,
            "仅项目 A",
            100,
            management_group_id=project_a,
        )
        self.assertEqual(await self.database.get_blacklist_ids(project_a), {300})
        self.assertEqual(await self.database.get_blacklist_ids(project_b), set())

        await self.database.add_forbidden_word(
            group_id=0,
            word="广告",
            normalized_word="广告",
            added_by=100,
            management_group_id=project_a,
        )
        await self.database.add_forbidden_word(
            group_id=0,
            word="测试",
            normalized_word="测试",
            added_by=100,
            management_group_id=project_b,
        )
        words_a = await self.database.list_forbidden_words(2101)
        words_b = await self.database.list_forbidden_words(2102)
        self.assertEqual({row["word"] for row in words_a}, {"广告"})
        self.assertEqual({row["word"] for row in words_b}, {"测试"})

        for group_id in (2101, 2102):
            await self.database.add_forbidden_word(
                group_id=group_id,
                word="共享",
                normalized_word="共享",
                added_by=100,
            )
        for management_group_id in (project_a, project_b):
            await self.database.add_forbidden_word(
                group_id=0,
                word="共享",
                normalized_word="共享",
                added_by=100,
                management_group_id=management_group_id,
            )
        deleted = await self.database.delete_forbidden_word(
            group_id=2101,
            normalized_word="共享",
            everywhere=True,
            management_group_id=project_a,
        )
        self.assertEqual(deleted, 2)
        self.assertNotIn(
            "共享",
            {row["word"] for row in await self.database.list_forbidden_words(2101)},
        )
        self.assertIn(
            "共享",
            {row["word"] for row in await self.database.list_forbidden_words(2102)},
        )

        with self.assertRaises(ValueError):
            await self.database.delete_management_group(project_a)
        await self.database.set_group_management_group(
            group_id=2101,
            management_group_id=DEFAULT_MANAGEMENT_GROUP_ID,
            actor_id=100,
        )
        await self.database.set_primary_management_group(
            DEFAULT_MANAGEMENT_GROUP_ID
        )
        self.assertTrue(await self.database.delete_management_group(project_a))

    async def test_join_verification_storage_and_state_transition(self) -> None:
        setting = await self.database.get_verification_setting(20)
        self.assertEqual(setting["mode"], "off")
        self.assertEqual(setting["timeout_seconds"], 300)
        self.assertEqual(setting["reject_add_request"], 0)

        await self.database.set_verification_setting(
            group_id=20,
            mode="private",
            timeout_seconds=600,
            reject_add_request=True,
            updated_by=100,
        )
        setting = await self.database.get_verification_setting(20)
        self.assertEqual(setting["mode"], "private")
        self.assertEqual(setting["timeout_seconds"], 600)
        self.assertEqual(setting["reject_add_request"], 1)

        hashes = json.dumps([hash_verification_answer("Ａnswer")])
        question_id = await self.database.add_verification_question(
            group_id=20,
            prompt="Question?",
            answer_hashes_json=hashes,
            added_by=100,
        )
        self.assertGreater(question_id, 0)
        self.assertEqual(await self.database.count_verification_questions(20), 1)
        self.assertEqual(
            await self.database.get_verification_easter_egg_trigger_count(20),
            0,
        )
        self.assertEqual(
            await self.database.increment_verification_easter_egg_trigger_count(20),
            1,
        )
        self.assertEqual(
            await self.database.increment_verification_easter_egg_trigger_count(20),
            2,
        )
        self.assertEqual(
            await self.database.get_verification_easter_egg_trigger_count(21),
            0,
        )

        challenge_id = await self.database.create_verification_challenge(
            bot_id=99,
            group_id=20,
            user_id=30,
            mode="private",
            prompt="Question?",
            answer_hashes_json=hashes,
            created_at=100,
            expires_at=700,
            reject_add_request=True,
            operation_id="VERIFY1",
        )
        self.assertIsNotNone(challenge_id)
        assert challenge_id is not None
        challenge = await self.database.get_verification_challenge(challenge_id)
        self.assertEqual(challenge["kick_done"], 0)
        await self.database.update_verification_challenge(
            challenge_id, kick_done=True
        )
        challenge = await self.database.get_verification_challenge(challenge_id)
        self.assertEqual(challenge["kick_done"], 1)
        self.assertIsNone(
            await self.database.create_verification_challenge(
                bot_id=99,
                group_id=20,
                user_id=30,
                mode="private",
                prompt="duplicate",
                answer_hashes_json=hashes,
                created_at=101,
                expires_at=701,
                reject_add_request=False,
                operation_id="VERIFY2",
            )
        )
        self.assertTrue(
            await self.database.transition_verification_challenge(
                challenge_id=challenge_id,
                from_states=("initializing",),
                to_state="pending",
            )
        )
        self.assertFalse(
            await self.database.transition_verification_challenge(
                challenge_id=challenge_id,
                from_states=("initializing",),
                to_state="timing_out",
            )
        )
        await self.database.add_verification_message(
            challenge_id=challenge_id,
            group_id=20,
            message_seq=10,
            kind="question",
        )
        self.assertEqual(
            (await self.database.list_verification_messages(challenge_id))[0][
                "message_seq"
            ],
            10,
        )
        self.assertTrue(
            await self.database.delete_verification_question(
                group_id=20, question_id=question_id
            )
        )

    async def test_destructive_legacy_migration_preserves_real_data(self) -> None:
        path = Path(self.temp_directory.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as connection:
            connection.executescript(
                """
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bot_id INTEGER NOT NULL, group_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL, message_seq INTEGER NOT NULL,
                    event_time INTEGER NOT NULL, received_at INTEGER NOT NULL,
                    plaintext TEXT NOT NULL, segments_json TEXT NOT NULL,
                    recalled INTEGER NOT NULL DEFAULT 0, recalled_at INTEGER,
                    recall_operator_id INTEGER, UNIQUE(group_id, message_seq)
                );
                INSERT INTO messages(bot_id, group_id, sender_id, message_seq,
                    event_time, received_at, plaintext, segments_json)
                VALUES (1, 20, 30, 40, 50, 60, '保留消息', '[]');
                CREATE TABLE audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL, action TEXT NOT NULL,
                    target_group_id INTEGER, created_at INTEGER NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO audit_logs(actor_id, action, created_at)
                VALUES (1, 'incident_resolved', 1), (1, 'member_scan', 2),
                       (1, 'cleanup_request_approved', 3);
                CREATE TABLE incidents(id INTEGER PRIMARY KEY, summary TEXT);
                INSERT INTO incidents VALUES (1, '删除事件');
                CREATE TABLE cleanup_requests(id INTEGER PRIMARY KEY, detail TEXT);
                INSERT INTO cleanup_requests VALUES (1, '删除审批');
                CREATE TABLE group_settings (
                    group_id INTEGER PRIMARY KEY,
                    capacity_alert_threshold INTEGER,
                    is_website_entry INTEGER NOT NULL DEFAULT 0,
                    last_capacity_alert_at INTEGER,
                    auto_cleanup_enabled INTEGER NOT NULL DEFAULT 0,
                    cleanup_inactive_days INTEGER,
                    cleanup_max_level INTEGER,
                    last_auto_cleanup_at INTEGER,
                    cleanup_two_person_approval INTEGER,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO group_settings VALUES
                    (20, 480, 1, 100, 1, 60, 10, 90, 1, 110);
                """
            )
        migrated = Database(path)
        await migrated.initialize()
        with closing(sqlite3.connect(path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            setting_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(group_settings)")
            }
            message = connection.execute("SELECT plaintext FROM messages").fetchone()[0]
            actions = [row[0] for row in connection.execute("SELECT action FROM audit_logs")]
            setting = connection.execute(
                "SELECT capacity_alert_threshold, auto_cleanup_enabled FROM group_settings WHERE group_id=20"
            ).fetchone()
        self.assertNotIn("incidents", tables)
        self.assertNotIn("cleanup_requests", tables)
        self.assertNotIn("cleanup_two_person_approval", setting_columns)
        self.assertEqual(message, "保留消息")
        self.assertEqual(actions, ["member_scan"])
        self.assertEqual(setting, (480, 1))
    async def test_v5_migrates_global_policies_to_default_management_group(self) -> None:
        path = Path(self.temp_directory.name) / "v4.sqlite3"
        database = Database(path)
        await database.initialize()
        with closing(sqlite3.connect(path)) as connection:
            connection.executescript(
                """
                DELETE FROM schema_migrations
                WHERE version = '0005_management_groups';
                DROP TABLE management_group_forbidden_words;
                DROP TABLE management_group_blacklist;
                DROP TABLE management_group_settings;
                DROP TABLE management_group_members;
                DROP TABLE management_groups;
                UPDATE global_settings
                SET forbidden_sync_enabled = 1,
                    welcome_text = '旧欢迎',
                    welcome_enabled = 1,
                    entry_alert_enabled = 1,
                    updated_at = 123;
                INSERT INTO global_blacklist(
                    user_id, reason, added_by, created_at
                ) VALUES (300, '旧黑名单', 100, 123);
                INSERT INTO forbidden_words(
                    group_id, word, normalized_word, added_by, created_at
                ) VALUES (0, '旧违禁词', '旧违禁词', 100, 123);
                """
            )

        migrated = Database(path)
        await migrated.initialize()
        settings = await migrated.get_global_settings()
        self.assertEqual(settings["welcome_text"], "旧欢迎")
        self.assertEqual(settings["forbidden_sync_enabled"], 1)
        self.assertEqual(await migrated.get_blacklist_ids(), {300})
        self.assertEqual(
            {
                row["word"]
                for row in await migrated.list_forbidden_words(
                    management_group_id=DEFAULT_MANAGEMENT_GROUP_ID
                )
                if row["group_id"] == 0
            },
            {"旧违禁词"},
        )
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM global_blacklist").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM forbidden_words WHERE group_id = 0"
                ).fetchone()[0],
                0,
            )

    async def test_v8_adds_and_persists_primary_management_group(self) -> None:
        path = Path(self.temp_directory.name) / "v7.sqlite3"
        database = Database(path)
        await database.initialize()
        project_a = await database.create_management_group("项目A", 100)
        with closing(sqlite3.connect(path)) as connection:
            connection.executescript(
                """
                DROP INDEX idx_management_groups_primary;
                ALTER TABLE management_groups DROP COLUMN is_primary;
                DELETE FROM schema_migrations
                WHERE version = '0008_primary_management_group';
                """
            )

        migrated = Database(path)
        await migrated.initialize()
        self.assertEqual(
            int((await migrated.get_primary_management_group())["id"]),
            DEFAULT_MANAGEMENT_GROUP_ID,
        )
        await migrated.set_primary_management_group(project_a)

        reopened = Database(path)
        await reopened.initialize()
        self.assertEqual(
            int((await reopened.get_primary_management_group())["id"]),
            project_a,
        )

    async def test_sqlite_connections_are_closed(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for _ in range(3):
                await self.database.system_status()
            gc.collect()
        self.assertFalse(
            [
                warning
                for warning in caught
                if warning.category is ResourceWarning
                and "sqlite" in str(warning.message).lower()
            ]
        )


class PolicyAndCleanupTests(unittest.TestCase):
    def test_forbidden_normalization_blocks_common_evasion(self) -> None:
        self.assertEqual(
            normalize_forbidden_text("Ａ-D\u200b V E R T，广告"),
            "advert广告",
        )
        self.assertIn(
            normalize_forbidden_text("广 告"),
            normalize_forbidden_text("这里是广-告内容"),
        )

    def test_cleanup_has_no_twenty_member_limit(self) -> None:
        now = 2_000_000_000
        members = [
            SimpleNamespace(
                user_id=index,
                role="member",
                level=1,
                last_sent_time=now - 100 * 86_400,
                join_time=now - 200 * 86_400,
            )
            for index in range(1, 151)
        ]
        result = GroupScanResult(
            group=SimpleNamespace(
                group_id=2101,
                group_name="test",
                member_count=300,
                max_member_count=500,
            ),
            members=members,
            snapshot_at=now,
        )
        candidates = get_cleanup_candidates(result, days=60, max_level=10)
        selected, skipped = select_cleanup_batch(
            result, candidates, min_remaining_members=100
        )
        self.assertEqual(len(selected), 150)
        self.assertEqual(skipped, 0)

    def test_cleanup_respects_minimum_population(self) -> None:
        result = GroupScanResult(
            group=SimpleNamespace(member_count=120),
            members=[],
            snapshot_at=1,
        )
        candidates = [SimpleNamespace(user_id=index) for index in range(50)]
        selected, skipped = select_cleanup_batch(
            result, candidates, min_remaining_members=100
        )
        self.assertEqual(len(selected), 20)
        self.assertEqual(skipped, 30)

    def test_new_never_spoken_member_is_not_inactive(self) -> None:
        now = 2_000_000_000
        result = GroupScanResult(
            group=SimpleNamespace(member_count=2),
            members=[
                SimpleNamespace(last_sent_time=0, join_time=now - 1 * 86_400),
                SimpleNamespace(last_sent_time=0, join_time=now - 60 * 86_400),
            ],
            snapshot_at=now,
        )
        self.assertEqual(get_inactive_members(result, 30), [result.members[1]])


class FakeBot:
    self_id = "99"

    def __init__(self) -> None:
        self.roles = {10: "owner", 20: "admin", 30: "member", 31: "member"}
        self.levels: dict[int, int] = {}
        self.join_times: dict[int, int] = {}
        self.mutes: list[dict[str, int]] = []
        self.recalls: list[dict[str, int]] = []
        self.kicks: list[dict[str, object]] = []
        self.uploads: list[dict[str, object]] = []
        self.private_messages: list[dict[str, object]] = []
        self.sent: list[object] = []

    async def get_group_member_info(self, *, group_id: int, user_id: int, no_cache: bool):
        return SimpleNamespace(
            user_id=user_id,
            role=self.roles.get(user_id, "member"),
            level=self.levels.get(user_id, 0),
            join_time=self.join_times.get(user_id, 0),
            card="",
            nickname=f"成员{user_id}",
        )

    async def get_group_member_list(self, *, group_id: int, no_cache: bool):
        return [
            SimpleNamespace(user_id=user_id, role=role)
            for user_id, role in self.roles.items()
        ]

    async def get_group_info(self, *, group_id: int, no_cache: bool):
        return SimpleNamespace(group_id=group_id, group_name="测试群")

    async def send_private_message(self, **kwargs):
        self.private_messages.append(kwargs)

    async def set_group_member_mute(self, **kwargs):
        self.mutes.append(kwargs)

    async def recall_group_message(self, **kwargs):
        if kwargs["message_seq"] == 2:
            raise RuntimeError("platform rejected")
        self.recalls.append(kwargs)

    async def kick_group_member(self, **kwargs):
        self.kicks.append(kwargs)

    async def send(self, _event, message):
        self.sent.append(message)

    async def upload_group_file(self, **kwargs):
        self.uploads.append(kwargs)
        return "file-id"


class ModerationHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "handlers.sqlite3")
        await self.database.initialize()
        self.bot = FakeBot()
        self.permission_store_patch = patch(
            "plugins.manager_suite.permissions.store", self.database
        )
        self.permission_store_patch.start()
        permissions._initialized = False

    async def asyncTearDown(self) -> None:
        self.permission_store_patch.stop()
        permissions._initialized = False
        self.temp_directory.cleanup()

    def context(
        self,
        word: str,
        arguments: str,
        *,
        mentions: tuple[int, ...] = (),
        operation_id: str = "OP",
        reply_seq: int | None = None,
    ) -> CommandContext:
        parsed = parse_flat_command(
            f"{word} {arguments}".strip(),
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        return CommandContext(
            bot_id=99,
            chat_group_id=2101,
            actor_id=20,
            actor_role="admin",
            command=parsed,
            target_group_id=2101,
            operation_id=operation_id,
            mentions=mentions,
            command_message_seq=100,
            reply_message_seq=reply_seq,
            parameters={"bot_mentioned": True},
        )

    async def test_mute_accepts_qq_mention_default_and_zero(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            text = await handle_mute(
                self.bot,
                object(),
                self.context("禁言", "30 10", operation_id="M0"),
            )
            self.assertIn("10分钟", text)
            self.assertEqual(self.bot.mutes[-1]["user_id"], 30)
            self.assertEqual(self.bot.mutes[-1]["duration"], 600)
            text = await handle_mute(
                self.bot, object(), self.context("禁言", "", mentions=(30,), operation_id="M1")
            )
            self.assertIn("10分钟", text)
            self.assertEqual(self.bot.mutes[-1]["duration"], 600)
            text = await handle_mute(
                self.bot, object(), self.context("禁言", "0", mentions=(30,), operation_id="M2")
            )
            self.assertEqual(text, "已解禁")
            self.assertEqual(self.bot.mutes[-1]["duration"], 0)

    async def test_group_welcome_overrides_and_restores_inheritance(self) -> None:
        await self.database.update_global_settings(
            welcome_text="分组欢迎",
            welcome_enabled=True,
        )
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(policy_cache, "safe_refresh", AsyncMock()) as refresh,
        ):
            inherited = await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "", operation_id="WELCOME-QUERY"),
            )
            self.assertIn("继承分组（当前开；正文：分组欢迎）", inherited)

            updated = await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "本群欢迎", operation_id="WELCOME-TEXT"),
            )
            self.assertEqual(updated, "已更新并开启本群欢迎语")
            setting = await self.database.get_group_setting(2101)
            self.assertEqual(setting["welcome_text"], "本群欢迎")
            self.assertEqual(setting["welcome_enabled"], 1)

            closed = await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "关", operation_id="WELCOME-OFF"),
            )
            self.assertEqual(closed, "已关闭本群欢迎语")
            setting = await self.database.get_group_setting(2101)
            self.assertEqual(setting["welcome_text"], "本群欢迎")
            self.assertEqual(setting["welcome_enabled"], 0)

            restored = await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "继承", operation_id="WELCOME-INHERIT"),
            )
            self.assertEqual(restored, "本群欢迎语已改为继承分组设置")
            setting = await self.database.get_group_setting(2101)
            self.assertIsNone(setting["welcome_text"])
            self.assertIsNone(setting["welcome_enabled"])

        self.assertEqual(refresh.await_count, 3)

    async def test_title_request_reports_missing_conditions_and_forwards(self) -> None:
        now = int(datetime.fromisoformat("2026-08-17T12:00:00+08:00").timestamp())
        self.bot.levels[20] = 18
        self.bot.join_times[20] = now - 28 * 86_400
        event = SimpleNamespace(data=SimpleNamespace(time=now))
        owner_context = self.context(
            "头衔申请",
            "",
            operation_id="TITLE0",
        )
        owner_context.actor_id = 10
        owner_context.actor_role = "group_owner"
        with patch("plugins.manager_suite.management.store", self.database):
            self.assertEqual(
                await handle_title_request_settings(
                    self.bot,
                    event,
                    owner_context,
                ),
                "头衔申请：关；条件：无",
            )
            enable_context = self.context(
                "头衔申请",
                "开 等级 20 入群 30 连续 3",
                operation_id="TITLE1",
            )
            enable_context.actor_id = 10
            enable_context.actor_role = "group_owner"
            enabled = await handle_title_request_settings(
                self.bot,
                event,
                enable_context,
            )
            self.assertIn("群等级 ≥ 20", enabled)

            await self.database.save_message(
                bot_id=99,
                group_id=2101,
                sender_id=20,
                message_seq=1,
                event_time=now - 86_400,
                plaintext="昨天发言",
                segments_json="[]",
            )
            request_context = self.context(
                "申请头衔",
                "热心群友",
                operation_id="TITLE2",
            )
            missing = await handle_title_request(
                self.bot,
                event,
                request_context,
            )
            self.assertIn("群等级还差 2 级", missing)
            self.assertIn("入群时间还差 2 天", missing)
            self.assertIn("连续发言还差 1 天", missing)
            self.assertEqual(self.bot.private_messages, [])

            await self.database.set_title_request_setting(
                group_id=2101,
                enabled=True,
                min_level=18,
                min_join_days=28,
                min_streak_days=2,
            )
            forwarded = await handle_title_request(
                self.bot,
                event,
                request_context,
            )
        self.assertIn("已将头衔申请私聊转发给群主", forwarded)
        self.assertEqual(self.bot.private_messages[0]["user_id"], 10)
        self.assertIn("申请头衔：热心群友", self.bot.private_messages[0]["message"])
        self.assertIn("连续发言 2 天", self.bot.private_messages[0]["message"])

    async def test_title_request_enforces_qq_title_length_limit(self) -> None:
        now = int(datetime.fromisoformat("2026-08-17T12:00:00+08:00").timestamp())
        event = SimpleNamespace(data=SimpleNamespace(time=now))
        await self.database.set_title_request_setting(
            group_id=2101,
            enabled=True,
            min_level=None,
            min_join_days=None,
            min_streak_days=None,
        )
        with patch("plugins.manager_suite.management.store", self.database):
            for index, title in enumerate(("热心活跃群友", "😀😀😀", "群友😀😀"), 1):
                result = await handle_title_request(
                    self.bot,
                    event,
                    self.context(
                        "申请头衔",
                        title,
                        operation_id=f"TITLE-LIMIT-{index}",
                    ),
                )
                self.assertIn("已将头衔申请私聊转发给群主", result)

            for title in ("热心活跃老群友", "😀😀😀😀"):
                with self.assertRaisesRegex(
                    InputError,
                    "最多为 6 个汉字或 3 个 emoji",
                ):
                    await handle_title_request(
                        self.bot,
                        event,
                        self.context(
                            "申请头衔",
                            title,
                            operation_id="TITLE-LIMIT-INVALID",
                        ),
                    )
        self.assertEqual(len(self.bot.private_messages), 3)

    async def test_reply_recall_and_batch_recall_continue_after_failure(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            reply = self.context("撤回", "", operation_id="R1", reply_seq=50)
            self.assertEqual(await handle_recall(self.bot, object(), reply), "已撤回该消息")
            self.assertEqual(self.bot.recalls[-1]["message_seq"], 50)
            for seq, sender in ((1, 30), (2, 30), (3, 99), (4, 10), (5, 31)):
                await self.database.save_message(
                    bot_id=99,
                    group_id=2101,
                    sender_id=sender,
                    message_seq=seq,
                    event_time=seq,
                    plaintext="x",
                    segments_json="[]",
                )
            batch = self.context("撤回", "3", operation_id="R2")
            text = await handle_recall(self.bot, object(), batch)
            self.assertIn("1条平台拒绝", text)
            self.assertIn("因权限跳过", text)
            recalled = await self.database.fetch_recent_messages(
                group_id=2101, before_message_seq=100, limit=20
            )
            remaining = {row["message_seq"] for row in recalled}
            self.assertNotIn(1, remaining)
            self.assertNotIn(5, remaining)
            self.assertIn(2, remaining)

    async def test_management_group_cannot_cross_group_reply_recall(self) -> None:
        parsed = parse_flat_command(
            "2101 撤回",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=1000,
            actor_id=20,
            actor_role="admin",
            command=parsed,
            target_group_id=2101,
            operation_id="R3",
            reply_message_seq=50,
            parameters={"bot_mentioned": True},
        )
        with (
            patch("plugins.manager_suite.management.store", self.database),
            self.assertRaises(InputError),
        ):
            await handle_recall(self.bot, object(), ctx)

    async def test_third_warning_kicks_without_rejecting_future_request(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            for index in range(1, 4):
                text = await handle_warn(
                    self.bot,
                    object(),
                    self.context(
                        "警告", "广告", mentions=(30,), operation_id=f"W{index}"
                    ),
                )
            self.assertIn("已警告并踢出", text)
            self.assertEqual(len(self.bot.kicks), 1)
            self.assertFalse(self.bot.kicks[0]["reject_add_request"])
            self.assertEqual(
                await self.database.count_active_violations(group_id=2101, user_id=30),
                3,
            )

    async def test_cleanup_execution_processes_more_than_twenty(self) -> None:
        now = int(time.time())
        members = [
            SimpleNamespace(
                user_id=99,
                role="admin",
                level=0,
                last_sent_time=now,
                join_time=now,
            )
        ] + [
            SimpleNamespace(
                user_id=1000 + index,
                role="member",
                level=1,
                last_sent_time=now - 100 * 86_400,
                join_time=now - 200 * 86_400,
            )
            for index in range(25)
        ]
        result = GroupScanResult(
            group=SimpleNamespace(
                group_id=2101,
                group_name="test",
                member_count=200,
                max_member_count=500,
            ),
            members=members,
            snapshot_at=now,
        )
        with (
            patch("plugins.manager_suite.member_stats.store", self.database),
            patch.object(plugin_config, "cleanup_action_delay_seconds", 0),
        ):
            execution = await execute_member_cleanup(
                self.bot, result, inactive_days=60, max_level=10
            )
        self.assertEqual(len(execution.selected), 25)
        self.assertEqual(len(execution.removed_user_ids), 25)

    async def test_analysis_connection_error_includes_operation_id(self) -> None:
        await self.database.save_message(
            bot_id=99,
            group_id=2101,
            sender_id=30,
            message_seq=1,
            event_time=100,
            plaintext="test",
            segments_json="[]",
        )
        client = SimpleNamespace(
            configured=True,
            analyze=AsyncMock(side_effect=LLMResponseError("无法连接大模型接口。")),
        )
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch("plugins.manager_suite.management.llm_client", client),
            patch(
                "plugins.manager_suite.management.parse_time_range",
                return_value=(0, 200, "测试范围"),
            ),
            patch("plugins.manager_suite.management.logger.exception") as log_error,
            self.assertRaisesRegex(PlatformFailure, "操作编号 ANALYSIS1"),
        ):
            await handle_analysis(
                self.bot,
                object(),
                self.context("分析", "", operation_id="ANALYSIS1"),
            )
        log_error.assert_called_once()

    async def test_analysis_sends_markdown_and_png(self) -> None:
        await self.database.save_message(
            bot_id=99,
            group_id=2101,
            sender_id=30,
            message_seq=1,
            event_time=100,
            plaintext="test",
            segments_json="[]",
        )
        client = SimpleNamespace(
            configured=True,
            analyze=AsyncMock(return_value="# 测试报告\n\n- 结论：通过"),
        )
        report_dir = Path(self.temp_directory.name) / "reports"
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2101,
                    "message_seq": 100,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [],
                },
            }
        )
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch("plugins.manager_suite.management.llm_client", client),
            patch(
                "plugins.manager_suite.management.parse_time_range",
                return_value=(0, 200, "测试范围"),
            ),
            patch.object(
                plugin_config,
                "analysis_report_directory",
                report_dir,
            ),
        ):
            result = await handle_analysis(
                self.bot,
                event,
                self.context("分析", "", operation_id="ANALYSIS2"),
            )
        self.assertTrue(result.startswith("分析报告"))
        self.assertEqual(len(self.bot.uploads), 1)
        self.assertTrue(self.bot.uploads[0]["file_name"].endswith(".md"))
        self.assertEqual(len(self.bot.sent), 1)
        self.assertIn("image", str(self.bot.sent[0]))
        self.assertTrue((report_dir / self.bot.uploads[0]["file_name"]).is_file())
        self.assertTrue(
            (report_dir / self.bot.uploads[0]["file_name"]).with_suffix(".png").is_file()
        )

    async def test_export_uploads_content_instead_of_local_path(self) -> None:
        await self.database.save_message(
            bot_id=99,
            group_id=2101,
            sender_id=30,
            message_seq=1,
            event_time=100,
            plaintext="test",
            segments_json="[]",
        )
        export_directory = Path(self.temp_directory.name) / "exports"
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(plugin_config, "export_directory", export_directory),
            patch(
                "plugins.manager_suite.management.parse_time_range",
                return_value=(0, 200, "测试范围"),
            ),
        ):
            result = await handle_export(
                self.bot,
                object(),
                self.context("导出", "", operation_id="EXPORT1"),
            )

        self.assertIn("已导出 1 条消息", result)
        self.assertEqual(len(self.bot.uploads), 1)
        upload = self.bot.uploads[0]
        self.assertEqual(upload["group_id"], plugin_config.management_group_id)
        self.assertNotIn("path", upload)
        self.assertIsInstance(upload["raw"], bytes)
        self.assertTrue(upload["raw"].startswith(b"\xef\xbb\xbfgroup_id,"))


class LLMClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_errors_are_retried_before_succeeding(self) -> None:
        attempts = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise httpx.ConnectError("connection failed", request=request)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": " result "}}]},
            )

        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_connect_retries": 2,
            }
        )
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with (
            patch(
                "plugins.manager_suite.llm_client.httpx.AsyncClient",
                return_value=client,
            ),
            patch(
                "plugins.manager_suite.llm_client.asyncio.sleep",
                AsyncMock(),
            ) as sleep,
        ):
            result = await LLMClient(config)._chat("system", "user")

        self.assertEqual(result, "result")
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.await_count, 2)

    async def test_connect_error_reports_retries_and_configuration_checks(self) -> None:
        attempts = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            raise httpx.ConnectError("connection failed", request=request)

        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_connect_retries": 1,
            }
        )
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with (
            patch(
                "plugins.manager_suite.llm_client.httpx.AsyncClient",
                return_value=client,
            ),
            patch(
                "plugins.manager_suite.llm_client.asyncio.sleep",
                AsyncMock(),
            ),
            self.assertRaisesRegex(
                LLMResponseError,
                "已尝试 2 次.*LLM_BASE_URL",
            ),
        ):
            await LLMClient(config)._chat("system", "user")

        self.assertEqual(attempts, 2)


class LockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "locks.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    async def test_lock_persists_and_expired_lock_unlocks(self) -> None:
        class Bot:
            self_id = "99"

            def __init__(self):
                self.calls = []

            async def set_group_whole_mute(self, **kwargs):
                self.calls.append(kwargs)

        bot = Bot()
        await self.database.set_verification_setting(
            group_id=2101,
            mode="group",
            timeout_seconds=300,
            reject_add_request=False,
            updated_by=20,
        )
        with patch("plugins.manager_suite.locks.store", self.database):
            unlock_at = await lock_group(bot, group_id=2101, minutes=5, actor_id=20)
            self.assertGreater(unlock_at, int(time.time()))
            self.assertEqual(len(await self.database.list_group_locks()), 1)
            setting = await self.database.get_verification_setting(2101)
            self.assertEqual(setting["mode"], "private")
            await unlock_expired_groups(bot, now=unlock_at)
            self.assertEqual(await self.database.list_group_locks(), [])
        self.assertEqual(bot.calls[0], {"group_id": 2101, "is_mute": True})
        self.assertEqual(bot.calls[1], {"group_id": 2101, "is_mute": False})

    async def test_platform_whole_mute_event_downgrades_verification(self) -> None:
        await self.database.set_verification_setting(
            group_id=2101,
            mode="group",
            timeout_seconds=300,
            reject_add_request=False,
            updated_by=20,
        )
        bot = SimpleNamespace(self_id="99")
        muted = SimpleNamespace(
            data=SimpleNamespace(group_id=2101, operator_id=20, is_mute=True)
        )
        unmuted = SimpleNamespace(
            data=SimpleNamespace(group_id=2101, operator_id=20, is_mute=False)
        )

        with patch("plugins.manager_suite.locks.store", self.database):
            await handle_group_whole_mute_event(bot, muted)
            self.assertTrue(await self.database.is_group_whole_muted(2101))
            setting = await self.database.get_verification_setting(2101)
            self.assertEqual(setting["mode"], "private")

            await handle_group_whole_mute_event(bot, unmuted)
            self.assertFalse(await self.database.is_group_whole_muted(2101))


class VerificationFunctionTests(unittest.TestCase):
    def test_answer_normalization_and_arithmetic_question(self) -> None:
        self.assertEqual(
            normalize_verification_answer("  Ａ  B\tC  "),
            "a b c",
        )
        self.assertEqual(
            hash_verification_answer("Ａnswer"),
            hash_verification_answer("answer"),
        )
        for _ in range(50):
            question = generate_arithmetic_question()
            expression = question.prompt.removeprefix("请计算：").removesuffix(" = ?")
            left, operator, right = expression.split()
            expected = int(left) + int(right) if operator == "+" else int(left) - int(right)
            self.assertGreaterEqual(expected, 0)
            self.assertIn(hash_verification_answer(str(expected)), question.answer_hashes)

    def test_325_easter_egg_question_accepts_reviewed_answers(self) -> None:
        question = generate_325_easter_egg_question()
        self.assertIn("所以325是什么意思", question.prompt)
        self.assertIn("2024年3月11日", question.prompt)
        self.assertIn("局内结算325分吗", question.prompt)
        for answer in ("是", "是的", "对", "没错", "yes", "325"):
            self.assertIn(hash_verification_answer(answer), question.answer_hashes)

    def test_325_easter_egg_probability_decays_and_applies_special_times(self) -> None:
        ordinary = datetime(2026, 8, 17, 12, 0)
        march_25 = datetime(2026, 3, 25, 12, 0)
        time_325 = datetime(2026, 8, 17, 3, 25)
        both = datetime(2026, 3, 25, 3, 25)

        self.assertEqual(calculate_325_easter_egg_threshold(0, ordinary), 32_500)
        self.assertEqual(calculate_325_easter_egg_threshold(1, ordinary), 16_250)
        self.assertEqual(calculate_325_easter_egg_threshold(0, march_25), 325_000)
        self.assertEqual(calculate_325_easter_egg_threshold(0, time_325), 325_000)
        self.assertEqual(calculate_325_easter_egg_threshold(0, both), 1_000_000)


class VerificationBot:
    self_id = "99"

    def __init__(self) -> None:
        self.roles = {99: "admin", 30: "member", 31: "member", 2_000: "member"}
        self.next_message_seq = 100
        self.group_messages: list[dict[str, object]] = []
        self.private_messages: list[dict[str, object]] = []
        self.mutes: list[dict[str, object]] = []
        self.recalls: list[dict[str, int]] = []
        self.kicks: list[dict[str, object]] = []
        self.admin_sent: list[object] = []
        self.fail_next_group_message = False
        self.fail_next_kick = False

    async def get_group_member_info(self, *, group_id: int, user_id: int, no_cache: bool):
        return SimpleNamespace(role=self.roles.get(user_id, "member"))

    async def send_group_message(self, **kwargs):
        if self.fail_next_group_message:
            self.fail_next_group_message = False
            raise RuntimeError("send failed")
        self.next_message_seq += 1
        self.group_messages.append(kwargs)
        return SimpleNamespace(message_seq=self.next_message_seq)

    async def send_private_message(self, **kwargs):
        self.private_messages.append(kwargs)
        self.next_message_seq += 1
        return SimpleNamespace(message_seq=self.next_message_seq)

    async def send(self, _event, message):
        self.admin_sent.append(message)

    async def set_group_member_mute(self, **kwargs):
        self.mutes.append(kwargs)

    async def recall_group_message(self, **kwargs):
        self.recalls.append(kwargs)

    async def kick_group_member(self, **kwargs):
        if self.fail_next_kick:
            self.fail_next_kick = False
            raise RuntimeError("kick failed")
        self.kicks.append(kwargs)


class JoinVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "verification.sqlite3")
        await self.database.initialize()
        self.bot = VerificationBot()
        self.store_patch = patch("plugins.manager_suite.verification.store", self.database)
        self.policy_store_patch = patch("plugins.manager_suite.policy.store", self.database)
        self.management_store_patch = patch(
            "plugins.manager_suite.management.store", self.database
        )
        self.permission_store_patch = patch(
            "plugins.manager_suite.permissions.store", self.database
        )
        self.easter_egg_threshold_patch = patch(
            "plugins.manager_suite.verification.calculate_325_easter_egg_threshold",
            return_value=0,
        )
        self.store_patch.start()
        self.policy_store_patch.start()
        self.management_store_patch.start()
        self.permission_store_patch.start()
        self.easter_egg_threshold_patch.start()
        self.old_snapshot = policy_cache.snapshot
        self.old_policy_initialized = policy_cache._initialized
        self.old_permission_initialized = permissions._initialized
        self.old_super_admins = permissions._super_admins
        self.old_aliases = permissions._aliases
        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot()
        permissions._initialized = True
        permissions._super_admins = frozenset(plugin_config.super_admin_user_ids)
        permissions._aliases = {"二群": 2102}

    async def asyncTearDown(self) -> None:
        policy_cache.snapshot = self.old_snapshot
        policy_cache._initialized = self.old_policy_initialized
        permissions._initialized = self.old_permission_initialized
        permissions._super_admins = self.old_super_admins
        permissions._aliases = self.old_aliases
        self.easter_egg_threshold_patch.stop()
        self.permission_store_patch.stop()
        self.management_store_patch.stop()
        self.policy_store_patch.stop()
        self.store_patch.stop()
        confirmations.clear_all()
        self.temp_directory.cleanup()

    async def configure(
        self,
        group_id: int,
        *,
        mode: str,
        answer: str,
        reject: bool = False,
    ) -> None:
        await self.database.set_verification_setting(
            group_id=group_id,
            mode=mode,
            timeout_seconds=300,
            reject_add_request=reject,
            updated_by=2_000,
        )
        await self.database.add_verification_question(
            group_id=group_id,
            prompt=f"群 {group_id} 的问题",
            answer_hashes_json=json.dumps([hash_verification_answer(answer)]),
            added_by=2_000,
        )

    async def test_325_easter_egg_probability_boundary_precedes_question_pool(
        self,
    ) -> None:
        with (
            patch(
                "plugins.manager_suite.verification.calculate_325_easter_egg_threshold",
                return_value=32_500,
            ),
            patch(
                "plugins.manager_suite.verification.secrets.randbelow",
                return_value=32_499,
            ),
            patch.object(
                self.database,
                "list_verification_questions",
                AsyncMock(side_effect=AssertionError("question pool must not be read")),
            ),
        ):
            question = await choose_verification_question(
                2101,
                now=datetime(2026, 8, 17, 12, 0),
            )
        self.assertIn("所以325是什么意思", question.prompt)
        self.assertEqual(
            await self.database.get_verification_easter_egg_trigger_count(2101),
            1,
        )

        await self.configure(2101, mode="group", answer="custom-answer")
        with (
            patch(
                "plugins.manager_suite.verification.calculate_325_easter_egg_threshold",
                return_value=16_250,
            ),
            patch(
                "plugins.manager_suite.verification.secrets.randbelow",
                return_value=16_250,
            ),
        ):
            question = await choose_verification_question(
                2101,
                now=datetime(2026, 8, 17, 12, 0),
            )
        self.assertEqual(question.prompt, "群 2101 的问题")

    @staticmethod
    def message_event(group_id: int, user_id: int, message_seq: int, text: str):
        return SimpleNamespace(
            data=SimpleNamespace(
                peer_id=group_id,
                sender_id=user_id,
                message_seq=message_seq,
            ),
            get_plaintext=lambda: text,
        )

    async def test_group_mode_wrong_then_correct_recalls_all_group_messages(self) -> None:
        await self.configure(2101, mode="group", answer="Answer")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        self.assertIn(
            "通过群内或私聊发送答案",
            str(self.bot.group_messages[0]["message"]),
        )
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        self.assertEqual(challenge["state"], "pending")
        self.assertEqual(self.bot.mutes, [])

        await handle_group_verification_answer(
            self.bot, self.message_event(2101, 30, 201, "wrong"), {}
        )
        self.assertIn("回答错误", str(self.bot.group_messages[-1]["message"]))
        self.assertIn("剩余机会 2 次", str(self.bot.group_messages[-1]["message"]))
        await handle_group_verification_answer(
            self.bot, self.message_event(2101, 30, 202, "  ａｎｓｗｅｒ "), {}
        )
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )
        self.assertEqual(
            {row["message_seq"] for row in self.bot.recalls},
            {101, 201, 102, 202},
        )
        audit = (await self.database.list_audit_logs(action="join_verification"))[0]
        self.assertEqual(audit["outcome"], "passed")
        self.assertIn("wrong_attempts=1", audit["detail"])

    async def test_group_mode_kicks_after_three_wrong_answers(self) -> None:
        await self.configure(2101, mode="group", answer="Answer")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))

        for message_seq in (201, 202, 203):
            await handle_group_verification_answer(
                self.bot,
                self.message_event(2101, 30, message_seq, "wrong"),
                {},
            )

        self.assertEqual(len(self.bot.kicks), 1)
        self.assertIn("剩余机会 0 次", str(self.bot.group_messages[-1]["message"]))
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )
        audits = await self.database.list_audit_logs(action="join_verification")
        self.assertIn("reason=wrong_attempts", audits[0]["detail"])

    async def test_group_answer_does_not_trigger_unrecognized_command(self) -> None:
        await self.configure(2101, mode="group", answer="15")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2101,
                    "message_seq": 203,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "15"}},
                    ],
                },
            }
        )
        verification_state: dict[str, object] = {}
        await handle_group_verification_answer(
            self.bot, event, verification_state
        )
        self.assertTrue(verification_state["verification_answer_handled"])
        self.assertTrue(getattr(event, "_verification_answer_handled"))
        await manager_commands.handle_admin_command(self.bot, event, {})
        self.assertEqual(self.bot.admin_sent, [])

    async def test_private_mode_mutes_replies_and_unmutes_on_success(self) -> None:
        await self.configure(2101, mode="private", answer="42")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        self.assertEqual(self.bot.mutes[0]["duration"], 300)
        wrong = SimpleNamespace(
            data=SimpleNamespace(sender_id=30, peer_id=30),
            get_plaintext=lambda: "41",
        )
        state: dict[str, object] = {}
        await handle_private_verification_message(self.bot, wrong, state)
        self.assertTrue(state["verification_answer_handled"])
        self.assertTrue(getattr(wrong, "_verification_answer_handled"))
        self.assertIn("回答错误", str(self.bot.private_messages[-1]["message"]))
        right = SimpleNamespace(
            data=SimpleNamespace(sender_id=30, peer_id=30),
            get_plaintext=lambda: "42",
        )
        await handle_private_verification_message(self.bot, right, state)
        self.assertEqual(self.bot.mutes[-1]["duration"], 0)
        self.assertIn("验证通过", str(self.bot.private_messages[-1]["message"]))
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_private_mode_kicks_after_three_wrong_answers(self) -> None:
        await self.configure(2101, mode="private", answer="42")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))

        for answer in ("41", "40", "39"):
            event = SimpleNamespace(
                data=SimpleNamespace(sender_id=30, peer_id=30),
                get_plaintext=lambda answer=answer: answer,
            )
            await handle_private_verification_message(self.bot, event, {})

        self.assertEqual(len(self.bot.kicks), 1)
        self.assertIn("剩余机会 0 次", str(self.bot.private_messages[-1]["message"]))
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_whole_mute_downgrades_group_mode_before_starting(self) -> None:
        await self.configure(2101, mode="group", answer="42")
        await self.database.set_group_lock(
            2101,
            int(time.time()) + 300,
            2_000,
        )

        self.assertTrue(await start_join_verification(self.bot, 2101, 30))

        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "private")
        challenge = await self.database.find_verification_challenge(
            bot_id=99,
            group_id=2101,
            user_id=30,
        )
        self.assertEqual(challenge["mode"], "private")
        self.assertEqual(self.bot.mutes[0]["duration"], 300)

    async def test_private_answer_accepts_base_message_event(self) -> None:
        await self.configure(2101, mode="private", answer="42")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        event = MessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "friend",
                    "peer_id": 30,
                    "message_seq": 201,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "42"}}
                    ],
                },
            }
        )
        await handle_private_verification_message(self.bot, event, {})
        self.assertEqual(self.bot.mutes[-1]["duration"], 0)
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_temp_answer_uses_sender_instead_of_peer_as_group(self) -> None:
        await self.configure(2101, mode="group", answer="42")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        event = MessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "temp",
                    "peer_id": 30,
                    "message_seq": 202,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "42"}}
                    ],
                },
            }
        )
        state: dict[str, object] = {}

        await handle_private_verification_message(self.bot, event, state)

        self.assertTrue(state["verification_answer_handled"])
        self.assertTrue(getattr(event, "_verification_answer_handled"))
        self.assertIn("验证通过：2101", str(self.bot.private_messages[-1]["message"]))
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_timeout_uses_group_rejoin_policy(self) -> None:
        await self.configure(2101, mode="group", answer="x", reject=True)
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        await process_verification_challenges(
            self.bot, now=int(challenge["expires_at"])
        )
        self.assertTrue(self.bot.kicks[0]["reject_add_request"])
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_timeout_kick_failure_is_audited_and_retried(self) -> None:
        await self.configure(2101, mode="group", answer="x")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        deadline = int(challenge["expires_at"])
        self.bot.fail_next_kick = True
        with (
            patch("plugins.manager_suite.verification.logger.exception"),
            patch("plugins.manager_suite.verification._safe_alert"),
        ):
            await process_verification_challenges(self.bot, now=deadline)
        retained = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        self.assertEqual(retained["state"], "timing_out")
        failure = (
            await self.database.list_audit_logs(
                action="join_verification_platform_failure"
            )
        )[0]
        self.assertEqual(failure["outcome"], "platform_failure")
        self.assertIn("phase=kick_after_timeout", failure["detail"])
        self.assertIn("RuntimeError", failure["detail"])

        await process_verification_challenges(self.bot, now=deadline + 5)
        self.assertEqual(len(self.bot.kicks), 1)
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_answer_at_deadline_times_out_instead_of_passing(self) -> None:
        await self.configure(2101, mode="group", answer="x")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        with patch(
            "plugins.manager_suite.verification.time.time",
            return_value=int(challenge["expires_at"]),
        ):
            await handle_group_verification_answer(
                self.bot, self.message_event(2101, 30, 201, "x"), {}
            )
        self.assertEqual(len(self.bot.kicks), 1)
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )
        self.assertNotIn(
            "passed",
            [
                row["outcome"]
                for row in await self.database.list_audit_logs(
                    action="join_verification"
                )
            ],
        )

    async def test_pass_and_timeout_claims_are_mutually_exclusive(self) -> None:
        await self.configure(2101, mode="group", answer="x")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        challenge_id = int(challenge["id"])
        deadline = int(challenge["expires_at"])
        passed, timed_out = await asyncio.gather(
            self.database.claim_verification_pass(challenge_id, now=deadline - 1),
            self.database.claim_verification_timeout(challenge_id, now=deadline),
        )
        self.assertEqual(int(passed) + int(timed_out), 1)

    async def test_private_setup_failure_unmutes_and_removes_challenge(self) -> None:
        await self.configure(2101, mode="private", answer="42")
        self.bot.fail_next_group_message = True
        with patch("plugins.manager_suite.verification.logger.exception"):
            self.assertFalse(await start_join_verification(self.bot, 2101, 30))
        self.assertEqual([row["duration"] for row in self.bot.mutes], [300, 0])
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_private_state_failure_happens_before_mute(self) -> None:
        await self.configure(2101, mode="private", answer="42")
        with (
            patch.object(
                self.database,
                "update_verification_challenge",
                side_effect=RuntimeError("write failed"),
            ),
            patch("plugins.manager_suite.verification.logger.exception"),
        ):
            self.assertFalse(await start_join_verification(self.bot, 2101, 30))
        self.assertEqual(self.bot.mutes, [])
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_friend_answer_passes_only_matching_groups(self) -> None:
        await self.configure(2101, mode="group", answer="alpha")
        await self.configure(2102, mode="private", answer="beta")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        self.assertTrue(await start_join_verification(self.bot, 2102, 30))
        event = SimpleNamespace(
            data=SimpleNamespace(sender_id=30, peer_id=30),
            get_plaintext=lambda: "alpha",
        )
        await handle_private_verification_message(self.bot, event, {})
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )
        remaining = await self.database.find_verification_challenge(
            bot_id=99, group_id=2102, user_id=30
        )
        self.assertEqual(remaining["state"], "pending")
        self.assertEqual(remaining["wrong_attempts"], 0)

    async def test_member_leaving_cancels_without_unmute_or_kick(self) -> None:
        await self.configure(2101, mode="private", answer="x")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        event = SimpleNamespace(
            data=SimpleNamespace(group_id=2101, user_id=30),
        )
        await handle_verification_member_decrease(self.bot, event)
        self.assertEqual([row["duration"] for row in self.bot.mutes], [300])
        self.assertEqual(self.bot.kicks, [])
        self.assertEqual(
            {row["message_seq"] for row in self.bot.recalls},
            {101},
        )
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_disabling_cancels_passing_without_welcome(self) -> None:
        await self.configure(2101, mode="private", answer="x")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        self.assertTrue(
            await self.database.transition_verification_challenge(
                challenge_id=int(challenge["id"]),
                from_states=("pending",),
                to_state="passing",
            )
        )
        policy_cache.snapshot = make_policy_snapshot(
            welcome_text="欢迎",
            welcome_enabled=True,
        )
        self.assertEqual(await cancel_group_verifications(self.bot, 2101), 1)
        self.assertEqual(len(self.bot.group_messages), 1)
        self.assertEqual([row["duration"] for row in self.bot.mutes], [300, 0])
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_private_question_management_does_not_echo_answer(self) -> None:
        secret_answer = "Do Not Echo"
        event = SimpleNamespace(
            data=SimpleNamespace(sender_id=2_000, peer_id=2_000),
            get_plaintext=lambda: f"验证题 2101 + 自定义问题 => {secret_answer} | 备用",
        )
        await handle_private_verification_message(self.bot, event, {})
        rows = await self.database.list_verification_questions(2101)
        self.assertEqual(len(rows), 1)
        self.assertNotIn(secret_answer, rows[0]["answer_hashes_json"])
        self.assertNotIn(secret_answer, str(self.bot.private_messages[-1]["message"]))

        query = SimpleNamespace(
            data=SimpleNamespace(sender_id=2_000, peer_id=2_000),
            get_plaintext=lambda: "验证题 2101",
        )
        await handle_private_verification_message(self.bot, query, {})
        self.assertNotIn(secret_answer, str(self.bot.private_messages[-1]["message"]))
        self.assertIn("2 个答案", str(self.bot.private_messages[-1]["message"]))

        invalid = SimpleNamespace(
            data=SimpleNamespace(sender_id=2_000, peer_id=2_000),
            get_plaintext=lambda: "验证题 2101 + 问题 | 其他 => 答案",
        )
        await handle_private_verification_message(self.bot, invalid, {})
        self.assertIn("保留分隔符", str(self.bot.private_messages[-1]["message"]))
        self.assertEqual(await self.database.count_verification_questions(2101), 1)

    async def test_group_command_requires_confirmation_then_updates_setting(self) -> None:
        parsed = parse_flat_command(
            "入群验证 私聊 5",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=2101,
            actor_id=2_000,
            actor_role="owner",
            command=parsed,
            target_group_id=2101,
            operation_id="VERIFY-COMMAND",
        )
        prompt = await handle_join_verification(self.bot, object(), ctx)
        self.assertIn("120 秒内", prompt)
        draft = confirmations.pop(99, 2101, 2_000)
        self.assertIsNotNone(draft)
        result = await execute_confirmation(self.bot, object(), draft)
        self.assertIn("私聊模式", result)
        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "private")
        self.assertEqual(setting["timeout_seconds"], 300)

    async def test_group_mode_is_rejected_while_whole_group_is_muted(self) -> None:
        await self.database.set_group_lock(
            2101,
            int(time.time()) + 300,
            2_000,
        )
        parsed = parse_flat_command(
            "入群验证 群聊 5",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=2101,
            actor_id=2_000,
            actor_role="owner",
            command=parsed,
            target_group_id=2101,
            operation_id="VERIFY-WHOLE-MUTE",
        )

        with self.assertRaisesRegex(InputError, "全群禁言期间不允许启用群聊模式"):
            await handle_join_verification(self.bot, object(), ctx)

    async def test_join_verification_requires_bot_group_admin_or_owner(self) -> None:
        parsed = parse_flat_command(
            "入群验证 私聊 5",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=2101,
            actor_id=2_000,
            actor_role="owner",
            command=parsed,
            target_group_id=2101,
            operation_id="VERIFY-BOT-ROLE",
        )
        await handle_join_verification(self.bot, object(), ctx)
        draft = confirmations.pop(99, 2101, 2_000)
        assert draft is not None

        self.bot.roles[99] = "member"
        with self.assertRaisesRegex(PermissionDenied, "Bot 必须是目标群管理员或群主"):
            await execute_confirmation(self.bot, object(), draft)
        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "off")

        self.bot.roles[99] = "owner"
        ctx.operation_id = "VERIFY-BOT-ROLE-OWNER"
        await handle_join_verification(self.bot, object(), ctx)
        owner_draft = confirmations.pop(99, 2101, 2_000)
        assert owner_draft is not None
        result = await execute_confirmation(self.bot, object(), owner_draft)
        self.assertIn("私聊模式", result)


class ManagementGroupPolicyTests(unittest.TestCase):
    def test_target_group_ids_filter_by_management_group(self) -> None:
        with patch.object(
            permissions,
            "_management_group_assignments",
            {2101: 2, 2102: 3},
        ):
            self.assertEqual(target_group_ids(), {2101, 2102})
            self.assertEqual(target_group_ids(2), {2101})
            self.assertEqual(target_group_ids(3), {2102})

    def test_blacklist_words_and_settings_are_isolated_by_management_group(self) -> None:
        cache = PolicyCache()
        cache.snapshot = PolicySnapshot(
            blacklists={2: frozenset({30}), 3: frozenset({40})},
            words=(
                (1, 0, 2, "广告"),
                (2, 0, 3, "测试"),
                (3, 2101, None, "本群"),
            ),
            whitelist=frozenset(),
            settings={
                2: ManagementGroupPolicy(True, "欢迎 A", True),
                3: ManagementGroupPolicy(False, "欢迎 B", False),
            },
            assignments={2101: 2, 2102: 3},
            welcome_overrides={
                2101: GroupWelcomePolicy("本群 A", True),
                2102: GroupWelcomePolicy(None, True),
            },
        )

        self.assertEqual(cache.snapshot.blacklist_for(2101), frozenset({30}))
        self.assertEqual(cache.snapshot.blacklist_for(2102), frozenset({40}))
        self.assertEqual(cache.matching_rule_ids(2101, "广告和本群"), [1, 3])
        self.assertEqual(cache.matching_rule_ids(2102, "广告和本群"), [])
        self.assertEqual(cache.matching_rule_ids(2102, "测试"), [2])
        self.assertEqual(cache.snapshot.settings_for(2101).welcome_text, "本群 A")
        self.assertEqual(cache.snapshot.settings_for(2102).welcome_text, "欢迎 B")
        self.assertTrue(cache.snapshot.settings_for(2102).welcome_enabled)


class ManagementGroupCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "test.sqlite3")
        await self.database.initialize()
        self.project_a = await self.database.create_management_group("项目A", 2001)

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    def context(self, command_text: str, operation_id: str) -> CommandContext:
        parsed = parse_flat_command(
            command_text,
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        return CommandContext(
            bot_id=99,
            chat_group_id=1000,
            actor_id=2001,
            actor_role="super_admin",
            command=parsed,
            target_group_id=None,
            operation_id=operation_id,
        )

    async def test_scoped_global_commands_write_only_selected_project(self) -> None:
        bot = SimpleNamespace()
        event = SimpleNamespace()
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(policy_cache, "safe_refresh", AsyncMock()) as refresh,
        ):
            result = await handle_global_forbidden_words(
                bot,
                event,
                self.context("全局违禁词 项目A + 广告", "WORD-A"),
            )
            self.assertIn("项目A", result)
            refresh.assert_awaited_once_with(bot)
            await handle_global_welcome(
                bot,
                event,
                self.context("全局欢迎 项目A 欢迎加入 A", "WELCOME-A"),
            )

        project_words = await self.database.list_forbidden_words(
            management_group_id=self.project_a
        )
        default_words = await self.database.list_forbidden_words(
            management_group_id=DEFAULT_MANAGEMENT_GROUP_ID
        )
        self.assertEqual(
            {row["word"] for row in project_words if row["group_id"] == 0},
            {"广告"},
        )
        self.assertFalse(
            [row for row in default_words if row["group_id"] == 0]
        )
        self.assertEqual(
            (await self.database.get_global_settings(self.project_a))["welcome_text"],
            "欢迎加入 A",
        )
        self.assertEqual(
            (
                await self.database.get_global_settings(
                    DEFAULT_MANAGEMENT_GROUP_ID
                )
            )["welcome_text"],
            "",
        )

    async def test_primary_group_is_used_without_repeating_prefix(self) -> None:
        project_b = await self.database.create_management_group("项目B", 2001)
        bot = SimpleNamespace()
        event = SimpleNamespace()
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(policy_cache, "safe_refresh", AsyncMock()),
        ):
            selected = await handle_management_groups(
                bot,
                event,
                self.context("管理分组 主分组 项目A", "PRIMARY-A"),
            )
            current = await handle_management_groups(
                bot,
                event,
                self.context("管理分组 主分组", "PRIMARY-QUERY"),
            )
            await handle_global_forbidden_words(
                bot,
                event,
                self.context("全局违禁词 + 广告", "WORD-PRIMARY"),
            )
            await handle_global_forbidden_words(
                bot,
                event,
                self.context("全局违禁词 项目B + 测试", "WORD-B"),
            )
            with self.assertRaisesRegex(InputError, "主分组不能删除"):
                await handle_management_groups(
                    bot,
                    event,
                    self.context("管理分组 删除 项目A", "DELETE-PRIMARY"),
                )

        self.assertIn("项目A", selected)
        self.assertEqual(current, "当前主分组：项目A")
        self.assertEqual(
            {
                row["word"]
                for row in await self.database.list_forbidden_words(
                    management_group_id=self.project_a
                )
                if row["group_id"] == 0
            },
            {"广告"},
        )
        self.assertEqual(
            {
                row["word"]
                for row in await self.database.list_forbidden_words(
                    management_group_id=project_b
                )
                if row["group_id"] == 0
            },
            {"测试"},
        )
        self.assertEqual(
            int((await self.database.get_primary_management_group())["id"]),
            self.project_a,
        )

    async def test_management_group_commands_create_and_assign_group(self) -> None:
        bot = SimpleNamespace()
        event = SimpleNamespace()
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(policy_cache, "safe_refresh", AsyncMock()),
            patch.object(
                permissions,
                "refresh_management_groups",
                AsyncMock(),
            ),
            patch.object(
                permissions,
                "alias_map",
                AsyncMock(return_value={}),
            ),
        ):
            created = await handle_management_groups(
                bot,
                event,
                self.context("管理分组 新建 项目C", "GROUP-CREATE"),
            )
            assigned = await handle_management_groups(
                bot,
                event,
                self.context("管理分组 加群 项目C 2101", "GROUP-ASSIGN"),
            )

        project_c = await self.database.get_management_group_by_name("项目C")
        assert project_c is not None
        self.assertIn("已新建", created)
        self.assertIn("2101", assigned)
        self.assertEqual(
            await self.database.management_group_for_group(2101),
            int(project_c["id"]),
        )


class AutomaticPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "policy.sqlite3")
        await self.database.initialize()
        self.store_patch = patch("plugins.manager_suite.policy.store", self.database)
        self.permission_store_patch = patch(
            "plugins.manager_suite.permissions.store", self.database
        )
        self.verification_store_patch = patch(
            "plugins.manager_suite.verification.store", self.database
        )
        self.store_patch.start()
        self.permission_store_patch.start()
        self.verification_store_patch.start()
        self.old_snapshot = policy_cache.snapshot
        self.old_permission_initialized = permissions._initialized
        self.old_super_admins = permissions._super_admins
        permissions._initialized = True
        permissions._super_admins = frozenset(plugin_config.super_admin_user_ids)

    async def asyncTearDown(self) -> None:
        policy_cache.snapshot = self.old_snapshot
        permissions._initialized = self.old_permission_initialized
        permissions._super_admins = self.old_super_admins
        self.permission_store_patch.stop()
        self.verification_store_patch.stop()
        self.store_patch.stop()
        self.temp_directory.cleanup()

    async def test_forbidden_hit_only_recalls_without_violation(self) -> None:
        class Bot:
            self_id = "99"

            def __init__(self):
                self.recalls = []

            async def recall_group_message(self, **kwargs):
                self.recalls.append(kwargs)

            async def send_group_message(self, **kwargs):
                raise AssertionError("storage alert should not be sent")

        await self.database.save_message(
            bot_id=99,
            group_id=2101,
            sender_id=30,
            message_seq=7,
            event_time=7,
            plaintext="广-告",
            segments_json="[]",
        )
        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
        )
        event = SimpleNamespace(
            data=SimpleNamespace(
                peer_id=2101,
                sender_id=30,
                message_seq=7,
                group_member=SimpleNamespace(role="member"),
            ),
            get_plaintext=lambda: "广-告",
        )
        bot = Bot()
        await handle_forbidden_message(bot, event)
        self.assertEqual(bot.recalls, [{"group_id": 2101, "message_seq": 7}])
        self.assertEqual(await self.database.count_active_violations(), 0)
        self.assertEqual(
            await self.database.fetch_recent_messages(
                group_id=2101, before_message_seq=8, limit=10
            ),
            [],
        )

    async def test_blacklist_request_is_rejected(self) -> None:
        class Event:
            data = SimpleNamespace(group_id=2101, initiator_id=30)

            def __init__(self):
                self.reason = None

            async def reject(self, reason):
                self.reason = reason

        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            blacklist=frozenset({30}),
            welcome_text="欢迎",
            welcome_enabled=True,
        )
        event = Event()
        bot = SimpleNamespace(self_id="99")
        await handle_join_request(bot, event)
        self.assertIn("黑名单", event.reason)
        rows = await self.database.list_audit_logs(action="blacklist_join_rejected")
        self.assertEqual(rows[0]["outcome"], "success")

    async def test_member_increase_blacklist_precedes_welcome(self) -> None:
        class Bot:
            self_id = "99"

            def __init__(self):
                self.kicks = []
                self.messages = []

            async def kick_group_member(self, **kwargs):
                self.kicks.append(kwargs)

            async def send_group_message(self, **kwargs):
                self.messages.append(kwargs)

        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            blacklist=frozenset({30}),
            welcome_text="欢迎新人",
            welcome_enabled=True,
        )
        bot = Bot()
        await handle_member_increase(
            bot, SimpleNamespace(data=SimpleNamespace(group_id=2101, user_id=30))
        )
        self.assertEqual(bot.kicks[0]["reject_add_request"], True)
        self.assertEqual(bot.messages, [])

        policy_cache.snapshot = make_policy_snapshot(
            welcome_text="欢迎新人",
            welcome_enabled=True,
        )
        await handle_member_increase(
            bot, SimpleNamespace(data=SimpleNamespace(group_id=2101, user_id=31))
        )
        self.assertEqual(len(bot.messages), 1)

if __name__ == "__main__":
    unittest.main()
