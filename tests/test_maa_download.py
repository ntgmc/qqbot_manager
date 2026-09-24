from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import GroupMessageEvent
from pydantic import ValidationError


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.maa_download.client import (
    MaaReleaseClient,
    MirrorCatalog,
    MirrorSource,
    MirrorStatus,
    ReleaseAsset,
    ReleaseInfo,
)
from plugins.maa_download.commands import (
    _format_download,
    _format_release,
    _mentions_bot,
    _parse_download_arguments,
    _recognized_command,
    _require_channel_permission,
    maa_command_rule,
)
from plugins.maa_download.config import Config
from plugins.manager_suite.interaction import PermissionDenied, build_help_text


def release_payload() -> dict[str, object]:
    name = "MAA-v6.17.1-win-x64.zip"
    return {
        "version": "v6.17.1",
        "details": {
            "published_at": "2026-09-04T10:24:00Z",
            "body": "## v6.17.1\n\n### Highlights\n\n#### 新功能\n\n说明",
            "assets": [
                {
                    "name": name,
                    "size": 273_291_452,
                    "browser_download_url": (
                        "https://github.com/MaaAssistantArknights/"
                        f"MaaAssistantArknights/releases/download/v6.17.1/{name}"
                    ),
                },
                {
                    "name": name,
                    "size": 273_291_452,
                    "browser_download_url": (
                        "https://github.com/MaaAssistantArknights/"
                        f"MaaRelease/releases/download/v6.17.1/{name}"
                    ),
                },
                {
                    "name": "untrusted.zip",
                    "size": 1,
                    "browser_download_url": "https://example.com/untrusted.zip",
                },
            ],
        },
    }


def mirror_catalog_script() -> str:
    return """// ==UserScript==
// @version      2.6.40
const download_url_us = [
    ['https://mirror.example/https://github.com', '美国', 'active'],
    //['https://dead.example/https://github.com', '美国', 'disabled'],
    ['https://query.example/?https://github.com', '其他', 'active'],
    ['https://localhost/https://github.com', '本地', 'invalid'],
    ['https://127.0.0.1/https://github.com', '本地', 'invalid'],
    ['https://github.com', '原站', 'invalid'],
    ['https://mirror.example/https://github.com', '重复', 'duplicate'],
], clone_url = [
    ['https://clone.example', '其他', 'not a release mirror'],
];
"""


