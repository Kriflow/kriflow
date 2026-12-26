"""Acting on a run from outside its workflow: decide at a gate, pause, resume, abort, and
propose and apply Run Changes (ADR 0027).

Any process may act. Messages reach the run's DBOS workflow, the single writer of run state,
through a DBOSClient on the shared system database, so the MCP server works without launching
DBOS. A queued run has no workflow thread yet, and a stranded one has no workflow that will
ever read its messages (ADR 0034), so abort cancels its workflow and writes the terminal state
here. The decision artifact is written here too, before the message
is sent, so the record exists even if the run has moved on by the time the message lands.
"""

import json
import logging
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dbos import DBOSClient
from sqlalchemy.exc import OperationalError

from kriflow_kernel import Event, new_id
from kriflow_runs import budget
from kriflow_runs.lists import WorldLists
from kriflow_runs.machine import (
    MAX_SEND_BACKS,
    TERMINAL,
    Aborted,
    GateAnswered,
    Illegal,
    ItemsRetried,
    MonthSpent,
    Paused,
    Rerun,
    Resumed,
    RunEvent,
    RunState,
    SentBack,
    Skip,
    rerun_again,
    rerun_from,
    transition,
)
from kriflow_runs.model import (
    AGAIN,
    POSTED,
    POSTED_CHOICES,
    RERUNS,
    SETUP,
    AppliedChange,
    ChangeProposal,
    Decision,
    Gate,
    Item,
    ItemView,
    Pinned,
    PublishPreview,
    Run,
    RunChange,
    RunLink,
    RunStageView,
    StageDef,
    connector_gate,
    fans,
)
from kriflow_runs.ports import Notifier, Storage
from kriflow_runs.results import REWRITE_BYTES, Results, rewrite, run_folder, stage_folder

log = logging.getLogger(__name__)
NOTHING_TO_SPEND = "nothing to spend"
"""Why a confirm gate answered itself: every stage after it up to the next gate is Reused."""
CONTROL_TOPIC = "control"
WAKE = {"swarmify": "wake"}
Spend = Callable[[list[str]], float]
"""The estimated agent cost of the given runs, summed. The composition root reads it from the
Swarm context, whose agents carry the cost."""


Pin = Callable[..., Pinned]
"""(workflow id, version number or None for the current one) to that version as Runs starts it.
Raises KeyError for an unknown workflow or version and ValueError when the version fails today's
workflow check, so every run start of a version refuses one that breaks a rule now."""

Monthly = Callable[[str], float | None]
"""(world id) to the world's Monthly Budget, None for no ceiling. The composition root reads
it from the Worlds context."""


class OverBudget(Exception):
    """Raised by a stage call when the stop check stopped its agents: the run's Budget is spent
    (the stage waits at a budget gate instead of failing) or a pause or abort came mid-stage."""


def no_spend(_run_ids: list[str]) -> float:
    return 0.0


APP_NAME = "swarmify"
"""The DBOS application: the API process launches it; the client acts on its behalf."""
APP_VERSION = "6"
"""The DBOS application version of every run workflow. Never changes (ADR 0034): DBOS recovers and
dequeues only the workflows of the running version, so a new one would strand runs in flight. A
change to a workflow's steps goes through `DBOS.patch` instead, and `Runner.launch` adopts any
workflow still left under another version. A workflow with no version (NULL) DBOS recovers and
dequeues under any version, so it is never adopted and never stranded for its version."""
SCHEDULE_PREFIX = "wf-"
SCHEDULED_WORKFLOW = "swarmify.scheduled"
"""The DBOS workflow a schedule fires (registered in `runner`); it starts a run of the
workflow named in the schedule's context."""

Previews = Callable[[Run, StageDef, dict[str, Any]], PublishPreview | None]
"""What a stage of a run will publish, with the person's edits at the gate (by field key) over
its own values, or None when it does not publish. Runs cannot tell a publish connector from
another; the Connectors registry can, through the composition root."""


def no_previews(_run: Run, _stage: StageDef, _edits: dict[str, Any]) -> PublishPreview | None:
    return None


Check = Callable[[Run, list[StageDef]], tuple[list[str], list[StageDef]]]
"""(run, its whole stage list with a Run Change in it) to the violations of the workflow check
at the run's pinned package versions, every rule a workflow save meets, and the stages as the
check parsed them, defaults filled in, in the same places. Runs cannot read the rules; the
composition root checks the list as a workflow model through Workflows."""


def no_check(_run: Run, stages: list[StageDef]) -> tuple[list[str], list[StageDef]]:
    return [], stages


TextCheck = Callable[[Run, str, str, str], list[str]]
"""(run, a file's name, its text before, its new text) to why an Artifact Edit of it would be
refused: JSON or YAML that no longer parses, a markdown artifact that drops or changes the type
its frontmatter declared or no longer fits that type at the run's pinned package versions.
Runs cannot read the types; the composition root asks the Connectors registry."""


def no_text_check(_run: Run, _name: str, _old: str, _text: str) -> list[str]:
    return []


ITEMS_CHOICES = ("retry", "continue")
"""The answers of a fan-out stage's `items` gate: start the failed Items again, or finish
without them (ADR 0031). Abort ends the run as at any gate."""

TEXT = (".md", ".markdown", ".json", ".yaml", ".yml", ".txt")
"""The files an Artifact Edit rewrites in place; a Rerun remakes the rest (ADR 0027)."""


Offered = Callable[[Run, int], list[str]]
"""The cards the pick gate at an index of a run offers, as paths in the world folder, best ranked
first. Runs cannot read Memory; the composition root hands it this."""
StageSpend = Callable[[str], dict[str, float]]
"""A run's id to its agents' estimated cost by stage id, for what a Rerun will cost again."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def queue_name(world_id: str) -> str:
    """The world's DBOS queue of runs. Unbounded: the run cap is on `slot_queue` (#486)."""
    return f"runs:{world_id}"


def slot_queue(world_id: str) -> str:
    """The world's DBOS queue of stages at work, which caps how many run at once: a run waiting
    at a gate, paused or on a child run holds no slot (#486)."""
    return f"slots:{world_id}"


def copy_run_files(
    data_dir: Path, source: Run, run: Run, index: int, older: tuple[Run, ...] = ()
) -> None:
    """Copy the source run's folder into its fork's, leaving out the folders of the stages at
    or past `index`. Each copied stage folder (its notes, artifacts and decision) is renamed to
    the fork's stage id so it reads back under it (files are memory, ADR 0001). A copied file
    that names the source run's folder, or one of the runs `older` it was forked from, by its
    ids (an absolute path an agent wrote) is rewritten to name the fork's own: a stage that
    reads only its own run's folder (a connector's sandbox) finds it there."""
    src, dst = run_folder(data_dir, source), run_folder(data_dir, run)
    if not src.is_dir():
        return
    renamed = {s.id: run.stages[s.index].id for s in source.stages[:index]}
    skip = {source.stages[i].id for i in range(index, len(source.stages))}
    dst.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        if child.name in skip:
            continue
        target = dst / renamed.get(child.name, child.name)
        if child.is_dir():
            shutil.copytree(child, target, dirs_exist_ok=True)
        else:
            shutil.copyfile(child, target)
    ids: dict[bytes, bytes] = {}
    for line in (source, *older):
        ids[line.id.encode()] = run.id.encode()
        for old, new in zip(line.stages, run.stages, strict=False):
            ids[old.id.encode()] = new.id.encode()
    for file in dst.rglob("*"):
        if not file.is_file() or file.is_symlink() or file.stat().st_size > REWRITE_BYTES:
            continue
        data = file.read_bytes()
        moved = rewrite(data, list(ids.items()))
        if moved != data:
            file.write_bytes(moved)


def with_sidecar(path: Path) -> list[Path]:
    """The file and its markdown sidecar, named either way round, when both exist."""
    name = path.name[:-3] if path.suffix == ".md" else path.name + ".md"
    return [path, path.with_name(name)] if name and path.with_name(name).exists() else [path]


def state_of(run: Run) -> RunState:
    return RunState(
        run.status, tuple(s.status for s in run.stages), run.send_backs, run.over_budget
    )


def kinds_of(run: Run) -> tuple[str, ...]:
    return tuple(s.type for s in run.stages)


def ended_event(run: Run) -> Event:
    return Event.new(
        "run.ended",
        world_id=run.world_id,
        run_id=run.id,
        payload={"run_id": run.id, "name": run.name, "status": run.status},
    )


