from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from framework import (
    FrameworkSettings,
    install_nonebot_framework,
    install_nonebot_framework_web,
    is_nonebot_framework_web_configured,
    nonebot_framework_runtime_mode,
)
from framework.limits import SQLiteRateLimiter
from framework.milky import MilkyBotService
from framework.storage import SQLiteStateStore


class DriverStub:
    def __init__(self, config: object | None = None) -> None:
        self.config = config or SimpleNamespace()
        self.startups = []
        self.shutdowns = []

    def on_startup(self, callback: object) -> None:
        self.startups.append(callback)

    def on_shutdown(self, callback: object) -> None:
        self.shutdowns.append(callback)


class FrameworkSettingsTests(unittest.TestCase):
    def test_reads_nonebot_and_environment_style_values(self) -> None:
        settings = FrameworkSettings.from_mapping(
            {
                "FRAMEWORK_OWNER_TOKEN": "t" * 32,
                "OWNER_USER_ID": "123",
                "SUPER_ADMIN_USER_IDS": "[456, 789]",
                "FRAMEWORK_DATABASE_PATH": "data/test-framework.sqlite3",
                "FRAMEWORK_WEB_HOST": "0.0.0.0",
                "FRAMEWORK_WEB_PORT": "9000",
            }
        )

        self.assertEqual(settings.owner_user_id, 123)
        self.assertEqual(settings.super_admin_user_ids, (456, 789))
        self.assertEqual(settings.database_path, Path("data/test-framework.sqlite3"))
        self.assertEqual(settings.web_host, "0.0.0.0")
        self.assertEqual(settings.web_port, 9000)

        nonebot_settings = FrameworkSettings.from_nonebot(
            DriverStub(
                SimpleNamespace(
                    framework_owner_token="n" * 32,
                    owner_user_id=321,
                    super_admin_user_ids={654},
                    framework_web_port=9001,
                )
            )
        )
        self.assertEqual(nonebot_settings.owner_user_id, 321)
        self.assertEqual(nonebot_settings.super_admin_user_ids, (654,))
        self.assertEqual(nonebot_settings.web_port, 9001)
        self.assertTrue(
            is_nonebot_framework_web_configured(
                DriverStub(
                    SimpleNamespace(framework_owner_token="n" * 32)
                )
            )
        )
        self.assertFalse(
            is_nonebot_framework_web_configured(DriverStub())
        )
        self.assertEqual(nonebot_framework_runtime_mode(DriverStub()), "off")
        self.assertEqual(
            nonebot_framework_runtime_mode(
                DriverStub(
                    SimpleNamespace(
                        framework_owner_token="n" * 32,
                        framework_runtime_mode="full",
                    )
                )
            ),
            "full",
        )
        self.assertEqual(
            nonebot_framework_runtime_mode(
                DriverStub(
                    SimpleNamespace(
                        framework_owner_token="n" * 32,
                        framework_runtime_mode="off",
                    )
                )
            ),
            "off",
        )
        with self.assertRaisesRegex(ValueError, "must be off, web, or full"):
            nonebot_framework_runtime_mode(
                DriverStub(
                    SimpleNamespace(
                        framework_owner_token="n" * 32,
                        framework_runtime_mode="invalid",
                    )
                )
            )
        with self.assertRaisesRegex(ValueError, "FRAMEWORK_OWNER_TOKEN is required"):
            nonebot_framework_runtime_mode(
                DriverStub(
                    SimpleNamespace(framework_runtime_mode="full")
                )
            )

        with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
            FrameworkSettings(owner_token="short", owner_user_id=123)


class FrameworkBootstrapTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_only_runtime_never_installs_message_entrypoint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings = FrameworkSettings(
                owner_token="w" * 32,
                owner_user_id=123,
                database_path=Path(directory) / "framework.sqlite3",
                web_port=0,
            )
            driver = DriverStub()
            with patch(
                "framework.bootstrap.install_nonebot_entrypoint",
            ) as install_entrypoint:
                runtime = install_nonebot_framework_web(
                    settings,
                    driver=driver,
                )

            install_entrypoint.assert_not_called()
            self.assertIs(runtime.manager.dispatcher.state_store, runtime.state_store)
            self.assertFalse(runtime.manager.dispatcher.services.has("milky"))
            self.assertEqual(len(driver.startups), 1)
            self.assertEqual(len(driver.shutdowns), 1)

            await driver.startups[0]()
            self.assertTrue(runtime.active)
            self.assertTrue(runtime.web_mount.active)

            await driver.shutdowns[0]()
            self.assertTrue(runtime.closed)
            self.assertFalse(runtime.active)
            await driver.shutdowns[0]()
            with self.assertRaises(sqlite3.ProgrammingError):
                await runtime.state_store.get("test", "key")

    async def test_installs_shared_runtime_and_closes_sqlite_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings = FrameworkSettings(
                owner_token="t" * 32,
                owner_user_id=123,
                super_admin_user_ids=(789, 456),
                database_path=Path(directory) / "framework.sqlite3",
                web_port=0,
            )
            driver = DriverStub()
            bridge = object()
            with patch(
                "framework.bootstrap.install_nonebot_entrypoint",
                return_value=bridge,
            ) as install_entrypoint:
                runtime = install_nonebot_framework(settings, driver=driver)

            self.assertIsInstance(runtime.state_store, SQLiteStateStore)
            self.assertIsInstance(runtime.limiter, SQLiteRateLimiter)
            self.assertIs(runtime.dispatcher.state_store, runtime.state_store)
            self.assertIs(runtime.manager.dispatcher, runtime.dispatcher)
            self.assertIsInstance(
                runtime.dispatcher.services.get("milky"),
                MilkyBotService,
            )
            publish_hook = runtime.manager.on_publish
            self.assertIsNotNone(publish_hook)
            assert publish_hook is not None
            self.assertIs(
                getattr(publish_hook, "__self__", None),
                runtime.scheduler,
            )
            self.assertIs(runtime.bridge, bridge)
            self.assertEqual(len(driver.startups), 1)
            self.assertEqual(len(driver.shutdowns), 1)
            resolver = install_entrypoint.call_args.kwargs["role_resolver"]
            self.assertEqual(resolver.owner_ids, frozenset({123}))
            self.assertEqual(resolver.super_admin_ids, frozenset({456, 789}))
            self.assertFalse(install_entrypoint.call_args.kwargs["lifecycle"])

            await driver.startups[0]()
            self.assertTrue(runtime.active)
            self.assertTrue(runtime.web_mount.active)
            self.assertTrue(runtime.scheduler.active)

            await driver.shutdowns[0]()
            self.assertTrue(runtime.closed)
            self.assertFalse(runtime.web_mount.active)
            self.assertFalse(runtime.scheduler.active)
            await driver.shutdowns[0]()
            with self.assertRaises(sqlite3.ProgrammingError):
                await runtime.state_store.get("test", "key")
