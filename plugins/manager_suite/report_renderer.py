from __future__ import annotations

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


MARGIN_X = 56
MARGIN_Y = 56
MAX_WIDTH = 1280
LINE_GAP = 8
BLOCK_GAP = 12

PAGE_BG = (255, 255, 255)
TEXT_COLOR = (28, 28, 34)
MUTED_COLOR = (84, 86, 96)
ACCENT_COLOR = (31, 96, 196)
RULE_COLOR = (210, 212, 220)

FONT_CANDIDATES = (
    "/mnt/c/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


def _font_path(preferred: Path | None = None) -> Path | None:
    candidates = [preferred] if preferred else []
    candidates.extend(Path(candidate) for candidate in FONT_CANDIDATES)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _load_font(path: Path | None, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if path is not None:
        try:
            return ImageFont.truetype(str(path), size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _strip_inline(text: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    return text.strip()


def _wrap(text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_width: int) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines() or [""]:
        line = raw.rstrip() or " "
        while font.getlength(line) > max_width:
            low, high = 0, len(line)
            while low < high:
                mid = (low + high + 1) // 2
                if font.getlength(line[:mid]) <= max_width:
                    low = mid
                else:
                    high = mid - 1
            if low <= 0:
                low = 1
            lines.append(line[:low].rstrip())
            line = line[low:].lstrip()
        lines.append(line)
    return lines


def _heading_level(text: str) -> int | None:
    match = re.match(r"^(#{1,3})\s+(.+)$", text)
    if not match:
        return None
    return len(match.group(1))


def _numbered_prefix(text: str) -> tuple[str, str] | None:
    match = re.match(r"^(\d+[.、)])\s*(.*)$", text)
    if not match:
        return None
    return match.group(1), match.group(2)


def _build_blocks(markdown_text: str) -> list[tuple[str, str | None, list[str]]]:
    blocks: list[tuple[str, str | None, list[str]]] = []
    font_path = _font_path()
    body_font = _load_font(font_path, 19)
    max_width = MAX_WIDTH - MARGIN_X * 2
    in_code = False
    code_lines: list[str] = []

    def flush_code() -> None:
        nonlocal code_lines
        if code_lines:
            blocks.append(("code", None, code_lines))
            code_lines = []

    for raw in markdown_text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            if in_code:
                flush_code()
                in_code = False
            else:
                flush_code()
                in_code = True
            continue
        if in_code:
            code_lines.append(raw)
            continue
        if not stripped:
            continue
        if re.fullmatch(r"[-*_]{3,}", stripped):
            blocks.append(("rule", None, []))
            continue
        level = _heading_level(stripped)
        if level is not None:
            font = _load_font(font_path, 30 if level == 1 else 25 if level == 2 else 21)
            blocks.append(("heading", str(level), _wrap(_strip_inline(stripped), font, max_width)))
            continue
        if stripped.startswith(("> ", ">")):
            blocks.append(
                ("quote", None, _wrap(_strip_inline(stripped[1:].strip()), body_font, max_width))
            )
            continue
        if stripped.startswith(("- ", "* ", "+ ")):
            content = stripped[2:].strip()
            blocks.append(("bullet", None, _wrap(_strip_inline(content), body_font, max_width)))
            continue
        numbered = _numbered_prefix(stripped)
        if numbered is not None:
            prefix, content = numbered
            wrapped = _wrap(_strip_inline(content), body_font, max_width)
            lines = [f"{prefix} {wrapped[0]}"] if wrapped else [prefix]
            lines.extend(wrapped[1:])
            blocks.append(("numbered", None, lines))
            continue
        blocks.append(("paragraph", None, _wrap(_strip_inline(stripped), body_font, max_width)))
    flush_code()
    return blocks


def render_markdown_to_png(
    markdown_text: str,
    output_path: Path,
    *,
    font_path: Path | None = None,
    max_width: int = MAX_WIDTH,
) -> Path:
    resolved_font = _font_path(font_path)
    body_font = _load_font(resolved_font, 19)
    blocks = _build_blocks(markdown_text)
    width = max(640, min(max_width, 1600))
    text_width = width - MARGIN_X * 2

    line_heights: list[tuple[str, int, int]] = []
    for block_type, level, lines in blocks:
        if block_type == "rule":
            line_heights.append((block_type, 0, 18))
            continue
        if block_type == "heading":
            size = 30 if level == "1" else 25 if level == "2" else 21
            font = _load_font(resolved_font, size)
            wrapped: list[str] = []
            for line in lines:
                wrapped.extend(_wrap(line, font, text_width))
            line_heights.append((block_type, size + 10, len(wrapped) * (size + 10)))
            continue
        if block_type == "code":
            font = _load_font(resolved_font, 17)
            wrapped = []
            for line in lines:
                wrapped.extend(_wrap(line, font, text_width))
            line_heights.append((block_type, 28, len(wrapped) * 28))
            continue
        font = _load_font(resolved_font, 19)
        wrapped = []
        for line in lines:
            wrapped.extend(_wrap(line, font, text_width))
        line_heights.append((block_type, 28, len(wrapped) * 28))

    total_height = sum(height for _, _, height in line_heights)
    total_height += BLOCK_GAP * max(0, len(line_heights) - 1)
    total_height += MARGIN_Y * 2
    image = Image.new("RGB", (width, total_height), PAGE_BG)
    draw = ImageDraw.Draw(image)
    y = MARGIN_Y
    for (block_type, level, _), (_, line_height, _) in zip(blocks, line_heights):
        if block_type == "rule":
            y += 8
            draw.line((MARGIN_X, y, width - MARGIN_X, y), fill=RULE_COLOR, width=2)
            y += 10
            continue
        if block_type == "heading":
            size = 30 if level == "1" else 25 if level == "2" else 21
            font = _load_font(resolved_font, size)
            color = ACCENT_COLOR if level == "1" else TEXT_COLOR
            for line in lines:
                draw.text((MARGIN_X, y), line, font=font, fill=color)
                y += size + 10
        elif block_type == "quote":
            draw.rectangle(
                (MARGIN_X, y, MARGIN_X + 6, y + len(lines) * line_height),
                fill=ACCENT_COLOR,
            )
            font = _load_font(resolved_font, 19)
            for line in lines:
                draw.text((MARGIN_X + 18, y), line, font=font, fill=MUTED_COLOR)
                y += 28
        elif block_type == "code":
            font = _load_font(resolved_font, 17)
            for line in lines:
                draw.text((MARGIN_X, y), line, font=font, fill=MUTED_COLOR)
                y += 28
        else:
            font = _load_font(resolved_font, 19)
            for line in lines:
                draw.text((MARGIN_X, y), line, font=font, fill=TEXT_COLOR)
                y += 28
        y += BLOCK_GAP
    image.save(output_path, format="PNG")
    return output_path
