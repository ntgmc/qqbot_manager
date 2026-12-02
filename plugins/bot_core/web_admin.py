from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiohttp import web
from nonebot import get_bots, get_loaded_plugins, logger

from plugins.versions import PLUGIN_VERSIONS

from plugins.bot_core.ai_settings import describe_ai_settings, save_ai_settings
from plugins.bot_core.database import DEFAULT_MANAGEMENT_GROUP_ID, plugin_config, store
from plugins.bot_core.interaction import (
    COMMAND_SPECS,
    ROLE_RANK,
    CommandContext,
    ConfigApplyError,
    InputError,
    ManagementError,
    ParsedCommand,
    PermissionDenied,
    new_operation_id,
    parse_flat_command,
    role_allows,
)
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import PLUGIN_LABELS, plugin_settings
from plugins.bot_core.runtime_config import runtime_settings
from plugins.bot_core.public_docs import docs_page, docs_raw
from plugins.bot_core.site_footer import FOOTER_MARKER, render_filing_links


COOKIE_NAME = "qqbot_admin_session"
BOT_API_TIMEOUT_SECONDS = 10
WEB_ROLE_CACHE_TTL_SECONDS = 300
WEB_ROLE_FAILURE_CACHE_TTL_SECONDS = 15
WEB_ROLE_TIMEOUT_SECONDS = 5
TOKEN_CSS_PATH = Path(__file__).resolve().parents[2] / "tokens.css"
FRONTEND_DIST_PATH = Path(__file__).resolve().parents[2] / "frontend" / "dist"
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
    management_group_ids: frozenset[int] = frozenset()
    group_assignments: dict[int, int] = field(default_factory=dict)


ACCESS_KEY = web.RequestKey("admin_access", SessionAccess)
VIEW_ACCESS_KEY = web.RequestKey("admin_view_access", SessionAccess)
PREVIEW_ROLE_KEY = web.RequestKey("permission_preview_role", str)
PREVIEW_GROUP_ID_KEY = web.RequestKey("permission_preview_group_id", int)
PERMISSION_PREVIEW_ROLES = frozenset({"admin", "group_owner", "super_admin"})


@dataclass(slots=True)
class CachedGroupRole:
    bot: Any
    role: str | None = None
    expires_at: float = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class WebRoleCache:
    def __init__(self) -> None:
        self._entries: dict[tuple[int, int, int, bool], CachedGroupRole] = {}

    async def role_for_group(
        self,
        bot: Any,
        user_id: int,
        group_id: int,
        *,
        missing_as_member: bool = False,
    ) -> str | None:
        now = time.monotonic()
        self._entries = {
            key: entry for key, entry in self._entries.items()
            if entry.expires_at > now or entry.lock.locked()
        }
        key = (int(bot.self_id), user_id, group_id, missing_as_member)
        entry = self._entries.get(key)
        if entry is None or entry.bot is not bot:
            entry = CachedGroupRole(bot=bot)
            self._entries[key] = entry
        async with entry.lock:
            if entry.expires_at > time.monotonic():
                return entry.role
            try:
                entry.role = await asyncio.wait_for(
                    permissions.role_for_group(
                        bot, user_id, group_id,
                        missing_as_member=missing_as_member,
                        no_cache=False,
                    ),
                    timeout=WEB_ROLE_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, PermissionDenied):
                entry.role = None
                ttl = WEB_ROLE_FAILURE_CACHE_TTL_SECONDS
            else:
                ttl = (
                    WEB_ROLE_CACHE_TTL_SECONDS
                    if entry.role in {"member", "admin", "group_owner"}
                    else 0
                )
            entry.expires_at = time.monotonic() + ttl
            return entry.role


