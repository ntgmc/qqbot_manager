from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiohttp import web
from nonebot import get_bots, get_driver, get_loaded_plugins, logger

from plugins.versions import PLUGIN_VERSIONS

from .database import plugin_config, store
from .interaction import (
    COMMAND_SPECS,
    ROLE_RANK,
    CommandContext,
    InputError,
    ManagementError,
    ParsedCommand,
    PermissionDenied,
    new_operation_id,
    parse_flat_command,
    role_allows,
)
from .management import confirmations, execute_command, execute_confirmation
from .permissions import permissions
from .plugin_settings import PLUGIN_LABELS, plugin_settings
from .qa import (
    answer_image_filenames,
    answer_blocks,
    answer_text_from_blocks,
    cleanup_image_filenames,
    image_filenames,
    normalize_qa_text,
    qa_image_path,
    qa_cache,
    save_qa_image,
    validate_qa_payload,
)
from .runtime_config import runtime_settings
from .public_docs import docs_page, docs_raw
from .site_footer import FOOTER_MARKER, render_filing_links


COOKIE_NAME = "qqbot_admin_session"
BOT_API_TIMEOUT_SECONDS = 10
TOKEN_CSS_PATH = Path(__file__).resolve().parents[2] / "tokens.css"
PUBLIC_SECURITY_FILING_ICON_PATH = (
    Path(__file__).resolve().parents[2] / "gongan.png"
)


@dataclass(frozen=True, slots=True)
class AdminSession:
    bot_id: int
    actor_id: int
    expires_at: float
    management_entry: bool = False


SESSION_KEY = web.RequestKey("admin_session", AdminSession)
SESSION_ID_KEY = web.RequestKey("admin_session_id", str)


@dataclass(frozen=True, slots=True)
class SessionAccess:
    bot: Any | None
    actor_role: str
    group_roles: dict[int, str]


ACCESS_KEY = web.RequestKey("admin_access", SessionAccess)
VIEW_ACCESS_KEY = web.RequestKey("admin_view_access", SessionAccess)
PREVIEW_ROLE_KEY = web.RequestKey("permission_preview_role", str)
PREVIEW_GROUP_ID_KEY = web.RequestKey("permission_preview_group_id", int)
PERMISSION_PREVIEW_ROLES = frozenset({"admin", "group_owner", "super_admin"})


class WebCommandEvent:
    def __init__(self, text: str, actor_id: int) -> None:
        self._text = text
        self._actor_id = actor_id
        self.data = SimpleNamespace(peer_id=actor_id, message_seq=0)
        self.original_message: tuple[Any, ...] = ()
        self.reply = None
        self.time = int(time.time())
        self.to_me = True

    def get_plaintext(self) -> str:
        return self._text

    def get_user_id(self) -> str:
        return str(self._actor_id)


class AccessTokens:
    def __init__(self, *, link_ttl: int, session_ttl: int) -> None:
        self.link_ttl = link_ttl
        self.session_ttl = session_ttl
        self._links: dict[str, tuple[float, int, int, bool]] = {}
        self._sessions: dict[str, AdminSession] = {}

    def _prune(self, now: float) -> None:
        self._links = {
            token: value for token, value in self._links.items() if value[0] > now
        }
        self._sessions = {
            token: value
            for token, value in self._sessions.items()
            if value.expires_at > now
        }

    def issue(
        self,
        bot_id: int,
        actor_id: int,
        *,
        management_entry: bool = False,
        now: float | None = None,
    ) -> str:
        current = time.monotonic() if now is None else now
        self._prune(current)
        self._links = {
            token: value
            for token, value in self._links.items()
            if value[2] != actor_id
        }
        token = secrets.token_urlsafe(32)
        self._links[token] = (
            current + self.link_ttl,
            bot_id,
            actor_id,
            management_entry,
        )
        return token

    def exchange(
        self,
        token: str,
        *,
        now: float | None = None,
    ) -> tuple[str, AdminSession] | None:
        current = time.monotonic() if now is None else now
        self._prune(current)
        link = self._links.pop(token, None)
        if link is None or link[0] <= current:
            return None
        session_id = secrets.token_urlsafe(32)
        session = AdminSession(
            bot_id=link[1],
            actor_id=link[2],
            expires_at=current + self.session_ttl,
            management_entry=link[3],
        )
        self._sessions[session_id] = session
        return session_id, session

    def get(
        self,
        session_id: str,
        *,
        now: float | None = None,
    ) -> AdminSession | None:
        current = time.monotonic() if now is None else now
        self._prune(current)
        return self._sessions.get(session_id)

    def revoke(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)


access_tokens = AccessTokens(
    link_ttl=int(plugin_config.web_admin_link_ttl_seconds),
    session_ttl=int(plugin_config.web_admin_session_ttl_seconds),
)
driver = get_driver()
runner: web.AppRunner | None = None


def issue_access_url(
    bot_id: int,
    actor_id: int,
    *,
    management_entry: bool = False,
) -> str:
    public_url = plugin_config.web_admin_public_url
    if not public_url:
        raise RuntimeError("Web 管理后台未配置。先设置 WEB_ADMIN_PUBLIC_URL。")
    token = access_tokens.issue(
        bot_id,
        actor_id,
        management_entry=management_entry,
    )
    page_nonce = secrets.token_urlsafe(8)
    return f"{public_url}/?login={page_nonce}#token={token}"


def _json_error(message: str, *, status: int) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _origin_allowed(request: web.Request) -> bool:
    return request.headers.get("Origin", "").rstrip("/") == (
        plugin_config.web_admin_public_url
    )


