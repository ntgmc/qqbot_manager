"""Public documentation built exclusively from checked-in documentation and help."""

from __future__ import annotations

import re
from dataclasses import asdict
from functools import lru_cache
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from aiohttp import web
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline

from plugins.versions import PLUGIN_VERSIONS
from plugins.bot_core.database import plugin_config
from plugins.bot_core.site_footer import FOOTER_MARKER, render_filing_links

from plugins.bot_core.interaction import (
    COMMAND_SPECS,
    HELP_CATEGORIES,
    HELP_CATEGORY_BY_WORD,
    HELP_ONLY_SPECS,
    HELP_PLUGIN_BY_WORD,
    ROLE_LABEL,
)

ROOT = Path(__file__).resolve().parents[2]
DOCS_PATH = ROOT / "docs" / "README.md"
TEMPLATE_PATH = Path(__file__).with_name("public_docs.html")
NOTES_PATH = ROOT / "docs" / "commands.md"
# Only these checked-in documents may be published; never walk the filesystem.
MANUALS = (
    ("core", "Bot 公共核心", "plugins/bot_core/README.md"),
    ("markdown", "Markdown 消息", "docs/markdown_messages.md"),
    ("manager", "管理套件", "plugins/manager_suite/README.md"),
    ("call-admin", "管理召唤", "plugins/call_admin/README.md"),
    ("prts", "PRTS 查询", "plugins/prts_difficulty/README.md"),
    ("farming", "方舟刷图", "plugins/arknights_farming/README.md"),
    ("maa", "MAA 下载", "plugins/maa_download/README.md"),
    ("reminders", "截止提醒", "plugins/arknights_reminders/README.md"),
    ("guess", "猜干员", "plugins/operator_guess/README.md"),
    ("requests", "请求管理", "plugins/request_manager/README.md"),
    ("codex-notify", "Codex 通知", "plugins/codex_notify/README.md"),
    ("deployment", "部署维护", "DEPLOYMENT.md"),
    ("integration", "网站集成", "WEBSITE_INTEGRATION.md"),
    ("project", "项目指南", "README.md"),
)
PLUGIN_MANUAL = {
    "bot_core": "core",
    "manager_suite": "manager", "call_admin": "call-admin",
    "prts_difficulty": "prts", "maa_download": "maa",
    "arknights_farming": "farming",
    "arknights_reminders": "reminders", "operator_guess": "guess",
    "request_manager": "requests",
    "codex_notify": "codex-notify",
}
LINE_BREAK_RE = re.compile(r"<br[ \t]*/?>", re.IGNORECASE)


def _line_break(state: StateInline, silent: bool) -> bool:
    match = LINE_BREAK_RE.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        state.push("hardbreak", "br", 0)
    state.pos = match.end()
    return True


def slug(text: str) -> str:
    return "".join(c.lower() if c.isalnum() or c in "-_" else "-" for c in text).strip("-")


def render_markdown(source: str, *, prefix: str = "guide", path: Path = DOCS_PATH) -> tuple[str, list[tuple[str, str]]]:
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    md.disable("image")
    md.inline.ruler.before("html_inline", "line_break", _line_break)
    tokens = md.parse(source)
    headings: list[tuple[str, str]] = []
    counts: dict[str, int] = {}
    public_paths = {ROOT / relative: key for key, _, relative in MANUALS}
    public_paths[DOCS_PATH] = "guide"
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            text = tokens[index + 1].content
            base = slug(text)
            count = counts.get(base, 0)
            counts[base] = count + 1
            anchor = f"{prefix}-{base}" + (f"-{count}" if count else "")
            token.attrSet("id", anchor)
            if int(token.tag[1:]) <= 2:
                headings.append((anchor, text))
        for child in token.children or ():
            if child.type != "link_open":
                continue
            href = child.attrGet("href") or ""
            parsed = urlsplit(href)
            if parsed.scheme in {"http", "https"} and parsed.netloc:
                child.attrSet("target", "_blank")
                child.attrSet("rel", "noopener noreferrer")
            elif not parsed.scheme and not parsed.netloc:
                target = (path.parent / unquote(parsed.path)).resolve() if parsed.path else path
                target_prefix = public_paths.get(target)
                if target_prefix:
                    fragment = slug(unquote(parsed.fragment))
                    child.attrSet("href", f"#{target_prefix}-{fragment}" if fragment else f"#{target_prefix}")
                else:
                    # Source-code and configuration links are text, not public files.
                    child.attrs.pop("href", None)
            else:
                child.attrs.pop("href", None)
    return md.renderer.render(tokens, md.options, {}), headings


def command_payload() -> list[dict]:
    rows = []
    for spec in (*COMMAND_SPECS, *HELP_ONLY_SPECS):
        plugin = HELP_PLUGIN_BY_WORD.get(
            spec.word, spec.handler if spec.handler in PLUGIN_VERSIONS else "manager_suite"
        )
        row = asdict(spec)
        row.update(
            id=f"command-{spec.scope}-{slug(spec.word)}-{slug(spec.usage)}",
            category=HELP_CATEGORY_BY_WORD.get(spec.word, "Bot与网站服务"),
            plugin=plugin,
            role_label="群主或网站维护者" if spec.handler == "website_reward_manager" else ROLE_LABEL[spec.minimum_role],
            manual=PLUGIN_MANUAL.get(plugin, "manager"),
        )
        rows.append(row)
    return rows


