"""Skill Packs over HTTP and the `kriflow-skill-packs` console script, against a made-up pack in
a temp git repo: install, list, pin, unpin; a run whose agents load the pinned pack records it,
and its Retro's proposal against a pack skill is an upstream suggestion that writes no World
file."""

import json
import threading
from pathlib import Path

import httpx
import pytest
import uvicorn
from api_fakes import until
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_learning_http import PASS, PLAN, WORK, at_gate, get, run_to_review, setup

from fake_graph import fake_extract
from kriflow_api import skill_packs
from kriflow_api.main import create_app
from kriflow_connectors import FakeTransport
from kriflow_learning import SkillPacks
from kriflow_learning.fake import HOOKS, pack_repo
from kriflow_memory import FakeGraphIndex
from kriflow_swarm import SdkRuntime
from kriflow_swarm.fake import Answer, Script

PASSWORD = "aviato"
UPSTREAM = {
    "skill": {
        "action": "changed",
        "name": "hooks",
        "content": HOOKS.replace("Read", "Hook in one second. Read"),
        "summary": "Hook in one second",
        "evidence": ["review: approved late"],
    },
    "workflow": None,
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return pack_repo(tmp_path / "src" / "craft")


def test_install_list_pin_and_unpin(client: TestClient, tmp_path: Path, repo: Path) -> None:
    with client:
        world = client.post("/api/worlds", json={"name": "Video"}).json()
        assert world["skill_packs"] == {}  # a new World has no pin
        assert client.get("/api/skill-packs").json() == {
            "installed": [],
            "worlds": [{"world_id": world["id"], "name": "Video", "pins": {}, "set_aside": []}],
        }
        made = client.post("/api/skill-packs", json={"source": str(repo), "tag": "v1"})
        assert made.status_code == 201, made.json()
        assert made.json() == {"name": "craft", "version": "v1", "skills": ["hooks", "pacing"]}
        assert (tmp_path / "skill-packs/craft/v1/CONVENTIONS.md").is_file()
        again = client.post("/api/skill-packs", json={"source": str(repo), "tag": "v1"})
        assert again.status_code == 409 and "already installed" in again.json()["detail"]
        missing = client.post("/api/skill-packs", json={"source": str(repo), "tag": "v9"})
        assert missing.status_code == 422 and "no tag v9" in missing.json()["detail"]
        assert client.post("/api/skill-packs", json={"source": str(repo), "tag": "v2"}).json()[
            "skills"
        ] == ["cuts", "hooks"]

        own = HOOKS.replace("Open on the hook", "The World's old copy")
        assert client.post(
            f"/api/worlds/{world['id']}/skills", json={"name": "hooks", "content": own}
        ).status_code == 201  # fmt: skip
        pin = f"/api/skill-packs/craft/pins/{world['id']}"
        refused = client.put(pin, json={"version": "v3"})
        assert refused.status_code == 422 and "not installed" in refused.json()["detail"]
        nowhere = client.put("/api/skill-packs/craft/pins/world_nope", json={"version": "v1"})
        assert nowhere.status_code == 404
        pinned = client.put(pin, json={"version": "v1"})
        assert pinned.status_code == 200, pinned.json()
        assert pinned.json() == {
            "world_id": world["id"],
            "name": "Video",
            "pins": {"craft": "v1"},
            "set_aside": ["hooks"],
        }
        listing = client.get("/api/skill-packs").json()
        assert [(p["name"], p["version"]) for p in listing["installed"]] == [
            ("craft", "v1"),
            ("craft", "v2"),
        ]
        assert listing["worlds"] == [pinned.json()]
        assert client.get(f"/api/worlds/{world['id']}").json()["skill_packs"] == {"craft": "v1"}
        skills = client.get(f"/api/worlds/{world['id']}/skills?archived=true").json()
        assert [(s["name"], s["source"], s["pack"], s["set_aside_by"]) for s in skills] == [
            ("hooks", "pack", "craft@v1", None),
            ("hooks", "world", None, "craft@v1"),
            ("pacing", "pack", "craft@v1", None),
        ]
        write = client.post(
            f"/api/worlds/{world['id']}/skills", json={"name": "hooks", "content": own}
        )
        assert write.status_code == 422 and "Skill Pack craft@v1" in write.json()["detail"]
        # the World's settings form cannot move a pin past the check
        patched = client.patch(f"/api/worlds/{world['id']}", json={"skill_packs": {"craft": "v9"}})
        assert client.get(f"/api/worlds/{world['id']}").json()["skill_packs"] == {"craft": "v1"}, (
            patched.json()
        )

        assert client.put(pin, json={"version": "v2"}).json()["pins"] == {"craft": "v2"}
        unpinned = client.delete(pin)
        assert unpinned.status_code == 200
        assert unpinned.json()["pins"] == {} and unpinned.json()["set_aside"] == []
        assert client.delete(pin).status_code == 404
        skills = client.get(f"/api/worlds/{world['id']}/skills").json()
        assert [(s["name"], s["source"]) for s in skills] == [("hooks", "world")]  # restored


@pytest.fixture
def with_retro(tmp_path: Path, transport: FakeTransport, script: Script) -> TestClient:
    """The app with its Retro stage, which the shared `client` leaves out."""
    app = create_app(
        tmp_path,
        transport=transport,
        poll_seconds=0.01,
        runtime=SdkRuntime(transport=script.transport),
        graph_index=FakeGraphIndex(),
        extract=fake_extract,
    )
    return TestClient(app)


def test_a_run_records_its_pack_and_a_retro_proposal_against_it_goes_upstream(
    with_retro: TestClient, script: Script, tmp_path: Path, repo: Path
) -> None:
    client = with_retro
    with client:
        script.scripts = [PLAN, WORK, PASS, [Answer(UPSTREAM)]]
        world, workflow = setup(client)
        client.post("/api/skill-packs", json={"source": str(repo), "tag": "v1"})
        client.put(f"/api/skill-packs/craft/pins/{world}", json={"version": "v1"})
        run = run_to_review(client, workflow)
        waiting = at_gate(client, run["id"], "retro")
        assert waiting["skill_packs"] == {"craft": "v1"}  # beside its package versions
        agents = client.get(f"/api/runs/{run['id']}/agents").json()
        worker = next(a for a in agents if a["name"] == "worker-1")
        assert worker["skills"] == [f"{world}:hooks", f"{world}:pacing"]

        proposal = client.get(f"/api/runs/{run['id']}/proposal").json()
        assert proposal["pack"] == "craft@v1" and proposal["skill"]["name"] == "hooks"
        assert proposal["skill"]["evidence"] == ["review: approved late"]
        library = client.get(f"/api/worlds/{world}/library").json()
        (card,) = [i for i in library if i["type"] == "skill_proposal"]
        assert card["title"].startswith("upstream suggestion for Skill Pack craft@v1")
        decided = client.post(f"/api/proposals/{proposal['id']}/decide", json={"approve": True})
        assert decided.status_code == 200 and decided.json()["status"] == "approved"
        until(lambda: get(client, run["id"])["status"] == "done")
        link = tmp_path / "worlds" / world / "skills" / "hooks"
        assert link.is_symlink() and (link / "SKILL.md").read_text() == HOOKS
        assert client.get(f"/api/worlds/{world}/skills/hooks/versions").json() == []
        (kept,) = client.get(f"/api/worlds/{world}/proposals").json()
        assert kept["pack"] == "craft@v1" and kept["skill"]["evidence"]  # stored with evidence


def test_the_console_script_installs_pins_lists_and_unpins_with_a_token(
    tmp_path: Path,
    transport: FakeTransport,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("KRIFLOW_PASSWORD", PASSWORD)
    guarded: FastAPI = create_app(tmp_path / "data", retro=False, transport=transport)
    server = uvicorn.Server(uvicorn.Config(guarded, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started)
        url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        monkeypatch.setenv("KRIFLOW_API_URL", url)
        with pytest.raises(SystemExit, match="401"):
            skill_packs.main(["list"])
        session = httpx.post(f"{url}/api/session", json={"password": PASSWORD})
        world = httpx.post(f"{url}/api/worlds", json={"name": "W"}, cookies=session.cookies).json()
        made = httpx.post(f"{url}/api/tokens", json={"name": "ops"}, cookies=session.cookies)
        one = httpx.post(
            f"{url}/api/tokens",
            json={"name": "w", "world_id": world["id"]},
            cookies=session.cookies,
        )
        monkeypatch.setenv("KRIFLOW_API_TOKEN", one.json()["token"])
        with pytest.raises(SystemExit, match="401"):  # a token of one world installs nothing
            skill_packs.main(["list"])
        monkeypatch.setenv("KRIFLOW_API_TOKEN", made.json()["token"])
        bearer = {"Authorization": f"Bearer {made.json()['token']}"}
        assert httpx.get(f"{url}/api/worlds", headers=bearer).status_code == 401  # only here

        def said(*args: str) -> dict:
            skill_packs.main(list(args))
            return json.loads(capsys.readouterr().out)

        assert said("install", str(repo), "v1", "--name", "shorts") == {
            "name": "shorts",
            "version": "v1",
            "skills": ["hooks", "pacing"],
        }
        with pytest.raises(SystemExit, match="already installed"):
            skill_packs.main(["install", str(repo), "v1", "--name", "shorts"])
        assert said("pin", world["id"], "shorts", "v1")["pins"] == {"shorts": "v1"}
        listing = said("list")
        assert listing["installed"][0]["name"] == "shorts"
        assert listing["worlds"][0]["pins"] == {"shorts": "v1"}
        assert said("unpin", world["id"], "shorts")["pins"] == {}
    finally:
        server.should_exit = True
        thread.join(10)


def test_a_private_repos_token_travels_in_the_body_and_reaches_only_git(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}

    def install(self: object, source: str, tag: str, name: str | None, token: str | None) -> None:
        seen.update(source=source, tag=tag, name=name, token=token)
        raise skill_packs.PackError("git clone failed: no network in tests")

    monkeypatch.setattr(SkillPacks, "install", install)
    with client:
        body = {"source": "https://example.org/acme/craft.git", "tag": "v1", "token": "s3cret"}
        refused = client.post("/api/skill-packs", json=body)
        assert refused.status_code == 422 and "s3cret" not in refused.text
        assert seen == {"source": body["source"], "tag": "v1", "name": None, "token": "s3cret"}
