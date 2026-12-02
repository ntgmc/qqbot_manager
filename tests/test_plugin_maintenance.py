from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot

nonebot.init(
    driver="~none", management_group_id=1_000, owner_user_id=2_000,
    managed_group_ids={2_101, 2_102},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import Database
from plugins.bot_core.interaction import ConfigApplyError
from plugins.bot_core.plugin_settings import PluginSettings
from plugins.operator_guess import runtime as guess
from plugins.prts_difficulty import runtime as prts
from plugins.prts_difficulty.database import DifficultyDatabase
from plugins.prts_difficulty.service import DifficultyService


class PluginMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = Database(self.root / "manager.sqlite3")
        await self.database.initialize()
        self.settings = PluginSettings()
        self.enterContext(patch("plugins.bot_core.plugin_settings.store", self.database))
        for group_id in (2101, 2102, 2103):
            await self.settings.set_group_enabled(group_id=group_id, enabled=True, actor_id=2000)
            await self.settings.set_enabled(plugin="operator_guess", group_id=group_id, enabled=True, actor_id=2000)
        await self.settings.set_group_enabled(group_id=2103, enabled=False, actor_id=2000)

    async def test_batch_switch_persists_the_whole_selection_and_reloads_once(self) -> None:
        reload = AsyncMock()
        self.settings.register_reload("operator_guess", reload)
        await self.settings.set_many_enabled(
            plugin="operator_guess", group_ids={2101, 2102}, enabled=False, actor_id=2000,
        )
        reload.assert_awaited_once()
        self.assertFalse(self.settings.group_ids("operator_guess"))
        reloaded = PluginSettings()
        await reloaded.load()
        self.assertFalse(reloaded.group_ids("operator_guess"))
        rows = {row["group_id"]: row["enabled"] for row in await self.database.list_plugin_group_settings()
                if row["plugin"] == "operator_guess"}
        self.assertEqual(rows, {2101: 0, 2102: 0, 2103: 1})
        await self.settings.set_many_enabled(
            plugin="operator_guess", group_ids={2101, 2102}, enabled=True, actor_id=2000,
        )
        self.assertEqual(self.settings.group_ids("operator_guess"), {2101, 2102})
        self.assertEqual(reload.await_count, 2)

    async def test_batch_rejects_inactive_groups_before_saving_and_reports_reload_failure(self) -> None:
        for group_ids in ({2101, 2103}, set()):
            with self.assertRaises(ValueError):
                await self.settings.set_many_enabled(
                    plugin="operator_guess", group_ids=group_ids, enabled=False, actor_id=2000,
                )
        self.assertEqual(self.settings.group_ids("operator_guess"), {2101, 2102})
        with patch.object(self.database, "set_plugin_groups_enabled", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                await self.settings.set_many_enabled(
                    plugin="operator_guess", group_ids={2101, 2102}, enabled=False, actor_id=2000,
                )
        self.assertEqual(self.settings.group_ids("operator_guess"), {2101, 2102})
        self.settings.register_reload("operator_guess", AsyncMock(side_effect=RuntimeError("reload failed")))
        with self.assertRaises(ConfigApplyError):
            await self.settings.set_many_enabled(
                plugin="operator_guess", group_ids={2101, 2102}, enabled=False, actor_id=2000,
            )
        await self.settings.load()
        self.assertFalse(self.settings.group_ids("operator_guess"))

    async def test_disable_persists_for_active_and_inactive_groups_and_reloads_once(self) -> None:
        reload = AsyncMock()
        self.settings.register_reload("operator_guess", reload)
        self.assertEqual(await self.settings.maintain(plugin="operator_guess", action="disable", actor_id=2000), 0)
        reload.assert_awaited_once()
        self.assertEqual(self.settings.group_ids("operator_guess"), set())
        rows = await self.database.list_plugin_group_settings()
        self.assertTrue(all(not row["enabled"] for row in rows if row["plugin"] == "operator_guess"))
        reloaded = PluginSettings()
        await reloaded.load()
        await reloaded.set_group_enabled(group_id=2103, enabled=True, actor_id=2000)
        self.assertEqual(reloaded.group_ids("operator_guess"), set())
        self.assertEqual(reloaded.group_ids("manager_suite"), {2101, 2102, 2103})
        await reloaded.set_enabled(plugin="operator_guess", group_id=2101, enabled=True, actor_id=2000)
        self.assertEqual(reloaded.group_ids("operator_guess"), {2101})

    async def test_cleanup_requires_disabled_plugin_and_stops_before_deleting(self) -> None:
        events = []

        async def stop() -> None:
            self.assertFalse(self.settings.group_ids("operator_guess"))
            events.append("stop")

        async def cleanup() -> int:
            events.append("cleanup")
            return 123

        self.settings.register_reload("operator_guess", stop)
        self.settings.register_cache_cleanup("operator_guess", cleanup)
        with self.assertRaisesRegex(ValueError, "先在全部群停用"):
            await self.settings.maintain(plugin="operator_guess", action="clear_cache", actor_id=2000)
        self.assertEqual(events, [])
        self.assertEqual(await self.settings.maintain(plugin="operator_guess", action="disable_and_clear", actor_id=2000), 123)
        self.assertEqual(events, ["stop", "cleanup"])
        self.assertEqual(await self.settings.maintain(plugin="operator_guess", action="clear_cache", actor_id=2000), 123)

    async def test_clear_cache_also_disables_saved_selections_for_inactive_groups(self) -> None:
        self.settings.register_cache_cleanup("operator_guess", AsyncMock(return_value=0))
        for group_id in (2101, 2102):
            await self.settings.set_group_enabled(group_id=group_id, enabled=False, actor_id=2000)
        self.assertFalse(self.settings.group_ids("operator_guess"))
        await self.settings.maintain(plugin="operator_guess", action="clear_cache", actor_id=2000)
        await self.settings.set_group_enabled(group_id=2103, enabled=True, actor_id=2000)
        self.assertFalse(self.settings.group_ids("operator_guess"))

    async def test_invalid_operations_do_not_disable_plugins(self) -> None:
        for plugin, action in (("bot_core", "disable"), ("operator_guess", "unknown"), ("operator_guess", "disable_and_clear")):
            with self.subTest(plugin=plugin, action=action), self.assertRaises(ValueError):
                await self.settings.maintain(plugin=plugin, action=action, actor_id=2000)
        self.assertEqual(self.settings.group_ids("operator_guess"), {2101, 2102})

    async def test_failed_stop_prevents_cleanup_and_failed_cleanup_keeps_plugin_disabled(self) -> None:
        cleanup = AsyncMock(return_value=0)
        self.settings.register_cache_cleanup("operator_guess", cleanup)
        self.settings.register_reload("operator_guess", AsyncMock(side_effect=RuntimeError("stop failed")))
        with self.assertRaises(ConfigApplyError):
            await self.settings.maintain(plugin="operator_guess", action="disable_and_clear", actor_id=2000)
        cleanup.assert_not_awaited()
        self.assertFalse(self.settings.group_ids("operator_guess"))
        self.settings.register_reload("operator_guess", AsyncMock())
        cleanup.side_effect = OSError("disk error")
        with self.assertRaises(OSError):
            await self.settings.maintain(plugin="operator_guess", action="disable_and_clear", actor_id=2000)
        await self.settings.load()
        self.assertFalse(self.settings.group_ids("operator_guess"))
        cleanup.side_effect = None
        await self.settings.maintain(plugin="operator_guess", action="clear_cache", actor_id=2000)

    async def test_enable_waits_for_cache_cleanup_to_finish(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def cleanup() -> int:
            entered.set()
            await release.wait()
            return 0

        self.settings.register_cache_cleanup("operator_guess", cleanup)
        cleaning = asyncio.create_task(self.settings.maintain(plugin="operator_guess", action="disable_and_clear", actor_id=2000))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            enabling = asyncio.create_task(self.settings.set_enabled(plugin="operator_guess", group_id=2101, enabled=True, actor_id=2000))
            await asyncio.sleep(0)
            self.assertFalse(enabling.done())
            self.assertFalse(self.settings.group_ids("operator_guess"))
        finally:
            release.set()
            await cleaning
        await enabling
        self.assertEqual(self.settings.group_ids("operator_guess"), {2101})


class PluginCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = PluginSettings()
        self.settings._enabled = {}
        self.enterContext(patch.object(guess, "plugin_settings", self.settings))
        self.enterContext(patch.object(prts, "plugin_settings", self.settings))

    async def test_guess_removes_only_downloads_and_preserves_scores_and_aliases(self) -> None:
        directory = self.root / "guess"
        (directory / "images").mkdir(parents=True)
        cached = [directory / "catalog_snapshot.json", directory / "asset_inventory.json", directory / "catalog_snapshot.tmp", directory / "images" / "a.bin", directory / "images" / "b.tmp"]
        for path in cached:
            path.write_bytes(b"cached")
        saved = directory / "scores.sqlite3"
        saved.write_bytes(b"scores and aliases")
        (directory / "notes.txt").write_text("keep")
        warming = asyncio.create_task(asyncio.Event().wait())
        game = SimpleNamespace(shutdown=AsyncMock())
        client = SimpleNamespace(aclose=AsyncMock())
        with (
            patch.object(guess.plugin_config, "operator_guess_cache_directory", directory),
            patch.object(guess, "catalog_task", warming),
            patch.object(guess, "game_service", game),
            patch.object(guess, "http_client", client),
        ):
            self.assertEqual(await guess.clear_operator_guess_cache(), 6 * len(cached))
            self.assertTrue(warming.cancelled())
            game.shutdown.assert_awaited_once()
            client.aclose.assert_awaited_once()
            self.assertIsNone(guess.get_service())
            self.assertEqual(await guess.clear_operator_guess_cache(), 0)
        self.assertTrue(all(not path.exists() for path in cached))
        self.assertEqual(saved.read_bytes(), b"scores and aliases")
        self.assertEqual((directory / "notes.txt").read_text(), "keep")

    async def test_prts_deletes_cached_rows_and_metadata_and_shrinks_database(self) -> None:
        database = DifficultyDatabase(self.root / "prts.sqlite3")
        await database.initialize()
        await database.save_detail_cache(1, "hash", {"data": "x" * 1024 * 1024})
        await database.start_sync()
        with closing(sqlite3.connect(database.path)) as connection:
            connection.execute("INSERT INTO meta VALUES ('active_snapshot_id', '1')")
            connection.execute("INSERT INTO homeworks VALUES (1, 1, 's', 1, '{}')")
            connection.execute("INSERT INTO stage_scores VALUES (1, 's', 'normal', '{}')")
            connection.execute("INSERT INTO homework_operators VALUES (1, 1, 's', 1, 'name', '{}')")
            connection.commit()
        before = database.path.stat().st_size
        cache_names = ["prts_operators.json", "prts_operator_statistics.json", "prts_operator_releases.json", "prts_costs_old.json", "prts_map_example.json"]
        for name in cache_names:
            (self.root / name).write_bytes(b"cached")
        unrelated = self.root / "manager.sqlite3"
        unrelated.write_bytes(b"keep")
        service = DifficultyService(prts.plugin_config, database, AsyncMock(), self.root / "bundled.json", self.root / "prts_operators.json")
        refreshing = asyncio.create_task(asyncio.Event().wait())
        service._refresh_task = refreshing
        schedule = asyncio.create_task(asyncio.Event().wait())
        client = SimpleNamespace(aclose=AsyncMock())
        with (
            patch.object(prts, "database", database),
            patch.object(prts.plugin_config, "prts_difficulty_database_path", database.path),
            patch.object(prts, "difficulty_service", service),
            patch.object(prts, "schedule_task", schedule),
            patch.object(prts, "http_client", client),
        ):
            freed = await prts.clear_prts_cache()
            self.assertTrue(refreshing.cancelled())
            self.assertTrue(schedule.cancelled())
            self.assertIsNone(prts.get_service())
            client.aclose.assert_awaited_once()
            self.assertGreater(freed, 1024 * 1024)
            self.assertLess(database.path.stat().st_size, before)
            self.assertEqual(await prts.clear_prts_cache(), 0)
        with closing(sqlite3.connect(database.path)) as connection:
            for table in ("detail_cache", "homeworks", "homework_operators", "stage_scores", "meta", "sync_runs"):
                self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertTrue(all(not (self.root / name).exists() for name in cache_names))
        self.assertEqual(unrelated.read_bytes(), b"keep")
        await database.save_detail_cache(2, "new", {"new": True})
        self.assertEqual(await database.get_detail_cache(2, "new"), {"new": True})

    async def test_no_prts_database_is_not_created_by_cleanup(self) -> None:
        database = DifficultyDatabase(self.root / "absent.sqlite3")
        self.assertEqual(await database.clear_cache(), 0)
        self.assertFalse(database.path.exists())

    async def test_runtime_cleanup_refuses_enabled_plugins(self) -> None:
        self.settings._allowed = {2101}
        for plugin, cleanup in (("operator_guess", guess.clear_operator_guess_cache), ("prts_difficulty", prts.clear_prts_cache)):
            self.settings._enabled[plugin] = {2101}
            with self.subTest(plugin=plugin), self.assertRaisesRegex(ValueError, "先在全部群停用"):
                await cleanup()
