from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .config import Config
from .models import HomeworkSummary, StageInfo


class PrtsApiError(RuntimeError):
    pass


class PrtsClient:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client

    async def _request_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        post: bool = False,
    ) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.config.prts_request_retries + 1):
            try:
                response = (
                    await self.client.post(url, json={})
                    if post else await self.client.get(url, params=params)
                )
                response.raise_for_status()
                return response.json()
            except (
                httpx.HTTPError,
                json.JSONDecodeError,
                ValueError,
            ) as error:
                last_error = error
                if attempt >= self.config.prts_request_retries:
                    break
                await asyncio.sleep(2**attempt)
        raise PrtsApiError(f"PRTS Plus 请求失败：{type(last_error).__name__}") from last_error

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        if not isinstance(payload, dict) or payload.get("status_code") != 200:
            raise PrtsApiError("PRTS Plus 返回格式或状态码不正确")
        return payload.get("data")

    async def fetch_stages(self) -> list[StageInfo]:
        payload = await self._request_json(f"{self.config.prts_api_base_url}/arknights/level")
        rows = self._unwrap(payload)
        if not isinstance(rows, list):
            raise PrtsApiError("PRTS Plus 关卡列表格式不正确")
        stages: list[StageInfo] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            stage_id = str(row.get("stage_id", "")).strip()
            if not stage_id:
                continue
            stages.append(
                StageInfo(
                    stage_id=stage_id,
                    name=str(row.get("name") or row.get("cat_three") or stage_id),
                    cat_one=str(row.get("cat_one", "未分类")),
                    cat_two=str(row.get("cat_two", "未分类")),
                    cat_three=str(row.get("cat_three") or row.get("name") or stage_id),
                )
            )
        if not stages:
            raise PrtsApiError("PRTS Plus 未返回可用关卡")
        return stages

    async def fetch_homework_summaries(
        self,
        *,
        progress: Callable[[int, int, int | None], Awaitable[None]] | None = None,
    ) -> list[HomeworkSummary]:
        page = 1
        summaries: list[HomeworkSummary] = []
        seen_ids: set[int] = set()
        while True:
            payload = await self._request_json(
                f"{self.config.prts_api_base_url}/copilot/query",
                params={
                    "page": page,
                    "limit": self.config.prts_page_size,
                    "desc": "true",
                    "order_by": "id",
                    "type": "PRTS",
                    "status": "PUBLIC",
                },
            )
            page_data = self._unwrap(payload)
            if not isinstance(page_data, dict):
                raise PrtsApiError("PRTS Plus 作业分页格式不正确")
            rows = page_data.get("data")
            if not isinstance(rows, list):
                raise PrtsApiError("PRTS Plus 作业列表格式不正确")
            new_ids = 0
            for row in rows:
                summary = self._parse_summary(row)
                if summary is None or summary.homework_id in seen_ids:
                    continue
                seen_ids.add(summary.homework_id)
                summaries.append(summary)
                new_ids += 1
            total: int | None = None
            try:
                total = max(0, int(page_data["total"]))
            except (KeyError, TypeError, ValueError):
                pass
            if progress is not None:
                await progress(page, len(summaries), total)
            has_next = bool(page_data.get("has_next"))
            if not has_next:
                break
            if not rows or new_ids == 0:
                raise PrtsApiError("PRTS Plus 分页未推进，已停止同步")
            page += 1
        return summaries

    @staticmethod
    def _parse_summary(row: Any) -> HomeworkSummary | None:
        if not isinstance(row, dict) or not bool(row.get("available", False)):
            return None
        if str(row.get("type", "PRTS")) != "PRTS":
            return None
        if str(row.get("status", "PUBLIC")) != "PUBLIC":
            return None
        content_json = row.get("content")
        if not isinstance(content_json, str):
            return None
        try:
            content = json.loads(content_json)
            homework_id = int(row["id"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(content, dict):
            return None
        try:
            views = max(0, int(row.get("views", 0) or 0))
            likes = max(0, int(row.get("like", 0) or 0))
            dislikes = max(0, int(row.get("dislike", 0) or 0))
            rating_level = int(row.get("rating_level", 0) or 0)
            rating_ratio = float(row.get("rating_ratio", 0) or 0)
        except (TypeError, ValueError):
            return None
        return HomeworkSummary(
            homework_id=homework_id,
            upload_time=str(row.get("upload_time", "")),
            uploader=str(row.get("uploader", "")),
            views=views,
            likes=likes,
            dislikes=dislikes,
            rating_level=rating_level,
            rating_ratio=rating_ratio,
            not_enough_rating=bool(row.get("not_enough_rating", False)),
            content=content,
            content_json=content_json,
            summary_hash=hashlib.sha256(content_json.encode("utf-8")).hexdigest(),
            uploader_id=str(row.get("uploader_id") or "").strip(),
        )

    async def fetch_detail(self, homework_id: int) -> dict[str, Any]:
        payload = await self._request_json(
            f"{self.config.prts_api_base_url}/copilot/get/{homework_id}"
        )
        row = self._unwrap(payload)
        if not isinstance(row, dict) or not isinstance(row.get("content"), str):
            raise PrtsApiError(f"作业 {homework_id} 详情格式不正确")
        try:
            content = json.loads(row["content"])
        except (TypeError, json.JSONDecodeError) as error:
            raise PrtsApiError(f"作业 {homework_id} 详情 JSON 无效") from error
        if not isinstance(content, dict):
            raise PrtsApiError(f"作业 {homework_id} 详情不是对象")
        return content

    async def fetch_operator_payload(self) -> Any:
        payload = await self._request_json(self.config.prts_operator_metadata_url)
        if (
            isinstance(payload, dict)
            and payload.get("encoding") == "base64"
            and isinstance(payload.get("content"), str)
        ):
            try:
                decoded = base64.b64decode(payload["content"])
                return json.loads(decoded)
            except (ValueError, json.JSONDecodeError) as error:
                raise PrtsApiError("GitHub 干员元数据内容无效") from error
        return payload

    async def fetch_operator_statistics_payload(self) -> dict[str, Any]:
        payload = await self._request_json(self.config.prts_operator_statistics_url)
        if (
            not isinstance(payload, dict)
            or payload.get("code") != 200
            or not isinstance(payload.get("data"), dict)
            or not isinstance(payload["data"].get("result"), list)
        ):
            raise PrtsApiError("一图流干员统计格式不正确")
        return payload

    async def fetch_operator_release_payload(self) -> dict[str, Any]:
        payload = await self._request_json(self.config.prts_operator_release_url)
        if not isinstance(payload, dict):
            raise PrtsApiError("一图流干员实装信息格式不正确")
        return payload

    async def fetch_cost_payload(self) -> dict[str, Any]:
        toolbox, game = await asyncio.gather(
            self._request_json("https://api.github.com/repos/arkntools/arknights-toolbox-data/commits/main"),
            self._request_json("https://api.github.com/repos/Kengxxiao/ArknightsGameData/commits/master"),
        )
        toolbox_sha, game_sha = toolbox.get("sha", ""), game.get("sha", "")
        if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (toolbox_sha, game_sha)):
            raise PrtsApiError("养成数据版本无效")
        toolbox_base = f"https://raw.githubusercontent.com/arkntools/arknights-toolbox-data/{toolbox_sha}/assets/data"
        game_base = f"https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/{game_sha}/zh_CN/gamedata"
        cultivate, levels, modules, values, stages = await asyncio.gather(
            self._request_json(f"{toolbox_base}/cultivate.json"),
            self._request_json(f"{toolbox_base}/level.json"),
            self._request_json(f"{game_base}/excel/uniequip_table.json"),
            self._request_json("https://backend.yituliu.cn/item/v7/value", post=True),
            self._request_json(f"{game_base}/excel/stage_table.json"),
        )
        return {
            "cultivate": cultivate, "levels": levels, "modules": modules, "values": values,
            "stages": stages, "game_sha": game_sha, "toolbox_sha": toolbox_sha,
        }

    async def fetch_map_context(self, stage_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        stage = payload.get("stages", {}).get("stages", {}).get(stage_id)
        if not isinstance(stage, dict):
            return {}
        level_id = str(stage.get("levelId", "")).lower()
        sha = str(payload.get("game_sha", ""))
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[a-z0-9_/-]+", level_id):
            return {}
        level = await self._request_json(
            f"https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/{sha}/zh_CN/gamedata/levels/{level_id}.json"
        )
        options = level.get("options", {})
        map_data = level.get("mapData", {})
        rows, tiles = map_data.get("map", []), map_data.get("tiles", [])
        buildable = 0
        for row in rows:
            for index in row:
                if isinstance(index, int) and 0 <= index < len(tiles):
                    buildable += tiles[index].get("buildableType", "NONE") != "NONE"
        return {
            "source": sha, "scope": "普通底图，不含突袭额外规则",
            "deployment_limit": options.get("characterLimit"), "initial_cost": options.get("initialCost"),
            "cost_interval": options.get("costIncreaseTime"), "buildable_tiles": buildable,
            "waves": len(level.get("waves", [])),
        }
