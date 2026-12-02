from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from pathlib import Path
from typing import ParamSpec, TypeVar

from markdown_it import MarkdownIt
from markdown_it.token import Token
from PIL import Image, ImageDraw, ImageFont


MARGIN_X = 56
MARGIN_Y = 56
MAX_WIDTH = 1280
MAX_HEIGHT = 4096
BLOCK_GAP = 18
TABLE_PADDING = 14
PANEL_PADDING = 18

PAGE_BG = (255, 255, 255)
TEXT_COLOR = (35, 45, 59)
MUTED_COLOR = (92, 107, 124)
ACCENT_COLOR = (37, 91, 148)
RULE_COLOR = (218, 226, 234)
PANEL_BG = (245, 248, 251)
TABLE_HEAD_BG = (232, 240, 248)
INLINE_CODE_BG = (235, 240, 246)

FONT_CANDIDATES = (
    "/mnt/c/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)
BUNDLED_FONT = Path(__file__).parent / "resources" / "fonts" / "NotoSansSC-Regular.otf"
BUNDLED_BOLD_FONT = BUNDLED_FONT.with_name("NotoSansSC-Bold.otf")

RENDER_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qqbot-render")
_P = ParamSpec("_P")
_T = TypeVar("_T")


async def run_render_job(
    operation: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs,
) -> _T:
    """Keep rendering off the shared I/O pool, including after caller cancellation."""
    context = copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        RENDER_EXECUTOR, partial(context.run, operation, *args, **kwargs),
    )


@dataclass(frozen=True)
class _Span:
    text: str
    styles: frozenset[str] = frozenset()
    indent: float = 0


@dataclass
class _Row:
    kind: str
    height: int
    spans: list[_Span] = field(default_factory=list)
    level: str | None = None
    cells: list[list[_Span]] = field(default_factory=list)
    widths: list[float] = field(default_factory=list)
    start: bool = False
    end: bool = False


@lru_cache(maxsize=32)
def _font_path(preferred: Path | None = None, *, bold: bool = False) -> Path:
    candidates = [preferred] if preferred and preferred != BUNDLED_FONT else []
    candidates.append(BUNDLED_FONT)
    candidates.extend(Path(candidate) for candidate in FONT_CANDIDATES)
    if bold:
        candidates = [
            candidate.with_name(
                "msyhbd.ttc" if candidate.name == "msyh.ttc"
                else candidate.name.replace("-Regular", "-Bold")
            )
            for candidate in candidates
            if candidate.name == "msyh.ttc" or "-Regular" in candidate.name
        ]
    for candidate in candidates:
        try:
            font = ImageFont.truetype(str(candidate), size=19)
        except OSError:
            continue
        # Missing Chinese glyphs produce the same replacement box.
        if bytes(font.getmask("中")) != bytes(font.getmask("文")):
            return candidate
    raise OSError(
        f"未找到可用中文{'粗体' if bold else ''}字体，请恢复项目自带字体，"
        "或通过 ANALYSIS_REPORT_FONT_PATH 指定中文字体。"
    )


def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size=size)


def _inline_spans(tokens: list[Token]) -> list[_Span]:
    parts: list[_Span] = []
    styles: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type == "link_open":
            end = index + 1
            while end < len(tokens) and tokens[end].type != "link_close":
                end += 1
            label = _inline_spans(tokens[index + 1:end])
            href = token.attrGet("href") or ""
            parts.extend(replace(span, styles=span.styles | set(styles) | {"link"}) for span in label)
            if href and href != "".join(span.text for span in label):
                parts.append(_Span(f" ({href})", frozenset([*styles, "muted"])))
            index = end
        elif token.type in {"strong_open", "em_open", "s_open"}:
            styles.append(token.type.removesuffix("_open"))
        elif token.type in {"strong_close", "em_close", "s_close"}:
            styles.remove(token.type.removesuffix("_close"))
        elif token.type in {"text", "code_inline", "html_inline"}:
            span_styles = [*styles, "code"] if token.type == "code_inline" else styles
            parts.append(_Span(token.content, frozenset(span_styles)))
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append(_Span("\n"))
        elif token.type == "image":
            parts.extend(_inline_spans(token.children or []))
        index += 1
    return parts


