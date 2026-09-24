from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from base64 import b64decode
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot
from PIL import Image


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
    recall_max_messages=100,
)

from nonebot.adapters.milky.message import Message, MessageSegment

from plugins.manager_suite.database import (
    MIGRATION_V3,
    MIGRATION_V7,
    MIGRATION_V13,
    MIGRATION_V18,
    Database,
)
from plugins.manager_suite.interaction import (
    COMMAND_SPECS,
    CommandContext,
    InputError,
    parse_flat_command,
)
from plugins.manager_suite.management import (
    consume_qa_conversation,
    handle_global_qa,
    handle_qa,
    qa_conversations,
)
from plugins.manager_suite import qa
from plugins.manager_suite.qa import (
    build_qa_message,
    image_filenames,
    match_entry,
    normalize_qa_text,
    qa_trigger_will_respond,
    save_uploaded_images,
    validate_qa_payload,
)
from plugins.manager_suite.qa import handle_qa_trigger
from plugins.manager_suite.utils import bot_command_handled, mark_bot_command_handled


class QAMatchingTests(unittest.TestCase):
    def test_normalization_and_matching_priority(self) -> None:
        self.assertEqual(normalize_qa_text("  Ｈｅｌｌｏ\n世界  "), "hello 世界")
        entries = [
            {
                "id": 1,
                "match_mode": "fuzzy",
                "normalized_question": "天气",
                "question": "天气",
            },
            {
                "id": 2,
                "match_mode": "regex",
                "normalized_question": "天气.*吗",
                "question": "天气.*吗",
            },
            {
                "id": 3,
                "match_mode": "exact",
                "normalized_question": "今天天气吗",
                "question": "今天天气吗",
            },
        ]
        self.assertEqual(match_entry(entries, "今天天气吗")["id"], 3)
        self.assertEqual(match_entry(entries, "今天天气好吗")["id"], 2)
        self.assertEqual(match_entry(entries, "今天的天气预报")["id"], 1)

    def test_longest_fuzzy_question_wins(self) -> None:
        entries = [
            {"id": 8, "match_mode": "fuzzy", "normalized_question": "天气"},
            {"id": 9, "match_mode": "fuzzy", "normalized_question": "今天的天气"},
        ]
        self.assertEqual(match_entry(entries, "请问今天的天气如何")["id"], 9)

    def test_payload_validation(self) -> None:
        self.assertEqual(
            validate_qa_payload(
                match_mode="exact",
                question="问题",
                answer_text="答案",
                image_count=0,
            )[0],
            "exact",
        )
        with self.assertRaisesRegex(InputError, "正则表达式无效"):
            validate_qa_payload(
                match_mode="regex",
                question="[",
                answer_text="答案",
                image_count=0,
            )
        with self.assertRaisesRegex(InputError, "文字或图片"):
            validate_qa_payload(
                match_mode="exact",
                question="问题",
                answer_text="",
                image_count=0,
            )
        with self.assertRaisesRegex(InputError, "高风险"):
            validate_qa_payload(
                match_mode="regex",
                question="(a+)+$",
                answer_text="答案",
                image_count=0,
            )

    def test_message_rendering_skips_missing_images(self) -> None:
        message = build_qa_message(
            {
                "id": 1,
                "answer_text": "答案",
                "answer_images_json": json.dumps(["missing.png"]),
            }
        )
        self.assertEqual(str(message), "答案")
        self.assertEqual(image_filenames("[]"), [])

    def test_message_rendering_embeds_saved_images(self) -> None:
        image_bytes = b"png-bytes"
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "answer.png"
            image_path.write_bytes(image_bytes)
            from plugins.manager_suite import qa

            with patch.object(
                qa.plugin_config,
                "qa_image_directory",
                Path(directory),
            ):
                message = build_qa_message(
                    {
                        "id": 2,
                        "answer_text": "答案",
                        "answer_images_json": json.dumps([image_path.name]),
                    }
                )

        self.assertEqual([segment.type for segment in message], ["text", "image"])
        uri = str(message[1].data["uri"])
        self.assertTrue(uri.startswith("base64://"))
        self.assertEqual(b64decode(uri.removeprefix("base64://")), image_bytes)

    def test_message_rendering_preserves_mixed_content_order(self) -> None:
        image_bytes = b"mixed-image"
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "mixed.png"
            image_path.write_bytes(image_bytes)
            from plugins.manager_suite import qa

            with patch.object(
                qa.plugin_config,
                "qa_image_directory",
                Path(directory),
            ):
                message = build_qa_message(
                    {
                        "id": 3,
                        "answer_text": "前半后半",
                        "answer_images_json": json.dumps([image_path.name]),
                        "answer_content_json": json.dumps(
                            [
                                {"type": "text", "text": "前半"},
                                {"type": "image", "filename": image_path.name},
                                {"type": "text", "text": "后半"},
                            ]
                        ),
                    }
                )

        self.assertEqual(
            [segment.type for segment in message],
            ["text", "image", "text"],
        )
        self.assertEqual(message[0].data["text"], "前半")
        self.assertEqual(message[2].data["text"], "后半")
        self.assertEqual(
            b64decode(str(message[1].data["uri"]).removeprefix("base64://")),
            image_bytes,
        )

    def test_uploaded_image_is_saved_with_generated_filename(self) -> None:
        output = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(output, format="PNG")
        image_bytes = output.getvalue()

        class FakeResponse:
            headers = {"content-type": "image/png"}

            def raise_for_status(self) -> None:
                return None

            async def aiter_bytes(self, _chunk_size: int):
                yield image_bytes

        class FakeStream:
            async def __aenter__(self):
                return FakeResponse()

            async def __aexit__(self, *_args):
                return None

        class FakeClient:
            def __init__(self, *_args, **_kwargs):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def stream(self, *_args, **_kwargs):
                return FakeStream()

        with tempfile.TemporaryDirectory() as directory:
            event = SimpleNamespace(
                original_message=Message.from_elements(
                    [
                        {
                            "type": "image",
                            "data": {
                                "resource_id": "resource-1",
                                "temp_url": "https://example.test/image.png",
                                "width": 1,
                                "height": 1,
                                "sub_type": "normal",
                            },
                        }
                    ]
                )
            )
            from plugins.manager_suite import qa

            with (
                patch.object(qa.plugin_config, "qa_image_directory", Path(directory)),
                patch("plugins.manager_suite.qa.httpx.AsyncClient", FakeClient),
            ):
                filenames = __import__("asyncio").run(save_uploaded_images(SimpleNamespace(), event))
                self.assertEqual(len(filenames), 1)
                saved = Path(directory) / filenames[0]
                self.assertTrue(saved.is_file())
                self.assertEqual(saved.read_bytes(), image_bytes)
                qa.cleanup_image_filenames(filenames)
                self.assertFalse(saved.exists())


