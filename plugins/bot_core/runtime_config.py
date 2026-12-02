from __future__ import annotations

import asyncio
import copy
import inspect
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from nonebot import logger

from plugins.bot_core.database import store
from plugins.bot_core.interaction import ConfigApplyError, InputError
from plugins.bot_core.site_footer import filing_text, police_filing_text


Parser = Callable[[str], Any]
ReloadCallback = Callable[[], Awaitable[None] | None]


def _filing(parser: Parser) -> Parser:
    def parse(value: str) -> str:
        try:
            return parser(value)
        except ValueError as error:
            raise InputError(str(error)) from error
    return parse


def _boolean(value: str) -> bool:
    normalized = value.strip().casefold()
    if normalized in {"开", "是", "true", "on", "1"}:
        return True
    if normalized in {"关", "否", "false", "off", "0"}:
        return False
    raise InputError("布尔值只接受：开或关。")


def _integer(minimum: int, maximum: int) -> Parser:
    def parse(value: str) -> int:
        try:
            result = int(value.strip())
        except ValueError as error:
            raise InputError("配置值必须是整数。") from error
        if not minimum <= result <= maximum:
            raise InputError(f"配置值必须在 {minimum} 至 {maximum} 之间。")
        return result

    return parse


def _ids(value: str) -> set[int]:
    normalized = value.strip()
    if normalized == "-":
        return set()
    parts = [part for part in re.split(r"[\s,，]+", normalized) if part]
    if not parts or any(not part.isdecimal() or int(part) <= 0 for part in parts):
        raise InputError("群号列表应使用逗号分隔的正整数；使用 - 表示空列表。")
    result = {int(part) for part in parts}
    if len(result) != len(parts):
        raise InputError("群号列表不能包含重复值。")
    return result


def _keywords(value: str) -> set[str]:
    normalized = value.strip()
    parts = [part.strip() for part in re.split(r"[,，]+", normalized) if part.strip()]
    if not parts or len(parts) > 20 or any(len(part) > 20 for part in parts):
        raise InputError("请填写 1 至 20 个关键词，用逗号分隔，每个不超过 20 字。")
    return set(parts)


def _call_admin_patterns(value: str) -> list[str]:
    from plugins.call_admin.config import validate_reminder_patterns

    try:
        try:
            patterns = json.loads(value)
        except json.JSONDecodeError:
            patterns = value.splitlines()
        if not isinstance(patterns, list):
            raise ValueError("提示正则应为每行一条，或 JSON 数组；使用 [] 清空。")
        return validate_reminder_patterns(patterns)
    except ValueError as error:
        raise InputError(str(error)) from error


def _farming_patterns(*, material: bool = False) -> Parser:
    def parse(value: str) -> list[str]:
        from plugins.arknights_farming.matching import validate_patterns

        try:
            try:
                patterns = json.loads(value)
            except json.JSONDecodeError:
                patterns = value.splitlines()
            if not isinstance(patterns, list):
                raise ValueError("匹配正则应为每行一条，或 JSON 数组；使用 [] 清空。")
            return validate_patterns(patterns, material=material)
        except ValueError as error:
            raise InputError(str(error)) from error
    return parse


def _clock(value: str) -> str:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if match is None:
        raise InputError("时间必须使用 HH:MM 格式。")
    hour, minute = map(int, match.groups())
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise InputError("时间必须是有效的 24 小时时间。")
    return f"{hour:02d}:{minute:02d}"


def _text(maximum: int = 64) -> Parser:
    def parse(value: str) -> str:
        normalized = value.strip()
        if normalized == "-":
            return ""
        if len(normalized) > maximum:
            raise InputError(f"配置文本不能超过 {maximum} 字。")
        return normalized

    return parse


def _format(value: Any) -> str:
    if isinstance(value, bool):
        return "开" if value else "关"
    if isinstance(value, set):
        return ",".join(str(item) for item in sorted(value)) or "-"
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return str(value) if value != "" else "-"


@dataclass(frozen=True, slots=True)
class RuntimeSettingSpec:
    module: str
    key: str
    parser: Parser
    restart_required: bool = False

    @property
    def name(self) -> str:
        return f"{self.module}.{self.key}"


