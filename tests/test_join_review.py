from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot


nonebot.init(
    driver="~none", management_group_id=1_000, owner_user_id=2_000,
    super_admin_user_ids={2_001}, managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import MIGRATION_V24, Database
from plugins.bot_core.interaction import (
    CommandContext, HELP_CATEGORY_BY_WORD, InputError, PermissionDenied,
    PlatformFailure, build_help_text, new_operation_id, parse_flat_command,
)
from plugins.bot_core.permissions import permissions
from plugins.manager_suite import qa
from plugins.manager_suite.join_requests import extract_join_answer
from plugins.manager_suite.management import confirmations, execute_command, execute_confirmation
from plugins.manager_suite.policy import (
    handle_invited_request, handle_join_request, policy_cache,
)


def parse(text: str, *, entry: str = "group"):
    return parse_flat_command(
        text, chat_group_id=2101 if entry == "group" else 1000,
        management_group_id=1000, managed_group_ids={2101, 2102},
        is_private=entry == "private",
    )


class JoinReviewParserTests(unittest.TestCase):
    def test_spaced_and_compact_forms_across_entries(self) -> None:
        for entry in ("group", "management", "private"):
            for arguments in ("开", "关", "答案 是|同意", "未通过 提醒 500", "未通过 拒绝"):
                for separator in (" ", ""):
                    text = f"加群审核{separator}{arguments}"
                    if entry != "group":
                        text = f"2101 {text}"
                    with self.subTest(entry=entry, text=text):
                        command = parse(text, entry=entry)
                        self.assertEqual(command.spec.handler, "join_review")
                        self.assertEqual(command.arguments, arguments)
                        self.assertEqual(command.target_group_id, 2101)
        for text in ("加群审核说明", "加群审核排行榜", "加群审核答案同意", "加群审核开关"):
            self.assertIsNone(parse(text))

    def test_help_role_and_category(self) -> None:
        self.assertEqual(HELP_CATEGORY_BY_WORD["加群审核"], "入群审核与欢迎")
        for role in ("admin", "group_owner", "super_admin", "owner"):
            self.assertIn("入群审核与欢迎", build_help_text(role, management_entry=False))
            self.assertIn("@Bot 加群审核：", build_help_text(
                role, management_entry=False, topic="入群审核与欢迎",
            ))
            self.assertIn("分组拉黑", build_help_text(
                role, management_entry=False, topic="加群审核",
            ))
        self.assertNotIn("加群审核", build_help_text(
            "member", management_entry=False, topic="入群审核与欢迎",
        ))

    def test_answer_extraction_does_not_match_the_question(self) -> None:
        self.assertEqual(extract_join_answer("问题：同意吗？\n答案： 不同意 "), "不同意")
        self.assertEqual(extract_join_answer("问题:同意吗？\r\n答案: 同意"), "同意")
        self.assertEqual(extract_join_answer("  同意  "), "同意")


class JoinReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary.name) / "review.sqlite3")
        await self.database.initialize()
        self.roles = {99: "admin", 300: "admin", 400: "owner", 500: "admin"}

        async def get_member(*, group_id, user_id, no_cache=False):
            return SimpleNamespace(user_id=user_id, role=self.roles.get(user_id, "member"))

        self.bot = SimpleNamespace(
            self_id="99",
            get_group_member_info=AsyncMock(side_effect=get_member),
            get_group_member_list=AsyncMock(return_value=[SimpleNamespace(user_id=400, role="owner")]),
            accept_group_request=AsyncMock(), reject_group_request=AsyncMock(),
            send_group_message=AsyncMock(),
        )
        self.patches = [
            patch(f"plugins.{module}.store", self.database)
            for module in ("manager_suite.join_requests", "manager_suite.management", "manager_suite.policy")
        ]
        self.patches.extend([
            patch.object(permissions, "effective_super_admin_ids", AsyncMock(return_value=frozenset({2001}))),
            patch("plugins.manager_suite.policy.target_group_ids", return_value={2101, 2102}),
        ])
        for item in self.patches:
            item.start()
        self.snapshot = policy_cache.snapshot
        self.initialized = policy_cache._initialized
        await policy_cache.refresh()

    async def asyncTearDown(self) -> None:
        policy_cache.snapshot = self.snapshot
        policy_cache._initialized = self.initialized
        confirmations.clear_all()
        for item in reversed(self.patches):
            item.stop()
        self.temporary.cleanup()

    def context(self, text: str, *, actor: int = 300, mentions: tuple[int, ...] = ()):
        return CommandContext(
            bot_id=99, chat_group_id=2101, actor_id=actor,
            actor_role="super_admin" if actor == 2001 else "admin",
            command=parse(text), target_group_id=2101,
            operation_id=new_operation_id(), mentions=mentions,
        )

    async def command(self, text: str, *, actor: int = 300, mentions: tuple[int, ...] = (), confirm: bool = True):
        context = self.context(text, actor=actor, mentions=mentions)
        result = await execute_command(self.bot, object(), context)
        if confirm:
            draft = confirmations.pop(99, 2101, actor)
            self.assertIsNotNone(draft)
            return await execute_confirmation(self.bot, object(), draft)
        return result

    async def configure(self, *, action: str = "ignore", target: int | None = None, group_id: int = 2101):
        await self.database.set_join_review_setting(
            group_id, enabled=True, answer_pattern="同意|已阅读",
            failure_action=action, notify_user_id=target, updated_by=2001,
        )

    def event(self, answer: str = "不同意", *, group_id: int = 2101, user_id: int = 800, filtered: bool = False):
        return SimpleNamespace(data=SimpleNamespace(
            group_id=group_id, initiator_id=user_id, comment=answer,
            notification_seq=1234, is_filtered=filtered,
        ))

    async def test_settings_require_confirmation_and_survive_reinitialization(self) -> None:
        self.assertFalse((await self.database.get_join_review_setting(2101))["enabled"])
        with self.assertRaises(InputError):
            await self.command("加群审核 开")
        preview = await self.command("加群审核答案 同意|已阅读", confirm=False)
        self.assertIn("答案正则：同意|已阅读", preview)
        self.assertEqual((await self.database.get_join_review_setting(2101))["answer_pattern"], "")
        draft = confirmations.pop(99, 2101, 300)
        await execute_confirmation(self.bot, object(), draft)
        await self.command("加群审核开")
        await self.database.initialize()
        row = await self.database.get_join_review_setting(2101)
        self.assertEqual((row["enabled"], row["answer_pattern"], row["failure_action"]), (1, "同意|已阅读", "ignore"))
        self.assertFalse((await self.database.get_join_review_setting(2102))["enabled"])
        with sqlite3.connect(self.database.path) as connection:
            self.assertIsNotNone(connection.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (MIGRATION_V24,)).fetchone())
        self.assertIn("加群审核：开", await execute_command(self.bot, object(), self.context("加群审核")))
        await self.command("加群审核关")
        self.assertFalse((await self.database.get_join_review_setting(2101))["enabled"])

    async def test_invalid_regexes_are_rejected(self) -> None:
        for pattern in ("[", "(a+)+", "(?=a)a", "x" * 10000):
            with self.subTest(pattern=pattern[:20]), self.assertRaises(InputError):
                await self.command(f"加群审核 答案 {pattern}")
        for arguments in ("开 1", "答案", "未通过 永久拒绝", "未通过 单群拉黑", "未通过 拒绝 500"):
            with self.subTest(arguments=arguments), self.assertRaises(InputError):
                await self.command(f"加群审核 {arguments}")

    async def test_notification_accepts_qq_or_one_mention_in_all_entries(self) -> None:
        for entry in ("group", "management", "private"):
            for separator in (" ", ""):
                for mentions in ((), (500,)):
                    text = f"加群审核{separator}未通过 提醒" + ("" if mentions else " 500")
                    command_text = text if entry == "group" else f"2101 {text}"
                    context = self.context(text, mentions=mentions)
                    context.command = parse(command_text, entry=entry)
                    await execute_command(self.bot, object(), context)
                    draft = confirmations.pop(99, 2101, 300)
                    await execute_confirmation(self.bot, object(), draft)
                    self.assertEqual((await self.database.get_join_review_setting(2101))["notify_user_id"], 500)
        for text, mentions in (
            ("未通过 提醒 500", (500,)), ("未通过 提醒", (500, 400)),
            ("未通过 提醒", (500, 500)), ("未通过 提醒 500,400", ()),
            ("未通过 提醒 800", ()), ("未通过 提醒 0", ()),
        ):
            with self.subTest(text=text, mentions=mentions), self.assertRaises(InputError):
                await self.command(f"加群审核 {text}", mentions=mentions)
        await self.command("加群审核 未通过 提醒 群主")
        self.assertIsNone((await self.database.get_join_review_setting(2101))["notify_user_id"])

    async def test_confirmation_rechecks_actor_bot_and_notification_roles(self) -> None:
        await self.command("加群审核 答案 同意")
        await self.command("加群审核 开", confirm=False)
        draft = confirmations.pop(99, 2101, 300)
        self.roles[300] = "member"
        with self.assertRaises(PermissionDenied):
            await execute_confirmation(self.bot, object(), draft)
        self.roles[300] = "admin"
        self.roles[99] = "member"
        with self.assertRaises(PermissionDenied):
            await execute_confirmation(self.bot, object(), draft)
        self.roles[99] = "admin"
        await execute_confirmation(self.bot, object(), draft)
        await self.command("加群审核 未通过 提醒 500", confirm=False)
        draft = confirmations.pop(99, 2101, 300)
        self.roles[500] = "member"
        with self.assertRaises(InputError):
            await execute_confirmation(self.bot, object(), draft)
        await self.command("加群审核 关")

    async def test_group_blacklist_requires_super_admin_and_rule_edits_keep_that_permission(self) -> None:
        await self.command("加群审核 答案 同意")
        with self.assertRaises(PermissionDenied):
            await self.command("加群审核 未通过 分组拉黑")
        await self.command("加群审核 未通过 分组拉黑", actor=2001, confirm=False)
        draft = confirmations.pop(99, 2101, 2001)
        with patch.object(permissions, "effective_super_admin_ids", AsyncMock(return_value=frozenset())):
            with self.assertRaises(PermissionDenied):
                await execute_confirmation(self.bot, object(), draft)
        await execute_confirmation(self.bot, object(), draft)
        for text in ("加群审核 开", "加群审核 答案 随意"):
            with self.assertRaises(PermissionDenied):
                await self.command(text)
        await self.command("加群审核 开", actor=2001)
        await self.command("加群审核 关")
        await self.command("加群审核 未通过 忽略")

    async def test_matching_answers_are_accepted_with_filtered_request_parameters(self) -> None:
        await self.configure(action="blacklist")
        for answer in ("同意", " 已阅读 ", "问题：你同意吗？\n答案：同意"):
            await handle_join_request(self.bot, self.event(answer, filtered=True))
        self.assertEqual(self.bot.accept_group_request.await_count, 3)
        self.bot.accept_group_request.assert_awaited_with(
            group_id=2101, notification_seq=1234, notification_type="join_request", is_filtered=True,
        )
        self.bot.reject_group_request.assert_not_awaited()
        self.assertEqual(await self.database.get_blacklist_ids(), set())

    async def test_fullmatch_is_case_sensitive_unless_pattern_opts_in(self) -> None:
        self.assertTrue(await qa.match_answer_regex("OK|yes", "OK"))
        self.assertFalse(await qa.match_answer_regex("OK|yes", "ok"))
        self.assertFalse(await qa.match_answer_regex("OK|yes", "not OK"))
        self.assertTrue(await qa.match_answer_regex("(?i)OK|yes", "ok"))
        await self.configure(action="reject")
        await handle_join_request(self.bot, self.event("问题：同意\n答案：不同意"))
        self.bot.accept_group_request.assert_not_awaited()
        self.bot.reject_group_request.assert_awaited_once()

    async def test_ignore_and_notify_keep_request_pending(self) -> None:
        await self.configure()
        await handle_join_request(self.bot, self.event())
        self.bot.accept_group_request.assert_not_awaited()
        self.bot.reject_group_request.assert_not_awaited()
        self.bot.send_group_message.assert_not_awaited()
        for target, expected in ((None, 400), (500, 500)):
            await self.configure(action="notify", target=target)
            await handle_join_request(self.bot, self.event())
            segments = self.bot.send_group_message.call_args.kwargs["message"]
            self.assertEqual(segments[0].data["user_id"], expected)
            self.assertIn("打开 QQ 群通知", segments[1].data["text"])
            self.assertIn("同意或拒绝", segments[1].data["text"])
        self.bot.reject_group_request.assert_not_awaited()
        self.assertEqual(len(await self.database.list_audit_logs(action="join_review")), 3)

    async def test_blacklist_is_scoped_and_precedes_answer_matching(self) -> None:
        project = await self.database.create_management_group("审核分组", 2001)
        await self.database.set_group_management_group(
            group_id=2101, management_group_id=project, actor_id=2001,
        )
        await self.configure(action="blacklist")
        await handle_join_request(self.bot, self.event())
        self.assertEqual(await self.database.get_blacklist_ids(project), {800})
        self.assertEqual(await self.database.get_blacklist_ids(), set())
        self.assertIn(800, policy_cache.snapshot.blacklist_for(2101))
        self.assertNotIn(800, policy_cache.snapshot.blacklist_for(2102))
        self.bot.reject_group_request.assert_awaited_once()
        event = self.event("同意")
        event.reject = AsyncMock()
        await handle_join_request(self.bot, event)
        event.reject.assert_awaited_once()
        self.bot.accept_group_request.assert_not_awaited()

    async def test_disabled_unmanaged_and_invited_requests_are_not_reviewed(self) -> None:
        await handle_join_request(self.bot, self.event("同意"))
        await self.configure()
        await handle_join_request(self.bot, self.event("同意", group_id=9999))
        invitation = SimpleNamespace(data=SimpleNamespace(group_id=2101, target_user_id=800))
        await handle_invited_request(self.bot, invitation)
        self.bot.accept_group_request.assert_not_awaited()
        self.bot.reject_group_request.assert_not_awaited()
        self.assertEqual(await self.database.list_audit_logs(action="join_review"), [])

    async def test_regex_failures_never_reject_or_blacklist(self) -> None:
        await self.configure(action="blacklist")
        for error in (PlatformFailure("worker failed"), asyncio.TimeoutError()):
            with patch("plugins.manager_suite.join_requests.match_answer_regex", AsyncMock(side_effect=error)), patch("plugins.manager_suite.join_requests.logger"):
                await handle_join_request(self.bot, self.event())
        with patch.object(qa, "_regex_pending", qa.REGEX_MAX_PENDING), self.assertRaises(PlatformFailure):
            await qa.match_answer_regex("a", "a")
        with patch.object(qa, "REGEX_MATCH_TIMEOUT_SECONDS", 0), self.assertRaises(PlatformFailure):
            await qa.match_answer_regex("a", "a")
        with self.assertRaises(PlatformFailure):
            await qa.match_answer_regex("a", "a" * (qa.REGEX_MAX_INPUT_LENGTH + 1))
        self.bot.reject_group_request.assert_not_awaited()
        self.assertEqual(await self.database.get_blacklist_ids(), set())
        audits = await self.database.list_audit_logs(action="join_review")
        self.assertTrue(all(row["outcome"] == "platform_failure" for row in audits))

    async def test_platform_failure_is_audited_and_protected_users_are_not_blacklisted(self) -> None:
        await self.configure()
        self.bot.accept_group_request.side_effect = RuntimeError("already handled")
        with patch("plugins.manager_suite.join_requests.logger"):
            await handle_join_request(self.bot, self.event("同意"))
        await self.configure(action="blacklist")
        for user_id in (99, 2000, 2001):
            with patch("plugins.manager_suite.join_requests.logger"):
                await handle_join_request(self.bot, self.event(user_id=user_id))
        self.assertEqual(await self.database.get_blacklist_ids(), set())
        self.bot.reject_group_request.assert_not_awaited()
        self.assertTrue(all(row["outcome"] == "platform_failure" for row in await self.database.list_audit_logs(action="join_review")))
