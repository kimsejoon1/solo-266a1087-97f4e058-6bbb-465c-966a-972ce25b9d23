"""FastAPI rehearsal API for multi-tool env ownership."""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from app.db import (
    DEFAULT_DB_PATH,
    MAX_VERSION_RETRIES,
    ContainerVersionChanged,
    Database,
    PreviewAlreadyResolved,
    utcnow,
)
from app.engine import Change, Conflict, Plan, compute_plan
from app.models import DEFAULT_CONTAINER, DEFAULT_DEPLOYMENT, Submission


def _change_payload(change: Change) -> dict[str, Any]:
    return {
        "variable": change.variable,
        "action": change.action,
        "previous_value": change.previous_value,
        "value": change.value,
        "previous_managers": list(change.previous_managers),
        "managers": list(change.managers),
    }


def _conflict_payload(conflict: Conflict) -> dict[str, Any]:
    return {
        "variable": conflict.variable,
        "managers": list(conflict.managers),
    }


def _plan_payload(plan: Plan) -> dict[str, Any]:
    return {
        "applicable": plan.applicable,
        "changes": [_change_payload(change) for change in plan.changes],
        "conflicts": [_conflict_payload(c) for c in plan.conflicts],
    }


def _state_payload(state: dict, deployment: str, container: str) -> dict[str, Any]:
    return {
        "deployment": deployment,
        "container": container,
        "variables": [
            {
                "variable": name,
                "value": entry.value,
                "managers": sorted(entry.managers),
            }
            for name, entry in sorted(state.items())
        ],
    }


