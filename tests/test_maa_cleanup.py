from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky.exception import ActionFailed, NetworkError
from nonebot.exception import FinishedException

nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from framework.storage import MemoryStateStore, SQLiteStateStore
from plugins.bot_core.interaction import HELP_CATEGORY_BY_WORD, PermissionDenied, build_help_text
from plugins.maa_download import commands
from plugins.maa_download.client import ResourceUpdate
from plugins.maa_download.config import Config
from plugins.maa_download.service import MaaUploadService, PendingUpload, UPLOAD_FOLDERS
from tests.test_maa_runtime import message_event
from tests.test_maa_upload import bot_stub, client_stub, zip_content


def group_file(name, file_id, *, uploader=9999, size=None, uploaded=10):
    return SimpleNamespace(
        file_name=name, file_id=file_id, uploader_id=uploader, uploaded_time=uploaded,
        file_size=len(zip_content()) if size is None else size,
    )


class MaaCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = client_stub(Config(maa_auto_upload_group_ids={101}))
        self.state = MemoryStateStore()
        self.service = MaaUploadService(self.client, self.state)
        self.bot = bot_stub()
        self.bot.get_group_member_info.return_value.role = "admin"
        self.listings = {}
        self.enterContext(patch.object(commands.plugin_settings, "group_ids", return_value={101, 102}))

        async def files(*, group_id, parent_folder_id=None):
            if parent_folder_id is None:
                return SimpleNamespace(files=[], folders=[
                    SimpleNamespace(folder_id=f"{group_id}:{channel}", folder_name=name)
                    for channel, name in UPLOAD_FOLDERS.items()
                ])
            return SimpleNamespace(files=list(self.listings.get(parent_folder_id, [])), folders=[])

        async def delete(*, group_id, file_id):
            for folder, listing in self.listings.items():
                if folder.startswith(f"{group_id}:"):
                    listing[:] = [file for file in listing if file.file_id != file_id]

        async def upload(**kwargs):
            self.listings.setdefault(kwargs["parent_folder_id"], []).append(
                group_file(kwargs["file_name"], "new-file", uploaded=20),
            )
            return "new-file"

        self.bot.get_group_files.side_effect = files
        self.bot.delete_group_file.side_effect = delete
        self.bot.upload_group_file.side_effect = upload

    async def asset(self, channel):
        return (self.client.fetch_resource_update.return_value.asset if channel == "resource"
                else (await self.client.fetch_release(channel)).assets[0])

    async def test_manual_cleanup_all_channels_deletes_any_earlier_file(self):
        for channel in UPLOAD_FOLDERS:
            self.listings[f"101:{channel}"] = [
                group_file("Bot文件已改名.dat", "latest", uploaded=20),
                group_file("任意资源文件.7z", f"own-{channel}"),
                group_file("MaaResource-main.zip", f"other-{channel}", uploader=1234),
                group_file("notes.txt", f"notes-{channel}", uploader=1234),
                group_file("MAA-v999.0.0-win-arm64.zip", f"arm-{channel}"),
                group_file("成员后来上传.zip", "later", uploader=1234, uploaded=30),
            ]
        self.client.fetch_release.side_effect = RuntimeError("upstream unavailable")
        self.client.fetch_resource_update.side_effect = RuntimeError("upstream unavailable")
        results = await self.service.cleanup(self.bot)
        self.assertEqual(len(results), 3)
        self.assertTrue(all("删除 4 个" in result for result in results), results)
        self.assertEqual(self.bot.delete_group_file.await_count, 12)
        self.client.download_asset.assert_not_awaited()
        self.client.fetch_release.assert_not_awaited()
        self.client.fetch_resource_update.assert_not_awaited()
        for listing in self.listings.values():
            self.assertEqual([file.file_id for file in listing], ["latest", "later"])

    async def test_member_deletes_own_files_and_permission_cache_survives_restart_and_promotion(self):
        asset = await self.asset("stable")
        self.bot.get_group_member_info.return_value.role = "member"
        self.listings["101:stable"] = [group_file(asset.name, "latest", uploaded=20),
            group_file("MAA-v0.9.0-win-x64.zip", "own"),
            group_file("MAA-v0.8.0-win-x64.zip", "denied", uploader=1234),
        ]
        delete = self.bot.delete_group_file.side_effect

        async def restricted_delete(**kwargs):
            if kwargs["file_id"] == "denied":
                raise ActionFailed(message="没有权限删除其他成员上传的群文件")
            await delete(**kwargs)

        self.bot.delete_group_file.side_effect = restricted_delete
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "maa.sqlite3"
            state = SQLiteStateStore(path)
            try:
                service = MaaUploadService(self.client, state)
                result = await service.cleanup(self.bot, channels=("stable",))
                self.assertEqual(result, ["群 101｜正式版：清理旧版：删除 1 个"])
            finally:
                await state.close()
            state = SQLiteStateStore(path)
            try:
                service = MaaUploadService(self.client, state)
                result = await service.cleanup(self.bot, channels=("stable",))
                self.assertEqual(result, ["群 101｜正式版：清理旧版：删除 0 个"])
                self.assertEqual(self.bot.delete_group_file.await_count, 2)
                self.bot.get_group_member_info.return_value.role = "admin"
                self.bot.delete_group_file.side_effect = delete
                result = await service.cleanup(self.bot, channels=("stable",))
                self.assertIn("删除 1 个", result[0])
                self.assertEqual(await service.delete_denied.list(), {})
            finally:
                await state.close()

    async def test_admin_denial_is_cached_and_cache_is_scoped_to_bot_and_group(self):
        asset = await self.asset("stable")
        for group in (101, 102):
            self.listings[f"{group}:stable"] = [group_file(asset.name, "latest", uploaded=20),
                group_file("MAA-v0.9.0-win-x64.zip", "same-id", uploader=1234)]
        self.bot.delete_group_file.side_effect = ActionFailed(message="Permission denied")
        await self.service.cleanup(self.bot, channels=("stable",))
        await self.service.cleanup(self.bot, channels=("stable",))
        self.assertEqual(self.bot.delete_group_file.await_count, 1)
        self.client.config.maa_auto_upload_group_ids = {101, 102}
        await self.service.cleanup(self.bot, channels=("stable",))
        self.assertEqual(self.bot.delete_group_file.await_count, 2)
        self.bot.self_id = "8888"
        for group in (101, 102):
            self.listings[f"{group}:stable"][0].uploader_id = 8888
        await self.service.cleanup(self.bot, channels=("stable",))
        self.assertEqual(self.bot.delete_group_file.await_count, 4)

    async def test_temporary_errors_are_not_cached_and_do_not_stop_other_files(self):
        asset = await self.asset("stable")
        self.listings["101:stable"] = [group_file(asset.name, "latest", uploaded=20),
            group_file("MAA-v0.9.0-win-x64.zip", "first"),
            group_file("MAA-v0.8.0-win-x64.zip", "second")]
        delete = self.bot.delete_group_file.side_effect
        for error in (NetworkError("timeout"), ActionFailed(message="service busy")):
            self.bot.delete_group_file.side_effect = [error, None]
            result = await self.service.cleanup(self.bot, channels=("stable",))
            self.assertIn("删除 1 个，失败 1 个", result[0])
            self.assertEqual(await self.service.delete_denied.list(), {})
        self.bot.delete_group_file.side_effect = delete
        await self.service.cleanup(self.bot, channels=("stable",))
        self.assertEqual(len(self.listings["101:stable"]), 1)

    async def test_cleanup_uses_latest_bot_upload_even_when_another_member_uploaded_later(self):
        self.listings["101:beta"] = [
            group_file("MAA-v999.0.0-win-x64.zip", "old", uploaded=10),
            group_file("Bot已改名.zip", "latest", uploaded=20),
            group_file("MAA-v0.1.0-win-x64.zip", "later", uploader=1234, uploaded=30),
        ]
        await self.service.cleanup(self.bot, channels=("beta",))
        self.bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old")
        self.assertEqual([file.file_id for file in self.listings["101:beta"]], ["latest", "later"])

    async def test_numeric_permission_error_uses_known_member_and_uploader_roles(self):
        asset = await self.asset("stable")
        self.listings["101:stable"] = [group_file(asset.name, "latest", uploaded=20),
            group_file("MAA-v0.9.0-win-x64.zip", "other", uploader=1234)]
        self.bot.get_group_member_info.return_value.role = "member"
        self.bot.delete_group_file.side_effect = ActionFailed(retcode=123)
        await self.service.cleanup(self.bot, channels=("stable",))
        await self.service.cleanup(self.bot, channels=("stable",))
        self.bot.delete_group_file.assert_awaited_once()
        self.listings["101:stable"].pop()
        await self.service.cleanup(self.bot, channels=("stable",))
        self.assertEqual(await self.service.delete_denied.list(), {})

    async def test_resource_cleanup_deletes_same_sha_duplicates_before_latest_upload(self):
        update = ResourceUpdate("a" * 40, "2026-10-09", "新活动")
        self.client.fetch_resource_update.return_value = update
        self.listings["101:resource"] = [
            group_file(update.asset.name, "current", uploaded=20),
            group_file(ResourceUpdate(update.sha, update.date).asset.name, "legacy-current"),
            group_file("资源包_[旧活动]#1009_aaaaaaaa.zip", "renamed-current"),
            group_file("资源包_[旧活动]#1009_bbbbbbbb.zip", "old-same-day"),
        ]
        await self.service.cleanup(self.bot, channels=("resource",))
        self.assertEqual(self.bot.delete_group_file.await_count, 3)
        self.assertEqual([file.file_id for file in self.listings["101:resource"]], ["current"])

    async def test_missing_bot_upload_preserves_files_even_when_another_member_has_latest_package(self):
        asset = await self.asset("stable")
        self.listings["101:stable"] = [
            group_file("old.zip", "old", uploader=1234),
            group_file(asset.name, "latest", uploader=1234, uploaded=20),
        ]
        result = await self.service.cleanup(self.bot, channels=("stable",))
        self.assertIn("未找到 Bot 最新上传文件", result[0])
        await self.service.sync(self.bot, channels=("stable",))
        self.bot.delete_group_file.assert_not_awaited()
        self.bot.upload_group_file.assert_not_awaited()

    async def test_automatic_upload_and_existing_file_cleanup_all_channels(self):
        for channel in UPLOAD_FOLDERS:
            asset = await self.asset(channel)
            old_name = (f"MaaResource-2026-10-01-{'b' * 40}.zip" if channel == "resource"
                        else "MAA-v0.9.0-win-x64.zip")
            self.listings[f"101:{channel}"] = [group_file(old_name, f"old-{channel}", uploader=1234)]
        results = await self.service.sync(self.bot)
        self.assertTrue(all("清理旧版：删除 1 个" in result for result in results), results)
        self.assertEqual(self.bot.upload_group_file.await_count, 3)
        for channel in UPLOAD_FOLDERS:
            asset = await self.asset(channel)
            self.assertEqual(await self.service.state.get(f"101:{channel}"), asset.upload_id)
            self.listings[f"101:{channel}"].append(group_file(
                f"MaaResource-2026-10-01-{'b' * 40}.zip" if channel == "resource"
                else "MAA-v0.9.0-win-x64.zip", f"older-{channel}",
            ))
        await self.service.sync(self.bot, force=True)
        self.assertEqual(self.bot.upload_group_file.await_count, 3)
        self.assertEqual(self.bot.delete_group_file.await_count, 6)

    async def test_reusing_member_package_still_cleans_before_latest_bot_upload(self):
        asset = await self.asset("stable")
        self.listings["101:stable"] = [
            group_file("old.txt", "old", uploader=1234),
            group_file("Bot最近的文件.zip", "latest-bot", uploaded=20),
            group_file(asset.name, "member-package", uploader=1234, uploaded=30),
        ]
        await self.service.sync(self.bot, channels=("stable",), force=True)
        self.bot.upload_group_file.assert_not_awaited()
        self.bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old")
        self.assertEqual([file.file_id for file in self.listings["101:stable"]], ["latest-bot", "member-package"])

    async def test_upload_snapshot_deletes_any_file_even_in_same_second_and_keeps_later_files(self):
        for channel in UPLOAD_FOLDERS:
            with self.subTest(channel=channel):
                self.bot.delete_group_file.reset_mock()
                asset = await self.asset(channel)
                self.listings[f"101:{channel}"] = [
                    group_file(asset.name, f"wrong-size-{channel}", size=1, uploaded=20),
                    group_file("自定义文件.txt", f"custom-{channel}", uploader=1234, uploaded=20),
                ]
                upload = self.bot.upload_group_file.side_effect

                async def add_later_file(**kwargs):
                    file_id = await upload(**kwargs)
                    self.listings[kwargs["parent_folder_id"]].append(
                        group_file("稍后上传的文件.txt", "later", uploader=1234, uploaded=20),
                    )
                    return file_id

                self.bot.upload_group_file.side_effect = add_later_file
                await self.service.sync(self.bot, channels=(channel,))
                self.bot.upload_group_file.side_effect = upload
                self.assertEqual(self.bot.delete_group_file.await_count, 2)
                self.assertEqual([file.file_id for file in self.listings[f"101:{channel}"]], ["new-file", "later"])

    async def test_failed_and_uncertain_uploads_keep_old_files_until_confirmation(self):
        asset = await self.asset("stable")
        self.listings["101:stable"] = [group_file("MAA-v0.9.0-win-x64.zip", "old")]
        for error in (ActionFailed(message="upload failed"), NetworkError("timeout")):
            self.bot.upload_group_file.side_effect = error
            await self.service.sync(self.bot, channels=("stable",))
            self.bot.delete_group_file.assert_not_awaited()
        self.listings["101:stable"].append(group_file(asset.name, "latest", uploaded=20))
        restarted = MaaUploadService(self.client, self.state)
        await restarted.reconcile(self.bot)
        self.bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old")
        self.assertEqual(await restarted.state.get("101:stable"), asset.upload_id)
        self.assertFalse(restarted.pending_uploads)

    async def test_pending_snapshot_survives_sqlite_restart_and_excludes_files_added_while_waiting(self):
        asset = await self.asset("resource")
        self.listings["101:resource"] = [group_file("随意命名的旧包.7z", "old", uploader=1234, uploaded=20)]
        self.bot.upload_group_file.side_effect = NetworkError("response lost")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "maa.sqlite3"
            state = SQLiteStateStore(path)
            try:
                service = MaaUploadService(self.client, state)
                await service.sync(self.bot, channels=("resource",))
                row = await service.pending_state.get("101:resource")
                self.assertEqual(row["previous_file_ids"], ["old"])
                self.bot.delete_group_file.assert_not_awaited()
            finally:
                await state.close()
            self.listings["101:resource"].extend([
                group_file(asset.name, "latest", uploaded=20),
                group_file("等待期间新上传.txt", "later", uploader=1234, uploaded=20),
            ])
            state = SQLiteStateStore(path)
            try:
                restarted = MaaUploadService(self.client, state)
                await restarted.reconcile(self.bot)
                self.assertEqual(await restarted.state.get("101:resource"), asset.upload_id)
                self.assertFalse(restarted.pending_uploads)
            finally:
                await state.close()
        self.bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old")
        self.assertEqual([file.file_id for file in self.listings["101:resource"]], ["latest", "later"])

    async def test_legacy_pending_rows_without_snapshot_use_upload_times(self):
        asset = await self.asset("stable")
        pending = PendingUpload(101, "stable", asset.name, asset.size, "101:stable", time.time())
        row = asdict(pending)
        row.pop("previous_file_ids")
        await self.service.pending_state.set(pending.key, row)
        self.listings["101:stable"] = [
            group_file("old.data", "old"), group_file(asset.name, "latest", uploaded=20),
            group_file("later.data", "later", uploader=1234, uploaded=30),
        ]
        await self.service.reconcile(self.bot)
        self.bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old")
        self.assertFalse(self.service.pending_uploads)

    async def test_missing_confirmed_file_never_uses_an_older_bot_file_as_replacement(self):
        self.listings["101:stable"] = [group_file("old-bot.zip", "old-bot", uploaded=15),
            group_file("older.data", "older", uploader=1234)]
        self.bot.upload_group_file.side_effect = None
        self.bot.upload_group_file.return_value = "not-visible-yet"
        result = await self.service.sync(self.bot, channels=("stable",))
        self.assertIn("未找到 Bot 最新上传文件", result[0])
        self.bot.delete_group_file.assert_not_awaited()

    async def test_cleanup_preserves_root_files_and_child_folders(self):
        self.listings["101:resource"] = [group_file("latest.zip", "latest", uploaded=20),
            group_file("old.txt", "old", uploader=1234)]
        files = self.bot.get_group_files.side_effect
        self.bot.delete_group_folder = AsyncMock()

        async def include_other_locations(**kwargs):
            listing = await files(**kwargs)
            if kwargs.get("parent_folder_id"):
                listing.folders = [SimpleNamespace(folder_id="child", folder_name="child")]
            else:
                listing.files = [group_file("root.txt", "root", uploaded=1)]
            return listing

        self.bot.get_group_files.side_effect = include_other_locations
        await self.service.cleanup(self.bot, channels=("resource",))
        self.bot.delete_group_file.assert_awaited_once_with(group_id=101, file_id="old")
        self.bot.delete_group_folder.assert_not_awaited()
        self.assertFalse(any(call.kwargs.get("parent_folder_id") == "child"
                             for call in self.bot.get_group_files.await_args_list))

    async def test_permission_denial_keeps_successful_upload_and_reports_only_deleted_count(self):
        self.client.config.maa_auto_upload_notify_management = True
        self.listings["101:stable"] = [group_file("MAA-v0.9.0-win-x64.zip", "old")]
        self.bot.delete_group_file.side_effect = ActionFailed(message="无权删除")
        result = await self.service.sync(self.bot, channels=("stable",))
        self.assertIn("上传成功", result[0])
        self.assertIn("清理旧版：删除 0 个", result[0])
        self.assertIn("清理旧版：删除 0 个", self.service.notifications[0])
        self.assertNotIn("无权限跳过", result[0])
        self.assertNotIn("无权限跳过", self.service.notifications[0])
        self.assertEqual(self.service.progress.failures, 0)
        await self.service.sync(self.bot, channels=("stable",))
        self.bot.upload_group_file.assert_awaited_once()

    def test_upload_results_still_group_by_file_with_cleanup_counts(self):
        name = "MAA-v1.0.0-win-x64.zip"
        result = commands._format_upload_test_results([
            f"群 {group}｜正式版：上传成功（{name}）；清理旧版：删除 2 个"
            for group in (101, 102)
        ])
        self.assertEqual(result.count(name), 1)
        self.assertIn("群 101、102", result)
        self.assertEqual(result.count("清理旧版：删除 2 个"), 1)

    async def test_folder_listing_failure_is_reported_without_losing_uploaded_state(self):
        files = self.bot.get_group_files.side_effect
        calls = 0

        async def unavailable_after_upload(**kwargs):
            nonlocal calls
            if kwargs.get("parent_folder_id"):
                calls += 1
                if calls > 1:
                    raise NetworkError("listing unavailable")
            return await files(**kwargs)

        self.bot.get_group_files.side_effect = unavailable_after_upload
        result = await self.service.sync(self.bot, channels=("stable",))
        self.assertIn("上传成功", result[0])
        self.assertIn("旧版清理失败", result[0])
        self.assertEqual(await self.service.state.get("101:stable"), (await self.asset("stable")).upload_id)
        self.assertFalse(self.service.pending_uploads)
        self.bot.delete_group_file.assert_not_awaited()

    async def test_cleanup_does_not_overlap_and_skips_pending_or_disabled_groups(self):
        async with self.service.lock:
            result = await self.service.cleanup(self.bot)
        self.assertIn("正在运行", result[0])
        self.client.fetch_release.assert_not_awaited()
        pending = PendingUpload(101, "stable", "test.zip", 1, "101:stable", time.time())
        await self.service.pending_state.set(pending.key, asdict(pending))
        result = await self.service.cleanup(self.bot, channels=("stable",))
        self.assertIn("上传结果待确认", result[0])
        self.client.config.maa_auto_upload_group_ids = set()
        result = await self.service.cleanup(self.bot)
        self.assertIn("没有可用的接收群", result[0])
        self.bot.delete_group_file.assert_not_awaited()

    async def test_cleanup_command_matching_entry_points_permission_and_help(self):
        for argument in ("", "正式", "正式版", "公测", "资源", "资源包", "全部"):
            for separator in ("", " "):
                text = ("MAA清理旧版" + separator + argument).strip()
                self.assertEqual(commands._recognized_command(text), text)
                with (
                    patch.object(commands.response_blocks, "allows_response", AsyncMock(return_value=True)),
                    patch.object(commands.plugin_settings, "is_enabled", return_value=True),
                ):
                    for event in (message_event(text), message_event(text, group_id=1000),
                                  message_event(text, private=True)):
                        self.assertTrue(await commands.maa_command_rule(self.bot, event, {}))
        for text in ("MAA清理旧版排行榜", "MAA清理旧版123", "MAA清理旧版正式资源", "MAA清理旧版资源包管理"):
            self.assertIsNone(commands._recognized_command(text))
        with (
            patch.object(commands, "upload_service", self.service),
            patch.object(commands.permissions, "require_role", AsyncMock()) as require,
            patch.object(commands.maa_commands, "send", AsyncMock()),
            patch.object(self.service, "cleanup", AsyncMock(return_value=["群 101｜正式版：清理旧版：删除 1 个"])) as cleanup,
        ):
            for argument, channels in (("", ("stable", "beta", "resource")), ("正式", ("stable",)),
                                       ("公测", ("beta",)), ("资源", ("resource",))):
                result = await commands.cleanup_maa_files(self.bot, message_event("MAA清理旧版"), argument)
                self.assertIn("删除 1 个", result)
                cleanup.assert_awaited_with(self.bot, channels=channels)
            require.assert_awaited_with(self.bot, user_id=2000, minimum_role="owner", group_id=None)
            for argument in ("覆盖", "正式 公测", "资源包管理"):
                with self.assertRaises(ValueError):
                    await commands.cleanup_maa_files(self.bot, message_event("MAA清理旧版"), argument)
            with patch.object(commands.permissions, "require_role", AsyncMock(side_effect=PermissionDenied("仅所有者"))):
                with self.assertRaises(PermissionDenied):
                    await commands.cleanup_maa_files(self.bot, message_event("MAA清理旧版"), "")
            with (
                patch.object(commands.maa_commands, "finish", AsyncMock(side_effect=FinishedException)),
                patch.object(commands, "render_text_panel", AsyncMock(side_effect=lambda text: text)),
            ):
                with self.assertRaises(FinishedException):
                    await commands.handle_maa_command(self.bot, message_event("MAA清理旧版资源"),
                                                      {"maa_command": "MAA清理旧版资源"})
                cleanup.assert_awaited_with(self.bot, channels=("resource",))
        self.assertEqual(HELP_CATEGORY_BY_WORD["MAA清理旧版"], "MAA下载")
        for management, private in ((False, False), (True, False), (False, True)):
            for role in ("owner", "super_admin", "group_owner", "admin", "member"):
                help_text = build_help_text(role, management_entry=management, private_chat=private,
                                            topic="MAA清理旧版", enabled_plugins={"maa_download"})
                self.assertEqual("MAA清理旧版 [正式|公测|资源|全部]" in help_text, role == "owner", help_text)
            category = build_help_text("owner", management_entry=management, private_chat=private,
                                       enabled_plugins={"maa_download"})
            self.assertIn("MAA下载", category)
        self.assertNotIn("MAA清理旧版", build_help_text("owner", management_entry=False,
                         topic="MAA下载", enabled_plugins=set()))
