"""The Library, pins, forks and promotes over HTTP: real DBOS on SQLite, a scripted agent CLI
behind the Agent SDK and the fake ConnectorTransport."""

import io
import json
import shutil
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from api_fakes import install, until
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kriflow_connectors import FakeTransport
from kriflow_connectors.build_session import fingerprint
from kriflow_swarm import tool_id
from kriflow_swarm.fake import LAST, Answer, Call, Say, Script

RENDER = {
    "name": "render_video",
    "kind": "stage",
    "server": "uvx render-mcp",
    "stage_types": ["connector"],
}
SHORT = """name: Short
stages:
  - swarm: research
    goal: Find 5 ideas trending this week.
    done_when: 5 ideas ranked
    output_type: list[idea]
    produces: [ideas.md]
  - gate: pick
    ask: Pick one.
    kind: pick
  - connector: render
    calls: render_video
    input: ideas.md
"""
PLAN = [Answer({"tasks": [{"title": "Find 5 ideas trending this week."}]})]
WORK = [
    Call(tool_id("query_graph"), {"question": "What did we reject before?"}),
    Call(tool_id("claim_task")),
    Call(tool_id("write_note"), {"title": "Findings", "body": "Hooks in the first second win."}),
    Call(tool_id("write_artifact"), {"name": "ideas.md", "content": "1. Hooks\n2. Chase"}),
    Call(tool_id("finish_task"), {"task_id": LAST, "note": "Found two."}),
    Say("Two ideas."),
]
IDEAS = [
    {"title": "Hook first", "body": "Open on the hook.", "rank": 1, "sources": []},
    {"title": "The chase", "body": "A chase in 30 seconds.", "rank": 2, "sources": []},
]
PASS = [Answer({"passed": True, "reasons": ["Two ideas, ranked."], "items": IDEAS})]


@pytest.fixture
def running(app: FastAPI, script: Script) -> Iterator[TestClient]:
    script.scripts, script.cycle = [PLAN, WORK, PASS], True
    with TestClient(app) as client:
        yield client


def setup(client: TestClient) -> tuple[str, str]:
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    assert client.post(f"/api/worlds/{world}/connectors", json=RENDER).status_code == 201
    created = client.post(f"/api/worlds/{world}/workflows", json={"yaml": SHORT})
    assert created.status_code == 201, created.json()
    return world, created.json()["workflow_id"]


def get(client: TestClient, run_id: str) -> dict:
    return client.get(f"/api/runs/{run_id}").json()


def run_to_done(client: TestClient, workflow: str) -> dict:
    run = client.post(f"/api/workflows/{workflow}/runs", json={}).json()
    until(lambda: get(client, run["id"])["status"] == "waiting_gate")
    assert client.post(f"/api/runs/{run['id']}/decision", json={"choice": "1"}).status_code == 200
    until(lambda: get(client, run["id"])["status"] == "done")
    return get(client, run["id"])


