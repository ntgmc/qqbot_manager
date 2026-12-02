from __future__ import annotations

from dataclasses import asdict
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.adapters.milky.exception import NetworkError
from pydantic import ValidationError

nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from framework.storage import MemoryStateStore
from plugins.maa_download.client import MaaReleaseClient, ResourceUpdate
from plugins.maa_download.config import Config
from plugins.maa_download.service import MaaUploadService
from tests.test_maa_upload import SHA, bot_stub, client_stub, commit, file_stub


VERSION = {
    "activity": {"name": "昨日海", "time": 1791500400},
    "last_updated": "2026-10-09 23:31:13.000",
}


class MaaResourceNameTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_uses_matching_sha_cdn_fallback_and_caches_immutable_metadata(self):
        calls = []

        def handler(request):
            calls.append(str(request.url))
            if request.url.host == "commits.example":
                return httpx.Response(200, json=[commit(
                    SHA, "chore: Auto Update Game Resources - 2026-10-09"
                )])
            if request.url.host == "first.example":
                return httpx.Response(503)
            self.assertEqual(request.url.path, f"/MaaResource@{SHA}/resource/version.json")
            self.assertNotIn("main", str(request.url))
            return httpx.Response(200, json=VERSION)

        config = Config(
            maa_resource_commits_api_urls=("https://commits.example/commits",),
            maa_resource_version_base_urls=("https://first.example/MaaResource", "https://cdn.example/MaaResource"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = MaaReleaseClient(config, http)
            update = await client.fetch_resource_update()
            self.assertEqual(update.activity_name, "昨日海")
            self.assertEqual(update.date, "2026-10-10")
            self.assertEqual(update.updated_at, "2026-10-10 07:31:13+08:00")
            self.assertEqual(update.asset.name, f"资源包_[昨日海]#1010_{SHA[:8]}.zip")
            self.assertEqual(update.asset.upload_id, SHA)
            self.assertEqual(update.asset.download_url,
                             f"https://github.com/MaaAssistantArknights/MaaResource/archive/{SHA}.zip")
            self.assertIs(await client.fetch_resource_update(), update)
        self.assertEqual(len(calls), 4)
        self.assertFalse(any("github.com" in url for url in calls))

    async def test_resource_date_treats_naive_timestamp_as_utc_and_uses_configured_timezone(self):
        for updated_at, timezone_name, expected in (
            ("2026-10-09 15:59:59.999", "Asia/Shanghai", "2026-10-09 23:59:59.999000+08:00"),
            ("2026-10-09 16:00:00.000", "Asia/Shanghai", "2026-10-10 00:00:00+08:00"),
            ("2026-12-31 23:31:13.000", "Asia/Shanghai", "2027-01-01 07:31:13+08:00"),
            (VERSION["last_updated"], "UTC", "2026-10-09 23:31:13+00:00"),
            ("2026-10-10 00:31:13.000", "America/Los_Angeles", "2026-10-09 17:31:13-07:00"),
            ("2026-10-10 00:31:13+09:00", "Asia/Shanghai", "2026-10-09 23:31:13+08:00"),
        ):
            with self.subTest(updated_at=updated_at, timezone=timezone_name):
                payload = {**VERSION, "last_updated": updated_at}
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=payload)
                )) as http:
                    client = MaaReleaseClient(Config(timezone=timezone_name), http)
                    named = await client._name_resource_update(ResourceUpdate(SHA, "2026-10-09"))
                self.assertEqual(named.date, expected[:10])
                self.assertEqual(named.updated_at, expected)
                stamp = expected[5:7] + expected[8:10]
                self.assertEqual(named.asset.name, f"资源包_[昨日海]#{stamp}_{SHA[:8]}.zip")

    async def test_invalid_metadata_or_unsafe_redirect_falls_back_and_recovery_is_retried(self):
        update = ResourceUpdate(SHA, "2026-10-09")
        for response in (
            httpx.Response(503),
            httpx.Response(200, text="invalid json"),
            httpx.Response(200, json=[]),
            httpx.Response(200, json={"activity": {"name": ""}}),
            httpx.Response(200, json={"activity": {"name": 123}}),
            httpx.Response(200, json={"activity": {"name": "昨日海"}, "last_updated": "invalid"}),
            httpx.Response(200, json={"activity": {"name": "昨日海"}, "last_updated": None}),
            httpx.Response(302, headers={"Location": "https://raw.githubusercontent.com/repo/version.json"}),
            httpx.Response(302, headers={"Location": "https://127.0.0.1/version.json"}),
        ):
            calls = []
            responses = [response, httpx.Response(200, json=VERSION)]

            def handler(request):
                calls.append(str(request.url))
                return responses.pop(0)

            config = Config(maa_resource_version_base_urls=("https://cdn.example/MaaResource",))
            with self.subTest(status=response.status_code, body=response.text):
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
                    client = MaaReleaseClient(config, http)
                    fallback = await client._name_resource_update(update)
                    self.assertEqual(fallback, update)
                    self.assertEqual(fallback.asset.name, f"MaaResource-2026-10-09-{SHA}.zip")
                    recovered = await client._name_resource_update(update)
                    self.assertIn("昨日海", recovered.asset.name)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(all("cdn.example" in url for url in calls))

    async def test_name_sanitization_missing_update_time_and_same_day_commits(self):
        payload = {"activity": {"name": '昨日/海\\test:*?<>|"\n'}}
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload)
        )) as http:
            client = MaaReleaseClient(Config(), http)
            named = await client._name_resource_update(ResourceUpdate(SHA, "2026-10-09"))
            self.assertEqual(named.date, "2026-10-09")
            self.assertEqual(named.updated_at, "")
            self.assertIn("#1009_aaaaaaaa.zip", named.asset.name)
            self.assertFalse(any(char in named.asset.name for char in '/\\:*?<>|"\n'))
        first = ResourceUpdate(SHA, "2026-10-09", "昨日海", VERSION["last_updated"])
        second = ResourceUpdate("b" * 40, "2026-10-09", "昨日海", VERSION["last_updated"])
        self.assertNotEqual(first.asset.name, second.asset.name)
        for values in (
            {"maa_resource_version_base_urls": ()},
            {"maa_resource_version_base_urls": ("https://raw.githubusercontent.com/repo",)},
            {"maa_resource_version_base_urls": ("https://github.com/repo",)},
            {"maa_resource_version_base_urls": ("http://cdn.example/repo",)},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Config(**values)

    async def test_activity_upload_keeps_sha_dedup_when_metadata_changes_and_migrates_legacy_records(self):
        client = client_stub(Config(maa_auto_upload_group_ids={101}, maa_auto_upload_notify_management=True))
        update = ResourceUpdate(SHA, "2026-10-09", "昨日海", VERSION["last_updated"])
        client.fetch_resource_update.return_value = update
        bot = bot_stub()
        state = MemoryStateStore()
        service = MaaUploadService(client, state)
        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101}):
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_args.kwargs["file_name"], update.asset.name)
            self.assertEqual(await state.get("maa_download", "101:resource"), SHA)
            self.assertIn("昨日海", service.notifications[0])
            client.fetch_resource_update.return_value = ResourceUpdate(SHA, "2026-10-09")
            await service.sync(bot, channels=("resource",))
            client.fetch_resource_update.return_value = update
            await state.set("maa_download", "101:resource", ResourceUpdate(SHA, "2026-10-09").asset.name)
            await service.sync(bot, channels=("resource",))
            bot.upload_group_file.assert_awaited_once()
            client.download_asset.assert_awaited_once()
            client.fetch_resource_update.return_value = ResourceUpdate("b" * 40, "2026-10-09", "昨日海", VERSION["last_updated"])
            await service.sync(bot, channels=("resource",))
            self.assertEqual(bot.upload_group_file.await_count, 2)

    async def test_manual_upload_reuses_legacy_file_and_pending_confirmation_preserves_sha(self):
        config = Config(maa_auto_upload_group_ids={101}, maa_auto_upload_notify_management=True)
        client = client_stub(config)
        update = ResourceUpdate(SHA, "2026-10-09", "昨日海", VERSION["last_updated"])
        client.fetch_resource_update.return_value = update
        bot = bot_stub()
        legacy_name = ResourceUpdate(SHA, "2026-10-09").asset.name
        files = bot.get_group_files.side_effect

        async def legacy_files(**kwargs):
            listing = await files(**kwargs)
            if kwargs.get("parent_folder_id"):
                listing.files = [file_stub(file_name=legacy_name, file_size=len(client.download_asset.return_value))]
            return listing

        bot.get_group_files.side_effect = legacy_files
        state = MemoryStateStore()
        service = MaaUploadService(client, state)
        with patch("plugins.maa_download.service.plugin_settings.group_ids", return_value={101}):
            await service.sync(bot, channels=("resource",), force=True)
            bot.upload_group_file.assert_not_awaited()
            self.assertEqual(await state.get("maa_download", "101:resource"), SHA)
            bot.get_group_files.side_effect = files
            bot.upload_group_file.side_effect = NetworkError("response lost")
            await service.sync(bot, channels=("resource",), force=True)
            pending = service.pending_uploads["101:resource"]
            self.assertEqual(pending.upload_id, SHA)
            self.assertEqual(pending.file_name, update.asset.name)
            bot.get_group_files.side_effect = None
            bot.get_group_files.return_value = SimpleNamespace(files=[
                file_stub(file_name=pending.file_name, file_size=pending.file_size)
            ])
            restarted = MaaUploadService(client, state)
            await restarted.reconcile(bot)
            self.assertEqual(await state.get("maa_download", "101:resource"), SHA)
            self.assertFalse(restarted.pending_uploads)
            # Pending rows from earlier releases have no upload_id and remain readable.
            old_row = asdict(pending)
            del old_row["upload_id"]
            old_row["file_name"] = legacy_name
            await state.set("maa_download_pending", pending.key, old_row)
            bot.get_group_files.return_value.files[0].file_name = legacy_name
            await restarted.reconcile(bot)
            self.assertEqual(await state.get("maa_download", "101:resource"), legacy_name)


if __name__ == "__main__":
    unittest.main()
