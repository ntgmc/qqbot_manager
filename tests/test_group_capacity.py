from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot

nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000,
             super_admin_user_ids={2001}, managed_group_ids={2101, 2102})
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import Database
from plugins.bot_core.interaction import (
    CommandContext, InputError, PermissionDenied, PlatformFailure, build_help_text, parse_flat_command,
)
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.permissions import PermissionService
from plugins.manager_suite import capacity, management


class GroupCapacityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "capacity.sqlite3")
        await self.database.initialize()
        self.project = await self.database.create_management_group("项目A", 2000)
        await self.database.set_primary_management_group(self.project)
        self.enterContext(patch.object(capacity, "store", self.database))
        self.enterContext(patch.object(management, "store", self.database))
        self.allowed = set(range(2101, 2111))
        self.enterContext(patch.object(plugin_settings, "allowed_group_ids", side_effect=lambda: self.allowed))
        for group_id in self.allowed - {2109}:
            await self.database.set_group_management_group(
                group_id=group_id, management_group_id=self.project, actor_id=2000,
            )
        await self.database.set_group_alias(group_id=2102, alias="接收群", actor_id=2000)
        self.groups = {
            group_id: SimpleNamespace(group_id=group_id, group_name=f"群{group_id}",
                                      member_count=count, max_member_count=maximum)
            for group_id, count, maximum in (
                (2101, 299, 500), (2102, 300, 1000), (2103, 599, 1000),
                (2104, 600, 1000), (2105, 900, 1000), (2106, 1000, 1000),
                (2107, 1100, 1000), (2108, 0, 700), (2109, 1, 2000), (2111, 1, 2000),
            )
        }
        self.bot = SimpleNamespace(
            self_id="99", get_group_list=AsyncMock(return_value=list(self.groups.values())),
            get_group_info=AsyncMock(side_effect=lambda **kwargs: self.groups[kwargs["group_id"]]),
        )

    async def test_distribution_boundaries_ranking_ties_and_scope(self) -> None:
        report = await capacity.query_group_capacity(self.bot)
        self.assertEqual(report.management_group_id, self.project)
        self.assertEqual(report.group_count, 8)
        self.assertEqual([(b.start, b.end, b.count) for b in report.distribution], [
            (0, 299, 2), (300, 599, 2), (600, 899, 1), (900, 1199, 3),
        ])
        self.assertEqual([g.group_id for g in report.recommendations], [2102, 2108, 2103])
        self.assertEqual(report.recommendations[0].alias, "接收群")
        self.assertEqual(report.total_members, 4798)
        self.assertEqual(report.total_free_slots, 2502)
        self.assertEqual(report.unjoined_group_ids, [2110])
        self.assertEqual(report.unavailable_group_ids, [])
        self.assertEqual({call.kwargs["group_id"] for call in self.bot.get_group_info.await_args_list},
                         set(range(2101, 2109)))
        self.bot.get_group_list.assert_awaited_once_with(no_cache=True)
        self.assertTrue(all(call.kwargs["no_cache"] for call in self.bot.get_group_info.await_args_list))
        saved = await self.database.latest_group_snapshots([2101, 2102])
        self.assertEqual(saved[2101]["member_count"], 299)
        text = capacity.format_group_capacity(report)
        self.assertIn("300–599 人：2 个群", text)
        self.assertIn("剩余 700 个空位", text)
        self.assertIn("接收群", text)
        self.assertNotIn("推荐基于", text)
        other = await capacity.query_group_capacity(self.bot, 1)
        self.assertEqual([g.group_id for g in other.recommendations], [2109])

    async def test_failure_uses_persisted_latest_valid_data_and_lists_missing_data(self) -> None:
        self.allowed = {2101, 2102, 2110}
        for at, members, maximum in ((1, 20, 500), (2, 40, 1000), (3, 999, 0), (2, 50, 1000)):
            await self.database.save_group_snapshot(
                group_id=2101, group_name="最近群名", member_count=members,
                max_member_count=maximum, snapshot_at=at,
            )
        reloaded = Database(self.database.path)
        await reloaded.initialize()
        self.bot.get_group_info.side_effect = RuntimeError("platform failure")
        with patch.object(capacity, "store", reloaded):
            report = await capacity.query_group_capacity(self.bot)
        self.assertEqual(report.group_count, 1)
        self.assertEqual(report.total_members, 50)
        self.assertEqual(report.total_free_slots, 950)
        self.assertEqual(report.recommendations[0].name, "最近群名")
        self.assertEqual(report.unavailable_group_ids, [2102])
        self.assertEqual(report.unjoined_group_ids, [2110])
        self.assertIn("未获取容量：2102", capacity.format_group_capacity(report))
        self.assertIn("未加入的预设群：2110", capacity.format_group_capacity(report))
        self.assertEqual(await self.database.latest_group_snapshots([]), {})

    async def test_full_empty_unknown_and_offline_states(self) -> None:
        self.allowed = {2106, 2107}
        report = await capacity.query_group_capacity(self.bot)
        self.assertEqual(report.total_free_slots, 0)
        self.assertEqual(report.recommendations, [])
        self.assertIn("暂无可接收群", capacity.format_group_capacity(report))
        empty = await self.database.create_management_group("空分组", 2000)
        report = await capacity.query_group_capacity(self.bot, empty)
        self.assertEqual(report.group_count, 0)
        self.assertEqual(report.distribution, [])
        self.allowed = {2101}
        self.groups[2101].max_member_count = 0
        report = await capacity.query_group_capacity(self.bot)
        self.assertEqual(report.unavailable_group_ids, [2101])
        with self.assertRaises(InputError):
            await capacity.query_group_capacity(self.bot, 9999)
        with self.assertRaisesRegex(PlatformFailure, "离线"):
            await capacity.query_group_capacity(None)
        self.bot.get_group_list.side_effect = RuntimeError("no group list")
        with self.assertRaisesRegex(PlatformFailure, "已加入"):
            await capacity.query_group_capacity(self.bot)

    async def test_command_default_spaced_compact_and_permissions(self) -> None:
        self.allowed = {2102}
        for text in ("群容量", "群容量 项目A", "群容量项目A"):
            parsed = parse_flat_command(text, chat_group_id=1000, management_group_id=1000,
                                        managed_group_ids=self.allowed)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.spec.minimum_role, "owner")
            ctx = CommandContext(bot_id=99, chat_group_id=1000, actor_id=2000,
                                 actor_role="owner", command=parsed, target_group_id=None, operation_id=text)
            result = await management.handle_group_capacity(self.bot, SimpleNamespace(), ctx)
            self.assertIn("群容量：项目A", result)
            ctx.actor_role = "super_admin"
            with self.assertRaises(PermissionDenied):
                await management.handle_group_capacity(self.bot, SimpleNamespace(), ctx)
        self.assertIsNone(parse_flat_command("查询群容量", chat_group_id=1000,
                                            management_group_id=1000, managed_group_ids=self.allowed))
        for text in ("群容量 不存在", "群容量 项目A 多余参数"):
            parsed = parse_flat_command(text, chat_group_id=1000, management_group_id=1000,
                                        managed_group_ids=self.allowed)
            ctx = CommandContext(bot_id=99, chat_group_id=1000, actor_id=2000,
                                 actor_role="owner", command=parsed, target_group_id=None, operation_id=text)
            with self.assertRaises(InputError):
                await management.handle_group_capacity(self.bot, SimpleNamespace(), ctx)

    async def test_primary_change_refreshes_real_permission_scope(self) -> None:
        service = PermissionService()
        with patch("plugins.bot_core.permissions.store", self.database), patch.object(management, "permissions", service):
            await service.initialize()
            self.assertTrue(service.is_primary_management_group_target(2101))
            self.assertFalse(service.is_primary_management_group_target(2109))
            parsed = parse_flat_command("管理分组主分组 默认", chat_group_id=1000,
                                        management_group_id=1000, managed_group_ids=self.allowed)
            ctx = CommandContext(bot_id=99, chat_group_id=1000, actor_id=2000,
                                 actor_role="owner", command=parsed, target_group_id=None, operation_id="PRIMARY")
            await management.handle_management_groups(self.bot, SimpleNamespace(), ctx)
            self.assertFalse(service.is_primary_management_group_target(2101))
            self.assertTrue(service.is_primary_management_group_target(2109))
            report = await capacity.query_group_capacity(self.bot)
            self.assertEqual(report.management_group_id, 1)
            self.assertEqual([g.group_id for g in report.recommendations], [2109])

    def test_help_is_owner_only_and_in_visible_query_category(self) -> None:
        for role in ("member", "admin", "group_owner", "super_admin"):
            self.assertNotIn("群容量", build_help_text(role, management_entry=True))
        owner = build_help_text("owner", management_entry=True)
        self.assertIn("群容量", owner)
        category = build_help_text("owner", management_entry=True, topic="群聊查询与分析")
        self.assertIn("群容量：", category)
        detail = build_help_text("owner", management_entry=True, topic="群容量")
        self.assertIn("每 300 人", detail)
        self.assertIn("最近数据", detail)
        self.assertIn("设置主分组限主人", build_help_text("super_admin", management_entry=True, topic="群组与权限"))