def _wrap_spans(
    spans: list[_Span], font: ImageFont.FreeTypeFont, max_width: float,
    *, preserve_whitespace: bool = False, bold_font: ImageFont.FreeTypeFont | None = None,
) -> list[list[_Span]]:
    lines: list[list[_Span]] = []
    line: list[_Span] = []
    used = 0.0
    for span in spans:
        span_font = bold_font if bold_font is not None and "strong" in span.styles else font
        for index, remaining in enumerate(span.text.split("\n")):
            if index:
                lines.append(line)
                line, used = [], 0.0
            while remaining:
                low, high = 0, len(remaining)
                while low < high:
                    mid = (low + high + 1) // 2
                    if span_font.getlength(remaining[:mid]) <= max_width - used:
                        low = mid
                    else:
                        high = mid - 1
                if low == 0 and line:
                    lines.append(line)
                    line, used = [], 0.0
                    continue
                cut = max(1, low)
                if cut < len(remaining) and not preserve_whitespace and "code" not in span.styles:
                    space = remaining.rfind(" ", 0, cut + 1)
                    if space > cut // 2:
                        cut = min(cut, space + 1)
                    if cut > 1 and remaining[cut] in "，。！？；：、）》】」』”’":
                        cut -= 1
                part = remaining[:cut]
                line.append(replace(span, text=part))
                used += span_font.getlength(part)
                remaining = remaining[cut:]
                if remaining:
                    lines.append(line)
                    line, used = [], 0.0
    if line or not lines:
        lines.append(line)
    return lines


def _draw_spans(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    spans: list[_Span],
    font: ImageFont.FreeTypeFont,
    color: tuple[int, int, int] = TEXT_COLOR,
    *,
    bold_font: ImageFont.FreeTypeFont | None = None,
) -> None:
    x, y = xy
    for span in spans:
        x += span.indent
        if not span.text:
            continue
        span_font = bold_font if bold_font is not None and "strong" in span.styles else font
        width = span_font.getlength(span.text)
        fill = color
        if "link" in span.styles or "em" in span.styles or "code" in span.styles:
            fill = ACCENT_COLOR
        if "muted" in span.styles or "s" in span.styles:
            fill = MUTED_COLOR
        if "code" in span.styles and span.text.strip():
            draw.rounded_rectangle(
                (x - 2, y - 3, x + width + 2, y + font.size + 5),
                radius=4, fill=INLINE_CODE_BG,
            )
        draw.text(
            (x, y + font.size), span.text, font=span_font, fill=fill, anchor="ls",
        )
        if "s" in span.styles:
            draw.line((x, y + font.size * 0.55, x + width, y + font.size * 0.55), fill=fill)
        x += width


def _table_widths(
    rows: list[list[list[_Span]]], font: ImageFont.FreeTypeFont,
    bold_font: ImageFont.FreeTypeFont, text_width: int,
) -> list[float]:
    count = len(rows[0])
    natural = [max(
        72,
        max(sum(
            (bold_font if row_index == 0 or "strong" in span.styles else font).getlength(span.text)
            for span in row[index]
        ) for row_index, row in enumerate(rows))
        + TABLE_PADDING * 2 + 4,
    ) for index in range(count)]
    if sum(natural) <= text_width:
        extra = (text_width - sum(natural)) / count
        return [width + extra for width in natural]
    minimum = [min(160, width) for width in natural]
    if sum(minimum) >= text_width:
        return [width / sum(minimum) * text_width for width in minimum]
    extra = sum(natural) - sum(minimum)
    return [base + (width - base) / extra * (text_width - sum(minimum))
            for base, width in zip(minimum, natural)]


