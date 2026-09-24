from __future__ import annotations

from collections.abc import Mapping
import inspect
from typing import Any


class ServiceRegistry:
    def __init__(self) -> None:
        self._services: dict[str, Any] = {}

    def register(self, name: str, service: Any) -> None:
        if not name.strip():
            raise ValueError("service name cannot be empty")
        if name in self._services:
            raise ValueError(f"duplicate service name: {name}")
        self._services[name] = service

    def get(self, name: str) -> Any:
        try:
            return self._services[name]
        except KeyError as error:
            raise KeyError(f"unknown framework service: {name}") from error

    def has(self, name: str) -> bool:
        return name in self._services

    def snapshot(self) -> Mapping[str, Any]:
        return dict(self._services)

    async def call(
        self,
        service_name: str,
        method_name: str,
        **kwargs: Any,
    ) -> Any:
        if method_name.startswith("_"):
            raise PermissionError("不能调用私有服务方法")
        target = getattr(self.get(service_name), method_name, None)
        if target is None or not callable(target):
            raise AttributeError(
                f"unknown service method: {service_name}.{method_name}"
            )
        result = target(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result
