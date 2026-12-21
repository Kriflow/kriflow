"""Connectors over HTTP: the registry, test-and-list-tools, and a connector stage's raw call,
with the fake ConnectorTransport and real DBOS on SQLite behind the app."""

import os
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from api_fakes import install
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kriflow_api.main import create_app, migrated_db, world_service
from kriflow_connectors import ConnectorError, FakeTransport, Tool
from kriflow_kernel.sqlite import connect
from kriflow_workflows import ConnectorRef, Workflows
from kriflow_workflows import SqliteStorage as WorkflowStorage
from sse import sse_events

FIXTURES = "packages/connectors/tests/fixtures/packages"
DEFAULTS = ["fake_publish", "kit", "python_script", "sketch"]
"""The fixture defaults the API tests start with (FIXTURE_DEFAULTS)."""
FAL = {
    "name": "fal_video",
    "kind": "stage",
    "server": "uvx fal-mcp",
    "credentials": {"FAL_KEY": "s3cret"},
    "stage_types": ["connector"],
}
CLIP = """name: Clip then pick
stages:
  - connector: clip
    calls: fal_video
    output: clip.mp4
    params: {seconds: 5}
  - gate: pick
    ask: Keep it?
"""


@pytest.fixture
def running(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


def world(client: TestClient) -> str:
    return client.post("/api/worlds", json={"name": "Video"}).json()["id"]


def until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_web_search_and_the_graph_are_agent_tools_not_listed_connectors(
    client: TestClient,
) -> None:
    w = world(client)
    listed = client.get(f"/api/worlds/{w}/connectors").json()
    assert not {c["name"] for c in listed} & {"web_search", "graph"}
    saved = (
        "name: s\nstages:\n  - swarm: r\n    goal: g\n    done_when: d\n"
        "    tools: [web_search, graph]\n"
    )
    assert client.post(f"/api/worlds/{w}/workflows", json={"yaml": saved}).status_code == 201
    taken = client.post(f"/api/worlds/{w}/connectors", json={**FAL, "name": "graph"})
    assert taken.status_code == 422 and "Agent Tool" in taken.text
    assert client.get("/api/worlds/world_nope/connectors").status_code == 404


def test_test_lists_the_tools_of_a_draft_without_saving_it(
    client: TestClient, transport: FakeTransport, tmp_path: Path
) -> None:
    w = world(client)
    transport.tools["fal_video"] = [Tool("fal_video", "Make a clip.", {"type": "object"})]
    tested = client.post(f"/api/worlds/{w}/connectors/test", json=FAL)
    assert tested.status_code == 200
    assert tested.json() == {
        "tools": [
            {"name": "fal_video", "description": "Make a clip.", "input_schema": {"type": "object"}}
        ]
    }
    assert transport.starts == [("fal_video", {"FAL_KEY": "s3cret"})]
    assert "fal_video" not in [c["name"] for c in client.get(f"/api/worlds/{w}/connectors").json()]
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize(
    ("over", "problem"),
    [
        ({"name": "Fal Video"}, "lower_snake_case"),
        ({"credentials": {"FAL_KEY": ""}}, "needs FAL_KEY"),
        ({"name": "nobody_home"}, "could not start"),
    ],
)
def test_test_explains_what_went_wrong(
    client: TestClient, over: dict[str, Any], problem: str
) -> None:
    answer = client.post(f"/api/worlds/{world(client)}/connectors/test", json={**FAL, **over})
    assert answer.status_code == 422 and problem in answer.json()["detail"]


def test_add_installs_a_local_package_whose_keys_are_credentials_never_returned(
    client: TestClient, tmp_path: Path, fixture_list: Path
) -> None:
    w = world(client)
    added = client.post(f"/api/worlds/{w}/connectors", json=FAL)
    assert added.status_code == 201
    body = added.json()
    assert (body["name"], body["command"], body["credentials"], body["version"]) == (
        "fal_video",
        ["uvx", "fal-mcp"],
        ["FAL_KEY"],
        "0.0.1",
    )
    assert body["missing"] == [] and "s3cret" not in added.text
    listed = client.get("/api/packages").json()
    git = str(fixture_list.parent / "repo")  # the Default List's packages repository
    assert [(p["name"], p["version"], p["source"], p.get("ref")) for p in listed] == [
        ("fake_publish", "1.0.0", git, "fake_publish-v1.0.0"),
        ("fal_video", "0.0.1", "local", None),
        ("kit", "1.0.0", git, "kit-v1.0.0"),
        ("python_script", "1.0.0", "connectors/python_script", None),
        ("sketch", "1.0.0", git, "sketch-v1.0.0"),
    ]
    assert client.get(f"/api/worlds/{w}/packages").json() == [
        {"name": "fake_publish", "version": "1.0.0"},
        {"name": "fal_video", "version": "0.0.1"},
        {"name": "kit", "version": "1.0.0"},
        {"name": "sketch", "version": "1.0.0"},
    ]
    form = client.get(f"/api/worlds/{w}/packages/fal_video/setup")
    (field,) = form.json()["fields"]
    assert (field["label"], field["env"], field["secret"], field["scope"]) == (
        "FAL_KEY",
        "FAL_KEY",
        True,
        "shared",
    )
    assert field["shared_set"] and "s3cret" not in form.text
    setup = tmp_path / "setup.json"
    assert "s3cret" in setup.read_text() and stat.S_IMODE(setup.stat().st_mode) == 0o600
    assert not (tmp_path / ".env").exists()
    listed = client.get(f"/api/worlds/{w}/connectors")
    assert "s3cret" not in listed.text and body["id"] in [c["id"] for c in listed.json()]

    again = client.post(f"/api/worlds/{w}/connectors", json=FAL)
    assert again.status_code == 422 and "enables already" in again.json()["detail"]
    assert client.post("/api/worlds/world_nope/connectors", json=FAL).status_code == 404


def test_every_connector_carries_a_label_capabilities_and_what_it_makes(
    client: TestClient,
) -> None:
    # ADR 0025: a skin picks a step's panel from these, never from the connector's name
    w = world(client)
    client.post(f"/api/worlds/{w}/connectors", json=FAL)
    assert install(client, f"{FIXTURES}/echo").status_code == 201
    client.put(f"/api/worlds/{w}/packages/echo", json={"version": "1.0.0"})
    shown = {
        c["name"]: (c["label"], c["capabilities"], [o["media_type"] for o in c["outputs"]])
        for c in client.get(f"/api/worlds/{w}/connectors").json()
    }
    assert shown == {
        "fake_publish": ("Fake Publish", ["publish", "outcomes", "safe_resume"], []),
        "kit": ("Kit", ["templates"], []),
        "sketch": ("Sketch", ["build_session", "templates"], []),
        "fal_video": ("fal_video", [], []),
        "echo": ("Echo", ["check"], ["audio/wav"]),
    }


def test_a_connector_names_the_folder_its_templates_are_in(client: TestClient) -> None:
    # the workflow editor offers a stage's Templates by this, never by the package's name
    w = world(client)
    held = {c["name"]: c["templates"] for c in client.get(f"/api/worlds/{w}/connectors").json()}
    assert (held["kit"], held["sketch"], held["fake_publish"]) == ("kit_templates", "sketches", "")


def test_workflows_see_the_registry(client: TestClient) -> None:
    w = world(client)
    swarm = (
        "name: s\nstages:\n  - swarm: r\n    goal: g\n    done_when: d\n    tools: [fal_video]\n"
    )
    assert client.post(f"/api/worlds/{w}/workflows", json={"yaml": CLIP}).status_code == 422
    client.post(f"/api/worlds/{w}/connectors", json=FAL)
    assert client.post(f"/api/worlds/{w}/workflows", json={"yaml": CLIP}).status_code == 201
    refused = client.post(f"/api/worlds/{w}/workflows", json={"yaml": swarm})
    assert [v["rule"] for v in refused.json()["violations"]] == ["connector_stage_type"]


def test_an_added_connector_leaves_the_world_as_any_package_does(client: TestClient) -> None:
    w = world(client)
    client.post(f"/api/worlds/{w}/connectors", json=FAL)
    assert client.delete(f"/api/worlds/{w}/packages/fal_video").status_code == 204
    assert all(c["name"] != "fal_video" for c in client.get(f"/api/worlds/{w}/connectors").json())


def test_a_v1_data_directory_moves_its_world_added_connectors_to_local_packages(
    tmp_path: Path, transport: FakeTransport
) -> None:
    root = tmp_path / "v1"
    db = migrated_db(root)
    w = world_service(root).create("Video").id
    with closing(connect(db)) as conn:
        conn.execute(
            "INSERT INTO connectors (id, world_id, name, kind, command, url, credentials,"
            " stage_types, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("conn_1", w, "fal_video", "stage", '["uvx", "fal-mcp"]', None, '["FAL_KEY"]')
            + ('["connector"]', "2026-10-01T00:00:00+00:00"),
        )
    ref = ConnectorRef("fal_video", "stage", frozenset({"connector"}))
    saved = Workflows(WorkflowStorage(db), lambda *_: {"fal_video": ref}).save(w, CLIP)
    env = root / ".env"
    env.write_text("FAL_KEY=s3cret\nYOUTUBE_CLIENT_ID=yt\n")
    env.chmod(0o600)

    app = create_app(root, transport=transport, poll_seconds=0.01, retro=False)
    with TestClient(app) as client:
        listed = client.get(f"/api/worlds/{w}/connectors").json()
        (fal,) = [c for c in listed if c["name"] == "fal_video"]
        assert (fal["name"], fal["version"], fal["missing"]) == ("fal_video", "0.0.1", [])
        assert env.read_text() == "YOUTUBE_CLIENT_ID=yt\n"
        with closing(connect(db)) as conn:
            assert conn.execute("SELECT count(*) FROM connectors").fetchone()[0] == 0

        run = client.post(f"/api/workflows/{saved.workflow_id}/runs", json={}).json()
        until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] == "waiting_gate")
        assert transport.calls[0][:2] == ("fal_video", "fal_video")
        assert transport.calls[0][3]["FAL_KEY"] == "s3cret"


