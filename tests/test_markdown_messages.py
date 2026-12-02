from __future__ import annotations

import asyncio
import base64
import io
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import nonebot
from nonebot.adapters.milky import Message, MessageSegment
from PIL import Image
from markdown_it import MarkdownIt


nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core import messages
from plugins.bot_core.database import Database
from plugins.bot_core.interaction import build_help_text
from plugins.bot_core.markdown import render_markdown_to_pngs
from plugins.bot_core.messages import Markdown, render_message, render_text_panel


class MarkdownMessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        messages._render_cache.clear()

    def tearDown(self) -> None:
        messages._render_cache.clear()

    @staticmethod
    def fake_render(content, output_path, **kwargs):
        output_path.write_bytes(content.encode())
        second_page = output_path.with_name("second.png")
        second_page.write_bytes(b"second page")
        return [output_path, second_page]

    async def test_cache_reuses_all_pages_without_caching_messages_or_mentions(self) -> None:
        with patch.object(messages, "render_markdown_to_pngs", side_effect=self.fake_render) as render:
            first = await render_message(MessageSegment.mention(123), Markdown("# 缓存"), "尾注")
            original_uri = first[1].data["uri"]
            first[1].data["uri"] = "changed"
            second = await render_message("开头", Markdown("# 缓存"), MessageSegment.mention(456))
        self.assertEqual(render.call_count, 1)
        self.assertEqual([part.type for part in second], ["text", "image", "image", "mention"])
        self.assertEqual(second[1].data["uri"], original_uri)
        self.assertEqual(second[-1].data["user_id"], 456)
        self.assertEqual(second.extract_plain_text(), "开头")

    async def test_cache_key_includes_content_font_and_dimensions(self) -> None:
        with patch.object(messages, "render_markdown_to_pngs", side_effect=self.fake_render) as render:
            for content, options in (
                ("# 缓存", {}), ("# 更新", {}),
                ("# 缓存", {"font_path": Path("other.otf")}),
                ("# 缓存", {"max_width": 720}), ("# 缓存", {"max_height": 640}),
            ):
                await render_message(Markdown(content), **options)
                await render_message(Markdown(content), **options)
        self.assertEqual(render.call_count, 5)

    async def test_help_cache_uses_current_role_and_plugin_configuration(self) -> None:
        texts = [build_help_text(role, management_entry=False, enabled_plugins=plugins)
                 for role, plugins in (
                     ("owner", {"prts_difficulty"}), ("admin", {"prts_difficulty"}),
                     ("admin", set()),
                 )]
        self.assertEqual(len(set(texts)), 3)
        with patch.object(messages, "render_markdown_to_pngs", side_effect=self.fake_render) as render:
            results = [await render_text_panel(text) for text in [*texts, texts[0]]]
        self.assertEqual(render.call_count, 3)
        self.assertEqual(results[0], results[-1])
        self.assertNotEqual(results[0], results[1])
        self.assertNotEqual(results[1], results[2])

    async def test_cache_evicts_lru_entries_and_bounds_total_png_bytes(self) -> None:
        def render(content, output_path, **kwargs):
            output_path.write_bytes(content.encode())
            return [output_path]

        for entry_limit, byte_limit in ((2, 100), (32, 8)):
            messages._render_cache.clear()
            with (
                self.subTest(entries=entry_limit, bytes=byte_limit),
                patch.object(messages, "_RENDER_CACHE_MAX_ENTRIES", entry_limit),
                patch.object(messages, "_RENDER_CACHE_MAX_BYTES", byte_limit),
                patch.object(messages, "render_markdown_to_pngs", side_effect=render) as renderer,
            ):
                for content in ("aaaa", "bbbb", "aaaa", "cccc", "bbbb"):
                    await render_message(Markdown(content))
                self.assertEqual(renderer.call_count, 4)
                self.assertEqual(len(messages._render_cache), 2)
                await render_message(Markdown("x" * 101))
                await render_message(Markdown("x" * 101))
                self.assertEqual(renderer.call_count, 6)
                self.assertNotIn(("x" * 101, None, 1280, 4096), messages._render_cache)

    async def test_burst_and_cancellation_keep_render_budget_separate_from_database(self) -> None:
        started, release = threading.Event(), threading.Event()
        rendered: list[str] = []

        def render(content, output_path, **kwargs):
            rendered.append(content)
            self.assertTrue(threading.current_thread().name.startswith("qqbot-render"))
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release render worker")
            return self.fake_render(content, output_path, **kwargs)

        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        tasks = []
        with (
            TemporaryDirectory() as directory,
            patch.object(messages, "render_markdown_to_pngs", side_effect=render),
        ):
            try:
                tasks.append(asyncio.create_task(render_message(Markdown("active"))))
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                tasks.extend(asyncio.create_task(render_message(Markdown(content)))
                             for content in ("cancelled", "same", "same", "same"))
                await asyncio.sleep(0)
                tasks[0].cancel()
                tasks[1].cancel()
                for task in tasks[:2]:
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                database = Database(Path(directory) / "probe.sqlite3")
                value = await asyncio.wait_for(
                    database._read(lambda connection: connection.execute("SELECT 1").fetchone()[0]),
                    timeout=1,
                )
                self.assertEqual(value, 1)
                self.assertEqual(rendered, ["active"])
            finally:
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(all(result["image"] for result in results[2:]))
        self.assertEqual(rendered, ["active", "same"])

    async def test_text_panel_preserves_literal_characters_and_line_breaks(self) -> None:
        text = "状态 *群名*\n[昵称](https://example.com) <QQ号|@成员> &amp;\n#12｜`代码` \\路径\n\n1. 记录｜~别名~"
        with patch("plugins.bot_core.messages.render_message", new_callable=AsyncMock) as render:
            await render_text_panel(text)
        content = render.call_args.args[0].content
        tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(content)
        inlines = [token for token in tokens if token.type == "inline"]
        self.assertEqual(tokens[0].type, "heading_open")
        self.assertEqual(tokens[0].tag, "h2")
        literal = "\n\n".join(
            "".join("\n" if child.type == "hardbreak" else child.content for child in token.children)
            for token in inlines
        )
        self.assertEqual(literal, text.replace("\n", "\n\n", 1))
        self.assertTrue(all(
            child.type in {"text", "hardbreak"}
            for token in inlines for child in token.children
        ))
        self.assertEqual(render.call_args.kwargs["fallback"], text)

    async def test_text_panel_omits_decorative_icons_without_changing_emoji_in_content(self) -> None:
        text = "🏆 排行榜\n🖥️ 系统状态\n1. 群友🏆：12 分\n昵称：📊群友"
        with patch("plugins.bot_core.messages.render_message", new_callable=AsyncMock) as render:
            await render_text_panel(text)
        self.assertEqual(
            render.call_args.args[0].content,
            "## 排行榜\n\n系统状态  \n1\\. 群友🏆：12 分  \n昵称：📊群友",
        )
        self.assertEqual(render.call_args.kwargs["fallback"], text)

    async def test_text_panel_keeps_short_replies_as_text_and_falls_back_to_original(self) -> None:
        with patch("plugins.bot_core.messages.render_markdown_to_pngs", side_effect=OSError) as render:
            for text in ("", "已完成。", "\n没有结果。\n"):
                self.assertEqual(await render_text_panel(text), text)
            render.assert_not_called()
            text = "  📊 状态\n成员：2\n**昵称**：正常\n"
            message = await render_text_panel(text)
        self.assertEqual(message.extract_plain_text(), text)
        self.assertFalse(message["image"])

    async def test_text_panel_renders_all_pages(self) -> None:
        message = await render_text_panel("排行榜\n" + "\n".join(f"{index}. 群友｜100 分" for index in range(200)))
        self.assertGreater(len(message), 1)
        self.assertTrue(all(segment.type == "image" for segment in message))

    async def test_markdown_only_produces_png_pages_with_requested_dimensions(self) -> None:
        message = await render_message(
            Markdown("\n\n".join(f"## 第 {index} 节\n" + "详情" * 100 for index in range(5))),
            max_width=720,
            max_height=640,
        )
        self.assertGreater(len(message), 1)
        self.assertTrue(all(segment.type == "image" for segment in message))
        self.assertEqual(message.extract_plain_text(), "")
        for segment in message:
            uri = segment.data["uri"]
            self.assertTrue(uri.startswith("base64://"))
            with Image.open(io.BytesIO(base64.b64decode(uri[9:]))) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.width, 720)
                self.assertLessEqual(image.height, 640)

    async def test_mixed_parts_preserve_order_and_mentions_without_mutating_inputs(self) -> None:
        prefix = Message([MessageSegment.mention(123), MessageSegment.text("\n关键通知\n")])
        original = prefix.copy()
        message = await render_message(
            prefix,
            Markdown("# 第一段详情\n\n**重要**"),
            "\n中间提醒\n",
            Markdown("| 检查 | 结果 |\n| --- | --- |\n| 测试 | 通过 |"),
            MessageSegment.text("\n详情链接：https://example.com"),
        )
        self.assertEqual(
            [segment.type for segment in message],
            ["mention", "text", "image", "text", "image", "text"],
        )
        self.assertEqual(message[0].data["user_id"], 123)
        self.assertEqual(message[1].data["text"], "\n关键通知\n")
        self.assertEqual(message[3].data["text"], "\n中间提醒\n")
        self.assertNotIn("第一段详情", message.extract_plain_text())
        self.assertEqual(prefix, original)

    async def test_text_and_empty_input_skip_renderer(self) -> None:
        with patch("plugins.bot_core.messages.render_markdown_to_pngs") as render:
            self.assertEqual(await render_message(), Message())
            message = await render_message("普通文字", MessageSegment.mention(123))
            self.assertEqual([segment.type for segment in message], ["text", "mention"])
            whitespace = await render_message("提示", Markdown(" \n "))
            self.assertEqual(whitespace.extract_plain_text(), "提示 \n ")
        render.assert_not_called()

    async def test_empty_markdown_between_images_is_skipped(self) -> None:
        message = await render_message(Markdown("# 标题"), Markdown("\n"), "结尾")
        self.assertEqual([segment.type for segment in message], ["image", "text"])
        self.assertEqual(message.extract_plain_text(), "结尾")

    async def test_rendering_and_file_reads_run_in_worker_and_temp_files_are_removed(self) -> None:
        main_thread = threading.get_ident()
        output_paths: list[Path] = []
        read_bytes = Path.read_bytes

        def render(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), main_thread)
            paths = render_markdown_to_pngs(*args, **kwargs)
            output_paths.extend(paths)
            return paths

        def read(path):
            self.assertNotEqual(threading.get_ident(), main_thread)
            return read_bytes(path)

        with (
            patch("plugins.bot_core.messages.render_markdown_to_pngs", side_effect=render),
            patch.object(Path, "read_bytes", read),
        ):
            message = await render_message(Markdown("# 中文通知"))
        self.assertTrue(message["image"])
        self.assertTrue(output_paths)
        self.assertTrue(all(not path.parent.exists() for path in output_paths))

    async def test_failure_discards_partial_images_and_keeps_all_text_and_mentions(self) -> None:
        output_paths: list[Path] = []

        def render(markdown, output_path, **kwargs):
            output_paths.append(output_path)
            if len(output_paths) == 2:
                raise OSError("private report content")
            return render_markdown_to_pngs(markdown, output_path, **kwargs)

        with (
            patch("plugins.bot_core.messages.render_markdown_to_pngs", side_effect=render),
            patch("plugins.bot_core.messages.logger.warning") as warning,
        ):
            message = await render_message(
                MessageSegment.mention(123), "\n提醒\n",
                Markdown("# 第一段"), "\n", Markdown("**第二段**"), "\n后续操作",
            )
        self.assertFalse(message["image"])
        self.assertEqual(message[0].type, "mention")
        self.assertEqual(message.extract_plain_text(), "\n提醒\n# 第一段\n**第二段**\n后续操作")
        self.assertTrue(all(not path.parent.exists() for path in output_paths))
        self.assertEqual(warning.call_args.args[1], "OSError")
        self.assertNotIn("private report content", str(warning.call_args))

    async def test_explicit_fallback_can_be_text_message_or_empty(self) -> None:
        for fallback in ("简短通知", Message([MessageSegment.mention(123), MessageSegment.text("失败提示")]), ""):
            with self.subTest(fallback=fallback), patch(
                "plugins.bot_core.messages.render_markdown_to_pngs", side_effect=OSError
            ):
                message = await render_message("标题", Markdown("# 详细信息"), fallback=fallback)
                self.assertEqual(message, Message(fallback))

    async def test_file_read_failure_falls_back_and_cleans_up(self) -> None:
        with (
            patch("plugins.bot_core.messages.render_markdown_to_pngs", wraps=render_markdown_to_pngs) as render,
            patch.object(Path, "read_bytes", side_effect=OSError),
        ):
            message = await render_message("提醒\n", Markdown("# 详情"))
        self.assertEqual(message.extract_plain_text(), "提醒\n# 详情")
        self.assertFalse(message["image"])
        self.assertFalse(render.call_args.args[1].parent.exists())
