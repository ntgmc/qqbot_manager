"""Platform-neutral command and event framework primitives."""

from .context import CommandContext, NestedCommandError
from .dispatcher import CommandRegistry, Dispatcher
from .api import FrameworkAPI
from .events import EventAdapterRegistry, EventBus
from .limits import InMemoryRateLimiter, SQLiteRateLimiter
from .models import (
    AddressMode,
    ChatKind,
    CommandDefinition,
    ConcurrencyMode,
    DispatchStatus,
    EventKind,
    RateLimitPolicy,
    RateWindow,
    Reply,
    ReplyTarget,
    Role,
    StandardEvent,
)
from .services import ServiceRegistry
from .runner import ScriptError, ScriptLimits, ScriptRunner, validate_script
from .storage import MemoryStateStore, SQLiteStateStore
from .configuration import (
    CommandConfig,
    CommandManager,
    CommandRepository,
    CommandSnapshot,
    RevisionConflict,
    TimerSchedule,
)
from .timers import TimerScheduler
from .bootstrap import (
    FrameworkRuntime,
    FrameworkSettings,
    FrameworkWebRuntime,
    is_nonebot_framework_web_configured,
    install_nonebot_framework,
    install_nonebot_framework_web,
    nonebot_framework_runtime_mode,
)

__all__ = [
    "AddressMode",
    "ChatKind",
    "CommandContext",
    "CommandDefinition",
    "CommandRegistry",
    "ConcurrencyMode",
    "DispatchStatus",
    "Dispatcher",
    "EventAdapterRegistry",
    "EventBus",
    "FrameworkAPI",
    "FrameworkRuntime",
    "FrameworkSettings",
    "FrameworkWebRuntime",
    "EventKind",
    "InMemoryRateLimiter",
    "MemoryStateStore",
    "NestedCommandError",
    "RateLimitPolicy",
    "RateWindow",
    "Reply",
    "ReplyTarget",
    "Role",
    "ScriptError",
    "ScriptLimits",
    "ScriptRunner",
    "ServiceRegistry",
    "SQLiteRateLimiter",
    "SQLiteStateStore",
    "StandardEvent",
    "TimerSchedule",
    "TimerScheduler",
    "is_nonebot_framework_web_configured",
    "install_nonebot_framework",
    "install_nonebot_framework_web",
    "nonebot_framework_runtime_mode",
    "validate_script",
    "CommandConfig",
    "CommandManager",
    "CommandRepository",
    "CommandSnapshot",
    "RevisionConflict",
]