SPECS = tuple(
    RuntimeSettingSpec(module, key, parser, restart)
    for module, key, parser, restart in (
        ("core", "message_sending_enabled", _boolean, False),
        ("manager", "web_footer_icp", _filing(filing_text), False),
        ("manager", "web_footer_police", _filing(police_filing_text), False),
        ("manager", "message_retention_days", _integer(1, 3650), False),
        ("manager", "recent_speech_default_count", _integer(1, 100), False),
        ("manager", "export_max_messages", _integer(1, 1_000_000), False),
        ("manager", "analysis_max_range_days", _integer(1, 365), False),
        ("manager", "analysis_max_messages", _integer(1, 100_000), False),
        ("manager", "cleanup_inactive_days_default", _integer(1, 3650), False),
        ("manager", "cleanup_max_level_default", _integer(0, 100), False),
        ("manager", "cleanup_min_remaining_members", _integer(1, 5000), False),
        ("manager", "cleanup_auto_interval_hours", _integer(1, 720), False),
        ("manager", "member_scan_interval_hours", _integer(1, 720), False),
        ("manager", "qa_max_images", _integer(1, 9), False),
        ("manager", "website_notifications_enabled", _boolean, True),
        ("manager", "website_status_alerts_enabled", _boolean, False),
        ("manager", "website_operations_alerts_enabled", _boolean, False),
        ("manager", "website_failure_alert_delay_seconds", _integer(0, 86400), False),
        ("manager", "website_notification_group_ids", _ids, False),
        ("manager", "website_poll_interval_seconds", _integer(5, 3600), False),
        ("call_admin", "call_admin_keywords", _keywords, False),
        ("call_admin", "call_admin_reminder_patterns", _call_admin_patterns, False),
        ("call_admin", "call_admin_cooldown_seconds", _integer(1, 3600), False),
        ("farming", "arknights_farming_regex_enabled", _boolean, False),
        ("farming", "arknights_farming_overview_patterns", _farming_patterns(), False),
        ("farming", "arknights_farming_material_patterns", _farming_patterns(material=True), False),
        ("prts", "prts_refresh_time", _clock, False),
        ("prts", "prts_stale_hours", _integer(1, 720), False),
        ("maa", "maa_auto_upload_enabled", _boolean, False),
        ("maa", "maa_auto_upload_group_ids", _ids, False),
        ("maa", "maa_auto_upload_interval_seconds", _integer(60, 86400), False),
        ("maa", "maa_auto_upload_notify_management", _boolean, False),
        ("arknights", "arknights_reminder_refresh_interval_minutes", _integer(5, 1440), False),
        ("arknights", "arknights_reminder_dispatch_interval_seconds", _integer(10, 600), False),
        ("arknights", "arknights_reminder_max_mentions_per_message", _integer(1, 100), False),
        ("arknights", "arknights_reminder_catchup_grace_minutes", _integer(0, 1440), False),
        ("operator_guess", "operator_guess_questions", _integer(1, 100), False),
        ("operator_guess", "operator_guess_finish_min", _integer(1, 100), False),
        ("operator_guess", "operator_guess_answer_limit", _integer(1, 50), False),
        ("operator_guess", "operator_guess_question_timeout_seconds", _integer(20, 600), False),
        ("operator_guess", "operator_guess_selection_timeout_seconds", _integer(10, 300), False),
        ("operator_guess", "operator_guess_season_key", _text(), False),
        ("operator_guess", "operator_guess_season_name", _text(), False),
    )
)
SPEC_BY_NAME = {spec.name: spec for spec in SPECS}