def start(client: TestClient) -> dict[str, Any]:
    w = world(client)
    client.post(f"/api/worlds/{w}/connectors", json=FAL)
    workflow = client.post(f"/api/worlds/{w}/workflows", json={"yaml": CLIP}).json()
    return client.post(f"/api/workflows/{workflow['workflow_id']}/runs", json={}).json()


def test_a_connector_stage_records_its_raw_call_keyed_by_the_stage_id(
    running: TestClient, transport: FakeTransport, tmp_path: Path
) -> None:
    transport.outputs["fal_video"] = [{"job_id": "j1", "poll": "fal_status"}]
    transport.outputs["fal_status"] = [
        {"status": "running", "progress": 0.5},
        {"status": "done", "url": "https://cdn/clip.mp4"},
    ]
    run = start(running)
    url = f"/api/runs/{run['id']}"
    until(lambda: running.get(url).json()["status"] == "waiting_gate")
    stage_id = running.get(url).json()["stages"][0]["id"]

    call = running.get(f"/api/stages/{stage_id}/call").json()
    files = f"worlds/{run['world_id']}/runs/{run['id']}/{stage_id}/artifacts"
    assert call["request"] == {
        "seconds": 5,
        "idempotency_key": stage_id,
        "output": "clip.mp4",
        "output_path": str(tmp_path / files / "clip.mp4"),
        "frontmatter": {"world": run["world_id"], "run": run["id"], "stage": stage_id},
        "assets_path": str(tmp_path / f"worlds/{run['world_id']}/assets"),
    }
    assert call["response"] == {"status": "done", "url": "https://cdn/clip.mp4"}
    assert (call["status"], call["polls"], call["tool"]) == ("done", 2, "fal_video")
    assert (call["run_id"], call["world_id"]) == (run["id"], run["world_id"])
    env = transport.calls[0][3]  # its Setup env and its world's assets folder (#696)
    assert env["FAL_KEY"] == "s3cret" and env["SWARMIFY_ASSETS"] == env["KRIFLOW_ASSETS"]
    assert set(env) == {"FAL_KEY", "SWARMIFY_ASSETS", "KRIFLOW_ASSETS"}
    assert running.get(f"/api/stages/{run['stages'][1]['id']}/call").status_code == 404


