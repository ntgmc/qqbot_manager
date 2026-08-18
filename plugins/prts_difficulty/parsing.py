from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from .models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    OperatorInfo,
    Requirement,
    StageInfo,
)


CHINESE_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
}
GLOBAL_REQUIREMENT_MARKERS = ("全员", "全部", "所有干员", "均练", "练度")
STAGE_QUALIFIER_RE = re.compile(
    r"\s*\((?:标准|普通|突袭|挑战|标准模式|普通模式|突袭模式)\)\s*$",
    re.IGNORECASE,
)


DEFAULT_REQUIREMENTS: dict[int, tuple[int, int, int]] = {
    0: (0, 1, 1),
    1: (0, 30, 1),
    2: (0, 30, 1),
    3: (1, 55, 7),
    4: (1, 60, 7),
    5: (2, 40, 7),
    6: (2, 60, 10),
}


def normalize_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).strip().lower()
    return re.sub(r"[\s_－—–]+", "", text)


def stage_aliases(value: str) -> set[str]:
    """Return exact and mode-qualifier-free aliases for a stage label."""

    normalized = unicodedata.normalize("NFKC", value).strip()
    if not normalized:
        return set()
    aliases = {normalize_text(normalized)}
    base = STAGE_QUALIFIER_RE.sub("", normalized).strip()
    if base != normalized:
        aliases.add(normalize_text(base))
    return {alias for alias in aliases if alias}


def strip_stage_suffix(stage_name: str) -> tuple[str, bool]:
    normalized = unicodedata.normalize("NFKC", stage_name).strip()
    challenge_suffix = "#f#" in normalized
    return normalized.split("#f#", 1)[0], challenge_suffix


def mode_mask_for_content(content: dict[str, Any]) -> int:
    stage_name = str(content.get("stage_name", ""))
    _, challenge_suffix = strip_stage_suffix(stage_name)
    difficulty = content.get("difficulty", 0)
    try:
        value = int(difficulty)
    except (TypeError, ValueError):
        value = 0
    if value == 1:
        return MODE_NORMAL
    if value == 2:
        return MODE_CHALLENGE
    if value == 3:
        return MODE_NORMAL | MODE_CHALLENGE
    return MODE_CHALLENGE if challenge_suffix else MODE_NORMAL


class StageCatalog:
    def __init__(self, stages: Iterable[StageInfo]):
        self.by_id: dict[str, StageInfo] = {}
        aliases: dict[str, list[StageInfo]] = defaultdict(list)
        for stage in stages:
            self.by_id[normalize_text(stage.stage_id)] = stage
            for value in (stage.name, stage.cat_three):
                for key in stage_aliases(value):
                    if stage not in aliases[key]:
                        aliases[key].append(stage)
        self.unique_aliases = {
            key: values[0] for key, values in aliases.items() if len(values) == 1
        }

    def resolve(self, raw_stage_name: str) -> StageInfo | None:
        base_name, _ = strip_stage_suffix(raw_stage_name)
        key = normalize_text(base_name)
        if key in self.by_id:
            return self.by_id[key]
        for alias in stage_aliases(base_name):
            stage = self.unique_aliases.get(alias)
            if stage is not None:
                return stage
        return None


