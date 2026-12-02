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
from nonebot.adapters.milky.exception import ActionFailed, NetworkError
from pydantic import ValidationError


nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000, managed_group_ids={2101})
nonebot.require("plugins.bot_core")

from framework.storage import MemoryStateStore
from plugins.maa_download.client import MaaReleaseClient, MaaReleaseError, MirrorStatus, ResourceUpdate, ZIP_CHUNK_BYTES
from plugins.maa_download.config import Config
from plugins.maa_download.service import MaaUploadService
from tests.test_maa_upload import SHA, bot_stub


def package(entries, *, compression=ZIP_DEFLATED):
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


class MaaZipBoundaryTests(unittest.TestCase):
    def test_resource_limits_must_be_positive(self):
        for field in ("maa_zip_max_files", "maa_zip_max_file_bytes", "maa_zip_max_total_bytes"):
            for value in (0, -1):
                with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                    Config(**{field: value})

    def test_all_metadata_limits_are_checked_before_decompression(self):
        content = package([("directory/", b""), ("a", b"a" * 64), ("b", b"b" * 64)])
        for values in (
            {"maa_zip_max_files": 2},
            {"maa_zip_max_file_bytes": 63},
            {"maa_zip_max_total_bytes": 127},
        ):
            with self.subTest(values=values), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "download.zip"
                source.write_bytes(content)
                client = MaaReleaseClient(Config(**values), SimpleNamespace())
                with patch.object(ZipFile, "open", side_effect=AssertionError("must not decompress")), self.assertRaises(MaaReleaseError):
                    client._prepare_zip(source, "")
                self.assertEqual(list(Path(directory).iterdir()), [source])

    def test_exact_limits_and_high_compression_are_accepted_for_installers_and_resources(self):
        for resource in (False, True):
            prefix = f"MaaResource-{SHA}/" if resource else "installer/"
            content = package([(prefix, b""), (prefix + "large.bin", b"\0" * (1024 * 1024))])
            self.assertLess(len(content), 2048)
            with self.subTest(resource=resource), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "download.zip"
                source.write_bytes(content)
                client = MaaReleaseClient(Config(
                    maa_zip_max_files=2, maa_zip_max_file_bytes=1024 * 1024,
                    maa_zip_max_total_bytes=1024 * 1024,
                ), SimpleNamespace())
                result = client._prepare_zip(source, SHA if resource else "")
                with ZipFile(result) as archive:
                    self.assertIsNone(archive.testzip())
                    name = "MaaResource-main/large.bin" if resource else prefix + "large.bin"
                    self.assertEqual(archive.read(name), b"\0" * (1024 * 1024))
                if not resource:
                    self.assertEqual(result.read_bytes(), content)

    def test_crc_validation_is_preserved_for_installers_and_resource_repacking(self):
        for resource in (False, True):
            prefix = f"MaaResource-{SHA}/" if resource else ""
            content = package([(prefix + "broken.bin", b"ORIGINAL")], compression=ZIP_STORED).replace(b"ORIGINAL", b"CORRUPT!")
            with self.subTest(resource=resource), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "download.zip"
                source.write_bytes(content)
                client = MaaReleaseClient(Config(), SimpleNamespace())
                with self.assertRaises(MaaReleaseError):
                    client._prepare_zip(source, SHA if resource else "")

    def test_actual_read_size_is_checked_in_addition_to_declared_size(self):
        content = package([("a", b"x"), ("b", b"y")])
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "download.zip"
            source.write_bytes(content)
            client = MaaReleaseClient(Config(maa_zip_max_total_bytes=2), SimpleNamespace())
            with patch.object(ZipFile, "open", side_effect=lambda *args, **kwargs: BytesIO(b"xxx")), self.assertRaises(MaaReleaseError):
                client._prepare_zip(source, "")


class MaaFileDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shared = self.root / "shared"
        self.enterContext(patch("tempfile.tempdir", str(self.root)))
        self.enterContext(patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101, 102}))
        self.content = package([(f"MaaResource-{SHA}/resource/test.bin", b"resource data")])
        self.status = MirrorStatus("mirror.example", "", "https://mirror.example/file.zip", True, 1)
        self.update = ResourceUpdate(SHA, "2026-10-09")

    def client(self, http, **settings):
        client = MaaReleaseClient(Config(**settings), http)
        client.resolve_mirrors = AsyncMock(return_value=(None, (self.status,)))
        client.fetch_resource_update = AsyncMock(return_value=self.update)
        return client

    def assert_clean(self):
        self.assertEqual([path for path in self.root.rglob("*") if path.is_file()], [])

    async def test_valid_package_returns_bytes_without_shared_directory_and_cleans_files(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=self.content))) as http:
            result = await self.client(http).download_asset(self.update.asset)
        self.assertIsInstance(result, bytes)
        with ZipFile(BytesIO(result)) as archive:
            self.assertEqual(archive.read("MaaResource-main/resource/test.bin"), b"resource data")
        self.assert_clean()

    async def test_mirror_fallback_removes_failed_downloads_and_only_retains_ready_file(self):
        corrupted = package([(f"MaaResource-{SHA}/broken.bin", b"ORIGINAL")], compression=ZIP_STORED).replace(b"ORIGINAL", b"CORRUPT!")

        def handler(request):
            if request.url.host == "bad.example":
                return httpx.Response(200, content=corrupted)
            # The next mirror owns an empty download file before the request starts.
            files = list(self.shared.glob("*"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].stat().st_size, 0)
            return httpx.Response(200, content=self.content)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = self.client(http, maa_upload_shared_directory=self.shared)
            bad = MirrorStatus("bad.example", "", "https://bad.example/file.zip", True, 0)
            client.resolve_mirrors.return_value = (None, (bad, self.status))
            result = await client.download_asset(self.update.asset)
        self.assertIsInstance(result, Path)
        self.assertEqual(result.parent, self.shared)
        self.assertEqual(list(self.shared.iterdir()), [result])
        with ZipFile(result) as archive:
            self.assertIsNone(archive.testzip())
        result.unlink()
        self.assert_clean()

    async def test_unwritable_shared_directory_returns_valid_bytes_and_cleans_download(self):
        self.shared.write_text("keep", encoding="utf-8")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=self.content))) as http:
            result = await self.client(http, maa_upload_shared_directory=self.shared).download_asset(self.update.asset)
        self.assertIsInstance(result, bytes)
        with ZipFile(BytesIO(result)) as archive:
            self.assertIsNone(archive.testzip())
        self.assertEqual(self.shared.read_text(encoding="utf-8"), "keep")
        self.assertEqual([path for path in self.root.rglob("*") if path.is_file()], [self.shared])

    async def test_failed_packages_and_limits_leave_no_temporary_files(self):
        for content, settings in (
            (b"not a zip", {}),
            (self.content[:-10], {}),
            (package([]), {}),
            (package([(f"MaaResource-{SHA}/large.bin", b"\0" * (2 * 1024 * 1024))]), {"maa_zip_max_file_bytes": 1024}),
            (self.content, {"maa_download_max_bytes": len(self.content) - 1}),
        ):
            for shared in (False, True):
                with self.subTest(size=len(content), settings=settings, shared=shared):
                    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=content))) as http:
                        client = self.client(http, maa_upload_shared_directory=self.shared if shared else None, **settings)
                        with self.assertRaises(MaaReleaseError):
                            await client.download_asset(self.update.asset)
                    self.assert_clean()

    async def test_cancelled_download_closes_response_and_removes_partial_file(self):
        for shared in (False, True):
            started = asyncio.Event()
            closed = asyncio.Event()
            content = package([(f"MaaResource-{SHA}/large.bin", b"x" * (ZIP_CHUNK_BYTES * 3))], compression=ZIP_STORED)

            class Stream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield content[:ZIP_CHUNK_BYTES]
                    await asyncio.Event().wait()

                async def aclose(self):
                    closed.set()

            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream()))) as http:
                client = self.client(http, maa_upload_shared_directory=self.shared if shared else None)
                task = asyncio.create_task(client.download_asset(
                    self.update.asset, progress=lambda stage, host, size, total: started.set() if size >= ZIP_CHUNK_BYTES else None,
                ))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    self.assertEqual(sum(path.is_file() for path in self.root.rglob("*")), 1)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            self.assertTrue(closed.is_set())
            self.assert_clean()

    async def test_repeated_cancellation_waits_for_zip_worker_before_removing_files(self):
        started = asyncio.Event()
        release = ThreadEvent()
        loop = asyncio.get_running_loop()
        prepared_paths = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=self.content))) as http:
            client = self.client(http, maa_upload_shared_directory=self.shared)
            prepare = client._prepare_zip

            def slow_prepare(source, sha, stop):
                destination = source.with_suffix(".prepared.zip")
                destination.write_bytes(b"partial zip")
                prepared_paths.extend((source, destination))
                loop.call_soon_threadsafe(started.set)
                if not release.wait(2):
                    raise TimeoutError("ZIP test worker was not released")
                self.assertTrue(source.exists())
                self.assertTrue(stop.is_set())
                return prepare(source, sha, stop)

            with patch.object(client, "_prepare_zip", side_effect=slow_prepare):
                task = asyncio.create_task(client.download_asset(self.update.asset))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    self.assertTrue(all(path.exists() for path in prepared_paths))
                finally:
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
        self.assert_clean()

    async def test_real_download_shared_path_is_reused_without_reading_archive_into_memory(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=self.content))) as http:
            client = self.client(http, maa_upload_shared_directory=self.shared, maa_auto_upload_group_ids={101, 102})
            service = MaaUploadService(client, MemoryStateStore())
            bot = bot_stub()
            paths = []

            async def upload(**kwargs):
                if kwargs["group_id"] == 101:
                    path = kwargs["path"]
                    paths.append(path)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    with ZipFile(path) as archive:
                        self.assertEqual(archive.read("MaaResource-main/resource/test.bin"), b"resource data")
                    self.assertNotIn("raw", kwargs)
                else:
                    self.assertIn("url", kwargs)
                return "file-id"

            bot.upload_group_file.side_effect = upload
            with (
                patch.object(Path, "read_bytes", side_effect=AssertionError("must not load whole package")),
                patch.object(service, "_prepare_shared_file", side_effect=AssertionError("must reuse downloaded file")),
            ):
                await service.sync(bot, channels=("resource",))
            self.assertEqual(service.progress.failures, 0)
            self.assertEqual(len(paths), 1)
        self.assert_clean()

    async def test_path_rejection_reads_bytes_only_for_existing_binary_fallback(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=self.content))) as http:
            client = self.client(http, maa_upload_shared_directory=self.shared, maa_auto_upload_group_ids={101, 102})
            service = MaaUploadService(client, MemoryStateStore())
            bot = bot_stub()
            bot.upload_group_file.side_effect = [ActionFailed(message="file not readable"), "first", "second"]
            read_bytes = Path.read_bytes
            with patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes) as read:
                await service.sync(bot, channels=("resource",))
            self.assertEqual(read.call_count, 1)
            calls = bot.upload_group_file.await_args_list
            self.assertIn("path", calls[0].kwargs)
            with ZipFile(BytesIO(calls[1].kwargs["raw"])) as archive:
                self.assertIsNone(archive.testzip())
            self.assertIn("url", calls[2].kwargs)
            self.assertEqual(service.progress.failures, 0)
        self.assert_clean()

    async def test_uncertain_shared_upload_keeps_file_until_pending_record_is_removed(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=self.content))) as http:
            client = self.client(http, maa_upload_shared_directory=self.shared, maa_auto_upload_group_ids={101})
            service = MaaUploadService(client, MemoryStateStore())
            bot = bot_stub()
            bot.upload_group_file.side_effect = NetworkError("response lost")
            with patch.object(service, "_wait_for_source", AsyncMock(return_value=None)):
                await service.sync(bot, channels=("resource",))
            pending = await service.pending_state.get("101:resource")
            path = Path(pending["shared_file_path"])
            self.assertTrue(path.exists())
            self.assertEqual(list(self.shared.iterdir()), [path])
            client.config.maa_auto_upload_group_ids = set()
            await service.reconcile(bot)
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
