"""Run Again over HTTP and MCP (kriflow#703, ADR 0038): a done run of a workflow with
`reuse: true` runs again on its current version, its research Reused and its pick answered by
the Standing Answer, so no agent starts and no gate asks. The research stage can be made fresh.
Real DBOS on SQLite, the scripted Agent SDK CLI and the fake connector transport."""

import test_library_http
from api_fakes import until
from fastapi.testclient import TestClient
from test_library_http import RENDER, SHORT, get, run_to_done

from kriflow_swarm.fake import Script

running = test_library_http.running  # its fixture: the app with the scripted swarm


def test_a_done_run_runs_again_reusing_its_work_and_answers(
    running: TestClient, script: Script
) -> None:
    world = running.post("/api/worlds", json={"name": "Video"}).json()["id"]
    assert running.post(f"/api/worlds/{world}/connectors", json=RENDER).status_code == 201
    created = running.post(f"/api/worlds/{world}/workflows", json={"yaml": "reuse: true\n" + SHORT})
    workflow = created.json()["workflow_id"]
    source = run_to_done(running, workflow)
    sessions = len(script.sessions)

    again = running.post(f"/api/runs/{source['id']}/again", json={})
    assert again.status_code == 201, again.json()
    run = again.json()
    assert run["again_from"]["run_id"] == source["id"] and run["again_from"]["fresh"] is None
    until(lambda: get(running, run["id"])["status"] == "done")
    done = get(running, run["id"])
    assert done["stages"][0]["reused_from"]["run_id"] == source["id"]
    assert [d["choice"] for d in done["decisions"]] == ["1"]  # the Standing Answer, no wait
    assert len(script.sessions) == sessions  # no agent started
    assert [f["id"] for f in get(running, source["id"])["forks"]] == [run["id"]]

    fresh = running.post(f"/api/runs/{source['id']}/again", json={"fresh_stage": "research"})
    assert fresh.json()["again_from"]["fresh"] == "research"
    until(lambda: get(running, fresh.json()["id"])["status"] in ("waiting_gate", "done"))
    assert len(script.sessions) > sessions  # research was made again

    unknown = running.post(f"/api/runs/{source['id']}/again", json={"fresh_stage": "nope"})
    assert unknown.status_code == 409 and "nope" in unknown.json()["detail"]
    assert running.post("/api/runs/run_nope/again", json={}).status_code == 404
