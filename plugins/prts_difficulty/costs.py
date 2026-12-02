from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass
from typing import Any

from .models import OperatorInfo, Requirement


# Versioned reference scales, not fitted accuracy claims or rolling percentiles.
COST_REFERENCE_AP = 10_000.0
SCARCITY_REFERENCE = 2.0
ACTION_REFERENCE = 24.0
BURST_REFERENCE = 6.0


def normalize_cost(value: float, reference: float) -> float:
    value = max(0.0, value)
    return value / (value + reference)


@dataclass(frozen=True)
class TrainingEstimate:
    ap: float
    missing: tuple[str, ...] = ()
    components_ap: tuple[tuple[str, float], ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing


class CostCatalog:
    """A pinned bundle of cultivation quantities and Yituliu AP values."""

    def __init__(self, payload: dict[str, Any]):
        self.cultivate = payload["cultivate"]
        self.levels = payload["levels"]
        self.modules = payload["modules"]["equipDict"]
        self.module_order = payload["modules"].get("charEquip", {})
        raw_values = payload["values"]["data"]
        if not all(
            isinstance(item, dict)
            for item in (
                self.cultivate,
                self.levels,
                self.modules,
            )
        ) or not isinstance(raw_values, list):
            raise ValueError("养成成本数据格式不正确")
        self.values: dict[str, float] = {}
        for row in raw_values:
            try:
                value = float(row["itemValueAp"])
                if math.isfinite(value) and value > 0:
                    self.values[str(row["itemId"])] = value
            except (KeyError, TypeError, ValueError):
                continue
        for key in ("maxLevel", "characterExp", "characterUpgradeCost", "eliteCost"):
            if not isinstance(self.levels.get(key), list):
                raise ValueError(f"养成成本数据缺少 {key}")
        if not self.cultivate or not self.values:
            raise ValueError("养成成本数据为空")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        self.version = hashlib.sha256(canonical.encode()).hexdigest()[:16]

    def estimate(
        self,
        info: OperatorInfo,
        requirement: Requirement,
        skill_index: int | None,
    ) -> TrainingEstimate:
        fields = requirement.specified_fields
        missing = {
            f"练度.{key}"
            for key in ("elite", "level", "skill_level")
            if key not in fields
        }
        short_id = info.operator_id.removeprefix("char_")
        row = self.cultivate.get(short_id)
        if not isinstance(row, dict):
            return TrainingEstimate(0.0, ("养成消耗表",))
        components = {key: Counter() for key in ("leveling", "promotion", "skill", "module")}

        def add(cost: Any, category: str) -> None:
            if not isinstance(cost, dict):
                missing.add("养成消耗")
                return
            for item, count in cost.items():
                try:
                    amount = float(count)
                    if not math.isfinite(amount) or amount < 0:
                        raise ValueError
                    components[category][str(item)] += amount
                except (ValueError, TypeError):
                    missing.add("养成消耗")

        elite = requirement.elite if "elite" in fields else 0
        level = requirement.level if "level" in fields else 1
        skill = requirement.skill_level if "skill_level" in fields else 1
        module: dict[str, Any] | None = None
        if requirement.module > 0:
            order = self.module_order.get(info.operator_id, [])
            module_id = (
                order[requirement.module] if requirement.module < len(order) else ""
            )
            module = self.modules.get(module_id)
            if not isinstance(module, dict) or module.get("charId") != info.operator_id:
                missing.add("模组编号")
                module = None
            if "module_level" not in fields:
                missing.add("模组等级")
        elif requirement.module_level > 0:
            missing.add("模组编号")
        # Prerequisites are a cost lower bound, not inferred author requirements.
        prerequisite = 2 if skill > 7 else 1 if skill > 4 else 0
        if prerequisite > elite:
            elite, level = prerequisite, 1
        try:
            if module:
                module_elite = int(str(module.get("unlockEvolvePhase", "PHASE_2"))[-1])
                if elite <= module_elite:
                    level = max(
                        level if elite == module_elite else 1,
                        int(module["unlockLevel"]),
                    )
                    elite = module_elite
            max_levels = self.levels["maxLevel"][info.rarity - 1]
            if not 1 <= info.rarity <= 6 or not 0 <= elite < len(max_levels):
                raise ValueError
            if not 1 <= level <= max_levels[elite] or not 1 <= skill <= 10:
                raise ValueError
            for phase in range(elite + 1):
                target = max_levels[phase] if phase < elite else level
                exp = self.levels["characterExp"][phase]
                lmd = self.levels["characterUpgradeCost"][phase]
                if target - 1 > min(len(exp), len(lmd)):
                    raise ValueError
                components["leveling"]["2001"] += sum(exp[: target - 1]) / 200
                components["leveling"]["4001"] += sum(lmd[: target - 1])
                if phase < elite:
                    components["promotion"]["4001"] += self.levels["eliteCost"][info.rarity - 1][
                        phase
                    ]
                    evolve = row["evolve"]
                    add(
                        evolve[phase]
                        if phase < len(evolve)
                        else {}
                        if info.rarity <= 3
                        else None,
                        "promotion",
                    )
            skills = row["skills"]
            normal = skills["normal"]
            if min(skill, 7) - 1 > len(normal):
                raise ValueError
            for cost in normal[: min(skill, 7) - 1]:
                add(cost, "skill")
            if skill > 7:
                if skill_index is None or not 1 <= skill_index <= len(skills["elite"]):
                    missing.add("专精技能编号")
                else:
                    costs = skills["elite"][skill_index - 1]["cost"]
                    if skill - 7 > len(costs):
                        raise ValueError
                    for cost in costs[: skill - 7]:
                        add(cost, "skill")
            if module:
                target = requirement.module_level if "module_level" in fields else 1
                if not 1 <= target <= 3:
                    raise ValueError
                for rank in range(1, target + 1):
                    costs = module["itemCost"][str(rank)]
                    for cost in costs:
                        add({cost["id"]: cost["count"]}, "module")
        except (KeyError, IndexError, TypeError, ValueError):
            missing.add("练度或消耗无效")
        totals = {}
        for category, quantities in components.items():
            total = 0.0
            for item, quantity in quantities.items():
                if not math.isfinite(quantity) or quantity < 0:
                    missing.add("养成消耗")
                    continue
                if quantity == 0:
                    continue
                if item not in self.values:
                    missing.add(f"材料价格.{item}")
                else:
                    total += quantity * self.values[item]
            totals[category] = total
        return TrainingEstimate(
            round(sum(totals.values()), 6), tuple(sorted(missing)),
            tuple((key, round(value, 6)) for key, value in totals.items()),
        )
