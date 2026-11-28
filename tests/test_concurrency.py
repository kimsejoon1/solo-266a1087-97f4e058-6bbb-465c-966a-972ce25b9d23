"""Concurrency tests: per-container merging, CAS retries and cross-process use.

``TestClient`` calls are serialised within one client, so these drive the
engine + SQLite layer through real threads/processes using the app's own
handlers.
"""

from __future__ import annotations

import contextlib
import multiprocessing as mp
import sqlite3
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


class _TransactionGate:
    """Block write transactions while ``armed`` is True.

    The lock-free snapshot phase has already run by the time a request reaches
    its write transaction, so parking here leaves another request free to read
    and commit -- exactly the window the optimistic version check covers.
    TestClient runs each endpoint on its own portal thread, so a plain flag is
    used instead of thread identity.
    """

    def __init__(self, database, monkeypatch):
        self.armed = False
        self.entered = threading.Event()
        self._release = threading.Event()
        original = database.transaction

        @contextlib.contextmanager
        def gated():
            if self.armed:
                # Hold only the first transaction that reaches the gate; arm
                # is cleared at once so unrelated requests keep flowing while
                # this one stays parked on ``_release``.
                self.armed = False
                self.entered.set()
                assert self._release.wait(timeout=10)
            with original() as conn:
                yield conn

        monkeypatch.setattr(database, "transaction", gated)

    def release(self) -> None:
        self.armed = False
        self._release.set()


def test_slow_merge_on_one_container_does_not_block_other_containers(
    client, monkeypatch
):
    """A container parked before its write txn must not block other containers.

    Another container's short submission reads and commits while the first one
    is still waiting to enter its write transaction.
    """
    database = client.app.state.db
    gate = _TransactionGate(database, monkeypatch)
    result_box: dict[str, int] = {}

    def slow_submission() -> None:
        gate.armed = True
        response = client.post(
            "/submissions",
            json={
                "tool": "tool-a",
                "env": {"X": "1"},
                "deployment": "demo-app",
                "container": "slow",
            },
        )
        result_box["slow"] = response.status_code

    thread = threading.Thread(target=slow_submission)
    thread.start()
    try:
        assert gate.entered.wait(timeout=10)

        # The "slow" container is parked before taking the write lock.  A
        # different container must still read and commit immediately.
        other = client.post(
            "/submissions",
            json={
                "tool": "tool-b",
                "env": {"Y": "2"},
                "deployment": "demo-app",
                "container": "fast",
            },
        )
        assert other.status_code == 200
        variables = client.get(
            "/state",
            params={"deployment": "demo-app", "container": "fast"},
        ).json()["variables"]
        assert variables == [
            {"variable": "Y", "value": "2", "managers": ["tool-b"]}
        ]
        # The slow container has not written anything yet.
        assert (
            client.get(
                "/state",
                params={"deployment": "demo-app", "container": "slow"},
            ).json()["variables"]
            == []
        )
    finally:
        # Disarm so only the already-parked request was ever held; any later
        # transaction (including the slow one's post-release work) passes.
        gate.release()
        thread.join(timeout=10)

    assert result_box == {"slow": 200}


def test_merge_computation_runs_outside_the_write_lock(client, monkeypatch):
    """The lock-free pre-merge never blocks another container's commit.

    A slow ``compute_plan`` is parked after the snapshot read but before the
    write transaction.  A different container must commit through it, and the
    slow container's eventual write must not recompute against (or be rejected
    by) that unrelated container.
    """
    import app.main as main_module

    database = client.app.state.db
    entered = threading.Event()
    release = threading.Event()
    original_compute_plan = main_module.compute_plan
    merge_count = {"n": 0}

    def slow_compute_plan(state, submission):
        if submission.container == "slow":
            # The first call is the lock-free pre-merge; park there.
            merge_count["n"] += 1
            entered.set()
            assert release.wait(timeout=10)
        return original_compute_plan(state, submission)

    monkeypatch.setattr(main_module, "compute_plan", slow_compute_plan)

    result_box: dict[str, int] = {}

    def slow_submission() -> None:
        result_box["slow"] = client.post(
            "/submissions",
            json={
                "tool": "tool-a",
                "env": {"X": "1"},
                "deployment": "demo-app",
                "container": "slow",
            },
        ).status_code

    thread = threading.Thread(target=slow_submission)
    thread.start()
    try:
        assert entered.wait(timeout=10)

        # While "slow" is inside its (lock-free) merge, an unrelated container
        # commits a full submission first.
        other = client.post(
            "/submissions",
            json={
                "tool": "tool-b",
                "env": {"Y": "2"},
                "deployment": "demo-app",
                "container": "fast",
            },
        )
        assert other.status_code == 200
    finally:
        release.set()
        thread.join(timeout=10)

    assert result_box == {"slow": 200}
    # Different containers have independent versions, so the unrelated commit
    # never invalidated the slow container's plan (no extra merge retry).
    assert merge_count["n"] == 2  # one pre-merge + one authoritative in-txn merge
    slow_state = client.get(
        "/state",
        params={"deployment": "demo-app", "container": "slow"},
    ).json()["variables"]
    assert slow_state == [
        {"variable": "X", "value": "1", "managers": ["tool-a"]}
    ]

