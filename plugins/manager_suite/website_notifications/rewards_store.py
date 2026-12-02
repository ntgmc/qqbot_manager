from __future__ import annotations

import json
import sqlite3

from plugins.bot_core.database import Database
from plugins.bot_core.interaction import InputError


class RewardStore:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _enqueue(connection: sqlite3.Connection, payload: dict, now: int) -> dict:
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        connection.execute(
            "INSERT OR IGNORE INTO website_reward_deliveries(id, group_id, user_id, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (payload["delivery_id"], int(payload["group_id"]), int(payload["qq_number"]), serialized, now),
        )
        row = connection.execute("SELECT * FROM website_reward_deliveries WHERE id = ?", (payload["delivery_id"],)).fetchone()
        if row["payload"] != serialized:
            raise InputError("发放编号已用于其他奖励，请核对原记录；再次奖励请使用新编号。")
        return dict(row)

    async def enqueue(self, payload: dict, now: int) -> dict:
        return await self.database._write(lambda connection: self._enqueue(connection, payload, now))

    async def delivery(self, delivery_id: str) -> dict | None:
        def read(connection: sqlite3.Connection) -> dict | None:
            row = connection.execute("SELECT * FROM website_reward_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            return dict(row) if row else None
        return await self.database._read(read)

    async def retain_verification(self, code: str, group_id: int, user_id: int, now: int) -> None:
        await self.database._write(lambda connection: connection.execute(
            "INSERT OR IGNORE INTO website_verification_messages(code, group_id, user_id, created_at) VALUES (?, ?, ?, ?)",
            (code, group_id, user_id, now),
        ))

    async def ready_verifications(self, now: int) -> list[dict]:
        def write(connection: sqlite3.Connection) -> list[dict]:
            connection.execute("DELETE FROM website_verification_messages WHERE created_at <= ?", (now - 600,))
            rows = [dict(row) for row in connection.execute(
                "SELECT * FROM website_verification_messages WHERE next_attempt_at <= ? ORDER BY created_at LIMIT 25", (now,),
            )]
            for row in rows:
                connection.execute("UPDATE website_verification_messages SET next_attempt_at = ? WHERE code = ? AND group_id = ? AND user_id = ?",
                                   (now + 30, row["code"], row["group_id"], row["user_id"]))
            return rows
        return await self.database._write(write)

    async def finish_verification(self, row: dict, retry_at: int | None = None) -> None:
        if retry_at is None:
            await self.database._write(lambda connection: connection.execute(
                "DELETE FROM website_verification_messages WHERE code = ? AND group_id = ? AND user_id = ?",
                (row["code"], row["group_id"], row["user_id"]),
            ))
        else:
            await self.database._write(lambda connection: connection.execute(
                "UPDATE website_verification_messages SET next_attempt_at = ? WHERE code = ? AND group_id = ? AND user_id = ?",
                (retry_at, row["code"], row["group_id"], row["user_id"]),
            ))

    async def wake_user(self, user_id: int) -> None:
        await self.database._write(lambda connection: connection.execute(
            "UPDATE website_reward_deliveries SET next_attempt_at = 0 WHERE user_id = ? AND status = 'pending'",
            (user_id,),
        ))

    async def ready(self, now: int) -> list[dict]:
        return await self.database._read(lambda connection: [dict(row) for row in connection.execute(
            "SELECT * FROM website_reward_deliveries WHERE status = 'pending' AND next_attempt_at <= ? "
            "ORDER BY next_attempt_at, created_at, id LIMIT 25", (now,),
        )])

    async def history(self, group_id: int, user_id: int) -> list[dict]:
        return await self.database._read(lambda connection: [dict(row) for row in connection.execute(
            "SELECT * FROM website_reward_deliveries WHERE group_id = ? AND user_id = ? "
            "ORDER BY created_at DESC, id LIMIT 20", (group_id, user_id),
        )])

    async def update(self, delivery_id: str, *, status: str, next_attempt_at: int,
                     error_code: str | None = None, website_user_id: str | None = None) -> None:
        await self.database._write(lambda connection: connection.execute(
            "UPDATE website_reward_deliveries SET status = ?, next_attempt_at = ?, error_code = ?, "
            "website_user_id = ?, attempts = attempts + 1 WHERE id = ? AND status <> 'sent'",
            (status, next_attempt_at, error_code, website_user_id, delivery_id),
        ))
