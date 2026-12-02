from __future__ import annotations

import asyncio
import json
import random
import time
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .config import Config
from .media import (
    AssetStore,
    ImageCropper,
    JigsawPortrait,
    MediaError,
    MediaStorageError,
    NightmarePortrait,
    PermanentMediaError,
    PixelatedPortrait,
)
from .models import (
    GuessMode,
    OperatorAlias,
    OperatorInfo,
    PreparedQuestion,
    SkillInfo,
)


PROFESSION_LABELS = {
    "PIONEER": "先锋",
    "WARRIOR": "近卫",
    "TANK": "重装",
    "SNIPER": "狙击",
    "CASTER": "术师",
    "MEDIC": "医疗",
    "SUPPORT": "辅助",
    "SPECIAL": "特种",
}

GENERIC_SKILL_NAMES = {"α型", "β型", "γ型", "急救"}
EXCLUDED_OPERATOR_IDS = {"char_617_sharp2"}
EXCLUDED_OPERATOR_NAME_PARTS = ("预备干员", "盟约")
QUESTION_CANDIDATE_LIMIT = 20
QUESTION_PREPARE_CONCURRENCY = 4
ASSET_INVENTORY_VERSION = 2
SUPPORTED_ASSET_INVENTORY_VERSIONS = {1, ASSET_INVENTORY_VERSION}


def _is_generic_skill_name(name: str) -> bool:
    return any(
        name == generic_name or name.endswith(f"·{generic_name}")
        for generic_name in GENERIC_SKILL_NAMES
    )

BUILTIN_OPERATOR_ALIASES: dict[str, tuple[str, ...]] = {
    "阿米娅": ("阿米驴", "兔兔"),
    "能天使": ("阿能",),
    "推进之王": ("推王",),
    "银灰": ("银老板",),
    "艾雅法拉": ("小羊",),
    "伊芙利特": ("小火龙",),
    "塞雷娅": ("塞妈",),
    "史尔特尔": ("42姐", "42"),
    "棘刺": ("大刺刺",),
    "山": ("山哥",),
    "泥岩": ("泥宝",),
    "凯尔希": ("老猞猁",),
    "斯卡蒂": ("蒂蒂",),
    "浊心斯卡蒂": ("红蒂",),
    "假日威龙陈": ("水陈",),
    "耀骑士临光": ("耀骑士", "耀临光"),
    "缄默德克萨斯": ("异德",),
    "麒麟R夜刀": ("麒麟夜刀", "异夜"),
    "焰影苇草": ("异苇",),
    "纯烬艾雅法拉": ("异羊",),
    "玛恩纳": ("叔叔",),
    "令": ("令姐",),
    "铃兰": ("小狐狸",),
    "安洁莉娜": ("洁哥",),
    "陈": ("陈sir",),
    "星熊": ("熊姐",),
    "煌": ("大猫猫",),
    "重岳": ("大哥",),
    "W": ("W姐",),
}


class CatalogError(RuntimeError):
    pass