def test_aborting_a_run_cancels_its_connector_stage_long_job(
    running: TestClient, transport: FakeTransport
) -> None:
    transport.outputs["fal_video"] = [{"job_id": "j1", "poll": "fal_status"}]
    transport.outputs["fal_status"] = [{"status": "running", "progress": 0.5}]  # never ends
    run = start(running)
    url = f"/api/runs/{run['id']}"
    until(lambda: any(c[1] == "fal_status" for c in transport.calls))
    assert running.post(f"{url}/abort").status_code == 200
    until(lambda: running.get(url).json()["status"] == "aborted")
    assert transport.calls[-1][1:3] == ("fal_status", {"job_id": "j1", "cancel": True})
    # an abort ends a running stage as it ends a swarm stage's, with no error of its own
    assert running.get(url).json()["stages"][0]["error"] is None


def test_a_failing_connector_fails_the_run_with_its_error(
    running: TestClient, transport: FakeTransport
) -> None:
    transport.outputs["fal_video"] = [ConnectorError("fal_video: quota exceeded")]
    run = start(running)
    url = f"/api/runs/{run['id']}"
    until(lambda: running.get(url).json()["status"] == "failed")
    stage = running.get(url).json()["stages"][0]
    assert stage["error"] == "ConnectorError: fal_video: quota exceeded"
    call = running.get(f"/api/stages/{stage['id']}/call").json()
    assert (call["status"], call["error"]) == ("failed", "fal_video: quota exceeded")


