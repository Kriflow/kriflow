"""Standing Answers over HTTP (kriflow#699, ADR 0038): in a workflow with `reuse: true` a gate a
person answered answers itself in the next run with the same content, and "Ask me again" opens
it for a person. Real DBOS on SQLite, the fake ConnectorTransport behind the stage calls."""

from collections.abc import Iterator
from typing import Any

import pytest
from api_fakes import until
from fastapi import FastAPI
from fastapi.testclient import TestClient

MAKER = {"name": "maker", "kind": "stage", "server": "uvx maker-mcp", "stage_types": ["connector"]}

REUSING = """name: Render then check
reuse: true
stages:
  - connector: render
    calls: maker
    output: short.mp4
  - gate: check
    ask: Good?
"""


@pytest.fixture
def running(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


def until_status(client: TestClient, run_id: str, status: str) -> dict[str, Any]:
    until(lambda: client.get(f"/api/runs/{run_id}").json()["status"] == status)
    return client.get(f"/api/runs/{run_id}").json()


def test_a_reused_answer_needs_no_one_and_ask_me_again_opens_the_gate(
    running: TestClient,
) -> None:
    world = running.post("/api/worlds", json={"name": "Video"}).json()["id"]
    assert running.post(f"/api/worlds/{world}/connectors", json=MAKER).status_code == 201
    saved = running.post(f"/api/worlds/{world}/workflows", json={"yaml": REUSING})
    assert saved.status_code == 201, saved.text
    workflow = saved.json()["workflow_id"]

    first = running.post(f"/api/workflows/{workflow}/runs", json={}).json()
    until_status(running, first["id"], "waiting_gate")
    answered = running.post(f"/api/runs/{first['id']}/decision", json={"note": "Good."})
    assert answered.status_code == 200, answered.text
    until_status(running, first["id"], "done")

    again = running.post(f"/api/workflows/{workflow}/runs", json={}).json()
    done = until_status(running, again["id"], "done")
    (decision,) = done["decisions"]
    assert decision["note"] == "Good." and decision["reused_from"]["run_id"] == first["id"]
    assert all(g["run_id"] != again["id"] for g in running.get("/api/gates").json())

    gate = next(s for s in done["stages"] if s["name"] == "check")
    asked = running.post(f"/api/runs/{again['id']}/stages/{gate['id']}/ask-again")
    assert asked.status_code == 201, asked.text
    fork = asked.json()["fork"]
    until_status(running, fork["id"], "waiting_gate")
    assert [g["run_id"] for g in running.get("/api/gates").json()] == [fork["id"]]

    render = next(s for s in done["stages"] if s["name"] == "render")
    refused = running.post(f"/api/runs/{again['id']}/stages/{render['id']}/ask-again")
    assert refused.status_code == 422 and refused.json()["detail"] == "only a gate is asked again"
