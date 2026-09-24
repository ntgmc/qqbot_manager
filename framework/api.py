from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .services import ServiceRegistry
from .storage import StateStore


class NamespaceStore:
    def __init__(self, backend: StateStore, namespace: str) -> None:
        self._backend = backend
        self.namespace = namespace

    async def get(self, key: str, default: Any = None) -> Any:
        return await self._backend.get(self.namespace, key, default)

    async def set(self, key: str, value: Any) -> None:
        await self._backend.set(self.namespace, key, value)

    async def delete(self, key: str) -> bool:
        return await self._backend.delete(self.namespace, key)

    async def list(self) -> Mapping[str, Any]:
        return await self._backend.list(self.namespace)


class FrameworkAPI:
    """The allow-listed API surface exposed to command handlers."""

    def __init__(
        self,
        namespace: str,
        state_store: StateStore,
        services: ServiceRegistry,
    ) -> None:
        self.namespace = namespace
        self.store = NamespaceStore(state_store, namespace)
        self.services = services

    def service(self, name: str) -> Any:
        return self.services.get(name)

    async def call(
        self,
        service_name: str,
        method_name: str,
        **kwargs: Any,
    ) -> Any:
        return await self.services.call(service_name, method_name, **kwargs)