class OperatorCatalog:
    def __init__(self, operators: Iterable[OperatorInfo]):
        self.by_name = {operator.name: operator for operator in operators}

    @classmethod
    def from_payload(
        cls,
        payload: Any,
        *,
        progression_payload: Any = None,
        release_payload: Any = None,
    ) -> "OperatorCatalog":
        rows = payload.get("OPERATORS", []) if isinstance(payload, dict) else payload
        operators: list[OperatorInfo] = []
        if not isinstance(rows, list):
            raise ValueError("干员元数据格式不正确")
        progression_rows = progression_payload
        if isinstance(progression_rows, dict) and isinstance(
            progression_rows.get("data"), dict
        ):
            progression_rows = progression_rows["data"]
        if isinstance(progression_rows, dict):
            progression_rows = progression_rows.get("result", [])
        progression_by_id = {
            str(row.get("charId", "")): row
            for row in progression_rows or []
            if isinstance(row, dict) and str(row.get("charId", ""))
        }
        releases = release_payload if isinstance(release_payload, dict) else {}

        def count_at_least(values: Any, target: int, denominator: int) -> float:
            if not isinstance(values, dict) or denominator <= 0:
                return 0.0
            total = 0
            for rank in range(target, 4):
                try:
                    total += max(0, int(values.get(str(rank), values.get(rank, 0))))
                except (TypeError, ValueError):
                    continue
            return min(1.0, total / denominator)

        for row in rows:
            if not isinstance(row, dict):
                continue
            operator_id = str(row.get("id", "")).strip()
            prof = str(row.get("prof", "")).strip().upper()
            if prof == "TOKEN" or operator_id.lower().startswith(
                ("token_", "trap_")
            ):
                continue
            name = str(row.get("name", "")).strip()
            if not name:
                continue
            try:
                rarity = max(0, min(6, int(row.get("rarity", 6))))
            except (TypeError, ValueError):
                rarity = 6
            progression = progression_by_id.get(operator_id, {})
            try:
                own = max(0, int(progression.get("own", 0)))
                sample_size = max(0, int(progression.get("sampleSize", 0)))
            except (TypeError, ValueError):
                own = 0
                sample_size = 0
            own_rate = min(1.0, own / sample_size) if sample_size > 0 else None
            elite2_rate = (
                count_at_least(progression.get("elite"), 2, own)
                if own > 0
                else None
            )
            skill_rates = (
                tuple(
                    tuple(
                        count_at_least(
                            progression.get(f"skill{index}"),
                            target,
                            own,
                        )
                        for target in range(1, 4)
                    )
                    for index in range(1, 4)
                )
                if own > 0
                else ()
            )
            module_rows = [
                progression.get(f"mod{module_type}")
                for module_type in ("X", "Y", "D", "A", "B")
                if isinstance(progression.get(f"mod{module_type}"), dict)
            ]
            module_rates = (
                tuple(
                    max(
                        count_at_least(module, target, own)
                        for module in module_rows
                    )
                    for target in range(1, 4)
                )
                if own > 0 and module_rows
                else None
            )
            release = releases.get(operator_id, {})
            if not isinstance(release, dict):
                release = {}
            release_date = str(release.get("updateTime", ""))[:10].replace("/", "-")
            operators.append(
                OperatorInfo(
                    name=name,
                    rarity=rarity,
                    operator_id=operator_id,
                    own_rate=own_rate,
                    elite2_rate=elite2_rate,
                    skill_mastery_rates=skill_rates,
                    module_rank_rates=module_rates,
                    progression_sample_size=sample_size,
                    obtain_approach=str(release.get("obtainApproach", "")),
                    release_date=release_date,
                )
            )
        if not operators:
            raise ValueError("干员元数据为空")
        return cls(operators)

    @classmethod
    def from_file(cls, path: Path) -> "OperatorCatalog":
        return cls.from_payload(json.loads(path.read_text(encoding="utf-8")))

    def get(self, name: str) -> tuple[OperatorInfo, bool]:
        operator = self.by_name.get(name)
        if operator is None:
            return OperatorInfo(name=name, rarity=6), False
        return operator, True


def default_requirement(rarity: int) -> Requirement:
    elite, level, skill_level = DEFAULT_REQUIREMENTS.get(
        rarity,
        DEFAULT_REQUIREMENTS[6],
    )
    return Requirement(
        elite=elite,
        level=level,
        skill_level=skill_level,
        module=0,
        potentiality=1,
        sources={"default"},
    )


def _digit(value: str) -> int:
    return CHINESE_DIGITS.get(value, int(value) if value.isdigit() else 0)