def test_the_library_lists_every_artifact_with_its_run_and_stage_and_pins_stick(
    running: TestClient, script: Script, tmp_path: Path
) -> None:
    world, workflow = setup(running)
    run = run_to_done(running, workflow)
    research, pick = run["stages"][0], run["stages"][1]

    items = running.get(f"/api/worlds/{world}/library").json()
    by_name = {i["name"]: i for i in items}
    assert {n: (i["type"], i["stage_name"], i["stage_index"]) for n, i in by_name.items()} == {
        "idea-hook-first.md": ("idea", "research", 0),
        "idea-the-chase.md": ("idea", "research", 0),
        "ideas.md": ("file", "research", 0),
        "verdict-1.md": ("verdict", "research", 0),
        "decision.md": ("decision", "pick", 1),
    }
    idea = by_name["idea-hook-first.md"]
    assert (idea["run_id"], idea["run_name"], idea["workflow_id"]) == (run["id"], "Short", workflow)
    assert idea["workflow_version"] == 1 and idea["fields"]["rank"] == 1 and idea["created"]
    assert idea["path"] == f"runs/{run['id']}/{research['id']}/artifacts/idea-hook-first.md"
    assert by_name["decision.md"]["path"] == f"runs/{run['id']}/{pick['id']}/decision.md"
    assert pick["name"] == "pick"
    assert not any(i["pinned"] for i in items)
    assert running.get("/api/worlds/world_nope/library").status_code == 404

    pinned = running.post(f"/api/worlds/{world}/pins", json={"path": idea["path"]})
    assert pinned.status_code == 200 and pinned.json()["pinned"] is True
    assert pinned.json()["stage_name"] == "research"
    assert "pinned: true" in (tmp_path / "worlds" / world / idea["path"]).read_text()
    listed = running.get(f"/api/worlds/{world}/library").json()
    assert [i["name"] for i in listed if i["pinned"]] == ["idea-hook-first.md"]
    missing = {"path": f"runs/{run['id']}/{research['id']}/artifacts/nope.md"}
    assert running.post(f"/api/worlds/{world}/pins", json=missing).status_code == 404

    # The pin reaches the planner and the worker of the next swarm stage.
    sessions = len(script.sessions)
    run_to_done(running, workflow)
    planner, worker = script.prompts[sessions], script.sessions[sessions + 1]
    expected = str(tmp_path / "worlds" / world / idea["path"])
    assert "Pinned references, required reading" in planner and expected in planner
    assert expected in str(worker.system_prompt)

    off = {"path": idea["path"], "pinned": False}
    unpinned = running.post(f"/api/worlds/{world}/pins", json=off)
    assert unpinned.json()["pinned"] is False
    assert not any(i["pinned"] for i in running.get(f"/api/worlds/{world}/library").json())


def test_a_fork_keeps_the_copied_stages_and_runs_on_without_repeating_them(
    running: TestClient, script: Script, transport: FakeTransport
) -> None:
    world, workflow = setup(running)
    source = run_to_done(running, workflow)
    sessions, renders = len(script.sessions), len(transport.calls)

    refused = running.post(f"/api/runs/{source['id']}/fork", json={"stage": 7})
    assert refused.status_code == 422
    assert running.post("/api/runs/run_nope/fork", json={"stage": 0}).status_code == 404

    forked = running.post(f"/api/runs/{source['id']}/fork", json={"stage": 1})
    assert forked.status_code == 201, forked.json()
    fork = forked.json()
    assert fork["forked_from"] == {
        "id": source["id"],
        "world_id": world,
        "name": "Short",
        "workflow_version": 1,
    }
    assert fork["fork_stage_index"] == 1 and fork["promoted_from"] is None
    assert [s["status"] for s in fork["stages"]] == ["done", "pending", "pending"]
    assert get(running, source["id"])["forks"] == [
        {"id": fork["id"], "world_id": world, "name": "Short", "workflow_version": 1}
    ]
    copied = running.get(f"/api/runs/{fork['id']}/stages/{fork['stages'][0]['id']}/artifacts")
    assert sorted(a["name"] for a in copied.json()) == [
        "idea-hook-first.md",
        "idea-the-chase.md",
        "ideas.md",
        "verdict-1.md",
    ]
    library = running.get(f"/api/worlds/{world}/library").json()
    assert {i["run_id"] for i in library} == {source["id"], fork["id"]}

    until(lambda: get(running, fork["id"])["status"] == "waiting_gate")
    assert len(script.sessions) == sessions, "the copied swarm stage did not run again"
    assert running.post(f"/api/runs/{fork['id']}/decision", json={"choice": "2"}).status_code == 200
    until(lambda: get(running, fork["id"])["status"] == "done")
    assert len(transport.calls) == renders + 1 and len(script.sessions) == sessions
    runs = running.get(f"/api/worlds/{world}/runs").json()
    assert [(r["id"], (r["forked_from"] or {}).get("id")) for r in runs] == [
        (fork["id"], source["id"]),
        (source["id"], None),
    ]


