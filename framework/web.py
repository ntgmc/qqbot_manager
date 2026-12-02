from __future__ import annotations

import inspect
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from aiohttp import web

from .configuration import (
    CommandConfig,
    CommandManager,
    CommandSnapshot,
    RevisionConflict,
)
from .models import DispatchOutcome, Role, StandardEvent
from .runner import ScriptError


Authorizer = Callable[[Any], bool | Awaitable[bool]]


class FrameworkWebAPI:
    def __init__(self, manager: CommandManager, authorize: Authorizer) -> None:
        self.manager = manager
        self.authorize = authorize

    def create_app(self) -> web.Application:
        app = web.Application(
            client_max_size=2 * 1024 * 1024,
            middlewares=[_security_headers],
        )
        app.add_routes(
            [
                web.get("/", self.index),
                web.get("/api/commands", self.list_commands),
                web.get("/api/commands/{name}", self.get_command),
                web.get("/api/command", self.get_command),
                web.put("/api/commands/{name}", self.save_command),
                web.put("/api/command", self.save_command),
                web.delete("/api/commands/{name}", self.delete_command),
                web.delete("/api/command", self.delete_command),
                web.post("/api/commands/{name}/validate", self.validate_command),
                web.post("/api/commands/validate", self.validate_command),
                web.post("/api/commands/reorder", self.reorder_commands),
                web.post("/api/commands/publish", self.publish_commands),
                web.post("/api/commands/execute", self.execute_command),
            ]
        )
        return app

    async def index(self, _: Any) -> web.Response:
        return web.Response(
            text=FRAMEWORK_PAGE_HTML,
            content_type="text/html",
            charset="utf-8",
        )

    async def list_commands(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        return web.json_response(_snapshot_payload(await self.manager.repository.snapshot()))

    async def get_command(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        name = _command_name(request)
        if not name:
            return _error("name is required", 400)
        snapshot = await self.manager.repository.snapshot()
        draft = _find(snapshot.drafts, name)
        published = _find(snapshot.published, name)
        if draft is None and published is None:
            return _error("command not found", 404)
        return web.json_response(
            {
                "revision": snapshot.revision,
                "draft": None if draft is None else draft.to_mapping(),
                "published": None if published is None else published.to_mapping(),
            }
        )

    async def save_command(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        try:
            body = await _json_object(request)
            name = _command_name(request, body)
            if not name:
                raise ValueError("name is required")
            document = dict(body)
            document["name"] = name
            expected_revision = _expected_revision(document)
            document.pop("expected_revision", None)
            snapshot = await self.manager.save_draft(
                document,
                expected_revision=expected_revision,
            )
            return web.json_response(_snapshot_payload(snapshot), status=200)
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (ScriptError, ValueError, TypeError, json.JSONDecodeError) as error:
            return _error(str(error), 400)

    async def delete_command(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        try:
            body = await _json_object(request)
            name = _command_name(request, body)
            if not name:
                raise ValueError("name is required")
            snapshot = await self.manager.delete_draft(
                name,
                expected_revision=_expected_revision(body),
            )
            return web.json_response(_snapshot_payload(snapshot))
        except KeyError:
            return _error("command not found", 404)
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (ScriptError, ValueError, TypeError, json.JSONDecodeError) as error:
            return _error(str(error), 400)

    async def validate_command(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        try:
            body = await _json_object(request)
            name = _command_name(request, body)
            if not name:
                raise ValueError("name is required")
            body["name"] = name
            body.pop("expected_revision", None)
            command = await self.manager.validate(body)
            return web.json_response({"valid": True, "command": command.to_mapping()})
        except (ScriptError, ValueError, TypeError, json.JSONDecodeError) as error:
            return web.json_response({"valid": False, "error": str(error)}, status=400)

    async def publish_commands(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        try:
            body = await _json_object(request)
            snapshot = await self.manager.publish(
                expected_revision=_expected_revision(body),
            )
            return web.json_response(_snapshot_payload(snapshot))
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (ScriptError, ValueError, TypeError, json.JSONDecodeError) as error:
            return _error(str(error), 400)

    async def reorder_commands(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        try:
            body = await _json_object(request)
            names = body.get("names")
            if not isinstance(names, list) or any(
                not isinstance(name, str) for name in names
            ):
                raise ValueError("names must be a list of strings")
            snapshot = await self.manager.reorder(
                names,
                expected_revision=_expected_revision(body),
            )
            return web.json_response(_snapshot_payload(snapshot))
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            return _error(str(error), 400)

    async def execute_command(self, request: web.Request) -> web.Response:
        if (response := await self._require_owner(request)) is not None:
            return response
        try:
            body = await _json_object(request)
            document = body.get("command")
            if document is None:
                name = body.get("name")
                if not isinstance(name, str):
                    raise ValueError("name is required when command is omitted")
                snapshot = await self.manager.repository.snapshot()
                config = _find(snapshot.drafts, name)
                if config is None:
                    raise KeyError(name)
                document = config
            event = _event_from_mapping(body.get("event"))
            outcome = await self.manager.execute(
                document,
                event,
                actor_role=body.get("actor_role", Role.MEMBER.value),
                bot_role=body.get("bot_role", Role.MEMBER.value),
            )
            return web.json_response(_outcome_payload(outcome))
        except KeyError:
            return _error("command not found", 404)
        except (ScriptError, ValueError, TypeError, json.JSONDecodeError) as error:
            return _error(str(error), 400)

    async def _require_owner(self, request: Any) -> web.Response | None:
        try:
            allowed = self.authorize(request)
            if inspect.isawaitable(allowed):
                allowed = await allowed
        except Exception:
            return _error("owner authorization failed", 503)
        return None if allowed else _error("owner permission required", 403)


def bearer_token_authorizer(token: str) -> Authorizer:
    if not token:
        raise ValueError("owner token cannot be empty")
    expected = f"Bearer {token}"

    def authorize(request: Any) -> bool:
        actual = request.headers.get("Authorization", "")
        return secrets.compare_digest(actual, expected)

    return authorize


class NoneBotWebMount:
    def __init__(
        self,
        api: FrameworkWebAPI,
        *,
        host: str,
        port: int,
    ) -> None:
        self.api = api
        self.host = host
        self.port = port
        self.bound_port: int | None = None
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None

    @property
    def active(self) -> bool:
        return self.runner is not None

    async def start(self) -> None:
        if self.runner is not None:
            return
        await self.api.manager.load()
        runner = web.AppRunner(self.api.create_app(), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host=self.host, port=self.port)
        try:
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        self.runner = runner
        self.site = site
        server = site._server
        sockets = None if server is None else server.sockets
        self.bound_port = None if not sockets else int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        runner = self.runner
        self.runner = None
        self.site = None
        self.bound_port = None
        if runner is not None:
            await runner.cleanup()


def install_nonebot_web(
    api: FrameworkWebAPI,
    *,
    driver: Any | None = None,
    host: str = "127.0.0.1",
    port: int,
) -> NoneBotWebMount:
    from nonebot import get_driver

    if not host:
        raise ValueError("web host cannot be empty")
    if not isinstance(port, int) or not 0 <= port <= 65_535:
        raise ValueError("web port must be between 0 and 65535")
    driver = driver or get_driver()
    mount = NoneBotWebMount(api, host=host, port=port)
    driver.on_startup(mount.start)
    driver.on_shutdown(mount.stop)
    return mount


async def _json_object(request: web.Request) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError("request body must be an object")
    return body


def _command_name(request: Any, body: Mapping[str, Any] | None = None) -> str:
    match_info = getattr(request, "match_info", {})
    query = getattr(request, "query", {})
    value = match_info.get("name") or query.get("name")
    if value is None and body is not None:
        value = body.get("name")
    return value.strip() if isinstance(value, str) else ""


def _expected_revision(body: Mapping[str, Any]) -> int | None:
    value = body.get("expected_revision")
    if value is None:
        return None
    if not isinstance(value, int) or value < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    return value


def _find(commands: tuple[CommandConfig, ...], name: str) -> CommandConfig | None:
    return next((command for command in commands if command.name == name), None)


def _snapshot_payload(snapshot: CommandSnapshot) -> dict[str, Any]:
    return {
        "revision": snapshot.revision,
        "drafts": [command.to_mapping() for command in snapshot.drafts],
        "published": [command.to_mapping() for command in snapshot.published],
    }


def _event_from_mapping(value: Any) -> StandardEvent:
    if not isinstance(value, Mapping):
        raise ValueError("event must be an object")
    allowed = {
        "kind",
        "text",
        "bot_id",
        "actor_id",
        "chat_id",
        "chat_kind",
        "group_id",
        "target_group_id",
        "bot_mentioned",
        "replying_to_bot",
        "data",
    }
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"unknown event fields: {', '.join(sorted(unknown))}")
    data = value.get("data", {})
    if not isinstance(data, Mapping):
        raise ValueError("event.data must be an object")
    return StandardEvent(
        kind=value.get("kind", "message"),
        text=value.get("text", ""),
        bot_id=value.get("bot_id", 0),
        actor_id=value.get("actor_id"),
        chat_id=value.get("chat_id"),
        chat_kind=value.get("chat_kind"),
        group_id=value.get("group_id"),
        target_group_id=value.get("target_group_id"),
        bot_mentioned=value.get("bot_mentioned", False),
        replying_to_bot=value.get("replying_to_bot", False),
        data=dict(data),
    )


def _outcome_payload(outcome: DispatchOutcome) -> dict[str, Any]:
    return {
        "status": outcome.status.value,
        "command": outcome.command,
        "result": _jsonable(outcome.result),
        "replies": [
            {
                "target": {
                    "kind": reply.target.kind,
                    "target_id": reply.target.target_id,
                },
                "payload": _jsonable(reply.payload),
                "bot_id": reply.bot_id,
            }
            for reply in outcome.replies
        ],
        "denial": (
            None
            if outcome.denial is None
            else {
                "reason": outcome.denial.reason,
                "detail": outcome.denial.detail,
            }
        ),
        "error": None if outcome.error is None else str(outcome.error),
    }


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
    except TypeError:
        return str(value)
    return value


def _error(message: str, status: int) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def _security_headers(request: web.Request, handler: Any) -> web.StreamResponse:
    response = await handler(request)
    _add_security_headers(response.headers)
    return response


def _add_security_headers(headers: Any) -> None:
    headers.update(
        {
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": (
                "default-src 'none'; connect-src 'self'; "
                "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
    )


FRAMEWORK_PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bot 自定义命令</title>
<style>
:root{color-scheme:dark;--bg:#101319;--panel:#181d26;--line:#2d3543;--text:#e8edf5;--muted:#98a4b5;--accent:#67b7ff;--danger:#ff7d8a}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,sans-serif}button,input,select,textarea{font:inherit;color:inherit;background:#11161e;border:1px solid var(--line);border-radius:6px;padding:8px}button{cursor:pointer}button:hover{border-color:var(--accent)}textarea{width:100%;min-height:76px;resize:vertical;font-family:ui-monospace,monospace}.app{display:grid;grid-template-columns:270px 1fr;min-height:100vh}.side{border-right:1px solid var(--line);padding:16px;background:var(--panel)}.main{padding:18px;overflow:auto}.toolbar,.actions,.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.toolbar{margin-bottom:14px}.toolbar input{flex:1;min-width:180px}.list{display:grid;gap:6px;margin-top:12px}.item{display:grid;grid-template-columns:1fr auto auto;gap:4px;align-items:center;padding:7px;border:1px solid var(--line);border-radius:7px}.item.active{border-color:var(--accent)}.item button:first-child{text-align:left;border:0;background:transparent}.published{color:#73dc9b;font-size:12px}.grid{display:grid;grid-template-columns:repeat(3,minmax(160px,1fr));gap:12px}.field{display:grid;gap:5px}.wide{grid-column:1/-1}.checks{display:flex;gap:12px;flex-wrap:wrap;padding:7px;border:1px solid var(--line);border-radius:6px}.checks label{display:flex;gap:5px;align-items:center}.section{margin:16px 0;padding:14px;border:1px solid var(--line);border-radius:8px;background:var(--panel)}.section h2{font-size:15px;margin:0 0 12px}.actions{position:sticky;bottom:0;padding:12px 0;background:linear-gradient(transparent,var(--bg) 22%)}.danger{border-color:#74343c;color:var(--danger)}pre{white-space:pre-wrap;word-break:break-word;background:#0b0e13;padding:12px;border-radius:7px;min-height:55px;color:#c7d4e6}@media(max-width:850px){.app{grid-template-columns:1fr}.side{border-right:0;border-bottom:1px solid var(--line)}.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="app">
<aside class="side">
  <h1 style="font-size:18px;margin-top:0">命令顺序</h1>
  <div class="toolbar"><input id="token" type="password" placeholder="所有者访问 Token"><button id="reload">加载</button></div>
  <div class="row"><button id="new">新建命令</button><button id="publish">发布全部草稿</button></div>
  <p id="revision" style="color:var(--muted)">revision: -</p>
  <div id="commands" class="list"></div>
</aside>
<main class="main">
<div class="section">
<h2>匹配与权限</h2>
<div class="grid">
  <label class="field">名称<input id="name"></label>
  <label class="field">顺序<input id="order" type="number" min="0"></label>
  <label class="field">匹配模式<input id="pattern"></label>
  <label class="field">触发方式<select id="address"><option value="any">任意</option><option value="mention">提及 Bot</option><option value="reply">回复 Bot</option><option value="mention_or_reply">提及或回复</option></select></label>
  <label class="field">最低用户角色<select id="role"><option value="member">成员</option><option value="admin">管理员</option><option value="group_owner">群主</option><option value="super_admin">超管</option><option value="owner">所有者</option></select></label>
  <label class="field">Bot 最低角色<select id="botRole"><option value="">无</option><option value="admin">管理员</option><option value="group_owner">群主</option></select></label>
  <div class="field wide">事件类型<div id="events" class="checks"></div></div>
  <div class="field wide">会话类型<div id="chats" class="checks"></div></div>
  <div class="field wide checks"><label><input id="regex" type="checkbox">正则完整匹配</label><label><input id="enabled" type="checkbox">启用</label></div>
  <label class="field wide">自定义拦截提示<input id="intercept" placeholder="留空使用框架默认提示"></label>
</div>
</div>
<div class="section">
<h2>回复、限频与并发</h2>
<div class="grid">
  <label class="field">回复目标<select id="replyKind"><option value="current_chat">当前会话</option><option value="current_group">当前群</option><option value="actor_private">触发者私聊</option><option value="group">指定群</option><option value="private">指定私聊</option></select></label>
  <label class="field">目标 ID<input id="replyId" type="number" min="1"></label>
  <label class="field">发送间隔（秒）<input id="interval" type="number" min="0" step="0.1"></label>
  <label class="field wide">限频键<input id="rateKey"></label>
  <label class="field wide">滚动窗口 JSON<textarea id="windows" placeholder='[{"max_calls":2,"seconds":60}]'></textarea></label>
  <label class="field">并发方式<select id="concurrency"><option value="parallel">并行</option><option value="serial">排队</option><option value="drop">执行中拒绝</option></select></label>
  <label class="field">队列上限<input id="queue" type="number" min="0"></label>
</div>
</div>
<div class="section">
<h2>定时触发（间隔为 0 时关闭）</h2>
<div class="grid">
  <label class="field">定时间隔（秒）<input id="timerInterval" type="number" min="0" step="0.1" value="0"></label>
  <label class="field">首次延迟（秒）<input id="timerDelay" type="number" min="0" step="0.1" placeholder="默认等于间隔"></label>
  <label class="field">执行 Bot ID<input id="timerBot" type="number" min="1"></label>
  <label class="field">目标群 ID<input id="timerGroup" type="number" min="1" placeholder="可选；用于群上下文和权限"></label>
  <label class="field wide">定时事件文本<input id="timerText" placeholder="默认使用命令名称，需匹配上方模式"></label>
</div>
</div>
<div class="section">
<h2>Python 代码</h2>
<label class="field">async def run(ctx)<textarea id="source" style="min-height:230px"></textarea></label>
<label class="field" style="margin-top:12px">可选 async def check(ctx)<textarea id="check"></textarea></label>
</div>
<div class="section">
<h2>试运行（不会发送真实消息）</h2>
<div class="grid">
  <label class="field wide">事件文本<input id="testText"></label>
  <label class="field">事件类型<select id="testKind"><option>message</option><option>request</option><option>notice</option><option>timer</option><option>startup</option><option>shutdown</option></select></label>
  <label class="field">会话类型<select id="testChat"><option value="private">私聊</option><option value="group">群聊</option><option value="">无</option></select></label>
  <label class="field">触发者角色<select id="testRole"><option value="member">成员</option><option value="admin">管理员</option><option value="group_owner">群主</option><option value="super_admin">超管</option><option value="owner">所有者</option></select></label>
  <label class="field">Bot 角色<select id="testBotRole"><option value="member">成员</option><option value="admin">管理员</option><option value="group_owner">群主</option></select></label>
  <label class="field">Bot ID<input id="testBot" type="number" value="1"></label>
  <label class="field">触发者 ID<input id="testActor" type="number" value="10"></label>
  <label class="field">会话/群 ID<input id="testChatId" type="number" value="20"></label>
  <div class="field checks"><label><input id="testMention" type="checkbox">已提及 Bot</label><label><input id="testReply" type="checkbox">正回复 Bot</label></div>
</div>
</div>
<div class="actions"><button id="validate">校验</button><button id="save">保存草稿</button><button id="execute">试运行</button><button id="delete" class="danger">删除草稿</button></div>
<pre id="status">请填写所有者 Token，再点击“加载”。</pre>
</main>
</div>
<script>
const $=id=>document.getElementById(id), root=location.pathname.endsWith('/')?location.pathname.slice(0,-1):location.pathname, api=root+'/api';
const eventValues=['message','request','notice','timer','startup','shutdown'], chatValues=['private','group','other'];
let state={revision:0,drafts:[],published:[]}, selected='';
function checks(id,values){$(id).replaceChildren(...values.map(v=>{const l=document.createElement('label'),i=document.createElement('input');i.type='checkbox';i.value=v;l.append(i,v);return l}))}
checks('events',eventValues);checks('chats',chatValues);
function headers(){const token=$('token').value;sessionStorage.setItem('frameworkOwnerToken',token);return {'Authorization':'Bearer '+token,'Content-Type':'application/json'}}
async function request(path,options={}){const response=await fetch(api+path,{...options,headers:{...headers(),...(options.headers||{})}}),data=await response.json().catch(()=>({error:'无效响应'}));if(!response.ok)throw new Error(data.error||JSON.stringify(data));return data}
function status(value){$('status').textContent=typeof value==='string'?value:JSON.stringify(value,null,2)}
function setChecked(id,values){for(const input of $(id).querySelectorAll('input'))input.checked=values.includes(input.value)}
function blank(){const order=state.drafts.reduce((m,c)=>Math.max(m,c.order),-1)+1;return {name:'',pattern:'',source:'async def run(ctx):\n    return "ok"',order,check_source:null,event_kinds:['message'],chat_kinds:['private','group'],regex:true,address_mode:'any',minimum_role:'member',bot_minimum_role:null,intercept:null,default_reply_target:{kind:'current_chat',target_id:null},rate_limit:{interval_seconds:0,windows:[],key:'{command}:{bot_id}:{chat_id}:{actor_id}'},concurrency:'parallel',queue_limit:0,timer:null,enabled:true}}
function write(c){const timer=c.timer||{};selected=c.name;$('name').value=c.name;$('name').disabled=Boolean(c.name);$('order').value=c.order;$('pattern').value=c.pattern;$('source').value=c.source;$('check').value=c.check_source||'';setChecked('events',c.event_kinds);setChecked('chats',c.chat_kinds);$('regex').checked=c.regex;$('enabled').checked=c.enabled;$('address').value=c.address_mode;$('role').value=c.minimum_role;$('botRole').value=c.bot_minimum_role||'';$('intercept').value=c.intercept||'';$('replyKind').value=c.default_reply_target.kind;$('replyId').value=c.default_reply_target.target_id||'';$('interval').value=c.rate_limit.interval_seconds;$('windows').value=JSON.stringify(c.rate_limit.windows);$('rateKey').value=c.rate_limit.key;$('concurrency').value=c.concurrency;$('queue').value=c.queue_limit;$('timerInterval').value=timer.interval_seconds||0;$('timerDelay').value=timer.initial_delay_seconds??'';$('timerBot').value=timer.bot_id||'';$('timerGroup').value=timer.target_group_id||'';$('timerText').value=timer.event_text||'';$('testText').value=c.regex?'':c.pattern;render()}
function read(){const kind=$('replyKind').value,explicit=['group','private'].includes(kind),windows=JSON.parse($('windows').value||'[]'),timerInterval=Number($('timerInterval').value),timer=timerInterval>0?{interval_seconds:timerInterval,initial_delay_seconds:$('timerDelay').value===''?null:Number($('timerDelay').value),bot_id:Number($('timerBot').value),event_text:$('timerText').value.trim()||$('name').value.trim(),target_group_id:$('timerGroup').value===''?null:Number($('timerGroup').value)}:null;return {name:$('name').value.trim(),pattern:$('pattern').value,source:$('source').value,order:Number($('order').value),check_source:$('check').value.trim()||null,event_kinds:[...$('events').querySelectorAll('input:checked')].map(x=>x.value),chat_kinds:[...$('chats').querySelectorAll('input:checked')].map(x=>x.value),regex:$('regex').checked,address_mode:$('address').value,minimum_role:$('role').value,bot_minimum_role:$('botRole').value||null,intercept:$('intercept').value||null,default_reply_target:{kind,target_id:explicit?Number($('replyId').value):null},rate_limit:{interval_seconds:Number($('interval').value),windows,key:$('rateKey').value},concurrency:$('concurrency').value,queue_limit:Number($('queue').value),timer,enabled:$('enabled').checked}}
function apply(data){state=data;$('revision').textContent='revision: '+state.revision;if(selected){const found=state.drafts.find(c=>c.name===selected);if(found)write(found)}render()}
function render(){const published=new Set(state.published.map(c=>c.name));$('commands').replaceChildren(...state.drafts.map((c,index)=>{const row=document.createElement('div');row.className='item'+(c.name===selected?' active':'');const pick=document.createElement('button');pick.textContent=(index+1)+'. '+c.name+(published.has(c.name)?' ✓':'');pick.onclick=()=>write(c);const up=document.createElement('button');up.textContent='↑';up.disabled=index===0;up.onclick=()=>move(index,-1);const down=document.createElement('button');down.textContent='↓';down.disabled=index===state.drafts.length-1;down.onclick=()=>move(index,1);row.append(pick,up,down);return row}))}
async function load(){try{apply(await request('/commands'));if(!selected&&state.drafts[0])write(state.drafts[0]);status('已加载')}catch(e){status(e.message)}}
async function move(index,delta){const names=state.drafts.map(c=>c.name),target=index+delta;[names[index],names[target]]=[names[target],names[index]];try{apply(await request('/commands/reorder',{method:'POST',body:JSON.stringify({names,expected_revision:state.revision})}));status('顺序已保存')}catch(e){status(e.message)}}
$('token').value=sessionStorage.getItem('frameworkOwnerToken')||'';$('reload').onclick=load;$('new').onclick=()=>write(blank());
$('validate').onclick=async()=>{try{status(await request('/commands/validate',{method:'POST',body:JSON.stringify(read())}))}catch(e){status(e.message)}};
$('save').onclick=async()=>{try{const c=read();if(!c.name)throw new Error('名称不能为空');selected=c.name;apply(await request('/command',{method:'PUT',body:JSON.stringify({...c,expected_revision:state.revision})}));status('草稿已保存')}catch(e){status(e.message)}};
$('delete').onclick=async()=>{try{if(!selected||!confirm('删除草稿 '+selected+'？'))return;apply(await request('/command',{method:'DELETE',body:JSON.stringify({name:selected,expected_revision:state.revision})}));selected='';write(state.drafts[0]||blank());status('草稿已删除')}catch(e){status(e.message)}};
$('publish').onclick=async()=>{try{if(!confirm('发布全部草稿并立即替换运行时命令？'))return;apply(await request('/commands/publish',{method:'POST',body:JSON.stringify({expected_revision:state.revision})}));status('发布成功')}catch(e){status(e.message)}};
$('execute').onclick=async()=>{try{const chat=$('testChat').value,id=Number($('testChatId').value)||null,event={kind:$('testKind').value,text:$('testText').value,bot_id:Number($('testBot').value),actor_id:Number($('testActor').value),chat_id:id,chat_kind:chat||null,group_id:chat==='group'?id:null,bot_mentioned:$('testMention').checked,replying_to_bot:$('testReply').checked,data:{}};status(await request('/commands/execute',{method:'POST',body:JSON.stringify({command:read(),event,actor_role:$('testRole').value,bot_role:$('testBotRole').value})}))}catch(e){status(e.message)}};
</script>
</body>
</html>"""