def normalize_answer(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _rarity(value: object) -> int:
    if isinstance(value, int):
        return value + 1 if 0 <= value <= 5 else value
    text = str(value)
    if text.startswith("TIER_") and text[5:].isdigit():
        return int(text[5:])
    return 0


class OperatorCatalog:
    def __init__(
        self,
        config: Config,
        client: httpx.AsyncClient,
        assets: AssetStore,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.assets = assets
        self.rng = rng or random.Random()
        self.source_operators: tuple[OperatorInfo, ...] = ()
        self.operators: tuple[OperatorInfo, ...] = ()
        self.answer_map: dict[str, OperatorInfo] = {}
        self.canonical_map: dict[str, OperatorInfo] = {}
        self.operator_id_map: dict[str, OperatorInfo] = {}
        self.custom_aliases: dict[str, OperatorAlias] = {}
        self.ready = False
        self.last_error = ""
        self.cache_warming = False
        self.cache_total = 0
        self.cache_completed = 0
        self.cache_skipped = 0
        self.cache_retrying = 0
        self._refresh_lock = asyncio.Lock()

    @property
    def snapshot_path(self) -> Path:
        return self.config.operator_guess_cache_directory / "catalog_snapshot.json"

    @property
    def asset_inventory_path(self) -> Path:
        return self.config.operator_guess_cache_directory / "asset_inventory.json"

    async def _request_json(self, url: str) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.config.operator_guess_request_retries + 1):
            try:
                response = await self.client.get(url)
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, json.JSONDecodeError, ValueError) as error:
                last_error = error
                if attempt < self.config.operator_guess_request_retries:
                    await asyncio.sleep(2**attempt)
        raise CatalogError(f"数据请求失败：{type(last_error).__name__}") from last_error

    @staticmethod
    def _read_snapshot(path: Path) -> dict[str, Any]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise CatalogError("本地资源快照格式错误")
        return payload

    @staticmethod
    def _write_snapshot(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)

    @staticmethod
    def _read_asset_inventory(
        path: Path,
    ) -> tuple[
        dict[str, tuple[str, ...]],
        set[str],
        set[str],
        set[str],
    ]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise CatalogError("本地资源清单格式错误")
        version = payload.get("version")
        if version not in SUPPORTED_ASSET_INVENTORY_VERSIONS:
            raise CatalogError("本地资源清单版本不受支持")
        raw_cached_portraits = payload.get("portraits", {})
        raw_cached_skills = payload.get("skills", [])
        raw_skipped_portraits = payload.get("skipped_portraits", {})
        raw_skipped_skills = payload.get("skipped_skills", [])
        if (
            not isinstance(raw_cached_portraits, dict)
            or not isinstance(raw_cached_skills, list)
            or not isinstance(raw_skipped_skills, list)
        ):
            raise CatalogError("本地资源清单格式错误")

        portraits: dict[str, tuple[str, ...]] = {}
        for operator_id, urls in raw_cached_portraits.items():
            if isinstance(urls, str) and version == 1:
                normalized_urls = (urls,)
            elif isinstance(urls, list) and all(
                isinstance(url, str) for url in urls
            ):
                normalized_urls = tuple(urls)
            else:
                raise CatalogError("本地资源清单格式错误")
            if not isinstance(operator_id, str):
                raise CatalogError("本地资源清单格式错误")
            portraits[operator_id] = normalized_urls
        if not all(isinstance(url, str) for url in raw_cached_skills):
            raise CatalogError("本地资源清单格式错误")

        skipped_portraits: set[str] = set()
        if version == 1:
            if not isinstance(raw_skipped_portraits, dict):
                raise CatalogError("本地资源清单格式错误")
            skipped_rows = raw_skipped_portraits.items()
        else:
            if not isinstance(raw_skipped_portraits, list):
                raise CatalogError("本地资源清单格式错误")
            skipped_rows = (("", raw_skipped_portraits),)
        for operator_id, urls in skipped_rows:
            if (
                not isinstance(operator_id, str)
                or not isinstance(urls, list)
                or not all(isinstance(url, str) for url in urls)
            ):
                raise CatalogError("本地资源清单格式错误")
            skipped_portraits.update(urls)
        if not all(isinstance(url, str) for url in raw_skipped_skills):
            raise CatalogError("本地资源清单格式错误")
        return (
            portraits,
            set(raw_cached_skills),
            skipped_portraits,
            set(raw_skipped_skills),
        )

    @staticmethod
    def _write_asset_inventory(
        path: Path,
        portraits: dict[str, tuple[str, ...]],
        skills: set[str],
        skipped_portraits: set[str],
        skipped_skills: set[str],
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": ASSET_INVENTORY_VERSION,
                    "portraits": {
                        operator_id: list(urls)
                        for operator_id, urls in sorted(portraits.items())
                    },
                    "skills": sorted(skills),
                    "skipped_portraits": sorted(skipped_portraits),
                    "skipped_skills": sorted(skipped_skills),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        temporary.replace(path)

    async def initialize(self) -> None:
        path = self.snapshot_path
        cached: dict[str, Any] | None = None
        if path.exists():
            try:
                cached = await asyncio.to_thread(self._read_snapshot, path)
                self._apply_snapshot(cached)
            except (OSError, json.JSONDecodeError, CatalogError, KeyError, TypeError):
                self.last_error = "本地资源快照损坏"
        stale = True
        if path.exists():
            age = time.time() - path.stat().st_mtime
            stale = age >= self.config.operator_guess_resource_stale_hours * 3600
        if cached is None or stale:
            try:
                await self.refresh()
            except CatalogError as error:
                self.last_error = str(error)
                if cached is None:
                    self.ready = False
        if self.source_operators:
            await self.preload_assets()

    async def refresh(self) -> None:
        async with self._refresh_lock:
            character, skill, skin = await asyncio.gather(
                self._request_json(self.config.operator_guess_character_table_url),
                self._request_json(self.config.operator_guess_skill_table_url),
                self._request_json(self.config.operator_guess_skin_table_url),
            )
            snapshot = {"character": character, "skill": skill, "skin": skin}
            self._apply_snapshot(snapshot)
            await asyncio.to_thread(self._write_snapshot, self.snapshot_path, snapshot)
            self.last_error = ""

    def _apply_snapshot(self, snapshot: dict[str, Any]) -> None:
        character_table = snapshot["character"]
        skill_table = snapshot["skill"]
        skin_table = snapshot["skin"]
        if not all(isinstance(item, dict) for item in (character_table, skill_table, skin_table)):
            raise CatalogError("游戏数据表格式错误")

        portraits: dict[str, list[str]] = {}
        skin_rows = skin_table.get("charSkins", skin_table)
        if isinstance(skin_rows, dict):
            for row in skin_rows.values():
                if not isinstance(row, dict):
                    continue
                char_id = str(row.get("charId", ""))
                portrait_id = str(row.get("portraitId", ""))
                if not char_id or not portrait_id:
                    continue
                portrait_filename = portrait_id.replace("#", "_")
                url = (
                    f"{self.config.operator_guess_portrait_base_url}/"
                    f"{quote(portrait_filename, safe='')}.png"
                )
                portraits.setdefault(char_id, []).append(url)

        operators: list[OperatorInfo] = []
        for operator_id, row in character_table.items():
            if (
                not isinstance(row, dict)
                or not str(operator_id).startswith("char_")
                or str(operator_id) in EXCLUDED_OPERATOR_IDS
            ):
                continue
            profession_code = str(row.get("profession", ""))
            if profession_code not in PROFESSION_LABELS:
                continue
            name = str(row.get("name", "")).strip()
            if not name or any(
                part in name for part in EXCLUDED_OPERATOR_NAME_PARTS
            ):
                continue
            fallback_id = f"{operator_id}_1"
            fallback_url = (
                f"{self.config.operator_guess_portrait_base_url}/"
                f"{quote(fallback_id, safe='')}.png"
            )
            operator_portraits = tuple(
                dict.fromkeys((fallback_url, *portraits.get(str(operator_id), ())))
            )
            skills: list[SkillInfo] = []
            for skill_ref in row.get("skills") or ():
                if not isinstance(skill_ref, dict):
                    continue
                skill_id = str(skill_ref.get("skillId", ""))
                skill_row = skill_table.get(skill_id)
                if not skill_id or not isinstance(skill_row, dict):
                    continue
                levels = skill_row.get("levels") or ()
                first_level = levels[0] if levels and isinstance(levels[0], dict) else {}
                skill_name = str(first_level.get("name") or skill_row.get("name") or "").strip()
                if not skill_name or _is_generic_skill_name(skill_name):
                    continue
                icon_id = str(
                    skill_row.get("iconId") or f"skill_icon_{skill_id}"
                ).strip()
                if not icon_id:
                    continue
                skills.append(
                    SkillInfo(
                        skill_id=skill_id,
                        name=skill_name,
                        icon_url=(
                            f"{self.config.operator_guess_skill_icon_base_url}/"
                            f"{quote(icon_id, safe='')}.png"
                        ),
                    )
                )
            operators.append(
                OperatorInfo(
                    operator_id=str(operator_id),
                    name=name,
                    rarity=_rarity(row.get("rarity")),
                    profession=PROFESSION_LABELS[profession_code],
                    sub_profession=str(row.get("subProfessionId", "")).strip(),
                    portrait_urls=operator_portraits,
                    skills=tuple(skills),
                )
            )
        if not operators:
            raise CatalogError("游戏数据中没有可用干员")
        self.source_operators = tuple(operators)
        self.operators = self.source_operators
        self._rebuild_answer_map()
        self.ready = False

    def _rebuild_answer_map(self) -> None:
        self.canonical_map = {
            normalize_answer(item.name): item for item in self.source_operators
        }
        self.operator_id_map = {
            item.operator_id: item for item in self.source_operators
        }
        answer_map = dict(self.canonical_map)
        for operator in self.source_operators:
            for alias in BUILTIN_OPERATOR_ALIASES.get(operator.name, ()):
                answer_map.setdefault(normalize_answer(alias), operator)
        self.answer_map = answer_map

    def apply_custom_aliases(
        self,
        aliases: tuple[OperatorAlias, ...] | list[OperatorAlias],
    ) -> None:
        self.custom_aliases = {alias.alias_key: alias for alias in aliases}

    def operator_by_name(self, text: str) -> OperatorInfo | None:
        return self.canonical_map.get(normalize_answer(text))

    def aliases_for(
        self,
        operator: OperatorInfo,
    ) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                (
                    *self.builtin_aliases_for(operator),
                    *self.custom_aliases_for(operator),
                )
            )
        )

    @staticmethod
    def builtin_aliases_for(operator: OperatorInfo) -> tuple[str, ...]:
        return BUILTIN_OPERATOR_ALIASES.get(operator.name, ())

    def custom_aliases_for(
        self,
        operator: OperatorInfo,
    ) -> tuple[str, ...]:
        return tuple(
            alias.alias
            for alias in self.custom_aliases.values()
            if alias.operator_id == operator.operator_id
        )

    def custom_alias(self, text: str) -> OperatorAlias | None:
        return self.custom_aliases.get(normalize_answer(text))

    def builtin_alias_owner(self, text: str) -> OperatorInfo | None:
        alias_key = normalize_answer(text)
        for operator in self.source_operators:
            if alias_key in {
                normalize_answer(alias)
                for alias in BUILTIN_OPERATOR_ALIASES.get(operator.name, ())
            }:
                return operator
        return None

    async def _cache_portrait(
        self,
        url: str,
    ) -> tuple[bool, bool]:
        try:
            await self.assets.get(url)
        except MediaStorageError:
            raise
        except PermanentMediaError:
            return False, False
        except MediaError:
            return False, True
        return True, False

    async def _cache_skill(self, url: str) -> tuple[bool, bool]:
        try:
            await self.assets.get(url)
        except MediaStorageError:
            raise
        except PermanentMediaError:
            return False, False
        except MediaError:
            return False, True
        return True, False

    async def _cache_round(
        self,
        portrait_pending: set[str],
        skill_pending: set[str],
    ) -> tuple[
        set[str],
        set[str],
        set[str],
        set[str],
    ]:
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        for url in portrait_pending:
            queue.put_nowait(("portrait", url))
        for url in skill_pending:
            queue.put_nowait(("skill", url))
        cached_portraits: set[str] = set()
        cached_skills: set[str] = set()
        next_portraits: set[str] = set()
        next_skills: set[str] = set()

        async def worker() -> None:
            while True:
                try:
                    kind, url = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    if kind == "portrait":
                        cached, retryable = await self._cache_portrait(url)
                    else:
                        cached, retryable = await self._cache_skill(url)
                    if cached:
                        self.cache_completed += 1
                    elif not retryable:
                        self.cache_skipped += 1
                    if cached or not retryable:
                        self.cache_retrying = max(0, self.cache_retrying - 1)
                    if kind == "portrait":
                        if cached:
                            cached_portraits.add(url)
                        elif retryable:
                            next_portraits.add(url)
                    elif cached:
                        cached_skills.add(url)
                    elif retryable:
                        next_skills.add(url)
                finally:
                    queue.task_done()

        worker_count = min(
            queue.qsize(),
            self.config.operator_guess_asset_cache_concurrency,
        )
        tasks = [asyncio.create_task(worker()) for _ in range(worker_count)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return (
            cached_portraits,
            cached_skills,
            next_portraits,
            next_skills,
        )

    def _publish_cached_operators(
        self,
        portraits: set[str],
        skills: set[str],
    ) -> dict[str, tuple[str, ...]]:
        operators_by_name: dict[str, OperatorInfo] = {}
        for operator in self.source_operators:
            cached_portraits = tuple(
                url for url in operator.portrait_urls if url in portraits
            )
            cached_skills = tuple(
                skill for skill in operator.skills if skill.icon_url in skills
            )
            if not cached_portraits and not cached_skills:
                continue
            candidate = replace(
                operator,
                portrait_urls=cached_portraits,
                skills=cached_skills,
            )
            name_key = normalize_answer(candidate.name)
            current = operators_by_name.get(name_key)
            if current is None or (
                bool(candidate.portrait_urls) + bool(candidate.skills),
                len(candidate.portrait_urls) + len(candidate.skills),
                len(candidate.skills),
            ) > (
                bool(current.portrait_urls) + bool(current.skills),
                len(current.portrait_urls) + len(current.skills),
                len(current.skills),
            ):
                operators_by_name[name_key] = candidate
        self.operators = tuple(operators_by_name.values())
        self._rebuild_answer_map()
        return {
            operator.operator_id: operator.portrait_urls
            for operator in self.operators
            if operator.portrait_urls
        }

    async def preload_assets(self) -> None:
        self.ready = False
        self.cache_warming = True
        recorded_portraits: dict[str, tuple[str, ...]] = {}
        recorded_skills: set[str] = set()
        recorded_skipped_portraits: set[str] = set()
        recorded_skipped_skills: set[str] = set()
        if self.asset_inventory_path.exists():
            try:
                (
                    recorded_portraits,
                    recorded_skills,
                    recorded_skipped_portraits,
                    recorded_skipped_skills,
                ) = await asyncio.to_thread(
                    self._read_asset_inventory,
                    self.asset_inventory_path,
                )
            except (OSError, json.JSONDecodeError, CatalogError, TypeError):
                recorded_portraits = {}
                recorded_skills = set()
                recorded_skipped_portraits = set()
                recorded_skipped_skills = set()
        all_portraits = {
            url
            for operator in self.source_operators
            for url in operator.portrait_urls
        }
        recorded_portrait_urls = {
            url
            for urls in recorded_portraits.values()
            for url in urls
        }
        portraits = {
            url
            for url in all_portraits & recorded_portrait_urls
            if self.assets.is_cached(url)
        }
        skipped_portraits = (
            all_portraits & recorded_skipped_portraits
        ) - portraits
        portrait_pending = all_portraits - portraits - skipped_portraits

        unique_skills = {
            skill.icon_url
            for operator in self.source_operators
            for skill in operator.skills
        }
        cached_skills = {
            url
            for url in unique_skills & recorded_skills
            if self.assets.is_cached(url)
        }
        skipped_skills = (
            unique_skills & recorded_skipped_skills
        ) - cached_skills
        skill_pending = unique_skills - cached_skills - skipped_skills
        self.cache_total = len(all_portraits) + len(unique_skills)
        self.cache_completed = len(portraits) + len(cached_skills)
        self.cache_skipped = len(skipped_portraits) + len(skipped_skills)
        self.cache_retrying = len(portrait_pending) + len(skill_pending)
        retry_round = 0
        try:
            while portrait_pending or skill_pending:
                current_portraits = portrait_pending
                current_skills = skill_pending
                (
                    new_portraits,
                    new_skills,
                    next_portraits,
                    next_skills,
                ) = await self._cache_round(current_portraits, current_skills)
                portraits.update(new_portraits)
                cached_skills.update(new_skills)
                skipped_portraits.update(
                    current_portraits - new_portraits - next_portraits
                )
                skipped_skills.update(
                    current_skills - new_skills - next_skills
                )
                portrait_pending = next_portraits
                skill_pending = next_skills
                self.cache_retrying = len(portrait_pending) + len(skill_pending)
                if portrait_pending or skill_pending:
                    if retry_round >= self.config.operator_guess_asset_retry_rounds:
                        self.cache_skipped += len(portrait_pending) + len(skill_pending)
                        portrait_pending = set()
                        skill_pending = set()
                        self.cache_retrying = 0
                        break
                    retry_round += 1
                    await asyncio.sleep(self.config.operator_guess_asset_retry_seconds)
            portrait_inventory = self._publish_cached_operators(
                portraits,
                cached_skills,
            )
            self.cache_warming = False
            self.cache_retrying = 0
            await self.assets.prune(portraits | cached_skills)
            await asyncio.to_thread(
                self._write_asset_inventory,
                self.asset_inventory_path,
                portrait_inventory,
                cached_skills,
                skipped_portraits,
                skipped_skills,
            )
            if not any(operator.portrait_urls for operator in self.operators):
                raise CatalogError("本地没有可用立绘资源")
            if not any(operator.skills for operator in self.operators):
                raise CatalogError("本地没有可用技能资源")
            self.ready = True
            self.last_error = ""
        except asyncio.CancelledError:
            self.cache_warming = False
            raise
        except Exception as error:
            self.cache_warming = False
            self.ready = False
            self.last_error = str(error)
            raise

    def resolve(self, text: str) -> OperatorInfo | None:
        answer_key = normalize_answer(text)
        operator = self.answer_map.get(answer_key)
        if operator is not None:
            return operator
        alias = self.custom_alias(text)
        if alias is None:
            return None
        return self.operator_id_map.get(alias.operator_id)

    def status_text(self) -> str:
        if self.cache_warming:
            processed = self.cache_completed + self.cache_skipped
            details = []
            if self.cache_skipped:
                details.append(f"跳过 {self.cache_skipped}")
            if self.cache_retrying:
                details.append(f"剩余 {self.cache_retrying} 项")
            detail = f"（{'，'.join(details)}）" if details else ""
            return (
                f"正在缓存猜干员资源：已处理 {processed}/{self.cache_total} 项{detail}。"
                "缓存完成后才能开局。"
            )
        if self.ready:
            portraits = sum(
                len(operator.portrait_urls) for operator in self.operators
            )
            skills = len(
                {
                    skill.icon_url
                    for operator in self.operators
                    for skill in operator.skills
                }
            )
            return (
                f"猜干员本地资源已就绪：{portraits} 张立绘、"
                f"{skills} 个技能图标，出题时无需访问远端。"
            )
        detail = f"：{self.last_error}" if self.last_error else "。"
        return f"猜干员资源索引尚未就绪{detail}"

    def candidates(self, mode: GuessMode, excluded_ids: set[str]) -> list[OperatorInfo]:
        portrait_mode = mode in {
            "portrait",
            "portrait_hard",
            "portrait_extreme",
            "portrait_nightmare",
            "portrait_pixel",
        }
        result = [
            operator
            for operator in self.operators
            if operator.operator_id not in excluded_ids
            and (operator.portrait_urls if portrait_mode else operator.skills)
        ]
        if not result and excluded_ids:
            return self.candidates(mode, set())
        return result

    def _hints(self, operator: OperatorInfo) -> list[str]:
        hints = [f"TA是{operator.rarity}星{operator.profession}干员"]
        if len(operator.name) > 1:
            hints.append(f"TA的代号里有【{self.rng.choice(operator.name)}】这个字")
        self.rng.shuffle(hints)
        return hints

    def _build_question(
        self,
        mode: GuessMode,
        operator: OperatorInfo,
        content: bytes,
        skill: SkillInfo | None,
        hints: list[str],
        rng: random.Random,
    ) -> PreparedQuestion:
        if mode in {
            "portrait",
            "portrait_hard",
            "portrait_extreme",
            "portrait_nightmare",
            "portrait_pixel",
        }:
            if mode == "portrait_pixel":
                pixelated = PixelatedPortrait(content)
                return PreparedQuestion(
                    operator=operator,
                    mode=mode,
                    image=pixelated.render(),
                    media_state=pixelated,
                    hints=hints,
                )
            if mode == "portrait_nightmare":
                nightmare = NightmarePortrait(content, rng=rng)
                return PreparedQuestion(
                    operator=operator,
                    mode=mode,
                    image=nightmare.render(),
                    media_state=nightmare,
                    hints=hints,
                )
            if mode == "portrait_extreme":
                jigsaw = JigsawPortrait(content, rng=rng)
                return PreparedQuestion(
                    operator=operator,
                    mode=mode,
                    image=jigsaw.render(),
                    media_state=jigsaw,
                    hints=hints,
                )
            cropper = ImageCropper(
                content,
                rng=rng,
                difficulty="hard" if mode == "portrait_hard" else "normal",
            )
            return PreparedQuestion(
                operator=operator,
                mode=mode,
                image=cropper.crop(),
                media_state=cropper,
                hints=hints,
            )
        if skill is None:
            raise ValueError("技能题缺少技能资源")
        return PreparedQuestion(
            operator=operator,
            mode=mode,
            image=content,
            hints=hints,
        )

    async def prepare_question(
        self,
        mode: GuessMode,
        excluded_ids: set[str],
    ) -> PreparedQuestion:
        candidates = self.candidates(mode, excluded_ids)
        self.rng.shuffle(candidates)
        remaining = iter(candidates[:QUESTION_CANDIDATE_LIMIT])
        active: dict[
            asyncio.Task[bytes],
            tuple[OperatorInfo, SkillInfo | None],
        ] = {}
        last_error: Exception | None = None
        portrait_mode = mode in {
            "portrait",
            "portrait_hard",
            "portrait_extreme",
            "portrait_nightmare",
            "portrait_pixel",
        }

        def fill_active() -> None:
            while len(active) < QUESTION_PREPARE_CONCURRENCY:
                operator = next(remaining, None)
                if operator is None:
                    return
                skill = None if portrait_mode else self.rng.choice(operator.skills)
                url = (
                    self.rng.choice(operator.portrait_urls)
                    if portrait_mode
                    else skill.icon_url
                )
                task = asyncio.create_task(
                    self.assets.get_cached(url),
                    name=f"operator-guess-asset-{operator.operator_id}",
                )
                active[task] = (operator, skill)

        fill_active()
        try:
            while active:
                done, _ = await asyncio.wait(
                    active,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                loaded: list[tuple[OperatorInfo, SkillInfo | None, bytes]] = []
                unexpected_error: Exception | None = None
                for task in done:
                    operator, skill = active.pop(task)
                    try:
                        content = task.result()
                    except MediaError as error:
                        last_error = error
                    except Exception as error:
                        unexpected_error = unexpected_error or error
                    else:
                        loaded.append((operator, skill, content))
                if unexpected_error is not None:
                    raise unexpected_error
                for operator, skill, content in loaded:
                    try:
                        hints = self._hints(operator)
                        rng = random.Random(self.rng.randint(0, 2**63 - 1))
                        return await asyncio.to_thread(
                            self._build_question,
                            mode,
                            operator,
                            content,
                            skill,
                            hints,
                            rng,
                        )
                    except MediaError as error:
                        last_error = error
                fill_active()
        finally:
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)

        raise CatalogError(
            f"没有可用题目资源：{type(last_error).__name__}"
        ) from last_error