def test_a_promote_starts_at_the_chosen_stage_with_the_artifact_as_input(
    running: TestClient, script: Script, transport: FakeTransport, tmp_path: Path
) -> None:
    world, workflow = setup(running)
    source = run_to_done(running, workflow)
    sessions, renders = len(script.sessions), len(transport.calls)
    ideas = next(
        i for i in running.get(f"/api/worlds/{world}/library").json() if i["name"] == "ideas.md"
    )

    for body, status in (
        ({"artifact": ideas["path"], "stage": 0}, 422),
        ({"artifact": ideas["path"], "stage": 3}, 422),
        ({"artifact": "../../../etc/hosts", "stage": 2}, 404),
        ({"artifact": ideas["path"] + ".nope", "stage": 2}, 404),
    ):
        assert running.post(f"/api/workflows/{workflow}/promote", json=body).status_code == status
    nope = running.post("/api/workflows/wf_nope/promote", json={"artifact": "x", "stage": 1})
    assert nope.status_code == 404

    promoted = running.post(
        f"/api/workflows/{workflow}/promote", json={"artifact": ideas["path"], "stage": 2}
    )
    assert promoted.status_code == 201, promoted.json()
    run = promoted.json()
    assert run["promoted_from"] == ideas["path"] and run["forked_from"] is None
    assert [s["status"] for s in run["stages"]] == ["skipped", "skipped", "pending"]
    placed = running.get(f"/api/runs/{run['id']}/stages/{run['stages'][1]['id']}/artifacts").json()
    assert [(a["name"], a["fields"]["run"]) for a in placed] == [("ideas.md", source["id"])]

    until(lambda: get(running, run["id"])["status"] == "done")
    ended = get(running, run["id"])
    assert [s["status"] for s in ended["stages"]] == ["skipped", "skipped", "done"]
    assert len(script.sessions) == sessions, "no swarm stage ran"
    assert len(transport.calls) == renders + 1
    assert transport.calls[-1][2]["input"] == "ideas.md"
    folder = tmp_path / "worlds" / world / "runs" / run["id"] / run["stages"][1]["id"]
    assert (folder / "artifacts" / "ideas.md").read_text().endswith("2. Chase")


def test_a_promoted_typed_artifact_lands_under_the_name_the_stage_takes(
    running: TestClient, transport: FakeTransport, tmp_path: Path
) -> None:
    world, _ = setup(running)
    scripted = SHORT.replace("ideas.md", "script.md")
    created = running.post(f"/api/worlds/{world}/workflows", json={"yaml": scripted})
    assert created.status_code == 201, created.json()
    rel = "runs/run_old/stage_x/artifacts/script-the-chase.md"
    (tmp_path / "worlds" / world / rel).parent.mkdir(parents=True)
    (tmp_path / "worlds" / world / rel).write_text('---\ntype: "script"\n---\n\nThe chase.')

    promoted = running.post(
        f"/api/workflows/{created.json()['workflow_id']}/promote",
        json={"artifact": rel, "stage": 2},
    )
    assert promoted.status_code == 201, promoted.json()
    run = promoted.json()
    until(lambda: get(running, run["id"])["status"] in ("done", "failed"))
    assert get(running, run["id"])["status"] == "done", get(running, run["id"])
    assert Path(transport.calls[-1][2]["input_path"]).read_text().endswith("The chase.")


def test_assets_are_uploaded_listed_and_served_by_the_operator(running: TestClient) -> None:
    world = running.post("/api/worlds", json={"name": "Video"}).json()["id"]
    url = f"/api/worlds/{world}/assets"
    assert running.get(url).json() == []
    put = running.put(f"{url}/bed-calm.mp3", content=b"ID3")
    bed = {"path": "assets/bed-calm.mp3", "name": "bed-calm.mp3", "bytes": 3}
    assert put.status_code == 201 and put.json() == bed
    assert running.get(url).json() == [bed]
    assert running.get(f"/api/worlds/{world}/files/assets/bed-calm.mp3").content == b"ID3"
    assert running.get(f"/api/worlds/{world}/library").json() == []  # not an artifact
    refused = running.put(f"{url}/.env", content=b"KEY=x")
    assert refused.status_code == 422 and "plain file name" in refused.json()["detail"]
    escape = running.put(f"{url}/..%2F..%2Fswarmify.db", content=b"x")
    assert 400 <= escape.status_code < 500 and running.get(url).json() == [bed]  # no route or 422
    assert running.get("/api/worlds/world_nope/assets").status_code == 404
    assert running.put("/api/worlds/world_nope/assets/x.mp3", content=b"x").status_code == 404