class RunControl:
    def __init__(
        self,
        storage: Storage,
        system_db: Path,
        data_dir: Path,
        notifier: Notifier,
        previews: Previews = no_previews,
        spend: Spend = no_spend,
        monthly: Monthly = lambda _world_id: None,
    ) -> None:
        self.storage = storage
        self.monthly = monthly
        self.system_db = system_db
        self.data_dir = data_dir
        self.notifier = notifier
        self.previews = previews
        self.spend = spend
        self._client: DBOSClient | None = None
        self.pin: Pin | None = None
        """Set by the composition root; a fork of a workflow run re-checks its version with it."""
        self.check: Check = no_check
        """Set by the composition root; every Run Change is checked with it."""
        self.check_text: TextCheck = no_text_check
        """Set by the composition root; every Artifact Edit's new text is checked with it."""
        self.offered: Offered = lambda _run, _index: []
        """Set by the composition root; a pick gate parks the cards it offered and nobody
        picked, and refuses a card it did not offer."""
        self.paid: Callable[[Run, StageDef], bool] = lambda _run, _stage: False
        """Set by the composition root: whether a stage calls a tool its package marks `paid`.
        A check run's such stage that misses the Result Store fails instead of paying."""
        self.stage_spend: StageSpend = lambda _run_id: {}
        """Set by the composition root; a Rerun's proposal estimates its cost with it."""
        self.lists: WorldLists | None = None
        """Set by the composition root; a person's gate answer moves the Entries the run holds
        with it, and a fan-out stage with `from_list` reads and claims its Items there."""
        self.results = Results(storage, data_dir)
        """The worlds' Result Stores and Standing Answers (ADR 0038); the composition root sets
        its `facts`."""

    def start(
        self,
        world_id: str,
        workflow_id: str | None,
        version: int | None,
        name: str,
        stages: list[StageDef],
        parent_run_id: str | None = None,
        budget_usd: float | None = None,
        baseline: bool = False,
        workflow_budget_usd: float | None = None,
        budget_warn_usd: float | None = None,
        workflow_budget_warn_usd: float | None = None,
    ) -> Run:
        """Record a queued run pinned to `version` and enqueue it. Its Budget follows
        `budget_for`: `budget_usd` typed at the start, else the workflow's
        `workflow_budget_usd`; its warn amount is `budget_warn_usd`, else the workflow's. Raises
        ValueError when the typed warn amount is not below that Budget. `baseline` runs every
        swarm stage with one agent and no graph. An Ad Hoc Run has no workflow: `workflow_id`
        and `version` are None."""
        asked = budget_usd or workflow_budget_usd or budget.DEFAULT_USD
        if budget_warn_usd is not None and budget_warn_usd >= asked:
            raise ValueError(f"budget_warn_usd must be below the budget of ${asked:.2f}")
        budget_usd = self.budget_for(world_id, budget_usd, workflow_budget_usd, parent_run_id)
        now = datetime.now(UTC).isoformat()
        run = Run(
            new_id("run"), world_id, workflow_id, version, name, "queued", now, now, [],
            parent_run_id=parent_run_id, budget_usd=budget_usd, baseline=baseline,
            budget_warn_usd=budget_warn_usd or workflow_budget_warn_usd,
        )  # fmt: skip
        run = self.storage.add_run(run, stages)
        self._enqueue(run)
        return run

    def budget_for(
        self,
        world_id: str,
        explicit: float | None = None,
        workflow: float | None = None,
        parent_run_id: str | None = None,
    ) -> float | None:
        """The one budget rule for every way a run starts (start, ad hoc, fork, promote,
        schedule, child): `budget.rule` under the world's Monthly Budget this month. Raises
        MonthSpent when nothing is left. A child run gets None: it spends the Budget of the top
        run of its family (ADR 0013)."""
        if parent_run_id is not None:
            return None
        month = datetime.now(UTC).strftime("%Y-%m")
        try:
            return budget.rule(
                explicit,
                workflow,
                self.monthly(world_id),
                self.storage.spent_in_month(world_id, month),
            )
        except ValueError as exc:
            raise MonthSpent(str(exc)) from exc

    def fork(self, run_id: str, index: int, current: bool = False) -> Run:
        """Start a Fork: a new run of the same workflow version that copies `run_id` (rows and
        files) up to stage `index` and runs on from there. With `current` the stages from
        `index` on are the workflow's current version's (its package versions included), so a
        fix saved since reaches a run whose gate answers and paid work are kept; refused unless
        that version's stages before `index` are the run's by name and type. Raises KeyError
        for an unknown run, ValueError for an index outside the run and Illegal when a stage
        before `index` has not finished, or the run is a child, whose Fork the parent would
        never see (issue 649): its Item goes again from the parent instead."""
        source = self.storage.get_run(run_id)
        if source is None:
            raise KeyError(f"run not found: {run_id}")
        if problem := self._family(source):
            raise Illegal(problem)
        if not 0 <= index < len(source.stages):
            raise ValueError(f"stage {index} is not one of the run's {len(source.stages)} stages")
        unfinished = [s for s in source.stages[:index] if s.status not in ("done", "skipped")]
        if unfinished:
            raise Illegal(
                f"stage {unfinished[0].name} has not finished, so the run cannot fork from"
                f" {source.stages[index].name}"
            )
        fork, stages = self._new_fork(source), None
        if current and source.workflow_id is not None and self.pin is not None:
            pinned = self.pin(source.workflow_id)  # today's check, or raises
            if reuses(pinned.stages):  # an alias of Run Again (ADR 0038)
                fresh = source.stages[index].name if source.stages[index].status == "done" else None
                return self.run_again(run_id, fresh)
        if current:
            fork, stages = self._on_current(source, fork, index)
        elif source.workflow_id is not None and self.pin is not None:
            self.pin(source.workflow_id, source.workflow_version)  # today's check, or raises
        run = self.storage.fork(fork, source, index, stages)
        copy_run_files(self.data_dir, source, run, index, self._older(source))
        self._attach(source, run)
        self._enqueue(run)
        return run

    def run_again(
        self, run_id: str, fresh_stage: str | int | None = None, by: str | None = None
    ) -> Run:
        """Run Again (ADR 0038): a new run of the workflow's current version with the run's
        given inputs (its `given` folder, a promote's input), in its family when it is a child
        of an ended parent (taking over its Item and Entry, as a Fork does). Every stage whose
        Result Key has a result is Reused and every gate whose content has a Standing Answer is
        answered; `fresh_stage` (a name or index of the current version) is made fresh, as a
        Make again. It records `again_from`. A workflow that does not opt in to reuse forks onto
        its current version as before, from `fresh_stage` or the first stage that did not
        finish. Raises KeyError for an unknown run, Illegal for a run with no saved workflow,
        an unknown `fresh_stage` or a child whose parent still runs, and as `pin` does."""
        source = self._any(run_id)
        if problem := self._family(source):
            raise Illegal(problem)
        if source.workflow_id is None or self.pin is None:
            raise Illegal("the run has no saved workflow, so it has no current version to run")
        pinned = self.pin(source.workflow_id)  # today's check, or raises
        stages = list(pinned.stages)
        if source.stages and source.stages[-1].type == "retro":
            stages += [] if stages and stages[-1].type == "retro" else defs(source)[-1:]
        fresh = None
        if fresh_stage is not None:
            fresh = next((d.name for i, d in enumerate(stages) if fresh_stage in (d.name, i)), None)
            if fresh is None:
                raise Illegal(f"v{pinned.version} has no stage {fresh_stage!r}")
        if not reuses(pinned.stages):
            names = [s.name for s in source.stages]
            unfinished = (
                i for i, s in enumerate(source.stages) if s.status not in ("done", "skipped")
            )
            at = names.index(fresh) if fresh in names else next(unfinished, 0)
            return self.fork(run_id, at, current=True)
        skipped = 0
        if source.promoted_from:  # its input stands in the last skipped stage's folder
            skipped = next(i for i, s in enumerate(source.stages) if s.status != "skipped")
        run = replace(
            self._new_fork(source),
            workflow_version=pinned.version,
            promoted_from=source.promoted_from,
            baseline=source.baseline,
            again_from=again_from(source, fresh, by),
        )
        run = self.storage.add_run(run, stages, skipped)
        copy_run_files(self.data_dir, source, run, skipped, self._older(source))
        self._attach(source, run)
        self._enqueue(run)
        return run

    def backfill(self, world_id: str, since: str) -> dict[str, int]:
        """Key the world's runs created at or after `since` (ADR 0038, decision 5), as
        recording them live would have: each finished swarm or connector stage that made its
        result (not Reused) and whose files are all still there (none pruned) is stored under
        its key, and the latest answer at each gate as a Standing Answer, unless the key or
        the gate key already has one. Older answers do not record whether a person gave them,
        so every answer at a gate counts as one, but a reused one. Never changes a run; safe
        to repeat. Answers how many runs it read and what it stored."""
        runs = [r for r in self.storage.list_runs(world_id) if r.created_at >= since]
        stages = answers = 0
        for run in runs:
            spent = self.stage_spend(run.id)
            for stage in run.stages:
                if stage.type not in ("swarm", "connector") or stage.status != "done":
                    continue
                if stage.reused_from or not _whole(stage_folder(self.data_dir, run, stage.index)):
                    continue
                keyed = self.results.stage_key(run, stage.index)
                if self.storage.result(world_id, keyed[0]):
                    continue
                self.results.record(run, stage.index, spent.get(stage.id, 0.0), keyed)
                stages += 1
            last = {d.stage_index: d for d in run.decisions}
            for index, decision in last.items():
                if run.stages[index].type != "gate" or decision.reused_from:
                    continue
                try:
                    shown = self.preview_after(run, index)
                except Exception:  # a connector that cannot preview now: left for a person
                    log.exception("no preview after %s of %s to backfill", index, run.id)
                    continue
                values = shown.values() if shown else None
                if self.results.standing_answer(
                    world_id, self.results.gate_hash(run, index, values)[0]
                ):
                    continue
                self.results.record_answer(run, index, decision, values)
                answers += 1
        return {"runs": len(runs), "stages": stages, "answers": answers}

    def _on_current(self, source: Run, fork: Run, index: int) -> tuple[Run, list[StageDef]]:
        """The Fork on its workflow's current version, which passes today's check, and that
        version's stages; Illegal when its stages before `index` are not the run's."""
        if source.workflow_id is None or self.pin is None:
            raise Illegal("the run has no saved workflow, so it has no current version")
        pinned = self.pin(source.workflow_id)  # today's check, or raises
        if index >= len(pinned.stages):
            raise Illegal(f"v{pinned.version} has no stage {index + 1} to run from")
        have = [(s.name, s.type) for s in source.stages[:index]]
        want = [(d.name, d.type) for d in pinned.stages[:index]]
        if have != want:
            names = ", ".join(n for n, _ in want) or "none"
            raise Illegal(
                f"v{pinned.version}'s stages before {pinned.stages[index].name} ({names}) are"
                f" not the run's ({', '.join(n for n, _ in have)}), so its work cannot carry over"
            )
        return replace(fork, workflow_version=pinned.version), pinned.stages

    def _older(self, run: Run) -> tuple[Run, ...]:
        """The runs `run` was forked from, nearest first."""
        line: list[Run] = []
        seen = {run.id}
        at = run.forked_from
        while at is not None and at.id not in seen:
            seen.add(at.id)
            older = self.storage.get_run(at.id)
            if older is None:
                break
            line.append(older)
            at = older.forked_from
        return tuple(line)

    def review_items(
        self,
        run_id: str,
        approve: list[str] | None = None,
        send_back: dict[str, str] | None = None,
        by: str | None = None,
        from_stage: dict[str, str] | None = None,
    ) -> Run:
        """Review the Items of the run's fan-out stage with `approve` (issue 502), at its items
        gate or while some still run. Each Item in `approve` is approved; each in `send_back`
        goes again with its note: its child is forked from the child's first unfinished stage,
        or the stage `from_stage` names for it (issue 649), as `retry_item` does, with the note
        as a Rerun of that stage, so the stage reads it as a send-back note; its new output
        replaces the old once it settles. An Item whose Entry went back to its World List
        (ADR 0036) needs no approval. At the gate, a
        send-back runs the stage again and the gate opens anew once every Item settled; once
        every Item is approved the gate is answered and the stage finishes. Returns the run.

        Raises KeyError for an unknown run or Item, Illegal when no fan-out stage with
        `approve` is running or waiting, when an Item to approve has not finished or one to
        send back has not settled, and ValueError for a send-back with no note or an Item both
        approved and sent back."""
        run = self._run(run_id)
        index = next((s.index for s in run.stages if s.status in ("running", "waiting")), None)
        config = self.storage.stage_def(run_id, index)[1].config if index is not None else {}
        if index is None or not fans(config) or not config.get("approve"):
            raise Illegal("no fan-out stage with approve is running or waiting at its gate")
        approve, send_back = approve or [], send_back or {}
        if both := sorted(set(approve) & set(send_back)):
            raise ValueError(f"{', '.join(both)} cannot be approved and sent back at once")
        if empty := sorted(k for k, note in send_back.items() if not note.strip()):
            raise ValueError(f"a send-back needs a note: {', '.join(empty)}")
        visit = run.send_backs
        views = {v.key: v for _, v in self.storage.items(run_id, index, visit)}
        for key in [*approve, *send_back]:
            if key not in views:
                raise KeyError(f"no Item {key!r} in stage {run.stages[index].name}")
        for key in approve:
            if views[key].status != "done":
                raise Illegal(
                    f"Item {key!r} is {views[key].status}; only a finished one is approved"
                )
        for key in send_back:
            if views[key].status not in ("done", "failed", "aborted") or views[key].child is None:
                raise Illegal(
                    f"Item {key!r} is {views[key].status}; it is sent back once it settles"
                )
        self.storage.approve_items(run_id, index, visit, approve)
        at = from_stage or {}
        children = [
            self._again(run, index, visit, key, at.get(key), note.strip(), by)
            for key, note in send_back.items()
        ]
        waiting = run.stages[index].status == "waiting"
        if waiting and children:
            self._send(run_id, {"action": "decide", "index": index, "retry": True})
        for child in children:  # after the message, so the stage runs again before they end
            self._enqueue(child)
        left = [
            v
            for i, v in self.storage.items(run_id, index, visit)
            if not v.approved and not returned(i, v)
        ]
        if waiting and not children and not left:
            return self.decide(run_id, choice="approve", by=by)
        return self._run(run_id)

    def retry_item(self, run_id: str, key: str, stage: str | None = None) -> Run:
        """Retry one failed Item of a fan-out stage now, while its siblings still run: its
        child is forked from the child's first unfinished stage, or from `stage` (issue 649),
        keeping what came before, stays in the family (same parent, so the same run root and
        Budget) and becomes the Item's child. Returns the new child. Raises KeyError for an
        unknown run or Item and Illegal when no fan-out stage of the run is running, the Item
        has not failed or a stage before `stage` has not finished (once every Item settled, the
        stage's items gate retries instead)."""
        run = self._run(run_id)
        index = next((s.index for s in run.stages if s.status == "running"), None)
        if index is None or not fans(self.storage.stage_def(run_id, index)[1].config):
            raise Illegal("no fan-out stage of this run is running")
        visit = run.send_backs
        view = {v.key: v for _, v in self.storage.items(run_id, index, visit)}.get(key)
        if view is None:
            raise KeyError(f"no Item {key!r} in stage {run.stages[index].name}")
        if view.status not in ("failed", "aborted") or view.child is None:
            raise Illegal(f"Item {key!r} is {view.status}; only a failed one is retried")
        child = self._again(run, index, visit, key, stage)
        self._enqueue(child)
        return child

    def _again(
        self,
        run: Run,
        index: int,
        visit: int,
        key: str,
        stage: str | None = None,
        note: str = "",
        by: str | None = None,
        retried: bool = False,
    ) -> Run:
        """Run a fan-out Item's settled child again, in the family: fork it from its first
        unfinished stage (its first, when it finished) or from `stage`, with `note` as a Rerun
        of that stage when given, make the fork the Item's child and hand it the Item's Entry
        (issues 649, 652). Never from stage 0 when earlier stages finished, never an orphan.
        When the child's current version reuses and there is no note, it is a Run Again of the
        child instead (ADR 0038): nothing is copied, its finished stages are Reused, `stage` is
        made fresh. The caller enqueues it. Raises Illegal when `stage` cannot be run from or
        the Entry is held by another run (the Item then fails saying so)."""
        item, view = next(
            (i, v) for i, v in self.storage.items(run.id, index, visit) if v.key == key
        )
        assert view.child is not None
        source = self._any(view.child.id)
        at = next((s.index for s in source.stages if s.status not in ("done", "skipped")), 0)
        if stage is not None:
            at = next((s.index for s in source.stages if stage in (s.name, str(s.index))), -1)
            if at < 0:
                raise Illegal(f"{source.name} has no stage {stage!r}")
            if problem := unforkable(replace(source, parent_run_id=None), at):
                raise Illegal(problem)
        fork, at, stages = self._item_fork(source, at, run.id)
        if not note and reuses(stages):  # Run Again of the child (ADR 0038): nothing copied
            named = stage is not None and source.stages[at].status == "done"
            again = again_from(source, source.stages[at].name if named else None, by)
            child = self.storage.add_run(replace(fork, again_from=again), stages)
            copy_run_files(self.data_dir, source, child, 0, self._older(source))
            self._hand_over(run, index, visit, key, item, child, retried)
            return child
        if note:
            rerun = source.stages[at]
            change = AppliedChange(
                new_id("change"), source.id, "rerun", rerun.id, at, rerun.name, {"note": note},
                {}, by or "operator", _now(), source.revision + 1,
            )  # fmt: skip
            child = self.storage.fork_change(fork, source, at, stages, change)
            if child is None:
                raise Illegal(moved(self._any(source.id), source.revision))
        else:
            child = self.storage.fork(fork, source, at, stages)
        copy_run_files(self.data_dir, source, child, at, self._older(source))
        self._hand_over(run, index, visit, key, item, child, retried)
        return child

    def _hand_over(
        self, run: Run, index: int, visit: int, key: str, item: Item, child: Run, retried: bool
    ) -> None:
        """Make `child` the child of the fan-out Item `key` of `run` and hand it the Item's
        Entry. When the Entry cannot be handed the Item fails saying so, `child` is aborted and
        Illegal is raised."""
        self.storage.set_item(run.id, index, visit, key, "running", child.id, retried=retried)
        query = self.storage.stage_def(run.id, index)[1].config.get("from_list") or {}
        if item.entry is not None and query and self.lists is not None:
            try:
                self.lists.hand(
                    run.world_id, str(query["list"]), item.entry, run.id, child.id,
                    query.get("on_start") or None,
                )  # fmt: skip
            except (KeyError, ValueError) as exc:
                why = str(exc).strip("'\"")
                self.storage.save_state(child.id, replace(state_of(child), status="aborted"))
                self.storage.set_item(run.id, index, visit, key, "failed", None, why)
                raise Illegal(why) from exc

    def _family(self, run: Run) -> str | None:
        """Why `run` cannot be forked as a child (`in_family`), None when it is not a child or
        its parent has ended: a finished parent has no gate to send the Item back from, so the
        Fork stays in the family instead (`_attach`)."""
        if run.parent_run_id is None:
            return None
        parent = self.storage.get_run(run.parent_run_id)
        return None if parent is None or parent.status in TERMINAL else in_family(run)

    def _unforkable(self, run: Run, index: int) -> str | None:
        if run.parent_run_id and not self._family(run):
            run = replace(run, parent_run_id=None)
        return unforkable(run, index)

    def _attach(self, source: Run, fork: Run) -> None:
        """A Fork of a child whose parent has ended takes the child's place as its Item's child
        (issue 649), so its Entry is handed to it and its end settles the Item and the Entry."""
        found = self.storage.item_of(source.id) if fork.parent_run_id else None
        if found is None:
            return
        parent_id, index, visit, key = found
        parent = self._any(parent_id)
        item = next(i for i, v in self.storage.items(parent_id, index, visit) if v.key == key)
        self._hand_over(parent, index, visit, key, item, fork, False)

    def _item_fork(self, source: Run, at: int, parent_id: str) -> tuple[Run, int, list[StageDef]]:
        """The Fork that runs a fan-out Item's failed or sent-back child again from stage `at`,
        the index it forks from and its whole stage list (issue 624). It runs the child
        workflow's current version, so a fix saved since (a package version it records) reaches
        the Item. When that version's stages before `at` are not the source's by name and type,
        the copied work may not fit it, so the Fork starts from the first stage, as a fresh child
        with the same given Item. The source's version stays when the current one cannot start
        (archived, unknown, or failing today's check)."""
        fork = replace(self._new_fork(source), parent_run_id=parent_id, budget_usd=None)
        if source.workflow_id is None or self.pin is None:
            return fork, at, defs(source)
        try:
            pinned = self.pin(source.workflow_id)
        except (KeyError, ValueError):
            return fork, at, defs(source)
        if pinned.version == source.workflow_version:
            return fork, at, defs(source)
        layout = [(d.name, d.type) for d in pinned.stages[:at]]
        if layout != [(s.name, s.type) for s in source.stages[:at]]:
            at = 0
        return replace(fork, workflow_version=pinned.version), at, pinned.stages

    def _new_fork(self, source: Run) -> Run:
        """The Fork of `source` to insert, queued. A fork copies the run, its Budget included,
        as the workflow's default. A Run Change's Fork skips `pin`: the change was just checked
        against the run's own stages."""
        parent = source.parent_run_id if source.parent_run_id and not self._family(source) else None
        parent = parent if parent and self.storage.get_run(parent) else None
        budget_usd = self.budget_for(
            source.world_id, workflow=source.budget_usd, parent_run_id=parent
        )
        now = _now()
        return Run(
            new_id("run"), source.world_id, source.workflow_id, source.workflow_version,
            source.name, "queued", now, now, [], parent_run_id=parent, budget_usd=budget_usd,
            budget_warn_usd=source.budget_warn_usd,
        )  # fmt: skip

    def _enqueue(self, run: Run) -> None:
        """A process that does not host DBOS leaves the queued run to the API's `Runner.adopt`,
        which enqueues it on the next sweep."""

    def notify(self, event: Event) -> None:
        """Hand a recorded event to the Notifier. A notifier outage (Slack) is logged and never
        fails the caller: the run is already saved and the event recorded."""
        try:
            self.notifier.notify(event)
        except Exception:
            log.exception("notifier failed on %s for run %s", event.type, event.run_id)

    def get(self, run_id: str) -> Run | None:
        return self.storage.get_run(run_id)

    def gates(self) -> list[Gate]:
        """Each with the publish preview of the stage after it, when that stage publishes, or
        with the Budget and spend of its top run when it waits for money. A preview starts a
        connector process, so the gates preview at once, not one after another."""
        gates = self.storage.open_gates()
        # ponytail: up to 16 previews at once; a cache keyed by run revision if inboxes grow.
        with ThreadPoolExecutor(min(16, max(1, len(gates)))) as pool:
            return list(pool.map(self._shown, gates))

    def _shown(self, gate: Gate) -> Gate:
        if gate.kind == "budget":
            return self._with_budget(gate)
        return replace(gate, publish=self._preview(gate))

    def _preview(self, gate: Gate) -> PublishPreview | None:
        run = self.storage.get_run(gate.run_id)  # None only if deleted since the listing
        return self.preview_after(run, gate.stage_index) if run else None

    def _with_budget(self, gate: Gate) -> Gate:
        top = self.top(self._run(gate.run_id))
        spent, limit = top.spent_usd, top.budget_usd or 0.0
        return replace(gate, ask=budget.ask(spent, limit), budget_usd=limit, spent_usd=spent)

    def preview_after(
        self, run: Run, index: int, edits: dict[str, Any] | None = None
    ) -> PublishPreview | None:
        try:
            if self.storage.stage_def(run.id, index)[1].type == "connector":
                return None  # its own `posted` gate, after which nothing new is confirmed
            _, after = self.storage.stage_def(run.id, index + 1)
        except KeyError:
            return None
        return self.previews(run, after, edits or {}) if after.type == "connector" else None

    def decide(
        self,
        run_id: str,
        choice: str | None = None,
        note: str = "",
        send_back_to: str | None = None,
        proposal: bool = False,
        artifact: str | None = None,
        edits: dict[str, Any] | None = None,
        seen: dict[str, Any] | None = None,
        gate: tuple[int, int] | None = None,
        by: str | None = None,
        artifacts: list[str] | None = None,
        rejects: list[dict[str, str]] | None = None,
        person: bool = False,
        reused: dict[str, Any] | None = None,
    ) -> Run:
        """Answer the gate the run waits at. Writes the decision artifact, then resumes the run.
        A skill gate takes only the answer of its proposal (`proposal=True`, from Learning).
        `artifact` names the chosen or approved artifact by its path in the world folder; it
        must come from a stage before the gate, and a pick with no `choice` takes its title.
        Before a publish stage, `edits` replace the values of the fields its connector marks
        editable, and every field's value is recorded with the decision. `seen` holds the values
        the gate showed; a field that is not editable and has changed since (a relative schedule
        resolving to another day) is refused, so what posts is what was confirmed.
        A Remote Approval names the gate it answers as `gate`, (stage index, visit), so a stale
        message never answers a later gate or a later visit to the same one, and `by`, who
        answered, which the decision records.
        A pick gate with `picks` above one takes `artifacts`, up to that many offered cards in
        pick order (the first is `artifact`); any pick gate may take `rejects`, offered cards
        each with an optional `reason`. The cards it offered and nobody picked or rejected are
        Parked. A `person`'s answer (from the web or a Remote Approval, never an agent) moves
        the Entries the run holds to the status the gate's `entry` names for it. `reused`
        marks an answer no one gave in this run (ADR 0038, see `standing`): a Standing Answer
        moves the Entries as the person's answer did, named as theirs and reused.

        Raises KeyError for an unknown run, Illegal when the run is not at a gate, when the
        send-back target is not an earlier stage, on a send-back past the gate's limit, when someone
        else already answered this gate, or when the publish stage after it has problems
        (send back or abort instead), and ValueError when a pick gate gets no choice or
        the artifact is not one of this run's before the gate, on more picks than the gate
        takes, a card it did not offer or a card both picked and rejected, or when an edit is
        refused (a field that is not editable, a value the connector reports a problem with, or
        the next stage does not publish), or a field the gate showed has changed.
        """
        try:
            run = self._run(run_id)
        except Illegal:
            if gate is None:
                raise
            raise Illegal("this gate was already answered") from None  # the run has ended
        index = next((s.index for s in run.stages if s.status == "waiting"), None)
        if gate is not None and (index, run.send_backs) != gate:
            raise Illegal("this gate was already answered")
        if run.over_budget:
            raise Illegal("the run waits at a budget gate: add money or abort")
        if index is None:
            raise Illegal("the run is not waiting at a gate")
        _, stage = self.storage.stage_def(run_id, index)
        kind = stage.config.get("kind") or "approve"
        if stage.type == "workflow":
            kind = "approve_items" if stage.config.get("approve") else "items"
        if stage.type == "connector":  # a publish that was unsure, or a connector needing Setup
            kind = connector_gate(run.stages[index].error)[0]
        if kind == SETUP and choice != "retry":
            raise ValueError("a gate waiting for Setup takes choice retry, or an abort")
        if kind == POSTED and choice not in POSTED_CHOICES:
            raise ValueError("a 'Did this post go out?' gate takes choice posted or post")
        if kind == "items" and choice not in ITEMS_CHOICES:
            raise ValueError("a fan-out stage's items gate takes choice retry or continue")
        if kind == "approve_items" and any(
            not v.approved for _, v in self.storage.items(run_id, index, run.send_backs)
        ):
            raise Illegal("approve every item first, or send some back, with review_items")
        if kind == "skill" and not proposal:
            raise Illegal("a skill gate is answered by deciding its proposal")
        note = note.strip()
        picks = int(stage.config.get("picks") or 1)
        picked = artifacts or ([artifact] if artifact else [])
        cards = self._cards(run, index, kind, picks, picked, rejects or [], choice)
        artifact = cards.artifacts[0] if cards.artifacts else artifact
        if artifact:
            file = self._artifact_before(run, index, artifact)
            choice = (choice or "").strip() or artifact_title(file)
        if kind == "pick" and not (choice or "").strip():
            raise ValueError("a pick gate needs a choice")
        if send_back_to is not None:
            if kind != "approve":
                raise Illegal(f"a {kind} gate cannot send back")
            targets = [s.index for s in run.stages if s.name == send_back_to and s.index < index]
            if not targets:
                raise Illegal(f"no earlier stage named {send_back_to!r}")
            limit = int(stage.config.get("max_send_backs") or MAX_SEND_BACKS)
            if sum(1 for d in run.decisions if d.stage_index == index and d.send_back_to) >= limit:
                times = "once" if limit == 1 else f"{limit} times"
                raise Illegal(f"already sent back {times}; approve or abort")
            event: RunEvent = SentBack(index, targets[0])
        elif (kind == "items" and choice == "retry") or kind in (POSTED, SETUP):
            event = ItemsRetried(index)
        else:
            event = GateAnswered(index)
        transition(kinds_of(run), state_of(run), event)  # raises Illegal before anything is written
        edits = edits or {}
        shown = None if send_back_to else self.preview_after(run, index)
        showed = shown  # what the gate showed, before any edit: its Content Hash covers it
        if edits and shown is None:
            raise ValueError("only a gate before a publish stage takes edits")
        if shown and edits:
            editable = {f.key for f in shown.fields if f.editable}
            fixed = sorted(k for k in edits if k not in editable)
            if fixed:
                raise ValueError(f"{', '.join(fixed)} cannot be edited at the gate")
            shown = self.preview_after(run, index, edits)
        if shown and shown.problems:
            # Going on would only fail at publish: an edit is bad input, else the stage is broken.
            raise (ValueError if edits else Illegal)("; ".join(shown.problems))
        for f in shown.fields if shown else []:
            if not f.editable and seen and f.key in seen and seen[f.key] != f.value:
                raise ValueError(
                    f"{f.label} changed since the gate was shown, to {f.value or 'nothing'}:"
                    " check it and confirm again"
                )
        answer = "send_back" if send_back_to else "approve"
        moves, mover = person, by
        if reused and "standing_answer" in reused:
            moves, mover = True, f"{reused.get('by') or 'operator'}, reused"
        if moves:  # refused here, before anything is written
            self._move_entries(run, stage, answer, mover, note, check=True)
        decision = Decision(
            new_id("dec"),
            index,
            stage.name,
            kind,
            choice,
            note,
            send_back_to,
            "",
            _now(),
            artifact or None,
            shown.values() if shown else None,
            by,
            cards.artifacts,
            cards.parked,
            cards.rejected,
            cards.titles,
            reused,
        )
        decision = self._write_decision(run, decision)
        message: dict[str, Any] = {"action": "decide", "index": index}
        if isinstance(event, SentBack):
            message["to"] = event.to
        if isinstance(event, ItemsRetried):
            message["retry"] = True
        # Moved before the send: the run may read the answer, end and free its Entries (or move
        # them `on_finish`) before this goes on. A send that fails leaves them moved, which the
        # gate's next answer moves again.
        if moves:
            self._move_entries(run, stage, answer, mover, note)
        try:
            self._send(run_id, message)
        except Exception:
            # Undo the answer so the gate can be answered again once DBOS is reachable.
            self.storage.remove_decision(decision.id)
            Path(decision.path).unlink(missing_ok=True)
            raise
        if person and stage.type == "gate":
            self._stand(run, index, decision, showed, send_back_to)
        return self._any(run_id)  # the run may have ended already

    def standing(self, run_id: str, statuses: tuple[str, ...]) -> dict[str, Any] | None:
        """How the gate a run is opening answers itself (ADR 0038), read before it is saved
        open, `statuses` the run's stage statuses as it opens: `answer` (a Standing Answer's
        fields) and `from` (the Decision's `reused_from`). Only in a gate that opts in to
        reuse: a person's latest answer to the same content, else at a confirm gate "nothing
        to spend" when every stage after it up to the next gate would be Reused. None when a
        person answers: reuse off, the gate asked again (a Rerun of it), or nothing fits."""
        run = self.storage.get_run(run_id)
        if run is None or "waiting" not in statuses:
            return None
        index = statuses.index("waiting")
        stage = run.stages[index]
        if stage.type != "gate" or stage.config.get("reuse") is not True:
            return None
        cause = run.visit_cause(stage.name)
        if cause is not None and cause.kind in (*RERUNS, AGAIN):  # Ask me again
            return None
        stages = [replace(s, status=st) for s, st in zip(run.stages, statuses, strict=True)]
        run = replace(run, stages=stages)
        shown = self.preview_after(run, index)
        if shown and shown.problems:
            return None
        gate_key, _ = self.results.gate_hash(run, index, shown.values() if shown else None)
        answer = self.results.standing_answer(run.world_id, gate_key)
        if answer is not None:
            given = {"run_id": answer.run_id, "stage_id": answer.stage_id}
            given |= {"standing_answer": answer.id, "by": answer.by, "at": answer.at}
            return {"answer": self.results.answer_for(answer, run), "from": given}
        kind = stage.config.get("kind") or "approve"
        if kind == "confirm" and shown is None:
            plain = Decision(new_id("dec"), index, stage.name, kind, None, "", None, "", _now())
            if self.results.all_reused(run, index, plain):
                return {"answer": {}, "from": {"auto": NOTHING_TO_SPEND}}
        return None

    def answer_standing(self, run_id: str, stand: dict[str, Any]) -> bool:
        """Answer the gate the run waits at as `standing` found, through `decide`; False, with
        nothing written, when it is refused (a send-back past the gate's limit, a card no
        longer offered), so a person answers instead."""
        given: dict[str, Any] = stand["answer"]
        try:
            run = self._run(run_id)
            index = next(s.index for s in run.stages if s.status == "waiting")
            confirmed = given.get("publish") or {}
            shown = self.preview_after(run, index) if confirmed else None
            edits = {
                f.key: confirmed[f.key]
                for f in (shown.fields if shown else [])
                if f.editable and f.key in confirmed and confirmed[f.key] != f.value
            }
            self.decide(
                run_id,
                given.get("choice"),
                given.get("note") or "",
                given.get("send_back_to"),
                artifact=given.get("artifact"),
                edits=edits or None,
                artifacts=given.get("artifacts") or None,
                rejects=given.get("rejected") or None,
                reused=stand["from"],
            )
        except (KeyError, StopIteration, ValueError):  # Illegal is a ValueError
            log.warning("run %s asks a person: its Standing Answer was refused", run_id)
            return False
        return True

    def ask_again(self, run_id: str, stage_id: str, by: str) -> AppliedChange:
        """ "Ask me again" (ADR 0038): open the gate `stage_id` for a person, as a Rerun of it,
        even where a Standing Answer fits; their answer becomes the one reused from then on. On
        a run that has ended it opens in the Fork the Rerun starts. Raises ValueError for a
        stage that is no gate, and as `apply` does."""
        run = self._any(run_id)
        if not any(s.id == stage_id and s.type == "gate" for s in run.stages):
            raise ValueError("only a gate is asked again")
        change = RunChange("rerun", stage_id, {})
        proposal = self.propose(run_id, change)
        if proposal.violations:
            raise Illegal(proposal.violations[0])
        return self.apply(run_id, change, proposal.revision, by)

    def _stand(
        self,
        run: Run,
        index: int,
        decision: Decision,
        showed: PublishPreview | None,
        sent_back: str | None,
    ) -> None:
        """Keep a person's answer as a Standing Answer (ADR 0038), never failing the answer:
        recording is a record, and the run already has its decision."""
        try:
            if sent_back:  # a send-back skipped the preview; the gate showed it all the same
                showed = self.preview_after(run, index)
            self.results.record_answer(run, index, decision, showed.values() if showed else None)
        except Exception:
            log.exception("could not keep the answer at %s of %s", decision.stage_name, run.id)

    def propose(self, run_id: str, change: RunChange) -> ChangeProposal:
        """What `change` would do to the run, writing nothing: the stage's config before and
        after (a Rerun's or Skip's stages by name with their status, a Restructure's stage
        lists), and the violations that would refuse it, the run's state (a stage that has
        started, a run at work) and the workflow check of the run's stages with the change in
        them; a Rerun's cost too. A Restructure, and any change to a run that has ended, would
        continue as a Fork from `fork_from`. Raises KeyError for an unknown run and ValueError
        for a stage not in the run or a kind of change that cannot be applied yet."""
        run = self._any(run_id)
        if change.kind == "artifact_edit":
            return self._artifact_edit(run, change)[1]
        if change.kind in STEPS:
            return self._propose_step(run, change)
        stage, stages = edited(run, change)
        violations, checked = self._checked(run, change, stage, stages)
        problem, index = self._refusal(run, change, stage, stages)
        before, after = shown(run, change, stage, checked)
        return ChangeProposal(
            change, stage.name, before, after, [p for p in [problem] if p] + violations,
            run.revision, index is None,
            fork_from=None if index is None else checked[index].name,
        )  # fmt: skip

    def apply(self, run_id: str, change: RunChange, revision: int, by: str) -> AppliedChange:
        """Apply `change` as `by` (the operator, a token's name, a Remote Approval's person),
        checked again: write the stage's new config, record the change and emit `run.changed`.
        A Restructure, or any change to a run that has ended, starts a Fork with the change in
        it instead, which the change records as `fork`; a live run then ends aborted.
        `revision` is the proposal's; raises Illegal, naming what moved, when the run moved on
        since, or when the stage has started, ValueError with the check's violations, and as
        `propose` does otherwise."""
        run = self._any(run_id)
        if run.revision != revision:
            raise Illegal(moved(run, revision))
        if change.kind == "artifact_edit":
            return self._apply_artifact_edit(run, change, by)
        if change.kind in STEPS:
            return self._apply_step(run, change, by)
        stage, stages = edited(run, change)
        violations, checked = self._checked(run, change, stage, stages)
        problem, index = self._refusal(run, change, stage, stages)
        if problem:
            raise Illegal(problem)
        if violations:
            raise ValueError("; ".join(violations))
        before, after = shown(run, change, stage, checked)
        applied = AppliedChange(
            new_id("change"), run.id, change.kind, stage.id, stage.index, stage.name,
            after, before, by, _now(), revision + 1,
        )  # fmt: skip
        if index is not None:
            return self._fork_with(run, index, checked, applied)
        if not self.storage.add_change(applied, revision):
            raise Illegal(moved(self._run(run_id), revision))  # it moved while being checked
        return applied

    def message(self, run_id: str, change: RunChange, by: str) -> AppliedChange:
        """Record a Message (ADR 0027: a person sends it, so it applies at once, unproposed) to
        the stage that is running: its `payload` is the `text`, `to` (None for everyone still
        working) and `interrupt`. Delivering it is the swarm's. Raises KeyError for an unknown
        run, ValueError for a stage not in it or an empty text, Illegal when the stage is not
        running or is no agent stage."""
        revision = -1
        for _ in range(3):  # a stage status change may move the revision between read and write
            run = self._run(run_id)
            revision = run.revision
            stage = target(run, change)
            text = str(change.payload.get("text") or "").strip()
            if not text:
                raise ValueError("a message needs text")
            if stage.type in ("gate", "connector"):
                raise Illegal(f"{stage.name} has no agents to message")
            if stage.status != "running":
                raise Illegal(f"{stage.name} is not running")
            payload = {
                "text": text,
                "to": change.payload.get("to") or None,
                "interrupt": bool(change.payload.get("interrupt")),
            }
            applied = AppliedChange(
                new_id("change"), run.id, "message", stage.id, stage.index, stage.name,
                payload, {}, by, _now(), run.revision + 1,
            )  # fmt: skip
            if self.storage.add_change(applied, run.revision):
                return applied
        raise Illegal(moved(self._run(run_id), revision))

    def _artifact_edit(self, run: Run, change: RunChange) -> tuple[Path, ChangeProposal]:
        """The file an Artifact Edit rewrites and its proposal: the text before and after, the
        violations (a stage that has not finished, a later stage running that reads the file or
        one that made a newer file of its name, the text check) and the finished stages after
        it that already read the file: a swarm stage is shown every earlier artifact, a
        connector reads its inputs. On a run that has ended it continues as a Fork from the
        stage after, whose stages all read the new text. Raises ValueError for a file the stage
        did not make or one that is not text."""
        stage = next((s for s in run.stages if s.id == change.stage), None)
        if stage is None:
            raise ValueError(f"no stage {change.stage} in this run")
        name, text = str(change.payload.get("path") or ""), change.payload.get("text")
        file = stage_folder(self.data_dir, run, stage.index) / "artifacts" / name
        if Path(name).name != name or name.startswith(".") or not file.is_file():
            raise ValueError(f"{stage.name} made no file {name}")
        if not isinstance(text, str):
            raise ValueError("an artifact_edit needs the file's new text")
        try:
            old = file.read_text() if file.suffix.lower() in TEXT else None
        except UnicodeDecodeError:
            old = None
        if old is None:
            raise ValueError(
                f"{name} is not a text file (markdown, JSON, YAML or plain text): a Rerun"
                " remakes it"
            )
        later = run.stages[stage.index + 1 :]
        reads = [s for s in later if s.type == "swarm" or name in s.inputs]
        problems = [p for p in [not_finished(stage)] if p]
        problems += [
            f"{s.name} is running and reads {name}: pause first or add a task"
            for s in reads
            if s.status == "running"
        ]
        problems += [
            f"{s.name} made a newer {name}; edit that one"
            for s in later
            if (stage_folder(self.data_dir, run, s.index) / "artifacts" / name).is_file()
        ]
        problems += self.check_text(run, name, old, text)
        before, after = {"path": name, "text": old}, {"path": name, "text": text}
        if run.status in TERMINAL:
            fork = stage.index + 1
            problems += [p for p in [self._unforkable(run, fork)] if p]
            return file, ChangeProposal(
                change, stage.name, before, after, problems, run.revision, False,
                fork_from=run.stages[fork].name if fork < len(run.stages) else None,
            )  # fmt: skip
        read_by = [s.name for s in reads if s.status == "done"]
        return file, ChangeProposal(
            change, stage.name, before, after, problems, run.revision, read_by=read_by
        )

    def _apply_artifact_edit(self, run: Run, change: RunChange, by: str) -> AppliedChange:
        """Keep the file's text as it was in the stage's `previous/` folder, numbered, write the
        new text, record the change and emit `artifact.created` so the Library and Timeline
        reload. A run that moved meanwhile gets the file back as it was. A run that has ended
        keeps its file: the Fork gets the new text."""
        file, proposal = self._artifact_edit(run, change)
        stage = next(s for s in run.stages if s.id == change.stage)
        ended = run.status in TERMINAL
        if problem := not_finished(stage) or (ended and self._unforkable(run, stage.index + 1)):
            raise Illegal(problem)
        if proposal.violations:
            raise ValueError("; ".join(proposal.violations))
        if not proposal.in_place:
            applied = AppliedChange(
                new_id("change"), run.id, change.kind, stage.id, stage.index, stage.name,
                proposal.after, proposal.before, by, _now(), run.revision + 1,
            )  # fmt: skip
            return self._fork_with(run, stage.index + 1, defs(run), applied)
        world = self.data_dir / "worlds" / run.world_id
        previous = file.parent.parent / "previous"
        previous.mkdir(exist_ok=True)
        kept = previous / f"{len(list(previous.glob(f'*-{file.name}'))) + 1}-{file.name}"
        applied = AppliedChange(
            new_id("change"), run.id, change.kind, stage.id, stage.index, stage.name,
            proposal.after, {**proposal.before, "kept": str(kept.relative_to(world))}, by,
            _now(), run.revision + 1,
        )  # fmt: skip
        try:
            kept.write_text(proposal.before["text"])
            file.write_text(proposal.after["text"])
            if not self.storage.add_change(applied, run.revision):
                raise Illegal(moved(self._run(run.id), run.revision))
        except BaseException:  # never leave the file changed with no change recorded
            file.write_text(proposal.before["text"])
            kept.unlink(missing_ok=True)
            raise
        self.storage.record(
            Event.new(
                "artifact.created",
                world_id=run.world_id,
                run_id=run.id,
                payload={
                    "type": artifact_type(proposal.after["text"]),
                    "path": str(file.relative_to(world)),
                    "author": by,
                    "stage_id": stage.id,
                },
            )
        )
        return applied

    def _step(
        self, run: Run, change: RunChange
    ) -> tuple[RunStageView, RunEvent, dict[str, Any], str | None, list[str], int | None]:
        """A Rerun, a Follow-up (a Rerun of a swarm stage that continues its agents' sessions)
        or a Skip: its stage, the event the run's workflow takes for it, the stages
        it changes by name with their status now, why the run cannot take it now, the workflow
        check's violations the change itself brings (a Skip's missing input or ungated
        publish, ADR 0007), and on a run that has ended the stage its Fork runs anew from (the
        Rerun's start, the skipped stage), else None. A stage that failed re-runs too: in place
        while the run is live, as a failed run is until its retro settles (waiting at its gate,
        or paused), the stages the failure passed over running again; as a Fork once the run
        has ended. A run that has ended can skip a stage that failed too."""
        stage = target(run, change)
        ended = run.status in TERMINAL
        violations: list[str] = []
        if change.kind in RERUNS:
            keep = tuple(c.stage_index for c in run.changes if c.kind == "skip")
            event: RunEvent = Rerun(stage.index, keep=keep)
            start = rerun_from(kinds_of(run), [s.status for s in run.stages], stage.index)
            again = rerun_again([s.status for s in run.stages], start, keep)
            resets = [s for s, a in zip(run.stages[start:], again, strict=True) if s.status != a]
            before = {s.name: s.status for s in resets}
            not_now = None
            if stage.status not in ("done", "failed"):
                not_now = f"{stage.name} has not {'run' if ended else 'finished'}"
            elif change.kind == "follow_up" and stage.type != "swarm":
                not_now = f"{stage.name} has no agent session to continue: rerun it instead"
            elif change.kind == "follow_up" and stage.reused_from:
                not_now = f"{stage.name} was Reused, so no agent session is here to continue:"
                not_now += " make it again instead"
        else:
            event, start = Skip(stage.index), stage.index
            before = {stage.name: stage.status}
            if ended:
                fine = stage.status in ("pending", "failed")
                not_now = None if fine else f"{stage.name} is {stage.status}"
            else:
                not_now = None if stage.status == "pending" else f"{stage.name} has started"
            kept = [s for s in run.stages if s.status != "skipped"]  # no longer gate or make
            every = [StageDef(s.name, s.type, s.config) for s in kept]
            known = set(self.check(run, every)[0])
            without = [d for d, s in zip(every, kept, strict=True) if s is not stage]
            violations = [v for v in self.check(run, without)[0] if v not in known]
        if ended:
            return stage, event, before, not_now or self._unforkable(run, start), violations, start
        if not_now is None:
            try:
                transition(kinds_of(run), state_of(run), event)
            except Illegal as exc:
                not_now = str(exc)
        return stage, event, before, not_now, violations, None

    def _propose_step(self, run: Run, change: RunChange) -> ChangeProposal:
        stage, _, before, not_now, violations, fork = self._step(run, change)
        after = dict.fromkeys(before, "pending" if change.kind in RERUNS else "skipped")
        problems = ([not_now] if not_now else []) + violations
        top = self.top(run)
        left = None if top.budget_usd is None else max(0.0, top.budget_usd - top.spent_usd)
        if fork is not None:  # the Fork starts afresh, on the Budget `_new_fork` gives it
            try:
                left = self.budget_for(run.world_id, workflow=run.budget_usd)
            except MonthSpent as exc:
                left = 0.0
                problems.append(str(exc))
        cost = None
        if change.kind in RERUNS:
            spent = self.stage_spend(run.id)
            reset = [s for s in run.stages if s.name in before]
            cost = sum(spent.get(s.id, 0.0) / visits(run, s) for s in reset)
        return ChangeProposal(
            change, stage.name, before, after, problems, run.revision, fork is None,
            cost_usd=cost, budget_left_usd=left,
            fork_from=None if fork is None else run.stages[fork].name,
        )  # fmt: skip

    def _apply_step(self, run: Run, change: RunChange, by: str) -> AppliedChange:
        """Record the Rerun, Follow-up or Skip, then tell the run's workflow, which resets or
        passes over the stages once it is free (a Skip while a stage runs lands when it ends).
        On a run that has ended it starts the Fork instead."""
        stage, event, before, not_now, violations, fork = self._step(run, change)
        if not_now:
            raise Illegal(not_now)
        if violations:
            raise ValueError("; ".join(violations))
        payload = {"note": str(change.payload.get("note") or "").strip()}
        if change.kind == "follow_up" and not payload["note"]:
            raise ValueError("a follow-up needs the change you ask for")
        applied = AppliedChange(
            new_id("change"), run.id, change.kind, stage.id, stage.index, stage.name,
            payload if change.kind in RERUNS else {}, before, by, _now(), run.revision + 1,
        )  # fmt: skip
        if fork is not None:
            return self._fork_with(run, fork, defs(run), applied)
        if not self.storage.add_change(applied, run.revision):
            raise Illegal(moved(self._run(run.id), run.revision))
        # ponytail: a DBOS outage here leaves the change recorded but not taken; the run page
        # still shows the stage as it was, so apply it again once DBOS is reachable.
        if isinstance(event, Rerun):
            message = {"action": "rerun", "to": event.to, "change": applied.id}
            self._send(run.id, {**message, "keep": list(event.keep)})
        else:
            self._send(run.id, {"action": "skip", "index": stage.index, "change": applied.id})
        return applied

    def _checked(
        self, run: Run, change: RunChange, stage: RunStageView, stages: list[StageDef]
    ) -> tuple[list[str], list[StageDef]]:
        """The workflow check of `stages`, the run's with `change` in, and `stages` as it parsed
        them. The run's skipped stages, but for the target, are left out of the check: they no
        longer gate or make anything. A Restructure's stages from the target on are all new."""
        mine = len(stages) if change.kind == "stage_edit" else stage.index
        kept = [
            i
            for i in range(len(stages))
            if i >= mine or i == stage.index or run.stages[i].status != "skipped"
        ]
        violations, parsed = self.check(run, [stages[i] for i in kept])
        checked = list(stages)
        for i, d in zip(kept, parsed, strict=True):
            checked[i] = d
        return violations, checked

    def _refusal(
        self, run: Run, change: RunChange, stage: RunStageView, stages: list[StageDef]
    ) -> tuple[str | None, int | None]:
        """Why the run's state refuses the change, and the index a Fork would run anew from, None
        when it applies in place. `stages` are the run's with the change in, as given, so the
        stages before it compare equal. A change never touches the running stage, and a Fork
        never starts at a publish: it opens the gate before it again (ADR 0007)."""
        if change.kind != "restructure" and run.status not in TERMINAL:
            return self._not_editable(run, stage), None
        old = [StageDef(s.name, s.type, s.config) for s in run.stages]
        pairs = enumerate(zip(old, stages, strict=False))
        first = next((i for i, (a, b) in pairs if a != b), min(len(old), len(stages)))
        unfinished = next((s for s in run.stages if s.status not in ("done", "skipped")), None)
        index = min(first, len(stages) if unfinished is None else unfinished.index)
        if problem := self._family(run):
            return problem, index
        if old == stages:
            return "nothing would change", index
        if index >= len(stages):
            return "the Fork would have nothing to run", index
        ungated = stages[index].config.get("unattended") is True
        if (
            index
            and not ungated
            and (shown := self.previews(run, stages[index], {}))
            and not shown.private
        ):
            index -= 1  # the gate the publish follows asks a person again, with a fresh preview
        if run.status in TERMINAL:
            return None, index
        if unfinished is not None and unfinished.status == "running":
            return f"{unfinished.name} is running: pause first or add a task", index
        started = [s.name for s in run.stages[first:] if s.status not in ("pending", "skipped")]
        if started:
            return f"{started[0]} has started; a Restructure changes only the stages to come", index
        return None, index

    def _fork_with(
        self, source: Run, index: int, stages: list[StageDef], change: AppliedChange
    ) -> AppliedChange:
        """Start the Fork a change continues in, from stage `index` with `stages`, record the
        change on `source` with a link to it, and end `source` if it is still live."""
        fork = self._new_fork(source)
        change = replace(change, fork=RunLink(fork.id, fork.world_id, fork.name))
        saved = self.storage.fork_change(fork, source, index, stages, change)
        if saved is None:
            raise Illegal(moved(self._any(source.id), change.revision - 1))
        copy_run_files(self.data_dir, source, saved, index, self._older(source))
        self._attach(source, saved)
        if change.kind == "artifact_edit":  # the Fork's copy of the file gets the new text
            path = stage_folder(self.data_dir, saved, change.stage_index) / "artifacts"
            (path / change.payload["path"]).write_text(change.payload["text"])
        self._enqueue(saved)
        if source.status not in TERMINAL:
            with suppress(Illegal):  # it ended meanwhile; the change and its Fork still stand
                self.abort(source.id)
        return change

    def _not_editable(self, run: Run, stage: RunStageView) -> str | None:
        """Why the stage cannot be edited now: it has started, or it is the publish the waiting
        gate is confirming, whose preview was sent when the gate opened (ADR 0007)."""
        if problem := not_pending(stage):
            return problem
        gate = run.stages[stage.index - 1] if stage.index else None
        if gate and gate.status == "waiting" and self.preview_after(run, gate.index):
            return f"{gate.name} is confirming {stage.name}: answer or send back the gate first"
        return None

    def pause(self, run_id: str) -> Run:
        """Pause takes effect at once at a gate, otherwise at the running stage's next agent
        step (`check_stop`); the stage runs again, its agents resuming, on resume."""
        run = self._control(run_id, Paused(), "pause")
        self.storage.set_stop(run_id, "pause")  # after the send: a stop with no pause would loop
        self._cascade(run_id, self.pause)
        return run

    def resume(self, run_id: str) -> Run:
        run = self._run(run_id)
        transition(kinds_of(run), state_of(run), Resumed())  # raises Illegal when it cannot apply
        # Only a legal resume lifts a pause, and never an abort: an illegal one mid-stage would
        # let the agents go on. Before the send, so the rerun stage does not stop at once.
        if self.storage.stop_of(run_id) == "pause":
            self.storage.set_stop(run_id, None)
        self._send(run_id, {"action": "resume"})
        self._cascade(run_id, self.resume)
        return run

    def _cascade(self, run_id: str, act: Callable[[str], Run]) -> None:
        """Pause or resume every live child run too, as abort does: a pause means the same with
        or without child runs (ADR 0031). A child that cannot take it (queued, ended) is left."""
        for child in self.storage.child_run_ids(run_id):
            try:
                act(child)
            except (Illegal, KeyError):
                pass

    def abort(self, run_id: str, person: bool = False) -> Run:
        """Abort the run and every child run it started (ADR 0013). A `person` aborting it at
        a gate rejects there: the Entries it holds move to the status its `entry.reject` names.

        The run hears its abort before its child's end, so it ends aborted rather than failed.
        """
        # Asked before the run is read: a workflow that ended meanwhile saved its end first.
        why = self.stranded(run_id)
        try:
            run = self._run(run_id)
        except Illegal:
            self._abort_children(run_id)  # a finished run's live descendants still stop
            raise
        state, _ = transition(kinds_of(run), state_of(run), Aborted())
        at = next((s.index for s in run.stages if s.status == "waiting"), None)
        if person and at is not None and not run.over_budget:
            try:
                self._move_entries(run, self.storage.stage_def(run_id, at)[1], "reject", None, "")
            except (KeyError, ValueError) as exc:  # the abort goes on: it stops spending
                log.warning("run %s aborted, its Entries stay where they are: %s", run_id, exc)
        # A queued run has no workflow thread yet; a stranded one has none that will ever read
        # the abort (ADR 0034). Either way it ends here, as its workflow would have ended it.
        if run.status != "queued" and why is not None:
            log.warning("run %s ends aborted here: %s", run_id, why)
        if run.status == "queued" or why is not None:
            run = self._end_here(run, state)
        else:
            self._send(run_id, {"action": "abort"})
            self.storage.set_stop(run_id, "abort")
        self._abort_children(run_id)
        return run

    def stranded(self, run_id: str) -> str | None:
        """Why no workflow will ever read the run's control messages, or None when one will:
        its DBOS workflow is pending or enqueued under this code's application version, so the
        api executes it now or once it launches (ADR 0034)."""
        found = self.client.list_workflows(
            workflow_ids=[run_id], load_input=False, load_output=False
        )
        if not found:
            return "it has no workflow"
        flow = found[0]
        if flow.status not in ("PENDING", "ENQUEUED"):
            return f"its workflow ended {flow.status}"
        if flow.app_version not in (None, APP_VERSION):
            return f"its workflow is of application version {flow.app_version}, not {APP_VERSION}"
        return None

    def end_stuck(self, run: Run, why: str, cancel: bool = True) -> Run:
        """End a live run no workflow will read as failed, stuck, so it never waits silently:
        its running or waiting stage says `why` and that a fork goes on (ADR 0034)."""
        log.warning("run %s is stuck and ends failed: %s", run.id, why)
        stages = tuple("failed" if s.status in ("running", "waiting") else s.status
                       for s in run.stages)  # fmt: skip
        error = f"Stuck: no workflow will read this run's messages ({why}). Fork it to go on."
        state = replace(state_of(run), status="failed", stages=stages)
        return self._end_here(run, state, error, cancel)

    def _end_here(
        self, before: Run, state: RunState, error: str | None = None, cancel: bool = True
    ) -> Run:
        """End a run no workflow will end: cancel its workflow (unless it is that workflow
        dying), so no launch brings it back, then save, record and notify the end as the
        workflow would, and tell its parent."""
        if cancel:
            self.client.cancel_workflow(before.id)
        ended = self.storage.save_state(before.id, state, error)
        if ended is None:
            raise KeyError(f"run not found: {before.id}")
        if closed := gate_closed(before, ended):
            self.notify(closed)  # a Remote Approval's message stops asking
        event = ended_event(ended)
        self.storage.record(event)
        self.notify(event)
        if ended.parent_run_id is not None:  # no workflow is there to tell the parent
            message = {"action": "child", "child": ended.id, "status": ended.status}
            self._send(ended.parent_run_id, message)
        return ended

    def _move_entries(
        self, run: Run, gate: StageDef, answer: str, by: str | None, note: str, check: bool = False
    ) -> None:
        """Move the Entries `run` holds to the status gate `gate` names for `answer`, if any
        (issue 541), or with `check` only refuse it. Raises ValueError when a list does not
        declare it, before anything moves."""
        status = (gate.config.get("entry") or {}).get(answer) if gate.type == "gate" else None
        if status and self.lists is not None:
            self.lists.move_held(
                run.world_id, run.id, status, by=by or "operator", note=note, check=check
            )

    def delete_world(self, world_id: str) -> None:
        """Cancel the world's unfinished runs, then drop its rows and its queue. Through the DBOS
        client, so it reaches runs hosted by another process too (the MCP server deleting a
        world)."""
        for run_id in self.storage.active_run_ids(world_id):
            self.client.cancel_workflow(run_id)
            self._send(run_id, WAKE)  # a run blocked waiting for a message sees the cancel
        self.storage.delete_world(world_id)
        # A queue left behind keeps a DBOS thread polling it, a write transaction every poll,
        # for as long as the app runs; deleting its row stops that thread.
        try:
            self.client.delete_queue(queue_name(world_id))
            self.client.delete_queue(slot_queue(world_id))
        except OperationalError as exc:
            if "no such table" not in str(exc):  # DBOS never launched here, so no queue either
                raise

    def _abort_children(self, run_id: str) -> None:
        for child in self.storage.child_run_ids(run_id):
            try:
                self.abort(child)
            except Illegal:
                pass  # the child already ended; abort still walked its children

    def archive(self, run_id: str) -> Run:
        """Archive a finished run and every run below it: left out of the runs list, still
        served by id. Raises KeyError for an unknown run, Illegal while any of them is live."""
        self._any(run_id)
        family = self.family(run_id)
        for member in family:
            if (run := self.storage.get_run(member)) is not None and run.status not in TERMINAL:
                raise Illegal(f"only a finished run is archived; {run.name} is {run.status}")
        return self.storage.set_archived(family, _now())[0]

    def record_skill_packs(self, run_id: str, packs: dict[str, str]) -> Run | None:
        """Record the Skill Pack versions (pack name to version) a stage of the run loaded,
        beside the package versions its workflow version pins. None for an unknown run."""
        return self.storage.record_skill_packs(run_id, packs)

    def restore(self, run_id: str) -> Run:
        """Undo `archive` for the run and every run below it. Raises KeyError."""
        self._any(run_id)
        return self.storage.set_archived(self.family(run_id), None)[0]

    def family(self, run_id: str) -> list[str]:
        """The run and every run below it: the runs whose spend counts against its Budget, since
        a child run spends its parent's (ADR 0013)."""
        return [run_id, *(r for c in self.storage.child_run_ids(run_id) for r in self.family(c))]

    def top(self, run: Run) -> Run:
        """The run at the top of `run`'s family, which holds the Budget (ADR 0013)."""
        while run.parent_run_id is not None and (up := self.storage.get_run(run.parent_run_id)):
            run = up
        return run

    def check_stop(self, run_id: str) -> str | None:
        """The cost hook calls this after every estimate. Refreshes the spend of the run and of
        each run above it, warns once at the run's warn amount, else 80 percent of the Budget
        (`budget.warning`), and returns why every agent must stop: the run was paused or
        aborted, or the Budget is spent. None while they may go on."""
        reason = self._over_budget(run_id)
        match self.storage.stop_of(run_id):
            case "pause":
                return "The run was paused. It resumes when the run is resumed."
            case "abort":
                return "The run was aborted."
        return reason

    def _over_budget(self, run_id: str) -> str | None:
        run, top = self.storage.get_run(run_id), None
        while run is not None:
            top = self.storage.set_spent(run.id, self.spend(self.family(run.id))) or run
            run = self.storage.get_run(run.parent_run_id) if run.parent_run_id else None
        if top is None or top.budget_usd is None:
            return None
        level = budget.level(top.spent_usd, top.budget_usd, top.budget_warn_usd)
        if level == "ok":
            return None
        if self.storage.mark_warned(top.id, top.budget_usd):
            payload = {
                "run_id": top.id,
                "name": top.name,
                "spent_usd": top.spent_usd,
                "budget_usd": top.budget_usd,
            }
            event = Event.new(
                "budget.warning", world_id=top.world_id, run_id=top.id, payload=payload
            )
            self.storage.record(event)
            self.notify(event)  # a notifier outage must not stop the agents
        if level == "spent":
            spent = f"The run's budget of ${top.budget_usd:.2f} is spent."
            return f"{spent} It resumes once money is added."
        return None

    def resume_setup_waits(self, ready: Callable[[str, str], bool]) -> list[str]:
        """Run again each connector stage waiting at a `setup` gate whose connector
        `ready(world id, connector name)` says has its Setup now, as budget gates go on once money
        is added: after a Setup is saved or a sign-in finished, and on each upkeep, so a fix
        made while the api was down, or off the Connectors page, counts too. The runs it
        resumed. A failed check or send leaves that gate waiting for the next."""
        resumed = []
        for gate in self.storage.open_gates():
            if gate.kind != SETUP:
                continue
            try:
                calls = str(
                    self.storage.stage_def(gate.run_id, gate.stage_index)[1].config["calls"]
                )
                if ready(gate.world_id, calls):
                    self._send(
                        gate.run_id, {"action": "decide", "index": gate.stage_index, "retry": True}
                    )
                    resumed.append(gate.run_id)
            except Exception:
                log.exception(
                    "run %s: could not run its stage waiting for Setup again", gate.run_id
                )
        return resumed

    def set_budget(self, run_id: str, usd: float) -> Run:
        """Set the Budget of the run's family (held by its top run) to `usd`. Every run of the
        family waiting at a budget gate goes on. Raises ValueError unless `usd` is above what
        the family has spent, so setting the same total twice adds nothing twice."""
        run = self._run(run_id)
        top = self.top(run)
        if usd <= top.spent_usd:
            raise ValueError(f"the run has spent ${top.spent_usd:.2f}; set a budget above that")
        self.storage.set_budget(top.id, usd)
        released = []
        for member in self.family(top.id):
            waiting = self.storage.get_run(member)
            if waiting is not None and waiting.over_budget and waiting.status not in TERMINAL:
                self._send(member, {"action": "budget"})
                released.append(member)
        if any(m != top.id for m in released):
            self._family_gate_closed(top)
        return self._run(run_id)

    def _family_gate_closed(self, top: Run) -> None:
        """`gate.closed` for the one budget gate a family's children wait at, shown on its top
        run, which the runs themselves never announce (ADR 0013, 0031)."""
        active = next((s for s in top.stages if s.status in ("running", "waiting")), None)
        if active is None:
            return
        self.notify(
            Event.new(
                "gate.closed",
                world_id=top.world_id,
                run_id=top.id,
                payload={
                    "run_id": top.id,
                    "name": top.name,
                    "stage_index": active.index,
                    "visit": top.send_backs,
                    "stage": active.name,
                    "resolution": {"outcome": "budget_added"},
                },
            )
        )

    def baseline(self, run_id: str) -> Run | None:
        """The newest finished baseline run of the run's workflow, to measure it against."""
        run = self.storage.get_run(run_id)
        if run is None:
            raise KeyError(f"run not found: {run_id}")
        return self.storage.latest_baseline(run.workflow_id)

    @property
    def client(self) -> DBOSClient:
        if self._client is None:
            self._client = DBOSClient(
                system_database_url=f"sqlite:///{self.system_db}",
                application_name=APP_NAME,
                lazy=True,
            )
        return self._client

    def schedule(self, workflow_id: str, cron: str | None) -> None:
        """Make DBOS start a run of the workflow's current version on `cron` (UTC; six fields
        put seconds first), replacing any earlier schedule; None removes it. Takes effect
        within the API's scheduler poll. Raises ValueError for a cron DBOS refuses."""
        name = SCHEDULE_PREFIX + workflow_id
        try:
            self.client.delete_schedule(name)
            if cron is not None:
                self.client.create_schedule(
                    schedule_name=name,
                    workflow_name=SCHEDULED_WORKFLOW,
                    schedule=cron,
                    context={"workflow_id": workflow_id},
                    application_name=APP_NAME,
                )
        except OperationalError as exc:
            # DBOS has never launched here, so its tables are not there yet (a save from the
            # MCP process before the API's first start). `sync_schedules` at launch catches up.
            # Anything else (a busy database) raises: the cron would otherwise silently wait.
            if "no such table" not in str(exc):
                raise
            log.info("DBOS is not launched; %s is scheduled at the next launch", workflow_id)
        except Exception as exc:  # DBOSException: an invalid cron is the only cause left
            raise ValueError(str(exc)) from exc

    def schedules(self) -> dict[str, str]:
        """Every workflow DBOS has a schedule for, to its cron expression."""
        found = self.client.list_schedules(schedule_name_prefix=SCHEDULE_PREFIX)
        return {s["schedule_name"][len(SCHEDULE_PREFIX) :]: s["schedule"] for s in found}

    def sync_schedules(self, wanted: dict[str, str]) -> None:
        """Make DBOS's schedules exactly `wanted` (workflow id to cron): the workflows table is
        the source of truth, so a schedule edited while the API was down, or a workflow deleted
        with its world, is reconciled at launch."""
        current = self.schedules()
        for workflow_id in set(current) | set(wanted):
            if current.get(workflow_id) != wanted.get(workflow_id):
                self.schedule(workflow_id, wanted.get(workflow_id))

    def close(self) -> None:
        if self._client is not None:
            self._client.destroy()
            self._client = None

    def _control(self, run_id: str, event: RunEvent, action: str) -> Run:
        run = self._run(run_id)
        transition(kinds_of(run), state_of(run), event)  # raises Illegal when it cannot apply
        self._send(run_id, {"action": action})
        return run

    def _run(self, run_id: str) -> Run:
        return live(self._any(run_id))

    def _any(self, run_id: str) -> Run:
        """The run, live or ended; KeyError when there is none."""
        run = self.storage.get_run(run_id)
        if run is None:
            raise KeyError(f"run not found: {run_id}")
        return run

    def _send(self, run_id: str, message: dict[str, Any]) -> None:
        self.client.send(run_id, message, topic=CONTROL_TOPIC)

    def _artifact_before(self, run: Run, index: int, path: str) -> Path:
        """The file at `path` (relative to the world folder), which must be an artifact of a
        stage of this run before stage `index`."""
        folder = run_folder(self.data_dir, run).resolve()
        file = (folder.parent.parent / path).resolve()
        parts = file.relative_to(folder).parts if file.is_relative_to(folder) else ()
        earlier = {s.id for s in run.stages if s.index < index}
        if not (len(parts) >= 3 and parts[0] in earlier and file.is_file()):
            raise ValueError(f"{path} is not an artifact of this run before this gate")
        return file

    def _cards(
        self, run: Run, index: int, kind: str, picks: int, picked: list[str],
        rejects: list[dict[str, str]], choice: str | None,
    ) -> Decision:  # fmt: skip
        """The cards of a pick gate's answer, checked, as the decision records them (only its
        card fields are set): `picked` in order, the `rejects` with their reasons, the rest of
        what the gate offered Parked, but a card a pick by name alone names. Raises ValueError
        as `decide` says."""
        if kind != "pick":
            if rejects or len(picked) > 1:
                raise ValueError("only a pick gate takes several cards or rejects")
            return Decision("", index, "", kind, None, "", None, "", "")
        if len(picked) > picks:
            raise ValueError(f"this gate takes at most {picks} pick{'s' if picks > 1 else ''}")
        if len(set(picked)) < len(picked):
            raise ValueError("a card is picked twice")
        rejected = [
            {"artifact": str(r.get("artifact") or ""), "reason": str(r.get("reason") or "").strip()}
            for r in rejects
        ]
        out = [r["artifact"] for r in rejected]
        if both := [p for p in picked if p in out]:
            raise ValueError(f"{both[0]} is both picked and rejected")
        if len(set(out)) < len(out):
            raise ValueError("a card is rejected twice")
        offered = self.offered(run, index)
        for path in [*picked, *out]:
            self._artifact_before(run, index, path)
            if offered and path not in offered:
                raise ValueError(f"{path} is not a card this gate offered")
        world = run_folder(self.data_dir, run).parent.parent
        titles = {p: artifact_title(world / p) for p in [*offered, *picked, *out]}
        named = (choice or "").strip() if not picked else None
        parked = [p for p in offered if p not in picked and p not in out and titles[p] != named]
        return Decision(
            "", index, "", kind, None, "", None, "", "", None, None, None,
            picked, parked, rejected, {p: titles[p] for p in [*picked, *parked, *out]},
        )  # fmt: skip

    def _write_decision(self, run: Run, decision: Decision) -> Decision:
        """Record the decision row, then its markdown file."""
        folder = stage_folder(self.data_dir, run, decision.stage_index)
        folder.mkdir(parents=True, exist_ok=True)
        attempt = sum(d.stage_index == decision.stage_index for d in run.decisions) + 1
        path = folder / ("decision.md" if attempt == 1 else f"decision-{attempt}.md")
        decision = replace(decision, path=str(path))
        # Illegal: already answered, or the run moved since `run` was read (a Rerun landed)
        self.storage.add_decision(run.id, decision, run.send_backs, run.revision)
        path.write_text(decision_markdown(run, decision))
        return decision


