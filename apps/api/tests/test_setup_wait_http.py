"""A connector stage whose package needs its Setup or a sign-in again waits instead of failing
(the YouTube sign-in that lapsed on 2026-12-22): the inbox lists a gate of kind `setup`, and
saving the Setup or finishing the sign-in on the Connectors page runs the stage again by
itself. DBOS runs for real on SQLite; the fake ConnectorTransport stands in for the processes."""

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
from api_fakes import install
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kriflow_connectors import FakeTransport, oauth
from kriflow_connectors.fake_oauth import FakeProvider

PROBE = "packages/connectors/tests/fixtures/packages/probe"
MAKER = {
    "name": "maker",
    "kind": "stage",
    "server": "uvx maker-mcp",
    "credentials": {},
    "stage_types": ["connector"],
}


@pytest.fixture
def running(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


def until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 20
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def waiting(client: TestClient, world: str, yaml: str) -> tuple[str, dict]:
    saved = client.post(f"/api/worlds/{world}/workflows", json={"yaml": yaml})
    assert saved.status_code == 201, saved.text
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(
        lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("waiting_gate", "failed")
    )
    got = client.get(f"/api/runs/{run['id']}").json()
    assert got["status"] == "waiting_gate", got["stages"][-1]["error"]
    (gate,) = [g for g in client.get("/api/gates").json() if g["run_id"] == run["id"]]
    return run["id"], gate


def status(client: TestClient, run_id: str) -> str:
    return client.get(f"/api/runs/{run_id}").json()["status"]


def test_saving_the_setup_runs_the_waiting_stage_again(
    running: TestClient, transport: FakeTransport
) -> None:
    assert install(running, PROBE).status_code == 201
    world = running.post("/api/worlds", json={"name": "Probe"}).json()["id"]
    running.put(f"/api/worlds/{world}/packages/probe", json={"version": "1.0.0"})
    run_id, gate = waiting(
        running, world, "name: Probe it\nstages:\n  - connector: probe\n    calls: probe\n"
    )
    assert (gate["kind"], gate["ask"]) == ("setup", "probe needs its Setup on the Connectors page")
    assert not any(t == "probe" for _, t, _, _ in transport.calls)  # nothing was called

    url = f"/api/worlds/{world}/packages/probe/setup"
    assert running.put(url, json={"shared": {"api_key": "k"}}).status_code == 200
    until(lambda: status(running, run_id) == "done")
    assert [t for _, t, _, _ in transport.calls].count("probe") == 1
    assert running.get("/api/gates").json() == []


def test_signing_in_again_posts_the_short_that_waited(
    running: TestClient, transport: FakeTransport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The incident: an unattended private upload whose account is not signed in."""
    world = running.post("/api/worlds", json={"name": "Video"}).json()["id"]
    url = f"/api/worlds/{world}/packages/fake_publish/setup"
    body = {"shared": {"account_client_id": "app", "account_client_secret": "shh"}}
    assert running.put(url, json=body).status_code == 200  # still no account: it waits on
    assert running.post(f"/api/worlds/{world}/connectors", json=MAKER).status_code == 201
    yaml = """name: Upload
stages:
  - connector: render
    calls: maker
    output: short.mp4
  - connector: upload
    calls: fake_publish
    input: short.mp4
    unattended: true
    params:
      title: Five hooks that work
      visibility: private
"""

    def render(args: dict) -> dict:  # what the render stage would leave in the run folder
        out = Path(args["output_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"video")
        return {"ok": True}

    transport.outputs["maker.maker"] = [render]
    transport.outputs["publish"] = [{"id": "v1", "url": "https://youtu.be/v1", "status": "private"}]
    run_id, gate = waiting(running, world, yaml)
    assert (gate["kind"], gate["ask"]) == (
        "setup", "fake_publish needs sign-in on the Connectors page"
    )  # fmt: skip

    with FakeProvider(client_id="app", client_secret="shh") as platform:
        post = httpx.post
        monkeypatch.setattr(
            oauth.httpx, "post", lambda _url, **kw: post(f"{platform.url}/token", **kw)
        )
        asked = urlparse(running.post(f"{url}/oauth/account").json()["url"])
        back = urlparse(httpx.get(f"{platform.url}/authorize?{asked.query}").headers["location"])
        done = running.get(f"/api/setup/oauth/callback?{back.query}", follow_redirects=False)
        assert done.headers["location"] == f"/worlds/{world}/connectors?sign_in=fake_publish"
        until(lambda: status(running, run_id) in ("done", "failed"))
    ended = running.get(f"/api/runs/{run_id}").json()
    assert ended["status"] == "done", ended["stages"][-1]["error"]
    assert [t for _, t, _, _ in transport.calls].count("publish") == 1
