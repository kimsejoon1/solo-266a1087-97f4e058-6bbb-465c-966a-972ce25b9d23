"""SQLite persistence for env values, managers and previews.

All writes run inside ``BEGIN IMMEDIATE`` transactions so that reading the
current ownership snapshot and writing the result of a submission is atomic
with respect to concurrent submissions from other tools.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.engine import Entry

DEFAULT_DB_PATH = os.environ.get("DB_PATH", "data/env.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS env_entries (
    deployment TEXT NOT NULL,
    container  TEXT NOT NULL,
    name       TEXT NOT NULL,
    value      TEXT NOT NULL,
    PRIMARY KEY (deployment, container, name)
);

CREATE TABLE IF NOT EXISTS env_managers (
    deployment TEXT NOT NULL,
    container  TEXT NOT NULL,
    name       TEXT NOT NULL,
    tool       TEXT NOT NULL,
    PRIMARY KEY (deployment, container, name, tool),
    FOREIGN KEY (deployment, container, name)
        REFERENCES env_entries (deployment, container, name)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_env_managers_tool
    ON env_managers (deployment, container, tool);

CREATE TABLE IF NOT EXISTS previews (
    id           TEXT PRIMARY KEY,
    deployment   TEXT NOT NULL,
    container    TEXT NOT NULL,
    tool         TEXT NOT NULL,
    env_json     TEXT NOT NULL,
    takeovers_json TEXT NOT NULL,
    result_json  TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL,
    confirmed_at TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Database:
    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Exclusive write transaction.

        ``BEGIN IMMEDIATE`` takes the write lock before reading so the
        ownership snapshot cannot change under us between read and write.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Env state
    # ------------------------------------------------------------------
    def load_state(
        self, conn: sqlite3.Connection, deployment: str, container: str
    ) -> dict[str, Entry]:
        entries = conn.execute(
            """
            SELECT name, value FROM env_entries
            WHERE deployment = ? AND container = ?
            ORDER BY name
            """,
            (deployment, container),
        ).fetchall()
        state: dict[str, Entry] = {}
        for row in entries:
            managers = conn.execute(
                """
                SELECT tool FROM env_managers
                WHERE deployment = ? AND container = ? AND name = ?
                ORDER BY tool
                """,
                (deployment, container, row["name"]),
            ).fetchall()
            state[row["name"]] = Entry(
                value=row["value"],
                managers=frozenset(m["tool"] for m in managers),
            )
        return state

    def save_state(
        self,
        conn: sqlite3.Connection,
        deployment: str,
        container: str,
        state: dict[str, Entry],
    ) -> None:
        existing = {
            row["name"]
            for row in conn.execute(
                """
                SELECT name FROM env_entries
                WHERE deployment = ? AND container = ?
                """,
                (deployment, container),
            )
        }
        desired = set(state)

        for name in sorted(existing - desired):
            conn.execute(
                """
                DELETE FROM env_entries
                WHERE deployment = ? AND container = ? AND name = ?
                """,
                (deployment, container, name),
            )

        for name, entry in sorted(state.items()):
            conn.execute(
                """
                INSERT INTO env_entries (deployment, container, name, value)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (deployment, container, name)
                DO UPDATE SET value = excluded.value
                """,
                (deployment, container, name, entry.value),
            )
            # The computed state is authoritative for the manager set.
            conn.execute(
                """
                DELETE FROM env_managers
                WHERE deployment = ? AND container = ? AND name = ?
                """,
                (deployment, container, name),
            )
            for tool in sorted(entry.managers):
                conn.execute(
                    """
                    INSERT INTO env_managers
                        (deployment, container, name, tool)
                    VALUES (?, ?, ?, ?)
                    """,
                    (deployment, container, name, tool),
                )

    # ------------------------------------------------------------------
    # Previews
    # ------------------------------------------------------------------
    def insert_preview(
        self,
        conn: sqlite3.Connection,
        *,
        preview_id: str,
        deployment: str,
        container: str,
        tool: str,
        env: dict[str, str],
        takeovers: list[str],
        result: dict,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO previews
                (id, deployment, container, tool, env_json, takeovers_json,
                 result_json, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                preview_id,
                deployment,
                container,
                tool,
                json.dumps(env, sort_keys=True),
                json.dumps(takeovers),
                json.dumps(result),
                created_at,
            ),
        )

    def get_preview(self, preview_id: str) -> sqlite3.Row | None:
        with self.read() as conn:
            return conn.execute(
                "SELECT * FROM previews WHERE id = ?", (preview_id,)
            ).fetchone()

    def mark_confirmed(
        self, conn: sqlite3.Connection, preview_id: str, confirmed_at: str
    ) -> None:
        cursor = conn.execute(
            """
            UPDATE previews SET status = 'confirmed', confirmed_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (confirmed_at, preview_id),
        )
        if cursor.rowcount != 1:
            raise PreviewAlreadyResolved(preview_id)


class PreviewAlreadyResolved(Exception):
    def __init__(self, preview_id: str) -> None:
        super().__init__(f"preview {preview_id} is no longer pending")
        self.preview_id = preview_id