class RuntimeSettings:
    def __init__(self) -> None:
        self._configs: dict[str, Any] = {}
        self._defaults: dict[str, dict[str, Any]] = {}
        self._reload_callbacks: dict[str, ReloadCallback] = {}
        self._save_lock = asyncio.Lock()

    def register(
        self,
        module: str,
        config: Any,
        *,
        reload_callback: ReloadCallback | None = None,
    ) -> None:
        self._configs[module] = config
        defaults = self._defaults.setdefault(module, {})
        for spec in SPECS:
            if spec.module == module and hasattr(config, spec.key):
                defaults.setdefault(spec.key, copy.deepcopy(getattr(config, spec.key)))
        if reload_callback is not None:
            self._reload_callbacks[module] = reload_callback

    def _spec(self, name: str) -> RuntimeSettingSpec:
        spec = SPEC_BY_NAME.get(name)
        if spec is None or spec.module not in self._configs:
            raise InputError(f"不支持的配置项：{name}")
        return spec

    def parse(self, name: str, value: str) -> tuple[RuntimeSettingSpec, Any]:
        spec = self._spec(name)
        return spec, spec.parser(value)

    def _set_value(self, spec: RuntimeSettingSpec, value: Any) -> None:
        setattr(self._configs[spec.module], spec.key, copy.deepcopy(value))

    def _validate(self) -> None:
        for config in self._configs.values():
            type(config).model_validate(config.model_dump())

    async def load(self) -> None:
        async with self._save_lock:
            await self._load()

    async def _load(self) -> None:
        rows = await store.list_runtime_settings()
        applied: list[tuple[RuntimeSettingSpec, Any, Any]] = []
        try:
            for row in rows:
                name = f"{row['module']}.{row['key']}"
                spec = SPEC_BY_NAME.get(name)
                if spec is None or spec.module not in self._configs:
                    continue
                value = spec.parser(str(row["value"]))
                previous = copy.deepcopy(getattr(self._configs[spec.module], spec.key))
                self._set_value(spec, value)
                applied.append((spec, previous, value))
            self._validate()
        except Exception:
            for spec, previous, _ in reversed(applied):
                self._set_value(spec, previous)
            logger.exception("加载 QQ 运行时配置失败，已回退环境变量默认值")
            return
        if rows:
            logger.info("已加载 {} 项 QQ 运行时配置", len(applied))

    async def _reload(self, module: str) -> None:
        callback = self._reload_callbacks.get(module)
        if callback is None:
            return
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            logger.exception("重排运行时配置任务失败：module={}", module)
            raise ConfigApplyError() from error

    async def set(
        self,
        name: str,
        raw_value: str,
        *,
        actor_id: int,
    ) -> RuntimeSettingSpec:
        async with self._save_lock:
            spec, value = self.parse(name, raw_value)
            return await self._save(spec, value, actor_id=actor_id, reset=False)

    async def update_maa_upload_groups(
        self, group_ids: set[int], *, enabled: bool, actor_id: int,
    ) -> None:
        async with self._save_lock:
            spec = self._spec("maa.maa_auto_upload_group_ids")
            current = set(getattr(self._configs[spec.module], spec.key))
            updated = current | group_ids if enabled else current - group_ids
            _, value = self.parse(spec.name, ",".join(map(str, sorted(updated))) or "-")
            await self._save(spec, value, actor_id=actor_id, reset=False)

    async def reset(self, name: str, *, actor_id: int) -> RuntimeSettingSpec:
        async with self._save_lock:
            spec = self._spec(name)
            default = copy.deepcopy(self._defaults[spec.module][spec.key])
            return await self._save(spec, default, actor_id=actor_id, reset=True)

    async def _save(
        self, spec: RuntimeSettingSpec, value: Any, *, actor_id: int, reset: bool,
    ) -> RuntimeSettingSpec:
        config = self._configs[spec.module]
        proposed = config.model_dump()
        proposed[spec.key] = copy.deepcopy(value)
        try:
            type(config).model_validate(proposed)
        except Exception as error:
            raise InputError(str(error)) from error
        if reset:
            await store.delete_runtime_setting(module=spec.module, key=spec.key)
        else:
            await store.set_runtime_setting(
                module=spec.module, key=spec.key, value=_format(value), actor_id=actor_id,
            )
        if not spec.restart_required:
            self._set_value(spec, value)
            await self._reload(spec.module)
        return spec

    async def describe(self, module: str = "") -> str:
        if module and module not in self._configs:
            raise InputError("配置模块不存在。可用模块：" + "、".join(sorted(self._configs)))
        overridden = {
            f"{row['module']}.{row['key']}": str(row["value"])
            for row in await store.list_runtime_settings(module or None)
        }
        specs = [
            spec
            for spec in SPECS
            if spec.module in self._configs and (not module or spec.module == module)
        ]
        lines = [f"运行时配置{f'｜{module}' if module else ''}："]
        for spec in specs:
            value = getattr(self._configs[spec.module], spec.key)
            if spec.restart_required:
                override = overridden.get(spec.name)
                desired = (
                    spec.parser(override)
                    if override is not None
                    else self._defaults[spec.module][spec.key]
                )
                display_value = override if override is not None else _format(desired)
                source = "QQ覆盖" if override is not None else "环境默认"
                if desired != value:
                    source += "；待重启"
            else:
                display_value = _format(value)
                source = "QQ覆盖" if spec.name in overridden else "环境默认"
            lines.append(f"{spec.name} = {display_value}（{source}）")
        return "\n".join(lines)


runtime_settings = RuntimeSettings()
