from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import nonebot


nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core import __plugin_meta__, runtime
from plugins.bot_core.plugin_settings import PLUGIN_LABELS, plugin_settings
from plugins.versions import PLUGIN_VERSIONS


ROOT = Path(__file__).resolve().parents[1]


class BotCoreLoadingTests(unittest.TestCase):
    def run_isolated(self, source: str) -> None:
        result = subprocess.run(
            [sys.executable, "-c", source], cwd=ROOT,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_core_and_web_import_without_loading_business_plugins(self) -> None:
        self.run_isolated('''
import asyncio
import sys
import tempfile
from pathlib import Path
import nonebot
with tempfile.TemporaryDirectory() as directory:
    nonebot.init(
        driver="~none", management_group_id=1000, owner_user_id=2000,
        message_database_path=Path(directory) / "core.sqlite3",
        codex_notify_database_path=Path(directory) / "notify.sqlite3",
        web_admin_public_url="", codex_notify_enabled=False,
    )
    core = nonebot.require("plugins.bot_core")
    from plugins.bot_core import database, permissions, web_admin
    assert "plugins.manager_suite" not in sys.modules
    assert "plugins.codex_notify" not in sys.modules
    assert nonebot.require("plugins.bot_core") is core
    driver = nonebot.get_driver()
    assert driver._lifespan._startup_funcs.count(core.runtime.start_web_admin) == 1
    assert driver._lifespan._shutdown_funcs.count(core.runtime.stop_web_admin) == 1
    async def check_lifecycle():
        await core.runtime.start_web_admin()
        assert database.store.path.is_file()
        await core.runtime.stop_web_admin()
    asyncio.run(check_lifecycle())
    assert "plugins.manager_suite" not in sys.modules
''')

    def test_business_plugins_can_load_before_the_core_is_explicitly_loaded(self) -> None:
        self.run_isolated('''
import nonebot
nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
from plugins.versions import PLUGIN_VERSIONS
for name in reversed(PLUGIN_VERSIONS):
    assert nonebot.require("plugins." + name) is not None, name
loaded = {plugin.name for plugin in nonebot.get_loaded_plugins()}
assert set(PLUGIN_VERSIONS) <= loaded, loaded
from plugins.bot_core import database, runtime
from plugins.manager_suite import management
assert management.store is database.store
assert management.plugin_config is database.plugin_config
assert nonebot.get_driver()._lifespan._startup_funcs.count(runtime.start_web_admin) == 1
''')

    def test_project_plugin_discovery_loads_the_core_once(self) -> None:
        self.run_isolated('''
import nonebot
nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
from plugins.versions import PLUGIN_VERSIONS
nonebot.load_from_toml("pyproject.toml")
loaded = {plugin.name for plugin in nonebot.get_loaded_plugins()}
assert set(PLUGIN_VERSIONS) <= loaded, loaded
from plugins.bot_core import runtime
assert nonebot.get_driver()._lifespan._startup_funcs.count(runtime.start_web_admin) == 1
''')

    def test_core_has_its_own_version_and_no_group_switch(self) -> None:
        self.assertEqual(__plugin_meta__.extra["version"], PLUGIN_VERSIONS["bot_core"])
        self.assertNotIn("bot_core", PLUGIN_LABELS)
        with self.assertRaises(ValueError):
            plugin_settings.resolve_plugin("bot_core")

    def test_previous_renderer_entry_points_share_the_same_implementation(self) -> None:
        from framework.messages import render_message as previous_message
        from framework.markdown import render_markdown_to_pngs as previous_renderer
        from plugins.bot_core.markdown import render_markdown_to_pngs
        from plugins.bot_core.messages import render_message
        from plugins.manager_suite.report_renderer import render_markdown_to_pngs as report_renderer

        self.assertIs(previous_message, render_message)
        self.assertIs(previous_renderer, render_markdown_to_pngs)
        self.assertIs(report_renderer, render_markdown_to_pngs)


class BotCoreLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_render_executor_closes_even_when_web_shutdown_fails(self) -> None:
        from plugins.bot_core import web_admin

        for error in (None, RuntimeError("stop failed")):
            with (
                self.subTest(error=error),
                patch.object(web_admin, "stop_web_admin", AsyncMock(side_effect=error)),
                patch.object(runtime, "RENDER_EXECUTOR") as executor,
            ):
                if error is None:
                    await runtime.stop_web_admin()
                else:
                    with self.assertRaises(RuntimeError):
                        await runtime.stop_web_admin()
                executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)

    async def test_shared_settings_initialize_before_web_starts(self) -> None:
        from plugins.bot_core import web_admin

        calls = Mock()
        for name in ("storage", "ai", "settings", "plugins", "blocks", "web"):
            calls.attach_mock(AsyncMock(), name)
        with (
            patch.object(runtime.store, "initialize", calls.storage),
            patch.object(runtime, "load_ai_settings", calls.ai),
            patch.object(runtime.runtime_settings, "load", calls.settings),
            patch.object(runtime.plugin_settings, "load", calls.plugins),
            patch.object(runtime.response_blocks, "initialize", calls.blocks),
            patch.object(web_admin, "start_web_admin", calls.web),
        ):
            await runtime.start_web_admin()
        self.assertEqual(
            [call[0] for call in calls.mock_calls],
            ["storage", "ai", "settings", "plugins", "blocks", "web"],
        )