@web.middleware
async def security_headers(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    response = await handler(request)
    response.headers.update(
        {
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": (
                "default-src 'none'; connect-src 'self'; img-src 'self' data:; "
                "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
    )
    if plugin_config.web_admin_public_url.startswith("https://"):
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    return response


@web.middleware
async def authenticate(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    if not request.path.startswith("/api/") or request.path == "/api/session":
        return await handler(request)
    session_id = request.cookies.get(COOKIE_NAME, "")
    session = access_tokens.get(session_id)
    if session is None:
        response = _json_error("访问会话已失效。重新向 Bot 获取链接。", status=401)
        response.del_cookie(COOKIE_NAME, path="/")
        return response
    if request.method != "GET" and not _origin_allowed(request):
        return _json_error("请求来源无效。", status=403)
    request[SESSION_KEY] = session
    request[SESSION_ID_KEY] = session_id
    try:
        access = await _session_access(session)
        preview_role = request.query.get("preview_role", "").strip()
        if preview_role:
            view_access, preview_group_id = _permission_preview_access(
                access,
                preview_role,
                request.query.get("preview_group_id", "").strip(),
            )
        else:
            view_access, preview_group_id = access, None
        if preview_role and request.method != "GET":
            return _json_error("权限预览为只读模式，不能执行操作。", status=403)
        request[ACCESS_KEY] = access
        request[VIEW_ACCESS_KEY] = view_access
        request[PREVIEW_ROLE_KEY] = preview_role
        request[PREVIEW_GROUP_ID_KEY] = preview_group_id or 0
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception(
            "Web 管理后台实时权限检查失败：actor_id={}",
            session.actor_id,
        )
        return _json_error("暂时无法确认当前管理权限。", status=503)
    return await handler(request)


async def index(_: web.Request) -> web.Response:
    return web.Response(
        text=ADMIN_PAGE_HTML.replace(FOOTER_MARKER, render_filing_links(plugin_config)),
        content_type="text/html",
    )


async def admin_tokens(_: web.Request) -> web.FileResponse:
    return web.FileResponse(TOKEN_CSS_PATH)


async def public_security_filing_icon(_: web.Request) -> web.FileResponse:
    return web.FileResponse(PUBLIC_SECURITY_FILING_ICON_PATH)


async def create_session(request: web.Request) -> web.Response:
    if not _origin_allowed(request):
        return _json_error("请求来源无效。", status=403)
    try:
        body = await request.json()
    except Exception:
        return _json_error("请求格式无效。", status=400)
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not 20 <= len(token) <= 200:
        return _json_error("访问链接无效或已过期。", status=401)
    result = access_tokens.exchange(token)
    if result is None:
        return _json_error("访问链接无效或已过期。", status=401)
    session_id, _ = result
    response = web.json_response({"ok": True})
    response.set_cookie(
        COOKIE_NAME,
        session_id,
        max_age=int(plugin_config.web_admin_session_ttl_seconds),
        httponly=True,
        secure=plugin_config.web_admin_public_url.startswith("https://"),
        samesite="Strict",
        path="/",
    )
    return response


def _bot_for_session(session: AdminSession) -> Any | None:
    return get_bots().get(str(session.bot_id))


async def _session_access(session: AdminSession) -> SessionAccess:
    bot = _bot_for_session(session)
    actor_id = session.actor_id
    if actor_id == int(plugin_config.owner_user_id):
        return SessionAccess(bot=bot, actor_role="owner", group_roles={})
    if actor_id in await permissions.effective_super_admin_ids():
        return SessionAccess(bot=bot, actor_role="super_admin", group_roles={})
    if bot is None:
        raise PermissionDenied("Bot 当前离线，无法确认你的实时群权限。")

    management_role: str | None = None
    if session.management_entry:
        try:
            management_role = await permissions.role_for_group(
                bot,
                actor_id,
                int(plugin_config.management_group_id),
                no_cache=True,
            )
        except PermissionDenied:
            management_role = None

    group_roles: dict[int, str] = {}
    for group_id in sorted(plugin_settings.allowed_group_ids()):
        try:
            role = await permissions.role_for_group(
                bot,
                actor_id,
                group_id,
                missing_as_member=True,
                no_cache=True,
            )
            if session.management_entry and management_role is not None:
                role = await permissions.role_for_management_entry(
                    bot,
                    actor_id,
                    target_group_id=group_id,
                    known_role=management_role if role == "member" else role,
                )
        except PermissionDenied:
            continue
        if role_allows(role, "admin"):
            group_roles[group_id] = role
    if not group_roles:
        raise PermissionDenied("当前账号已无可用的管理后台权限。")
    actor_role = max(group_roles.values(), key=lambda role: ROLE_RANK[role])
    return SessionAccess(
        bot=bot,
        actor_role=actor_role,
        group_roles=group_roles,
    )


def _permission_preview_access(
    access: SessionAccess,
    preview_role: str,
    group_id_value: str,
) -> tuple[SessionAccess, int | None]:
    if not role_allows(access.actor_role, "owner"):
        raise PermissionDenied("只有 Bot 所有者可以使用权限预览。")
    if preview_role not in PERMISSION_PREVIEW_ROLES:
        raise InputError("预览权限无效。")
    preview_group_id: int | None = None
    if preview_role != "super_admin":
        if not group_id_value.isdecimal():
            raise InputError("普通管理和群主预览必须选择目标群。")
        preview_group_id = int(group_id_value)
        if preview_group_id not in plugin_settings.allowed_group_ids():
            raise InputError("只能预览已启用的受管群。")
    return (
        SessionAccess(
            bot=access.bot,
            actor_role=preview_role,
            group_roles=(
                {}
                if preview_group_id is None
                else {preview_group_id: preview_role}
            ),
        ),
        preview_group_id,
    )


def _access_role(access: SessionAccess, group_id: int | None) -> str:
    if role_allows(access.actor_role, "super_admin"):
        return access.actor_role
    if group_id is None:
        return access.actor_role
    return access.group_roles.get(group_id, "member")


def _require_access_role(
    access: SessionAccess,
    minimum_role: str,
    *,
    group_id: int | None = None,
) -> str:
    role = _access_role(access, group_id)
    if not role_allows(role, minimum_role):
        labels = {
            "admin": "管理",
            "group_owner": "群主",
            "super_admin": "超管",
            "owner": "所有者",
        }
        raise PermissionDenied(f"此操作需要{labels[minimum_role]}权限。")
    return role


def _field(value: Any, name: str, default: Any = None) -> Any:
    return (
        value.get(name, default)
        if isinstance(value, dict)
        else getattr(value, name, default)
    )


async def _joined_groups(bot: Any | None) -> list[dict[str, Any]]:
    if bot is None:
        return []
    try:
        groups = await asyncio.wait_for(
            bot.get_group_list(no_cache=False),
            timeout=BOT_API_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("Web 管理后台读取群列表超时，使用空列表继续加载")
        return []
    except Exception:
        logger.exception("Web 管理后台读取群列表失败，使用空列表继续加载")
        return []
    return [
        {
            "id": int(_field(group, "group_id")),
            "name": str(_field(group, "group_name", "")),
            "member_count": int(_field(group, "member_count", 0) or 0),
            "max_member_count": int(_field(group, "max_member_count", 0) or 0),
        }
        for group in groups
    ]


async def _state(
    session: AdminSession,
    access: SessionAccess | None = None,
) -> dict[str, Any]:
    access = access or await _session_access(session)
    bot = access.bot
    owner_access = role_allows(access.actor_role, "owner")
    super_admin_access = role_allows(access.actor_role, "super_admin")
    joined = await _joined_groups(bot)
    joined_by_id = {group["id"]: group for group in joined}
    aliases = {
        int(row["group_id"]): str(row["alias"])
        for row in await store.list_group_aliases()
    }
    configured = {
        int(row["group_id"]): bool(row["enabled"])
        for row in await store.list_group_chat_settings()
    }
    management_group_id = int(plugin_config.management_group_id)
    group_ids = sorted(set(joined_by_id) | set(configured) | {management_group_id})
    if not role_allows(access.actor_role, "super_admin"):
        group_ids = [
            group_id for group_id in group_ids if group_id in access.group_roles
        ]
    groups: list[dict[str, Any]] = []
    for group_id in group_ids:
        current = joined_by_id.get(group_id, {})
        groups.append(
            {
                "id": group_id,
                "name": current.get("name", ""),
                "alias": aliases.get(group_id, ""),
                "member_count": current.get("member_count", 0),
                "max_member_count": current.get("max_member_count", 0),
                "joined": group_id in joined_by_id,
                "managed": configured.get(group_id, False),
                "management_group": group_id == management_group_id,
                "actor_role": _access_role(access, group_id),
                "plugins": (
                    {
                        plugin: plugin_settings.is_enabled(plugin, group_id)
                        for plugin in PLUGIN_LABELS
                    }
                    if owner_access
                    else {}
                ),
            }
        )
    plugins = []
    if super_admin_access:
        loaded_plugins = {
            plugin.name.rsplit(".", 1)[-1]: plugin
            for plugin in get_loaded_plugins()
        }
        for plugin, label in PLUGIN_LABELS.items():
            loaded = loaded_plugins.get(plugin)
            metadata = None if loaded is None else loaded.metadata
            enabled_group_ids = sorted(plugin_settings.group_ids(plugin))
            plugins.append(
                {
                    "name": plugin,
                    "label": label,
                    "version": PLUGIN_VERSIONS.get(plugin, "unknown"),
                    "loaded": loaded is not None,
                    "description": (
                        "" if metadata is None else metadata.description
                    ),
                    "enabled_group_ids": enabled_group_ids,
                    "enabled_group_count": len(enabled_group_ids),
                }
            )
    management_groups = (
        await store.list_management_groups()
        if role_allows(access.actor_role, "super_admin")
        else []
    )
    return {
        "bot_online": bot is not None,
        "bot_id": session.bot_id,
        "actor_id": session.actor_id,
        "actor_role": access.actor_role,
        "capabilities": {
            "configure_groups": owner_access,
            "configure_plugins": owner_access,
            "runtime_config": owner_access,
            "management_qa": super_admin_access,
            "qa_permission": super_admin_access or bool(access.group_roles),
            "plugin_overview": super_admin_access,
            "permission_preview": session.actor_id == int(
                plugin_config.owner_user_id
            ),
        },
        "groups": groups,
        "plugins": plugins,
        "management_groups": [
            {
                "id": int(group["id"]),
                "name": str(group["name"]),
                "primary": bool(group["is_primary"]),
                "assigned_count": int(group["assigned_count"]),
            }
            for group in management_groups
        ],
        "runtime_config": (
            await runtime_settings.describe()
            if owner_access
            else ""
        ),
    }


async def get_state(request: web.Request) -> web.Response:
    try:
        state = await _state(request[SESSION_KEY], request[VIEW_ACCESS_KEY])
        state["permission_preview_role"] = request[PREVIEW_ROLE_KEY] or None
        state["permission_preview_group_id"] = (
            request[PREVIEW_GROUP_ID_KEY] or None
        )
        return web.json_response(state)
    except Exception:
        logger.exception("读取 Web 管理后台状态失败")
        return _json_error("读取 Bot 状态失败。", status=503)


async def _request_body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception as error:
        raise InputError("请求格式无效。") from error
    if not isinstance(body, dict):
        raise InputError("请求格式无效。")
    return body


def _group_id(body: dict[str, Any]) -> int:
    value = body.get("group_id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InputError("群号无效。")
    return value


def _enabled(body: dict[str, Any]) -> bool:
    value = body.get("enabled")
    if not isinstance(value, bool):
        raise InputError("开关值无效。")
    return value


async def _record_web_audit(
    request: web.Request,
    *,
    action: str,
    target_group_id: int | None,
    detail: str,
) -> None:
    try:
        session = request[SESSION_KEY]
        access = request[ACCESS_KEY]
        await store.record_audit(
            actor_id=session.actor_id,
            actor_role=_access_role(access, target_group_id),
            action=action,
            target_group_id=target_group_id,
            outcome="success",
            detail=detail,
        )
    except Exception:
        logger.exception("记录 Web 管理操作审计失败：action={}", action)


async def set_group(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        body = await _request_body(request)
        group_id = _group_id(body)
        enabled = _enabled(body)
        if enabled:
            bot = _bot_for_session(request[SESSION_KEY])
            if group_id not in {group["id"] for group in await _joined_groups(bot)}:
                raise InputError("只能启用 Bot 当前已加入的群。")
        await plugin_settings.set_group_enabled(
            group_id=group_id,
            enabled=enabled,
            actor_id=request[SESSION_KEY].actor_id,
        )
        await _record_web_audit(
            request,
            action="web_group_config",
            target_group_id=group_id,
            detail=f"enabled={enabled}",
        )
        return web.json_response({"ok": True})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台修改群聊状态失败")
        return _json_error("修改群聊状态失败。", status=500)


async def set_plugin(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        body = await _request_body(request)
        group_id = _group_id(body)
        enabled = _enabled(body)
        plugin = body.get("plugin")
        if not isinstance(plugin, str) or plugin not in PLUGIN_LABELS:
            raise InputError("插件不存在。")
        await plugin_settings.set_enabled(
            plugin=plugin,
            group_id=group_id,
            enabled=enabled,
            actor_id=request[SESSION_KEY].actor_id,
        )
        await _record_web_audit(
            request,
            action="web_plugin_config",
            target_group_id=group_id,
            detail=f"plugin={plugin};enabled={enabled}",
        )
        return web.json_response({"ok": True})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台修改插件状态失败")
        return _json_error("修改插件状态失败。", status=500)


async def set_runtime_config(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        body = await _request_body(request)
        name = body.get("name")
        action = body.get("action")
        if not isinstance(name, str) or not name.strip():
            raise InputError("配置项名称不能为空。")
        if action == "reset":
            spec = await runtime_settings.reset(
                name.strip(),
                actor_id=request[SESSION_KEY].actor_id,
            )
        elif action == "set":
            value = body.get("value")
            if not isinstance(value, str):
                raise InputError("配置值无效。")
            spec = await runtime_settings.set(
                name.strip(),
                value,
                actor_id=request[SESSION_KEY].actor_id,
            )
        else:
            raise InputError("配置操作无效。")
        await _record_web_audit(
            request,
            action=f"web_runtime_config_{action}",
            target_group_id=None,
            detail=f"name={spec.name};restart_required={spec.restart_required}",
        )
        return web.json_response(
            {"ok": True, "restart_required": spec.restart_required}
        )
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台修改运行时配置失败")
        return _json_error("修改运行时配置失败。", status=500)


def _positive_int(value: Any, message: str) -> int:
    if isinstance(value, bool):
        raise InputError(message)
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if not isinstance(value, int) or value <= 0:
        raise InputError(message)
    return value


async def _qa_scope(
    request: web.Request,
    values: Any,
    *,
    access: SessionAccess | None = None,
) -> tuple[str, int, str]:
    access = access or request[ACCESS_KEY]
    scope_type = values.get("scope_type")
    scope_id = _positive_int(values.get("scope_id"), "问答作用域无效。")
    if scope_type == "group":
        if scope_id not in plugin_settings.allowed_group_ids():
            raise InputError("只能管理已启用群聊的问答。")
        actor_role = _require_access_role(
            access,
            "admin",
            group_id=scope_id,
        )
    elif scope_type == "management_group":
        if await store.get_management_group(scope_id) is None:
            raise InputError("问答分组不存在。")
        actor_role = _require_access_role(access, "super_admin")
    else:
        raise InputError("问答作用域无效。")
    return scope_type, scope_id, actor_role


def _qa_entry(row: dict[str, Any]) -> dict[str, Any]:
    try:
        filenames = image_filenames(str(row["answer_images_json"]))
    except ValueError:
        filenames = []
    try:
        content = answer_blocks(
            row.get("answer_content_json"),
            fallback_text=str(row["answer_text"]),
            fallback_images=filenames,
        )
    except ValueError:
        content = answer_blocks(
            None,
            fallback_text=str(row["answer_text"]),
            fallback_images=filenames,
        )
    return {
        "id": int(row["id"]),
        "match_mode": str(row["match_mode"]),
        "question": str(row["question"]),
        "answer_text": str(row["answer_text"]),
        "answer_content": content,
        "image_count": len(filenames),
        "updated_at": int(row["updated_at"]),
    }


async def get_qa(request: web.Request) -> web.Response:
    try:
        access = request[VIEW_ACCESS_KEY]
        scope_type, scope_id, _ = await _qa_scope(
            request,
            request.query,
            access=access,
        )
        entries = await store.list_qa_entries(
            scope_type=scope_type,
            scope_id=scope_id,
        )
        setting = (
            await store.get_qa_group_setting(scope_id)
            if scope_type == "group"
            else None
        )
        return web.json_response(
            {
                "entries": [_qa_entry(row) for row in entries],
                "setting": setting,
                "limits": {
                    "max_images": int(plugin_config.qa_max_images),
                    "max_image_bytes": int(plugin_config.qa_image_max_bytes),
                },
            }
        )
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台读取问答失败")
        return _json_error("读取问答失败。", status=500)


async def get_qa_image(request: web.Request) -> web.StreamResponse:
    try:
        entry_id = _positive_int(
            request.match_info.get("entry_id"),
            "问答 ID 无效。",
        )
        row = await store.get_qa_entry(entry_id)
        if row is None:
            return _json_error("问答图片不存在。", status=404)
        await _qa_scope(request, row, access=request[VIEW_ACCESS_KEY])
        filename = request.match_info.get("filename", "")
        if filename not in image_filenames(str(row["answer_images_json"])):
            return _json_error("问答图片不存在。", status=404)
        path = qa_image_path(filename)
        if not path.is_file():
            return _json_error("问答图片不存在。", status=404)
        return web.FileResponse(path)
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台读取问答图片失败")
        return _json_error("读取问答图片失败。", status=500)


async def _multipart_text(part: Any) -> str:
    data = bytearray()
    while chunk := await part.read_chunk(64 * 1024):
        data.extend(chunk)
        if len(data) > 64 * 1024:
            raise InputError("问答内容无效。")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InputError("问答内容无效。") from error


async def _qa_request_data(
    request: web.Request,
) -> tuple[dict[str, Any], dict[int, str], list[str]]:
    if not request.content_type.startswith("multipart/"):
        return await _request_body(request), {}, []

    body: dict[str, Any] = {}
    uploads: dict[int, str] = {}
    stored: list[str] = []
    try:
        reader = await request.multipart()
        while part := await reader.next():
            name = part.name or ""
            if name.startswith("image_"):
                index_text = name.removeprefix("image_")
                if (
                    not index_text.isdecimal()
                    or len(index_text) != 1
                    or int(index_text) >= int(plugin_config.qa_max_images)
                    or not part.filename
                    or len(uploads) >= int(plugin_config.qa_max_images)
                ):
                    raise InputError("问答图片无效或数量超过限制。")
                index = int(index_text)
                if index in uploads:
                    raise InputError("问答图片序号重复。")

                async def chunks() -> Any:
                    while chunk := await part.read_chunk(64 * 1024):
                        yield chunk

                filename = await save_qa_image(
                    chunks(),
                    content_type=part.headers.get("Content-Type", ""),
                    source_name=part.filename,
                )
                uploads[index] = filename
                stored.append(filename)
                continue
            if name not in {
                "scope_type",
                "scope_id",
                "match_mode",
                "question",
                "answer_content",
            } or name in body:
                raise InputError("问答内容无效。")
            body[name] = await _multipart_text(part)
        return body, uploads, stored
    except Exception:
        cleanup_image_filenames(stored)
        raise


def _qa_payload(
    body: dict[str, Any],
    *,
    image_count: int,
) -> tuple[str, str, str]:
    match_mode = body.get("match_mode")
    question = body.get("question")
    answer_text = body.get("answer_text")
    if not all(isinstance(value, str) for value in (match_mode, question, answer_text)):
        raise InputError("问答内容无效。")
    return validate_qa_payload(
        match_mode=match_mode,
        question=question,
        answer_text=answer_text,
        image_count=image_count,
    )


def _updated_answer_content(
    row: dict[str, Any],
    answer_text: str,
    filenames: list[str],
) -> str:
    blocks = answer_blocks(
        row.get("answer_content_json"),
        fallback_text=str(row["answer_text"]),
        fallback_images=filenames,
    )
    updated: list[dict[str, str]] = []
    inserted = False
    for block in blocks:
        if block["type"] == "text":
            if not inserted and answer_text:
                updated.append({"type": "text", "text": answer_text})
                inserted = True
            continue
        updated.append(block)
    if answer_text and not inserted:
        updated.insert(0, {"type": "text", "text": answer_text})
    return json.dumps(updated, ensure_ascii=False)


def _qa_content_payload(
    body: dict[str, Any],
    *,
    current: dict[str, Any] | None,
    uploads: dict[int, str],
) -> tuple[str, str, str, list[str], str]:
    current_filenames = (
        image_filenames(str(current["answer_images_json"]))
        if current is not None
        else []
    )
    raw_content = body.get("answer_content")
    if raw_content is None:
        if uploads:
            raise InputError("问答图文内容无效。")
        match_mode, question, answer_text = _qa_payload(
            body,
            image_count=len(current_filenames),
        )
        content_json = (
            _updated_answer_content(current, answer_text, current_filenames)
            if current is not None
            else json.dumps(
                [{"type": "text", "text": answer_text}],
                ensure_ascii=False,
            )
        )
        return (
            match_mode,
            question,
            answer_text,
            current_filenames,
            content_json,
        )
    try:
        parsed = (
            json.loads(raw_content)
            if isinstance(raw_content, str)
            else raw_content
        )
    except json.JSONDecodeError as error:
        raise InputError("问答图文内容无效。") from error
    if not isinstance(parsed, list):
        raise InputError("问答图文内容无效。")

    allowed_existing = set(current_filenames)
    used_existing: set[str] = set()
    used_uploads: set[int] = set()
    blocks: list[dict[str, str]] = []
    for block in parsed:
        if not isinstance(block, dict):
            raise InputError("问答图文内容无效。")
        if block.get("type") == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise InputError("问答图文内容无效。")
            text = text.strip()
            if text:
                blocks.append({"type": "text", "text": text})
            continue
        if block.get("type") != "image":
            raise InputError("问答图文内容无效。")
        filename = block.get("filename")
        upload_index = block.get("upload_index")
        if isinstance(filename, str):
            if filename not in allowed_existing or filename in used_existing:
                raise InputError("问答图片无效。")
            used_existing.add(filename)
        elif (
            isinstance(upload_index, int)
            and not isinstance(upload_index, bool)
            and upload_index in uploads
            and upload_index not in used_uploads
        ):
            filename = uploads[upload_index]
            used_uploads.add(upload_index)
        else:
            raise InputError("问答图片无效。")
        blocks.append({"type": "image", "filename": filename})
    if used_uploads != set(uploads):
        raise InputError("存在未使用的问答图片。")

    match_mode = body.get("match_mode")
    question = body.get("question")
    if not isinstance(match_mode, str) or not isinstance(question, str):
        raise InputError("问答内容无效。")
    answer_text = answer_text_from_blocks(blocks)
    filenames = answer_image_filenames(blocks)
    match_mode, question, answer_text = validate_qa_payload(
        match_mode=match_mode,
        question=question,
        answer_text=answer_text,
        image_count=len(filenames),
    )
    return (
        match_mode,
        question,
        answer_text,
        filenames,
        json.dumps(blocks, ensure_ascii=False),
    )


async def create_qa(request: web.Request) -> web.Response:
    stored: list[str] = []
    try:
        body, uploads, stored = await _qa_request_data(request)
        scope_type, scope_id, _ = await _qa_scope(request, body)
        (
            match_mode,
            question,
            answer_text,
            filenames,
            content_json,
        ) = _qa_content_payload(body, current=None, uploads=uploads)
        entry_id = await store.add_qa_entry(
            scope_type=scope_type,
            scope_id=scope_id,
            match_mode=match_mode,
            question=question,
            normalized_question=normalize_qa_text(question),
            answer_text=answer_text,
            answer_images_json=json.dumps(filenames),
            answer_content_json=content_json,
            actor_id=request[SESSION_KEY].actor_id,
        )
        stored = []
        qa_cache.clear()
        await _record_web_audit(
            request,
            action="web_qa_create",
            target_group_id=scope_id if scope_type == "group" else None,
            detail=f"scope={scope_type}:{scope_id};entry_id={entry_id}",
        )
        return web.json_response({"ok": True, "id": entry_id})
    except PermissionDenied as error:
        cleanup_image_filenames(stored)
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        cleanup_image_filenames(stored)
        return _json_error(str(error), status=400)
    except Exception:
        cleanup_image_filenames(stored)
        logger.exception("Web 管理后台新增问答失败")
        return _json_error("新增问答失败。", status=500)


async def update_qa(request: web.Request) -> web.Response:
    stored: list[str] = []
    try:
        body, uploads, stored = await _qa_request_data(request)
        scope_type, scope_id, _ = await _qa_scope(request, body)
        entry_id = _positive_int(request.match_info.get("entry_id"), "问答 ID 无效。")
        current = await store.get_qa_entry(entry_id)
        if (
            current is None
            or str(current["scope_type"]) != scope_type
            or int(current["scope_id"]) != scope_id
        ):
            raise InputError("问答规则不存在，或不属于当前作用域。")
        previous_filenames = image_filenames(str(current["answer_images_json"]))
        (
            match_mode,
            question,
            answer_text,
            filenames,
            content_json,
        ) = _qa_content_payload(body, current=current, uploads=uploads)
        replaced = await store.update_qa_entry(
            entry_id=entry_id,
            scope_type=scope_type,
            scope_id=scope_id,
            match_mode=match_mode,
            question=question,
            normalized_question=normalize_qa_text(question),
            answer_text=answer_text,
            answer_images_json=json.dumps(filenames),
            answer_content_json=content_json,
            actor_id=request[SESSION_KEY].actor_id,
        )
        if replaced is None:
            raise InputError("问答规则不存在，或不属于当前作用域。")
        stored = []
        cleanup_image_filenames(
            filename for filename in previous_filenames if filename not in filenames
        )
        qa_cache.clear()
        await _record_web_audit(
            request,
            action="web_qa_update",
            target_group_id=scope_id if scope_type == "group" else None,
            detail=f"scope={scope_type}:{scope_id};entry_id={entry_id}",
        )
        return web.json_response({"ok": True})
    except PermissionDenied as error:
        cleanup_image_filenames(stored)
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        cleanup_image_filenames(stored)
        return _json_error(str(error), status=400)
    except Exception:
        cleanup_image_filenames(stored)
        logger.exception("Web 管理后台修改问答失败")
        return _json_error("修改问答失败。", status=500)


async def delete_qa(request: web.Request) -> web.Response:
    try:
        body = await _request_body(request)
        scope_type, scope_id, _ = await _qa_scope(request, body)
        entry_id = _positive_int(request.match_info.get("entry_id"), "问答 ID 无效。")
        deleted = await store.delete_qa_entry(
            entry_id=entry_id,
            scope_type=scope_type,
            scope_id=scope_id,
        )
        if deleted is None:
            raise InputError("问答规则不存在，或不属于当前作用域。")
        try:
            cleanup_image_filenames(
                image_filenames(str(deleted["answer_images_json"]))
            )
        except ValueError:
            logger.warning("被删除问答的图片记录无效：id={}", entry_id)
        qa_cache.clear()
        await _record_web_audit(
            request,
            action="web_qa_delete",
            target_group_id=scope_id if scope_type == "group" else None,
            detail=f"scope={scope_type}:{scope_id};entry_id={entry_id}",
        )
        return web.json_response({"ok": True})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台删除问答失败")
        return _json_error("删除问答失败。", status=500)


async def set_qa_permission(request: web.Request) -> web.Response:
    try:
        body = await _request_body(request)
        scope_type, group_id, _ = await _qa_scope(request, body)
        if scope_type != "group":
            raise InputError("只有群问答支持触发权限设置。")
        _require_access_role(request[ACCESS_KEY], "admin", group_id=group_id)
        access_mode = body.get("access_mode")
        restricted_message = body.get("restricted_message")
        if access_mode not in {"all", "manager", "disabled"}:
            raise InputError("问答权限只接受全员、仅管理或关闭。")
        if not isinstance(restricted_message, str):
            raise InputError("问答拦截提示无效。")
        restricted_message = restricted_message.strip()
        if access_mode != "manager":
            restricted_message = ""
        if len(restricted_message) > int(plugin_config.qa_max_restricted_message_length):
            raise InputError("问答拦截提示过长。")
        await store.update_qa_group_setting(
            group_id=group_id,
            access_mode=access_mode,
            restricted_message=restricted_message,
            actor_id=request[SESSION_KEY].actor_id,
        )
        qa_cache.clear()
        await _record_web_audit(
            request,
            action="web_qa_permission",
            target_group_id=group_id,
            detail=f"access_mode={access_mode}",
        )
        return web.json_response({"ok": True})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台修改问答权限失败")
        return _json_error("修改问答权限失败。", status=500)


def _command_catalog(
    access: SessionAccess | None = None,
) -> dict[str, list[dict[str, Any]]]:
    def group_allows(minimum_role: str) -> bool:
        return access is None or role_allows(access.actor_role, "super_admin") or any(
            role_allows(role, minimum_role)
            for role in access.group_roles.values()
        )

    def global_allows(minimum_role: str) -> bool:
        return access is None or role_allows(access.actor_role, minimum_role)

    catalog: dict[str, list[dict[str, Any]]] = {
        "manager_suite": [
            {
                "word": spec.word,
                "scope": spec.scope,
                "minimum_role": spec.minimum_role,
                "usage": spec.usage,
                "description": spec.description,
                "confirmation": spec.confirmation,
                "direct_management_entry": spec.direct_management_entry,
            }
            for spec in COMMAND_SPECS
            if spec.handler != "web_admin"
            and (
                group_allows(spec.minimum_role)
                if spec.scope == "group"
                else global_allows(spec.minimum_role)
            )
        ],
    }
    if global_allows("super_admin"):
        catalog["arknights_reminders"] = [
            {"usage": value, "description": "截止提醒管理命令"}
            for value in (
                "提醒管理 状态",
                "提醒管理 用户订阅 <群号> <QQ号> <分类...|全部> [档位...]",
                "提醒管理 取消用户订阅 <群号> <QQ号> <分类...|全部>",
                "提醒管理 候选 [页码|#ID]",
                "提醒管理 发布 <ID>",
                "提醒管理 驳回 <ID>",
                "提醒管理 新建 <模板> <时间> <范围> | <标题> | <内容>",
                "提醒管理 修改 <ID> <截止|标题|内容|分类|范围> <值>",
                "提醒管理 暂停 <ID>",
                "提醒管理 恢复 <ID>",
                "提醒管理 删除 <ID>",
                "提醒管理 同步源 <ID>",
                "提醒管理 刷新 [全部|PRTS|官网]",
            )
        ]
    if group_allows("admin"):
        catalog["operator_guess"] = [
            {"usage": value, "description": "猜干员管理命令"}
            for value in (
                "状态",
                "排行",
                "成员开始 <开|关>",
                "别名 查看 <干员>",
                "别名 添加 <干员> <别名...>",
                "别名 删除 <别名>",
            )
        ]
    if global_allows("admin"):
        catalog["prts_difficulty"] = [
            {"usage": value, "description": "PRTS 数据管理命令"}
            for value in (
                ("状态", "刷新", "取消刷新")
                if global_allows("super_admin")
                else ("状态",)
            )
        ]
        catalog["call_admin"] = [
            {"usage": "状态", "description": "查看管理召唤运行状态"},
        ]
        if global_allows("super_admin"):
            catalog["call_admin"].append(
                {"usage": "清空冷却", "description": "清空成员召唤冷却"}
            )
    return catalog


async def _group_management_snapshot(
    group_id: int,
    actor_role: str = "owner",
) -> dict[str, Any]:
    (
        settings,
        verification,
        questions,
        forbidden_words,
        whitelist,
        qa_entries,
        active_violations,
    ) = await asyncio.gather(
        store.get_group_setting(group_id),
        store.get_verification_setting(group_id),
        store.list_verification_questions(group_id),
        store.list_forbidden_words(group_id),
        store.list_whitelist(group_id),
        store.list_qa_entries(scope_type="group", scope_id=group_id),
        store.count_active_violations(group_id=group_id),
    )
    group_owner_access = role_allows(actor_role, "group_owner")
    return {
        "group_id": group_id,
        "settings": settings,
        "verification": verification if group_owner_access else None,
        "verification_questions": [
            {
                "id": int(row["id"]),
                "prompt": str(row["prompt"]),
                "created_at": int(row["created_at"]),
            }
            for row in questions
        ] if group_owner_access else [],
        "forbidden_words": forbidden_words if group_owner_access else [],
        "whitelist": whitelist if group_owner_access else [],
        "qa_count": len(qa_entries),
        "active_violation_count": active_violations,
    }


async def _manager_management_state(
    access: SessionAccess | None = None,
) -> dict[str, Any]:
    global_access = access is None or role_allows(
        access.actor_role,
        "super_admin",
    )
    group_ids = sorted(
        plugin_settings.allowed_group_ids()
        if global_access
        else access.group_roles
    )
    groups = await asyncio.gather(
        *(
            _group_management_snapshot(
                group_id,
                "owner" if access is None else _access_role(access, group_id),
            )
            for group_id in group_ids
        )
    )
    if global_access:
        (
            audits,
            super_admins,
            blocked_users,
            aliases,
            management_groups,
            global_settings,
            locks,
        ) = await asyncio.gather(
            store.list_audit_logs(limit=50),
            store.list_super_admins(),
            store.list_response_blocked_users(),
            store.list_group_aliases(),
            store.list_management_groups(),
            store.list_global_settings(),
            store.list_group_locks(),
        )
        blacklists = await asyncio.gather(
            *(
                store.list_blacklist(
                    limit=100,
                    management_group_id=int(group["id"]),
                )
                for group in management_groups
            )
        )
    else:
        audit_pages, aliases, locks = await asyncio.gather(
            asyncio.gather(
                *(store.list_audit_logs(group_id=group_id, limit=50) for group_id in group_ids)
            ),
            store.list_group_aliases(),
            store.list_group_locks(),
        )
        audits = sorted(
            (row for page in audit_pages for row in page),
            key=lambda row: int(row["created_at"]),
            reverse=True,
        )[:50]
        aliases = [
            row for row in aliases if int(row["group_id"]) in access.group_roles
        ]
        locks = [
            row for row in locks if int(row["group_id"]) in access.group_roles
        ]
        super_admins = []
        blocked_users = []
        management_groups = []
        global_settings = []
        blacklists = []
    return {
        "groups": groups,
        "management_groups": management_groups,
        "global_settings": global_settings,
        "blacklists": {
            str(group["id"]): rows
            for group, rows in zip(management_groups, blacklists)
        },
        "super_admins": super_admins,
        "response_blocked_users": blocked_users,
        "group_aliases": aliases,
        "group_locks": locks,
        "recent_audit": audits,
    }


def _jsonable(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        return _jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return value


async def _plugin_management_state(
    access: SessionAccess | None = None,
) -> dict[str, Any]:
    from plugins.arknights_reminders.runtime import (
        get_service as get_reminder_service,
    )
    from plugins.call_admin import cooldowns
    from plugins.operator_guess.runtime import get_service as get_guess_service
    from plugins.prts_difficulty.runtime import get_service as get_prts_service

    guess = get_guess_service()
    reminder = get_reminder_service()
    prts = get_prts_service()
    global_access = access is None or role_allows(
        access.actor_role,
        "super_admin",
    )
    accessible_group_ids = (
        None if global_access else set(access.group_roles)
    )
    guess_state: dict[str, Any] = {"running": guess is not None}
    if guess is not None:
        season = guess.season_identity()
        aliases, group_settings = await asyncio.gather(
            guess.database.list_operator_aliases(),
            guess.database.list_group_settings(),
        )
        settings_by_group = {
            int(item["group_id"]): item for item in group_settings
        }
        enabled_groups = plugin_settings.group_ids("operator_guess")
        if accessible_group_ids is not None:
            enabled_groups &= accessible_group_ids
            settings_by_group = {
                group_id: item
                for group_id, item in settings_by_group.items()
                if group_id in accessible_group_ids
            }
        guess_state.update(
            {
                "season": asdict(season),
                "aliases": [asdict(item) for item in aliases],
                "groups": {
                    str(group_id): guess.status_text(group_id)
                    for group_id in sorted(enabled_groups)
                },
                "group_settings": [
                    settings_by_group.get(
                        group_id,
                        {
                            "group_id": group_id,
                            "member_start_enabled": False,
                            "last_member_start_at": None,
                        },
                    )
                    for group_id in sorted(enabled_groups | settings_by_group.keys())
                ],
            }
        )
    reminder_state: dict[str, Any] = {"running": reminder is not None}
    if reminder is not None and global_access:
        events, candidates, subscriptions = await asyncio.gather(
            reminder.database.list_admin_events(),
            reminder.database.list_candidates(50),
            reminder.database.list_subscriptions(),
        )
        reminder_state.update(
            {
                "status": reminder.status(),
                "events": [asdict(item) for item in events],
                "candidates": candidates,
                "subscriptions": subscriptions,
            }
        )
    prts_state: dict[str, Any] = {"running": prts is not None}
    if prts is not None:
        prts_state["sync"] = asdict(await prts.get_sync_status())
        prts_state["stage_count"] = len(await prts.database.list_stage_scores())
    return _jsonable(
        {
            "operator_guess": guess_state,
            "arknights_reminders": reminder_state,
            "prts_difficulty": prts_state,
            "call_admin": {
                "running": bool(plugin_settings.group_ids("call_admin")),
                "cooldown_count": len(cooldowns) if global_access else None,
                "enabled_groups": sorted(
                    group_id
                    for group_id in plugin_settings.group_ids("call_admin")
                    if accessible_group_ids is None
                    or group_id in accessible_group_ids
                ),
            },
        }
    )


async def get_control_state(request: web.Request) -> web.Response:
    try:
        access = request[VIEW_ACCESS_KEY]
        manager, plugins = await asyncio.gather(
            _manager_management_state(access),
            _plugin_management_state(access),
        )
        return web.json_response(
            {
                "commands": _command_catalog(access),
                "manager": manager,
                "plugins": plugins,
            }
        )
    except Exception:
        logger.exception("Web 管理后台读取全功能状态失败")
        return _json_error("读取全功能管理状态失败。", status=500)


def _web_command_event(command: str, actor_id: int) -> WebCommandEvent:
    return WebCommandEvent(command, actor_id)


async def _execute_manager_command(
    bot: Any,
    command: str,
    session: AdminSession,
    access: SessionAccess | None = None,
) -> tuple[Any, bool]:
    access = access or await _session_access(session)
    parsed = parse_flat_command(
        command,
        chat_group_id=session.actor_id,
        management_group_id=int(plugin_config.management_group_id),
        managed_group_ids=plugin_settings.allowed_group_ids(),
        aliases=await permissions.alias_map(),
        is_private=True,
    )
    if parsed is None:
        raise InputError("命令未识别。")
    if parsed == "confirm":
        return await _confirm_manager_command(bot, session), False
    assert isinstance(parsed, ParsedCommand)
    actor_role = _require_access_role(
        access,
        parsed.spec.minimum_role,
        group_id=(
            parsed.target_group_id if parsed.spec.scope == "group" else None
        ),
    )
    confirmations.clear(
        int(bot.self_id),
        -session.actor_id,
        session.actor_id,
    )
    event = _web_command_event(command, session.actor_id)
    ctx = CommandContext(
        bot_id=int(bot.self_id),
        chat_group_id=-session.actor_id,
        actor_id=session.actor_id,
        actor_role=actor_role,
        command=parsed,
        target_group_id=parsed.target_group_id,
        operation_id=new_operation_id(),
        command_message_seq=0,
        parameters={"private_chat": True, "bot_mentioned": False},
    )
    result = await execute_command(bot, event, ctx)
    confirmation_required = (
        parsed.spec.confirmation
        and bool(ctx.parameters.get("audit_started"))
        and "120 秒" in result
    )
    return result, confirmation_required


async def _confirm_manager_command(bot: Any, session: AdminSession) -> str:
    actor_id = session.actor_id
    draft = confirmations.pop(int(bot.self_id), -actor_id, actor_id)
    if draft is None:
        raise InputError("没有可确认的管理操作，或确认已过期。")
    return await execute_confirmation(
        bot,
        _web_command_event("确认", actor_id),
        draft,
    )


async def _execute_reminder_command(
    bot: Any,
    command: str,
    session: AdminSession,
    access: SessionAccess | None = None,
) -> tuple[str, bool]:
    from plugins.arknights_reminders.commands import (
        _format_category_selection,
        _format_leads,
        _handle_admin_command,
        _parse_categories,
        _parse_leads,
    )
    from plugins.arknights_reminders.models import CATEGORIES, LEAD_PRESETS
    from plugins.arknights_reminders.runtime import get_service

    access = access or await _session_access(session)
    _require_access_role(access, "super_admin")
    normalized = command.strip()
    if not normalized.startswith("提醒管理"):
        normalized = f"提醒管理 {normalized}"
    arguments = normalized[len("提醒管理") :].strip()
    for operation in ("取消用户订阅", "用户订阅"):
        if arguments != operation and not arguments.startswith(f"{operation} "):
            continue
        parts = arguments[len(operation) :].split()
        if len(parts) < 3:
            raise InputError(
                f"格式：提醒管理 {operation} <群号> <QQ号> <分类...|全部>"
                + (" [档位...]" if operation == "用户订阅" else "")
            )
        group_id = _positive_int(parts.pop(0), "群号无效。")
        user_id = _positive_int(parts.pop(0), "QQ号无效。")
        if not plugin_settings.is_enabled("arknights_reminders", group_id):
            raise InputError("目标群尚未启用截止提醒。")
        unknown = [
            value
            for value in parts
            if value != "全部"
            and value not in CATEGORIES
            and (operation != "用户订阅" or value not in LEAD_PRESETS)
        ]
        if unknown:
            raise InputError("未知事项分类或提醒档位：" + "、".join(unknown))
        categories = _parse_categories(
            [value for value in parts if value == "全部" or value in CATEGORIES]
        )
        service = get_service()
        if service is None:
            raise InputError("提醒服务未运行。先在至少一个群启用插件。")
        actor_id = session.actor_id
        if operation == "用户订阅":
            leads = _parse_leads([value for value in parts if value in LEAD_PRESETS])
            for category in categories:
                await service.subscribe_category(group_id, user_id, category, leads)
            await service.database.record_admin_audit(
                actor_id,
                "subscribe_user",
                user_id,
                f"group_id={group_id}; categories={','.join(categories)}; "
                f"leads={','.join(map(str, leads))}",
            )
            return (
                f"已为 {user_id} 订阅{_format_category_selection(categories)}："
                f"{_format_leads(leads)}。",
                False,
            )
        removed = 0
        for category in categories:
            removed += int(
                await service.unsubscribe_category(group_id, user_id, category)
            )
        await service.database.record_admin_audit(
            actor_id,
            "unsubscribe_user",
            user_id,
            f"group_id={group_id}; categories={','.join(categories)}; removed={removed}",
        )
        return f"已取消 {user_id} 的 {removed} 个分类订阅。", False
    result = await _handle_admin_command(
        bot,
        _web_command_event(normalized, session.actor_id),
        normalized,
    )
    return result, "120 秒内发送“提醒管理 确认”" in result


async def _execute_guess_command(
    command: str,
    group_id: int | None,
    session: AdminSession,
    access: SessionAccess,
) -> Any:
    from plugins.operator_guess.runtime import get_service

    service = get_service()
    if service is None:
        raise InputError("猜干员服务未运行。先在至少一个群启用插件。")
    value = command.strip()
    if value == "状态":
        if group_id is None:
            return {
                str(current): service.status_text(current)
                for current in sorted(plugin_settings.group_ids("operator_guess"))
                if role_allows(access.actor_role, "super_admin")
                or current in access.group_roles
            }
        _require_access_role(access, "admin", group_id=group_id)
        return service.status_text(group_id)
    if group_id is None:
        raise InputError("猜干员管理命令必须选择目标群。")
    _require_access_role(access, "admin", group_id=group_id)
    if value == "排行":
        if group_id is None:
            raise InputError("查看猜干员排行必须填写群号。")
        return await service.leaderboard_text(group_id)
    if value.startswith("成员开始 "):
        if group_id is None:
            raise InputError("设置成员开始模式必须填写群号。")
        enabled_text = value[len("成员开始 ") :].strip()
        if enabled_text not in {"开", "关"}:
            raise InputError("成员开始只接受开或关。")
        return await service.set_member_start_enabled(group_id, enabled_text == "开")
    if value.startswith("别名 查看 "):
        return service.operator_alias_text(value[len("别名 查看 ") :].strip())
    if value.startswith("别名 删除 "):
        return await service.delete_operator_alias(value[len("别名 删除 ") :].strip())
    if value.startswith("别名 添加 "):
        parts = value[len("别名 添加 ") :].split()
        if len(parts) < 2:
            raise InputError("格式：别名 添加 <干员> <别名...>")
        return await service.add_operator_aliases(
            parts[0],
            parts[1:],
            session.actor_id,
        )
    raise InputError("猜干员管理命令未识别。")


async def _execute_prts_command(command: str, access: SessionAccess) -> Any:
    from plugins.prts_difficulty.runtime import get_service

    service = get_service()
    if service is None:
        raise InputError("PRTS 难度服务未运行。先在至少一个群启用插件。")
    value = command.strip()
    if value == "状态":
        _require_access_role(access, "admin")
        return asdict(await service.get_sync_status())
    if value == "刷新":
        _require_access_role(access, "super_admin")
        return "已开始刷新。" if service.schedule_refresh(force=True) else "刷新已在运行。"
    if value == "取消刷新":
        _require_access_role(access, "super_admin")
        await service.cancel_refresh()
        return "已取消刷新任务。"
    raise InputError("PRTS 管理命令未识别。")


async def _execute_call_admin_command(
    command: str,
    access: SessionAccess,
) -> Any:
    from plugins.call_admin import cooldowns

    value = command.strip()
    if value == "状态":
        _require_access_role(access, "admin")
        return {
            "enabled_groups": sorted(
                group_id
                for group_id in plugin_settings.group_ids("call_admin")
                if role_allows(access.actor_role, "super_admin")
                or group_id in access.group_roles
            ),
            "cooldown_count": (
                len(cooldowns)
                if role_allows(access.actor_role, "super_admin")
                else None
            ),
        }
    if value == "清空冷却":
        _require_access_role(access, "super_admin")
        count = len(cooldowns)
        cooldowns.clear()
        return f"已清空 {count} 条管理召唤冷却。"
    raise InputError("管理召唤命令未识别。")


async def execute_control_command(request: web.Request) -> web.Response:
    try:
        session = request[SESSION_KEY]
        access = request[ACCESS_KEY]
        body = await _request_body(request)
        target = body.get("target")
        command = body.get("command")
        if target not in _command_catalog(access):
            raise InputError("管理目标无效。")
        if not isinstance(command, str) or not command.strip() or len(command) > 2_000:
            raise InputError("管理命令无效。")
        if body.get("confirmed") is not True:
            raise InputError("操作尚未确认。")
        bot = _bot_for_session(request[SESSION_KEY])
        if bot is None:
            raise InputError("Bot 当前离线，不能执行管理操作。")
        group_id_value = body.get("group_id")
        group_id = (
            None
            if group_id_value in (None, "")
            else _positive_int(group_id_value, "群号无效。")
        )
        confirmation_required = False
        if target == "manager_suite":
            result, confirmation_required = await _execute_manager_command(
                bot,
                command.strip(),
                session,
                access,
            )
        elif target == "arknights_reminders":
            result, confirmation_required = await _execute_reminder_command(
                bot,
                command.strip(),
                session,
                access,
            )
        elif target == "operator_guess":
            result = await _execute_guess_command(
                command,
                group_id,
                session,
                access,
            )
        elif target == "prts_difficulty":
            result = await _execute_prts_command(command, access)
        else:
            result = await _execute_call_admin_command(command, access)
        if target not in {"manager_suite", "arknights_reminders"}:
            await _record_web_audit(
                request,
                action=f"web_{target}_command",
                target_group_id=group_id,
                detail=f"command={command.strip()[:200]}",
            )
        return web.json_response(
            {
                "ok": True,
                "result": _jsonable(result),
                "confirmation_required": confirmation_required,
                "confirmation_target": target if confirmation_required else None,
            }
        )
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ManagementError, ValueError) as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台执行全功能命令失败")
        return _json_error("管理操作执行失败。", status=500)


async def confirm_control_command(request: web.Request) -> web.Response:
    try:
        session = request[SESSION_KEY]
        access = request[ACCESS_KEY]
        body = await _request_body(request)
        target = body.get("target")
        bot = _bot_for_session(request[SESSION_KEY])
        if bot is None:
            raise InputError("Bot 当前离线，不能确认管理操作。")
        if body.get("confirmed") is not True:
            actor_id = session.actor_id
            if target == "manager_suite":
                confirmations.clear(int(bot.self_id), -actor_id, actor_id)
            elif target == "arknights_reminders":
                from plugins.arknights_reminders.commands import pending_actions

                pending_actions.pop((int(bot.self_id), actor_id, actor_id), None)
            else:
                raise InputError("没有可取消的插件操作。")
            return web.json_response({"ok": True, "cancelled": True})
        if target == "manager_suite":
            result = await _confirm_manager_command(bot, session)
        elif target == "arknights_reminders":
            result, _ = await _execute_reminder_command(
                bot,
                "提醒管理 确认",
                session,
                access,
            )
        else:
            raise InputError("没有可确认的插件操作。")
        return web.json_response({"ok": True, "result": result})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ManagementError, ValueError) as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台确认全功能命令失败")
        return _json_error("确认管理操作失败。", status=500)


async def logout(request: web.Request) -> web.Response:
    access_tokens.revoke(request[SESSION_ID_KEY])
    response = web.json_response({"ok": True})
    response.del_cookie(COOKIE_NAME, path="/")
    return response


def create_app() -> web.Application:
    app = web.Application(
        client_max_size=16 * 1024,
        middlewares=[security_headers, authenticate],
    )
    app.add_routes(
        [
            web.get("/", index),
            web.get("/docs", docs_page),
            web.get("/docs/raw", docs_raw),
            web.get("/tokens.css", admin_tokens),
            web.get("/gongan.png", public_security_filing_icon),
            web.post("/api/session", create_session),
            web.get("/api/state", get_state),
            web.post("/api/groups", set_group),
            web.post("/api/plugins", set_plugin),
            web.post("/api/runtime-config", set_runtime_config),
            web.get("/api/qa", get_qa),
            web.get("/api/qa/{entry_id}/images/{filename}", get_qa_image),
            web.post("/api/qa", create_qa),
            web.put("/api/qa/{entry_id}", update_qa),
            web.delete("/api/qa/{entry_id}", delete_qa),
            web.post("/api/qa-permission", set_qa_permission),
            web.get("/api/control-state", get_control_state),
            web.post("/api/control-command", execute_control_command),
            web.post("/api/control-confirm", confirm_control_command),
            web.post("/api/logout", logout),
        ]
    )
    return app


@driver.on_startup
async def start_web_admin() -> None:
    global runner
    if not plugin_config.web_admin_public_url:
        return
    runner = web.AppRunner(create_app(), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(
            runner,
            host=plugin_config.web_admin_host,
            port=int(plugin_config.web_admin_port),
        ).start()
    except Exception:
        await runner.cleanup()
        runner = None
        raise
    logger.info(
        "Web 管理后台已监听 {}:{}",
        plugin_config.web_admin_host,
        plugin_config.web_admin_port,
    )


@driver.on_shutdown
async def stop_web_admin() -> None:
    global runner
    if runner is not None:
        await runner.cleanup()
        runner = None


ADMIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>QQ Bot 管理后台</title>
  <script>try{document.documentElement.dataset.theme=localStorage.getItem("qqbot-admin-theme")||"light"}catch{}</script>
  <style>
    /* Hallmark · macrostructure: Workbench · tone: technical · anchor hue: cobalt
     * genre: modern-minimal · theme: Cobalt · enrichment: none · nav: N13 · footer: Ft2
     * pre-emit critique: P5 H5 E4 S5 R5 V4
     * contrast: pass (40–41) · slop: pass (42–49) · mobile: pass (34, 49–57)
     */
    @import url("/tokens.css");
    *{box-sizing:border-box}
    html,body{min-height:100%;overflow-x:clip}
    html{scroll-behavior:smooth}
    body{margin:0;background:var(--color-paper);color:var(--color-ink-2);font-family:var(--font-body);font-size:var(--text-base);line-height:1.6;-webkit-font-smoothing:antialiased}
    button,input,select,textarea{font:inherit}button{color:inherit}a{color:inherit}
    button,a,input,select,textarea,summary{outline:2px solid transparent;outline-offset:2px}
    :focus-visible{outline-color:var(--color-focus)}
    ::selection{background:var(--color-accent-soft);color:var(--color-ink)}
    .sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap;border:0}
    .hidden{display:none!important}
    .site-header{position:sticky;inset-block-start:0;z-index:var(--z-sticky);border-block-end:var(--rule-thin);background:color-mix(in oklch,var(--color-paper) 92%,transparent);backdrop-filter:blur(10px)}
    .header-inner,main,.site-footer__inner{width:min(84rem,calc(100% - clamp(2rem,8vw,7rem)));margin-inline:auto}
    .header-inner{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:var(--space-sm);min-height:4.5rem}
    .brand{display:flex;align-items:center;gap:var(--space-xs);min-width:0;min-height:2.75rem;line-height:1;text-decoration:none;white-space:nowrap;transition:transform var(--dur-micro) var(--ease-out)}.brand:active{transform:translateY(1px)}
    .brand-mark{display:grid;width:2.25rem;height:2.25rem;place-items:center;border:var(--rule-strong);border-radius:var(--radius-sm);background:var(--color-paper-2);color:var(--color-accent);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:700;letter-spacing:-.04em}
    .brand-copy{display:none;line-height:1.2}.brand-copy strong{display:block;color:var(--color-ink);font-family:var(--font-display);font-weight:700}.brand-copy span{display:block;color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs)}
    .command-search-trigger{display:flex;width:100%;min-width:0;min-height:2.75rem;align-items:center;justify-content:center;gap:var(--space-xs);border:var(--rule-thin);border-radius:var(--radius-sm);background:var(--color-paper-2);padding-inline:var(--space-sm);color:var(--color-muted);line-height:1;cursor:pointer;transition:background-color var(--dur-short) var(--ease-out),transform var(--dur-micro) var(--ease-out)}
    .command-search-trigger svg{width:1rem;height:1rem;flex:0 0 auto}.command-search-trigger:active{transform:translateY(1px)}.command-search-trigger:disabled{opacity:.55;cursor:not-allowed;transform:none}.command-search-trigger[data-state="error"]{border-color:var(--color-error);color:var(--color-error)}.command-search-trigger[data-state="success"]{border-color:var(--color-success);color:var(--color-success)}
    .command-search-copy,.command-search-trigger kbd{display:none}.command-search-trigger kbd,.command-dialog kbd{border:var(--rule-thin);border-radius:var(--radius-sm);background:var(--color-raised);padding:var(--space-3xs) var(--space-2xs);color:var(--color-neutral);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:500;white-space:nowrap}
    .header-actions{display:flex;align-items:center;gap:var(--space-xs)}
    main{padding-block:var(--space-xl) var(--space-3xl)}
    .hero{display:grid;gap:var(--space-lg);padding-block:var(--space-lg) var(--space-xl)}
    .hero h1{min-width:0;max-width:12ch;margin:0;color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-display);font-style:normal;font-weight:700;letter-spacing:-.04em;line-height:1.02;overflow-wrap:anywhere}
    .hero p{max-width:62ch;margin:var(--space-sm) 0 0;color:var(--color-muted)}
    .section-index{display:flex;align-items:center;align-self:end;gap:var(--space-xs);flex-wrap:wrap}
    .section-index a{min-height:2.75rem;display:inline-flex;align-items:center;border-block-end:1px solid transparent;padding-inline:var(--space-xs);color:var(--color-neutral);font-size:var(--text-sm);font-weight:600;line-height:1;text-decoration:none;white-space:nowrap;transition:color var(--dur-short) var(--ease-out),transform var(--dur-micro) var(--ease-out)}
    .section-index a:active{transform:translateY(1px)}.section-index a[aria-current="page"]{border-block-end-color:var(--color-accent);color:var(--color-accent)}
    .message,.surface{border:var(--rule-thin);border-radius:var(--radius-md);background:var(--color-raised);color:var(--color-ink-2)}
    .message{display:grid;min-height:12rem;place-items:center;padding:var(--space-xl);text-align:center}.loading-copy{display:grid;justify-items:center;gap:var(--space-sm);color:var(--color-muted)}
    .spinner{width:1.5rem;height:1.5rem;border:.1875rem solid var(--color-rule);border-block-start-color:var(--color-accent);border-radius:var(--radius-pill);animation:spin .8s linear infinite}
    .admin-shell{display:grid;gap:var(--space-lg)}
    .overview{overflow:hidden}.overview-bar{display:grid;gap:var(--space-md);padding:var(--space-lg);border-block-end:var(--rule-thin)}
    .overview-copy h2,.section-heading h2{min-width:0;margin:0;color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-lg);font-style:normal;font-weight:700;letter-spacing:-.025em;line-height:1.2;overflow-wrap:anywhere}.overview-copy p,.section-heading p{max-width:68ch;margin:var(--space-xs) 0 0;color:var(--color-muted);font-size:var(--text-sm)}
    .overview-status{display:flex;align-items:center;gap:var(--space-sm);flex-wrap:wrap}.overview-actions{display:flex;align-items:center;gap:var(--space-xs);flex-wrap:wrap}
    .status-pill,.badge{display:inline-flex;align-items:center;gap:var(--space-xs);width:max-content;border:var(--rule-thin);border-radius:var(--radius-pill);background:var(--color-paper-2);padding:var(--space-2xs) var(--space-xs);color:var(--color-neutral);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600;white-space:nowrap}
    .status-dot{width:.45rem;height:.45rem;border-radius:var(--radius-pill);background:var(--color-error)}.status-pill.online .status-dot{background:var(--color-success)}
    .badge.online{border-color:var(--color-success);background:var(--color-success-soft);color:var(--color-success)}.badge.offline{border-color:var(--color-error);background:var(--color-error-soft);color:var(--color-error)}
    .stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}.stat{min-width:0;padding:var(--space-lg);border-block-end:var(--rule-thin)}.stat:nth-child(odd){border-inline-end:var(--rule-thin)}
    .stat-label{display:block;color:var(--color-muted);font-size:var(--text-sm)}.stat-value{display:block;margin-block-start:var(--space-xs);color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-xl);font-variant-numeric:tabular-nums;font-weight:700;letter-spacing:-.035em}
    .work-section{padding:var(--space-lg)}.section-heading{display:grid;gap:var(--space-md);margin-block-end:var(--space-lg)}.section-tools{display:grid;gap:var(--space-xs);min-width:0}.section-tools-row{display:flex;align-items:end;justify-content:flex-end;gap:var(--space-xs);flex-wrap:wrap}.section-tools-row .field{min-width:min(18rem,100%);flex:1}.filter-option{display:flex;min-height:2.75rem;align-items:center;gap:var(--space-xs);color:var(--color-muted);font-size:var(--text-sm);font-weight:600;cursor:pointer}.filter-option input{width:1rem;height:1rem;accent-color:var(--color-accent)}
    .command-surface{border-color:var(--color-command-rule);background:var(--color-command);color:var(--color-command-ink)}.command-surface .section-heading h2{color:var(--color-command-ink)}.command-surface .section-heading p,.command-surface .field label{color:var(--color-command-muted)}
    .button{display:inline-flex;min-height:2.75rem;align-items:center;justify-content:center;gap:var(--space-xs);border:1px solid var(--color-accent);border-radius:var(--radius-sm);background:var(--color-accent);padding:var(--space-xs) var(--space-sm);color:var(--color-accent-ink);font-weight:700;line-height:1;cursor:pointer;white-space:nowrap;transition:background-color var(--dur-short) var(--ease-out),transform var(--dur-micro) var(--ease-out)}
    .button:active{transform:translateY(1px)}.button:disabled{opacity:.5;cursor:not-allowed;transform:none}.button[aria-busy="true"]::before{width:.875rem;height:.875rem;border:.125rem solid currentColor;border-inline-end-color:transparent;border-radius:var(--radius-pill);content:"";animation:spin .8s linear infinite}.button[data-state="error"]{border-color:var(--color-error);background:var(--color-error-soft);color:var(--color-error)}.button[data-state="success"]{border-color:var(--color-success);background:var(--color-success-soft);color:var(--color-success)}
    .button.secondary{border-color:var(--color-rule-2);background:var(--color-paper-2);color:var(--color-ink)}.button.ghost{border-color:transparent;background:transparent;color:var(--color-neutral)}.button.danger{border-color:var(--color-error);background:var(--color-error-soft);color:var(--color-error)}
    .command-surface .button.secondary{border-color:var(--color-command-rule);background:var(--color-command-2);color:var(--color-command-ink)}
    .input{width:100%;height:2.75rem;border:var(--rule-strong);border-radius:var(--radius-sm);outline:2px solid transparent;outline-offset:1px;background:var(--color-paper);padding:var(--space-xs) var(--space-xl) var(--space-xs) var(--space-sm);color:var(--color-ink);transition:background-color var(--dur-short) var(--ease-out)}.input::placeholder{color:var(--color-muted)}.input:focus-visible{outline-color:var(--color-focus)}.input:disabled{opacity:.55;cursor:not-allowed}.input[aria-invalid="true"],.input[data-state="error"]{border-color:var(--color-error)}.input[data-state="success"]{border-color:var(--color-success)}.input[data-state="loading"]{border-color:var(--color-accent)}
    .command-surface .input{border-color:var(--color-command-rule);background:var(--color-command-2);color:var(--color-command-ink)}.command-surface :focus-visible{outline-color:var(--color-command-focus)}.command-surface .input::placeholder{color:var(--color-command-muted)}
    .textarea{height:auto;min-height:7rem;resize:vertical}.field{display:grid;align-content:end;gap:var(--space-xs);min-width:0}.field label,.qa-field-label{color:var(--color-ink);font-size:var(--text-sm);font-weight:700}.field-help{margin:0;color:var(--color-muted);font-size:var(--text-xs)}.form-grid,.control-form{display:grid;align-items:end;gap:var(--space-sm)}.qa-permission{margin-block-end:var(--space-lg);padding-block-end:var(--space-lg);border-block-end:var(--rule-thin)}
    .control-result{max-height:20rem;overflow:auto;margin:var(--space-lg) 0 0;border-block:1px solid var(--color-command-rule);padding:var(--space-lg) 0;white-space:pre-wrap;word-break:break-word;color:var(--color-command-ink);font-family:var(--font-mono);font-size:var(--text-sm);line-height:1.65}
    .config-preview{margin-block-start:var(--space-md);border-block-start:var(--rule-thin)}.config-preview summary{display:flex;min-height:2.75rem;align-items:center;padding-block:var(--space-sm);color:var(--color-ink);font-weight:700;cursor:pointer}.config-preview pre{max-height:26rem;overflow:auto;white-space:pre-wrap;word-break:break-word;margin:0;padding:var(--space-md);background:var(--color-paper-2);color:var(--color-neutral);font-family:var(--font-mono);font-size:var(--text-xs);line-height:1.65}
    .command-surface .config-preview{border-color:var(--color-command-rule)}.command-surface .config-preview summary{color:var(--color-command-ink)}.command-surface .config-preview pre{background:var(--color-command-2);color:var(--color-command-muted)}
    .plugin-grid{border-block:var(--rule-thin)}.plugin-card{display:grid;gap:var(--space-sm);padding-block:var(--space-lg);border-block-end:var(--rule-thin)}.plugin-card:last-child{border-block-end:0}.plugin-card-head{display:flex;align-items:flex-start;justify-content:space-between;gap:var(--space-sm)}.plugin-card h3{margin:0;color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-md);font-weight:700}.plugin-card p,.plugin-groups{margin:0;color:var(--color-muted);font-size:var(--text-sm)}.plugin-groups{word-break:break-word}.plugin-meta{display:flex;flex-wrap:wrap;gap:var(--space-xs)}
    .table-shell{border-block:var(--rule-thin)}.table-wrap{overflow:visible}table,thead,tbody,tr,th,td{display:block}table{width:100%;border-collapse:collapse}thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}tbody tr{padding-block:var(--space-sm);border-block-end:var(--rule-thin)}tbody tr:last-child{border-block-end:0}th,td{text-align:start;vertical-align:middle}td{display:grid;grid-template-columns:minmax(6.5rem,.8fr) minmax(0,1.2fr);gap:var(--space-sm);align-items:center;min-width:0;padding:var(--space-sm) 0;word-break:break-word}td::before{content:attr(data-label);color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600}.row-action-buttons{grid-column:2;display:grid;gap:var(--space-xs)}.row-action-buttons .button{width:100%}.qa-copy{white-space:pre-wrap;word-break:break-word}.group-name{color:var(--color-ink);font-weight:700}.group-meta{margin-block-start:var(--space-2xs);color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs)}.table-loading td{padding:var(--space-xl);text-align:center;color:var(--color-muted)}
    .switch{position:relative;display:inline-flex;width:2.75rem;height:2.75rem;align-items:center}.switch input{position:absolute;width:1px;height:1px;opacity:0}.switch-track{display:inline-flex;width:2.5rem;height:1.5rem;align-items:center;border:var(--rule-strong);border-radius:var(--radius-pill);background:var(--color-paper-3);padding:var(--space-3xs);cursor:pointer;transition:background-color var(--dur-short) var(--ease-in-out),transform var(--dur-micro) var(--ease-out)}.switch-track::after{width:1rem;height:1rem;border-radius:var(--radius-pill);background:var(--color-knob);content:"";transform:translateX(0);transition:transform var(--dur-short) var(--ease-in-out)}.switch input:checked+.switch-track{border-color:var(--color-accent);background:var(--color-accent)}.switch input:checked+.switch-track::after{transform:translateX(1rem)}.switch input:focus-visible+.switch-track{outline:2px solid var(--color-focus);outline-offset:2px}.switch input:active+.switch-track{transform:scale(.97)}.switch input:disabled+.switch-track{opacity:.45;cursor:not-allowed}.switch[data-state="loading"] .switch-track{opacity:.65}.switch[data-state="error"] .switch-track{border-color:var(--color-error)}.switch[data-state="success"] .switch-track{border-color:var(--color-success)}
    .empty{padding:var(--space-xl);text-align:center;color:var(--color-muted)}.config-result{min-height:1.6em;margin:var(--space-sm) 0 0;color:var(--color-muted);font-size:var(--text-sm)}
    .security-note{display:flex;gap:var(--space-sm);align-items:flex-start;padding-block:var(--space-md);border-block:var(--rule-thin);color:var(--color-muted);font-size:var(--text-sm)}.notice-mark{display:grid;flex:0 0 1.75rem;height:1.75rem;place-items:center;border:var(--rule-thin);border-radius:var(--radius-sm);background:var(--color-accent-soft);color:var(--color-accent);font-family:var(--font-mono);font-weight:700}
    .permission-preview-banner{display:flex;align-items:center;gap:var(--space-sm);flex-wrap:wrap;border:1px solid var(--color-warning);border-radius:var(--radius-md);background:var(--color-warning-soft);padding:var(--space-sm) var(--space-md);color:var(--color-warning)}.permission-preview-banner__copy{min-width:12rem;flex:1}.permission-preview-banner strong,.permission-preview-banner span{display:block}.permission-preview-banner span{font-size:var(--text-sm)}.permission-preview-grid{display:grid;gap:var(--space-md)}.permission-preview-card{display:grid;min-width:0;gap:var(--space-xs);border:var(--rule-thin);border-radius:var(--radius-md);background:var(--color-paper-2);padding:var(--space-lg);color:var(--color-ink-2);text-align:start;cursor:pointer;transition:background-color var(--dur-short) var(--ease-out),transform var(--dur-micro) var(--ease-out)}.permission-preview-card strong{color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-md)}.permission-preview-card span{color:var(--color-muted);font-size:var(--text-sm)}.permission-preview-card::before{display:grid;width:2rem;height:2rem;place-items:center;border:var(--rule-thin);border-radius:var(--radius-sm);background:var(--color-accent-soft);color:var(--color-accent);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:700;content:attr(data-index)}.permission-preview-card:active{transform:translateY(1px)}.permission-preview-card[data-active="true"]{border-color:var(--color-accent);background:var(--color-accent-soft)}.permission-preview-note{margin:var(--space-lg) 0 0;color:var(--color-muted);font-size:var(--text-sm)}
    .site-footer{border-block-start:var(--rule-thin)}.site-footer__inner{display:flex;flex-direction:column;gap:var(--space-sm);padding-block:var(--space-lg);color:var(--color-muted);font-size:var(--text-xs)}.site-footer__links{display:flex;align-items:center;gap:var(--space-md);flex-wrap:wrap}.site-footer a{min-height:2.75rem;display:inline-flex;align-items:center;line-height:1;text-decoration:none;white-space:nowrap}.site-footer__filing-icon{width:1.125rem;height:1.125rem;margin-inline-end:var(--space-2xs);flex:0 0 auto}
    dialog{position:fixed;inset:0;width:min(32rem,calc(100% - 2rem));max-height:min(80dvh,40rem);margin:auto;border:var(--rule-strong);border-radius:var(--radius-md);padding:0;background:var(--color-raised);color:var(--color-ink-2);box-shadow:0 1.5rem 4rem oklch(8% 0.018 258/.42)}dialog::backdrop{background:oklch(8% 0.018 258/.72)}.dialog-body{padding:var(--space-lg)}.dialog-icon{display:grid;width:2.25rem;height:2.25rem;margin-block-end:var(--space-md);place-items:center;border:1px solid var(--color-warning);border-radius:var(--radius-sm);background:var(--color-warning-soft);color:var(--color-warning);font-family:var(--font-mono);font-weight:700}.dialog-body h2{margin:0;color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-md);font-style:normal}.dialog-body p{margin:var(--space-xs) 0 0;color:var(--color-muted)}.dialog-actions{display:flex;flex-direction:column-reverse;gap:var(--space-xs);padding:var(--space-md) var(--space-lg);border-block-start:var(--rule-thin)}
    .drawer{inset:0 0 0 auto;width:min(32rem,100%);height:100dvh;max-height:none;margin:0;border-block:0;border-inline-end:0;border-radius:var(--radius-md) 0 0 var(--radius-md)}.drawer-shell{display:grid;height:100%;grid-template-rows:auto minmax(0,1fr) auto}.drawer-head{display:flex;align-items:flex-start;justify-content:space-between;gap:var(--space-md);padding:var(--space-lg);border-block-end:var(--rule-thin)}.drawer-head h2{margin:0;color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-md)}.drawer-head p{margin:var(--space-2xs) 0 0;color:var(--color-muted);font-size:var(--text-sm)}.drawer-body{display:grid;align-content:start;gap:var(--space-lg);overflow:auto;padding:var(--space-lg)}.drawer-section{display:grid;gap:var(--space-md);padding-block-end:var(--space-lg);border-block-end:var(--rule-thin)}.drawer-section:last-child{border-block-end:0}.drawer-section h3{margin:0;color:var(--color-ink);font-size:var(--text-base)}.drawer-summary{display:flex;gap:var(--space-xs);flex-wrap:wrap}.drawer-actions{display:flex;justify-content:flex-end;gap:var(--space-xs);padding:var(--space-md) var(--space-lg);border-block-start:var(--rule-thin);background:var(--color-raised)}
    #group-settings-drawer{width:min(44rem,100%)}#group-settings-drawer .drawer-head{background:var(--color-paper-2)}.group-settings-body{gap:var(--space-md);background:var(--color-paper)}.group-settings-overview{display:grid;gap:var(--space-sm);border:var(--rule-thin);border-radius:var(--radius-md);background:var(--color-raised);padding:var(--space-md)}.group-settings-overview__label{color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:700}.group-settings-grid{display:grid;gap:var(--space-md)}.group-setting-card{display:grid;align-content:start;gap:var(--space-md);min-width:0;border:var(--rule-thin);border-radius:var(--radius-md);background:var(--color-raised);padding:var(--space-md);box-shadow:0 .25rem .75rem color-mix(in oklch,var(--color-ink) 5%,transparent)}.group-setting-card__head{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:start;gap:var(--space-sm)}.group-setting-card__mark{display:grid;width:2rem;height:2rem;place-items:center;border:var(--rule-thin);border-radius:var(--radius-sm);background:var(--color-accent-soft);color:var(--color-accent);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:700}.group-setting-card__copy h3{margin:0;color:var(--color-ink);font-family:var(--font-display);font-size:var(--text-base)}.group-setting-card__copy p{margin:var(--space-2xs) 0 0;color:var(--color-muted);font-size:var(--text-sm);line-height:1.5}.group-setting-card>.button{width:100%;margin-block-start:auto}.group-setting-card--danger{border-color:color-mix(in oklch,var(--color-error) 35%,var(--color-rule));background:color-mix(in oklch,var(--color-error-soft) 35%,var(--color-raised))}.group-setting-card--danger .group-setting-card__mark{border-color:var(--color-error);background:var(--color-error-soft);color:var(--color-error)}.group-setting-actions,.group-lock-controls{display:grid;gap:var(--space-xs)}.group-setting-actions{grid-template-columns:repeat(2,minmax(0,1fr))}.group-setting-actions .button{width:100%}
    #qa-editor{width:min(42rem,100%)}.qa-content-editor{display:grid;gap:var(--space-sm)}.qa-content-empty{border:var(--rule-thin);border-radius:var(--radius-sm);padding:var(--space-lg);color:var(--color-muted);text-align:center}.qa-block{display:grid;gap:var(--space-xs);border:var(--rule-thin);border-radius:var(--radius-sm);background:var(--color-paper-2);padding:var(--space-sm)}.qa-block__head{display:flex;align-items:center;justify-content:space-between;gap:var(--space-sm)}.qa-block__type{color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:700}.qa-block__actions{display:flex;gap:var(--space-2xs)}.qa-block__actions .button{min-width:2.5rem;padding-inline:var(--space-xs)}.qa-block .textarea{min-height:5rem}.qa-block img{display:block;width:100%;max-height:18rem;border-radius:var(--radius-sm);object-fit:contain;background:var(--color-paper-3)}.qa-content-toolbar{display:flex;gap:var(--space-xs);flex-wrap:wrap}.qa-upload-button{cursor:pointer}
    .command-dialog{width:min(42rem,calc(100% - 1rem));max-height:min(88dvh,44rem)}.command-dialog__head{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:var(--space-sm);padding:var(--space-md);border-block-end:var(--rule-thin)}.command-dialog__head svg{width:1.125rem;height:1.125rem;color:var(--color-muted)}.command-dialog__input{width:100%;border:0;outline:2px solid transparent;outline-offset:2px;background:transparent;color:var(--color-ink);font-size:var(--text-base)}.command-dialog__input:focus-visible{outline-color:var(--color-focus)}.command-dialog__input::placeholder{color:var(--color-muted)}.command-results{max-height:28rem;overflow:auto;padding:var(--space-xs)}.command-group{padding:var(--space-sm) var(--space-sm) var(--space-xs);color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600}.command-item{display:grid;width:100%;min-height:3.5rem;gap:var(--space-2xs);border:0;border-radius:var(--radius-sm);background:transparent;padding:var(--space-sm);color:var(--color-ink-2);text-align:start;cursor:pointer}.command-item strong{color:var(--color-ink);font-family:var(--font-mono);font-size:var(--text-sm);font-weight:600;word-break:break-word}.command-item span{color:var(--color-muted);font-size:var(--text-sm)}.command-item.is-active{background:var(--color-accent-soft)}.command-item:active{transform:translateY(1px)}.command-item:disabled{opacity:.5;cursor:not-allowed}.command-item[data-state="error"]{color:var(--color-error)}.command-item[data-state="success"]{color:var(--color-success)}.command-dialog__foot{display:flex;align-items:center;gap:var(--space-md);flex-wrap:wrap;padding:var(--space-sm) var(--space-md);border-block-start:var(--rule-thin);color:var(--color-muted);font-size:var(--text-xs)}.command-dialog__foot span{display:inline-flex;align-items:center;gap:var(--space-2xs);white-space:nowrap}.command-empty{padding:var(--space-xl);text-align:center;color:var(--color-muted)}
    .toasts{position:fixed;inset-inline-end:var(--space-lg);inset-block-end:var(--space-lg);z-index:var(--z-toast);display:grid;width:min(24rem,calc(100% - 2rem));gap:var(--space-xs);pointer-events:none}.toast{display:flex;align-items:flex-start;gap:var(--space-sm);border:1px solid var(--color-neutral);border-radius:var(--radius-sm);padding:var(--space-sm) var(--space-md);background:var(--color-paper-2);color:var(--color-neutral);box-shadow:0 .5rem 1.5rem color-mix(in oklch,var(--color-ink) 14%,transparent)}.toast::before{width:.5rem;height:.5rem;margin-block-start:var(--space-xs);border-radius:var(--radius-pill);background:currentColor;content:""}.toast-copy{min-width:0}.toast strong{display:block;font-size:var(--text-sm)}.toast span{display:block;color:inherit;font-size:var(--text-sm);white-space:pre-wrap;word-break:break-word}.toast.success{border-color:var(--color-success);background:var(--color-success-soft);color:var(--color-success)}.toast.error{border-color:var(--color-error);background:var(--color-error-soft);color:var(--color-error)}
    @keyframes spin{to{transform:rotate(360deg)}}
    @media(hover:hover) and (pointer:fine){.command-search-trigger:hover,.input:hover{background:var(--color-paper-3)}.command-surface .input:hover{background:var(--color-command-3)}.button:hover{background:var(--color-accent-hover)}.button.secondary:hover,.button.ghost:hover{background:var(--color-paper-3);color:var(--color-ink)}.button.danger:hover{background:var(--color-error);color:var(--color-accent-ink)}.command-surface .button.secondary:hover{background:var(--color-command-3);color:var(--color-command-ink)}.section-index a:hover,.site-footer a:hover{color:var(--color-accent)}.command-item:hover{background:var(--color-paper-2)}}
    @media(min-width:40rem){.brand-copy,.command-search-copy,.command-search-trigger kbd{display:block}.header-inner{gap:var(--space-lg)}.command-search-trigger{max-width:34rem;justify-self:center;justify-content:flex-start}.command-search-trigger kbd{margin-inline-start:auto}.hero{grid-template-columns:minmax(0,1.5fr) minmax(16rem,.8fr);align-items:end}.overview-bar{grid-template-columns:minmax(0,1fr) auto;align-items:center}.overview-status{justify-content:flex-end}.form-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.form-grid .button{width:100%}.plugin-card{grid-template-columns:minmax(12rem,.7fr) minmax(0,1.5fr) minmax(10rem,.8fr);align-items:start}.plugin-card-head{display:grid}.site-footer__inner{flex-direction:row;align-items:center;justify-content:space-between}.dialog-actions{flex-direction:row;justify-content:flex-end}.group-settings-grid{grid-template-columns:repeat(2,minmax(0,1fr))}#group-welcome-form,#group-lock-form{grid-column:1/-1}.group-setting-card .form-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.group-lock-controls{grid-template-columns:minmax(10rem,.65fr) minmax(0,1fr);align-items:end}}
    @media(min-width:40rem){.permission-preview-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
    @media(min-width:60rem){.stats{grid-template-columns:repeat(4,minmax(0,1fr))}.stat{border-block-end:0;border-inline-end:var(--rule-thin)}.stat:last-child{border-inline-end:0}.work-section{padding:var(--space-xl)}.section-heading{grid-template-columns:minmax(0,1fr) minmax(16rem,.38fr);align-items:end}.section-heading>div:only-child{grid-column:1/-1}.section-tools{justify-self:end;width:100%}.form-grid{grid-template-columns:minmax(13rem,1fr) minmax(16rem,1.6fr) auto auto}.control-form{grid-template-columns:12rem minmax(14rem,.8fr) minmax(14rem,.8fr) minmax(18rem,1.5fr) auto}.form-grid .button{width:auto}table{display:table;min-width:64rem;border-collapse:separate;border-spacing:0}thead{position:static;width:auto;height:auto;overflow:visible;clip-path:none;display:table-header-group}tbody{display:table-row-group}tr{display:table-row}th,td{display:table-cell;padding:var(--space-sm);border-block-end:var(--rule-thin)}th{background:var(--color-paper-2);color:var(--color-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600;white-space:nowrap}tbody tr{padding:0;border:0}tbody tr:last-child td{border-block-end:0}td::before{display:none}.row-actions{display:table-cell}.row-action-buttons{display:flex;gap:var(--space-xs)}.row-action-buttons .button{width:auto}.table-wrap{overflow:auto;scrollbar-width:thin;scrollbar-color:var(--color-rule) transparent}.group-name{white-space:nowrap}.qa-copy{max-width:28rem}}
    @media(min-width:80rem){main{padding-block-start:var(--space-2xl)}.admin-shell{gap:var(--space-xl)}.overview-bar{padding:var(--space-xl)}}
    @media(pointer:coarse){.button,.command-search-trigger,.section-index a,.site-footer a,.command-item{min-height:3rem}}
    @media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}*,*::before,*::after{animation-duration:150ms!important;animation-iteration-count:1!important;transition-duration:150ms!important}.brand,.button,.command-search-trigger,.section-index a,.command-item,.switch-track{transform:none!important}.spinner,.button[aria-busy="true"]::before{animation-duration:1.5s!important;animation-iteration-count:infinite!important}}
  </style>
</head>
<body>
  <div id="page">
    <header class="site-header">
      <div class="header-inner">
        <a class="brand" href="#overview" aria-label="QQ Bot 管理后台首页">
          <span class="brand-mark" aria-hidden="true">QB</span>
          <span class="brand-copy"><strong>QQ Bot</strong><span>Admin workbench</span></span>
        </a>
        <button id="command-search-trigger" class="command-search-trigger" type="button" aria-haspopup="dialog" aria-controls="command-dialog" aria-label="搜索管理命令，快捷键 Ctrl K 或 Command K" disabled>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-3.5-3.5"></path></svg>
          <span class="command-search-copy">搜索管理命令</span><kbd>Ctrl K</kbd>
        </button>
        <div class="header-actions"><button id="theme-toggle" class="button ghost" type="button" aria-label="切换颜色主题"><span class="theme-label">主题</span></button></div>
      </div>
    </header>
    <main>
      <section class="hero">
        <div><h1>Bot 操作台</h1><p>按群聊和任务直接操作；命令台保留给低频与高级管理。</p></div>
        <nav class="section-index" aria-label="后台功能导航"><a href="#overview">概况</a><a href="#groups">群聊</a><a href="#qa">问答</a><a id="plugins-nav" href="#plugins">插件</a><a id="settings-nav" href="#settings">系统</a><a href="#commands">高级命令</a><a id="permissions-nav" class="hidden" href="#permissions">权限预览</a></nav>
      </section>
      <section id="message" class="surface message"><div class="loading-copy"><span class="spinner" aria-hidden="true"></span><span>正在验证访问链接…</span></div></section>
      <div id="admin" class="admin-shell hidden">
        <aside id="permission-preview-banner" class="permission-preview-banner hidden"><span class="notice-mark" aria-hidden="true">!</span><div class="permission-preview-banner__copy"><strong id="permission-preview-title">权限预览</strong><span>当前仅展示目标角色可见内容，所有操作均为只读。</span></div><button id="permission-preview-exit" class="button secondary" type="button">退出预览</button></aside>
        <section id="overview" class="surface overview" data-view="overview">
          <div class="overview-bar">
            <div class="overview-copy"><h2>运行概况</h2><p>先确认连接和作用范围，再进入具体操作。</p></div>
            <div class="overview-status">
              <span id="bot-status" class="status-pill"><span class="status-dot" aria-hidden="true"></span><span id="bot-status-text">正在连接</span></span>
              <div class="overview-actions"><button id="refresh" class="button secondary" type="button">刷新状态</button><button id="logout" class="button danger" type="button">退出登录</button></div>
            </div>
          </div>
          <div class="stats" aria-label="Bot 运行指标">
            <div class="stat"><span class="stat-label">Bot 状态</span><strong id="stat-bot" class="stat-value">—</strong></div>
            <div class="stat"><span class="stat-label">当前加入群</span><strong id="stat-groups" class="stat-value">—</strong></div>
            <div class="stat"><span class="stat-label">已启用管理</span><strong id="stat-managed" class="stat-value">—</strong></div>
            <div id="stat-plugins-card" class="stat"><span class="stat-label">插件应用</span><strong id="stat-plugins" class="stat-value">—</strong></div>
          </div>
        </section>
        <section id="permissions" class="surface work-section hidden" data-view="permissions">
          <div class="section-heading"><div><h2>权限预览</h2><p>以其他管理角色查看后台的数据范围、入口和命令目录，用于验收权限配置。</p></div></div>
          <div class="field"><label for="permission-preview-group">普通管理/群主目标群</label><select id="permission-preview-group" class="input"></select><p class="field-help">普通管理和群主只预览所选群；超管预览不受此选项限制。</p></div>
          <div class="permission-preview-grid">
            <button class="permission-preview-card" data-preview-role="admin" data-index="01" type="button"><strong>普通管理</strong><span>查看群级成员操作、群问答和基础插件命令。</span></button>
            <button class="permission-preview-card" data-preview-role="group_owner" data-index="02" type="button"><strong>群主</strong><span>在普通管理基础上查看群配置与入群管理。</span></button>
            <button class="permission-preview-card" data-preview-role="super_admin" data-index="03" type="button"><strong>超管</strong><span>查看跨群管理、分组问答和高级命令。</span></button>
          </div>
          <p class="permission-preview-note">预览只返回目标角色权限范围内的信息；预览期间后端同时拒绝任何新增、修改、删除或命令执行。</p>
        </section>
        <section id="commands" class="surface work-section command-surface hidden" data-view="commands">
          <div class="section-heading"><div><h2>高级命令</h2><p>低频操作可从顶部搜索或命令模板开始；群级命令会自动补全目标群。</p></div></div>
          <form id="control-form" class="control-form">
            <div class="field"><label for="control-target">功能模块</label><select id="control-target" class="input"><option value="manager_suite">管理套件</option><option value="arknights_reminders">截止提醒</option><option value="operator_guess">猜干员</option><option value="prts_difficulty">PRTS 难度</option><option value="call_admin">管理召唤</option></select></div>
            <div id="control-group-field" class="field"><label id="control-group-label" for="control-group">目标群</label><select id="control-group" class="input"></select></div>
            <div class="field"><label for="control-template">命令模板</label><select id="control-template" class="input"></select></div>
            <div class="field"><label for="control-command">命令参数</label><input id="control-command" class="input" type="text" autocomplete="off" placeholder="状态" required aria-required="true"></div>
            <button id="control-run" class="button" type="submit">执行</button>
          </form>
          <pre id="control-result" class="control-result" role="status">尚未执行管理操作。</pre>
          <details class="config-preview"><summary>查看完整命令目录</summary><pre id="control-catalog"></pre></details>
        </section>
        <section id="groups" class="surface work-section hidden" data-view="groups">
          <div class="section-heading">
            <div><h2 id="groups-title">群聊与插件开关</h2><p id="groups-description">群总开关和一方插件开关即时生效；专用管理群不作为受管群。</p></div>
            <div class="section-tools"><div class="field"><label for="group-search">筛选群聊</label><input id="group-search" class="input" type="search" autocomplete="off" placeholder="群名、群号或别名"></div><label id="group-show-unjoined-field" class="filter-option"><input id="group-show-unjoined" type="checkbox">显示未加入的预设群</label></div>
          </div>
          <div class="table-shell"><div class="table-wrap"><table><thead id="groups-head"></thead><tbody id="groups-body"></tbody></table></div><div id="groups-empty" class="empty hidden">未找到匹配群聊。调整筛选条件。</div></div>
        </section>
        <section id="qa" class="surface work-section hidden" data-view="qa">
          <div class="section-heading">
            <div><h2>问答管理</h2><p>先选择作用域，再在列表中新增或编辑文字、图片及其排列顺序。</p></div>
            <div class="section-tools-row"><div class="field"><label for="qa-scope">问答作用域</label><select id="qa-scope" class="input"></select></div><button id="qa-create" class="button" type="button">新增问答</button></div>
          </div>
          <form id="qa-permission-form" class="form-grid qa-permission hidden">
            <div class="field"><label for="qa-access-mode">触发权限</label><select id="qa-access-mode" class="input"><option value="all">全员</option><option value="manager">仅管理</option><option value="disabled">关闭</option></select></div>
            <div class="field"><label for="qa-restricted-message">拦截提示</label><input id="qa-restricted-message" class="input" type="text" maxlength="1000" placeholder="仅管理可用。"></div>
            <button id="qa-permission-save" class="button secondary" type="submit">保存权限</button>
          </form>
          <div class="table-shell"><div class="table-wrap"><table><thead><tr><th>ID</th><th>匹配</th><th>问题</th><th>答案</th><th>图片</th><th>更新时间</th><th>操作</th></tr></thead><tbody id="qa-body"></tbody></table></div><div id="qa-empty" class="empty hidden">当前作用域没有问答规则，可在上方新增第一条。</div></div>
        </section>
        <section id="plugins" class="surface work-section hidden" data-view="plugins">
          <div class="section-heading"><div><h2>插件应用情况</h2><p>查看全部一方插件的版本、加载状态和当前启用群；逐群开关在“群聊与插件开关”中调整。</p></div></div>
          <div id="plugin-cards" class="plugin-grid"></div>
        </section>
        <section id="settings" class="surface work-section hidden" data-view="settings">
          <div class="section-heading"><div><h2>运行时配置</h2><p>填写完整配置名。敏感连接信息仍只允许通过部署环境配置。</p></div></div>
          <form id="config-form" class="form-grid">
            <div class="field"><label for="config-name">配置项</label><input id="config-name" class="input" type="text" autocomplete="off" placeholder="manager.message_retention_days" required aria-required="true"></div>
            <div class="field"><label for="config-value">配置值</label><input id="config-value" class="input" type="text" autocomplete="off" placeholder="30"></div>
            <button id="config-save" class="button" type="submit">保存设置</button><button id="config-reset" class="button secondary" type="button">恢复默认</button>
          </form>
          <p id="config-result" class="config-result" role="status"></p>
          <details class="config-preview"><summary>查看当前全部配置</summary><pre id="runtime-config"></pre></details>
          <details class="config-preview"><summary>诊断：管理套件数据</summary><pre id="manager-snapshot">进入系统页后加载。</pre></details>
          <details class="config-preview"><summary>诊断：其他插件数据</summary><pre id="plugin-snapshot">进入系统页后加载。</pre></details>
        </section>
        <aside class="security-note hidden" data-view="settings"><span class="notice-mark" aria-hidden="true">i</span><span>命令执行继续使用当前权限、审计和超时机制；退出后需重新向 Bot 获取一次性链接。</span></aside>
      </div>
    </main>
    <footer class="site-footer"><div class="site-footer__inner"><span>一次性链接 · HttpOnly 会话 · 操作留痕</span><nav class="site-footer__links" aria-label="文档与网站备案信息"><a href="/docs">使用文档</a><!-- PUBLIC_FILING_LINKS --></nav></div></footer>
  </div>
  <dialog id="command-dialog" class="command-dialog" aria-labelledby="command-dialog-title">
    <h2 id="command-dialog-title" class="sr-only">搜索管理命令</h2>
    <div class="command-dialog__head"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-3.5-3.5"></path></svg><input id="command-search" class="command-dialog__input" type="search" autocomplete="off" placeholder="输入命令或用途" aria-label="搜索管理命令" aria-controls="command-results"><button id="command-close" class="button ghost" type="button">关闭</button></div>
    <div id="command-result-count" class="sr-only" aria-live="polite"></div>
    <div id="command-results" class="command-results" role="listbox" aria-label="管理命令搜索结果"></div>
    <div class="command-dialog__foot"><span><kbd>↑</kbd><kbd>↓</kbd> 选择</span><span><kbd>Enter</kbd> 填入</span><span><kbd>Esc</kbd> 关闭</span></div>
  </dialog>
  <dialog id="confirm-dialog" aria-labelledby="confirm-title" aria-describedby="confirm-text">
    <div class="dialog-body"><span class="dialog-icon" aria-hidden="true">!</span><h2 id="confirm-title">确认操作</h2><p id="confirm-text"></p></div>
    <div class="dialog-actions"><button id="confirm-cancel" class="button secondary" type="button">取消</button><button id="confirm-accept" class="button" type="button">确认</button></div>
  </dialog>
  <dialog id="member-drawer" class="drawer" aria-labelledby="member-drawer-title">
    <form id="member-action-form" class="drawer-shell">
      <div class="drawer-head"><div><h2 id="member-drawer-title">成员操作</h2><p id="member-drawer-group"></p></div><button id="member-drawer-close" class="button ghost" type="button">关闭</button></div>
      <div class="drawer-body">
        <div class="field"><label for="member-targets">目标 QQ 号</label><input id="member-targets" class="input" type="text" inputmode="numeric" autocomplete="off" placeholder="123456，多个用英文逗号分隔" required><p class="field-help">支持单个或批量 QQ 号；重复目标会被拒绝。</p></div>
        <div class="field"><label for="member-action">操作</label><select id="member-action" class="input"><option value="mute">禁言</option><option value="unmute">解除禁言</option><option value="warn">警告</option><option value="kick">踢出群聊</option></select></div>
        <div id="member-minutes-field" class="field"><label for="member-minutes">禁言分钟数</label><input id="member-minutes" class="input" type="number" min="1" max="43200" value="10"></div>
        <div id="member-reason-field" class="field hidden"><label for="member-reason">警告原因（可选）</label><input id="member-reason" class="input" type="text" maxlength="500" placeholder="广告、刷屏等"></div>
      </div>
      <div class="drawer-actions"><button id="member-action-submit" class="button" type="submit">执行操作</button></div>
    </form>
  </dialog>
  <dialog id="group-settings-drawer" class="drawer" aria-labelledby="group-settings-title">
    <div class="drawer-shell">
      <div class="drawer-head"><div><h2 id="group-settings-title">群配置</h2><p id="group-settings-group"></p></div><button id="group-settings-close" class="button ghost" type="button">关闭</button></div>
      <div class="drawer-body group-settings-body">
        <div class="group-settings-overview"><span class="group-settings-overview__label">当前群概览</span><div id="group-settings-summary" class="drawer-summary"></div></div>
        <div class="group-settings-grid">
          <form id="group-welcome-form" class="group-setting-card"><div class="group-setting-card__head"><span class="group-setting-card__mark" aria-hidden="true">01</span><div class="group-setting-card__copy"><h3>欢迎语</h3><p>控制新成员入群时发送的欢迎消息。</p></div></div><div class="field"><label for="group-welcome-mode">发送方式</label><select id="group-welcome-mode" class="input"><option value="关">关闭</option><option value="开">开启</option><option value="继承">继承分组</option><option value="text">自定义文本</option></select></div><div id="group-welcome-text-field" class="field hidden"><label for="group-welcome-text">欢迎语文本</label><textarea id="group-welcome-text" class="input textarea" maxlength="2000"></textarea></div><button id="group-welcome-save" class="button secondary" type="submit">保存欢迎语</button></form>
          <form id="group-verification-form" class="group-setting-card"><div class="group-setting-card__head"><span class="group-setting-card__mark" aria-hidden="true">02</span><div class="group-setting-card__copy"><h3>入群验证</h3><p>选择验证渠道，并限制新成员作答时间。</p></div></div><div class="field"><label for="group-verification-mode">验证方式</label><select id="group-verification-mode" class="input"><option value="群聊">群聊验证</option><option value="私聊">私聊验证</option><option value="关">关闭验证</option></select></div><div id="group-verification-minutes-field" class="field"><label for="group-verification-minutes">超时分钟数</label><input id="group-verification-minutes" class="input" type="number" min="1" value="10"></div><button id="group-verification-save" class="button secondary" type="submit">保存验证设置</button></form>
          <form id="group-cleanup-form" class="group-setting-card"><div class="group-setting-card__head"><span class="group-setting-card__mark" aria-hidden="true">03</span><div class="group-setting-card__copy"><h3>自动清理</h3><p>按活跃时间与成员等级定期清理群成员。</p></div></div><div class="field"><label for="group-cleanup-mode">清理状态</label><select id="group-cleanup-mode" class="input"><option value="关">关闭</option><option value="开">开启</option></select></div><div id="group-cleanup-options" class="form-grid hidden"><div class="field"><label for="group-cleanup-days">未发言天数</label><input id="group-cleanup-days" class="input" type="number" min="1" value="30"></div><div class="field"><label for="group-cleanup-level">最高等级</label><input id="group-cleanup-level" class="input" type="number" min="0" value="5"></div></div><button id="group-cleanup-save" class="button secondary" type="submit">保存清理设置</button></form>
          <form id="group-lock-form" class="group-setting-card group-setting-card--danger"><div class="group-setting-card__head"><span class="group-setting-card__mark" aria-hidden="true">04</span><div class="group-setting-card__copy"><h3>全员禁言</h3><p>临时限制群内发言，可随时提前解除。</p></div></div><div class="group-lock-controls"><div class="field"><label for="group-lock-minutes">锁群分钟数</label><input id="group-lock-minutes" class="input" type="number" min="1" value="10"></div><div class="group-setting-actions"><button id="group-lock" class="button danger" type="submit">锁群</button><button id="group-unlock" class="button secondary" type="button">解除锁群</button></div></div></form>
        </div>
      </div>
      <div class="drawer-actions"><button id="group-settings-done" class="button" type="button">完成</button></div>
    </div>
  </dialog>
  <dialog id="qa-editor" class="drawer" aria-labelledby="qa-editor-title">
    <form id="qa-form" class="drawer-shell">
      <div class="drawer-head"><div><h2 id="qa-editor-title">新增问答</h2><p id="qa-editor-scope"></p></div><button id="qa-editor-close" class="button ghost" type="button">关闭</button></div>
      <div class="drawer-body">
        <input id="qa-id" type="hidden">
        <div class="field"><label for="qa-match-mode">匹配方式</label><select id="qa-match-mode" class="input"><option value="exact">精确</option><option value="fuzzy">模糊</option><option value="regex">正则</option></select></div>
        <div class="field"><label for="qa-question">问题</label><input id="qa-question" class="input" type="text" autocomplete="off" placeholder="群规是什么" required aria-required="true"></div>
        <div class="field"><span class="qa-field-label">答案内容</span><div id="qa-content-editor" class="qa-content-editor" aria-live="polite"></div><div class="qa-content-toolbar"><button id="qa-add-text" class="button secondary" type="button">添加文字</button><label class="button secondary qa-upload-button" for="qa-image-input">上传图片</label><input id="qa-image-input" class="sr-only" type="file" accept="image/*" multiple></div><p id="qa-content-help" class="field-help">答案至少包含一段文字或一张图片。</p></div>
      </div>
      <div class="drawer-actions"><button id="qa-cancel" class="button secondary" type="button">取消</button><button id="qa-save" class="button" type="submit">新增规则</button></div>
    </form>
  </dialog>
  <div id="toast-region" class="toasts" aria-live="polite" aria-atomic="true"></div>
</body>
</html>
"""

ADMIN_JAVASCRIPT = r"""
const $ = id => document.getElementById(id);
const moduleLabels = {
  manager_suite: "管理套件",
  arknights_reminders: "截止提醒",
  operator_guess: "猜干员",
  prts_difficulty: "PRTS 难度",
  call_admin: "管理召唤",
};
const permissionRoleLabels = {
  admin: "普通管理",
  group_owner: "群主",
  super_admin: "超管",
};
const viewNames = new Set([
  "overview",
  "groups",
  "qa",
  "plugins",
  "settings",
  "commands",
  "permissions",
]);
const directConfirmationWords = new Set([
  "撤回",
  "禁言",
  "踢",
  "拉黑",
  "设管",
  "撤管",
  "警告",
  "撤警",
  "违禁词",
  "白名单",
  "锁群",
  "解锁群",
  "自动清理",
  "入群验证",
  "头衔申请",
  "欢迎",
  "风控强度",
  "问答",
  "解黑",
  "全局问答",
  "全局违禁词",
  "全局同步",
  "全局解锁",
  "全局欢迎",
  "群别名",
  "管理分组",
  "配置",
  "更新插件",
  "重启插件",
]);
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const numberFormat = new Intl.NumberFormat("zh-CN");
const roleRanks = {member: 0, admin: 1, group_owner: 2, super_admin: 3, owner: 4};
const metricValues = {};
let capabilities = {};
let managerState = null;
let activeGroup = null;
let qaEntries = [];
let qaBlocks = [];
let qaLimits = {max_images: 3, max_image_bytes: 10 * 1024 * 1024};
let controlCatalog = {};
let commandMatches = [];
let commandIndex = 0;
let commandFocusTarget = null;
let controlLoaded = false;
let controlLoading = null;
let qaRequestId = 0;
let qaLoaded = false;
let qaDirty = false;
let lastQaScope = "";
let permissionPreviewRole = "";
let permissionPreviewGroupId = "";

function permissionPreviewPath(path) {
  if (
    !permissionPreviewRole
    || path === "/api/session"
    || path === "/api/logout"
  ) return path;
  const url = new URL(path, location.origin);
  url.searchParams.set("preview_role", permissionPreviewRole);
  if (permissionPreviewRole !== "super_admin" && permissionPreviewGroupId) {
    url.searchParams.set("preview_group_id", permissionPreviewGroupId);
  }
  return `${url.pathname}${url.search}`;
}

async function api(path, options = {}) {
  const controller = new AbortController();
  const formData = options.body instanceof FormData;
  const timeout = setTimeout(() => controller.abort(), formData ? 60000 : 15000);
  options.headers = {
    ...(formData ? {} : {"Content-Type": "application/json"}),
    ...(options.headers || {}),
  };
  options.signal = controller.signal;
  try {
    const response = await fetch(permissionPreviewPath(path), options);
    let data = {};
    try {
      data = await response.json();
    } catch {}
    if (!response.ok) {
      throw new Error(data.error || `请求失败 (${response.status})`);
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") {
      throw new Error(formData
        ? "图片上传超时。检查网络后重试。"
        : "请求超时。确认 Bot 已完成重启，再重新获取管理后台链接。");
    }
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function node(tag, text, className) {
  const value = document.createElement(tag);
  if (text !== undefined) value.textContent = text;
  if (className) value.className = className;
  return value;
}

async function exchange() {
  const hash = new URLSearchParams(location.hash.slice(1));
  const token = hash.get("token");
  if (!token) return false;
  await api("/api/session", {
    method: "POST",
    body: JSON.stringify({token}),
  });
  history.replaceState(null, "", location.pathname);
  return true;
}

function toast(message, type = "error") {
  const titles = {
    success: "操作成功",
    error: "操作未完成",
    info: "操作提示",
  };
  const item = node("div", undefined, `toast ${type}`);
  const copy = node("div", undefined, "toast-copy");
  copy.append(
    node("strong", titles[type] || titles.info),
    node("span", message),
  );
  if (type === "error") item.setAttribute("role", "alert");
  item.appendChild(copy);
  $("toast-region").appendChild(item);
  setTimeout(() => item.remove(), type === "error" ? 7000 : 3600);
}

function setBusy(button, busy) {
  button.disabled = busy;
  button.setAttribute("aria-busy", String(busy));
}

function confirmAction(message) {
  const dialog = $("confirm-dialog");
  if (typeof dialog.showModal !== "function") {
    return Promise.resolve(confirm(message));
  }
  $("confirm-text").textContent = message;
  $("page").inert = true;
  return new Promise(resolve => {
    let settled = false;
    const finish = value => {
      if (settled) return;
      settled = true;
      dialog.removeEventListener("close", closed);
      $("page").inert = false;
      if (dialog.open) dialog.close();
      resolve(value);
    };
    const closed = () => finish(false);
    $("confirm-cancel").onclick = () => finish(false);
    $("confirm-accept").onclick = () => finish(true);
    dialog.addEventListener("close", closed, {once: true});
    dialog.showModal();
  });
}

function currentView() {
  const name = location.hash.slice(1);
  return viewNames.has(name) ? name : "overview";
}

function viewAllowed(view) {
  if (view === "plugins") return Boolean(capabilities.plugin_overview);
  if (view === "settings") return Boolean(capabilities.runtime_config);
  if (view === "permissions") return Boolean(capabilities.permission_preview);
  return true;
}

async function activateView() {
  const requestedView = currentView();
  const view = viewAllowed(requestedView) ? requestedView : "overview";
  if (view !== requestedView) history.replaceState(null, "", "#overview");
  document.querySelectorAll("[data-view]").forEach(element => {
    element.classList.toggle("hidden", element.dataset.view !== view);
  });
  document.querySelectorAll(".section-index a").forEach(link => {
    if (link.getAttribute("href") === `#${view}`) {
      link.setAttribute("aria-current", "page");
    } else {
      link.removeAttribute("aria-current");
    }
  });
  if (view === "qa" && !qaLoaded) await loadQa();
  if (view === "commands" || view === "settings") {
    await ensureControlState();
  }
}

async function change(path, payload, successMessage) {
  await api(path, {
    method: "POST",
    body: JSON.stringify(payload),
  });
  toast(successMessage, "success");
  try {
    await loadState();
  } catch (error) {
    toast(`操作已生效，但刷新状态失败：${error.message}`);
  }
}

function checkbox(checked, disabled, onchange, label) {
  const control = node("label", undefined, "switch");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = checked;
  input.disabled = disabled;
  input.setAttribute("aria-label", label);
  input.addEventListener("change", async () => {
    const requested = input.checked;
    input.disabled = true;
    control.dataset.state = "loading";
    try {
      await onchange(requested);
    } catch (error) {
      input.checked = !requested;
      toast(error.message);
    } finally {
      input.disabled = false;
      delete control.dataset.state;
    }
  });
  control.append(input, node("span", undefined, "switch-track"));
  return control;
}

function applyGroupFilter() {
  const query = $("group-search").value.trim().toLocaleLowerCase();
  const showUnjoined = $("group-show-unjoined").checked;
  let visible = 0;
  $("groups-body").querySelectorAll("tr").forEach(row => {
    const match = (showUnjoined || row.dataset.joined === "true")
      && (!query || row.dataset.search.includes(query));
    row.classList.toggle("hidden", !match);
    if (match) visible++;
  });
  $("groups-empty").classList.toggle("hidden", visible !== 0);
}

function joinedGroups(state) {
  return state.groups.filter(group => group.joined);
}

function roleAllows(actual, minimum) {
  return (roleRanks[actual] ?? -1) >= roleRanks[minimum];
}

function managedJoinedGroups(state) {
  return joinedGroups(state).filter(
    group => group.managed && !group.management_group,
  );
}

function populatePermissionPreviewGroups(state) {
  if (!capabilities.permission_preview) return;
  const select = $("permission-preview-group");
  const previous = permissionPreviewGroupId || select.value;
  select.replaceChildren();
  managedJoinedGroups(state).forEach(group => {
    const option = node(
      "option",
      `${group.name || group.alias || "未命名群"} · ${group.id}`,
    );
    option.value = String(group.id);
    select.appendChild(option);
  });
  if ([...select.options].some(option => option.value === previous)) {
    select.value = previous;
  }
  select.disabled = !select.options.length;
  permissionPreviewGroupId = select.value;
}

function renderPlugins(state) {
  const cards = $("plugin-cards");
  const joinedGroupIds = new Set(joinedGroups(state).map(group => group.id));
  cards.replaceChildren();
  state.plugins.forEach(plugin => {
    const enabledGroupIds = plugin.enabled_group_ids.filter(
      groupId => joinedGroupIds.has(groupId),
    );
    const card = node("article", undefined, "plugin-card");
    const head = node("div", undefined, "plugin-card-head");
    const title = node("h3", plugin.label);
    const status = node(
      "span",
      plugin.loaded ? "已加载" : "未加载",
      `badge ${plugin.loaded ? "online" : "offline"}`,
    );
    const meta = node("div", undefined, "plugin-meta");
    head.append(title, status);
    meta.append(
      node("span", `v${plugin.version}`, "badge"),
      node("span", `启用 ${enabledGroupIds.length} 群`, "badge"),
    );
    card.append(
      head,
      node("p", plugin.description || "暂无插件说明"),
      meta,
      node(
        "div",
        enabledGroupIds.length
          ? `群号：${enabledGroupIds.join("、")}`
          : "尚未在受管群启用",
        "plugin-groups",
      ),
    );
    cards.appendChild(card);
  });
}

function populateQaScopes(state) {
  const select = $("qa-scope");
  const previous = select.value;
  select.replaceChildren();
  managedJoinedGroups(state).forEach(group => {
    const option = node(
      "option",
      `群问答 · ${group.name || group.alias || group.id} (${group.id})`,
    );
    option.value = `group:${group.id}`;
    select.appendChild(option);
  });
  state.management_groups.forEach(group => {
    const option = node(
      "option",
      `分组问答 · ${group.name}${group.primary ? "（主分组）" : ""}`,
    );
    option.value = `management_group:${group.id}`;
    select.appendChild(option);
  });
  if ([...select.options].some(option => option.value === previous)) {
    select.value = previous;
  }
  select.disabled = !select.options.length;
  $("qa-create").disabled = select.disabled;
  lastQaScope = select.value;
}

function qaScope() {
  const value = $("qa-scope").value;
  if (!value) return null;
  const [scope_type, scope_id] = value.split(":");
  return {scope_type, scope_id: Number(scope_id)};
}

function releaseQaBlock(block) {
  if (block?.previewUrl) URL.revokeObjectURL(block.previewUrl);
}

function renderQaBlocks() {
  const editor = $("qa-content-editor");
  editor.replaceChildren();
  if (!qaBlocks.length) {
    editor.appendChild(
      node("div", "暂无答案内容。添加文字或上传图片。", "qa-content-empty"),
    );
    return;
  }
  qaBlocks.forEach((block, index) => {
    const card = node("div", undefined, "qa-block");
    const head = node("div", undefined, "qa-block__head");
    const actions = node("div", undefined, "qa-block__actions");
    const up = node("button", "↑", "button ghost");
    const down = node("button", "↓", "button ghost");
    const remove = node("button", "删除", "button ghost");
    up.type = down.type = remove.type = "button";
    up.title = "上移";
    down.title = "下移";
    up.disabled = index === 0;
    down.disabled = index === qaBlocks.length - 1;
    up.addEventListener("click", () => moveQaBlock(index, -1));
    down.addEventListener("click", () => moveQaBlock(index, 1));
    remove.addEventListener("click", () => {
      releaseQaBlock(block);
      qaBlocks.splice(index, 1);
      qaDirty = true;
      renderQaBlocks();
    });
    actions.append(up, down, remove);
    head.append(
      node("span", block.type === "text" ? "文字" : "图片", "qa-block__type"),
      actions,
    );
    card.appendChild(head);
    if (block.type === "text") {
      const textarea = node("textarea", undefined, "input textarea");
      textarea.value = block.text || "";
      textarea.placeholder = "输入这一段答案文字";
      textarea.addEventListener("input", event => {
        block.text = event.target.value;
        qaDirty = true;
      });
      card.appendChild(textarea);
    } else {
      const image = document.createElement("img");
      image.alt = "问答答案图片预览";
      image.src = block.previewUrl || permissionPreviewPath(
        `/api/qa/${$("qa-id").value}/images/${encodeURIComponent(block.filename)}`,
      );
      card.appendChild(image);
    }
    editor.appendChild(card);
  });
}

function moveQaBlock(index, offset) {
  const target = index + offset;
  if (target < 0 || target >= qaBlocks.length) return;
  [qaBlocks[index], qaBlocks[target]] = [qaBlocks[target], qaBlocks[index]];
  qaDirty = true;
  renderQaBlocks();
}

function resetQaForm() {
  qaBlocks.forEach(releaseQaBlock);
  qaBlocks = [];
  $("qa-id").value = "";
  $("qa-match-mode").value = "exact";
  $("qa-question").value = "";
  $("qa-image-input").value = "";
  $("qa-save").textContent = "新增规则";
  renderQaBlocks();
  qaDirty = false;
}

function openQaEditor(id = null) {
  const scope = $("qa-scope").selectedOptions[0];
  if (!scope) return;
  resetQaForm();
  const entry = id === null
    ? null
    : qaEntries.find(item => item.id === id);
  if (id !== null && !entry) return;
  if (entry) {
    $("qa-id").value = entry.id;
    $("qa-match-mode").value = entry.match_mode;
    $("qa-question").value = entry.question;
    qaBlocks = (entry.answer_content || []).map(block => ({...block}));
    $("qa-save").textContent = "保存修改";
    $("qa-editor-title").textContent = `编辑问答 #${entry.id}`;
  } else {
    qaBlocks = [{type: "text", text: ""}];
    $("qa-editor-title").textContent = "新增问答";
  }
  renderQaBlocks();
  $("qa-editor-scope").textContent = scope.textContent;
  $("qa-editor").showModal();
  $("qa-question").focus();
}

async function closeQaEditor() {
  const dialog = $("qa-editor");
  if (!dialog.open) return;
  if (qaDirty && !await confirmAction("尚有未保存的问答内容，确认关闭？")) {
    return;
  }
  qaDirty = false;
  dialog.close();
}

function renderQa(data) {
  qaEntries = data.entries;
  if (data.limits) qaLimits = data.limits;
  $("qa-content-help").textContent = (
    `答案至少包含一段文字或一张图片；最多 ${qaLimits.max_images} 张图片，`
    + `单张不超过 ${Math.ceil(qaLimits.max_image_bytes / 1024 / 1024)} MB。`
  );
  const body = $("qa-body");
  const labels = ["ID", "匹配", "问题", "答案", "图片", "更新时间", "操作"];
  body.replaceChildren();
  data.entries.forEach(entry => {
    const row = document.createElement("tr");
    const actions = node("td", undefined, "row-actions");
    const actionButtons = node("div", undefined, "row-action-buttons");
    const edit = node("button", "编辑", "button secondary");
    const remove = node("button", "删除", "button danger");
    const cells = [
      node("td", String(entry.id)),
      node(
        "td",
        {exact: "精确", fuzzy: "模糊", regex: "正则"}[entry.match_mode]
          || entry.match_mode,
      ),
      node("td", entry.question, "qa-copy"),
      node("td", entry.answer_text || "（仅图片）", "qa-copy"),
      node("td", String(entry.image_count)),
      node("td", new Date(entry.updated_at * 1000).toLocaleString()),
      actions,
    ];
    edit.type = remove.type = "button";
    edit.addEventListener("click", () => openQaEditor(entry.id));
    remove.addEventListener("click", () => deleteQa(entry, remove));
    actionButtons.append(edit, remove);
    actions.appendChild(actionButtons);
    cells.forEach((cell, index) => {
      cell.dataset.label = labels[index];
      row.appendChild(cell);
    });
    body.appendChild(row);
  });
  $("qa-empty").classList.toggle("hidden", data.entries.length !== 0);
  const permission = $("qa-permission-form");
  permission.classList.toggle(
    "hidden",
    !data.setting || !capabilities.qa_permission,
  );
  if (data.setting) {
    $("qa-access-mode").value = data.setting.access_mode;
    $("qa-restricted-message").value = data.setting.restricted_message;
    updateQaPermissionFields();
  }
}

function updateQaPermissionFields() {
  const restricted = $("qa-restricted-message");
  const managerOnly = $("qa-access-mode").value === "manager";
  restricted.disabled = !managerOnly;
  if (!managerOnly) restricted.value = "";
}

function renderQaLoading() {
  const row = document.createElement("tr");
  const cell = node("td", "正在加载当前作用域问答…");
  row.className = "table-loading";
  cell.colSpan = 7;
  cell.dataset.label = "状态";
  row.appendChild(cell);
  $("qa-body").replaceChildren(row);
  $("qa-empty").classList.add("hidden");
}

async function loadQa() {
  const scope = qaScope();
  const requestId = ++qaRequestId;
  if (!scope) {
    renderQa({entries: [], setting: null});
    qaLoaded = true;
    return;
  }
  renderQaLoading();
  $("qa-body").setAttribute("aria-busy", "true");
  try {
    const data = await api(`/api/qa?${new URLSearchParams(scope)}`);
    if (requestId !== qaRequestId) return;
    renderQa(data);
    qaLoaded = true;
  } catch (error) {
    if (requestId !== qaRequestId) return;
    renderQa({entries: [], setting: null});
    toast(error.message);
  } finally {
    if (requestId === qaRequestId) {
      $("qa-body").removeAttribute("aria-busy");
    }
  }
}

async function deleteQa(entry, button) {
  if (!await confirmAction(`删除问答 #${entry.id}？`)) return;
  const scope = qaScope();
  setBusy(button, true);
  try {
    await api(`/api/qa/${entry.id}`, {
      method: "DELETE",
      body: JSON.stringify(scope),
    });
    toast(`问答 #${entry.id} 已删除。`, "success");
    await loadQa();
  } catch (error) {
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
}

function resultText(value) {
  return typeof value === "string"
    ? value
    : JSON.stringify(value, null, 2);
}

function catalogCommands() {
  return Object.entries(controlCatalog).flatMap(([target, items]) =>
    items.map((item, catalogIndex) => ({
      ...item,
      target,
      catalogIndex,
      label: moduleLabels[target] || target,
    })),
  );
}

function updateCommandIndex(next) {
  const items = [...$("command-results").querySelectorAll(".command-item")];
  if (!items.length) return;
  commandIndex = (next + items.length) % items.length;
  items.forEach((item, index) => {
    const active = index === commandIndex;
    item.classList.toggle("is-active", active);
    item.setAttribute("aria-selected", String(active));
  });
  items[commandIndex].scrollIntoView({block: "nearest"});
}

function renderCommandSearch() {
  const query = $("command-search").value.trim().toLocaleLowerCase();
  const results = $("command-results");
  commandMatches = catalogCommands().filter(item =>
    !query
    || `${item.usage} ${item.description} ${item.label}`
      .toLocaleLowerCase()
      .includes(query),
  );
  commandIndex = 0;
  results.replaceChildren();
  let currentTarget = "";
  commandMatches.forEach((item, index) => {
    if (item.target !== currentTarget) {
      currentTarget = item.target;
      results.appendChild(node("div", item.label, "command-group"));
    }
    const option = node("button", undefined, "command-item");
    option.type = "button";
    option.setAttribute("role", "option");
    option.append(
      node("strong", item.usage),
      node("span", `${item.label} · ${item.description}`),
    );
    option.addEventListener("click", () => chooseCommand(index));
    results.appendChild(option);
  });
  if (!commandMatches.length) {
    results.appendChild(
      node(
        "div",
        "没有匹配命令。可改用模块或动作名称搜索。",
        "command-empty",
      ),
    );
  }
  $("command-result-count").textContent =
    `找到 ${commandMatches.length} 条命令`;
  updateCommandIndex(0);
}

async function openCommandSearch() {
  const dialog = $("command-dialog");
  const trigger = $("command-search-trigger");
  if (trigger.disabled || dialog.open) return;
  setBusy(trigger, true);
  const ready = await ensureControlState();
  setBusy(trigger, false);
  if (!ready || !catalogCommands().length) return;
  $("page").inert = true;
  dialog.showModal();
  $("command-search").value = "";
  renderCommandSearch();
  $("command-search").focus();
}

function closeCommandSearch(focusTarget = null) {
  commandFocusTarget = focusTarget;
  const dialog = $("command-dialog");
  if (dialog.open) dialog.close();
}

function chooseCommand(index) {
  const item = commandMatches[index];
  if (!item) return;
  $("control-target").value = item.target;
  $("control-command").value = "";
  populateControlTemplates();
  $("control-template").value = String(item.catalogIndex);
  $("control-command").value = item.usage;
  updateControlGroupField();
  location.hash = "commands";
  closeCommandSearch($("control-command"));
}

function selectedControlItem() {
  const target = $("control-target").value;
  const index = Number($("control-template").value);
  return (controlCatalog[target] || [])[index] || null;
}

function populateControlTemplates() {
  const target = $("control-target").value;
  const select = $("control-template");
  const items = controlCatalog[target] || [];
  select.replaceChildren();
  items.forEach((item, index) => {
    const scope = target === "manager_suite"
      ? `${item.scope === "group" && !item.direct_management_entry ? "群" : "全局"} · `
      : "";
    const option = node("option", `${scope}${item.usage}`);
    option.value = String(index);
    select.appendChild(option);
  });
  if (select.options.length && !$("control-command").value) {
    $("control-command").value = items[Number(select.value)]?.usage || "";
  }
  updateControlGroupField();
}

function populateControlGroups(state) {
  const select = $("control-group");
  const previous = select.value;
  select.replaceChildren(new Option("选择目标群", ""));
  managedJoinedGroups(state).forEach(group => {
    select.appendChild(
      new Option(
        `${group.name || group.alias || "未命名群"} · ${group.id}`,
        String(group.id),
      ),
    );
  });
  if ([...select.options].some(option => option.value === previous)) {
    select.value = previous;
  }
}

function updateControlGroupField() {
  const target = $("control-target").value;
  const item = selectedControlItem();
  const managerGroup =
    target === "manager_suite"
    && item?.scope === "group"
    && !item?.direct_management_entry;
  const visible = managerGroup || target === "operator_guess";
  $("control-group-field").classList.toggle("hidden", !visible);
  $("control-group").required = managerGroup || target === "operator_guess";
  $("control-group-label").textContent = managerGroup
    ? "目标群"
    : "目标群（部分命令需要）";
}

function buildControlCommand(item, command) {
  if (
    $("control-target").value !== "manager_suite"
    || item?.scope !== "group"
    || item?.direct_management_entry
  ) {
    return command;
  }
  const groupId = $("control-group").value;
  if (!groupId) throw new Error("选择目标群后重试。");
  return command.startsWith(`${groupId} `)
    ? command
    : `${groupId} ${command}`;
}

function needsDirectConfirmation(item, command) {
  const target = $("control-target").value;
  if (item?.confirmation) return false;
  if (target === "manager_suite") {
    return directConfirmationWords.has(item?.word);
  }
  if (target === "arknights_reminders") {
    return !/^(提醒管理 )?(状态|候选)(?: |$)/.test(command);
  }
  if (target === "operator_guess") {
    return !/^(状态|排行|别名 查看)(?: |$)/.test(command);
  }
  return command !== "状态";
}

async function executeControl({
  target,
  command,
  groupId = null,
  button = null,
  confirmMessage = "",
  successMessage = "操作已完成。",
  resultElement = null,
}) {
  if (confirmMessage && !await confirmAction(confirmMessage)) return null;
  if (button) setBusy(button, true);
  try {
    let data = await api("/api/control-command", {
      method: "POST",
      body: JSON.stringify({
        target,
        command,
        group_id: groupId ? Number(groupId) : null,
        confirmed: true,
      }),
    });
    if (resultElement) resultElement.textContent = resultText(data.result);
    if (data.confirmation_required) {
      const confirmed = await confirmAction(
        `${resultText(data.result)}\n\n确认继续执行？`,
      );
      if (!confirmed) {
        await api("/api/control-confirm", {
          method: "POST",
          body: JSON.stringify({
            target: data.confirmation_target,
            confirmed: false,
          }),
        });
        if (resultElement) resultElement.textContent = "已取消最终操作。";
        toast("已取消最终操作。", "info");
        return null;
      }
      data = await api("/api/control-confirm", {
        method: "POST",
        body: JSON.stringify({
          target: data.confirmation_target,
          confirmed: true,
        }),
      });
      if (resultElement) resultElement.textContent = resultText(data.result);
    }
    toast(successMessage, "success");
    return data;
  } catch (error) {
    if (resultElement) resultElement.textContent = error.message;
    toast(error.message);
    return null;
  } finally {
    if (button) setBusy(button, false);
  }
}

function renderControlState(data) {
  controlCatalog = data.commands || {};
  managerState = data.manager || null;
  const targetOptions = [...$("control-target").options];
  targetOptions.forEach(option => {
    option.disabled = !(controlCatalog[option.value] || []).length;
  });
  if ($("control-target").selectedOptions[0]?.disabled) {
    const available = targetOptions.find(option => !option.disabled);
    if (available) $("control-target").value = available.value;
  }
  populateControlTemplates();
  $("control-catalog").textContent = Object.entries(controlCatalog)
    .map(([target, items]) =>
      `【${moduleLabels[target] || target}】\n`
      + items
        .map(item => `${item.usage}｜${item.description}`)
        .join("\n"),
    )
    .join("\n\n");
  $("manager-snapshot").textContent = JSON.stringify(data.manager, null, 2);
  $("plugin-snapshot").textContent = JSON.stringify(data.plugins, null, 2);
  renderGroupSettingsSummary();
}

async function ensureControlState(force = false) {
  if (controlLoaded && !force) return true;
  if (controlLoading) return controlLoading;
  controlLoading = (async () => {
    try {
      renderControlState(await api("/api/control-state"));
      controlLoaded = true;
      return true;
    } catch (error) {
      $("manager-snapshot").textContent = error.message;
      $("plugin-snapshot").textContent = error.message;
      toast(error.message);
      return false;
    } finally {
      controlLoading = null;
    }
  })();
  return controlLoading;
}

function setMetric(id, value) {
  const element = $(id);
  const previous = metricValues[id] ?? 0;
  const run = String(Number(element.dataset.run || 0) + 1);
  metricValues[id] = value;
  element.dataset.run = run;
  if (reducedMotion.matches || previous === value) {
    element.textContent = numberFormat.format(value);
    return;
  }
  const started = performance.now();
  function frame(now) {
    if (element.dataset.run !== run) return;
    const progress = Math.min(1, (now - started) / 400);
    const eased = 1 - Math.pow(1 - progress, 3);
    element.textContent = numberFormat.format(
      Math.round(previous + (value - previous) * eased),
    );
    if (progress < 1) requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
}

function render(state) {
  capabilities = state.capabilities || {};
  permissionPreviewRole = state.permission_preview_role || "";
  if (state.permission_preview_group_id) {
    permissionPreviewGroupId = String(state.permission_preview_group_id);
  }
  $("message").classList.add("hidden");
  $("admin").classList.remove("hidden");
  $("command-search-trigger").disabled = false;
  $("permissions-nav").classList.toggle(
    "hidden",
    !capabilities.permission_preview,
  );
  $("plugins-nav").classList.toggle(
    "hidden",
    !capabilities.plugin_overview,
  );
  $("settings-nav").classList.toggle(
    "hidden",
    !capabilities.runtime_config,
  );
  const previewing = Boolean(permissionPreviewRole);
  $("permission-preview-banner").classList.toggle("hidden", !previewing);
  $("permission-preview-title").textContent = previewing
    ? `正在预览：${permissionRoleLabels[permissionPreviewRole]}${
      permissionPreviewRole === "super_admin"
        ? ""
        : ` · 群 ${permissionPreviewGroupId}`
    }`
    : "权限预览";
  document.querySelectorAll("[data-preview-role]").forEach(button => {
    button.dataset.active = String(
      button.dataset.previewRole === permissionPreviewRole,
    );
  });
  $("bot-status").classList.toggle("online", state.bot_online);
  $("bot-status-text").textContent = state.bot_online
    ? `Bot ${state.bot_id} 在线`
    : `Bot ${state.bot_id} 离线`;
  $("stat-bot").textContent = state.bot_online ? "在线" : "离线";
  setMetric(
    "stat-groups",
    joinedGroups(state).length,
  );
  setMetric(
    "stat-managed",
    managedJoinedGroups(state).length,
  );
  $("stat-plugins-card").classList.toggle(
    "hidden",
    !capabilities.plugin_overview,
  );
  setMetric("stat-plugins", state.plugins.length);
  populatePermissionPreviewGroups(state);

  const configuringGroups = Boolean(capabilities.configure_groups);
  const configurablePlugins = capabilities.configure_plugins
    ? state.plugins
    : [];
  $("groups-title").textContent = configuringGroups
    ? "群聊与插件开关"
    : "可管理群聊";
  $("groups-description").textContent = configuringGroups
    ? "群总开关和一方插件开关即时生效；专用管理群不作为受管群。"
    : "仅显示当前账号拥有管理权限的群聊和可执行操作。";
  $("group-show-unjoined-field").classList.toggle(
    "hidden",
    !configuringGroups,
  );

  const head = $("groups-head");
  const body = $("groups-body");
  const labels = [
    "群聊",
    "连接",
    ...(configuringGroups ? ["群管理"] : []),
    ...configurablePlugins.map(item => item.label),
    "快捷操作",
  ];
  head.replaceChildren();
  body.replaceChildren();
  const heading = document.createElement("tr");
  labels.forEach(label => heading.appendChild(node("th", label)));
  head.appendChild(heading);

  state.groups.forEach(group => {
    const row = document.createElement("tr");
    const title = group.name || group.alias || "未获取群名";
    const info = node("td");
    const connection = node("td");
    const actions = node("td", undefined, "row-actions");
    const actionButtons = node("div", undefined, "row-action-buttons");
    const memberButton = node("button", "成员操作", "button secondary");
    const settingsButton = node("button", "群配置", "button secondary");
    const manageable =
      group.joined && group.managed && !group.management_group;

    row.dataset.search =
      `${title} ${group.id} ${group.alias || ""}`.toLocaleLowerCase();
    row.dataset.joined = String(group.joined);
    info.dataset.label = labels[0];
    info.append(
      node("div", title, "group-name"),
      node(
        "div",
        `${group.id}${group.alias ? ` · ${group.alias}` : ""}`,
        "group-meta",
      ),
    );
    connection.dataset.label = labels[1];
    connection.appendChild(
      node(
        "span",
        group.joined
          ? `${group.member_count}${
            group.max_member_count ? ` / ${group.max_member_count}` : ""
          }`
          : "未加入",
        `badge ${group.joined ? "online" : "offline"}`,
      ),
    );
    row.append(info, connection);
    if (configuringGroups) {
      const managed = node("td");
      managed.dataset.label = "群管理";
      managed.appendChild(
        checkbox(
          group.managed,
          group.management_group || (!group.joined && !group.managed),
          enabled => change(
            "/api/groups",
            {group_id: group.id, enabled},
            `群 ${group.id} 管理已${enabled ? "开启" : "关闭"}。`,
          ),
          `${group.managed ? "停用" : "启用"}群 ${group.id} 管理`,
        ),
      );
      row.appendChild(managed);
    }

    configurablePlugins.forEach(plugin => {
      const enabled = Boolean(group.plugins[plugin.name]);
      const cell = node("td");
      cell.dataset.label = plugin.label;
      cell.appendChild(
        checkbox(
          enabled,
          !group.managed || group.management_group,
          value => change(
            "/api/plugins",
            {
              group_id: group.id,
              plugin: plugin.name,
              enabled: value,
            },
            `${plugin.label}已${value ? "开启" : "关闭"}。`,
          ),
          `${enabled ? "停用" : "启用"}${plugin.label}`,
        ),
      );
      row.appendChild(cell);
    });

    memberButton.type = settingsButton.type = "button";
    memberButton.disabled = !manageable;
    settingsButton.disabled = !manageable;
    memberButton.addEventListener("click", () => openMemberDrawer(group));
    settingsButton.addEventListener("click", () => openGroupSettings(group));
    actions.dataset.label = "快捷操作";
    actionButtons.appendChild(memberButton);
    if (roleAllows(group.actor_role, "group_owner")) {
      actionButtons.appendChild(settingsButton);
    }
    actions.appendChild(actionButtons);
    row.appendChild(actions);
    if (manageable) {
      row.addEventListener("contextmenu", event => {
        event.preventDefault();
        openMemberDrawer(group);
      });
    }
    body.appendChild(row);
  });

  renderPlugins(state);
  populateQaScopes(state);
  populateControlGroups(state);
  updateControlGroupField();
  $("runtime-config").textContent = state.runtime_config;
  document.querySelectorAll("#config-form input, #config-form button").forEach(
    element => { element.disabled = !capabilities.runtime_config; },
  );
  applyGroupFilter();
}

async function loadState() {
  render(await api("/api/state"));
}

function resetPermissionPreviewState() {
  controlLoaded = false;
  controlCatalog = {};
  managerState = null;
  qaLoaded = false;
  qaEntries = [];
  qaRequestId++;
}

async function setPermissionPreview(role, button) {
  if (!permissionRoleLabels[role]) return;
  if (role !== "super_admin") {
    permissionPreviewGroupId = $("permission-preview-group").value;
    if (!permissionPreviewGroupId) {
      toast("先选择普通管理或群主预览的目标群。", "info");
      return;
    }
  }
  setBusy(button, true);
  permissionPreviewRole = role;
  resetPermissionPreviewState();
  try {
    await loadState();
    if (location.hash === "#overview") {
      await activateView();
    } else {
      location.hash = "overview";
    }
    toast(`已进入${permissionRoleLabels[role]}权限预览。`, "info");
  } catch (error) {
    permissionPreviewRole = "";
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
}

async function exitPermissionPreview() {
  const button = $("permission-preview-exit");
  setBusy(button, true);
  permissionPreviewRole = "";
  resetPermissionPreviewState();
  try {
    await loadState();
    if (location.hash === "#permissions") {
      await activateView();
    } else {
      location.hash = "permissions";
    }
    toast("已退出权限预览。", "success");
  } catch (error) {
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
}

async function load() {
  setBusy($("refresh"), true);
  try {
    await loadState();
    await activateView();
  } catch (error) {
    $("admin").classList.add("hidden");
    $("message").classList.remove("hidden");
    $("message").replaceChildren(node("span", error.message));
  } finally {
    setBusy($("refresh"), false);
  }
}

async function refreshCurrent() {
  const button = $("refresh");
  const view = currentView();
  setBusy(button, true);
  try {
    await loadState();
    if (view === "qa") await loadQa();
    if (view === "commands" || view === "settings") {
      controlLoaded = false;
      await ensureControlState();
    }
    toast("当前页面状态已刷新。", "success");
  } catch (error) {
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
}

async function saveConfig(action, button) {
  const name = $("config-name").value.trim();
  if (!name) {
    $("config-name").focus();
    toast("填写配置项名称后重试。");
    return;
  }
  setBusy(button, true);
  try {
    const payload = {action, name};
    if (action === "set") payload.value = $("config-value").value;
    const data = await api("/api/runtime-config", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const message = data.restart_required
      ? `${action === "set" ? "已保存" : "已重置"}，重启后生效。`
      : `${action === "set" ? "已保存并生效" : "已恢复默认值"}。`;
    $("config-result").textContent = message;
    toast(message, "success");
    await loadState();
  } catch (error) {
    $("config-result").textContent = error.message;
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
}

function groupLabel(group) {
  return `${group.name || group.alias || "未命名群"} · ${group.id}`;
}

function openMemberDrawer(group) {
  activeGroup = group;
  $("member-drawer-title").textContent = "成员操作";
  $("member-drawer-group").textContent = groupLabel(group);
  $("member-targets").value = "";
  $("member-action").value = "mute";
  $("member-minutes").value = "10";
  $("member-reason").value = "";
  updateMemberActionFields();
  $("member-drawer").showModal();
  $("member-targets").focus();
}

function updateMemberActionFields() {
  const action = $("member-action").value;
  $("member-minutes-field").classList.toggle("hidden", action !== "mute");
  $("member-reason-field").classList.toggle("hidden", action !== "warn");
}

function memberTargets() {
  const value = $("member-targets").value.trim();
  if (!/^\d+(?:,\d+)*$/.test(value)) {
    throw new Error("输入 QQ 号；多个目标使用英文逗号分隔。");
  }
  const targets = value.split(",");
  if (new Set(targets).size !== targets.length) {
    throw new Error("目标成员不能重复。");
  }
  return value;
}

async function openGroupSettings(group) {
  activeGroup = group;
  $("group-settings-title").textContent = "群配置";
  $("group-settings-group").textContent = groupLabel(group);
  $("group-welcome-mode").value = "关";
  $("group-welcome-text").value = "";
  $("group-welcome-text-field").classList.add("hidden");
  $("group-settings-summary").replaceChildren(
    node("span", "正在加载群配置…", "badge"),
  );
  $("group-settings-drawer").showModal();
  await ensureControlState();
  renderGroupSettingsSummary();
}

function renderGroupSettingsSummary() {
  if (!activeGroup || !$("group-settings-drawer").open) return;
  const snapshot = managerState?.groups?.find(
    item => Number(item.group_id) === Number(activeGroup.id),
  );
  const summary = $("group-settings-summary");
  summary.replaceChildren();
  if (!snapshot) {
    summary.appendChild(
      node("span", "暂时无法读取群配置快照", "badge offline"),
    );
    return;
  }
  const welcomeText = snapshot.settings?.welcome_text ?? "";
  const welcomeEnabled = snapshot.settings?.welcome_enabled;
  const welcomeMode = welcomeEnabled == null
    ? "继承"
    : welcomeEnabled
      ? (welcomeText ? "text" : "开")
      : "关";
  $("group-welcome-mode").value = welcomeMode;
  $("group-welcome-text").value = welcomeText;
  $("group-welcome-text-field").classList.toggle(
    "hidden",
    welcomeMode !== "text",
  );
  summary.append(
    node("span", `问答 ${snapshot.qa_count}`, "badge"),
    node("span", `有效违规 ${snapshot.active_violation_count}`, "badge"),
    node("span", `白名单 ${snapshot.whitelist?.length || 0}`, "badge"),
    node(
      "span",
      `验证题 ${snapshot.verification_questions?.length || 0}`,
      "badge",
    ),
  );
}

async function executeGroupCommand(
  command,
  button,
  confirmMessage,
  successMessage,
) {
  if (!activeGroup) return null;
  const data = await executeControl({
    target: "manager_suite",
    command: `${activeGroup.id} ${command}`,
    button,
    confirmMessage,
    successMessage,
  });
  if (data) {
    controlLoaded = false;
    await ensureControlState(true);
  }
  return data;
}

function updateThemeButton() {
  const light = document.documentElement.dataset.theme === "light";
  $("theme-toggle").querySelector(".theme-label").textContent =
    light ? "深色" : "浅色";
  $("theme-toggle").setAttribute(
    "aria-label",
    light ? "切换到深色主题" : "切换到浅色主题",
  );
}

$("theme-toggle").addEventListener("click", () => {
  const theme = document.documentElement.dataset.theme === "light"
    ? "dark"
    : "light";
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("qqbot-admin-theme", theme);
  } catch {}
  updateThemeButton();
});

$("command-search-trigger").addEventListener("click", openCommandSearch);
$("command-close").addEventListener("click", () => closeCommandSearch());
$("command-search").addEventListener("input", renderCommandSearch);
$("command-search").addEventListener("keydown", event => {
  if (event.key === "ArrowDown") {
    event.preventDefault();
    updateCommandIndex(commandIndex + 1);
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    updateCommandIndex(commandIndex - 1);
  } else if (event.key === "Enter" && commandMatches.length) {
    event.preventDefault();
    chooseCommand(commandIndex);
  }
});
$("command-dialog").addEventListener("click", event => {
  if (event.target === $("command-dialog")) closeCommandSearch();
});
$("command-dialog").addEventListener("close", () => {
  $("page").inert = false;
  requestAnimationFrame(() => {
    (commandFocusTarget || $("command-search-trigger")).focus();
    commandFocusTarget = null;
  });
});
window.addEventListener("keydown", event => {
  if (
    (event.ctrlKey || event.metaKey)
    && event.key.toLocaleLowerCase() === "k"
  ) {
    event.preventDefault();
    openCommandSearch();
  }
});

$("group-search").addEventListener("input", applyGroupFilter);
$("group-show-unjoined").addEventListener("change", applyGroupFilter);
$("refresh").addEventListener("click", refreshCurrent);
$("permission-preview-group").addEventListener("change", event => {
  permissionPreviewGroupId = event.target.value;
});
document.querySelectorAll("[data-preview-role]").forEach(button => {
  button.addEventListener(
    "click",
    () => setPermissionPreview(button.dataset.previewRole, button),
  );
});
$("permission-preview-exit").addEventListener(
  "click",
  exitPermissionPreview,
);
$("control-target").addEventListener("change", () => {
  $("control-command").value = "";
  populateControlTemplates();
});
$("control-template").addEventListener("change", () => {
  $("control-command").value = selectedControlItem()?.usage || "";
  updateControlGroupField();
});
$("control-form").addEventListener("submit", async event => {
  event.preventDefault();
  const target = $("control-target").value;
  const item = selectedControlItem();
  const rawCommand = $("control-command").value.trim();
  const groupId = $("control-group").value;
  if (!rawCommand) return;
  let command;
  try {
    command = buildControlCommand(item, rawCommand);
  } catch (error) {
    toast(error.message);
    return;
  }
  const directConfirmation = needsDirectConfirmation(item, command);
  const mutating = Boolean(item?.confirmation) || directConfirmation;
  const data = await executeControl({
    target,
    command,
    groupId: target === "operator_guess" ? groupId : null,
    button: $("control-run"),
    confirmMessage: directConfirmation
      ? `确认执行“${command}”？`
      : "",
    successMessage: mutating ? "管理操作已完成。" : "查询完成。",
    resultElement: $("control-result"),
  });
  if (data && mutating) {
    controlLoaded = false;
    await loadState();
    await ensureControlState();
  }
});

$("qa-create").addEventListener("click", () => openQaEditor());
$("qa-editor-close").addEventListener("click", closeQaEditor);
$("qa-cancel").addEventListener("click", closeQaEditor);
$("qa-editor").addEventListener("cancel", event => {
  event.preventDefault();
  closeQaEditor();
});
$("qa-editor").addEventListener("close", resetQaForm);
$("qa-form").addEventListener("input", () => {
  qaDirty = true;
});
$("qa-add-text").addEventListener("click", () => {
  qaBlocks.push({type: "text", text: ""});
  qaDirty = true;
  renderQaBlocks();
});
$("qa-image-input").addEventListener("change", event => {
  const files = [...event.target.files];
  const imageCount = qaBlocks.filter(block => block.type === "image").length;
  if (imageCount + files.length > qaLimits.max_images) {
    toast(`每条问答最多上传 ${qaLimits.max_images} 张图片。`);
    event.target.value = "";
    return;
  }
  const invalid = files.find(file => (
    (file.type && !file.type.startsWith("image/"))
    || file.size > qaLimits.max_image_bytes
  ));
  if (invalid) {
    toast(`图片“${invalid.name}”格式无效或超过大小限制。`);
    event.target.value = "";
    return;
  }
  files.forEach(file => {
    qaBlocks.push({
      type: "image",
      file,
      previewUrl: URL.createObjectURL(file),
    });
  });
  if (files.length) qaDirty = true;
  event.target.value = "";
  renderQaBlocks();
});
$("qa-scope").addEventListener("change", async event => {
  const next = event.target.value;
  if (
    qaDirty
    && !await confirmAction("切换作用域会丢弃未保存内容，确认继续？")
  ) {
    event.target.value = lastQaScope;
    return;
  }
  qaDirty = false;
  if ($("qa-editor").open) $("qa-editor").close();
  lastQaScope = next;
  qaLoaded = false;
  await loadQa();
});
$("qa-form").addEventListener("submit", async event => {
  event.preventDefault();
  const scope = qaScope();
  const id = $("qa-id").value;
  const button = $("qa-save");
  if (!scope) return;
  setBusy(button, true);
  try {
    const payload = new FormData();
    payload.append("scope_type", scope.scope_type);
    payload.append("scope_id", String(scope.scope_id));
    payload.append("match_mode", $("qa-match-mode").value);
    payload.append("question", $("qa-question").value);
    let uploadIndex = 0;
    const content = qaBlocks.map(block => {
      if (block.type === "text") return {type: "text", text: block.text || ""};
      if (block.filename) return {type: "image", filename: block.filename};
      const index = uploadIndex++;
      payload.append(`image_${index}`, block.file, block.file.name);
      return {type: "image", upload_index: index};
    });
    payload.append("answer_content", JSON.stringify(content));
    await api(id ? `/api/qa/${id}` : "/api/qa", {
      method: id ? "PUT" : "POST",
      body: payload,
    });
    qaDirty = false;
    $("qa-editor").close();
    toast(id ? `问答 #${id} 已更新。` : "问答已新增。", "success");
    await loadQa();
  } catch (error) {
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
});
$("qa-permission-form").addEventListener("submit", async event => {
  event.preventDefault();
  const scope = qaScope();
  const button = $("qa-permission-save");
  if (!scope) return;
  setBusy(button, true);
  try {
    await api("/api/qa-permission", {
      method: "POST",
      body: JSON.stringify({
        ...scope,
        access_mode: $("qa-access-mode").value,
        restricted_message: $("qa-restricted-message").value,
      }),
    });
    toast("问答触发权限已保存。", "success");
    await loadQa();
  } catch (error) {
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
});
$("qa-access-mode").addEventListener("change", updateQaPermissionFields);

$("member-action").addEventListener("change", updateMemberActionFields);
$("member-drawer-close").addEventListener(
  "click",
  () => $("member-drawer").close(),
);
$("member-action-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!activeGroup) return;
  let targets;
  try {
    targets = memberTargets();
  } catch (error) {
    toast(error.message);
    return;
  }
  const action = $("member-action").value;
  const reason = $("member-reason").value.trim();
  const commands = {
    mute: `禁言 ${targets} ${$("member-minutes").value}`,
    unmute: `禁言 ${targets} 0`,
    warn: `警告 ${targets}${reason ? ` ${reason}` : ""}`,
    kick: `踢 ${targets}`,
  };
  const data = await executeControl({
    target: "manager_suite",
    command: `${activeGroup.id} ${commands[action]}`,
    button: $("member-action-submit"),
    confirmMessage: action === "kick"
      ? `确认从 ${groupLabel(activeGroup)} 踢出 ${targets}？`
      : "",
    successMessage: "成员操作已完成。",
  });
  if (data) {
    controlLoaded = false;
    $("member-drawer").close();
  }
});

$("group-settings-close").addEventListener(
  "click",
  () => $("group-settings-drawer").close(),
);
$("group-settings-done").addEventListener(
  "click",
  () => $("group-settings-drawer").close(),
);
$("group-welcome-mode").addEventListener("change", () => {
  $("group-welcome-text-field").classList.toggle(
    "hidden",
    $("group-welcome-mode").value !== "text",
  );
});
$("group-verification-mode").addEventListener("change", () => {
  $("group-verification-minutes-field").classList.toggle(
    "hidden",
    $("group-verification-mode").value === "关",
  );
});
$("group-cleanup-mode").addEventListener("change", () => {
  $("group-cleanup-options").classList.toggle(
    "hidden",
    $("group-cleanup-mode").value !== "开",
  );
});
$("group-welcome-form").addEventListener("submit", async event => {
  event.preventDefault();
  const mode = $("group-welcome-mode").value;
  const value = mode === "text"
    ? $("group-welcome-text").value.trim()
    : mode;
  if (!value) {
    toast("填写欢迎语文本。");
    return;
  }
  await executeGroupCommand(
    `欢迎 ${value}`,
    $("group-welcome-save"),
    "",
    "欢迎语已保存。",
  );
});
$("group-verification-form").addEventListener("submit", async event => {
  event.preventDefault();
  const mode = $("group-verification-mode").value;
  const command = mode === "关"
    ? "入群验证 关"
    : `入群验证 ${mode} ${$("group-verification-minutes").value}`;
  await executeGroupCommand(
    command,
    $("group-verification-save"),
    "",
    "入群验证设置已保存。",
  );
});
$("group-cleanup-form").addEventListener("submit", async event => {
  event.preventDefault();
  const mode = $("group-cleanup-mode").value;
  const command = mode === "关"
    ? "自动清理 关"
    : `自动清理 开 ${$("group-cleanup-days").value} ${
      $("group-cleanup-level").value
    }`;
  await executeGroupCommand(
    command,
    $("group-cleanup-save"),
    "",
    "自动清理设置已保存。",
  );
});
$("group-lock-form").addEventListener("submit", async event => {
  event.preventDefault();
  await executeGroupCommand(
    `锁群 ${$("group-lock-minutes").value}`,
    $("group-lock"),
    `确认对 ${groupLabel(activeGroup)} 开启全员禁言？`,
    "群聊已锁定。",
  );
});
$("group-unlock").addEventListener("click", () =>
  executeGroupCommand(
    "解锁群",
    $("group-unlock"),
    "",
    "群聊已解除锁定。",
  ),
);

$("logout").addEventListener("click", async () => {
  if (!await confirmAction("退出后需要重新向 Bot 获取一次性访问链接。")) {
    return;
  }
  const button = $("logout");
  setBusy(button, true);
  try {
    await api("/api/logout", {method: "POST", body: "{}"});
    location.reload();
  } catch (error) {
    toast(error.message);
    setBusy(button, false);
  }
});
$("config-form").addEventListener("submit", async event => {
  event.preventDefault();
  await saveConfig("set", $("config-save"));
});
$("config-reset").addEventListener(
  "click",
  () => saveConfig("reset", $("config-reset")),
);
window.addEventListener("hashchange", () => {
  if (new URLSearchParams(location.hash.slice(1)).has("token")) {
    location.reload();
  } else {
    activateView();
  }
});
updateThemeButton();
(async () => {
  try {
    await exchange();
    await load();
  } catch (error) {
    $("message").textContent = error.message;
  }
})();
"""

ADMIN_JS = ADMIN_JAVASCRIPT.strip()
ADMIN_PAGE_HTML = ADMIN_HTML.replace(
    "</body>",
    """<script>
window.setTimeout(function () {
  var message = document.getElementById("message");
  if (
    message
    && !message.classList.contains("hidden")
    && message.textContent.indexOf("正在验证访问链接") !== -1
  ) {
    message.textContent = "管理后台加载超时。刷新页面重试。";
  }
}, 35000);
</script><script>"""
    + ADMIN_JS
    + "</script></body>",
)
