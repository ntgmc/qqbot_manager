from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from dataclasses import asdict
from html.parser import HTMLParser
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

# Reuse the existing isolated NoneBot configuration, not deployment credentials.
from tests import test_manager_suite as manager_fixture  # noqa: F401
from plugins.bot_core import public_docs, web_admin
from plugins.bot_core.interaction import COMMAND_SPECS, HELP_ONLY_SPECS, HELP_CATEGORY_BY_WORD
from plugins.bot_core.runtime_config import RuntimeSettings
from plugins.bot_core import runtime_config
from plugins.bot_core.site_footer import filing_text, police_filing_text, render_filing_links


class Tags(HTMLParser):
    def __init__(self, source: str) -> None:
        super().__init__()
        self.tags = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class PublicDocsRenderingTests(unittest.TestCase):
    def test_footer_validation_and_html_escaping(self):
        for value in ("<script>x</script>", "备案\n信息", "字" * 81):
            with self.assertRaises(ValueError):
                filing_text(value)
        for value in ("invalid", "示例公网安备123号", "示例公网安备00000000000000号<script>"):
            with self.assertRaises(ValueError):
                police_filing_text(value)
        self.assertEqual(filing_text("-"), "")
        self.assertEqual(police_filing_text("-"), "")
        self.assertEqual(
            police_filing_text(" 示例公网安备00000000000000号 "),
            "示例公网安备00000000000000号",
        )
        for length in (12, 13, 15):
            with self.subTest(length=length), self.assertRaises(ValueError):
                police_filing_text(f"示例公网安备{'0' * length}号")
        config = manager_fixture.plugin_config.model_copy(
            update={"web_footer_icp": '示例ICP "文字" & 内容', "web_footer_police": ""}
        )
        rendered = render_filing_links(config)
        self.assertIn("&quot;", rendered)
        self.assertIn("&amp;", rendered)
        self.assertNotIn("<img", rendered)

    def test_request_manager_links_to_plugin_manual(self):
        rows = {row["word"]: row for row in public_docs.command_payload()}
        self.assertEqual(rows["请求管理"]["manual"], "requests")

    def test_inventory_and_notes_cover_all_help_entries(self):
        rows = public_docs.command_payload()
        specs = (*COMMAND_SPECS, *HELP_ONLY_SPECS)
        self.assertEqual(len(rows), len(specs))
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        notes = public_docs.command_notes()
        self.assertEqual(set(notes), {spec.word for spec in specs})
        for spec, row in zip(specs, rows):
            for key, value in asdict(spec).items():
                self.assertEqual(row[key], value)
            self.assertEqual(row["category"], HELP_CATEGORY_BY_WORD[spec.word])
            self.assertTrue(notes[spec.word])

    def test_markdown_features_and_unique_headings(self):
        source = "# 标题\n\n## 重复\n\n## 重复\n\n**强调** 与 `代码`\n\n1. 有序\n\n- 无序\n\n> 引用\n\n```text\n<a>\n```\n\n| 字段 | 值 |\n| --- | --- |\n| A | B |\n"
        rendered, headings = public_docs.render_markdown(source)
        for tag in ("<h1", "<h2", "<strong>", "<code>", "<ol>", "<ul>", "<blockquote>", "<pre>", "<table>"):
            self.assertIn(tag, rendered)
        self.assertIn("&lt;a&gt;", rendered)
        self.assertEqual(len({item[0] for item in headings}), len(headings))

    def test_unsafe_markdown_has_no_executable_html(self):
        source = """
<script>alert(1)</script>
<img src=x onerror=alert(1)>
<iframe src="https://example.com"></iframe>
<br onmouseover=alert(1)>
<br data-attribute="value">
[bad](javascript:alert%281%29)
[encoded](jav&#x61;script:alert%281%29)
[data](data:text/html,evil)
[protocol-relative](//example.com)
[external](https://example.com)
[file](file:///etc/passwd)
![image](https://example.com/image.png)
"""
        rendered, _ = public_docs.render_markdown(source)
        self.assertIn("&lt;br onmouseover=alert(1)&gt;", rendered)
        self.assertIn('&lt;br data-attribute=&quot;value&quot;&gt;', rendered)
        for tag, attrs in Tags(rendered).tags:
            self.assertNotIn(tag, {"script", "iframe", "img"})
            self.assertFalse(any(key.startswith("on") for key in attrs))
            if "href" in attrs:
                self.assertIn(attrs["href"], {"https://example.com", "https://example.com/image.png"})
                self.assertEqual(attrs["rel"], "noopener noreferrer")
                self.assertEqual(attrs["target"], "_blank")
            if tag == "br":
                self.assertEqual(attrs, {})

    def test_line_break_tags_preserve_literal_code_and_escaped_text(self):
        for tag in ("<br>", "<br/>", "<br />", "<BR>"):
            with self.subTest(tag=tag):
                rendered, _ = public_docs.render_markdown(f"前{tag}后")
                self.assertEqual(rendered, "<p>前<br />\n后</p>\n")
        for source in ("`<br>`", "```text\n<br>\n```", r"\<br>", "&lt;br&gt;", "<bravo>"):
            with self.subTest(source=source):
                rendered, _ = public_docs.render_markdown(source)
                self.assertFalse(any(tag == "br" for tag, _ in Tags(rendered).tags))
        rendered, _ = public_docs.render_markdown("[前<br>后](https://example.com)")
        self.assertEqual([tag for tag, _ in Tags(rendered).tags], ["p", "a", "br"])

    def test_source_links_only_point_to_published_manuals(self):
        rendered, _ = public_docs.render_markdown(
            "[管理](../plugins/manager_suite/README.md#权限体系)\n\n"
            "[secret](../.env.prod)\n\n[code](../bot.py)"
        )
        links = [attrs.get("href") for tag, attrs in Tags(rendered).tags if tag == "a"]
        self.assertEqual(links, ["#manager-权限体系", None, None])

    def test_all_generated_anchors_resolve(self):
        page, _ = public_docs.build_documentation()
        tags = Tags(page).tags
        ids = [attrs["id"] for _, attrs in tags if "id" in attrs]
        self.assertEqual(len(ids), len(set(ids)))
        missing = [attrs["href"] for tag, attrs in tags if tag == "a" and attrs.get("href", "").startswith("#") and attrs["href"][1:] not in ids]
        self.assertEqual(missing, [])
        self.assertNotIn("{{", page)
        for _, title, _ in public_docs.MANUALS:
            self.assertIn(title, page)

    def test_documentation_includes_every_command(self):
        page, _ = public_docs.build_documentation()
        tags = Tags(page).tags
        rows = public_docs.command_payload()
        entries = [attrs for tag, attrs in tags if tag == "details" and attrs.get("class") == "command"]
        self.assertEqual(len(entries), len(rows))
        self.assertEqual([entry["id"] for entry in entries], [row["id"] for row in rows])

    def test_reading_navigation_keeps_all_documents_and_versions(self):
        page, _ = public_docs.build_documentation()
        tags = Tags(page).tags
        documents = {
            attrs["id"]: attrs["data-document-title"]
            for _, attrs in tags if "data-document-title" in attrs
        }
        for key, title, _ in public_docs.MANUALS:
            self.assertEqual(documents[key], title)
        self.assertTrue(any(tag == "nav" and attrs.get("id") == "on-this-page" for tag, attrs in tags))
        self.assertTrue(any(tag == "main" and attrs.get("tabindex") == "-1" for tag, attrs in tags))

    def test_command_descriptions_remain_escaped_in_summaries(self):
        public_docs.build_documentation.cache_clear()
        self.addCleanup(public_docs.build_documentation.cache_clear)
        rows = public_docs.command_payload()
        rows[0]["description"] = '<img src=x onerror="alert(1)">'
        with patch.object(public_docs, "command_payload", return_value=rows):
            page, _ = public_docs.build_documentation()
        self.assertIn('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;', page)
        self.assertFalse(any(tag == "img" for tag, _ in Tags(page).tags))


class PublicDocsHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        frontend = Path(directory.name)
        (frontend / "index.html").write_text(
            (Path(__file__).parents[1] / "frontend" / "index.html").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self.enterContext(patch.object(web_admin, "FRONTEND_DIST_PATH", frontend))
        self.client = TestClient(TestServer(web_admin.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_anonymous_docs_do_not_query_permissions_or_bot(self):
        with patch.object(web_admin, "_session_access", new=AsyncMock(side_effect=AssertionError("private access"))), patch.object(web_admin, "get_bots", side_effect=AssertionError("bot access")):
            for path, content_type in (("/docs", "text/html"), ("/docs/raw", "text/plain")):
                response = await self.client.get(path)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.content_type, content_type)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                if path == "/docs":
                    self.assertIn("script-src 'self' 'unsafe-inline'", response.headers["Content-Security-Policy"])
                self.assertIn("QQ Bot Manager", await response.text())

    async def test_root_and_private_api_keep_existing_behavior(self):
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        self.assertIn('href="/docs"', await response.text())
        for method, path in (("get", "/api/state"), ("get", "/api/control-state"), ("post", "/api/groups")):
            response = await getattr(self.client, method)(path)
            self.assertEqual(response.status, 401)
        for path in ("/docs/.env", "/docs/raw/.env", "/docs/../.env"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 404)

    async def test_docs_ignore_invalid_session(self):
        response = await self.client.get("/docs", headers={"Cookie": f"{web_admin.COOKIE_NAME}=invalid"})
        self.assertEqual(response.status, 200)

    async def test_owner_updates_persist_and_refresh_both_footers(self):
        config = manager_fixture.plugin_config.model_copy(
            update={"web_footer_icp": "", "web_footer_police": ""}
        )
        settings = RuntimeSettings()
        settings.register("manager", config)
        tokens = web_admin.AccessTokens(link_ttl=60, session_ttl=60)
        session_id, _ = tokens.exchange(tokens.issue(99, 2000))
        access = web_admin.SessionAccess(bot=None, actor_role="owner", group_roles={})
        with tempfile.TemporaryDirectory() as directory:
            database = manager_fixture.Database(Path(directory) / "footer.sqlite3")
            await database.initialize()
            with (
                patch.object(runtime_config, "store", database),
                patch.object(web_admin, "runtime_settings", settings),
                patch.object(web_admin, "plugin_config", config),
                patch.object(public_docs, "plugin_config", config),
                patch.object(web_admin, "access_tokens", tokens),
                patch.object(web_admin, "_session_access", AsyncMock(return_value=access)) as authorize,
                patch.object(web_admin, "_origin_allowed", return_value=True),
                patch.object(web_admin, "_record_web_audit", AsyncMock()),
            ):
                for path in ("/", "/docs"):
                    response = await self.client.get(path)
                    text = await response.text()
                    self.assertNotIn('href="https://beian.', text)
                    self.assertNotIn('src="/gongan.png"', text)
                for name, value in (
                    ("manager.web_footer_icp", "示例ICP备00000000号"),
                    ("manager.web_footer_police", "示例公网安备00000000000000号"),
                ):
                    response = await self.client.post(
                        "/api/runtime-config",
                        headers={"Cookie": f"{web_admin.COOKIE_NAME}={session_id}"},
                        json={"action": "set", "name": name, "value": value},
                    )
                    self.assertEqual(response.status, 200, await response.text())
                    self.assertFalse((await response.json())["restart_required"])
                # The documentation body may already be cached; the footer must not be.
                for path in ("/", "/docs"):
                    text = await (await self.client.get(path)).text()
                    self.assertIn('code=00000000000000"', text)
                    self.assertIn('src="/gongan.png"', text)
                response = await self.client.post(
                    "/api/runtime-config",
                    headers={"Cookie": f"{web_admin.COOKIE_NAME}={session_id}"},
                    json={"action": "set", "name": "manager.web_footer_police", "value": "<script>"},
                )
                self.assertEqual(response.status, 400)
                restored = config.model_copy(update={"web_footer_icp": "", "web_footer_police": ""})
                reloaded = RuntimeSettings()
                reloaded.register("manager", restored)
                await reloaded.load()
                self.assertEqual(restored.web_footer_icp, config.web_footer_icp)
                self.assertEqual(restored.web_footer_police, config.web_footer_police)
                for role in ("member", "admin", "group_owner", "super_admin"):
                    authorize.return_value = web_admin.SessionAccess(bot=None, actor_role=role, group_roles={})
                    response = await self.client.post(
                        "/api/runtime-config",
                        headers={"Cookie": f"{web_admin.COOKIE_NAME}={session_id}"},
                        json={"action": "set", "name": "manager.web_footer_icp", "value": "-"},
                    )
                    self.assertEqual(response.status, 403)
                authorize.return_value = access
                for key in ("web_footer_icp", "web_footer_police"):
                    response = await self.client.post(
                        "/api/runtime-config",
                        headers={"Cookie": f"{web_admin.COOKIE_NAME}={session_id}"},
                        json={"action": "set", "name": f"manager.{key}", "value": "-"},
                    )
                    self.assertEqual(response.status, 200)
                for path in ("/", "/docs"):
                    text = await (await self.client.get(path)).text()
                    self.assertNotIn('href="https://beian.', text)
                    self.assertNotIn('src="/gongan.png"', text)


if __name__ == "__main__":
    unittest.main()
