"""End-to-end tests against the FastAPI app with a real SQLite file."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

DEPLOY = "demo-app"
CONTAINER = "app"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as test_client:
        yield test_client


def submit(client, tool, env, takeovers=None):
    return client.post(
        "/submissions",
        json={
            "tool": tool,
            "env": env,
            "takeovers": takeovers or [],
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    )


def state(client):
    response = client.get(
        "/state", params={"deployment": DEPLOY, "container": CONTAINER}
    )
    assert response.status_code == 200
    return {
        item["variable"]: (item["value"], tuple(item["managers"]))
        for item in response.json()["variables"]
    }


def test_same_value_is_jointly_managed(client):
    assert submit(client, "tool-a", {"LOG_LEVEL": "info"}).status_code == 200
    response = submit(client, "tool-b", {"LOG_LEVEL": "info"})
    assert response.status_code == 200
    body = response.json()
    assert body["applied"] is True
    assert body["changes"] == [
        {
            "variable": "LOG_LEVEL",
            "action": "join",
            "previous_value": "info",
            "value": "info",
            "previous_managers": ["tool-a"],
            "managers": ["tool-a", "tool-b"],
        }
    ]
    assert state(client) == {"LOG_LEVEL": ("info", ("tool-a", "tool-b"))}


def test_omitting_variable_releases_only_that_tool(client):
    submit(client, "tool-a", {"LOG_LEVEL": "info", "TIMEOUT": "30"})
    submit(client, "tool-b", {"LOG_LEVEL": "info", "TIMEOUT": "30"})

    response = submit(client, "tool-a", {"LOG_LEVEL": "info"})
    assert response.status_code == 200
    change = response.json()["changes"]
    assert change == [
        {
            "variable": "TIMEOUT",
            "action": "release",
            "previous_value": "30",
            "value": "30",
            "previous_managers": ["tool-a", "tool-b"],
            "managers": ["tool-b"],
        }
    ]
    assert state(client) == {
        "LOG_LEVEL": ("info", ("tool-a", "tool-b")),
        "TIMEOUT": ("30", ("tool-b",)),
    }


def test_last_manager_leaving_deletes_value(client):
    submit(client, "tool-a", {"TIMEOUT": "30"})
    submit(client, "tool-b", {"TIMEOUT": "30"})
    submit(client, "tool-a", {})
    assert state(client) == {"TIMEOUT": ("30", ("tool-b",))}

    response = submit(client, "tool-b", {})
    assert response.status_code == 200
    assert response.json()["changes"] == [
        {
            "variable": "TIMEOUT",
            "action": "delete",
            "previous_value": "30",
            "value": None,
            "previous_managers": ["tool-b"],
            "managers": [],
        }
    ]
    assert state(client) == {}


def test_changing_other_managed_value_without_takeover_conflicts(client):
    submit(client, "tool-a", {"REPLICAS": "2"})

    response = submit(client, "tool-b", {"REPLICAS": "3"})
    assert response.status_code == 409
    body = response.json()
    assert body["applied"] is False
    assert body["conflicts"] == [{"variable": "REPLICAS", "managers": ["tool-a"]}]
    # Nothing was applied.
    assert state(client) == {"REPLICAS": ("2", ("tool-a",))}


def test_takeover_must_be_itemised(client):
    submit(client, "tool-a", {"A": "1", "B": "1", "C": "1"})

    response = submit(client, "tool-b", {"A": "2", "B": "2", "C": "2"}, ["A"])
    assert response.status_code == 409
    # Both conflicts are listed, not just the first one.
    assert response.json()["conflicts"] == [
        {"variable": "B", "managers": ["tool-a"]},
        {"variable": "C", "managers": ["tool-a"]},
    ]
    # Even the correctly-taken-over variable was not applied: all or nothing.
    assert state(client) == {
        "A": ("1", ("tool-a",)),
        "B": ("1", ("tool-a",)),
        "C": ("1", ("tool-a",)),
    }


def test_successful_takeover_makes_submitter_sole_manager(client):
    submit(client, "tool-a", {"IMAGE_TAG": "v1", "SHARED": "x"})
    submit(client, "tool-b", {"IMAGE_TAG": "v1", "SHARED": "x"})

    response = submit(
        client, "tool-b", {"IMAGE_TAG": "v2", "SHARED": "x"}, ["IMAGE_TAG"]
    )
    assert response.status_code == 200
    body = response.json()
    assert body["changes"] == [
        {
            "variable": "IMAGE_TAG",
            "action": "takeover",
            "previous_value": "v1",
            "value": "v2",
            "previous_managers": ["tool-a", "tool-b"],
            "managers": ["tool-b"],
        }
    ]
    assert state(client) == {
        "IMAGE_TAG": ("v2", ("tool-b",)),
        "SHARED": ("x", ("tool-a", "tool-b")),
    }

    # Original manager can no longer change it without taking it back.
    response = submit(client, "tool-a", {"IMAGE_TAG": "v3", "SHARED": "x"})
    assert response.status_code == 409
    assert response.json()["conflicts"] == [
        {"variable": "IMAGE_TAG", "managers": ["tool-b"]}
    ]


def test_takeover_of_same_value_makes_submitter_sole_manager(client):
    submit(client, "tool-a", {"X": "1"})
    submitted = client.post(
        "/submissions",
        json={
            "tool": "tool-b",
            "env": {"X": "1"},
            "takeovers": ["X"],
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    )
    assert submitted.status_code == 200
    assert submitted.json()["changes"][0]["action"] == "takeover"
    assert state(client) == {"X": ("1", ("tool-b",))}


def test_takeover_of_variable_managed_only_by_submitter_is_noop(client):
    submit(client, "tool-a", {"X": "1"})
    response = submit(client, "tool-a", {"X": "1"}, ["X"])
    assert response.status_code == 200
    assert response.json()["changes"] == []
    assert state(client) == {"X": ("1", ("tool-a",))}


def test_unmanaged_value_requires_no_takeover(client):
    # A tool can pre-empt a value nobody manages yet.
    submit(client, "tool-a", {})
    response = submit(client, "tool-b", {"NEW": "1"})
    assert response.status_code == 200
    assert response.json()["changes"][0]["action"] == "create"


def test_preview_shows_values_and_ownership_without_applying(client):
    submit(client, "tool-a", {"X": "1", "Y": "9"})

    response = client.post(
        "/previews",
        json={
            "tool": "tool-b",
            "env": {"X": "2", "Z": "5"},
            "takeovers": ["X"],
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "pending"
    assert body["applicable"] is True
    assert body["changes"] == [
        {
            "variable": "X",
            "action": "takeover",
            "previous_value": "1",
            "value": "2",
            "previous_managers": ["tool-a"],
            "managers": ["tool-b"],
        },
        {
            "variable": "Z",
            "action": "create",
            "previous_value": None,
            "value": "5",
            "previous_managers": [],
            "managers": ["tool-b"],
        },
    ]
    # Previewing changes nothing.
    assert state(client) == {"X": ("1", ("tool-a",)), "Y": ("9", ("tool-a",))}

    fetched = client.get(f"/previews/{body['preview_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["changes"] == body["changes"]


def test_preview_with_conflict_is_not_applicable(client):
    submit(client, "tool-a", {"X": "1"})
    response = client.post(
        "/previews",
        json={
            "tool": "tool-b",
            "env": {"X": "2"},
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["applicable"] is False
    assert body["conflicts"] == [{"variable": "X", "managers": ["tool-a"]}]


def test_other_tools_keep_submitting_while_preview_is_pending(client):
    submit(client, "tool-a", {"X": "1"})

    preview = client.post(
        "/previews",
        json={
            "tool": "tool-b",
            "env": {"X": "1"},
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    ).json()
    assert preview["changes"][0]["action"] == "join"

    # Another tool submits between preview and confirm.
    assert submit(client, "tool-c", {"X": "1"}).status_code == 200

    confirmed = client.post(f"/previews/{preview['preview_id']}/confirm")
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert body["status"] == "confirmed"
    # The confirmation reports the *current* ownership, not the preview's.
    assert body["changes"] == [
        {
            "variable": "X",
            "action": "join",
            "previous_value": "1",
            "value": "1",
            "previous_managers": ["tool-a", "tool-c"],
            "managers": ["tool-a", "tool-b", "tool-c"],
        }
    ]
    assert state(client) == {"X": ("1", ("tool-a", "tool-b", "tool-c"))}


def test_confirmation_recomputes_and_can_conflict(client):
    # tool-b is the sole manager and previews a plain value change.
    assert submit(client, "tool-b", {"X": "1"}).status_code == 200
    preview = client.post(
        "/previews",
        json={
            "tool": "tool-b",
            "env": {"X": "2"},
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    ).json()
    assert preview["applicable"] is True
    assert preview["changes"][0]["action"] == "update"

    # Meanwhile tool-a takes X over with a different value, becoming sole
    # manager.  tool-b's preview did not ask to take anything over, so it no
    # longer applies.
    assert submit(client, "tool-a", {"X": "5"}, ["X"]).status_code == 200

    response = client.post(f"/previews/{preview['preview_id']}/confirm")
    assert response.status_code == 409
    body = response.json()
    assert body["preview_id"] == preview["preview_id"]
    assert body["conflicts"] == [{"variable": "X", "managers": ["tool-a"]}]
    assert state(client) == {"X": ("5", ("tool-a",))}

    # Preview stays pending so it can be retried after adding the takeover.
    still = client.get(f"/previews/{preview['preview_id']}")
    assert still.json()["status"] == "pending"


def test_confirmation_after_conflicting_tools_leave(client):
    submit(client, "tool-a", {"X": "1"})
    preview = client.post(
        "/previews",
        json={
            "tool": "tool-b",
            "env": {"X": "2"},
            "takeovers": ["X"],
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    ).json()

    # tool-a releases X before confirmation.
    assert submit(client, "tool-a", {}).status_code == 200
    response = client.post(f"/previews/{preview['preview_id']}/confirm")
    assert response.status_code == 200
    assert state(client) == {"X": ("2", ("tool-b",))}


def test_preview_can_only_be_confirmed_once(client):
    preview = client.post(
        "/previews",
        json={
            "tool": "tool-a",
            "env": {"X": "1"},
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    ).json()
    assert (
        client.post(f"/previews/{preview['preview_id']}/confirm").status_code == 200
    )
    again = client.post(f"/previews/{preview['preview_id']}/confirm")
    assert again.status_code == 409


def test_cancelled_preview_cannot_be_confirmed(client):
    preview = client.post(
        "/previews",
        json={
            "tool": "tool-a",
            "env": {"X": "1"},
            "deployment": DEPLOY,
            "container": CONTAINER,
        },
    ).json()
    assert client.delete(f"/previews/{preview['preview_id']}").status_code == 200
    assert (
        client.post(f"/previews/{preview['preview_id']}/confirm").status_code == 409
    )


def test_containers_are_isolated(client):
    client.post(
        "/submissions",
        json={"tool": "a", "env": {"X": "1"}, "container": "one"},
    )
    client.post(
        "/submissions",
        json={"tool": "b", "env": {"X": "2"}, "container": "two"},
    )
    one = client.get("/state", params={"container": "one"}).json()["variables"]
    two = client.get("/state", params={"container": "two"}).json()["variables"]
    assert one == [{"variable": "X", "value": "1", "managers": ["a"]}]
    assert two == [{"variable": "X", "value": "2", "managers": ["b"]}]


def test_takeover_must_be_in_env(client):
    response = client.post(
        "/submissions",
        json={
            "tool": "a",
            "env": {"X": "1"},
            "takeovers": ["Y"],
        },
    )
    assert response.status_code == 422


def test_duplicate_takeovers_rejected(client):
    response = client.post(
        "/submissions",
        json={"tool": "a", "env": {"X": "1"}, "takeovers": ["X", "X"]},
    )
    assert response.status_code == 422
