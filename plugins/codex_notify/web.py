from __future__ import annotations

import sqlite3
from pathlib import Path

from aiohttp import web
from pydantic import ValidationError

import plugins.codex_notify as notification_plugin
from plugins.bot_core.database import plugin_config
from plugins.bot_core.interaction import InputError, PermissionDenied
from plugins.bot_core.web_admin import (
    ACCESS_KEY,
    SESSION_KEY,
    _json_error,
    _request_body,
    _require_access_role,
    _record_web_audit,
    _visible_group_ids,
)

from .models import NotificationPreferences


SCRIPTS_PATH = Path(__file__).resolve().parents[2] / "scripts"


async def require_user(request: web.Request) -> int:
    user_id = request[SESSION_KEY].actor_id
    if not await notification_plugin.notification_service.user_has_access(user_id):
        raise PermissionDenied("当前账号未获 Codex 通知授权，或服务尚未开启。")
    return user_id


async def get_settings(request: web.Request) -> web.Response:
    try:
        user_id = await require_user(request)
        owner = request[ACCESS_KEY].actor_role == "owner"
        service = notification_plugin.notification_service
        users = await service.database.list_users()
        current = next((user for user in users if user["user_id"] == user_id), None)
        return web.json_response({
            "user_id": user_id,
            "url": f"{plugin_config.web_admin_public_url}/integrations/codex/notify",
            "group_ids": sorted(
                _visible_group_ids(request[ACCESS_KEY], await service.user_group_ids(user_id))
                if request[ACCESS_KEY].actor_role == "super_admin"
                else await service.user_group_ids(user_id)
            ),
            "has_token": current is not None and current["has_token"],
            "preferences": (await service.database.user_preferences(user_id)).model_dump(),
            "users": users if owner else [],
            "available_group_ids": sorted(service.enabled_group_ids()) if owner else [],
        })
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except sqlite3.Error:
        return _json_error("读取通知配置失败，请稍后重试。", status=503)


async def update_preferences(request: web.Request) -> web.Response:
    try:
        user_id = await require_user(request)
        preferences = NotificationPreferences.model_validate(await _request_body(request))
        if not await notification_plugin.notification_service.database.save_preferences(user_id, preferences):
            raise InputError("请先设置投递群，再保存个人通知设置。")
        await _record_web_audit(
            request, action="web_codex_preferences", target_group_id=None,
            detail=f"user_id={user_id}",
        )
        return web.json_response({"preferences": preferences.model_dump()})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except ValidationError:
        return _json_error("个人通知设置无效，请检查后重试。", status=400)
    except sqlite3.Error:
        return _json_error("保存个人通知设置失败，请稍后重试。", status=503)


async def rotate_token(request: web.Request) -> web.Response:
    try:
        user_id = await require_user(request)
        service = notification_plugin.notification_service
        token = await service.database.rotate_token(user_id)
        if token is None:
            if request[ACCESS_KEY].actor_role == "owner":
                raise InputError("请先设置并保存自己的投递群，再生成个人 Token。")
            raise PermissionDenied("当前账号的 Codex 通知授权已撤销。")
        await _record_web_audit(
            request, action="web_codex_token", target_group_id=None,
            detail=f"user_id={user_id}",
        )
        return web.json_response({"access_token": token})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except sqlite3.Error:
        return _json_error("生成 Token 失败，请稍后重试。", status=503)


async def update_user(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        await require_user(request)
        service = notification_plugin.notification_service
        body = await _request_body(request)
        user_id = body.get("user_id")
        if type(user_id) is not int or not 0 < user_id < 2**63:
            raise InputError("请输入有效的 QQ 号。")
        if body.get("action") == "revoke":
            await service.database.delete_user(user_id)
        elif body.get("action") == "save":
            group_ids = body.get("group_ids")
            if not isinstance(group_ids, list) or not group_ids or any(
                type(group_id) is not int or group_id <= 0 for group_id in group_ids
            ):
                raise InputError("请至少选择一个投递群。")
            if len(set(group_ids)) != len(group_ids):
                raise InputError("投递群不得重复。")
            if not set(group_ids) <= service.enabled_group_ids():
                raise InputError("只能选择已开启 Codex 通知的群。")
            await service.database.save_user(user_id, set(group_ids))
        else:
            raise InputError("未知的授权操作。")
        await _record_web_audit(
            request, action="web_codex_user_access", target_group_id=None,
            detail=f"action={body['action']};user_id={user_id}",
        )
        return web.json_response({"ok": True})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except sqlite3.Error:
        return _json_error("保存通知授权失败，请稍后重试。", status=503)


async def download_script(request: web.Request) -> web.StreamResponse:
    try:
        await require_user(request)
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    filename = request.match_info["filename"]
    if filename not in {"codex_notify.py", "pi_notify.ts"}:
        raise web.HTTPNotFound()
    return web.FileResponse(
        SCRIPTS_PATH / filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


routes = [
    web.get("/api/codex-notify", get_settings),
    web.post("/api/codex-notify", update_preferences),
    web.post("/api/codex-notify/token", rotate_token),
    web.post("/api/codex-notify/users", update_user),
    web.get("/api/codex-notify/files/{filename}", download_script),
]