def command_notes() -> dict[str, str]:
    source = NOTES_PATH.read_text(encoding="utf-8")
    lines = source.splitlines()
    tokens = MarkdownIt("commonmark").parse(source)
    starts = [
        (tokens[index + 1].content, token.map[0])
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.tag == "h2" and token.map
    ]
    return {
        word: "\n".join(lines[start + 1:starts[index + 1][1] if index + 1 < len(starts) else len(lines)]).strip()
        for index, (word, start) in enumerate(starts)
    }


def command_markdown(row: dict) -> str:
    if row["private_only"]:
        entry = "好友私聊或群临时会话。" if row["handler"] == "website_registration" else "好友私聊。"
    elif row["handler"] == "web_admin":
        entry = "群聊或好友私聊；登录链接通过私聊发送。"
    elif row["handler"].startswith("website_reward"):
        entry = "已启用网站账号集成的网站通知群，不支持跨群或私聊操作。"
    elif row["handler"] == "website_status":
        entry = "已启用网站状态集成的通知群。"
    elif row["management_only"]:
        entry = "专用管理群或好友私聊。"
    elif row["plugin"] != "manager_suite" and row["scope"] == "group":
        entry = "已启用对应插件的群聊。"
    elif row["scope"] == "global":
        entry = "专用管理群或好友私聊。"
    elif row["direct_management_entry"]:
        entry = "受管群、专用管理群或好友私聊，可直接发送命令。"
    else:
        entry = "受管群；跨群操作时，在命令前加群号或别名。"
    permission = row['role_label'] if row['handler'] == 'website_reward_manager' else row['role_label'] + '及以上'
    text = (
        f"### {row['word']}\n\n{row['description']}\n\n"
        f"```text\n{row['usage']}\n```\n\n"
        f"- 权限：{permission}。\n"
        f"- 使用位置：{entry}\n"
        f"- 插件：`{row['plugin']}`。\n"
    )
    if row["confirmation"]:
        text += "- 修改操作需按预览确认。\n"
    return text


@lru_cache(maxsize=1)
def build_documentation() -> tuple[str, str]:
    source = DOCS_PATH.read_text(encoding="utf-8")
    content, headings = render_markdown(source)
    navigation = "".join(f'<a href="#{escape(anchor)}">{escape(title)}</a>' for anchor, title in headings[1:])
    rows = command_payload()
    notes = command_notes()
    commands = []
    raw = [source, "\n## 命令完整参考\n"]
    for row in rows:
        markdown = command_markdown(row)
        markdown += "\n\n" + notes.get(row["word"], "详细用法见对应功能手册及聊天帮助。")
        body, _ = render_markdown(markdown.split("\n\n", 1)[1], prefix=row["id"])
        attrs = " ".join(f'data-{key}="{escape(row[key], quote=True)}"' for key in ("category", "minimum_role", "scope"))
        commands.append(
            f'<details class="command" id="{escape(row["id"])}" {attrs}>'
            f'<summary><span class="command-heading">'
            f'<span class="command-title">{escape(row["word"])}</span>'
            f'<span class="command-meta">{escape(row["category"])} · '
            f'{"群命令" if row["scope"] == "group" else "全局命令"} · '
            f'{escape(row["role_label"])}</span></span>'
            f'<code>{escape(row["usage"])}</code>'
            f'<span class="command-description">{escape(row["description"])}</span></summary>'
            f'<div class="command-body">{body}'
            f'<p><a href="#{row["manual"]}">查看功能手册</a> · '
            f'<a href="#{escape(row["id"])}">固定链接</a></p></div></details>'
        )
        raw.append(markdown)
    manuals = []
    manual_navigation = []
    for key, title, relative in MANUALS:
        path = ROOT / relative
        markdown = path.read_text(encoding="utf-8")
        body, _ = render_markdown(markdown, prefix=key, path=path)
        manuals.append(
            f'<section class="manual" id="{key}" data-document-title="{escape(title, quote=True)}">'
            f'{body}</section>'
        )
        manual_navigation.append(f'<a href="#{key}">{escape(title)}</a>')
        raw.append(markdown)
    versions = "\n\n## 插件版本\n\n" + "\n".join(f"- `{name}`：`{version}`" for name, version in PLUGIN_VERSIONS.items())
    version_html, _ = render_markdown(versions, prefix="versions")
    raw.append(versions)
    html = TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "{{navigation}}": navigation,
        "{{manual_navigation}}": "".join(manual_navigation),
        "{{guide}}": content,
        "{{commands}}": "".join(commands),
        "{{manuals}}": "".join(manuals) + f'<section class="manual" id="versions" data-document-title="插件版本">{version_html}</section>',
        "{{categories}}": "".join(f'<option>{escape(c)}</option>' for c in HELP_CATEGORIES),
        "{{roles}}": "".join(f'<option value="{key}">{value}</option>' for key, value in ROLE_LABEL.items()),
    }
    for key, value in replacements.items():
        html = html.replace(key, value)
    return html, "\n\n".join(raw)


async def docs_page(_: web.Request) -> web.Response:
    page = build_documentation()[0].replace(FOOTER_MARKER, render_filing_links(plugin_config))
    return web.Response(text=page, content_type="text/html", charset="utf-8")


async def docs_raw(_: web.Request) -> web.Response:
    return web.Response(text=build_documentation()[1], content_type="text/plain", charset="utf-8")
