"""The Build Session Capability is generic (ADR 0018, issue 217): the fixture package `sketch`,
one of the test app's defaults, requests one in its Manifest, and a run through the API gives
it a sandboxed session with its system prompt, brief, starter and network, charged to the run's
budget, then calls its own
`finish` tool on the result as a long job. Real DBOS on SQLite, the fake ConnectorTransport and
the Agent SDK client with a scripted CLI."""

import json
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from api_fakes import install
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kriflow_connectors import Connector, ConnectorError, FakeTransport
from kriflow_swarm import tool_id
from kriflow_swarm.fake import Answer, Call, Say, Script

SKETCH = "packages/connectors/tests/fixtures/packages/sketch"
FLOW = """name: A page
stages:
  - connector: copy
    calls: draft
    output: copy.md
  - connector: colours
    calls: draft
    output: palette.json
  - connector: page
    calls: sketch
    inputs: [copy.md, palette.json]
    output: page.html
    params: {tone: loud, brief: Big letters.}
"""
DRAFT = {"name": "draft", "kind": "stage", "server": "uvx draft-mcp", "stage_types": ["connector"]}


class Writing(FakeTransport):
    """Writes each stage's output, so the stage after it finds its input."""

    def call(
        self, connector: Connector, tool: str, arguments: dict[str, Any], env: dict[str, str]
    ) -> dict[str, Any]:
        if arguments.get("output_path") and tool != "finish":
            Path(arguments["output_path"]).write_text("written")
        return super().call(connector, tool, arguments, env)


@pytest.fixture
def transport() -> FakeTransport:
    def done(args: dict[str, Any]) -> dict[str, Any]:
        Path(args["job_id"]).write_text("<html>published</html>")
        return {"status": "done"}

    return Writing(
        outputs={
            "finish": [lambda a: {"job_id": a["output_path"], "poll": "finish_status"}],
            "finish_status": [{"status": "running", "progress": 0.5}, done],
        }
    )


