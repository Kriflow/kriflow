"""The swarmify MCP server: the same actions as the HTTP API, for Claude Code and the planner.

Run over stdio with `uv run kriflow-mcp`. Reads the same `KRIFLOW_DATA_DIR` as the API, so a
world created here appears on the API's event stream.
"""

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from kriflow_api import tasks
from kriflow_api.agents import run_artifacts
from kriflow_api.assistant import Card, Message, RunAssistant, Unanswered, read_run_text, title
from kriflow_api.auth import CALLER
from kriflow_api.lists import entry_view
from kriflow_api.runs import checker, pinner, start_pinned
from kriflow_connectors import Connectors, Logins
from kriflow_connectors.resources import snapshot
from kriflow_memory import Memory
from kriflow_runs import TERMINAL, Illegal, Run, RunChange, RunControl, WorldLists
from kriflow_swarm import OPERATOR, Refused, Storage
from kriflow_swarm import ToolError as AgentToolError
from kriflow_workflows import Invalid, Workflows
from kriflow_worlds import MAX_AGENTS, Worlds


def server(
    worlds: Worlds,
    workflows: Workflows,
    whiteboard: Storage,
    control: RunControl,
    delete: Callable[[str], bool] | None = None,
    memory: Memory | None = None,
    retro: bool = True,
    ask: Callable[[Run, str], Awaitable[Message]] | None = None,
    lists: WorldLists | None = None,
    logins: Logins | None = None,
) -> MCPServer:
    """`control` acts on runs hosted by the API process, and records the runs it starts queued
    for that process to adopt; `delete` is the composition root's world delete
    (`main.world_deleter`), the world's row and folder only when not given. With `retro`, a
    started run ends with the Retro stage, as over HTTP. A fork through `control` re-checks
    its workflow version with this server's pin. `ask` is one turn of a run's Run Assistant,
    served as `ask_run` when given (the API process has the agent runtime it needs).

    A call through an API token (`auth.CALLER`) scoped to one world reaches only that world, its
    workflows and runs, and a Run Change it applies is recorded as made by the token's name."""
    delete = delete or worlds.delete
    root = control.data_dir
    memory = memory or Memory(root / "swarmify.db", root)
    world_lists = lists or WorldLists(root / "swarmify.db")
    pin = control.pin = pinner(workflows)
    control.check = checker(workflows)
    mcp = MCPServer(
        "kriflow",
        instructions="Drive Kriflow: worlds, workflows, runs (start, fork, artifacts, Run"
        " Changes, the Run Assistant), swarm stage whiteboards, the gates runs wait at, and each"
        " world's World Lists of Entries.",
    )

    def scope() -> str | None:
        token = CALLER.get()
        return token.world_id if token else None

    def reach(world_id: str) -> None:
        if (only := scope()) is not None and world_id != only:
            raise ToolError(f"This token reaches only the world {only}.")

    def run_of(run_id: str) -> Run:
        run = control.get(run_id)
        if run is None:
            raise ToolError(f"run not found: {run_id}")
        reach(run.world_id)
        return run

    def workflow_world(workflow_id: str) -> None:
        if (workflow := workflows.get(workflow_id)) is not None:
            reach(workflow.world_id)

    @mcp.tool(
        description="List every Resource (the GPU, a one-seat service) with its Slots, who holds"
        " each (run, top run, stage, package, since in Unix seconds) and who waits for one."
    )
    def resources() -> list[dict[str, Any]]:
        found = snapshot(root / "sandbox" / "resources")
        if scope() is None:
            return found

        def mine(note: dict[str, Any] | None) -> bool:
            run = control.get(str((note or {}).get("run")))
            return run is not None and run.world_id == scope()

        for r in found:  # a world's token sees only its own runs' notes
            r["waiting"] = [w for w in r["waiting"] if mine(w)]
            for slot in r["slots"]:
                slot["holder"] = slot["holder"] if mine(slot["holder"]) else None
        return found

    @mcp.tool(description="Create a world: one long-lived memory with its own folder and stream.")
    def create_world(name: str, purpose: str = "") -> dict[str, Any]:
        if (only := scope()) is not None:
            raise ToolError(f"This token reaches only the world {only}.")
        return asdict(worlds.create(name, purpose))

    @mcp.tool(description="List every world in creation order.")
    def list_worlds() -> list[dict[str, Any]]:
        return [asdict(w) for w in worlds.list_all() if scope() in (None, w.id)]

    if logins is not None:

        @mcp.tool(
            description="List a world's World Logins: name, domains, username, whether it has an"
            " authenticator secret and a saved session, and when it was last used. Never a"
            " password. Logins are added and rotated on the world's Settings page only."
        )
        def list_logins(world_id: str) -> list[dict[str, Any]]:
            reach(world_id)
            return [asdict(x) for x in logins.list_all(world_id)]

    @mcp.tool(description="Get one world by id.")
    def get_world(world_id: str) -> dict[str, Any]:
        reach(world_id)
        world = worlds.get(world_id)
        if world is None:
            raise ValueError(f"world not found: {world_id}")
        return asdict(world)

    @mcp.tool(description="Delete a world, its folder and its rows. Irreversible.")
    def delete_world(world_id: str) -> dict[str, Any]:
        reach(world_id)
        if not delete(world_id):
            raise ValueError(f"world not found: {world_id}")
        return {"deleted": world_id}

    @mcp.tool(
        description="Save workflow YAML. Without workflow_id this creates a workflow at version 1;"
        " with it, a new immutable version. Returns the version, or the violations when refused."
        " A workflow stage with `for_each` is a fan-out stage: one child run of `runs` per item"
        " of an earlier stage's cards, a pick gate's picked cards or a .json list file an"
        " earlier stage produces, at most `max_parallel` (1 to 8, default 2) at once, each given"
        " its item as file `as` (default item.md, item.json for JSON; the child workflow names it"
        " under top-level `given`). Each child's `take` lands in <stage>/artifacts/<item key>/"
        " with an items.json index; when items fail the stage waits at an `items` gate. With"
        " `approve: true` it waits at an `approve_items` gate instead until review_items has"
        " approved every item. With `from_list` (list, status, where, order, take, on_start,"
        " on_finish) its items are the World List Entries the query matches, each claimed for"
        " its child, and `runs_by` ({field, map}) picks each child's workflow from an Entry"
        " field. A gate's `entry` ({approve, send_back, reject}) moves the run's Entry when a"
        " person answers."
    )
    def save_workflow(world_id: str, yaml: str, workflow_id: str | None = None) -> dict[str, Any]:
        reach(world_id)
        if worlds.get(world_id) is None:
            raise ValueError(f"world not found: {world_id}")
        try:
            return asdict(workflows.save(world_id, yaml, workflow_id))
        except Invalid as exc:
            return {"violations": [asdict(v) for v in exc.violations]}
        except KeyError as exc:
            raise ValueError(f"workflow not found in this world: {workflow_id}") from exc

    @mcp.tool(
        description="Check workflow YAML against every rule without saving it. `warnings` save"
        " but likely do not do what was meant: fix them unless they are meant."
    )
    def check_workflow(world_id: str, yaml: str, workflow_id: str | None = None) -> dict[str, Any]:
        reach(world_id)
        draft = workflows.check(world_id, yaml, workflow_id)
        return {
            "violations": [asdict(v) for v in draft.violations],
            "warnings": [asdict(v) for v in draft.warnings],
            "model": asdict(draft.model) if draft.model else None,
        }

    @mcp.tool(
        description="List a world's workflows with their current version numbers. Archived"
        " workflows are left out; with `archived`, they are listed too."
    )
    def list_workflows(world_id: str, archived: bool = False) -> list[dict[str, Any]]:
        reach(world_id)
        return [asdict(w) for w in workflows.list_all(world_id, None if archived else False)]

    @mcp.tool(description="Get a workflow version: its YAML and parsed stages. Latest by default.")
    def get_workflow(workflow_id: str, version: int | None = None) -> dict[str, Any]:
        workflow = workflows.get(workflow_id)
        if workflow is None:
            raise ValueError(f"workflow not found: {workflow_id}")
        reach(workflow.world_id)
        found = workflows.version(workflow_id, version or workflow.current_version)
        if found is None:
            raise ValueError(f"version not found: {workflow_id} v{version}")
        return asdict(found)

    @mcp.tool(
        description="Add a task to a swarm stage's whiteboard to steer the swarm. It starts open;"
        " depends_on names tasks of the same stage that must be done before it can be claimed."
    )
    def add_task(
        run_id: str,
        stage_id: str,
        title: str,
        body: str = "",
        depends_on: list[str] | None = None,
        added_by: str = OPERATOR,
    ) -> dict[str, Any]:
        run_of(run_id)
        try:
            task = tasks.add_task(
                whiteboard,
                control.get,
                run_id,
                stage_id,
                title,
                body=body,
                depends_on=tuple(depends_on or ()),
                added_by=added_by,
            )
        except KeyError as exc:
            raise ValueError(f"stage not found in run {run_id}: {stage_id}") from exc
        except Refused as exc:
            raise ValueError(str(exc)) from exc
        return asdict(task)

    @mcp.tool(description="List the tasks on a swarm stage's whiteboard, oldest first.")
    def list_tasks(run_id: str, stage_id: str) -> list[dict[str, Any]]:
        run_of(run_id)
        try:
            return [asdict(t) for t in tasks.list_tasks(whiteboard, control.get, run_id, stage_id)]
        except KeyError as exc:
            raise ValueError(f"stage not found in run {run_id}: {stage_id}") from exc

    def run_or_fail(action: Callable[[], Any]) -> dict[str, Any]:
        """The run, or the violations when a run start's workflow version fails today's check."""
        try:
            return asdict(action())
        except Invalid as exc:
            return {"violations": [asdict(v) for v in exc.violations]}
        except (KeyError, Illegal) as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool(
        description="Start a run of a workflow version, the current one by default. budget_usd"
        " overrides the workflow's Budget; agents (1 to 8) its workers per swarm stage; baseline"
        " runs every swarm stage with one agent and no graph. The run starts queued; the API"
        " process picks it up within its sweep (15 seconds). A version that fails today's"
        " workflow check is refused with its violations."
    )
    def start_run(
        workflow_id: str,
        version: int | None = None,
        budget_usd: float | None = None,
        agents: int | None = None,
        baseline: bool = False,
    ) -> dict[str, Any]:
        if budget_usd is not None and not budget_usd > 0:
            raise ValueError("budget_usd must be above 0")
        if agents is not None and not 1 <= agents <= MAX_AGENTS:
            raise ValueError(f"agents must be 1 to {MAX_AGENTS}")
        workflow_world(workflow_id)
        return run_or_fail(
            lambda: start_pinned(
                control, pin(workflow_id, version), retro, budget_usd, agents, baseline
            )
        )

    @mcp.tool(
        description="Fork a run: a new run of the same workflow version that copies it, notes"
        " and artifacts included, up to stage `stage` (0-based) and runs on from there. Every"
        " earlier stage must have finished. A version that fails today's workflow check is"
        " refused with its violations. A child run is refused: its Item goes again from its"
        " parent (review_items) instead. With `current`, the stages from `stage` on run as the"
        " workflow's current version has them (a fixed package version, say), keeping the"
        " copied stages' artifacts and gate decisions; refused unless that version's earlier"
        " stages are the run's by name and type. On a workflow with `reuse: true`, `current` is"
        " run_again, making `stage` fresh when it had finished."
    )
    def fork_run(run_id: str, stage: int, current: bool = False) -> dict[str, Any]:
        run_of(run_id)
        return run_or_fail(lambda: control.fork(run_id, stage, current))

    @mcp.tool(
        description="Run a run again: a new run of its workflow's current version with the same"
        " given inputs. Every stage whose result is already stored is Reused (nothing made or"
        " spent) and every gate whose content a person already answered is answered the same"
        " way. `fresh_stage` (a stage name) is made fresh. A workflow without `reuse: true`"
        " forks onto its current version from the first unfinished stage instead. Refused for a"
        " run with no saved workflow or a child whose parent still runs."
    )
    def run_again(run_id: str, fresh_stage: str | None = None) -> dict[str, Any]:
        run_of(run_id)
        token = CALLER.get()
        by = token.name if token else OPERATOR
        return run_or_fail(lambda: control.run_again(run_id, fresh_stage, by))

    @mcp.tool(
        description="List a run's artifacts in stage order, gate decisions included, each with"
        " its path in the world folder (what decide_gate takes as `artifact`), type, title and"
        " body. With `before`, only those of the stages before that index."
    )
    def list_artifacts(run_id: str, before: int | None = None) -> list[dict[str, Any]]:
        return [asdict(a) for a in run_artifacts(memory, run_of(run_id), before)]

    @mcp.tool(
        description="Get a run: its stages with their status and config (Run Changes included),"
        " gate decisions, the Run Changes applied, spend, and `revision`, which"
        " apply_run_change takes."
    )
    def get_run(run_id: str) -> dict[str, Any]:
        return asdict(run_of(run_id))

    @mcp.tool(
        description="Read a text file of a run's folder by its path in the world folder,"
        " `runs/<run>/<stage id>/...`, as list_artifacts lists it."
    )
    def read_run_file(run_id: str, path: str) -> str:
        world = worlds.folder(run_of(run_id).world_id)
        try:
            return read_run_text(world / "runs" / run_id, world, path)
        except AgentToolError as exc:
            raise ToolError(str(exc)) from exc

    def changed(action: Callable[[], Any]) -> dict[str, Any]:
        """A Run Change's answer, or why it was refused, which the client is shown."""
        try:
            return asdict(action())
        except (KeyError, ValueError) as exc:  # Illegal is a ValueError
            raise ToolError(str(exc).strip("'\"")) from exc

    def change_of(kind: str, stage: str, payload: dict[str, Any] | None) -> RunChange:
        return RunChange(kind, stage, payload or {})

    @mcp.tool(
        description="Propose a Run Change, writing nothing. `kind` is stage_edit (`payload` the"
        " stage's new config; a stage that has not started), artifact_edit (`path` of a text"
        " file in the stage's artifacts folder and its new `text`), rerun (`note`), skip (no"
        " payload) or restructure (`stages`, the new list from `stage` on); `stage` is the"
        " target stage's id. Answers the before and after, the violations that would refuse it,"
        " what it costs or forks, and the run's `revision` to apply it with."
    )
    def propose_run_change(
        run_id: str, kind: str, stage: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        run_of(run_id)
        return changed(lambda: control.propose(run_id, change_of(kind, stage, payload)))

    @mcp.tool(
        description="Apply a Run Change as propose_run_change took it, with the `revision` its"
        " proposal answered. Checked again; refused when the run moved on since, naming what"
        " moved. Recorded as made by this token's name. A Restructure, or a change to a run"
        " that has ended, continues as a Fork, which the change names as `fork`."
    )
    def apply_run_change(
        run_id: str, kind: str, stage: str, revision: int, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        run_of(run_id)
        token = CALLER.get()
        by = token.name if token else OPERATOR
        change = change_of(kind, stage, payload)
        return changed(lambda: control.apply(run_id, change, revision, by))

    @mcp.tool(
        description="Ask me again: open a gate a Standing Answer answered (or any answered gate)"
        " for a person, as a Rerun of it; their answer is the one reused from then on. `stage`"
        " is the gate's stage id. On a run that has ended it opens in the Fork named `fork`."
    )
    def ask_again(run_id: str, stage: str) -> dict[str, Any]:
        run_of(run_id)
        token = CALLER.get()
        return changed(lambda: control.ask_again(run_id, stage, token.name if token else OPERATOR))

    @mcp.tool(description="List the Run Changes applied to a run, oldest first, with who and when.")
    def list_run_changes(run_id: str) -> list[dict[str, Any]]:
        return [asdict(c) for c in run_of(run_id).changes]

    if ask is not None:
        answer = ask

        @mcp.tool(
            description="Ask a run's Run Assistant one question or for a change, in plain words."
            " It reads the run and answers with its sources and any Run Changes it proposes;"
            " it never applies one (apply_run_change does, with the proposal's revision)."
        )
        async def ask_run(run_id: str, message: str) -> dict[str, Any]:
            if not message.strip():
                raise ToolError("message is empty")
            try:
                return (await answer(run_of(run_id), message)).model_dump(mode="json")
            except Unanswered as exc:
                raise ToolError(f"The assistant did not answer: {exc}") from exc

    def listed[T](world_id: str, act: Callable[[], T]) -> T:
        """A World List call, its refusal shown to the client."""
        reach(world_id)
        if worlds.get(world_id) is None:
            raise ToolError(f"world not found: {world_id}")
        try:
            return act()
        except KeyError as exc:
            raise ToolError(str(exc).strip("'\"")) from exc
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    def who() -> str:
        token = CALLER.get()
        return token.name if token else OPERATOR

    @mcp.tool(
        description="List a world's World Lists with their statuses, done, rejected, review,"
        " published, working, parked and max_failures."
    )
    def list_lists(world_id: str) -> list[dict[str, Any]]:
        return listed(world_id, lambda: [asdict(w) for w in world_lists.lists(world_id)])

    @mcp.tool(
        description="Declare a World List of a world, or declare it again: its `statuses` in"
        " order (the first is where an added Entry starts), and which of them count as `done`"
        " and `rejected`, in which Entries wait for a person (`review`: Needs you says so"
        " while any do), and `published`, where an Entry goes when the run holding it"
        " publishes. `working` statuses (like making) only show while a run works on an Entry,"
        " never stored. `parked` is where an Entry goes once `max_failures` runs (2 by"
        " default) failed it; it defaults to a status named parked. Refused when a status some"
        " Entry is in would go."
    )
    def declare_list(
        world_id: str,
        name: str,
        statuses: list[str],
        done: list[str] | None = None,
        rejected: list[str] | None = None,
        review: list[str] | None = None,
        published: str | None = None,
        working: list[str] | None = None,
        parked: str | None = None,
        max_failures: int = 2,
    ) -> dict[str, Any]:
        return listed(
            world_id,
            lambda: asdict(
                world_lists.declare(
                    world_id,
                    name,
                    statuses,
                    done,
                    rejected,
                    who(),
                    review,
                    published,
                    working,
                    parked,
                    max_failures,
                )  # fmt: skip
            ),
        )

    @mcp.tool(
        description="Read a World List's Entries: any of `status`, fields equal to `fields`,"
        " by `order` (score, time or a numeric field; a leading - for descending, default"
        " -score), at most `limit`."
    )
    def read_list(
        world_id: str,
        list: str,
        status: list[str] | None = None,
        fields: dict[str, Any] | None = None,
        order: str = "-score",
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        found = listed(
            world_id,
            lambda: world_lists.read(
                world_id, list, status=status, where=fields, order=order, limit=limit
            ),
        )
        return [asdict(e) for e in found]

    @mcp.tool(description="Get one Entry of a World List with its history (who, when, why).")
    def get_entry(world_id: str, list: str, key: str) -> dict[str, Any]:
        return listed(world_id, lambda: entry_view(world_lists, world_id, list, key))

    @mcp.tool(
        description="Add an Entry to a World List: a `key` unique in the list, a `title`, and"
        " optionally a `status` (else the list's first), `score`, small `fields` and `file` (a"
        " path in the world folder). A key already there returns that Entry unchanged, with"
        " `added` false."
    )
    def add_entry(
        world_id: str,
        list: str,
        key: str,
        title: str,
        status: str | None = None,
        score: float | None = None,
        fields: dict[str, Any] | None = None,
        file: str | None = None,
    ) -> dict[str, Any]:
        entry, added = listed(
            world_id,
            lambda: world_lists.add(
                world_id,
                list,
                key,
                title,
                status=status,
                score=score,
                fields=fields,
                file=file,
                by=who(),
            ),  # fmt: skip
        )
        return {**asdict(entry), "added": added}

    @mcp.tool(
        description="Move Entries of a World List (`keys`, one or several) to a declared"
        " `status`, with a `note` kept in their history. All or none."
    )
    def set_entry_status(
        world_id: str, list: str, keys: list[str], status: str, note: str = ""
    ) -> list[dict[str, Any]]:
        moved = listed(
            world_id,
            lambda: world_lists.set_status(world_id, list, keys, status, note=note, by=who()),
        )
        return [asdict(e) for e in moved]

    @mcp.tool(
        description="Set an Entry's `fields` (merged; a null removes one) and optionally its"
        " `score`, with a `note` kept in its history."
    )
    def set_entry_fields(
        world_id: str,
        list: str,
        key: str,
        fields: dict[str, Any] | None = None,
        score: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        return listed(
            world_id,
            lambda: asdict(
                world_lists.set_fields(
                    world_id, list, key, fields or {}, score=score, note=note, by=who()
                )
            ),
        )

    @mcp.tool(
        description="Delete an Entry of a World List. Refused while a run that has not ended"
        " holds it."
    )
    def delete_entry(world_id: str, list: str, key: str) -> dict[str, Any]:
        listed(world_id, lambda: world_lists.delete_entry(world_id, list, key, by=who()))
        return {"deleted": key}

    @mcp.tool(description="List every open gate across all worlds and runs, newest first.")
    def list_gates() -> list[dict[str, Any]]:
        return [asdict(g) for g in control.gates() if scope() in (None, g.world_id)]

    @mcp.tool(
        description="Answer the gate a run waits at. A pick gate needs `choice` or `artifact`,"
        " the chosen artifact's path in the world folder, `runs/<run>/<stage id>/artifacts/<name>`"
        " as the API's `GET /api/runs/{run_id}/artifacts` lists it (the choice then takes its"
        " title); a pick gate whose `picks` is above one takes `artifacts`, up to that many"
        " card paths in pick order; any pick may take `rejects`, [{artifact, reason}], offered"
        " cards the operator rejects (the rest it offered are Parked);"
        " an approve gate may name `send_back_to`, an earlier stage that runs again"
        " with `note` in its context (at most twice per run); a confirm gate takes neither;"
        " a fan-out stage's `items` gate takes choice `retry` (the failed items run again) or"
        " `continue` (finish without them); an `approve_items` gate is answered with"
        " review_items. Writes a decision artifact."
    )
    def decide_gate(
        run_id: str,
        choice: str | None = None,
        note: str = "",
        send_back_to: str | None = None,
        artifact: str | None = None,
        artifacts: list[str] | None = None,
        rejects: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        run_of(run_id)
        return run_or_fail(
            lambda: control.decide(
                run_id,
                choice,
                note,
                send_back_to,
                artifact=artifact,
                artifacts=artifacts,
                rejects=rejects,
            )  # fmt: skip
        )

    @mcp.tool(
        description="Review the Items of a run's fan-out stage that has `approve: true`, at its"
        " `approve_items` gate or while some still run. `approve` lists Item keys to approve;"
        " `send_back` maps Item keys to a note: that Item's child run is forked from its first"
        " unfinished stage (its first when it finished), or the stage `from_stage` names for"
        " it, with the note as that stage's send-back note, and its new output replaces the old."
        " Each Item's files are under <stage>/artifacts/<item key>/. The stage finishes once"
        " every Item is approved."
    )
    def review_items(
        run_id: str,
        approve: list[str] | None = None,
        send_back: dict[str, str] | None = None,
        from_stage: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        run_of(run_id)
        token = CALLER.get()
        by = token.name if token else OPERATOR
        return run_or_fail(lambda: control.review_items(run_id, approve, send_back, by, from_stage))

    @mcp.tool(
        description="Set a run's Budget in US dollars, the total, not an increment. It covers the"
        " run and its child runs and must be above what they spent. A run stopped at a budget"
        " gate goes on; to refuse more money, abort the run instead."
    )
    def set_budget(run_id: str, budget_usd: float) -> dict[str, Any]:
        run_of(run_id)
        return run_or_fail(lambda: control.set_budget(run_id, budget_usd))

    @mcp.tool(description="Pause a run: at once at a gate, otherwise after the current stage.")
    def pause_run(run_id: str) -> dict[str, Any]:
        run_of(run_id)
        return run_or_fail(lambda: control.pause(run_id))

    @mcp.tool(description="Resume a paused run.")
    def resume_run(run_id: str) -> dict[str, Any]:
        run_of(run_id)
        return run_or_fail(lambda: control.resume(run_id))

    @mcp.tool(description="Abort a run and every child run it started.")
    def abort_run(run_id: str) -> dict[str, Any]:
        run_of(run_id)
        return run_or_fail(lambda: control.abort(run_id))

    return mcp


ASSISTANT = "run_assistant"
"""The Capability of a Remote Approval connector that forwards replies to the Run Assistant."""


def approvals_server(control: RunControl, asker: RunAssistant, registry: Connectors) -> MCPServer:
    """The part of the MCP server a Remote Approval connector reaches with the token the core
    provisions for it (scope `remote_approvals`, at `/mcp/remote_approvals`): answering a gate,
    nothing else. The answer resolves exactly as one in the web UI; the first answer wins. A
    connector that also offers the `run_assistant` Capability, enabled in the run's world,
    forwards replies to the run's assistant and applies or dismisses its proposals."""
    mcp = MCPServer(
        "kriflow-remote-approvals",
        instructions="Answer a gate Kriflow posted to you, as the person who answered it.",
    )

    @mcp.tool(
        description="Answer the gate a posted message is for: `run_id`, `stage_index` and `visit`"
        ' as the gate carried them, and `by`, who answered, as a person reads it ("anuj in'
        ' chat"). Then the `decide` of the answer chosen: a pick names `artifact`, an approve'
        " may name `send_back_to`. Refused once the gate was answered anywhere, or has moved on."
    )
    def decide_gate(
        run_id: str,
        stage_index: int,
        visit: int,
        by: str,
        choice: str | None = None,
        artifact: str | None = None,
        send_back_to: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        try:
            run = control.decide(
                run_id,
                choice,
                note,
                send_back_to,
                artifact=artifact,
                gate=(stage_index, visit),
                by=by.strip()[:100] or None,
                person=True,  # a Remote Approval's answer is a person's
            )
        except (KeyError, ValueError) as exc:  # Illegal is a ValueError
            raise ToolError(str(exc).strip("'\"")) from exc
        return {"run_id": run.id, "status": run.status}

    def assisted(run_id: str) -> Run:
        run = control.get(run_id)
        if run is None:
            raise ToolError("run not found")
        offered = (
            c.manifest.get("capabilities", []) for c in registry.remote_approvers(run.world_id)
        )
        if not any(ASSISTANT in capabilities for capabilities in offered):
            raise ToolError(f"no connector of this world offers the {ASSISTANT} Capability")
        return run

    def proposal_or_fail(act: Callable[[], Card]) -> dict[str, Any]:
        try:
            card = act()
        except (KeyError, ValueError) as exc:  # Illegal is a ValueError
            raise ToolError(str(exc).strip("'\"")) from exc
        return {"id": card.id, "state": card.state}

    @mcp.tool(
        description="Ask a run's Run Assistant, as a reply in a posted gate's thread: `run_id`"
        " as the gate carried it and the `message`. Answers its `reply` and its `proposals`,"
        " each an `id`, a `title`, the `violations` that would refuse it and what applying it"
        " costs: `in_place` false when it continues as a Fork from `fork_from`, `ends` when"
        " that ends this run (it is still live), a Rerun's `resets` at `cost_usd` of the"
        " `budget_left_usd`, and `read_by`, the stages that already read the file an Artifact"
        " Edit changes."
    )
    async def ask_run(run_id: str, message: str) -> dict[str, Any]:
        run = assisted(run_id)
        if not message.strip():
            raise ToolError("ask in words")
        try:
            said = await asker.ask(run, message[:20_000])
        except Unanswered as exc:
            raise ToolError(f"The assistant did not answer: {exc}") from exc
        proposals = [
            {
                "id": c.id,
                "title": title(p),
                "violations": p.violations,
                "in_place": p.in_place,
                "fork_from": p.fork_from,
                "ends": not p.in_place and run.status not in TERMINAL,
                "resets": list(p.before) if p.change.kind == "rerun" else [],
                "cost_usd": p.cost_usd,
                "budget_left_usd": p.budget_left_usd,
                "read_by": p.read_by,
            }
            for c in said.proposals
            for p in [c.proposal]
        ]
        return {"reply": said.text, "proposals": proposals}

    @mcp.tool(
        description="Apply a proposal the run's assistant made, with its revision, as `by`, who"
        ' pressed Apply ("chat:anuj"). Refused once the run moved on, or by the check.'
    )
    def apply_proposal(run_id: str, proposal_id: str, by: str) -> dict[str, Any]:
        assisted(run_id)
        if not by.strip():
            raise ToolError("say who pressed Apply")
        return proposal_or_fail(lambda: asker.apply(run_id, proposal_id, by.strip()[:100]))

    @mcp.tool(description="Not now: dismiss a proposal the run's assistant made.")
    def dismiss_proposal(run_id: str, proposal_id: str) -> dict[str, Any]:
        assisted(run_id)
        return proposal_or_fail(lambda: asker.dismiss(run_id, proposal_id))

    return mcp


def stdio_server(root: Path, control: RunControl) -> MCPServer:
    """The server `kriflow-mcp` runs over `root`, deleting worlds as the API does."""
    from kriflow_api.main import (
        connector_service,
        learning_service,
        notification_service,
        task_board,
        workflow_service,
        world_deleter,
        world_lists,
        world_service,
    )

    worlds, registry, whiteboard = world_service(root), connector_service(root), task_board(root)
    workflows = workflow_service(root, registry, control)
    delete = world_deleter(
        worlds,
        workflows,
        control,
        registry,
        whiteboard,
        notification_service(root),
        learning_service(root),
        world_lists(root),
    )
    return server(worlds, workflows, whiteboard, control, delete, logins=registry.logins)


def main() -> None:
    from kriflow_api.main import data_dir, run_control

    root = data_dir()
    stdio_server(root, run_control(root)).run("stdio")
