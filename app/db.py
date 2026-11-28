"""SQLite persistence for env values, managers and previews.

Concurrency model
-----------------
Merge computation is *not* done while holding SQLite's write lock.  Each
(deployment, container) pair carries a monotonic version in
``container_versions``; callers snapshot state + version without a write
transaction, run the (potentially slow) merge, then enter a short
``BEGIN IMMEDIATE`` transaction and only commit when the version is still
the one they computed against.  Different containers have independent
versions, so a container busy merging never blocks another container's
commit.  The version table is an ordinary SQLite table, so the same
guarantees hold for several OS processes sharing one database file;
WAL mode lets those processes read while a writer is mid-transaction.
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

# Max optimistic retries for one submission before surfacing the conflict.
# Every retry means another writer committed the same container first.
MAX_VERSION_RETRIES = 10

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

-- One row per container.  The version is bumped inside every transaction
-- that writes that container's env, giving optimistic-concurrency CAS an
-- identity that works across processes sharing this file.
CREATE TABLE IF NOT EXISTS container_versions (
    deployment TEXT NOT NULL,
    container  TEXT NOT NULL,
    version    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (deployment, container)
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class ContainerVersionChanged(Exception):
    """Raised when the CAS write finds a newer container version."""

    def __init__(self, deployment: str, container: str) -> None:
        super().__init__(
            f"state for {deployment}/{container} changed since the snapshot"
        )
        self.deployment = deployment
        self.container = container


class PreviewAlreadyResolved(Exception):
    def __init__(self, preview_id: str) -> None:
        super().__init__(f"preview {preview_id} is no longer pending")
        self.preview_id = preview_id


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
        # Readers never block a writer and vice versa; multiple processes can
        # share the file concurrently.  Persists in the database header.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Short exclusive write transaction (``BEGIN IMMEDIATE``).

        Only the final read-compare-write phase of an operation should live
        inside it; merging happens beforehand so other containers are not
        blocked behind one container's computation.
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
    # Container versions (optimistic concurrency across processes)
    # ------------------------------------------------------------------
    def get_container_version(
        self, conn: sqlite3.Connection, deployment: str, container: str
    ) -> int:
        row = conn.execute(
            """
            SELECT version FROM container_versions
            WHERE deployment = ? AND container = ?
            """,
            (deployment, container),
        ).fetchone()
        return int(row["version"]) if row is not None else 0

    def ensure_container_version(
        self, conn: sqlite3.Connection, deployment: str, container: str
    ) -> None:
        """Backfill a version row for databases created before this table."""
        conn.execute(
            """
            INSERT OR IGNORE INTO container_versions
                (deployment, container, version)
            VALUES (?, ?, 0)
            """,
            (deployment, container),
        )

    def bump_container_version(
        self,
        conn: sqlite3.Connection,
        deployment: str,
        container: str,
        expected_version: int,
    ) -> None:
        """Compare-and-swap the container version.

        Raises :class:`ContainerVersionChanged` when another writer already
        bumped the version, i.e. the plan was computed against stale state.
        """
        self.ensure_container_version(conn, deployment, container)
        cursor = conn.execute(
            """
            UPDATE container_versions
               SET version = version + 1
             WHERE deployment = ? AND container = ? AND version = ?
            """,
            (deployment, container, expected_version),
        )
        if cursor.rowcount != 1:
            raise ContainerVersionChanged(deployment, container)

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

    def load_snapshot(
        self, deployment: str, container: str
    ) -> tuple[dict[str, Entry], int]:
        """Read state and its version without taking the write lock."""
        with self.read() as conn:
            state = self.load_state(conn, deployment, container)
            version = self.get_container_version(conn, deployment, container)
        return state, version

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

    def mark_cancelled(
        self, conn: sqlite3.Connection, preview_id: str
    ) -> None:
        cursor = conn.execute(
            """
            UPDATE previews SET status = 'cancelled'
            WHERE id = ? AND status = 'pending'
            """,
            (preview_id,),
        )
        if cursor.rowcount != 1:
            raise PreviewAlreadyResolved(preview_id)
