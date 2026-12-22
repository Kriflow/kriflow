"""The backfill over HTTP and its console script (kriflow#702, ADR 0038 decision 5): a run
from before recording began is keyed into its world's Result Store, its pick kept as a
Standing Answer; a second call stores nothing. Real DBOS on SQLite, the scripted swarm."""

import contextlib
import io
import json
import threading
from contextlib import closing
from pathlib import Path

import pytest
import test_library_http
import uvicorn
from api_fakes import until
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_library_http import run_to_done, setup

from kriflow_api import backfill
from kriflow_kernel.sqlite import connect

running = test_library_http.running  # its fixture: the app with the scripted swarm


def forget(root: Path) -> None:
    """The store as it was before recording began."""
    with closing(connect(root / "swarmify.db")) as conn:
        conn.execute("DELETE FROM stage_results")
        conn.execute("DELETE FROM standing_answers")
        conn.commit()


def done(client: TestClient, days: int = 30) -> dict:
    """Start a backfill and wait for it, as the script does."""
    started = client.post("/api/results/backfill", json={"days": days})
    assert started.status_code == 200
    until(lambda: client.get("/api/results/backfill").json()["state"] != "running")
    return client.get("/api/results/backfill").json()


def test_it_keys_old_runs_once_in_the_background_and_the_script_follows_it(
    running: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, workflow = setup(running)
    run_to_done(running, workflow)
    forget(tmp_path)
    assert running.get("/api/results/backfill").json()["state"] == "idle"

    first = done(running)
    # research and the pick; the fake render left no files, so nothing says it still has them
    assert first["state"] == "done", first
    assert (first["runs"], first["stages"], first["answers"]) == (1, 1, 1)
    assert first["worlds"] >= 1 and first["ended_at"]
    again = done(running)
    assert (again["runs"], again["stages"], again["answers"]) == (1, 0, 0)
    assert running.post("/api/results/backfill", json={"days": 0}).status_code == 422

    forget(tmp_path)
    server = uvicorn.Server(uvicorn.Config(running.app, host="127.0.0.1", port=0))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started)
        port = server.servers[0].sockets[0].getsockname()[1]
        monkeypatch.setenv("KRIFLOW_DRAIN_URL", f"http://127.0.0.1:{port}")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            backfill.main(["--days", "30"], poll=0.05)
        summary = json.loads(out.getvalue())
        assert (summary["state"], summary["stages"]) == ("done", 1)
    finally:
        server.should_exit = True
        thread.join(10)


def test_a_second_start_joins_the_backfill_under_way(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    class Slow:
        def backfill(self, _world: str, _since: str) -> dict[str, int]:
            release.wait(10)
            return {"runs": 2, "stages": 1, "answers": 0}

    class Boom:
        def backfill(self, _world: str, _since: str) -> dict[str, int]:
            raise OSError("disk gone")

    class Worlds:
        def list_all(self) -> list:
            return [type("W", (), {"id": "w"})()]

    app = FastAPI()
    app.include_router(backfill.router(Slow(), Worlds()))  # type: ignore[arg-type]
    client = TestClient(app)
    first = client.post("/api/results/backfill", json={"days": 7}).json()
    second = client.post("/api/results/backfill", json={"days": 30}).json()
    assert first["state"] == second["state"] == "running"
    assert second["days"] == 7 and second["started_at"] == first["started_at"]
    release.set()
    until(lambda: client.get("/api/results/backfill").json()["state"] == "done")
    assert client.get("/api/results/backfill").json()["runs"] == 2

    failing = FastAPI()
    failing.include_router(backfill.router(Boom(), Worlds()))  # type: ignore[arg-type]
    client = TestClient(failing)
    client.post("/api/results/backfill")
    until(lambda: client.get("/api/results/backfill").json()["state"] != "running")
    assert client.get("/api/results/backfill").json()["error"] == "OSError: disk gone"
