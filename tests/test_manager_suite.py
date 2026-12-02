from __future__ import annotations

import asyncio
import base64
import gc
import io
import json
import re
import signal
import sqlite3
import tempfile
import time
import unittest
import warnings
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import httpx
import nonebot
from aiohttp import CookieJar, FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    GroupMessageEvent,
    MessageEvent,
)
from nonebot.adapters.milky.exception import NetworkError
from nonebot.adapters.milky.message import Message


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
    recall_max_messages=100,
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import (
    DEFAULT_MANAGEMENT_GROUP_ID,
    MIGRATION_V14,
    MIGRATION_V15,
    MIGRATION_V17,
    MIGRATION_V18,
    Database,
    plugin_config,
)
from plugins.manager_suite.detection import (
    BehaviorRiskTracker,
    assess_member_risk,
    detect_ad_risk,
)
from plugins.manager_suite import commands as manager_commands
from plugins.manager_suite import archive as manager_archive
from plugins.manager_suite import website_notifications
from plugins.bot_core.config import Config
from plugins.bot_core.interaction import (
    COMMAND_SPECS,
    HELP_CATEGORIES,
    HELP_CATEGORY_BY_WORD,
    HELP_ONLY_SPECS,
    HELP_PLUGIN_BY_WORD,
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
    _member_targets,
    _qq_target,
    _restart_nonebot_service,
    _run_plugin_update_step,
    confirmations,
    execute_command,
    execute_confirmation,
    handle_audit,
    handle_analysis,
    handle_auto_cleanup,
    handle_blacklist_add,
    handle_export,
    handle_global_forbidden_words,
    handle_global_welcome,
    handle_groups,
    handle_help,
    handle_join_verification,
    handle_kick,
    handle_management_groups,
    handle_mute,
    handle_recall,
    handle_recent_speech,
    handle_recent_speech_setting,
    handle_restart_plugin,
    handle_risk_settings,
    handle_runtime_config,
    handle_set_admin,
    handle_title_request,
    handle_title_request_settings,
    handle_unset_admin,
    handle_update_plugin,
    handle_web_admin,
    handle_welcome,
    handle_warn,
    handle_violations,
    handle_revoke_warning,
    notify_plugin_restart_completed,
)
from plugins.manager_suite.member_stats import (
    CleanupExecutionResult,
    GroupScanResult,
    execute_member_cleanup,
    format_cleanup_execution,
    format_cleanup_simulation,
    get_cleanup_candidates,
    get_inactive_members,
    run_automatic_cleanups,
    select_cleanup_batch,
)
from plugins.bot_core.notifications import send_admin_alert, send_owner_alert
from plugins.bot_core.markdown import render_markdown_to_pngs
from plugins.manager_suite.policy import (
    GroupRiskPolicy,
    GroupWelcomePolicy,
    ManagementGroupPolicy,
    PolicyCache,
    PolicySnapshot,
    behavior_risk_tracker,
    handle_forbidden_message,
    handle_invited_request,
    handle_join_request,
    handle_member_increase,
    normalize_forbidden_text,
    policy_cache,
)
from plugins.bot_core.permissions import (
    PermissionService,
    permissions,
    target_group_ids,
)
from plugins.bot_core.plugin_settings import (
    PLUGIN_DEFAULTS,
    PluginSettings,
    plugin_settings,
)
from plugins.bot_core.web_admin import (
    AdminSession,
    AccessTokens,
    SessionAccess,
    _command_catalog,
    _execute_manager_command,
    _execute_reminder_command,
    _joined_groups,
    _plugin_management_state,
    _session_access,
    _state,
    access_tokens,
    create_app,
    issue_access_url,
)
from plugins.operator_guess.models import SeasonIdentity
from plugins.bot_core.runtime_status import RuntimeStats, render_runtime_status
from plugins.bot_core.runtime_config import RuntimeSettings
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
from plugins.manager_suite.website_notifications import (
    WebsiteFeedError,
    WebsiteNotificationService,
    WebsiteStatus,
    WebsiteStatusError,
    format_website_notification,
    format_website_notification_markdown,
    matches_website_status_request,
)
from plugins.bot_core.utils import bot_command_handled
from plugins.versions import PLUGIN_VERSIONS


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
    risk_policy: GroupRiskPolicy | None = None,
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
        risk_settings={2101: risk_policy} if risk_policy is not None else {},
    )


def make_website_config(**values: object) -> Config:
    settings: dict[str, object] = {
        "management_group_id": 1_000,
        "owner_user_id": 2_000,
        "website_notifications_enabled": True,
        "website_events_url": "https://example.com/api/integrations/qqbot/events",
        "website_events_token": "x" * 32,
        "website_notification_group_ids": {2_101, 2_102},
    }
    settings.update(values)
    return Config.model_validate(settings)


def make_website_event(
    event_id: str = "announcement:1",
    *,
    event_type: str = "announcement.published",
    title: str = "服务升级公告",
    summary: str | None = "本次升级将改善稳定性。",
    version: str | None = None,
    published_at: int = 1_754_296_600,
) -> dict[str, object]:
    path = "announcements/1" if event_type == "announcement.published" else "changelog/v1"
    return {
        "id": event_id,
        "type": event_type,
        "title": title,
        "summary": summary,
        "url": f"https://example.com/{path}",
        "version": version,
        "published_at": published_at,
    }


def make_website_status(
    status: str = "available",
    *,
    queued: int = 0,
) -> WebsiteStatus:
    return WebsiteStatus.model_validate(
        {
            "generated_at": "2026-08-15T10:00:00Z",
            "status": status,
            "queue": None
            if status == "unavailable"
            else {
                "queued": queued,
                "running": 1,
                "queue_limit": 200,
                "worker_concurrency": 3,
                "worker_instances": 1,
            },
            "incidents": [],
        }
    )


class NotificationRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_alert_is_sent_by_private_message(self) -> None:
        bot = SimpleNamespace(
            send_private_message=AsyncMock(),
            send_group_message=AsyncMock(),
        )

        await send_owner_alert(bot, "网站通知事件流连续拉取失败")

        bot.send_private_message.assert_awaited_once_with(
            user_id=2_000,
            message="网站通知事件流连续拉取失败",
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

    async def test_admin_alert_can_skip_mentions(self) -> None:
        bot = SimpleNamespace(
            send_private_message=AsyncMock(),
            send_group_message=AsyncMock(),
        )

        await send_admin_alert(bot, "自动清理完成", mention_admins=False)

        message = bot.send_group_message.await_args.kwargs["message"]
        self.assertEqual(
            [(segment.type, segment.data) for segment in message],
            [("text", {"text": "自动清理完成"})],
        )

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
        store.mark_auto_cleanup_run.assert_not_awaited()

    async def test_automatic_cleanup_success_skips_mentions(self) -> None:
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
        result = GroupScanResult(
            group=SimpleNamespace(
                group_id=2_101,
                group_name="测试群",
                member_count=120,
            ),
            members=[],
            snapshot_at=1,
        )
        execution = CleanupExecutionResult(
            candidates=[SimpleNamespace(user_id=30)],
            selected=[SimpleNamespace(user_id=30)],
            removed_user_ids=[30],
            failures=[],
            skipped_by_minimum=0,
            skipped_reasons={},
        )
        admin_alert = AsyncMock()
        with (
            patch("plugins.manager_suite.member_stats.store", store),
            patch(
                "plugins.manager_suite.member_stats.scan_group",
                AsyncMock(return_value=result),
            ),
            patch(
                "plugins.manager_suite.member_stats.execute_member_cleanup",
                AsyncMock(return_value=execution),
            ),
            patch(
                "plugins.manager_suite.member_stats.send_admin_alert",
                admin_alert,
            ),
            patch(
                "plugins.manager_suite.member_stats.asyncio.sleep",
                AsyncMock(),
            ),
        ):
            await run_automatic_cleanups(SimpleNamespace(self_id="99"))

        admin_alert.assert_awaited_once()
        self.assertFalse(admin_alert.await_args.kwargs["mention_admins"])
        store.mark_auto_cleanup_run.assert_awaited_once()
        message = admin_alert.await_args.args[1]
        self.assertIn("测试群（2101）：成功 1", message)
        for redundant in ("失败 0", "当前符合条件/实际尝试", "操作编号"):
            self.assertNotIn(redundant, message)

    async def test_automatic_cleanup_merges_groups_with_matching_conditions(self) -> None:
        for levels in ((10, 10, 10), (10, 5, 10)):
            with self.subTest(levels=levels):
                group_ids = (2101, 2102, 2103)
                store = SimpleNamespace(
                    list_auto_cleanup_settings=AsyncMock(return_value=[
                        {"group_id": group_id, "cleanup_inactive_days": 60, "cleanup_max_level": level}
                        for group_id, level in zip(group_ids, levels)
                    ]),
                    should_run_auto_cleanup=AsyncMock(return_value=True),
                    record_audit=AsyncMock(), mark_auto_cleanup_run=AsyncMock(),
                )
                results = [
                    GroupScanResult(SimpleNamespace(group_id=group_id, group_name=f"测试群{group_id}"), [], 1)
                    for group_id in group_ids
                ]
                member = SimpleNamespace(user_id=30)
                execution = CleanupExecutionResult([member], [member], [30], [], 0, {})
                with (
                    patch("plugins.manager_suite.member_stats.store", store),
                    patch("plugins.manager_suite.member_stats.target_group_ids", return_value=set(group_ids)),
                    patch("plugins.manager_suite.member_stats.scan_group", AsyncMock(side_effect=results)),
                    patch("plugins.manager_suite.member_stats.execute_member_cleanup", AsyncMock(return_value=execution)),
                    patch("plugins.manager_suite.member_stats.send_admin_alert", AsyncMock()) as alert,
                    patch("plugins.manager_suite.member_stats.send_owner_alert", AsyncMock()) as owner,
                    patch("plugins.manager_suite.member_stats.asyncio.sleep", AsyncMock()),
                ):
                    await run_automatic_cleanups(SimpleNamespace(self_id="99"))
                alert.assert_awaited_once()
                owner.assert_not_awaited()
                message = alert.await_args.args[1]
                self.assertEqual(message.count("自动清理完成"), 1)
                self.assertEqual(message.count("条件："), len(set(levels)))
                for group_id in group_ids:
                    self.assertIn(f"测试群{group_id}（{group_id}）：成功 1", message)
                for level in set(levels):
                    self.assertEqual(message.count(f"条件：未发言 60 天且等级 ≤ {level}\n"), 1)
                self.assertEqual(store.record_audit.await_count, 3)
                self.assertEqual(store.mark_auto_cleanup_run.await_count, 3)

    async def test_automatic_cleanup_merges_errors_and_keeps_success_routing(self) -> None:
        group_ids = (2101, 2102, 2103, 2104)
        store = SimpleNamespace(
            list_auto_cleanup_settings=AsyncMock(return_value=[
                {"group_id": group_id, "cleanup_inactive_days": 60, "cleanup_max_level": 10}
                for group_id in group_ids
            ]),
            should_run_auto_cleanup=AsyncMock(return_value=True),
            record_audit=AsyncMock(), mark_auto_cleanup_run=AsyncMock(),
        )
        member = SimpleNamespace(user_id=30)
        results = [
            GroupScanResult(SimpleNamespace(group_id=group_id, group_name=f"测试群{group_id}"), [], 1)
            if group_id != 2103 else RuntimeError("scan failed")
            for group_id in group_ids
        ]
        executions = [
            CleanupExecutionResult([member], [member], [30], [], 0, {}),
            CleanupExecutionResult([member], [member], [], [(30, "NetworkError")], 0, {}),
            CleanupExecutionResult([], [], [], [], 0, {}),
        ]
        with (
            patch("plugins.manager_suite.member_stats.store", store),
            patch("plugins.manager_suite.member_stats.target_group_ids", return_value=set(group_ids)),
            patch("plugins.manager_suite.member_stats.scan_group", AsyncMock(side_effect=results)),
            patch("plugins.manager_suite.member_stats.execute_member_cleanup", AsyncMock(side_effect=executions)),
            patch("plugins.manager_suite.member_stats.send_admin_alert", AsyncMock()) as admin,
            patch("plugins.manager_suite.member_stats.send_owner_alert", AsyncMock()) as owner,
            patch("plugins.manager_suite.member_stats.asyncio.sleep", AsyncMock()),
            patch("plugins.manager_suite.member_stats.logger.exception"),
        ):
            await run_automatic_cleanups(SimpleNamespace(self_id="99"))
        admin.assert_awaited_once()
        owner.assert_awaited_once()
        self.assertIn("测试群2101（2101）：成功 1", admin.await_args.args[1])
        message = owner.await_args.args[1]
        self.assertEqual(message.count("条件："), 1)
        self.assertIn("测试群2102（2102）：成功 0，失败 1", message)
        self.assertIn("失败 QQ：30", message)
        self.assertIn("群 2103：清理失败（RuntimeError）", message)
        self.assertEqual(message.count("操作编号："), 2)
        self.assertNotIn("2104", admin.await_args.args[1] + message)
        self.assertEqual(store.record_audit.await_count, 4)
        self.assertEqual(
            [entry.kwargs["group_id"] for entry in store.mark_auto_cleanup_run.await_args_list],
            [2101, 2104],
        )


class WebAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.frontend = Path(directory.name)
        database = Database(self.frontend / "web.sqlite3")
        await database.initialize()
        self.enterContext(patch("plugins.bot_core.web_admin.store", database))
        (self.frontend / "assets").mkdir()
        (self.frontend / "assets" / "admin.js").write_text("export {};", encoding="utf-8")
        (self.frontend / "assets" / "admin.css").write_text("body { margin: 0; }", encoding="utf-8")
        (self.frontend / "index.html").write_text(
            '<html><head><script type="module" src="/assets/admin.js"></script>'
            '<link rel="stylesheet" href="/assets/admin.css"></head><body>'
            '<div id="root"></div><a href="/docs">使用文档</a>'
            '<!-- PUBLIC_FILING_LINKS --></body></html>',
            encoding="utf-8",
        )
        self.enterContext(patch("plugins.bot_core.web_admin.FRONTEND_DIST_PATH", self.frontend))

    def test_latest_link_is_one_time_and_sessions_expire(self) -> None:
        tokens = AccessTokens(link_ttl=10, session_ttl=20)
        old = tokens.issue(11, 101, now=100)
        other_actor = tokens.issue(22, 202, now=100)
        latest = tokens.issue(33, 101, management_entry=True, now=101)

        self.assertIsNone(tokens.exchange(old, now=102))
        other_exchanged = tokens.exchange(other_actor, now=102)
        assert other_exchanged is not None
        self.assertEqual(other_exchanged[1].actor_id, 202)
        exchanged = tokens.exchange(latest, now=102)
        assert exchanged is not None
        session_id, session = exchanged
        self.assertEqual(session.bot_id, 33)
        self.assertEqual(session.actor_id, 101)
        self.assertTrue(session.management_entry)
        self.assertIsNone(tokens.exchange(latest, now=103))
        self.assertEqual(tokens.get(session_id, now=121), session)
        self.assertIsNone(tokens.get(session_id, now=122))

        expired = tokens.issue(44, 101, now=200)
        self.assertIsNone(tokens.exchange(expired, now=210))

    def test_access_url_uses_fragment(self) -> None:
        with (
            patch.object(
                plugin_config,
                "web_admin_public_url",
                "https://admin.example.com",
            ),
            patch.object(access_tokens, "issue", return_value="one-time-token"),
            patch(
                "plugins.bot_core.web_admin.secrets.token_urlsafe",
                return_value="page-nonce",
            ),
        ):
            self.assertEqual(
                issue_access_url(99, 2_000, management_entry=True),
                "https://admin.example.com/?login=page-nonce#token=one-time-token",
            )
            access_tokens.issue.assert_called_once_with(
                99,
                2_000,
                management_entry=True,
            )

    async def test_missing_frontend_build_returns_service_unavailable(self) -> None:
        with patch("plugins.bot_core.web_admin.FRONTEND_DIST_PATH", self.frontend / "missing"):
            async with TestClient(TestServer(create_app())) as client:
                response = await client.get("/")
                self.assertEqual(response.status, 503)

    async def test_frontend_assets_do_not_expose_source_or_parent_paths(self) -> None:
        (self.frontend / "assets" / "outside.js").symlink_to(self.frontend / "index.html")
        async with TestClient(TestServer(create_app())) as client:
            for filename, content_type in (("admin.js", "text/javascript"), ("admin.css", "text/css")):
                response = await client.get(f"/assets/{filename}")
                self.assertEqual(response.status, 200)
                self.assertEqual(response.content_type, content_type)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            for path in ("/src/main.tsx", "/package.json", "/assets/missing.js", "/assets/outside.js", "/assets/%2e%2e%2findex.html"):
                response = await client.get(path)
                self.assertEqual(response.status, 404, path)

    def test_command_catalog_uses_current_role(self) -> None:
        catalog = _command_catalog(
            SessionAccess(
                bot=None,
                actor_role="admin",
                group_roles={2_101: "admin"},
            )
        )
        manager_words = {
            item["word"] for item in catalog["manager_suite"]
        }

        self.assertIn("禁言", manager_words)
        self.assertNotIn("设管", manager_words)
        self.assertNotIn("超管", manager_words)
        self.assertNotIn("配置", manager_words)
        self.assertNotIn("arknights_reminders", catalog)
        self.assertIn("operator_guess", catalog)

        super_admin_catalog = _command_catalog(
            SessionAccess(
                bot=None,
                actor_role="super_admin",
                group_roles={},
            )
        )
        blacklist_item = next(
            item
            for item in super_admin_catalog["manager_suite"]
            if item["word"] == "拉黑"
        )
        self.assertTrue(blacklist_item["direct_management_entry"])

        owner_catalog = _command_catalog(
            SessionAccess(
                bot=None,
                actor_role="admin",
                group_roles={2_101: "group_owner"},
            )
        )
        self.assertIn(
            "风控强度",
            {item["word"] for item in owner_catalog["manager_suite"]},
        )

    async def test_joined_group_timeout_does_not_block_admin(self) -> None:
        async def wait_forever(**_: object) -> list[object]:
            await asyncio.Event().wait()
            return []

        bot = SimpleNamespace(get_group_list=AsyncMock(side_effect=wait_forever))
        with patch(
            "plugins.bot_core.web_admin.BOT_API_TIMEOUT_SECONDS",
            0.01,
        ):
            groups = await _joined_groups(bot)

        self.assertEqual(groups, [])
        bot.get_group_list.assert_awaited_once_with(no_cache=False)

    async def test_session_access_keeps_only_authorized_groups(self) -> None:
        bot = SimpleNamespace(self_id="99")

        async def group_role(
            _: object,
            __: int,
            group_id: int,
            **___: object,
        ) -> str:
            return "admin" if group_id == 2_101 else "member"

        with (
            patch(
                "plugins.bot_core.web_admin._bot_for_session",
                return_value=bot,
            ),
            patch.object(
                permissions,
                "effective_super_admin_ids",
                AsyncMock(return_value=frozenset()),
            ),
            patch.object(
                permissions,
                "role_for_group",
                AsyncMock(side_effect=group_role),
            ) as roles,
            patch.object(
                plugin_settings,
                "allowed_group_ids",
                return_value={2_101, 2_102},
            ),
        ):
            access = await _session_access(
                AdminSession(bot_id=99, actor_id=2_100, expires_at=100)
            )

        self.assertEqual(roles.await_count, 2)
        self.assertTrue(all(item.kwargs["no_cache"] is False for item in roles.await_args_list))
        self.assertEqual(access.actor_role, "admin")
        self.assertEqual(access.group_roles, {2_101: "admin"})

    async def test_state_reports_plugin_application_status(self) -> None:
        fake_store = SimpleNamespace(
            list_management_group_assignments=AsyncMock(return_value={}),
            list_group_aliases=AsyncMock(return_value=[]),
            list_group_chat_settings=AsyncMock(
                return_value=[{"group_id": 2_101, "enabled": 1}]
            ),
            list_management_groups=AsyncMock(
                return_value=[
                    {
                        "id": 1,
                        "name": "默认分组",
                        "is_primary": 1,
                        "assigned_count": 1,
                    }
                ]
            ),
        )
        loaded = SimpleNamespace(
            name="manager_suite",
            metadata=SimpleNamespace(description="管理插件"),
        )
        with (
            patch("plugins.bot_core.web_admin.store", fake_store),
            patch(
                "plugins.bot_core.web_admin._joined_groups",
                AsyncMock(
                    return_value=[
                        {
                            "id": 2_101,
                            "name": "测试群",
                            "member_count": 20,
                            "max_member_count": 200,
                        }
                    ]
                ),
            ),
            patch(
                "plugins.bot_core.web_admin.get_loaded_plugins",
                return_value=[loaded, SimpleNamespace(
                    name="bot_core",
                    metadata=SimpleNamespace(description="公共核心"),
                )],
            ),
            patch.object(
                plugin_settings,
                "group_ids",
                side_effect=lambda plugin: {2_101}
                if plugin == "manager_suite"
                else set(),
            ),
            patch.object(
                plugin_settings,
                "is_enabled",
                side_effect=lambda plugin, group_id: (
                    plugin == "manager_suite" and group_id == 2_101
                ),
            ),
            patch(
                "plugins.bot_core.web_admin.runtime_settings.describe",
                AsyncMock(return_value="config"),
            ),
        ):
            state = await _state(
                AdminSession(bot_id=99, actor_id=2_000, expires_at=100)
            )
            admin_state = await _state(
                AdminSession(bot_id=99, actor_id=2_100, expires_at=100),
                SessionAccess(
                    bot=None,
                    actor_role="admin",
                    group_roles={2_101: "admin"},
                ),
            )

        manager = next(
            plugin for plugin in state["plugins"] if plugin["name"] == "manager_suite"
        )
        self.assertTrue(manager["loaded"])
        self.assertTrue(manager["configurable"])
        core = next(plugin for plugin in state["plugins"] if plugin["name"] == "bot_core")
        self.assertTrue(core["loaded"])
        self.assertEqual(core["version"], PLUGIN_VERSIONS["bot_core"])
        self.assertFalse(core["configurable"])
        self.assertNotIn("bot_core", state["groups"][0]["plugins"])
        self.assertEqual(manager["enabled_group_ids"], [2_101])
        self.assertEqual(manager["enabled_group_count"], 1)
        self.assertEqual(state["management_groups"][0]["assigned_count"], 1)
        self.assertEqual(admin_state["plugins"], [])
        self.assertEqual(admin_state["groups"][0]["plugins"], {})
        self.assertEqual(admin_state["management_groups"], [])
        self.assertEqual(admin_state["runtime_config"], "")
        self.assertFalse(admin_state["capabilities"]["plugin_overview"])

    async def test_full_control_reuses_manager_parser_and_handler(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "control.sqlite3")
            await database.initialize()
            with (
                patch("plugins.bot_core.web_admin.store", database),
                patch("plugins.manager_suite.management.store", database),
                patch.object(
                    permissions,
                    "alias_map",
                    AsyncMock(return_value={}),
                ),
                patch.object(
                    plugin_settings,
                    "allowed_group_ids",
                    return_value={2_101},
                ),
            ):
                _, confirmation_required = await _execute_manager_command(
                    SimpleNamespace(self_id="99"),
                    "审计 1",
                    AdminSession(bot_id=99, actor_id=2_000, expires_at=100),
                )
                _, preview_requires_confirmation = (
                    await _execute_manager_command(
                        SimpleNamespace(self_id="99"),
                        "超管 加 300",
                        AdminSession(bot_id=99, actor_id=2_000, expires_at=100),
                    )
                )

            self.assertFalse(confirmation_required)
            self.assertTrue(preview_requires_confirmation)
            self.assertEqual(await database.list_super_admins(), [])
            self.assertEqual(
                (
                    await database.list_audit_logs(
                        action="super_admin_add",
                        limit=1,
                    )
                )[0]["outcome"],
                "awaiting_confirmation",
            )
            confirmations.clear(99, -int(plugin_config.owner_user_id), int(plugin_config.owner_user_id))

    async def test_plugin_snapshot_includes_full_reminder_and_guess_state(self) -> None:
        guess_database = SimpleNamespace(
            list_operator_aliases=AsyncMock(return_value=[]),
            list_group_settings=AsyncMock(
                return_value=[
                    {
                        "group_id": 2_101,
                        "member_start_enabled": True,
                        "last_member_start_at": 123,
                    },
                    {
                        "group_id": 2_102,
                        "member_start_enabled": False,
                        "last_member_start_at": None,
                    },
                ]
            ),
        )
        guess = SimpleNamespace(
            database=guess_database,
            season_identity=lambda: SeasonIdentity("2026-08", "测试赛季", 1),
            status_text=lambda group_id: f"群 {group_id} 空闲",
        )
        reminder_database = SimpleNamespace(
            list_admin_events=AsyncMock(return_value=[]),
            list_candidates=AsyncMock(return_value=[]),
            list_subscriptions=AsyncMock(
                return_value=[
                    {
                        "group_id": 2_101,
                        "user_id": 10,
                        "category": "活动商店",
                        "lead_times": (86_400,),
                        "updated_at": 123,
                    }
                ]
            ),
        )
        reminder = SimpleNamespace(
            database=reminder_database,
            status=lambda: {"refresh_running": False},
        )
        with (
            patch(
                "plugins.operator_guess.runtime.get_service",
                return_value=guess,
            ),
            patch(
                "plugins.arknights_reminders.runtime.get_service",
                return_value=reminder,
            ),
            patch(
                "plugins.prts_difficulty.runtime.get_service",
                return_value=None,
            ),
            patch.object(
                plugin_settings,
                "group_ids",
                side_effect=lambda plugin: {2_101}
                if plugin == "operator_guess"
                else set(),
            ),
        ):
            state = await _plugin_management_state()

        self.assertEqual(
            state["operator_guess"]["group_settings"],
            [
                {
                    "group_id": 2_101,
                    "member_start_enabled": True,
                    "last_member_start_at": 123,
                },
                {
                    "group_id": 2_102,
                    "member_start_enabled": False,
                    "last_member_start_at": None,
                },
            ],
        )
        self.assertEqual(
            state["arknights_reminders"]["subscriptions"][0]["user_id"],
            10,
        )
        reminder_database.list_admin_events.assert_awaited_once_with()

    async def test_reminder_control_manages_user_subscriptions(self) -> None:
        service = SimpleNamespace(
            subscribe_category=AsyncMock(),
            unsubscribe_category=AsyncMock(return_value=True),
            database=SimpleNamespace(record_admin_audit=AsyncMock()),
        )
        bot = SimpleNamespace(self_id="99")
        with (
            patch(
                "plugins.arknights_reminders.runtime.get_service",
                return_value=service,
            ),
            patch(
                "plugins.arknights_reminders.commands._handle_admin_command",
                AsyncMock(return_value="提醒管理命令未识别。"),
            ) as admin_handler,
            patch.object(plugin_settings, "is_enabled", return_value=True),
        ):
            await _execute_reminder_command(
                bot,
                "提醒管理 用户订阅 2101 10 活动商店 1天",
                AdminSession(bot_id=99, actor_id=2_000, expires_at=100),
            )
            await _execute_reminder_command(
                bot,
                "提醒管理用户订阅 2101 11 活动关卡 3小时",
                AdminSession(bot_id=99, actor_id=2_000, expires_at=100),
            )
            await _execute_reminder_command(
                bot,
                "提醒管理取消用户订阅 2101 10 活动商店",
                AdminSession(bot_id=99, actor_id=2_000, expires_at=100),
            )
            await _execute_reminder_command(
                bot,
                "提醒管理用户订阅排行榜",
                AdminSession(bot_id=99, actor_id=2_000, expires_at=100),
            )

        self.assertEqual(
            [call.args for call in service.subscribe_category.await_args_list],
            [
                (2_101, 10, "活动商店", (86_400,)),
                (2_101, 11, "活动关卡", (10_800,)),
            ],
        )
        service.unsubscribe_category.assert_awaited_once_with(
            2_101, 10, "活动商店"
        )
        self.assertEqual(service.database.record_admin_audit.await_count, 3)
        admin_handler.assert_awaited_once()

    async def test_group_command_sends_access_link_privately(self) -> None:
        bot = SimpleNamespace(send_private_message=AsyncMock())
        public_context = SimpleNamespace(
            parameters={},
            bot_id=99,
            actor_id=2_101,
            actor_role="admin",
            command=SimpleNamespace(is_management_entry=False),
        )
        with patch(
            "plugins.bot_core.web_admin.issue_access_url",
            return_value="https://admin.example.com/#token=secret",
        ) as issue:
            result = await handle_web_admin(bot, None, public_context)
        issue.assert_called_once_with(99, 2_101, management_entry=False)
        bot.send_private_message.assert_awaited_once()
        self.assertIn(
            "#token=secret",
            bot.send_private_message.await_args.kwargs["message"],
        )

        private_context = SimpleNamespace(
            parameters={"private_chat": True},
            bot_id=99,
            actor_id=2_000,
            actor_role="owner",
            command=SimpleNamespace(is_management_entry=False),
        )
        with patch(
            "plugins.bot_core.web_admin.issue_access_url",
            return_value="https://admin.example.com/#token=secret",
        ):
            result = await handle_web_admin(None, None, private_context)
        self.assertIn("https://admin.example.com/#token=secret", result)

    async def test_http_exchange_creates_authenticated_session(self) -> None:
        tokens = AccessTokens(link_ttl=10, session_ttl=20)
        client = TestClient(
            TestServer(create_app()),
            cookie_jar=CookieJar(unsafe=True),
        )
        await client.start_server()
        origin = str(client.make_url("")).rstrip("/")
        try:
            with (
                patch(
                    "plugins.bot_core.web_admin.access_tokens",
                    tokens,
                ),
                patch.object(plugin_config, "web_admin_public_url", origin),
                patch(
                    "plugins.bot_core.web_admin._state",
                    AsyncMock(return_value={"authenticated": True}),
                ),
            ):
                unauthorized = await client.get("/api/state")
                self.assertEqual(unauthorized.status, 401)

                page = await client.get("/?login=page-nonce")
                self.assertEqual(page.status, 200)
                self.assertIn(
                    'type="module" src="/assets/admin.js"',
                    await page.text(),
                )
                self.assertIn(
                    "script-src 'self';",
                    page.headers["Content-Security-Policy"],
                )
                self.assertIn(
                    "style-src 'self' 'unsafe-inline'",
                    page.headers["Content-Security-Policy"],
                )
                script = await client.get("/admin.js")
                self.assertEqual(script.status, 404)
                styles = await client.get("/tokens.css")
                self.assertEqual(styles.status, 200)
                self.assertEqual(styles.content_type, "text/css")
                self.assertIn(
                    "Hallmark · macrostructure: Long Document",
                    await styles.text(),
                )
                filing_icon = await client.get("/gongan.png")
                self.assertEqual(filing_icon.status, 200)
                self.assertEqual(filing_icon.content_type, "image/png")
                self.assertTrue(
                    (await filing_icon.read()).startswith(b"\x89PNG\r\n\x1a\n")
                )

                token = tokens.issue(99, 2_000)
                login = await client.post(
                    "/api/session",
                    json={"token": token},
                    headers={"Origin": origin},
                )
                self.assertEqual(login.status, 200)
                self.assertIn("HttpOnly", login.headers["Set-Cookie"])

                state = await client.get("/api/state")
                self.assertEqual(state.status, 200)
                self.assertEqual(
                    await state.json(),
                    {
                        "authenticated": True,
                        "permission_preview_role": None,
                        "permission_preview_group_id": None,
                    },
                )

                replay = await client.post(
                    "/api/session",
                    json={"token": token},
                    headers={"Origin": origin},
                )
                self.assertEqual(replay.status, 401)

                logout = await client.post(
                    "/api/logout",
                    json={},
                    headers={"Origin": origin},
                )
                self.assertEqual(logout.status, 200)
                expired = await client.get("/api/state")
                self.assertEqual(expired.status, 401)
        finally:
            await client.close()

    async def test_http_owner_permission_preview_is_read_only(self) -> None:
        tokens = AccessTokens(link_ttl=10, session_ttl=20)
        client = TestClient(
            TestServer(create_app()),
            cookie_jar=CookieJar(unsafe=True),
        )
        await client.start_server()
        origin = str(client.make_url("")).rstrip("/")

        async def session_access(session: AdminSession) -> SessionAccess:
            return SessionAccess(
                bot=None,
                actor_role="owner" if session.actor_id == 2_000 else "admin",
                group_roles={} if session.actor_id == 2_000 else {2_101: "admin"},
            )

        async def state(
            session: AdminSession,
            access: SessionAccess,
        ) -> dict[str, object]:
            return {
                "actor_role": access.actor_role,
                "group_roles": access.group_roles,
                "capabilities": {
                    "permission_preview": session.actor_id == 2_000,
                },
            }

        try:
            with (
                patch(
                    "plugins.bot_core.web_admin.access_tokens",
                    tokens,
                ),
                patch.object(plugin_config, "web_admin_public_url", origin),
                patch(
                    "plugins.bot_core.web_admin._session_access",
                    AsyncMock(side_effect=session_access),
                ),
                patch(
                    "plugins.bot_core.web_admin._state",
                    AsyncMock(side_effect=state),
                ),
                patch.object(
                    plugin_settings,
                    "allowed_group_ids",
                    return_value={2_101, 2_102},
                ),
            ):
                owner_token = tokens.issue(99, 2_000)
                owner_login = await client.post(
                    "/api/session",
                    json={"token": owner_token},
                    headers={"Origin": origin},
                )
                self.assertEqual(owner_login.status, 200)

                for preview_role in ("admin", "group_owner", "super_admin"):
                    with self.subTest(preview_role=preview_role):
                        query = f"preview_role={preview_role}"
                        if preview_role != "super_admin":
                            query += "&preview_group_id=2101"
                        preview = await client.get(
                            f"/api/state?{query}"
                        )
                        self.assertEqual(preview.status, 200)
                        preview_body = await preview.json()
                        self.assertEqual(
                            preview_body["actor_role"],
                            preview_role,
                        )
                        self.assertEqual(
                            preview_body["group_roles"],
                            {}
                            if preview_role == "super_admin"
                            else {"2101": preview_role},
                        )
                        self.assertEqual(
                            preview_body["permission_preview_role"],
                            preview_role,
                        )
                        self.assertEqual(
                            preview_body["permission_preview_group_id"],
                            None
                            if preview_role == "super_admin"
                            else 2_101,
                        )

                missing_group = await client.get(
                    "/api/state?preview_role=admin"
                )
                self.assertEqual(missing_group.status, 400)

                invalid = await client.get("/api/state?preview_role=owner")
                self.assertEqual(invalid.status, 400)

                denied_write = await client.post(
                    "/api/groups?preview_role=admin&preview_group_id=2101",
                    json={"group_id": 2_101, "enabled": False},
                    headers={"Origin": origin},
                )
                self.assertEqual(denied_write.status, 403)

                admin_token = tokens.issue(99, 2_100)
                admin_login = await client.post(
                    "/api/session",
                    json={"token": admin_token},
                    headers={"Origin": origin},
                )
                self.assertEqual(admin_login.status, 200)
                denied_preview = await client.get(
                    "/api/state?preview_role=super_admin"
                )
                self.assertEqual(denied_preview.status, 403)
        finally:
            await client.close()

    async def test_http_qa_crud_and_permission(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "web-admin.sqlite3")
            await database.initialize()
            tokens = AccessTokens(link_ttl=10, session_ttl=20)
            client = TestClient(
                TestServer(create_app()),
                cookie_jar=CookieJar(unsafe=True),
            )
            await client.start_server()
            origin = str(client.make_url("")).rstrip("/")
            try:
                with (
                    patch(
                        "plugins.bot_core.web_admin.access_tokens",
                        tokens,
                    ),
                    patch("plugins.bot_core.web_admin.store", database),
                    patch.object(plugin_config, "web_admin_public_url", origin),
                    patch.object(
                        plugin_config,
                        "qa_image_directory",
                        Path(directory) / "qa-images",
                    ),
                    patch.object(
                        plugin_settings,
                        "allowed_group_ids",
                        return_value={2_101},
                    ),
                ):
                    token = tokens.issue(99, 2_000)
                    login = await client.post(
                        "/api/session",
                        json={"token": token},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(login.status, 200)

                    created = await client.post(
                        "/api/qa",
                        json={
                            "scope_type": "group",
                            "scope_id": 2_101,
                            "match_mode": "exact",
                            "question": "问题",
                            "answer_text": "答案",
                        },
                        headers={"Origin": origin},
                    )
                    self.assertEqual(created.status, 200)
                    entry_id = int((await created.json())["id"])

                    listed = await client.get(
                        "/api/qa?scope_type=group&scope_id=2101"
                    )
                    self.assertEqual(listed.status, 200)
                    listed_body = await listed.json()
                    self.assertEqual(listed_body["entries"][0]["question"], "问题")
                    self.assertEqual(listed_body["setting"]["access_mode"], "all")

                    image_buffer = io.BytesIO()
                    Image.effect_noise((256, 256), 100).save(
                        image_buffer,
                        format="PNG",
                    )
                    image_bytes = image_buffer.getvalue()
                    self.assertGreater(len(image_bytes), 16 * 1024)
                    rich_payload = FormData()
                    for name, value in (
                        ("scope_type", "group"),
                        ("scope_id", "2101"),
                        ("match_mode", "exact"),
                        ("question", "图文问题"),
                        (
                            "answer_content",
                            json.dumps(
                                [
                                    {"type": "text", "text": "前半"},
                                    {"type": "image", "upload_index": 0},
                                    {"type": "text", "text": "后半"},
                                ],
                                ensure_ascii=False,
                            ),
                        ),
                    ):
                        rich_payload.add_field(name, value)
                    rich_payload.add_field(
                        "image_0",
                        image_bytes,
                        filename="answer.png",
                        content_type="image/png",
                    )
                    rich_created = await client.post(
                        "/api/qa",
                        data=rich_payload,
                        headers={"Origin": origin},
                    )
                    self.assertEqual(rich_created.status, 200)
                    rich_entry_id = int((await rich_created.json())["id"])

                    rich_listed = await client.get(
                        "/api/qa?scope_type=group&scope_id=2101"
                    )
                    rich_entry = next(
                        entry
                        for entry in (await rich_listed.json())["entries"]
                        if entry["id"] == rich_entry_id
                    )
                    self.assertEqual(
                        [block["type"] for block in rich_entry["answer_content"]],
                        ["text", "image", "text"],
                    )
                    image_filename = rich_entry["answer_content"][1]["filename"]
                    image_response = await client.get(
                        f"/api/qa/{rich_entry_id}/images/{image_filename}"
                    )
                    self.assertEqual(image_response.status, 200)
                    self.assertEqual(await image_response.read(), image_bytes)

                    reordered_payload = FormData(default_to_multipart=True)
                    for name, value in (
                        ("scope_type", "group"),
                        ("scope_id", "2101"),
                        ("match_mode", "exact"),
                        ("question", "图文问题"),
                        (
                            "answer_content",
                            json.dumps(
                                [
                                    {"type": "text", "text": "后半"},
                                    {"type": "image", "filename": image_filename},
                                    {"type": "text", "text": "前半"},
                                ],
                                ensure_ascii=False,
                            ),
                        ),
                    ):
                        reordered_payload.add_field(name, value)
                    reordered = await client.put(
                        f"/api/qa/{rich_entry_id}",
                        data=reordered_payload,
                        headers={"Origin": origin},
                    )
                    self.assertEqual(reordered.status, 200)
                    reordered_row = await database.get_qa_entry(rich_entry_id)
                    assert reordered_row is not None
                    self.assertEqual(
                        json.loads(reordered_row["answer_content_json"]),
                        [
                            {"type": "text", "text": "后半"},
                            {"type": "image", "filename": image_filename},
                            {"type": "text", "text": "前半"},
                        ],
                    )

                    updated = await client.put(
                        f"/api/qa/{entry_id}",
                        json={
                            "scope_type": "group",
                            "scope_id": 2_101,
                            "match_mode": "fuzzy",
                            "question": "新问题",
                            "answer_text": "新答案",
                        },
                        headers={"Origin": origin},
                    )
                    self.assertEqual(updated.status, 200)

                    permission = await client.post(
                        "/api/qa-permission",
                        json={
                            "scope_type": "group",
                            "scope_id": 2_101,
                            "access_mode": "disabled",
                            "restricted_message": "会被忽略",
                        },
                        headers={"Origin": origin},
                    )
                    self.assertEqual(permission.status, 200)
                    self.assertEqual(
                        (await database.get_qa_group_setting(2_101))["access_mode"],
                        "disabled",
                    )
                    self.assertEqual(
                        (
                            await database.get_qa_group_setting(2_101)
                        )["restricted_message"],
                        "",
                    )

                    global_created = await client.post(
                        "/api/qa",
                        json={
                            "scope_type": "management_group",
                            "scope_id": DEFAULT_MANAGEMENT_GROUP_ID,
                            "match_mode": "exact",
                            "question": "全局问题",
                            "answer_text": "全局答案",
                        },
                        headers={"Origin": origin},
                    )
                    self.assertEqual(global_created.status, 200)
                    global_listed = await client.get(
                        "/api/qa?scope_type=management_group&scope_id=1"
                    )
                    self.assertEqual(global_listed.status, 200)
                    self.assertIsNone((await global_listed.json())["setting"])

                    deleted = await client.delete(
                        f"/api/qa/{entry_id}",
                        json={"scope_type": "group", "scope_id": 2_101},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(deleted.status, 200)
                    rich_deleted = await client.delete(
                        f"/api/qa/{rich_entry_id}",
                        json={"scope_type": "group", "scope_id": 2_101},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(rich_deleted.status, 200)
                    self.assertFalse(
                        (Path(directory) / "qa-images" / image_filename).exists()
                    )
                    self.assertEqual(
                        await database.list_qa_entries(
                            scope_type="group",
                            scope_id=2_101,
                        ),
                        [],
                    )
            finally:
                await client.close()

    async def test_http_group_admin_uses_current_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "web-admin-role.sqlite3")
            await database.initialize()
            tokens = AccessTokens(link_ttl=10, session_ttl=20)
            client = TestClient(
                TestServer(create_app()),
                cookie_jar=CookieJar(unsafe=True),
            )
            await client.start_server()
            origin = str(client.make_url("")).rstrip("/")
            access = SessionAccess(
                bot=SimpleNamespace(self_id="99"),
                actor_role="admin",
                group_roles={2_101: "admin"},
            )
            try:
                with (
                    patch(
                        "plugins.bot_core.web_admin.access_tokens",
                        tokens,
                    ),
                    patch("plugins.bot_core.web_admin.store", database),
                    patch.object(plugin_config, "web_admin_public_url", origin),
                    patch(
                        "plugins.bot_core.web_admin._session_access",
                        AsyncMock(return_value=access),
                    ),
                    patch.object(
                        plugin_settings,
                        "allowed_group_ids",
                        return_value={2_101},
                    ),
                ):
                    token = tokens.issue(99, 2_100)
                    login = await client.post(
                        "/api/session",
                        json={"token": token},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(login.status, 200)

                    created = await client.post(
                        "/api/qa",
                        json={
                            "scope_type": "group",
                            "scope_id": 2_101,
                            "match_mode": "exact",
                            "question": "管理问题",
                            "answer_text": "管理答案",
                        },
                        headers={"Origin": origin},
                    )
                    self.assertEqual(created.status, 200)

                    state = await client.get("/api/state")
                    self.assertEqual(state.status, 200)
                    self.assertTrue((await state.json())["capabilities"]["qa_permission"])

                    permission = await client.post(
                        "/api/qa-permission",
                        json={
                            "scope_type": "group",
                            "scope_id": 2_101,
                            "access_mode": "disabled",
                            "restricted_message": "",
                        },
                        headers={"Origin": origin},
                    )
                    self.assertEqual(permission.status, 200)
                    self.assertEqual(
                        (await database.get_qa_group_setting(2_101))["access_mode"],
                        "disabled",
                    )

                    for path, payload in (
                        ("/api/groups", {"group_id": 2_101, "enabled": False}),
                        (
                            "/api/runtime-config",
                            {"action": "set", "name": "manager.test", "value": "1"},
                        ),
                    ):
                        denied = await client.post(
                            path,
                            json=payload,
                            headers={"Origin": origin},
                        )
                        self.assertEqual(denied.status, 403)

                    audit = await database.list_audit_logs(
                        action="web_qa_create",
                        limit=1,
                    )
                    self.assertEqual(audit[0]["actor_id"], 2_100)
                    self.assertEqual(audit[0]["actor_role"], "admin")
            finally:
                await client.close()

    async def test_http_full_control_console_executes_and_confirms(self) -> None:
        tokens = AccessTokens(link_ttl=10, session_ttl=20)
        client = TestClient(
            TestServer(create_app()),
            cookie_jar=CookieJar(unsafe=True),
        )
        await client.start_server()
        origin = str(client.make_url("")).rstrip("/")
        bot = SimpleNamespace(self_id="99")
        try:
            with (
                patch(
                    "plugins.bot_core.web_admin.access_tokens",
                    tokens,
                ),
                patch.object(plugin_config, "web_admin_public_url", origin),
                patch(
                    "plugins.bot_core.web_admin._bot_for_session",
                    return_value=bot,
                ),
                patch(
                    "plugins.bot_core.web_admin._manager_management_state",
                    AsyncMock(return_value={"groups": []}),
                ),
                patch(
                    "plugins.bot_core.web_admin._plugin_management_state",
                    AsyncMock(return_value={"operator_guess": {"running": False}}),
                ),
                patch(
                    "plugins.bot_core.web_admin._execute_manager_command",
                    AsyncMock(return_value=("操作预览", True)),
                ) as execute_manager,
                patch(
                    "plugins.bot_core.web_admin._confirm_manager_command",
                    AsyncMock(return_value="操作完成"),
                ) as confirm_manager,
            ):
                token = tokens.issue(99, 2_000)
                login = await client.post(
                    "/api/session",
                    json={"token": token},
                    headers={"Origin": origin},
                )
                self.assertEqual(login.status, 200)

                state = await client.get("/api/control-state")
                self.assertEqual(state.status, 200)
                state_body = await state.json()
                self.assertIn("manager_suite", state_body["commands"])
                self.assertIn("arknights_reminders", state_body["commands"])

                rejected = await client.post(
                    "/api/control-command",
                    json={
                        "target": "manager_suite",
                        "command": "2101 清理",
                        "confirmed": False,
                    },
                    headers={"Origin": origin},
                )
                self.assertEqual(rejected.status, 400)

                preview = await client.post(
                    "/api/control-command",
                    json={
                        "target": "manager_suite",
                        "command": "2101 清理",
                        "confirmed": True,
                    },
                    headers={"Origin": origin},
                )
                self.assertEqual(preview.status, 200)
                preview_body = await preview.json()
                self.assertTrue(preview_body["confirmation_required"])
                self.assertEqual(preview_body["result"], "操作预览")

                cancelled = await client.post(
                    "/api/control-confirm",
                    json={"target": "manager_suite", "confirmed": False},
                    headers={"Origin": origin},
                )
                self.assertEqual(cancelled.status, 200)
                self.assertTrue((await cancelled.json())["cancelled"])

                preview = await client.post(
                    "/api/control-command",
                    json={
                        "target": "manager_suite",
                        "command": "2101 清理",
                        "confirmed": True,
                    },
                    headers={"Origin": origin},
                )
                self.assertEqual(preview.status, 200)
                self.assertEqual(execute_manager.await_count, 2)
                self.assertEqual(execute_manager.await_args.args[:2], (bot, "2101 清理"))

                confirmed = await client.post(
                    "/api/control-confirm",
                    json={"target": "manager_suite", "confirmed": True},
                    headers={"Origin": origin},
                )
                self.assertEqual(confirmed.status, 200)
                self.assertEqual((await confirmed.json())["result"], "操作完成")
                self.assertEqual(confirm_manager.await_args.args[0], bot)
                self.assertEqual(confirm_manager.await_args.args[1].actor_id, 2_000)
        finally:
            await client.close()


class ParserTests(unittest.TestCase):
    def test_help_overview_lists_commands_without_a_second_category_query(self) -> None:
        overview = build_help_text(
            "admin", management_entry=False, enabled_plugins=set(),
            website_status_available=False,
        )
        self.assertIn("📖 可用命令（按用途分组）：", overview)
        self.assertIn("群聊求助与头衔：申请头衔", overview)
        self.assertIn("成员与消息管理：撤回、禁言、踢、警告、违规、撤警、发言", overview)
        self.assertIn("入群审核与欢迎：加群审核", overview)
        self.assertIn("群聊查询与分析：状态、成员、扫描、分析、导出、设置、审计", overview)
        self.assertIn("Bot与网站服务：运行状态、管理后台", overview)
        self.assertIn("@Bot 帮助 <命令> 查看参数与示例", overview)
        self.assertNotIn("条）", overview)
        self.assertNotIn("设管", overview)
        self.assertNotIn("全员禁言", overview)
        self.assertNotIn("PRTS作业", overview)
        self.assertNotIn("网站状态", overview)

    def test_help_overview_filters_permissions_plugins_and_unavailable_words(self) -> None:
        member = build_help_text(
            "member", management_entry=False, enabled_plugins={"call_admin"},
            website_status_available=False,
        )
        self.assertIn("群聊求助与头衔：申请头衔、呼叫管理", member)
        self.assertNotIn("成员与消息管理", member)
        self.assertNotIn("管理后台", member)
        self.assertNotIn("猜干员", member)
        unavailable = build_help_text(
            "member", management_entry=False, enabled_plugins={"call_admin"},
            unavailable_words={"申请头衔", "呼叫管理"},
            website_status_available=False,
        )
        self.assertNotIn("群聊求助与头衔", unavailable)
        private = build_help_text(
            "member", management_entry=True, private_chat=True,
            website_schedule_available=False, codex_notify_access=True,
        )
        self.assertIn("Bot与网站服务：管理后台、内测注册", private)
        self.assertNotIn("网站排班", private)
        self.assertNotIn("呼叫管理", private)
        self.assertNotIn("禁言", private)
        self.assertIn("发送 帮助 <命令>", private)
        self.assertNotIn("@Bot", private)
        owner = build_help_text("owner", management_entry=True)
        self.assertEqual(owner.count("运行状态"), 1)
        self.assertEqual(owner.count("审计"), 1)
        self.assertEqual(owner.count("MAA上传状态"), 1)

    def test_reorganized_help_categories_are_visible_only_to_authorized_roles(self) -> None:
        for word, category, role, unauthorized_role, management_entry in (
            ("禁言", "成员与消息管理", "admin", "member", False),
            ("入群验证", "入群审核与欢迎", "group_owner", "admin", False),
            ("头衔申请", "群聊求助与头衔", "group_owner", "admin", False),
            ("风控强度", "违禁检测与风控", "group_owner", "admin", False),
            ("锁群", "全员禁言", "group_owner", "admin", False),
            ("全局锁群", "全员禁言", "super_admin", "group_owner", True),
            ("分析", "群聊查询与分析", "admin", "member", False),
            ("群容量", "群聊查询与分析", "owner", "super_admin", True),
            ("群组", "群组与权限", "admin", "member", True),
            ("配置", "Bot与网站服务", "owner", "super_admin", True),
        ):
            with self.subTest(word=word):
                self.assertEqual(HELP_CATEGORY_BY_WORD[word], category)
                self.assertIn(category, build_help_text(role, management_entry=management_entry))
                self.assertIn(
                    f"{word}：",
                    build_help_text(role, management_entry=management_entry, topic=category),
                )
                self.assertNotIn(
                    f"{word}：",
                    build_help_text(unauthorized_role, management_entry=management_entry, topic=category),
                )

    def test_warning_help_explains_two_warning_limit_and_manual_kick(self) -> None:
        category = HELP_CATEGORY_BY_WORD["警告"]
        self.assertEqual(category, "成员与消息管理")
        for management_entry in (False, True):
            with self.subTest(management_entry=management_entry):
                overview = build_help_text("admin", management_entry=management_entry)
                self.assertIn(category, overview)
                self.assertIn("警告", overview)
                category_help = build_help_text(
                    "admin", management_entry=management_entry, topic=category,
                )
                self.assertIn("警告：", category_help)
                self.assertIn("跨群累计 2 次自动踢出", category_help)
                detail = build_help_text(
                    "admin", management_entry=management_entry, topic="警告",
                )
                self.assertIn("第二次起", detail)
                self.assertIn("踢出失败时提醒手动踢出", detail)
                self.assertIn("首次警告的群、时间和原因", detail)
                self.assertIn("<QQ号|@成员> [更多目标] [原因]", detail)
                for word, scope in (("警告", "跨群"), ("违规", "各群"), ("撤警", "全局")):
                    self.assertEqual(HELP_CATEGORY_BY_WORD[word], category)
                    self.assertIn(f"{word}：", category_help)
                    self.assertIn(scope, build_help_text(
                        "admin", management_entry=management_entry, topic=word,
                    ))
                    for topic in (category, word):
                        self.assertNotIn(f"{word}：", build_help_text(
                            "member", management_entry=management_entry, topic=topic,
                        ))
        for word, arguments, handler in (
            ("违规", "30", "violations"), ("撤警", "30 全部", "revoke_warning"),
        ):
            for separator in (" ", ""):
                parsed = parse_flat_command(
                    f"{word}{separator}{arguments}", chat_group_id=2101,
                    management_group_id=1000, managed_group_ids={2101},
                )
                self.assertEqual((parsed.spec.handler, parsed.arguments), (handler, arguments))
            self.assertIsNone(parse_flat_command(
                f"预{word}30", chat_group_id=2101,
                management_group_id=1000, managed_group_ids={2101},
            ))

    def test_prts_help_respects_entry_role_and_plugin_visibility(self) -> None:
        enabled = {"prts_difficulty"}
        for role, management, private, plugins, visible in (
            ("member", False, False, enabled, True),
            ("member", False, False, set(), False),
            ("member", True, True, enabled, False),
            ("owner", True, True, enabled, True),
        ):
            with self.subTest(role=role, private=private, plugins=plugins):
                category = build_help_text(
                    role, management_entry=management, private_chat=private,
                    topic="PRTS作业", enabled_plugins=plugins,
                )
                for word in ("关卡难度", "难度排行", "低配排行"):
                    self.assertEqual(word in category, visible)

    def test_cleanup_parsing_and_help_permissions(self) -> None:
        for text, handler, arguments in (
            ("清理 60 10", "cleanup", "60 10"),
            ("清理60 10", "cleanup", "60 10"),
            ("自动清理 开 60 10", "auto_cleanup", "开 60 10"),
            ("自动清理开 60 10", "auto_cleanup", "开 60 10"),
            ("自动清理 关", "auto_cleanup", "关"),
            ("自动清理关", "auto_cleanup", "关"),
        ):
            with self.subTest(text=text):
                parsed = parse_flat_command(
                    text, chat_group_id=2101, management_group_id=1000,
                    managed_group_ids={2101},
                )
                self.assertEqual(parsed.spec.handler, handler)
                self.assertEqual(parsed.arguments, arguments)
        for text in ("清理成员说明", "清理60天", "自动清理说明", "自动清理开60 10"):
            self.assertIsNone(parse_flat_command(
                text, chat_group_id=2101, management_group_id=1000,
                managed_group_ids={2101},
            ))
        for word, role, unauthorized_role in (
            ("清理", "group_owner", "admin"),
            ("自动清理", "super_admin", "group_owner"),
        ):
            with self.subTest(word=word):
                category = HELP_CATEGORY_BY_WORD[word]
                self.assertEqual(category, "成员与消息管理")
                self.assertIn(category, build_help_text(role, management_entry=False))
                help_text = build_help_text(role, management_entry=False, topic=category)
                self.assertIn(f"@Bot {word}：", help_text)
                if word == "自动清理":
                    self.assertIn("定期清理条件", help_text)
                unauthorized = build_help_text(
                    unauthorized_role, management_entry=False, topic=category,
                )
                self.assertNotIn(f"@Bot {word}：", unauthorized)

    def test_cleanup_rejoin_notice_help_permissions_and_categories(self) -> None:
        for word, role, unauthorized_role, category, management_entry in (
            ("清理", "group_owner", "admin", "成员与消息管理", False),
            ("自动清理", "super_admin", "group_owner", "成员与消息管理", False),
            ("入群验证", "group_owner", "admin", "入群审核与欢迎", False),
            ("欢迎", "group_owner", "admin", "入群审核与欢迎", False),
            ("全局欢迎", "super_admin", "group_owner", "入群审核与欢迎", True),
        ):
            with self.subTest(word=word):
                self.assertEqual(HELP_CATEGORY_BY_WORD[word], category)
                self.assertIn(category, build_help_text(role, management_entry=management_entry))
                unauthorized = build_help_text(
                    unauthorized_role, management_entry=management_entry, topic=word,
                )
                self.assertNotIn("清理原因", unauthorized)

    def test_recent_speech_parsing_and_help_permissions(self) -> None:
        for text, arguments in (
            ("发言 123 30", "123 30"),
            ("发言123 30", "123 30"),
            ("发言 123", "123"),
            ("发言123", "123"),
            ("发言 @成员 30", "@成员 30"),
        ):
            with self.subTest(text=text):
                parsed = parse_flat_command(
                    text, chat_group_id=2101, management_group_id=1000,
                    managed_group_ids={2101},
                )
                self.assertEqual(parsed.spec.handler, "recent_speech")
                self.assertEqual(parsed.arguments, arguments)
        for text in ("发言榜", "发言排行榜"):
            self.assertIsNone(parse_flat_command(
                text, chat_group_id=2101, management_group_id=1000,
                managed_group_ids={2101},
            ))
        for text in ("发言设置 30", "发言设置30"):
            parsed = parse_flat_command(
                text, chat_group_id=1000, management_group_id=1000,
                managed_group_ids={2101},
            )
            self.assertEqual(parsed.spec.handler, "recent_speech_setting")
            self.assertEqual(parsed.arguments, "30")
        self.assertIsNone(parse_flat_command(
            "发言设置榜", chat_group_id=1000, management_group_id=1000,
            managed_group_ids={2101},
        ))
        cross = parse_flat_command(
            "2101 发言123 30", chat_group_id=1000,
            management_group_id=1000, managed_group_ids={2101},
        )
        self.assertEqual(cross.spec.handler, "recent_speech")
        self.assertEqual(cross.target_group_id, 2101)
        self.assertNotIn("@Bot 发言：",
                         build_help_text("member", management_entry=False, topic="成员与消息管理"))
        self.assertNotIn("发言设置",
                         build_help_text("admin", management_entry=True, topic="Bot与网站服务"))

    def test_owner_is_required_configuration(self) -> None:
        with self.assertRaises(ValueError):
            Config.model_validate({"management_group_id": 1000})

    def test_website_notifications_require_secure_complete_configuration(self) -> None:
        self.assertFalse(
            Config.model_validate(
                {"management_group_id": 1000, "owner_user_id": 2000}
            ).website_notifications_enabled
        )
        with self.assertRaises(ValueError):
            make_website_config(website_events_url="")
        with self.assertRaises(ValueError):
            make_website_config(website_events_url="http://example.com/events")
        with self.assertRaises(ValueError):
            make_website_config(website_events_token="short")
        with self.assertRaises(ValueError):
            make_website_config(website_notification_group_ids={1_000})
        local = make_website_config(
            website_events_url="http://127.0.0.1:8080/events"
        )
        self.assertTrue(local.website_notifications_enabled)
        self.assertEqual(local.website_status_url, "http://127.0.0.1:8080/api/status")
        config = make_website_config()
        self.assertEqual(config.website_status_url, "https://example.com/api/status")
        with self.assertRaises(ValueError):
            make_website_config(
                website_status_url="https://user:password@example.com/api/status"
            )

    def test_web_admin_requires_secure_root_url(self) -> None:
        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "web_admin_public_url": "https://admin.example.com/",
            }
        )
        self.assertEqual(
            config.web_admin_public_url,
            "https://admin.example.com",
        )
        with self.assertRaises(ValueError):
            Config.model_validate(
                {
                    "management_group_id": 1000,
                    "owner_user_id": 2000,
                    "web_admin_public_url": "http://admin.example.com",
                }
            )
        with self.assertRaises(ValueError):
            Config.model_validate(
                {
                    "management_group_id": 1000,
                    "owner_user_id": 2000,
                    "web_admin_public_url": "https://admin.example.com/panel",
                }
            )

    def test_web_admin_command_requires_exact_match(self) -> None:
        for chat_group_id, is_private in (
            (2_101, False),
            (1_000, False),
            (2_000, True),
        ):
            with self.subTest(
                chat_group_id=chat_group_id,
                is_private=is_private,
            ):
                parsed = parse_flat_command(
                    "管理后台",
                    chat_group_id=chat_group_id,
                    management_group_id=1_000,
                    managed_group_ids={2_101},
                    is_private=is_private,
                )
                assert parsed not in {None, "confirm"}
                self.assertEqual(parsed.spec.handler, "web_admin")
                self.assertEqual(parsed.spec.minimum_role, "member")
                for text in ("管理后台123", "管理后台 现在"):
                    self.assertIsNone(
                        parse_flat_command(
                            text,
                            chat_group_id=chat_group_id,
                            management_group_id=1_000,
                            managed_group_ids={2_101},
                            is_private=is_private,
                        )
                    )

    def test_managed_group_uses_current_group(self) -> None:
        parsed = parse_flat_command(
            "　禁言　10　",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        self.assertEqual(parsed.action, "禁言")
        self.assertEqual(parsed.arguments, "10")
        self.assertEqual(parsed.target_group_id, 2101)
        self.assertFalse(parsed.is_management_entry)

    def test_commands_accept_unambiguous_compact_arguments(self) -> None:
        for chat_group_id, prefix, target_group_id, cases in (
            (2101, "", 2101, (
                ("禁言", "123 10", "mute"),
                ("警告", "30,31 广告", "warn"),
                ("禁言", "30,31 10", "mute"),
                ("踢", "30,31", "kick"),
                ("撤回", "30,31 2", "recall"),
                ("锁群", "10", "lock_group"),
                ("分析", "6时", "analysis"),
                ("分析", "30分钟", "analysis"),
                ("导出", "半小时", "export"),
                ("问答", "列表", "qa"),
                ("帮助", "PRTS作业", "help"),
                ("欢迎", "欢迎新人", "welcome"),
                ("风控强度", "标准", "risk_settings"),
                ("风控强度", "禁言分钟 10", "risk_settings"),
            )),
            (1000, "", None, (
                ("解黑", "123", "blacklist_remove"),
                ("全局统计", "项目A", "global_stats"),
                ("配置", "查看 manager", "runtime_config"),
                ("配置", "群聊 2101 开", "runtime_config"),
                ("配置", "插件 2101 猜干员 开", "runtime_config"),
            )),
            (1000, "二群 ", 2102, (("禁言", "123 10", "mute"),)),
        ):
            for action, arguments, handler in cases:
                for separator in (" ", ""):
                    text = f"{prefix}{action}{separator}{arguments}"
                    with self.subTest(text=text, chat_group_id=chat_group_id):
                        parsed = parse_flat_command(
                            text,
                            chat_group_id=chat_group_id,
                            management_group_id=1000,
                            managed_group_ids={2101, 2102},
                            aliases={"二群": 2102},
                        )
                        assert parsed not in {None, "confirm"}
                        self.assertEqual(
                            (parsed.action, parsed.arguments, parsed.spec.handler, parsed.target_group_id),
                            (action, arguments, handler, target_group_id),
                        )

        for chat_group_id, texts in (
            (2101, (
                "预警告30,31", "预禁言30,31", "预踢30,31", "预撤回30,31",
                "状态123", "风控强度排行榜", "风控强度禁言分钟10",
            )),
            (1000, ("配置排行榜", "配置群聊排行榜", "配置插件排行榜")),
        ):
            for text in texts:
                with self.subTest(text=text, chat_group_id=chat_group_id):
                    self.assertIsNone(
                        parse_flat_command(
                            text,
                            chat_group_id=chat_group_id,
                            management_group_id=1000,
                            managed_group_ids={2101, 2102},
                        )
                    )

    def test_runtime_status_requires_exact_match_in_every_entry(self) -> None:
        managed = parse_flat_command(
            "运行状态",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert managed not in {None, "confirm"}
        self.assertEqual((managed.spec.scope, managed.target_group_id), ("group", 2101))

        global_command = parse_flat_command(
            "运行状态",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert global_command not in {None, "confirm"}
        self.assertEqual(global_command.spec.scope, "global")

        private = parse_flat_command(
            "运行状态",
            chat_group_id=2000,
            management_group_id=1000,
            managed_group_ids={2101},
            is_private=True,
        )
        assert private not in {None, "confirm"}
        self.assertEqual(private.spec.scope, "global")

        self.assertIsNone(
            parse_flat_command(
                "运行状态123",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            )
        )

    def test_plugin_maintenance_commands_are_owner_only_exact_matches(self) -> None:
        for command, handler in (
            ("更新插件", "update_plugin"),
            ("重启插件", "restart_plugin"),
        ):
            parsed = parse_flat_command(
                command,
                chat_group_id=1000,
                management_group_id=1000,
                managed_group_ids={2101},
            )
            assert parsed not in {None, "confirm"}
            self.assertEqual(parsed.spec.handler, handler)
            self.assertEqual(parsed.spec.minimum_role, "owner")
            self.assertEqual(HELP_CATEGORY_BY_WORD[command], "Bot与网站服务")
            for role in ("member", "admin", "group_owner", "super_admin"):
                self.assertNotIn(
                    f"@Bot {command}",
                    build_help_text(role, management_entry=True, topic="Bot与网站服务"),
                )
            for text in (f"{command}现在", f"{command} 现在"):
                self.assertIsNone(
                    parse_flat_command(
                        text,
                        chat_group_id=1000,
                        management_group_id=1000,
                        managed_group_ids={2101},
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

    def test_title_request_help_visibility(self) -> None:
        for management_entry in (False, True):
            with self.subTest(management_entry=management_entry):
                overview = build_help_text("member", management_entry=management_entry)
                self.assertIn("群聊求助与头衔", overview)
                category = build_help_text(
                    "member", management_entry=management_entry, topic="群聊求助与头衔",
                )
                self.assertIn("申请头衔", category)
                unauthorized = build_help_text(
                    "unknown", management_entry=management_entry, topic="群聊求助与头衔",
                )
                self.assertNotIn("申请头衔", unauthorized)

    def test_title_request_matches_bounded_natural_language(self) -> None:
        cases = {
            "申请头衔 热心群友": "热心群友",
            "申请头衔热心群友": "热心群友",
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


    def test_help_respects_plugin_entry_and_website_availability(self) -> None:
        member_group = build_help_text(
            "member", management_entry=False, topic="PRTS作业",
            enabled_plugins={"prts_difficulty"},
        )
        self.assertIn("@Bot 关卡难度：", member_group)
        self.assertIn("PRTS作业", build_help_text(
            "member", management_entry=False,
            enabled_plugins={"prts_difficulty"},
        ))
        member_private = build_help_text(
            "member", management_entry=True, private_chat=True,
            topic="PRTS作业", enabled_plugins={"prts_difficulty"},
        )
        self.assertNotIn("关卡难度", member_private)
        owner_private = build_help_text(
            "owner", management_entry=True, private_chat=True,
            topic="PRTS作业", enabled_plugins={"prts_difficulty"},
        )
        self.assertIn("关卡难度：", owner_private)
        maa_private = build_help_text(
            "owner", management_entry=True, private_chat=True,
            topic="MAA下载", enabled_plugins={"maa_download"},
        )
        self.assertIn("MAA上传测试", maa_private)
        self.assertNotIn("MAA版本", maa_private)
        self.assertNotIn("MAA镜像状态", maa_private)
        self.assertNotIn("关卡难度", build_help_text(
            "owner", management_entry=True, topic="PRTS作业",
            enabled_plugins={"prts_difficulty"},
        ))
        group_system = build_help_text(
            "admin", management_entry=False, topic="Bot与网站服务",
            website_status_available=False,
        )
        self.assertIn("@Bot 管理后台：", group_system)
        self.assertNotIn("@Bot 网站状态", group_system)
        self.assertNotIn("@Bot 服务状态", group_system)
        self.assertNotIn("管理后台", build_help_text(
            "member", management_entry=False, topic="Bot与网站服务",
        ))
        super_admin_category = build_help_text(
            "super_admin", management_entry=True, topic="群组与权限"
        )
        self.assertIn("@Bot 超管：", super_admin_category)
        self.assertIn("超管", HELP_CATEGORY_BY_WORD)
        self.assertNotIn("超管：", build_help_text(
            "admin", management_entry=True, topic="群组与权限",
        ))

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

    def test_reply_member_commands_are_documented_for_admins(self) -> None:
        for word, example in (("禁言", "禁言 10"), ("警告", "警告 刷屏"), ("发言", "发言 20")):
            with self.subTest(word=word):
                self.assertEqual(HELP_CATEGORY_BY_WORD[word], "成员与消息管理")
                self.assertIn("成员与消息管理", build_help_text("admin", management_entry=False))
                self.assertIn(
                    f"@Bot {word}：",
                    build_help_text("admin", management_entry=False, topic="成员与消息管理"),
                )
                detail = build_help_text("admin", management_entry=False, topic=word)
                self.assertIn(example, detail)
                self.assertIn("回复该成员的消息", detail)
                self.assertNotIn(example, build_help_text("member", management_entry=False, topic=word))
                self.assertNotIn(
                    f"@Bot {word}：",
                    build_help_text("member", management_entry=False, topic="成员与消息管理"),
                )
        for text in ("发言稿", "发言记录", "状态123"):
            self.assertIsNone(parse_flat_command(
                text, chat_group_id=2101, management_group_id=1000,
                managed_group_ids={2101},
            ))

    def test_help_inventory_covers_registered_commands(self) -> None:
        help_specs = COMMAND_SPECS + HELP_ONLY_SPECS
        documented_words = {spec.word for spec in help_specs}
        self.assertEqual(documented_words, HELP_CATEGORY_BY_WORD.keys())
        self.assertEqual(set(HELP_CATEGORY_BY_WORD.values()), set(HELP_CATEGORIES))
        self.assertLessEqual(
            website_notifications.WEBSITE_STATUS_COMMANDS,
            {spec.word for spec in HELP_ONLY_SPECS},
        )
        self.assertLessEqual(HELP_PLUGIN_BY_WORD.keys(), documented_words)
        self.assertLessEqual(
            set(HELP_PLUGIN_BY_WORD.values()), PLUGIN_DEFAULTS.keys()
        )

    def test_blacklist_accepts_group_management_and_private_entries(self) -> None:
        for text in ("拉黑 3937762649 广告", "拉黑3937762649 广告"):
            with self.subTest(entry="group", text=text):
                parsed = parse_flat_command(
                    text,
                    chat_group_id=2101,
                    management_group_id=1000,
                    managed_group_ids={2101},
                )
                assert parsed not in {None, "confirm"}
                self.assertEqual(parsed.target_group_id, 2101)
                self.assertFalse(parsed.is_management_entry)
                ctx = CommandContext(
                    bot_id=9999,
                    chat_group_id=2101,
                    actor_id=2000,
                    actor_role="super_admin",
                    command=parsed,
                    target_group_id=2101,
                    operation_id="OP-GROUP",
                )
                self.assertEqual(
                    _member_target(ctx, allow_remainder=True),
                    (3937762649, "广告"),
                )

            for entry, chat_group_id, is_private in (
                ("management", 1000, False),
                ("private", 2000, True),
            ):
                with self.subTest(entry=entry, text=text):
                    parsed = parse_flat_command(
                        text,
                        chat_group_id=chat_group_id,
                        management_group_id=1000,
                        managed_group_ids={2101},
                        is_private=is_private,
                    )
                    assert parsed not in {None, "confirm"}
                    self.assertIsNone(parsed.target_group_id)
                    self.assertTrue(parsed.is_management_entry)
                    self.assertEqual(parsed.arguments, "3937762649 广告")

        mention_command = parse_flat_command(
            "拉黑 广告账号",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert mention_command not in {None, "confirm"}
        mention_ctx = CommandContext(
            bot_id=9999,
            chat_group_id=1000,
            actor_id=2000,
            actor_role="super_admin",
            command=mention_command,
            target_group_id=None,
            operation_id="OP-MENTION",
            mentions=(3937762649,),
        )
        self.assertEqual(
            _member_target(mention_ctx, allow_remainder=True),
            (3937762649, "广告账号"),
        )

        for chat_group_id, is_private in (
            (2101, False),
            (1000, False),
            (2000, True),
        ):
            with self.subTest(entry=chat_group_id):
                self.assertIsNone(
                    parse_flat_command(
                        "拉黑名单",
                        chat_group_id=chat_group_id,
                        management_group_id=1000,
                        managed_group_ids={2101},
                        is_private=is_private,
                    )
                )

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
        with self.assertRaises(InputError):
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
        half_hour_start, half_hour_end, _ = parse_time_range(
            "半小时", "Asia/Shanghai", now=now
        )
        self.assertEqual(half_hour_end - half_hour_start, 30 * 60)
        minute_start, minute_end, _ = parse_time_range(
            "30分钟", "Asia/Shanghai", now=now
        )
        self.assertEqual(minute_end - minute_start, 30 * 60)
        start, end, label = parse_time_range("6时", "Asia/Shanghai", now=now)
        self.assertEqual(end - start, 6 * 3600)
        self.assertIn("6", label)
        natural_start, natural_end, _ = parse_time_range(
            "6小时", "Asia/Shanghai", now=now
        )
        self.assertEqual(natural_end - natural_start, 6 * 3600)
        today_start, today_end, _ = parse_time_range("今", "Asia/Shanghai", now=now)
        self.assertEqual(today_end - today_start, 12 * 3600)
        yesterday_start, yesterday_end, _ = parse_time_range("昨", "Asia/Shanghai", now=now)
        self.assertEqual(yesterday_end - yesterday_start + 1, 86_400)
        exact_start, exact_end, _ = parse_time_range(
            "2026-08-01 10:00 至 2026-08-01 11:00",
            "Asia/Shanghai",
        )
        self.assertEqual(exact_end - exact_start, 3600)
        with self.assertRaises(InputError):
            parse_time_range("0分钟", "Asia/Shanghai", now=now)


class RuntimeStatusTests(unittest.IsolatedAsyncioTestCase):
    def test_receiving_messages_prunes_history_without_status_queries(self) -> None:
        stats = RuntimeStats()
        for second in range(100_000):
            stats.record_received(private=bool(second % 2), now=float(second))
        retained = sorted((*stats.private_messages, *stats.group_messages))
        self.assertEqual(retained, list(range(99_939, 100_000)))
        self.assertEqual(stats.snapshot(now=99_999), (31, 30, 0))

    def test_receiving_either_message_type_prunes_both_histories(self) -> None:
        for private in (True, False):
            with self.subTest(private=private):
                stats = RuntimeStats()
                stats.record_received(private=True, now=0)
                stats.record_received(private=False, now=0)
                stats.record_received(private=private, now=61)
                self.assertEqual(list(stats.private_messages), [61] if private else [])
                self.assertEqual(list(stats.group_messages), [] if private else [61])

    def test_receiving_preserves_the_one_minute_boundary(self) -> None:
        stats = RuntimeStats()
        stats.record_received(private=True, now=40)
        stats.record_received(private=True, now=100)
        self.assertEqual(list(stats.private_messages), [40, 100])
        stats.record_received(private=False, now=100.001)
        self.assertEqual(list(stats.private_messages), [100])
        self.assertEqual(stats.snapshot(now=161), (0, 0, 0))

    async def test_tracks_recent_messages_and_renders_runtime_information(self) -> None:
        stats = RuntimeStats()
        stats.record_received(private=True, now=10)
        stats.record_received(private=True, now=100)
        stats.record_received(private=False, now=100)
        stats.record_group_sent()
        stats.record_group_sent()
        self.assertEqual(stats.snapshot(now=100), (1, 1, 2))

        impl = SimpleNamespace(
            impl_name="Lagrange",
            impl_version="1.2.3",
            milky_version="1.0",
            qq_protocol_type=SimpleNamespace(value="linux"),
            qq_protocol_version="9.9",
        )
        bot = SimpleNamespace(get_impl_info=AsyncMock(return_value=impl))
        with (
            patch(
                "plugins.bot_core.runtime_status._sample_cpu_percent",
                AsyncMock(return_value=1.2),
            ),
            patch(
                "plugins.bot_core.runtime_status._memory_percent",
                return_value=2.3,
            ),
            patch(
                "plugins.bot_core.runtime_status._system_uptime",
                return_value=57_600_470,
            ),
            patch(
                "plugins.bot_core.runtime_status.runtime_stats.snapshot",
                return_value=(0, 1, 169),
            ),
        ):
            output = await render_runtime_status(bot)

        for name, plugin_version in PLUGIN_VERSIONS.items():
            self.assertIn(f"{name} {plugin_version}", output)


class RestartPluginTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def process(returncode=0):
        return SimpleNamespace(
            pid=99_999_999, returncode=returncode, wait=AsyncMock(return_value=returncode),
            stdout=SimpleNamespace(read=AsyncMock(return_value=b"")), kill=Mock(),
        )

    async def asyncSetUp(self) -> None:
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.log_directory = Path(self.directory) / "update_logs"
        self.enterContext(patch.object(plugin_config, "message_database_path", Path(self.directory) / "store.sqlite3"))
        self.update_lock = asyncio.Lock()
        for name, value in (
            ("restart_plugin_task", None),
            ("plugin_update_lock", self.update_lock),
        ):
            patcher = patch(f"plugins.manager_suite.management.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_requests_supervisor_restart_with_sigterm(self) -> None:
        with (
            patch(
                "plugins.manager_suite.management.asyncio.sleep",
                AsyncMock(),
            ),
            patch(
                "plugins.manager_suite.management.os.getpid",
                return_value=123,
            ),
            patch("plugins.manager_suite.management.os.kill") as kill,
        ):
            await _restart_nonebot_service()

        kill.assert_called_once_with(123, signal.SIGTERM)

    async def test_restart_only_schedules_service_restart(self) -> None:
        task = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "restart.json"
            with (
                patch(
                    "plugins.manager_suite.management.RESTART_NOTIFICATION_PATH",
                    marker,
                ),
                patch(
                    "plugins.manager_suite.management.os.getpid",
                    return_value=123,
                ),
                patch(
                    "plugins.manager_suite.management.asyncio.create_task",
                    return_value=task,
                ) as create_task,
            ):
                await handle_restart_plugin(
                    SimpleNamespace(),
                    SimpleNamespace(),
                    SimpleNamespace(),
                )

            self.assertEqual(
                json.loads(marker.read_text(encoding="utf-8")),
                {"action": "restart", "pid": 123},
            )

        create_task.assert_called_once()
        create_task.call_args.args[0].close()

    async def test_update_pulls_code_and_syncs_dependencies_before_restart(self) -> None:
        processes = [self.process(), self.process(), self.process()]
        task = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "restart.json"
            with (
                patch(
                    "plugins.manager_suite.management.RESTART_NOTIFICATION_PATH",
                    marker,
                ),
                patch(
                    "plugins.manager_suite.management.os.getpid",
                    return_value=123,
                ),
                patch(
                    "plugins.manager_suite.management.asyncio.create_subprocess_exec",
                    AsyncMock(side_effect=processes),
                ) as create_process,
                patch(
                    "plugins.manager_suite.management.asyncio.create_task",
                    return_value=task,
                ) as create_task,
                patch(
                    "plugins.manager_suite.management.PLUGIN_VERSIONS",
                    {"manager_suite": "0.31.0", "request_manager": "0.1.1"},
                ),
                patch.object(plugin_config, "web_admin_public_url", ""),
            ):
                result = await handle_update_plugin(
                    SimpleNamespace(),
                    SimpleNamespace(),
                    SimpleNamespace(),
                )

            self.addCleanup(create_task.call_args.args[0].close)
            payload = json.loads(marker.read_text(encoding="utf-8"))
            operation_id = payload.pop("operation_id")
            diagnostic_path = payload.pop("diagnostic_path")
            self.assertRegex(operation_id, r"^[0-9A-F]{12}$")
            self.assertEqual(Path(diagnostic_path).parent, self.log_directory)
            self.assertEqual(
                payload,
                {
                    "action": "update",
                    "pid": 123,
                    "previous_versions": {
                        "manager_suite": "0.31.0",
                        "request_manager": "0.1.1",
                    },
                },
            )

            bot = SimpleNamespace()
            with (
                patch("plugins.manager_suite.management.RESTART_NOTIFICATION_PATH", marker),
                patch("plugins.manager_suite.management.os.getpid", return_value=124),
                patch(
                    "plugins.manager_suite.management.PLUGIN_VERSIONS",
                    {"manager_suite": "0.31.1", "request_manager": "0.1.1"},
                ),
                patch("plugins.manager_suite.management.send_owner_alert", AsyncMock()) as send_alert,
            ):
                await asyncio.gather(
                    notify_plugin_restart_completed(bot),
                    notify_plugin_restart_completed(bot),
                )
                await notify_plugin_restart_completed(bot)

            send_alert.assert_awaited_once()
            notification = send_alert.await_args.args[1]
            self.assertIn(operation_id, notification)
            self.assertIn("manager_suite v0.31.0 -> v0.31.1", notification)
            self.assertFalse(marker.exists())

        self.assertIn(f"update_logs/{operation_id}.jsonl", result)
        self.assertNotIn(str(self.log_directory), result)
        self.assertEqual(
            [call.args for call in create_process.await_args_list],
            [
                ("git", "rev-parse", "HEAD"),
                ("git", "pull", "--ff-only"),
                ("uv", "sync", "--frozen"),
            ],
        )
        create_task.assert_called_once()

    async def test_chat_update_replies_before_restart_and_on_failure(self) -> None:
        for event_type, scene, peer_id in (
            (FriendMessageEvent, "friend", 2_000),
            (GroupMessageEvent, "group", 1_000),
        ):
            for fails in (False, True):
                with self.subTest(scene=scene, fails=fails):
                    event = event_type.model_validate({
                        "time": 1,
                        "self_id": 99,
                        "data": {
                            "message_scene": scene, "peer_id": peer_id,
                            "message_seq": 7, "sender_id": 2_000, "time": 1,
                            "segments": [
                                {"type": "mention", "data": {"user_id": 99}},
                                {"type": "text", "data": {"text": "更新插件"}},
                            ],
                        },
                    })
                    bot = SimpleNamespace(self_id="99", send=AsyncMock())
                    with (
                        patch.object(manager_commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
                        patch.object(manager_commands, "consume_qa_conversation", AsyncMock(return_value=None)),
                        patch.object(manager_commands.permissions, "alias_map", AsyncMock(return_value={})),
                        patch.object(manager_commands.permissions, "require_role", AsyncMock(return_value="owner")),
                        patch.object(
                            manager_commands, "execute_command",
                            AsyncMock(
                                return_value="更新已完成，正在重启。",
                                side_effect=PlatformFailure("更新失败。\n操作编号：UPDATE123") if fails else None,
                            ),
                        ) as execute,
                        patch.object(manager_commands, "_audit_error", AsyncMock()),
                    ):
                        await manager_commands.handle_admin_command(bot, event, {})

                    execute.assert_awaited_once()
                    bot.send.assert_awaited_once()
                    expected = "更新失败。\n操作编号：UPDATE123" if fails else "更新已完成，正在重启。"
                    self.assertIn(expected, str(bot.send.await_args.args[1]))

    async def test_update_stages_frontend_before_deployment_and_restart(self) -> None:
        cases = (
            ("success", ""),
            ("install_failure", "前端依赖安装失败"),
            ("build_failure", "前端构建失败"),
            ("incomplete_build", "前端构建产物不完整"),
            ("deploy_failure", "前端部署失败"),
        )
        for case, error in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                frontend = root / "frontend"
                destination = frontend / "dist"
                (destination / "assets").mkdir(parents=True)
                (destination / "index.html").write_text("old index", encoding="utf-8")
                (destination / "assets" / "old.js").write_text("old JS", encoding="utf-8")

                async def create_subprocess(*command, **kwargs):
                    returncode = 0
                    if "ci" in command and case == "install_failure":
                        returncode = 1
                    if "--outDir" in command:
                        build = Path(command[-1])
                        self.assertNotEqual(build, destination)
                        self.assertTrue(build.is_relative_to(frontend))
                        if case != "incomplete_build":
                            (build / "assets").mkdir()
                            (build / "index.html").write_text("new index", encoding="utf-8")
                            (build / "assets" / "new.js").write_text("new JS", encoding="utf-8")
                        if case == "build_failure":
                            returncode = 1
                    return self.process(returncode)

                def schedule_restart(*args, **kwargs):
                    self.assertEqual(
                        (destination / "index.html").read_text(encoding="utf-8"),
                        "new index",
                    )
                    self.assertEqual(
                        (destination / "assets" / "new.js").read_text(encoding="utf-8"),
                        "new JS",
                    )

                with (
                    patch("plugins.manager_suite.management.REPOSITORY_ROOT", root),
                    patch.object(plugin_config, "web_admin_public_url", "https://admin.example.com"),
                    patch(
                        "plugins.manager_suite.management.asyncio.create_subprocess_exec",
                        AsyncMock(side_effect=create_subprocess),
                    ) as create_process,
                    patch(
                        "plugins.manager_suite.management._schedule_plugin_restart",
                        side_effect=schedule_restart,
                    ) as restart,
                ):
                    if case == "deploy_failure":
                        with patch(
                            "plugins.manager_suite.management.shutil.copytree",
                            side_effect=OSError("disk full"),
                        ), self.assertRaises(PlatformFailure):
                            await handle_update_plugin(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
                    elif error:
                        with self.assertRaises(PlatformFailure):
                            await handle_update_plugin(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
                    else:
                        await handle_update_plugin(
                            SimpleNamespace(), SimpleNamespace(), SimpleNamespace(),
                        )

                commands = [item.args for item in create_process.await_args_list]
                self.assertEqual(
                    commands[:4],
                    [
                        ("git", "rev-parse", "HEAD"),
                        ("git", "pull", "--ff-only"),
                        ("uv", "sync", "--frozen"),
                        ("npm", "--prefix", str(frontend), "ci", "--include=dev"),
                    ],
                )
                if case != "install_failure":
                    self.assertEqual(
                        commands[4][:-1],
                        ("npm", "--prefix", str(frontend), "run", "build", "--", "--outDir"),
                    )
                if error:
                    self.assertIn(error, max(self.log_directory.glob("*.jsonl"), key=lambda path: path.stat().st_mtime_ns).read_text(encoding="utf-8"))
                    restart.assert_not_called()
                    self.assertEqual(
                        (destination / "index.html").read_text(encoding="utf-8"),
                        "old index",
                    )
                else:
                    restart.assert_called_once()
                self.assertEqual(
                    (destination / "assets" / "old.js").read_text(encoding="utf-8"),
                    "old JS",
                )
                self.assertEqual(list(frontend.glob(".build-*")), [])
                self.assertFalse(self.update_lock.locked())

    async def test_update_rejects_concurrent_update_and_restart(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def run_step(*args, **kwargs):
            started.set()
            await release.wait()

        with (
            patch.object(plugin_config, "web_admin_public_url", ""),
            patch("plugins.manager_suite.management._run_plugin_update_step", side_effect=run_step),
            patch("plugins.manager_suite.management._schedule_plugin_restart") as restart,
        ):
            update = asyncio.create_task(handle_update_plugin(
                SimpleNamespace(), SimpleNamespace(), SimpleNamespace(),
            ))
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                for handler in (handle_update_plugin, handle_restart_plugin):
                    with self.assertRaises(PlatformFailure):
                        await handler(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
                restart.assert_not_called()
            finally:
                release.set()
                await update
            restart.assert_called_once()
            self.assertFalse(self.update_lock.locked())

        with patch(
            "plugins.manager_suite.management.restart_plugin_task",
            SimpleNamespace(done=lambda: False),
        ):
            for handler in (handle_update_plugin, handle_restart_plugin):
                with self.assertRaises(PlatformFailure):
                    await handler(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())

    async def test_update_step_cleans_up_on_timeout_or_cancellation(self) -> None:
        for error in (asyncio.TimeoutError(), asyncio.CancelledError()):
            process = self.process()
            process.pid = 123
            process.wait.side_effect = [error, 0]
            with (
                self.subTest(error=type(error).__name__),
                patch(
                    "plugins.manager_suite.management.asyncio.create_subprocess_exec",
                    AsyncMock(return_value=process),
                ),
                patch("plugins.manager_suite.management.os.name", "posix"),
                patch("plugins.manager_suite.management.os.killpg", create=True) as kill_group,
            ):
                expected = asyncio.CancelledError if isinstance(error, asyncio.CancelledError) else PlatformFailure
                with self.assertRaises(expected):
                    await _run_plugin_update_step(
                        "npm", "run", "build", label="前端构建", timeout_seconds=1,
                    )
            kill_group.assert_called_once_with(123, signal.SIGKILL)
            self.assertEqual(process.wait.await_count, 2)

        with patch(
            "plugins.manager_suite.management.asyncio.create_subprocess_exec",
            AsyncMock(side_effect=FileNotFoundError()),
        ), self.assertRaises(PlatformFailure):
            await _run_plugin_update_step(
                "npm", "run", "build", label="前端构建", timeout_seconds=1,
            )

    async def test_pull_failure_does_not_schedule_restart(self) -> None:
        processes = [self.process(), self.process(1)]
        with (
            patch(
                "plugins.manager_suite.management.asyncio.create_subprocess_exec",
                AsyncMock(side_effect=processes),
            ),
            patch(
                "plugins.manager_suite.management.asyncio.create_task",
            ) as create_task,
        ):
            with self.assertRaises(PlatformFailure):
                await handle_update_plugin(
                    SimpleNamespace(),
                    SimpleNamespace(),
                    SimpleNamespace(),
                )

        create_task.assert_not_called()

    async def test_dependency_sync_failure_does_not_schedule_restart(self) -> None:
        processes = [self.process(), self.process(), self.process(1)]
        with (
            patch(
                "plugins.manager_suite.management.asyncio.create_subprocess_exec",
                AsyncMock(side_effect=processes),
            ),
            patch(
                "plugins.manager_suite.management.asyncio.create_task",
            ) as create_task,
        ):
            with self.assertRaises(PlatformFailure):
                await handle_update_plugin(
                    SimpleNamespace(),
                    SimpleNamespace(),
                    SimpleNamespace(),
                )

        create_task.assert_not_called()

    async def test_notifies_owner_after_new_process_connects(self) -> None:
        messages = {
            "restart": "插件重启完成。",
            "update": "插件更新并重启完成。",
        }
        for action, message in messages.items():
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                marker = Path(directory) / "restart.json"
                marker.write_text(
                    json.dumps({"action": action, "pid": 122}),
                    encoding="utf-8",
                )
                bot = SimpleNamespace()
                with (
                    patch(
                        "plugins.manager_suite.management.RESTART_NOTIFICATION_PATH",
                        marker,
                    ),
                    patch(
                        "plugins.manager_suite.management.os.getpid",
                        return_value=123,
                    ),
                    patch(
                        "plugins.manager_suite.management.send_owner_alert",
                        AsyncMock(),
                    ) as send_alert,
                ):
                    await notify_plugin_restart_completed(bot)

                send_alert.assert_awaited_once_with(bot, message)
                self.assertFalse(marker.exists())

    async def test_update_notification_lists_changed_plugin_versions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "restart.json"
            marker.write_text(
                json.dumps(
                    {
                        "action": "update",
                        "pid": 122,
                        "previous_versions": {
                            "manager_suite": "0.31.0",
                            "request_manager": "0.1.1",
                            "call_admin": "0.3.0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            bot = SimpleNamespace()
            with (
                patch("plugins.manager_suite.management.RESTART_NOTIFICATION_PATH", marker),
                patch("plugins.manager_suite.management.os.getpid", return_value=123),
                patch(
                    "plugins.manager_suite.management.PLUGIN_VERSIONS",
                    {
                        "manager_suite": "0.31.2",
                        "request_manager": "0.1.1",
                        "call_admin": "0.3.1",
                    },
                ),
                patch(
                    "plugins.manager_suite.management.send_owner_alert",
                    AsyncMock(),
                ) as send_alert,
            ):
                await notify_plugin_restart_completed(bot)

            send_alert.assert_awaited_once()
            notification = send_alert.await_args.args[1]
            self.assertIn("manager_suite v0.31.0 -> v0.31.2", notification)
            self.assertIn("call_admin v0.3.0 -> v0.3.1", notification)
            self.assertFalse(marker.exists())

    async def test_does_not_notify_before_process_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "restart.json"
            marker.write_text(
                json.dumps({"action": "restart", "pid": 123}),
                encoding="utf-8",
            )
            with (
                patch(
                    "plugins.manager_suite.management.RESTART_NOTIFICATION_PATH",
                    marker,
                ),
                patch(
                    "plugins.manager_suite.management.os.getpid",
                    return_value=123,
                ),
                patch(
                    "plugins.manager_suite.management.send_owner_alert",
                    AsyncMock(),
                ) as send_alert,
            ):
                await notify_plugin_restart_completed(SimpleNamespace())

            send_alert.assert_not_awaited()
            self.assertTrue(marker.exists())


class RuntimeSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_website_alert_settings_persist_load_reset_and_validate(self) -> None:
        config = make_website_config()
        settings = RuntimeSettings()
        settings.register("manager", config)
        values = {
            "website_operations_alerts_enabled": ("关", False),
            "website_status_alerts_enabled": ("关", False),
            "website_failure_alert_delay_seconds": ("1800", 1800),
        }
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "settings.sqlite3")
            await database.initialize()
            with patch("plugins.bot_core.runtime_config.store", database):
                for key, (value, expected) in values.items():
                    spec = await settings.set(f"manager.{key}", value, actor_id=2000)
                    self.assertFalse(spec.restart_required)
                    self.assertEqual(getattr(config, key), expected)
                restored = make_website_config()
                reloaded = RuntimeSettings()
                reloaded.register("manager", restored)
                await reloaded.load()
                for key, (_, expected) in values.items():
                    self.assertEqual(getattr(restored, key), expected)
                    await settings.reset(f"manager.{key}", actor_id=2000)
                    self.assertEqual(getattr(config, key), getattr(make_website_config(), key))
                self.assertEqual(await database.list_runtime_settings(), [])
        for key, invalid in (
            ("website_operations_alerts_enabled", "未知"),
            ("website_status_alerts_enabled", "未知"),
            ("website_failure_alert_delay_seconds", "-1"),
            ("website_failure_alert_delay_seconds", "86401"),
        ):
            with self.subTest(key=key, value=invalid), self.assertRaises(InputError):
                settings.parse(f"manager.{key}", invalid)

    def test_website_alert_setting_commands_and_help_permissions(self) -> None:
        for key, value in (
            ("website_operations_alerts_enabled", "关"),
            ("website_status_alerts_enabled", "关"),
            ("website_failure_alert_delay_seconds", "1800"),
        ):
            for prefix in ("配置 设置", "配置设置"):
                parsed = parse_flat_command(
                    f"{prefix} manager.{key} {value}", chat_group_id=1000,
                    management_group_id=1000, managed_group_ids={2101},
                )
                self.assertEqual(parsed.spec.handler, "runtime_config")
                self.assertEqual(parsed.arguments, f"设置 manager.{key} {value}")
            self.assertIn(key, build_help_text("owner", management_entry=True, topic="配置"))
            for role in ("super_admin", "owner_admin", "admin", "member"):
                self.assertNotIn(key, build_help_text(role, management_entry=True, topic="配置"))
        self.assertIsNone(parse_flat_command(
            "配置排行榜", chat_group_id=1000, management_group_id=1000, managed_group_ids={2101},
        ))
        self.assertEqual(HELP_CATEGORY_BY_WORD["配置"], "Bot与网站服务")
        self.assertIn("配置", build_help_text("owner", management_entry=True, topic="Bot与网站服务"))

    async def test_recent_speech_default_is_runtime_configurable(self) -> None:
        config = Config(management_group_id=1000, owner_user_id=2000)
        settings = RuntimeSettings()
        settings.register("manager", config)
        with patch("plugins.bot_core.runtime_config.store", SimpleNamespace(
            set_runtime_setting=AsyncMock(),
        )):
            await settings.set("manager.recent_speech_default_count", "35", actor_id=2001)
        self.assertEqual(config.recent_speech_default_count, 35)
        with self.assertRaises(InputError):
            settings.parse("manager.recent_speech_default_count", "101")

    async def test_runtime_override_and_reset_restore_environment_default(self) -> None:
        config = Config(
            management_group_id=1_000,
            owner_user_id=2_000,
            message_retention_days=90,
        )
        settings = RuntimeSettings()
        settings.register("manager", config)
        fake_store = SimpleNamespace(
            set_runtime_setting=AsyncMock(),
            delete_runtime_setting=AsyncMock(return_value=True),
            list_runtime_settings=AsyncMock(
                return_value=[
                    {
                        "module": "manager",
                        "key": "message_retention_days",
                        "value": "30",
                    }
                ]
            ),
        )
        with patch("plugins.bot_core.runtime_config.store", fake_store):
            await settings.set(
                "manager.message_retention_days",
                "60",
                actor_id=2_000,
            )
            self.assertEqual(config.message_retention_days, 60)
            await settings.reset(
                "manager.message_retention_days",
                actor_id=2_000,
            )
            self.assertEqual(config.message_retention_days, 90)
            await settings.load()

        self.assertEqual(config.message_retention_days, 30)
        fake_store.set_runtime_setting.assert_awaited_once_with(
            module="manager",
            key="message_retention_days",
            value="60",
            actor_id=2_000,
        )
        fake_store.delete_runtime_setting.assert_awaited_once_with(
            module="manager",
            key="message_retention_days",
        )

    async def test_runtime_setting_rejects_unknown_and_invalid_values(self) -> None:
        settings = RuntimeSettings()
        settings.register(
            "manager",
            Config(management_group_id=1_000, owner_user_id=2_000),
        )
        with self.assertRaises(InputError):
            settings.parse("manager.llm_api_key", "secret")
        with self.assertRaises(InputError):
            settings.parse("manager.message_retention_days", "0")

    async def test_runtime_write_failure_restores_in_memory_value(self) -> None:
        config = Config(
            management_group_id=1_000,
            owner_user_id=2_000,
            message_retention_days=90,
        )
        settings = RuntimeSettings()
        settings.register("manager", config)
        fake_store = SimpleNamespace(
            set_runtime_setting=AsyncMock(side_effect=RuntimeError("write failed")),
            delete_runtime_setting=AsyncMock(side_effect=RuntimeError("write failed")),
        )
        with patch("plugins.bot_core.runtime_config.store", fake_store):
            with self.assertRaises(RuntimeError):
                await settings.set(
                    "manager.message_retention_days",
                    "60",
                    actor_id=2_000,
                )
            self.assertEqual(config.message_retention_days, 90)

            config.message_retention_days = 60
            with self.assertRaises(RuntimeError):
                await settings.reset(
                    "manager.message_retention_days",
                    actor_id=2_000,
                )
            self.assertEqual(config.message_retention_days, 60)



class PluginSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary.name) / "plugins.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    async def test_group_plugins_have_independent_persistent_defaults(self) -> None:
        settings = PluginSettings()
        with patch("plugins.bot_core.plugin_settings.store", self.database):
            await settings.load()
            self.assertEqual(settings.allowed_group_ids(), set())
            self.assertEqual(settings.group_ids("manager_suite"), set())
            await settings.set_group_enabled(
                group_id=2_101,
                enabled=True,
                actor_id=2_000,
            )
            await settings.set_group_enabled(
                group_id=2_102,
                enabled=True,
                actor_id=2_000,
            )
            self.assertEqual(settings.group_ids("manager_suite"), {2_101, 2_102})
            self.assertEqual(settings.group_ids("call_admin"), {2_101, 2_102})
            self.assertEqual(settings.group_ids("operator_guess"), set())

            reload_callback = AsyncMock()
            settings.register_reload("operator_guess", reload_callback)
            await settings.set_enabled(
                plugin="operator_guess",
                group_id=2_101,
                enabled=True,
                actor_id=2_000,
            )
            await settings.set_enabled(
                plugin="manager_suite",
                group_id=2_102,
                enabled=False,
                actor_id=2_000,
            )

            reloaded = PluginSettings()
            await reloaded.load()

        self.assertEqual(reloaded.group_ids("operator_guess"), {2_101})
        self.assertEqual(reloaded.group_ids("manager_suite"), {2_101})
        self.assertEqual(reloaded.group_ids("call_admin"), {2_101, 2_102})
        reload_callback.assert_awaited_once()
        rows = await self.database.list_plugin_group_settings()
        self.assertEqual(len(rows), len(PLUGIN_DEFAULTS) * 2)

    async def test_plugin_cannot_be_enabled_before_group_chat(self) -> None:
        settings = PluginSettings()
        with (
            patch("plugins.bot_core.plugin_settings.store", self.database),
            self.assertRaises(ValueError),
        ):
            await settings.load()
            await settings.set_enabled(
                plugin="operator_guess",
                group_id=2_101,
                enabled=True,
                actor_id=2_000,
            )

    async def test_group_chat_switch_preserves_plugin_selection(self) -> None:
        settings = PluginSettings()
        with patch("plugins.bot_core.plugin_settings.store", self.database):
            await settings.load()
            await settings.set_group_enabled(
                group_id=2_101,
                enabled=True,
                actor_id=2_000,
            )
            await settings.set_enabled(
                plugin="operator_guess",
                group_id=2_101,
                enabled=True,
                actor_id=2_000,
            )
            await settings.set_group_enabled(
                group_id=2_101,
                enabled=False,
                actor_id=2_000,
            )
            self.assertEqual(settings.group_ids("operator_guess"), set())

            await settings.set_group_enabled(
                group_id=2_101,
                enabled=True,
                actor_id=2_000,
            )

        self.assertEqual(settings.group_ids("operator_guess"), {2_101})

    async def test_existing_database_imports_environment_groups_once(self) -> None:
        path = Path(self.temporary.name) / "migration.sqlite3"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations VALUES (?, ?)",
                (MIGRATION_V14, 1),
            )
            connection.execute(
                """
                CREATE TABLE runtime_settings (
                    module TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_by INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(module, key)
                )
                """
            )
            connection.execute(
                "INSERT INTO runtime_settings VALUES (?, ?, ?, ?, ?)",
                ("manager", "managed_group_ids", "[999]", 2_000, 1),
            )

        database = Database(path)
        await database.initialize()
        rows = await database.list_group_chat_settings()
        self.assertEqual(
            {int(row["group_id"]) for row in rows if bool(row["enabled"])},
            {2_101, 2_102},
        )
        self.assertEqual(await database.list_runtime_settings(), [])

        for group_id in (2_101, 2_102):
            await database.set_group_chat_enabled(
                group_id=group_id,
                enabled=False,
                actor_id=2_000,
            )
        await database.initialize()

        self.assertFalse(
            any(bool(row["enabled"]) for row in await database.list_group_chat_settings())
        )


class AdminCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_reply_sender_must_belong_to_current_chat(self) -> None:
        event = SimpleNamespace(
            data=SimpleNamespace(message_scene="group", peer_id=2101),
            reply=None,
        )
        self.assertIsNone(manager_commands._reply_sender_id(event))
        for scene, peer_id, expected in (("group", 2101, 30), ("group", 2102, None), ("friend", 2101, None)):
            with self.subTest(scene=scene, peer_id=peer_id):
                event.reply = SimpleNamespace(message_scene=scene, peer_id=peer_id, sender_id=30)
                self.assertEqual(manager_commands._reply_sender_id(event), expected)

    async def test_help_shows_admin_changes_only_when_bot_is_group_owner(self) -> None:
        parsed = parse_flat_command(
            "帮助 成员与消息管理",
            chat_group_id=2_101,
            management_group_id=1_000,
            managed_group_ids={2_101},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=2_101,
            actor_id=10,
            actor_role="group_owner",
            command=parsed,
            target_group_id=2_101,
            operation_id="HELP-BOT-ROLE",
        )
        get_member = AsyncMock(return_value=SimpleNamespace(role="admin"))
        bot = SimpleNamespace(self_id="99", get_group_member_info=get_member)

        with patch(
            "plugins.manager_suite.management.store.get_group_setting",
            AsyncMock(return_value=None),
        ):
            admin_help = await handle_help(bot, SimpleNamespace(), ctx)
            get_member.return_value = SimpleNamespace(role="owner")
            owner_help = await handle_help(bot, SimpleNamespace(), ctx)

        self.assertNotIn("设管", admin_help)
        self.assertNotIn("撤管", admin_help)
        self.assertIn("设管", owner_help)
        self.assertIn("撤管", owner_help)

    async def test_help_shows_title_requests_only_when_target_group_allows_them(self) -> None:
        settings = {
            2_101: {"title_request_enabled": 1},
            2_102: {"title_request_enabled": 0},
        }
        bot = SimpleNamespace(
            self_id="99",
            get_group_member_info=AsyncMock(return_value=SimpleNamespace(role="owner")),
        )
        with (
            patch("plugins.manager_suite.management.store.get_group_setting",
                  AsyncMock(side_effect=settings.get)),
            patch.object(plugin_settings, "is_enabled", return_value=True),
        ):
            for role in ("admin", "group_owner"):
                for management_entry in (False, True):
                    for group_id in (2_101, 2_102, 2_103, None):
                        if group_id is None and not management_entry:
                            continue
                        for topic in ("", "群聊求助与头衔", "申请头衔"):
                            with self.subTest(role=role, management_entry=management_entry,
                                              group_id=group_id, topic=topic):
                                prefix = f"{group_id} " if management_entry and group_id else ""
                                parsed = parse_flat_command(
                                    f"{prefix}帮助 {topic}".strip(),
                                    chat_group_id=1_000 if management_entry else group_id,
                                    management_group_id=1_000,
                                    managed_group_ids={2_101, 2_102, 2_103},
                                )
                                assert parsed not in {None, "confirm"}
                                ctx = CommandContext(
                                    bot_id=99,
                                    chat_group_id=1_000 if management_entry else group_id,
                                    actor_id=10,
                                    actor_role=role,
                                    command=parsed,
                                    target_group_id=parsed.target_group_id,
                                    operation_id="HELP-TITLE-REQUEST",
                                )
                                text = await handle_help(bot, SimpleNamespace(), ctx)
                                if group_id == 2_101:
                                    self.assertIn("申请头衔", text)
                                    self.assertNotIn("没有找到分类或命令", text)
                                    if topic:
                                        self.assertIn("群主开放申请", text)
                                elif topic == "申请头衔":
                                    self.assertIn("没有找到分类或命令：申请头衔", text)
                                else:
                                    self.assertNotIn("申请头衔", text)
                                if role == "group_owner" and topic != "申请头衔":
                                    self.assertIn("头衔申请", text)

    async def test_help_filters_plugins_by_target_group(self) -> None:
        def context(group_id: int, command: str = "帮助 猜干员游戏") -> CommandContext:
            parsed = parse_flat_command(
                command,
                chat_group_id=group_id,
                management_group_id=1_000,
                managed_group_ids={2_101, 2_102},
            )
            assert parsed not in {None, "confirm"}
            return CommandContext(
                bot_id=99,
                chat_group_id=group_id,
                actor_id=20,
                actor_role="admin",
                command=parsed,
                target_group_id=group_id,
                operation_id=f"HELP-{group_id}",
            )

        def enabled(plugin: str, group_id: int) -> bool:
            return plugin == "manager_suite" or (
                plugin == "operator_guess" and group_id == 2_101
            )

        with (
            patch.object(plugin_settings, "is_enabled", side_effect=enabled),
            patch("plugins.manager_suite.management.store.get_group_setting",
                  AsyncMock(return_value=None)),
        ):
            enabled_help = await handle_help(
                SimpleNamespace(), SimpleNamespace(), context(2_101)
            )
            disabled_help = await handle_help(
                SimpleNamespace(), SimpleNamespace(), context(2_102)
            )
            disabled_menu = await handle_help(
                SimpleNamespace(), SimpleNamespace(), context(2_102, "帮助")
            )

        self.assertIn("@Bot 猜干员：", enabled_help)
        self.assertNotIn("猜干员成员开始", disabled_help)
        self.assertNotIn("猜干员游戏", disabled_menu)

    async def test_help_filters_website_status_to_notification_groups(self) -> None:
        def context(group_id: int) -> CommandContext:
            parsed = parse_flat_command(
                "帮助 Bot与网站服务",
                chat_group_id=group_id,
                management_group_id=1_000,
                managed_group_ids={2_101, 2_102},
            )
            assert parsed not in {None, "confirm"}
            return CommandContext(
                bot_id=99,
                chat_group_id=group_id,
                actor_id=20,
                actor_role="admin",
                command=parsed,
                target_group_id=group_id,
                operation_id=f"HELP-WEBSITE-{group_id}",
            )

        config = plugin_config.model_copy(update={
            "website_notifications_enabled": True,
            "website_notification_group_ids": {2_101},
        })
        with (
            patch("plugins.manager_suite.management.plugin_config", config),
            patch.object(plugin_settings, "is_enabled", return_value=True),
            patch("plugins.manager_suite.management.store.get_group_setting",
                  AsyncMock(return_value=None)),
        ):
            available = await handle_help(
                SimpleNamespace(), SimpleNamespace(), context(2_101)
            )
            unavailable = await handle_help(
                SimpleNamespace(), SimpleNamespace(), context(2_102)
            )
        self.assertIn("@Bot 网站状态：", available)
        self.assertIn("@Bot 服务状态：", available)
        self.assertIn("@Bot 管理后台：", unavailable)
        self.assertNotIn("@Bot 网站状态", unavailable)
        self.assertNotIn("@Bot 服务状态", unavailable)

    async def test_disabled_manager_suite_group_ignores_commands(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 3,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "状态"}},
                    ],
                },
            }
        )
        bot = SimpleNamespace(self_id="99", send=AsyncMock())
        with (
            patch.object(
                manager_commands.response_blocks,
                "allows_response",
                AsyncMock(return_value=True),
            ),
            patch.object(
                manager_commands.plugin_settings,
                "is_enabled",
                return_value=False,
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        bot.send.assert_not_awaited()

    async def test_owner_can_confirm_group_chat_for_new_group(self) -> None:
        parsed = parse_flat_command(
            "配置 群聊 3101 开",
            chat_group_id=1_000,
            management_group_id=1_000,
            managed_group_ids=set(),
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=1_000,
            actor_id=2_000,
            actor_role="owner",
            command=parsed,
            target_group_id=None,
            operation_id="GROUP-CONFIG",
        )
        fake_store = SimpleNamespace(
            record_audit=AsyncMock(),
            update_audit=AsyncMock(),
        )
        set_group_enabled = AsyncMock()
        confirmations.clear_all()
        with (
            patch("plugins.manager_suite.management.store", fake_store),
            patch.object(plugin_settings, "set_group_enabled", set_group_enabled),
            patch.object(
                permissions,
                "require_role",
                AsyncMock(return_value="owner"),
            ),
        ):
            await handle_runtime_config(
                SimpleNamespace(),
                SimpleNamespace(),
                ctx,
            )
            draft = confirmations.pop(99, 1_000, 2_000)
            assert draft is not None
            await execute_confirmation(
                SimpleNamespace(),
                SimpleNamespace(),
                draft,
            )

        self.assertEqual(draft.target_group_id, 3_101)
        set_group_enabled.assert_awaited_once_with(
            group_id=3_101,
            enabled=True,
            actor_id=2_000,
        )

    async def test_owner_can_confirm_plugin_for_alias_group(self) -> None:
        parsed = parse_flat_command(
            "配置 插件 二群 PRTS 难度 开",
            chat_group_id=1_000,
            management_group_id=1_000,
            managed_group_ids={2_101, 2_102},
            aliases={"二群": 2_102},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=1_000,
            actor_id=2_000,
            actor_role="owner",
            command=parsed,
            target_group_id=None,
            operation_id="PLUGIN-CONFIG",
        )
        fake_store = SimpleNamespace(
            record_audit=AsyncMock(),
            update_audit=AsyncMock(),
        )
        set_enabled = AsyncMock()
        confirmations.clear_all()
        with (
            patch("plugins.manager_suite.management.store", fake_store),
            patch.object(
                permissions,
                "alias_map",
                AsyncMock(return_value={"二群": 2_102}),
            ),
            patch.object(
                plugin_settings,
                "allowed_group_ids",
                return_value={2_101, 2_102},
            ),
            patch.object(plugin_settings, "is_group_enabled", return_value=True),
            patch.object(plugin_settings, "set_enabled", set_enabled),
            patch.object(
                permissions,
                "require_role",
                AsyncMock(return_value="owner"),
            ),
        ):
            await handle_runtime_config(
                SimpleNamespace(),
                SimpleNamespace(),
                ctx,
            )
            draft = confirmations.pop(99, 1_000, 2_000)
            assert draft is not None
            await execute_confirmation(
                SimpleNamespace(),
                SimpleNamespace(),
                draft,
            )

        self.assertEqual(draft.target_group_id, 2_102)
        set_enabled.assert_awaited_once_with(
            plugin="prts_difficulty",
            group_id=2_102,
            enabled=True,
            actor_id=2_000,
        )

    async def test_qa_conversation_consumes_group_message_without_mention(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 4,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "text", "data": {"text": "答案文字"}},
                    ],
                },
            }
        )
        bot = SimpleNamespace(self_id="99", send=AsyncMock())

        with (
            patch.object(
                manager_commands,
                "consume_qa_conversation",
                new=AsyncMock(return_value="已记录答案内容"),
            ) as consume,
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(),
            ) as execute,
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        consume.assert_awaited_once_with(
            bot,
            event,
            chat_group_id=2_101,
            actor_id=20,
        )
        execute.assert_not_awaited()
        bot.send.assert_awaited_once()
        self.assertTrue(bot_command_handled(event))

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

    async def test_warning_collects_multiple_target_mentions(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 6,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "警告"}},
                        {"type": "mention", "data": {"user_id": 30}},
                        {"type": "mention", "data": {"user_id": 31}},
                        {"type": "text", "data": {"text": "广告"}},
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
        self.assertEqual(context.command.arguments, "广告")
        self.assertEqual(context.mentions, (30, 31))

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

    async def test_group_member_role_from_event_bypasses_failed_role_lookup(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 7,
                    "sender_id": 2_000,
                    "time": 1,
                    "group_member": {
                        "user_id": 2_000,
                        "nickname": "主人",
                        "sex": "unknown",
                        "group_id": 2_101,
                        "card": "",
                        "title": "",
                        "level": 0,
                        "role": "owner",
                        "join_time": 0,
                        "last_sent_time": 0,
                    },
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "警告 30 广告"}},
                    ],
                },
            }
        )

        class GroupBot:
            self_id = "99"

            async def get_group_member_info(self, **_kwargs):
                raise AssertionError("event role should avoid the live role lookup")

            async def send(self, *_args) -> None:
                return None

        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ),
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(return_value="已处理"),
            ) as execute,
        ):
            await manager_commands.handle_admin_command(GroupBot(), event, {})

        self.assertEqual(execute.call_args.args[2].actor_role, "owner")

    async def test_management_member_gets_primary_group_admin_role(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 1_000,
                    "message_seq": 7,
                    "sender_id": 30,
                    "time": 1,
                    "group_member": {
                        "user_id": 30,
                        "nickname": "成员",
                        "sex": "unknown",
                        "group_id": 1_000,
                        "card": "",
                        "title": "",
                        "level": 0,
                        "role": "member",
                        "join_time": 0,
                        "last_sent_time": 0,
                    },
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "2101 帮助"}},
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
            ) as require_role,
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(return_value="已处理"),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        self.assertEqual(
            require_role.await_args.kwargs["known_role"],
            "admin",
        )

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
                        {
                            "type": "text",
                            "data": {
                                "text": "2101 警告 30,31 2026年8月22日"
                            },
                        }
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
            ) as require_role,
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
        self.assertEqual(context.target_group_id, 2_101)
        self.assertEqual(context.command.arguments, "30,31 2026年8月22日")
        self.assertTrue(context.parameters["private_chat"])
        require_role.assert_awaited_once_with(
            bot,
            user_id=2_000,
            minimum_role="admin",
            group_id=2_101,
        )

    async def test_blacklist_dispatches_without_target_group_from_management_entries(
        self,
    ) -> None:
        management_event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 1_000,
                    "message_seq": 8,
                    "sender_id": 2_000,
                    "time": 1,
                    "group_member": {
                        "user_id": 2_000,
                        "nickname": "主人",
                        "sex": "unknown",
                        "group_id": 1_000,
                        "card": "",
                        "title": "",
                        "level": 0,
                        "role": "owner",
                        "join_time": 0,
                        "last_sent_time": 0,
                    },
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "拉黑 30 广告"}},
                    ],
                },
            }
        )
        private_event = FriendMessageEvent.model_validate(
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
                        {"type": "text", "data": {"text": "拉黑 30 广告"}}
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
                "role_for_management_entry",
                new=AsyncMock(return_value="owner"),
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
            await manager_commands.handle_admin_command(bot, management_event, {})
            await manager_commands.handle_admin_command(bot, private_event, {})

        self.assertEqual(execute.await_count, 2)
        management_ctx = execute.await_args_list[0].args[2]
        private_ctx = execute.await_args_list[1].args[2]
        for context in (management_ctx, private_ctx):
            self.assertEqual(context.command.spec.handler, "blacklist_add")
            self.assertEqual(context.command.arguments, "30 广告")
            self.assertTrue(context.command.is_management_entry)
            self.assertIsNone(context.target_group_id)
        self.assertFalse(management_ctx.parameters["private_chat"])
        self.assertTrue(private_ctx.parameters["private_chat"])

    async def test_management_group_checks_actor_role_in_management_group(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 1_000,
                    "message_seq": 8,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {
                            "type": "text",
                            "data": {
                                "text": "2101 警告 30,31 2026年8月22日"
                            },
                        },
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
            ) as require_role,
            patch.object(
                manager_commands,
                "execute_command",
                new=AsyncMock(return_value="已处理"),
            ) as execute,
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        context = execute.call_args.args[2]
        self.assertEqual(context.target_group_id, 2_101)
        self.assertEqual(context.command.arguments, "30,31 2026年8月22日")
        require_role.assert_awaited_once_with(
            bot,
            user_id=20,
            minimum_role="admin",
            group_id=1_000,
        )

    async def test_private_file_message_is_ignored(self) -> None:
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
                        {
                            "type": "file",
                            "data": {
                                "file_id": "report",
                                "file_name": "analysis.md",
                                "file_size": 123,
                            },
                        }
                    ],
                },
            }
        )

        class PrivateBot:
            self_id = "99"

            async def send(self, *_args) -> None:
                raise AssertionError("private file events must be ignored")

        with (
            patch.object(
                manager_commands.permissions,
                "alias_map",
                new=AsyncMock(return_value={}),
            ) as alias_map,
            patch.object(
                manager_commands.permissions,
                "can_use_help_hint",
                new=AsyncMock(return_value=True),
            ) as can_use_help_hint,
        ):
            await manager_commands.handle_admin_command(PrivateBot(), event, {})

        alias_map.assert_not_awaited()
        can_use_help_hint.assert_not_awaited()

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

    async def test_website_status_handled_event_attr_skips_group_command(
        self,
    ) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2_101,
                    "message_seq": 10,
                    "sender_id": 30,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "状态"}},
                    ],
                },
            }
        )
        setattr(event, "_website_status_handled", True)

        class GroupBot:
            self_id = "99"

            async def send(self, *_args) -> None:
                raise AssertionError("website status must not run as group status")

        with patch.object(
            manager_commands.permissions,
            "alias_map",
            new=AsyncMock(return_value={}),
        ) as alias_map:
            await manager_commands.handle_admin_command(GroupBot(), event, {})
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
        self.assertEqual(len(bot.sent), 1)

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
            patch(
                "plugins.manager_suite.qa.qa_trigger_will_respond",
                new=AsyncMock(return_value=False),
            ),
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
            patch(
                "plugins.manager_suite.qa.qa_trigger_will_respond",
                new=AsyncMock(return_value=False),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][0].type, "mention")
        self.assertEqual(bot.sent[0][0].data, {"user_id": 20})

    async def test_qa_response_suppresses_unrecognized_group_hint(self) -> None:
        event = GroupMessageEvent.model_validate(
            {
                "time": 1,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2101,
                    "message_seq": 11,
                    "sender_id": 20,
                    "time": 1,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 99}},
                        {"type": "text", "data": {"text": "新主题 maa 用不了？"}},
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
            patch(
                "plugins.manager_suite.qa.qa_trigger_will_respond",
                new=AsyncMock(return_value=True),
            ),
        ):
            await manager_commands.handle_admin_command(bot, event, {})

        self.assertEqual(bot.sent, [])

class PermissionHintCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_super_admin_command_skips_group_lookups(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        bot = SimpleNamespace(
            get_group_member_info=AsyncMock(),
            get_group_member_list=AsyncMock(),
        )
        with self.assertRaises(PermissionDenied):
            await service.require_role(
                bot, user_id=30, minimum_role="super_admin", group_id=None
            )
        bot.get_group_member_info.assert_not_awaited()
        bot.get_group_member_list.assert_not_awaited()

    async def test_batch_roles_use_one_cached_member_list(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset({2_001})
        bot = SimpleNamespace(
            get_group_member_info=AsyncMock(),
            get_group_member_list=AsyncMock(
                return_value=[
                    SimpleNamespace(user_id=30, role="member"),
                    SimpleNamespace(user_id=31, role="admin"),
                ]
            ),
        )

        roles = await service.roles_for_group(
            bot, (30, 31, 2_000, 2_001, 32), 2_101
        )

        self.assertEqual(
            roles,
            {30: "member", 31: "admin", 2_000: "owner", 2_001: "super_admin"},
        )
        bot.get_group_member_list.assert_awaited_once_with(
            group_id=2_101, no_cache=False
        )
        bot.get_group_member_info.assert_not_awaited()

    async def test_batch_roles_fall_back_to_individual_info(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        bot = SimpleNamespace(
            get_group_member_info=AsyncMock(
                side_effect=[
                    SimpleNamespace(user_id=30, role="member"),
                    SimpleNamespace(user_id=31, role="admin"),
                ]
            ),
            get_group_member_list=AsyncMock(side_effect=RuntimeError("list failed")),
        )

        self.assertEqual(
            await service.roles_for_group(bot, (30, 31), 2_101),
            {30: "member", 31: "admin"},
        )
        self.assertEqual(bot.get_group_member_info.await_count, 2)

    async def test_role_lookup_uses_cached_member_list_on_info_failure(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        bot = SimpleNamespace(self_id="99")
        bot.get_group_member_info = AsyncMock(side_effect=RuntimeError("info failed"))
        bot.get_group_member_list = AsyncMock(
            return_value=[SimpleNamespace(user_id=30, role="owner")]
        )

        role = await service.role_for_group(bot, 30, 2_101)

        self.assertEqual(role, "group_owner")
        bot.get_group_member_info.assert_awaited_once_with(
            group_id=2_101,
            user_id=30,
            no_cache=False,
        )
        bot.get_group_member_list.assert_awaited_once_with(
            group_id=2_101,
            no_cache=False,
        )

    async def test_role_lookup_uses_platform_cache_on_success(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        bot = SimpleNamespace(
            get_group_member_info=AsyncMock(
                return_value=SimpleNamespace(user_id=30, role="admin")
            ),
            get_group_member_list=AsyncMock(),
        )

        self.assertEqual(await service.role_for_group(bot, 30, 2101), "admin")
        bot.get_group_member_info.assert_awaited_once_with(
            group_id=2101, user_id=30, no_cache=False
        )
        bot.get_group_member_list.assert_not_awaited()

    async def test_role_lookup_can_require_fresh_membership(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        bot = SimpleNamespace(
            get_group_member_info=AsyncMock(side_effect=RuntimeError("info failed")),
            get_group_member_list=AsyncMock(
                return_value=[SimpleNamespace(user_id=30, role="admin")]
            ),
        )

        self.assertEqual(
            await service.role_for_group(bot, 30, 2101, no_cache=True), "admin"
        )
        bot.get_group_member_info.assert_awaited_once_with(
            group_id=2101, user_id=30, no_cache=True
        )
        bot.get_group_member_list.assert_awaited_once_with(
            group_id=2101, no_cache=True
        )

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

    async def test_management_entry_promotes_only_primary_targets(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        service._management_group_assignments = {2101: 7, 2102: 8}
        service._primary_management_group_id = 7
        bot = SimpleNamespace(self_id="99")

        self.assertEqual(
            await service.role_for_management_entry(
                bot,
                30,
                target_group_id=2101,
                known_role="member",
            ),
            "admin",
        )
        self.assertEqual(
            await service.role_for_management_entry(
                bot,
                30,
                target_group_id=2102,
                known_role="member",
            ),
            "member",
        )

    async def test_management_entry_help_hint_is_available_to_members(self) -> None:
        service = PermissionService()
        service._initialized = True
        service._super_admins = frozenset()
        bot = SimpleNamespace(self_id="99")
        with patch.object(
            service,
            "role_for_group",
            AsyncMock(return_value="member"),
        ):
            self.assertTrue(
                await service.can_use_help_hint(
                    bot,
                    user_id=30,
                    group_id=1_000,
                    management_entry=True,
                )
            )
            self.assertFalse(
                await service.can_use_help_hint(
                    bot,
                    user_id=30,
                    group_id=2_101,
                )
            )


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

    async def test_fetch_member_speech_filters_group_sender_and_recalled(self) -> None:
        for seq, group, sender in ((1, 2101, 123), (2, 2101, 123),
                                   (3, 2101, 456), (4, 2102, 123),
                                   (5, 2101, 123)):
            await self.database.save_message(
                bot_id=99, group_id=group, sender_id=sender,
                message_seq=seq, event_time=seq, plaintext=str(seq),
                segments_json=json.dumps([{"type": "text", "data": {"text": str(seq)}}]),
            )
        await self.database.mark_recalled(group_id=2101, message_seq=2, operator_id=99)
        rows = await self.database.fetch_member_speech(
            group_id=2101, sender_id=123, limit=2,
        )
        self.assertEqual([row["plaintext"] for row in rows], ["1", "5"])

    async def test_member_cleanup_reason_persists_latest_reason_per_group_member(self) -> None:
        self.assertIsNone(await self.database.get_member_cleanup_reason(2101, 30))
        await self.database.record_member_cleanup(
            group_id=2101, user_id=30, reason="至少 60 天未发言且群等级 ≤ 10",
        )
        await self.database.record_member_cleanup(
            group_id=2102, user_id=30, reason="至少 90 天未发言且群等级 ≤ 5",
        )
        await self.database.record_member_cleanup(
            group_id=2101, user_id=30, reason="至少 30 天未发言且群等级 ≤ 0",
        )
        restarted = Database(self.database.path)
        await restarted.initialize()
        self.assertEqual(
            await restarted.get_member_cleanup_reason(2101, 30),
            "至少 30 天未发言且群等级 ≤ 0",
        )
        self.assertEqual(
            await restarted.get_member_cleanup_reason(2102, 30),
            "至少 90 天未发言且群等级 ≤ 5",
        )
        self.assertIsNone(await restarted.get_member_cleanup_reason(2101, 31))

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
                "website_feed_state",
                "website_notification_events",
                "website_notification_deliveries",
                "group_chat_settings",
                "plugin_group_settings",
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
            {
                "welcome_text",
                "welcome_enabled",
                "risk_strength",
                "risk_mute_minutes",
                "risk_action_min_score",
                "risk_punish_forbidden_words",
                "risk_kick_reject_add_request",
            }
            <= group_setting_columns
        )
        settings = await self.database.get_global_settings()
        self.assertEqual(settings["forbidden_sync_enabled"], 0)
        self.assertEqual(settings["welcome_enabled"], 0)
        self.assertIn("0006_website_notifications", migrations)
        self.assertIn("0008_primary_management_group", migrations)
        self.assertIn("0011_group_welcome_overrides", migrations)
        self.assertIn(MIGRATION_V14, migrations)
        self.assertIn(MIGRATION_V15, migrations)
        self.assertIn(MIGRATION_V17, migrations)
        self.assertIn(MIGRATION_V18, migrations)
        self.assertIn("0021_member_cleanup_records", migrations)
        self.assertIn("member_cleanup_records", tables)
        self.assertEqual(
            int((await self.database.get_primary_management_group())["id"]),
            DEFAULT_MANAGEMENT_GROUP_ID,
        )

    async def test_risk_moderation_settings_persist_per_group(self) -> None:
        await self.database.set_risk_moderation_setting(
            group_id=2101,
            strength="strict",
            mute_minutes=30,
            action_min_score=12,
            punish_forbidden_words=False,
            kick_reject_add_request=True,
        )
        settings = await self.database.list_risk_moderation_settings()
        self.assertEqual(
            settings[2101],
            {
                "group_id": 2101,
                "risk_strength": "strict",
                "risk_mute_minutes": 30,
                "risk_action_min_score": 12,
                "risk_punish_forbidden_words": 0,
                "risk_kick_reject_add_request": 1,
            },
        )

    async def test_website_event_ingestion_is_atomic_and_idempotent(self) -> None:
        self.assertIsNone(await self.database.get_website_feed_cursor())
        self.assertTrue(
            await self.database.initialize_website_feed_cursor(
                "0", initialized_at=10
            )
        )
        self.assertFalse(
            await self.database.initialize_website_feed_cursor(
                "99", initialized_at=11
            )
        )

        event = make_website_event()
        inserted = await self.database.ingest_website_event_page(
            expected_cursor="0",
            next_cursor="1",
            events=[event],
            group_ids={2_101, 2_102},
            received_at=20,
        )
        self.assertEqual(inserted, 1)
        self.assertEqual(await self.database.get_website_feed_cursor(), "1")

        inserted = await self.database.ingest_website_event_page(
            expected_cursor="1",
            next_cursor="2",
            events=[event],
            group_ids={2_101, 2_102, 2_103},
            received_at=21,
        )
        self.assertEqual(inserted, 0)
        self.assertEqual(await self.database.get_website_feed_cursor(), "2")
        self.assertIsNone(
            await self.database.get_website_delivery("announcement:1", 2_103)
        )

        changed = {**event, "title": "被篡改的标题"}
        with self.assertRaises(ValueError):
            await self.database.ingest_website_event_page(
                expected_cursor="2",
                next_cursor="3",
                events=[changed],
                group_ids={2_101, 2_102},
                received_at=22,
            )
        self.assertEqual(await self.database.get_website_feed_cursor(), "2")

    async def test_website_deliveries_keep_per_group_order(self) -> None:
        await self.database.initialize_website_feed_cursor("0", initialized_at=10)
        release = make_website_event(
            "release:v1",
            event_type="release.published",
            title="正式版",
            version="v1",
        )
        await self.database.ingest_website_event_page(
            expected_cursor="0",
            next_cursor="2",
            events=[make_website_event(), release],
            group_ids={2_101, 2_102},
            received_at=20,
        )

        ready = await self.database.list_ready_website_deliveries(now=100)
        self.assertEqual(
            [(row["event_id"], row["group_id"]) for row in ready],
            [("announcement:1", 2_101), ("announcement:1", 2_102)],
        )
        attempts = await self.database.mark_website_delivery_failed(
            event_id="announcement:1",
            group_id=2_101,
            next_attempt_at=200,
            error="RuntimeError",
        )
        self.assertEqual(attempts, 1)
        await self.database.mark_website_delivery_sent(
            event_id="announcement:1", group_id=2_102, sent_at=101
        )
        ready = await self.database.list_ready_website_deliveries(now=100)
        self.assertEqual(
            [(row["event_id"], row["group_id"]) for row in ready],
            [("release:v1", 2_102)],
        )

        cancelled = await self.database.cancel_website_deliveries_outside_groups(
            {2_102}, cancelled_at=110
        )
        self.assertEqual(cancelled, 2)
        delivery = await self.database.get_website_delivery(
            "announcement:1", 2_101
        )
        assert delivery is not None
        self.assertEqual(delivery["status"], "cancelled")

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

    async def test_messages_support_batch_insert(self) -> None:
        await self.database.save_messages(
            [
                {
                    "bot_id": 99,
                    "group_id": 20,
                    "sender_id": 10,
                    "message_seq": sequence,
                    "event_time": 100 + sequence,
                    "plaintext": f"message {sequence}",
                    "segments_json": "[]",
                }
                for sequence in (1, 2)
            ]
        )

        recent = await self.database.fetch_recent_messages(
            group_id=20,
            before_message_seq=3,
            limit=10,
        )

        self.assertEqual([row["message_seq"] for row in recent], [2, 1])

    async def test_runtime_settings_persist_and_reset(self) -> None:
        await self.database.set_runtime_setting(
            module="manager",
            key="message_retention_days",
            value="30",
            actor_id=2_000,
        )

        rows = await self.database.list_runtime_settings("manager")
        self.assertEqual(rows[0]["value"], "30")
        self.assertEqual(rows[0]["updated_by"], 2_000)
        self.assertTrue(
            await self.database.delete_runtime_setting(
                module="manager",
                key="message_retention_days",
            )
        )
        self.assertEqual(await self.database.list_runtime_settings(), [])

    async def test_archive_writer_batches_queued_messages(self) -> None:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        store = SimpleNamespace(save_archive_batch=AsyncMock())
        with (
            patch.object(manager_archive, "archive_queue", queue),
            patch.object(manager_archive, "store", store),
            patch.object(manager_archive.asyncio, "sleep", AsyncMock()),
        ):
            await queue.put({"message_seq": 1})
            await queue.put({"message_seq": 2})
            task = asyncio.create_task(manager_archive.archive_writer_loop())
            await queue.join()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        store.save_archive_batch.assert_awaited_once()
        self.assertEqual(len(store.save_archive_batch.await_args.args[0]), 2)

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

    async def test_global_violation_history_orders_and_filters_active_records(self) -> None:
        ids = []
        with patch("plugins.bot_core.database.time.time", return_value=100):
            for group_id, user_id in ((2102, 30), (2101, 30), (2102, 31)):
                ids.append(await self.database.add_violation(
                    group_id=group_id, user_id=user_id, issuer_id=20,
                    issuer_role="admin", reason=str(group_id),
                ))
        self.assertEqual(await self.database.count_active_violations(user_id=30), 2)
        self.assertEqual([row["id"] for row in await self.database.list_violations(user_id=30)], ids[1::-1])
        first = await self.database.list_violations(user_id=30, oldest_first=True, limit=1)
        self.assertEqual(first[0]["id"], ids[0])
        self.assertEqual([row["id"] for row in await self.database.list_violations(
            group_id=2101, user_id=30,
        )], [ids[1]])
        await self.database.revoke_violations([ids[0]], revoked_by=20)
        first = await self.database.list_violations(user_id=30, oldest_first=True, limit=1)
        self.assertEqual(first[0]["id"], ids[1])
        self.assertEqual(await self.database.count_active_violations(user_id=30), 1)
        self.assertEqual(len(await self.database.list_violations(user_id=30, active_only=False)), 2)
        await self.database.initialize()
        self.assertEqual(await self.database.count_active_violations(user_id=30), 1)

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
        with self.assertRaises(ValueError):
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
                connection.execute(
                    "SELECT COUNT(*) FROM global_blacklist"
                ).fetchone()[0],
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


class WebsiteNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(
            Path(self.temp_directory.name) / "website-notifications.sqlite3"
        )
        await self.database.initialize()
        self.config = make_website_config()

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    async def test_first_poll_tails_feed_then_ingests_new_event(self) -> None:
        markdown = "    缩进代码\n\n## 更新\n\n- **重点**\n\n```json\n\t{}\n```\n" + "正文" * 2400 + "\n尾部标记\n"
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            cursor = request.url.params["cursor"]
            if cursor == "latest":
                return httpx.Response(
                    200,
                    json={
                        "schema_version": 1,
                        "events": [],
                        "next_cursor": "5",
                        "has_more": False,
                    },
                )
            if cursor == "5":
                return httpx.Response(
                    200,
                    json={
                        "schema_version": 1,
                        "events": [
                            {
                                "id": "announcement:1",
                                "type": "announcement.published",
                                "title": "服务升级公告",
                                "summary": "改善稳定性。",
                                "markdown": markdown,
                                "url": "https://example.com/announcements/1",
                                "published_at": "2025-08-04T08:36:40Z",
                                "version": None,
                            }
                        ],
                        "next_cursor": "6",
                        "has_more": True,
                    },
                )
            self.assertEqual(cursor, "6")
            return httpx.Response(
                200,
                json={
                    "schema_version": 1,
                    "events": [
                        {
                            "id": "release:v1",
                            "type": "release.published",
                            "title": "正式版",
                            "summary": "新功能",
                            "url": "https://example.com/changelog/v1",
                            "published_at": "2025-08-04T09:00:00Z",
                            "version": "v1",
                        }
                    ],
                    "next_cursor": "7",
                    "has_more": False,
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            self.assertFalse(await service.poll_once())
            self.assertEqual(await self.database.get_website_feed_cursor(), "5")
            self.assertEqual(
                await self.database.list_ready_website_deliveries(
                    now=int(time.time()) + 1
                ),
                [],
            )

            self.assertTrue(await service.poll_once())
            self.assertFalse(await service.poll_once())

        self.assertEqual(await self.database.get_website_feed_cursor(), "7")
        restored = Database(self.database.path)
        await restored.initialize()
        rows = await restored.list_ready_website_deliveries(now=int(time.time()) + 1)
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["markdown"], markdown)
            self.assertEqual(format_website_notification_markdown(row), "# 服务升级公告\n\n" + markdown)
        delivery = await self.database.get_website_delivery(
            "announcement:1", 2_101
        )
        self.assertIsNotNone(delivery)
        self.assertIsNotNone(
            await self.database.get_website_delivery("release:v1", 2_102)
        )
        self.assertEqual(len(requests), 3)
        self.assertEqual(
            requests[0].headers["Authorization"], f"Bearer {'x' * 32}"
        )
        self.assertEqual(requests[0].url.params["limit"], "100")

    async def test_markdown_migration_preserves_pending_events_and_cursor(self) -> None:
        await self.database.initialize_website_feed_cursor("0", initialized_at=10)
        await self.database.ingest_website_event_page(
            expected_cursor="0", next_cursor="1", events=[make_website_event()],
            group_ids={2_101}, received_at=20,
        )
        with sqlite3.connect(self.database.path) as connection:
            connection.execute("ALTER TABLE website_notification_events DROP COLUMN markdown")
            connection.execute("DELETE FROM schema_migrations WHERE version = '0022_website_notification_markdown'")
        restored = Database(self.database.path)
        await restored.initialize()
        await restored.initialize()
        rows = await restored.list_ready_website_deliveries(now=30)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["markdown"])
        self.assertIn("本次升级将改善稳定性。", format_website_notification_markdown(rows[0]))
        self.assertEqual(await restored.get_website_feed_cursor(), "1")
        delivery = await restored.get_website_delivery("announcement:1", 2_101)
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["attempts"], 0)

    async def test_status_api_is_validated_without_sending_event_token(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/api/status":
                return httpx.Response(
                    200,
                    json={
                        "generated_at": "2026-08-15T10:00:00Z",
                        "status": "congested",
                        "queue": {
                            "queued": 6,
                            "running": 3,
                            "queue_limit": 200,
                            "worker_concurrency": 3,
                            "worker_instances": 1,
                        },
                        "incidents": [
                            {
                                "title": "任务排队延迟",
                                "impact": "minor",
                                "status": "investigating",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "schema_version": 1,
                    "events": [],
                    "next_cursor": "5",
                    "has_more": False,
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            status = await service.fetch_status()
            await service.fetch_page("latest")

        self.assertEqual(status.status, "congested")
        self.assertNotIn("Authorization", requests[0].headers)
        self.assertEqual(
            requests[1].headers["Authorization"], f"Bearer {'x' * 32}"
        )

    async def test_status_monitor_alerts_once_and_announces_recovery(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500))
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            service.fetch_status = AsyncMock(
                side_effect=[
                    make_website_status("unavailable"),
                    make_website_status("unavailable"),
                    make_website_status("unavailable"),
                    make_website_status("unavailable"),
                    make_website_status("available"),
                    make_website_status("available"),
                ]
            )
            bot = SimpleNamespace(send_group_message=AsyncMock())
            with patch(
                "plugins.manager_suite.website_notifications.get_active_bot",
                return_value=bot,
            ):
                for _ in range(2):
                    await service.monitor_status_once()
                    bot.send_group_message.assert_not_awaited()
                await service.monitor_status_once()
                self.assertEqual(bot.send_group_message.await_count, 2)
                await service.monitor_status_once()
                self.assertEqual(bot.send_group_message.await_count, 2)
                await service.monitor_status_once()
                await service.monitor_status_once()

        self.assertEqual(bot.send_group_message.await_count, 4)
        self.assertEqual(service.status_alerted_group_ids, set())

    async def test_status_transport_failures_never_announce_an_outage(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500))
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            service.fetch_status = AsyncMock(
                side_effect=WebsiteStatusError("ConnectError")
            )
            bot = SimpleNamespace(send_group_message=AsyncMock())
            with patch(
                "plugins.manager_suite.website_notifications.get_active_bot",
                return_value=bot,
            ):
                for _ in range(10):
                    self.assertIsNone(await service.monitor_status_once())
                service.fetch_status.side_effect = None
                service.fetch_status.return_value = make_website_status("available")
                await service.monitor_status_once()

        bot.send_group_message.assert_not_awaited()
        self.assertEqual(service.status_failures, 0)

    async def test_status_monitor_requires_consecutive_confirmed_outages(self) -> None:
        unavailable = make_website_status("unavailable")
        error = WebsiteStatusError("ConnectError")
        async with httpx.AsyncClient() as client:
            for healthy_status in ("available", "scaling", "busy", "congested", "overloaded"):
                with self.subTest(status=healthy_status):
                    healthy = make_website_status(healthy_status)
                    service = WebsiteNotificationService(self.config, self.database, client)
                    service.fetch_status = AsyncMock(side_effect=[
                        unavailable, unavailable, healthy,
                        unavailable, error, unavailable, unavailable, error,
                        unavailable, unavailable, unavailable, error, healthy, healthy,
                    ])
                    bot = SimpleNamespace(send_group_message=AsyncMock())
                    with patch.object(website_notifications, "get_active_bot", return_value=bot):
                        for _ in range(10):
                            await service.monitor_status_once()
                            bot.send_group_message.assert_not_awaited()
                        await service.monitor_status_once()
                        self.assertEqual(bot.send_group_message.await_count, 2)
                        await service.monitor_status_once()
                        self.assertEqual(bot.send_group_message.await_count, 2)
                        await service.monitor_status_once()
                        await service.monitor_status_once()
                        self.assertEqual(bot.send_group_message.await_count, 4)
                        self.assertEqual(service.status_failures, 0)
                        self.assertEqual(service.status_alerted_group_ids, set())

    async def test_disabling_status_alerts_clears_pending_recovery(self) -> None:
        async with httpx.AsyncClient() as client:
            service = WebsiteNotificationService(self.config, self.database, client)
            service.fetch_status = AsyncMock(return_value=make_website_status("unavailable"))
            bot = SimpleNamespace(send_group_message=AsyncMock())
            with patch.object(website_notifications, "get_active_bot", return_value=bot):
                for _ in range(3):
                    await service.monitor_status_once()
                self.assertEqual(bot.send_group_message.await_count, 2)
                self.config.website_status_alerts_enabled = False
                for _ in range(4):
                    await service.monitor_status_once()
                self.assertEqual(service.status_failures, 0)
                self.assertEqual(service.status_alerted_group_ids, set())
                service.fetch_status.return_value = make_website_status("available")
                await service.monitor_status_once()
                self.config.website_status_alerts_enabled = True
                await service.monitor_status_once()
                self.assertEqual(bot.send_group_message.await_count, 2)
                service.fetch_status.return_value = make_website_status("unavailable")
                for _ in range(2):
                    await service.monitor_status_once()
                self.assertEqual(bot.send_group_message.await_count, 2)
                await service.monitor_status_once()
                self.assertEqual(bot.send_group_message.await_count, 4)

    def test_notification_group_status_message_matching(self) -> None:
        plain = SimpleNamespace(
            get_plaintext=lambda: "状态",
            original_message=(),
            reply=None,
        )
        self.assertFalse(matches_website_status_request(99, plain))
        direct = SimpleNamespace(
            get_plaintext=lambda: "网站 状态",
            original_message=(),
            reply=None,
        )
        self.assertTrue(matches_website_status_request(99, direct))
        mentioned = SimpleNamespace(
            get_plaintext=lambda: "状态",
            original_message=(
                SimpleNamespace(type="mention", data={"user_id": 99}),
            ),
            reply=None,
        )
        self.assertFalse(matches_website_status_request(99, mentioned))
        service = SimpleNamespace(
            get_plaintext=lambda: "服务 状态",
            original_message=(),
            reply=None,
        )
        self.assertTrue(matches_website_status_request(99, service))
        unrelated = SimpleNamespace(
            get_plaintext=lambda: "网站状态怎么样",
            original_message=(),
            reply=None,
        )
        self.assertFalse(matches_website_status_request(99, unrelated))

    async def test_notification_group_status_message_calls_status_api(self) -> None:
        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=2_101),
            get_plaintext=lambda: "网站状态",
            get_user_id=lambda: "3_000",
            original_message=(),
            reply=None,
        )
        bot = SimpleNamespace(self_id="99", send=AsyncMock())
        service = SimpleNamespace(
            fetch_status=AsyncMock(return_value=make_website_status("busy"))
        )
        with (
            patch.object(website_notifications, "plugin_config", self.config),
            patch.object(
                website_notifications,
                "website_notification_service",
                service,
            ),
        ):
            await website_notifications.handle_website_status_command(bot, event)

        service.fetch_status.assert_awaited_once_with()
        bot.send.assert_awaited_once()
        self.assertTrue(getattr(event, "_website_status_handled"))
        self.assertTrue(bot_command_handled(event))
        message = bot.send.await_args.args[1]
        self.assertTrue(message["image"])
        self.assertEqual(message[0].type, "mention")

    async def test_feed_errors_are_sanitized_and_honor_retry_after(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params["cursor"] == "0":
                return httpx.Response(429, headers={"Retry-After": "120"})
            return httpx.Response(
                200,
                json={
                    "schema_version": 2,
                    "events": [],
                    "next_cursor": "1",
                    "has_more": False,
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            with self.assertRaises(WebsiteFeedError) as caught:
                await service.fetch_page("0")
            self.assertEqual(caught.exception.reason, "HTTP 429")
            self.assertEqual(caught.exception.retry_after, 120)
            with self.assertRaises(WebsiteFeedError) as caught:
                await service.fetch_page("1")
            self.assertEqual(caught.exception.reason, "invalid response payload")

    async def test_feed_rejects_numeric_published_timestamp(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "schema_version": 1,
                    "events": [
                        {
                            "id": "announcement:1",
                            "type": "announcement.published",
                            "title": "公告",
                            "summary": None,
                            "url": "https://example.com/announcements/1",
                            "published_at": 1_754_296_600,
                            "version": None,
                        }
                    ],
                    "next_cursor": "1",
                    "has_more": False,
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            with self.assertRaises(WebsiteFeedError) as caught:
                await service.fetch_page("0")
            self.assertEqual(caught.exception.reason, "invalid response payload")

    async def test_partial_group_failure_retries_only_that_group(self) -> None:
        await self.database.initialize_website_feed_cursor("0", initialized_at=10)
        await self.database.ingest_website_event_page(
            expected_cursor="0",
            next_cursor="2",
            events=[
                make_website_event(),
                make_website_event(
                    "release:v1",
                    event_type="release.published",
                    title="正式版",
                    summary="新功能",
                    version="v1",
                ),
            ],
            group_ids={2_101, 2_102},
            received_at=20,
        )

        class Bot:
            def __init__(self) -> None:
                self.failed = False
                self.messages: list[dict[str, object]] = []

            async def send_group_message(self, **kwargs: object) -> None:
                if kwargs["group_id"] == 2_101 and not self.failed:
                    self.failed = True
                    raise RuntimeError("send failed")
                self.messages.append(kwargs)

        bot = Bot()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(500)
            )
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            with (
                patch(
                    "plugins.manager_suite.website_notifications.get_active_bot",
                    return_value=bot,
                ),
                patch(
                    "plugins.manager_suite.website_notifications._backoff",
                    return_value=30,
                ),
            ):
                self.assertEqual(await service.deliver_once(), 1)
                self.assertEqual(await service.deliver_once(), 1)

        self.assertEqual(
            [message["group_id"] for message in bot.messages],
            [2_102, 2_102],
        )
        failed = await self.database.get_website_delivery(
            "announcement:1", 2_101
        )
        sent = await self.database.get_website_delivery("release:v1", 2_102)
        assert failed is not None and sent is not None
        self.assertEqual(failed["status"], "pending")
        self.assertEqual(failed["attempts"], 1)
        self.assertEqual(sent["status"], "sent")

    def test_notification_markdown_styles_plain_releases_and_preserves_markdown(self) -> None:
        event = {
            "event_type": "release.published",
            "title": "正式版 [v1]",
            "summary": "新增批量操作\n\n修复登录异常",
        }
        self.assertEqual(
            format_website_notification_markdown(event),
            "# 正式版 \\[v1\\]\n\n## 更新内容\n\n"
            "### 新增\n\n- 新增批量操作\n\n### 修复\n\n- 修复登录异常",
        )
        for summary in (
            "## 新功能\n\n- 批量操作\n- 下载加速",
            "**新增**批量操作\n\n**修复**登录异常",
            "| 功能 | 说明 |\n| --- | --- |\n| 下载 | 加速 |",
            "```json\n{\"enabled\": true}\n```",
            "## 新功能\n\n- **新增**：批量操作；下载加速\n- 修复登录异常",
            "说明：`first; second`；[更新详情](https://example.com/a;b)",
        ):
            for event_type in ("announcement.published", "release.published"):
                with self.subTest(summary=summary, event_type=event_type):
                    markdown = format_website_notification_markdown(
                        {**event, "event_type": event_type, "summary": summary}
                    )
                    self.assertTrue(markdown.endswith("\n\n" + summary))
        for summary in (None, "", " \n "):
            with self.subTest(summary=summary):
                self.assertEqual(
                    format_website_notification_markdown({**event, "summary": summary}),
                    "# 正式版 \\[v1\\]",
                )

    def test_full_markdown_takes_precedence_without_truncation_or_rewriting(self) -> None:
        event = make_website_event()
        event["published_at"] = "2025-08-04T08:36:40Z"
        for markdown in ("a" * 5000, "    缩进代码\n\n新增：保持原文；不自动拆分\n"):
            with self.subTest(markdown=markdown[:20]):
                parsed = website_notifications.WebsiteEvent.model_validate({**event, "markdown": markdown})
                record = {**parsed.as_database_record(), "event_type": parsed.type}
                self.assertEqual(format_website_notification_markdown(record), "# 服务升级公告\n\n" + markdown)
        for markdown in ("a" * 5001, "bad\x00content"):
            with self.subTest(markdown=markdown[:20]), self.assertRaises(ValueError):
                website_notifications.WebsiteEvent.model_validate({**event, "markdown": markdown})
        for markdown in (None, "", " \n "):
            parsed = website_notifications.WebsiteEvent.model_validate({**event, "markdown": markdown})
            self.assertIsNone(parsed.markdown)
            self.assertIn("本次升级将改善稳定性。", format_website_notification_markdown({**parsed.as_database_record(), "event_type": parsed.type}))

    def test_plain_notifications_split_semicolons_and_group_categories(self) -> None:
        cases = [
            (
                "新增：批量操作；下载加速;修复：登录异常；通知丢失",
                "### 新增\n\n- 批量操作\n- 下载加速\n\n"
                "### 修复\n\n- 登录异常\n- 通知丢失",
            ),
            (
                "新增批量操作；优化下载速度;修复登录异常；新增通知订阅",
                "### 新增\n\n- 新增批量操作\n- 新增通知订阅\n\n"
                "### 优化\n\n- 优化下载速度\n\n### 修复\n\n- 修复登录异常",
            ),
            (
                "【排班功能】\n支持多档案；增加历史记录\n【账号安全】登录保护;设备管理",
                "### 排班功能\n\n- 支持多档案\n- 增加历史记录\n\n"
                "### 账号安全\n\n- 登录保护\n- 设备管理",
            ),
            (
                "维护说明；;\n  服务升级 ; \n升级完成\n",
                "- 维护说明\n- 服务升级\n- 升级完成",
            ),
            (
                "排班功能: 多档案；导出记录；账号安全：登录保护；排班功能：任务重试",
                "### 排班功能\n\n- 多档案\n- 导出记录\n- 任务重试\n\n"
                "### 账号安全\n\n- 登录保护",
            ),
        ]
        for event_type in ("announcement.published", "release.published"):
            for summary, expected in cases:
                with self.subTest(event_type=event_type, summary=summary):
                    markdown = format_website_notification_markdown({
                        "event_type": event_type, "title": "重要更新", "summary": summary,
                    })
                    prefix = "# 重要更新\n\n"
                    if event_type == "release.published":
                        prefix += "## 更新内容\n\n"
                    self.assertEqual(markdown, prefix + expected)
                    self.assertNotIn("；", markdown)
                    self.assertNotIn(";", markdown)

    async def test_notifications_send_all_png_pages_and_render_once_per_event(self) -> None:
        announcement_markdown = "## 公告内容\n\n" + "**重要内容** " * 80 + "\n\n尾部标记\n"
        release_summary = "\n".join(f"更{i}" for i in range(80))
        announcement = {**make_website_event(summary="纯文本摘要"), "markdown": announcement_markdown}
        announcement["url"] = "https://maatool.com/#announcement-1"
        await self.database.initialize_website_feed_cursor("0", initialized_at=10)
        await self.database.ingest_website_event_page(
            expected_cursor="0",
            next_cursor="2",
            events=[
                announcement,
                make_website_event(
                    "release:v1", event_type="release.published",
                    title="正式版", summary=release_summary, version="v1",
                ),
            ],
            group_ids={2_101, 2_102},
            received_at=20,
        )
        restored = Database(self.database.path)
        await restored.initialize()
        bot = SimpleNamespace(send_group_message=AsyncMock())
        async with httpx.AsyncClient() as client:
            service = WebsiteNotificationService(self.config, restored, client)
            with (
                patch.object(website_notifications, "get_active_bot", return_value=bot),
                patch.object(service, "_build_message", wraps=service._build_message) as build,
                patch(
                    "plugins.bot_core.messages.render_markdown_to_pngs",
                    wraps=render_markdown_to_pngs,
                ) as render,
            ):
                self.assertEqual(await service.deliver_once(), 2)
                self.assertEqual(await service.deliver_once(), 2)
                self.assertEqual(await service.deliver_once(), 0)

        self.assertEqual(build.await_count, 2)
        self.assertEqual(render.call_count, 2)
        self.assertEqual(render.call_args_list[0].args[0], "# 服务升级公告\n\n" + announcement_markdown)
        self.assertIn("- 更0", render.call_args_list[1].args[0])
        self.assertNotIn("- 更79", render.call_args_list[1].args[0])
        self.assertTrue(render.call_args_list[1].args[0].endswith(website_notifications.SUMMARY_TRUNCATION_SUFFIX))
        for render_call in render.call_args_list:
            self.assertFalse(render_call.args[1].parent.exists())
            self.assertEqual(render_call.kwargs["font_path"], self.config.analysis_report_font_path)
        for send_call in bot.send_group_message.await_args_list:
            message = send_call.kwargs["message"]
            self.assertEqual(message[0].type, "text")
            self.assertTrue(message["image"])
            text = message.extract_plain_text()
            if "https://example.com/changelog/v1" in text:
                self.assertNotIn("更0", text)
                self.assertGreater(len(message["image"]), 1)
            else:
                self.assertIn("https://maatool.com/v2?section=announcements#announcement-1", text)
                self.assertNotIn("重要内容", text)
            for segment in message["image"]:
                uri = segment.data["uri"]
                self.assertTrue(uri.startswith("base64://"))
                with Image.open(io.BytesIO(base64.b64decode(uri.removeprefix("base64://")))) as image:
                    self.assertEqual(image.format, "PNG")
                    self.assertLessEqual(image.height, 4096)
        self.assertEqual(await restored.list_ready_website_deliveries(now=int(time.time()) + 1), [])

    async def test_render_failure_falls_back_to_text_and_retries_failed_group(self) -> None:
        await self.database.initialize_website_feed_cursor("0", initialized_at=10)
        await self.database.ingest_website_event_page(
            expected_cursor="0", next_cursor="1",
            events=[make_website_event(summary="公告 " * 120)],
            group_ids={2_101, 2_102}, received_at=20,
        )
        bot = SimpleNamespace(send_group_message=AsyncMock(side_effect=[RuntimeError(), None, None]))
        async with httpx.AsyncClient() as client:
            service = WebsiteNotificationService(self.config, self.database, client)
            with (
                patch.object(website_notifications, "get_active_bot", return_value=bot),
                patch("plugins.bot_core.messages.render_markdown_to_pngs", side_effect=OSError) as render,
                patch.object(website_notifications, "_backoff", return_value=0),
            ):
                self.assertEqual(await service.deliver_once(), 1)
                self.assertEqual(await service.deliver_once(), 1)
                self.assertEqual(await service.deliver_once(), 0)
        self.assertEqual(render.call_count, 2)
        self.assertEqual(
            [send_call.kwargs["group_id"] for send_call in bot.send_group_message.await_args_list],
            [2_101, 2_102, 2_101],
        )
        for send_call in bot.send_group_message.await_args_list:
            message = send_call.kwargs["message"]
            self.assertEqual([segment.type for segment in message], ["text"])
            self.assertIn(website_notifications.SUMMARY_TRUNCATION_SUFFIX, message.extract_plain_text())
            self.assertIn("https://example.com/announcements/1", message.extract_plain_text())
        self.assertEqual(await self.database.list_ready_website_deliveries(now=int(time.time()) + 1), [])

    async def test_empty_summary_still_sends_a_notification_image(self) -> None:
        async with httpx.AsyncClient() as client:
            service = WebsiteNotificationService(self.config, self.database, client)
            for event_type in ("announcement.published", "release.published"):
                with self.subTest(event_type=event_type):
                    message = await service._build_message({
                        "event_type": event_type, "title": "重要更新", "summary": None,
                        "version": "v1", "url": "https://example.com/updates", "published_at": 1_000,
                    })
                    self.assertEqual([segment.type for segment in message], ["text", "image"])
                    self.assertIn("https://example.com/updates", message.extract_plain_text())

    async def test_feed_failure_alerts_once_and_announces_recovery(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(500)
            )
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            alert = AsyncMock(return_value=True)
            service._try_owner_alert = alert
            with (
                patch.object(website_notifications, "_backoff", return_value=30),
                patch.object(website_notifications, "time", SimpleNamespace(monotonic=lambda: now)),
            ):
                for now in (0, 30, 90, 210, 450, 899):
                    self.assertEqual(await service.record_feed_failure(WebsiteFeedError("HTTP 503")), 30)
                    alert.assert_not_awaited()
                now = 900
                await service.record_feed_failure(WebsiteFeedError("HTTP 503"))
                self.assertEqual(alert.await_count, 1)
                self.assertIn("Bot 到通知接口的访问异常", alert.await_args.args[0])
                self.assertIn("恢复后补发通知", alert.await_args.args[0])
                now = 1800
                await service.record_feed_failure(WebsiteFeedError("HTTP 503"))
                self.assertEqual(alert.await_count, 1)
                await service.record_feed_success()
                self.assertEqual(alert.await_count, 2)
                self.assertFalse(service.feed_alerted)
                self.assertIsNone(service.feed_failure_started_at)
                await service.record_feed_failure(WebsiteFeedError("HTTP 503"))
                self.assertEqual(service.feed_failure_started_at, 1800)
                self.assertEqual(alert.await_count, 2)

    async def test_feed_alert_still_requires_five_failures_and_resets_after_success(self) -> None:
        async with httpx.AsyncClient() as client:
            service = WebsiteNotificationService(self.config, self.database, client)
            service._try_owner_alert = AsyncMock(return_value=True)
            now = 0
            with patch.object(website_notifications, "time", SimpleNamespace(monotonic=lambda: now)):
                await service.record_feed_failure(WebsiteFeedError("HTTP 503"))
                now = 1200
                for _ in range(3):
                    await service.record_feed_failure(WebsiteFeedError("HTTP 503"))
                service._try_owner_alert.assert_not_awaited()
                await service.record_feed_success()
                service._try_owner_alert.assert_not_awaited()
                self.assertIsNone(service.feed_failure_started_at)
                self.config.website_failure_alert_delay_seconds = 0
                for _ in range(5):
                    await service.record_feed_failure(WebsiteFeedError("HTTP 503"))
                service._try_owner_alert.assert_awaited_once()

    async def test_disabling_operations_alerts_keeps_polling_without_recovery_notice(self) -> None:
        async with httpx.AsyncClient() as client:
            service = WebsiteNotificationService(self.config, self.database, client)
            service.feed_alerted = True
            service.feed_alert_failure_count = 5
            self.config.website_operations_alerts_enabled = False
            bot = SimpleNamespace()
            with (
                patch.object(website_notifications, "get_active_bot", return_value=bot),
                patch.object(website_notifications, "send_owner_alert", AsyncMock()) as alert,
            ):
                self.assertFalse(await service._try_owner_alert("投递失败告警"))
                for _ in range(6):
                    delay = await service.record_feed_failure(WebsiteFeedError("HTTP 503", retry_after=600))
                    self.assertGreaterEqual(delay, 600)
                self.assertEqual(service.feed_failures, 6)
                self.assertFalse(service.feed_alerted)
                self.assertEqual(service.feed_alert_failure_count, 0)
                await service.record_feed_success()
                self.config.website_operations_alerts_enabled = True
                await service.record_feed_success()
                alert.assert_not_awaited()

    async def test_operational_alert_uses_owner_private_message(self) -> None:
        bot = object()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(500)
            )
        ) as client:
            service = WebsiteNotificationService(
                self.config, self.database, client
            )
            alert = AsyncMock()
            with (
                patch(
                    "plugins.manager_suite.website_notifications.get_active_bot",
                    return_value=bot,
                ),
                patch(
                    "plugins.manager_suite.website_notifications.send_owner_alert",
                    alert,
                ),
            ):
                self.assertTrue(await service._try_owner_alert("运维告警"))

        alert.assert_awaited_once_with(bot, "运维告警")

    async def test_lifecycle_closes_shared_http_client(self) -> None:
        config = make_website_config()
        fake_store = SimpleNamespace(
            initialize=AsyncMock(),
            cancel_website_deliveries_outside_groups=AsyncMock(return_value=0),
        )
        fake_client = SimpleNamespace(aclose=AsyncMock())
        run = AsyncMock(return_value=None)

        with (
            patch.object(website_notifications, "plugin_config", config),
            patch.object(website_notifications, "store", fake_store),
            patch.object(
                website_notifications.httpx,
                "AsyncClient",
                return_value=fake_client,
            ),
            patch.object(WebsiteNotificationService, "run", run),
        ):
            await website_notifications.start_website_notifications()
            await asyncio.sleep(0)
            self.assertIs(
                website_notifications.website_notification_client,
                fake_client,
            )
            self.assertIsNotNone(
                website_notifications.website_notification_service
            )
            await website_notifications.stop_website_notifications()

        fake_store.initialize.assert_awaited_once()
        fake_store.cancel_website_deliveries_outside_groups.assert_awaited_once_with(
            {2_101, 2_102}
        )
        run.assert_awaited_once()
        fake_client.aclose.assert_awaited_once()
        self.assertIsNone(website_notifications.website_notification_task)
        self.assertIsNone(website_notifications.website_notification_client)
        self.assertIsNone(website_notifications.website_notification_service)

    def test_release_message_compacts_summary_and_keeps_url(self) -> None:
        event = {
            "event_type": "release.published",
            "title": "正式版",
            "summary": "更新 " * 200,
            "url": "https://example.com/changelog/v1",
            "version": "v1",
            "published_at": int(
                datetime(2025, 8, 4, 8, 36, 40, tzinfo=timezone.utc).timestamp()
            ),
        }
        message = format_website_notification(event, "Asia/Shanghai")
        lines = message.splitlines()
        self.assertEqual(len(lines[2]), 300)
        self.assertTrue(lines[2].endswith(website_notifications.SUMMARY_TRUNCATION_SUFFIX))
        self.assertIn(event["url"], message)

    def test_truncation_hint_only_appears_when_summary_exceeds_limit(self) -> None:
        for event_type in ("announcement.published", "release.published"):
            for length in (299, 300, 301):
                with self.subTest(event_type=event_type, length=length):
                    summary = "更" * length
                    event = {
                        "event_type": event_type, "title": "重要更新", "summary": summary,
                        "version": "v1", "url": "https://example.com/updates", "published_at": 1_000,
                    }
                    message = format_website_notification(event, "Asia/Shanghai")
                    displayed = message.splitlines()[2]
                    if length > 300:
                        self.assertEqual(len(displayed), 300)
                        self.assertTrue(displayed.endswith(website_notifications.SUMMARY_TRUNCATION_SUFFIX))
                    else:
                        self.assertEqual(displayed, summary)
                    expected = displayed
                    if length > 300:
                        suffix = website_notifications.SUMMARY_TRUNCATION_SUFFIX
                        expected = displayed.removesuffix(suffix) + "\n\n" + suffix
                    self.assertTrue(format_website_notification_markdown(event).endswith("- " + expected))
                    self.assertIn("https://example.com/updates", message)

    def test_notification_markdown_truncates_summary_without_collapsing_layout(self) -> None:
        prefix = "## 新功能\n\n- **新增**：批量操作\n- "
        summary = prefix + "更新" * 200
        suffix = website_notifications.SUMMARY_TRUNCATION_SUFFIX
        expected = summary[:300 - len(suffix)] + suffix
        for event_type in ("announcement.published", "release.published"):
            with self.subTest(event_type=event_type):
                markdown = format_website_notification_markdown({
                    "event_type": event_type, "title": "重要更新", "summary": summary,
                })
                self.assertTrue(markdown.endswith("\n\n" + expected))
                self.assertEqual(len(expected), 300)
                self.assertIn(prefix, markdown)
                grouped = format_website_notification_markdown({
                    "event_type": event_type, "title": "重要更新",
                    "summary": "新增：批量操作；修复：登录异常；新增：" + "更新" * 200,
                })
                self.assertIn("### 修复\n\n- 登录异常", grouped)
                self.assertTrue(grouped.endswith("\n\n" + suffix))
                self.assertEqual(grouped.count(suffix), 1)




    def test_announcement_links_normalize_legacy_urls_and_preserve_anchors(self) -> None:
        for original, expected in (
            ("https://maatool.com/#announcement-draft_1", "https://maatool.com/v2?section=announcements#announcement-draft_1"),
            ("https://maatool.com/announcements#announcement-popup-2", "https://maatool.com/v2?section=announcements#announcement-popup-2"),
            ("https://maatool.com/announcements", "https://maatool.com/v2?section=announcements"),
            ("https://maatool.com/v2?section=announcements#announcement-popup-2", "https://maatool.com/v2?section=announcements#announcement-popup-2"),
            ("https://example.com/announcements/1", "https://example.com/announcements/1"),
        ):
            with self.subTest(url=original):
                message = format_website_notification({
                    "event_type": "announcement.published", "title": "update",
                    "summary": None, "url": original, "published_at": 1_000,
                }, "Asia/Shanghai")
                self.assertIn(expected, message)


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

    def test_ad_risk_rules_and_history_signals(self) -> None:
        current_time = [1_000.0]
        tracker = BehaviorRiskTracker(clock=lambda: current_time[0])
        text = "悦悦：钕大愿意付出\n悦悦：浏览器搜索就可以找到\n悦悦：688 wc。cc"

        first = tracker.observe(2101, 30, text)
        match = detect_ad_risk(text, first)
        assert match is not None
        self.assertIn("domain", match.signals)
        self.assertIn("lead_phrase", match.signals)
        self.assertFalse(first.repeated)
        self.assertFalse(first.rapid)

        current_time[0] += 1
        second = tracker.observe(2101, 30, text.replace("：", " "))
        self.assertTrue(second.repeated)
        current_time[0] += 1
        third = tracker.observe(2101, 30, text)
        self.assertTrue(third.rapid)
        self.assertIsNone(
            detect_ad_risk("项目资料和网址 example.com", first)
        )

        new_member_risk = assess_member_risk(
            SimpleNamespace(level=20, join_time=950),
            now=1_000,
        )
        self.assertEqual(new_member_risk.score, 2)
        strict_match = detect_ad_risk(
            "项目资料和网址 example.com",
            first,
            new_member_risk,
        )
        assert strict_match is not None
        self.assertIn("new_member_10m", strict_match.signals)
        self.assertIsNone(detect_ad_risk("大家好", first, new_member_risk))

        low_level_risk = assess_member_risk(
            SimpleNamespace(level=1, join_time=1),
            now=100_000,
        )
        self.assertEqual(low_level_risk.score, 1)
        self.assertIsNotNone(
            detect_ad_risk(
                "项目资料和网址 example.com",
                second,
                low_level_risk,
            )
        )
        self.assertEqual(assess_member_risk(SimpleNamespace(), now=1_000).score, 0)

    def test_behavior_risk_detects_coordinated_distribution(self) -> None:
        current_time = [1_000.0]
        tracker = BehaviorRiskTracker(clock=lambda: current_time[0])

        tracker.observe(
            2101,
            30,
            "浏览器搜索 alpha.example",
            new_member=True,
        )
        coordinated = tracker.observe(
            2101,
            31,
            "浏览器搜索 alpha.example",
            new_member=True,
        )
        self.assertTrue(coordinated.cross_sender_domain)
        self.assertTrue(coordinated.coordinated_new_domain)

        cross_group = tracker.observe(
            2102,
            32,
            "浏览器搜索 alpha.example",
        )
        self.assertTrue(cross_group.cross_group_similar)

        tracker.observe(2101, 40, "浏览器搜索 alpha.example 欢迎体验")
        rotation = tracker.observe(2101, 40, "浏览器搜索 beta.example 欢迎体验")
        self.assertTrue(rotation.domain_rotation)

        tracker.mark_left(2101, 50)
        tracker.mark_joined(2101, 50)
        self.assertEqual(tracker.consume_first_message(2101, 50), (True, True))

        tracker.mark_recalled(2101, 60)
        tracker.mark_warned(2101, 60, 2)
        punished = tracker.observe(2101, 60, "再次发送 gamma.example")
        self.assertTrue(punished.recent_recall)
        self.assertEqual(punished.recent_warning_score, 2)
        tracker.mark_warned(2101, 60, 0)
        cleared_warning = tracker.observe(2101, 60, "改发 delta.example")
        self.assertEqual(cleared_warning.recent_warning_score, 0)

        clean_tracker = BehaviorRiskTracker(clock=lambda: current_time[0])
        clean = clean_tracker.observe(2101, 70, "项目资料 docs.example.com")
        self.assertIsNone(
            detect_ad_risk(
                "项目资料 docs.example.com",
                clean,
                forwarded=False,
            )
        )
        structured = clean_tracker.observe(
            2101,
            71,
            "加我，入口一 a.example，入口二 b.example",
        )
        structured_match = detect_ad_risk(
            "加我，入口一 a.example，入口二 b.example",
            structured,
        )
        assert structured_match is not None
        self.assertIn("multiple_domains", structured_match.signals)
        self.assertIn("contact_phrase", structured_match.signals)

        clean_tracker.mark_recalled(2101, 72)
        domain_only = clean_tracker.observe(2101, 72, "项目资料 vx.example")
        domain_only_match = detect_ad_risk("项目资料 vx.example", domain_only)
        assert domain_only_match is not None
        self.assertNotIn("contact_phrase", domain_only_match.signals)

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

    def test_cleanup_messages_hide_redundant_counts_and_keep_exceptions(self) -> None:
        result = GroupScanResult(
            SimpleNamespace(group_id=2101, group_name="测试群", member_count=120), [], 1,
        )
        member = SimpleNamespace(user_id=30)
        for execution, expected, hidden in (
            (CleanupExecutionResult([member], [member], [30], [], 0, {}),
             ("成功 1",), ("失败", "当前符合条件/实际尝试", "跳过", "操作编号")),
            (CleanupExecutionResult([member], [member], [], [(30, "NetworkError")], 0, {}),
             ("失败 1", "失败 QQ：30", "操作编号：CLEANUP"), ("当前符合条件/实际尝试",)),
            (CleanupExecutionResult([member, member], [member], [30], [], 1, {"最低人数限制": 1}),
             ("当前符合条件/实际尝试：2/1", "跳过 最低人数限制：1", "操作编号：CLEANUP"), ("失败 0",)),
            (CleanupExecutionResult([], [], [], [], 0, {"已恢复活跃": 2}),
             ("成功 0", "跳过 已恢复活跃：2", "操作编号：CLEANUP"), ("失败 0",)),
        ):
            with self.subTest(execution=execution):
                message = format_cleanup_execution(
                    result, execution, inactive_days=60, max_level=10, mode="人工", reference="CLEANUP",
                )
                for text in expected:
                    self.assertIn(text, message)
                for text in hidden:
                    self.assertNotIn(text, message)
                self.assertLessEqual(message.count("跳过 最低人数限制"), 1)

    def test_cleanup_preview_keeps_counts_and_leaves_confirmation_to_handler(self) -> None:
        now = 2_000_000_000
        member = SimpleNamespace(
            user_id=30, role="member", level=1, card="", nickname="成员",
            last_sent_time=now - 100 * 86_400, join_time=now - 200 * 86_400,
        )
        result = GroupScanResult(
            SimpleNamespace(group_id=2101, group_name="测试群", member_count=120), [member], now,
        )
        message = format_cleanup_simulation(result, 60, 10)
        self.assertIn("本次可清理人数：1", message)
        self.assertIn("群人数：120 → 119", message)
        self.assertIn("尚未移除任何成员", message)
        self.assertNotIn("@Bot 确认", message)
        for redundant in ("最终候选", "排除：0", "符合未发言条件", "同时满足等级条件"):
            self.assertNotIn(redundant, message)
        protected = format_cleanup_simulation(result, 60, 10, protected_user_ids={30})
        self.assertIn("因角色或保护名单排除：1", protected)
        self.assertIn("本次可清理人数：0", protected)
        self.assertNotIn("候选示例", protected)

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
        self.admin_changes: list[dict[str, object]] = []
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

    async def set_group_member_admin(self, **kwargs):
        self.admin_changes.append(kwargs)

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
            "plugins.bot_core.permissions.store", self.database
        )
        self.permission_store_patch.start()
        permissions._initialized = False
        behavior_risk_tracker.clear()
        self.old_policy_snapshot = policy_cache.snapshot
        self.old_policy_initialized = policy_cache._initialized

    async def asyncTearDown(self) -> None:
        self.permission_store_patch.stop()
        permissions._initialized = False
        behavior_risk_tracker.clear()
        policy_cache.snapshot = self.old_policy_snapshot
        policy_cache._initialized = self.old_policy_initialized
        self.temp_directory.cleanup()

    def context(
        self,
        word: str,
        arguments: str,
        *,
        mentions: tuple[int, ...] = (),
        operation_id: str = "OP",
        reply_seq: int | None = None,
        reply_sender_id: int | None = None,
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
            reply_sender_id=reply_sender_id,
            parameters={"bot_mentioned": True},
        )

    async def test_member_reply_commands_dispatch_spaced_and_compact_forms(self) -> None:
        from nonebot.adapters.milky.bot import _check_at_me, _check_reply

        for seq in range(1, 26):
            await self.database.save_message(
                bot_id=99, group_id=2101, sender_id=30,
                message_seq=seq, event_time=seq,
                plaintext=f"message {seq}", segments_json="[]",
            )
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch("plugins.manager_suite.commands.store", self.database),
            patch.object(permissions, "alias_map", AsyncMock(return_value={})),
            patch.object(plugin_settings, "allowed_group_ids", return_value={2101}),
            patch.object(plugin_settings, "is_enabled", return_value=True),
            patch.object(manager_commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
        ):
            for word, argument, action in (
                ("禁言", "10", "mute"),
                ("警告", "刷屏 请停止", "warn"),
                ("发言", "20", "recent_speech"),
            ):
                for separator in (" ", ""):
                    with self.subTest(word=word, separator=separator):
                        event = GroupMessageEvent.model_validate({
                            "time": 100,
                            "self_id": 99,
                            "data": {
                                "message_scene": "group", "peer_id": 2101,
                                "message_seq": 100, "sender_id": 20, "time": 100,
                                "segments": [
                                    {"type": "reply", "data": {"message_seq": 25}},
                                    {"type": "mention", "data": {"user_id": 30}},
                                    {"type": "text", "data": {"text": " "}},
                                    {"type": "mention", "data": {"user_id": 99}},
                                    {"type": "text", "data": {"text": f"{word}{separator}{argument}"}},
                                ],
                            },
                            "reply": {
                                "message_scene": "group", "peer_id": 2101,
                                "message_seq": 25, "sender_id": 30, "time": 25,
                                "segments": [],
                            },
                        })
                        await _check_reply(SimpleNamespace(get_message=AsyncMock(return_value=event.reply)), event)
                        _check_at_me(self.bot, event)
                        await manager_commands.handle_admin_command(self.bot, event, {})
                        audits = await self.database.list_audit_logs(action=action)
                        self.assertTrue(audits)
                        self.assertTrue(all(row["target_user_id"] == 30 and row["outcome"] == "success" for row in audits))
                        if word == "禁言":
                            self.assertEqual(self.bot.mutes[-1], {
                                "group_id": 2101, "user_id": 30, "duration": 600,
                            })
                        elif word == "警告":
                            warnings = await self.database.list_violations(group_id=2101, user_id=30)
                            self.assertEqual(warnings[0]["reason"], argument)
                        else:
                            forwarded = self.bot.sent[-2]
                            self.assertEqual(forwarded.type, "forward")
                            self.assertEqual(len(forwarded.data["messages"]), 20)
                            self.assertTrue(all(node.user_id == 30 for node in forwarded.data["messages"]))

    async def test_unresolved_reply_does_not_treat_duration_as_member(self) -> None:
        event = GroupMessageEvent.model_validate({
            "time": 100, "self_id": 99,
            "data": {
                "message_scene": "group", "peer_id": 2101,
                "message_seq": 100, "sender_id": 20, "time": 100,
                "segments": [
                    {"type": "reply", "data": {"message_seq": 25}},
                    {"type": "mention", "data": {"user_id": 99}},
                    {"type": "text", "data": {"text": "禁言 10"}},
                ],
            },
        })
        with (
            patch("plugins.manager_suite.commands.store", self.database),
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(permissions, "alias_map", AsyncMock(return_value={})),
            patch.object(plugin_settings, "allowed_group_ids", return_value={2101}),
            patch.object(plugin_settings, "is_enabled", return_value=True),
            patch.object(manager_commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
        ):
            await manager_commands.handle_admin_command(self.bot, event, {})
        self.assertEqual(self.bot.mutes, [])
        self.assertIn("请明确填写 QQ 号或 @成员", str(self.bot.sent[-1]))
        audits = await self.database.list_audit_logs(action="mute")
        self.assertEqual(audits[0]["outcome"], "parameter_error")
        self.assertIsNone(audits[0]["target_user_id"])

    async def test_reply_target_preserves_explicit_targets_and_arguments(self) -> None:
        cases = (
            ("禁言", "", (), (30,), ""),
            ("禁言", "0", (), (30,), "0"),
            ("禁言", "31 15", (), (31,), "15"),
            ("禁言", "15", (31,), (31,), "15"),
            ("禁言", "31,32 15", (), (31, 32), "15"),
            ("禁言", "15", (31, 32), (31, 32), "15"),
            ("警告", "刷屏,广告 请停止", (), (30,), "刷屏,广告 请停止"),
            ("警告", "", (), (30,), ""),
            ("警告", "31", (), (31,), ""),
            ("警告", "31 刷屏", (), (31,), "刷屏"),
            ("警告", "刷屏", (31,), (31,), "刷屏"),
            ("警告", "31,32 刷屏", (), (31, 32), "刷屏"),
            ("警告", "刷屏", (31, 32), (31, 32), "刷屏"),
            ("发言", "", (), (30,), ""),
            ("发言", "20", (), (30,), "20"),
            ("发言", "31 20", (), (31,), "20"),
            ("发言", "20", (31,), (31,), "20"),
        )
        for word, arguments, mentions, expected_targets, remainder in cases:
            with self.subTest(word=word, arguments=arguments, mentions=mentions):
                ctx = self.context(word, arguments, mentions=mentions, reply_seq=25, reply_sender_id=30)
                if word == "发言":
                    self.assertEqual(
                        _member_target(ctx, allow_remainder=True, allow_reply=True),
                        (expected_targets[0], remainder),
                    )
                else:
                    self.assertEqual(
                        _member_targets(ctx, allow_remainder=True, allow_reply=True),
                        (expected_targets, remainder),
                    )
        for word in ("禁言", "警告", "发言"):
            ctx = self.context(word, "31", reply_seq=25, reply_sender_id=99)
            self.assertEqual(
                _member_target(ctx, allow_remainder=True, allow_reply=True),
                (31, ""),
            )

    async def test_reply_targets_reject_ambiguous_contexts_and_keep_role_checks(self) -> None:
        for word, arguments, handler in (
            ("禁言", "10", handle_mute),
            ("警告", "刷屏", handle_warn),
            ("发言", "20", handle_recent_speech),
        ):
            for invalid in ("missing_sender", "unresolved_reply", "management", "private", "other_group", "no_mention"):
                with self.subTest(word=word, invalid=invalid):
                    ctx = self.context(word, arguments, reply_seq=25, reply_sender_id=30)
                    if invalid in {"missing_sender", "unresolved_reply"}:
                        ctx.reply_sender_id = None
                        if invalid == "unresolved_reply":
                            ctx.reply_message_seq = None
                            ctx.parameters["reply_present"] = True
                    elif invalid in {"management", "private"}:
                        ctx.chat_group_id = 1000 if invalid == "management" else -20
                        ctx.command = parse_flat_command(
                            f"2101 {word} {arguments}", chat_group_id=1000,
                            management_group_id=1000, managed_group_ids={2101},
                            is_private=invalid == "private",
                        )
                    elif invalid == "other_group":
                        ctx.target_group_id = 2102
                    else:
                        ctx.parameters["bot_mentioned"] = False
                    with self.assertRaises(InputError):
                        await handler(self.bot, object(), ctx)
            with self.assertRaises(InputError):
                await handler(self.bot, object(), self.context(word, ""))
        for word, handler in (("禁言", handle_mute), ("警告", handle_warn)):
            for target in (20, 10):
                with self.subTest(word=word, protected_target=target), self.assertRaises((InputError, PermissionDenied)):
                    await handler(self.bot, object(), self.context(word, "", reply_seq=25, reply_sender_id=target))
        with self.assertRaises(InputError):
            await handle_kick(self.bot, object(), self.context("踢", "", reply_seq=25, reply_sender_id=30))
        self.assertEqual(self.bot.mutes, [])
        self.assertEqual(self.bot.kicks, [])

    async def test_reply_targets_reject_mixed_duplicate_and_multiple_single_targets(self) -> None:
        for word, arguments in (("禁言", "15"), ("警告", "刷屏")):
            for value, mentions in (
                (f"30,30 {arguments}", ()),
                (arguments, (30, 30)),
                (f"30,31 {arguments}", (32,)),
            ):
                with self.subTest(word=word, value=value, mentions=mentions), self.assertRaises(InputError):
                    _member_targets(
                        self.context(word, value, mentions=mentions, reply_seq=25, reply_sender_id=30),
                        allow_remainder=True, allow_reply=True,
                    )
        for arguments, mentions in (("20", (30, 31)), ("30 20", (31,)), ("30,31 20", ())):
            with self.subTest(arguments=arguments, mentions=mentions), self.assertRaises(InputError):
                await handle_recent_speech(
                    self.bot, object(),
                    self.context("发言", arguments, mentions=mentions, reply_seq=25, reply_sender_id=30),
                )

    async def test_batch_failures_name_members_and_continue(self) -> None:
        self.bot.roles.update({32: "member", 33: "member"})
        for word, handler, method in (
            ("禁言", handle_mute, "set_group_member_mute"),
            ("踢", handle_kick, "kick_group_member"),
        ):
            with (
                self.subTest(word=word),
                patch("plugins.manager_suite.management.store", self.database),
                patch.object(self.bot, method, AsyncMock(side_effect=[RuntimeError(), None, RuntimeError(), None])) as action,
            ):
                result = await handler(self.bot, object(), self.context(word, "30,31,32,33", operation_id=f"FAIL-{word}"))
                self.assertIn("2/4", result)
                self.assertIn("平台拒绝 QQ：30,32", result)
                self.assertEqual([item.kwargs["user_id"] for item in action.await_args_list], [30, 31, 32, 33])
                rows = await self.database.list_audit_logs(operation_id=f"FAIL-{word}")
                self.assertEqual(rows[0]["outcome"], "platform_failure")
                self.assertIn("failed=30,32", rows[0]["detail"])

    async def test_recent_speech_forwards_archived_messages(self) -> None:
        for seq in range(1, 4):
            await self.database.save_message(
                bot_id=99, group_id=2101, sender_id=30,
                message_seq=seq, event_time=1_700_000_000 + seq,
                plaintext=f"message {seq}",
                segments_json=json.dumps([{
                    "type": "text", "data": {"text": f"message {seq}"},
                }]),
            )
        with patch("plugins.manager_suite.management.store", self.database), \
             patch.object(plugin_config, "recent_speech_default_count", 2):
            await handle_recent_speech(
                self.bot, object(), self.context("发言", "30"),
            )
            forwarded = self.bot.sent[-1]
            self.assertEqual(forwarded.type, "forward")
            self.assertEqual(
                [str(node.segments).split("] ")[-1] for node in forwarded.data["messages"]],
                ["message 2", "message 3"],
            )
            self.assertTrue(all(node.user_id == 30 for node in forwarded.data["messages"]))
            await handle_recent_speech(
                self.bot, object(), self.context("发言", "3", mentions=(30,)),
            )
            self.assertEqual(len(self.bot.sent[-1].data["messages"]), 3)
            with self.assertRaises(InputError):
                await handle_recent_speech(
                    self.bot, object(), self.context("发言", "30 101"),
                )
            with self.assertRaises(InputError):
                await handle_recent_speech(
                    self.bot, object(), self.context("发言", "30 2", mentions=(30,)),
                )
            with self.assertRaises(InputError):
                await handle_recent_speech(
                    self.bot, object(), self.context("发言", "30,31"),
                )
            with self.assertRaises(InputError):
                await handle_recent_speech(
                    self.bot, object(), self.context("发言", "", mentions=(30, 31)),
                )
            await handle_recent_speech(
                self.bot, object(), self.context("发言", "31"),
            )

    async def test_recent_speech_resolves_archived_media(self) -> None:
        await self.database.save_message(
            bot_id=99, group_id=2101, sender_id=30,
            message_seq=1, event_time=1_700_000_000, plaintext="[图片]",
            segments_json=json.dumps([{
                "type": "image",
                "data": {"resource_id": "resource", "temp_url": "https://example.org/a.jpg"},
            }]),
        )
        with patch("plugins.manager_suite.management.store", self.database):
            await handle_recent_speech(
                self.bot, object(), self.context("发言", "30 1"),
            )
        node = self.bot.sent[-1].data["messages"][0]
        self.assertEqual(node.segments[1].data["uri"], "https://example.org/a.jpg")

    async def test_recent_speech_setting_updates_default(self) -> None:
        parsed = parse_flat_command(
            "发言设置 35", chat_group_id=1000,
            management_group_id=1000, managed_group_ids={2101},
        )
        ctx = CommandContext(
            bot_id=99, chat_group_id=1000, actor_id=20,
            actor_role="super_admin", command=parsed, target_group_id=None,
            operation_id="OP",
        )
        settings = SimpleNamespace(set=AsyncMock())
        with patch("plugins.manager_suite.management.store", self.database), \
             patch("plugins.manager_suite.management.runtime_settings", settings):
            result = await handle_recent_speech_setting(self.bot, object(), ctx)
        self.assertIn("35", result)
        settings.set.assert_awaited_once_with(
            "manager.recent_speech_default_count", "35", actor_id=20,
        )

    async def test_mute_accepts_qq_mention_default_and_zero(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            await handle_mute(
                self.bot,
                object(),
                self.context("禁言", "30 10", operation_id="M0"),
            )
            self.assertEqual(self.bot.mutes[-1]["user_id"], 30)
            self.assertEqual(self.bot.mutes[-1]["duration"], 600)
            await handle_mute(
                self.bot, object(), self.context("禁言", "", mentions=(30,), operation_id="M1")
            )
            self.assertEqual(self.bot.mutes[-1]["duration"], 600)
            await handle_mute(
                self.bot, object(), self.context("禁言", "0", mentions=(30,), operation_id="M2")
            )
            self.assertEqual(self.bot.mutes[-1]["duration"], 0)

    async def test_admin_changes_require_bot_group_owner_and_revalidate(self) -> None:
        for word, target, handler, is_set in (
            ("设管", "30", handle_set_admin, True),
            ("撤管", "20", handle_unset_admin, False),
        ):
            with self.subTest(word=word):
                ctx = self.context(word, target, operation_id=f"{word}-START")
                ctx.actor_id = 10
                ctx.actor_role = "group_owner"
                self.bot.roles[99] = "admin"
                with (
                    patch("plugins.manager_suite.management.store", self.database),
                    self.assertRaises(PermissionDenied),
                ):
                    await handler(self.bot, object(), ctx)

                self.bot.roles[99] = "owner"
                with patch("plugins.manager_suite.management.store", self.database):
                    await handler(self.bot, object(), ctx)
                    draft = confirmations.pop(99, 2101, 10)
                    assert draft is not None
                    self.bot.roles[99] = "admin"
                    with self.assertRaises(PermissionDenied):
                        await execute_confirmation(self.bot, object(), draft)

                    self.bot.roles[99] = "owner"
                    ctx.operation_id = f"{word}-CONFIRM"
                    await handler(self.bot, object(), ctx)
                    draft = confirmations.pop(99, 2101, 10)
                    assert draft is not None
                    await execute_confirmation(self.bot, object(), draft)

                self.assertEqual(self.bot.admin_changes[-1]["is_set"], is_set)

    async def test_mute_and_kick_accept_multiple_targets(self) -> None:
        self.bot.roles.update({user_id: "member" for user_id in range(32, 38)})
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(
                self.bot,
                "get_group_member_list",
                wraps=self.bot.get_group_member_list,
            ) as members,
            patch.object(
                self.bot,
                "get_group_member_info",
                wraps=self.bot.get_group_member_info,
            ) as info,
        ):
            await handle_mute(
                self.bot,
                object(),
                self.context(
                    "禁言",
                    "15",
                    mentions=(30, 31),
                    operation_id="M-MENTIONS",
                ),
            )
            await handle_mute(
                self.bot,
                object(),
                self.context("禁言", "32,33 20", operation_id="M-QQ"),
            )
            await handle_kick(
                self.bot,
                object(),
                self.context(
                    "踢",
                    "",
                    mentions=(34, 35),
                    operation_id="K-MENTIONS",
                ),
            )
            await handle_kick(
                self.bot,
                object(),
                self.context("踢", "36,37", operation_id="K-QQ"),
            )
            self.assertEqual(members.await_count, 4)
            self.assertTrue(
                all(item.kwargs["no_cache"] is False for item in members.await_args_list)
            )
            info.assert_not_awaited()

        self.assertEqual(
            [row["user_id"] for row in self.bot.mutes[-4:]],
            [30, 31, 32, 33],
        )
        self.assertEqual(
            [row["duration"] for row in self.bot.mutes[-4:]],
            [900, 900, 1200, 1200],
        )
        self.assertEqual(
            [row["user_id"] for row in self.bot.kicks[-4:]],
            [34, 35, 36, 37],
        )

    async def test_group_welcome_overrides_and_restores_inheritance(self) -> None:
        await self.database.update_global_settings(
            welcome_text="分组欢迎",
            welcome_enabled=True,
        )
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(policy_cache, "safe_refresh", AsyncMock()) as refresh,
        ):
            await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "", operation_id="WELCOME-QUERY"),
            )

            await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "本群欢迎", operation_id="WELCOME-TEXT"),
            )
            setting = await self.database.get_group_setting(2101)
            self.assertEqual(setting["welcome_text"], "本群欢迎")
            self.assertEqual(setting["welcome_enabled"], 1)

            await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "关", operation_id="WELCOME-OFF"),
            )
            setting = await self.database.get_group_setting(2101)
            self.assertEqual(setting["welcome_text"], "本群欢迎")
            self.assertEqual(setting["welcome_enabled"], 0)

            await handle_welcome(
                self.bot,
                object(),
                self.context("欢迎", "继承", operation_id="WELCOME-INHERIT"),
            )
            setting = await self.database.get_group_setting(2101)
            self.assertIsNone(setting["welcome_text"])
            self.assertIsNone(setting["welcome_enabled"])

        self.assertEqual(refresh.await_count, 3)

    async def test_risk_settings_update_auxiliary_values_and_reset(self) -> None:
        policy_cache.snapshot = make_policy_snapshot()
        policy_cache._initialized = True

        async def run(arguments: str, operation_id: str) -> str:
            ctx = self.context(
                "风控强度",
                arguments,
                operation_id=operation_id,
            )
            ctx.actor_id = 10
            ctx.actor_role = "group_owner"
            return await handle_risk_settings(self.bot, object(), ctx)

        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch("plugins.manager_suite.policy.store", self.database),
        ):
            await run("", "RISK-QUERY")
            await run("标准", "RISK-STRENGTH")
            await run("禁言分钟 30", "RISK-MUTE")
            await run("处置分数 12", "RISK-SCORE")
            await run("违禁词处置 关", "RISK-WORD")
            await run("踢出拒绝再加 开", "RISK-REJECT")

            setting = await self.database.get_group_setting(2101)
            self.assertEqual(setting["risk_strength"], "standard")
            self.assertEqual(setting["risk_mute_minutes"], 30)
            self.assertEqual(setting["risk_action_min_score"], 12)
            self.assertEqual(setting["risk_punish_forbidden_words"], 0)
            self.assertEqual(setting["risk_kick_reject_add_request"], 1)

            await run("重置", "RISK-RESET")
            setting = await self.database.get_group_setting(2101)
            self.assertEqual(setting["risk_strength"], "loose")
            self.assertEqual(setting["risk_mute_minutes"], 10)
            self.assertEqual(setting["risk_action_min_score"], 7)
            self.assertEqual(setting["risk_punish_forbidden_words"], 1)
            self.assertEqual(setting["risk_kick_reject_add_request"], 0)

    async def test_confirmation_hint_matches_group_or_private_chat(self) -> None:
        for chat_group_id, expected in ((2101, "@Bot 确认"), (-20, "确认")):
            with self.subTest(chat_group_id=chat_group_id):
                ctx = self.context("自动清理", "开 60 10", operation_id=f"CONFIRM-{chat_group_id}")
                ctx.chat_group_id = chat_group_id
                with patch("plugins.manager_suite.management.store", self.database):
                    result = await handle_auto_cleanup(self.bot, object(), ctx)
                self.assertEqual(result.splitlines()[-1], f"请在 120 秒内发送：{expected}")
                self.assertIsNotNone(confirmations.pop(ctx.bot_id, chat_group_id, ctx.actor_id))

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
            await handle_title_request_settings(
                self.bot,
                event,
                owner_context,
            )
            enable_context = self.context(
                "头衔申请",
                "开 等级 20 入群 30 连续 3",
                operation_id="TITLE1",
            )
            enable_context.actor_id = 10
            enable_context.actor_role = "group_owner"
            await handle_title_request_settings(
                self.bot,
                event,
                enable_context,
            )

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
            self.assertIn("热心群友", missing)
            self.assertEqual(self.bot.private_messages, [])

            await self.database.set_title_request_setting(
                group_id=2101,
                enabled=True,
                min_level=18,
                min_join_days=28,
                min_streak_days=2,
            )
            with (
                patch.object(
                    self.bot, "get_group_member_list",
                    wraps=self.bot.get_group_member_list,
                ) as members,
                patch.object(
                    self.bot, "get_group_info",
                    wraps=self.bot.get_group_info,
                ) as group_info,
            ):
                await handle_title_request(
                    self.bot,
                    event,
                    request_context,
                )
                members.assert_awaited_once_with(group_id=2101, no_cache=False)
                group_info.assert_awaited_once_with(group_id=2101, no_cache=False)
        self.assertEqual(self.bot.private_messages[0]["user_id"], 10)
        self.assertIn(request_context.command.arguments, self.bot.private_messages[0]["message"])
        self.assertIn("QQ 群 2101 的成员管理", self.bot.private_messages[0]["message"])
        self.assertIn("为成员 20 设置头衔", self.bot.private_messages[0]["message"])

    async def test_title_request_uses_group_message_member_data(self) -> None:
        now = int(time.time())
        event = GroupMessageEvent.model_validate(
            {
                "time": now,
                "self_id": 99,
                "data": {
                    "message_scene": "group",
                    "peer_id": 2101,
                    "message_seq": 7,
                    "sender_id": 20,
                    "time": now,
                    "group_member": {
                        "user_id": 20,
                        "nickname": "申请人",
                        "sex": "unknown",
                        "group_id": 2101,
                        "card": "",
                        "title": "",
                        "level": 18,
                        "role": "member",
                        "join_time": now - 28 * 86_400,
                        "last_sent_time": 0,
                    },
                    "segments": [{"type": "text", "data": {"text": "申请头衔 热心群友"}}],
                },
            }
        )
        with patch("plugins.manager_suite.management.store", self.database):
            await self.database.set_title_request_setting(
                group_id=2101,
                enabled=True,
                min_level=None,
                min_join_days=None,
                min_streak_days=None,
            )
            with patch.object(
                self.bot,
                "get_group_member_info",
                AsyncMock(side_effect=AssertionError("unnecessary member lookup")),
            ) as lookup:
                await handle_title_request(
                    self.bot,
                    event,
                    self.context("申请头衔", "热心群友", operation_id="TITLE-CACHED"),
                )
            lookup.assert_not_awaited()

    async def test_title_request_rejects_disabled_requests_and_platform_failures(self) -> None:
        ctx = self.context("申请头衔", " 热心群友 ", operation_id="TITLE-ERROR")
        with patch("plugins.manager_suite.management.store", self.database):
            with self.assertRaises(InputError):
                await handle_title_request(self.bot, object(), ctx)
            await self.database.set_title_request_setting(
                group_id=2101,
                enabled=True,
                min_level=None,
                min_join_days=None,
                min_streak_days=None,
            )
            for method in (
                "get_group_member_info",
                "get_group_member_list",
                "send_private_message",
            ):
                with (
                    self.subTest(method=method),
                    patch.object(self.bot, method, AsyncMock(side_effect=RuntimeError("failed"))),
                    self.assertRaises(PlatformFailure),
                ):
                    await handle_title_request(self.bot, object(), ctx)
            with (
                patch.object(self.bot, "get_group_member_list", AsyncMock(return_value=[])),
                self.assertRaises(PlatformFailure),
            ):
                await handle_title_request(self.bot, object(), ctx)
        self.assertEqual(self.bot.private_messages, [])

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
                await handle_title_request(
                    self.bot,
                    event,
                    self.context(
                        "申请头衔",
                        title,
                        operation_id=f"TITLE-LIMIT-{index}",
                    ),
                )

            for title in ("热心活跃老群友", "😀😀😀😀"):
                with self.assertRaises(InputError):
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
            await handle_recall(self.bot, object(), reply)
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
            batch = self.context("撤回", "5", operation_id="R2")
            with patch.object(
                self.bot,
                "get_group_member_info",
                AsyncMock(side_effect=AssertionError("unexpected member lookup")),
            ):
                result = await handle_recall(self.bot, object(), batch)
            self.assertIn("1条平台拒绝", result)
            self.assertIn("平台拒绝 QQ：30", result)
            recalled = await self.database.fetch_recent_messages(
                group_id=2101, before_message_seq=100, limit=20
            )
            remaining = {row["message_seq"] for row in recalled}
            self.assertEqual(remaining, {2})
            self.assertEqual(
                {item["message_seq"] for item in self.bot.recalls[-4:]},
                {1, 3, 4, 5},
            )

    async def test_recall_accepts_multiple_targets(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            for seq, sender in ((11, 30), (12, 31), (13, 32), (14, 33)):
                await self.database.save_message(
                    bot_id=99,
                    group_id=2101,
                    sender_id=sender,
                    message_seq=seq,
                    event_time=seq,
                    plaintext="x",
                    segments_json="[]",
                )
            await handle_recall(
                self.bot,
                object(),
                self.context(
                    "撤回",
                    "1",
                    mentions=(30, 31),
                    operation_id="R-MENTIONS",
                ),
            )
            await handle_recall(
                self.bot,
                object(),
                self.context("撤回", "32,33 1", operation_id="R-QQ"),
            )

        self.assertEqual(
            {row["message_seq"] for row in self.bot.recalls[-4:]},
            {11, 12, 13, 14},
        )

    async def test_recall_skips_member_lookup_even_when_it_is_unavailable(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            await self.database.save_message(
                bot_id=99, group_id=2101, sender_id=30,
                message_seq=11, event_time=11, plaintext="x", segments_json="[]",
            )
            with (
                patch.object(self.bot, "get_group_member_info", AsyncMock()) as info,
                patch.object(self.bot, "get_group_member_list", AsyncMock()) as members,
            ):
                await handle_recall(
                    self.bot, object(),
                    self.context("撤回", "30 1", operation_id="R-DIRECT"),
                )
            info.assert_not_awaited()
            members.assert_not_awaited()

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

    async def test_second_and_later_warnings_kick_without_rejecting_future_request(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            for index in range(1, 4):
                result = await handle_warn(
                    self.bot,
                    object(),
                    self.context(
                        "警告", "广告", mentions=(30,), operation_id=f"W{index}"
                    ),
                )
                self.assertEqual(len(self.bot.kicks), max(0, index - 1))
                if index == 1:
                    self.assertIn("累计警告 1/2", result)
                else:
                    self.assertIn(f"已警告并踢出 30：累计警告 {index} 次", result)
            self.assertTrue(all(not kick["reject_add_request"] for kick in self.bot.kicks))
            self.assertEqual(
                await self.database.count_active_violations(group_id=2101, user_id=30),
                3,
            )
            risk = behavior_risk_tracker.observe(2101, 30, "再次发送 ad.example")
            self.assertEqual(risk.recent_warning_score, 3)

    async def test_second_warning_kick_failure_reminds_current_issuer_in_every_entry(self) -> None:
        self.bot.roles[21] = "admin"
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch("plugins.manager_suite.commands.store", self.database),
            patch.object(permissions, "alias_map", AsyncMock(return_value={})),
            patch.object(plugin_settings, "allowed_group_ids", return_value={2101}),
            patch.object(plugin_settings, "is_enabled", return_value=True),
            patch.object(manager_commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
            patch.object(self.bot, "kick_group_member", AsyncMock(side_effect=PermissionError)) as kick,
            patch("plugins.manager_suite.management.logger.exception"),
        ):
            for scene, chat_id in (("group", 2101), ("group", 1000), ("friend", 21)):
                for separator in (" ", ""):
                    with self.subTest(scene=scene, chat_id=chat_id, separator=separator):
                        user_id = 40 + kick.await_count
                        self.bot.roles[user_id] = "member"
                        first_ctx = self.context(
                            "警告", f"{user_id} 广告", operation_id=f"W-FIRST-{user_id}",
                        )
                        first_ctx.target_group_id = 2102
                        first = await handle_warn(self.bot, object(), first_ctx)
                        self.assertNotIn("手动踢出", first)
                        self.assertEqual(kick.await_count, user_id - 40)
                        prefix = "" if chat_id == 2101 else "2101 "
                        segments = []
                        if scene == "group":
                            segments.append({"type": "mention", "data": {"user_id": 99}})
                        segments.append({
                            "type": "text", "data": {"text": f"{prefix}警告{separator}"},
                        })
                        if separator:
                            segments.append({"type": "text", "data": {"text": f"{user_id} 广告"}})
                        else:
                            segments.extend([
                                {"type": "mention", "data": {"user_id": user_id}},
                                {"type": "text", "data": {"text": "广告"}},
                            ])
                        event_type = GroupMessageEvent if scene == "group" else FriendMessageEvent
                        event = event_type.model_validate({
                            "time": 100, "self_id": 99,
                            "data": {
                                "message_scene": scene, "peer_id": chat_id,
                                "message_seq": 100, "sender_id": 21, "time": 100,
                                "segments": segments,
                            },
                        })
                        await manager_commands.handle_admin_command(self.bot, event, {})
                        reply = self.bot.sent[-1]
                        self.assertIn(f"已警告 {user_id}：累计警告 2 次，自动踢出失败", str(reply))
                        self.assertIn(f"首次警告（{user_id}）：", str(reply))
                        self.assertIn("群：测试群（2102）", str(reply))
                        self.assertIn("原因：广告", str(reply))
                        self.assertIn("请手动踢出该成员", str(reply))
                        self.assertNotIn("本次警告者", str(reply))
                        if scene == "group":
                            self.assertEqual(reply[0].type, "mention")
                            self.assertEqual(reply[0].data["user_id"], 21)
                        kick.assert_awaited_with(
                            group_id=2101, user_id=user_id, reject_add_request=False,
                        )
                        self.assertEqual(kick.await_count, user_id - 39)
                        self.assertEqual(await self.database.count_active_violations(user_id=user_id), 2)
            audits = await self.database.list_audit_logs(action="warn")
            self.assertEqual(sum(row["outcome"] == "platform_failure" for row in audits), 6)

    async def test_batch_warning_kick_failure_still_kicks_other_targets(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            await handle_warn(
                self.bot, object(), self.context("警告", "30,31 广告", operation_id="W-BATCH-1"),
            )
            with (
                patch.object(self.bot, "kick_group_member", AsyncMock(side_effect=[PermissionError(), None])) as kick,
                patch("plugins.manager_suite.management.logger.exception"),
            ):
                result = await handle_warn(
                    self.bot, object(), self.context("警告", "30,31 广告", operation_id="W-BATCH-2"),
                )
            self.assertIn("已警告 30：累计警告 2 次，自动踢出失败，请手动踢出该成员", result)
            self.assertIn("已警告并踢出 31：累计警告 2 次", result)
            self.assertEqual([item.kwargs["user_id"] for item in kick.await_args_list], [30, 31])
            audits = await self.database.list_audit_logs(operation_id="W-BATCH-2")
            self.assertEqual(audits[0]["outcome"], "platform_failure")
            self.assertIn("kick_failed=30", audits[0]["detail"])

    async def test_warning_counts_other_groups_and_shows_first_active_warning(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            for user_id, group_available in ((30, True), (31, False)):
                with self.subTest(group_available=group_available):
                    revoked = await self.database.add_violation(
                        group_id=999, user_id=user_id, issuer_id=20,
                        issuer_role="admin", reason="已撤销的旧警告",
                    )
                    await self.database.revoke_violations([revoked], revoked_by=20)
                    with patch("plugins.bot_core.database.time.time", return_value=1_700_000_000):
                        await self.database.add_violation(
                            group_id=2102, user_id=user_id, issuer_id=20,
                            issuer_role="admin", reason="第一次跨群广告",
                        )
                    await self.database.add_violation(
                        group_id=2102, user_id=32, issuer_id=20,
                        issuer_role="admin", reason="其他成员的警告",
                    )
                    with patch.object(self.bot, "get_group_info", AsyncMock(
                        return_value=SimpleNamespace(group_name="首次警告群"),
                        side_effect=None if group_available else RuntimeError("group unavailable"),
                    )) as group_info:
                        result = await handle_warn(
                            self.bot, object(), self.context(
                                "警告", f"{user_id} 第二次刷屏", operation_id=f"W-GLOBAL-{user_id}",
                            ),
                        )
                    self.assertIn(f"已警告并踢出 {user_id}：累计警告 2 次", result)
                    self.assertIn(f"首次警告（{user_id}）：", result)
                    group_label = "首次警告群（2102）" if group_available else "2102"
                    self.assertIn(f"群：{group_label}\n时间：2023-11-15 06:13:20", result)
                    self.assertIn("原因：第一次跨群广告", result)
                    self.assertNotIn("已撤销的旧警告", result)
                    group_info.assert_awaited_once_with(group_id=2102, no_cache=False)
                    self.assertEqual(self.bot.kicks[-1], {
                        "group_id": 2101, "user_id": user_id, "reject_add_request": False,
                    })

    async def test_global_violation_query_and_revocation_preserve_issuer_permissions(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            for group_id, issuer_id, issuer_role in (
                (2102, 20, "admin"), (2101, 21, "admin"),
                (999, 10, "group_owner"), (2102, 30, "member"),
            ):
                await self.database.add_violation(
                    group_id=group_id, user_id=30, issuer_id=issuer_id,
                    issuer_role=issuer_role, reason=f"签发人{issuer_id}",
                )
            for arguments, mentions in (("30", ()), ("", (30,))):
                result = await handle_violations(
                    self.bot, object(), self.context("违规", arguments, mentions=mentions),
                )
                self.assertIn("累计警告 4 次", result)
                for group_id in (2101, 2102, 999):
                    self.assertIn(f"群 {group_id}", result)
            result = await handle_revoke_warning(
                self.bot, object(), self.context("撤警", "全部", mentions=(30,), operation_id="W-REVOKE-GLOBAL"),
            )
            self.assertIn("已撤销 2 条警告，因权限跳过 2 条", result)
            active = await self.database.list_violations(user_id=30)
            self.assertEqual({row["issuer_id"] for row in active}, {21, 10})
            self.assertEqual(await self.database.count_active_violations(user_id=30), 2)
            self.assertEqual(len(await self.database.list_violations(user_id=30, active_only=False)), 4)

    async def test_revoked_cross_group_warning_does_not_count_toward_kick(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            await self.database.add_violation(
                group_id=2102, user_id=30, issuer_id=20,
                issuer_role="admin", reason="撤销前的警告",
            )
            result = await handle_revoke_warning(
                self.bot, object(), self.context("撤警", "30 全部", operation_id="W-REVOKE-RESET"),
            )
            self.assertIn("已撤销 1 条警告", result)
            result = await handle_warn(
                self.bot, object(), self.context("警告", "30 重新警告", operation_id="W-RESET-1"),
            )
            self.assertIn("累计警告 1/2", result)
            self.assertEqual(self.bot.kicks, [])
            self.assertNotIn("首次警告", result)
            ctx = self.context("警告", "30 再次警告", operation_id="W-RESET-2")
            ctx.target_group_id = 2102
            result = await handle_warn(self.bot, object(), ctx)
            self.assertIn("累计警告 2 次", result)
            self.assertIn("群：测试群（2101）", result)
            self.assertIn("原因：重新警告", result)
            self.assertEqual(self.bot.kicks[0]["group_id"], 2102)

    async def test_warning_accepts_multiple_mentions_and_qq_numbers(self) -> None:
        with patch("plugins.manager_suite.management.store", self.database):
            await handle_warn(
                self.bot,
                object(),
                self.context(
                    "警告",
                    "广告",
                    mentions=(30, 31),
                    operation_id="W-MENTIONS",
                ),
            )
            await handle_warn(
                self.bot,
                object(),
                self.context("警告", "32,33 刷屏", operation_id="W-QQ"),
            )
            self.assertEqual(self.bot.kicks, [])
            await handle_warn(
                self.bot, object(),
                self.context("警告", "30,31 广告", operation_id="W-QQ-2"),
            )
            await handle_warn(
                self.bot, object(),
                self.context("警告", "刷屏", mentions=(32, 33), operation_id="W-MENTIONS-2"),
            )

        self.assertEqual([kick["user_id"] for kick in self.bot.kicks], [30, 31, 32, 33])
        for user_id in (30, 31, 32, 33):
            self.assertEqual(
                await self.database.count_active_violations(
                    group_id=2101,
                    user_id=user_id,
                ),
                2,
            )

    async def test_batch_member_actions_skip_non_member(self) -> None:
        get_member = self.bot.get_group_member_info

        async def get_group_member_info(**kwargs):
            if kwargs["user_id"] == 999:
                raise RuntimeError("member not found")
            return await get_member(**kwargs)

        self.bot.get_group_member_info = get_group_member_info
        with patch("plugins.manager_suite.management.store", self.database):
            await handle_warn(
                self.bot,
                object(),
                self.context("警告", "30,999 广告", operation_id="W-SKIP"),
            )
            await handle_mute(
                self.bot,
                object(),
                self.context("禁言", "30,999 10", operation_id="M-SKIP"),
            )
            await handle_kick(
                self.bot,
                object(),
                self.context("踢", "30,999", operation_id="K-SKIP"),
            )

        self.assertEqual(self.bot.mutes[-1]["user_id"], 30)
        self.assertEqual(self.bot.kicks[-1]["user_id"], 30)
        self.assertEqual(
            await self.database.count_active_violations(
                group_id=2101,
                user_id=30,
            ),
            1,
        )
        self.assertEqual(
            await self.database.count_active_violations(
                group_id=2101,
                user_id=999,
            ),
            0,
        )

    async def test_recall_accepts_departed_member_qq_and_mention_targets(self) -> None:
        departed_user_ids = {3_912_411_513, 3_912_411_514}
        get_member = self.bot.get_group_member_info

        async def get_group_member_info(**kwargs):
            if kwargs["user_id"] in departed_user_ids:
                raise RuntimeError("member not found")
            return await get_member(**kwargs)

        self.bot.get_group_member_info = get_group_member_info
        with patch("plugins.manager_suite.management.store", self.database):
            for seq, sender in enumerate(departed_user_ids, 61):
                await self.database.save_message(
                    bot_id=99,
                    group_id=2101,
                    sender_id=sender,
                    message_seq=seq,
                    event_time=seq,
                    plaintext="x",
                    segments_json="[]",
                )
            await handle_recall(
                self.bot,
                object(),
                self.context(
                    "撤回",
                    "3912411513 1",
                    operation_id="R-DEPARTED-QQ",
                ),
            )
            await handle_recall(
                self.bot,
                object(),
                self.context(
                    "撤回",
                    "1",
                    mentions=(3_912_411_514,),
                    operation_id="R-DEPARTED-MENTION",
                ),
            )

        self.assertEqual(
            {row["message_seq"] for row in self.bot.recalls[-2:]},
            {61, 62},
        )

    async def test_warning_rejects_duplicate_and_conflicting_targets(self) -> None:
        cases = (
            ("30,30 广告", ()),
            ("广告", (30, 30)),
            ("30,31 广告", (32,)),
        )
        for index, (arguments, mentions) in enumerate(cases):
            with self.subTest(arguments=arguments, mentions=mentions):
                with self.assertRaises(InputError):
                    await handle_warn(
                        self.bot,
                        object(),
                        self.context(
                            "警告",
                            arguments,
                            mentions=mentions,
                            operation_id=f"W-INVALID-{index}",
                        ),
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
        for user_id in execution.removed_user_ids:
            self.assertEqual(
                await self.database.get_member_cleanup_reason(2101, user_id),
                "至少 60 天未发言且群等级 ≤ 10",
            )

    async def test_cleanup_records_only_successful_removals(self) -> None:
        now = int(time.time())
        result = GroupScanResult(
            group=SimpleNamespace(group_id=2101, member_count=200),
            members=[SimpleNamespace(user_id=99, role="admin")] + [
                SimpleNamespace(
                    user_id=user_id, role="member", level=1,
                    last_sent_time=now - 100 * 86_400, join_time=0,
                )
                for user_id in (30, 31)
            ],
            snapshot_at=now,
        )
        with (
            patch("plugins.manager_suite.member_stats.store", self.database),
            patch.object(self.bot, "kick_group_member", AsyncMock(
                side_effect=[None, RuntimeError("kick failed")],
            )),
            patch.object(plugin_config, "cleanup_action_delay_seconds", 0),
        ):
            execution = await execute_member_cleanup(
                self.bot, result, inactive_days=60, max_level=10,
            )
        self.assertEqual(execution.removed_user_ids, [30])
        self.assertEqual(execution.failures, [(31, "RuntimeError")])
        self.assertEqual(
            await self.database.get_member_cleanup_reason(2101, 30),
            "至少 60 天未发言且群等级 ≤ 10",
        )
        self.assertIsNone(await self.database.get_member_cleanup_reason(2101, 31))

    async def test_manual_cleanup_below_minimum_revalidates_preview_members(self) -> None:
        now = int(time.time())
        bot_member = SimpleNamespace(user_id=99, role="admin", level=0,
                                     last_sent_time=now, join_time=now)
        members = [bot_member] + [
            SimpleNamespace(
                user_id=user_id, role="member", level=1, card="", nickname="成员",
                last_sent_time=now - 100 * 86_400, join_time=now - 200 * 86_400,
            )
            for user_id in range(30, 37)
        ]
        initial = GroupScanResult(
            group=SimpleNamespace(group_id=2101, group_name="测试群", member_count=80),
            members=members,
            snapshot_at=now,
        )
        current_members = [bot_member] + [
            SimpleNamespace(**vars(member)) for member in members[1:]
        ]
        current_members[2].last_sent_time = now
        current_members[3].role = "admin"
        current_members[4].level = 11
        current_members[5].join_time = now
        current_members = [member for member in current_members if member.user_id != 35]
        current_members.append(SimpleNamespace(**{**vars(members[-1]), "user_id": 37}))
        current = GroupScanResult(group=initial.group, members=current_members, snapshot_at=now)

        for command_text in ("清理 60 10", "清理60 10"):
            with self.subTest(command_text=command_text):
                ctx = self.context("清理", "60 10", operation_id=command_text)
                ctx.actor_id, ctx.actor_role = 10, "group_owner"
                ctx.command = parse_flat_command(
                    command_text, chat_group_id=2101, management_group_id=1000,
                    managed_group_ids={2101},
                )
                scan = AsyncMock(side_effect=[initial, current])
                self.bot.kicks.clear()
                with (
                    patch("plugins.manager_suite.management.store", self.database),
                    patch("plugins.manager_suite.management.scan_group", scan),
                    patch("plugins.manager_suite.member_stats.store", self.database),
                    patch.object(plugin_config, "cleanup_min_remaining_members", 100),
                    patch.object(plugin_config, "cleanup_action_delay_seconds", 0),
                ):
                    await execute_command(self.bot, object(), ctx)
                    self.assertEqual(self.bot.kicks, [])
                    draft = confirmations.pop(ctx.bot_id, ctx.chat_group_id, ctx.actor_id)
                    self.assertIsNotNone(draft)
                    self.assertEqual(draft.payload["candidate_ids"], list(range(30, 37)))
                    await execute_confirmation(self.bot, object(), draft)
                self.assertEqual(scan.await_count, 2)
                self.assertEqual([item["user_id"] for item in self.bot.kicks], [30, 36])
                for user_id in (30, 36):
                    self.assertEqual(
                        await self.database.get_member_cleanup_reason(2101, user_id),
                        "至少 60 天未发言且群等级 ≤ 10",
                    )
                for user_id in (31, 32, 33, 34, 35, 37):
                    self.assertIsNone(
                        await self.database.get_member_cleanup_reason(2101, user_id),
                    )

    async def test_automatic_cleanup_keeps_minimum_population(self) -> None:
        now = int(time.time())
        members = [
            SimpleNamespace(user_id=99, role="admin", last_sent_time=now, join_time=now),
        ] + [
            SimpleNamespace(
                user_id=1000 + index, role="member", level=1,
                last_sent_time=now - 100 * 86_400, join_time=now - 200 * 86_400,
            )
            for index in range(25)
        ]
        await self.database.set_auto_cleanup_setting(
            group_id=2101, enabled=True, inactive_days=60, max_level=10,
        )
        for population, removed in ((120, 20), (100, 0), (80, 0)):
            with self.subTest(population=population):
                result = GroupScanResult(
                    group=SimpleNamespace(
                        group_id=2101, group_name="测试群", member_count=population,
                    ),
                    members=members, snapshot_at=now,
                )
                alert = AsyncMock()
                self.bot.kicks.clear()
                with (
                    patch("plugins.manager_suite.member_stats.store", self.database),
                    patch("plugins.manager_suite.member_stats.scan_group", AsyncMock(return_value=result)),
                    patch("plugins.manager_suite.member_stats.send_admin_alert", alert),
                    patch("plugins.manager_suite.member_stats.asyncio.sleep", AsyncMock()),
                    patch.object(self.database, "should_run_auto_cleanup", AsyncMock(return_value=True)),
                    patch.object(plugin_config, "cleanup_min_remaining_members", 100),
                ):
                    await run_automatic_cleanups(self.bot)
                self.assertEqual(len(self.bot.kicks), removed)
                for item in self.bot.kicks:
                    self.assertEqual(
                        await self.database.get_member_cleanup_reason(2101, item["user_id"]),
                        "至少 60 天未发言且群等级 ≤ 10",
                    )
                self.assertIsNone(await self.database.get_member_cleanup_reason(2101, 1024))
                if removed:
                    alert.assert_awaited_once()
                else:
                    alert.assert_not_awaited()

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
            self.assertRaises(PlatformFailure),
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
        await self.database.save_message(
            bot_id=99,
            group_id=2101,
            sender_id=30,
            message_seq=2,
            event_time=101,
            plaintext="  ",
            segments_json="[]",
        )
        async def analyze(**_kwargs):
            self.assertEqual(len(self.bot.sent), 1)
            return "# 测试报告\n\n- 结论：通过"

        client = SimpleNamespace(configured=True, analyze=AsyncMock(side_effect=analyze))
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
            await handle_analysis(
                self.bot,
                event,
                self.context("分析", "", operation_id="ANALYSIS2"),
            )
        self.assertEqual(len(client.analyze.await_args.kwargs["messages"]), 1)
        self.assertEqual(len(self.bot.uploads), 1)
        self.assertTrue(self.bot.uploads[0]["file_name"].endswith(".md"))
        self.assertEqual(len(self.bot.sent), 2)
        image_uri = self.bot.sent[1].data["uri"]
        self.assertTrue(image_uri.startswith("base64://"))
        self.assertTrue((report_dir / self.bot.uploads[0]["file_name"]).is_file())
        self.assertTrue(
            (report_dir / self.bot.uploads[0]["file_name"]).with_suffix(".png").is_file()
        )
        self.assertEqual(
            base64.b64decode(image_uri.removeprefix("base64://")),
            (report_dir / self.bot.uploads[0]["file_name"]).with_suffix(".png").read_bytes(),
        )

    async def test_analysis_rejects_ranges_without_text_messages(self) -> None:
        await self.database.save_message(
            bot_id=99,
            group_id=2101,
            sender_id=30,
            message_seq=1,
            event_time=100,
            plaintext="\n\t",
            segments_json="[]",
        )
        client = SimpleNamespace(configured=True, analyze=AsyncMock())
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch("plugins.manager_suite.management.llm_client", client),
            patch(
                "plugins.manager_suite.management.parse_time_range",
                return_value=(0, 200, "测试范围"),
            ),
            self.assertRaises(InputError),
        ):
            await handle_analysis(
                self.bot,
                object(),
                self.context("分析", "", operation_id="ANALYSIS3"),
            )
        client.analyze.assert_not_awaited()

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
            await handle_export(
                self.bot,
                object(),
                self.context("导出", "", operation_id="EXPORT1"),
            )

        self.assertEqual(len(self.bot.uploads), 1)
        upload = self.bot.uploads[0]
        self.assertEqual(upload["group_id"], plugin_config.management_group_id)
        self.assertNotIn("path", upload)
        self.assertIsInstance(upload["raw"], bytes)
        self.assertTrue(upload["raw"].startswith(b"\xef\xbb\xbfgroup_id,"))


class LLMClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_analysis_uses_compact_rows_and_report_token_limit(self) -> None:
        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_report_max_tokens": 1234,
            }
        )
        client = LLMClient(config)
        client._chat = AsyncMock(return_value="report")

        result = await client.analyze(
            group_id=2101,
            start_time=0,
            end_time=200,
            messages=[
                {
                    "event_time": 100,
                    "message_seq": 7,
                    "sender_id": 30,
                    "recalled": False,
                    "plaintext": "test",
                }
            ],
        )

        self.assertEqual(result, "report")
        call = client._chat.await_args
        self.assertEqual(call.kwargs["max_tokens"], 1234)
        user_prompt = call.args[1]
        self.assertNotIn('"message_seq"', user_prompt)
        self.assertEqual(json.loads(user_prompt.splitlines()[-1])[1:], [7, 30, 0, "test"])

    async def test_long_analysis_limits_each_summary_and_final_report(self) -> None:
        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_chunk_chars": 1,
                "llm_summary_max_tokens": 321,
                "llm_report_max_tokens": 987,
            }
        )
        client = LLMClient(config)
        client._chat = AsyncMock(side_effect=["summary 1", "summary 2", "report"])
        messages = [
            {
                "event_time": 100 + index,
                "message_seq": index,
                "sender_id": 30,
                "recalled": False,
                "plaintext": f"message {index}",
            }
            for index in (1, 2)
        ]

        result = await client.analyze(
            group_id=2101,
            start_time=0,
            end_time=200,
            messages=messages,
        )

        self.assertEqual(result, "report")
        calls = client._chat.await_args_list
        self.assertEqual(
            [call.kwargs["max_tokens"] for call in calls],
            [321, 321, 987],
        )
        self.assertIn("summary 1", calls[-1].args[1])
        self.assertIn("summary 2", calls[-1].args[1])

    async def test_long_analysis_reduces_oversized_summary_context(self) -> None:
        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_chunk_chars": 1,
            }
        )
        client = LLMClient(config)
        calls: list[tuple[str, str]] = []

        async def chat(
            system: str,
            user: str,
            *,
            max_tokens: int | None = None,
        ) -> str:
            calls.append((system, user))
            if system.startswith("你正在提取"):
                return "reduced" if "请合并" in user else "x" * 3_000
            return "report"

        client._chat = AsyncMock(side_effect=chat)
        messages = [
            {
                "event_time": 100 + index,
                "message_seq": index,
                "sender_id": 30,
                "recalled": False,
                "plaintext": f"message {index}",
            }
            for index in (1, 2, 3)
        ]

        result = await client.analyze(
            group_id=2101,
            start_time=0,
            end_time=200,
            messages=messages,
        )

        self.assertEqual(result, "report")
        self.assertTrue(any("请合并" in user for _, user in calls))
        final_prompt = calls[-1][1]
        self.assertLess(len(final_prompt), 4_000)

    async def test_long_analysis_limits_concurrency_and_keeps_summary_order(self) -> None:
        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_chunk_chars": 1,
                "llm_max_concurrent_requests": 2,
            }
        )
        client = LLMClient(config)
        active = 0
        peak = 0

        async def chat(system: str, user: str, *, max_tokens: int | None = None) -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            if system.startswith("你正在提取"):
                index = user.split("分段：", 1)[1].split("/", 1)[0]
                return f"summary {index}"
            return "report"

        client._chat = AsyncMock(side_effect=chat)
        messages = [
            {
                "event_time": 100 + index,
                "message_seq": index,
                "sender_id": 30,
                "recalled": False,
                "plaintext": f"message {index}",
            }
            for index in (1, 2, 3)
        ]

        result = await client.analyze(
            group_id=2101,
            start_time=0,
            end_time=200,
            messages=messages,
        )

        self.assertEqual(result, "report")
        self.assertEqual(peak, 2)
        final_prompt = client._chat.await_args_list[-1].args[1]
        self.assertLess(final_prompt.index("summary 1"), final_prompt.index("summary 2"))
        self.assertLess(final_prompt.index("summary 2"), final_prompt.index("summary 3"))

    async def test_connect_errors_are_retried_before_succeeding(self) -> None:
        attempts = 0
        payload: dict[str, object] = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            payload.update(json.loads(request.content))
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
            result = await LLMClient(config)._chat(
                "system",
                "user",
                max_tokens=321,
            )

        self.assertEqual(result, "result")
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.await_count, 2)
        self.assertEqual(payload["max_completion_tokens"], 321)

    async def test_empty_response_is_retried_before_succeeding(self) -> None:
        attempts = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            content = "" if attempts == 1 else " recovered "
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": content},
                        }
                    ]
                },
            )

        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_empty_response_retries": 1,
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

        self.assertEqual(result, "recovered")
        self.assertEqual(attempts, 2)
        sleep.assert_awaited_once_with(1)

    async def test_length_empty_response_retries_without_token_cap(self) -> None:
        payloads: list[dict[str, object]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"content": ""},
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": " recovered "}}]},
            )

        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
                "llm_empty_response_retries": 1,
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
        ):
            result = await LLMClient(config)._chat(
                "system",
                "user",
                max_tokens=321,
            )

        self.assertEqual(result, "recovered")
        self.assertEqual(payloads[0]["max_completion_tokens"], 321)
        self.assertNotIn("max_completion_tokens", payloads[1])

    async def test_structured_text_content_is_extracted(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": [
                                    {"type": "text", "text": "part 1"},
                                    {"type": "text", "text": " part 2"},
                                ]
                            }
                        }
                    ]
                },
            )

        config = Config.model_validate(
            {
                "management_group_id": 1000,
                "owner_user_id": 2000,
                "llm_api_key": "secret",
                "llm_model": "test-model",
            }
        )
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch(
            "plugins.manager_suite.llm_client.httpx.AsyncClient",
            return_value=client,
        ):
            result = await LLMClient(config)._chat("system", "user")

        self.assertEqual(result, "part 1 part 2")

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
            self.assertRaises(LLMResponseError),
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
            setting = await self.database.get_verification_setting(2101)
            self.assertEqual(setting["mode"], "group")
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
            setting = await self.database.get_verification_setting(2101)
            self.assertEqual(setting["mode"], "group")

    async def test_private_mode_stays_private_after_whole_mute(self) -> None:
        await self.database.set_verification_setting(
            group_id=2101,
            mode="private",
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
            await handle_group_whole_mute_event(bot, unmuted)

        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "private")

    async def test_manual_verification_change_cancels_restore(self) -> None:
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
            await self.database.set_verification_setting(
                group_id=2101,
                mode="private",
                timeout_seconds=600,
                reject_add_request=True,
                updated_by=20,
            )
            await handle_group_whole_mute_event(bot, unmuted)

        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "private")
        self.assertEqual(setting["timeout_seconds"], 600)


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
            expression = question.prompt.removeprefix("计算：").removesuffix(" = ?")
            left, operator, right = expression.split()
            expected = int(left) + int(right) if operator == "+" else int(left) - int(right)
            self.assertGreaterEqual(expected, 0)
            self.assertIn(hash_verification_answer(str(expected)), question.answer_hashes)

    def test_325_easter_egg_question_accepts_reviewed_answers(self) -> None:
        question = generate_325_easter_egg_question()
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
            "plugins.bot_core.permissions.store", self.database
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

    async def test_rejoined_member_verification_and_welcome_include_cleanup_reason(self) -> None:
        for group_id, mode in ((2101, "group"), (2102, "private")):
            with self.subTest(mode=mode):
                await self.configure(group_id, mode=mode, answer="x")
                await self.database.record_member_cleanup(
                    group_id=group_id, user_id=30,
                    reason="至少 60 天未发言且群等级 ≤ 10",
                )
                policy_cache.snapshot = make_policy_snapshot(
                    welcome_text="欢迎回来", welcome_enabled=True,
                )
                event = SimpleNamespace(data=SimpleNamespace(group_id=group_id, user_id=30))
                await handle_member_increase(self.bot, event)
                message = self.bot.group_messages[-1]["message"]
                self.assertEqual(message[0].data["user_id"], 30)
                if mode == "private":
                    await handle_private_verification_message(self.bot, SimpleNamespace(
                        data=SimpleNamespace(sender_id=30, peer_id=30),
                        get_plaintext=lambda: "x",
                    ), {})
                else:
                    await handle_group_verification_answer(
                        self.bot, self.message_event(group_id, 30, 201, "x"), {},
                    )

    async def test_welcome_cleanup_reason_is_scoped_and_respects_disabled_welcome(self) -> None:
        await self.database.record_member_cleanup(
            group_id=2101, user_id=30, reason="至少 60 天未发言且群等级 ≤ 10",
        )
        policy_cache.snapshot = make_policy_snapshot(welcome_text="欢迎", welcome_enabled=True)
        for group_id, user_id, has_reason in ((2101, 30, True), (2102, 30, False), (2101, 31, False)):
            with self.subTest(group_id=group_id, user_id=user_id):
                await handle_member_increase(self.bot, SimpleNamespace(
                    data=SimpleNamespace(group_id=group_id, user_id=user_id),
                ))
                message = str(self.bot.group_messages[-1]["message"])
                reason = await self.database.get_member_cleanup_reason(2101, 30)
                self.assertEqual(reason in message, has_reason)
        policy_cache.snapshot = make_policy_snapshot(welcome_text="欢迎", welcome_enabled=False)
        count = len(self.bot.group_messages)
        await handle_member_increase(self.bot, SimpleNamespace(
            data=SimpleNamespace(group_id=2101, user_id=30),
        ))
        self.assertEqual(len(self.bot.group_messages), count)

    async def test_cleanup_reason_read_failure_preserves_verification_and_welcome(self) -> None:
        policy_cache.snapshot = make_policy_snapshot(welcome_text="欢迎", welcome_enabled=True)
        with patch.object(self.database, "get_member_cleanup_reason", AsyncMock(
            side_effect=sqlite3.OperationalError("read failed"),
        )):
            await handle_member_increase(self.bot, SimpleNamespace(
                data=SimpleNamespace(group_id=2101, user_id=30),
            ))
            await self.configure(2101, mode="group", answer="x")
            self.assertTrue(await start_join_verification(self.bot, 2101, 31))

    async def test_group_mode_wrong_then_correct_recalls_all_group_messages(self) -> None:
        await self.configure(2101, mode="group", answer="Answer")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        challenge = await self.database.find_verification_challenge(
            bot_id=99, group_id=2101, user_id=30
        )
        self.assertEqual(challenge["state"], "pending")
        self.assertEqual(self.bot.mutes, [])

        await handle_group_verification_answer(
            self.bot, self.message_event(2101, 30, 201, "wrong"), {}
        )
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

    async def test_preparation_retries_transient_member_lookup_network_errors(
        self,
    ) -> None:
        await self.configure(2101, mode="group", answer="Answer")
        self.bot.get_group_member_info = AsyncMock(
            side_effect=[
                NetworkError("bot lookup timed out"),
                SimpleNamespace(role="admin"),
                NetworkError("member lookup timed out"),
                SimpleNamespace(role="member"),
            ]
        )
        sleep = AsyncMock()

        with (
            patch("plugins.manager_suite.verification.asyncio.sleep", sleep),
            patch("plugins.manager_suite.verification.logger.warning"),
        ):
            self.assertTrue(await start_join_verification(self.bot, 2101, 30))

        self.assertEqual(
            self.bot.get_group_member_info.await_args_list,
            [
                call(group_id=2101, user_id=99, no_cache=True),
                call(group_id=2101, user_id=99, no_cache=False),
                call(group_id=2101, user_id=30, no_cache=True),
                call(group_id=2101, user_id=30, no_cache=False),
            ],
        )
        self.assertEqual(sleep.await_args_list, [call(0.25), call(0.25)])

    async def test_preparation_network_retries_exhaust_then_fail_open(self) -> None:
        await self.configure(2101, mode="group", answer="Answer")
        self.bot.get_group_member_info = AsyncMock(
            side_effect=NetworkError("lookup timed out")
        )
        sleep = AsyncMock()

        with (
            patch("plugins.manager_suite.verification.asyncio.sleep", sleep),
            patch("plugins.manager_suite.verification.logger.warning"),
            patch("plugins.manager_suite.verification.logger.exception"),
            patch("plugins.manager_suite.verification._safe_alert", new=AsyncMock()),
        ):
            self.assertFalse(await start_join_verification(self.bot, 2101, 30))

        self.assertEqual(
            self.bot.get_group_member_info.await_args_list,
            [
                call(group_id=2101, user_id=99, no_cache=True),
                call(group_id=2101, user_id=99, no_cache=False),
                call(group_id=2101, user_id=99, no_cache=False),
                call(group_id=2101, user_id=99, no_cache=False),
            ],
        )
        self.assertEqual(sleep.await_args_list, [call(0.25), call(0.75), call(1.5)])
        self.assertEqual(self.bot.group_messages, [])
        self.assertIsNone(
            await self.database.find_verification_challenge(
                bot_id=99, group_id=2101, user_id=30
            )
        )

    async def test_preparation_does_not_retry_non_network_errors(self) -> None:
        await self.configure(2101, mode="group", answer="Answer")
        self.bot.get_group_member_info = AsyncMock(
            side_effect=RuntimeError("invalid member response")
        )
        sleep = AsyncMock()

        with (
            patch("plugins.manager_suite.verification.asyncio.sleep", sleep),
            patch("plugins.manager_suite.verification.logger.exception"),
            patch("plugins.manager_suite.verification._safe_alert", new=AsyncMock()),
        ):
            self.assertFalse(await start_join_verification(self.bot, 2101, 30))

        self.bot.get_group_member_info.assert_awaited_once_with(
            group_id=2101,
            user_id=99,
            no_cache=True,
        )
        sleep.assert_not_awaited()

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
        right = SimpleNamespace(
            data=SimpleNamespace(sender_id=30, peer_id=30),
            get_plaintext=lambda: "42",
        )
        await handle_private_verification_message(self.bot, right, state)
        self.assertEqual(self.bot.mutes[-1]["duration"], 0)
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

        with patch("plugins.manager_suite.locks.store", self.database):
            await handle_group_whole_mute_event(
                self.bot,
                SimpleNamespace(
                    data=SimpleNamespace(
                        group_id=2101,
                        operator_id=20,
                        is_mute=False,
                    )
                ),
            )
        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "group")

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

    async def test_platform_actions_recover_during_retries_without_owner_alert(self) -> None:
        await self.configure(2101, mode="private", answer="x", reject=True)
        for state in ("passing", "timing_out", "cancelling"):
            for failures in (1, 2, 3):
                with self.subTest(state=state, failures=failures):
                    self.assertTrue(await start_join_verification(self.bot, 2101, 30))
                    challenge = await self.database.find_verification_challenge(
                        bot_id=99, group_id=2101, user_id=30
                    )
                    await self.database.transition_verification_challenge(
                        challenge_id=int(challenge["id"]),
                        from_states=("pending",),
                        to_state=state,
                    )
                    action_name = (
                        "kick_group_member" if state == "timing_out"
                        else "set_group_member_mute"
                    )
                    action = AsyncMock(
                        side_effect=[NetworkError("timed out")] * failures + [None]
                    )
                    with (
                        patch.object(self.bot, action_name, action),
                        patch("plugins.manager_suite.verification.asyncio.sleep") as sleep,
                        patch("plugins.manager_suite.verification.logger.exception"),
                        patch("plugins.manager_suite.verification._safe_alert") as alert,
                    ):
                        await process_verification_challenges(self.bot)
                    self.assertEqual(action.await_count, failures + 1)
                    self.assertEqual(
                        sleep.await_args_list, [call(1), call(2), call(4)][:failures]
                    )
                    alert.assert_not_awaited()
                    expected = {"group_id": 2101, "user_id": 30}
                    if state == "timing_out":
                        expected["reject_add_request"] = True
                    else:
                        expected["duration"] = 0
                    self.assertEqual(action.await_args_list, [call(**expected)] * (failures + 1))
                    self.assertIsNone(
                        await self.database.get_verification_challenge(int(challenge["id"]))
                    )

    async def test_platform_actions_alert_after_three_failed_retries_and_keep_retrying(self) -> None:
        await self.configure(2101, mode="private", answer="x")
        for state, phase in (
            ("passing", "unmute_after_pass"),
            ("timing_out", "kick_after_timeout"),
            ("cancelling", "unmute_after_cancel"),
        ):
            with self.subTest(state=state):
                self.assertTrue(await start_join_verification(self.bot, 2101, 30))
                challenge = await self.database.find_verification_challenge(
                    bot_id=99, group_id=2101, user_id=30
                )
                await self.database.transition_verification_challenge(
                    challenge_id=int(challenge["id"]),
                    from_states=("pending",),
                    to_state=state,
                )
                action_name = (
                    "kick_group_member" if state == "timing_out"
                    else "set_group_member_mute"
                )
                alert = AsyncMock()

                async def fail_action(**kwargs):
                    alert.assert_not_awaited()
                    raise NetworkError("timed out")

                action = AsyncMock(side_effect=fail_action)
                with (
                    patch.object(self.bot, action_name, action),
                    patch("plugins.manager_suite.verification.asyncio.sleep") as sleep,
                    patch("plugins.manager_suite.verification.logger.exception"),
                    patch("plugins.manager_suite.verification._safe_alert", alert),
                ):
                    await process_verification_challenges(self.bot)
                self.assertEqual(action.await_count, 4)
                self.assertEqual(sleep.await_args_list, [call(1), call(2), call(4)])
                alert.assert_awaited_once()
                self.assertIn("已重试 3 次仍失败", alert.await_args.args[1])
                retained = await self.database.get_verification_challenge(int(challenge["id"]))
                self.assertEqual(retained["state"], state)
                audits = await self.database.list_audit_logs(
                    action="join_verification_platform_failure"
                )
                failures = [
                    row for row in audits
                    if f"challenge_operation_id={challenge['operation_id']};" in row["detail"]
                ]
                self.assertEqual(len(failures), 4)
                for failure in failures:
                    self.assertEqual(failure["outcome"], "platform_failure")
                    self.assertIn(f"phase={phase};", failure["detail"])
                    self.assertIn("NetworkError", failure["detail"])

                await process_verification_challenges(self.bot)
                self.assertIsNone(
                    await self.database.get_verification_challenge(int(challenge["id"]))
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

    async def test_friend_answer_matches_pending_groups_automatically(self) -> None:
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

    async def test_wrong_friend_answer_decrements_all_pending_groups(self) -> None:
        await self.configure(2101, mode="group", answer="alpha")
        await self.configure(2102, mode="private", answer="beta")
        self.assertTrue(await start_join_verification(self.bot, 2101, 30))
        self.assertTrue(await start_join_verification(self.bot, 2102, 30))
        event = SimpleNamespace(
            data=SimpleNamespace(sender_id=30, peer_id=30),
            get_plaintext=lambda: "wrong",
        )
        await handle_private_verification_message(self.bot, event, {})
        for group_id in (2101, 2102):
            challenge = await self.database.find_verification_challenge(
                bot_id=99, group_id=group_id, user_id=30
            )
            self.assertEqual(challenge["wrong_attempts"], 1)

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

        invalid = SimpleNamespace(
            data=SimpleNamespace(sender_id=2_000, peer_id=2_000),
            get_plaintext=lambda: "验证题 2101 + 问题 | 其他 => 答案",
        )
        await handle_private_verification_message(self.bot, invalid, {})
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
        await handle_join_verification(self.bot, object(), ctx)
        draft = confirmations.pop(99, 2101, 2_000)
        self.assertIsNotNone(draft)
        await execute_confirmation(self.bot, object(), draft)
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

        with self.assertRaises(InputError):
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
        with self.assertRaises(PermissionDenied):
            await execute_confirmation(self.bot, object(), draft)
        setting = await self.database.get_verification_setting(2101)
        self.assertEqual(setting["mode"], "off")

        self.bot.roles[99] = "owner"
        ctx.operation_id = "VERIFY-BOT-ROLE-OWNER"
        await handle_join_verification(self.bot, object(), ctx)
        owner_draft = confirmations.pop(99, 2101, 2_000)
        assert owner_draft is not None
        await execute_confirmation(self.bot, object(), owner_draft)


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
                (4, 2101, None, "告"),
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
        self.assertEqual(cache.matching_rule_ids(2101, "广告和本群"), [1, 3, 4])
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
            await handle_global_forbidden_words(
                bot,
                event,
                self.context("全局违禁词 项目A + 广告", "WORD-A"),
            )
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
            patch.object(permissions, "refresh_management_groups", AsyncMock()) as refresh,
        ):
            owner_ctx = self.context("管理分组 主分组 项目A", "PRIMARY-A")
            owner_ctx.actor_id, owner_ctx.actor_role = 2000, "owner"
            await handle_management_groups(bot, event, owner_ctx)
            refresh.assert_awaited_once()
            await handle_management_groups(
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
            with self.assertRaises(InputError):
                await handle_management_groups(
                    bot,
                    event,
                    self.context("管理分组 删除 项目A", "DELETE-PRIMARY"),
                )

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

    async def test_primary_group_changes_require_owner_but_super_admins_can_read(self) -> None:
        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(permissions, "refresh_management_groups", AsyncMock()) as refresh,
        ):
            for command in ("管理分组 主分组 项目A", "管理分组主分组 项目A"):
                ctx = self.context(command, command)
                with self.assertRaises(PermissionDenied):
                    await handle_management_groups(SimpleNamespace(), SimpleNamespace(), ctx)
                self.assertEqual(int((await self.database.get_primary_management_group())["id"]), 1)
            refresh.assert_not_awaited()
            result = await handle_management_groups(
                SimpleNamespace(), SimpleNamespace(), self.context("管理分组 主分组", "READ-PRIMARY"),
            )
            self.assertIn("当前主分组", result)
            for command in ("管理分组 主分组 项目A", "管理分组主分组 项目A"):
                ctx = self.context(command, f"OWNER-{command}")
                ctx.actor_id, ctx.actor_role = 2000, "owner"
                await handle_management_groups(SimpleNamespace(), SimpleNamespace(), ctx)
            self.assertEqual(refresh.await_count, 2)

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
            await handle_management_groups(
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
        self.assertIn("2101", assigned)
        self.assertEqual(
            await self.database.management_group_for_group(2101),
            int(project_c["id"]),
        )

    async def test_blacklist_uses_primary_group_without_target_group(self) -> None:
        await self.database.set_primary_management_group(self.project_a)
        bot = FakeBot()
        ctx = self.context("拉黑 300 广告", "BLACKLIST-START")
        self.assertIsNone(ctx.target_group_id)

        with (
            patch("plugins.manager_suite.management.store", self.database),
            patch.object(
                permissions,
                "effective_super_admin_ids",
                new=AsyncMock(return_value={2001}),
            ),
            patch.object(
                permissions,
                "require_role",
                new=AsyncMock(return_value="super_admin"),
            ),
            patch(
                "plugins.manager_suite.management.target_group_ids",
                return_value={2101, 2102},
            ),
            patch.object(policy_cache, "safe_refresh", AsyncMock()) as refresh,
        ):
            await handle_blacklist_add(bot, object(), ctx)
            draft = confirmations.pop(99, 1000, 2001)
            assert draft is not None
            await execute_confirmation(bot, object(), draft)

        self.assertEqual(
            await self.database.get_blacklist_ids(self.project_a),
            {300},
        )
        self.assertEqual(
            await self.database.get_blacklist_ids(DEFAULT_MANAGEMENT_GROUP_ID),
            set(),
        )
        self.assertEqual(
            {int(row["group_id"]) for row in bot.kicks},
            {2101, 2102},
        )
        refresh.assert_awaited_once_with(bot)

    async def test_management_member_sees_primary_groups(self) -> None:
        await self.database.set_primary_management_group(self.project_a)
        await self.database.set_group_management_group(
            group_id=2101,
            management_group_id=self.project_a,
            actor_id=2001,
        )
        old_assignments = permissions._management_group_assignments
        old_primary = permissions._primary_management_group_id
        permissions._management_group_assignments = {2101: self.project_a}
        permissions._primary_management_group_id = self.project_a

        class Bot:
            async def get_group_list(self, *, no_cache: bool):
                return [
                    SimpleNamespace(group_id=2101, group_name="主分组群"),
                    SimpleNamespace(group_id=2102, group_name="其他群"),
                ]

            async def get_group_member_info(self, **_kwargs):
                return SimpleNamespace(role="member")

        parsed = parse_flat_command(
            "群组",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101, 2102},
        )
        assert parsed not in {None, "confirm"}
        ctx = CommandContext(
            bot_id=99,
            chat_group_id=1000,
            actor_id=30,
            actor_role="admin",
            command=parsed,
            target_group_id=None,
            operation_id="GROUPS-MEMBER",
        )
        try:
            with patch("plugins.manager_suite.management.store", self.database):
                result = await handle_groups(Bot(), object(), ctx)
        finally:
            permissions._management_group_assignments = old_assignments
            permissions._primary_management_group_id = old_primary

        self.assertIn("主分组群（2101）", result)
        self.assertNotIn("其他群（2102）", result)


class AutomaticPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "policy.sqlite3")
        await self.database.initialize()
        self.store_patch = patch("plugins.manager_suite.policy.store", self.database)
        self.permission_store_patch = patch(
            "plugins.bot_core.permissions.store", self.database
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
        behavior_risk_tracker.clear()

    async def asyncTearDown(self) -> None:
        policy_cache.snapshot = self.old_snapshot
        permissions._initialized = self.old_permission_initialized
        permissions._super_admins = self.old_super_admins
        behavior_risk_tracker.clear()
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

    async def test_risk_strength_mutes_or_kicks_after_recall(self) -> None:
        def event(message_seq: int):
            return SimpleNamespace(
                data=SimpleNamespace(
                    peer_id=2101,
                    sender_id=30,
                    message_seq=message_seq,
                    group_member=SimpleNamespace(role="member"),
                ),
                get_plaintext=lambda: "广告",
            )

        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
            risk_policy=GroupRiskPolicy(
                strength="standard",
                mute_minutes=25,
            ),
        )
        bot = FakeBot()
        await handle_forbidden_message(bot, event(40))
        self.assertEqual(bot.recalls, [{"group_id": 2101, "message_seq": 40}])
        self.assertEqual(
            bot.mutes,
            [{"group_id": 2101, "user_id": 30, "duration": 1_500}],
        )

        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
            risk_policy=GroupRiskPolicy(
                strength="strict",
                kick_reject_add_request=True,
            ),
        )
        await handle_forbidden_message(bot, event(41))
        self.assertEqual(
            bot.kicks,
            [
                {
                    "group_id": 2101,
                    "user_id": 30,
                    "reject_add_request": True,
                }
            ],
        )

    async def test_risk_auxiliary_switches_can_limit_punishment(self) -> None:
        def event(
            message_seq: int,
            text: str,
            sender_id: int,
            *,
            level: int = 20,
            join_time: int = 0,
        ):
            return SimpleNamespace(
                data=SimpleNamespace(
                    peer_id=2101,
                    sender_id=sender_id,
                    message_seq=message_seq,
                    group_member=SimpleNamespace(
                        role="member",
                        level=level,
                        join_time=join_time,
                    ),
                ),
                original_message=Message(text),
                get_plaintext=lambda: text,
            )

        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
            risk_policy=GroupRiskPolicy(
                strength="standard",
                action_min_score=100,
                punish_forbidden_words=False,
            ),
        )
        bot = FakeBot()
        await handle_forbidden_message(bot, event(42, "广告", 30))
        behavior_risk_tracker.mark_joined(2101, 40)
        await handle_forbidden_message(
            bot,
            event(
                43,
                "新入口 join.example.com",
                40,
                level=0,
                join_time=int(time.time()),
            ),
        )
        self.assertEqual(
            bot.recalls,
            [
                {"group_id": 2101, "message_seq": 42},
                {"group_id": 2101, "message_seq": 43},
            ],
        )
        self.assertEqual(bot.mutes, [])

    async def test_automatic_punishment_failures_are_audited_after_recall(self) -> None:
        class FailingMuteBot(FakeBot):
            async def set_group_member_mute(self, **kwargs):
                raise RuntimeError("mute rejected")

        event = SimpleNamespace(
            data=SimpleNamespace(
                peer_id=2101,
                sender_id=30,
                message_seq=44,
                group_member=SimpleNamespace(role="member"),
            ),
            get_plaintext=lambda: "广告",
        )
        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
            risk_policy=GroupRiskPolicy(
                strength="standard",
                mute_minutes=15,
            ),
        )
        bot = FailingMuteBot()
        await handle_forbidden_message(bot, event)

        self.assertEqual(bot.recalls, [{"group_id": 2101, "message_seq": 44}])
        audits = await self.database.list_audit_logs(action="forbidden_word_recall")
        self.assertEqual(audits[0]["outcome"], "platform_failure")
        self.assertIn("risk_strength=standard", audits[0]["detail"])
        self.assertIn("moderation_action=mute", audits[0]["detail"])
        self.assertIn("mute_minutes=15", audits[0]["detail"])
        self.assertIn("moderation_error=RuntimeError", audits[0]["detail"])

    async def test_recall_failure_does_not_apply_punishment(self) -> None:
        class FailingRecallBot(FakeBot):
            async def recall_group_message(self, **kwargs):
                raise RuntimeError("recall rejected")

        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
            risk_policy=GroupRiskPolicy(strength="standard"),
        )
        event = SimpleNamespace(
            data=SimpleNamespace(
                peer_id=2101,
                sender_id=30,
                message_seq=45,
                group_member=SimpleNamespace(role="member"),
            ),
            get_plaintext=lambda: "广告",
        )
        bot = FailingRecallBot()
        await handle_forbidden_message(bot, event)
        self.assertEqual(bot.mutes, [])

    async def test_plain_message_count_is_not_a_risk_signal(self) -> None:
        class Bot:
            self_id = "99"

            def __init__(self):
                self.recalls = []

            async def recall_group_message(self, **kwargs):
                self.recalls.append(kwargs)

            async def send_group_message(self, **kwargs):
                raise AssertionError("storage alert should not be sent")

        def event(
            message_seq: int,
            text: str,
            sender_id: int,
            *,
            level: int,
            join_time: int,
        ):
            return SimpleNamespace(
                data=SimpleNamespace(
                    peer_id=2101,
                    sender_id=sender_id,
                    message_seq=message_seq,
                    group_member=SimpleNamespace(
                        role="member",
                        level=level,
                        join_time=join_time,
                    ),
                ),
                original_message=Message(text),
                get_plaintext=lambda: text,
            )

        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot()
        bot = Bot()
        now = int(time.time())

        for sequence, text in enumerate(("这段话", "分开发", "比较容易", "阅读"), 20):
            await handle_forbidden_message(
                bot,
                event(
                    sequence,
                    text,
                    40,
                    level=20,
                    join_time=now - 30 * 86_400,
                ),
            )
        await handle_forbidden_message(
            bot,
            event(
                24,
                "项目资料 docs.example.com",
                40,
                level=20,
                join_time=now - 30 * 86_400,
            ),
        )
        self.assertEqual(bot.recalls, [])

        behavior_risk_tracker.mark_joined(2101, 41)
        await handle_forbidden_message(
            bot,
            event(
                25,
                "新入口 join.example.com",
                41,
                level=0,
                join_time=now,
            ),
        )
        self.assertEqual(bot.recalls, [{"group_id": 2101, "message_seq": 25}])
        audits = await self.database.list_audit_logs(action="behavior_ad_recall")
        self.assertEqual(len(audits), 1)
        self.assertIn("first_message_after_join", audits[0]["detail"])

    async def test_forwarded_ad_and_forwarded_forbidden_word_are_recalled(self) -> None:
        class Bot:
            self_id = "99"

            def __init__(self):
                self.recalls = []
                self.forwarded = {
                    "ad": [
                        SimpleNamespace(message=Message("悦悦：钕大愿意付出")),
                        SimpleNamespace(message=Message("悦悦：浏览器搜索就可以找到")),
                        SimpleNamespace(message=Message("悦悦：688wc.cc")),
                    ],
                    "word": [SimpleNamespace(message=Message("这是广-告内容"))],
                    "normal_old": [
                        SimpleNamespace(message=Message("项目资料 example.com"))
                    ],
                    "normal_new": [
                        SimpleNamespace(message=Message("本周活动安排 docs.example.org"))
                    ],
                }

            async def get_forwarded_messages(self, *, forward_id):
                return self.forwarded[forward_id]

            async def recall_group_message(self, **kwargs):
                self.recalls.append(kwargs)

            async def send_group_message(self, **kwargs):
                raise AssertionError("storage alert should not be sent")

        def event(
            message_seq: int,
            forward_id: str,
            sender_id: int = 30,
            *,
            level: int | None = None,
            join_time: int | None = None,
        ):
            return SimpleNamespace(
                data=SimpleNamespace(
                    peer_id=2101,
                    sender_id=sender_id,
                    message_seq=message_seq,
                    group_member=SimpleNamespace(
                        role="member",
                        level=level,
                        join_time=join_time,
                    ),
                ),
                original_message=Message.from_elements(
                    [
                        {
                            "type": "forward",
                            "data": {
                                "forward_id": forward_id,
                                "title": "聊天记录",
                                "preview": [],
                                "summary": "",
                            },
                        }
                    ]
                ),
                get_plaintext=lambda: "",
            )

        bot = Bot()
        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            words=((1, 2101, None, "广告"),),
        )

        now = int(time.time())
        await handle_forbidden_message(bot, event(8, "ad"))
        await handle_forbidden_message(bot, event(9, "word"))
        await handle_forbidden_message(
            bot,
            event(
                10,
                "normal_old",
                sender_id=31,
                level=20,
                join_time=now - 30 * 86_400,
            ),
        )
        await handle_forbidden_message(
            bot,
            event(
                11,
                "normal_new",
                sender_id=32,
                level=0,
                join_time=now,
            ),
        )

        self.assertEqual(
            bot.recalls,
            [
                {"group_id": 2101, "message_seq": 8},
                {"group_id": 2101, "message_seq": 9},
                {"group_id": 2101, "message_seq": 11},
            ],
        )
        ad_audits = await self.database.list_audit_logs(action="forward_ad_recall")
        self.assertEqual(len(ad_audits), 2)
        self.assertTrue(
            any("new_member_10m" in row["detail"] for row in ad_audits)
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

    async def test_blacklist_failures_alert_management_group(self) -> None:
        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(
            blacklist=frozenset({30}),
            welcome_text="欢迎新人",
            welcome_enabled=True,
        )
        for handler, action, description in (
            (handle_member_increase, "blacklist_member_removed", "踢出成员"),
            (handle_join_request, "blacklist_join_rejected", "拒绝入群申请"),
            (handle_invited_request, "blacklist_join_rejected", "拒绝入群申请"),
        ):
            with self.subTest(handler=handler.__name__):
                bot = SimpleNamespace(
                    self_id="99",
                    kick_group_member=AsyncMock(side_effect=PermissionError),
                    send_group_message=AsyncMock(),
                )
                event = SimpleNamespace(
                    data=SimpleNamespace(
                        group_id=2101, user_id=30, initiator_id=30, target_user_id=30,
                    ),
                    reject=AsyncMock(side_effect=PermissionError),
                )
                await handler(bot, event)

                bot.send_group_message.assert_awaited_once()
                alert = bot.send_group_message.await_args.kwargs
                self.assertEqual(alert["group_id"], plugin_config.management_group_id)
                message = Message(alert["message"])
                for text in ("黑名单", "2101", "30", description, "手动处理", "群管理权限"):
                    self.assertIn(text, message.extract_plain_text())
                self.assertTrue(all(segment.is_text() for segment in message))
                rows = await self.database.list_audit_logs(action=action)
                self.assertEqual(rows[0]["outcome"], "platform_failure")
                self.assertEqual(rows[0]["target_group_id"], 2101)
                self.assertEqual(rows[0]["target_user_id"], 30)
                self.assertIn("error=PermissionError", rows[0]["detail"])

    async def test_blacklist_alert_failure_preserves_audit(self) -> None:
        policy_cache._initialized = True
        policy_cache.snapshot = make_policy_snapshot(blacklist=frozenset({30}))
        for handler, action in (
            (handle_member_increase, "blacklist_member_removed"),
            (handle_join_request, "blacklist_join_rejected"),
            (handle_invited_request, "blacklist_join_rejected"),
        ):
            with self.subTest(handler=handler.__name__):
                bot = SimpleNamespace(
                    self_id="99",
                    kick_group_member=AsyncMock(side_effect=PermissionError),
                    send_group_message=AsyncMock(side_effect=RuntimeError),
                )
                event = SimpleNamespace(
                    data=SimpleNamespace(
                        group_id=2101, user_id=30, initiator_id=30, target_user_id=30,
                    ),
                    reject=AsyncMock(side_effect=PermissionError),
                )
                await handler(bot, event)

                bot.send_group_message.assert_awaited_once()
                rows = await self.database.list_audit_logs(action=action)
                self.assertEqual(rows[0]["outcome"], "platform_failure")
                self.assertIn("error=PermissionError", rows[0]["detail"])

    async def test_blacklist_member_alert_respects_group_scope(self) -> None:
        policy_cache._initialized = True
        policy_cache.snapshot = PolicySnapshot(
            blacklists={DEFAULT_MANAGEMENT_GROUP_ID: frozenset({30}), 2: frozenset({40})},
            words=(), whitelist=frozenset(), settings={},
            assignments={2102: 2}, welcome_overrides={},
        )
        bot = SimpleNamespace(
            self_id="99", kick_group_member=AsyncMock(), send_group_message=AsyncMock(),
        )
        for group_id in (2102, 9999):
            with self.subTest(group_id=group_id):
                await handle_member_increase(
                    bot, SimpleNamespace(data=SimpleNamespace(group_id=group_id, user_id=30)),
                )
        bot.kick_group_member.assert_not_awaited()
        bot.send_group_message.assert_not_awaited()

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