def test_a_package_s_owned_folder_is_a_group_of_assets_with_nothing_voice_specific(
    client: TestClient,
) -> None:
    """Issue 220: a package's Owned Folder (the echo fixture's `echoes/`) is a folder of each
    world that enables it, uploaded to (only what it accepts), renamed and deleted like any
    asset; disabled, it is gone."""
    assert install(client, "packages/connectors/tests/fixtures/packages/echo").status_code == 201
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    enabled = client.put(f"/api/worlds/{world}/packages/echo", json={"version": "1.0.0"})
    assert enabled.status_code == 200, enabled.text
    url = f"/api/worlds/{world}/assets"
    folders = client.get(f"/api/worlds/{world}/owned_folders").json()
    echoes = next(f for f in folders if f["folder"] == "echoes")
    assert echoes["path"] == "assets/echoes/" and echoes["package"] == "Echo"
    assert (echoes["folder"], echoes["label"]) == ("echoes", "Echoes")
    assert echoes["accept"] == ["audio/wav"]
    assert echoes["confirm"] == "I may share these lines"
    me = client.put(f"{url}/me.wav?folder=echoes", content=b"RIFF")
    assert me.status_code == 201 and me.json()["path"] == "assets/echoes/me.wav"
    mp3 = client.put(f"{url}/me.mp3?folder=echoes", content=b"ID3")
    assert mp3.status_code == 422 and mp3.json()["detail"] == "Echoes takes audio/wav only"
    assert client.put(f"{url}/x.wav?folder=runs", content=b"x").status_code == 422
    client.put(f"{url}/bed.mp3", content=b"ID3")
    client.put(f"{url}/logo.png", content=b"PNG")
    renamed = client.patch(f"{url}/assets/bed.mp3", json={"name": "bed-calm.mp3"})
    assert renamed.json() == {"path": "assets/bed-calm.mp3", "name": "bed-calm.mp3", "bytes": 3}
    taken = client.patch(f"{url}/assets/logo.png", json={"name": "bed-calm.mp3"})
    assert taken.status_code == 422 and "already there" in taken.json()["detail"]
    assert client.patch(f"{url}/assets/logo.png", json={"name": "../x"}).status_code == 422
    moved = client.patch(f"{url}/assets%2Fechoes%2Fme.wav", json={"name": "narrator.wav"})
    assert moved.json()["path"] == "assets/echoes/narrator.wav"  # the voice's own folder
    for path in ("assets/nope.png", "assets/../worlds.db", "runs/x.md"):
        assert client.delete(f"{url}/{path}").status_code == 404
    assert client.delete(f"{url}/assets%2Flogo.png").status_code == 204  # as the web sends it
    assert [a["path"] for a in client.get(url).json()] == [
        "assets/bed-calm.mp3",
        "assets/echoes/narrator.wav",
    ]
    assert client.delete(f"{url}/assets/echoes/narrator.wav").status_code == 204
    assert client.delete(f"/api/worlds/{world}/packages/echo").status_code == 204
    assert "echoes" not in [
        f["folder"] for f in client.get(f"/api/worlds/{world}/owned_folders").json()
    ]
    assert client.put(f"{url}/me.wav?folder=echoes", content=b"RIFF").status_code == 422
    assert client.get("/api/worlds/world_nope/owned_folders").status_code == 404


