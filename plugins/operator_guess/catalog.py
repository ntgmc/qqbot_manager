from __future__ import annotations

import asyncio
import json
import random
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .config import Config
from .media import AssetStore, ImageCropper, MediaError
from .models import GuessMode, OperatorInfo, PreparedQuestion, SkillInfo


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
        self.operators: tuple[OperatorInfo, ...] = ()
        self.answer_map: dict[str, OperatorInfo] = {}
        self.ready = False
        self.last_error = ""
        self._refresh_lock = asyncio.Lock()

    @property
    def snapshot_path(self) -> Path:
        return self.config.operator_guess_cache_directory / "catalog_snapshot.json"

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
                url = (
                    f"{self.config.operator_guess_portrait_base_url}/"
                    f"{quote(portrait_id, safe='')}.png"
                )
                portraits.setdefault(char_id, []).append(url)

        operators: list[OperatorInfo] = []
        for operator_id, row in character_table.items():
            if not isinstance(row, dict) or not str(operator_id).startswith("char_"):
                continue
            profession_code = str(row.get("profession", ""))
            if profession_code not in PROFESSION_LABELS:
                continue
            name = str(row.get("name", "")).strip()
            if not name or "预备干员" in name:
                continue
            operator_portraits = tuple(dict.fromkeys(portraits.get(str(operator_id), ())))
            if not operator_portraits:
                fallback_id = f"{operator_id}_1"
                operator_portraits = (
                    f"{self.config.operator_guess_portrait_base_url}/"
                    f"{quote(fallback_id, safe='')}.png",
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
                if not skill_name or skill_name in GENERIC_SKILL_NAMES:
                    continue
                icon_id = str(skill_row.get("iconId") or skill_id).strip()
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
        self.operators = tuple(operators)
        self.answer_map = {normalize_answer(item.name): item for item in operators}
        self.ready = True

    def resolve(self, text: str) -> OperatorInfo | None:
        return self.answer_map.get(normalize_answer(text))

    def candidates(self, mode: GuessMode, excluded_ids: set[str]) -> list[OperatorInfo]:
        result = [
            operator
            for operator in self.operators
            if operator.operator_id not in excluded_ids
            and (operator.portrait_urls if mode == "portrait" else operator.skills)
        ]
        if not result and excluded_ids:
            return self.candidates(mode, set())
        return result

    def _hints(self, operator: OperatorInfo) -> list[str]:
        hints = [f"TA是{operator.rarity}星{operator.profession}干员"]
        if len(operator.name) > 1:
            hints.append(f"TA的代号里有一个字是【{self.rng.choice(operator.name)}】")
        self.rng.shuffle(hints)
        return hints

    async def prepare_question(
        self,
        mode: GuessMode,
        excluded_ids: set[str],
    ) -> PreparedQuestion:
        candidates = self.candidates(mode, excluded_ids)
        self.rng.shuffle(candidates)
        last_error: Exception | None = None
        for operator in candidates[:20]:
            try:
                if mode == "portrait":
                    url = self.rng.choice(operator.portrait_urls)
                    content = await self.assets.get(url)
                    cropper = ImageCropper(content, rng=self.rng)
                    return PreparedQuestion(
                        operator=operator,
                        mode=mode,
                        image=cropper.crop(),
                        media_state=cropper,
                        hints=self._hints(operator),
                    )
                skill = self.rng.choice(operator.skills)
                content = await self.assets.get(skill.icon_url)
                return PreparedQuestion(
                    operator=operator,
                    mode=mode,
                    image=content,
                    hints=self._hints(operator),
                )
            except MediaError as error:
                last_error = error
        raise CatalogError(f"没有可用题目资源：{type(last_error).__name__}") from last_error