class MaaDownloadTests(unittest.TestCase):
    def test_config_rejects_direct_github_and_invalid_probe_limits(self) -> None:
        with self.assertRaises(ValidationError):
            Config(
                maa_version_api_base_urls=("https://raw.githubusercontent.com/repo",)
            )
        with self.assertRaises(ValidationError):
            Config(maa_mirror_probe_candidates=2, maa_mirror_max_links=3)

    def test_release_fallback_cache_and_asset_selection(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if request.url.host == "first.example":
                return httpx.Response(503, request=request)
            return httpx.Response(200, json=release_payload(), request=request)

        async def run() -> tuple[ReleaseInfo, ReleaseInfo]:
            config = Config(
                maa_version_api_base_urls=(
                    "https://first.example/api",
                    "https://second.example/api",
                ),
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as http:
                client = MaaReleaseClient(config, http)
                first = await client.fetch_release("stable")
                second = await client.fetch_release("stable")
                asset = client.select_asset(first, "win-x64")
                assert asset is not None
                self.assertIn("/MaaRelease/releases/", asset.download_url)
                return first, second

        first, second = asyncio.run(run())
        self.assertIs(first, second)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(first.assets), 2)

    def test_catalog_parser_ignores_comments_and_builds_replacement_urls(self) -> None:
        catalog = MaaReleaseClient._parse_mirror_catalog(
            "https://catalog.example/script.user.js",
            mirror_catalog_script(),
        )
        self.assertEqual(catalog.version, "2.6.40")
        self.assertEqual(
            [source.base_url for source in catalog.mirrors],
            [
                "https://mirror.example/https://github.com",
                "https://query.example/?https://github.com",
            ],
        )
        asset = ReleaseAsset(
            "MAA-v6.17.1-win-x64.zip",
            1,
            "https://github.com/MaaAssistantArknights/MaaRelease/"
            "releases/download/v6.17.1/MAA-v6.17.1-win-x64.zip",
        )
        self.assertEqual(
            MaaReleaseClient._build_mirror_url(catalog.mirrors[0], asset),
            "https://mirror.example/https://github.com/"
            "MaaAssistantArknights/MaaRelease/releases/download/v6.17.1/"
            "MAA-v6.17.1-win-x64.zip",
        )
        self.assertEqual(
            MaaReleaseClient._build_mirror_url(catalog.mirrors[1], asset),
            "https://query.example/?https://github.com/"
            "MaaAssistantArknights/MaaRelease/releases/download/v6.17.1/"
            "MAA-v6.17.1-win-x64.zip",
        )

    def test_mirror_validation_rejects_local_private_and_direct_github(self) -> None:
        for url in (
            "https://localhost/https://github.com",
            "https://service.local/https://github.com",
            "https://127.0.0.1/https://github.com",
            "https://10.0.0.1/https://github.com",
            "https://github.com",
            "https://mirror.example:8443/https://github.com",
            "https://user:pass@mirror.example/https://github.com",
        ):
            self.assertFalse(
                MaaReleaseClient._is_safe_public_url(url, mirror_base=True),
                url,
            )

    def test_catalog_fallback_and_cache(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.host)
            if request.url.host == "first.example":
                return httpx.Response(503, request=request)
            return httpx.Response(
                200,
                text=mirror_catalog_script(),
                request=request,
            )

        async def run() -> tuple[MirrorCatalog, MirrorCatalog]:
            config = Config(
                maa_version_api_base_urls=("https://api.example/version",),
                maa_mirror_catalog_urls=(
                    "https://first.example/catalog",
                    "https://second.example/catalog",
                ),
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as http:
                client = MaaReleaseClient(config, http)
                return (
                    await client.fetch_mirror_catalog(),
                    await client.fetch_mirror_catalog(),
                )

        first, second = asyncio.run(run())
        self.assertIs(first, second)
        self.assertEqual(first.source_url, "https://second.example/catalog")
        self.assertEqual(calls, ["first.example", "second.example"])

    def test_resolve_mirrors_samples_probes_and_rejects_html(self) -> None:
        seen_ranges: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "catalog.example":
                return httpx.Response(
                    200,
                    text=mirror_catalog_script(),
                    request=request,
                )
            seen_ranges.append(request.headers.get("Range", ""))
            if request.url.host == "query.example":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/octet-stream"},
                    content=b"<!doctype html><title>error</title>",
                    request=request,
                )
            return httpx.Response(206, content=b"x", request=request)

        async def run() -> tuple[MirrorCatalog, tuple[MirrorStatus, ...]]:
            config = Config(
                maa_version_api_base_urls=("https://api.example/version",),
                maa_mirror_catalog_urls=("https://catalog.example/script",),
                maa_mirror_probe_candidates=2,
                maa_mirror_max_links=2,
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                follow_redirects=True,
            ) as http:
                client = MaaReleaseClient(config, http)
                asset = ReleaseAsset(
                    "MAA-v6.17.1-win-x64.zip",
                    1,
                    "https://github.com/MaaAssistantArknights/MaaRelease/"
                    "releases/download/v6.17.1/MAA-v6.17.1-win-x64.zip",
                )
                with patch(
                    "plugins.maa_download.client.random.sample",
                    side_effect=lambda items, count: list(items)[:count],
                ):
                    first = await client.resolve_mirrors(asset)
                    second = await client.resolve_mirrors(asset)
                self.assertIs(first[1], second[1])
                return first

        catalog, statuses = asyncio.run(run())
        self.assertEqual(len(catalog.mirrors), 2)
        self.assertTrue(statuses[0].available)
        self.assertEqual(statuses[0].status_code, 206)
        self.assertFalse(statuses[1].available)
        self.assertEqual(seen_ranges, ["bytes=0-0", "bytes=0-0"])

    def test_commands_support_spaced_compact_and_ambiguity_guards(self) -> None:
        for text in ("MAA版本 稳定", "MAA版本稳定"):
            self.assertEqual(_recognized_command(text), text)
        for text in ("MAA下载 稳定 win-x64", "MAA下载稳定 win-x64"):
            self.assertEqual(_recognized_command(text), text)
        self.assertEqual(_recognized_command("MAA镜像状态"), "MAA镜像状态")
        self.assertIsNone(_recognized_command("MAA版本排行榜"))
        self.assertIsNone(_recognized_command("MAA下载器"))
        self.assertIsNone(_recognized_command("MAA镜像状态123"))

    def test_download_argument_parsing(self) -> None:
        self.assertEqual(_parse_download_arguments(""), ("stable", "win-x64"))
        self.assertEqual(
            _parse_download_arguments("公测 linux-x64-tar"),
            ("beta", "linux-x64-tar"),
        )
        self.assertEqual(
            _parse_download_arguments("macos"),
            ("stable", "macos"),
        )
        with self.assertRaises(ValueError):
            _parse_download_arguments("未知平台")

    def test_only_alpha_channel_requires_group_admin(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        event = self._group_event("MAA版本内测")
        require_role = AsyncMock(return_value="admin")
        with patch(
            "plugins.maa_download.commands.permissions.require_role",
            require_role,
        ):
            asyncio.run(_require_channel_permission(bot, event, "stable"))
            asyncio.run(_require_channel_permission(bot, event, "beta"))
            asyncio.run(_require_channel_permission(bot, event, "alpha"))
        require_role.assert_awaited_once_with(
            bot,
            user_id=456,
            minimum_role="admin",
            group_id=123,
        )

        with (
            patch(
                "plugins.maa_download.commands.permissions.require_role",
                AsyncMock(side_effect=PermissionDenied("此命令需要管理权限。")),
            ),
            self.assertRaisesRegex(PermissionDenied, "需要管理权限"),
        ):
            asyncio.run(_require_channel_permission(bot, event, "alpha"))

    def test_formatters_report_release_and_mirrored_asset(self) -> None:
        release = MaaReleaseClient._parse_release("stable", release_payload())
        asset = MaaReleaseClient.select_asset(release, "win-x64")
        assert asset is not None
        catalog = MirrorCatalog(
            "https://catalog.example/script",
            "2.6.40",
            (
                MirrorSource("https://fast.example/https://github.com", "美国"),
                MirrorSource("https://down.example/https://github.com", "其他"),
            ),
        )
        statuses = (
            MirrorStatus(
                "fast.example",
                "美国",
                "https://fast.example/https://github.com/release.zip",
                True,
                20,
                206,
            ),
            MirrorStatus(
                "down.example",
                "其他",
                "https://down.example/https://github.com/release.zip",
                False,
                50,
                503,
            ),
        )
        version_text = _format_release(release)
        download_text = _format_download(
            release,
            "win-x64",
            asset,
            catalog,
            statuses,
            3,
        )
        self.assertIn("v6.17.1", version_text)
        self.assertIn("新功能", version_text)
        self.assertIn("273_291_452", f"{asset.size:_}")
        self.assertIn("https://fast.example/https://github.com/", download_text)
        self.assertNotIn("https://down.example/", download_text)
        self.assertIn("发现 2 个｜实测 2 个", download_text)

    @staticmethod
    def _group_event(text: str) -> GroupMessageEvent:
        return GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 9_999,
                "time": 1,
                "data": {
                    "message_scene": "group",
                    "peer_id": 123,
                    "message_seq": 1,
                    "sender_id": 456,
                    "time": 1,
                    "segments": [
                        MessageSegment.mention(9_999).dump(),
                        MessageSegment.text(text).dump(),
                    ],
                },
            }
        )

    def test_command_rule_accepts_mention_and_respects_plugin_switch(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        event = self._group_event("MAA下载稳定 win-x64")
        state: dict[str, object] = {}
        with (
            patch(
                "plugins.maa_download.commands.response_blocks.allows_response",
                AsyncMock(return_value=True),
            ),
            patch(
                "plugins.maa_download.commands.plugin_settings.is_enabled",
                return_value=True,
            ),
        ):
            self.assertTrue(asyncio.run(maa_command_rule(bot, event, state)))
        self.assertEqual(state["maa_command"], "MAA下载稳定 win-x64")

        with (
            patch(
                "plugins.maa_download.commands.response_blocks.allows_response",
                AsyncMock(return_value=True),
            ),
            patch(
                "plugins.maa_download.commands.plugin_settings.is_enabled",
                return_value=False,
            ),
        ):
            self.assertFalse(asyncio.run(maa_command_rule(bot, event, {})))

    def test_reply_to_bot_is_addressed_command(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        event = self._group_event("MAA版本")
        event.original_message.clear()
        event.message.clear()
        event.reply = SimpleNamespace(sender_id=9_999)

        self.assertTrue(_mentions_bot(bot, event))

    def test_help_visibility_and_category(self) -> None:
        enabled = build_help_text(
            "member",
            management_entry=False,
            topic="MAA下载",
            enabled_plugins={"maa_download"},
        )
        disabled = build_help_text(
            "member",
            management_entry=False,
            topic="MAA下载",
            enabled_plugins=set(),
        )
        unauthorized = build_help_text(
            "guest",
            management_entry=False,
            topic="MAA下载",
            enabled_plugins={"maa_download"},
        )
        categories = build_help_text(
            "member",
            management_entry=False,
            enabled_plugins={"maa_download"},
        )
        self.assertIn("MAA版本", enabled)
        self.assertIn("MAA下载", enabled)
        self.assertIn("MAA镜像状态", enabled)
        self.assertIn("内测版需群管理员以上权限", enabled)
        self.assertNotIn("MAA版本", disabled)
        self.assertNotIn("MAA版本", unauthorized)
        self.assertIn("MAA下载（3 条）", categories)


if __name__ == "__main__":
    unittest.main()