STEPS = (*RERUNS, "skip")
"""The Run Changes that move the run's stages rather than edit them, through its workflow."""


def in_family(run: Run) -> str | None:
    """Why a child run cannot be forked: the Fork would have no parent, so the parent's Item
    or stage would never see it (issue 523). It goes again from the parent's gate instead."""
    if run.parent_run_id is None:
        return None
    name = run.parent.name if run.parent else run.parent_run_id
    return (
        f"this run is a child of {name}: a Fork of it would not reach {name}. Send its Item"
        f" back (or retry it) from {name}'s gate instead"
    )


def returned(item: Item, view: ItemView) -> bool:
    """Whether a fan-out Item settled with its Entry back in its World List: a child worked it
    and failed or was aborted, so the List holds what comes next (ADR 0036), not the stage."""
    return (
        item.entry is not None
        and view.child is not None
        and view.status
        in (
            "failed",
            "aborted",
        )
    )


def unforkable(run: Run, index: int) -> str | None:
    """Why a Fork of the run cannot run anew from stage `index`: nothing is left to run, or a
    stage before it has not finished, as a Fork copies only finished stages."""
    if problem := in_family(run):
        return problem
    if index >= len(run.stages):
        return "the Fork would have nothing to run"
    unfinished = next((s for s in run.stages[:index] if s.status not in ("done", "skipped")), None)
    return None if unfinished is None else f"{unfinished.name} has not finished"


