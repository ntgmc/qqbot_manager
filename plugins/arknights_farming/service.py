from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any

import httpx


API_URL = "https://penguin-stats.io/PenguinStats/api/v2"
CACHE_SECONDS = 1800
MAX_STALE_SECONDS = 86400
MIN_SAMPLES = 100
COMMON_MATERIALS = ("30013", "30023", "30033", "30043", "30053", "30063", "30073", "30083")


class FarmingError(ValueError):
    pass


@dataclass(frozen=True)
class Drop:
    material_id: str
    material: str
    stage: str
    zone: str
    activity: bool
    ap_cost: float
    samples: int
    quantity: float
    closes_at: float | None

    @property
    def sanity_per_item(self) -> float | None:
        if self.samples < MIN_SAMPLES or self.quantity <= 0:
            return None
        return self.ap_cost * self.samples / self.quantity

    @property
    def yield_per_run(self) -> float | None:
        return self.quantity / self.samples if self.sanity_per_item is not None else None


@dataclass(frozen=True)
class FarmingReport:
    material: str | None
    activity: tuple[Drop, ...]
    permanent: tuple[Drop, ...]
    active_events: tuple[str, ...]
    fetched_at: float
    stale: bool = False


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return number if math.isfinite(number) and number >= 0 else 0


def _available(row: dict[str, Any], now: float) -> bool:
    existence = row.get("existence", {}).get("CN", {})
    if existence.get("exist") is not True:
        return False
    start, end = existence.get("openTime"), existence.get("closeTime")
    return (start is None or _number(start) / 1000 <= now) and (
        end is None or now < _number(end) / 1000
    )