def test_a_world_lists_the_templates_in_its_packages_templates_folders(
    client: TestClient, tmp_path: Path
) -> None:
    """Issue 346: kit declares the templates Capability; each subfolder of its
    Owned Folder in a world is a Template, one placed by hand included, and no other world's."""
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    other = client.post("/api/worlds", json={"name": "Other"}).json()["id"]
    folders = client.get(f"/api/worlds/{world}/owned_folders").json()
    kit = next(f for f in folders if f["folder"] == "kit_templates")
    assert kit["templates"] and kit["package"] == "Kit"
    assert client.get(f"/api/worlds/{world}/templates").json() == []
    root = tmp_path / "worlds" / world / "assets/kit_templates"
    (root / "kids/src").mkdir(parents=True)
    (root / "kids/package.json").write_text("{}")
    (root / "kids/src/index.ts").write_text("export {};")
    saved = root / "office"
    saved.mkdir()
    (saved / "prepare.py").write_text("{}")
    record = {
        "origin": "run",
        "run_id": "run_1",
        "stage": "build",
        "added": "2026-11-01T10:00:00+00:00",
    }
    (saved / ".template.json").write_text(json.dumps(record))
    (root / "notes.txt").write_text("a loose file is no Template")
    kids, office = client.get(f"/api/worlds/{world}/templates").json()
    assert kids["name"] == "kids" and kids["folder"] == "kit_templates"
    assert kids["path"] == "assets/kit_templates/kids/" and kids["bytes"] == 12
    assert (kids["origin"], kids["run_id"], kids["stage"]) == ("folder", "", "")
    assert kids["added"].startswith("20")
    assert (office["name"], office["origin"], office["run_id"], office["stage"]) == (
        "office", "run", "run_1", "build",
    )  # fmt: skip
    assert office["added"] == "2026-11-01T10:00:00+00:00" and office["bytes"] == 2
    assert client.get(f"/api/worlds/{other}/templates").json() == []
    assert client.get("/api/worlds/world_nope/templates").status_code == 404


