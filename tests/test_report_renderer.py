from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import nonebot
from PIL import Image


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.manager_suite.report_renderer import (
    render_markdown_to_png,
    render_markdown_to_pngs,
)


class ReportRendererTests(unittest.TestCase):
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
                "\n\n".join(f"## 第 {index} 节\n" + "内容" * 100 for index in range(40)),
                output,
                max_width=720,
                max_height=640,
            )

            self.assertGreater(len(paths), 1)
            for path in paths:
                with Image.open(path) as image:
                    self.assertEqual(image.width, 720)
                    self.assertLessEqual(image.height, 640)
