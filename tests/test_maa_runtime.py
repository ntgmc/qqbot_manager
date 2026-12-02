from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import nonebot
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from nonebot.exception import FinishedException
from nonebot.adapters.milky.exception import InvalidAccessToken, NetworkError
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent

nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from framework.storage import MemoryStateStore
from plugins.maa_download import commands
from plugins.maa_download.config import Config
from plugins.maa_download.service import MaaUploadService, UPLOAD_CONFIRMATION_SECONDS
from plugins.bot_core.database import Database
from plugins.bot_core.interaction import (
    HELP_CATEGORY_BY_WORD, HELP_PLUGIN_BY_WORD, ConfigApplyError, InputError, PermissionDenied,
    build_help_text, parse_flat_command,
)
from plugins.bot_core.runtime_config import RuntimeSettings
from plugins.bot_core import web_admin
from tests.test_maa_upload import bot_stub, client_stub, file_stub


def message_event(text, *, private=False, group_id=123, sender_id=2000):
    segments = [MessageSegment.text(text).dump()]
    if not private:
        segments.insert(0, MessageSegment.mention(9999).dump())
    model = FriendMessageEvent if private else GroupMessageEvent
    return model.model_validate({
        "type": "message_receive", "self_id": 9999, "time": 1,
        "data": {
            "message_scene": "friend" if private else "group",
            "peer_id": sender_id if private else group_id,
            "sender_id": sender_id, "message_seq": 1, "time": 1,
            "segments": segments,
        },
    })


class MaaRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_upload_stage_omits_zero_failures_and_keeps_pending_counts(self):
        service = MaaUploadService(client_stub(Config()), MemoryStateStore())
        for pending, failures, expected in (
            (0, 0, "已完成"), (0, 2, "已完成（2 项失败）"),
            (1, 0, "等待确认（1 项待确认）"),
            (1, 2, "等待确认（1 项待确认，2 项失败）"),
        ):
            with self.subTest(pending=pending, failures=failures):
                service.pending_uploads = {str(index): object() for index in range(pending)}
                service.progress.failures = failures
                service._finish_stage()
                self.assertEqual(service.progress.stage, expected)

    async def test_runtime_settings_persist_load_reset_and_validate(self):
        config = Config(maa_auto_upload_group_ids={101})
        settings = RuntimeSettings()
        reload = AsyncMock()
        settings.register("maa", config, reload_callback=reload)
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "manager.sqlite3")
            await database.initialize()
            with patch("plugins.bot_core.runtime_config.store", database):
                await settings.set("maa.maa_auto_upload_group_ids", "101,102", actor_id=2000)
                await settings.set("maa.maa_auto_upload_interval_seconds", "120", actor_id=2000)
                await settings.set("maa.maa_auto_upload_enabled", "关", actor_id=2000)
                self.assertEqual(config.maa_auto_upload_group_ids, {101, 102})
                self.assertEqual(config.maa_auto_upload_interval_seconds, 120)
                self.assertFalse(config.maa_auto_upload_enabled)
                self.assertEqual(reload.await_count, 3)
                restored = Config()
                restored_settings = RuntimeSettings()
                restored_settings.register("maa", restored)
                await restored_settings.load()
                self.assertEqual(restored.maa_auto_upload_group_ids, {101, 102})
                self.assertFalse(restored.maa_auto_upload_enabled)
                await settings.reset("maa.maa_auto_upload_enabled", actor_id=2000)
                self.assertTrue(config.maa_auto_upload_enabled)
                await settings.set("maa.maa_auto_upload_group_ids", "-", actor_id=2000)
                self.assertEqual(config.maa_auto_upload_group_ids, set())
                await settings.reset("maa.maa_auto_upload_group_ids", actor_id=2000)
                self.assertEqual(config.maa_auto_upload_group_ids, {101})
                for value in ("101,101", "0", "abc", "101,@成员"):
                    with self.subTest(value=value), self.assertRaises(InputError):
                        settings.parse("maa.maa_auto_upload_group_ids", value)
                with self.assertRaises(InputError):
                    settings.parse("maa.maa_auto_upload_interval_seconds", "59")
        self.assertIs(commands.runtime_settings._configs["maa"], commands.plugin_config)

    async def test_web_settings_save_describe_clear_reset_and_deny_nonowners(self):
        config = Config(maa_auto_upload_group_ids={101})
        settings = RuntimeSettings()
        settings.register("maa", config, reload_callback=AsyncMock())
        tokens = web_admin.AccessTokens(link_ttl=30, session_ttl=60)
        access = web_admin.SessionAccess(bot=None, actor_role="owner", group_roles={})
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "manager.sqlite3")
            await database.initialize()
            with (
                patch.object(web_admin, "access_tokens", tokens),
                patch.object(web_admin, "_session_access", AsyncMock(return_value=access)),
                patch.object(web_admin, "runtime_settings", settings),
                patch.object(commands, "plugin_config", config),
                patch.object(web_admin, "store", database),
                patch("plugins.bot_core.runtime_config.store", database),
            ):
                async with TestClient(TestServer(web_admin.create_app()),
                                      cookie_jar=CookieJar(unsafe=True)) as client:
                    origin = str(client.make_url("")).rstrip("/")
                    with patch.object(web_admin.plugin_config, "web_admin_public_url", origin):
                        response = await client.post("/api/session", json={"token": tokens.issue(99, 2000)},
                                                     headers={"Origin": origin})
                        self.assertEqual(response.status, 200)
                        for value, expected in (("101,102", {101, 102}), ("-", set())):
                            response = await client.post("/api/runtime-config", json={
                                "action": "set", "name": "maa.maa_auto_upload_group_ids", "value": value,
                            }, headers={"Origin": origin})
                            self.assertEqual(response.status, 200, await response.text())
                            self.assertFalse((await response.json())["restart_required"])
                            self.assertEqual(config.maa_auto_upload_group_ids, expected)
                            state = await client.get("/api/state")
                            self.assertEqual(state.status, 200)
                            state_data = await state.json()
                            self.assertIn(f"maa.maa_auto_upload_group_ids = {value}",
                                          state_data["runtime_config"])
                            self.assertEqual(state_data["maa_auto_upload_group_ids"], sorted(expected))
                            self.assertTrue(state_data["capabilities"]["runtime_config"])
                        response = await client.post("/api/runtime-config", json={
                            "action": "reset", "name": "maa.maa_auto_upload_group_ids",
                        }, headers={"Origin": origin})
                        self.assertEqual(response.status, 200)
                        self.assertEqual(config.maa_auto_upload_group_ids, {101})
                        denied_access = web_admin.SessionAccess(bot=None, actor_role="super_admin", group_roles={})
                        with patch.object(web_admin, "_session_access", AsyncMock(return_value=denied_access)):
                            response = await client.post("/api/runtime-config", json={
                                "action": "set", "name": "maa.maa_auto_upload_group_ids", "value": "102",
                            }, headers={"Origin": origin})
                            self.assertEqual(response.status, 403)
                            state = await client.get("/api/state")
                            self.assertEqual(state.status, 200)
                            state_data = await state.json()
                            self.assertEqual(state_data["maa_auto_upload_group_ids"], [])
                            self.assertFalse(state_data["capabilities"]["runtime_config"])
                        self.assertEqual(config.maa_auto_upload_group_ids, {101})
                        audit = await database.list_audit_logs(action="web_runtime_config_set", limit=10)
                        self.assertEqual(len(audit), 2)

    async def test_setting_commands_accept_spaced_compact_and_guard_ambiguity(self):
        for text in ("配置 设置 maa.maa_auto_upload_group_ids 101,102",
                     "配置设置 maa.maa_auto_upload_group_ids 101,102"):
            parsed = parse_flat_command(text, chat_group_id=1000,
                                        management_group_id=1000, managed_group_ids={101})
            self.assertEqual(parsed.spec.handler, "runtime_config")
            self.assertEqual(parsed.arguments, "设置 maa.maa_auto_upload_group_ids 101,102")
        self.assertIsNone(parse_flat_command("配置排行榜", chat_group_id=1000,
                                            management_group_id=1000, managed_group_ids={101}))
        owner_help = build_help_text("owner", management_entry=True, topic="配置")
        self.assertIn("maa.maa_auto_upload_group_ids", owner_help)
        self.assertNotIn("maa.maa_auto_upload_group_ids",
                         build_help_text("super_admin", management_entry=True, topic="配置"))

    async def test_upload_command_matching_and_all_entry_points(self):
        for text in ("MAA上传测试", "MAA上传测试 正式", "MAA上传测试正式",
                     "MAA上传测试 资源", "MAA上传测试资源", "MAA上传测试 覆盖", "MAA上传测试覆盖",
                     "MAA上传测试 正式 覆盖", "MAA上传测试正式 覆盖",
                     "MAA上传测试 资源 覆盖", "MAA上传测试资源 覆盖"):
            self.assertEqual(commands._recognized_command(text), text)
        for text in ("MAA上传测试排行榜", "MAA上传测试正式资源", "MAA上传测试123",
                     "MAA上传测试正式覆盖", "MAA上传测试覆盖排行榜", "MAA上传测试强制替换"):
            self.assertIsNone(commands._recognized_command(text))
        bot = SimpleNamespace(self_id="9999")
        with (
            patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
            patch.object(commands.plugin_settings, "is_enabled", return_value=True),
            patch.object(commands.plugin_settings, "group_ids", return_value={123}),
        ):
            for event in (message_event("MAA上传测试正式 覆盖"),
                          message_event("MAA上传测试 资源 覆盖", group_id=1000),
                          message_event("MAA上传测试覆盖", private=True)):
                state = {}
                self.assertTrue(await commands.maa_command_rule(bot, event, state))
                self.assertIn("MAA上传测试", state["maa_command"])
            self.assertFalse(await commands.maa_command_rule(
                bot, message_event("MAA下载", private=True), {}
            ))
        with (
            patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
            patch.object(commands.plugin_settings, "is_enabled", return_value=False),
        ):
            self.assertTrue(await commands.maa_command_rule(
                bot, message_event("MAA上传测试", group_id=1000), {}
            ))
            self.assertFalse(await commands.maa_command_rule(
                bot, message_event("MAA上传测试", group_id=123), {}
            ))
            with patch.object(commands.plugin_settings, "group_ids", return_value=set()):
                self.assertTrue(await commands.maa_command_rule(
                    bot, message_event("MAA上传测试", private=True), {}
                ))

    async def test_upload_controls_match_exactly_in_all_entry_points_and_owner_help(self):
        bot = SimpleNamespace(self_id="9999")
        with (
            patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
            patch.object(commands.plugin_settings, "is_enabled", return_value=False) as enabled,
        ):
            for command in ("MAA暂停上传", "MAA恢复上传"):
                self.assertEqual(commands._recognized_command(command), command)
                for suffix in ("123", " 正式", "排行榜"):
                    self.assertIsNone(commands._recognized_command(command + suffix))
                for event in (message_event(command, private=True), message_event(command, group_id=1000)):
                    self.assertTrue(await commands.maa_command_rule(bot, event, {}))
                self.assertFalse(await commands.maa_command_rule(bot, message_event(command), {}))
                enabled.return_value = True
                self.assertTrue(await commands.maa_command_rule(bot, message_event(command), {}))
                unaddressed = message_event(command)
                unaddressed.original_message.clear()
                unaddressed.message.clear()
                unaddressed.to_me = False
                self.assertFalse(await commands.maa_command_rule(bot, unaddressed, {}))
                enabled.return_value = False
                self.assertEqual(HELP_CATEGORY_BY_WORD[command], "MAA下载")
                self.assertEqual(HELP_PLUGIN_BY_WORD[command], "maa_download")
                for management in (False, True):
                    for role in ("owner", "super_admin", "admin", "member"):
                        help_text = build_help_text(role, management_entry=management,
                                                    topic="MAA下载", enabled_plugins={"maa_download"})
                        self.assertEqual(command in help_text, role == "owner", help_text)
                    self.assertIn(command, build_help_text(
                        "owner", management_entry=management, topic="MAA下载", enabled_plugins={"maa_download"},
                    ))
                self.assertNotIn(command, build_help_text(
                    "owner", management_entry=False, enabled_plugins=set(),
                ))

    async def test_upload_control_commands_require_owner_save_once_and_report_apply_errors(self):
        bot = SimpleNamespace(self_id="9999")
        with (
            patch.object(commands.permissions, "require_role", AsyncMock()) as require,
            patch.object(commands.runtime_settings, "set", AsyncMock()) as save,
            patch.object(commands.maa_commands, "finish", AsyncMock(side_effect=FinishedException)) as finish,
        ):
            for command, value in (("MAA暂停上传", "关"), ("MAA恢复上传", "开")):
                save.reset_mock()
                with self.assertRaises(FinishedException):
                    await commands.handle_maa_command(bot, message_event(command), {"maa_command": command})
                require.assert_awaited_with(bot, user_id=2000, minimum_role="owner", group_id=None)
                save.assert_awaited_once_with("maa.maa_auto_upload_enabled", value, actor_id=2000)
                self.assertIn("已暂停" if value == "关" else "已恢复", finish.await_args.args[0])
            save.reset_mock()
            require.side_effect = PermissionDenied("此命令需要所有者权限。")
            with self.assertRaises(FinishedException):
                await commands.handle_maa_command(
                    bot, message_event("MAA暂停上传", sender_id=456), {"maa_command": "MAA暂停上传"},
                )
            save.assert_not_awaited()
            self.assertIn("所有者权限", finish.await_args.args[0])
            require.side_effect = None
            save.side_effect = ConfigApplyError()
            with self.assertRaises(FinishedException):
                await commands.handle_maa_command(bot, message_event("MAA暂停上传"), {"maa_command": "MAA暂停上传"})
            self.assertEqual(finish.await_args.args[0], str(ConfigApplyError()))

    async def test_pause_cancels_active_upload_preserves_pending_and_resumes_without_reupload(self):
        started, completed = asyncio.Event(), asyncio.Event()
        bot = bot_stub()

        async def uploading(**kwargs):
            started.set()
            await asyncio.Event().wait()

        async def automatic(service):
            await service.sync(bot, channels=("stable",))
            completed.set()
            await asyncio.Event().wait()

        bot.upload_group_file.side_effect = uploading
        with tempfile.TemporaryDirectory() as directory:
            config = Config(maa_auto_upload_group_ids={101},
                            maa_auto_upload_database_path=Path(directory) / "uploads.sqlite3")
            client = client_stub(config)
            with (
                patch.multiple(commands, plugin_config=config, release_client=client, http_client=None,
                               upload_state=None, upload_task=None, upload_service=None),
                patch.object(commands.plugin_settings, "group_ids", return_value={101}),
                patch.object(commands, "auto_upload_loop", side_effect=automatic),
            ):
                try:
                    await commands.sync_maa_download()
                    await asyncio.wait_for(started.wait(), 1)
                    service = commands.upload_service
                    task = commands.upload_task
                    service.notifications.append("queued result")
                    config.maa_auto_upload_enabled = False
                    await commands.reload_maa_download()
                    self.assertTrue(task.cancelled())
                    self.assertIsNone(commands.upload_task)
                    self.assertIs(commands.upload_service, service)
                    self.assertEqual(config.maa_auto_upload_group_ids, {101})
                    self.assertEqual(service.notifications, ["queued result"])
                    pending = service.pending_uploads["101:stable"]
                    self.assertIn(pending.key, await service.pending_state.list())
                    self.assertIn("自动任务：已暂停", commands._format_upload_status())
                    bot.get_group_files.side_effect = None
                    bot.get_group_files.return_value = SimpleNamespace(files=[file_stub(
                        file_name=pending.file_name, file_size=pending.file_size, file_id="confirmed",
                    )])
                    config.maa_auto_upload_enabled = True
                    await commands.reload_maa_download()
                    await asyncio.wait_for(completed.wait(), 1)
                    self.assertFalse(service.pending_uploads)
                    self.assertEqual(await service.state.get(pending.key), pending.upload_id)
                    bot.upload_group_file.assert_awaited_once()
                    config.maa_auto_upload_enabled = False
                    await commands.reload_maa_download()
                    await commands.stop_maa_download()
                    commands.release_client = client
                    await commands.sync_maa_download()
                    self.assertIsNone(commands.upload_task)
                    with (
                        patch.object(commands.upload_service, "sync", AsyncMock(return_value=[])) as manual,
                        patch.object(commands.permissions, "require_role", AsyncMock()),
                        patch.object(commands.maa_commands, "send", AsyncMock()),
                    ):
                        await commands.test_maa_upload(bot, message_event("MAA上传测试"), "正式")
                    manual.assert_awaited_once_with(bot, channels=("stable",), force=True, overwrite=False)
                    self.assertIsNone(commands.upload_task)
                finally:
                    await commands.stop_maa_download()

    async def test_upload_test_requires_owner_selects_channels_and_reports_results(self):
        bot = SimpleNamespace(self_id="9999")
        service = SimpleNamespace(target_group_ids=lambda: {101}, lock=asyncio.Lock(),
                                  describe_status=lambda: "阶段：下载文件｜文件：test.zip",
                                  sync=AsyncMock(return_value=["群 101｜正式版：上传成功"]))
        with (
            patch.object(commands, "upload_service", service),
            patch.object(commands.permissions, "require_role", AsyncMock()) as require,
            patch.object(commands.maa_commands, "send", AsyncMock()) as send,
        ):
            for argument, channels in (("正式", ("stable",)), ("公测", ("beta",)),
                                       ("资源", ("resource",)), ("全部", ("stable", "beta", "resource")),
                                       ("", ("stable", "beta", "resource"))):
                for overwrite in (False, True):
                    arguments = f"{argument} 覆盖" if overwrite else argument
                    await commands.test_maa_upload(bot, message_event("MAA上传测试"), arguments)
                    service.sync.assert_awaited_with(bot, channels=channels, force=True, overwrite=overwrite)
            require.assert_awaited_with(bot, user_id=2000, minimum_role="owner", group_id=None)
            self.assertEqual(send.await_count, 10)
            service.sync.reset_mock()
            for argument in ("内测", "正式覆盖", "覆盖 正式", "覆盖 覆盖", "正式 公测 覆盖", "强制替换"):
                with self.subTest(argument=argument), self.assertRaises(ValueError):
                    await commands.test_maa_upload(bot, message_event("MAA上传测试"), argument)
            service.sync.assert_not_awaited()
            async with service.lock:
                await commands.test_maa_upload(
                    bot, message_event("MAA上传测试"), "正式"
                )
            async with commands.service_lock:
                await commands.test_maa_upload(
                    bot, message_event("MAA上传测试"), "正式"
                )
            service.sync.assert_not_awaited()
        with (
            patch.object(commands, "upload_service", service),
            patch.object(commands.permissions, "require_role",
                         AsyncMock(side_effect=PermissionDenied("此命令需要所有者权限。"))),
            self.assertRaises(PermissionDenied),
        ):
            await commands.test_maa_upload(bot, message_event("MAA上传测试", sender_id=456), "正式 覆盖")
        service.sync.assert_not_awaited()
        with (
            patch.object(commands, "upload_service", None),
            patch.object(commands.permissions, "require_role", AsyncMock()),
        ):
            await commands.test_maa_upload(
                bot, message_event("MAA上传测试", private=True), "正式"
            )

    async def test_manual_upload_reply_merges_groups_and_shows_file_name_once(self):
        groups = set(range(101, 116))
        client = client_stub(Config(maa_auto_upload_group_ids=groups))
        bot = bot_stub()
        bot.upload_group_file.side_effect = ["source-id"] + [NetworkError("response lost")] * 4 + ["file-id"] * 10
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands, "upload_service", service),
            patch.object(commands.plugin_settings, "group_ids", return_value=groups),
            patch.object(commands.permissions, "require_role", AsyncMock()),
            patch.object(commands.maa_commands, "send", AsyncMock()),
        ):
            text = await commands.test_maa_upload(bot, message_event("MAA上传测试资源"), "资源")
        file_name = client.fetch_resource_update.return_value.asset.name
        self.assertEqual(text.count(file_name), 1)
        self.assertEqual(len(service.progress.results), 15)
        self.assertEqual(len(service.pending_uploads), 4)


    async def test_manual_sync_downloads_again_reuses_existing_files_and_does_not_overlap(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        bot = bot_stub()
        service = MaaUploadService(client, MemoryStateStore())
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            await service.sync(bot, channels=("stable",))
            asset = client.download_asset.await_args.args[0]
            existing = file_stub(file_name=asset.name, file_size=asset.size)
            original_files = bot.get_group_files.side_effect

            async def files(**kwargs):
                listing = await original_files(**kwargs)
                if kwargs.get("parent_folder_id"):
                    listing.files = [existing]
                return listing

            bot.get_group_files.side_effect = files
            await service.sync(bot, channels=("stable",), force=True)
            self.assertEqual(client.download_asset.await_count, 2)
            bot.upload_group_file.assert_awaited_once()
            bot.delete_group_file.assert_not_awaited()
            async with service.lock:
                await service.sync(bot, force=True)
            self.assertEqual(client.download_asset.await_count, 2)

    async def test_overwrite_deletes_same_names_before_upload_and_remaining_files_after_success(self):
        for channel in ("stable", "beta", "resource"):
            with self.subTest(channel=channel):
                client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
                asset = (client.fetch_resource_update.return_value.asset if channel == "resource"
                         else (await client.fetch_release(channel)).assets[0])
                bot = bot_stub()
                state = MemoryStateStore()
                service = MaaUploadService(client, state)
                operations = []
                file_size = len(client.download_asset.return_value)
                listings = {}
                for group_id in (101, 102):
                    await service.state.set(f"{group_id}:{channel}", asset.upload_id)
                    listings[group_id] = [
                        file_stub(file_name=asset.name, file_size=file_size, file_id="same-size"),
                        file_stub(file_name=asset.name, file_size=1, file_id="wrong-size"),
                        file_stub(file_name="other.zip", file_size=asset.size, file_id="other"),
                    ]
                original_files = bot.get_group_files.side_effect

                async def files(**kwargs):
                    listing = await original_files(**kwargs)
                    if kwargs.get("parent_folder_id"):
                        listing.files = list(listings[kwargs["group_id"]])
                    return listing

                async def delete(*, group_id, file_id):
                    client.download_asset.assert_awaited_once()
                    recorded = await service.state.get(f"{group_id}:{channel}")
                    self.assertEqual(recorded, asset.upload_id if file_id == "other" else None)
                    operations.append(("delete", group_id, file_id))
                    listings[group_id] = [file for file in listings[group_id] if file.file_id != file_id]

                async def upload(**kwargs):
                    group_id = kwargs["group_id"]
                    self.assertFalse(any(file.file_name == asset.name for file in listings[group_id]))
                    operations.append(("upload", group_id))
                    listings[group_id].append(file_stub(
                        file_name=asset.name, file_size=file_size, file_id=f"new-{group_id}", uploaded_time=20,
                    ))
                    return f"new-{group_id}"

                bot.get_group_files.side_effect = files
                bot.delete_group_file.side_effect = delete
                bot.upload_group_file.side_effect = upload
                with patch.object(commands.plugin_settings, "group_ids", return_value={101, 102}):
                    await service.sync(bot, channels=(channel,), force=True, overwrite=True)
                self.assertEqual(operations, [
                    ("delete", 101, "same-size"), ("delete", 101, "wrong-size"), ("upload", 101),
                    ("delete", 101, "other"),
                    ("delete", 102, "same-size"), ("delete", 102, "wrong-size"), ("upload", 102),
                    ("delete", 102, "other"),
                ])
                self.assertIn("raw", bot.upload_group_file.await_args_list[0].kwargs)
                self.assertIn("url", bot.upload_group_file.await_args_list[1].kwargs)
                bot.get_group_file_download_url.assert_awaited_once_with(group_id=101, file_id="new-101")
                for group_id in (101, 102):
                    self.assertEqual(await service.state.get(f"{group_id}:{channel}"), asset.upload_id)
                    self.assertEqual([file.file_id for file in listings[group_id]], [f"new-{group_id}"])

    async def test_overwrite_failures_preserve_files_until_download_and_allow_retry(self):
        for failure in ("download", "delete", "upload"):
            with self.subTest(failure=failure):
                client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
                asset = (await client.fetch_release("stable")).assets[0]
                bot = bot_stub()
                state = MemoryStateStore()
                service = MaaUploadService(client, state)
                remaining = {101, 102}
                original_files = bot.get_group_files.side_effect
                for group_id in remaining:
                    await service.state.set(f"{group_id}:stable", asset.upload_id)

                async def files(**kwargs):
                    listing = await original_files(**kwargs)
                    if kwargs.get("parent_folder_id") and kwargs["group_id"] in remaining:
                        listing.files = [file_stub(
                            file_name=asset.name, file_size=asset.size, file_id="old-file",
                        )]
                    return listing

                async def delete(*, group_id, file_id):
                    if failure == "delete" and group_id == 101:
                        raise RuntimeError("delete rejected")
                    remaining.remove(group_id)

                async def upload(**kwargs):
                    if failure == "upload" and kwargs["group_id"] == 101:
                        raise RuntimeError("upload rejected")
                    return "new-file"

                bot.get_group_files.side_effect = files
                bot.delete_group_file.side_effect = delete
                bot.upload_group_file.side_effect = upload
                if failure == "download":
                    client.download_asset.side_effect = RuntimeError("download failed")
                with patch.object(commands.plugin_settings, "group_ids", return_value={101, 102}):
                    await service.sync(bot, channels=("stable",), force=True, overwrite=True)
                    self.assertEqual(service.progress.failures, 1)
                    self.assertFalse(service.pending_uploads)
                    if failure == "download":
                        bot.delete_group_file.assert_not_awaited()
                        bot.upload_group_file.assert_not_awaited()
                        self.assertEqual(remaining, {101, 102})
                        self.assertEqual(await service.state.get("101:stable"), asset.upload_id)
                        continue
                    self.assertIsNone(await service.state.get("101:stable"))
                    self.assertEqual(await service.state.get("102:stable"), asset.upload_id)
                    self.assertEqual(remaining, {101} if failure == "delete" else set())
                    bot.upload_group_file.side_effect = None
                    bot.upload_group_file.reset_mock()
                    await service.sync(bot, channels=("stable",))
                    self.assertEqual(await service.state.get("101:stable"), asset.upload_id)
                    self.assertEqual(bot.upload_group_file.await_count, int(failure == "upload"))

    async def test_overwrite_network_error_waits_for_confirmation_without_deleting_again(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        asset = (await client.fetch_release("stable")).assets[0]
        old_file = file_stub(file_name=asset.name, file_size=asset.size, file_id="old-file")
        current_files = [old_file]
        bot = bot_stub()
        original_files = bot.get_group_files.side_effect

        async def files(**kwargs):
            listing = await original_files(**kwargs)
            if kwargs.get("parent_folder_id"):
                listing.files = list(current_files)
            return listing

        bot.get_group_files.side_effect = files
        bot.delete_group_file.side_effect = lambda **kwargs: current_files.clear()
        bot.upload_group_file.side_effect = NetworkError("response lost")
        state = MemoryStateStore()
        service = MaaUploadService(client, state)
        await service.state.set("101:stable", asset.upload_id)
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            await service.sync(bot, channels=("stable",), force=True, overwrite=True)
            self.assertIsNone(await service.state.get("101:stable"))
            await service.sync(bot, channels=("stable",), force=True, overwrite=True)
            bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old-file")
            bot.upload_group_file.assert_awaited_once()
            client.download_asset.assert_awaited_once()
            current_files.append(file_stub(file_name=asset.name, file_size=asset.size, file_id="new-file"))
            restarted = MaaUploadService(client, state)
            await restarted.reconcile(bot)
            self.assertEqual(await restarted.state.get("101:stable"), asset.upload_id)
            self.assertFalse(restarted.pending_uploads)

    async def test_manual_help_permissions_category_and_availability(self):
        for management, private in ((False, False), (True, False), (False, True)):
            owner = build_help_text("owner", management_entry=management, private_chat=private,
                                    topic="MAA上传测试", enabled_plugins={"maa_download"})
            self.assertIn("MAA上传测试", owner)
            category = build_help_text("owner", management_entry=management, private_chat=private,
                                       enabled_plugins={"maa_download"})
            self.assertIn("MAA下载", category)
        for role in ("member", "admin", "group_owner", "super_admin", "guest"):
            self.assertNotIn("MAA上传测试", build_help_text(
                role, management_entry=False, topic="MAA下载", enabled_plugins={"maa_download"}
            ))
        self.assertNotIn("MAA上传测试", build_help_text(
            "owner", management_entry=False, topic="MAA下载", enabled_plugins=set()
        ))


class MaaUploadStatusTests(unittest.IsolatedAsyncioTestCase):
    async def query_status(self, bot, event):
        with (
            patch.object(commands.maa_commands, "finish", AsyncMock(side_effect=FinishedException)) as finish,
            patch.object(commands, "render_text_panel", wraps=commands.render_text_panel) as render,
        ):
            with self.assertRaises(FinishedException):
                await commands.handle_maa_command(bot, event, {"maa_command": "MAA上传状态"})
            message = finish.await_args.args[0]
            if isinstance(message, str):
                render.assert_not_awaited()
                return message
            self.assertTrue(message["image"])
            render.assert_awaited_once()
            return render.call_args.args[0]

    async def test_status_command_exact_match_entry_points_help_and_permission(self):
        self.assertEqual(commands._recognized_command("MAA上传状态"), "MAA上传状态")
        for text in ("MAA上传状态123", "MAA上传状态 正式", "MAA上传状态排行榜"):
            self.assertIsNone(commands._recognized_command(text))
        bot = SimpleNamespace(self_id="9999")
        with (
            patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
            patch.object(commands.plugin_settings, "is_enabled", return_value=False),
        ):
            for event in (message_event("MAA上传状态", private=True),
                          message_event("MAA上传状态", group_id=1000)):
                self.assertTrue(await commands.maa_command_rule(bot, event, {}))
            self.assertFalse(await commands.maa_command_rule(bot, message_event("MAA上传状态"), {}))
            with patch.object(commands.plugin_settings, "is_enabled", return_value=True):
                self.assertTrue(await commands.maa_command_rule(bot, message_event("MAA上传状态"), {}))
                unaddressed = message_event("MAA上传状态")
                unaddressed.original_message.clear()
                unaddressed.message.clear()
                unaddressed.to_me = False
                self.assertFalse(await commands.maa_command_rule(bot, unaddressed, {}))
        with patch.object(commands.permissions, "require_role", AsyncMock(side_effect=PermissionDenied("此命令需要所有者权限。"))):
            await self.query_status(bot, message_event("MAA上传状态", sender_id=456))
        for management, private in ((False, False), (True, False), (False, True)):
            help_text = build_help_text("owner", management_entry=management, private_chat=private,
                                        topic="MAA上传状态", enabled_plugins={"maa_download"})
            self.assertIn("MAA上传状态", help_text)
            self.assertIn("MAA下载", build_help_text("owner", management_entry=management,
                                                    private_chat=private, enabled_plugins={"maa_download"}))
            for role in ("member", "admin", "group_owner", "super_admin"):
                self.assertNotIn("MAA上传状态", build_help_text(
                    role, management_entry=management, private_chat=private,
                    topic="MAA下载", enabled_plugins={"maa_download"}
                ))
        self.assertNotIn("MAA上传状态", build_help_text(
            "owner", management_entry=False, topic="MAA下载", enabled_plugins=set()
        ))

    async def test_status_query_and_busy_response_show_live_download_and_upload(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
        bot = bot_stub()
        download_started, release_download = asyncio.Event(), asyncio.Event()
        upload_started, release_upload = asyncio.Event(), asyncio.Event()
        content = client.download_asset.return_value

        async def download(asset, *, progress):
            progress("下载文件", "mirror.example", 1024 * 1024, 2 * 1024 * 1024)
            download_started.set()
            await release_download.wait()
            progress("校验 ZIP", "mirror.example", len(content), len(content))
            return content

        async def upload(**kwargs):
            upload_started.set()
            await release_upload.wait()
            return "file-id"

        client.download_asset.side_effect = download
        bot.upload_group_file.side_effect = upload
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands, "upload_service", service),
            patch.object(commands, "plugin_config", client.config),
            patch.object(commands.plugin_settings, "group_ids", return_value={101}),
            patch.object(commands, "get_bots", return_value={}),
        ):
            task = asyncio.create_task(service.sync(bot, channels=("stable",), force=True))
            try:
                await asyncio.wait_for(download_started.wait(), 1)
                # Status must not acquire the lock held by a manual upload.
                async with commands.service_lock:
                    status = await asyncio.wait_for(self.query_status(
                        bot, message_event("MAA上传状态", private=True)
                    ), 1)
                    busy = await commands.test_maa_upload(bot, message_event("MAA上传测试"), "正式")
                for text in (status, busy):
                    self.assertIn("1.00 / 2.00 MiB（50.0%）", text)
                    self.assertIn("MAA-v1.0.0-win-x64.zip", text)
                busy = await service.sync(bot, force=True)
                self.assertIn("mirror.example", busy[0])
                release_download.set()
                await asyncio.wait_for(upload_started.wait(), 1)
                status = await self.query_status(bot, message_event("MAA上传状态"))
                release_upload.set()
                await asyncio.wait_for(task, 1)
                status = await self.query_status(bot, message_event("MAA上传状态"))
                await service.sync(bot, channels=("stable",))
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass




    async def test_cancellation_clears_running_state_and_previous_error(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        bot = bot_stub()
        service = MaaUploadService(client, MemoryStateStore())
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            bot.upload_group_file.side_effect = RuntimeError("platform rejected")
            await service.sync(bot, channels=("stable",))
            status = service.describe_status()
            self.assertIn("RuntimeError", status)
            started = asyncio.Event()

            async def fetch(*args, **kwargs):
                started.set()
                await asyncio.Event().wait()

            client.fetch_release.side_effect = fetch
            task = asyncio.create_task(service.sync(bot, channels=("stable",)))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            status = service.describe_status()
            self.assertNotIn("platform rejected", status)
            self.assertFalse(service.lock.locked())
            self.assertIsNotNone(service.progress.finished)
            await service.reconcile(bot)



class MaaUploadConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_network_error_in_follower_is_pending_then_status_confirms_without_reupload(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
        bot = bot_stub()
        bot.upload_group_file.side_effect = ["source-id", NetworkError("request timed out")]
        state = MemoryStateStore()
        service = MaaUploadService(client, state)
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101, 102}),
            patch.object(commands, "upload_service", service),
            patch.object(commands, "plugin_config", client.config),
        ):
            results = await service.sync(bot, channels=("resource",), force=True)
            self.assertEqual(len(results), 2)
            self.assertEqual(service.progress.failures, 0)
            self.assertFalse(service.progress.last_error)
            self.assertIsNotNone(await state.get("maa_download", "101:resource"))
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_count, 2)
            self.assertEqual(client.download_asset.await_count, 1)
            original_files = bot.get_group_files.side_effect
            file_name = next(iter(service.pending_uploads.values())).file_name
            file_size = len(client.download_asset.return_value)

            async def visible_files(**kwargs):
                files = await original_files(**kwargs)
                if kwargs.get("parent_folder_id"):
                    files.files = [file_stub(file_name=file_name, file_size=file_size)]
                return files

            bot.get_group_files.side_effect = visible_files
            with (
                patch.object(commands.maa_commands, "finish", AsyncMock(side_effect=FinishedException)) as finish,
            ):
                with self.assertRaises(FinishedException):
                    await commands.handle_maa_command(bot, message_event("MAA上传状态"), {"maa_command": "MAA上传状态"})
                self.assertTrue(finish.await_args.args[0]["image"])
            upload_id = client.fetch_resource_update.return_value.asset.upload_id
            self.assertEqual(await state.get("maa_download", "101:resource"), upload_id)
            self.assertEqual(await state.get("maa_download", "102:resource"), upload_id)
            self.assertEqual(await state.list("maa_download_pending"), {})
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_count, 2)
            self.assertEqual(client.download_asset.await_count, 1)

    async def test_missing_or_wrong_size_stays_pending_and_read_failure_does_not_confirm(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        bot = bot_stub()
        bot.upload_group_file.side_effect = NetworkError("response lost")
        state = MemoryStateStore()
        service = MaaUploadService(client, state)
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            await service.sync(bot, channels=("stable",))
            pending = service.pending_uploads["101:stable"]
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[
                file_stub(file_name=pending.file_name, file_size=pending.file_size - 1)
            ])
            await service.reconcile(bot)
            self.assertIn("101:stable", service.pending_uploads)
            pending.attempted_at -= UPLOAD_CONFIRMATION_SECONDS + 1
            await service.pending_state.set(pending.key, {
                "group_id": pending.group_id, "channel": pending.channel,
                "file_name": pending.file_name, "file_size": pending.file_size,
                "folder_id": pending.folder_id, "attempted_at": pending.attempted_at,
            })
            bot.get_group_files.side_effect = NetworkError("listing unavailable")
            await service.reconcile(bot)
            self.assertIn("101:stable", service.pending_uploads)
            self.assertEqual(service.progress.failures, 0)
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[])
            await service.reconcile(bot)
            self.assertEqual(service.pending_uploads, {})
            self.assertEqual(service.progress.failures, 1)
            await service.reconcile(bot)
            self.assertEqual(service.progress.failures, 1)
            self.assertIsNone(await state.get("maa_download", "101:stable"))
            self.assertEqual(await state.list("maa_download_pending"), {})

    async def test_recreated_service_confirms_persisted_pending_upload(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        bot = bot_stub()
        bot.upload_group_file.side_effect = NetworkError("response lost")
        state = MemoryStateStore()
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            service = MaaUploadService(client, state)
            await service.sync(bot, channels=("stable",))
            pending = service.pending_uploads["101:stable"]
            restarted = MaaUploadService(client, state)
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[
                file_stub(file_name=pending.file_name, file_size=pending.file_size)
            ])
            await restarted.reconcile(bot)
            self.assertEqual(await state.get("maa_download", pending.key), pending.file_name)
            self.assertFalse(restarted.pending_uploads)
            bot.upload_group_file.assert_awaited_once()

    async def test_explicit_authentication_error_is_failure_and_clears_pending(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        bot = bot_stub()
        bot.upload_group_file.side_effect = InvalidAccessToken("invalid token")
        state = MemoryStateStore()
        service = MaaUploadService(client, state)
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            await service.sync(bot, channels=("stable",))
        self.assertEqual(service.progress.failures, 1)
        self.assertEqual(await state.list("maa_download_pending"), {})
        self.assertFalse(service.pending_uploads)

    async def test_background_loop_reconciles_between_scheduled_syncs(self):
        bot = SimpleNamespace()
        service = SimpleNamespace(sync=AsyncMock(), reconcile=AsyncMock(),
                                  client=SimpleNamespace(config=Config()), notifications=[])
        sleeps = 0

        async def tick(seconds):
            nonlocal sleeps
            sleeps += 1
            self.assertEqual(seconds, 30)
            if sleeps == 2:
                raise asyncio.CancelledError()

        with (
            patch.object(commands, "Bot", SimpleNamespace),
            patch.object(commands, "get_bots", return_value={"bot": bot}),
            patch.object(commands.asyncio, "sleep", side_effect=tick),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await commands.auto_upload_loop(service)
        service.sync.assert_awaited_once_with(bot)
        service.reconcile.assert_awaited_once_with(bot)


if __name__ == "__main__":
    unittest.main()
