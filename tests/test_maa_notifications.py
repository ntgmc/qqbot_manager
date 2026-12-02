from __future__ import annotations

import asyncio
from dataclasses import asdict
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky.exception import NetworkError
from nonebot.exception import FinishedException

nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from framework.storage import MemoryStateStore
from plugins.maa_download import commands
from plugins.maa_download.client import MirrorCatalog, MirrorSource, MirrorStatus, ResourceUpdate
from plugins.maa_download.config import Config
from plugins.maa_download.service import MaaUploadService, group_upload_results
from plugins.bot_core.interaction import HELP_CATEGORY_BY_WORD, InputError, build_help_text
from plugins.bot_core.runtime_config import RuntimeSettings
from tests.test_maa_runtime import message_event
from tests.test_maa_upload import SHA, bot_stub, client_stub, file_stub


class MaaNotificationTests(unittest.IsolatedAsyncioTestCase):
    def test_grouped_results_count_unique_groups_for_each_outcome(self):
        self.assertEqual(group_upload_results([
            "群 101｜上传成功", "群 102｜上传成功", "群 101｜上传成功",
            "群 103｜上传失败", "资源包：同步失败",
        ]), [
            "群 101、102（共 2 个群）｜上传成功",
            "群 103｜上传失败", "资源包：同步失败",
        ])
        self.assertEqual(group_upload_results([]), [])

    async def test_runtime_notification_toggle_set_load_reset(self):
        config = Config()
        settings = RuntimeSettings()
        reload = AsyncMock()
        settings.register("maa", config, reload_callback=reload)
        store = SimpleNamespace(
            set_runtime_setting=AsyncMock(), delete_runtime_setting=AsyncMock(),
            list_runtime_settings=AsyncMock(return_value=[{
                "module": "maa", "key": "maa_auto_upload_notify_management", "value": "开",
            }]),
        )
        with patch("plugins.bot_core.runtime_config.store", store):
            await settings.set("maa.maa_auto_upload_notify_management", "开", actor_id=2000)
            self.assertTrue(config.maa_auto_upload_notify_management)
            await settings.reset("maa.maa_auto_upload_notify_management", actor_id=2000)
            self.assertFalse(config.maa_auto_upload_notify_management)
            await settings.load()
            self.assertTrue(config.maa_auto_upload_notify_management)
            self.assertEqual(reload.await_count, 2)
        with self.assertRaises(InputError):
            settings.parse("maa.maa_auto_upload_notify_management", "maybe")
        self.assertIn("maa.maa_auto_upload_notify_management", build_help_text(
            "owner", management_entry=True, topic="配置"
        ))
        self.assertNotIn("maa.maa_auto_upload_notify_management", build_help_text(
            "super_admin", management_entry=True, topic="配置"
        ))

    async def test_auto_success_notifies_management_group_once_without_mentions(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101, 102},
                                    maa_auto_upload_notify_management=True))
        bot = bot_stub()
        bot.send_group_message = AsyncMock()
        service = MaaUploadService(client, MemoryStateStore())
        with patch.object(commands.plugin_settings, "group_ids", return_value={101, 102}):
            await service.sync(bot, channels=("stable", "resource"))
            await commands.notify_auto_upload(bot, service)
            bot.send_group_message.assert_awaited_once()
            kwargs = bot.send_group_message.await_args.kwargs
            self.assertEqual(kwargs["group_id"], 1000)
            self.assertEqual(len(kwargs["message"]), 1)
            self.assertEqual(kwargs["message"][0].type, "text")
            text = kwargs["message"][0].data["text"]
            self.assertNotIn(SHA, text)
            self.assertEqual(text.count("（共 2 个群）"), 2)
            self.assertNotIn("复用群文件链接", text)
            self.assertFalse(service.notifications)
            await service.sync(bot, channels=("stable", "resource"))
            await commands.notify_auto_upload(bot, service)
            bot.send_group_message.assert_awaited_once()

    async def test_success_notices_merge_upload_methods_and_preserve_cleanup_outcomes(self):
        groups = set(range(101, 109))
        client = client_stub(Config(maa_auto_upload_group_ids=groups,
                                    maa_auto_upload_notify_management=True))
        service = MaaUploadService(client, MemoryStateStore())
        name = "资源包_[卫戍协议_规程]#1108_b2cc8357.zip"
        for group_id, outcome in zip(range(101, 105), (
            "上传成功", "上传成功（已核对）", "上传成功（共享路径）", "上传成功（复用群文件链接）",
        )):
            service._record_notification(group_id, "resource", name, outcome + "；清理旧版：删除 1 个")
        service._record_notification(105, "resource", name, "上传成功；清理旧版：删除 2 个")
        service._record_notification(
            106, "resource", name, "上传成功；清理旧版：删除 1 个，失败 1 个，可稍后手动重试",
        )
        service._record_notification(107, "resource", name, "结果待确认")
        service._record_notification(108, "resource", name, "上传失败")
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value=groups),
            patch.object(commands, "send_admin_alert", AsyncMock()) as notify,
        ):
            await commands.notify_auto_upload(SimpleNamespace(), service)
        self.assertEqual(notify.await_args.args[1], "\n".join([
            "MAA 定时上传结果：",
            "群 101、102、103、104（共 4 个群）｜资源包 [卫戍协议_规程]#1108_b2cc8357：上传成功；清理旧版：删除 1 个",
            "群 105｜资源包 [卫戍协议_规程]#1108_b2cc8357：上传成功；清理旧版：删除 2 个",
            "群 106｜资源包 [卫戍协议_规程]#1108_b2cc8357：上传成功；清理旧版：删除 1 个，失败 1 个，可稍后手动重试",
            "群 107｜资源包 [卫戍协议_规程]#1108_b2cc8357：结果待确认",
            "群 108｜资源包 [卫戍协议_规程]#1108_b2cc8357：上传失败",
        ]))
        self.assertFalse(service.notifications)

    async def test_existing_file_notice_merges_every_group_without_truncation(self):
        groups = set(range(101, 114))
        client = client_stub(Config(maa_auto_upload_group_ids=groups,
                                    maa_auto_upload_notify_management=True))
        release = await client.fetch_release("beta")
        asset = client.select_asset(release, "win-x64")
        bot = bot_stub()
        original_files = bot.get_group_files.side_effect

        async def files(**kwargs):
            listing = await original_files(**kwargs)
            if kwargs.get("parent_folder_id"):
                listing.files = [file_stub(
                    file_name=asset.name, file_size=len(client.download_asset.return_value),
                    file_id="existing-id",
                )]
            return listing

        bot.get_group_files.side_effect = files
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value=groups),
            patch.object(commands, "send_admin_alert", AsyncMock()) as notify,
        ):
            await service.sync(bot, channels=("beta",))
            self.assertEqual(len(service.notifications), 13)
            await commands.notify_auto_upload(bot, service)
        notify.assert_awaited_once()
        self.assertIn("（共 13 个群）", notify.await_args.args[1])
        for group_id in groups:
            self.assertIn(str(group_id), notify.await_args.args[1])
        bot.upload_group_file.assert_not_awaited()
        self.assertFalse(service.notifications)

    async def test_pending_and_confirmed_followup_notices_both_merge_groups(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101, 102, 103},
                                    maa_auto_upload_notify_management=True))
        bot = bot_stub()
        bot.upload_group_file.side_effect = ["source-id", NetworkError("timeout"), NetworkError("timeout")]
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101, 102, 103}),
            patch.object(commands, "send_admin_alert", AsyncMock()) as notify,
        ):
            await service.sync(bot, channels=("resource",))
            await commands.notify_auto_upload(bot, service)
            pending = service.pending_uploads["102:resource"]
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[file_stub(
                file_name=pending.file_name, file_size=pending.file_size,
            )])
            await service.reconcile(bot)
            await commands.notify_auto_upload(bot, service)
            self.assertEqual(notify.await_count, 2)
            self.assertFalse(service.pending_uploads)
            self.assertFalse(service.notifications)
            self.assertEqual(bot.upload_group_file.await_count, 3)

    async def test_grouped_notice_retry_preserves_versions_outcomes_and_newly_queued_results(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101, 102, 103},
                                    maa_auto_upload_notify_management=True))
        service = MaaUploadService(client, MemoryStateStore())
        results = [
            "群 101｜公测版 v6.20.0-beta.1：文件已存在",
            "群 102｜公测版 v6.20.0-beta.1：文件已存在",
            "群 101｜公测版 v6.20.0-beta.2：文件已存在",
            "群 102｜公测版 v6.20.0-beta.2：文件已存在",
            "群 103｜公测版 v6.20.0-beta.1：上传失败",
            "资源包：同步失败，请查看上传状态",
        ]
        service.notifications.extend(results)
        later = "群 103｜公测版 v6.20.0-beta.1：上传成功（已核对）"

        async def send(*args, **kwargs):
            self.assertEqual(service.notifications, results)
            service.notifications.append(later)

        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101, 102, 103}),
            patch.object(commands, "send_admin_alert", AsyncMock(side_effect=NetworkError("timeout"))) as notify,
        ):
            await commands.notify_auto_upload(SimpleNamespace(), service)
            retry_payload = notify.await_args.args[1]
            self.assertIn("v6.20.0-beta.1", retry_payload)
            self.assertIn("v6.20.0-beta.2", retry_payload)
            self.assertEqual(service.notifications, results)
            notify.side_effect = send
            await commands.notify_auto_upload(SimpleNamespace(), service)
            self.assertEqual(notify.await_args.args[1], retry_payload)
            self.assertEqual(service.notifications, [later])
            notify.side_effect = None
            await commands.notify_auto_upload(SimpleNamespace(), service)
            self.assertIn(later, notify.await_args.args[1])
            self.assertFalse(service.notifications)

    async def test_disabled_and_manual_uploads_do_not_send_management_notifications(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}))
        bot = bot_stub()
        bot.send_group_message = AsyncMock()
        service = MaaUploadService(client, MemoryStateStore())
        with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
            await service.sync(bot, channels=("stable",))
            await commands.notify_auto_upload(bot, service)
            self.assertFalse(service.notifications)
            client.config.maa_auto_upload_notify_management = True
            await service.sync(bot, channels=("resource",), force=True)
            await commands.notify_auto_upload(bot, service)
            bot.send_group_message.assert_not_awaited()

    async def test_pending_auto_upload_sends_followup_after_confirmation_but_manual_does_not(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101},
                                    maa_auto_upload_notify_management=True))
        bot = bot_stub()
        bot.upload_group_file.side_effect = NetworkError("timeout")
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101}),
            patch.object(commands, "send_admin_alert", AsyncMock()) as notify,
        ):
            await service.sync(bot, channels=("resource",))
            await commands.notify_auto_upload(bot, service)
            pending = service.pending_uploads["101:resource"]
            self.assertTrue(asdict(pending)["automatic"])
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[
                file_stub(file_name=pending.file_name, file_size=pending.file_size)
            ])
            await service.reconcile(bot)
            await commands.notify_auto_upload(bot, service)
            self.assertEqual(notify.await_count, 2)
            await service.reconcile(bot)
            await commands.notify_auto_upload(bot, service)
            self.assertEqual(notify.await_count, 2)
            # A later manual test and its confirmation stay in the original conversation.
            fresh_bot = bot_stub()
            fresh_bot.upload_group_file.side_effect = NetworkError("timeout")
            manual = MaaUploadService(client, MemoryStateStore())
            await manual.sync(fresh_bot, channels=("resource",), force=True)
            pending = manual.pending_uploads["101:resource"]
            self.assertFalse(pending.automatic)
            fresh_bot.get_group_files.side_effect = None
            fresh_bot.get_group_files.return_value = SimpleNamespace(files=[
                file_stub(file_name=pending.file_name, file_size=pending.file_size)
            ])
            await manual.reconcile(fresh_bot)
            await commands.notify_auto_upload(fresh_bot, manual)
            self.assertEqual(notify.await_count, 2)

    async def test_failures_are_reported_and_notification_failure_does_not_change_upload_results(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101},
                                    maa_auto_upload_notify_management=True))
        bot = bot_stub()
        bot.upload_group_file.side_effect = RuntimeError("rejected")
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101}),
            patch.object(commands, "send_admin_alert", AsyncMock(side_effect=NetworkError("timeout"))) as notify,
        ):
            await service.sync(bot, channels=("stable",))
            status = service.describe_status()
            await commands.notify_auto_upload(bot, service)
            self.assertEqual(service.describe_status(), status)
            self.assertTrue(service.notifications)
            notify.side_effect = None
            await commands.notify_auto_upload(bot, service)
            self.assertFalse(service.notifications)
            self.assertEqual(service.progress.failures, 1)
            service.notifications.append("queued before disabling")
            client.config.maa_auto_upload_notify_management = False
            await commands.notify_auto_upload(bot, service)
            self.assertFalse(service.notifications)
            self.assertEqual(notify.await_count, 2)

    async def test_sync_failure_notifications_are_limited_to_once_per_six_hours(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101},
                                    maa_auto_upload_notify_management=True))
        client.fetch_resource_update.side_effect = NetworkError("offline")
        bot = bot_stub()
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101}),
            patch.object(commands, "send_admin_alert", AsyncMock()) as notify,
            patch("plugins.maa_download.service.time", wraps=time) as clock,
        ):
            for elapsed in (0, 900):
                clock.monotonic.return_value = 1000 + elapsed
                await service.sync(bot, channels=("resource",))
                await commands.notify_auto_upload(bot, service)
                self.assertEqual(notify.await_count, 1)
                self.assertIn("NetworkError", service.describe_status())
                self.assertEqual(service.progress.failures, 1)

            clock.monotonic.return_value = 2800
            client.fetch_resource_update.side_effect = None
            await service.sync(bot, channels=("resource",))
            await commands.notify_auto_upload(bot, service)
            self.assertEqual(notify.await_count, 2)
            self.assertIn("上传成功", notify.await_args.args[1])

            client.fetch_resource_update.side_effect = NetworkError("offline again")
            for elapsed, expected_notices in ((2700, 2), (6 * 60 * 60 - 1, 2), (6 * 60 * 60, 3)):
                clock.monotonic.return_value = 1000 + elapsed
                await service.sync(bot, channels=("resource",))
                await commands.notify_auto_upload(bot, service)
                self.assertEqual(notify.await_count, expected_notices)
            self.assertEqual(client.fetch_resource_update.await_count, 6)
            self.assertFalse(service.notifications)

    async def test_sync_failure_cooldowns_are_independent_and_queued_failures_are_not_duplicated(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101},
                                    maa_auto_upload_notify_management=True))
        client.fetch_resource_update.side_effect = NetworkError("offline")
        client.fetch_release.side_effect = NetworkError("offline")
        bot = bot_stub()
        service = MaaUploadService(client, MemoryStateStore())
        with (
            patch.object(commands.plugin_settings, "group_ids", return_value={101}),
            patch.object(commands, "send_admin_alert", AsyncMock(side_effect=NetworkError("timeout"))) as notify,
            patch("plugins.maa_download.service.time", wraps=time) as clock,
        ):
            clock.monotonic.return_value = 1000
            await service.sync(bot, channels=("resource",))
            await commands.notify_auto_upload(bot, service)
            self.assertEqual(len(service.notifications), 1)
            clock.monotonic.return_value = 1900
            await service.sync(bot)
            self.assertEqual(service.notifications, [
                "资源包：同步失败，请查看上传状态",
                "正式版：同步失败，请查看上传状态",
                "公测版：同步失败，请查看上传状态",
            ])
            queued = list(service.notifications)
            clock.monotonic.return_value = 1000 + 6 * 60 * 60
            await service.sync(bot, channels=("resource",))
            self.assertEqual(service.notifications, queued)
            notify.side_effect = None
            await commands.notify_auto_upload(bot, service)
            self.assertFalse(service.notifications)
            self.assertEqual(notify.await_count, 2)
            self.assertEqual(notify.await_args.args[1].count("资源包：同步失败"), 1)

    async def test_manual_and_disabled_sync_failures_do_not_suppress_later_automatic_notices(self):
        for force, enabled in ((True, True), (False, False)):
            with self.subTest(force=force, enabled=enabled):
                client = client_stub(Config(maa_auto_upload_group_ids={101},
                                            maa_auto_upload_notify_management=enabled))
                client.fetch_resource_update.side_effect = NetworkError("offline")
                bot = bot_stub()
                service = MaaUploadService(client, MemoryStateStore())
                with patch.object(commands.plugin_settings, "group_ids", return_value={101}):
                    results = await service.sync(bot, channels=("resource",), force=force)
                    self.assertIn("同步失败", results[0])
                    self.assertFalse(service.notifications)
                    client.config.maa_auto_upload_notify_management = True
                    await service.sync(bot, channels=("resource",))
                    self.assertEqual(service.notifications, ["资源包：同步失败，请查看上传状态"])

    async def test_loop_delivers_notifications_after_sync_and_reconciliation(self):
        bot = SimpleNamespace()
        service = SimpleNamespace(sync=AsyncMock(), reconcile=AsyncMock())
        calls = 0

        async def tick(seconds):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise asyncio.CancelledError()

        with (
            patch.object(commands, "Bot", SimpleNamespace),
            patch.object(commands, "get_bots", return_value={"bot": bot}),
            patch.object(commands.asyncio, "sleep", side_effect=tick),
            patch.object(commands, "notify_auto_upload", AsyncMock()) as notify,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await commands.auto_upload_loop(service)
        service.sync.assert_awaited_once_with(bot)
        service.reconcile.assert_awaited_once_with(bot)
        self.assertEqual(notify.await_count, 2)


class MaaResourceDownloadCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_parser_supports_resource_aliases_compact_form_and_ambiguity_guards(self):
        for argument in ("资源", "资源包"):
            self.assertEqual(commands._parse_download_arguments(argument), ("resource", ""))
            for text in (f"MAA下载 {argument}", f"MAA下载{argument}"):
                self.assertEqual(commands._recognized_command(text), text)
        for text in ("MAA下载资源排行榜", "MAA下载资源包管理", "MAA下载资源win-x64"):
            self.assertIsNone(commands._recognized_command(text))
        for argument in ("资源 win-x64", "资源 公测", "资源包 linux"):
            with self.assertRaises(ValueError):
                commands._parse_download_arguments(argument)
        self.assertEqual(HELP_CATEGORY_BY_WORD["MAA下载"], "MAA下载")
        self.assertIn("MAA下载", build_help_text("member", management_entry=False, enabled_plugins={"maa_download"}))

    async def run_command(self, command, update):
        client = client_stub(Config())
        client.fetch_resource_update.return_value = update
        catalog = MirrorCatalog("https://catalog.example", "1.0", (MirrorSource("https://mirror.example", ""),))
        status = MirrorStatus("mirror.example", "", "https://mirror.example/resource.zip", True, 1, 200)
        client.resolve_mirrors = AsyncMock(return_value=(catalog, (status,)))
        with (
            patch.object(commands, "get_release_client", return_value=client),
            patch.object(commands.maa_commands, "finish", AsyncMock(side_effect=FinishedException)) as finish,
            patch.object(commands.permissions, "require_role", AsyncMock()) as require,
        ):
            with self.assertRaises(FinishedException):
                await commands.handle_maa_command(SimpleNamespace(self_id="9999"),
                                                 message_event(command, sender_id=456), {"maa_command": command})
        require.assert_not_awaited()
        client.fetch_release.assert_not_awaited()
        client.download_asset.assert_not_awaited()
        return finish.await_args.args[0], client

    async def test_resource_download_returns_latest_snapshot_mirrors_without_downloading(self):
        for update in (
            ResourceUpdate(SHA, "2026-10-09"),
            ResourceUpdate(SHA, "2026-10-10", "昨日海", "2026-10-10 07:31:13+08:00"),
        ):
            for command in ("MAA下载 资源", "MAA下载资源"):
                text, client = await self.run_command(command, update)
                self.assertIn(f"资源更新：{update.date}｜提交：", text)
                if update.updated_at:
                    self.assertIn(f"资源更新时间：{update.updated_at}", text)
                self.assertIn("aaaaaaaa", text)
                self.assertIn(update.asset.name, text)
                self.assertIn("https://mirror.example/resource.zip", text)
                self.assertNotIn("Windows", text)
                client.resolve_mirrors.assert_awaited_once_with(update.asset)

    async def test_missing_resource_commit_skips_mirror_lookup(self):
        _, client = await self.run_command("MAA下载 资源", None)
        client.resolve_mirrors.assert_not_awaited()



if __name__ == "__main__":
    unittest.main()
