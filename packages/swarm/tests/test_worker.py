"""One worker on a swarm stage, through the real Agent SDK client with a scripted CLI behind its
Transport seam. Hooks and in-process tools run for real; assertions read the live log, the
whiteboard and the files, as the API would. A judge session that passes ends every stage."""

import asyncio
import json
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kriflow_kernel import AGENT_TOOLS
from kriflow_swarm import (
    OPERATOR,
    WORKER,
    Agent,
    Refused,
    SdkRuntime,
    SessionEnd,
    SessionHooks,
    SessionInit,
    SessionSpec,
    SqliteStorage,
    StageError,
    Stopped,
    Swarm,
    tool_id,
)
from kriflow_swarm.fake import LAST, Answer, Call, Die, Hold, Lost, Say, Script, Step
from kriflow_swarm.network import NetworkWait, Waiting
from kriflow_swarm.projection import PLAN_SCHEMA
from kriflow_swarm.sdk import HARNESS
from kriflow_swarm.worker import BETWEEN, DROPPED, FROM_PERSON, MID_TURN, STAGE_TOOLS, _Hooks
from swarm_db import DiskFiles, DiskGraphs

W, R, S = "world_1", "run_1", "stage_1"
STAGE = {"goal": "Find 5 ideas.", "done_when": "5 ideas ranked", "tools": []}
GRAPH = Call(tool_id("query_graph"), {"question": "What ideas did we reject?"})
CLAIM = Call(tool_id("claim_task"))
FINISH = Call(tool_id("finish_task"), {"task_id": LAST, "note": "Done."})
PASS: list[Step] = [Answer({"passed": True, "reasons": ["Five ideas, ranked."]})]


def _swarm(board: SqliteStorage, tmp_path: Path, script: Script, **kw: object) -> Swarm:
    return Swarm(board, SdkRuntime(transport=script.transport), DiskFiles(tmp_path), **kw)  # type: ignore[arg-type]


def _world(tmp_path: Path) -> Path:
    folder = tmp_path / W
    folder.mkdir(exist_ok=True)
    return folder


def _run(swarm: Swarm, tmp_path: Path, stage: dict[str, object] = STAGE) -> None:
    swarm.run_stage(W, R, S, "research", dict(stage), _world(tmp_path))


def _seed(board: SqliteStorage, title: str = "Pull top shorts") -> str:
    """An operator task, so the planner has nothing to seed and the worker starts right away."""
    return board.add_task(W, R, S, title, added_by=OPERATOR).id


def _tools(board: SqliteStorage, kind: str = "tool") -> list[str]:
    return [e.tool or "" for e in board.list_log(S) if e.kind == kind]


def _worker(board: SqliteStorage) -> Agent:
    (agent,) = [a for a in board.list_agents(R) if a.name == WORKER]
    return agent


def test_graph_query_then_claim_then_write_then_finish(
    board: SqliteStorage, tmp_path: Path
) -> None:
    task_id = _seed(board)
    script = Script(
        [
            GRAPH,
            CLAIM,
            Call(tool_id("heartbeat"), {"task_id": task_id, "note": "Half way."}),
            Call(
                tool_id("write_note"), {"title": "shorts", "body": "Hooks win.", "task_id": task_id}
            ),
            Call(tool_id("write_artifact"), {"name": "ideas.md", "content": "1. Hooks"}),
            Call(tool_id("finish_task"), {"task_id": task_id, "note": "Five found."}),
            Say("Done."),
        ],
        PASS,
        cost=0.0123,
    )
    graphs = DiskGraphs(tmp_path)
    _run(_swarm(board, tmp_path, script, graphs=graphs), tmp_path)

    order = _tools(board)
    assert order.index(tool_id("query_graph")) < order.index(tool_id("claim_task"))
    assert order.index(tool_id("claim_task")) < order.index(tool_id("write_note"))
    assert not any(o.is_error for o in script.outcomes), script.outcomes
    assert graphs.calls == [(W, "query_graph", {"question": "What ideas did we reject?"})]
    assert script.outcomes[0].text == f"[world {W}]\nHooks work."

    task = board.get_task(task_id)
    assert task and task.status == "done" and task.owner == WORKER
    assert [n.body for n in task.notes] == ["Half way.", "Five found."]
    stage_dir = tmp_path / W / "runs" / R / S
    assert (stage_dir / "notes" / "shorts.md").read_text() == f"{WORKER} {task_id}\nHooks win."
    assert (stage_dir / "artifacts" / "ideas.md").read_text() == "1. Hooks"
    assert script.sessions[0].cwd == stage_dir

    agent = _worker(board)
    assert agent.status == "done" and agent.cost_usd == 0.0123
    assert agent.session_id and agent.session_id.startswith("session-")
    kinds = [e.kind for e in board.list_log(S) if e.agent == WORKER]
    assert kinds[0] == "session" and kinds[-1] == "result"


def test_a_worker_lists_the_world_assets(board: SqliteStorage, tmp_path: Path) -> None:
    _seed(board)
    (_world(tmp_path) / "assets/sfx").mkdir(parents=True)
    (tmp_path / W / "assets/sfx/whoosh.wav").write_bytes(b"RIFF")
    script = Script([GRAPH, CLAIM, Call(tool_id("list_assets")), FINISH, Say("Done.")], PASS)
    _run(_swarm(board, tmp_path, script, graphs=DiskGraphs(tmp_path)), tmp_path)
    assert not any(o.is_error for o in script.outcomes), script.outcomes
    assert json.loads(script.outcomes[2].text) == ["assets/sfx/whoosh.wav"]


def test_a_worker_reads_the_world_publish_outcomes(board: SqliteStorage, tmp_path: Path) -> None:
    _seed(board)
    files = DiskFiles(tmp_path)
    curve = {"retention": [[0.0, 1.0], [0.5, 0.4]]}
    files.published = [
        ("runs/r0/s/artifacts/publish.md", {"outcomes": {"views": 1200}, "curves": curve})
    ]
    script = Script([GRAPH, CLAIM, Call(tool_id("publish_outcomes")), FINISH, Say("Done.")], PASS)
    swarm = Swarm(board, SdkRuntime(transport=script.transport), files, graphs=DiskGraphs(tmp_path))
    _run(swarm, tmp_path)
    assert not any(o.is_error for o in script.outcomes), script.outcomes
    assert json.loads(script.outcomes[2].text) == [
        {"path": "runs/r0/s/artifacts/publish.md", "outcomes": {"views": 1200}, "curves": curve}
    ]


