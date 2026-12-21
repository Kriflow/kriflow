"""Check Workflows over HTTP (kriflow#704, ADR 0038): `POST /api/checks` starts the current
version of every world's check, with no Retro, and a check that passed archives itself; a
check with an agent stage is refused at save. Real DBOS on SQLite, the fake `maker`."""

import contextlib
import io
import json
import threading

import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_publish_http import running, setup, until, weekly

from kriflow_api import check_workflows

CHECK = "name: Check\ncheck: true\nstages:\n  - connector: render\n    calls: maker\n"
_ = running  # its fixture


def test_a_deploy_starts_every_check_once_and_a_passed_one_archives_itself(
    running: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, workflow = setup(running, CHECK)
    other = running.post(f"/api/worlds/{world}/workflows", json={"yaml": weekly()})
    assert other.status_code == 201  # not a check: never started by one

    (run_id,) = running.post("/api/checks", json={}).json()["runs"]
    until(lambda: running.get(f"/api/runs/{run_id}").json()["archived_at"] is not None)
    run = running.get(f"/api/runs/{run_id}").json()
    assert run["workflow_id"] == workflow and run["status"] == "done"
    assert [s["type"] for s in run["stages"]] == ["connector"]  # no Retro
    assert running.post("/api/checks", json={"packages": ["remotion_render"]}).json() == {
        "runs": []
    }  # it calls no such package

    server = uvicorn.Server(uvicorn.Config(running.app, host="127.0.0.1", port=0))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started)
        port = server.servers[0].sockets[0].getsockname()[1]
        monkeypatch.setenv("KRIFLOW_DRAIN_URL", f"http://127.0.0.1:{port}")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            check_workflows.main([])
        assert len(json.loads(out.getvalue())["runs"]) == 1
    finally:
        server.should_exit = True
        thread.join(10)


def test_a_check_with_an_agent_stage_is_refused(running: TestClient) -> None:
    world = running.post("/api/worlds", json={"name": "Checked"}).json()["id"]
    agent = CHECK + "  - swarm: write\n    goal: Write.\n    done_when: Written.\n"
    saved = running.post(f"/api/worlds/{world}/workflows", json={"yaml": agent})
    assert saved.status_code == 422
    assert "runs no agent stage" in saved.text
