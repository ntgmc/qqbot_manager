from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nonebot
from PIL import Image, ImageDraw, ImageFont


nonebot.init(
    driver="~none", management_group_id=1000, owner_user_id=2000,
    super_admin_user_ids={2001}, managed_group_ids={2101, 2102},
)
nonebot.require("plugins.bot_core")

from plugins.bot_core.markdown import (
    ACCENT_COLOR,
    BUNDLED_BOLD_FONT,
    BUNDLED_FONT,
    INLINE_CODE_BG,
    MARGIN_X,
    MUTED_COLOR,
    _Span,
    _font_path,
    _wrap_spans,
    render_markdown_to_png,
    render_markdown_to_pngs,
)


class ReportRendererTests(unittest.TestCase):
    def setUp(self) -> None:
        _font_path.cache_clear()

    def tearDown(self) -> None:
        _font_path.cache_clear()

    def test_font_resolution_is_cached_by_preferred_path_and_weight(self) -> None:
        with (
            patch("plugins.bot_core.markdown.FONT_CANDIDATES", ()),
            patch.object(ImageFont, "truetype", wraps=ImageFont.truetype) as load,
        ):
            regular = _font_path()
            self.assertEqual(_font_path(), regular)
            bold = _font_path(regular, bold=True)
            self.assertEqual(_font_path(regular, bold=True), bold)
            self.assertEqual(load.call_count, 2)
            _font_path(Path("different.otf"))
            self.assertGreater(load.call_count, 2)

    def test_bundled_font_renders_chinese_without_system_fonts(self) -> None:
        with patch("plugins.bot_core.markdown.FONT_CANDIDATES", ()):
            path = _font_path()
            bold_path = _font_path(path, bold=True)
        self.assertEqual(path.name, "NotoSansSC-Regular.otf")
        self.assertEqual(bold_path.name, "NotoSansSC-Bold.otf")
        for font_path, weight in ((path, "Regular"), (bold_path, "Bold")):
            font = ImageFont.truetype(str(font_path), size=19)
            self.assertEqual(font.getname(), ("Noto Sans SC", weight))
            missing = bytes(font.getmask("\u0378"))
            for character in "中文群聊记录分析通知":
                with self.subTest(weight=weight, character=character):
                    mask = font.getmask(character)
                    self.assertIsNotNone(mask.getbbox())
                    self.assertNotEqual(bytes(mask), missing)

    def test_bundled_fonts_take_precedence_over_system_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            system_regular = Path(directory) / "System-Regular.otf"
            system_bold = Path(directory) / "System-Bold.otf"
            shutil.copyfile(BUNDLED_FONT, system_regular)
            shutil.copyfile(BUNDLED_BOLD_FONT, system_bold)
            with patch("plugins.bot_core.markdown.FONT_CANDIDATES", (str(system_regular),)):
                regular = _font_path()
                self.assertEqual(regular, BUNDLED_FONT)
                self.assertEqual(_font_path(regular, bold=True), BUNDLED_BOLD_FONT)
                self.assertEqual(_font_path(system_regular), system_regular)
                self.assertEqual(_font_path(system_regular, bold=True), system_bold)

    def test_unusable_configured_font_falls_back_to_chinese_font(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("plugins.bot_core.markdown.FONT_CANDIDATES", ()),
        ):
            missing = Path(directory) / "missing.ttf"
            broken = Path(directory) / "broken.ttf"
            broken.write_bytes(b"not a font")
            latin = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
            for preferred in (missing, broken, latin):
                with self.subTest(preferred=preferred):
                    self.assertEqual(_font_path(preferred).name, "NotoSansSC-Regular.otf")
                    self.assertEqual(_font_path(preferred, bold=True).name, "NotoSansSC-Bold.otf")

    def test_wrapping_keeps_chinese_punctuation_with_text_and_code_spaces(self) -> None:
        font = ImageFont.truetype(str(_font_path()), size=24)
        text = "正文保持舒适的字号与行距。"
        width = font.getlength(text[:-1])
        lines = _wrap_spans([_Span(text)], font, width)
        self.assertEqual("".join(span.text for line in lines for span in line), text)
        self.assertNotEqual("".join(span.text for span in lines[-1]), "。")
        code = "    value = 1\n\n    print(value)"
        lines = _wrap_spans([_Span(code)], font, font.getlength("    value"), preserve_whitespace=True)
        self.assertEqual("".join(span.text for line in lines for span in line), code.replace("\n", ""))

    def test_markdown_syntax_is_rendered_and_code_is_preserved(self) -> None:
        drawn: list[str] = []
        original_text = ImageDraw.ImageDraw.text

        def record_text(draw, xy, text, *args, **kwargs):
            drawn.append(text)
            return original_text(draw, xy, text, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            ImageDraw.ImageDraw, "text", record_text
        ):
            render_markdown_to_png(
                "# 标题\n\n#### 小标题\n\n"
                "**重点**、_强调_、~~删除~~、[链接](https://example.com)\n\n"
                "| 人员 | 说明 |\n| --- | --- |\n| 甲 | **通过** |\n\n"
                "3. 第一项\n   - 子项\n\n"
                "~~~python\n    value = '**原样**'\n\n    print(value)\n~~~\n\n"
                "转义：\\*保留\\*；标识：snake_case_name",
                Path(directory) / "report.png",
            )

        self.assertIn("标题", drawn)
        self.assertIn("小标题", drawn)
        self.assertIn("重点、强调、删除、链接 (https://example.com)", "".join(drawn))
        self.assertIn("人员", drawn)
        self.assertIn("通过", drawn)
        self.assertIn("3. 第一项", "".join(drawn))
        self.assertIn("    • 子项", "".join(drawn))
        self.assertIn("    value = '**原样**'", drawn)
        self.assertIn("    print(value)", drawn)
        self.assertIn("转义：*保留*；标识：snake_case_name", drawn)
        self.assertFalse(any("---" in line or "~~~" in line for line in drawn))

    def test_inline_styles_and_baselines_survive_wrapping(self) -> None:
        original_text = ImageDraw.ImageDraw.text
        drawn: list[tuple[tuple[float, float], str, dict]] = []

        def record_text(draw, xy, text, *args, **kwargs):
            drawn.append((xy, text, kwargs))
            return original_text(draw, xy, text, *args, **kwargs)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ImageDraw.ImageDraw, "text", record_text),
            patch.object(ImageDraw.ImageDraw, "rounded_rectangle", autospec=True) as backgrounds,
            patch.object(ImageDraw.ImageDraw, "line", autospec=True) as rules,
        ):
            render_markdown_to_pngs(
                "# 标题\n\n"
                "**外层 __内层__ 后文**，_强调_、~~删除~~、`代码`、[链接](https://example.com)\n\n"
                "| 检查 | 结果 |\n| --- | --- |\n| 普通 | 通过 |\n\n"
                "**" + "连续中文" * 60 + "**",
                Path(directory) / "styled.png", max_width=640, max_height=640,
            )
        by_text = {text: settings for _, text, settings in drawn}
        for text in ("标题", "检查", "结果", "外层 ", "内层", " 后文"):
            self.assertEqual(by_text[text]["font"].getname()[1], "Bold")
        self.assertEqual(by_text["，"]["font"].getname()[1], "Regular")
        for text in ("强调", "代码", "链接"):
            self.assertEqual(by_text[text]["fill"], ACCENT_COLOR)
        self.assertEqual(by_text["删除"]["fill"], MUTED_COLOR)
        self.assertTrue(any(call.kwargs.get("fill") == INLINE_CODE_BG
                            for call in backgrounds.call_args_list))
        self.assertTrue(any(call.kwargs.get("fill") == MUTED_COLOR
                            for call in rules.call_args_list))
        long_parts = [(text, settings) for _, text, settings in drawn if "连续中文" in text]
        self.assertGreater(len(long_parts), 1)
        self.assertEqual("".join(text for text, _ in long_parts), "连续中文" * 60)
        self.assertTrue(all(settings["font"].getname()[1] == "Bold" for _, settings in long_parts))
        self.assertTrue(all(settings.get("stroke_width", 0) == 0 for _, _, settings in drawn))
        self.assertTrue(all(settings["anchor"] == "ls" for _, _, settings in drawn))

    def test_true_bold_text_fits_the_page_and_table_cells(self) -> None:
        original_text = ImageDraw.ImageDraw.text
        drawn: list[tuple[float, float]] = []
        column_edges: set[float] = set()
        table_text: list[tuple[float, float]] = []

        def record_rule(draw, xy, *args, **kwargs):
            if xy[0] == xy[2]:
                column_edges.add(xy[0])

        def check_text(draw, xy, text, *args, **kwargs):
            right = xy[0] + kwargs["font"].getlength(text)
            if column_edges:
                table_text.append((xy[0], right))
            self.assertLessEqual(right, 640 - MARGIN_X)
            if kwargs["font"].getname()[1] == "Bold":
                drawn.append((xy[0], right))
            return original_text(draw, xy, text, *args, **kwargs)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("plugins.bot_core.markdown.FONT_CANDIDATES", ()),
            patch.object(ImageDraw.ImageDraw, "text", check_text),
            patch.object(ImageDraw.ImageDraw, "line", record_rule),
        ):
            text = "Markdown ABC xyz 0123456789 中文加粗 " * 5
            render_markdown_to_pngs(
                "# " + text + "\n\n普通 **" + text + "** 正文\n\n"
                "| 名称 | **" + text + "** |\n| --- | --- |\n| 内容 | **" + text + "** |",
                Path(directory) / "bold.png", max_width=640, max_height=640,
            )
        self.assertGreater(len(drawn), 5)
        self.assertTrue(table_text)
        for left, right in table_text:
            self.assertLessEqual(right, min(edge for edge in column_edges if edge > left))

    def test_table_gives_long_content_more_width(self) -> None:
        positions: dict[str, float] = {}
        original_text = ImageDraw.ImageDraw.text

        def record_text(draw, xy, text, *args, **kwargs):
            positions[text] = xy[0]
            return original_text(draw, xy, text, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            ImageDraw.ImageDraw, "text", record_text,
        ):
            render_markdown_to_pngs(
                "| 编号 | 详细说明 |\n| --- | --- |\n| 1 | " + "说明内容" * 20 + " |",
                Path(directory) / "table.png", max_width=720,
            )
        self.assertLess(positions["详细说明"] - positions["编号"], (720 - MARGIN_X * 2) / 2)

    def test_wrapped_list_keeps_a_hanging_indent(self) -> None:
        positions: list[tuple[tuple[float, float], str]] = []
        original_text = ImageDraw.ImageDraw.text

        def record_text(draw, xy, text, *args, **kwargs):
            positions.append((xy, text))
            return original_text(draw, xy, text, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            ImageDraw.ImageDraw, "text", record_text,
        ):
            render_markdown_to_pngs(
                "123. " + "长列表内容" * 35,
                Path(directory) / "list.png", max_width=640,
            )
        content = [(xy, text) for xy, text in positions if text != "123. "]
        self.assertGreater(len(content), 1)
        self.assertGreater(content[0][0][0], MARGIN_X)
        self.assertTrue(all(xy[0] == content[0][0][0] for xy, _ in content))

    def test_quote_and_code_backgrounds_continue_across_pages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for kind, markdown in (
                ("quote", "\n".join(["> 引用内容"] * 35)),
                ("code", "```\n" + "\n".join(["    code()"] * 35) + "\n```"),
            ):
                with self.subTest(kind=kind):
                    paths = render_markdown_to_pngs(
                        markdown, Path(directory) / f"{kind}.png", max_height=640,
                    )
                    self.assertGreater(len(paths), 1)
                    for path in paths:
                        with Image.open(path) as image:
                            self.assertLessEqual(image.height, 640)
                            self.assertNotEqual(image.getpixel((MARGIN_X + 8, 64)), (255, 255, 255))

    def test_heading_moves_to_next_page_with_its_body(self) -> None:
        pages: list[list[str]] = [[]]
        original_text = ImageDraw.ImageDraw.text
        original_save = Image.Image.save

        def record_text(draw, xy, text, *args, **kwargs):
            pages[-1].append(text)
            return original_text(draw, xy, text, *args, **kwargs)

        def record_save(image, *args, **kwargs):
            result = original_save(image, *args, **kwargs)
            pages.append([])
            return result

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ImageDraw.ImageDraw, "text", record_text),
            patch.object(Image.Image, "save", record_save),
        ):
            paths = render_markdown_to_pngs(
                "\n".join(["填充行"] * 10) + "\n\n## 下一节\n\n> 引用正文",
                Path(directory) / "pages.png", max_height=640,
            )
        self.assertEqual(len(paths), 2)
        self.assertNotIn("下一节", pages[0])
        self.assertIn("下一节", pages[1])
        self.assertIn("引用正文", pages[1])

    def test_table_and_numbered_text_wrap_within_page_and_keep_all_rows(self) -> None:
        drawn: list[str] = []
        original_text = ImageDraw.ImageDraw.text

        def check_text(draw, xy, text, *args, **kwargs):
            drawn.append(text)
            self.assertLessEqual(xy[0] + kwargs["font"].getlength(text), 720 - MARGIN_X)
            return original_text(draw, xy, text, *args, **kwargs)

        table = "| 序号 | 说明 |\n| --- | --- |\n" + "\n".join(
            f"| R{index} | {'长内容' * 20} |" for index in range(6)
        )
        with tempfile.TemporaryDirectory() as directory, patch.object(
            ImageDraw.ImageDraw, "text", check_text
        ):
            paths = render_markdown_to_pngs(
                "123. " + "内容" * 120 + "\n\n" + table,
                Path(directory) / "report.png",
                max_width=720,
                max_height=640,
            )
            self.assertGreater(len(paths), 1)
            for path in paths:
                with Image.open(path) as image:
                    self.assertLessEqual(image.height, 640)
        self.assertEqual([line for line in drawn if line.startswith("R")], [f"R{i}" for i in range(6)])

    def test_markdown_renders_png(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.png"
            render_markdown_to_png(
                "# 群聊冲突分析\n\n- 当事人：123\n- 结论：无法判断\n\n**建议**：继续观察",
                output,
            )
            with Image.open(output) as image:
                self.assertGreaterEqual(image.width, 640)
                self.assertGreater(image.height, 100)

    def test_custom_width_and_long_report_are_paginated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.png"
            paths = render_markdown_to_pngs(
                "\n\n".join(f"## 第 {index} 节\n" + "内容" * 100 for index in range(4)),
                output,
                max_width=720,
                max_height=640,
            )

            self.assertGreater(len(paths), 1)
            for path in paths:
                with Image.open(path) as image:
                    self.assertEqual(image.width, 720)
                    self.assertLessEqual(image.height, 640)
