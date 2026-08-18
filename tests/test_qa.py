from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
    recall_max_messages=100,
)

from nonebot.adapters.milky.message import Message, MessageSegment

from plugins.manager_suite.database import Database, MIGRATION_V7
from plugins.manager_suite.interaction import (
    COMMAND_SPECS,
    CommandContext,
    InputError,
    parse_flat_command,
)
from plugins.manager_suite.management import handle_global_qa, handle_qa
from plugins.manager_suite.qa import (
    build_qa_message,
    image_filenames,
    match_entry,
    normalize_qa_text,
    save_uploaded_images,
    validate_qa_payload,
)
from plugins.manager_suite.qa import handle_qa_trigger
from plugins.manager_suite.utils import mark_bot_command_handled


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
        self.assertEqual(base64.b64decode(uri.removeprefix("base64://")), image_bytes)

    def test_uploaded_image_is_saved_with_generated_filename(self) -> None:
        class FakeResponse:
            headers = {"content-type": "image/png"}

            def raise_for_status(self) -> None:
                return None

            async def aiter_bytes(self, _chunk_size: int):
                yield b"png-bytes"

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
                self.assertEqual(saved.read_bytes(), b"png-bytes")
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


class QAManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_directory.name) / "test.sqlite3")
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temp_directory.cleanup()

    @staticmethod
    def context(command_text: str, operation_id: str) -> CommandContext:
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
            actor_role="owner",
            command=parsed,
            target_group_id=2101,
            operation_id=operation_id,
        )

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


class QATriggerTests(unittest.IsolatedAsyncioTestCase):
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
            management_group_for_group = AsyncMock(return_value=1)
            list_qa_entries = staticmethod(list_entries)
            get_qa_group_setting = AsyncMock(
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
        with (
            patch.object(qa, "store", FakeStore()),
            patch.object(
                qa,
                "_can_trigger_entry",
                new=AsyncMock(return_value=(True, None)),
            ),
        ):
            await handle_qa_trigger(bot, make_event(with_mention=False))
            await handle_qa_trigger(bot, make_event(with_mention=True))
        self.assertEqual(len(bot.sent), 2)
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
        self.assertEqual(setting["access_mode"], "manager")
        self.assertEqual(setting["restricted_message"], "仅管理可用。")
        await self.database.update_qa_group_setting(
            group_id=2101,
            access_mode="all",
            restricted_message="",
            actor_id=2001,
        )
        setting = await self.database.get_qa_group_setting(2101)
        self.assertEqual(setting["access_mode"], "all")
        self.assertEqual(setting["restricted_message"], "")