def zipped(files: dict[str, bytes], links: tuple[str, ...] = ()) -> bytes:
    """A zip of these files, and of symlinks by these names."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
        for name in links:
            link = zipfile.ZipInfo(name)
            link.external_attr = 0o120777 << 16
            z.writestr(link, "/etc/passwd")
    return out.getvalue()


PROJECT = {"prepare.py": b"{}", "src/index.ts": b"export {};", "public/cat.png": b"PNG"}


def test_a_zip_uploaded_as_a_template_is_listed_with_its_size_and_fingerprint(
    client: TestClient, tmp_path: Path
) -> None:
    """Issue 347: the zip is unpacked into the package's Templates folder, a single top folder
    unwrapped, and the record says where it came from and what it holds."""
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    url = f"/api/worlds/{world}/templates/kit_templates"
    put = client.put(f"{url}/cats", content=zipped({f"cats/{k}": v for k, v in PROJECT.items()}))
    assert put.status_code == 201, put.json()
    cats = put.json()
    assert (cats["name"], cats["path"], cats["origin"]) == (
        "cats", "assets/kit_templates/cats/", "upload",
    )  # fmt: skip
    assert cats["bytes"] == 15 and len(cats["fingerprint"]) == 64
    folder = tmp_path / "worlds" / world / "assets/kit_templates"
    assert (folder / "cats/src/index.ts").read_text() == "export {};"
    record = json.loads((folder / "cats/.template.json").read_text())
    assert record["origin"] == "upload" and record["fingerprint"] == cats["fingerprint"]
    assert record["package"] == "kit"
    # the same hash a build records for this Template, so a run's record compares with it
    assert cats["fingerprint"] == fingerprint(folder / "cats")
    assert record["bytes"] == 15 and record["added"].startswith("20")
    flat = client.put(f"{url}/again", content=zipped(PROJECT))
    assert flat.status_code == 201 and flat.json()["fingerprint"] == cats["fingerprint"]
    assert [t["name"] for t in client.get(f"/api/worlds/{world}/templates").json()] == [
        "again",
        "cats",
    ]
    assert cats["prepare"] == "preparing"  # kit's prepare command, which succeeds at once here
    until(lambda: client.get(f"/api/worlds/{world}/templates").json()[1]["prepare"] == "ready")
    listed = client.get(f"/api/worlds/{world}/templates").json()[1]
    assert listed == cats | {"prepare": "ready"}
    assert sorted(p.name for p in folder.iterdir()) == ["again", "cats"]  # no leftovers
    assert client.put(f"{url}/x", content=b"not a zip").status_code == 422
    assert client.put(f"/api/worlds/{world}/templates/nope/x", content=b"").status_code == 422
    assert client.put(f"{url}/..%2Fx", content=zipped(PROJECT)).status_code in (404, 422)
    assert client.put(f"{url}/a%20b", content=zipped(PROJECT)).status_code == 422
    assert client.put("/api/worlds/world_nope/templates/x/y", content=b"").status_code == 404


def test_an_unsafe_an_over_cap_or_an_incomplete_zip_is_refused_and_leaves_nothing(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    url = f"/api/worlds/{world}/templates/kit_templates/cats"
    for bad, problem in [
        (zipped({**PROJECT, "/etc/cron.d/x": b"x"}), "/etc/cron.d/x"),
        (zipped({**PROJECT, "../escape.txt": b"x"}), "../escape.txt"),
        (zipped(PROJECT, links=("src/link",)), "src/link"),
        (zipped({"src/index.ts": b"export {};"}), "prepare.py"),
    ]:
        refused = client.put(url, content=bad)
        assert refused.status_code == 422 and problem in refused.json()["detail"], refused.json()
    monkeypatch.setenv("KRIFLOW_TEMPLATE_MAX_BYTES", "1000000")
    big = zipped({**PROJECT, "public/big.bin": bytes(1_000_001)})
    assert len(big) < 1_000_000  # zeros compress: the cap is on what it unpacks to
    over = client.put(url, content=big)
    assert over.status_code == 422 and "1 MB" in over.json()["detail"]
    assert client.get(f"/api/worlds/{world}/templates").json() == []
    folder = tmp_path / "worlds" / world / "assets/kit_templates"
    assert not folder.exists() or list(folder.iterdir()) == []
    assert not (tmp_path / "worlds" / world / "escape.txt").exists()


def test_a_template_name_already_there_is_refused_unless_replace_is_asked(
    client: TestClient, tmp_path: Path
) -> None:
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    url = f"/api/worlds/{world}/templates/kit_templates/cats"
    first = client.put(url, content=zipped(PROJECT)).json()
    changed = zipped({"prepare.py": b"{}", "src/index.ts": b"export const cat = 1;"})
    taken = client.put(url, content=changed)
    assert taken.status_code == 409 and "cats is already" in taken.json()["detail"]
    replaced = client.put(f"{url}?replace=true", content=changed)
    assert replaced.status_code == 201 and replaced.json()["fingerprint"] != first["fingerprint"]
    folder = tmp_path / "worlds" / world / "assets/kit_templates"
    assert (folder / "cats/src/index.ts").read_text() == "export const cat = 1;"
    assert not (folder / "cats/public").exists()  # replaced, not merged
    # each upload's prepare job writes its record beside the Template; let them land first
    until(lambda: client.get(f"/api/worlds/{world}/templates").json()[0]["prepare"] == "ready")
    until(lambda: sorted(p.name for p in folder.iterdir()) == ["cats"])


NAMES_KIDS = """name: Kids short
stages:
  - connector: write
    calls: draft
    output: script.md
  - connector: build
    calls: sketch
    input: script.md
    params: {base: kids}