def test_progress_streams_on_the_world_events(live_url: str, transport: FakeTransport) -> None:
    transport.outputs["fal_video"] = [{"job_id": "j1", "poll": "fal_status"}]
    transport.outputs["fal_status"] = [
        {"status": "running", "progress": 0.5, "message": "frames"},
        {"status": "done"},
    ]
    w = httpx.post(f"{live_url}/api/worlds", json={"name": "Video"}).json()["id"]
    httpx.post(f"{live_url}/api/worlds/{w}/connectors", json=FAL).raise_for_status()
    workflow = httpx.post(f"{live_url}/api/worlds/{w}/workflows", json={"yaml": CLIP}).json()
    seen: list[tuple[str, float | None]] = []
    with httpx.stream("GET", f"{live_url}/api/worlds/{w}/events?since=0", timeout=10) as r:
        httpx.post(f"{live_url}/api/workflows/{workflow['workflow_id']}/runs", json={})
        for kind, _, data in sse_events(r):
            if kind == "connector_call.updated":
                seen.append((data["payload"]["status"], data["payload"]["progress"]))
                if seen[-1][0] == "done":
                    break
    assert seen == [("running", None), ("polling", 0.0), ("polling", 0.5), ("done", 1.0)]


def test_a_package_shows_whether_each_of_its_services_answers(
    client: TestClient, transport: FakeTransport
) -> None:
    w = world(client)
    assert client.get(f"/api/worlds/{w}/packages/echo/health").status_code == 404
    assert install(client, f"{FIXTURES}/echo").status_code == 201
    client.put(f"/api/worlds/{w}/packages/echo", json={"version": "1.0.0"})
    listed = {c["name"]: c for c in client.get(f"/api/worlds/{w}/connectors").json()}
    assert listed["echo"]["services"] == ["echo_service"] and listed["echo"]["version"] == "1.0.0"
    assert listed["fake_publish"]["services"] == [] and listed["fake_publish"]["health"] is None
    down = "http://127.0.0.1:9"  # nothing listens on discard
    setup = {"shared": {"api_key": "k", "endpoint": down}, "world": {}}
    assert client.put(f"/api/worlds/{w}/packages/echo/setup", json=setup).status_code == 200
    transport.outputs["echo_health"] = [{"checks": []}]
    checks = client.get(f"/api/worlds/{w}/packages/echo/health").json()
    assert checks[0]["name"] == down and checks[0]["ok"] is False and checks[0]["message"]
    assert client.get("/api/worlds/nope/packages/echo/health").status_code == 404
    assert client.get(f"/api/worlds/{w}/packages/sketch/health").json() == []


