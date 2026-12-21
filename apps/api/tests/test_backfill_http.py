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


def test_it_keys_old_runs_once_and_the_script_calls_it(
    running: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, workflow = setup(running)
    run_to_done(running, workflow)
    forget(tmp_path)

    first = running.post("/api/results/backfill", json={})
    assert first.status_code == 200
    # research and the pick; the fake render left no files, so nothing says it still has them
    assert first.json() == {"runs": 1, "stages": 1, "answers": 1}
    again = running.post("/api/results/backfill", json={"days": 30}).json()
    assert again == {"runs": 1, "stages": 0, "answers": 0}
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
            backfill.main(["--days", "30"])
        assert json.loads(out.getvalue())["stages"] == 1
    finally:
        server.should_exit = True
        thread.join(10)