def test_same_container_change_during_merge_is_rejudged_and_applies(
    client, monkeypatch
):
    """State changes before the write txn; the in-txn re-judge applies cleanly.

    tool-b's lock-free snapshot sees tool-a owning X (a conflict), but the
    write transaction is gated open until tool-a releases X.  The authoritative
    in-transaction merge therefore re-judges against the new state and turns
    the conflict into a plain create.
    """
    database = client.app.state.db
    # tool-a owns X=1.
    assert (
        client.post(
            "/submissions",
            json={
                "tool": "tool-a",
                "env": {"X": "1"},
                "deployment": "demo-app",
                "container": "app",
            },
        ).status_code
        == 200
    )

    gate = _TransactionGate(database, monkeypatch)
    result_box: dict[str, object] = {}

    def tool_b_submission() -> None:
        gate.armed = True
        result_box["response"] = client.post(
            "/submissions",
            json={
                "tool": "tool-b",
                "env": {"X": "2"},
                "deployment": "demo-app",
                "container": "app",
            },
        )

    thread = threading.Thread(target=tool_b_submission)
    thread.start()
    assert gate.entered.wait(timeout=10)

    # tool-b is parked at its write txn (the gate auto-disarmed, so tool-a's
    # transaction runs normally).  tool-a releases X in the meantime.
    released = client.post(
        "/submissions",
        json={
            "tool": "tool-a",
            "env": {},
            "deployment": "demo-app",
            "container": "app",
        },
    )
    assert released.status_code == 200

    gate.release()
    thread.join(timeout=10)

    response = result_box["response"]
    assert response.status_code == 200
    # Re-judged against the new state: X is a plain create, not a conflict.
    assert response.json()["changes"][0]["action"] == "create"
    variables = client.get("/state").json()["variables"]
    assert variables == [
        {"variable": "X", "value": "2", "managers": ["tool-b"]}
    ]


def test_same_container_change_during_merge_still_conflicts_writes_nothing(
    client, monkeypatch
):
    """A re-judge whose conflict persists applies nothing at all."""
    database = client.app.state.db
    assert (
        client.post(
            "/submissions",
            json={
                "tool": "tool-a",
                "env": {"X": "1", "KEEP": "yes"},
                "deployment": "demo-app",
                "container": "app",
            },
        ).status_code
        == 200
    )

    gate = _TransactionGate(database, monkeypatch)
    result_box: dict[str, object] = {}

    def tool_b_submission() -> None:
        gate.armed = True
        result_box["response"] = client.post(
            "/submissions",
            json={
                "tool": "tool-b",
                "env": {"X": "2", "NEW": "n"},
                "deployment": "demo-app",
                "container": "app",
            },
        )

    thread = threading.Thread(target=tool_b_submission)
    thread.start()
    assert gate.entered.wait(timeout=10)

    # The gate auto-disarmed while tool-b stays parked.  tool-a's intervening
    # commit on the same container can therefore run; it still owns X, so the
    # fresh in-txn re-judge keeps conflicting.
    interleaved = client.post(
        "/submissions",
        json={
            "tool": "tool-a",
            "env": {"X": "1", "KEEP": "yes", "MID": "m"},
            "deployment": "demo-app",
            "container": "app",
        },
    )
    assert interleaved.status_code == 200

    gate.release()
    thread.join(timeout=10)

    response = result_box["response"]
    assert response.status_code == 409
    assert response.json()["conflicts"] == [
        {"variable": "X", "managers": ["tool-a"]}
    ]
    # Nothing from tool-b's order was applied, including its clean variable.
    variables = client.get("/state").json()["variables"]
    names = {item["variable"] for item in variables}
    assert names == {"KEEP", "MID", "X"}