def test_install_a_package_from_this_repo_and_list_it(client: TestClient, tmp_path: Path) -> None:
    # the defaults: python_script is installed too, but no world is given it
    assert [p["name"] for p in client.get("/api/packages").json()] == DEFAULTS
    source = "packages/connectors/tests/fixtures/packages/echo"
    installed = install(client, source)
    assert installed.status_code == 201, installed.text
    assert (tmp_path / "packages/echo/1.0.0/installed.txt").is_file()
    listed = client.get("/api/packages").json()
    assert listed[0] == installed.json() and len(listed) == 5
    assert {k: listed[0][k] for k in ("name", "version", "label", "kind", "state", "source")} == {
        "name": "echo",
        "version": "1.0.0",
        "label": "Echo",
        "kind": "stage",
        "state": "installed",
        "source": source,
    }
    again = install(client, source)
    assert again.status_code == 422
    assert again.json()["detail"] == "echo 1.0.0 is already installed"
    # installed for the whole install: no world holds it, and the built-ins are unchanged
    world_id = world(client)
    names = [c["name"] for c in client.get(f"/api/worlds/{world_id}/connectors").json()]
    assert "echo" not in names and "kit" in names


def test_a_package_serves_the_icon_its_manifest_names_as_an_image_only(
    client: TestClient,
) -> None:
    w = world(client)
    listed = {c["name"]: c for c in client.get(f"/api/worlds/{w}/connectors").json()}
    assert listed["fake_publish"]["icon"] == "icon.png" and listed["sketch"]["icon"] is None
    icons = {p["name"]: p["icon"] for p in client.get("/api/packages").json()}
    assert icons["python_script"] == "icon.svg"
    svg = client.get("/api/packages/python_script/1.0.0/icon")
    assert svg.status_code == 200 and svg.headers["content-type"] == "image/svg+xml"
    core = Path(__file__).parents[3] / "connectors/python_script/icon.svg"
    assert svg.content == core.read_bytes()
    assert svg.headers["x-content-type-options"] == "nosniff"
    csp = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    assert svg.headers["content-security-policy"] == csp
    png = client.get("/api/packages/fake_publish/1.0.0/icon")
    assert png.headers["content-type"] == "image/png" and png.content.startswith(b"\x89PNG")
    assert install(client, "packages/connectors/tests/fixtures/packages/echo").is_success
    assert client.get("/api/packages/echo/1.0.0/icon").status_code == 404  # it names none
    assert client.get("/api/packages/fake_publish/9.9.9/icon").status_code == 404
    assert client.get("/api/packages/nope/1.0.0/icon").status_code == 404


