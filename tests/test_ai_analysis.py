from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import nonebot
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102}, recall_max_messages=100,
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.ai_settings import (
    describe_ai_settings,
    load_ai_settings,
    save_ai_settings,
)
from plugins.bot_core.config import Config, normalize_llm_base_url
from plugins.bot_core.database import Database
from plugins.bot_core.interaction import InputError
from plugins.manager_suite.llm_client import LLMClient, LLMResponseError
from plugins.bot_core.runtime_config import RuntimeSettings
from plugins.bot_core.web_admin import AccessTokens, SessionAccess, create_app


def configuration(**overrides) -> Config:
    return Config(
        management_group_id=1000, owner_user_id=2000,
        llm_api_key="test-key", llm_model="test-model", **overrides,
    )


class AIProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_protocols_use_correct_paths_auth_payloads_and_text(self) -> None:
        outputs = {
            "chat": {"choices": [{"message": {"content": [{"type": "text", "text": " report "}]}}]},
            "responses": {"status": "completed", "output": [
                {"type": "reasoning", "summary": []},
                {"type": "message", "content": [{"type": "output_text", "text": " report "}]},
            ]},
            "messages": {"stop_reason": "end_turn", "content": [
                {"type": "thinking", "thinking": "private"}, {"type": "text", "text": " report "},
            ]},
        }
        endpoints = {"chat": "chat/completions", "responses": "responses", "messages": "messages"}
        for protocol, output in outputs.items():
            for path, prefix in (
                ("", "/v1"), ("/v1/", "/v1"), ("/coding", "/coding/v1"),
                ("/coding/v1/responses", "/coding/v1"),
                ("/custom/messages", "/custom"),
                ("/messages/chat/completions", "/messages"),
            ):
                with self.subTest(protocol=protocol, path=path):
                    def handler(request: httpx.Request) -> httpx.Response:
                        self.assertEqual(request.url.path, f"{prefix}/{endpoints[protocol]}")
                        payload = json.loads(request.content)
                        self.assertEqual(payload["model"], "test-model")
                        if protocol == "messages":
                            self.assertEqual(request.headers["x-api-key"], "test-key")
                            self.assertEqual(request.headers["anthropic-version"], "2023-06-01")
                            self.assertNotIn("authorization", request.headers)
                            self.assertEqual(payload["system"], "system")
                            self.assertEqual(payload["messages"], [{"role": "user", "content": "user"}])
                            self.assertEqual(payload["max_tokens"], 321)
                        else:
                            self.assertEqual(request.headers["authorization"], "Bearer test-key")
                            self.assertNotIn("x-api-key", request.headers)
                            messages = payload["input" if protocol == "responses" else "messages"]
                            self.assertEqual(messages, [
                                {"role": "system", "content": "system"}, {"role": "user", "content": "user"},
                            ])
                            self.assertEqual(payload["max_output_tokens" if protocol == "responses" else "max_completion_tokens"], 321)
                            if protocol == "responses":
                                self.assertIs(payload["store"], False)
                        return httpx.Response(200, json=output)

                    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
                    with patch("plugins.manager_suite.llm_client.httpx.AsyncClient", return_value=client):
                        result = await LLMClient(configuration(
                            llm_protocol=protocol, llm_base_url=f"https://ai.example.com{path}"
                        ))._chat("system", "user", max_tokens=321)
                    self.assertEqual(result, "report")

    async def test_legacy_chat_token_parameter_is_retried_only_when_rejected(self) -> None:
        for message, expected_calls in (
            ("Unsupported parameter: max_completion_tokens", 2),
            ("max_completion_tokens exceeds model limit", 1),
            ("Invalid model", 1),
        ):
            with self.subTest(message=message):
                payloads = []

                def handler(request: httpx.Request) -> httpx.Response:
                    payloads.append(json.loads(request.content))
                    if len(payloads) == 1:
                        return httpx.Response(400, json={"error": {"message": message}})
                    self.assertEqual(payloads[-1]["max_tokens"], 321)
                    self.assertNotIn("max_completion_tokens", payloads[-1])
                    return httpx.Response(200, json={"choices": [{"message": {"content": "report"}}]})

                client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
                with patch("plugins.manager_suite.llm_client.httpx.AsyncClient", return_value=client):
                    if expected_calls == 2:
                        self.assertEqual(await LLMClient(configuration())._chat("system", "user", max_tokens=321), "report")
                    else:
                        with self.assertRaises(LLMResponseError):
                            await LLMClient(configuration())._chat("system", "user", max_tokens=321)
                self.assertEqual(len(payloads), expected_calls)

    async def test_truncated_and_mismatched_outputs_are_rejected(self) -> None:
        for protocol, output in (
            ("chat", {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}),
            ("responses", {"status": "incomplete", "output_text": "partial"}),
            ("messages", {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "partial"}]}),
            ("responses", {"status": "failed", "output": []}),
            ("chat", {"content": [{"type": "text", "text": "wrong protocol"}]}),
            ("responses", {"choices": []}),
            ("messages", None),
        ):
            with self.subTest(protocol=protocol, output=output):
                client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=output)))
                with patch("plugins.manager_suite.llm_client.httpx.AsyncClient", return_value=client):
                    with self.assertRaises(LLMResponseError):
                        await LLMClient(configuration(llm_protocol=protocol))._chat("system", "user")


class AISettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Database(Path(directory) / "ai.sqlite3")
        await self.database.initialize()
        self.enterContext(patch("plugins.bot_core.ai_settings.store", self.database))
        self.config = configuration()
        self.payload = {
            "protocol": "responses", "base_url": "https://ai.example.com/coding",
            "model": "runtime-model", "api_key": "runtime-key",
        }

    async def test_save_reload_keep_and_clear_key(self) -> None:
        client = LLMClient(self.config)
        await save_ai_settings(self.config, self.payload, actor_id=2000)
        self.assertEqual(client.config.llm_protocol, "responses")
        self.assertEqual(client.config.llm_base_url, "https://ai.example.com/coding/v1")
        restored = configuration()
        await load_ai_settings(restored)
        self.assertEqual(restored.llm_model, "runtime-model")
        self.assertEqual(restored.llm_api_key.get_secret_value(), "runtime-key")
        await save_ai_settings(self.config, {**self.payload, "api_key": "", "protocol": "messages"}, actor_id=2000)
        self.assertEqual(self.config.llm_api_key.get_secret_value(), "runtime-key")
        self.assertNotIn("runtime-key", json.dumps(describe_ai_settings(self.config)))
        settings = RuntimeSettings()
        settings.register("manager", self.config)
        with patch("plugins.bot_core.runtime_config.store", self.database):
            self.assertNotIn("runtime-key", await settings.describe())
        await save_ai_settings(self.config, {**self.payload, "api_key": "", "clear_key": True}, actor_id=2000)
        self.assertFalse(client.configured)
        await load_ai_settings(restored)
        self.assertIsNone(restored.llm_api_key)

    async def test_invalid_settings_and_write_failure_preserve_current_config(self) -> None:
        invalid = [
            {"protocol": "unknown"}, {"base_url": "http://remote.example.com"},
            {"base_url": "https://user:secret@ai.example.com"},
            {"base_url": "https://ai.example.com?key=secret"},
            {"base_url": "https://ai.example.com#secret"}, {"base_url": "https://ai.example.com:bad"},
            {"base_url": "https://secret：key@ai.example.com"},
            {"base_url": "https://[secret"}, {"base_url": "https://ai example.com"},
            {"api_key": "secret key"}, {"api_key": "secret\nkey"},
            {"model": "x" * 151}, {"clear_key": "true"}, {"protocol": None},
        ]
        before = self.config.model_dump()
        for override in invalid:
            with self.subTest(override=override), self.assertRaises(InputError) as caught:
                await save_ai_settings(self.config, {**self.payload, **override}, actor_id=2000)
            self.assertNotIn("secret", str(caught.exception))
            self.assertEqual(self.config.model_dump(), before)
        self.assertEqual(await self.database.list_runtime_settings(), [])
        with patch.object(self.database, "set_runtime_setting", AsyncMock(side_effect=RuntimeError("write failed"))):
            with self.assertRaises(RuntimeError):
                await save_ai_settings(self.config, self.payload, actor_id=2000)
        self.assertEqual(self.config.model_dump(), before)
        self.assertEqual(normalize_llm_base_url("http://127.0.0.1:9000"), "http://127.0.0.1:9000/v1")

    async def test_http_settings_permissions_validation_and_audit(self) -> None:
        tokens = AccessTokens(link_ttl=10, session_ttl=20)
        async with TestClient(TestServer(create_app()), cookie_jar=CookieJar(unsafe=True)) as client:
            origin = str(client.make_url("")).rstrip("/")
            self.config.web_admin_public_url = origin

            async def access(session):
                return SessionAccess(None, "owner" if session.actor_id == 2000 else "super_admin", {})

            with (
                patch("plugins.bot_core.web_admin.plugin_config", self.config),
                patch("plugins.bot_core.web_admin.store", self.database),
                patch("plugins.bot_core.web_admin.access_tokens", tokens),
                patch("plugins.bot_core.web_admin._session_access", side_effect=access),
            ):
                unauthenticated = await client.get("/api/ai-settings")
                self.assertEqual(unauthenticated.status, 401)
                for actor, expected in ((2000, 200), (2001, 403)):
                    login = await client.post("/api/session", json={"token": tokens.issue(99, actor)}, headers={"Origin": origin})
                    self.assertEqual(login.status, 200)
                    response = await client.get("/api/ai-settings")
                    self.assertEqual(response.status, expected)
                    response = await client.post("/api/ai-settings", json=self.payload, headers={"Origin": origin})
                    self.assertEqual(response.status, expected)
                    self.assertNotIn("runtime-key", await response.text())
                    if actor == 2000:
                        self.assertIs((await response.json())["has_key"], True)
                        bad = await client.post("/api/ai-settings", json={**self.payload, "api_key": "secret key"}, headers={"Origin": origin})
                        self.assertEqual(bad.status, 400)
                        self.assertNotIn("secret", await bad.text())
                        csrf = await client.post("/api/ai-settings", json=self.payload, headers={"Origin": "https://other.example.com"})
                        self.assertEqual(csrf.status, 403)
                        preview = await client.get("/api/ai-settings?preview_role=super_admin")
                        self.assertEqual(preview.status, 403)
                        preview_write = await client.post("/api/ai-settings?preview_role=super_admin", json=self.payload, headers={"Origin": origin})
                        self.assertEqual(preview_write.status, 403)
                audits = await self.database.list_audit_logs(limit=10)
                self.assertEqual([row["action"] for row in audits], ["web_ai_settings"])
                self.assertNotIn("runtime-key", json.dumps(audits))


if __name__ == "__main__":
    unittest.main()