def _build_blocks(
    markdown_text: str,
    *,
    fonts: dict[str, ImageFont.FreeTypeFont],
    text_width: int,
) -> list[tuple[str, str | None, list[list[_Span]]]]:
    blocks: list[tuple[str, str | None, list[list[_Span]]]] = []
    body_font = fonts["body"]
    heading: str | None = None
    quote_depth = 0
    lists: list[int | None] = []
    item_prefix = ""
    table_cells: list[list[_Span]] | None = None
    table_header = False
    tokens = MarkdownIt("commonmark", {"html": False}).enable(
        ["table", "strikethrough"]
    ).parse(markdown_text)

    for token in tokens:
        kind = token.type
        if kind == "heading_open":
            heading = str(min(int(token.tag[1:]), 3))
        elif kind == "heading_close":
            heading = None
        elif kind == "blockquote_open":
            quote_depth += 1
        elif kind == "blockquote_close":
            quote_depth -= 1
        elif kind in {"bullet_list_open", "ordered_list_open"}:
            lists.append(
                int(token.attrGet("start") or 1)
                if kind == "ordered_list_open" else None
            )
        elif kind in {"bullet_list_close", "ordered_list_close"}:
            lists.pop()
        elif kind == "list_item_open":
            number = lists[-1]
            item_prefix = "• " if number is None else f"{number}. "
            if number is not None:
                lists[-1] = number + 1
        elif kind == "list_item_close":
            item_prefix = ""
        elif kind == "thead_open":
            table_header = True
        elif kind == "thead_close":
            table_header = False
        elif kind == "tr_open":
            table_cells = []
        elif kind == "tr_close":
            blocks.append((
                "table_head" if table_header else "table_row", None, table_cells or []
            ))
            table_cells = None
        elif kind == "table_close":
            blocks.append(("gap", None, []))
        elif kind == "inline":
            content = _inline_spans(token.children or [])
            if table_cells is not None:
                table_cells.append(content)
                continue
            font = fonts[f"heading_{heading}"] if heading else body_font
            block_type = (
                "heading" if heading else "quote" if quote_depth else "paragraph"
            )
            indent = "    " * max(0, len(lists) - 1)
            prefix = indent + item_prefix
            item_prefix = ""
            available = text_width - (PANEL_PADDING * 2 if quote_depth else 0)
            wrapped = _wrap_spans(
                content, font, available - font.getlength(prefix) - 4,
                bold_font=fonts["body_bold"] if not heading else None,
            )
            lines = [[_Span(prefix), *wrapped[0]]]
            lines.extend([_Span("", indent=font.getlength(prefix)), *line] for line in wrapped[1:])
            blocks.append((block_type, heading, lines))
        elif kind in {"fence", "code_block"}:
            blocks.append(("code", None, _wrap_spans(
                [_Span(token.content.removesuffix("\n").expandtabs(4))],
                fonts["code"], text_width - PANEL_PADDING * 2,
                preserve_whitespace=True,
            )))
        elif kind == "hr":
            blocks.append(("rule", None, []))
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
    resolved_bold_font = _font_path(resolved_font, bold=True)
    width = max(640, min(max_width, 1600))
    page_height_limit = max(640, min(max_height, 8192))
    text_width = width - MARGIN_X * 2
    fonts = {
        "body": _load_font(resolved_font, 24),
        "body_bold": _load_font(resolved_bold_font, 24),
        "code": _load_font(resolved_font, 22),
        "heading_1": _load_font(resolved_bold_font, 40),
        "heading_2": _load_font(resolved_bold_font, 32),
        "heading_3": _load_font(resolved_bold_font, 27),
    }
    blocks = _build_blocks(
        markdown_text,
        fonts=fonts,
        text_width=text_width,
    )

    rows: list[_Row] = []
    widths: list[float] = []
    for block_index, (block_type, level, lines) in enumerate(blocks):
        if block_type == "rule":
            rows.append(_Row(block_type, 24))
            continue
        if block_type in {"table_head", "table_row"}:
            if block_type == "table_head":
                table = []
                for following, _, cells in blocks[block_index:]:
                    if following not in {"table_head", "table_row"}:
                        break
                    table.append(cells)
                widths = _table_widths(table, fonts["body"], fonts["body_bold"], text_width)
            table_font = fonts["body_bold"] if block_type == "table_head" else fonts["body"]
            cells = [_wrap_spans(
                cell, table_font, max(1, cell_width - TABLE_PADDING * 2 - 4),
                bold_font=fonts["body_bold"],
            ) for cell, cell_width in zip(lines, widths)]
            count = max(map(len, cells))
            for index in range(count):
                rows.append(_Row(
                    block_type, 38 + (8 if index == 0 else 0) + (8 if index == count - 1 else 0),
                    cells=[cell[index] if index < len(cell) else [] for cell in cells],
                    widths=widths, start=index == 0, end=index == count - 1,
                ))
            continue
        if block_type == "heading":
            if rows and rows[-1].kind != "gap":
                rows.append(_Row("gap", BLOCK_GAP))
            if rows:
                rows[-1].height += 10
            line_height = fonts[f"heading_{level}"].size + 18
        elif block_type == "code":
            line_height = 34
        else:
            line_height = 38
        for index, line in enumerate(lines):
            start, end = index == 0, index == len(lines) - 1
            padding = 12 * (int(start) + int(end)) if block_type in {"code", "quote"} else 0
            rows.append(_Row(
                block_type, line_height + padding, spans=line, level=level, start=start, end=end,
            ))
        rows.append(_Row("gap", BLOCK_GAP))
    if rows and rows[-1].kind == "gap":
        rows.pop()

    pages: list[list[_Row]] = [[]]
    used_height = MARGIN_Y * 2
    for index, row in enumerate(rows):
        needed = row.height
        if row.kind == "heading" and (index == 0 or rows[index - 1].kind != "heading"):
            end = index + 1
            while end < len(rows) and rows[end].kind in {"heading", "gap"}:
                needed += rows[end].height
                end += 1
            if end < len(rows):
                needed += rows[end].height
            needed = min(needed, page_height_limit - MARGIN_Y * 2)
        elif row.cells and row.start:
            end = index
            while not rows[end].end:
                end += 1
            row_height = sum(part.height for part in rows[index:end + 1])
            if row_height <= page_height_limit - MARGIN_Y * 2:
                needed = row_height
        if pages[-1] and used_height + needed > page_height_limit:
            while pages[-1] and pages[-1][-1].kind == "gap":
                pages[-1].pop()
            pages.append([])
            used_height = MARGIN_Y * 2
        if not pages[-1] and row.kind == "gap":
            continue
        pages[-1].append(row)
        used_height += row.height
    if len(pages) > 1 and not pages[-1]:
        pages.pop()

    output_paths: list[Path] = []
    for page_number, page_rows in enumerate(pages, start=1):
        content_height = sum(row.height for row in page_rows)
        image_height = max(1, MARGIN_Y * 2 + content_height)
        image = Image.new("RGB", (width, image_height), PAGE_BG)
        draw = ImageDraw.Draw(image)
        y = MARGIN_Y
        alternate = False
        for row_index, row in enumerate(page_rows):
            if row.kind in {"code", "quote"} and (
                row_index == 0 or page_rows[row_index - 1].kind != row.kind
            ):
                panel_height = 0
                for following in page_rows[row_index:]:
                    if following.kind != row.kind:
                        break
                    panel_height += following.height
                draw.rounded_rectangle(
                    (MARGIN_X, y, width - MARGIN_X, y + panel_height),
                    radius=10, fill=PANEL_BG,
                )
                if row.kind == "quote":
                    draw.rectangle(
                        (MARGIN_X, y + 8, MARGIN_X + 4, y + panel_height - 8),
                        fill=ACCENT_COLOR,
                    )
            if row.cells:
                if row.kind == "table_head":
                    alternate = False
                elif row.start:
                    alternate = not alternate
                draw.rectangle(
                    (MARGIN_X, y, width - MARGIN_X, y + row.height),
                    fill=TABLE_HEAD_BG if row.kind == "table_head" else PANEL_BG if alternate else PAGE_BG,
                )
                if row.start or row_index == 0:
                    draw.line((MARGIN_X, y, width - MARGIN_X, y), fill=RULE_COLOR)
                if row.end or row_index == len(page_rows) - 1:
                    draw.line(
                        (MARGIN_X, y + row.height, width - MARGIN_X, y + row.height),
                        fill=RULE_COLOR,
                    )
                x = float(MARGIN_X)
                for cell, cell_width in zip(row.cells, row.widths):
                    draw.line((x, y, x, y + row.height), fill=RULE_COLOR)
                    _draw_spans(
                        draw, (x + TABLE_PADDING, y + (8 if row.start else 0) + 5),
                        cell, fonts["body_bold"] if row.kind == "table_head" else fonts["body"],
                        bold_font=fonts["body_bold"],
                    )
                    x += cell_width
                draw.line(
                    (width - MARGIN_X, y, width - MARGIN_X, y + row.height),
                    fill=RULE_COLOR,
                )
                y += row.height
                continue
            if row.kind == "gap":
                y += row.height
                continue
            if row.kind == "rule":
                draw.line(
                    (MARGIN_X, y + 12, width - MARGIN_X, y + 12),
                    fill=RULE_COLOR,
                )
                y += row.height
                continue
            font = fonts[f"heading_{row.level}"] if row.kind == "heading" else fonts[
                "code" if row.kind == "code" else "body"
            ]
            color = MUTED_COLOR if row.kind == "quote" else TEXT_COLOR
            x = MARGIN_X + (PANEL_PADDING if row.kind in {"code", "quote"} else 0)
            top_padding = 12 if row.kind in {"code", "quote"} and row.start else 0
            _draw_spans(
                draw, (x, y + top_padding + 5), row.spans, font, color,
                bold_font=fonts["body_bold"] if row.kind != "heading" else None,
            )
            y += row.height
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