def test_an_invalid_manifest_is_refused_naming_the_field(
    client: TestClient, tmp_path: Path
) -> None:
    source = tmp_path / "bad"
    source.mkdir()
    fixture = Path(__file__).parents[3] / "packages/connectors/tests/fixtures/manifests"
    (source / "swarmify-connector.toml").write_text((fixture / "bad_kind.toml").read_text())
    refused = install(client, str(source))
    assert refused.status_code == 422
    assert refused.json()["detail"].startswith("invalid Manifest: kind: 'robot'")
    newer = tmp_path / "newer"
    shutil.copytree(fixture.parent / "packages/echo", newer)
    toml = newer / "swarmify-connector.toml"
    toml.write_text(f"contract = 6\n{toml.read_text()}")
    refused = install(client, str(newer))
    assert (refused.status_code, refused.json()["detail"]) == (
        422,
        "echo 1.0.0 needs package contract 6, and this Kriflow runs contracts 1 to 5."
        " Update Kriflow first, or install an older echo.",
    )
    assert [p["name"] for p in client.get("/api/packages").json()] == DEFAULTS


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    who = ["-c", "user.name=t", "-c", "user.email=t@example.org"]
    return subprocess.run(
        ["git", *who, *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_install_from_git_at_a_tag_once_its_permissions_are_approved(
    client: TestClient, tmp_path: Path
) -> None:
    work = tmp_path / "echo"
    fixtures = Path(__file__).parents[3] / "packages/connectors/tests/fixtures"
    shutil.copytree(fixtures / "packages/echo", work)
    git(work, "init", "-q")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "echo")
    git(work, "tag", "v1.0.0")
    git(tmp_path, "clone", "-q", "--bare", str(work), str(tmp_path / "echo.git"))
    source = {"source": str(tmp_path / "echo.git"), "ref": "v1.0.0"}

    review = client.post("/api/packages/review", json=source)
    assert review.status_code == 200, review.text
    shown = review.json()
    assert shown["commit"] == git(work, "rev-parse", "HEAD") and shown["upgrade"] is None
    some = {"network: api.example.org", "credentials: ECHO_KEY", "sign_in: auth.example.org"}
    assert some <= set(shown["permissions"])
    assert not (tmp_path / "packages/echo").exists()  # reviewing ran nothing of it

    approve = {**source, "commit": shown["commit"]}
    refused = client.post("/api/packages", json={**approve, "approved": shown["permissions"][1:]})
    assert refused.status_code == 422
    assert refused.json()["detail"] == "approve these permissions first: network: api.example.org"
    assert not (tmp_path / "packages/echo").exists()
    installed = client.post("/api/packages", json={**approve, "approved": shown["permissions"]})
    assert installed.status_code == 201, installed.text
    assert {k: installed.json()[k] for k in ("name", "version", "ref", "commit")} == {
        "name": "echo",
        "version": "1.0.0",
        "ref": "v1.0.0",
        "commit": shown["commit"],
    }
    assert (tmp_path / "packages/echo/1.0.0/installed.txt").is_file()

    http = client.post("/api/packages/review", json={"source": "http://example.org/x.git"})
    assert http.status_code == 422 and http.json()["detail"].startswith("http:// is refused")


def test_the_index_lists_packages_that_install_through_the_review(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "mono"
    fixtures = Path(__file__).parents[3] / "packages/connectors/tests/fixtures"
    shutil.copytree(fixtures / "packages/echo", work / "connectors/echo")
    git(work, "init", "-q")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "echo")
    git(work, "tag", "v1.0.0")
    git(tmp_path, "clone", "-q", "--bare", str(work), str(tmp_path / "mono.git"))
    index = tmp_path / "index.toml"
    index.write_text(
        f"""[[packages]]
name = "echo"
description = "Says it back."
git = "{tmp_path / "mono.git"}"
subfolder = "connectors/echo"
ref = "v1.0.0"
permissions = ["network: api.example.org"]
"""
    )
    monkeypatch.setenv("KRIFLOW_CONNECTOR_INDEX", str(index))
    listed = client.get("/api/packages/index")
    assert listed.status_code == 200, listed.text
    assert listed.json()["url"] == str(index)
    [entry] = listed.json()["packages"]
    assert entry["subfolder"] == "connectors/echo" and entry["description"] == "Says it back."

    source = {k: entry[k] for k in ("subfolder", "ref")} | {"source": entry["git"]}
    review = client.post("/api/packages/review", json=source).json()
    assert len(review["permissions"]) > len(entry["permissions"])  # the clone's, not the index's
    approve = {**source, "commit": review["commit"], "approved": review["permissions"]}
    installed = client.post("/api/packages", json=approve)
    assert installed.status_code == 201, installed.text
    assert installed.json()["subfolder"] == "connectors/echo"

    newer = tmp_path / "newer.toml"
    newer.write_text(
        index.read_text().replace('ref = "v1.0.0"', 'ref = "echo-v2.0.0"\ncontract = 6')
    )
    monkeypatch.setenv("KRIFLOW_CONNECTOR_INDEX", str(newer))
    listed = client.get("/api/packages/index").json()
    assert (listed["oldest_contract"], listed["newest_contract"]) == (1, 5)
    assert {k: listed["packages"][0][k] for k in ("contract", "runnable", "problem")} == {
        "contract": 6,
        "runnable": False,
        "problem": "echo 2.0.0 needs package contract 6, and this Kriflow runs contracts 1 to 5."
        " Update Kriflow first, or install an older echo.",
    }
    assert entry["contract"] == 1 and entry["runnable"] and entry["problem"] is None

    monkeypatch.setenv("KRIFLOW_CONNECTOR_INDEX", "http://example.org/index.toml")
    down = client.get("/api/packages/index")
    assert down.status_code == 502
    assert down.json()["detail"] == (
        "Could not read the index at http://example.org/index.toml:"
        " http:// is refused: the index is fetched over https:// only"
    )


ECHO = """name: Say it
stages:
  - swarm: write
    goal: a line
    done_when: written
    output_type: line
    produces: [line.md]
  - connector: say
    calls: echo
    input: line.md
    output: said.wav
"""


def test_worlds_enable_a_package_at_a_pinned_version(client: TestClient) -> None:
    source = "packages/connectors/tests/fixtures/packages/echo"
    assert install(client, source).status_code == 201
    one, two = world(client), world(client)
    refused = client.post(f"/api/worlds/{one}/workflows", json={"yaml": ECHO})
    assert refused.status_code == 422
    assert refused.json()["violations"][0]["message"] == "no connector named 'echo'"

    for w in (one, two):
        put = client.put(f"/api/worlds/{w}/packages/echo", json={"version": "1.0.0"})
        assert put.status_code == 200 and put.json() == {"name": "echo", "version": "1.0.0"}
    assert client.get(f"/api/worlds/{one}/packages").json() == [
        {"name": "echo", "version": "1.0.0"},
        {"name": "fake_publish", "version": "1.0.0"},  # the default packages
        {"name": "kit", "version": "1.0.0"},
        {"name": "sketch", "version": "1.0.0"},
    ]
    echo = next(
        c for c in client.get(f"/api/worlds/{one}/connectors").json() if c["name"] == "echo"
    )
    assert (echo["name"], echo["version"]) == ("echo", "1.0.0")
    assert "folder" not in echo
    assert echo["label"] == "Echo"  # from its Manifest
    assert client.post(f"/api/worlds/{one}/workflows", json={"yaml": ECHO}).status_code == 201

    assert client.delete(f"/api/worlds/{one}/packages/echo").status_code == 204
    assert client.get(f"/api/worlds/{one}/packages").json() == [
        {"name": "fake_publish", "version": "1.0.0"},
        {"name": "kit", "version": "1.0.0"},
        {"name": "sketch", "version": "1.0.0"},
    ]
    assert client.get(f"/api/worlds/{two}/packages").json() == [
        {"name": "echo", "version": "1.0.0"},
        {"name": "fake_publish", "version": "1.0.0"},
        {"name": "kit", "version": "1.0.0"},
        {"name": "sketch", "version": "1.0.0"},
    ]
    assert client.post(f"/api/worlds/{one}/workflows", json={"yaml": ECHO}).status_code == 422
    assert client.post(f"/api/worlds/{two}/workflows", json={"yaml": ECHO}).status_code == 201
    names = [c["name"] for c in client.get(f"/api/worlds/{one}/connectors").json()]
    assert "echo" not in names and "kit" in names and "fake_publish" in names

    assert client.delete(f"/api/worlds/{one}/packages/echo").status_code == 404
    missing = client.put(f"/api/worlds/{one}/packages/echo", json={"version": "9.0.0"})
    assert missing.status_code == 422 and missing.json()["detail"] == "echo 9.0.0 is not installed"
    nope = client.put("/api/worlds/world_nope/packages/echo", json={"version": "1.0.0"})
    assert nope.status_code == 404


def test_a_packages_setup_form_tests_before_saving_and_never_returns_a_credential(
    client: TestClient, transport: FakeTransport, tmp_path: Path
) -> None:
    source = "packages/connectors/tests/fixtures/packages/probe"
    assert install(client, source).status_code == 201
    one, two = world(client), world(client)
    for w in (one, two):
        client.put(f"/api/worlds/{w}/packages/probe", json={"version": "1.0.0"})
    form = client.get(f"/api/worlds/{one}/packages/probe/setup").json()
    assert [f["type"] for f in form["fields"]] == [
        "string", "text", "number", "integer", "boolean", "choice", "url", "path"
    ]  # fmt: skip
    key = form["fields"][0]
    assert (key["key"], key["secret"], key["required"], key["env"]) == (
        "api_key", True, True, "PROBE_KEY"
    )  # fmt: skip
    assert form["missing"] == ["api_key"] and form["test"] == "check_setup"
    probe = next(
        c for c in client.get(f"/api/worlds/{one}/connectors").json() if c["name"] == "probe"
    )
    assert probe["missing"] == ["api_key"] and probe["credentials"] == ["PROBE_KEY"]

    transport.outputs["check_setup"] = [
        {"ok": False, "message": "That key was refused."},
        {"ok": True, "message": "Signed in as probe."},
    ]
    url = f"/api/worlds/{one}/packages/probe/setup"
    body = {"shared": {"api_key": "s3cret", "ratio": "0.5"}, "world": {"voice": "high"}}
    refused = client.put(url, json=body)
    assert refused.status_code == 422
    assert refused.json()["detail"] == "Not saved. The test said: That key was refused."
    assert not (tmp_path / "setup.json").exists()

    saved = client.put(url, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["check"] == {"ok": True, "message": "Signed in as probe."}
    assert "s3cret" not in saved.text
    assert stat.S_IMODE((tmp_path / "setup.json").stat().st_mode) == 0o600
    for w, voice in ((one, "high"), (two, None)):
        got = client.get(f"/api/worlds/{w}/packages/probe/setup")
        assert "s3cret" not in got.text
        by_key = {f["key"]: f for f in got.json()["fields"]}
        assert (by_key["api_key"]["shared"], by_key["api_key"]["shared_set"]) == (None, True)
        assert by_key["ratio"]["shared"] == 0.5 and by_key["voice"]["world"] == voice
        assert got.json()["missing"] == []
    assert "s3cret" not in client.get(f"/api/worlds/{one}/connectors").text

    bad = client.put(url, json={"shared": {"ratio": "lots"}})
    assert bad.status_code == 422 and bad.json()["detail"] == "Ratio: is a number"
    gone = client.get(f"/api/worlds/{one}/packages/echo/setup")
    assert gone.status_code == 404


@pytest.mark.parametrize(
    ("stored", "answered"),
    [
        (
            "https://github.com/wagleanuj/swarmify/tree/main/connectors/youtube#setup",
            "https://github.com/Kriflow/packages/tree/main/youtube#setup",
        ),
        (
            "https://github.com/Kriflow/swarmify/blob/main/connectors/speech/README.md",
            "https://github.com/Kriflow/packages/tree/main/speech/README.md",
        ),
        ("https://example.org/probe#setup", "https://example.org/probe#setup"),
    ],
)
def test_a_setup_form_answers_an_old_core_help_link_as_the_package_s_new_home(
    client: TestClient, tmp_path: Path, stored: str, answered: str
) -> None:
    """A version installed before the move keeps the help_url pointing into the core's old
    `connectors/` folder, gone since: the form answers the package's README in Kriflow/packages."""
    source = tmp_path / "probe"
    shutil.copytree(Path(__file__).parents[3] / FIXTURES / "probe", source)
    toml = source / "swarmify-connector.toml"
    toml.write_text(toml.read_text().replace("[setup]\n", f'[setup]\nhelp_url = "{stored}"\n'))
    assert install(client, str(source)).status_code == 201
    w = world(client)
    assert client.put(f"/api/worlds/{w}/packages/probe", json={"version": "1.0.0"}).is_success
    form = client.get(f"/api/worlds/{w}/packages/probe/setup").json()
    assert form["help_url"] == answered
