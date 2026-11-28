"""Worker process for multi-process SQLite sharing tests.

Spawned with ``multiprocessing`` (spawn context): it builds its own
``Database``/app pointing at the same SQLite file as the parent and fires
submissions through the real FastAPI handlers.
"""

from __future__ import annotations

import multiprocessing as mp

from fastapi.testclient import TestClient

from app.main import create_app


def run_submissions(db_path: str, index: int, queue: "mp.Queue") -> None:
    try:
        app = create_app(db_path)
        with TestClient(app) as client:
            # Same container, same value across processes: every process must
            # survive the optimistic CAS retries and end up co-managing.
            shared = client.post(
                "/submissions",
                json={
                    "tool": f"proc-{index}",
                    "env": {"SHARED": "same"},
                    "deployment": "demo-app",
                    "container": "app",
                },
            )
            # A container nobody else touches: must commit immediately even
            # while other processes hold the database.
            private = client.post(
                "/submissions",
                json={
                    "tool": f"proc-{index}",
                    "env": {"PRIVATE": str(index)},
                    "deployment": "demo-app",
                    "container": f"box-{index}",
                },
            )
            queue.put(
                (
                    index,
                    shared.status_code,
                    shared.text,
                    private.status_code,
                    private.text,
                )
            )
    except BaseException as exc:  # report failures back to the parent
        queue.put((index, -1, repr(exc), -1, repr(exc)))