def _conflict_response(plan: Plan, preview_id: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {
        "error": "conflict",
        "message": (
            "one or more variables are managed by other tools; "
            "list each one explicitly in takeovers to change it"
        ),
        "conflicts": [_conflict_payload(c) for c in plan.conflicts],
        "applied": False,
    }
    if preview_id is not None:
        body["preview_id"] = preview_id
    return JSONResponse(status_code=409, content=body)


def create_app(db_path: str | None = None) -> FastAPI:
    database = Database(db_path or DEFAULT_DB_PATH)

    app = FastAPI(title="Env Ownership Rehearsal API", version="1.0.0")
    app.state.db = database

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/state")
    def get_state(
        deployment: str = Query(DEFAULT_DEPLOYMENT),
        container: str = Query(DEFAULT_CONTAINER),
    ) -> dict[str, Any]:
        state, _version = database.load_snapshot(deployment, container)
        return _state_payload(state, deployment, container)

    @app.post("/submissions", status_code=200)
    def submit(submission: Submission) -> Any:
        """Apply a full declaration atomically.

        The first merge runs against a lock-free snapshot so other containers
        keep committing while this one is still merging.  Inside the short
        write transaction the state is read again from that transaction's own
        (self-consistent) snapshot and the plan is re-derived from it; a
        version compare-and-swap then proves that snapshot is still the
        latest committed one.  Losing the CAS raises
        :class:`ContainerVersionChanged`, and we retry in a brand-new
        transaction -- which necessarily takes a fresh snapshot.  A plan that
        conflicts applies nothing and returns 409.
        """
        # The (potentially slow) merge is first computed against a lock-free
        # snapshot, so other containers keep committing while this request is
        # still working and this process never holds SQLite's single writer
        # during computation.  This plan is never trusted on its own: the
        # write transaction below re-reads state and version from one
        # self-consistent snapshot and re-derives the plan authoritatively.
        snapshot_state, _snapshot_version = database.load_snapshot(
            submission.deployment, submission.container
        )
        compute_plan(snapshot_state, submission)

        for _ in range(MAX_VERSION_RETRIES):
            try:
                with database.transaction() as conn:
                    # Authoritative snapshot for this attempt: state and
                    # version always come from the same transaction view.
                    state = database.load_state(
                        conn, submission.deployment, submission.container
                    )
                    version = database.get_container_version(
                        conn, submission.deployment, submission.container
                    )
                    plan = compute_plan(state, submission)
                    if not plan.applicable:
                        # Whole order writes nothing.
                        return _conflict_response(plan)

                    # CAS: only one writer can move this version forward.
                    database.bump_container_version(
                        conn,
                        submission.deployment,
                        submission.container,
                        version,
                    )
                    database.save_state(
                        conn,
                        submission.deployment,
                        submission.container,
                        plan.state,
                    )

                return {
                    "applied": True,
                    "deployment": submission.deployment,
                    "container": submission.container,
                    "tool": submission.tool,
                    **_plan_payload(plan),
                    "state": _state_payload(
                        plan.state,
                        submission.deployment,
                        submission.container,
                    )["variables"],
                }
            except ContainerVersionChanged:
                # Another writer committed this container first.  A new
                # transaction reads a fresh snapshot, so re-judge from it.
                continue

        # Very hot same-container contention; surface as a conflict so the
        # caller can retry the whole submission.
        return JSONResponse(
            status_code=409,
            content={
                "error": "conflict",
                "message": (
                    "the container changed repeatedly while applying this "
                    "submission; please retry"
                ),
                "conflicts": [],
                "applied": False,
            },
        )

    @app.post("/previews", status_code=201)
    def create_preview(submission: Submission) -> Any:
        """Compute a preview against the state *now*.

        Nothing is reserved: other tools keep submitting normally until the
        preview is confirmed, and confirmation recomputes from live state.
        """
        preview_id = uuid.uuid4().hex
        created_at = utcnow()
        # Read-only merge, no write lock: other containers (and this one)
        # keep committing while the preview is being prepared.
        state, _version = database.load_snapshot(
            submission.deployment, submission.container
        )
        plan = compute_plan(state, submission)
        result = _plan_payload(plan)
        with database.transaction() as conn:
            database.insert_preview(
                conn,
                preview_id=preview_id,
                deployment=submission.deployment,
                container=submission.container,
                tool=submission.tool,
                env=submission.env,
                takeovers=submission.takeovers,
                result=result,
                created_at=created_at,
            )
        return {
            "preview_id": preview_id,
            "status": "pending",
            "tool": submission.tool,
            "deployment": submission.deployment,
            "container": submission.container,
            "created_at": created_at,
            **result,
        }

    def _preview_response(row) -> dict[str, Any]:
        result = row["result_json"]
        result = json.loads(result) if isinstance(result, str) else result
        return {
            "preview_id": row["id"],
            "status": row["status"],
            "tool": row["tool"],
            "deployment": row["deployment"],
            "container": row["container"],
            "created_at": row["created_at"],
            "confirmed_at": row["confirmed_at"],
            **result,
        }

    @app.get("/previews/{preview_id}")
    def get_preview(preview_id: str) -> Any:
        row = database.get_preview(preview_id)
        if row is None:
            raise HTTPException(status_code=404, detail="preview not found")
        return _preview_response(row)

    @app.post("/previews/{preview_id}/confirm")
    def confirm_preview(preview_id: str) -> Any:
        """Recompute the pending submission against live state and apply it.

        The preview status check, env merge, version CAS and env write all
        happen inside one write transaction, so the env change and the
        preview's status flip become visible together (or neither does).  A
        preview that was cancelled or already confirmed yields 409 and writes
        no variables.
        """
        # Cheap existence/status pre-check without holding the write lock.
        preview = database.get_preview(preview_id)
        if preview is None:
            raise HTTPException(status_code=404, detail="preview not found")
        if preview["status"] != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"preview already {preview['status']}",
            )

        for _ in range(MAX_VERSION_RETRIES):
            try:
                with database.transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM previews WHERE id = ?", (preview_id,)
                    ).fetchone()
                    if row is None:
                        raise HTTPException(
                            status_code=404, detail="preview not found"
                        )
                    if row["status"] != "pending":
                        # Cancel/confirm won the race: nothing is written.
                        raise HTTPException(
                            status_code=409,
                            detail=f"preview already {row['status']}",
                        )

                    submission = Submission(
                        tool=row["tool"],
                        env=json.loads(row["env_json"]),
                        takeovers=json.loads(row["takeovers_json"]),
                        deployment=row["deployment"],
                        container=row["container"],
                    )

                    # Authoritative state+version from this one transaction
                    # snapshot, then re-derive the plan against live values
                    # and managers.
                    state = database.load_state(
                        conn, submission.deployment, submission.container
                    )
                    version = database.get_container_version(
                        conn, submission.deployment, submission.container
                    )
                    plan = compute_plan(state, submission)
                    if not plan.applicable:
                        # Still conflicting: leave the preview pending for a
                        # later retry; no env write happens in this txn.
                        return _conflict_response(plan, preview_id=preview_id)

                    database.bump_container_version(
                        conn,
                        submission.deployment,
                        submission.container,
                        version,
                    )
                    database.save_state(
                        conn,
                        submission.deployment,
                        submission.container,
                        plan.state,
                    )
                    # Same transaction: env changes and preview status become
                    # visible together, or neither does.
                    database.mark_confirmed(conn, preview_id, utcnow())

                    return {
                        "preview_id": preview_id,
                        "status": "confirmed",
                        "applied": True,
                        "deployment": submission.deployment,
                        "container": submission.container,
                        "tool": submission.tool,
                        **_plan_payload(plan),
                        "state": _state_payload(
                            plan.state,
                            submission.deployment,
                            submission.container,
                        )["variables"],
                    }
            except ContainerVersionChanged:
                # The same container changed while we merged; retry with a
                # fresh transaction/snapshot.  The preview is still pending
                # because nothing was committed.
                continue

        return JSONResponse(
            status_code=409,
            content={
                "error": "conflict",
                "message": (
                    "the container changed repeatedly while confirming this "
                    "preview; please retry"
                ),
                "conflicts": [],
                "applied": False,
                "preview_id": preview_id,
            },
        )

    @app.delete("/previews/{preview_id}")
    def cancel_preview(preview_id: str) -> Any:
        with database.transaction() as conn:
            row = conn.execute(
                "SELECT status FROM previews WHERE id = ?", (preview_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="preview not found")
            if row["status"] != "pending":
                raise HTTPException(
                    status_code=409, detail=f"preview already {row['status']}"
                )
            try:
                database.mark_cancelled(conn, preview_id)
            except PreviewAlreadyResolved:
                raise HTTPException(
                    status_code=409, detail="preview no longer pending"
                )
        return {"preview_id": preview_id, "status": "cancelled"}

    return app


app = create_app()
