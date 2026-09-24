"""Public documentation built exclusively from checked-in documentation and help."""

from __future__ import annotations

from dataclasses import asdict
from functools import lru_cache
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from aiohttp import web
from markdown_it import MarkdownIt

from plugins.versions import PLUGIN_VERSIONS
from .database import plugin_config
from .site_footer import FOOTER_MARKER, render_filing_links

from .interaction import (
    COMMAND_SPECS,
    HELP_CATEGORIES,
    HELP_CATEGORY_BY_WORD,
    HELP_DETAILS_BY_TOPIC,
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
    ("manager", "管理套件", "plugins/manager_suite/README.md"),
    ("call-admin", "管理召唤", "plugins/call_admin/README.md"),
    ("prts", "PRTS 查询", "plugins/prts_difficulty/README.md"),
    ("maa", "MAA 下载", "plugins/maa_download/README.md"),
    ("reminders", "截止提醒", "plugins/arknights_reminders/README.md"),
    ("guess", "猜干员", "plugins/operator_guess/README.md"),
    ("requests", "请求管理", "plugins/request_manager/README.md"),
    ("deployment", "部署维护", "DEPLOYMENT.md"),
    ("integration", "网站集成", "WEBSITE_INTEGRATION.md"),
    ("project", "项目指南", "README.md"),
)
PLUGIN_MANUAL = {
    "manager_suite": "manager", "call_admin": "call-admin",
    "prts_difficulty": "prts", "maa_download": "maa",
    "arknights_reminders": "reminders", "operator_guess": "guess",
    "request_manager": "requests",
}


def slug(text: str) -> str:
    return "".join(c.lower() if c.isalnum() or c in "-_" else "-" for c in text).strip("-")


def render_markdown(source: str, *, prefix: str = "guide", path: Path = DOCS_PATH) -> tuple[str, list[tuple[str, str]]]:
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    md.disable("image")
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
            category=HELP_CATEGORY_BY_WORD.get(spec.word, "系统"),
            plugin=plugin,
            role_label=ROLE_LABEL[spec.minimum_role],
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
        entry = "仅私聊；具体好友私聊或群临时会话支持以对应手册为准。"
    elif row["handler"] == "web_admin":
        entry = "群聊提及或回复 Bot，或好友私聊；群内申请的登录链接会私聊发送。"
    elif row["handler"] == "website_status":
        entry = "仅配置的网站通知群；提及或回复 Bot，且网站状态集成需要可用。"
    elif row["management_only"]:
        entry = "专用管理群或好友私聊；管理群提及或回复 Bot。"
    elif row["plugin"] != "manager_suite" and row["scope"] == "group":
        entry = "已启用插件的群聊；触发方式与额外限制见对应插件手册。"
    elif row["scope"] == "global":
        entry = "专用管理群或好友私聊；管理群提及或回复 Bot。"
    else:
        entry = "受管群提及或回复 Bot；管理群/好友私聊跨群操作时先指定群号或别名。"
    confirmation = (
        "规格标记需确认；写操作在原会话按预览确认并重新校验权限，只读查询不产生草稿。"
        if row["confirmation"]
        else "基础命令未统一要求确认；写入子命令仍可能要求确认，以 Bot 提示为准。"
    )
    target = "群命令需确定目标群。" if row["scope"] == "group" else "全局命令按分组或自身参数确定范围。"
    if row["direct_management_entry"]:
        target += " 支持直接管理入口，不必先指定目标群。"
    text = (
        f"### {row['word']}\n\n{row['description']}\n\n"
        f"```text\n{row['usage']}\n```\n\n"
        f"- 最低权限：{row['role_label']}；分类：{row['category']}。\n"
        f"- 所属插件：`{row['plugin']}`；启用条件及子命令权限见下方说明与手册。\n"
        f"- 入口：{entry}\n- 目标范围：{target}\n- 确认：{confirmation}\n"
        "- 参数：`<…>` 必填，`[…]` 可选，`|` 表示选项；嵌套子命令之间仍需必要分隔。\n"
    )
    if row["target_type"] in {"member", "qq", "flexible"}:
        text += "- 成员：QQ 号与成员提及等价；仅标注 `[更多目标]` 的操作支持批量，不混用格式、不重复目标，尾部时长或原因保留。\n"
    text += "\n" + "\n".join(HELP_DETAILS_BY_TOPIC.get(row["word"], ()))
    return text


@lru_cache(maxsize=1)
def build_documentation() -> tuple[str, str]:
    source = DOCS_PATH.read_text(encoding="utf-8")
    content, headings = render_markdown(source)
    navigation = "".join(f'<a href="#{escape(anchor)}">{escape(title)}</a>' for anchor, title in headings)
    rows = command_payload()
    notes = command_notes()
    commands = []
    raw = [source, "\n## 命令完整参考\n"]
    for row in rows:
        markdown = command_markdown(row)
        markdown += "\n\n" + notes.get(row["word"], "详细用法见对应功能手册及聊天帮助。")
        body, _ = render_markdown(markdown, prefix=row["id"])
        attrs = " ".join(f'data-{key}="{escape(row[key], quote=True)}"' for key in ("category", "minimum_role", "scope"))
        commands.append(
            f'<section class="command" id="{escape(row["id"])}" {attrs}>{body}'
            f'<p><a href="#{row["manual"]}">参数、示例与注意事项</a> · '
            f'<a href="#{escape(row["id"])}">固定链接</a></p></section>'
        )
        raw.append(markdown)
    manuals = []
    for key, title, relative in MANUALS:
        path = ROOT / relative
        markdown = path.read_text(encoding="utf-8")
        body, _ = render_markdown(markdown, prefix=key, path=path)
        manuals.append(f'<section class="manual" id="{key}">{body}</section>')
        navigation += f'<a href="#{key}">{escape(title)}</a>'
        raw.append(markdown)
    versions = "\n\n## 插件版本\n\n" + "\n".join(f"- `{name}`：`{version}`" for name, version in PLUGIN_VERSIONS.items())
    version_html, _ = render_markdown(versions, prefix="versions")
    raw.append(versions)
    html = TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "{{navigation}}": navigation,
        "{{guide}}": content,
        "{{commands}}": "".join(commands),
        "{{manuals}}": "".join(manuals) + version_html,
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