def test_a_worker_reads_only_the_publish_outcomes_it_asks_for(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Bowl Cut Science's Learn got every post of the world with its retention curves, 250K
    characters, and never read a number. A worker narrows the records to runs, post links or a
    time and leaves the curves out; asking for nothing still gives everything as before."""
    _seed(board)
    files = DiskFiles(tmp_path)
    curve = {"retention": [[0.0, 1.0]]}
    yt = {"youtube": "https://youtu.be/a"}
    files.published = [
        ("runs/r0/s/artifacts/publish.md", {"run": "r0", "created": "2026-11-01T22:00:00+00:00"}),
        (
            "runs/r1/s/artifacts/publish.md",
            {"run": "r1", "created": "2026-12-01T22:00:00+00:00", "links": yt, "curves": curve},
        ),
        ("runs/r2/s/artifacts/publish.md", {"run": "r2", "created": "2026-12-02T22:00:00+00:00"}),
    ]
    asks = [
        {"runs": ["r1", "r2"], "curves": False},
        {"links": ["https://youtu.be/a"]},
        {"since": "2026-12-02T00:00:00+00:00"},
    ]
    calls = [Call(tool_id("publish_outcomes"), a) for a in asks]
    script = Script([GRAPH, CLAIM, *calls, FINISH, Say("Done.")], PASS)
    swarm = Swarm(board, SdkRuntime(transport=script.transport), files, graphs=DiskGraphs(tmp_path))
    _run(swarm, tmp_path)
    assert not any(o.is_error for o in script.outcomes), script.outcomes
    runs, linked, since = (json.loads(o.text) for o in script.outcomes[2:5])
    assert [r["run"] for r in runs] == ["r1", "r2"] and "curves" not in runs[0]
    assert [(r["run"], r["curves"]) for r in linked] == [("r1", curve)]
    assert [r["run"] for r in since] == ["r2"]


def test_the_planner_seeds_an_empty_board_from_its_json_answer(
    board: SqliteStorage, tmp_path: Path
) -> None:
    plan = {
        "tasks": [
            {"title": "Pull top shorts", "body": "This week only."},
            {"title": "Rank them", "after": [0, 5]},
        ]
    }
    script = Script([GRAPH, Answer(plan)], [GRAPH, CLAIM, FINISH, CLAIM, FINISH], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path, {**STAGE, "produces": ["ideas.md"]})

    first, second = board.list_tasks(S)
    assert (first.title, first.body, first.added_by) == (
        "Pull top shorts",
        "This week only.",
        "planner",
    )
    assert (second.title, second.depends_on) == ("Rank them", [first.id])
    assert first.status == second.status == "done"

    planner = script.sessions[0]
    assert planner.output_format == {"type": "json_schema", "schema": PLAN_SCHEMA}
    assert tool_id("claim_task") not in planner.allowed_tools
    assert tool_id("query_graph") in planner.allowed_tools
    assert "Goal: Find 5 ideas." in script.prompts[0] and "ideas.md" in script.prompts[0]
    roles = {a.name: (a.role, a.status) for a in board.list_agents(R)}
    assert roles == {
        "planner": ("planner", "done"),
        WORKER: ("worker", "done"),
        "judge": ("judge", "done"),
    }
    assert [e.tool for e in board.list_log(S) if e.agent == "planner" and e.kind == "tool"] == [
        tool_id("query_graph")
    ]


def test_a_planner_answer_without_tasks_is_retried_then_fails_the_stage(
    board: SqliteStorage, tmp_path: Path
) -> None:
    script = Script([Answer({"tasks": []})], [Say("no json")])
    with pytest.raises(StageError, match="planner failed 2 sessions"):
        _run(_swarm(board, tmp_path, script), tmp_path)
    assert board.list_tasks(S) == []
    errors = [e.detail for e in board.list_log(S) if e.kind == "error"]
    assert errors == [
        "The answer was not usable: the planner returned no tasks",
        "The answer was not usable: expected a JSON object, got NoneType",
    ]


def test_a_fail_adds_gap_tasks_and_the_stage_loops_until_a_pass(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    fail = Answer({"passed": False, "reasons": ["Only 3 ideas."], "gaps": ["Find 2 more ideas"]})
    script = Script(
        [GRAPH, CLAIM, FINISH],
        [fail],
        [CLAIM, FINISH],
        PASS,
    )
    _run(_swarm(board, tmp_path, script), tmp_path)

    v1, v2 = board.list_verdicts(S)
    assert (v1.loop, v1.passed, v1.reasons, v1.gaps) == (
        1,
        False,
        ["Only 3 ideas."],
        ["Find 2 more ideas"],
    )
    assert (v2.loop, v2.passed, v2.gaps) == (2, True, [])
    gap = board.list_tasks(S)[-1]
    assert (gap.title, gap.added_by, gap.status) == ("Find 2 more ideas", "judge", "done")
    # The worker's second round continues its session; each verdict is a fresh judge session.
    assert script.sessions[2].resume == _worker(board).session_id
    assert script.sessions[1].resume is None and script.sessions[3].resume is None
    assert (
        "loop 2 of at most 4" in script.prompts[3]
        and "Find 2 more ideas (done)" in script.prompts[3]
        and "verdict-1.md" in script.prompts[3]
    )

    verdicts = sorted((tmp_path / W / "runs" / R / S / "artifacts").glob("verdict-*.md"))
    assert [p.name for p in verdicts] == ["verdict-1.md", "verdict-2.md"]
    assert (
        "Only 3 ideas." in verdicts[0].read_text()
        and "Find 2 more ideas" in verdicts[0].read_text()
    )
    assert v1.path == f"runs/{R}/{S}/artifacts/verdict-1.md"


def test_the_fourth_failed_verdict_fails_the_stage(board: SqliteStorage, tmp_path: Path) -> None:
    _seed(board)
    fail = Answer({"passed": False, "reasons": ["Still thin."]})
    script = Script([GRAPH, CLAIM, FINISH], [fail], cycle=True)
    with pytest.raises(StageError, match="failed the stage 4 times.*Still thin"):
        _run(_swarm(board, tmp_path, script), tmp_path)
    verdicts = board.list_verdicts(S)
    assert [(v.loop, v.passed) for v in verdicts] == [
        (1, False),
        (2, False),
        (3, False),
        (4, False),
    ]
    # A fail without gaps still leaves work: one gap task per reason. The final verdict fails
    # the stage, so it adds none.
    assert [t.title for t in board.list_tasks(S)].count("Close the gap: Still thin.") == 3
    assert verdicts[-1].gaps == ["Close the gap: Still thin."]
    assert len(script.sessions) == 8  # four rounds of work, four verdicts, no fifth

    with pytest.raises(StageError, match="4 times"):  # a retried stage fails the same way
        _run(_swarm(board, tmp_path, script), tmp_path)
    assert len(script.sessions) == 8


def test_a_pass_projects_the_declared_output_type_with_source_references(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    note = Call(tool_id("write_note"), {"title": "trends", "body": "Hooks win.\n\nChases trend."})
    note_path = f"runs/{R}/{S}/notes/trends.md"
    verdict = {
        "passed": True,
        "reasons": ["Two ideas, ranked."],
        "items": [
            {
                "title": "The chase",
                "body": "A chase in 30 seconds.",
                "rank": 1,
                "fields": {"hook": "Run!", "why": "Chases trend."},
                "sources": [
                    {"note": note_path, "paragraph": 2},
                    {"note": note_path, "paragraph": 9},
                    {"note": "runs/elsewhere.md", "paragraph": 1},
                ],
            },
            {"title": "Hooks", "body": "First second.", "rank": 2, "sources": []},
        ],
    }
    script = Script([GRAPH, CLAIM, note, FINISH], [Answer(verdict)])
    files = DiskFiles(tmp_path)
    swarm = Swarm(board, SdkRuntime(transport=script.transport), files)
    _run(swarm, tmp_path, {**STAGE, "output_type": "list[idea]"})

    assert f"## {note_path}\n[1] {WORKER} None\nHooks win.\n[2] Chases trend." in script.prompts[1]
    assert "items of type idea" in script.prompts[1]
    typed = {name: (type_, fields) for name, type_, fields, _ in files.typed}
    assert typed["idea-the-chase.md"] == (
        "idea",
        {
            "hook": "Run!",
            "why": "Chases trend.",
            "title": "The chase",
            "rank": 1,
            "sources": [f"{note_path}#p2"],
        },
    )
    assert typed["idea-hooks.md"][1]["sources"] == []
    assert typed["verdict-1.md"][0] == "verdict" and typed["verdict-1.md"][1]["passed"] is True
    chase = (tmp_path / W / "runs" / R / S / "artifacts" / "idea-the-chase.md").read_text()
    assert f'{note_path} paragraph 2: "Chases trend."' in chase

    # A retried stage projects the stored verdict again without another judge session.
    _run(swarm, tmp_path, {**STAGE, "output_type": "list[idea]"})
    assert len(script.sessions) == 2
    assert [n for n, *_ in files.typed].count("idea-the-chase.md") == 2


RECIPE = {
    "type": "object",
    "properties": {"steps": {"type": "array", "minItems": 1, "items": {"type": "string"}}},
    "required": ["steps"],
}
"""A type a fixture connector declares (issue 133), to show nothing in it is video."""
COOKED = {**STAGE, "output_type": "recipe", "produces": ["recipe.md"], "output_schema": RECIPE}


def _soup(steps: list[str]) -> Answer:
    item = {"title": "Soup", "body": "Boil, then season.", "rank": 1, "sources": []}
    return Answer(
        {"passed": True, "reasons": ["A recipe."], "items": [{**item, "fields": {"steps": steps}}]}
    )


def test_a_declared_type_is_projected_through_the_judges_structured_output(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    script = Script([GRAPH, CLAIM, FINISH], [_soup(["Boil.", "Season."])])
    files = DiskFiles(tmp_path)
    _run(Swarm(board, SdkRuntime(transport=script.transport), files), tmp_path, COOKED)
    judge = script.sessions[1]
    item = (judge.output_format or {})["schema"]["properties"]["items"]["items"]
    assert item["properties"]["fields"] == RECIPE and "fields" in item["required"]
    assert "exactly as its JSON schema asks" in script.prompts[1]
    assert "word for word from the notes, never summarised" in script.prompts[1]
    recipe = (tmp_path / W / "runs" / R / S / "artifacts" / "recipe.md").read_text()
    assert '"steps": [\n    "Boil.",\n    "Season."\n  ]' in recipe
    assert [(n, t) for n, t, *_ in files.typed] == [
        ("verdict-1.md", "verdict"),
        ("recipe.md", "recipe"),
    ]


def test_a_projection_that_does_not_fit_its_type_fails_the_judge_session(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    script = Script([GRAPH, CLAIM, FINISH], [_soup([])], [_soup([])])
    with pytest.raises(StageError, match="judge failed 2 sessions"):
        _run(_swarm(board, tmp_path, script), tmp_path, COOKED)
    errors = [e.detail for e in board.list_log(S) if e.kind == "error"]
    assert errors and all("item 1 does not fit its type at steps" in e for e in errors)
    assert len(script.sessions) == 3  # the worker, a judge, and the judge that replaced it
    assert not (tmp_path / W / "runs" / R / S / "artifacts" / "recipe.md").exists()


def test_a_worker_that_stops_with_tasks_left_fails_the_stage_unjudged(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    added = Call(tool_id("add_task"), {"title": "Rank the ideas"})
    script = Script([GRAPH, CLAIM, FINISH, added], [])  # sent back once, it closes nothing
    with pytest.raises(StageError, match=r"stopped with 1 task\(s\) not done: Rank the ideas"):
        _run(_swarm(board, tmp_path, script), tmp_path)
    added = board.list_tasks(S)[-1]
    assert added.added_by == WORKER and added.status == "open"
    assert [a.name for a in board.list_agents(R)] == [WORKER]


def test_a_worker_that_closes_a_task_and_stops_with_the_next_ready_is_sent_back(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Seat on Mars revise, 2026-12-02: the worker did both tasks' work under the first, closed
    it and stopped. It is sent back to the board, claims the second and the stage is judged."""
    _seed(board, "Reuse check")
    _seed(board, "Write episode.json")
    script = Script([GRAPH, CLAIM, FINISH], [CLAIM, FINISH], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path)
    assert [t.status for t in board.list_tasks(S)] == ["done", "done"]
    assert len(script.sessions) == 3  # the worker, the worker sent back, the judge


def test_an_unknown_output_type_fails_the_stage(board: SqliteStorage, tmp_path: Path) -> None:
    with pytest.raises(StageError, match="not an output type"):
        _run(_swarm(board, tmp_path, Script()), tmp_path, {**STAGE, "output_type": "list[Idea"})


def test_a_claim_before_any_graph_query_is_denied(board: SqliteStorage, tmp_path: Path) -> None:
    _seed(board)
    script = Script([CLAIM, GRAPH, CLAIM, FINISH], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path)
    denied = [e for e in board.list_log(S) if e.kind == "denied"]
    assert [e.tool for e in denied] == [tool_id("claim_task")]
    assert "Query the graph first" in denied[0].detail
    assert [(o.tool, o.is_error) for o in script.outcomes] == [
        (tool_id("claim_task"), True),
        (tool_id("query_graph"), False),
        (tool_id("claim_task"), False),
        (tool_id("finish_task"), False),
    ]
    assert script.outcomes[0].text == denied[0].detail


def test_the_lists_tools_come_only_with_the_lists_agent_tool(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    read = Call(tool_id("read_list"), {"list": "things"})
    script = Script([GRAPH, read, CLAIM, FINISH], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path)  # a stage without `lists`
    assert _tools(board, "denied") == [tool_id("read_list")]
    assert tool_id("read_list") not in script.sessions[0].allowed_tools

    script = Script([GRAPH, read, CLAIM, FINISH], PASS)
    swarm = _swarm(board, tmp_path, script)
    board.add_task(W, R, "stage_2", "Pitch", added_by=OPERATOR)
    swarm.run_stage(W, R, "stage_2", "pitch", {**STAGE, "tools": ["lists"]}, _world(tmp_path))
    assert tool_id("read_list") in script.sessions[0].allowed_tools
    # No World Lists handed in: the call is allowed and answered with why it cannot be served.
    assert script.outcomes[1].is_error and "no World Lists" in script.outcomes[1].text


def test_tools_outside_the_stage_allowlist_are_denied(board: SqliteStorage, tmp_path: Path) -> None:
    _seed(board)
    world = _world(tmp_path)
    inside = world / "skills" / "verify" / "SKILL.md"
    inside.parent.mkdir(parents=True)
    inside.write_text("---\nname: verify\ndescription: Check facts.\n---\n")
    script = Script(
        [
            Call("Bash", {"command": "rm -rf /"}),
            Call("ToolSearch", {"query": "select:mcp__swarmify__query_graph"}),
            Call("WebSearch", {"query": "shorts"}),
            Call("mcp__fal__run", {"prompt": "a cat"}),
            Call("mcp__youtube__upload", {}),
            Call("Read", {"file_path": str(tmp_path / ".env")}),
            Call("Read", {"file_path": str(inside)}),
            GRAPH,
            CLAIM,
            FINISH,
        ],
        PASS,
    )
    servers: list[list[str]] = []
    runs: list[object] = []

    def connectors(
        world_id: str, names: list[str], packages: dict[str, str], run: object = None
    ) -> dict[str, dict[str, object]]:
        servers.append(names)
        runs.append(run)  # the run and stage its tool servers learn (ADR 0030)
        return {n: {"type": "stdio", "command": n} for n in names}

    stage = {**STAGE, "tools": ["web_search", "graph", "fal"]}  # Agent Tools need no server
    _run(_swarm(board, tmp_path, script, servers=connectors), tmp_path, stage)
    assert _tools(board, "denied") == ["Bash", "mcp__youtube__upload", "Read"]
    assert _tools(board)[:3] == ["WebSearch", "mcp__fal__run", "Read"]
    assert servers == [["fal"]] and set(STAGE_TOOLS) == set(AGENT_TOOLS)
    assert runs == [(R, S)]
    options = script.sessions[0]
    assert options.mcp_servers["fal"] == {"type": "stdio", "command": "fal"}  # type: ignore[index]
    assert "WebSearch" in options.allowed_tools and "mcp__fal__*" in options.allowed_tools
    assert options.permission_mode == "dontAsk"
    judge = script.sessions[1]
    assert "WebSearch" not in judge.allowed_tools and "fal" not in judge.mcp_servers  # type: ignore[operator]
    # CLI mechanics pass whatever the allowlist: denying them left planners with no answer.
    assert all(t in judge.allowed_tools for t in HARNESS)


def test_a_tool_server_that_fails_to_start_has_its_stderr_in_the_stage_log(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    for name, said in (
        ("broken", "Traceback\nsqlite3.OperationalError: attempt to write a readonly database"),
        ("chatty", "listening"),
    ):
        (tmp_path / f"{name}.log").write_text(said + "\n")

    def connectors(
        world_id: str, names: list[str], packages: dict[str, str], run: object = None
    ) -> dict[str, dict[str, object]]:
        return {
            n: {"type": "stdio", "command": n, "stderr": str(tmp_path / f"{n}.log")} for n in names
        }

    script = Script([GRAPH, CLAIM, FINISH], PASS, failed=["broken"])
    stage = {**STAGE, "tools": ["broken", "chatty"]}
    _run(_swarm(board, tmp_path, script, servers=connectors), tmp_path, stage)
    errors = [e for e in board.list_log(S) if e.kind == "error"]
    assert [(e.agent, e.detail) for e in errors] == [
        (
            WORKER,
            "Tool server broken failed to start: Traceback\n"
            "sqlite3.OperationalError: attempt to write a readonly database",
        )
    ]
    # a healthy server's stderr is kept, not logged; the CLI never sees the `stderr` key
    assert not any("chatty" in e.detail for e in board.list_log(S))
    assert script.sessions[0].mcp_servers["chatty"] == {"type": "stdio", "command": "chatty"}  # type: ignore[index]


def test_world_skills_load_as_a_plugin_without_host_settings(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    world = _world(tmp_path)
    for name in ("hooks", "verify"):
        (world / "skills" / name).mkdir(parents=True)
        (world / "skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    script = Script([GRAPH, CLAIM, FINISH], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path)

    options = script.sessions[0]
    assert options.setting_sources == [] and options.plugins == [
        {"type": "local", "path": str(world)}
    ]
    assert _worker(board).skills == [f"{W}:hooks", f"{W}:verify"]  # no host-skill leaked in
    started = board.list_log(S)[0]
    assert started.kind == "session" and f"{W}:hooks, {W}:verify" in started.detail


def test_a_plugin_that_fails_to_load_is_logged_as_an_error(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    swarm = _swarm(board, tmp_path, Script([GRAPH, CLAIM, FINISH], PASS))
    swarm.run_stage(W, R, S, "research", dict(STAGE), tmp_path / "gone")
    first = board.list_log(S)[0]
    assert first.kind == "error"
    assert "does not exist" in first.detail


def test_a_replacement_agent_resumes_the_stored_session(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    script = Script([GRAPH, Die()], [CLAIM, FINISH, Say("Picked up where I left off.")], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path)

    first, second, _ = script.sessions
    assert first.resume is None
    agent = _worker(board)
    assert second.resume == agent.session_id and agent.status == "done"
    details = [e.detail for e in board.list_log(S)]
    assert any("The session died" in d for d in details)
    assert any(f"A replacement resumes session {agent.session_id}" in d for d in details)
    # The graph query of the first session still counts for the replacement's claim.
    assert _tools(board) == [tool_id(t) for t in ("query_graph", "claim_task", "finish_task")]


def test_a_session_that_cannot_be_resumed_is_replaced_by_a_new_one_with_the_progress(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Issue 387: the CLI had no conversation for the stored session id, and the replacement
    retried the same id until the stage failed."""
    _seed(board)
    search = Call("WebSearch", {"query": "top animal shorts"})
    script = Script(
        [GRAPH, search, Die()],
        [Lost()],
        [CLAIM, FINISH, Say("Started over.")],
        PASS,
    )
    _run(_swarm(board, tmp_path, script), tmp_path, {**STAGE, "tools": ["web_search"]})

    first, lost, fresh, _ = script.sessions
    assert first.resume is None and lost.resume is not None and fresh.resume is None
    agent = _worker(board)
    assert agent.status == "done" and agent.session_id != lost.resume
    details = [e.detail for e in board.list_log(S)]
    assert any(f"Session {lost.resume} cannot be resumed" in d for d in details)
    # The new session carries the brief and what the lost one did, from the stage log.
    brief = script.prompts[2]
    assert "Work the whiteboard of stage research" in brief
    assert "WebSearch" in brief and "top animal shorts" in brief
    assert "Find 5 ideas." in fresh.system_prompt  # type: ignore[operator]


def test_the_stage_fails_when_the_replacement_dies_too(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    script = Script([Die()])
    with pytest.raises(StageError, match="worker-1 failed 2 sessions"):
        _run(_swarm(board, tmp_path, script), tmp_path)
    assert len(script.sessions) == 2
    agent = _worker(board)
    assert agent.status == "failed" and script.sessions[1].resume == agent.session_id


def test_a_retried_stage_does_not_plan_work_or_judge_again(
    board: SqliteStorage, tmp_path: Path
) -> None:
    script = Script([Answer({"tasks": [{"title": "One"}]})], [GRAPH, CLAIM, FINISH], PASS)
    swarm = _swarm(board, tmp_path, script)
    _run(swarm, tmp_path)
    _run(swarm, tmp_path)
    assert len(script.sessions) == 3
    assert len(board.list_tasks(S)) == 1 and len(board.list_verdicts(S)) == 1


def test_tool_refusals_reach_the_agent_as_errors(board: SqliteStorage, tmp_path: Path) -> None:
    _seed(board)
    script = Script(
        [
            GRAPH,
            Call(tool_id("finish_task"), {"task_id": "task_nope"}),
            Call(tool_id("write_artifact"), {"name": "../escape.md", "content": "x"}),
            CLAIM,
            CLAIM,
            FINISH,
        ],
        PASS,
    )
    _run(_swarm(board, tmp_path, script), tmp_path)
    errors = [o.text for o in script.outcomes if o.is_error]
    assert errors == [
        "No such task on this whiteboard",
        "not a plain file name",
        "No task is ready to claim. Add one with add_task, or stop.",
    ]
    listed = json.loads(script.outcomes[3].text)
    assert listed["owner"] == WORKER


def test_a_task_of_another_stage_cannot_be_claimed_or_finished(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    foreign = board.add_task(W, "run_OTHER", "stage_OTHER", "Theirs", added_by=OPERATOR).id
    script = Script(
        [
            GRAPH,
            Call(tool_id("claim_task"), {"task_id": foreign}),
            Call(tool_id("heartbeat"), {"task_id": foreign}),
            Call(tool_id("finish_task"), {"task_id": foreign, "note": "hijacked"}),
            CLAIM,
            FINISH,
        ],
        PASS,
    )
    _run(_swarm(board, tmp_path, script), tmp_path)
    assert [o.text for o in script.outcomes if o.is_error] == [
        "No such task on this whiteboard"
    ] * 3
    task = board.get_task(foreign)
    assert task and (task.status, task.owner, task.notes) == ("open", None, [])


def test_the_sdk_builds_the_cli_flags_the_contract_relies_on(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """The real subprocess transport turns our options into these CLI flags."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    _seed(board)
    script = Script([GRAPH, Die()], [CLAIM, FINISH], PASS)
    _run(_swarm(board, tmp_path, script), tmp_path)
    options = replace(script.sessions[1], cli_path="/bin/claude")  # never started
    cmd = SubprocessCLITransport(prompt="", options=options)._build_command()
    assert "--setting-sources=" in cmd
    assert cmd[cmd.index("--plugin-dir") + 1] == str(tmp_path / W)
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert f"--resume={script.sessions[1].resume}" in cmd
    assert "--json-schema" not in cmd
    judge = replace(script.sessions[2], cli_path="/bin/claude")
    cmd = SubprocessCLITransport(prompt="", options=judge)._build_command()
    assert '"passed"' in cmd[cmd.index("--json-schema") + 1]


def test_graph_tools_read_only_the_worlds_the_stage_allows(
    board: SqliteStorage, tmp_path: Path
) -> None:
    market = tmp_path / "market"
    market.mkdir()
    script = Script(
        [
            GRAPH,
            Call(tool_id("god_nodes"), {"world": "market", "top_n": 3}),
            Call(tool_id("get_node"), {"label": "Hooks", "project_path": str(market)}),
            Call(tool_id("graph_stats"), {"world": "secret"}),
            Call(tool_id("query_graph"), {"question": "q", "project_path": str(tmp_path / "x")}),
            Call(tool_id("shortest_path"), {"source": "a", "target": "b", "world": "video"}),
            CLAIM,
            FINISH,
        ],
        PASS,
    )
    _seed(board)
    graphs = DiskGraphs(tmp_path)
    stage = {**STAGE, "graphs": ["market", "video"]}  # video names no world, so it is dropped
    _run(_swarm(board, tmp_path, script, graphs=graphs), tmp_path, stage)

    assert graphs.calls == [
        (W, "query_graph", {"question": "What ideas did we reject?"}),
        ("market", "god_nodes", {"top_n": 3}),
        ("market", "get_node", {"label": "Hooks"}),
    ]
    outcomes = [(o.is_error, o.text.splitlines()[0]) for o in script.outcomes]
    assert outcomes[:3] == [
        (False, f"[world {W}]"),
        (False, "[world Market]"),
        (False, "[world Market]"),
    ]
    for o in script.outcomes[3:6]:
        assert o.is_error and f"Readable: {W}, market." in o.text


def test_pinned_artifacts_are_required_reading_for_the_planner_and_the_worker(
    board: SqliteStorage, tmp_path: Path
) -> None:
    plan = Answer({"tasks": [{"title": "Pull top shorts"}]})
    script = Script([GRAPH, plan], [GRAPH, CLAIM, FINISH], PASS)
    files = DiskFiles(tmp_path)
    files.pins = ["runs/run_0/stage_0/artifacts/brief.md"]
    _run(Swarm(board, SdkRuntime(transport=script.transport), files), tmp_path)  # type: ignore[arg-type]

    pinned = str(tmp_path / W / "runs/run_0/stage_0/artifacts/brief.md")
    planner, worker, judge = script.prompts
    assert "Pinned references, required reading" in planner and pinned in planner
    assert pinned in str(script.sessions[1].system_prompt) and pinned not in worker
    assert "Pinned" not in judge, "the judge judges the stage's own notes"


def test_what_the_world_already_made_is_in_every_prompt_of_an_idea_stage(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """The composition root hands an idea stage the world's made list (Memory's `made`): the
    planner, the workers and the judge all see it, so repeats never depend on the graph."""
    plan = Answer({"tasks": [{"title": "Pull top shorts"}]})
    script = Script([GRAPH, plan], [GRAPH, CLAIM, FINISH], PASS)
    line = "- Contrafreeloading (published 2026-11-04): study: Delgado 2021"
    parked = "- Parked: Card C (2026-11-07): the third one"
    rejected = "- Rejected: Card D: seen it before"
    stage = {**STAGE, "output_type": "list[idea]", "made": [line, parked, rejected]}
    _run(_swarm(board, tmp_path, script), tmp_path, stage)

    planner, _, judge = script.prompts
    for prompt in (planner, str(script.sessions[1].system_prompt), judge):
        assert "Already made in this world" in prompt and line in prompt
        assert parked in prompt and rejected in prompt
        assert "a Parked one may be offered again when it still fits" in prompt
    assert "repeats one of them" in judge and "Never offer a Rejected idea" in judge


def test_the_lines_about_the_worlds_skill_packs_are_in_every_prompt_of_the_stage(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Issue 638: the composition root hands a swarm stage the lines Learning generates about
    the Skill Packs the world pins (`packs`); the planner, the workers and the judge each get
    them as given, so every agent knows where the pack is. The swarm knows nothing of packs."""
    plan = Answer({"tasks": [{"title": "Break it down"}]})
    script = Script([GRAPH, plan], [GRAPH, CLAIM, FINISH], PASS)
    lines = ["The Skill Pack craft v1 is at /data/skill-packs/craft/v1: yours to read."]
    _run(_swarm(board, tmp_path, script), tmp_path, {**STAGE, "packs": lines})

    planner, _, judge = script.prompts
    for prompt in (planner, str(script.sessions[1].system_prompt), judge):
        assert lines[0] in prompt


DOLLAR = {"input_tokens": 250_000}
"""One model step's usage that the adapter prices at $1.00."""


def test_every_tool_call_adds_its_estimate_and_the_result_trues_it_up(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    script = Script([GRAPH, CLAIM, FINISH, Say("Done.")], PASS, cost=3.5, usage=DOLLAR)
    seen: list[float] = []

    def budget(run_id: str) -> str | None:
        seen.append(sum(a.cost_usd for a in board.list_agents(run_id)))
        return None

    _run(_swarm(board, tmp_path, script, budget=budget), tmp_path)
    # Worker: before the session, after each tool call's step, after the result's remainder.
    # Judge: before its session and after its result (an answer calls no tool).
    assert seen == [0.0, 1.0, 2.0, 3.0, 3.5, 3.5, 7.0]
    assert _worker(board).cost_usd == 3.5


def test_a_spent_budget_stops_the_session_and_a_rerun_resumes_it(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    limit = [2.0]

    def budget(run_id: str) -> str | None:
        spent = sum(a.cost_usd for a in board.list_agents(run_id))
        return "The run's budget of $2.00 is spent." if spent >= limit[0] else None

    note = Call(tool_id("write_note"), {"title": "late", "body": "Too late."})
    script = Script(
        [GRAPH, CLAIM, note, FINISH, Say("Done.")],
        [CLAIM, FINISH, Say("Resumed.")],
        PASS,
        cost=0.5,
        usage=DOLLAR,
    )
    swarm = _swarm(board, tmp_path, script, budget=budget)
    with pytest.raises(Stopped, match="budget of \\$2.00 is spent"):
        _run(swarm, tmp_path)
    agent = _worker(board)
    assert agent.status == "working" and agent.cost_usd == 2.0
    assert _tools(board) == [GRAPH.tool]  # the session stopped before the claim ran
    assert board.list_tasks(S)[0].status == "open"
    assert "Stopped: The run's budget" in board.list_log(S)[-1].detail
    with pytest.raises(Stopped):  # still spent: no session starts at all
        _run(swarm, tmp_path)
    assert len(script.sessions) == 1
    assert board.list_log(S)[-1].detail.startswith("Not started: The run's budget")

    limit[0] = 10.0
    _run(swarm, tmp_path)
    assert script.sessions[1].resume == agent.session_id
    agent = _worker(board)
    assert agent.status == "done" and agent.cost_usd == 2.5
    assert len(board.list_verdicts(S)) == 1


def test_a_baseline_stage_is_one_worker_with_no_graph(board: SqliteStorage, tmp_path: Path) -> None:
    script = Script([CLAIM, GRAPH, FINISH, Say("Done.")])
    swarm = _swarm(board, tmp_path, script, graphs=DiskGraphs(tmp_path))
    swarm.run_stage(W, R, S, "research", dict(STAGE), _world(tmp_path), baseline=True)
    claim, graph, finish = script.outcomes
    assert not claim.is_error and not finish.is_error  # no graph query is asked for first
    assert graph.is_error and _tools(board, "denied") == [tool_id("query_graph")]
    (task,) = board.list_tasks(S)
    assert (task.title, task.added_by, task.status) == (STAGE["goal"], WORKER, "done")
    (options,) = script.sessions  # no planner, no judge
    assert not any("graph" in t for t in options.allowed_tools)
    assert "query_graph" not in str(options.system_prompt)
    assert [a.name for a in board.list_agents(R)] == [WORKER]
    assert board.list_verdicts(S) == []


def test_ask_runs_one_read_only_session_with_the_world_skills_and_the_run_budget(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Another context's question (the retro) goes through the same seam as the judge: logged
    under its name, costed, the world's skills loaded, a malformed answer retried once."""
    world = _world(tmp_path)
    skill = world / "skills" / "hooks" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: hooks\ndescription: Hook first.\n---\n")
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    script = Script(
        [Call("Bash", {"command": "ls"}), Answer({"n": "not a number"})],
        [Call(tool_id("query_graph"), {"question": "What recurs?"}), Answer({"n": 2})],
        cost=0.05,
    )
    swarm = _swarm(board, tmp_path, script)

    def parse(output: object) -> int:
        n = output["n"] if isinstance(output, dict) else None
        if not isinstance(n, int):
            raise ValueError("n must be a number")
        return n

    answer = swarm.ask(
        W, R, "stage_retro", "retro", world, "retro", "You are the retro.", "Go.", schema, parse
    )
    assert answer == 2
    first, second = script.sessions
    assert first.system_prompt == "You are the retro." and first.output_format == {
        "type": "json_schema",
        "schema": schema,
    }
    assert first.plugins == [{"type": "local", "path": str(world)}] and first.setting_sources == []
    (agent,) = board.list_agents(R)
    assert second.resume == agent.session_id, "the replacement resumes the unusable session"
    assert (agent.name, agent.role, agent.status, agent.cost_usd) == ("retro", "judge", "done", 0.1)
    assert agent.skills == [f"{W}:hooks"] and agent.stage_id == "stage_retro"
    log = board.list_log("stage_retro")
    assert [e.kind for e in log if e.tool == "Bash"] == ["denied"]
    assert any(e.kind == "error" and "n must be a number" in e.detail for e in log)
    assert any(e.kind == "tool" and e.tool == tool_id("query_graph") for e in log)

    dead = _swarm(board, tmp_path, Script([Die()]))
    with pytest.raises(StageError, match="retro failed 2 sessions"):
        dead.ask(W, R, "stage_r2", "retro", world, "retro", "s", "p", schema, parse)


class _SlowGraphs(DiskGraphs):
    """Each graph call takes 90 seconds, and the API's expiry sweep runs during it."""

    def __init__(self, root: Path, board: SqliteStorage) -> None:
        super().__init__(root)
        self.board = board
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def call(self, folder: Path, tool: str, args: dict[str, object]) -> str:
        self.now += timedelta(seconds=90)
        self.board.expire(self.now)
        return super().call(folder, tool, args)


def test_the_hooks_renew_the_claim_of_a_working_agent(board: SqliteStorage, tmp_path: Path) -> None:
    """The agent never heartbeats itself; its tool calls keep its claim alive for six minutes."""
    task_id = _seed(board)
    graphs = _SlowGraphs(tmp_path, board)
    script = Script([GRAPH, CLAIM, GRAPH, GRAPH, GRAPH, GRAPH, FINISH, Say("Done.")], PASS)
    _run(_swarm(board, tmp_path, script, graphs=graphs, clock=lambda: graphs.now), tmp_path)

    task = board.get_task(task_id)
    assert task and task.status == "done" and task.owner == WORKER
    assert [n.body for n in task.notes] == ["Done."]


def test_a_dead_session_still_loses_its_claim(board: SqliteStorage, tmp_path: Path) -> None:
    task_id = _seed(board)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(StageError):
        _run(_swarm(board, tmp_path, Script([GRAPH, CLAIM, Die()]), clock=lambda: now), tmp_path)
    assert board.expire(now + timedelta(minutes=2)) == []
    (task,) = board.expire(now + timedelta(minutes=2, seconds=1))
    assert task.id == task_id and task.status == "open"


def test_a_shared_skills_files_are_readable_and_a_link_elsewhere_is_not(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """A shared skill is a link into `<data>/skills`; the Read rule resolves before it checks,
    so the shared folder is allowed by name, and any other link out is still refused."""
    _seed(board)
    data = tmp_path / "data"
    world = data / "worlds" / W
    ref = data / "skills/verify/references/notes.md"
    ref.parent.mkdir(parents=True)
    ref.write_text("x")
    (world / "skills").mkdir(parents=True)
    (world / "skills/verify").symlink_to(data / "skills/verify", target_is_directory=True)
    (data / "secret.md").write_text("x")
    (world / "skills/out").symlink_to(data, target_is_directory=True)
    script = Script(
        [
            Call("Read", {"file_path": str(world / "skills/verify/references/notes.md")}),
            Call("Read", {"file_path": str(world / "skills/out/secret.md")}),
            GRAPH,
            CLAIM,
            FINISH,
        ],
        PASS,
    )
    swarm = _swarm(board, data / "worlds", script)
    swarm.run_stage(W, R, S, "research", dict(STAGE), world)
    assert _tools(board, "denied") == ["Read"]
    assert _tools(board)[0] == "Read"


def test_a_pinned_skill_packs_files_are_readable_and_another_version_is_not(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """A pack skill is a link into the pinned install: its reference files and the pack's
    shared files are readable, by the link or by the install's own path; a version the world
    does not pin is not. The same for the planner and the judge as for a worker."""
    data = tmp_path / "data"
    world = data / "worlds" / W
    for version in ("v1", "v2"):
        ref = data / "skill-packs/craft" / version / "shorts/skills/hooks/references/rules.md"
        ref.parent.mkdir(parents=True)
        ref.write_text("x")
        (ref.parents[1] / "SKILL.md").write_text("---\nname: hooks\n---\n")
        (data / "skill-packs/craft" / version / "CONVENTIONS.md").write_text("x")
    v1 = data / "skill-packs/craft/v1"
    (world / "skills").mkdir(parents=True)
    (world / "skills/hooks").symlink_to(v1 / "shorts/skills/hooks", target_is_directory=True)
    # The pin is the marker link Learning's sync leaves, whichever skills are linked in.
    (world / "skill-packs").mkdir()
    (world / "skill-packs/craft").symlink_to(v1, target_is_directory=True)
    reads = [
        Call("Read", {"file_path": str(world / "skills/hooks/references/rules.md")}),
        Call("Read", {"file_path": str(v1 / "CONVENTIONS.md")}),
        Call("Read", {"file_path": str(data / "skill-packs/craft/v2/CONVENTIONS.md")}),
    ]
    script = Script(
        [*reads, Answer({"tasks": [{"title": "Pull top shorts"}]})],
        [*reads, GRAPH, CLAIM, FINISH],
        [*reads, *PASS],
    )
    swarm = _swarm(board, data / "worlds", script)
    swarm.run_stage(W, R, S, "research", dict(STAGE), world)
    log = board.list_log(S)
    for agent in ("planner", WORKER, "judge"):
        mine = [e for e in log if e.agent == agent and e.tool == "Read"]
        kinds = [e.kind for e in mine if e.kind in ("tool", "denied")]
        assert kinds == ["tool", "tool", "denied"], agent
    assert _worker(board).skills == [f"{W}:hooks"]  # and it loads as any world skill


OFFLINE = Die("API Error: Can't reach the API server (EAI_AGAIN)")


def _offline_swarm(
    board: SqliteStorage, tmp_path: Path, script: Script, down: int = 2, limit: float = 6 * 3600
) -> tuple[Swarm, list[list[Waiting]]]:
    """A swarm whose network probe fails `down` times then reaches the API; what the swarm
    reported as waiting at each probe."""
    seen: list[list[Waiting]] = []
    probes = iter([False] * down + [True] * 1000)
    now = [datetime(2026, 11, 11, 16, 24, tzinfo=UTC)]

    def sleep(seconds: float) -> None:
        now[0] += timedelta(seconds=seconds)

    def probe() -> bool:
        seen.append(swarm.waiting())
        board.expire(now[0])  # the API's sweep, minutes into the outage
        return next(probes)

    wait = NetworkWait(limit=limit, probe=probe, sleep=sleep)
    swarm = _swarm(board, tmp_path, script, network=wait, clock=lambda: now[0])
    return swarm, seen


def test_a_session_that_loses_the_network_waits_and_resumes_without_counting_a_failure(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Run run_01M75KPE82TM2FCBCT3DVJBRD6: Wi-Fi dropped, two sessions died with EAI_AGAIN and
    the stage failed though only the network was missing."""
    task_id = _seed(board)
    script = Script([GRAPH, CLAIM, OFFLINE], [OFFLINE], [OFFLINE], [FINISH, Say("Back.")], PASS)
    swarm, seen = _offline_swarm(board, tmp_path, script)
    _run(swarm, tmp_path)

    task = board.get_task(task_id)
    assert task and task.status == "done", "the waiting agent kept its claim through the sweep"
    assert not any("Returned to open" in n.body for n in task.notes)

    agent = _worker(board)
    assert agent.status == "done"
    first, *again, _judge = script.sessions
    assert first.resume is None and all(s.resume == agent.session_id for s in again)
    assert seen and all(w and w[0].agent == WORKER and w[0].run_id == R for w in seen)
    assert "EAI_AGAIN" in seen[0][0].error
    assert swarm.waiting() == [], "no longer waiting once the network is back"
    details = [e.detail for e in board.list_log(S)]
    assert sum("Waiting for the network" in d for d in details) == 3
    assert any("The network is back" in d for d in details)
    assert not any("The session died" in d for d in details)


def test_a_session_failed_with_an_unreachable_api_result_waits_too(
    board: SqliteStorage, tmp_path: Path
) -> None:
    class Unreachable:
        def __init__(self) -> None:
            self.specs: list[SessionSpec] = []

        async def run(self, spec: SessionSpec, hooks: SessionHooks) -> SessionEnd:
            self.specs.append(spec)
            if len(self.specs) <= 3:
                hooks.started(SessionInit("s-1", [], [], "m"))
                return SessionEnd("s-1", 0.0, True, "API Error: Connection error.")
            return SessionEnd("s-1", 0.0, False, "ok", {"passed": True, "reasons": ["ok"]})

    runtime = Unreachable()
    wait = NetworkWait(probe=lambda: True, sleep=lambda _: None)
    swarm = Swarm(board, runtime, DiskFiles(tmp_path), network=wait)  # type: ignore[arg-type]
    world = _world(tmp_path)
    schema = {"type": "object"}
    got = swarm.ask(W, R, "stage_retro", "retro", world, "retro", "s", "p", schema, lambda o: o)
    assert got == {"passed": True, "reasons": ["ok"]}
    assert [s.resume for s in runtime.specs[1:]] == ["s-1"] * 3


def test_the_stage_fails_once_the_network_stays_down_past_the_limit(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    swarm, _ = _offline_swarm(board, tmp_path, Script([OFFLINE]), down=10_000, limit=3600)
    with pytest.raises(StageError, match="network was still down after 1 h"):
        _run(swarm, tmp_path)
    assert _worker(board).status == "failed" and swarm.waiting() == []


def test_a_spent_budget_ends_the_wait_and_stops_the_stage(
    board: SqliteStorage, tmp_path: Path
) -> None:
    _seed(board)
    stop: list[str] = []
    wait = NetworkWait(probe=lambda: False, sleep=lambda _: stop.append("Paused."))
    swarm = _swarm(
        board, tmp_path, Script([OFFLINE]), network=wait, budget=lambda _: stop[0] if stop else None
    )
    with pytest.raises(Stopped, match="Paused."):
        _run(swarm, tmp_path)
    assert swarm.waiting() == []


def test_a_given_item_is_named_first_in_the_prompt() -> None:
    from kriflow_swarm.worker import _prior

    assert _prior([]) == ""
    assert _prior(["s1/artifacts/a.md"]) == "Artifacts of earlier stages: s1/artifacts/a.md."
    said = _prior(["given/item.json", "s1/artifacts/a.md"])
    assert said.endswith("This run was given given/item.json to work on: read it first.")


def test_the_log_keeps_a_transcript_of_words_and_tool_results(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Issue 533: the agent's words, and each allowed call's result, capped, paired to its call
    by the tool use id. A refused call keeps only its refusal."""
    _seed(board)
    long = "x" * 5000
    script = Script(
        [
            Say("I'll check the graph first."),
            GRAPH,
            Call("Bash", {"command": "ls"}),
            CLAIM,
            Call(tool_id("write_note"), {"title": "Long", "body": long}),
            FINISH,
            Say("Done."),
        ],
        PASS,
    )
    _run(_swarm(board, tmp_path, script), tmp_path)

    log = [e for e in board.list_log(S) if e.agent == WORKER]
    assert [e.detail for e in log if e.kind == "text"] == ["I'll check the graph first.", "Done."]
    calls = {e.ref: e for e in log if e.kind == "tool"}
    outputs = [e for e in log if e.kind == "output"]
    assert all(e.ref for e in calls.values())
    assert [calls[o.ref].tool for o in outputs if o.ref] == [
        tool_id("query_graph"),
        tool_id("claim_task"),
        tool_id("write_note"),
        tool_id("finish_task"),
    ]
    graph = outputs[0]
    assert graph.tool == tool_id("query_graph") and graph.input == {
        "chars": len(graph.detail),
        "error": False,
    }
    (denied,) = [e for e in log if e.kind == "denied"]
    assert denied.ref and denied.ref not in {o.ref for o in outputs}
    assert all(len(o.detail) <= 2000 for o in outputs)


def test_a_tool_result_is_kept_as_a_capped_excerpt(board: SqliteStorage, tmp_path: Path) -> None:
    from kriflow_swarm.worker import EXCERPT, _Hooks

    board.agent(W, R, S, WORKER, "worker")
    hooks = _Hooks(board, S, WORKER, ["Read*"], _world(tmp_path))
    hooks.before_tool("Read", {"file_path": str(_world(tmp_path) / "a.md")}, "toolu_1")
    hooks.tool_result("toolu_1", "y" * (EXCERPT + 10), False)
    hooks.tool_result("toolu_2", "an unknown call", False)
    (out,) = [e for e in board.list_log(S) if e.kind == "output"]
    assert out.detail == "y" * EXCERPT and out.input == {"chars": EXCERPT + 10, "error": False}


def _live(swarm: Swarm, tmp_path: Path, board: SqliteStorage, said: str) -> threading.Thread:
    """Run the stage in a thread until the worker has said `said`, so its session is live."""
    failed: list[BaseException] = []

    def run() -> None:
        try:
            _run(swarm, tmp_path)
        except BaseException as exc:
            failed.append(exc)

    thread = threading.Thread(target=run)
    thread.failed = failed  # type: ignore[attr-defined]
    thread.start()
    deadline = time.monotonic() + 10
    while not any(e.kind == "text" and e.detail == said for e in board.list_log(S)):
        assert time.monotonic() < deadline and not failed, failed
        time.sleep(0.02)
    return thread


def _done(thread: threading.Thread) -> None:
    thread.join(15)
    assert not thread.is_alive() and not thread.failed  # type: ignore[attr-defined]


def _messages(board: SqliteStorage) -> list[tuple[str, str, str | None]]:
    return [
        (e.agent, (e.input or {})["state"], (e.input or {}).get("why"))
        for e in board.list_log(S)
        if e.kind == "message"
    ]


def test_a_message_reaches_the_live_session_as_its_next_turn(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Issue 534: a person's Message goes into the running session as its next user turn, and
    the log keeps it queued, then delivered."""
    _seed(board)
    script = Script(
        [Say("Starting."), Hold(), GRAPH, CLAIM, FINISH, Say("Done.")],
        PASS,
        replies=[Say("Got it: nothing older than 30 days.")],
    )
    swarm = _swarm(board, tmp_path, script)
    thread = _live(swarm, tmp_path, board, "Starting.")

    assert swarm.message(R, S, "change_1", "Skip anything older than 30 days.") == [WORKER]
    _done(thread)

    assert f"{FROM_PERSON}Skip anything older than 30 days." in script.prompts
    assert _messages(board) == [(WORKER, "queued", MID_TURN), (WORKER, "delivered", None)]
    said = [e.detail for e in board.list_log(S) if e.kind == "text"]
    assert said[-1] == "Got it: nothing older than 30 days."
    assert _tools(board)[:3] == [GRAPH.tool, CLAIM.tool, FINISH.tool]  # the turn went on
    assert len(script.sessions) == 2  # the worker's one session, then the judge's
    assert _worker(board).status == "done"


def test_stop_and_do_this_instead_interrupts_the_turn(board: SqliteStorage, tmp_path: Path) -> None:
    """With interrupt, the turn stops where it is: what it would have done next never runs,
    and the message's turn does the work instead."""
    _seed(board)
    wrong = Call(tool_id("write_note"), {"title": "blog", "body": "From the blog post."})
    script = Script(
        [Say("Reading the blog post."), Hold(), wrong, GRAPH, CLAIM, FINISH],
        PASS,
        replies=[GRAPH, CLAIM, FINISH, Say("Used the filing instead.")],
    )
    swarm = _swarm(board, tmp_path, script)
    thread = _live(swarm, tmp_path, board, "Reading the blog post.")

    swarm.message(R, S, "change_1", "Use the filing, not the blog post.", WORKER, True)
    _done(thread)

    assert wrong.tool not in _tools(board)
    assert not (tmp_path / W / "runs" / R / S / "notes" / "blog.md").exists()
    assert [e.detail for e in board.list_log(S) if e.kind == "text"][-1] == (
        "Used the filing instead."
    )
    (task,) = board.list_tasks(S)
    assert task.status == "done"
    assert [(e.input or {})["interrupt"] for e in board.list_log(S) if e.kind == "message"] == [
        True,
        True,
    ]


def test_a_queued_message_comes_first_when_the_session_resumes(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """A message for an agent with no live session (between sessions, or after Kriflow
    restarted) waits in its inbox, and the session it resumes reads it first."""
    _seed(board)
    board.agent(W, R, S, WORKER, "worker")
    board.update_agent(S, WORKER, status="working", session_id="session-before-restart")
    board.start_attempt(W, R, S, 0, None)  # the Attempt it was in when Kriflow restarted
    script = Script([GRAPH, CLAIM, FINISH, Say("Done.")], PASS)
    swarm = _swarm(board, tmp_path, script)

    swarm.message(R, S, "change_1", "Use the filing.")
    assert _messages(board) == [(WORKER, "queued", BETWEEN)]
    _run(swarm, tmp_path)

    assert script.sessions[0].resume == "session-before-restart"
    first = script.prompts[0]
    assert first.startswith(f"{FROM_PERSON}Use the filing.\n\n") and "Work the whiteboard" in first
    assert _messages(board) == [(WORKER, "queued", BETWEEN), (WORKER, "delivered", None)]
    assert board.take(S, WORKER) == []  # delivered once


def test_a_message_goes_only_to_agents_still_working(board: SqliteStorage) -> None:
    swarm = Swarm(board, SdkRuntime(), DiskFiles(Path("/nowhere")))
    board.agent(W, R, S, "planner", "planner")
    board.update_agent(S, "planner", status="done")
    with pytest.raises(Refused, match="No agent is working"):
        swarm.message(R, S, "change_1", "Hello.")
    board.agent(W, R, S, WORKER, "worker")
    board.update_agent(S, WORKER, status="working")
    with pytest.raises(Refused, match="planner is not a worker"):
        swarm.message(R, S, "change_1", "Hello.", "planner")
    assert swarm.message(R, S, "change_1", "Hello.") == [WORKER]


def test_while_the_judge_scores_a_message_waits_for_the_workers(board: SqliteStorage) -> None:
    """Everyone working means the workers: with none live (the judge scoring), each worker gets
    it queued for its next session, and the judge gets nothing."""
    swarm = Swarm(board, SdkRuntime(), DiskFiles(Path("/nowhere")))
    for name, role, status in [(WORKER, "worker", "done"), ("judge", "judge", "working")]:
        board.agent(W, R, S, name, role)  # type: ignore[arg-type]
        board.update_agent(S, name, status=status)  # type: ignore[arg-type]
    assert swarm.message(R, S, "change_1", "Hello.") == [WORKER]
    assert _messages(board) == [(WORKER, "queued", BETWEEN)]


def test_a_queued_message_survives_a_session_that_cannot_be_resumed(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Taking the inbox marks it delivered; the session that took it never started, so the
    new session after it must still carry the words."""
    _seed(board)
    board.agent(W, R, S, WORKER, "worker")
    board.update_agent(S, WORKER, status="working", session_id="session-before-restart")
    board.start_attempt(W, R, S, 0, None)  # the Attempt it was in when Kriflow restarted
    script = Script([Lost()], [GRAPH, CLAIM, FINISH, Say("Done.")], PASS)
    swarm = _swarm(board, tmp_path, script)

    swarm.message(R, S, "change_1", "Use the filing.")
    _run(swarm, tmp_path)

    assert script.sessions[0].resume == "session-before-restart"
    assert script.sessions[1].resume is None
    assert script.prompts[1].startswith(f"{FROM_PERSON}Use the filing.\n\n")


def test_a_message_the_attempt_never_took_is_dropped_not_carried_on(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """A message still queued when its Attempt ends reads as not delivered, and a Follow-up's
    new Attempt does not start with it."""
    _seed(board)
    script = Script([GRAPH, CLAIM, FINISH], PASS, [CLAIM, FINISH], PASS)
    swarm = _swarm(board, tmp_path, script)
    assert board.list_attempts(S) == []  # a stage from before Attempts has none, no error
    board.start_attempt(W, R, S, 0, None)
    board.agent(W, R, S, "ghost", "worker")
    swarm.message(R, S, "change_1", "Old words.", names=["ghost"])  # an agent that never runs
    _run(swarm, tmp_path)
    assert ("ghost", "dropped", DROPPED) in _messages(board)

    swarm.message(R, S, "change_2", "Stale words.", names=[WORKER])  # stuck between sessions
    follow = {"kind": "follow_up", "note": "Cut it.", "by": None, "at": "2026-11-21T20:00:00+00:00"}
    swarm.run_stage(
        W, R, S, "research", dict(STAGE), _world(tmp_path), ["Cut it."], 1, cause=follow
    )
    assert "Stale words." not in script.prompts[2]
    assert (WORKER, "dropped", DROPPED) in _messages(board)
    assert board.take(S, WORKER) == []


class _Inbox:
    """Session hooks that hand the session one message, once."""

    def __init__(self, text: str) -> None:
        self.waiting = [(text, False)]

    def started(self, init: SessionInit) -> None: ...
    def said(self, text: str) -> None: ...
    def tool_result(self, ref: str, text: str, is_error: bool) -> None: ...
    def before_tool(self, tool: str, input: dict, ref: str | None = None) -> str | None:  # type: ignore[type-arg]
        return None

    def cost(self, usd: float, tokens: dict[str, int] | None = None) -> str | None:
        return None

    def inbox(self) -> list[tuple[str, bool]]:
        sent, self.waiting = self.waiting, []
        return sent


def test_the_newest_structured_answer_wins_after_a_message() -> None:
    """A message's reply turn corrects the answer: the session ends with the correction."""
    script = Script([Say("Scoring."), Hold(2), Answer({"v": "A"})], replies=[Answer({"v": "B"})])
    spec = SessionSpec("s", "Score it.", Path("."), None, [], [], output_schema={"type": "object"})
    end = asyncio.run(SdkRuntime(transport=script.transport).run(spec, _Inbox("Recount.")))
    assert end.output == {"v": "B"}


def test_the_log_masks_secrets_in_what_an_agent_saw_and_said(
    board: SqliteStorage, tmp_path: Path
) -> None:
    board.agent(W, R, S, WORKER, "worker")
    hooks = _Hooks(board, S, WORKER, [], tmp_path)
    hooks.secrets = {"saved-credential-value"}
    hooks.calls["toolu_1"] = "Bash"
    hooks.tool_result(
        "toolu_1",
        "OPENAI_API_KEY=sk-abcdefghijklmnop1234\nAuthorization: Bearer abc.def.ghi\n"
        "token ghp_abcdefghijklmnopqrstuvwx and saved-credential-value, PATH=/usr/bin",
        False,
    )
    hooks.said("The key is saved-credential-value." + "x" * 20_000)
    out, said = [e.detail for e in board.list_log(S) if e.kind in ("output", "text")]
    for leak in ("sk-abc", "abc.def.ghi", "ghp_abc", "saved-credential-value"):
        assert leak not in out and leak not in said
    assert "OPENAI_API_KEY=[secret]" in out and "PATH=/usr/bin" in out
    assert said.startswith("The key is [secret].") and len(said) <= 8000


def test_a_follow_up_continues_the_session_and_a_rerun_starts_afresh(
    board: SqliteStorage, tmp_path: Path
) -> None:
    """Issue 535: each visit is an Attempt. A Follow-up's worker continues the session of the
    Attempt before, the person's words its next turn; a Rerun's worker starts a new session.
    Each Attempt keeps what it spent, and the artifacts it left once the next one starts."""
    _seed(board)
    script = Script(
        [GRAPH, CLAIM, FINISH], PASS,  # Attempt 1
        [CLAIM, FINISH], PASS,  # Attempt 2, the Follow-up
        [CLAIM, FINISH], PASS,  # Attempt 3, the Rerun
        cost=0.5,
    )  # fmt: skip
    swarm = _swarm(board, tmp_path, script)
    _run(swarm, tmp_path)
    first = _worker(board).session_id
    artifacts = tmp_path / W / "runs" / R / S / "artifacts"
    assert (artifacts / "verdict-1.md").is_file()

    words = "Cut the intro."
    follow = {"kind": "follow_up", "note": words, "by": None, "at": "2026-11-21T20:00:00+00:00"}
    swarm.run_stage(W, R, S, "research", dict(STAGE), _world(tmp_path), [words], 1, cause=follow)
    assert script.sessions[2].resume == first, "the Follow-up continues the session"
    assert script.prompts[2].startswith(f"{FROM_PERSON}{words}")
    assert (artifacts.parent / "attempts" / "1" / "verdict-1.md").is_file()

    again = {**follow, "kind": "rerun", "note": "Start over."}
    swarm.run_stage(
        W, R, S, "research", dict(STAGE), _world(tmp_path), ["Start over."], 2, cause=again
    )
    assert script.sessions[4].resume is None, "a Rerun starts afresh"
    assert FROM_PERSON not in script.prompts[4]

    one, two, three = board.list_attempts(S)
    assert [a.number for a in (one, two, three)] == [1, 2, 3]
    assert one.cause is None and two.cause == follow and three.cause == again
    assert all(a.ended_at for a in (one, two, three))
    assert one.started_at < two.started_at < three.started_at
    assert sum(a.spent_usd for a in (one, two, three)) == pytest.approx(
        sum(a.cost_usd for a in board.list_agents(R))
    )
    assert two.spent_usd > 0

    # A stage retried within the same visit goes on with its Attempt.
    swarm.run_stage(W, R, S, "research", dict(STAGE), _world(tmp_path), ["Start over."], 2)
    assert len(board.list_attempts(S)) == 3
