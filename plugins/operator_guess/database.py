from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import TypeVar

from .models import LeaderboardEntry, OperatorAlias, PlayerScore, SeasonIdentity


T = TypeVar("T")


class GuessDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._write_lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    async def _read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        def run() -> T:
            with closing(self._connect()) as connection:
                return operation(connection)

        return await asyncio.to_thread(run)

    async def _write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        async with self._write_lock:
            def run() -> T:
                with closing(self._connect()) as connection:
                    result = operation(connection)
                    connection.commit()
                    return result

            return await asyncio.to_thread(run)

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def create(connection: sqlite3.Connection) -> None:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS guess_seasons (
                    season_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    starts_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS guess_games (
                    game_id TEXT PRIMARY KEY,
                    season_key TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    completed_questions INTEGER NOT NULL,
                    fully_completed INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(season_key) REFERENCES guess_seasons(season_key)
                );
                CREATE TABLE IF NOT EXISTS guess_season_scores (
                    season_key TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    nickname TEXT NOT NULL,
                    points INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    wins INTEGER NOT NULL DEFAULT 0,
                    max_combo INTEGER NOT NULL DEFAULT 1,
                    correct_answers INTEGER NOT NULL DEFAULT 0,
                    wrong_answers INTEGER NOT NULL DEFAULT 0,
                    fastest_correct_ms INTEGER,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(season_key, group_id, user_id),
                    FOREIGN KEY(season_key) REFERENCES guess_seasons(season_key)
                );
                CREATE INDEX IF NOT EXISTS idx_guess_scores_rank
                ON guess_season_scores(season_key, group_id, points DESC, updated_at);
                CREATE TABLE IF NOT EXISTS guess_group_settings (
                    group_id INTEGER PRIMARY KEY,
                    member_start_enabled INTEGER NOT NULL DEFAULT 0,
                    last_member_start_at INTEGER
                );
                """
            )
            score_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(guess_season_scores)"
                ).fetchall()
            }
            for name, definition in (
                ("correct_answers", "INTEGER NOT NULL DEFAULT 0"),
                ("wrong_answers", "INTEGER NOT NULL DEFAULT 0"),
                ("fastest_correct_ms", "INTEGER"),
            ):
                if name not in score_columns:
                    connection.execute(
                        f"ALTER TABLE guess_season_scores ADD COLUMN {name} {definition}"
                    )
            alias_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(operator_aliases)"
                ).fetchall()
            }
            if "group_id" in alias_columns:
                connection.executescript(
                    """
                    BEGIN IMMEDIATE;
                    DROP TABLE IF EXISTS operator_aliases_global;
                    CREATE TABLE operator_aliases_global (
                        alias_key TEXT PRIMARY KEY,
                        alias TEXT NOT NULL,
                        operator_id TEXT NOT NULL,
                        operator_name TEXT NOT NULL,
                        updated_by INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    INSERT INTO operator_aliases_global(
                        alias_key, alias, operator_id, operator_name,
                        updated_by, updated_at
                    )
                    SELECT current.alias_key, current.alias,
                           current.operator_id, current.operator_name,
                           current.updated_by, current.updated_at
                    FROM operator_aliases AS current
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM operator_aliases AS newer
                        WHERE newer.alias_key = current.alias_key
                          AND (
                              newer.updated_at > current.updated_at
                              OR (
                                  newer.updated_at = current.updated_at
                                  AND newer.rowid > current.rowid
                              )
                          )
                    );
                    DROP TABLE operator_aliases;
                    ALTER TABLE operator_aliases_global
                    RENAME TO operator_aliases;
                    COMMIT;
                    """
                )
            elif not alias_columns:
                connection.execute(
                    """
                    CREATE TABLE operator_aliases (
                        alias_key TEXT PRIMARY KEY,
                        alias TEXT NOT NULL,
                        operator_id TEXT NOT NULL,
                        operator_name TEXT NOT NULL,
                        updated_by INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operator_aliases_operator
                ON operator_aliases(operator_id, alias_key)
                """
            )

        await self._write(create)

    async def set_member_start_enabled(self, group_id: int, enabled: bool) -> None:
        def write(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                INSERT INTO guess_group_settings(group_id, member_start_enabled)
                VALUES (?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    member_start_enabled = excluded.member_start_enabled
                """,
                (group_id, int(enabled)),
            )

        await self._write(write)

    async def list_group_settings(self) -> list[dict[str, int | bool | None]]:
        def read(connection: sqlite3.Connection) -> list[dict[str, int | bool | None]]:
            rows = connection.execute(
                """
                SELECT group_id, member_start_enabled, last_member_start_at
                FROM guess_group_settings ORDER BY group_id
                """
            ).fetchall()
            return [
                {
                    "group_id": int(row["group_id"]),
                    "member_start_enabled": bool(row["member_start_enabled"]),
                    "last_member_start_at": (
                        None
                        if row["last_member_start_at"] is None
                        else int(row["last_member_start_at"])
                    ),
                }
                for row in rows
            ]

        return await self._read(read)

    async def claim_member_start(
        self,
        group_id: int,
        started_at: int,
        cooldown_seconds: int,
    ) -> tuple[bool, int]:
        def write(connection: sqlite3.Connection) -> tuple[bool, int]:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT member_start_enabled, last_member_start_at
                FROM guess_group_settings
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            enabled = bool(row["member_start_enabled"]) if row is not None else False
            last_started_at = (
                int(row["last_member_start_at"])
                if row is not None and row["last_member_start_at"] is not None
                else None
            )
            remaining = (
                max(0, last_started_at + cooldown_seconds - started_at)
                if last_started_at is not None
                else 0
            )
            if remaining == 0:
                connection.execute(
                    """
                    INSERT INTO guess_group_settings(
                        group_id, member_start_enabled, last_member_start_at
                    ) VALUES (?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        last_member_start_at = excluded.last_member_start_at
                    """,
                    (group_id, int(enabled), started_at),
                )
            return enabled, remaining

        return await self._write(write)

    async def list_operator_aliases(self) -> list[OperatorAlias]:
        def read(connection: sqlite3.Connection) -> list[OperatorAlias]:
            rows = connection.execute(
                """
                SELECT alias, alias_key, operator_id,
                       operator_name, updated_by
                FROM operator_aliases
                ORDER BY operator_name, alias_key
                """
            ).fetchall()
            return [
                OperatorAlias(
                    alias=str(row["alias"]),
                    alias_key=str(row["alias_key"]),
                    operator_id=str(row["operator_id"]),
                    operator_name=str(row["operator_name"]),
                    updated_by=int(row["updated_by"]),
                )
                for row in rows
            ]

        return await self._read(read)

    async def set_operator_alias(
        self,
        *,
        alias: str,
        alias_key: str,
        operator_id: str,
        operator_name: str,
        updated_by: int,
    ) -> None:
        await self.set_operator_aliases(
            (
                OperatorAlias(
                    alias=alias,
                    alias_key=alias_key,
                    operator_id=operator_id,
                    operator_name=operator_name,
                    updated_by=updated_by,
                ),
            )
        )

    async def set_operator_aliases(
        self,
        aliases: Sequence[OperatorAlias],
    ) -> None:
        if not aliases:
            return
        now = int(time.time())

        def write(connection: sqlite3.Connection) -> None:
            connection.executemany(
                """
                INSERT INTO operator_aliases(
                    alias_key, alias, operator_id, operator_name,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(alias_key) DO UPDATE SET
                    alias = excluded.alias,
                    operator_id = excluded.operator_id,
                    operator_name = excluded.operator_name,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        item.alias_key,
                        item.alias,
                        item.operator_id,
                        item.operator_name,
                        item.updated_by,
                        now,
                    )
                    for item in aliases
                ],
            )

        await self._write(write)

    async def delete_operator_alias(self, alias_key: str) -> bool:
        def delete(connection: sqlite3.Connection) -> bool:
            result = connection.execute(
                """
                DELETE FROM operator_aliases
                WHERE alias_key = ?
                """,
                (alias_key,),
            )
            return result.rowcount > 0

        return await self._write(delete)

    async def settle_game(
        self,
        *,
        game_id: str,
        season: SeasonIdentity,
        group_id: int,
        mode: str,
        completed_questions: int,
        fully_completed: bool,
        players: Sequence[PlayerScore],
        winner_ids: set[int],
    ) -> bool:
        now = int(time.time())

        def settle(connection: sqlite3.Connection) -> bool:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT OR IGNORE INTO guess_seasons(
                    season_key, name, starts_at, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (season.key, season.name, season.starts_at, now),
            )
            inserted = connection.execute(
                """
                INSERT OR IGNORE INTO guess_games(
                    game_id, season_key, group_id, mode,
                    completed_questions, fully_completed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game_id,
                    season.key,
                    group_id,
                    mode,
                    completed_questions,
                    int(fully_completed),
                    now,
                ),
            )
            if inserted.rowcount == 0:
                return False
            for player in players:
                connection.execute(
                    """
                    INSERT INTO guess_season_scores(
                        season_key, group_id, user_id, nickname,
                        points, games, wins, max_combo, correct_answers,
                        wrong_answers, fastest_correct_ms, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(season_key, group_id, user_id) DO UPDATE SET
                        nickname = excluded.nickname,
                        points = guess_season_scores.points + excluded.points,
                        games = guess_season_scores.games + 1,
                        wins = guess_season_scores.wins + excluded.wins,
                        max_combo = MAX(guess_season_scores.max_combo, excluded.max_combo),
                        correct_answers = guess_season_scores.correct_answers
                            + excluded.correct_answers,
                        wrong_answers = guess_season_scores.wrong_answers
                            + excluded.wrong_answers,
                        fastest_correct_ms = CASE
                            WHEN excluded.fastest_correct_ms IS NULL
                                THEN guess_season_scores.fastest_correct_ms
                            WHEN guess_season_scores.fastest_correct_ms IS NULL
                                THEN excluded.fastest_correct_ms
                            ELSE MIN(
                                guess_season_scores.fastest_correct_ms,
                                excluded.fastest_correct_ms
                            )
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        season.key,
                        group_id,
                        player.user_id,
                        player.nickname,
                        player.total_points,
                        int(player.user_id in winner_ids),
                        player.max_combo,
                        player.correct_answers,
                        player.wrong_answers,
                        player.fastest_correct_ms,
                        now,
                    ),
                )
            return True

        return await self._write(settle)

    async def leaderboard(
        self,
        season_key: str,
        group_id: int,
        *,
        limit: int = 10,
    ) -> list[LeaderboardEntry]:
        def read(connection: sqlite3.Connection) -> list[LeaderboardEntry]:
            rows = connection.execute(
                """
                SELECT user_id, nickname, points, games, wins, max_combo,
                       correct_answers, wrong_answers, fastest_correct_ms
                FROM guess_season_scores
                WHERE season_key = ? AND group_id = ?
                ORDER BY points DESC, wins DESC, updated_at, user_id
                LIMIT ?
                """,
                (season_key, group_id, limit),
            ).fetchall()
            return [
                LeaderboardEntry(
                    user_id=int(row["user_id"]),
                    nickname=str(row["nickname"]),
                    points=int(row["points"]),
                    games=int(row["games"]),
                    wins=int(row["wins"]),
                    max_combo=int(row["max_combo"]),
                    correct_answers=int(row["correct_answers"]),
                    wrong_answers=int(row["wrong_answers"]),
                    fastest_correct_ms=(
                        int(row["fastest_correct_ms"])
                        if row["fastest_correct_ms"] is not None
                        else None
                    ),
                )
                for row in rows
            ]

        return await self._read(read)

    async def player_score(
        self,
        season_key: str,
        group_id: int,
        user_id: int,
    ) -> LeaderboardEntry | None:
        def read(connection: sqlite3.Connection) -> LeaderboardEntry | None:
            row = connection.execute(
                """
                SELECT user_id, nickname, points, games, wins, max_combo,
                       correct_answers, wrong_answers, fastest_correct_ms
                FROM guess_season_scores
                WHERE season_key = ? AND group_id = ? AND user_id = ?
                """,
                (season_key, group_id, user_id),
            ).fetchone()
            if row is None:
                return None
            return LeaderboardEntry(
                user_id=int(row["user_id"]),
                nickname=str(row["nickname"]),
                points=int(row["points"]),
                games=int(row["games"]),
                wins=int(row["wins"]),
                max_combo=int(row["max_combo"]),
                correct_answers=int(row["correct_answers"]),
                wrong_answers=int(row["wrong_answers"]),
                fastest_correct_ms=(
                    int(row["fastest_correct_ms"])
                    if row["fastest_correct_ms"] is not None
                    else None
                ),
            )

        return await self._read(read)