web_role_cache = WebRoleCache()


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
        return self.create_session(
            link[1], link[2], management_entry=link[3], now=current,
        )

    def create_session(
        self, bot_id: int, actor_id: int, *, management_entry: bool = False,
        now: float | None = None,
    ) -> tuple[str, AdminSession]:
        current = time.monotonic() if now is None else now
        self._prune(current)
        session_id = secrets.token_urlsafe(32)
        session = AdminSession(
            bot_id=bot_id,
            actor_id=actor_id,
            expires_at=current + self.session_ttl,
            management_entry=management_entry,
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
    script_policy = "script-src 'self'"
    if request.path == "/docs":
        script_policy += " 'unsafe-inline'"
    response.headers.update(
        {
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": (
                "default-src 'none'; connect-src 'self'; img-src 'self' data: blob:; "
                f"{script_policy}; "
                "style-src 'self' 'unsafe-inline'; "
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
        response = _json_error("登录已失效，请重新登录或获取后台链接。", status=401)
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
        if preview_role and request.path.startswith("/api/codex-notify"):
            return _json_error("权限预览不能访问个人通知配置。", status=403)
        if access.actor_role == "member" and request.path not in {
            "/api/state", "/api/logout", "/api/codex-notify", "/api/codex-notify/token",
            "/api/codex-notify/files/codex_notify.py", "/api/codex-notify/files/pi_notify.ts",
        }:
            return _json_error("当前账号仅有 Codex 通知权限。", status=403)
        if preview_role and request.method != "GET":
            return _json_error("当前正在预览权限，只能查看，无法执行操作。", status=403)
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
            "Web 管理后台权限检查失败：actor_id={}",
            session.actor_id,
        )
        return _json_error("暂时无法确认当前管理权限。", status=503)
    return await handler(request)


async def index(_: web.Request) -> web.Response:
    page = FRONTEND_DIST_PATH / "index.html"
    if not page.is_file():
        return web.Response(
            text="Web 前端尚未构建。请在 frontend 目录执行 npm ci && npm run build。",
            status=503,
            content_type="text/plain",
        )
    return web.Response(
        text=page.read_text(encoding="utf-8").replace(
            FOOTER_MARKER, render_filing_links(plugin_config)
        ),
        content_type="text/html",
    )


async def frontend_asset(request: web.Request) -> web.StreamResponse:
    assets = (FRONTEND_DIST_PATH / "assets").resolve()
    path = (assets / request.match_info["filename"]).resolve()
    if not path.is_relative_to(assets) or not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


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
    if isinstance(body, dict) and "owner_token" in body:
        owner_token = body["owner_token"]
        try:
            supplied = owner_token.encode("utf-8") if isinstance(owner_token, str) else b""
        except UnicodeEncodeError:
            supplied = b""
        configured = plugin_config.web_admin_owner_token
        if configured is None or not secrets.compare_digest(
            supplied, configured.get_secret_value().encode("utf-8"),
        ):
            return _json_error("主人访问密钥无效或未配置。", status=401)
        bot = next(iter(get_bots().values()), None)
        result = access_tokens.create_session(
            int(bot.self_id) if bot is not None else 0,
            int(plugin_config.owner_user_id),
        )
    else:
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
    bots = get_bots()
    if session.bot_id == 0 and session.actor_id == int(plugin_config.owner_user_id):
        return next(iter(bots.values()), None)
    return bots.get(str(session.bot_id))


async def _session_access(session: AdminSession) -> SessionAccess:
    from plugins.codex_notify import notification_service

    bot = _bot_for_session(session)
    actor_id = session.actor_id
    if actor_id == int(plugin_config.owner_user_id):
        return SessionAccess(bot=bot, actor_role="owner", group_roles={},
                             group_assignments=await store.list_management_group_assignments())
    if actor_id in await permissions.effective_super_admin_ids():
        memberships, assignments = await asyncio.gather(
            store.list_super_admin_management_groups(), store.list_management_group_assignments(),
        )
        return SessionAccess(
            bot=bot, actor_role="super_admin", group_roles={}, group_assignments=assignments,
            management_group_ids=frozenset(memberships.get(actor_id, [])),
        )
    if bot is None:
        if await notification_service.user_has_access(actor_id):
            return SessionAccess(bot=None, actor_role="member", group_roles={})
        raise PermissionDenied("Bot 当前离线，无法确认你的群权限。")

    group_ids = sorted(plugin_settings.allowed_group_ids())
    lookups = [
        web_role_cache.role_for_group(bot, actor_id, group_id, missing_as_member=True)
        for group_id in group_ids
    ]
    if session.management_entry:
        lookups.append(web_role_cache.role_for_group(
            bot, actor_id, int(plugin_config.management_group_id),
        ))
    roles = await asyncio.gather(*lookups)
    management_role = roles[-1] if session.management_entry else None
    group_roles: dict[int, str] = {}
    for group_id, role in zip(group_ids, roles):
        if role is None:
            continue
        if session.management_entry and management_role is not None:
            role = await permissions.role_for_management_entry(
                bot,
                actor_id,
                target_group_id=group_id,
                known_role=management_role if role == "member" else role,
            )
        if role_allows(role, "admin"):
            group_roles[group_id] = role
    if not group_roles:
        if await notification_service.user_has_access(actor_id):
            return SessionAccess(bot=bot, actor_role="member", group_roles={})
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
    if group_id_value or preview_role != "super_admin":
        if not group_id_value.isdecimal():
            raise InputError("权限预览必须选择目标群。")
        preview_group_id = int(group_id_value)
        if preview_group_id not in plugin_settings.allowed_group_ids():
            raise InputError("只能预览已启用的受管群。")
    return (
        SessionAccess(
            bot=access.bot,
            actor_role=preview_role,
            management_group_ids=frozenset({access.group_assignments.get(
                preview_group_id or 0, DEFAULT_MANAGEMENT_GROUP_ID,
            )}),
            group_assignments=access.group_assignments,
            group_roles=(
                {}
                if preview_group_id is None
                else {preview_group_id: preview_role}
            ),
        ),
        preview_group_id,
    )


def _access_role(access: SessionAccess, group_id: int | None) -> str:
    if (access.actor_role == "super_admin" and group_id is not None
            and (group_id == int(plugin_config.management_group_id)
                 or access.group_assignments.get(group_id, DEFAULT_MANAGEMENT_GROUP_ID) not in access.management_group_ids)):
        return "member"
    if role_allows(access.actor_role, "super_admin"):
        return access.actor_role
    if group_id is None:
        return access.actor_role
    return access.group_roles.get(group_id, "member")


def _visible_group_ids(access: SessionAccess, group_ids: Iterable[int]) -> set[int]:
    return {
        group_id for group_id in group_ids
        if role_allows(_access_role(access, group_id), "admin")
    }


async def _visible_management_groups(access: SessionAccess) -> list[dict[str, Any]]:
    groups = await store.list_management_groups()
    if access.actor_role == "super_admin":
        groups = [group for group in groups if int(group["id"]) in access.management_group_ids]
    return groups


async def _require_shared_group_access(access: SessionAccess, management_group_id: int) -> None:
    if access.actor_role == "super_admin" and management_group_id not in access.management_group_ids:
        raise PermissionDenied("没有目标分组的后台访问权限。")


def _require_access_role(
    access: SessionAccess,
    minimum_role: str,
    *,
    group_id: int | None = None,
) -> str:
    role = _access_role(access, group_id)
    if access.actor_role == "super_admin" and group_id is not None and role == "member":
        raise PermissionDenied("没有目标群所属分组的后台访问权限。")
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
    from plugins.codex_notify import notification_service
    from plugins.maa_download.commands import plugin_config as maa_config

    access = access or await _session_access(session)
    bot = access.bot
    management_access = access.actor_role != "member"
    notify_access = (
        notification_service.config.codex_notify_enabled
        and (session.actor_id != int(plugin_config.owner_user_id) or access.actor_role == "owner")
        and await notification_service.user_has_access(session.actor_id)
    )
    owner_access = role_allows(access.actor_role, "owner")
    super_admin_access = role_allows(access.actor_role, "super_admin")
    assignments = access.group_assignments
    if management_access and not super_admin_access:
        assignments = await store.list_management_group_assignments()
    joined = await _joined_groups(bot) if management_access else []
    joined_by_id = {group["id"]: group for group in joined}
    aliases = {
        int(row["group_id"]): str(row["alias"])
        for row in (await store.list_group_aliases() if management_access else [])
    }
    configured = {
        int(row["group_id"]): bool(row["enabled"])
        for row in (await store.list_group_chat_settings() if management_access else [])
    }
    management_group_id = int(plugin_config.management_group_id)
    group_ids = sorted(set(joined_by_id) | set(configured) | {management_group_id})
    group_ids = sorted(_visible_group_ids(access, group_ids))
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
                "management_group_id": assignments.get(group_id, DEFAULT_MANAGEMENT_GROUP_ID),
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
        for plugin, label in {"bot_core": "Bot 公共核心", **PLUGIN_LABELS}.items():
            loaded = loaded_plugins.get(plugin)
            metadata = None if loaded is None else loaded.metadata
            enabled_group_ids = sorted(_visible_group_ids(access, plugin_settings.group_ids(plugin)))
            plugins.append(
                {
                    "name": plugin,
                    "label": label,
                    "version": PLUGIN_VERSIONS.get(plugin, "unknown"),
                    "loaded": loaded is not None,
                    "configurable": plugin in PLUGIN_LABELS,
                    "cache_clearable": plugin_settings.can_clear_cache(plugin),
                    "description": (
                        "" if metadata is None else metadata.description
                    ),
                    "enabled_group_ids": enabled_group_ids,
                    "enabled_group_count": len(enabled_group_ids),
                }
            )
    management_groups = (
        await _visible_management_groups(access)
        if role_allows(access.actor_role, "super_admin")
        else []
    )
    return {
        "bot_online": bot is not None,
        "bot_id": int(bot.self_id) if bot is not None else session.bot_id,
        "message_sending_enabled": plugin_config.message_sending_enabled,
        "actor_id": session.actor_id,
        "actor_role": access.actor_role,
        "capabilities": {
            "group_management": management_access,
            "codex_notify": notify_access,
            "configure_groups": owner_access,
            "configure_plugins": owner_access,
            "runtime_config": owner_access,
            "request_manager": owner_access,
            "management_qa": super_admin_access,
            "qa_permission": super_admin_access or bool(access.group_roles),
            "plugin_overview": super_admin_access,
            "permission_preview": session.actor_id == int(
                plugin_config.owner_user_id
            ),
        },
        "groups": groups,
        "maa_auto_upload_group_ids": (
            sorted(maa_config.maa_auto_upload_group_ids) if owner_access else []
        ),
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


def _positive_ids(value: Any, label: str) -> set[int]:
    if (not isinstance(value, list) or not value
            or any(isinstance(item, bool) or not isinstance(item, int) or item <= 0 for item in value)
            or len(value) != len(set(value))):
        raise InputError(f"{label}不能为空，且必须为不重复的正整数。")
    return set(value)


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


async def set_message_sending(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        enabled = _enabled(await _request_body(request))
        await runtime_settings.set(
            "core.message_sending_enabled", "开" if enabled else "关",
            actor_id=request[SESSION_KEY].actor_id,
        )
        await _record_web_audit(
            request, action="web_message_sending", target_group_id=None,
            detail=f"enabled={enabled}",
        )
        return web.json_response({"ok": True, "enabled": enabled})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("保存全局发言开关失败")
        return _json_error("保存发言开关失败，请重试。", status=500)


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
    except ConfigApplyError as error:
        return web.json_response({"error": str(error), "saved": True}, status=500)
    except Exception:
        logger.exception("Web 管理后台修改群聊状态失败")
        return _json_error("修改群聊状态失败。", status=500)


async def batch_groups(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        body = await _request_body(request)
        group_ids = _positive_ids(body.get("group_ids"), "群列表")
        action = body.get("action")
        if not isinstance(action, str) or action not in {"set_management", "set_plugin", "set_maa_upload"}:
            raise InputError("不支持的批量操作。")
        enabled = _enabled(body)
        if body.get("confirmed") is not True:
            raise InputError("请先确认批量操作。")
        joined = {group["id"] for group in await _joined_groups(request[ACCESS_KEY].bot)}
        known = joined | plugin_settings.allowed_group_ids() | {
            int(row["group_id"]) for row in await store.list_group_chat_settings()
        }
        if int(plugin_config.management_group_id) in group_ids or not group_ids <= known:
            raise InputError("请选择已加入或已配置的业务群。")
        actor_id = request[SESSION_KEY].actor_id
        if action == "set_management":
            if enabled and not group_ids <= joined:
                raise InputError("只能启用 Bot 当前已加入的群。")
            await plugin_settings.set_groups_enabled(group_ids=group_ids, enabled=enabled, actor_id=actor_id)
        elif action == "set_plugin":
            plugin = body.get("plugin")
            if not isinstance(plugin, str) or plugin not in PLUGIN_LABELS:
                raise InputError("插件不存在。")
            await plugin_settings.set_many_enabled(plugin=plugin, group_ids=group_ids, enabled=enabled, actor_id=actor_id)
        else:
            if enabled and not group_ids <= (joined & plugin_settings.group_ids("maa_download")):
                raise InputError("请先为所有选中群开启群管理和 MAA 下载插件。")
            await runtime_settings.update_maa_upload_groups(group_ids, enabled=enabled, actor_id=actor_id)
        await _record_web_audit(
            request, action="web_groups_batch", target_group_id=None,
            detail=f"action={action};group_ids={sorted(group_ids)};enabled={enabled};plugin={body.get('plugin', '')}",
        )
        return web.json_response({"ok": True, "group_ids": sorted(group_ids)})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except ConfigApplyError as error:
        return web.json_response({"error": str(error), "saved": True}, status=500)
    except Exception:
        logger.exception("批量修改群设置失败")
        return _json_error("批量修改失败，请刷新状态后重试。", status=500)


async def management_groups(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[VIEW_ACCESS_KEY], "owner")
        if request.method == "GET":
            assignments, admin_assignments, admin_ids = await asyncio.gather(
                store.list_management_group_assignments(),
                store.list_super_admin_management_groups(),
                permissions.effective_super_admin_ids(),
            )
            return web.json_response({
                "default_group_id": DEFAULT_MANAGEMENT_GROUP_ID,
                "group_assignments": assignments,
                "super_admins": [
                    {"user_id": user_id, "management_group_ids": admin_assignments.get(user_id, [])}
                    for user_id in sorted(admin_ids - {int(plugin_config.owner_user_id)})
                ],
            })
        _require_access_role(request[ACCESS_KEY], "owner")
        body = await _request_body(request)
        action = body.get("action")
        if not isinstance(action, str):
            raise InputError("分组操作无效。")
        actor_id = request[SESSION_KEY].actor_id
        if action == "create":
            from plugins.manager_suite.management import _validate_management_group_name

            name = body.get("name")
            if not isinstance(name, str):
                raise InputError("请输入分组名称。")
            name = _validate_management_group_name(name)
            if await store.get_management_group_by_name(name) is not None:
                raise InputError("管理分组已存在。")
            selected_id = await store.create_management_group(name, actor_id)
            await _record_web_audit(
                request, action="web_management_group_create", target_group_id=None,
                detail=f"management_group_id={selected_id};name={name}",
            )
            return web.json_response({"ok": True, "management_group_id": selected_id})
        if action == "assign_super_admin":
            user_ids = (_positive_ids(body["user_ids"], "超管列表") if "user_ids" in body
                        else {_positive_int(body.get("user_id"), "超管 QQ 号无效。")})
            admin_ids = await permissions.effective_super_admin_ids()
            if not user_ids <= admin_ids or int(plugin_config.owner_user_id) in user_ids:
                raise InputError("请选择现有超管。")
            group_ids = body.get("management_group_ids")
            if not isinstance(group_ids, list) or any(
                isinstance(value, bool) or not isinstance(value, int) or value <= 0
                for value in group_ids
            ):
                raise InputError("分组列表无效。")
            known_ids = {int(row["id"]) for row in await store.list_management_groups()}
            if len(group_ids) != len(set(group_ids)) or not set(group_ids) <= known_ids:
                raise InputError("分组不存在或重复。")
            await store.set_super_admins_management_groups(
                user_ids=sorted(user_ids), management_group_ids=group_ids, actor_id=actor_id,
            )
            await _record_web_audit(
                request, action="web_super_admin_groups", target_group_id=None,
                detail=f"user_ids={sorted(user_ids)};management_group_ids={sorted(group_ids)}",
            )
            return web.json_response({"ok": True})
        if action not in {"assign_group", "set_plugin", "set_primary"}:
            raise InputError("不支持的分组操作。")
        selected_id = _positive_int(body.get("management_group_id"), "分组编号无效。")
        if await store.get_management_group(selected_id) is None:
            raise InputError("管理分组不存在。")
        if action == "set_primary":
            if body.get("confirmed") is not True:
                raise InputError("请先确认切换主分组。")
            await store.set_primary_management_group(selected_id)
            await _record_web_audit(
                request, action="web_management_group_primary", target_group_id=None,
                detail=f"management_group_id={selected_id}",
            )
            try:
                await permissions.refresh_management_groups()
            except Exception as error:
                raise ConfigApplyError() from error
            return web.json_response({"ok": True})
        if action == "assign_group":
            group_ids = _positive_ids(body["group_ids"], "群列表") if "group_ids" in body else {_group_id(body)}
            known_ids = plugin_settings.allowed_group_ids() | {
                int(row["group_id"]) for row in await store.list_group_chat_settings()
            } | {group["id"] for group in await _joined_groups(request[ACCESS_KEY].bot)}
            if int(plugin_config.management_group_id) in group_ids or not group_ids <= known_ids:
                raise InputError("请选择已加入或已配置的业务群。")
            await store.set_groups_management_group(
                group_ids=sorted(group_ids), management_group_id=selected_id, actor_id=actor_id,
            )
            await _record_web_audit(
                request, action="web_group_assignment", target_group_id=next(iter(group_ids)) if len(group_ids) == 1 else None,
                detail=f"management_group_id={selected_id};group_ids={sorted(group_ids)}",
            )
            from plugins.manager_suite.policy import policy_cache
            from plugins.manager_suite.qa import qa_cache

            qa_cache.clear()
            try:
                await permissions.refresh_management_groups()
                await policy_cache.refresh()
            except Exception as error:
                raise ConfigApplyError() from error
            return web.json_response({"ok": True})
        plugin = body.get("plugin")
        if not isinstance(plugin, str) or plugin not in PLUGIN_LABELS:
            raise InputError("插件不存在。")
        enabled = _enabled(body)
        if body.get("confirmed") is not True:
            raise InputError("请先确认批量插件操作。")
        assignments = await store.list_management_group_assignments()
        group_ids = {
            group_id for group_id in plugin_settings.allowed_group_ids()
            if assignments.get(group_id, DEFAULT_MANAGEMENT_GROUP_ID) == selected_id
        }
        if not group_ids:
            raise InputError("该分组没有已启用群管理的群。")
        await plugin_settings.set_many_enabled(
            plugin=plugin, group_ids=group_ids, enabled=enabled, actor_id=actor_id,
        )
        await _record_web_audit(
            request, action="web_management_group_plugin", target_group_id=None,
            detail=f"management_group_id={selected_id};plugin={plugin};enabled={enabled};group_ids={sorted(group_ids)}",
        )
        return web.json_response({"ok": True, "group_ids": sorted(group_ids)})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except ConfigApplyError as error:
        return web.json_response({"error": str(error), "saved": True}, status=500)
    except Exception:
        logger.exception("后台分组管理操作失败")
        return _json_error("分组操作未完成，请刷新状态后重试。", status=500)


async def group_capacity(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[VIEW_ACCESS_KEY], "owner")
        from plugins.manager_suite.capacity import query_group_capacity

        value = request.query.get("management_group_id")
        selected_id = None if value is None else _positive_int(value, "分组编号无效。")
        report = await query_group_capacity(request[VIEW_ACCESS_KEY].bot, selected_id)
        return web.json_response(asdict(report))
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except ManagementError as error:
        return _json_error(str(error), status=503)
    except Exception:
        logger.exception("查询分组群容量失败")
        return _json_error("查询群容量失败，请重试。", status=500)


async def request_manager(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[VIEW_ACCESS_KEY], "owner")
        if request.method == "GET":
            settings, pending = await asyncio.gather(
                store.get_request_manager_settings(),
                store.list_pending_request_reviews(limit=50),
            )
            return web.json_response({
                "settings": settings,
                "pending": [{key: row[key] for key in (
                    "id", "kind", "group_id", "initiator_id", "comment", "created_at",
                )} for row in pending],
            })
        _require_access_role(request[ACCESS_KEY], "owner")
        from plugins.request_manager import execute_request_command, parse_request_command

        body = await _request_body(request)
        command = body.get("command")
        if not isinstance(command, str) or len(command) > 500:
            raise InputError("请求管理命令无效。")
        arguments = parse_request_command(command)
        if arguments is None:
            raise InputError("请求管理命令未识别。")
        if arguments and arguments[0] in {"同意", "拒绝"}:
            if body.get("confirmed") is not True:
                raise InputError("操作尚未确认。")
            if request[ACCESS_KEY].bot is None:
                raise InputError("Bot 当前离线，不能审核请求。")
        result = await execute_request_command(
            request[ACCESS_KEY].bot, arguments, actor_id=request[SESSION_KEY].actor_id,
        )
        return web.json_response({"ok": True, "result": result})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("后台请求管理操作失败")
        return _json_error("请求管理暂不可用。稍后再试。", status=500)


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
    except ConfigApplyError as error:
        return web.json_response({"error": str(error), "saved": True}, status=500)
    except Exception:
        logger.exception("Web 管理后台修改插件状态失败")
        return _json_error("修改插件状态失败。", status=500)


async def maintain_plugin(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[ACCESS_KEY], "owner")
        body = await _request_body(request)
        plugin, action = body.get("plugin"), body.get("action")
        if not isinstance(plugin, str) or plugin not in PLUGIN_LABELS:
            raise InputError("插件不存在。")
        if not isinstance(action, str) or action not in {
            "disable", "clear_cache", "disable_and_clear",
        }:
            raise InputError("不支持的插件操作。")
        if body.get("confirmed") is not True:
            raise InputError("请先确认停用或清理缓存操作。")
        freed_bytes = await plugin_settings.maintain(
            plugin=plugin, action=action, actor_id=request[SESSION_KEY].actor_id,
        )
        await _record_web_audit(
            request, action="web_plugin_maintenance", target_group_id=None,
            detail=f"plugin={plugin};action={action};freed_bytes={freed_bytes}",
        )
        return web.json_response({"ok": True, "freed_bytes": freed_bytes})
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except (InputError, ValueError) as error:
        return _json_error(str(error), status=400)
    except ConfigApplyError as error:
        return web.json_response({"error": str(error), "saved": True}, status=500)
    except Exception:
        logger.exception("Web 管理后台插件维护失败")
        return _json_error("插件操作未完成，请刷新状态后重试。", status=500)


async def ai_settings(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[VIEW_ACCESS_KEY], "owner")
        if request.method == "POST":
            _require_access_role(request[ACCESS_KEY], "owner")
            await save_ai_settings(
                plugin_config,
                await _request_body(request),
                actor_id=request[SESSION_KEY].actor_id,
            )
            await _record_web_audit(
                request,
                action="web_ai_settings",
                target_group_id=None,
                detail=f"protocol={plugin_config.llm_protocol}",
            )
        return web.json_response(describe_ai_settings(plugin_config))
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.error("Web 管理后台读写 AI 连接配置失败")
        return _json_error("读写 AI 连接配置失败。", status=500)


async def call_admin_rules(request: web.Request) -> web.Response:
    try:
        _require_access_role(request[VIEW_ACCESS_KEY], "owner")
        from plugins.call_admin import keyword_pattern, plugin_config as call_config

        keywords = sorted(call_config.call_admin_keywords, key=lambda word: (-len(word), word))
        return web.json_response({
            "fixed_keyword": "呼叫管理",
            "keywords": keywords,
            "reminder_patterns": call_config.call_admin_reminder_patterns,
            "keyword_pattern": keyword_pattern(sorted(set(keywords) | {"呼叫管理"}, key=len, reverse=True)),
        })
    except PermissionDenied as error:
        return _json_error(str(error), status=403)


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
    except ConfigApplyError as error:
        return web.json_response({"error": str(error), "saved": True}, status=500)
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
        if request.method != "GET":
            await _require_shared_group_access(access, scope_id)
    else:
        raise InputError("问答作用域无效。")
    return scope_type, scope_id, actor_role


def _qa_entry(row: dict[str, Any]) -> dict[str, Any]:
    from plugins.manager_suite.qa import answer_blocks, image_filenames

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
    from plugins.manager_suite.qa import image_filenames, qa_image_path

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
    from plugins.manager_suite.qa import cleanup_image_filenames, save_qa_image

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
    from plugins.manager_suite.qa import validate_qa_payload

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
    from plugins.manager_suite.qa import answer_blocks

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
    from plugins.manager_suite.qa import (
        answer_image_filenames,
        answer_text_from_blocks,
        image_filenames,
        validate_qa_payload,
    )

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
    from plugins.manager_suite.qa import cleanup_image_filenames, normalize_qa_text, qa_cache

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
    from plugins.manager_suite.qa import (
        cleanup_image_filenames,
        image_filenames,
        normalize_qa_text,
        qa_cache,
    )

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
    from plugins.manager_suite.qa import cleanup_image_filenames, image_filenames, qa_cache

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
    from plugins.manager_suite.qa import qa_cache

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


async def _group_management_snapshots(
    group_ids: list[int],
    access: SessionAccess | None = None,
) -> list[dict[str, Any]]:
    groups = await store.list_group_management_snapshots(group_ids)
    for group in groups:
        actor_role = "owner" if access is None else _access_role(access, group["group_id"])
        if not role_allows(actor_role, "group_owner"):
            group.update(
                verification=None,
                verification_questions=[],
                forbidden_words=[],
                whitelist=[],
            )
    return groups


async def _manager_management_state(
    access: SessionAccess | None = None,
) -> dict[str, Any]:
    global_access = access is None or role_allows(
        access.actor_role,
        "super_admin",
    )
    group_ids = sorted(
        plugin_settings.allowed_group_ids() if access is None
        else _visible_group_ids(access, plugin_settings.allowed_group_ids())
    )
    groups = await _group_management_snapshots(group_ids, access)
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
        if access is not None and access.actor_role == "super_admin":
            management_groups = [group for group in management_groups if int(group["id"]) in access.management_group_ids]
            global_settings = {key: value for key, value in global_settings.items() if int(key) in access.management_group_ids}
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
        audits, aliases, locks = await asyncio.gather(
            store.list_audit_logs(group_ids=group_ids, limit=50),
            store.list_group_aliases(),
            store.list_group_locks(),
        )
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
    if access is not None and access.actor_role == "super_admin":
        visible = set(group_ids)
        audits = [row for row in audits if row.get("target_group_id") in visible]
        aliases = [row for row in aliases if role_allows(_access_role(access, int(row["group_id"])), "admin")]
        locks = [row for row in locks if role_allows(_access_role(access, int(row["group_id"])), "admin")]
        global_settings = {
            group_id: dict(row, entry_group_id=None)
            if row.get("entry_group_id") is not None and not role_allows(_access_role(access, row["entry_group_id"]), "admin") else row
            for group_id, row in global_settings.items()
        }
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
        None if access is None or access.actor_role == "owner"
        else _visible_group_ids(access, plugin_settings.allowed_group_ids())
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
                "events": [asdict(item) for item in events
                           if accessible_group_ids is None or item.scope_group_id is None
                           or item.scope_group_id in accessible_group_ids],
                "candidates": candidates,
                "subscriptions": [item for item in subscriptions
                                  if accessible_group_ids is None
                                  or int(item["group_id"]) in accessible_group_ids],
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
                "cooldown_count": (
                    sum(accessible_group_ids is None or key[0] in accessible_group_ids for key in cooldowns)
                    if global_access else None
                ),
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
        section = request.query.get("section", "all")
        if section == "commands":
            return web.json_response({
                "commands": _command_catalog(access),
                "manager": {"groups": []},
                "plugins": {},
            })
        if section == "group":
            group_id = _positive_int(request.query.get("group_id"), "请选择群聊。")
            _require_access_role(access, "admin", group_id=group_id)
            if group_id not in plugin_settings.allowed_group_ids():
                raise PermissionDenied("此群未启用群管理。")
            groups = await _group_management_snapshots([group_id], access)
            return web.json_response({
                "commands": {},
                "manager": {"groups": groups},
                "plugins": {},
            })
        if section != "all":
            raise InputError("不支持的管理状态范围。")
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
    except PermissionDenied as error:
        return _json_error(str(error), status=403)
    except InputError as error:
        return _json_error(str(error), status=400)
    except Exception:
        logger.exception("Web 管理后台读取全功能状态失败")
        return _json_error("读取管理状态失败。", status=500)


def _web_command_event(command: str, actor_id: int) -> WebCommandEvent:
    return WebCommandEvent(command, actor_id)


async def _check_manager_command_access(parsed: ParsedCommand, access: SessionAccess) -> None:
    _require_access_role(access, parsed.spec.minimum_role, group_id=parsed.target_group_id)
    if access.actor_role != "super_admin":
        return
    handler = parsed.spec.handler
    arguments = parsed.arguments.strip()
    if handler == "group_alias" and arguments:
        parts = arguments.split()
        token = parts[1] if parts[0] == "删" and len(parts) > 1 else parts[0]
        if token.isdecimal():
            _require_access_role(access, "super_admin", group_id=int(token))
    if arguments and handler in {"management_groups", "response_blocked_users", "recent_speech_setting"}:
        raise PermissionDenied("此操作涉及全局配置，请由 Bot 所有者执行。")
    if handler == "join_review" and arguments and parsed.target_group_id is not None:
        setting = await store.get_join_review_setting(parsed.target_group_id)
        if setting["failure_action"] == "blacklist" or "分组拉黑" in arguments:
            management_group_id = await store.management_group_for_group(parsed.target_group_id)
            await _require_shared_group_access(access, management_group_id)
    if handler in {
        "blacklist_add", "blacklist_remove", "blacklist", "global_qa", "global_forbidden_words",
        "global_sync", "global_welcome", "global_stats", "global_lock", "global_unlock", "scan_all",
    }:
        from plugins.manager_suite.management import _split_management_scope

        if handler == "blacklist_add" and parsed.target_group_id is not None:
            management_group_id = await store.management_group_for_group(parsed.target_group_id)
        else:
            group, _ = await _split_management_scope("" if handler == "blacklist_add" else arguments)
            management_group_id = int(group["id"])
        await _require_shared_group_access(access, management_group_id)


async def _execute_manager_command(
    bot: Any,
    command: str,
    session: AdminSession,
    access: SessionAccess | None = None,
) -> tuple[Any, bool]:
    from plugins.manager_suite.management import confirmations, execute_command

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
    await _check_manager_command_access(parsed, access)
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
        parameters={
            "private_chat": True, "bot_mentioned": False,
            "web_group_ids": (_visible_group_ids(access, plugin_settings.allowed_group_ids())
                              if access.actor_role == "super_admin" else None),
            "web_management_group_ids": access.management_group_ids if access.actor_role == "super_admin" else None,
        },
    )
    result = await execute_command(bot, event, ctx)
    confirmation_required = (
        parsed.spec.confirmation
        and bool(ctx.parameters.get("audit_started"))
        and "120 秒" in result
    )
    return result, confirmation_required


async def _confirm_manager_command(bot: Any, session: AdminSession) -> str:
    from plugins.manager_suite.management import confirmations, execute_confirmation

    actor_id = session.actor_id
    draft = confirmations.pop(int(bot.self_id), -actor_id, actor_id)
    if draft is None:
        raise InputError("没有可确认的管理操作，或确认已过期。")
    access = await _session_access(session)
    await _check_manager_command_access(draft.payload["command"], access)
    if "management_group_id" in draft.payload:
        await _require_shared_group_access(access, int(draft.payload["management_group_id"]))
    draft.payload["web_group_ids"] = (_visible_group_ids(access, plugin_settings.allowed_group_ids())
                                      if access.actor_role == "super_admin" else None)
    draft.payload["web_management_group_ids"] = access.management_group_ids if access.actor_role == "super_admin" else None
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
        _require_access_role(access, "super_admin", group_id=group_id)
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
                f"{_format_leads(leads)}。提醒按大致提前时间安排，避开 22:00–09:00。",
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
    if (access.actor_role == "super_admin" and plugin_settings.group_ids("arknights_reminders")
            - _visible_group_ids(access, plugin_settings.group_ids("arknights_reminders"))):
        if arguments == "状态":
            return {"enabled_groups": sorted(_visible_group_ids(
                access, plugin_settings.group_ids("arknights_reminders"),
            ))}, False
        if not arguments.startswith("候选") and arguments not in {"", "帮助"}:
            raise PermissionDenied("共享提醒会影响你无权访问的群，请由 Bot 所有者管理。")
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
                if role_allows(_access_role(access, current), "admin")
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
            raise InputError("设置成员能否开局时，必须填写群号。")
        enabled_text = value[len("成员开始 ") :].strip()
        if enabled_text not in {"开", "关"}:
            raise InputError("成员开始只接受开或关。")
        return await service.set_member_start_enabled(group_id, enabled_text == "开")
    if value.startswith("别名 查看 "):
        return service.operator_alias_text(value[len("别名 查看 ") :].strip())
    if (value.startswith(("别名 删除 ", "别名 添加 "))
            and access.actor_role == "super_admin"
            and plugin_settings.group_ids("operator_guess") - _visible_group_ids(access, plugin_settings.group_ids("operator_guess"))):
        raise PermissionDenied("共享别名会影响你无权访问的群，请由 Bot 所有者管理。")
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
                if role_allows(_access_role(access, group_id), "admin")
            ),
            "cooldown_count": (
                sum(role_allows(_access_role(access, key[0]), "admin") for key in cooldowns)
                if role_allows(access.actor_role, "super_admin")
                else None
            ),
        }
    if value == "清空冷却":
        _require_access_role(access, "super_admin")
        keys = [key for key in cooldowns if role_allows(_access_role(access, key[0]), "admin")]
        count = len(keys)
        for key in keys:
            cooldowns.pop(key, None)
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
    from plugins.manager_suite.management import confirmations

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


async def receive_codex_notification(request: web.Request) -> web.Response:
    from plugins.codex_notify import notification_service

    return await notification_service.receive(request)


async def codex_notification_context(_: web.Application) -> AsyncIterator[None]:
    from plugins.codex_notify import start_codex_notify, stop_codex_notify

    await start_codex_notify()
    try:
        yield
    finally:
        await stop_codex_notify()


def create_app() -> web.Application:
    from plugins.codex_notify.web import routes as codex_routes

    app = web.Application(
        client_max_size=16 * 1024,
        middlewares=[security_headers, authenticate],
    )
    app.add_routes(
        [
            web.get("/", index),
            web.get("/assets/{filename:.*}", frontend_asset),
            web.get("/docs", docs_page),
            web.get("/docs/raw", docs_raw),
            web.get("/tokens.css", admin_tokens),
            web.get("/gongan.png", public_security_filing_icon),
            web.post("/integrations/codex/notify", receive_codex_notification),
            web.post("/api/session", create_session),
            web.get("/api/state", get_state),
            web.post("/api/message-sending", set_message_sending),
            web.post("/api/groups", set_group),
            web.post("/api/groups/batch", batch_groups),
            web.get("/api/management-groups", management_groups),
            web.post("/api/management-groups", management_groups),
            web.get("/api/group-capacity", group_capacity),
            web.get("/api/request-manager", request_manager),
            web.post("/api/request-manager", request_manager),
            web.post("/api/plugins", set_plugin),
            web.post("/api/plugins/maintenance", maintain_plugin),
            web.post("/api/runtime-config", set_runtime_config),
            web.get("/api/call-admin-rules", call_admin_rules),
            web.get("/api/ai-settings", ai_settings),
            web.post("/api/ai-settings", ai_settings),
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
    app.add_routes(codex_routes)
    app.cleanup_ctx.append(codex_notification_context)
    return app


async def start_web_admin() -> None:
    global runner
    from plugins.codex_notify import notification_config

    if not plugin_config.web_admin_public_url:
        if notification_config.codex_notify_enabled:
            raise ValueError("启用 Codex 通知时必须配置 WEB_ADMIN_PUBLIC_URL")
        return
    runner = web.AppRunner(create_app(), access_log=None)
    try:
        await runner.setup()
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


async def stop_web_admin() -> None:
    global runner
    if runner is not None:
        await runner.cleanup()
        runner = None