@pytest.fixture
def running(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


def until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_a_package_requesting_a_build_session_gets_one_then_its_tool_runs_on_the_result(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path
) -> None:
    client = running
    script.scripts = [[Answer(lambda o: (Path(o.cwd) / "page.css").write_text("x")), Say("Done.")]]
    script.cost = 0.25
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    enabled = client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"})
    assert enabled.status_code == 200, enabled.text
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": FLOW})
    assert saved.status_code == 201, saved.text
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "done", run

    copy_id, palette_id, page_id = (s["id"] for s in run["stages"])
    folder = tmp_path / "worlds" / w / "runs" / run["id"]
    build = folder / page_id / "build"
    copy, palette = (
        folder / copy_id / "artifacts/copy.md",
        folder / palette_id / "artifacts/palette.json",
    )

    # the session: the package's system prompt, brief and note, seeded from its starter, its
    # network only, sandboxed, and paid from the run's budget
    (options,) = script.sessions
    assert options.cwd == build
    assert options.system_prompt == "You are the page writer of the sketch fixture.\n"
    assert (options.sandbox or {}).get("network") == {"allowedDomains": ["pypi.org"]}
    assert (options.sandbox or {}).get("allowUnsandboxedCommands") is False
    prompt = script.prompts[0]
    assert prompt.startswith(f"Write a loud page for the copy at {copy}.")
    assert f"Use the colours in {palette} (palette.json)." in prompt
    assert f"The stage's other inputs, also yours to read: {palette}." in prompt
    assert "The operator's brief: Big letters." in prompt
    assert (build / "index.html").is_file() and (build / "page.css").is_file()
    assert run["spent_usd"] == pytest.approx(0.25)

    # then its own tool on the result, a long job polled to the end, its output the artifact
    finish = [c for c in transport.calls if c[1] == "finish"]
    assert [(c[0], c[2]["site"], c[2]["tone"]) for c in finish] == [("sketch", str(build), "loud")]
    assert finish[0][2]["input_path"] == str(copy)
    # the world's assets folder, as every connector call gets it (with_files), so a render
    # reads the world's files (a Soundlib store, brand files) as its session's tools did
    assert finish[0][2]["assets_path"] == str(tmp_path / "worlds" / w / "assets")
    assert [c[1] for c in transport.calls if c[0] == "sketch"] == ["finish"] + ["finish_status"] * 2
    call = client.get(f"/api/stages/{page_id}/call").json()
    assert (call["connector"], call["tool"], call["status"]) == ("sketch", "finish", "done")
    [artifact] = client.get(f"/api/runs/{run['id']}/stages/{page_id}/artifacts").json()
    assert artifact["name"] == "page.html"


def test_a_build_session_gets_its_packages_tool_servers_confined_to_the_stage(
    running: TestClient, script: Script, tmp_path: Path
) -> None:
    """Issue 403: the session is offered the server of the package it renders with, allowed only
    the tools its Manifest lends (`[build_session].tools`, never the render), and each package
    `params.tools` names, whole; each server reads the run and writes only the stage."""
    client = running
    install = (tmp_path / "packages/sketch/1.0.0").resolve()  # the one it renders with
    script.scripts = [
        [
            Call("Read", {"file_path": str(install / "swarmify-connector.toml")}),
            Call("Bash", {"command": f"ls {install}"}),
            Call("Read", {"file_path": str(tmp_path / "packages/draft")}),
            Say("Done."),
        ]
    ]
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"}).is_success
    flow = FLOW.replace("brief: Big letters.}", "tools: [draft]}")
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "done", run

    (options,) = script.sessions
    assert {"sketch", "draft"} <= set(options.mcp_servers)  # type: ignore[arg-type]
    assert {"mcp__sketch__preview", "mcp__draft__*"} <= set(options.allowed_tools)
    assert "mcp__sketch__*" not in options.allowed_tools and "mcp__sketch__finish" not in str(
        options.allowed_tools
    )
    # Issue 638: the install it renders with is readable, read-only, and named in its prompt
    files_: Any = dict(options.sandbox or {})["filesystem"]
    assert str(install) in files_["allowRead"] and str(install) not in files_["allowWrite"]
    assert [o.is_error for o in script.outcomes] == [False, False, True]
    assert (
        f"The package sketch this build renders with is installed at {install}:"
        in (script.prompts[0])
    )
    runs = (tmp_path / "worlds" / w / "runs" / run["id"]).resolve()
    stage = runs / run["stages"][2]["id"]
    for name in ("sketch", "draft"):
        server: dict[str, Any] = options.mcp_servers[name]  # type: ignore[index,assignment]
        files = json.loads(Path(server["args"][1]).read_text())["sandbox"]["filesystem"]
        assert str(runs / run["stages"][0]["id"]) in files["allowRead"]  # the run around it
        worlds = (tmp_path / "worlds").resolve()  # besides its own scratch HOME
        assert [p for p in files["allowWrite"] if Path(p).is_relative_to(worlds)] == [str(stage)]


def test_a_build_whose_tool_package_is_not_enabled_fails_before_its_session(
    running: TestClient, script: Script
) -> None:
    client = running
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"}).is_success
    flow = FLOW.replace("brief: Big letters.}", "tools: [nope]}")
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "failed"
    assert "sketch needs nope, not enabled for this world" in run["stages"][2]["error"]
    assert script.sessions == []


@pytest.mark.parametrize("guided", [True, False])
def test_a_build_with_a_base_starts_from_a_copy_of_the_worlds_template(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path, guided: bool
) -> None:
    """Issue 348: `base` names a Template in the world's Templates folder of the package (ADR
    0028). The build starts from a copy, the Template stays as it was, the call records its name
    and fingerprint, and the brief names its guide file when it has one."""
    client = running
    script.scripts = [[Answer(lambda o: (Path(o.cwd) / "page.css").write_text("x")), Say("Done.")]]
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    enabled = client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"})
    assert enabled.status_code == 200, enabled.text
    bold = tmp_path / "worlds" / w / "assets/sketches/bold"
    (bold / "node_modules/x").mkdir(parents=True)
    (bold / "index.html").write_text("<h1>bold</h1>")
    (bold / ".template.json").write_text('{"origin": "upload"}')
    if guided:
        (bold / "GUIDE.md").write_text("Shout.")
    before = sorted((p.relative_to(bold), p.read_bytes()) for p in bold.rglob("*") if p.is_file())
    flow = FLOW.replace("{tone: loud,", "{base: bold, tone: loud,")
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
    assert saved.status_code == 201, saved.text
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "done", run

    page_id = run["stages"][2]["id"]
    build = tmp_path / "worlds" / w / "runs" / run["id"] / page_id / "build"
    assert (build / "index.html").read_text() == "<h1>bold</h1>"
    assert (build / "page.css").is_file() and not (build / "node_modules").exists()
    after = sorted((p.relative_to(bold), p.read_bytes()) for p in bold.rglob("*") if p.is_file())
    assert after == before  # the builder wrote its copy, never the Template

    prompt = script.prompts[0]
    guide = f"Read {build / 'GUIDE.md'} first: the guide of the Template bold this build starts"
    assert (guide in prompt) is guided
    assert prompt.startswith("Write a loud page for the copy at ")
    call = client.get(f"/api/stages/{page_id}/call").json()
    assert call["template"]["name"] == "bold"
    fingerprint = call["template"]["fingerprint"]
    assert len(fingerprint) == 64

    # the same files make the same fingerprint, whatever node_modules or the record hold
    (bold / ".template.json").write_text('{"origin": "run"}')
    (bold / "node_modules/y").mkdir()
    script.scripts = [[Say("Done.")]]
    again = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{again['id']}").json()["status"] in ("done", "failed"))
    second = client.get(f"/api/runs/{again['id']}").json()["stages"][2]["id"]
    assert client.get(f"/api/stages/{second}/call").json()["template"]["fingerprint"] == fingerprint


@pytest.mark.parametrize("added_by", ["sketch_plain", "sketch", None])
def test_a_shared_templates_folder_applies_the_rules_of_the_package_that_added_each_template(
    running: TestClient, script: Script, tmp_path: Path, added_by: str | None
) -> None:
    """A build package and another declaring the same Templates folder share it (ADR 0028):
    `sketch_plain`, a copy of sketch without a guide, claims `sketches` too. A Template's rules
    (here its guide) come from the package its record says added it; one whose record names
    none, as one placed by hand, gets the folder's first claimant's, sketch's."""
    client = running
    script.scripts = [[Say("Done.")]]
    plain = tmp_path / "src/sketch_plain"
    shutil.copytree(Path(__file__).parents[3] / SKETCH, plain)
    toml = plain / "swarmify-connector.toml"
    text = toml.read_text().replace('name = "sketch"', 'name = "sketch_plain"', 1)
    toml.write_text(text.replace('guide = "GUIDE.md"\n', ""))
    assert install(client, str(plain)).status_code == 201  # sketch is a default
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    for name in ("sketch", "sketch_plain"):
        enabled = client.put(f"/api/worlds/{w}/packages/{name}", json={"version": "1.0.0"})
        assert enabled.status_code == 200, enabled.text
    bold = tmp_path / "worlds" / w / "assets/sketches/bold"
    bold.mkdir(parents=True)
    (bold / "index.html").write_text("<h1>bold</h1>")
    (bold / "GUIDE.md").write_text("Shout.")
    record = {"origin": "upload"} | ({"package": added_by} if added_by else {})
    (bold / ".template.json").write_text(json.dumps(record))
    flow = FLOW.replace("{tone: loud,", "{base: bold, tone: loud,")
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
    assert saved.status_code == 201, saved.text
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    assert client.get(f"/api/runs/{run['id']}").json()["status"] == "done"
    guided = "GUIDE.md first: the guide of the Template bold" in script.prompts[0]
    assert guided is (added_by != "sketch_plain")


def test_the_workflow_check_flags_a_base_the_world_does_not_have(
    running: TestClient, tmp_path: Path
) -> None:
    """Issue 348: the base resolves in the world's own Templates, never another world's or the
    data directory's."""
    client = running
    w, other = (client.post("/api/worlds", json={"name": n}).json()["id"] for n in ("A", "B"))
    for world in (w, other):
        enabled = client.put(f"/api/worlds/{world}/packages/sketch", json={"version": "1.0.0"})
        assert enabled.status_code == 200, enabled.text
    (tmp_path / "worlds" / other / "assets/sketches/bold").mkdir(parents=True)
    (tmp_path / "sketches/bold").mkdir(parents=True)
    yaml = "name: P\nstages:\n  - connector: page\n    calls: sketch\n    input: copy.md\n"

    def problems(world: str, base: str) -> list[str]:
        """Its violations about the base; its input from no earlier stage is beside the point."""
        flow = f"{yaml}    params: {{base: {base}}}\n"
        checked = client.post(f"/api/worlds/{world}/workflows/check", json={"yaml": flow})
        assert checked.status_code == 200, checked.text
        return [v["message"] for v in checked.json()["violations"] if "Template" in v["message"]]

    assert any("the Template bold is not one of this world's" in p for p in problems(w, "bold"))
    assert any("a Template's name, not a path" in p for p in problems(w, "../bold"))
    assert problems(other, "bold") == []


def test_a_finished_build_is_saved_as_a_template_without_what_belonged_to_its_run(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path
) -> None:
    """Issue 350: the sketch fixture declares Templates. Saving its finished build copies the
    build folder, never its revisions, without the package's `strip` paths and node_modules,
    checks `require`, and records the run and stage it came from."""
    client = running

    def builds(o: Any) -> None:
        build = Path(o.cwd)
        for name in ("page.css", "page.html", "scratch/notes.md", "node_modules/x/index.js"):
            (build / name).parent.mkdir(parents=True, exist_ok=True)
            (build / name).write_text("x")

    script.scripts = [[Answer(builds), Say("Done.")]]
    # the first run's render fails, so its build never finished
    transport.outputs["finish"].insert(0, ConnectorError("the render broke"))
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    enabled = client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"})
    assert enabled.status_code == 200
    flow = client.post(f"/api/worlds/{w}/workflows", json={"yaml": FLOW}).json()["workflow_id"]

    def ran() -> dict[str, Any]:
        run = client.post(f"/api/workflows/{flow}/runs", json={}).json()
        until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
        return client.get(f"/api/runs/{run['id']}").json()

    failed = ran()
    assert failed["status"] == "failed", failed
    page = failed["stages"][2]["id"]
    url = f"/api/runs/{failed['id']}/stages/{page}/template"
    unfinished = client.post(url, json={"name": "loud"})
    assert unfinished.status_code == 422 and "finished" in unfinished.json()["detail"]

    script.scripts = [[Answer(builds), Say("Done.")]]
    run = ran()
    assert run["status"] == "done", run
    copy, _, page = (s["id"] for s in run["stages"])
    build = tmp_path / "worlds" / w / "runs" / run["id"] / page / "build"
    (build.with_name("build.v1")).mkdir()  # a revision beside it is never part of it
    url = f"/api/runs/{run['id']}/stages/{page}/template"
    saved = client.post(url, json={"name": "loud"})
    assert saved.status_code == 201, saved.json()
    t = saved.json()
    assert (t["name"], t["folder"], t["origin"], t["run_id"], t["stage"]) == (
        "loud", "sketches", "run", run["id"], "page",
    )  # fmt: skip
    folder = tmp_path / "worlds" / w / "assets/sketches"
    files = sorted(p.relative_to(folder / "loud").as_posix() for p in folder.rglob("*.*"))
    assert files == [".template.json", "index.html", "page.css"]
    assert len(t["fingerprint"]) == 64 and t["bytes"] == len("<html></html>\n") + 1
    assert client.get(f"/api/worlds/{w}/templates").json() == [t]
    assert json.loads((folder / "loud/.template.json").read_text())["package"] == "sketch"
    assert (build / "page.html").is_file()  # the run's own build is untouched

    # an existing name and a missing required file behave as on upload
    taken = client.post(url, json={"name": "loud"})
    assert taken.status_code == 409 and "loud is already" in taken.json()["detail"]
    assert client.post(url, json={"name": "loud", "replace": True}).status_code == 201
    assert client.post(url, json={"name": "a b"}).status_code == 422
    (build / "index.html").unlink()
    lacking = client.post(url, json={"name": "bare"})
    assert lacking.status_code == 422 and "lacks index.html" in lacking.json()["detail"]
    assert sorted(p.name for p in folder.iterdir()) == ["loud"]  # no leftovers

    # a stage whose package declares no Templates, and stages that are not there
    plain = client.post(f"/api/runs/{run['id']}/stages/{copy}/template", json={"name": "x"})
    assert plain.status_code == 422 and "Templates" in plain.json()["detail"]
    for missing in (f"/api/runs/{run['id']}/stages/nope", "/api/runs/nope/stages/nope"):
        assert client.post(f"{missing}/template", json={"name": "x"}).status_code == 404


def test_the_run_assistant_reads_which_template_a_build_started_from(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path
) -> None:
    """Issue 354: get_run shows a build stage's Template, its name and fingerprint as the call
    recorded them, so the assistant answers from the run's record."""
    client = running
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    enabled = client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"})
    assert enabled.status_code == 200, enabled.text
    bold = tmp_path / "worlds" / w / "assets/sketches/bold"
    bold.mkdir(parents=True)
    (bold / "index.html").write_text("<h1>bold</h1>")
    flow = FLOW.replace("{tone: loud,", "{base: bold, tone: loud,")
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
    script.scripts = [[Say("Done.")]]
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    page_id = client.get(f"/api/runs/{run['id']}").json()["stages"][2]["id"]
    recorded = client.get(f"/api/stages/{page_id}/call").json()["template"]

    said = f"It started from the Template bold, fingerprint {recorded['fingerprint']}."
    sources = [{"label": "the page stage's Template", "stage": page_id}]
    script.scripts = [[Call(tool_id("get_run"), {}), Answer({"reply": said, "sources": sources})]]
    asked = client.post(f"/api/runs/{run['id']}/assistant", json={"message": "From what?"})
    assert asked.status_code == 200, asked.text
    assert asked.json()["sources"] == sources
    [got] = script.outcomes
    stages = json.loads(got.text)["stages"]
    assert stages[2]["template"] == recorded and recorded["name"] == "bold"
    assert stages[0]["template"] is None  # a stage that started from no Template


def test_a_build_session_reads_the_worlds_pinned_skill_pack_and_no_other_version(
    running: TestClient, script: Script, tmp_path: Path
) -> None:
    """Skill Packs (issue 630): the builder loads no skills, so it reads the pinned pack's
    files by path, read-only; a version the World does not pin is refused."""
    from kriflow_learning.fake import pack_repo

    client = running
    repo = pack_repo(tmp_path / "src" / "craft")
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    for tag in ("v1", "v2"):
        assert client.post("/api/skill-packs", json={"source": str(repo), "tag": tag}).is_success
    assert client.put(f"/api/skill-packs/craft/pins/{w}", json={"version": "v1"}).is_success
    # none of its skills loads in this World, and the pinned pack is the session's to read still
    for skill in ("hooks", "pacing"):
        assert client.post(f"/api/worlds/{w}/skills/{skill}/archive").is_success
    v1, v2 = tmp_path / "skill-packs/craft/v1", tmp_path / "skill-packs/craft/v2"
    script.scripts = [
        [
            Call("Read", {"file_path": str(v1 / "CONVENTIONS.md")}),
            Call("Read", {"file_path": str(v1 / "shorts/skills/hooks/references/rules.md")}),
            Call("Bash", {"command": f"python {v1.resolve()}/scripts/check.py"}),
            Call("Read", {"file_path": str(v2 / "CONVENTIONS.md")}),
            Call("Write", {"file_path": str(v1 / "CONVENTIONS.md"), "content": "x"}),
            Call("Bash", {"command": f"python {v2.resolve()}/scripts/check.py"}),
            Say("Done."),
        ]
    ]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"}).is_success
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": FLOW})
    run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "done", run
    assert run["skill_packs"] == {"craft": "v1"}
    assert [o.is_error for o in script.outcomes] == [False, False, False, True, True, True]
    (options,) = script.sessions
    files: Any = dict(options.sandbox or {})["filesystem"]
    assert str(v1.resolve()) in files["allowRead"]
    assert not any(
        str(p).startswith(str(tmp_path.resolve() / "skill-packs")) for p in files["allowWrite"]
    )
    assert (v1 / "CONVENTIONS.md").read_text() == "Shots are numbered.\n"


def test_the_brief_says_where_the_pinned_pack_is_and_which_lent_connector_fills_which_request(
    running: TestClient, script: Script, tmp_path: Path
) -> None:
    """Issue 634: generated lines, from the pin, the pack's own list of requests and the World's
    request table, for the connectors lent to this stage only. No pin, no lines."""
    from kriflow_learning.fake import pack_repo

    client = running
    repo = pack_repo(tmp_path / "src" / "craft")
    assert client.post("/api/skill-packs", json={"source": str(repo), "tag": "v1"}).is_success
    prompts = []
    lent = FLOW.replace("brief: Big letters.}", "brief: Big letters., tools: [draft]}")
    for pinned, flow, fill in [
        (False, FLOW, "draft"),
        (True, FLOW, "draft"),  # nothing lent: the path alone
        (True, lent, "draft"),
        (True, FLOW, "session"),  # issue 638: the session fills it itself, nothing lent
    ]:
        w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
        if pinned:
            pin = client.put(f"/api/skill-packs/craft/pins/{w}", json={"version": "v1"})
            assert pin.is_success
            table = {"file": "requests.json", "fills": {"render": fill}}
            assert client.put(f"/api/skill-packs/craft/requests/{w}", json=table).is_success
        script.scripts = [[Say("Done.")]]
        assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
        assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.0"}).is_success
        saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
        run = client.post(f"/api/workflows/{saved.json()['workflow_id']}/runs", json={}).json()
        at = f"/api/runs/{run['id']}"
        until(lambda at=at: client.get(at).json()["status"] in ("done", "failed"))
        assert client.get(at).json()["status"] == "done"
        prompts.append(script.prompts[-1])
    none, path_only, filled, itself = prompts
    where = (
        f"The Skill Pack craft v1 is at {(tmp_path / 'skill-packs/craft/v1').resolve()}:"
        " yours to read, its scripts yours to run."
    )
    fills = "Its request render is filled by the connector draft."
    assert "Skill Pack" not in none and "is filled by" not in none
    assert where in path_only and "is filled by" not in path_only
    assert f"{where}\n{fills}\nThe package sketch this build renders with" in filled
    by_itself = "Its request render is filled by this session itself, with the pack's own skills."
    assert f"{where}\n{by_itself}\nThe package sketch this build renders with" in itself


# A build stage's session and render keyed apart (ADR 0038), only with `reuse: true`


def sketch_at(client: TestClient, tmp_path: Path, version: str, cache: str) -> None:
    """The sketch fixture installed as `version`, on package contract 5 with `cache`."""
    source = tmp_path / f"sketch-{version}"
    shutil.copytree(Path(__file__).parents[3] / SKETCH, source)
    toml = source / "swarmify-connector.toml"
    text = toml.read_text().replace('version = "1.0.0"', f'version = "{version}"\ncontract = 5')
    toml.write_text(f"{text}\n[cache]\n{cache}\n")
    assert install(client, str(source)).status_code == 201


def page_world(client: TestClient, version: str, flow: str) -> tuple[str, str]:
    w = client.post("/api/worlds", json={"name": "Pages"}).json()["id"]
    assert client.post(f"/api/worlds/{w}/connectors", json=DRAFT).status_code == 201
    assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": version}).is_success
    saved = client.post(f"/api/worlds/{w}/workflows", json={"yaml": flow})
    assert saved.status_code == 201, saved.text
    return w, saved.json()["workflow_id"]


def ran(client: TestClient, workflow: str) -> dict:
    run = client.post(f"/api/workflows/{workflow}/runs", json={}).json()
    until(lambda: client.get(f"/api/runs/{run['id']}").json()["status"] in ("done", "failed"))
    run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "done", [s.get("error") for s in run["stages"]]
    return run


def wrote(text: str) -> list[Any]:
    """A session that writes page.css, as each scripted session does."""
    return [Answer(lambda o: (Path(o.cwd) / "page.css").write_text(text)), Say("Done.")]


def test_with_reuse_a_render_only_fix_renders_the_stored_build_with_no_new_session(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path
) -> None:
    client = running
    sketch_at(client, tmp_path, "1.0.1", 'session_epoch = "1.0.1"')
    sketch_at(client, tmp_path, "1.0.2", 'session_epoch = "1.0.1"')  # a render-only fix
    sketch_at(client, tmp_path, "1.0.3", "")  # names no session epoch: keyed by its version
    script.scripts = [wrote("first"), wrote("third")]
    w, workflow = page_world(client, "1.0.1", "reuse: true\n" + FLOW)
    first = ran(client, workflow)
    assert len(script.sessions) == 1

    assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.2"}).is_success
    url = f"/api/workflows/{workflow}/versions"
    saved = client.post(url, json={"yaml": "reuse: true\n" + FLOW}).json()
    assert saved["packages"]["sketch"] == "1.0.2"
    second = ran(client, workflow)
    assert len(script.sessions) == 1  # no new session
    finishes = [c for c in transport.calls if c[1] == "finish"]
    assert len(finishes) == 2  # the render runs again, on the stored build
    page = second["stages"][2]["id"]
    build = tmp_path / "worlds" / w / "runs" / second["id"] / page / "build"
    assert finishes[1][2]["site"] == str(build)
    assert (build / "page.css").read_text() == "first" and (build / "index.html").is_file()
    log = client.get(f"/api/runs/{second['id']}/stages/{page}/log").text
    assert f"The build session is reused from run {first['id']}" in log

    assert client.put(f"/api/worlds/{w}/packages/sketch", json={"version": "1.0.3"}).is_success
    client.post(url, json={"yaml": "reuse: true\n" + FLOW})
    ran(client, workflow)
    assert len(script.sessions) == 2  # a new session version is a new session


def test_with_reuse_a_pure_render_of_the_same_build_is_laid_in_as_made(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path
) -> None:
    client = running
    sketch_at(client, tmp_path, "1.0.1", 'finish = "pure"')
    script.scripts = [wrote("first")]
    w, workflow = page_world(client, "1.0.1", "reuse: true\n" + FLOW)
    ran(client, workflow)
    second = ran(client, workflow)
    assert len(script.sessions) == 1
    assert [c[1] for c in transport.calls].count("finish") == 1
    page = second["stages"][2]["id"]
    made = tmp_path / "worlds" / w / "runs" / second["id"] / page / "artifacts/page.html"
    assert made.read_text() == "<html>published</html>"
    [artifact] = client.get(f"/api/runs/{second['id']}/stages/{page}/artifacts").json()
    assert artifact["name"] == "page.html"


def test_without_reuse_every_build_stage_runs_its_session_and_render_as_before(
    running: TestClient, transport: FakeTransport, script: Script, tmp_path: Path
) -> None:
    client = running
    sketch_at(client, tmp_path, "1.0.1", 'session_epoch = "1.0.1"\nfinish = "pure"')
    script.scripts = [wrote("first"), wrote("second")]
    _, workflow = page_world(client, "1.0.1", FLOW)
    ran(client, workflow)
    ran(client, workflow)
    assert len(script.sessions) == 2
    assert [c[1] for c in transport.calls].count("finish") == 2
