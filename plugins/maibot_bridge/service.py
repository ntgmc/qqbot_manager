from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import platform
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Mapping
from typing import Any

from nonebot import get_bots, logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent
from nonebot.compat import model_dump
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from plugins.manager_suite.database import plugin_config
from plugins.manager_suite.plugin_settings import plugin_settings

from .config import Config
from .protocol import group_message_event_payload, message_from_onebot


class MaiBotBridgeService:
    """Authenticated, fail-closed OneBot subset backed by the Milky bot."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._server: Server | None = None
        self._connection: ServerConnection | None = None
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._connection_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._message_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._message_groups: OrderedDict[str, int] = OrderedDict()
        self._outbound_times: dict[int, deque[float]] = defaultdict(deque)
        self._dropped_events = 0

    @property
    def connected(self) -> bool:
        return self._connection is not None

    def group_configured(self, group_id: int) -> bool:
        group_id = int(group_id)
        if group_id == int(plugin_config.management_group_id):
            return False
        return plugin_settings.is_enabled("maibot_bridge", group_id)

    def can_reply(self, group_id: int) -> bool:
        return (
            self.config.maibot_bridge_enabled
            and self.config.maibot_bridge_outbound_enabled
            and self.connected
            and self.group_configured(group_id)
        )

    async def start(self) -> None:
        if not self.config.maibot_bridge_enabled or self._server is not None:
            return
        self._server = await serve(
            self._handle_connection,
            self.config.maibot_bridge_host,
            self.config.maibot_bridge_port,
            process_request=self._authorize,
            compression=None,
            ping_interval=20,
            ping_timeout=20,
            max_size=self.config.maibot_bridge_max_message_bytes,
            max_queue=16,
        )
        logger.info(
            "MaiBot 桥接已监听：host={}, port={}, outbound={}",
            self.config.maibot_bridge_host,
            self.config.maibot_bridge_port,
            self.config.maibot_bridge_outbound_enabled,
        )

    async def stop(self) -> None:
        connection = self._connection
        if connection is not None:
            with contextlib.suppress(Exception):
                await connection.close(code=1001, reason="service shutdown")
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        self._connection = None
        self._queue = None

    async def publish_group_message(
        self,
        event: GroupMessageEvent,
        *,
        bot_id: int,
    ) -> bool:
        if not self.config.maibot_bridge_enabled or not self.connected:
            return False
        group_id = int(event.data.peer_id)
        if not self.group_configured(group_id):
            return False

        payload = group_message_event_payload(event, bot_id=bot_id)
        message_id = str(payload["message_id"])
        self._remember_message(message_id, group_id, payload)
        queue = self._queue
        if queue is None:
            return False
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            self._dropped_events += 1
            logger.warning(
                "MaiBot 桥接队列已满，丢弃事件：group_id={}, message_id={}, dropped={}",
                group_id,
                message_id,
                self._dropped_events,
            )
            return False
        return True

    def _authorize(
        self,
        _connection: ServerConnection,
        request: Request,
    ) -> Response | None:
        expected = f"Bearer {self.config.token()}"
        supplied = request.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, expected):
            return self._http_error(401, "Unauthorized", b"Unauthorized\n")
        if self.connected:
            return self._http_error(
                503,
                "Service Unavailable",
                b"Only one MaiBot client is allowed\n",
            )
        return None

    @staticmethod
    def _http_error(status: int, reason: str, body: bytes) -> Response:
        return Response(
            status,
            reason,
            Headers(
                {
                    "Content-Type": "text/plain; charset=utf-8",
                    "Content-Length": str(len(body)),
                }
            ),
            body,
        )

    async def _handle_connection(self, connection: ServerConnection) -> None:
        async with self._connection_lock:
            if self.connected:
                await connection.close(code=1013, reason="client already connected")
                return
            self._connection = connection
            self._queue = asyncio.Queue(
                maxsize=self.config.maibot_bridge_queue_size
            )

        logger.info("MaiBot 适配器已连接")
        writer = asyncio.create_task(
            self._writer_loop(connection),
            name="maibot-bridge-writer",
        )
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(),
            name="maibot-bridge-heartbeat",
        )
        try:
            async for raw_message in connection:
                if not isinstance(raw_message, str):
                    await self._send_response(
                        connection,
                        self._failure(None, 1400, "仅支持 JSON 文本帧"),
                    )
                    continue
                response = await self._handle_action_text(raw_message)
                await self._send_response(connection, response)
        except ConnectionClosed:
            pass
        finally:
            heartbeat.cancel()
            writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            with contextlib.suppress(asyncio.CancelledError):
                await writer
            async with self._connection_lock:
                if self._connection is connection:
                    self._connection = None
                    self._queue = None
            logger.warning("MaiBot 适配器连接已断开")

    async def _writer_loop(self, connection: ServerConnection) -> None:
        while True:
            queue = self._queue
            if queue is None:
                return
            payload = await queue.get()
            try:
                await self._send_response(connection, payload)
            finally:
                queue.task_done()

    async def _heartbeat_loop(self) -> None:
        lifecycle_sent = False
        while True:
            bot = self._current_bot()
            if bot is not None:
                if not lifecycle_sent:
                    await self._enqueue_meta(
                        {
                            "time": int(time.time()),
                            "self_id": int(bot.self_id),
                            "post_type": "meta_event",
                            "meta_event_type": "lifecycle",
                            "sub_type": "connect",
                        }
                    )
                    lifecycle_sent = True
                await self._enqueue_meta(
                    {
                        "time": int(time.time()),
                        "self_id": int(bot.self_id),
                        "post_type": "meta_event",
                        "meta_event_type": "heartbeat",
                        "status": {"online": True, "good": True},
                        "interval": int(
                            self.config.maibot_bridge_heartbeat_seconds * 1000
                        ),
                    }
                )
            await asyncio.sleep(self.config.maibot_bridge_heartbeat_seconds)

    async def _enqueue_meta(self, payload: dict[str, Any]) -> None:
        queue = self._queue
        if queue is None:
            return
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(payload)

    async def _send_response(
        self,
        connection: ServerConnection,
        payload: dict[str, Any],
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        async with self._send_lock:
            await connection.send(encoded)

    async def _handle_action_text(self, raw_message: str) -> dict[str, Any]:
        try:
            payload = json.loads(raw_message)
        except json.JSONDecodeError:
            return self._failure(None, 1400, "请求不是有效 JSON")
        if not isinstance(payload, Mapping):
            return self._failure(None, 1400, "请求必须是 JSON 对象")
        echo = payload.get("echo")
        action = str(payload.get("action") or "").strip()
        params = payload.get("params", {})
        if not action or not isinstance(params, Mapping):
            return self._failure(echo, 1400, "action 或 params 格式无效")
        try:
            data = await asyncio.wait_for(
                self._execute_action(action, params),
                timeout=self.config.maibot_bridge_action_timeout_seconds,
            )
        except asyncio.TimeoutError:
            return self._failure(echo, 1504, "动作执行超时")
        except ValueError as error:
            return self._failure(echo, 1403, str(error))
        except Exception as error:
            logger.exception("MaiBot 桥接动作失败：action={}", action)
            return self._failure(echo, 1500, type(error).__name__)
        return self._success(echo, data)

    async def _execute_action(
        self,
        action: str,
        params: Mapping[str, Any],
    ) -> Any:
        if action == "send_private_msg":
            raise ValueError("MaiBot 不允许发送私聊消息")
        allowed_actions = {
            "get_login_info",
            "get_status",
            "get_version_info",
            "get_group_list",
            "get_group_info",
            "get_group_member_info",
            "get_group_member_list",
            "get_msg",
            "send_poke",
            "send_group_msg",
            "send_msg",
        }
        if action not in allowed_actions:
            raise ValueError(f"不允许的 OneBot 动作：{action}")

        bot = self._require_bot()
        if action == "get_login_info":
            info = await bot.get_login_info()
            return {"user_id": int(info.uin), "nickname": str(info.nickname)}
        if action == "get_status":
            return {"online": True, "good": True, "stat": {}}
        if action == "get_version_info":
            info = await bot.get_impl_info()
            return {
                "app_name": str(info.impl_name),
                "app_version": str(info.impl_version),
                "protocol_version": str(info.qq_protocol_version),
                "runtime_os": platform.system().lower(),
            }
        if action == "get_group_list":
            groups = await bot.get_group_list(
                no_cache=bool(params.get("no_cache", False))
            )
            return [
                self._group_data(group)
                for group in groups
                if self.group_configured(int(group.group_id))
            ]
        if action == "get_group_info":
            group_id = self._allowed_group_id(params.get("group_id"))
            group = await bot.get_group_info(
                group_id=group_id,
                no_cache=bool(params.get("no_cache", False)),
            )
            return self._group_data(group)
        if action == "get_group_member_info":
            group_id = self._allowed_group_id(params.get("group_id"))
            user_id = self._positive_id(params.get("user_id"), "user_id")
            member = await bot.get_group_member_info(
                group_id=group_id,
                user_id=user_id,
                no_cache=bool(params.get("no_cache", False)),
            )
            return self._member_data(member)
        if action == "get_group_member_list":
            group_id = self._allowed_group_id(params.get("group_id"))
            members = await bot.get_group_member_list(
                group_id=group_id,
                no_cache=bool(params.get("no_cache", False)),
            )
            return [self._member_data(member) for member in members]
        if action == "get_msg":
            message_id = str(params.get("message_id") or "").strip()
            payload = self._message_cache.get(message_id)
            if payload is None:
                raise ValueError("消息不在 MaiBot 桥接缓存中")
            return payload
        if action == "send_poke":
            if not self.config.maibot_bridge_outbound_enabled:
                raise ValueError("MaiBot 桥接当前处于只读模式")
            group_id = self._allowed_group_id(params.get("group_id"))
            user_id = self._positive_id(params.get("user_id"), "user_id")
            target_id_value = params.get("target_id")
            if target_id_value is not None and str(target_id_value).strip():
                target_id = self._positive_id(target_id_value, "target_id")
                if target_id != user_id:
                    raise ValueError("target_id 必须与 user_id 一致")
            self._check_outbound_rate(group_id)
            await bot.send_group_nudge(group_id=group_id, user_id=user_id)
            return {}
        if action in {"send_group_msg", "send_msg"}:
            if not self.config.maibot_bridge_outbound_enabled:
                raise ValueError("MaiBot 桥接当前处于只读模式")
            if (
                action == "send_msg"
                and str(params.get("message_type") or "group") != "group"
            ):
                raise ValueError("MaiBot 不允许发送私聊消息")
            group_id = self._allowed_group_id(params.get("group_id"))
            self._check_outbound_rate(group_id)
            message = message_from_onebot(
                params.get("message"),
                group_id=group_id,
                message_groups=self._message_groups,
            )
            result = await bot.send_group_message(group_id=group_id, message=message)
            message_id = int(result.message_seq)
            self._remember_message(
                str(message_id),
                group_id,
                {
                    "time": int(result.time),
                    "self_id": int(bot.self_id),
                    "post_type": "message",
                    "message_type": "group",
                    "sub_type": "normal",
                    "message_id": message_id,
                    "group_id": group_id,
                    "user_id": int(bot.self_id),
                    "message": params.get("message"),
                    "raw_message": "",
                    "sender": {
                        "user_id": int(bot.self_id),
                        "nickname": "MaiBot",
                        "card": "",
                        "role": "member",
                    },
                },
            )
            return {"message_id": message_id, "time": int(result.time)}
        raise ValueError(f"不允许的 OneBot 动作：{action}")

    def _allowed_group_id(self, value: object) -> int:
        group_id = self._positive_id(value, "group_id")
        if not self.group_configured(group_id):
            raise ValueError("目标群未启用 MaiBot 群聊")
        return group_id

    @staticmethod
    def _positive_id(value: object, name: str) -> int:
        text = str(value or "").strip()
        if not text.isdecimal() or int(text) <= 0:
            raise ValueError(f"{name} 必须是正整数")
        return int(text)

    def _check_outbound_rate(self, group_id: int) -> None:
        now = time.monotonic()
        timestamps = self._outbound_times[group_id]
        while timestamps and now - timestamps[0] >= 60:
            timestamps.popleft()
        if (
            len(timestamps)
            >= self.config.maibot_bridge_outbound_messages_per_minute
        ):
            raise ValueError("MaiBot 群消息发送过于频繁")
        timestamps.append(now)

    def _remember_message(
        self,
        message_id: str,
        group_id: int,
        payload: dict[str, Any],
    ) -> None:
        self._message_cache[message_id] = payload
        self._message_cache.move_to_end(message_id)
        self._message_groups[message_id] = group_id
        self._message_groups.move_to_end(message_id)
        while len(self._message_cache) > 2_000:
            oldest, _ = self._message_cache.popitem(last=False)
            self._message_groups.pop(oldest, None)

    @staticmethod
    def _group_data(group: object) -> dict[str, Any]:
        values = model_dump(group)
        return {
            "group_id": int(values["group_id"]),
            "group_name": str(values["group_name"]),
            "member_count": int(values["member_count"]),
            "max_member_count": int(values["max_member_count"]),
        }

    @staticmethod
    def _member_data(member: object) -> dict[str, Any]:
        values = model_dump(member)
        return {
            "group_id": int(values["group_id"]),
            "user_id": int(values["user_id"]),
            "nickname": str(values["nickname"]),
            "card": str(values.get("card") or ""),
            "sex": str(values.get("sex") or "unknown"),
            "age": 0,
            "area": "",
            "level": str(values.get("level") or ""),
            "qq_level": int(values.get("level") or 0),
            "join_time": int(values.get("join_time") or 0),
            "last_sent_time": int(values.get("last_sent_time") or 0),
            "title_expire_time": 0,
            "unfriendly": False,
            "card_changeable": False,
            "role": str(values.get("role") or "member"),
            "title": str(values.get("title") or ""),
            "shut_up_timestamp": int(values.get("shut_up_end_time") or 0),
        }

    @staticmethod
    def _current_bot() -> Bot | None:
        for bot in get_bots().values():
            if isinstance(bot, Bot):
                return bot
        return None

    def _require_bot(self) -> Bot:
        bot = self._current_bot()
        if bot is None:
            raise RuntimeError("Milky Bot 尚未连接")
        return bot

    @staticmethod
    def _success(echo: object, data: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "retcode": 0,
            "data": data,
            "message": "",
            "wording": "",
            "echo": echo,
        }

    @staticmethod
    def _failure(echo: object, retcode: int, message: str) -> dict[str, Any]:
        return {
            "status": "failed",
            "retcode": retcode,
            "data": None,
            "message": message,
            "wording": message,
            "echo": echo,
        }
