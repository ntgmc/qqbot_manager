from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TYPE_CHECKING

from .api import FrameworkAPI
from .models import (
    CommandDefinition,
    DispatchOutcome,
    DispatchStatus,
    Reply,
    ReplyTarget,
    StandardEvent,
)


if TYPE_CHECKING:
    from .dispatcher import Dispatcher


class NestedCommandError(RuntimeError):
    def __init__(self, outcome: DispatchOutcome) -> None:
        self.outcome = outcome
        super().__init__(
            f"nested command failed: {outcome.status.value}"
        )


class CommandContext:
    def __init__(
        self,
        dispatcher: Dispatcher,
        event: StandardEvent,
        command: CommandDefinition,
        *,
        captures: Mapping[str, str],
        actor_role: str,
        bot_role: str,
        call_stack: tuple[str, ...],
        api: FrameworkAPI,
    ) -> None:
        self._dispatcher = dispatcher
        self.event = event
        self.command = command
        self.captures = dict(captures)
        self.actor_role = actor_role
        self.bot_role = bot_role
        self.call_stack = call_stack
        self.api = api
        self.store = api.store
        self.state: dict[str, Any] = {}
        self._replies: list[Reply] = []

    @property
    def actor_id(self) -> int | None:
        return self.event.actor_id

    @property
    def group_id(self) -> int | None:
        return self.event.group_id or self.event.target_group_id

    @property
    def chat_id(self) -> int | None:
        return self.event.chat_id

    @property
    def replies(self) -> tuple[Reply, ...]:
        return tuple(self._replies)

    def _absorb_replies(self, replies: tuple[Reply, ...]) -> None:
        self._replies.extend(replies)

    async def reply(
        self,
        payload: Any,
        target: ReplyTarget | None = None,
    ) -> None:
        selected = target or self.command.default_reply_target
        if selected.kind == ReplyTarget.CURRENT_CHAT:
            if self.event.chat_kind == "group" and self.event.chat_id is not None:
                resolved = ReplyTarget.group(self.event.chat_id)
            elif self.event.chat_kind == "private" and self.event.chat_id is not None:
                resolved = ReplyTarget.private(self.event.chat_id)
            else:
                resolved = ReplyTarget(selected.kind, self.event.chat_id)
        elif selected.kind == ReplyTarget.CURRENT_GROUP:
            group_id = self.event.group_id or self.event.target_group_id
            resolved = (
                ReplyTarget.group(group_id) if group_id is not None else selected
            )
        elif selected.kind == ReplyTarget.ACTOR_PRIVATE:
            actor_id = self.event.actor_id
            resolved = (
                ReplyTarget.private(actor_id) if actor_id is not None else selected
            )
        else:
            resolved = selected
        self._replies.append(Reply(resolved, payload, self.event.bot_id))

    async def run(self, command_text: str) -> Any:
        outcome = await self._dispatcher.dispatch(
            self.event.with_text(command_text),
            actor_role=self.actor_role,
            bot_role=self.bot_role,
            parent=self,
            emit=False,
        )
        self._absorb_replies(outcome.replies)
        if outcome.status is not DispatchStatus.EXECUTED:
            raise NestedCommandError(outcome)
        return outcome.result
