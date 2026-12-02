from __future__ import annotations

from functools import wraps
from typing import Any

from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.exception import ActionFailed

from .database import plugin_config


_platform_call = Bot._call


@wraps(_platform_call)
async def _controlled_call(
    bot: Bot, action: str, data: dict[str, Any] | None = None,
) -> dict:
    # CallingAPI hooks swallow ordinary exceptions, so reject at the transport boundary.
    if not plugin_config.message_sending_enabled and (
        action.startswith("send_")
        or action in {"upload_private_file", "upload_group_file"}
    ):
        raise ActionFailed(message="所有发言已关闭，请由主人在后台或发送「开启所有发言」恢复。")
    return await _platform_call(bot, action, data)


Bot._call = _controlled_call