def again_from(source: Run, fresh: str | None, by: str | None) -> dict[str, Any]:
    """A Run Again's record of the run it runs again and the stage it makes fresh."""
    return {
        "run_id": source.id,
        "name": source.name,
        "workflow_version": source.workflow_version,
        "fresh": fresh,
        "at": _now(),
        "by": by or "operator",
    }


def reuses(stages: list[StageDef]) -> bool:
    """Whether a workflow version opts in to reuse (ADR 0038): its `reuse: true` is copied into
    each stage at parse time."""
    return any(s.config.get("reuse") is True for s in stages)


def _whole(folder: Path) -> bool:
    """Whether a stage folder holds files and none was pruned by retention (whose sidecar then
    says `deleted:`)."""
    files = [f for f in folder.rglob("*") if f.is_file()] if folder.is_dir() else []
    pruned = (
        f for f in files if f.suffix == ".md" and "\ndeleted:" in f.read_text(errors="replace")
    )
    return bool(files) and next(pruned, None) is None


def defs(run: Run) -> list[StageDef]:
    return [StageDef(s.name, s.type, s.config) for s in run.stages]


def target(run: Run, change: RunChange) -> RunStageView:
    stage = next((s for s in run.stages if s.id == change.stage), None)
    if stage is None:
        raise ValueError(f"no stage {change.stage} in this run")
    return stage


