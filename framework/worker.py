from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import traceback
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any


@dataclass(slots=True)
class _RPC:
    input_stream: Any
    output_stream: Any
    next_id: int = 0

    async def call(self, method: str, **args: Any) -> Any:
        self.next_id += 1
        request_id = self.next_id
        self.output_stream.write(
            json.dumps(
                {
                    "type": "call",
                    "id": request_id,
                    "method": method,
                    "args": args,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        self.output_stream.flush()
        while True:
            line = await asyncio.to_thread(self.input_stream.readline)
            if not line:
                raise RuntimeError("框架 API 连接已断开。")
            response = json.loads(line)
            if response.get("type") != "response" or response.get("id") != request_id:
                raise RuntimeError("框架 API 返回了无效响应。")
            if not response.get("ok"):
                raise RuntimeError(str(response.get("error", "框架 API 调用失败。")))
            return response.get("result")


class _Store:
    def __init__(self, rpc: _RPC) -> None:
        self._rpc = rpc

    async def get(self, key: str, default: Any = None) -> Any:
        return await self._rpc.call("store.get", key=key, default=default)

    async def set(self, key: str, value: Any) -> None:
        await self._rpc.call("store.set", key=key, value=value)

    async def delete(self, key: str) -> bool:
        return bool(await self._rpc.call("store.delete", key=key))

    async def list(self) -> dict[str, Any]:
        return dict(await self._rpc.call("store.list"))


class _API:
    def __init__(self, rpc: _RPC) -> None:
        self._rpc = rpc
        self.store = _Store(rpc)

    async def call(
        self,
        service_name: str,
        method_name: str,
        **kwargs: Any,
    ) -> Any:
        return await self._rpc.call(
            "service.call",
            service=service_name,
            service_method=method_name,
            kwargs=kwargs,
        )


class _Context:
    def __init__(self, rpc: _RPC, payload: dict[str, Any]) -> None:
        self._rpc = rpc
        self.event = _event(payload["event"])
        self.captures = dict(payload["captures"])
        self.actor_role = payload["actor_role"]
        self.bot_role = payload["bot_role"]
        self.command = payload["command"]
        self.call_stack = tuple(payload["call_stack"])
        self.actor_id = self.event.actor_id
        self.group_id = self.event.group_id or self.event.target_group_id
        self.chat_id = self.event.chat_id
        self.api = _API(rpc)
        self.store = self.api.store

    async def reply(self, payload: Any, target: Any = None) -> None:
        target_data = None
        if target is not None:
            target_data = {
                "kind": target.kind,
                "target_id": target.target_id,
            }
        await self._rpc.call("reply", payload=payload, target=target_data)

    async def run(self, command_text: str) -> Any:
        return await self._rpc.call("run", command_text=command_text)


def _event(payload: dict[str, Any]) -> Any:
    return SimpleNamespace(
        kind=payload["kind"],
        text=payload["text"],
        bot_id=payload["bot_id"],
        actor_id=payload["actor_id"],
        chat_id=payload["chat_id"],
        chat_kind=payload["chat_kind"],
        group_id=payload["group_id"],
        target_group_id=payload["target_group_id"],
        bot_mentioned=payload["bot_mentioned"],
        replying_to_bot=payload["replying_to_bot"],
        data=payload["data"],
    )


def _apply_limits(limits: dict[str, Any]) -> None:
    if os.name != "posix":
        return
    try:
        import resource
    except ImportError:
        return
    cpu_seconds = limits.get("cpu_seconds")
    if cpu_seconds is not None:
        resource.setrlimit(resource.RLIMIT_CPU, (int(cpu_seconds), int(cpu_seconds)))
    memory_bytes = limits.get("memory_bytes")
    if memory_bytes is not None:
        resource.setrlimit(resource.RLIMIT_AS, (int(memory_bytes), int(memory_bytes)))


async def _main() -> None:
    line = await asyncio.to_thread(sys.stdin.readline)
    if not line:
        raise RuntimeError("脚本启动参数为空。")
    request = json.loads(line)
    _apply_limits(request.get("limits") or {})
    protocol_output = sys.stdout
    sys.stdout = open(os.devnull, "w")
    rpc = _RPC(sys.stdin, protocol_output)
    namespace: dict[str, Any] = {"__name__": "__custom_script__"}
    code = compile(request["source"], "<custom-script>", "exec")
    exec(code, namespace, namespace)
    entrypoint = namespace.get(request["entrypoint"])
    if not callable(entrypoint) or not inspect.iscoroutinefunction(entrypoint):
        raise RuntimeError(f"{request['entrypoint']}(ctx) 必须是异步函数。")
    result = await entrypoint(_Context(rpc, request["context"]))
    json.dumps(result, ensure_ascii=False)
    protocol_output.write(
        json.dumps({"type": "result", "result": result}, ensure_ascii=False) + "\n"
    )
    protocol_output.flush()


def main() -> None:
    try:
        asyncio.run(_main())
    except Exception as error:
        message = str(error) or type(error).__name__
        sys.__stdout__.write(
            json.dumps(
                {
                    "type": "error",
                    "error_type": type(error).__name__,
                    "message": message[:4_000],
                    "traceback": traceback.format_exc(limit=8),
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        sys.__stdout__.flush()
        raise SystemExit(1)


if __name__ == "__main__":
    main()
