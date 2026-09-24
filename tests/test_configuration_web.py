from __future__ import annotations

import unittest
from types import SimpleNamespace

from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer

from framework import (
    ChatKind,
    CommandManager,
    CommandRegistry,
    Dispatcher,
    MemoryStateStore,
    RevisionConflict,
    Role,
    StandardEvent,
)
from framework.configuration import CommandConfig
from framework.web import (
    FrameworkWebAPI,
    bearer_token_authorizer,
    install_nonebot_web,
)


def _document(*, name: str = "hello", source: str | None = None) -> dict[str, object]:
    return {
        "name": name,
        "pattern": "hello",
        "source": source
        or "async def run(ctx):\n    return 'executed'",
        "order": 1,
        "regex": False,
        "minimum_role": Role.MEMBER.value,
        "default_reply_target": {"kind": "current_chat", "target_id": None},
        "rate_limit": {
            "interval_seconds": 0,
            "windows": [],
            "key": "{command}:{chat_id}",
        },
    }


class CommandConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_drafts_publish_and_reload_runtime_registry(self) -> None:
        store = MemoryStateStore()
        registry = CommandRegistry()
        manager = CommandManager(
            Dispatcher(registry, state_store=store),
        )

        draft = await manager.save_draft(_document(), expected_revision=0)
        self.assertEqual(draft.revision, 1)
        self.assertIsNone(registry.get("hello"))

        published = await manager.publish(expected_revision=draft.revision)
        self.assertEqual(published.revision, 2)
        self.assertIsNotNone(registry.get("hello"))

        reloaded_registry = CommandRegistry()
        reloaded = CommandManager(
            Dispatcher(reloaded_registry, state_store=store),
        )
        snapshot = await reloaded.load()
        self.assertEqual(snapshot.published[0].name, "hello")
        self.assertIsNotNone(reloaded_registry.get("hello"))

        with self.assertRaises(RevisionConflict):
            await manager.save_draft(_document(), expected_revision=1)

    async def test_reorder_updates_every_draft_atomically(self) -> None:
        manager = CommandManager(Dispatcher(CommandRegistry()))
        first = await manager.save_draft(_document(), expected_revision=0)
        second_document = _document(name="second")
        second_document["pattern"] = "second"
        second_document["order"] = 2
        second = await manager.save_draft(
            second_document,
            expected_revision=first.revision,
        )

        reordered = await manager.reorder(
            ["second", "hello"],
            expected_revision=second.revision,
        )

        self.assertEqual(
            [(command.name, command.order) for command in reordered.drafts],
            [("second", 0), ("hello", 1)],
        )

    async def test_config_round_trip_preserves_nested_limits_and_target(self) -> None:
        document = _document()
        document.update(
            {
                "default_reply_target": {"kind": "group", "target_id": 123},
                "rate_limit": {
                    "interval_seconds": 2,
                    "windows": [{"max_calls": 2, "seconds": 60}],
                    "key": "group:{group_id}",
                },
                "event_kinds": ["timer"],
                "timer": {
                    "interval_seconds": 60,
                    "initial_delay_seconds": 5,
                    "bot_id": 99,
                    "event_text": "hello",
                    "target_group_id": 123,
                },
            }
        )
        config = CommandConfig.from_mapping(document)
        restored = CommandConfig.from_mapping(config.to_mapping())

        self.assertEqual(restored.default_reply_target.target_id, 123)
        self.assertEqual(restored.rate_limit.interval_seconds, 2)
        self.assertEqual(restored.rate_limit.windows[0].max_calls, 2)
        self.assertEqual(restored.rate_limit.key, "group:{group_id}")
        self.assertIsNotNone(restored.timer)
        assert restored.timer is not None
        self.assertEqual(restored.timer.target_group_id, 123)

        document["timer"] = {
            "interval_seconds": float("inf"),
            "bot_id": 99,
            "event_text": "hello",
        }
        with self.assertRaisesRegex(ValueError, "must be finite"):
            CommandConfig.from_mapping(document)


class FrameworkWebAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.manager = CommandManager(Dispatcher(CommandRegistry()))
        self.api = FrameworkWebAPI(
            self.manager,
            lambda request: request.headers.get("X-Owner") == "yes",
        )
        self.client = TestClient(TestServer(self.api.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_owner_only_edit_publish_validate_and_execute(self) -> None:
        denied = await self.client.get("/api/commands")
        self.assertEqual(denied.status, 403)

        document = _document()
        saved = await self.client.put(
            "/api/commands/hello",
            json={**document, "expected_revision": 0},
            headers={"X-Owner": "yes"},
        )
        self.assertEqual(saved.status, 200)
        saved_payload = await saved.json()
        self.assertEqual(saved_payload["revision"], 1)

        bad = await self.client.post(
            "/api/commands/hello/validate",
            json={
                **document,
                "source": "async def run(ctx)\n    pass",
            },
            headers={"X-Owner": "yes"},
        )
        self.assertEqual(bad.status, 400)
        self.assertFalse((await bad.json())["valid"])

        published = await self.client.post(
            "/api/commands/publish",
            json={"expected_revision": 1},
            headers={"X-Owner": "yes"},
        )
        self.assertEqual(published.status, 200)
        self.assertEqual((await published.json())["revision"], 2)

        executed = await self.client.post(
            "/api/commands/execute",
            json={
                "name": "hello",
                "event": {
                    "kind": "message",
                    "text": "hello",
                    "bot_id": 99,
                    "actor_id": 10,
                    "chat_id": 10,
                    "chat_kind": ChatKind.PRIVATE.value,
                },
            },
            headers={"X-Owner": "yes"},
        )
        self.assertEqual(executed.status, 200)
        payload = await executed.json()
        self.assertEqual(payload["status"], "executed")
        self.assertEqual(payload["result"], "executed")

    async def test_editor_page_is_available_without_api_authorization(self) -> None:
        response = await self.client.get("/")

        self.assertEqual(response.status, 200)
        text = await response.text()
        self.assertIn("命令顺序", text)
        self.assertIn("async def run(ctx)", text)
        self.assertIn("定时间隔", text)
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")


class NoneBotWebMountTests(unittest.IsolatedAsyncioTestCase):
    async def test_bearer_owner_auth_and_nonebot_lifecycle_mount(self) -> None:
        class DriverStub:
            def __init__(self) -> None:
                self.startups = []
                self.shutdowns = []

            def on_startup(self, callback: object) -> None:
                self.startups.append(callback)

            def on_shutdown(self, callback: object) -> None:
                self.shutdowns.append(callback)

        manager = CommandManager(Dispatcher(CommandRegistry()))
        api = FrameworkWebAPI(manager, bearer_token_authorizer("owner-secret"))
        driver = DriverStub()
        mount = install_nonebot_web(
            api,
            driver=driver,
            host="127.0.0.1",
            port=0,
        )

        self.assertFalse(mount.active)
        await driver.startups[0]()
        self.assertTrue(mount.active)
        async with ClientSession() as session:
            async with session.get(
                f"http://127.0.0.1:{mount.bound_port}/api/commands",
                headers={"Authorization": "Bearer owner-secret"},
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual((await response.json())["revision"], 0)
        rejected = bearer_token_authorizer("owner-secret")(
            SimpleNamespace(headers={"Authorization": "Bearer wrong"})
        )
        self.assertFalse(rejected)

        await driver.shutdowns[0]()
        self.assertFalse(mount.active)