def visits(run: Run, stage: RunStageView) -> int:
    """How often the stage has run: once, plus each send-back and Rerun that reset it after it
    ran, so its cost so far over this is its average cost."""
    index = {s.name: s.index for s in run.stages}
    back = sum(
        1
        for d in run.decisions
        if d.send_back_to
        and index.get(d.send_back_to, stage.index + 1) <= stage.index < d.stage_index
    )
    return 1 + back + sum(1 for c in run.changes if c.kind in RERUNS and stage.name in c.before)


def edited(run: Run, change: RunChange) -> tuple[RunStageView, list[StageDef]]:
    """The stage a Run Change targets and the run's stages with the change in them. A
    Restructure's stages replace the run's from the target on; the run's Retro stays last."""
    if change.kind not in ("stage_edit", "restructure"):
        raise ValueError(f"a {change.kind} cannot be applied yet")
    stage = target(run, change)
    defs = [StageDef(s.name, s.type, s.config) for s in run.stages]
    if change.kind == "stage_edit":
        return stage, [
            replace(d, config=change.payload) if d is defs[stage.index] else d for d in defs
        ]
    new = change.payload.get("stages")
    if not isinstance(new, list) or not all(
        isinstance(d, dict) and d.get("name") and d.get("type") for d in new
    ):
        raise ValueError("a Restructure's stages each need a name and a type")
    tail = [
        StageDef(d["name"], d["type"], {k: v for k, v in d.items() if k not in ("name", "type")})
        for d in new
    ]
    if not tail:
        raise ValueError("a Restructure needs at least one stage")
    retro = [d for d in defs[stage.index :] if d.type == "retro"]
    return stage, [*defs[: stage.index], *tail, *retro]


