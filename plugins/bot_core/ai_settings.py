from __future__ import annotations

import asyncio
import json
from typing import Any, Literal, cast

from nonebot import logger
from pydantic import SecretStr

from plugins.bot_core.config import Config, normalize_llm_base_url
from plugins.bot_core.database import store
from plugins.bot_core.interaction import InputError


SETTINGS_KEY = "llm_connection"
_save_lock = asyncio.Lock()


def describe_ai_settings(config: Config) -> dict[str, Any]:
    return {
        "protocol": config.llm_protocol,
        "base_url": config.llm_base_url,
        "model": config.llm_model,
        "has_key": bool(config.llm_api_key and config.llm_api_key.get_secret_value()),
    }


def _validate(payload: dict[str, Any], config: Config) -> dict[str, str]:
    def field(name: str, maximum: int) -> str:
        value = payload.get(name)
        if (
            not isinstance(value, str)
            or len(value) > maximum
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise InputError("AI 配置格式无效，请检查协议、地址、模型名和密钥。")
        return value.strip()

    protocol = field("protocol", 20)
    if protocol not in {"chat", "responses", "messages"}:
        raise InputError("AI 协议只支持 Chat Completions、Responses 和 Messages。")
    try:
        base_url = normalize_llm_base_url(field("base_url", 500))
    except ValueError as error:
        raise InputError(str(error)) from error
    clear_key = payload.get("clear_key", False)
    if not isinstance(clear_key, bool):
        raise InputError("清除密钥选项必须是布尔值。")
    api_key = field("api_key", 2000)
    if any(char.isspace() for char in api_key):
        raise InputError("AI 密钥不能包含空白字符。")
    if clear_key:
        api_key = ""
    elif not api_key and config.llm_api_key:
        api_key = config.llm_api_key.get_secret_value()
    return {
        "protocol": protocol,
        "base_url": base_url,
        "model": field("model", 150),
        "api_key": api_key,
    }


def _apply(config: Config, values: dict[str, str]) -> None:
    config.llm_protocol = cast(Literal["chat", "responses", "messages"], values["protocol"])
    config.llm_base_url = values["base_url"]
    config.llm_model = values["model"]
    config.llm_api_key = SecretStr(values["api_key"]) if values["api_key"] else None


async def save_ai_settings(
    config: Config, payload: dict[str, Any], *, actor_id: int
) -> None:
    async with _save_lock:
        values = _validate(payload, config)
        await store.set_runtime_setting(
            module="manager",
            key=SETTINGS_KEY,
            value=json.dumps(values, ensure_ascii=False),
            actor_id=actor_id,
        )
        _apply(config, values)


async def load_ai_settings(config: Config) -> None:
    for row in await store.list_runtime_settings("manager"):
        if row["key"] != SETTINGS_KEY:
            continue
        try:
            payload = json.loads(row["value"])
            if not isinstance(payload, dict):
                raise ValueError("invalid settings")
            # An explicitly cleared key must also override an environment key.
            payload["clear_key"] = payload.get("api_key") == ""
            values = _validate(payload, config)
        except (ValueError, InputError):
            logger.error("加载 AI 连接配置失败，保留环境变量默认值。")
            return
        _apply(config, values)
        return
