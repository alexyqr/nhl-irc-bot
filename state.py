"""Persistent SQLite state store for event deduplication and game tracking.

Ensures restarting the bot never re-announces game starts, goals, intermissions,
OT/SO transitions, stat corrections, disallowed goals, or final scores.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(slots=True)
class GameRecord:
    game_id: int
    away_abbrev: str
    home_abbrev: str
    game_state: str
    game_start_announced: bool
    final_announced: bool
    last_period: int
    last_period_type: str
    in_intermission: bool
    away_score: int
    home_score: int
    updated_at: str


@dataclass(slots=True)
class GoalRecord:
    game_id: int
    event_id: int
    scoring_team: str
    scorer_id: int | None
    scorer_name: str
    assist1_id: int | None
    assist1_name: str
    assist2_id: int | None
    assist2_name: str
    strength: str
    period_num: int
    period_type: str
    time_in_period: str
    away_score: int
    home_score: int
    disallowed: bool


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS games (
    game_id INTEGER PRIMARY KEY,
    away_abbrev TEXT NOT NULL,
    home_abbrev TEXT NOT NULL,
    game_state TEXT NOT NULL,
    game_start_announced INTEGER NOT NULL DEFAULT 0,
    final_announced INTEGER NOT NULL DEFAULT 0,
    last_period INTEGER NOT NULL DEFAULT 0,
    last_period_type TEXT NOT NULL DEFAULT 'REG',
    in_intermission INTEGER NOT NULL DEFAULT 0,
    away_score INTEGER NOT NULL DEFAULT 0,
    home_score INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS announced_goals (
    game_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL,
    scoring_team TEXT NOT NULL,
    scorer_id INTEGER,
    scorer_name TEXT NOT NULL,
    assist1_id INTEGER,
    assist1_name TEXT NOT NULL DEFAULT '',
    assist2_id INTEGER,
    assist2_name TEXT NOT NULL DEFAULT '',
    strength TEXT NOT NULL DEFAULT 'EV',
    period_num INTEGER NOT NULL,
    period_type TEXT NOT NULL DEFAULT 'REG',
    time_in_period TEXT NOT NULL DEFAULT '',
    away_score INTEGER NOT NULL DEFAULT 0,
    home_score INTEGER NOT NULL DEFAULT 0,
    disallowed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (game_id, event_id)
);

CREATE TABLE IF NOT EXISTS announced_events (
    game_id INTEGER NOT NULL,
    event_key TEXT NOT NULL,
    announced_at TEXT NOT NULL,
    PRIMARY KEY (game_id, event_key)
);

CREATE INDEX IF NOT EXISTS idx_announced_goals_game ON announced_goals (game_id);
CREATE INDEX IF NOT EXISTS idx_announced_events_game ON announced_events (game_id);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class StateStore:
    """SQLite-backed persistent deduplication store."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Game lifecycle state
    # ------------------------------------------------------------------
    def get_game(self, game_id: int) -> GameRecord | None:
        row = self._conn.execute(
            "SELECT * FROM games WHERE game_id = ?", (game_id,)
        ).fetchone()
        if row is None:
            return None
        return GameRecord(
            game_id=row["game_id"],
            away_abbrev=row["away_abbrev"],
            home_abbrev=row["home_abbrev"],
            game_state=row["game_state"],
            game_start_announced=bool(row["game_start_announced"]),
            final_announced=bool(row["final_announced"]),
            last_period=row["last_period"],
            last_period_type=row["last_period_type"],
            in_intermission=bool(row["in_intermission"]),
            away_score=row["away_score"],
            home_score=row["home_score"],
            updated_at=row["updated_at"],
        )

    def upsert_game(
        self,
        game_id: int,
        away_abbrev: str,
        home_abbrev: str,
        game_state: str,
        *,
        game_start_announced: bool | None = None,
        final_announced: bool | None = None,
        last_period: int | None = None,
        last_period_type: str | None = None,
        in_intermission: bool | None = None,
        away_score: int | None = None,
        home_score: int | None = None,
    ) -> GameRecord:
        existing = self.get_game(game_id)
        now = _utcnow()
        record = GameRecord(
            game_id=game_id,
            away_abbrev=away_abbrev,
            home_abbrev=home_abbrev,
            game_state=game_state,
            game_start_announced=(
                game_start_announced
                if game_start_announced is not None
                else (existing.game_start_announced if existing else False)
            ),
            final_announced=(
                final_announced
                if final_announced is not None
                else (existing.final_announced if existing else False)
            ),
            last_period=(
                last_period
                if last_period is not None
                else (existing.last_period if existing else 0)
            ),
            last_period_type=(
                last_period_type
                if last_period_type is not None
                else (existing.last_period_type if existing else "REG")
            ),
            in_intermission=(
                in_intermission
                if in_intermission is not None
                else (existing.in_intermission if existing else False)
            ),
            away_score=(
                away_score
                if away_score is not None
                else (existing.away_score if existing else 0)
            ),
            home_score=(
                home_score
                if home_score is not None
                else (existing.home_score if existing else 0)
            ),
            updated_at=now,
        )
        self._conn.execute(
            """
            INSERT INTO games (
                game_id, away_abbrev, home_abbrev, game_state,
                game_start_announced, final_announced,
                last_period, last_period_type, in_intermission,
                away_score, home_score, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_id) DO UPDATE SET
                away_abbrev=excluded.away_abbrev,
                home_abbrev=excluded.home_abbrev,
                game_state=excluded.game_state,
                game_start_announced=excluded.game_start_announced,
                final_announced=excluded.final_announced,
                last_period=excluded.last_period,
                last_period_type=excluded.last_period_type,
                in_intermission=excluded.in_intermission,
                away_score=excluded.away_score,
                home_score=excluded.home_score,
                updated_at=excluded.updated_at
            """,
            (
                record.game_id,
                record.away_abbrev,
                record.home_abbrev,
                record.game_state,
                int(record.game_start_announced),
                int(record.final_announced),
                record.last_period,
                record.last_period_type,
                int(record.in_intermission),
                record.away_score,
                record.home_score,
                record.updated_at,
            ),
        )
        self._conn.commit()
        return record

    # ------------------------------------------------------------------
    # Goal tracking (dedup, disallowed goals, stat corrections)
    # ------------------------------------------------------------------
    def get_goals(self, game_id: int) -> dict[int, GoalRecord]:
        rows = self._conn.execute(
            "SELECT * FROM announced_goals WHERE game_id = ?", (game_id,)
        ).fetchall()
        result: dict[int, GoalRecord] = {}
        for row in rows:
            result[row["event_id"]] = GoalRecord(
                game_id=row["game_id"],
                event_id=row["event_id"],
                scoring_team=row["scoring_team"],
                scorer_id=row["scorer_id"],
                scorer_name=row["scorer_name"],
                assist1_id=row["assist1_id"],
                assist1_name=row["assist1_name"],
                assist2_id=row["assist2_id"],
                assist2_name=row["assist2_name"],
                strength=row["strength"],
                period_num=row["period_num"],
                period_type=row["period_type"],
                time_in_period=row["time_in_period"],
                away_score=row["away_score"],
                home_score=row["home_score"],
                disallowed=bool(row["disallowed"]),
            )
        return result

    def upsert_goal(self, goal: GoalRecord) -> None:
        self._conn.execute(
            """
            INSERT INTO announced_goals (
                game_id, event_id, scoring_team,
                scorer_id, scorer_name,
                assist1_id, assist1_name,
                assist2_id, assist2_name,
                strength, period_num, period_type, time_in_period,
                away_score, home_score, disallowed, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_id, event_id) DO UPDATE SET
                scoring_team=excluded.scoring_team,
                scorer_id=excluded.scorer_id,
                scorer_name=excluded.scorer_name,
                assist1_id=excluded.assist1_id,
                assist1_name=excluded.assist1_name,
                assist2_id=excluded.assist2_id,
                assist2_name=excluded.assist2_name,
                strength=excluded.strength,
                period_num=excluded.period_num,
                period_type=excluded.period_type,
                time_in_period=excluded.time_in_period,
                away_score=excluded.away_score,
                home_score=excluded.home_score,
                disallowed=excluded.disallowed,
                updated_at=excluded.updated_at
            """,
            (
                goal.game_id,
                goal.event_id,
                goal.scoring_team,
                goal.scorer_id,
                goal.scorer_name,
                goal.assist1_id,
                goal.assist1_name,
                goal.assist2_id,
                goal.assist2_name,
                goal.strength,
                goal.period_num,
                goal.period_type,
                goal.time_in_period,
                goal.away_score,
                goal.home_score,
                int(goal.disallowed),
                _utcnow(),
            ),
        )
        self._conn.commit()

    def mark_goal_disallowed(self, game_id: int, event_id: int) -> None:
        self._conn.execute(
            """
            UPDATE announced_goals
            SET disallowed = 1, updated_at = ?
            WHERE game_id = ? AND event_id = ?
            """,
            (_utcnow(), game_id, event_id),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Generic milestone event deduplication (period_end, ot_start, so_start, etc.)
    # ------------------------------------------------------------------
    def has_event(self, game_id: int, event_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM announced_events WHERE game_id = ? AND event_key = ?",
            (game_id, event_key),
        ).fetchone()
        return row is not None

    def mark_event(self, game_id: int, event_key: str) -> bool:
        """Record an event key. Returns True if newly recorded, False if already seen."""
        cursor = self._conn.execute(
            """
            INSERT OR IGNORE INTO announced_events (game_id, event_key, announced_at)
            VALUES (?, ?, ?)
            """,
            (game_id, event_key, _utcnow()),
        )
        self._conn.commit()
        return cursor.rowcount > 0
