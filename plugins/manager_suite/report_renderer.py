from __future__ import annotations

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


MARGIN_X = 56
MARGIN_Y = 56
MAX_WIDTH = 1280
MAX_HEIGHT = 4096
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


def _build_blocks(
    markdown_text: str,
    *,
    fonts: dict[str, ImageFont.FreeTypeFont | ImageFont.ImageFont],
    text_width: int,
) -> list[tuple[str, str | None, list[str]]]:
    blocks: list[tuple[str, str | None, list[str]]] = []
    body_font = fonts["body"]
    in_code = False
    code_lines: list[str] = []

    def flush_code() -> None:
        nonlocal code_lines
        if code_lines:
            wrapped: list[str] = []
            for line in code_lines:
                wrapped.extend(_wrap(line, fonts["code"], text_width))
            blocks.append(("code", None, wrapped))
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
            font = fonts[f"heading_{level}"]
            blocks.append(
                ("heading", str(level), _wrap(_strip_inline(stripped), font, text_width))
            )
            continue
        if stripped.startswith(("> ", ">")):
            blocks.append(
                (
                    "quote",
                    None,
                    _wrap(_strip_inline(stripped[1:].strip()), body_font, text_width - 18),
                )
            )
            continue
        if stripped.startswith(("- ", "* ", "+ ")):
            content = stripped[2:].strip()
            blocks.append(
                ("bullet", None, _wrap(f"• {_strip_inline(content)}", body_font, text_width))
            )
            continue
        numbered = _numbered_prefix(stripped)
        if numbered is not None:
            prefix, content = numbered
            wrapped = _wrap(_strip_inline(content), body_font, text_width)
            lines = [f"{prefix} {wrapped[0]}"] if wrapped else [prefix]
            lines.extend(wrapped[1:])
            blocks.append(("numbered", None, lines))
            continue
        blocks.append(
            ("paragraph", None, _wrap(_strip_inline(stripped), body_font, text_width))
        )
    flush_code()
    return blocks


def render_markdown_to_pngs(
    markdown_text: str,
    output_path: Path,
    *,
    font_path: Path | None = None,
    max_width: int = MAX_WIDTH,
    max_height: int = MAX_HEIGHT,
) -> list[Path]:
    resolved_font = _font_path(font_path)
    width = max(640, min(max_width, 1600))
    page_height_limit = max(640, min(max_height, 8192))
    text_width = width - MARGIN_X * 2
    fonts = {
        "body": _load_font(resolved_font, 19),
        "code": _load_font(resolved_font, 17),
        "heading_1": _load_font(resolved_font, 30),
        "heading_2": _load_font(resolved_font, 25),
        "heading_3": _load_font(resolved_font, 21),
    }
    blocks = _build_blocks(
        markdown_text,
        fonts=fonts,
        text_width=text_width,
    )

    rows: list[tuple[str, str | None, str, int]] = []
    for block_type, level, lines in blocks:
        if block_type == "rule":
            rows.append((block_type, level, "", 18))
            continue
        if block_type == "heading":
            size = 30 if level == "1" else 25 if level == "2" else 21
            line_height = size + 10
        else:
            line_height = 28
        rows.extend((block_type, level, line, line_height) for line in lines)
        rows.append(("gap", None, "", BLOCK_GAP))
    if rows and rows[-1][0] == "gap":
        rows.pop()

    pages: list[list[tuple[str, str | None, str, int]]] = [[]]
    used_height = MARGIN_Y * 2
    for row in rows:
        if pages[-1] and used_height + row[3] > page_height_limit:
            pages.append([])
            used_height = MARGIN_Y * 2
        pages[-1].append(row)
        used_height += row[3]

    output_paths: list[Path] = []
    for page_number, page_rows in enumerate(pages, start=1):
        content_height = sum(row[3] for row in page_rows)
        image_height = max(1, MARGIN_Y * 2 + content_height)
        image = Image.new("RGB", (width, image_height), PAGE_BG)
        draw = ImageDraw.Draw(image)
        y = MARGIN_Y
        for block_type, level, line, line_height in page_rows:
            if block_type == "gap":
                y += line_height
                continue
            if block_type == "rule":
                draw.line(
                    (MARGIN_X, y + 8, width - MARGIN_X, y + 8),
                    fill=RULE_COLOR,
                    width=2,
                )
                y += line_height
                continue
            if block_type == "heading":
                font = fonts[f"heading_{level}"]
                color = ACCENT_COLOR if level == "1" else TEXT_COLOR
                x = MARGIN_X
            elif block_type == "quote":
                draw.rectangle(
                    (MARGIN_X, y, MARGIN_X + 6, y + line_height),
                    fill=ACCENT_COLOR,
                )
                font = fonts["body"]
                color = MUTED_COLOR
                x = MARGIN_X + 18
            elif block_type == "code":
                font = fonts["code"]
                color = MUTED_COLOR
                x = MARGIN_X
            else:
                font = fonts["body"]
                color = TEXT_COLOR
                x = MARGIN_X
            draw.text((x, y), line, font=font, fill=color)
            y += line_height
        page_path = (
            output_path
            if page_number == 1
            else output_path.with_name(
                f"{output_path.stem}_{page_number}{output_path.suffix}"
            )
        )
        image.save(page_path, format="PNG")
        output_paths.append(page_path)
    return output_paths


def render_markdown_to_png(
    markdown_text: str,
    output_path: Path,
    *,
    font_path: Path | None = None,
    max_width: int = MAX_WIDTH,
) -> Path:
    return render_markdown_to_pngs(
        markdown_text,
        output_path,
        font_path=font_path,
        max_width=max_width,
    )[0]
