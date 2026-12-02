"""Build Milky messages from text, message segments and Markdown images."""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from string import punctuation
from tempfile import TemporaryDirectory

from nonebot import logger
from nonebot.adapters.milky import Message, MessageSegment

from .markdown import MAX_HEIGHT, MAX_WIDTH, render_markdown_to_pngs, run_render_job


_MARKDOWN_ESCAPES = str.maketrans({character: f"\\{character}" for character in punctuation})
# Panel fonts lack these decorative emoji used by command headings.
_PANEL_ICON = re.compile(r"^[📖📊🏆⚙📋🔔📅📝👥💬📦🌐🖥🔗]\ufe0f?\s*")
_RENDER_CACHE_MAX_ENTRIES = 32
_RENDER_CACHE_MAX_BYTES = 16 * 1024 * 1024
# Only the single render worker accesses cached PNG bytes; messages stay request-local.
_render_cache: OrderedDict[tuple[str, Path | None, int, int], tuple[bytes, ...]] = OrderedDict()


def _render_pngs(
    content: str, font_path: Path | None, max_width: int, max_height: int,
) -> tuple[bytes, ...]:
    key = (content, font_path, max_width, max_height)
    if key in _render_cache:
        _render_cache.move_to_end(key)
        return _render_cache[key]
    with TemporaryDirectory(prefix="qqbot-markdown-") as directory:
        paths = render_markdown_to_pngs(
            content, Path(directory) / "block.png", font_path=font_path,
            max_width=max_width, max_height=max_height,
        )
        pages = tuple(path.read_bytes() for path in paths)
    if sum(map(len, pages)) <= _RENDER_CACHE_MAX_BYTES:
        _render_cache[key] = pages
        while len(_render_cache) > _RENDER_CACHE_MAX_ENTRIES or sum(
            len(page) for cached in _render_cache.values() for page in cached
        ) > _RENDER_CACHE_MAX_BYTES:
            _render_cache.popitem(last=False)
    return pages


@dataclass(frozen=True)
class Markdown:
    """A Markdown block rendered as one or more PNG message segments."""

    content: str


async def render_text_panel(text: str) -> str | Message:
    """Render a selected multiline reply, preserving literal content and line breaks."""
    lines = text.strip().splitlines()
    if len(lines) < 2:
        return text
    escaped = [_PANEL_ICON.sub("", line).translate(_MARKDOWN_ESCAPES) for line in lines]
    content = f"## {escaped[0]}\n\n" + "  \n".join(escaped[1:])
    return await render_message(Markdown(content), fallback=text)


async def render_message(
    *parts: str | Message | MessageSegment | Markdown,
    font_path: Path | None = None,
    max_width: int = MAX_WIDTH,
    max_height: int = MAX_HEIGHT,
    fallback: str | Message | None = None,
) -> Message:
    """Keep part order; fall back to text if any Markdown block fails to render.

    Without an explicit fallback, Markdown source replaces image blocks on failure.
    Rendering and temporary file I/O run outside the event loop.
    """
    text_message = Message()
    for part in parts:
        text_message += part.content if isinstance(part, Markdown) else part
    if not any(isinstance(part, Markdown) and part.content.strip() for part in parts):
        return text_message

    def render() -> Message:
        message = Message()
        for part in parts:
            if not isinstance(part, Markdown):
                message += part
            elif part.content.strip():
                for page in _render_pngs(part.content, font_path, max_width, max_height):
                    message += MessageSegment.image(raw=page)
        return message

    try:
        return await run_render_job(render)
    except Exception as error:
        logger.warning(
            "渲染 Markdown 消息失败，改用文字：error_type={}", type(error).__name__
        )
        return Message(fallback) if fallback is not None else text_message