def shown(
    run: Run, change: RunChange, stage: RunStageView, stages: list[StageDef]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A change's before and after: the stage's config, or for a Restructure the stages from
    the target on (the Retro left out) in the workflow's stage shape."""
    if change.kind != "restructure":
        return stage.config, stages[stage.index].config

    def listed(defs: list[RunStageView] | list[StageDef]) -> dict[str, Any]:
        return {
            "stages": [
                {"name": d.name, "type": d.type, **d.config} for d in defs if d.type != "retro"
            ]
        }

    return listed(run.stages[stage.index :]), listed(stages[stage.index :])


def live(run: Run) -> Run:
    """The run, while it has not ended; Illegal once it has."""
    if run.status in TERMINAL:
        raise Illegal(f"run is {run.status}")
    return run


def not_pending(stage: RunStageView) -> str | None:
    """Why the stage can no longer be edited, None while it has not started (ADR 0027)."""
    if stage.status == "running":
        return f"{stage.name} is running: pause first or add a task"
    if stage.status != "pending":
        return f"{stage.name} is {stage.status}; only a stage that has not started can be edited"
    return None


def not_finished(stage: RunStageView) -> str | None:
    """Why the files of the stage cannot be edited, None once it has finished (ADR 0027)."""
    if stage.status != "done":
        return f"{stage.name} is {stage.status}; only a file a finished stage made can be edited"
    return None


def artifact_type(text: str) -> str:
    """The `type` in a markdown artifact's frontmatter, else `file`, as Memory reads it."""
    if text.startswith("---\n"):
        for line in text[4:].split("\n---\n", 1)[0].splitlines():
            if line.startswith("type: "):
                try:
                    return str(json.loads(line[6:]))
                except ValueError:
                    return line[6:].strip().strip("'")
    return "file"


def moved(run: Run, revision: int) -> str:
    """What happened to the run since `revision`: the latest change applied since, else where
    the run is now."""
    since = [c for c in run.changes if c.revision > revision]
    live = next((s for s in run.stages if s.status in ("running", "waiting")), None)
    if since:
        done = {
            "rerun": "re-run",
            "follow_up": "followed up",
            "skip": "skipped",
            "message": "messaged",
        }.get(since[-1].kind, "edited")
        what = f"{since[-1].stage_name} was {done} by {since[-1].by}"
    else:
        what = f"it is now at {live.name}" if live else f"it is now {run.status}"
    return f"The run moved on since this was proposed: {what}."


def artifact_title(file: Path) -> str:
    """The `title` in a markdown artifact's frontmatter (or its sidecar's), else the name of
    the file, or of the binary a sidecar carries. Frontmatter values are JSON (Memory writes
    them so), read here without importing Memory."""
    sidecar = file.with_name(f"{file.name}.md")
    if file.suffix != ".md" and sidecar.is_file():
        file = sidecar
    for line in file.read_text(errors="replace").split("\n---\n", 1)[0].splitlines():
        if line.startswith("title: "):
            try:
                return str(json.loads(line[7:]))
            except ValueError:
                return line[7:]
    carried = file.suffix == ".md" and file.with_name(file.name[:-3]).is_file()
    return file.name[:-3] if carried else file.name


def decision_markdown(run: Run, decision: Decision) -> str:
    """Frontmatter is the artifact schema; the outcome is repeated in the body because the graph
    hashes bodies only (V1 spec, Memory context)."""
    front = {
        "type": "decision",
        "world": run.world_id,
        "run": run.id,
        "stage": decision.stage_name,
        "stage_index": decision.stage_index,
        "kind": decision.kind,
        "choice": decision.choice,
        "artifact": decision.artifact,
        "send_back_to": decision.send_back_to,
        "publish": decision.publish,
        "by": decision.by,
        "artifacts": decision.artifacts or None,
        "parked": decision.parked or None,
        "rejected": decision.rejected or None,
        "reused_from": decision.reused_from,
        "created": decision.decided_at,
    }
    lines = [f"{k}: {json.dumps(v)}" for k, v in front.items() if v is not None]
    if decision.send_back_to:
        outcome = f"Sent back to {decision.send_back_to}."
    elif decision.kind == "pick":
        outcome = f"Picked {decision.choice}."
    elif decision.kind == "confirm":
        outcome = "Confirmed."
    elif decision.kind == POSTED:
        said = "It posted" if decision.choice == "posted" else "Post it now"
        outcome = f"Asked whether the post went out: {said}."
    elif decision.kind == SETUP:
        outcome = "Tried again after the Setup."
    elif decision.kind == "skill":
        outcome = f"Skill proposal {decision.choice or 'approved'}."
    else:
        outcome = "Approved."
    if decision.by:
        outcome = f"{outcome[:-1]}, by {decision.by}."
    body = [f"# Decision at {decision.stage_name}", "", outcome]
    if (reused := decision.reused_from) and "standing_answer" in reused:
        who = reused.get("by") or "the operator"
        body += ["", f"Reused: the answer {who} gave at {reused['at']} in run {reused['run_id']}."]
    elif reused:
        body += ["", f"Answered itself, {reused['auto']}: every step after it to the next gate"
                 " was Reused."]  # fmt: skip
    if decision.note:
        body += ["", f"Note: {decision.note}"]
    title = decision.titles.get
    if len(decision.artifacts) > 1:
        body += ["", "Picked, in order:", *(f"{i}. {title(p, p)}" for i, p in
                                            enumerate(decision.artifacts, 1))]  # fmt: skip
    if decision.parked:
        body += ["", "Parked:", *(f"- {title(p, p)}" for p in decision.parked)]
    if decision.rejected:
        body += ["", "Rejected:"] + [
            f"- {title(r['artifact'], r['artifact'])}" + (f": {r['reason']}" if r["reason"] else "")
            for r in decision.rejected
        ]
    return "---\n" + "\n".join(lines) + "\n---\n\n" + "\n".join(body) + "\n"


OUTCOMES = {
    "approve": "approved",
    "approve_items": "approved",
    "pick": "picked",
    "confirm": "confirmed",
    "skill": "answered",
}


def gate_closed(before: Run, after: Run) -> Event | None:
    """`gate.closed` when the gate `before` waited at is no longer waiting in `after`: answered
    (by whom, when it was answered from outside the web UI), sent back, given money or aborted.
    A Notification only, for a Remote Approval to update the message it posted; never recorded."""
    index = next((s.index for s in before.stages if s.status == "waiting"), None)
    if index is None:
        return None
    same = (after.stages[index].status, after.send_backs, after.over_budget)
    if same == ("waiting", before.send_backs, before.over_budget):
        return None
    decision = next((d for d in reversed(after.decisions) if d.stage_index == index), None)
    rerun = next((c for c in reversed(after.changes) if c.kind in RERUNS), None)
    resolution: dict[str, Any] = {"outcome": "aborted"}
    again = after.stages[index].status == "running" and after.send_backs == before.send_backs
    if after.status != "aborted" and before.over_budget:
        resolution = {"outcome": "budget_added"}
    elif after.status != "aborted" and again and before.stages[index].config.get("approve"):
        # Items of a fan-out stage with `approve` were sent back (review_items): no decision.
        resolution = {"outcome": "sent_back", "send_back_to": before.stages[index].name}
    elif after.status != "aborted" and rerun and (not decision or rerun.at > decision.decided_at):
        resolution = {
            "outcome": "rerun",
            "send_back_to": rerun.stage_name,
            "note": rerun.payload["note"],
            "by": rerun.by,
        }
    elif after.status != "aborted" and decision is not None:
        resolution = {
            "outcome": "sent_back"
            if decision.send_back_to
            else OUTCOMES.get(decision.kind, "answered"),
            "choice": decision.choice,
            "send_back_to": decision.send_back_to,
            "note": decision.note,
            "by": decision.by,
        }
        if len(decision.artifacts) > 1:
            resolution["picked"] = [decision.titles.get(a, a) for a in decision.artifacts]
    elif after.status != "aborted":  # an items gate settled again at launch (issue 656)
        resolution = {"outcome": "settled", "by": "Kriflow"}
    return Event.new(
        "gate.closed",
        world_id=after.world_id,
        run_id=after.id,
        payload={
            "run_id": after.id,
            "name": after.name,
            "stage_index": index,
            "visit": before.send_backs,
            "stage": before.stages[index].name,
            "resolution": resolution,
        },
    )
