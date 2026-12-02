from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path
import tempfile
from threading import Event as ThreadEvent
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import httpx
import nonebot
from nonebot.adapters.milky.exception import ActionFailed, InvalidAccessToken, NetworkError, UnsupportedApi
from pydantic import ValidationError


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from framework.storage import MemoryStateStore, SQLiteStateStore
from plugins.maa_download import commands
from plugins.maa_download.client import (
    MaaReleaseClient, MaaReleaseError, MirrorStatus, ReleaseAsset, ReleaseInfo,
    ResourceUpdate,
)
from plugins.maa_download.config import Config
from plugins.maa_download.service import MaaUploadService, UPLOAD_FOLDERS


SHA = "a" * 40


def commit(sha: str, title: str) -> dict:
    return {"sha": sha, "commit": {"message": title}}


def zip_content(compression: int = ZIP_STORED) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=compression) as archive:
        archive.writestr("resource/version.json", '{"version": "test"}')
    return buffer.getvalue()


def client_stub(config: Config) -> SimpleNamespace:
    def release(channel: str, **kwargs) -> ReleaseInfo:
        version = "v1.0.0" if channel == "stable" else "v1.1.0-beta.1"
        asset = ReleaseAsset(
            f"MAA-{version}-win-x64.zip", len(zip_content()),
            "https://github.com/MaaAssistantArknights/MaaRelease/"
            f"releases/download/{version}/MAA-{version}-win-x64.zip",
        )
        return ReleaseInfo(channel, version, "", "", (asset,))

    return SimpleNamespace(
        config=config,
        fetch_release=AsyncMock(side_effect=release),
        select_asset=MaaReleaseClient.select_asset,
        fetch_resource_update=AsyncMock(return_value=ResourceUpdate(SHA, "2026-10-09")),
        download_asset=AsyncMock(return_value=zip_content()),
    )


def file_stub(*, file_name: str, file_size: int, file_id: str = "", uploader_id: int = 9999, uploaded_time: int = 10):
    return SimpleNamespace(
        file_name=file_name, file_size=file_size, file_id=file_id,
        uploader_id=uploader_id, uploaded_time=uploaded_time,
    )


def bot_stub() -> SimpleNamespace:
    async def files(*, group_id, parent_folder_id=None):
        folders = [
            SimpleNamespace(folder_name=name, folder_id=f"{group_id}:{channel}")
            for channel, name in UPLOAD_FOLDERS.items()
        ] if group_id == 101 and parent_folder_id is None else []
        return SimpleNamespace(folders=folders, files=[])

    return SimpleNamespace(
        self_id="9999",
        get_group_member_info=AsyncMock(return_value=SimpleNamespace(role="member")),
        get_group_files=AsyncMock(side_effect=files),
        create_group_folder=AsyncMock(side_effect=lambda **kwargs: kwargs["folder_name"]),
        upload_group_file=AsyncMock(return_value="file-id"),
        delete_group_file=AsyncMock(),
        get_group_file_download_url=AsyncMock(return_value="https://files.example/package.zip"),
    )