class FarmingService:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self._snapshot: dict[str, Any] | None = None
        self._fetched_at = 0.0
        self._retry_at = 0.0
        self._lock = asyncio.Lock()

    async def _load(self, now: float) -> tuple[dict[str, Any], bool]:
        async with self._lock:
            if self._snapshot is not None and now - self._fetched_at < CACHE_SECONDS:
                return self._snapshot, False
            if now >= self._retry_at:
                try:
                    responses = await asyncio.gather(*(
                        self.client.get(f"{API_URL}/{path}")
                        for path in ("items", "stages", "zones", "result/matrix?server=CN")
                    ))
                    payloads = []
                    for response in responses:
                        response.raise_for_status()
                        payloads.append(response.json())
                    items, stages, zones, result = payloads
                    if not all(isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows)
                               for rows in (items, stages, zones)):
                        raise ValueError("掉落目录格式无效")
                    matrix = result.get("matrix") if isinstance(result, dict) else None
                    if not isinstance(matrix, list) or not matrix or not all(isinstance(r, dict) for r in matrix):
                        raise ValueError("掉落统计格式无效")
                    self._snapshot = {"items": items, "stages": stages, "zones": zones, "matrix": matrix}
                    self._fetched_at = now
                    return self._snapshot, False
                except (httpx.HTTPError, ValueError):
                    self._retry_at = now + 60
            if self._snapshot is not None and now - self._fetched_at <= MAX_STALE_SECONDS:
                return self._snapshot, True
            raise FarmingError("掉落数据暂时无法获取，请稍后重试。")

    @staticmethod
    def resolve_material(query: str, items: dict[str, dict[str, Any]]) -> str:
        key = query.strip().casefold()
        for item_id, item in items.items():
            if key in {item_id.casefold(), str(item["name"]).casefold()}:
                return item_id
        matches = [
            item_id for item_id, item in items.items()
            if key in {str(alias).casefold() for alias in item.get("alias", {}).get("zh", [])}
        ]
        if not matches:
            matches = [item_id for item_id, item in items.items() if key in str(item["name"]).casefold()]
        if len(matches) == 1:
            return matches[0]
        if matches:
            names = "、".join(str(items[item_id]["name"]) for item_id in matches[:8])
            raise FarmingError(f"找到多个材料：{names}。请发送完整材料名，例如“去哪刷 固源岩组”。")
        raise FarmingError(f"没有找到材料“{query[:40]}”。请使用精英材料名，例如“去哪刷 固源岩组”。")

    async def query(self, material: str = "", *, now: float | None = None) -> FarmingReport:
        current = time.time() if now is None else now
        snapshot, stale = await self._load(current)
        items = {
            str(row["itemId"]): row for row in snapshot["items"]
            if row.get("itemId") and row.get("name") and row.get("itemType") == "MATERIAL"
            and _available(row, current)
        }
        target = self.resolve_material(material, items) if material else None
        zones = {str(row["zoneId"]): row for row in snapshot["zones"] if row.get("zoneId")}
        stages: dict[str, tuple[dict[str, Any], dict[str, Any], bool]] = {}
        events: set[str] = set()
        for stage in snapshot["stages"]:
            zone = zones.get(str(stage.get("zoneId")))
            if zone is None or not _available(stage, current) or not _available(zone, current):
                continue
            if _number(stage.get("apCost")) <= 0:
                continue
            stage_id = str(stage.get("stageId", ""))
            if not stage_id or stage_id.startswith("tough_") or stage.get("isGacha"):
                continue
            permanent = stage.get("stageType") in {"MAIN", "SUB"} or str(stage.get("zoneId", "")).startswith("permanent_")
            activity = not permanent and stage.get("stageType") == "ACTIVITY" and any(
                row["existence"]["CN"].get("closeTime") is not None for row in (stage, zone)
            )
            if activity:
                events.add(str(zone.get("zoneName", "活动")))
            if activity or permanent:
                stages[stage_id] = stage, zone, activity

        # Retain only the latest active statistical period for each stage/material.
        stats: dict[tuple[str, str], dict[str, Any]] = {}
        for row in snapshot["matrix"]:
            stage_id, item_id = str(row.get("stageId", "")), str(row.get("itemId", ""))
            if stage_id not in stages or item_id not in items:
                continue
            start, end = row.get("start"), row.get("end")
            if (start is not None and _number(start) / 1000 > current) or (
                end is not None and _number(end) / 1000 <= current
            ):
                continue
            key = stage_id, item_id
            if key not in stats or _number(start) > _number(stats[key].get("start")):
                stats[key] = row

        primary: dict[str, str] = {}
        for stage_id, (stage, _, activity) in stages.items():
            if not activity:
                continue
            normal = {
                str(info.get("itemId")) for info in stage.get("dropInfos", [])
                if info.get("dropType") == "NORMAL_DROP"
            }
            candidates = [
                (item_id, row) for (sid, item_id), row in stats.items()
                if sid == stage_id and items[item_id].get("rarity") == 2
                and (not normal or item_id in normal)
            ]
            if candidates:
                primary[stage_id] = max(candidates, key=lambda pair: _number(pair[1].get("quantity")) / max(1, _number(pair[1].get("times"))))[0]
            else:
                known = sorted(item_id for item_id in normal if item_id in items and items[item_id].get("rarity") == 2)
                if len(known) == 1:
                    primary[stage_id] = known[0]

        drops: list[Drop] = []
        keys = set(stats) | {(stage_id, item_id) for stage_id, item_id in primary.items()}
        for stage_id, item_id in keys:
            if target is not None and item_id != target:
                continue
            stage, zone, activity = stages[stage_id]
            if target is None and activity and primary.get(stage_id) != item_id:
                continue
            row = stats.get((stage_id, item_id), {})
            quantity, samples = _number(row.get("quantity")), int(_number(row.get("times")))
            if not activity and (quantity <= 0 or samples < MIN_SAMPLES):
                continue
            end = min((
                _number(row["existence"]["CN"]["closeTime"]) / 1000 for row in (stage, zone)
                if row["existence"]["CN"].get("closeTime") is not None
            ), default=None)
            drops.append(Drop(
                item_id, str(items[item_id]["name"]), str(stage.get("code", stage_id)),
                str(zone.get("zoneName", "")), activity, _number(stage["apCost"]),
                samples, quantity, end,
            ))
        def rank(drop: Drop) -> tuple[float, str]:
            return (drop.sanity_per_item if drop.sanity_per_item is not None else math.inf, drop.stage)

        activity_drops = sorted((drop for drop in drops if drop.activity), key=rank)
        permanent_drops = sorted((drop for drop in drops if not drop.activity), key=rank)
        if target is not None:
            selected_activity, selected_permanent = activity_drops[:3], permanent_drops[:3]
        else:
            best_activity: dict[str, Drop] = {}
            for drop in activity_drops:
                best_activity.setdefault(drop.material_id, drop)
            selected_activity = list(best_activity.values())[:8]
            material_ids = [drop.material_id for drop in selected_activity] or list(COMMON_MATERIALS)
            selected_permanent = []
            for item_id in material_ids:
                best = next((drop for drop in permanent_drops if drop.material_id == item_id), None)
                if best is not None:
                    selected_permanent.append(best)
        return FarmingReport(
            str(items[target]["name"]) if target else None,
            tuple(selected_activity), tuple(selected_permanent), tuple(sorted(events)),
            self._fetched_at, stale,
        )