class QACommandParserTests(unittest.TestCase):
    def test_new_specs_and_scopes(self) -> None:
        specs = {(spec.word, spec.scope): spec for spec in COMMAND_SPECS}
        self.assertEqual(specs[("问答", "group")].minimum_role, "admin")
        self.assertEqual(specs[("全局问答", "global")].minimum_role, "super_admin")
        local = parse_flat_command(
            "问答 加 精确 A => B",
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        self.assertEqual(local.action, "问答")
        global_command = parse_flat_command(
            "全局问答 加 精确 A => B",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        self.assertEqual(global_command.action, "全局问答")
        for text in ("问答 加", "问答加"):
            command = parse_flat_command(
                text,
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            )
            self.assertEqual(command.action, "问答")
            self.assertEqual(command.arguments, "加")
        for text in ("全局问答 加", "全局问答加"):
            command = parse_flat_command(
                text,
                chat_group_id=1000,
                management_group_id=1000,
                managed_group_ids={2101},
            )
            self.assertEqual(command.action, "全局问答")
            self.assertEqual(command.arguments, "加")
        self.assertIsNone(
            parse_flat_command(
                "状态123",
                chat_group_id=2101,
                management_group_id=1000,
                managed_group_ids={2101},
            )
        )


class QAManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "test.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        qa_conversations.clear_all()
        self.temp_directory.cleanup()

    @staticmethod
    def context(
        command_text: str,
        operation_id: str,
        *,
        actor_role: str = "owner",
    ) -> CommandContext:
        parsed = parse_flat_command(
            command_text,
            chat_group_id=2101,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert parsed not in {None, "confirm"}
        return CommandContext(
            bot_id=9999,
            chat_group_id=2101,
            actor_id=2000,
            actor_role=actor_role,
            command=parsed,
            target_group_id=2101,
            operation_id=operation_id,
        )

    async def test_group_admin_can_set_access_modes_with_compact_boundary(self) -> None:
        event = SimpleNamespace(original_message=Message())
        bot = SimpleNamespace()
        from plugins.manager_suite import management

        with (
            patch.object(management, "store", self.database),
            patch.object(
                management.permissions,
                "require_role",
                new=AsyncMock(),
            ) as require_role,
        ):
            closed = await handle_qa(
                bot,
                event,
                self.context(
                    "问答 权限 关闭",
                    "QA-PERMISSION-CLOSED",
                    actor_role="admin",
                ),
            )
            self.assertIn("设为关闭", closed)
            self.assertEqual(
                (await self.database.get_qa_group_setting(2101))["access_mode"],
                "disabled",
            )

            manager_only = await handle_qa(
                bot,
                event,
                self.context(
                    "问答权限 仅管理",
                    "QA-PERMISSION-MANAGER",
                    actor_role="admin",
                ),
            )
            self.assertIn("设为仅管理", manager_only)
            setting = await self.database.get_qa_group_setting(2101)
            self.assertEqual(setting["access_mode"], "manager")
            self.assertEqual(setting["restricted_message"], "仅管理可用。")

            await handle_qa(
                bot,
                event,
                self.context(
                    "问答 权限 全员",
                    "QA-PERMISSION-ALL",
                    actor_role="admin",
                ),
            )
            with self.assertRaises(InputError):
                await handle_qa(
                    bot,
                    event,
                    self.context(
                        "问答权限关闭",
                        "QA-PERMISSION-AMBIGUOUS",
                        actor_role="admin",
                    ),
                )

        self.assertEqual(
            (await self.database.get_qa_group_setting(2101))["access_mode"],
            "all",
        )
        self.assertEqual(require_role.await_count, 3)
        for awaited in require_role.await_args_list:
            self.assertEqual(awaited.kwargs["minimum_role"], "admin")
            self.assertEqual(awaited.kwargs["group_id"], 2101)

    async def test_partial_updates_preserve_the_other_side(self) -> None:
        entry_id = await self.database.add_qa_entry(
            scope_type="group",
            scope_id=2101,
            match_mode="exact",
            question="旧问题",
            normalized_question="旧问题",
            answer_text="旧答案",
            answer_images_json=json.dumps(["keep.png"]),
            actor_id=2000,
        )
        event = SimpleNamespace(original_message=Message())
        bot = SimpleNamespace()
        from plugins.manager_suite import management

        with (
            patch.object(management, "store", self.database),
            patch.object(management, "save_uploaded_images", new=AsyncMock()) as save,
            patch.object(management, "cleanup_image_filenames") as cleanup,
        ):
            await handle_qa(
                bot,
                event,
                self.context(
                    f"问答 改问 {entry_id} 新问题",
                    "QA-QUESTION",
                ),
            )
            save.assert_not_awaited()
            cleanup.assert_not_called()

        question_updated = await self.database.get_qa_entry(entry_id)
        assert question_updated is not None
        self.assertEqual(question_updated["match_mode"], "exact")
        self.assertEqual(question_updated["question"], "新问题")
        self.assertEqual(question_updated["answer_text"], "旧答案")
        self.assertEqual(
            json.loads(question_updated["answer_images_json"]),
            ["keep.png"],
        )

        with (
            patch.object(management, "store", self.database),
            patch.object(management, "save_uploaded_images", new=AsyncMock()) as save,
            patch.object(management, "cleanup_image_filenames") as cleanup,
        ):
            await handle_qa(
                bot,
                event,
                self.context(
                    f"问答 改答 {entry_id} 新答案",
                    "QA-ANSWER",
                ),
            )
            save.assert_not_awaited()
            cleanup.assert_not_called()

        answer_updated = await self.database.get_qa_entry(entry_id)
        assert answer_updated is not None
        self.assertEqual(answer_updated["match_mode"], "exact")
        self.assertEqual(answer_updated["question"], "新问题")
        self.assertEqual(answer_updated["answer_text"], "新答案")
        self.assertEqual(
            json.loads(answer_updated["answer_images_json"]),
            ["keep.png"],
        )

        image_event = SimpleNamespace(
            original_message=Message([MessageSegment.image(raw=b"new-image")])
        )
        with (
            patch.object(management, "store", self.database),
            patch.object(
                management,
                "save_uploaded_images",
                new=AsyncMock(return_value=["replacement.png"]),
            ) as save,
            patch.object(management, "cleanup_image_filenames") as cleanup,
        ):
            await handle_qa(
                bot,
                image_event,
                self.context(
                    f"问答 改答 {entry_id} 带新图的答案",
                    "QA-ANSWER-IMAGE",
                ),
            )
            save.assert_awaited_once_with(bot, image_event)
            cleanup.assert_called_once_with(["keep.png"])

        image_updated = await self.database.get_qa_entry(entry_id)
        assert image_updated is not None
        self.assertEqual(image_updated["question"], "新问题")
        self.assertEqual(image_updated["answer_text"], "带新图的答案")
        self.assertEqual(
            json.loads(image_updated["answer_images_json"]),
            ["replacement.png"],
        )

        with (
            patch.object(management, "store", self.database),
            patch.object(
                management,
                "save_uploaded_images",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(management, "cleanup_image_filenames"),
        ):
            await handle_qa(
                bot,
                event,
                self.context(
                    f"问答 改 {entry_id} 模糊 完整问题 => 完整答案",
                    "QA-FULL",
                ),
            )

        fully_updated = await self.database.get_qa_entry(entry_id)
        assert fully_updated is not None
        self.assertEqual(fully_updated["match_mode"], "fuzzy")
        self.assertEqual(fully_updated["question"], "完整问题")
        self.assertEqual(fully_updated["answer_text"], "完整答案")

    async def test_global_answer_update_uses_the_same_partial_update_path(self) -> None:
        primary = await self.database.get_primary_management_group()
        entry_id = await self.database.add_qa_entry(
            scope_type="management_group",
            scope_id=int(primary["id"]),
            match_mode="fuzzy",
            question="全局问题",
            normalized_question="全局问题",
            answer_text="旧全局答案",
            answer_images_json="[]",
            actor_id=2000,
        )
        parsed = parse_flat_command(
            f"全局问答 改答 {entry_id} 新全局答案",
            chat_group_id=1000,
            management_group_id=1000,
            managed_group_ids={2101},
        )
        assert parsed not in {None, "confirm"}
        context = CommandContext(
            bot_id=9999,
            chat_group_id=1000,
            actor_id=2000,
            actor_role="owner",
            command=parsed,
            target_group_id=None,
            operation_id="QA-GLOBAL-ANSWER",
        )
        event = SimpleNamespace(original_message=Message())
        bot = SimpleNamespace()
        from plugins.manager_suite import management

        with (
            patch.object(management, "store", self.database),
            patch.object(
                management,
                "save_uploaded_images",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(management, "cleanup_image_filenames"),
        ):
            await handle_global_qa(bot, event, context)

        updated = await self.database.get_qa_entry(entry_id)
        assert updated is not None
        self.assertEqual(updated["match_mode"], "fuzzy")
        self.assertEqual(updated["question"], "全局问题")
        self.assertEqual(updated["answer_text"], "新全局答案")

    async def test_conversational_add_preserves_cross_message_order(self) -> None:
        def text_event(text: str) -> SimpleNamespace:
            return SimpleNamespace(
                original_message=Message([MessageSegment.text(text)]),
                get_plaintext=lambda: text,
            )

        image_event = SimpleNamespace(
            original_message=Message([MessageSegment.image(raw=b"incoming")]),
            get_plaintext=lambda: "",
        )
        bot = SimpleNamespace(self_id="9999")
        from plugins.manager_suite import management

        with (
            patch.object(management, "store", self.database),
            patch.object(
                management,
                "save_uploaded_images",
                new=AsyncMock(side_effect=[[], ["mixed.png"], []]),
            ),
        ):
            started = await handle_qa(
                bot,
                text_event(""),
                self.context("问答 加", "QA-CONVERSATION"),
            )
            self.assertIn("匹配模式", started)
            mode_event = text_event("精确")
            self.assertIn(
                "问题文本",
                await consume_qa_conversation(
                    bot,
                    mode_event,
                    chat_group_id=2101,
                    actor_id=2000,
                ),
            )
            self.assertTrue(bot_command_handled(mode_event))
            self.assertIn(
                "分次发送",
                await consume_qa_conversation(
                    bot,
                    text_event("混排问题"),
                    chat_group_id=2101,
                    actor_id=2000,
                ),
            )
            await consume_qa_conversation(
                bot,
                text_event("前半"),
                chat_group_id=2101,
                actor_id=2000,
            )
            await consume_qa_conversation(
                bot,
                image_event,
                chat_group_id=2101,
                actor_id=2000,
            )
            await consume_qa_conversation(
                bot,
                text_event("后半"),
                chat_group_id=2101,
                actor_id=2000,
            )
            completed = await consume_qa_conversation(
                bot,
                text_event("完成"),
                chat_group_id=2101,
                actor_id=2000,
            )

        self.assertIn("已新增", completed)
        rows = await self.database.list_qa_entries(
            scope_type="group",
            scope_id=2101,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["answer_text"], "前半后半")
        self.assertEqual(json.loads(rows[0]["answer_images_json"]), ["mixed.png"])
        self.assertEqual(
            json.loads(rows[0]["answer_content_json"]),
            [
                {"type": "text", "text": "前半"},
                {"type": "image", "filename": "mixed.png"},
                {"type": "text", "text": "后半"},
            ],
        )

    async def test_conversational_add_uses_separate_audit_for_completion(self) -> None:
        from plugins.manager_suite import management

        bot = SimpleNamespace(self_id="9999")

        def text_event(text: str) -> SimpleNamespace:
            return SimpleNamespace(
                original_message=Message([MessageSegment.text(text)]),
                get_plaintext=lambda: text,
            )

        with patch.object(management, "store", self.database):
            primary = await self.database.get_primary_management_group()
            for command_text, scope_type, scope_id, chat_group_id in (
                ("问答 加", "group", 2101, 2101),
                ("全局问答 加", "management_group", int(primary["id"]), 1000),
            ):
                with self.subTest(command=command_text):
                    parsed = parse_flat_command(
                        command_text,
                        chat_group_id=chat_group_id,
                        management_group_id=1000,
                        managed_group_ids={2101},
                    )
                    assert parsed not in {None, "confirm"}
                    context = CommandContext(
                        bot_id=9999,
                        chat_group_id=chat_group_id,
                        actor_id=2000,
                        actor_role="owner",
                        command=parsed,
                        target_group_id=2101 if scope_type == "group" else None,
                        operation_id=f"QA-START-{scope_type}",
                    )
                    await management.execute_command(bot, text_event(""), context)
                    for text in ("精确", f"{scope_type}问题", "答案"):
                        await consume_qa_conversation(
                            bot,
                            text_event(text),
                            chat_group_id=chat_group_id,
                            actor_id=2000,
                        )
                    completed = await consume_qa_conversation(
                        bot,
                        text_event("完成"),
                        chat_group_id=chat_group_id,
                        actor_id=2000,
                    )
                    self.assertIn("已新增", completed)
                    rows = await self.database.list_qa_entries(
                        scope_type=scope_type, scope_id=scope_id
                    )
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["answer_text"], "答案")
                    start_audit = await self.database.list_audit_logs(
                        operation_id=context.operation_id, limit=1
                    )
                    self.assertEqual(len(start_audit), 1)
                    self.assertEqual(start_audit[0]["outcome"], "success")

            audits = await self.database.list_audit_logs(limit=10)
            additions = [row for row in audits if row["action"] == "qa_add"]
            self.assertEqual(len(additions), 2)
            self.assertTrue(all(row["outcome"] == "success" for row in additions))
            self.assertEqual(len({row["operation_id"] for row in audits}), len(audits))


class QATriggerTests(unittest.IsolatedAsyncioTestCase):
    async def test_manager_access_uses_sender_role_without_member_lookup(self) -> None:
        bot = SimpleNamespace(self_id="9999")
        with patch.object(
            qa.permissions,
            "role_for_group",
            new=AsyncMock(side_effect=AssertionError("unexpected member lookup")),
        ) as lookup, patch.object(
            qa.permissions,
            "effective_super_admin_ids",
            new=AsyncMock(return_value=frozenset({2001})),
        ):
            for user_id, role, expected in (
                (3000, "admin", True),
                (3000, "member", False),
                (2000, "member", True),
                (2001, "member", True),
            ):
                event = SimpleNamespace(
                    data=SimpleNamespace(
                        peer_id=2101,
                        group_member=SimpleNamespace(user_id=user_id, role=role),
                    ),
                    get_user_id=lambda user_id=user_id: str(user_id),
                )
                allowed, _ = await qa._can_trigger_entry(bot, event, "manager")
                self.assertEqual(allowed, expected)
            lookup.assert_not_awaited()

    async def test_global_entry_is_detected_for_command_hint_suppression(self) -> None:
        class FakeStore:
            management_group_for_group = AsyncMock(return_value=1)
            list_qa_entries = AsyncMock(
                side_effect=lambda **kwargs: (
                    []
                    if kwargs["scope_type"] == "group"
                    else [
                        {
                            "id": 1,
                            "match_mode": "exact",
                            "question": "新主题 maa 用不了？",
                            "normalized_question": normalize_qa_text("新主题 maa 用不了？"),
                            "answer_text": "全局答案",
                            "answer_images_json": "[]",
                        }
                    ]
                )
            )
            get_qa_group_setting = AsyncMock(
                return_value={
                    "access_mode": "all",
                    "restricted_message": "",
                }
            )

        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=2101, message_seq=2),
            get_user_id=lambda: "3000",
            get_plaintext=lambda: "新主题 maa 用不了？",
        )
        bot = SimpleNamespace(self_id="9999")
        from plugins.manager_suite import qa

        qa.qa_cache.clear()
        with (
            patch.object(qa, "store", FakeStore()),
            patch.object(
                qa,
                "_can_trigger_entry",
                new=AsyncMock(return_value=(True, None)),
            ),
        ):
            self.assertTrue(await qa_trigger_will_respond(bot, event))

    async def test_accepts_plain_or_mentioned_messages_and_prefers_local_scope(self) -> None:
        class FakeBot:
            self_id = "9999"

            def __init__(self) -> None:
                self.sent: list[Message] = []

            async def send(self, _event, message):
                self.sent.append(message)

        async def list_entries(**kwargs):
            if kwargs["scope_type"] == "group":
                return [
                    {
                        "id": 2,
                        "match_mode": "exact",
                        "question": "问题",
                        "normalized_question": "问题",
                        "answer_text": "单群答案",
                        "answer_images_json": "[]",
                    }
                ]
            return [
                {
                    "id": 1,
                    "match_mode": "exact",
                    "question": "问题",
                    "normalized_question": "问题",
                    "answer_text": "全局答案",
                    "answer_images_json": "[]",
                }
            ]

        class FakeStore:
            def __init__(self) -> None:
                self.management_group_for_group = AsyncMock(return_value=1)
                self.list_qa_entries = AsyncMock(side_effect=list_entries)
                self.get_qa_group_setting = AsyncMock(
                    return_value={
                        "access_mode": "all",
                        "restricted_message": "",
                    }
                )

        def make_event(with_mention: bool):
            elements = []
            if with_mention:
                elements.append({"type": "mention", "data": {"user_id": 9999}})
            elements.append({"type": "text", "data": {"text": "问题"}})
            return SimpleNamespace(
                data=SimpleNamespace(peer_id=2101, message_seq=1),
                original_message=Message.from_elements(elements),
                get_user_id=lambda: "3000",
                get_plaintext=lambda: "问题",
            )

        from plugins.manager_suite import qa

        bot = FakeBot()
        fake_store = FakeStore()
        qa.qa_cache.clear()
        with (
            patch.object(qa, "store", fake_store),
            patch.object(
                qa,
                "_can_trigger_entry",
                new=AsyncMock(return_value=(True, None)),
            ),
        ):
            await handle_qa_trigger(bot, make_event(with_mention=False))
            await handle_qa_trigger(bot, make_event(with_mention=True))
        self.assertEqual(len(bot.sent), 2)
        fake_store.management_group_for_group.assert_awaited_once_with(2101)
        self.assertEqual(fake_store.list_qa_entries.await_count, 2)
        fake_store.get_qa_group_setting.assert_awaited_once_with(2101)
        for message in bot.sent:
            self.assertEqual(
                [(segment.type, segment.data) for segment in message],
                [
                    ("mention", {"user_id": 3000}),
                    ("text", {"text": " "}),
                    ("text", {"text": "单群答案"}),
                ],
            )

    async def test_skips_messages_already_handled_as_bot_commands(self) -> None:
        event = SimpleNamespace()
        mark_bot_command_handled(event)
        bot = SimpleNamespace(self_id="9999", send=AsyncMock())

        with patch(
            "plugins.manager_suite.qa.response_blocks.allows_response",
            new=AsyncMock(return_value=True),
        ):
            await handle_qa_trigger(bot, event)

        bot.send.assert_not_awaited()

    async def test_disabled_group_skips_matching_and_responses(self) -> None:
        class FakeStore:
            management_group_for_group = AsyncMock(return_value=1)
            list_qa_entries = AsyncMock(
                return_value=[
                    {
                        "id": 1,
                        "match_mode": "exact",
                        "question": "问题",
                        "normalized_question": "问题",
                        "answer_text": "答案",
                        "answer_images_json": "[]",
                    }
                ]
            )
            get_qa_group_setting = AsyncMock(
                return_value={
                    "access_mode": "disabled",
                    "restricted_message": "",
                }
            )

        event = SimpleNamespace(
            data=SimpleNamespace(peer_id=2101, message_seq=3),
            original_message=Message("问题"),
            get_user_id=lambda: "3000",
            get_plaintext=lambda: "问题",
        )
        bot = SimpleNamespace(self_id="9999", send=AsyncMock())
        from plugins.manager_suite import qa

        matcher = AsyncMock()
        qa.qa_cache.clear()
        with (
            patch.object(qa, "store", FakeStore()),
            patch.object(qa, "match_entry_async", matcher),
        ):
            self.assertFalse(await qa_trigger_will_respond(bot, event))
            await handle_qa_trigger(bot, event)

        matcher.assert_not_awaited()
        bot.send.assert_not_awaited()


class QADatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "test.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    async def test_migration_crud_and_scope_isolation(self) -> None:
        rows = await self.database._read(
            lambda connection: [
                str(row["version"])
                for row in connection.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            ]
        )
        self.assertIn(MIGRATION_V7, rows)
        self.assertIn(MIGRATION_V13, rows)
        self.assertIn(MIGRATION_V18, rows)
        entry_id = await self.database.add_qa_entry(
            scope_type="group",
            scope_id=2101,
            match_mode="exact",
            question="问题",
            normalized_question="问题",
            answer_text="答案",
            answer_images_json="[]",
            actor_id=100,
        )
        with self.assertRaisesRegex(ValueError, "相同的精确问题"):
            await self.database.add_qa_entry(
                scope_type="group",
                scope_id=2101,
                match_mode="exact",
                question="问题",
                normalized_question="问题",
                answer_text="另一个答案",
                answer_images_json="[]",
                actor_id=100,
            )
        self.assertEqual(len(await self.database.list_qa_entries(scope_type="group", scope_id=2101)), 1)
        self.assertEqual(len(await self.database.list_qa_entries(scope_type="group", scope_id=2102)), 0)
        previous = await self.database.update_qa_entry(
            entry_id=entry_id,
            scope_type="group",
            scope_id=2101,
            match_mode="fuzzy",
            question="新问题",
            normalized_question="新问题",
            answer_text="新答案",
            answer_images_json=json.dumps(["a.png"]),
            actor_id=101,
        )
        self.assertEqual(previous["question"], "问题")
        self.assertEqual((await self.database.get_qa_entry(entry_id))["question"], "新问题")
        self.assertIsNone(
            await self.database.delete_qa_entry(
                entry_id=entry_id,
                scope_type="group",
                scope_id=2102,
            )
        )
        deleted = await self.database.delete_qa_entry(
            entry_id=entry_id,
            scope_type="group",
            scope_id=2101,
        )
        self.assertEqual(deleted["id"], entry_id)

    async def test_group_setting_defaults_and_updates(self) -> None:
        setting = await self.database.get_qa_group_setting(2101)
        self.assertEqual(setting["access_mode"], "all")
        self.assertEqual(setting["restricted_message"], "")
        await self.database.update_qa_group_setting(
            group_id=2101,
            access_mode="manager",
            restricted_message="仅管理可用。",
            actor_id=2001,
        )
        setting = await self.database.get_qa_group_setting(2101)
        self.assertEqual(setting["access_mode"], "manager")
        self.assertEqual(setting["restricted_message"], "仅管理可用。")
        await self.database.update_qa_group_setting(
            group_id=2101,
            access_mode="disabled",
            restricted_message="",
            actor_id=2001,
        )
        setting = await self.database.get_qa_group_setting(2101)
        self.assertEqual(setting["access_mode"], "disabled")
        self.assertEqual(setting["restricted_message"], "")

    async def test_access_mode_migration_preserves_explicit_settings(self) -> None:
        path = Path(self.temp_directory.name) / "legacy-qa.sqlite3"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (MIGRATION_V3, 1),
            )
            connection.execute(
                """
                CREATE TABLE qa_group_settings (
                    group_id INTEGER PRIMARY KEY,
                    access_mode TEXT NOT NULL DEFAULT 'manager' CHECK(
                        access_mode IN ('manager', 'all')
                    ),
                    restricted_message TEXT NOT NULL DEFAULT '仅管理可用。',
                    updated_by INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO qa_group_settings VALUES (?, ?, ?, ?, ?)",
                (2101, "manager", "自定义提示", 2001, 123),
            )
            connection.commit()

        database = Database(path)
        await database.initialize()

        preserved = await database.get_qa_group_setting(2101)
        self.assertEqual(preserved["access_mode"], "manager")
        self.assertEqual(preserved["restricted_message"], "自定义提示")
        self.assertEqual(
            (await database.get_qa_group_setting(2102))["access_mode"],
            "all",
        )
        await database.update_qa_group_setting(
            group_id=2102,
            access_mode="disabled",
            restricted_message="",
            actor_id=2001,
        )
        schema = await database._read(
            lambda connection: str(
                connection.execute(
                    "SELECT sql FROM sqlite_master WHERE name = 'qa_group_settings'"
                ).fetchone()["sql"]
            )
        )
        self.assertIn("DEFAULT 'all'", schema)
        self.assertIn("'disabled'", schema)