"""
DRAFT = {"name": "draft", "kind": "stage", "server": "uvx draft-mcp", "stage_types": ["connector"]}


def test_a_template_downloads_as_a_zip_and_deletes_only_once_confirmed(
    client: TestClient, tmp_path: Path
) -> None:
    """Issue 351: a Template downloads as a zip of its own files (no record, no installed
    packages), so it uploads back the same; a delete first answers the workflows naming it as
    `base`, and only a confirmed one deletes, leaving a past run's build as it was."""
    world = client.post("/api/worlds", json={"name": "Video"}).json()["id"]
    other = client.post("/api/worlds", json={"name": "Other"}).json()["id"]
    assert client.post(f"/api/worlds/{world}/connectors", json=DRAFT).status_code == 201
    kids = tmp_path / "worlds" / world / "assets/sketches/kids"
    files = {"index.html": b"{}", "src/index.ts": b"export {};", "public/cat.glb": b"\x00\x01"}
    for name, body in files.items():
        (kids / name).parent.mkdir(parents=True, exist_ok=True)
        (kids / name).write_bytes(body)
    (kids / ".template.json").write_text(json.dumps({"origin": "upload"}))
    (kids / "node_modules/lib").mkdir(parents=True)
    (kids / "node_modules/lib/index.js").write_text("installed")
    named = client.post(f"/api/worlds/{world}/workflows", json={"yaml": NAMES_KIDS})
    assert named.status_code == 201, named.json()
    office = NAMES_KIDS.replace("Kids short", "Office").replace("kids", "office")
    (kids.parent / "office").mkdir()
    assert client.post(f"/api/worlds/{world}/workflows", json={"yaml": office}).status_code == 201
    build = tmp_path / "worlds" / world / "runs/run_old/stage_2/build"
    shutil.copytree(kids, build, ignore=shutil.ignore_patterns("node_modules"))
    url = f"/api/worlds/{world}/templates/sketches/kids"

    got = client.get(f"{url}/download")
    assert got.status_code == 200, got.text
    assert got.headers["content-type"] == "application/zip"
    assert 'filename="kids.zip"' in got.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(got.content)) as z:
        assert {n: z.read(n) for n in z.namelist()} == files
    for nope in (
        f"/api/worlds/{other}/templates/sketches/kids",
        f"/api/worlds/{world}/templates/sketches/nope",
        f"/api/worlds/{world}/templates/nope/kids",
    ):
        assert client.get(f"{nope}/download").status_code == 404

    asked = client.delete(url)
    assert asked.status_code == 200, asked.text
    workflow = {"id": named.json()["workflow_id"], "name": "Kids short"}
    assert asked.json() == {"deleted": False, "workflows": [workflow]}
    assert kids.is_dir()
    done = client.delete(f"{url}?confirm=true")
    assert done.json() == {"deleted": True, "workflows": [workflow]}
    assert not kids.exists()
    assert [t["name"] for t in client.get(f"/api/worlds/{world}/templates").json()] == ["office"]
    assert {str(p.relative_to(build)) for p in build.rglob("*") if p.is_file()} == {
        *files,
        ".template.json",
    }
    assert (build / "src/index.ts").read_bytes() == files["src/index.ts"]
    assert client.delete(f"{url}?confirm=true").status_code == 404


def test_a_fork_on_the_current_version_keeps_the_gate_answer_and_runs_the_new_stages(
    running: TestClient, script: Script, transport: FakeTransport
) -> None:
    world, workflow = setup(running)
    source = run_to_done(running, workflow)
    saved = running.post(
        f"/api/workflows/{workflow}/versions",
        json={
            "yaml": SHORT.replace(
                "calls: render_video", "calls: render_video\n    params: {quality: high}"
            )
        },
    )
    assert saved.status_code == 201, saved.json()

    forked = running.post(f"/api/runs/{source['id']}/fork", json={"stage": 2, "current": True})
    assert forked.status_code == 201, forked.json()
    fork = forked.json()
    assert fork["workflow_version"] == 2
    assert [s["status"] for s in fork["stages"]] == ["done", "done", "pending"]
    assert [d["choice"] for d in fork["decisions"]] == ["1"]
    assert fork["stages"][2]["config"]["params"] == {"quality": "high"}
    until(lambda: get(running, fork["id"])["status"] == "done")

    renamed = SHORT.replace("gate: pick", "gate: choose")
    assert (
        running.post(f"/api/workflows/{workflow}/versions", json={"yaml": renamed}).status_code
        == 201
    )
    refused = running.post(f"/api/runs/{source['id']}/fork", json={"stage": 2, "current": True})
    assert refused.status_code == 409 and "pick" in refused.json()["detail"]