def extract_text_requirement(text: str, *, allow_compact: bool) -> dict[str, int]:
    normalized = unicodedata.normalize("NFKC", text)
    values: dict[str, int] = {}

    compact = re.search(r"(?<!\d)([012])(\d{2})([0-3])(?!\d)", normalized)
    if allow_compact and compact:
        values["elite"] = int(compact.group(1))
        values["level"] = int(compact.group(2))
        mastery = int(compact.group(3))
        values["skill_level"] = 7 + mastery if mastery else 7

    elite_level = re.search(
        r"(?:精英?|[eE])\s*([012零一二])\s*(?:阶段)?\s*(\d{1,2})?",
        normalized,
    )
    if elite_level:
        values["elite"] = _digit(elite_level.group(1))
        if elite_level.group(2):
            values["level"] = int(elite_level.group(2))

    explicit_level = re.search(r"(?:等级|[lL][vV]|level)\s*[.:：]?\s*(\d{1,2})", normalized)
    if explicit_level:
        values["level"] = int(explicit_level.group(1))

    mastery = re.search(r"专(?:精)?\s*([一二三123])", normalized)
    if mastery:
        values["skill_level"] = 7 + _digit(mastery.group(1))
    elif re.search(r"无专精|不专|技能\s*7", normalized):
        values["skill_level"] = 7

    module = re.search(
        r"(?:(?:模组?|module)\s*([一二三123])(?:级)?|([一二三123])级?模组)",
        normalized,
        re.I,
    )
    if module:
        values["module"] = _digit(module.group(1) or module.group(2))
    elif re.search(r"无模组|无模|不带模组", normalized):
        values["module"] = 0

    potential = re.search(r"潜能?\s*([一二三四五六123456])", normalized)
    if potential:
        chinese_potential = {"四": 4, "五": 5, "六": 6}
        token = potential.group(1)
        values["potentiality"] = chinese_potential.get(token, _digit(token))
    return values


def _merge_max(target: dict[str, int], incoming: dict[str, int]) -> None:
    for key, value in incoming.items():
        target[key] = max(target.get(key, value), value)


def parse_text_requirements(
    text: str,
    operator_names: Iterable[str],
) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    operator_values: dict[str, dict[str, int]] = defaultdict(dict)
    global_values: dict[str, int] = {}
    names = sorted(set(operator_names), key=len, reverse=True)
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched_names = [name for name in names if name and name in line]
        is_global = any(marker in line for marker in GLOBAL_REQUIREMENT_MARKERS)
        values = extract_text_requirement(
            line,
            allow_compact=bool(matched_names or is_global),
        )
        if not values:
            continue
        if is_global:
            _merge_max(global_values, values)
        for name in matched_names:
            _merge_max(operator_values[name], values)
    return dict(operator_values), global_values


def _structured_requirement(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    if (
        all(raw.get(key) in (None, 0) for key in ("elite", "level", "skill_level", "potentiality"))
        and raw.get("module") in (None, -1, 0)
    ):
        return None
    defaults = {
        "elite": 0,
        "level": 0,
        "skill_level": 0,
        "module": -1,
        "potentiality": 0,
    }
    values: dict[str, int] = {}
    meaningful = False
    for key, default in defaults.items():
        try:
            value = int(raw.get(key, default))
        except (TypeError, ValueError):
            value = default
        values[key] = value
        if value != default:
            meaningful = True
    return values if meaningful else None


def resolve_requirement(
    operator: dict[str, Any],
    rarity: int,
    operator_text: dict[str, int] | None,
    global_text: dict[str, int],
) -> Requirement:
    requirement = default_requirement(rarity)
    for source, values in (
        ("global_text", global_text),
        ("operator_text", operator_text or {}),
    ):
        if values:
            for key, value in values.items():
                setattr(requirement, key, value)
                requirement.specified_fields.add(key)
            requirement.sources.add(source)
    structured = _structured_requirement(operator.get("requirements"))
    if structured is not None:
        for key, value in structured.items():
            if key == "module" and value < 0:
                continue
            if key in {"level", "skill_level", "potentiality"} and value == 0:
                continue
            setattr(requirement, key, value)
            requirement.specified_fields.add(key)
        requirement.sources.add("structured")
    return requirement