def test_cancel_and_confirm_race_has_single_winner_and_atomic_write(client):
    """Cancel-before-confirm => 409 and no env writes, repeated under load."""
    for round_index in range(25):
        var = f"RACE_{round_index}"
        assert (
            client.post(
                "/submissions",
                json={
                    "tool": "tool-a",
                    "env": {var: "1"},
                    "deployment": "demo-app",
                    "container": "app",
                },
            ).status_code
            == 200
        )
        preview = client.post(
            "/previews",
            json={
                "tool": "tool-b",
                "env": {var: "2"},
                "takeovers": [var],
                "deployment": "demo-app",
                "container": "app",
            },
        ).json()
        preview_id = preview["preview_id"]

        outcomes: list[tuple[str, int]] = []

        def cancel() -> None:
            response = client.delete(f"/previews/{preview_id}")
            outcomes.append(("cancel", response.status_code))

        def confirm() -> None:
            response = client.post(f"/previews/{preview_id}/confirm")
            outcomes.append(("confirm", response.status_code))

        threads = [
            threading.Thread(target=cancel),
            threading.Thread(target=confirm),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        confirm_code = next(code for name, code in outcomes if name == "confirm")
        cancel_code = next(code for name, code in outcomes if name == "cancel")

        if confirm_code == 200:
            # Confirm won: cancellation must have lost, value updated.
            assert cancel_code == 409
            assert (
                client.get(f"/previews/{preview_id}").json()["status"]
                == "confirmed"
            )
        else:
            # Cancel won first: confirm is 409 and not a single variable of
            # the confirmation was written.
            assert confirm_code == 409
            assert cancel_code == 200
            assert (
                client.get(f"/previews/{preview_id}").json()["status"]
                == "cancelled"
            )

        variables = {
            item["variable"]: (item["value"], tuple(item["managers"]))
            for item in client.get("/state").json()["variables"]
        }
        if confirm_code == 200:
            assert variables[var] == ("2", ("tool-b",))
        else:
            assert variables[var] == ("1", ("tool-a",))


def test_separate_processes_share_one_sqlite_file(tmp_path):
    """Several OS processes open the same DB file via the same API."""
    from tests.mp_worker import run_submissions

    db_path = str(tmp_path / "shared.db")
    worker_count = 6
    ctx = mp.get_context("spawn")
    queue: mp.Queue = ctx.Queue()
    processes = [
        ctx.Process(target=run_submissions, args=(db_path, index, queue))
        for index in range(worker_count)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=60)
        assert process.exitcode == 0

    results = [queue.get(timeout=10) for _ in range(worker_count)]
    for index, shared_code, shared_text, private_code, private_text in results:
        assert shared_code == 200, (index, shared_text)
        assert private_code == 200, (index, private_text)

    # WAL is what allows concurrent readers and a writer across processes.
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        shared_version = conn.execute(
            """
            SELECT version FROM container_versions
            WHERE deployment = 'demo-app' AND container = 'app'
            """
        ).fetchone()[0]
        assert shared_version == worker_count

    app = create_app(db_path)
    with TestClient(app) as client:
        shared = client.get("/state").json()["variables"]
        assert shared == [
            {
                "variable": "SHARED",
                "value": "same",
                "managers": sorted(f"proc-{i}" for i in range(worker_count)),
            }
        ]
        for index in range(worker_count):
            private = client.get(
                "/state",
                params={
                    "deployment": "demo-app",
                    "container": f"box-{index}",
                },
            ).json()["variables"]
            assert private == [
                {
                    "variable": "PRIVATE",
                    "value": str(index),
                    "managers": [f"proc-{index}"],
                }
            ]
