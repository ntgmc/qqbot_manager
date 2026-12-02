"""Pillow artwork for the Arknights daily brief, independent of Markdown."""

from __future__ import annotations

import asyncio
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from nonebot import logger
from nonebot.adapters.milky import Message, MessageSegment
from PIL import Image, ImageDraw, ImageFont

from plugins.bot_core.markdown import BUNDLED_BOLD_FONT, BUNDLED_FONT

from .today import SECTION_LIMIT, TodayOverview, build_today_text, format_remaining


WIDTH = 960
MARGIN = 40
CONTENT_WIDTH = WIDTH - MARGIN * 2
FOOTER_HEIGHT = 100
GAP = 12
BG = "#101519"
GRID = "#192126"
PANEL = "#1C252B"
RULE = "#35434B"
TEXT = "#EFF3F4"
MUTED = "#AFBEC7"
YELLOW = "#F5CF58"
RED = "#FF8B80"
CYAN = "#8DD1D7"


def render_today_png(overview: TodayOverview) -> bytes:
    zone = ZoneInfo(overview.timezone_name)
    current = datetime.fromtimestamp(overview.now, zone)
    fonts = {
        (size, bold): ImageFont.truetype(str(BUNDLED_BOLD_FONT if bold else BUNDLED_FONT), size)
        for size in (20, 22, 24, 26, 28, 32, 36, 56, 64)
        for bold in (False, True)
    }

    def text(draw, xy, value, size=26, fill=TEXT, *, bold=False):
        draw.text(xy, value, font=fonts[size, bold], fill=fill, anchor="lt")

    def wrap(value: str, size: int, width: int, *, bold: bool = False) -> list[str]:
        lines: list[str] = []
        for paragraph in value.expandtabs(4).splitlines() or [""]:
            line = ""
            for char in paragraph:
                candidate = line + char
                if line and fonts[size, bold].getlength(candidate) > width:
                    lines.append(line)
                    line = char
                else:
                    line = candidate
            lines.append(line)
        return lines

    def panel(height: int) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        image = Image.new("RGB", (CONTENT_WIDTH, height), BG)
        draw = ImageDraw.Draw(image)
        draw.polygon(
            ((0, 0), (CONTENT_WIDTH - 14, 0), (CONTENT_WIDTH, 14),
             (CONTENT_WIDTH, height), (0, height)), fill=PANEL,
        )
        draw.line((CONTENT_WIDTH - 14, 0, CONTENT_WIDTH - 1, 13), fill=RULE)
        return image, draw

    def note_block(value: str) -> Image.Image:
        lines = wrap(value, 26, CONTENT_WIDTH - 48)
        image, draw = panel(36 * len(lines) + 40)
        for index, line in enumerate(lines):
            text(draw, (24, 20 + 36 * index), line, fill=MUTED)
        return image

    def heading(number: str, title: str, label: str, accent: str) -> Image.Image:
        image = Image.new("RGB", (CONTENT_WIDTH, 82), BG)
        draw = ImageDraw.Draw(image)
        draw.line((0, 8, CONTENT_WIDTH, 8), fill=RULE, width=1)
        draw.rectangle((0, 25, 5, 62), fill=accent)
        text(draw, (20, 28), number, 28, accent, bold=True)
        text(draw, (78, 26), title, 32, bold=True)
        label_width = fonts[20, False].getlength(label)
        text(draw, (CONTENT_WIDTH - label_width - 2, 38), label, 20, MUTED)
        return image

    blocks: list[Image.Image] = []
    section_labels = ("DEADLINES / 7 DAYS", "SHOP ROTATION", "WEEKLY RESET")
    section_accents = (YELLOW, YELLOW, CYAN)
    for index, section in enumerate(overview.sections):
        accent = section_accents[index]
        title = "近期截止" if index == 0 else section.title
        blocks.append(heading(f"0{index + 1}", title, section_labels[index], accent))
        if not section.items:
            blocks.append(note_block(section.empty_text))
        for item in section.items[:SECTION_LIMIT]:
            urgent = item.deadline_at - overview.now <= 86_400
            item_accent = RED if urgent else accent
            title_lines = wrap(item.title, 32, CONTENT_WIDTH - 60, bold=True)
            image, draw = panel(112 + 42 * len(title_lines))
            draw.rectangle((0, 0, 4, image.height), fill=item_accent)
            text(draw, (24, 19), f"{item.category}  /  #{item.id}", 22, MUTED)
            remaining = "剩余" + format_remaining(item.deadline_at, overview.now)
            remaining_width = fonts[24, True].getlength(remaining)
            text(draw, (CONTENT_WIDTH - 24 - remaining_width, 17), remaining, 24, item_accent, bold=True)
            for row, line in enumerate(title_lines):
                text(draw, (24, 56 + 42 * row), line, 32, bold=True)
            deadline = datetime.fromtimestamp(item.deadline_at, zone)
            weekday = "一二三四五六日"[deadline.weekday()]
            text(draw, (24, image.height - 38), f"{deadline:%m-%d}  周{weekday}  {deadline:%H:%M}", 24, MUTED)
            if urgent:
                text(draw, (CONTENT_WIDTH - 148, image.height - 38), "24小时内", 24, RED, bold=True)
            blocks.append(image)
        if len(section.items) > SECTION_LIMIT:
            blocks.append(note_block(
                f"另有 {len(section.items) - SECTION_LIMIT} 项，发送“提醒 列表”查看。"
            ))
        if section.note:
            blocks.append(note_block(section.note))

    blocks.append(heading("04", "常用查询", "提及或回复 Bot 查询", CYAN))
    query_rows = [
        (wrap(command, 26, 560, bold=True), wrap(description, 24, 248))
        for command, description in overview.entries
    ]
    query_height = 40 + sum(max(len(command), len(description)) * 38 for command, description in query_rows)
    image, draw = panel(query_height)
    row_y = 20
    for index, (command_lines, description_lines) in enumerate(query_rows):
        for row, line in enumerate(command_lines):
            text(draw, (24, row_y + 38 * row), line, 26, CYAN, bold=True)
        for row, line in enumerate(description_lines):
            text(draw, (608, row_y + 38 * row), line, 24, MUTED)
        row_y += max(len(command_lines), len(description_lines)) * 38
        if index + 1 < len(query_rows):
            draw.line((24, row_y - 8, CONTENT_WIDTH - 24, row_y - 8), fill=RULE)
    blocks.append(image)

    height = 288 + sum(block.height + GAP for block in blocks) + FOOTER_HEIGHT
    image = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(image)
    for x in range(0, WIDTH, 80):
        draw.line((x, 0, x, height), fill=GRID)
    for y in range(0, height, 80):
        draw.line((0, y, WIDTH, y), fill=GRID)
    draw.rectangle((0, 0, WIDTH, 7), fill=YELLOW)
    text(draw, (MARGIN, 35), "ARKNIGHTS / DAILY BRIEF", 20, YELLOW, bold=True)
    text(draw, (MARGIN - 3, 78), "今日方舟", 64, bold=True)
    text(draw, (MARGIN, 157), "罗德岛 · 日常事务简报", 24, MUTED)
    # An original geometric tower mark; no remote or official artwork is required.
    draw.polygon(((650, 42), (594, 170), (706, 170)), outline=RULE, width=2)
    draw.rectangle((635, 93, 665, 145), outline=MUTED, width=2)
    draw.line((629, 93, 671, 93), fill=MUTED, width=2)
    draw.line((624, 153, 676, 153), fill=MUTED, width=2)
    text(draw, (741, 59), f"{current:%m.%d}", 56, YELLOW, bold=True)
    text(draw, (746, 130), f"{current:%Y} / 周{'一二三四五六日'[current.weekday()]}", 22, MUTED)
    stats = (
        ("7日内截止", len(overview.sections[0].items)),
        ("24小时内截止", sum(item.deadline_at - overview.now <= 86_400 for item in overview.sections[0].items)),
        ("商店 / 月常", len(overview.sections[1].items)),
    )
    for index, (label, count) in enumerate(stats):
        x = MARGIN + index * 300
        draw.line((x, 210, x + 270, 210), fill=RULE)
        text(draw, (x, 230), f"{count:02d}", 36, YELLOW if index != 1 else RED, bold=True)
        text(draw, (x + 80, 240), label, 22, MUTED)
    y = 288
    for block in blocks:
        image.paste(block, (MARGIN, y))
        y += block.height + GAP

    footer_y = height - FOOTER_HEIGHT + 18
    draw.line((MARGIN, footer_y, WIDTH - MARGIN, footer_y), fill=RULE)
    footer = f"已同步事项 · {overview.timezone_name} · {current:%H:%M} 生成"
    text(draw, (MARGIN, footer_y + 22), footer, 20, MUTED)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


async def render_today_message(overview: TodayOverview) -> Message:
    try:
        image = await asyncio.to_thread(render_today_png, overview)
        return Message(MessageSegment.image(raw=image))
    except Exception as error:
        logger.warning("渲染今日方舟卡片失败，改用文字：error_type={}", type(error).__name__)
        return Message(build_today_text(overview))