class MaaUploadTests(unittest.TestCase):
    def test_auto_upload_config_validation(self) -> None:
        config = Config(maa_auto_upload_group_ids={101, 102})
        self.assertEqual(config.maa_auto_upload_group_ids, {101, 102})
        for values in (
            {"maa_auto_upload_group_ids": {0}},
            {"maa_auto_upload_interval_seconds": 0},
            {"maa_resource_commits_api_urls": ()},
            {"maa_resource_commits_api_urls": ("http://api.example/commits",)},
            {"maa_resource_commits_api_urls": ("https://user:pass@api.example/commits",)},
            {"maa_download_max_bytes": 0},
            {"maa_upload_shared_directory": "relative/path"},
            {"maa_upload_shared_directory": ""},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Config(**values)

    def test_resource_filter_uses_latest_matching_sha_and_valid_date(self) -> None:
        rows = [
            commit("b" * 40, "feat: ordinary update"),
            commit("bad-sha", "chore: Auto Update Game Resources - 2026-10-09"),
            commit("c" * 40, "chore: Auto Update Game Resources - 2026-02-30"),
            commit(SHA, "chore: Auto Update Game Resources - 2026-10-09\n\ndetails"),
            commit("d" * 40, "chore: Auto Update Game Resources - 2026-10-09"),
        ]
        update = MaaReleaseClient._select_resource_update(rows)
        self.assertEqual(update, ResourceUpdate(SHA, "2026-10-09"))
        self.assertEqual(update.asset.download_url,
                         f"https://github.com/MaaAssistantArknights/MaaResource/archive/{SHA}.zip")
        self.assertIn(SHA, update.asset.name)
        self.assertIsNone(MaaReleaseClient._select_resource_update([
            commit(SHA, "chore: bump resource version"),
            commit(SHA, "chore: Auto Update Game Resources - 2026-10-09 unrelated"),
        ]))
        self.assertFalse(MaaReleaseClient._is_allowed_download_url(
            "https://github.com/MaaAssistantArknights/MaaResource/archive/main.zip"
        ))

    def test_resource_api_fallback_pagination_and_no_matching_commit(self) -> None:
        calls = []

        def handler(request):
            if request.url.path.endswith("resource/version.json"):
                return httpx.Response(503)
            calls.append((request.url.host, request.url.params.get("page")))
            if request.url.host == "first.example":
                return httpx.Response(503)
            if request.url.params["page"] == "1":
                return httpx.Response(200, json=[commit("b" * 40, "fix: ordinary")] * 100)
            return httpx.Response(200, json=[
                commit(SHA, "chore: Auto Update Game Resources - 2026-10-09")
            ])

        async def run():
            config = Config(maa_resource_commits_api_urls=(
                "https://first.example/commits", "https://second.example/commits"
            ))
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                client = MaaReleaseClient(config, http)
                self.assertEqual(await client.fetch_resource_update(),
                                 ResourceUpdate(SHA, "2026-10-09"))
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=[commit(SHA, "fix: ordinary")])
            )) as http:
                self.assertIsNone(await MaaReleaseClient(config, http).fetch_resource_update())

        asyncio.run(run())
        self.assertEqual(calls, [("first.example", "1"), ("second.example", "1"),
                                 ("second.example", "2")])

    def test_download_falls_back_from_invalid_zip_and_follows_safe_redirect(self) -> None:
        content = zip_content()
        corrupted = bytearray(zip_content(ZIP_DEFLATED))
        # Invalid DEFLATE block type: ZIP parsing succeeds, decompression fails.
        corrupted[30 + len("resource/version.json")] = 0x07
        calls = []

        def handler(request):
            calls.append(request.url.host)
            self.assertNotIn("Range", request.headers)
            if request.url.host == "bad.example":
                return httpx.Response(200, content=bytes(corrupted))
            if request.url.host == "good.example":
                return httpx.Response(302, headers={"Location": "https://cdn.example/package.zip"})
            return httpx.Response(200, content=content)

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=True
            ) as http:
                client = MaaReleaseClient(Config(), http)
                statuses = tuple(MirrorStatus(host, "", f"https://{host}/package.zip", True, i)
                                 for i, host in enumerate(("bad.example", "good.example")))
                client.resolve_mirrors = AsyncMock(return_value=(None, statuses))
                asset = ReleaseAsset(
                    "MAA-v1.0.0-win-x64.zip", 0,
                    "https://github.com/MaaAssistantArknights/MaaRelease/"
                    "releases/download/v1.0.0/MAA-v1.0.0-win-x64.zip",
                )
                progress = []
                self.assertEqual(await client.download_asset(
                    asset, progress=lambda *args: progress.append(args)
                ), content)
                self.assertEqual(progress[0], ("获取镜像目录并探测节点", "", 0, 0))
                self.assertIn(("下载文件", "cdn.example", len(content), len(content)), progress)
                self.assertEqual(progress[-1], ("校验 ZIP", "cdn.example", len(content), len(content)))

        asyncio.run(run())
        self.assertEqual(calls, ["bad.example", "good.example", "cdn.example"])

    def test_download_renames_resource_root_and_preserves_files_and_metadata(self) -> None:
        root = f"MaaResource-{SHA}/"
        entries = {
            root: b"",
            f"{root}resource/": b"",
            f"{root}resource/version.json": b'{"version": "test"}',
            f"{root}resource/empty/": b"",
            f"{root}resource/中文-{SHA}.json": b"\x00\xff",
        }
        buffer = BytesIO()
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
            archive.comment = b"archive comment"
            for name, data in entries.items():
                archive.writestr(name, data)
            archive.getinfo(f"{root}resource/version.json").comment = b"file comment"
        content = buffer.getvalue()

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=content)
            )) as http:
                client = MaaReleaseClient(Config(), http)
                status = MirrorStatus("mirror.example", "", "https://mirror.example/file", True, 1)
                client.resolve_mirrors = AsyncMock(return_value=(None, (status,)))
                installer = (await client_stub(Config()).fetch_release("stable")).assets[0]
                installer = ReleaseAsset(installer.name, len(content), installer.download_url)
                for asset in (ResourceUpdate(SHA, "2026-10-09").asset,
                              ResourceUpdate(SHA, "2026-10-09", "昨日海").asset, installer):
                    with self.subTest(asset=asset.name):
                        result = await client.download_asset(asset)
                        if asset == installer:
                            self.assertEqual(result, content)
                            continue
                        with ZipFile(BytesIO(content)) as original, ZipFile(BytesIO(result)) as archive:
                            self.assertIsNone(archive.testzip())
                            self.assertEqual(archive.comment, original.comment)
                            self.assertEqual(archive.namelist(), [
                                name.replace(root, "MaaResource-main/", 1) for name in entries
                            ])
                            for before, after in zip(original.infolist(), archive.infolist()):
                                self.assertEqual(archive.read(after), entries[before.filename])
                                for field in ("date_time", "external_attr", "compress_type", "comment"):
                                    self.assertEqual(getattr(after, field), getattr(before, field))

        asyncio.run(run())

    def test_download_rejects_incomplete_oversize_html_and_unsafe_redirects(self) -> None:
        content = zip_content()
        corrupted = content.replace(b'"test"', b'"fail"')
        cases = [
            (httpx.Response(200, content=content), len(content) + 1, 10_000),
            (httpx.Response(200, content=content), 0, len(content) - 1),
            (httpx.Response(200, content=b""), 0, 10_000),
            (httpx.Response(206, content=content), 0, 10_000),
            (httpx.Response(200, headers={"Content-Type": "text/html"}, content=content), 0, 10_000),
            (httpx.Response(200, content=corrupted), 0, 10_000),
            (httpx.Response(200, content=b"invalid zip"), 0, 10_000),
            (httpx.Response(200, content=content), 0, 10_000),  # Missing resource snapshot root.
        ]
        for target in ("https://github.com/release.zip", "https://127.0.0.1/file",
                       "https://service.local/file"):
            cases.append((httpx.Response(302, headers={"Location": target}), 0, 10_000))

        async def run(response, expected_size, limit):
            calls = []

            def handler(request):
                calls.append(str(request.url))
                return response

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                client = MaaReleaseClient(Config(maa_download_max_bytes=limit), http)
                status = MirrorStatus("mirror.example", "", "https://mirror.example/file", True, 1)
                client.resolve_mirrors = AsyncMock(return_value=(None, (status,)))
                asset = ResourceUpdate(SHA, "2026-10-09").asset
                asset = ReleaseAsset(asset.name, expected_size, asset.download_url)
                with self.assertRaises(MaaReleaseError):
                    await client.download_asset(asset)
            self.assertEqual(len(calls), 1)

        for response, size, limit in cases:
            with self.subTest(status=response.status_code, size=size, limit=limit):
                asyncio.run(run(response, size, limit))

    def test_multi_group_upload_creates_folders_and_persists_deduplication(self) -> None:
        async def run(path):
            config = Config(maa_auto_upload_group_ids={101, 102, 104})
            client = client_stub(config)
            bot = bot_stub()
            state = SQLiteStateStore(path)
            try:
                service = MaaUploadService(client, state)
                await service.sync(bot)
                self.assertEqual(client.download_asset.await_count, 3)
                self.assertEqual(bot.upload_group_file.await_count, 6)
                self.assertEqual(bot.create_group_folder.await_count, 3)
                for call in bot.upload_group_file.await_args_list:
                    self.assertIn(call.kwargs["group_id"], {101, 102})
                    if call.kwargs["group_id"] == 101:
                        self.assertEqual(call.kwargs["raw"], zip_content())
                        self.assertNotIn("url", call.kwargs)
                    else:
                        self.assertEqual(call.kwargs["url"], "https://files.example/package.zip")
                        self.assertNotIn("raw", call.kwargs)
                    self.assertIsNotNone(call.kwargs["parent_folder_id"])
                self.assertEqual(bot.get_group_file_download_url.await_count, 3)
                for call in bot.get_group_file_download_url.await_args_list:
                    self.assertEqual(call.kwargs, {"group_id": 101, "file_id": "file-id"})
                for call in bot.create_group_folder.await_args_list:
                    self.assertEqual(call.kwargs["group_id"], 102)
                self.assertEqual({call.kwargs["folder_name"]
                                  for call in bot.create_group_folder.await_args_list},
                                 set(UPLOAD_FOLDERS.values()))
            finally:
                await state.close()
            state = SQLiteStateStore(path)
            try:
                await MaaUploadService(client, state).sync(bot)
                self.assertEqual(client.download_asset.await_count, 3)
                self.assertEqual(bot.upload_group_file.await_count, 6)
                # A second update on the same day must produce a new resource ZIP.
                client.fetch_resource_update.return_value = ResourceUpdate("b" * 40, "2026-10-09")
                await MaaUploadService(client, state).sync(bot)
                self.assertEqual(client.download_asset.await_count, 4)
                self.assertEqual(bot.upload_group_file.await_count, 8)
            finally:
                await state.close()

        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102, 103}
        ):
            asyncio.run(run(Path(directory) / "state.sqlite3"))

    def test_removed_group_clears_pending_upload_and_queued_notification(self) -> None:
        async def run():
            config = Config(maa_auto_upload_group_ids={101}, maa_auto_upload_notify_management=True)
            client = client_stub(config)
            bot = bot_stub()
            bot.upload_group_file.side_effect = NetworkError("response lost")
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}):
                await service.sync(bot, channels=("stable",))
                self.assertIn("101:stable", service.pending_uploads)
                self.assertTrue(await state.list("maa_download_pending"))
                config.maa_auto_upload_group_ids = {102}
                await service.reconcile(bot)
                self.assertFalse(service.pending_uploads)
                self.assertFalse(await state.list("maa_download_pending"))
                self.assertFalse(service.notifications)
                with patch.object(commands, "send_admin_alert", AsyncMock()) as notify:
                    await commands.notify_auto_upload(bot, service)
                notify.assert_not_awaited()

        asyncio.run(run())

    def test_failed_group_retries_without_reuploading_successful_groups(self) -> None:
        async def run():
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
            bot = bot_stub()
            bot.upload_group_file.side_effect = [RuntimeError("upload failed")] + ["ok"] * 6
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            await service.sync(bot)
            self.assertIsNone(await state.get("maa_download", "101:stable"))
            self.assertIsNotNone(await state.get("maa_download", "102:stable"))
            await service.sync(bot)
            self.assertEqual(client.download_asset.await_count, 4)
            self.assertEqual(bot.upload_group_file.await_count, 7)
            self.assertEqual(bot.upload_group_file.await_args.kwargs["group_id"], 101)
            self.assertIn("v1.0.0", bot.upload_group_file.await_args.kwargs["file_name"])
            await service.sync(bot)
            self.assertEqual(bot.upload_group_file.await_count, 7)

        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}):
            asyncio.run(run())

    def test_existing_file_is_reused_and_disabled_group_is_skipped_after_download(self) -> None:
        async def run():
            groups = {101, 102}
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
            bot = bot_stub()
            asset = (await client.fetch_release("stable")).assets[0]
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(
                folders=[SimpleNamespace(folder_name=UPLOAD_FOLDERS["stable"], folder_id="stable")],
                files=[file_stub(file_name=asset.name, file_size=len(zip_content()))],
            )

            async def download(asset, **kwargs):
                groups.discard(101)
                return zip_content()

            client.download_asset.side_effect = download
            state = MemoryStateStore()
            with patch("plugins.maa_download.service.plugin_settings.group_ids",
                       side_effect=lambda plugin: set(groups)):
                await MaaUploadService(client, state)._deliver(bot, "stable", asset)
            bot.upload_group_file.assert_not_awaited()
            self.assertIsNone(await state.get("maa_download", "101:stable"))
            self.assertEqual(await state.get("maa_download", "102:stable"), asset.name)
            self.assertTrue(all(call.kwargs["group_id"] == 102
                                for call in bot.get_group_files.await_args_list))

        asyncio.run(run())

    def test_download_failure_isolated_from_other_channels_and_no_targets_do_no_work(self) -> None:
        async def run():
            client = client_stub(Config(maa_auto_upload_group_ids={101}))
            client.download_asset.side_effect = [MaaReleaseError("download failed"),
                                                 zip_content(), zip_content()]
            bot = bot_stub()
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101}):
                await service.sync(bot)
            self.assertIsNone(await state.get("maa_download", "101:stable"))
            self.assertEqual(bot.upload_group_file.await_count, 2)
            client.fetch_release.reset_mock()
            client.fetch_resource_update.reset_mock()
            with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value=set()):
                await service.sync(bot)
            client.fetch_release.assert_not_awaited()
            client.fetch_resource_update.assert_not_awaited()

        asyncio.run(run())

    def test_existing_file_can_supply_link_for_other_groups(self) -> None:
        async def run():
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
            asset = client.select_asset(await client.fetch_release("stable"), "win-x64")
            bot = bot_stub()
            original = bot.get_group_files.side_effect

            async def files(**kwargs):
                listing = await original(**kwargs)
                if kwargs["group_id"] == 101 and kwargs.get("parent_folder_id"):
                    listing.files = [file_stub(
                        file_name=asset.name, file_size=len(zip_content()), file_id="existing-id",
                    )]
                return listing

            bot.get_group_files.side_effect = files
            bot.get_group_file_download_url.return_value = "http://files.example/package.zip"
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            await service.sync(bot, channels=("stable",), force=True)
            bot.upload_group_file.assert_awaited_once()
            kwargs = bot.upload_group_file.await_args.kwargs
            self.assertEqual(kwargs["group_id"], 102)
            self.assertEqual(kwargs["url"], "http://files.example/package.zip")
            self.assertNotIn("raw", kwargs)
            bot.get_group_file_download_url.assert_awaited_once_with(group_id=101, file_id="existing-id")
            self.assertEqual(await state.get("maa_download", "101:stable"), asset.name)
            self.assertEqual(await state.get("maa_download", "102:stable"), asset.name)
            # Mirror downloads still reject HTTP; only QQ file links allow it.
            self.assertFalse(MaaReleaseClient._is_safe_public_url("http://files.example/package.zip"))

        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}):
            asyncio.run(run())

    def test_missing_api_failed_lookup_and_invalid_link_fall_back_to_binary(self) -> None:
        async def run(value):
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
            bot = bot_stub()
            if isinstance(value, Exception):
                bot.get_group_file_download_url.side_effect = value
            else:
                bot.get_group_file_download_url.return_value = value
            service = MaaUploadService(client, MemoryStateStore())
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_count, 2)
            self.assertTrue(all(call.kwargs["raw"] == zip_content()
                                for call in bot.upload_group_file.await_args_list))
            self.assertEqual(service.progress.failures, 0)
            self.assertFalse(service.pending_uploads)

        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}):
            for value in (
                UnsupportedApi("unsupported"), NetworkError("link lookup failed"), TimeoutError(),
                None, 123, "", "file:///tmp/package.zip", "https://127.0.0.1/file",
                "http://service.local/file", "https://github.com/release.zip",
                "https://user:secret@files.example/file", "https://files.example:invalid/file",
            ):
                with self.subTest(value=type(value).__name__):
                    asyncio.run(run(value))

    def test_explicit_link_rejection_retries_binary_but_authentication_error_does_not(self) -> None:
        async def run(error):
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
            bot = bot_stub()
            bot.upload_group_file.side_effect = ["first-id", error, "second-id"]
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            await service.sync(bot, channels=("stable",))
            calls = bot.upload_group_file.await_args_list
            self.assertIn("url", calls[1].kwargs)
            if isinstance(error, ActionFailed):
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[2].kwargs["raw"], zip_content())
                self.assertNotIn("url", calls[2].kwargs)
                self.assertEqual(service.progress.failures, 0)
            else:
                self.assertEqual(len(calls), 2)
                self.assertEqual(service.progress.failures, 1)
                self.assertIsNone(await state.get("maa_download", "102:stable"))
            self.assertFalse(service.pending_uploads)
            self.assertFalse(await state.list("maa_download_pending"))

        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}):
            asyncio.run(run(ActionFailed(message="URL rejected")))
            asyncio.run(run(InvalidAccessToken("invalid token")))

    def test_uncertain_link_upload_is_reconciled_without_binary_retry(self) -> None:
        async def run(error):
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}))
            bot = bot_stub()
            bot.upload_group_file.side_effect = ["first-id", error]
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_count, 2)
            self.assertIn("url", bot.upload_group_file.await_args_list[1].kwargs)
            self.assertIn("102:resource", service.pending_uploads)
            self.assertEqual(service.progress.failures, 0)
            self.assertIsNone(await state.get("maa_download", "102:resource"))
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_count, 2)
            pending = service.pending_uploads["102:resource"]
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[file_stub(
                file_name=pending.file_name, file_size=pending.file_size,
            )])
            await MaaUploadService(client, state).reconcile(bot)
            self.assertEqual(await state.get("maa_download", "102:resource"), SHA)
            self.assertFalse(await state.list("maa_download_pending"))
            self.assertEqual(bot.upload_group_file.await_count, 2)

        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}):
            for error in (NetworkError("response lost"), TimeoutError()):
                asyncio.run(run(error))

    def test_runtime_starts_one_loop_and_cleans_up_on_disable_and_shutdown(self) -> None:
        async def idle(service):
            await asyncio.Event().wait()

        async def run(path):
            config = Config(maa_auto_upload_database_path=path)
            groups = {101}
            with (
                patch.multiple(commands, plugin_config=config, http_client=None,
                               release_client=None, upload_state=None, upload_task=None),
                patch.object(commands, "auto_upload_loop", side_effect=idle),
                patch.object(commands.plugin_settings, "group_ids", side_effect=lambda plugin: set(groups)),
            ):
                try:
                    await commands.sync_maa_download()
                    self.assertIsNotNone(commands.release_client)
                    self.assertIsNone(commands.upload_task)
                    config.maa_auto_upload_group_ids = {101}
                    await commands.sync_maa_download()
                    task = commands.upload_task
                    self.assertIsNotNone(task)
                    await asyncio.sleep(0)
                    await commands.sync_maa_download()
                    self.assertIs(commands.upload_task, task)
                    await commands.reload_maa_download()
                    self.assertTrue(task.cancelled())
                    self.assertIsNot(commands.upload_task, task)
                    task = commands.upload_task
                    await asyncio.sleep(0)
                    groups.clear()
                    await commands.sync_maa_download()
                    self.assertTrue(task.cancelled())
                    self.assertIsNone(commands.upload_task)
                    self.assertIsNone(commands.upload_state)
                    self.assertIsNone(commands.http_client)
                    groups.add(101)
                    await commands.sync_maa_download()
                    task = commands.upload_task
                    await asyncio.sleep(0)
                    await commands.stop_maa_download()
                    self.assertTrue(task.cancelled())
                    self.assertIsNone(commands.upload_state)
                    self.assertIsNone(commands.release_client)
                finally:
                    await commands.stop_maa_download()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(run(Path(directory) / "state.sqlite3"))


class MaaReleaseChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_channel_skips_stable_versions_before_download_and_upload(self):
        for version in ("v1.0.0", "v1.2.0", "v1.0.0+build-beta.1"):
            for channels in (("stable", "beta", "resource"), ("beta",)):
                for force, overwrite in ((False, False), (True, False), (True, True)):
                    with self.subTest(version=version, channels=channels, force=force, overwrite=overwrite):
                        client = client_stub(Config(maa_auto_upload_group_ids={101}))
                        original_fetch = client.fetch_release.side_effect
                        asset = ReleaseAsset(
                            f"MAA-{version}-win-x64.zip", len(zip_content()),
                            "https://github.com/MaaAssistantArknights/MaaRelease/"
                            f"releases/download/{version}/MAA-{version}-win-x64.zip",
                        )
                        release = ReleaseInfo("beta", version, "", "", (asset,))
                        client.fetch_release.side_effect = lambda channel, **kwargs: (
                            release if channel == "beta" else original_fetch(channel, **kwargs)
                        )
                        bot = bot_stub()
                        service = MaaUploadService(client, MemoryStateStore())
                        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101}):
                            await service.sync(bot, channels=channels, force=force, overwrite=overwrite)
                        self.assertEqual(service.progress.failures, 0)
                        expected_uploads = 2 if "stable" in channels else 0
                        self.assertEqual(client.download_asset.await_count, expected_uploads)
                        self.assertEqual(bot.upload_group_file.await_count, expected_uploads)
                        self.assertEqual(
                            [call.args[0] for call in client.fetch_release.await_args_list],
                            [channel for channel in channels if channel != "resource"],
                        )
                        self.assertIsNone(await service.state.get("101:beta"))
                        self.assertFalse(any(
                            call.kwargs.get("parent_folder_id") == "101:beta"
                            for call in bot.get_group_files.await_args_list
                        ))
                        bot.create_group_folder.assert_not_awaited()
                        bot.delete_group_file.assert_not_awaited()
                        if expected_uploads:
                            self.assertIsNotNone(await service.state.get("101:stable"))
                            self.assertEqual(await service.state.get("101:resource"), SHA)

    async def test_public_channel_keeps_prerelease_versions(self):
        for version in ("v1.1.0-beta.1", "v1.1.0-alpha.1", "v1.1.0-rc.1", "v1.1.0-nightly+build.1"):
            with self.subTest(version=version):
                client = client_stub(Config(maa_auto_upload_group_ids={101}))
                asset = ReleaseAsset(
                    f"MAA-{version}-win-x64.zip", len(zip_content()),
                    "https://github.com/MaaAssistantArknights/MaaRelease/"
                    f"releases/download/{version}/MAA-{version}-win-x64.zip",
                )
                client.fetch_release.side_effect = None
                client.fetch_release.return_value = ReleaseInfo("beta", version, "", "", (asset,))
                bot = bot_stub()
                service = MaaUploadService(client, MemoryStateStore())
                with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101}):
                    await service.sync(bot, channels=("beta",))
                client.fetch_release.assert_awaited_once_with("beta", force=True)
                client.download_asset.assert_awaited_once()
                bot.upload_group_file.assert_awaited_once()
                self.assertEqual(bot.upload_group_file.await_args.kwargs["parent_folder_id"], "101:beta")
                self.assertEqual(await service.state.get("101:beta"), asset.upload_id)


class MaaSourceUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_and_manual_wait_for_first_group_then_reuse_its_link(self):
        for force in (False, True):
            for shared_path in (False, True):
                with self.subTest(force=force, shared_path=shared_path), tempfile.TemporaryDirectory() as directory:
                    groups = {101, 102, 103}
                    client = client_stub(Config(
                        maa_auto_upload_group_ids=groups, maa_auto_upload_notify_management=True,
                        maa_upload_shared_directory=Path(directory) if shared_path else None,
                    ))
                    bot = bot_stub()
                    service = MaaUploadService(client, MemoryStateStore())
                    polling, release = asyncio.Event(), asyncio.Event()
                    original_files = bot.get_group_files.side_effect
                    checks = 0

                    async def files(**kwargs):
                        nonlocal checks
                        listing = await original_files(**kwargs)
                        if "101:resource" in service.pending_uploads and kwargs.get("parent_folder_id"):
                            checks += 1
                            if checks == 1:
                                raise NetworkError("listing unavailable")
                            pending = service.pending_uploads["101:resource"]
                            listing.files = [file_stub(
                                file_name=pending.file_name,
                                file_size=pending.file_size if checks >= 3 else pending.file_size - 1,
                                file_id="confirmed-id",
                            )]
                        return listing

                    async def tick(seconds):
                        self.assertGreater(seconds, 0)
                        self.assertLessEqual(seconds, 30)
                        polling.set()
                        await release.wait()

                    async def upload(**kwargs):
                        if kwargs["group_id"] == 101:
                            self.assertIn("path" if shared_path else "raw", kwargs)
                            raise TimeoutError("response lost")
                        self.assertTrue(release.is_set())
                        self.assertEqual(await service.state.get("101:resource"), SHA)
                        self.assertEqual(kwargs["url"], "https://files.example/package.zip")
                        self.assertNotIn("path", kwargs)
                        self.assertNotIn("raw", kwargs)
                        return f"{kwargs['group_id']}-id"

                    bot.get_group_files.side_effect = files
                    bot.upload_group_file.side_effect = upload
                    with (
                        patch.object(commands.plugin_settings, "group_ids", return_value=groups),
                        patch("plugins.maa_download.service.asyncio.sleep", side_effect=tick),
                    ):
                        task = asyncio.create_task(service.sync(bot, channels=("resource",), force=force))
                        try:
                            await asyncio.wait_for(polling.wait(), 1)
                            bot.upload_group_file.assert_awaited_once()
                            bot.get_group_file_download_url.assert_not_awaited()
                            release.set()
                            results = await asyncio.wait_for(task, 1)
                        finally:
                            if not task.done():
                                task.cancel()
                                with self.assertRaises(asyncio.CancelledError):
                                    await task
                    self.assertEqual(bot.upload_group_file.await_count, 3)
                    self.assertEqual(bot.get_group_file_download_url.await_count, 2)
                    self.assertTrue(all(call.kwargs == {"group_id": 101, "file_id": "confirmed-id"}
                                        for call in bot.get_group_file_download_url.await_args_list))
                    self.assertEqual(len(results), 3)
                    self.assertFalse(service.pending_uploads)
                    self.assertEqual(len(service.notifications), 0 if force else 3)
                    text = commands._format_upload_test_results(results)
                    self.assertEqual(text.count(client.fetch_resource_update.return_value.asset.name), 1)
                    self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_unconfirmed_source_defers_others_and_restart_reuses_confirmed_source(self):
        for listing_error in (False, True):
            with self.subTest(listing_error=listing_error):
                groups = {101, 102, 103}
                client = client_stub(Config(maa_auto_upload_group_ids=groups))
                bot = bot_stub()
                state = MemoryStateStore()
                service = MaaUploadService(client, state)
                bot.upload_group_file.side_effect = NetworkError("response lost")
                original_files = bot.get_group_files.side_effect

                async def files(**kwargs):
                    if listing_error and "101:resource" in service.pending_uploads:
                        raise NetworkError("listing unavailable")
                    return await original_files(**kwargs)

                bot.get_group_files.side_effect = files
                with (
                    patch.object(commands.plugin_settings, "group_ids", return_value=groups),
                    patch("plugins.maa_download.service.UPLOAD_CONFIRMATION_SECONDS", 0),
                ):
                    await service.sync(bot, channels=("resource",))
                bot.upload_group_file.assert_awaited_once()
                bot.get_group_file_download_url.assert_not_awaited()
                self.assertEqual(set(service.pending_uploads), {"101:resource"} if listing_error else set())
                self.assertEqual(service.progress.failures, 0 if listing_error else 1)
                if not listing_error:
                    continue
                restarted = MaaUploadService(client, state)
                with (
                    patch.object(commands.plugin_settings, "group_ids", return_value=groups),
                    patch("plugins.maa_download.service.UPLOAD_CONFIRMATION_SECONDS", 0),
                ):
                    await restarted.sync(bot, channels=("resource",))
                bot.upload_group_file.assert_awaited_once()
                client.download_asset.assert_awaited_once()
                asset = client.fetch_resource_update.return_value.asset

                async def visible_files(**kwargs):
                    listing = await original_files(**kwargs)
                    if kwargs["group_id"] == 101 and kwargs.get("parent_folder_id"):
                        listing.files = [file_stub(
                            file_name=asset.name, file_size=len(client.download_asset.return_value),
                            file_id="persisted-source-id",
                        )]
                    return listing

                bot.get_group_files.side_effect = visible_files
                bot.upload_group_file.side_effect = None
                with patch.object(commands.plugin_settings, "group_ids", return_value=groups):
                    await restarted.sync(bot, channels=("resource",))
                self.assertEqual(bot.upload_group_file.await_count, 3)
                self.assertTrue(all("url" in call.kwargs for call in bot.upload_group_file.await_args_list[1:]))
                self.assertTrue(all(call.kwargs == {"group_id": 101, "file_id": "persisted-source-id"}
                                    for call in bot.get_group_file_download_url.await_args_list))
                self.assertFalse(restarted.pending_uploads)

    async def test_cancellation_while_waiting_keeps_source_and_does_not_touch_other_groups(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            commands.plugin_settings, "group_ids", return_value={101, 102}
        ):
            client = client_stub(Config(
                maa_auto_upload_group_ids={101, 102}, maa_upload_shared_directory=Path(directory),
            ))
            bot = bot_stub()
            service = MaaUploadService(client, MemoryStateStore())
            bot.upload_group_file.side_effect = NetworkError("response lost")
            waiting = asyncio.Event()

            async def tick(seconds):
                waiting.set()
                await asyncio.Event().wait()

            with patch("plugins.maa_download.service.asyncio.sleep", side_effect=tick):
                task = asyncio.create_task(service.sync(bot, channels=("resource",), force=True, overwrite=True))
                try:
                    await asyncio.wait_for(waiting.wait(), 1)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            self.assertTrue(all(call.kwargs["group_id"] == 101 for call in bot.get_group_files.await_args_list))
            bot.get_group_file_download_url.assert_not_awaited()
            bot.delete_group_file.assert_not_awaited()
            pending = await service.pending_state.get("101:resource")
            path = Path(pending["shared_file_path"])
            self.assertTrue(path.exists())
            client.config.maa_auto_upload_group_ids = set()
            await service.reconcile(bot)
            self.assertFalse(path.exists())


class MaaSharedUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_file_seeds_each_channel_then_other_groups_use_links(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}
        ):
            shared = Path(directory) / "shared"
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}, maa_upload_shared_directory=shared))
            bot = bot_stub()
            service = MaaUploadService(client, MemoryStateStore())
            paths = []

            async def upload(**kwargs):
                if kwargs["group_id"] != 101:
                    self.assertIn("url", kwargs)
                    self.assertNotIn("path", kwargs)
                    return "other-id"
                path = kwargs["path"]
                self.assertTrue(path.is_absolute())
                self.assertEqual(path.parent, shared)
                self.assertEqual(path.read_bytes(), client.download_asset.return_value)
                self.assertNotIn("raw", kwargs)
                self.assertNotIn("url", kwargs)
                self.assertEqual(service.progress.stage, "共享路径上传（等待 Milky 返回）")
                paths.append(path)
                return "file-id"

            bot.upload_group_file.side_effect = upload
            await service.sync(bot)
            self.assertEqual(len(paths), 3)
            self.assertEqual(len(set(paths)), 3)
            self.assertEqual(bot.get_group_file_download_url.await_count, 3)
            self.assertEqual(list(shared.iterdir()), [])

    async def test_rejected_path_falls_back_without_retrying_path_for_later_groups(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}
        ):
            client = client_stub(Config(
                maa_auto_upload_group_ids={101, 102}, maa_upload_shared_directory=Path(directory),
            ))
            bot = bot_stub()
            bot.upload_group_file.side_effect = [ActionFailed(message="file not readable"), "first", "second"]
            service = MaaUploadService(client, MemoryStateStore())
            await service.sync(bot, channels=("resource",))
            calls = bot.upload_group_file.await_args_list
            self.assertIn("path", calls[0].kwargs)
            self.assertEqual(calls[1].kwargs["raw"], client.download_asset.return_value)
            self.assertIn("url", calls[2].kwargs)
            self.assertFalse(service.pending_uploads)
            self.assertEqual(service.progress.failures, 0)
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_unwritable_shared_directory_uses_existing_upload_flow(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101}
        ):
            shared = Path(directory) / "not-a-directory"
            shared.write_text("keep")
            client = client_stub(Config(maa_auto_upload_group_ids={101}, maa_upload_shared_directory=shared))
            bot = bot_stub()
            service = MaaUploadService(client, MemoryStateStore())
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_args.kwargs["raw"], client.download_asset.return_value)
            self.assertEqual(shared.read_text(), "keep")
            self.assertEqual(service.progress.failures, 0)

    async def test_pending_shared_source_survives_restart_until_resolved_or_removed(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}
        ):
            shared = Path(directory) / "shared"
            client = client_stub(Config(maa_auto_upload_group_ids={101, 102}, maa_upload_shared_directory=shared))
            bot = bot_stub()
            bot.upload_group_file.side_effect = NetworkError("response lost")
            database_path = Path(directory) / "state.sqlite3"
            state = SQLiteStateStore(database_path)
            try:
                service = MaaUploadService(client, state)
                with patch.object(service, "_wait_for_source", AsyncMock(return_value=None)):
                    await service.sync(bot, channels=("resource",))
                paths = {row["shared_file_path"] for row in (await service.pending_state.list()).values()}
                self.assertEqual(len(paths), 1)
                path = Path(paths.pop())
                self.assertEqual(path.read_bytes(), client.download_asset.return_value)
                bot.upload_group_file.assert_awaited_once()
            finally:
                await state.close()
            state = SQLiteStateStore(database_path)
            try:
                service = MaaUploadService(client, state)
                bot.get_group_files.side_effect = NetworkError("listing unavailable")
                await service.reconcile(bot)
                self.assertTrue(path.exists())
                self.assertEqual(set(service.pending_uploads), {"101:resource"})
                client.config.maa_auto_upload_group_ids = {102}
                await service.reconcile(bot)
                self.assertFalse(service.pending_uploads)
                self.assertFalse(path.exists())
            finally:
                await state.close()

    async def test_cancel_during_shared_file_write_finishes_write_and_cleans_file(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101}
        ):
            client = client_stub(Config(
                maa_auto_upload_group_ids={101}, maa_upload_shared_directory=Path(directory),
            ))
            bot = bot_stub()
            service = MaaUploadService(client, MemoryStateStore())
            loop = asyncio.get_running_loop()
            started, release = asyncio.Event(), ThreadEvent()

            def slow_file(**kwargs):
                file = tempfile.NamedTemporaryFile(**kwargs)
                original_write = file.write

                def write(content):
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(2):
                        raise TimeoutError("test write was not released")
                    return original_write(content)

                file.write = write
                return file

            with patch("plugins.maa_download.service.NamedTemporaryFile", side_effect=slow_file):
                task = asyncio.create_task(service.sync(bot, channels=("resource",)))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                finally:
                    task.cancel()
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            bot.upload_group_file.assert_not_awaited()
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_cancelled_path_upload_keeps_file_until_confirmation_expires(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "plugins.maa_download.service.plugin_settings.group_ids", return_value={101}
        ):
            client = client_stub(Config(
                maa_auto_upload_group_ids={101}, maa_upload_shared_directory=Path(directory),
            ))
            bot = bot_stub()
            started = asyncio.Event()

            async def upload(**kwargs):
                started.set()
                await asyncio.Event().wait()

            bot.upload_group_file.side_effect = upload
            state = MemoryStateStore()
            service = MaaUploadService(client, state)
            task = asyncio.create_task(service.sync(bot, channels=("resource",)))
            try:
                await asyncio.wait_for(started.wait(), 1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            pending = service.pending_uploads["101:resource"]
            path = Path(pending.shared_file_path)
            self.assertTrue(path.exists())
            row = await service.pending_state.get(pending.key)
            row["attempted_at"] = 0
            await service.pending_state.set(pending.key, row)
            await MaaUploadService(client, state).reconcile(bot)
            self.assertFalse(path.exists())
            bot.upload_group_file.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
