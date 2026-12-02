from __future__ import annotations

import asyncio
from typing import Any

import httpx

from .config import Config


class ReminderSourceError(RuntimeError):
    pass


class PrtsClient:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client

    async def _get_json(self, params: dict[str, str]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self.config.arknights_reminder_request_retries + 1):
            try:
                response = await self.client.get(
                    self.config.arknights_prts_api_url,
                    params={**params, "format": "json", "formatversion": "2", "maxlag": "5"},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ReminderSourceError("PRTS API 返回非对象响应")
                if "error" in payload:
                    api_error = payload["error"]
                    code = api_error.get("code") if isinstance(api_error, dict) else None
                    raise ReminderSourceError(
                        f"PRTS API 返回错误响应：{code}" if code else "PRTS API 返回错误响应"
                    )
                return payload
            except (httpx.HTTPError, ValueError, ReminderSourceError) as error:
                last_error = error
                if attempt < self.config.arknights_reminder_request_retries:
                    delay = 2**attempt
                    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 503:
                        retry_after = error.response.headers.get("Retry-After", "")
                        if retry_after.isdecimal():
                            delay = max(delay, min(int(retry_after), 60))
                    await asyncio.sleep(delay)
        if isinstance(last_error, httpx.HTTPStatusError):
            reason = f"HTTP {last_error.response.status_code}"
        elif isinstance(last_error, ReminderSourceError):
            reason = str(last_error)
        else:
            reason = type(last_error).__name__
        raise ReminderSourceError(f"PRTS API 请求失败：{reason}") from last_error

    async def fetch_activities(self) -> dict[str, Any]:
        query = (
            "[[分类:有活动信息的页面]]"
            "|?活动开始时间cn|?活动结束时间|?兑换结束时间"
            "|sort=活动开始时间|order=desc|limit=50"
        )
        merged_results: dict[str, Any] = {}
        offset = 0
        for _ in range(5):
            page_query = query if offset == 0 else f"{query}|offset={offset}"
            payload = await self._get_json({"action": "ask", "query": page_query})
            results = payload.get("query", {}).get("results", {})
            if not isinstance(results, dict):
                raise ReminderSourceError("PRTS 活动查询缺少 results")
            merged_results.update(results)
            next_offset = payload.get("query-continue-offset")
            if next_offset is None:
                break
            try:
                offset = int(next_offset)
            except (TypeError, ValueError):
                break
        return {"query": {"results": merged_results}}

    async def fetch_revisions(self, titles: list[str]) -> dict[str, str]:
        revisions: dict[str, str] = {}
        for index in range(0, len(titles), 40):
            batch = titles[index : index + 40]
            if not batch:
                continue
            payload = await self._get_json(
                {
                    "action": "query",
                    "prop": "revisions",
                    "titles": "|".join(batch),
                    "rvprop": "ids|timestamp",
                }
            )
            pages = payload.get("query", {}).get("pages", [])
            if not isinstance(pages, list):
                continue
            for page in pages:
                if not isinstance(page, dict) or page.get("missing"):
                    continue
                rows = page.get("revisions")
                if not isinstance(rows, list) or not rows:
                    continue
                revision = rows[0]
                revisions[str(page.get("title", ""))] = str(
                    revision.get("revid") or revision.get("timestamp") or ""
                )
        return revisions

    async def fetch_page(self, title: str) -> tuple[str, list[dict[str, Any]]]:
        payload = await self._get_json(
            {
                "action": "parse",
                "page": title,
                "prop": "wikitext|sections",
            }
        )
        parsed = payload.get("parse")
        if not isinstance(parsed, dict):
            raise ReminderSourceError(f"PRTS 页面不存在：{title}")
        wikitext = parsed.get("wikitext")
        if not isinstance(wikitext, str):
            raise ReminderSourceError(f"PRTS 页面缺少 wikitext：{title}")
        sections = parsed.get("sections")
        return wikitext, sections if isinstance(sections, list) else []


class OfficialClient:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client

    async def _get_text(self, url: str) -> str:
        last_error: Exception | None = None
        for attempt in range(self.config.arknights_reminder_request_retries + 1):
            try:
                response = await self.client.get(url)
                response.raise_for_status()
                return response.text
            except httpx.HTTPError as error:
                last_error = error
                if attempt < self.config.arknights_reminder_request_retries:
                    await asyncio.sleep(2**attempt)
        raise ReminderSourceError(
            f"官网请求失败：{type(last_error).__name__}"
        ) from last_error

    async def fetch_news_list(self) -> str:
        return await self._get_text(self.config.arknights_official_news_url)

    async def fetch_article(self, url: str) -> str:
        return await self._get_text(url)
