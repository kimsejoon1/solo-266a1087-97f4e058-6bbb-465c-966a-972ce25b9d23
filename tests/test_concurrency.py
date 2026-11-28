"""Concurrency test: parallel submissions must not lose managers or values.

``TestClient`` calls are serialised within one client, so this drives the
engine + SQLite layer through real threads using the app's own handlers.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "concurrent.db"))
    with TestClient(app) as test_client:
        yield test_client


def test_parallel_joins_keep_every_manager(client):
    tools = [f"tool-{i}" for i in range(12)]
    payload = {
        "env": {"SHARED": "same"},
        "deployment": "demo-app",
        "container": "app",
    }

    barrier = threading.Barrier(len(tools))
    failures: list[str] = []

    def run(tool: str) -> None:
        barrier.wait()
        response = client.post("/submissions", json={"tool": tool, **payload})
        if response.status_code != 200:
            failures.append(f"{tool}: {response.status_code} {response.text}")

    threads = [threading.Thread(target=run, args=(tool,)) for tool in tools]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not failures, failures
    variables = client.get("/state").json()["variables"]
    assert variables == [
        {
            "variable": "SHARED",
            "value": "same",
            "managers": sorted(tools),
        }
    ]


def test_parallel_conflicting_changes_leave_one_winner(client):
    tools = [f"tool-{i}" for i in range(8)]

    barrier = threading.Barrier(len(tools))
    codes: list[int] = []

    def run(index: int) -> None:
        barrier.wait()
        response = client.post(
            "/submissions",
            json={
                "tool": tools[index],
                "env": {"X": f"value-{index}"},
                "deployment": "demo-app",
                "container": "app",
            },
        )
        codes.append(response.status_code)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(tools))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Exactly one tool created the variable; the rest hit a conflict.
    assert codes.count(200) == 1
    assert codes.count(409) == len(tools) - 1
    variables = client.get("/state").json()["variables"]
    assert len(variables) == 1
    assert len(variables[0]["managers"]) == 1
