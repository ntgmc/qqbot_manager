from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import nonebot
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

nonebot.init(
    driver="~none", management_group_id=1_000, owner_user_id=2_000,
    super_admin_user_ids={2_001}, managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import Database, plugin_config
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core import web_admin as web


@dataclass
class ScopedItem:
    scope_group_id: int | None


class WebRoleCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.cache = web.WebRoleCache()
        self.bot = SimpleNamespace(self_id="99")
        self.clock = Mock(return_value=100)
        self.enterContext(patch.object(web, "time", SimpleNamespace(monotonic=self.clock)))
        self.lookup = self.enterContext(patch.object(
            permissions, "role_for_group", AsyncMock(return_value="admin"),
        ))

    async def test_reuses_roles_until_expiry_and_refreshes_demotion(self) -> None:
        self.assertEqual(await self.cache.role_for_group(self.bot, 123, 2101), "admin")
        self.lookup.return_value = "member"
        self.clock.return_value = 100 + web.WEB_ROLE_CACHE_TTL_SECONDS - 1
        self.assertEqual(await self.cache.role_for_group(self.bot, 123, 2101), "admin")
        self.lookup.assert_awaited_once_with(
            self.bot, 123, 2101, missing_as_member=False, no_cache=False,
        )
        self.clock.return_value += 1
        self.assertEqual(await self.cache.role_for_group(self.bot, 123, 2101), "member")
        self.assertEqual(self.lookup.await_count, 2)

    async def test_concurrent_requests_share_one_lookup(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        async def lookup(*args: object, **kwargs: object) -> str:
            started.set()
            await release.wait()
            return "admin"

        self.lookup.side_effect = lookup
        first = asyncio.create_task(self.cache.role_for_group(self.bot, 123, 2101))
        await started.wait()
        second = asyncio.create_task(self.cache.role_for_group(self.bot, 123, 2101))
        release.set()
        self.assertEqual(await asyncio.gather(first, second), ["admin", "admin"])
        self.lookup.assert_awaited_once()

    async def test_isolates_users_groups_bots_and_membership_policy(self) -> None:
        for bot, actor, group, missing in (
            (self.bot, 123, 2101, False),
            (self.bot, 124, 2101, False),
            (self.bot, 123, 2102, False),
            (self.bot, 123, 2101, True),
            (SimpleNamespace(self_id="98"), 123, 2101, False),
            (SimpleNamespace(self_id="99"), 123, 2101, False),
        ):
            await self.cache.role_for_group(bot, actor, group, missing_as_member=missing)
        self.assertEqual(self.lookup.await_count, 6)

    async def test_failed_refresh_discards_old_privileges_and_retries_soon(self) -> None:
        await self.cache.role_for_group(self.bot, 123, 2101)
        self.clock.return_value += web.WEB_ROLE_CACHE_TTL_SECONDS
        self.lookup.side_effect = web.PermissionDenied("unavailable")
        self.assertIsNone(await self.cache.role_for_group(self.bot, 123, 2101))
        self.assertIsNone(await self.cache.role_for_group(self.bot, 123, 2101))
        self.assertEqual(self.lookup.await_count, 2)
        self.clock.return_value += web.WEB_ROLE_FAILURE_CACHE_TTL_SECONDS
        self.lookup.side_effect = None
        self.lookup.return_value = "member"
        self.assertEqual(await self.cache.role_for_group(self.bot, 123, 2101), "member")
        self.assertEqual(self.lookup.await_count, 3)

    async def test_global_roles_are_not_cached_as_group_roles(self) -> None:
        self.lookup.return_value = "super_admin"
        self.assertEqual(await self.cache.role_for_group(self.bot, 123, 2101), "super_admin")
        self.lookup.return_value = "member"
        self.assertEqual(await self.cache.role_for_group(self.bot, 123, 2101), "member")
        self.assertEqual(self.lookup.await_count, 2)

    async def test_hung_lookup_times_out_without_granting_access(self) -> None:
        async def lookup(*args: object, **kwargs: object) -> str:
            await asyncio.Event().wait()
            return "admin"

        self.lookup.side_effect = lookup
        with patch.object(web, "WEB_ROLE_TIMEOUT_SECONDS", 0.01):
            self.assertIsNone(await self.cache.role_for_group(self.bot, 123, 2101))
        self.assertIsNone(await self.cache.role_for_group(self.bot, 123, 2101))
        self.lookup.assert_awaited_once()


class WebGroupPermissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "web.sqlite3")
        await self.database.initialize()
        self.hidden_group_id = await self.database.create_management_group("私有分组", 2000)
        await self.database.set_group_management_group(group_id=2102, management_group_id=self.hidden_group_id, actor_id=2000)
        await self.database.set_super_admin_management_groups(user_id=2001, management_group_ids=[1], actor_id=2000)
        for group_id in (2_101, 2_102):
            await self.database.set_group_alias(group_id=group_id, alias=f"alias{group_id}", actor_id=2_000)
            await self.database.record_audit(
                actor_id=2_000, actor_role="owner", action="test", target_group_id=group_id,
                outcome="success", detail=f"group={group_id}",
            )
        self.bot = SimpleNamespace(
            self_id="99",
            get_group_list=AsyncMock(return_value=[
                SimpleNamespace(group_id=2_101, group_name="visible"),
                SimpleNamespace(group_id=2_102, group_name="private"),
            ]),
            accept_friend_request=AsyncMock(), reject_friend_request=AsyncMock(),
            accept_group_invitation=AsyncMock(), reject_group_invitation=AsyncMock(),
        )
        self.tokens = web.AccessTokens(link_ttl=60, session_ttl=600)
        for name in ("plugins.bot_core.web_admin.store", "plugins.manager_suite.management.store", "plugins.request_manager.store"):
            self.enterContext(patch(name, self.database))
        self.enterContext(patch.object(plugin_config, "web_admin_public_url", "https://admin.example.com"))
        self.enterContext(patch.object(web, "access_tokens", self.tokens))
        self.enterContext(patch.object(web, "web_role_cache", web.WebRoleCache()))
        self.enterContext(patch.object(web, "_bot_for_session", return_value=self.bot))
        self.enterContext(patch.object(permissions, "effective_super_admin_ids", AsyncMock(return_value=frozenset({2_001}))))
        self.enterContext(patch.object(permissions, "alias_map", AsyncMock(return_value={})))
        self.enterContext(patch.object(plugin_settings, "allowed_group_ids", return_value={2_101, 2_102}))
        self.enterContext(patch.object(plugin_settings, "group_ids", return_value={2_101, 2_102}))
        self.enterContext(patch.object(plugin_settings, "is_enabled", return_value=True))
        self.enterContext(patch.object(web.runtime_settings, "describe", AsyncMock(return_value="")))

    async def client(self, actor_id: int) -> TestClient:
        client = await self.enterAsyncContext(TestClient(
            TestServer(web.create_app()), cookie_jar=CookieJar(unsafe=True),
            headers={"Origin": "https://admin.example.com"},
        ))
        token = self.tokens.issue(99, actor_id)
        response = await client.post("/api/session", json={"token": token})
        self.assertEqual(response.status, 200)
        client.session.headers["Cookie"] = f"{web.COOKIE_NAME}={response.cookies[web.COOKIE_NAME].value}"
        return client

    async def command(self, client: TestClient, command: str, target: str = "manager_suite", **values: object):
        return await client.post("/api/control-command", json={
            "target": target, "command": command, "confirmed": True, **values,
        })

    async def test_group_management_is_owner_only_including_preview_and_group_roles(self) -> None:
        owner, admin = await self.client(2000), await self.client(2001)
        path = "/api/management-groups"
        body = {"action": "assign_super_admin", "user_id": 2001, "management_group_ids": [1]}
        for client, query in ((admin, ""), (owner, "?preview_role=super_admin"),
                              (owner, "?preview_role=admin&preview_group_id=2101"),
                              (owner, "?preview_role=group_owner&preview_group_id=2101")):
            self.assertEqual((await client.get(path + query)).status, 403)
            self.assertEqual((await client.post(path + query, json=body)).status, 403)
        with patch.object(permissions, "role_for_group", AsyncMock(return_value="admin")):
            group_admin = await self.client(2100)
            self.assertEqual((await group_admin.get(path)).status, 403)
            self.assertEqual((await group_admin.post(path, json=body)).status, 403)
        self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [1]})

    async def test_group_and_super_admin_assignments_persist_and_are_audited(self) -> None:
        from plugins.manager_suite.policy import policy_cache
        from plugins.manager_suite.qa import qa_cache

        owner = await self.client(2000)
        path = "/api/management-groups"
        response = await owner.post(path, json={"action": "create", "name": "项目A"})
        self.assertEqual(response.status, 200, await response.text())
        selected_id = (await response.json())["management_group_id"]
        with (patch.object(permissions, "refresh_management_groups", AsyncMock()) as refresh_permissions,
              patch.object(policy_cache, "refresh", AsyncMock()) as refresh_policy,
              patch.object(qa_cache, "clear") as clear_qa):
            response = await owner.post(path, json={
                "action": "assign_group", "group_id": 2102, "management_group_id": selected_id,
            })
            self.assertEqual(response.status, 200, await response.text())
            refresh_permissions.assert_awaited_once()
            refresh_policy.assert_awaited_once()
            clear_qa.assert_called_once()
        response = await owner.post(path, json={
            "action": "assign_super_admin", "user_id": 2001, "management_group_ids": [1, selected_id],
        })
        self.assertEqual(response.status, 200, await response.text())
        await self.database.initialize()
        data = await (await owner.get(path)).json()
        self.assertEqual(data["default_group_id"], 1)
        self.assertEqual(data["group_assignments"], {"2102": selected_id})
        self.assertEqual(data["super_admins"], [{"user_id": 2001, "management_group_ids": [1, selected_id]}])
        self.assertEqual(await self.database.management_group_for_group(2102), selected_id)
        self.assertEqual(await permissions.effective_super_admin_ids(), frozenset({2001}))
        actions = {row["action"] for row in await self.database.list_audit_logs(limit=20)}
        self.assertTrue({"web_management_group_create", "web_group_assignment", "web_super_admin_groups"} <= actions)
        response = await owner.post(path, json={
            "action": "assign_super_admin", "user_id": 2001, "management_group_ids": [],
        })
        self.assertEqual(response.status, 200)
        self.assertEqual(await self.database.list_super_admin_management_groups(), {})

    async def test_group_management_rejects_invalid_input_without_writes(self) -> None:
        owner = await self.client(2000)
        path = "/api/management-groups"
        valid = {"action": "assign_super_admin", "user_id": 2001, "management_group_ids": [1]}
        await owner.post(path, json=valid)
        for body in (
            [], {}, {"action": []}, {"action": "unknown"},
            {"action": "create", "name": "默认"}, {"action": "create", "name": "a b"},
            {"action": "create", "name": "1"}, {"action": "create", "name": None},
            {"action": "assign_group", "group_id": 1000, "management_group_id": 1},
            {"action": "assign_group", "group_id": 9999, "management_group_id": 1},
            {"action": "assign_group", "group_id": True, "management_group_id": 1},
            {"action": "assign_group", "group_id": 2101, "management_group_id": 9999},
            {**valid, "user_id": 9999}, {**valid, "user_id": True}, {**valid, "user_id": 2000},
            *({**valid, "management_group_ids": ids} for ids in ([1, 1], [9999], [True], [[1]], ["1"], None)),
            {"action": "set_plugin", "management_group_id": 1, "plugin": "bot_core", "enabled": True, "confirmed": True},
            {"action": "set_plugin", "management_group_id": 1, "plugin": "operator_guess", "enabled": "true", "confirmed": True},
            {"action": "set_plugin", "management_group_id": 1, "plugin": "operator_guess", "enabled": True, "confirmed": "true"},
        ):
            with self.subTest(body=body):
                response = await owner.post(path, json=body)
                self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [1]})
        self.assertEqual(await self.database.list_management_group_assignments(), {2102: self.hidden_group_id})

    async def test_group_plugin_changes_use_only_the_selected_groups_and_report_saved_failures(self) -> None:
        owner = await self.client(2000)
        selected_id = await self.database.create_management_group("项目B", 2000)
        await self.database.set_group_management_group(group_id=2102, management_group_id=selected_id, actor_id=2000)
        path = "/api/management-groups"
        body = {"action": "set_plugin", "management_group_id": selected_id,
                "plugin": "operator_guess", "enabled": False, "confirmed": True, "group_ids": [2101]}
        with patch.object(plugin_settings, "set_many_enabled", AsyncMock()) as save:
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual((await response.json())["group_ids"], [2102])
            save.assert_awaited_once_with(plugin="operator_guess", group_ids={2102}, enabled=False, actor_id=2000)
            save.reset_mock()
            response = await owner.post(path, json={**body, "management_group_id": 1, "enabled": True})
            self.assertEqual(response.status, 200)
            save.assert_awaited_once_with(plugin="operator_guess", group_ids={2101}, enabled=True, actor_id=2000)
            save.side_effect = web.ConfigApplyError()
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 500)
            self.assertTrue((await response.json())["saved"])
            save.reset_mock()
            empty_id = await self.database.create_management_group("空分组", 2000)
            response = await owner.post(path, json={**body, "management_group_id": empty_id})
            self.assertEqual(response.status, 400)
            save.assert_not_awaited()
        records = [row for row in await self.database.list_audit_logs(limit=20)
                   if row["action"] == "web_management_group_plugin"]
        self.assertEqual(len(records), 2)
        self.assertTrue(any("group_ids=[2101]" in row["detail"] for row in records))
        self.assertTrue(any("group_ids=[2102]" in row["detail"] for row in records))

    async def test_bulk_assignments_replace_all_targets_and_refresh_once(self) -> None:
        from plugins.manager_suite.policy import policy_cache
        owner, admin = await self.client(2000), await self.client(2001)
        path = "/api/management-groups"
        selected_id = await self.database.create_management_group("批量目标", 2000)
        with (patch.object(permissions, "refresh_management_groups", AsyncMock()) as refresh,
              patch.object(policy_cache, "refresh", AsyncMock())):
            response = await owner.post(path, json={"action": "assign_group", "group_ids": [2101, 2102], "management_group_id": selected_id})
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(await self.database.list_management_group_assignments(), {2101: selected_id, 2102: selected_id})
            refresh.assert_awaited_once()
        with patch.object(permissions, "effective_super_admin_ids", AsyncMock(return_value={2001, 2002})):
            body = {"action": "assign_super_admin", "user_ids": [2001, 2002], "management_group_ids": [selected_id]}
            self.assertEqual((await admin.post(path, json=body)).status, 403)
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [selected_id], 2002: [selected_id]})
            for invalid in ([2001, 2001], [2001, 2000], [2001, 9999], [True], []):
                self.assertEqual((await owner.post(path, json={**body, "user_ids": invalid})).status, 400)
            self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [selected_id], 2002: [selected_id]})
            self.assertEqual((await owner.post(path, json={**body, "management_group_ids": []})).status, 200)
            self.assertEqual(await self.database.list_super_admin_management_groups(), {})

    async def test_bulk_group_settings_validate_before_writing_and_reload_once(self) -> None:
        from plugins.bot_core.plugin_settings import PluginSettings
        settings = PluginSettings()
        callback = AsyncMock()
        settings.register_reload("manager_suite", callback)
        settings.register_reload("maa_download", AsyncMock())
        owner, admin = await self.client(2000), await self.client(2001)
        path = "/api/groups/batch"
        body = {"action": "set_management", "group_ids": [2101, 2102], "enabled": False, "confirmed": True}
        with patch.object(web, "plugin_settings", settings), patch("plugins.bot_core.plugin_settings.store", self.database):
            self.assertEqual((await admin.post(path, json=body)).status, 403)
            self.assertEqual((await owner.post(path + "?preview_role=super_admin", json=body)).status, 403)
            for invalid in ([], [True], [2101, 2101], [2101, 9999], [1000]):
                self.assertEqual((await owner.post(path, json={**body, "group_ids": invalid})).status, 400)
            for update in ({"confirmed": False}, {"enabled": "false"}, {"action": []}):
                self.assertEqual((await owner.post(path, json={**body, **update})).status, 400)
            callback.assert_not_awaited()
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 200, await response.text())
            callback.assert_awaited_once()
            self.assertEqual(settings.allowed_group_ids(), set())
            response = await owner.post(path, json={**body, "enabled": True})
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(settings.allowed_group_ids(), {2101, 2102})
            callback.reset_mock()
            plugin_body = {**body, "action": "set_plugin", "plugin": "manager_suite"}
            response = await owner.post(path, json=plugin_body)
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(settings.group_ids("manager_suite"), set())
            callback.assert_awaited_once()
            callback.side_effect = RuntimeError("apply failed")
            response = await owner.post(path, json={**plugin_body, "enabled": True})
            self.assertEqual(response.status, 500)
            self.assertTrue((await response.json())["saved"])
            self.assertEqual(settings.group_ids("manager_suite"), {2101, 2102})
        self.assertTrue(any(row["action"] == "web_groups_batch" for row in await self.database.list_audit_logs(limit=20)))

    async def test_bulk_maa_updates_preserve_unselected_groups_and_reject_ineligible_targets(self) -> None:
        from plugins.bot_core.runtime_config import RuntimeSettings
        from plugins.maa_download.config import Config
        config = Config(maa_auto_upload_group_ids={9999})
        settings = RuntimeSettings()
        settings.register("maa", config)
        owner = await self.client(2000)
        body = {"action": "set_maa_upload", "group_ids": [2101, 2102], "enabled": True, "confirmed": True}
        with patch.object(web, "runtime_settings", settings), patch("plugins.bot_core.runtime_config.store", self.database):
            response = await owner.post("/api/groups/batch", json=body)
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(config.maa_auto_upload_group_ids, {2101, 2102, 9999})
            response = await owner.post("/api/groups/batch", json={**body, "group_ids": [2102], "enabled": False})
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(config.maa_auto_upload_group_ids, {2101, 9999})
            with patch.object(plugin_settings, "group_ids", return_value={2101}):
                response = await owner.post("/api/groups/batch", json=body)
                self.assertEqual(response.status, 400)
                self.assertEqual(config.maa_auto_upload_group_ids, {2101, 9999})

    async def test_shared_group_state_keeps_blacklists_aligned_with_authorized_scopes(self) -> None:
        await self.database.add_blacklist(user_id=123, reason="allowed", added_by=2000, management_group_id=1)
        await self.database.add_blacklist(user_id=456, reason="private", added_by=2000, management_group_id=self.hidden_group_id)
        admin = await self.client(2001)
        response = await admin.get("/api/control-state")
        self.assertEqual(response.status, 200, await response.text())
        manager = (await response.json())["manager"]
        self.assertEqual([group["id"] for group in manager["management_groups"]], [1])
        self.assertEqual(set(manager["global_settings"]), {"1"})
        self.assertEqual(set(manager["blacklists"]), {"1"})
        self.assertEqual(manager["blacklists"]["1"][0]["user_id"], 123)
        self.assertNotIn("456", str(manager))
        response = await admin.post("/api/qa", json={
            "scope_type": "management_group", "scope_id": 1,
            "match_mode": "exact", "question": "hello", "answer_text": "world",
        })
        self.assertEqual(response.status, 200, await response.text())

    async def test_capacity_query_is_owner_only_and_uses_shared_service(self) -> None:
        from plugins.manager_suite import capacity

        owner, admin = await self.client(2000), await self.client(2001)
        for client, query in ((admin, ""), (owner, "?preview_role=super_admin"),
                              (owner, "?preview_role=admin&preview_group_id=2101"),
                              (owner, "?preview_role=group_owner&preview_group_id=2101")):
            self.assertEqual((await client.get("/api/group-capacity" + query)).status, 403)
        with patch.object(capacity, "store", self.database), patch.object(capacity, "query_group_capacity", wraps=capacity.query_group_capacity):
            self.bot.get_group_info = AsyncMock(return_value=SimpleNamespace(
                group_name="接收群", member_count=200, max_member_count=1000,
            ))
            response = await owner.get("/api/group-capacity")
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
            self.assertEqual(result["management_group_id"], 1)
            self.assertEqual(result["total_free_slots"], 800)
            self.assertEqual([g["group_id"] for g in result["recommendations"]], [2101])
            self.bot.get_group_info.side_effect = RuntimeError("platform unavailable")
            response = await owner.get("/api/group-capacity?management_group_id=1")
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["total_free_slots"], 800)
            for value in ("0", "-1", "true", "unknown", "9999"):
                self.assertEqual((await owner.get("/api/group-capacity?management_group_id=" + value)).status, 400)
            with patch.object(web, "_bot_for_session", return_value=None):
                response = await owner.get("/api/group-capacity")
                self.assertEqual(response.status, 503)

    async def test_primary_group_set_is_owner_only_confirmed_and_refreshes_permissions(self) -> None:
        owner, admin = await self.client(2000), await self.client(2001)
        selected_id = await self.database.create_management_group("新主分组", 2000)
        body = {"action": "set_primary", "management_group_id": selected_id, "confirmed": True}
        path = "/api/management-groups"
        with patch.object(permissions, "refresh_management_groups", AsyncMock()) as refresh:
            self.assertEqual((await admin.post(path, json=body)).status, 403)
            self.assertEqual((await owner.post(path + "?preview_role=super_admin", json=body)).status, 403)
            for value in (False, "true", None):
                self.assertEqual((await owner.post(path, json={**body, "confirmed": value})).status, 400)
            refresh.assert_not_awaited()
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 200, await response.text())
            refresh.assert_awaited_once()
            self.assertEqual(int((await self.database.get_primary_management_group())["id"]), selected_id)
        audits = await self.database.list_audit_logs(limit=20)
        self.assertTrue(any(row["action"] == "web_management_group_primary" for row in audits))
        with patch.object(permissions, "refresh_management_groups", AsyncMock(side_effect=RuntimeError("refresh failed"))):
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 500)
            self.assertTrue((await response.json())["saved"])
            self.assertEqual(int((await self.database.get_primary_management_group())["id"]), selected_id)
        with patch.object(permissions, "refresh_management_groups", AsyncMock()):
            self.assertEqual((await owner.post(path, json=body)).status, 200)
        self.assertEqual((await self.command(admin, "管理分组 主分组 默认")).status, 403)
        self.assertEqual((await self.command(admin, "群容量")).status, 403)

    async def test_plugin_maintenance_is_owner_only_confirmed_and_audited(self) -> None:
        owner, admin = await self.client(2000), await self.client(2001)
        path = "/api/plugins/maintenance"
        state = await (await owner.get("/api/state")).json()
        plugins = {plugin["name"]: plugin for plugin in state["plugins"]}
        self.assertTrue(plugins["operator_guess"]["cache_clearable"])
        self.assertTrue(plugins["prts_difficulty"]["cache_clearable"])
        self.assertFalse(plugins["bot_core"]["cache_clearable"])
        body = {"plugin": "operator_guess", "action": "disable_and_clear", "confirmed": True}
        with patch.object(plugin_settings, "maintain", AsyncMock(return_value=12345)) as maintain:
            for client, query in ((admin, ""), (owner, "?preview_role=super_admin")):
                self.assertEqual((await client.post(path + query, json=body)).status, 403)
            maintain.assert_not_awaited()
            for values in (
                {**body, "plugin": "bot_core"}, {**body, "action": "unknown"},
                {**body, "confirmed": False}, {**body, "confirmed": "true"},
                {**body, "plugin": []}, {**body, "action": []},
            ):
                self.assertEqual((await owner.post(path, json=values)).status, 400)
            maintain.assert_not_awaited()
            response = await owner.post(path, json=body)
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"ok": True, "freed_bytes": 12345})
            maintain.assert_awaited_once_with(plugin="operator_guess", action="disable_and_clear", actor_id=2000)
        audits = await self.database.list_audit_logs(limit=10)
        record = next(row for row in audits if row["action"] == "web_plugin_maintenance")
        self.assertIn("freed_bytes=12345", record["detail"])
        self.assertIsNone(record["target_group_id"])

    async def test_plugin_maintenance_reports_incomplete_operations(self) -> None:
        from plugins.bot_core.interaction import ConfigApplyError

        owner = await self.client(2000)
        body = {"plugin": "operator_guess", "action": "disable_and_clear", "confirmed": True}
        for error, status in ((ValueError("请先停用"), 400), (ConfigApplyError(), 500), (OSError("disk"), 500)):
            with self.subTest(error=type(error).__name__), patch.object(plugin_settings, "maintain", AsyncMock(side_effect=error)):
                response = await owner.post("/api/plugins/maintenance", json=body)
                self.assertEqual(response.status, status)
                data = await response.json()
                self.assertIn("error", data)
                if isinstance(error, ConfigApplyError):
                    self.assertTrue(data["saved"])

    async def test_memberships_control_visibility_live_without_relogin(self) -> None:
        await self.database.initialize()
        owner, admin = await self.client(2000), await self.client(2001)
        state = await (await owner.get("/api/state")).json()
        self.assertIn(2102, [group["id"] for group in state["groups"]])
        self.assertNotIn("super_admin_access", str(state))
        state = await (await admin.get("/api/state")).json()
        self.assertNotIn("2102", str(state))
        self.assertEqual([group["id"] for group in state["management_groups"]], [1])
        self.assertFalse(state["capabilities"]["request_manager"])
        preview = await (await owner.get("/api/state?preview_role=super_admin&preview_group_id=2102")).json()
        self.assertEqual([group["id"] for group in preview["groups"]], [2102])
        self.assertEqual((await owner.post("/api/group-permissions", json={})).status, 404)
        response = await owner.post("/api/management-groups", json={
            "action": "assign_super_admin", "user_ids": [2001], "management_group_ids": [self.hidden_group_id],
        })
        self.assertEqual(response.status, 200)
        state = await (await admin.get("/api/state")).json()
        self.assertEqual([group["id"] for group in state["groups"]], [2102])
        await self.database.set_super_admin_management_groups(user_id=2001, management_group_ids=[], actor_id=2000)
        state = await (await admin.get("/api/state")).json()
        self.assertEqual(state["groups"], [])
        self.assertEqual(state["management_groups"], [])
        response = await self.command(admin, "2101 状态")
        self.assertEqual(response.status, 403)

    async def test_group_roles_are_cached_across_requests_and_sessions(self) -> None:
        actor_id = 2_100
        started = set()
        all_started = asyncio.Event()

        async def group_role(bot: object, actor: int, group_id: int, **kwargs: object) -> str:
            started.add(group_id)
            if started == {2_101, 2_102}:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), timeout=1)
            return "admin" if group_id == 2_101 else "member"

        with patch.object(permissions, "role_for_group", AsyncMock(side_effect=group_role)) as roles:
            first, second = await self.client(actor_id), await self.client(actor_id)
            responses = await asyncio.gather(first.get("/api/state"), second.get("/api/state"))
            for response in responses:
                self.assertEqual(response.status, 200, await response.text())
                state = await response.json()
                self.assertEqual([group["id"] for group in state["groups"]], [2_101])
            self.assertEqual(roles.await_count, 2)
            self.assertTrue(all(call.kwargs["no_cache"] is False for call in roles.await_args_list))
            with patch.object(plugin_settings, "allowed_group_ids", return_value={2_102}):
                response = await first.get("/api/state")
                self.assertEqual(response.status, 403, await response.text())
            with patch.object(web, "_bot_for_session", return_value=None):
                response = await first.get("/api/state")
                self.assertEqual(response.status, 403, await response.text())
            self.assertEqual(roles.await_count, 2)

    async def test_management_entry_rechecks_assignments_with_cached_roles(self) -> None:
        with (
            patch.object(permissions, "role_for_group", AsyncMock(return_value="member")) as roles,
            patch.object(permissions, "is_primary_management_group_target", return_value=True) as primary,
        ):
            session = web.AdminSession(99, 2_100, expires_at=999, management_entry=True)
            access = await web._session_access(session)
            self.assertEqual(access.group_roles, {2_101: "admin", 2_102: "admin"})
            self.assertEqual(roles.await_count, 3)
            primary.return_value = False
            with self.assertRaises(web.PermissionDenied):
                await web._session_access(session)
            self.assertEqual(roles.await_count, 3)

    async def test_management_entry_does_not_treat_failed_lookup_as_membership(self) -> None:
        async def group_role(bot: object, actor: int, group_id: int, **kwargs: object) -> str:
            if group_id == int(plugin_config.management_group_id):
                raise web.PermissionDenied("not a member")
            return "member"

        with patch.object(permissions, "role_for_group", AsyncMock(side_effect=group_role)):
            session = web.AdminSession(99, 2_100, expires_at=999, management_entry=True)
            with self.assertRaises(web.PermissionDenied):
                await web._session_access(session)

    async def test_snapshots_commands_and_qa_do_not_expose_or_change_hidden_groups(self) -> None:
        client = await self.client(2_001)
        response = await client.get("/api/control-state")
        self.assertEqual(response.status, 200, await response.text())
        state = await response.json()
        self.assertNotIn("2102", str(state))
        for command in ("群组", "群别名", "管理分组", "审计"):
            response = await self.command(client, command)
            self.assertEqual(response.status, 200, await response.text())
            self.assertNotIn("2102", str(await response.json()))
        for command in ("2102 状态", "2102 帮助", "2102 申请头衔 title", "2102 禁言123 10", "2102 禁言 123 10", "群别名2102 other", "全局欢迎 私有分组 修改", "黑名单 私有分组", "全局统计 私有分组", "全局解锁 私有分组", "管理分组 加群 默认 2102"):
            response = await self.command(client, command)
            self.assertEqual(response.status, 403, (command, await response.text()))
        response = await client.get("/api/qa?scope_type=group&scope_id=2102")
        self.assertEqual(response.status, 403)
        response = await client.post("/api/qa-permission", json={
            "scope_type": "group", "scope_id": 2_102, "access_mode": "disabled", "restricted_message": "",
        })
        self.assertEqual(response.status, 403)
        response = await client.post("/api/qa", json={
            "scope_type": "management_group", "scope_id": self.hidden_group_id,
            "match_mode": "exact", "question": "hello", "answer_text": "world",
        })
        self.assertEqual(response.status, 403)
        with patch("plugins.manager_suite.management.unlock_all_groups", AsyncMock(return_value=SimpleNamespace(succeeded=(2_101,), failed=()))) as unlock:
            response = await self.command(client, "全局解锁")
            self.assertEqual(response.status, 200, await response.text())
            unlock.assert_awaited_once_with(self.bot, group_ids={2_101})

    async def test_control_commands_skip_all_management_snapshots(self) -> None:
        client = await self.client(2_000)
        with (
            patch.object(web, "_manager_management_state", AsyncMock()) as manager,
            patch.object(web, "_plugin_management_state", AsyncMock()) as plugins,
            patch.object(self.database, "list_group_management_snapshots", AsyncMock()) as groups,
        ):
            response = await client.get("/api/control-state?section=commands")
            self.assertEqual(response.status, 200, await response.text())
            data = await response.json()
            self.assertIn("manager_suite", data["commands"])
            self.assertEqual(data["manager"], {"groups": []})
            self.assertEqual(data["plugins"], {})
            manager.assert_not_awaited()
            plugins.assert_not_awaited()
            groups.assert_not_awaited()

    async def test_selected_group_reads_only_its_snapshot_and_checks_visibility(self) -> None:
        owner, admin = await self.client(2_000), await self.client(2_001)
        with (
            patch.object(self.database, "list_group_management_snapshots", wraps=self.database.list_group_management_snapshots) as groups,
            patch.object(web, "_manager_management_state", AsyncMock()) as manager,
            patch.object(web, "_plugin_management_state", AsyncMock()) as plugins,
        ):
            response = await owner.get("/api/control-state?section=group&group_id=2102")
            self.assertEqual(response.status, 200, await response.text())
            data = await response.json()
            self.assertEqual([row["group_id"] for row in data["manager"]["groups"]], [2_102])
            groups.assert_awaited_once_with([2_102])
            self.assertEqual(data["commands"], {})
            self.assertEqual(data["plugins"], {})
            groups.reset_mock()
            for query, status in (
                ("section=group&group_id=2102", 403),
                ("section=group&group_id=9999", 403),
                ("section=group", 400),
                ("section=group&group_id=abc", 400),
                ("section=group&group_id=0", 400),
                ("section=unknown", 400),
            ):
                response = await admin.get(f"/api/control-state?{query}")
                self.assertEqual(response.status, status, await response.text())
            response = await owner.get("/api/control-state?section=group&group_id=2102&preview_role=super_admin")
            self.assertEqual(response.status, 403)
            groups.assert_not_awaited()
            manager.assert_not_awaited()
            plugins.assert_not_awaited()

    async def test_selected_group_preserves_group_role_redaction(self) -> None:
        await self.database.add_whitelist(2_101, 123, 2_000)
        await self.database.add_verification_question(
            group_id=2_101, prompt="private question", answer_hashes_json='["secret"]', added_by=2_000,
        )
        for role in ("admin", "group_owner"):
            with patch.object(permissions, "role_for_group", AsyncMock(return_value=role)):
                web.web_role_cache = web.WebRoleCache()
                client = await self.client(2_100)
                response = await client.get("/api/control-state?section=group&group_id=2101")
                self.assertEqual(response.status, 200, await response.text())
                group = (await response.json())["manager"]["groups"][0]
                self.assertEqual(bool(group["whitelist"]), role == "group_owner")
                self.assertEqual(bool(group["verification_questions"]), role == "group_owner")
                self.assertEqual(group["verification"] is not None, role == "group_owner")
                self.assertNotIn("secret", str(group))

    async def test_confirmation_rechecks_new_restrictions(self) -> None:
        client = await self.client(2_001)
        response = await self.command(client, "群别名2101 changed")
        self.assertEqual(response.status, 200, await response.text())
        self.assertTrue((await response.json())["confirmation_required"])
        await self.database.set_super_admin_management_groups(user_id=2001, management_group_ids=[], actor_id=2000)
        response = await client.post("/api/control-confirm", json={"target": "manager_suite", "confirmed": True})
        self.assertEqual(response.status, 403, await response.text())
        aliases = await self.database.list_group_aliases()
        self.assertEqual(next(row["alias"] for row in aliases if row["group_id"] == 2_101), "alias2101")

    async def test_confirmation_checks_saved_scope_when_primary_and_permissions_change(self) -> None:
        await self.database.add_blacklist(123, "keep", 2000, management_group_id=1)
        client = await self.client(2001)
        response = await self.command(client, "解黑123")
        self.assertEqual(response.status, 200, await response.text())
        self.assertTrue((await response.json())["confirmation_required"])
        await self.database.set_primary_management_group(self.hidden_group_id)
        await self.database.set_super_admin_management_groups(
            user_id=2001, management_group_ids=[self.hidden_group_id], actor_id=2000,
        )
        response = await client.post("/api/control-confirm", json={"target": "manager_suite", "confirmed": True})
        self.assertEqual(response.status, 403, await response.text())
        self.assertEqual([row["user_id"] for row in await self.database.list_blacklist(management_group_id=1)], [123])

    async def test_call_admin_rules_are_owner_only_and_edits_survive_reload(self) -> None:
        from plugins.call_admin import match_keyword, match_reminder, plugin_config as call_config
        from plugins.call_admin.config import Config, DEFAULT_REMINDER_PATTERNS
        from plugins.bot_core.runtime_config import RuntimeSettings

        settings = RuntimeSettings()
        settings.register("call_admin", call_config)
        self.enterContext(patch.object(web, "runtime_settings", settings))
        self.enterContext(patch("plugins.bot_core.runtime_config.store", self.database))
        self.enterContext(patch.object(call_config, "call_admin_keywords", {"管理", "举报"}))
        self.enterContext(patch.object(call_config, "call_admin_reminder_patterns", list(DEFAULT_REMINDER_PATTERNS)))
        owner, admin = await self.client(2_000), await self.client(2_001)
        path = "/api/call-admin-rules"
        self.assertEqual((await admin.get(path)).status, 403)
        self.assertEqual((await owner.get(path + "?preview_role=super_admin")).status, 403)
        data = await (await owner.get(path)).json()
        self.assertEqual(set(data["keywords"]), {"管理", "举报"})
        self.assertEqual(data["fixed_keyword"], "呼叫管理")
        self.assertEqual(data["reminder_patterns"], list(DEFAULT_REMINDER_PATTERNS))
        self.assertIn("呼叫管理", data["keyword_pattern"])
        patterns = [r"[别再]{2}刷屏[！!]*$", r"管理[呢啊]{1,3}，?快来$"]
        for key, value in (("keywords", "值班+,举报"), ("reminder_patterns", json.dumps(patterns))):
            body = {"action": "set", "name": f"call_admin.call_admin_{key}", "value": value}
            self.assertEqual((await admin.post("/api/runtime-config", json=body)).status, 403)
            self.assertEqual((await owner.post("/api/runtime-config?preview_role=super_admin", json=body)).status, 403)
            response = await owner.post("/api/runtime-config", json=body)
            self.assertEqual(response.status, 200, await response.text())
            self.assertFalse((await response.json())["restart_required"])
        self.assertEqual(match_keyword("值班+ 有人刷屏"), "值班+")
        self.assertEqual(match_keyword("呼叫管理有人刷屏"), "呼叫管理")
        self.assertTrue(await match_reminder("别再刷屏！"))
        self.assertFalse(await match_reminder("再说群要没了"))
        restored = Config(management_group_id=1000)
        reloaded = RuntimeSettings()
        reloaded.register("call_admin", restored)
        await reloaded.load()
        self.assertEqual(restored.call_admin_keywords, {"值班+", "举报"})
        self.assertEqual(restored.call_admin_reminder_patterns, patterns)
        name = "call_admin.call_admin_reminder_patterns"
        for invalid in (
            ["["], [""], ["a" * 501], ["x"] * 21, [42], {"pattern": "x"},
            ["a{999999999999999999}"], ["a\nb"],
        ):
            response = await owner.post("/api/runtime-config", json={
                "action": "set", "name": name, "value": json.dumps(invalid),
            })
            self.assertEqual(response.status, 400, await response.text())
            self.assertEqual(call_config.call_admin_reminder_patterns, patterns)
        response = await owner.post("/api/runtime-config", json={"action": "set", "name": name, "value": "[]"})
        self.assertEqual(response.status, 200)
        self.assertFalse(await match_reminder("管理呢管一下"))
        self.assertEqual((await (await owner.get(path)).json())["reminder_patterns"], [])
        response = await owner.post("/api/runtime-config", json={"action": "reset", "name": name})
        self.assertEqual(response.status, 200)
        self.assertEqual(call_config.call_admin_reminder_patterns, list(DEFAULT_REMINDER_PATTERNS))
        # Line-based values can start with a character class and include regex commas.
        settings.parse(name, "[别再]{2}刷屏$\n管理[呢啊]{1,3}$")

    async def test_plugin_targets_and_shared_reminders_enforce_scope(self) -> None:
        client = await self.client(2_001)
        for command in ("用户订阅 2102 123 全部", "新建 x", "确认"):
            response = await self.command(client, command, "arknights_reminders")
            self.assertEqual(response.status, 403, await response.text())
        service = SimpleNamespace(status_text=lambda group_id: str(group_id))
        with patch("plugins.operator_guess.runtime.get_service", return_value=service):
            response = await self.command(client, "状态", "operator_guess", group_id=2_102)
            self.assertEqual(response.status, 403)
            response = await self.command(client, "状态", "operator_guess")
            self.assertEqual((await response.json())["result"], {"2101": "2101"})
        from plugins.call_admin import cooldowns
        with patch.dict(cooldowns, {(2_101, 123): 1, (2_102, 123): 1}, clear=True):
            response = await self.command(client, "状态", "call_admin")
            result = (await response.json())["result"]
            self.assertEqual(result["enabled_groups"], [2_101])
            self.assertEqual(result["cooldown_count"], 1)
            await self.command(client, "清空冷却", "call_admin")
            self.assertEqual(cooldowns, {(2_102, 123): 1})

    async def test_running_plugin_snapshots_filter_hidden_settings_events_and_subscriptions(self) -> None:
        guess = SimpleNamespace(
            season_identity=lambda: ScopedItem(None),
            status_text=lambda group_id: str(group_id),
            database=SimpleNamespace(
                list_operator_aliases=AsyncMock(return_value=[]),
                list_group_settings=AsyncMock(return_value=[{"group_id": 2_101}, {"group_id": 2_102}]),
            ),
        )
        reminder = SimpleNamespace(
            status=lambda: {},
            database=SimpleNamespace(
                list_admin_events=AsyncMock(return_value=[ScopedItem(None), ScopedItem(2_101), ScopedItem(2_102)]),
                list_candidates=AsyncMock(return_value=[]),
                list_subscriptions=AsyncMock(return_value=[{"group_id": 2_101}, {"group_id": 2_102}]),
            ),
        )
        with (
            patch("plugins.operator_guess.runtime.get_service", return_value=guess),
            patch("plugins.arknights_reminders.runtime.get_service", return_value=reminder),
        ):
            client = await self.client(2_001)
            response = await client.get("/api/control-state")
            self.assertEqual(response.status, 200, await response.text())
            state = await response.json()
            self.assertNotIn("2102", str(state))
            self.assertEqual(state["plugins"]["operator_guess"]["groups"], {"2101": "2101"})
            self.assertEqual(len(state["plugins"]["arknights_reminders"]["events"]), 2)

    async def test_request_management_offline_and_platform_failure_preserve_pending(self) -> None:
        owner = await self.client(2_000)
        row, _ = await self.database.enqueue_request_review(
            request_key="offline", kind="friend", request_type="friend_request", group_id=None,
            initiator_id=123, initiator_uid="uid", request_seq=None, comment="", created_at=1_700_000_000,
        )
        with patch.object(web, "_bot_for_session", return_value=None):
            response = await owner.post("/api/request-manager", json={"command": "请求管理 好友 同意"})
            self.assertEqual(response.status, 200)
            response = await owner.post("/api/request-manager", json={
                "command": f"请求管理 同意 {row['id']}", "confirmed": True,
            })
            self.assertEqual(response.status, 400)
        self.bot.accept_friend_request.side_effect = RuntimeError("platform unavailable")
        response = await owner.post("/api/request-manager", json={
            "command": f"请求管理 同意 {row['id']}", "confirmed": True,
        })
        self.assertEqual((await self.database.get_request_review(row["id"]))["status"], "pending")

    async def test_request_management_is_owner_only_and_reuses_review_processing(self) -> None:
        owner, admin = await self.client(2_000), await self.client(2_001)
        for method in (admin.get, admin.post):
            self.assertEqual((await method("/api/request-manager")).status, 403)
        self.assertEqual((await owner.get("/api/request-manager?preview_role=super_admin")).status, 403)
        self.assertEqual((await owner.post("/api/request-manager?preview_role=super_admin", json={})).status, 403)
        for command in ("请求管理好友 审核", "请求管理 好友 通知 关", "请求管理 入群 审核"):
            response = await owner.post("/api/request-manager", json={"command": command})
            self.assertEqual(response.status, 200, await response.text())
        settings = (await (await owner.get("/api/request-manager")).json())["settings"]
        self.assertEqual(settings["friend"]["action"], "review")
        self.assertFalse(settings["friend"]["notify"])
        self.assertEqual((await owner.post("/api/request-manager", json={"command": "请求管理员"})).status, 400)
        for kind, request_type, group_id in (("friend", "friend_request", None), ("invitation", "group_invitation", 2_102)):
            row, _ = await self.database.enqueue_request_review(
                request_key=kind, kind=kind, request_type=request_type, group_id=group_id,
                initiator_id=123, initiator_uid="private-uid", request_seq=42,
                comment="hello", created_at=1_700_000_000,
            )
            pending = await (await owner.get("/api/request-manager")).json()
            self.assertNotIn("private-uid", str(pending))
            self.assertEqual(pending["pending"][0]["id"], row["id"])
            command = f"请求管理 {'同意' if kind == 'friend' else '拒绝'} {row['id']}"
            response = await owner.post("/api/request-manager", json={"command": command})
            self.assertEqual(response.status, 400)
            for _ in range(2):
                response = await owner.post("/api/request-manager", json={"command": command, "confirmed": True})
                self.assertEqual(response.status, 200, await response.text())
        self.bot.accept_friend_request.assert_awaited_once_with(initiator_uid="private-uid")
        self.bot.reject_group_invitation.assert_awaited_once_with(group_id=2_102, invitation_seq=42)
        self.assertEqual((await (await owner.get("/api/request-manager")).json())["pending"], [])
