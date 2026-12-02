from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.adapter import Adapter
from nonebot.adapters.milky.config import ClientInfo
from nonebot.adapters.milky.exception import ActionFailed
from pydantic import SecretStr, ValidationError

nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
nonebot.require("plugins.bot_core")

from plugins.bot_core import web_admin as web
from plugins.bot_core.config import Config
from plugins.bot_core.database import Database, plugin_config
from plugins.bot_core.interaction import (
    CommandContext, HELP_CATEGORY_BY_WORD, PermissionDenied, build_help_text,
    new_operation_id, parse_flat_command,
)
from plugins.bot_core.runtime_config import RuntimeSettings
from plugins.manager_suite import management


class MessageSendingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "control.sqlite3")
        await self.database.initialize()
        self.enterContext(patch.object(plugin_config, "message_sending_enabled", True))
        self.settings = RuntimeSettings()
        self.settings.register("core", plugin_config)
        self.enterContext(patch("plugins.bot_core.runtime_config.store", self.database))
        self.enterContext(patch.object(management, "store", self.database))
        self.enterContext(patch.object(management, "runtime_settings", self.settings))

    def context(self, command: str, actor_id: int = 2000) -> CommandContext:
        parsed = parse_flat_command(
            command, chat_group_id=actor_id, management_group_id=1000,
            managed_group_ids={2101}, is_private=True,
        )
        return CommandContext(
            bot_id=99, chat_group_id=-actor_id, actor_id=actor_id,
            actor_role="owner" if actor_id == 2000 else "super_admin",
            command=parsed, target_group_id=None, operation_id=new_operation_id(),
        )

    async def test_commands_persist_and_reload_without_sending_confirmation(self) -> None:
        await management.execute_command(None, None, self.context("关闭所有发言"))
        self.assertFalse(plugin_config.message_sending_enabled)
        reloaded_config = Config(management_group_id=1000, owner_user_id=2000)
        reloaded = RuntimeSettings()
        reloaded.register("core", reloaded_config)
        await reloaded.load()
        self.assertFalse(reloaded_config.message_sending_enabled)
        from plugins.manager_suite.commands import _send_command_reply
        bot = SimpleNamespace(send=AsyncMock())
        await _send_command_reply(bot, None, user_id=2000, message="closed")
        bot.send.assert_not_awaited()
        await management.execute_command(None, None, self.context("开启所有发言"))
        self.assertTrue(plugin_config.message_sending_enabled)
        audits = await self.database.list_audit_logs(limit=10)
        self.assertEqual({row["action"] for row in audits}, {
            "message_sending_disable", "message_sending_enable",
        })
        self.assertTrue(all(row["outcome"] == "success" for row in audits))

    async def test_non_owner_cannot_change_sending(self) -> None:
        with self.assertRaises(PermissionDenied):
            await management.execute_command(None, None, self.context("关闭所有发言", 2001))
        self.assertTrue(plugin_config.message_sending_enabled)

    async def test_failed_save_preserves_current_state(self) -> None:
        with patch.object(self.database, "set_runtime_setting", AsyncMock(side_effect=OSError("disk"))):
            with self.assertRaises(OSError):
                await self.settings.set("core.message_sending_enabled", "关", actor_id=2000)
        self.assertTrue(plugin_config.message_sending_enabled)

    async def test_transport_blocks_real_sdk_messages_and_files_but_allows_management(self) -> None:
        http = AsyncMock(return_value={"message_seq": 1, "time": 1})
        adapter = SimpleNamespace(call_http=http)
        adapter._call_api = lambda bot, api, **data: Adapter._call_api(adapter, bot, api, **data)
        bot = Bot(adapter, "99", ClientInfo())
        await bot.send_private_message(user_id=2000, message="before")
        self.assertEqual(http.await_count, 1)
        http.reset_mock()
        await self.settings.set("core.message_sending_enabled", "关", actor_id=2000)
        for api, params in (
            ("send_private_message", {"user_id": 2000, "message": "reply"}),
            ("send_group_message", {"group_id": 2101, "message": "scheduled"}),
            ("send_group_nudge", {"group_id": 2101, "user_id": 2000}),
            ("send_friend_nudge", {"user_id": 2000}),
            ("upload_private_file", {"user_id": 2000, "raw": b"file", "file_name": "a.txt"}),
            ("upload_group_file", {"group_id": 2101, "raw": b"file", "file_name": "a.txt"}),
        ):
            with self.subTest(api=api), self.assertRaises(ActionFailed):
                await bot.call_api(api, **params)
        http.assert_not_awaited()
        await bot.call_api("set_group_member_mute", group_id=2101, user_id=2001, duration=60)
        http.assert_awaited_once()
        http.reset_mock()
        await self.settings.set("core.message_sending_enabled", "开", actor_id=2000)
        await bot.send_group_message(group_id=2101, message="after")
        http.assert_awaited_once()

    def test_exact_commands_in_every_entry_and_owner_help(self) -> None:
        for word in ("关闭所有发言", "开启所有发言"):
            for private, group in ((True, 2000), (False, 1000), (False, 2101)):
                with self.subTest(word=word, private=private, group=group):
                    def parse(text: str):
                        return parse_flat_command(
                            text, chat_group_id=group, management_group_id=1000,
                            managed_group_ids={2101}, is_private=private,
                        )
                    self.assertEqual(parse(word).spec.minimum_role, "owner")
                    for text in (word + "123", word + " 开", word + "排行榜"):
                        self.assertIsNone(parse(text))
            category = HELP_CATEGORY_BY_WORD[word]
            self.assertEqual(category, "Bot与网站服务")
            self.assertIn(word, build_help_text("owner", management_entry=True, topic=category))
            for role in ("member", "admin", "group_owner", "super_admin"):
                self.assertNotIn(word, build_help_text(role, management_entry=True, topic=category))


class OwnerLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "web.sqlite3")
        await self.database.initialize()
        self.token = "owner-test-" + "x" * 40
        self.tokens = web.AccessTokens(link_ttl=60, session_ttl=600)
        self.enterContext(patch.object(plugin_config, "web_admin_owner_token", SecretStr(self.token)))
        self.enterContext(patch.object(plugin_config, "web_admin_public_url", "https://admin.example.com"))
        self.enterContext(patch.object(plugin_config, "message_sending_enabled", True))
        self.enterContext(patch.object(web, "access_tokens", self.tokens))
        self.bots = self.enterContext(patch.object(web, "get_bots", return_value={}))
        self.enterContext(patch.object(web, "store", self.database))
        self.enterContext(patch("plugins.bot_core.runtime_config.store", self.database))
        settings = RuntimeSettings()
        settings.register("core", plugin_config)
        self.enterContext(patch.object(web, "runtime_settings", settings))
        self.client = await self.enterAsyncContext(TestClient(
            TestServer(web.create_app()), cookie_jar=CookieJar(unsafe=True),
            headers={"Origin": "https://admin.example.com"},
        ))

    async def login(self, **values: object):
        return await self.client.post("/api/session", json={"owner_token": self.token, **values})

    async def test_direct_login_is_bound_to_owner_and_works_offline_then_reconnects(self) -> None:
        response = await self.login(actor_id=2001, bot_id=1234)
        self.assertEqual(response.status, 200)
        cookie = response.cookies[web.COOKIE_NAME]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        session = self.tokens.get(cookie.value)
        self.assertEqual(session.actor_id, 2000)
        self.assertEqual(session.bot_id, 0)
        self.assertEqual((await web._session_access(session)).actor_role, "owner")
        bot = SimpleNamespace(self_id="99")
        self.bots.return_value = {"99": bot}
        self.assertIs(web._bot_for_session(session), bot)

    async def test_rejects_invalid_disabled_and_cross_origin_login(self) -> None:
        for value in ("wrong", "\ud800", None, 123, [], {}):
            self.assertEqual((await self.login(owner_token=value)).status, 401)
        self.assertEqual((await self.client.post(
            "/api/session", json={"owner_token": self.token}, headers={"Origin": "https://other.example"},
        )).status, 403)
        with patch.object(plugin_config, "web_admin_owner_token", None):
            self.assertEqual((await self.login()).status, 401)
        self.assertEqual(len(self.tokens._sessions), 0)

    async def test_owner_can_toggle_offline_but_other_roles_and_preview_cannot(self) -> None:
        response = await self.login()
        self.client.session.headers["Cookie"] = f"{web.COOKIE_NAME}={response.cookies[web.COOKIE_NAME].value}"
        response = await self.client.get("/api/state")
        self.assertEqual(response.status, 200, await response.text())
        state = await response.json()
        self.assertEqual(state["actor_role"], "owner")
        self.assertFalse(state["bot_online"])
        self.assertTrue(state["message_sending_enabled"])
        response = await self.client.post("/api/message-sending", json={"enabled": False})
        self.assertEqual(response.status, 200, await response.text())
        self.assertFalse(plugin_config.message_sending_enabled)
        self.assertFalse((await (await self.client.get("/api/state")).json())["message_sending_enabled"])
        self.assertEqual((await self.client.post(
            "/api/message-sending?preview_role=super_admin", json={"enabled": True},
        )).status, 403)
        for value in ("true", 1, None):
            self.assertEqual((await self.client.post(
                "/api/message-sending", json={"enabled": value},
            )).status, 400)
        for role in ("member", "admin", "group_owner", "super_admin"):
            with patch.object(web, "_session_access", AsyncMock(return_value=web.SessionAccess(
                bot=None, actor_role=role, group_roles={},
            ))):
                self.assertEqual((await self.client.post(
                    "/api/message-sending", json={"enabled": True},
                )).status, 403)
        self.assertFalse(plugin_config.message_sending_enabled)
        audits = await self.database.list_audit_logs(limit=10)
        self.assertEqual(audits[0]["action"], "web_message_sending")
        self.assertEqual(audits[0]["actor_id"], 2000)

    def test_owner_token_requires_32_bytes_and_is_redacted(self) -> None:
        with self.assertRaises(ValidationError):
            Config(management_group_id=1000, owner_user_id=2000, web_admin_owner_token="short")
        config = Config(management_group_id=1000, owner_user_id=2000, web_admin_owner_token=self.token)
        self.assertNotIn(self.token, repr(config))
