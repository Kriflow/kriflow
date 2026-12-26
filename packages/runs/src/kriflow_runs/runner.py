"""The DBOS shell around the stage state machine (ADR 0014).

One DBOS workflow per run, id equal to the run id, enqueued on the world's own queue. Each stage
it executes is a workflow of its own on the world's slot queue, so each world has at most its run
cap of stages at work at once (`cap_for`, a World setting read through the composition root; `cap`
when none is given), while a run waiting at a gate, paused or on a child run holds no slot (#486).
A queued run reads queued until its first stage holds a slot. Queue configs live in DBOS's
system database and reload live, so a changed cap takes effect without a restart. Every side
effect is a DBOS step: loading the run, saving each new state, executing a stage. A crash
resumes from the last completed step, so a finished stage never runs twice. DBOS is a process
singleton, hence one module-level Runner.

A workflow stage starts a child run of another workflow's current version (ADR 0013), links it
to the stage and waits, like a gate, on the run's control topic: the child's workflow sends its
end there. Children wait on their own unpartitioned queue; their stages take slots like any.

The workflow is the only writer of run state. People act through RunControl, whose messages
(decide, pause, resume, abort) arrive on the run's control topic: at a gate or while paused the
workflow waits for them; around a stage it drains what arrived meanwhile.
"""

import json
import logging
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from dbos import DBOS, DBOSConfig, SetWorkflowID

from kriflow_kernel import Event, new_id
from kriflow_runs import budget
from kriflow_runs.control import (
    APP_NAME,
    APP_VERSION,
    CONTROL_TOPIC,
    SCHEDULED_WORKFLOW,
    WAKE,
    Monthly,
    OverBudget,
    Pin,
    Previews,
    RunControl,
    Spend,
    ended_event,
    gate_closed,
    no_previews,
    no_spend,
    queue_name,
    returned,
    run_folder,
    slot_queue,
    stage_folder,
    state_of,
    with_sidecar,
)
from kriflow_runs.machine import (
    TERMINAL,
    Aborted,
    BudgetAdded,
    BudgetSpent,
    GateAnswered,
    GateRaised,
    Illegal,
    ItemsRetried,
    MonthSpent,
    OpenGate,
    Paused,
    Rerun,
    Resumed,
    RunEvent,
    RunStage,
    RunState,
    SentBack,
    Skip,
    StageFailed,
    StageFinished,
    StageStopped,
    Started,
    transition,
)
from kriflow_runs.model import (
    Item,
    ItemView,
    Pinned,
    Run,
    StageDef,
    connector_gate,
    fans,
    items_gate,
    safe_key,
)  # fmt: skip
from kriflow_runs.ports import Notifier, Storage

CHILD_QUEUE = "child-runs"
DEFAULT_CAP = 2
CapFor = Callable[[str], int]
"""(world id) to how many of the world's runs execute at once."""
MAX_DEPTH = 2
"""A child may start a child, no deeper (ADR 0013). Saving refuses deeper nesting already; this
guards a run against workflows edited after it pinned its version."""
DRAIN_SECONDS = 1200.0
"""How long a drain waits for the stages at work before the api stops anyway (20 min: an
Instagram Reel's processing alone can take 10)."""

Connector = Callable[[Run, str, StageDef], str | None]
"""Calls one connector stage. Arguments: the run, the stage id (the idempotency key) and the
stage's definition. Answers the question of a "Did this post go out?" gate when its publish
could not tell whether it posted: the stage then waits at a gate of kind `posted`."""
Swarm = Callable[[Run, str, StageDef], None]
"""Runs one swarm stage to its end, with the same arguments. Raises to fail the stage, or
OverBudget when the run's Budget stopped its agents."""
Retro = Callable[[Run, str, StageDef], bool]
"""Runs the retro stage of a run, with the same arguments. True when it recorded a proposal:
the stage then waits at a gate of kind `skill` until a person decides it (ADR 0008)."""


class Take(Protocol):
    """Copies the named artifacts of a child run into its parent's stage. Arguments: the child,
    the parent, the parent's stage id, the names and, for a fan-out stage's Item, the subfolder
    of the stage's artifacts they go in (the Item's key). Raises to fail the stage."""

    def __call__(
        self, child: Run, parent: Run, stage_id: str, names: list[str], folder: str = "", /
    ) -> None: ...


Items = Callable[[Run, int, StageDef], list[Item]]
"""The Items of the fan-out stage at an index of a run, from its `for_each` source: an earlier
stage's cards, the cards picked at a pick gate, or a JSON list file's elements (ADR 0031).
Raises to fail the stage."""
Preflight = Callable[[Run], list[str]]
"""The checks that failed when each package the run calls was asked before its first stage
(spec Disposable Runs, section 14), each as `package: check: message`; none to start."""

_runner: "Runner | None" = None
# Runs whose workflow thread sits in recv. Shutdown wakes them, because DBOS cannot interrupt a
# recv and Python joins executor threads at exit.
_waiting: set[str] = set()
_waiting_lock = threading.Lock()
_stopping = threading.Event()
# Runs whose workflow thread is in `execute_run`: shutdown waits for them before DBOS goes, and
# `_launch` counts launches, so a thread that outlives its launch knows it (kriflow#659).
_live: set[str] = set()
_launch = 0
# The Drain (Safe Deploys): while `_draining` is set no stage starts; each waits, parked, and a
# shutdown leaves it PENDING for the next launch. `_at_work` is every stage executing in this
# process, by (run, index), with when it started: what a drain waits for. The database cannot
# say: a stage waiting for its `not_before` reads running too.
_draining = threading.Event()
_deadline = 0.0
"""time.monotonic() when the drain started gives up waiting."""
_at_work: dict[tuple[str, int], str] = {}
_parked: set[tuple[str, int]] = set()
_work_lock = threading.Lock()
log = logging.getLogger(__name__)


class LogNotifier:
    """The adapter when no other is given: one log line per notification. The API passes the
    Slack adapter of the Notifications context."""

    log = logging.getLogger("kriflow.notify")

    def notify(self, event: Event) -> None:
        self.log.info("%s %s", event.type, event.payload)


@dataclass(frozen=True)
class _ChildEnded:
    """A child run reached a terminal status. Not a machine event: it becomes StageFinished
    once the artifacts are taken, or StageFailed."""

    child_run_id: str
    status: str


@dataclass(frozen=True)
class _Settle:
    """Launch asks the run to settle the open items gate of its fan-out stage at `index` again
    under today's Item rules (issue 656). Not a machine event: it becomes the answer those rules
    give, or nothing while an Item still needs a person."""

    index: int


Message = RunEvent | _ChildEnded | _Settle
"""What a run's workflow reads from its control topic."""


@dataclass(frozen=True)
class AtWork:
    """A stage executing in this process."""

    run_id: str
    run_name: str
    stage: str
    type: str
    started_at: str


@dataclass(frozen=True)
class Drain:
    """`serving` starts stages; `draining` starts none and waits for those `at_work`; `drained`
    once none are. `seconds_left` until a drain stops waiting, None while serving."""

    state: Literal["serving", "draining", "drained"]
    seconds_left: float | None
    at_work: list[AtWork]


class _Halted(Exception):
    """A pause or abort, not the Budget, stopped the stage's agents (`check_stop`)."""


class _AbortedFirst(Exception):
    """The run's stop is abort, so the stage never starts (kriflow#648): the run ends aborted
    whatever else its queue holds ahead of the abort."""


MOVES_ON = (GateAnswered, SentBack, ItemsRetried, Rerun, Skip, Resumed, BudgetAdded)
"""A person's messages that move a run on. An abort recorded on the run beats each one queued
ahead of it (kriflow#648, ADR 0034)."""


class _Shutdown(BaseException):
    """Leaves a workflow PENDING so the next launch recovers it. DBOS records a workflow's
    Exception as its outcome, but lets a BaseException through unrecorded, like a crash."""


class Runner(RunControl):
    def __init__(
        self,
        storage: Storage,
        system_db: Path,
        connector: Connector,
        data_dir: Path,
        notifier: Notifier | None = None,
        cap: int = DEFAULT_CAP,
        swarm: Swarm | None = None,
        poll_seconds: float = 1.0,
        pin: Pin | None = None,
        take: Take | None = None,
        previews: Previews = no_previews,
        spend: Spend = no_spend,
        monthly: Monthly = lambda _world_id: None,
        cap_for: CapFor | None = None,
        retro: Retro | None = None,
        worlds: Callable[[], list[str]] | None = None,
        items: Items | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        preflight: Preflight | None = None,
    ) -> None:
        """`pin` and `take` serve workflow stages; without `pin` they fail the run. `spend` sums
        the agents' estimated cost of runs, for the Budget. `monthly` is each world's Monthly
        Budget and `cap_for` its run cap (`cap` for every world when left out). `worlds` lists
        the ids of the worlds that exist; given it, launch drops the queues of any others.
        `clock` is the time a stage's `not_before` is waited against. `preflight` asks the run's
        packages before its first stage; without it a run starts unasked."""
        super().__init__(
            storage, system_db, data_dir, notifier or LogNotifier(), previews, spend, monthly
        )
        self.connector = connector
        self.swarm = swarm
        self.retro = retro
        self.pin = pin
        self.take = take
        self.items = items
        self.clock = clock
        self.preflight = preflight
        self.cap_for = cap_for or (lambda _world_id: cap)
        self.poll_seconds = poll_seconds
        self.worlds = worlds
        self._caps: dict[str, int] = {}
        """The cap each world's queue was last registered with."""

    def launch(self) -> None:
        """Start DBOS. Recovers runs interrupted by a crash or a deploy, whatever application
        version they started under, re-enqueues queued ones and ends as stuck any live run no
        workflow will read (ADR 0034)."""
        global _runner, _launch
        _runner = self
        _launch += 1
        _stopping.clear()
        _draining.clear()  # a new process always serves
        config: DBOSConfig = {
            "name": APP_NAME,
            "system_database_url": f"sqlite:///{self.system_db}",
            "application_version": APP_VERSION,
            "notification_listener_polling_interval_sec": min(self.poll_seconds, 1.0),
            "scheduler_polling_interval_sec": max(self.poll_seconds, 1.0),
            "log_level": "WARNING",
            "enable_patching": True,  # runs that ran before stage slots replay without them
        }
        DBOS(config=config)
        _adopt_versions(self.system_db)  # before launch, whose recovery then finds them
        DBOS.launch()
        self._caps.clear()
        if self.worlds is not None:
            self._drop_leaked_queues(self.worlds)
            for world_id in self.worlds():  # a run queue that capped runs before #486 caps none
                self.set_cap(world_id)
        DBOS.register_queue(
            CHILD_QUEUE, polling_interval_sec=self.poll_seconds, on_conflict="always_update"
        )
        self.adopt()
        self.reconcile()
        self.resettle()

    def resettle(self) -> None:
        """Ask every run waiting at a fan-out stage's items gate to settle it again (issue 656):
        a gate opened under older Item rules, or before its Item's child joined the family, goes
        on as those rules say. The workflow decides, so a person's answer that came first wins."""
        for run_id in self.storage.active_run_ids():
            try:
                run = self.storage.get_run(run_id)
                if run is None or run.status != "waiting_gate" or run.over_budget:
                    continue
                index = next((s.index for s in run.stages if s.status == "waiting"), None)
                if index is not None and fans(self.storage.stage_def(run_id, index)[1].config):
                    self._send(run_id, {"action": "settle", "index": index})
            except Exception:  # one bad row never keeps the api from starting
                log.exception("run %s: could not settle its items gate again", run_id)

    def reconcile(self) -> None:
        """End as failed, stuck, every live run that no workflow will ever read (its workflow is
        gone or ended while the run reads live), so it never waits silently: its stage says
        why and that a fork goes on. Call after `adopt`, which gives queued runs a workflow."""
        for run_id in self.storage.active_run_ids():
            try:
                why = self.stranded(run_id)  # before the run is read, as `abort` asks it
                run = self.storage.get_run(run_id)
                if why is None or run is None or run.status in TERMINAL or run.status == "queued":
                    continue
                self.end_stuck(run, why)
            except Exception:  # one bad row never keeps the api from starting
                log.exception("run %s: could not end it as stuck", run_id)

    def drain(self, seconds: float = DRAIN_SECONDS) -> Drain:
        """Start no more stages and let those at work finish, for up to `seconds`. A drain
        already under way keeps its own limit."""
        global _deadline
        with _work_lock:
            if not _draining.is_set():
                _deadline = time.monotonic() + seconds
                _draining.set()
        return self.drain_state()

    def cancel_drain(self) -> Drain:
        """Serve again: the stages parked meanwhile start now."""
        with _work_lock:
            _draining.clear()
        return self.drain_state()

    def drain_state(self) -> Drain:
        with _work_lock:
            work = sorted(_at_work.items(), key=lambda kv: kv[1])
            draining, left = _draining.is_set(), max(0.0, _deadline - time.monotonic())
        if not draining:
            return Drain("serving", None, [])
        at_work = []
        for (run_id, index), started in work:
            run = self.storage.get_run(run_id)
            stage = run.stages[index] if run and index < len(run.stages) else None
            name = run.name if run else run_id
            what = (stage.name, stage.type) if stage else (str(index), "")
            at_work.append(AtWork(run_id, name, *what, started))
        return Drain("draining" if at_work else "drained", round(left, 1), at_work)

    def wait_drained(self) -> Drain:
        """Block until the drain under way is drained or out of time."""
        while (now := self.drain_state()).state == "draining" and now.seconds_left:
            time.sleep(0.2)
        if now.at_work:
            cut = ", ".join(f"{w.run_name}: {w.stage}" for w in now.at_work)
            log.warning("drain limit reached, stopping with stages at work: %s", cut)
        return now

    def shutdown(self, seconds: float = 5.0) -> None:
        """Release the waiting workflows, then stop DBOS. Interrupted runs resume on launch."""
        global _runner
        _stopping.set()
        deadline = time.monotonic() + seconds
        # Keep waking until nothing waits: a run that reaches its recv after one round of
        # wakes (a scheduled run starting mid-shutdown) would otherwise hang the exit.
        while time.monotonic() < deadline:
            with _waiting_lock:
                waiting = list(_waiting)
                live = bool(_live)  # one on its way to its wait sees _stopping there
            with _work_lock:
                parked = bool(_parked)  # gone once they see _stopping, before a relaunch serves
            if not waiting and not parked and not live:
                break
            for run_id in waiting:
                try:
                    DBOS.send(run_id, WAKE, topic=CONTROL_TOPIC)
                except Exception:  # left by a launch that did not wind down in time
                    log.warning("could not wake run %s at shutdown", run_id)
            time.sleep(0.05)
        with _waiting_lock:
            _waiting.clear()  # anything still here belongs to this launch, which is ending
        self.close()
        DBOS.destroy()
        _runner = None

    @staticmethod
    def _drop_leaked_queues(worlds: Callable[[], list[str]]) -> None:
        """Delete the queues of deleted worlds that a delete which kept its queue left behind, each
        still polled by its own thread. Queues are listed before worlds: a world created in
        between has no queue yet, so every queue whose world is missing after is a leak."""
        names = [q.name for q in DBOS.list_queues()]
        live = {q(w) for w in worlds() for q in (queue_name, slot_queue)}
        for name in names:
            if name.startswith((queue_name(""), slot_queue(""))) and name not in live:
                DBOS.delete_queue(name)

    def promote(self, pinned: Pinned, index: int, artifact: Path, promoted_from: str) -> Run:
        """Start a Promote: a run of `pinned` that starts at stage `index` with `artifact` as
        its input. The earlier stages are skipped and the file (with its sidecar) stands in for
        their output, in the last skipped stage's artifacts folder where later stages look for
        inputs, renamed to stage `index`'s `input` (or its one `inputs`) when it names one.
        `promoted_from` is the artifact's path in the world folder, kept as lineage.
        Raises ValueError for an index that skips nothing or everything, a missing file, or a
        stage taking several inputs, which one file cannot stand in for."""
        if not 1 <= index < len(pinned.stages):
            raise ValueError(
                "a promote skips at least one stage and starts at or before the last; to run every"
                " stage, start a run"
            )
        if not artifact.is_file():
            raise ValueError(f"no artifact at {promoted_from}")
        config = pinned.stages[index].config
        names = config.get("inputs") or [config.get("input") or ""]
        if len(names) > 1:
            raise ValueError(
                f"stage '{pinned.stages[index].name}' takes {len(names)} inputs and a promote"
                " brings one file; start a run or fork one instead"
            )
        budget_usd = self.budget_for(pinned.world_id, workflow=pinned.budget_usd)
        now = datetime.now(UTC).isoformat()
        run = Run(
            new_id("run"), pinned.world_id, pinned.workflow_id, pinned.version, pinned.name,
            "queued", now, now, [], promoted_from=promoted_from, budget_usd=budget_usd,
            budget_warn_usd=pinned.budget_warn_usd,
        )  # fmt: skip
        run = self.storage.add_run(run, pinned.stages, skipped=index)
        folder = run_folder(self.data_dir, run) / run.stages[index - 1].id / "artifacts"
        folder.mkdir(parents=True, exist_ok=True)
        files = sorted(with_sidecar(artifact), key=lambda f: len(f.name))
        # The stage finds its input by exact name, but a typed artifact is `<type>-<slug>.md`:
        # the file goes in under the starting stage's `input`, its sidecar under that plus .md.
        name = str(names[0])
        if Path(name).name != name or name in ("", ".", ".."):
            name = files[0].name
        for file, target in zip(files, (name, name + ".md"), strict=False):
            shutil.copyfile(file, folder / target)
        self._enqueue(run)
        return run

    def list_all(
        self,
        world_id: str,
        limit: int | None = None,
        before: str | None = None,
        archived: bool | None = None,
    ) -> list[Run]:
        return self.storage.list_runs(world_id, limit, before, archived)

    def set_cap(self, world_id: str) -> None:
        """Register (or update) the world's queues, its slots with its current cap. Call it when
        the cap setting changes; `_enqueue` calls it for a world it has not seen since launch."""
        cap = self.cap_for(world_id)
        for name, most in ((queue_name(world_id), None), (slot_queue(world_id), cap)):
            DBOS.register_queue(
                name,
                global_concurrency=most,
                polling_interval_sec=self.poll_seconds,
                on_conflict="always_update",
            )
        self._caps[world_id] = cap

    def adopt(self) -> None:
        """Enqueue every queued run, such as one the MCP process recorded (`RunControl._enqueue`).
        Idempotent: a run already enqueued attaches to its own workflow."""
        for run_id in self.storage.queued_run_ids():
            run = self.storage.get_run(run_id)
            if run is not None:
                self._enqueue(run)

    def _enqueue(self, run: Run) -> None:
        # The run id is the workflow id, so enqueueing twice attaches to the same workflow.
        if run.parent_run_id is not None:
            with SetWorkflowID(run.id):
                DBOS.enqueue_workflow(CHILD_QUEUE, execute_run, run.id)
            return
        if run.world_id not in self._caps:
            self.set_cap(run.world_id)
        with SetWorkflowID(run.id):
            DBOS.enqueue_workflow(queue_name(run.world_id), execute_run, run.id)


def _adopt_versions(system_db: Path) -> None:
    """Move every workflow of this app left pending or enqueued under another application
    version to APP_VERSION, so DBOS recovers and dequeues it: DBOS does both only for its own
    version and has no call to adopt one (ADR 0034). Replaying it on this code is safe because
    a change to the steps goes through `DBOS.patch`. Run before DBOS.launch, in the one process
    that hosts workflows."""
    # ponytail: writes DBOS's workflow_status table directly; test_deploys.py breaks first if
    # a DBOS upgrade moves it. Use a DBOS call instead once one exists.
    with closing(sqlite3.connect(system_db, timeout=30)) as conn, conn:
        try:
            adopted = conn.execute(
                "UPDATE workflow_status SET application_version = ?"
                " WHERE status IN ('PENDING', 'ENQUEUED') AND application_version != ?"
                " AND coalesce(application_name, ?) = ? RETURNING workflow_uuid",
                (APP_VERSION, APP_VERSION, APP_NAME, APP_NAME),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):  # DBOS never launched here: nothing to adopt
                raise
            return
    if adopted:
        log.warning(
            "adopted %d workflows left under another application version: %s",
            len(adopted), ", ".join(sorted(w for (w,) in adopted)),
        )  # fmt: skip


def _current() -> Runner:
    assert _runner is not None, "Runner.launch() was not called"
    return _runner


@DBOS.workflow(name=SCHEDULED_WORKFLOW)
def scheduled_run(scheduled_at: datetime, context: Any) -> str | None:
    """What a workflow's cron fires: a run of its current version, as `start` would make one.
    The schedule's context names the workflow. A workflow deleted since does nothing."""
    started = _start_scheduled(str(context["workflow_id"]), scheduled_at.isoformat())
    if started is None:
        return None
    run_id, world_id = started
    runner = _current()
    if world_id not in runner._caps:
        runner.set_cap(world_id)
    with SetWorkflowID(run_id):
        DBOS.enqueue_workflow(queue_name(world_id), execute_run, run_id)
    return run_id


_ticks = threading.Lock()
"""One tick at a time looks for a live run and adds its own, so two overlapping ticks of a
`skip_when_live` workflow never both start one."""


@DBOS.step(name="swarmify.start_scheduled")
def _start_scheduled(workflow_id: str, fired_at: str) -> tuple[str, str] | None:
    with _ticks:
        return _start_tick(workflow_id, fired_at)


def _start_tick(workflow_id: str, fired_at: str) -> tuple[str, str] | None:
    runner = _current()
    if runner.pin is None:
        raise NotImplementedError("scheduled runs need a pin to find their workflow")
    try:
        pinned = runner.pin(workflow_id)
    except KeyError:
        log.warning("schedule fired for %s at %s, but it no longer exists", workflow_id, fired_at)
        return None
    except ValueError as exc:
        log.warning(
            "schedule fired for %s at %s, but its current version fails today's workflow check: %s",
            workflow_id,
            fired_at,
            exc,
        )
        return None
    if pinned.skip_when_live and any(
        (live := runner.storage.get_run(run_id)) is not None
        and live.workflow_id == workflow_id
        and _working(runner, run_id)
        for run_id in runner.storage.active_run_ids(pinned.world_id)
    ):
        log.info(
            "schedule fired for %s at %s, skipped: a run of it is working", workflow_id, fired_at
        )
        return None
    if pinned.schedule is None:
        # DBOS learns of a dropped schedule only at its next poll; a tick in that gap would
        # start a run of a version that has no schedule.
        log.info(
            "schedule fired for %s at %s, but its current version has none", workflow_id, fired_at
        )
        return None
    try:
        budget_usd = runner.budget_for(pinned.world_id, workflow=pinned.budget_usd)
    except MonthSpent:
        log.warning(
            "schedule fired for %s at %s, but its world's month is spent", workflow_id, fired_at
        )
        return None
    now = datetime.now(UTC).isoformat()
    run = Run(
        new_id("run"), pinned.world_id, pinned.workflow_id, pinned.version, pinned.name,
        "queued", now, now, [], budget_usd=budget_usd, budget_warn_usd=pinned.budget_warn_usd,
    )  # fmt: skip
    run = runner.storage.add_run(run, pinned.stages)
    return run.id, run.world_id


def _working(runner: "Runner", run_id: str) -> bool:
    """Whether `skip_when_live` counts the run (ADR 0037): it works unless it waits for a person,
    at its own gate or, as a parent, on children that all wait for a person themselves."""
    run = runner.storage.get_run(run_id)
    if run is None or run.status in TERMINAL:
        return False
    live = [
        c
        for c in runner.storage.child_run_ids(run_id)
        if (child := runner.storage.get_run(c)) is not None and child.status not in TERMINAL
    ]
    if run.status == "waiting_gate" or (run.status == "running" and live):
        return any(_working(runner, c) for c in live)
    return True


@DBOS.workflow(name="swarmify.run")
def execute_run(run_id: str) -> str:
    launch = _launch
    with _waiting_lock:
        _live.add(run_id)
    try:
        return _go(run_id)
    except Exception as exc:
        if _stopping.is_set() or launch != _launch:
            # Its launch is over (DBOS destroyed, or not yet launched again): a shutdown, not
            # the run's failure. Left PENDING, the next launch recovers it (kriflow#659).
            raise _Shutdown(run_id) from exc
        _died(run_id, exc)
        raise
    finally:
        with _waiting_lock:
            _live.discard(run_id)


def _died(run_id: str, exc: Exception) -> None:
    """The run's workflow raised, so nothing will read its messages again: end the run as
    stuck now rather than at the next launch, so it never waits silently and no answer is
    taken for it (ADR 0034). Not a step: a replay that left the recorded steps (a
    DBOSUnexpectedStepError) would leave them again at any next step."""
    try:
        runner = _current()
        run = runner.storage.get_run(run_id)
        if run is not None and run.status not in TERMINAL:
            runner.end_stuck(run, f"its workflow raised {type(exc).__name__}: {exc}", False)
    except Exception:
        log.exception("run %s: its workflow raised and the run could not be ended", run_id)


def _go(run_id: str) -> str:
    """The body of `execute_run`."""
    kinds, status, stages, send_backs, parent, over_budget = _load(run_id)
    if status in TERMINAL:  # aborted between dequeue and load: nothing to run or wait for
        return status
    state = RunState(status, tuple(stages), send_backs, over_budget)  # type: ignore[arg-type]
    # A run that waited at a gate before stage slots existed replays without them (#486).
    world = _world_of(run_id) if DBOS.patch("stage-slots") else None
    timed = DBOS.patch("not-before")  # a run in flight before `not_before` replays without it
    # A run in flight before Preflight replays without it (#696).
    if DBOS.patch("preflight") and (failed := _preflight(run_id)):
        return _preflight_failed(run_id, state, failed, parent)
    # A run in flight before Standing Answers replays without them: its gates ask (#699).
    standing = DBOS.patch("standing-answers")
    events: list[Message] = [*_drain(run_id), Started()]
    error: str | None = None
    resumed: int | None = None  # a fan-out stage that goes on with its Items as they are
    while True:
        if not events:  # at a gate, paused, waiting on a child, or after a stale message
            events = [e for e in [_as_event(_wait(run_id))] if e is not None]
            continue
        event, events = events[0], events[1:]
        if isinstance(event, _Settle):
            settled = _resettled(run_id, event.index)
            if settled is None:
                continue  # an Item needs a person, or the gate was answered first
            resumed = event.index if settled == "wait" else None
            event = GateAnswered(event.index) if settled == "go" else ItemsRetried(event.index)
        # Read only for a person's message, so runs that took one before this replay as they ran.
        if isinstance(event, MOVES_ON) and DBOS.patch("abort-wins") and _aborted(run_id):
            event = Aborted()  # its own message, queued behind, is never read: the run ended
        if isinstance(event, _ChildEnded):
            taken = _take(run_id, event.child_run_id, event.status)
            if taken is None:
                continue  # a child of an earlier visit to the stage
            index, error, fan = taken
            if fan:  # one Item settled: start the next, or join once all have
                _, settled, error = _fan_out(run_id, index, entering=False)
                if settled is None:
                    continue
                event = settled
            else:
                event = StageFinished(index) if error is None else StageFailed(index)
        prior = state.status
        try:
            state, commands = transition(tuple(kinds), state, event)
        except Illegal as exc:
            resumed = None
            if isinstance(event, Rerun | Skip) and event.change:
                _drop_change(event.change, str(exc))  # e.g. its stage started meanwhile
            continue  # a stale message, e.g. a resume for a run that is not paused
        gate_opened = bool(commands and isinstance(commands[0], OpenGate))
        outcome_next = events and isinstance(
            events[-1], StageFinished | StageFailed | BudgetSpent | StageStopped
        )
        if outcome_next and not gate_opened and state.status not in TERMINAL:
            continue  # a pause sent mid-stage is saved with the stage's outcome, never before it
        # A queued run starting reads queued until its first stage holds a slot: the slot saves it.
        start = world is not None and prior == "queued" and not events and _starts(kinds, commands)
        stand = None
        if standing and gate_opened and not state.over_budget:
            stand = _standing(run_id, state.stages)  # read before it opens, so none is told
        if not start:
            _save(run_id, state, error, gate_opened and stand is None)
        if stand is not None and not _stand_in(run_id, stand):
            _save(run_id, state, error, True)  # refused: it opens for a person after all
        if state.status in TERMINAL:
            if parent is None and DBOS.patch("adopted-fork"):
                parent = _parent_of(run_id)  # a Fork adopted into its family since (issue 656)
            if parent is not None:
                # ponytail: a parent already ended (aborted first) never reads this, so it stays
                # in DBOS's notifications table; prune old rows if that table grows noticeably
                message = {"action": "child", "child": run_id, "status": state.status}
                DBOS.send(parent, message, topic=CONTROL_TOPIC)
            return state.status
        if isinstance(event, Resumed) and not commands and "running" in state.stages:
            running = state.stages.index("running")
            if kinds[running] == "workflow":  # a fan-out starts the Items a pause held back
                _, settled, error = _fan_out(run_id, running, entering=False)
                events = [*events, *([settled] if settled else [])]
                continue
        if events or not commands or isinstance(commands[0], OpenGate):
            continue
        index, error = commands[0].index, None
        if timed and (wake := _wake(run_id, index, state if start else None)) is not None:
            start = False  # `_wake` saved it, so the run reads as waiting on this stage
            if held := _hold(run_id, wake):
                # A message came first: the stage goes back to pending while it is handled,
                # then waits again unless a pause or abort stopped the run. A pause clears the
                # stage, so resumed after the time, it waits for the next day's.
                events = [*held, StageStopped(index)]
                continue
        if kinds[index] == "workflow":
            fan, settled, error = _fan_out(run_id, index, entering=index != resumed)
            resumed = None
            if fan:  # its children run on; their ends arrive on the control topic
                events = [*_drain(run_id), *([settled] if settled else [])]
                continue
            try:
                child = _start_child(run_id, index)
            except _AbortedFirst:
                events = [Aborted()]
                continue
            except _Halted:  # paused: the stage waits for the resume, its pause message drains
                events = [*_drain(run_id), StageStopped(index)]
                continue
            except Exception as exc:
                events = [*_drain(run_id), StageFailed(index)]
                error = f"{type(exc).__name__}: {exc}"
                continue
            with SetWorkflowID(child):  # a workflow-level op, so a replay never enqueues twice
                DBOS.enqueue_workflow(CHILD_QUEUE, execute_run, child)
            events = list(_drain(run_id))  # then wait for the child's end on the control topic
            continue
        got: list[Message] = []
        if world is None:
            with _at_work_on(run_id, index):
                result, error = _run_stage(run_id, index)
        else:
            runner = _current()
            if world not in runner._caps:  # a run recovered at launch, before any enqueue
                runner.set_cap(world)
            DBOS.enqueue_workflow(
                slot_queue(world), stage_in_slot, run_id, index, state if start else None
            )
            result, error, got = _await_stage(run_id)
        outcome = OUTCOMES_OF[result](index)
        # ponytail: a connector stage or a running child run is not stopped midway; a pause or
        # abort reaches it once it ends (abort still cascades to the child, and cancels a
        # connector stage's long job).
        events = [*got, *_drain(run_id), outcome]


@DBOS.step(name="swarmify.standing")
def _standing(run_id: str, statuses: tuple[str, ...]) -> dict[str, Any] | None:
    """How the gate the run is opening answers itself (ADR 0038), None when a person answers;
    see RunControl.standing. A failed lookup asks a person."""
    try:
        return _current().standing(run_id, statuses)
    except Exception:
        log.exception("run %s: could not look for a Standing Answer", run_id)
        return None


@DBOS.step(name="swarmify.stand_in")
def _stand_in(run_id: str, stand: dict[str, Any]) -> bool:
    """Answer the open gate as `_standing` found; False when refused. Its answer reaches the
    run as a person's would, on the control topic."""
    return _current().answer_standing(run_id, stand)


@DBOS.step(name="swarmify.preflight")
def _preflight(run_id: str) -> list[str]:
    """The failed Preflight checks of a run about to start its first stage, recorded as a
    `run.preflight` event; none for a run already under way or with no `preflight` hook."""
    runner = _current()
    run = runner.storage.get_run(run_id)
    if runner.preflight is None or run is None or run.status != "queued":
        return []
    failed = runner.preflight(run)
    if failed:
        payload = {"run_id": run.id, "failed": failed}
        runner.storage.record(
            Event.new("run.preflight", world_id=run.world_id, run_id=run.id, payload=payload)
        )
    return failed


def _preflight_failed(run_id: str, state: RunState, failed: list[str], parent: str | None) -> str:
    """End the run failed before any stage, gate or spend: its first stage to run reads failed
    with the error "Preflight failed: ..." listing each check, so no stage index moves (gates,
    Forks and send-backs count them) and Run Again starts there."""
    first = state.stages.index("pending") if "pending" in state.stages else 0
    stages = (*state.stages[:first], "failed", *state.stages[first + 1 :])
    error = "Preflight failed: " + "; ".join(failed)
    _save(run_id, replace(state, status="failed", stages=stages), error, False)  # type: ignore[arg-type]
    if parent is not None:
        DBOS.send(
            parent, {"action": "child", "child": run_id, "status": "failed"}, topic=CONTROL_TOPIC
        )
    return "failed"


OUTCOMES_OF: dict[str, Callable[[int], RunEvent]] = {
    "finished": StageFinished,
    "raised": GateRaised,
    "stopped": StageStopped,  # a pause or abort stopped the agents; its message drains too
    "aborted": lambda _index: Aborted(),  # the run's stop was abort before the stage started
    "over": BudgetSpent,  # the agents stopped; the stage waits at a budget gate
    "failed": StageFailed,  # a failed stage fails the run; the error lands on the stage
}


def _starts(kinds: list[str], commands: list[Any]) -> bool:
    return (
        bool(commands)
        and isinstance(commands[0], RunStage)
        and kinds[commands[0].index] != "workflow"
    )


def _run_stage(run_id: str, index: int) -> tuple[str, str | None]:
    """Execute the stage at `index`: its outcome (an OUTCOMES_OF key) and error, or for a gate
    the stage raised, the question a connector stage asks (a `posted` gate's)."""
    try:
        raised = _execute(run_id, index)
        if raised is False:
            return "finished", None
        return "raised", raised if isinstance(raised, str) else None
    except _Halted:
        return "stopped", None
    except _AbortedFirst:
        return "aborted", None
    except OverBudget:
        return "over", None
    except Exception as exc:
        return "failed", f"{type(exc).__name__}: {exc}"


@DBOS.workflow(name="swarmify.stage")
def stage_in_slot(run_id: str, index: int, start: RunState | None) -> None:
    """One stage of a run at work, holding one of its world's run slots until it ends (#486).
    `start` is the state a queued run starts in, saved once it holds the slot. Sends the outcome
    to the run's control topic."""
    with _at_work_on(run_id, index):  # parked before `_ready`, a queued run still reads queued
        result, error = _run_stage(run_id, index) if _ready(run_id, start) else ("stopped", None)
        message = {"action": "stage", "result": result, "error": error}
        DBOS.send(run_id, message, topic=CONTROL_TOPIC)


@contextmanager
def _at_work_on(run_id: str, index: int) -> Iterator[None]:
    """The stage counts as at work while inside. During a drain it waits to start, and a
    shutdown meanwhile raises _Shutdown, before any step, so the next launch starts it once."""
    key = (run_id, index)
    while True:
        with _work_lock:
            if not _draining.is_set():
                _parked.discard(key)
                _at_work[key] = datetime.now(UTC).isoformat()
                break
            _parked.add(key)
        if _stopping.wait(0.1):
            with _work_lock:
                _parked.discard(key)
            raise _Shutdown(run_id)
    try:
        yield
    finally:
        with _work_lock:
            _at_work.pop(key, None)


@DBOS.step(name="swarmify.ready")
def _ready(run_id: str, start: RunState | None) -> bool:
    """False when a pause came while the stage waited for its slot. An abort `_execute` ends."""
    runner = _current()
    if runner.storage.stop_of(run_id) == "pause":
        return False
    if start is not None:
        run = runner.storage.get_run(run_id)
        if run is None or run.status != "queued":  # aborted while queued
            return False
        runner.storage.save_state(run_id, start)
    return True


@DBOS.step(name="swarmify.wake")
def _wake(run_id: str, index: int, start: RunState | None) -> str | None:
    """When the stage at `index` may run (ISO), for a stage with `not_before`; None for one
    without. A queued run starting at such a stage is saved running first: it holds no slot
    while it waits, and its stage's visit starts now, which `runs_at` counts from."""
    runner = _current()
    if not runner.storage.stage_def(run_id, index)[1].config.get("not_before"):
        return None
    if start is not None:
        run = runner.storage.get_run(run_id)
        if run is None or run.status != "queued":  # aborted while queued: `_ready` says so
            return None
        runner.storage.save_state(run_id, start)
    run = runner.storage.get_run(run_id)
    return run.stages[index].runs_at if run else None


@DBOS.step(name="swarmify.left")
def _left(wake: str) -> float:
    """Seconds until `wake`, read once per wait so a replay waits the way the run did."""
    return (datetime.fromisoformat(wake) - _current().clock()).total_seconds()


def _hold(run_id: str, wake: str) -> list[Message]:
    """Wait durably until `wake`, holding no slot. Returns the control messages that came
    first, or nothing once the time came. A restart waits on from where it was."""
    with _waiting_lock:
        _waiting.add(run_id)
    try:
        while True:
            # Checked before `_left`, so a shutdown never records a stale remainder that a
            # replay would then wait out again from the restart.
            if _stopping.is_set():
                raise _Shutdown(run_id)
            if (left := _left(wake)) <= 0:
                return []
            message = DBOS.recv(CONTROL_TOPIC, timeout_seconds=min(left, 3600))
            if message is not None and message != WAKE and (event := _as_event(message)):
                return [event, *_drain(run_id)]
    finally:
        with _waiting_lock:
            _waiting.discard(run_id)


def _await_stage(run_id: str) -> tuple[str, str | None, list[Message]]:
    """Wait for the stage's outcome, keeping the control messages that came first, in order."""
    got: list[Message] = []
    while (message := _wait(run_id))["action"] != "stage":
        if (event := _as_event(message)) is not None:
            got.append(event)
    return message["result"], message["error"], got


@DBOS.step(name="swarmify.world_of")
def _world_of(run_id: str) -> str:
    run = _current().storage.get_run(run_id)
    if run is None:
        raise KeyError(f"run not found: {run_id}")
    return run.world_id


def _as_event(message: dict[str, Any]) -> Message | None:
    match message["action"]:
        case "child":
            return _ChildEnded(message["child"], message["status"])
        case "settle":
            return _Settle(message["index"])
        case "decide" if message.get("retry"):
            return ItemsRetried(message["index"])
        case "decide" if "to" in message:
            return SentBack(message["index"], message["to"])
        case "decide":
            return GateAnswered(message["index"])
        case "rerun":
            return Rerun(message["to"], message.get("change", ""), tuple(message.get("keep", ())))
        case "skip":
            return Skip(message["index"], message.get("change", ""))
        case "budget":
            return BudgetAdded()
        case "pause":
            return Paused()
        case "resume":
            return Resumed()
        case "abort":
            return Aborted()
        case action:
            log.warning("ignoring unknown control action %r", action)
            return None


def _drain(run_id: str) -> list[Message]:
    """Every control message that arrived while the workflow was busy, in order."""
    events: list[Message] = []
    while (message := DBOS.recv(CONTROL_TOPIC, timeout_seconds=0)) is not None:
        if message != WAKE and (event := _as_event(message)) is not None:
            events.append(event)
    return events


def _wait(run_id: str) -> dict[str, Any]:
    with _waiting_lock:
        _waiting.add(run_id)
    try:
        # Checked after registering: shutdown sets _stopping, then wakes the runs registered,
        # so a run registering later sees _stopping here instead of waiting out the hour.
        while not _stopping.is_set():
            message = DBOS.recv(CONTROL_TOPIC, timeout_seconds=3600)
            if message is not None and message != WAKE:
                return message
        raise _Shutdown(run_id)
    finally:
        with _waiting_lock:
            _waiting.discard(run_id)


@DBOS.step(name="swarmify.load")
def _load(run_id: str) -> tuple[list[str], str, list[str], int, str | None, bool]:
    run = _current().storage.get_run(run_id)
    if run is None:
        raise KeyError(f"run not found: {run_id}")
    kinds, stages = [s.type for s in run.stages], [s.status for s in run.stages]
    return kinds, run.status, stages, run.send_backs, run.parent_run_id, run.over_budget


@DBOS.step(name="swarmify.parent_of")
def _parent_of(run_id: str) -> str | None:
    run = _current().storage.get_run(run_id)
    return run.parent_run_id if run else None


@DBOS.step(name="swarmify.start_child")
def _start_child(run_id: str, index: int) -> str:
    """Record the child run of the workflow stage at `index` and link it, once per visit: a
    retried step finds the link and returns the same child."""
    runner = _current()
    run = runner.storage.get_run(run_id)
    if run is None:
        raise KeyError(f"run not found: {run_id}")
    if (child := run.stages[index].child) is not None:
        return child.id
    _not_stopped(runner, run_id)
    pin = _child_pin(runner, run)
    _, stage = runner.storage.stage_def(run_id, index)
    pinned = pin(str(stage.config.get("runs") or ""))
    now = datetime.now(UTC).isoformat()
    child = Run(
        new_id("run"), pinned.world_id, pinned.workflow_id, pinned.version, pinned.name,
        "queued", now, now, [], parent_run_id=run_id, baseline=run.baseline,
        budget_usd=runner.budget_for(pinned.world_id, parent_run_id=run_id),
    )  # fmt: skip
    # ponytail: a crash between these two leaves an unlinked queued child that launch() runs
    # and whose end nobody reads; one storage call for both if that window ever bites
    child = runner.storage.add_run(child, pinned.stages)
    runner.storage.set_child(run_id, index, child.id)
    return child.id


def _child_pin(runner: Runner, run: Run) -> Pin:
    """The pin a child of `run` starts with. Raises when there is none or the child would nest
    deeper than MAX_DEPTH (ADR 0013)."""
    if runner.pin is None:
        raise NotImplementedError("workflow stages need a pin to find their workflow")
    depth, above = 1, run.parent_run_id
    while above is not None:
        depth, parent = depth + 1, runner.storage.get_run(above)
        above = parent.parent_run_id if parent else None
    if depth > MAX_DEPTH:
        raise ValueError(f"child runs nest at most {MAX_DEPTH} deep")
    return runner.pin


def _fan_out(run_id: str, index: int, entering: bool) -> tuple[bool, RunEvent | None, str | None]:
    """Move the fan-out stage at `index` on (ADR 0031): start pending Items up to its
    `max_parallel`, enqueue their children and, once every Item settled, finish the stage or
    raise its items gate when some failed or, with `approve`, some are not approved yet.
    Returns (whether the stage fans out, the event its settling makes or None while children
    run, an error that fails it)."""
    try:
        started, outcome = _fan_next(run_id, index, entering)
    except Exception as exc:
        return True, StageFailed(index), f"{type(exc).__name__}: {exc}"
    for child in started:
        with SetWorkflowID(child):  # a workflow-level op, so a replay never enqueues twice
            DBOS.enqueue_workflow(CHILD_QUEUE, execute_run, child)
    settled = {"done": StageFinished(index), "failed": GateRaised(index)}.get(outcome)
    return outcome != "plain", settled, None


@DBOS.step(name="swarmify.fan_next")
def _fan_next(run_id: str, index: int, entering: bool) -> tuple[list[str], str]:
    """Start the next children of the fan-out stage at `index`. Returns the ids started and
    `plain` (no for_each), `wait` (children run), `done` or `failed` (every Item settled, some
    failed or, with `approve`, not approved: its gate opens; the name stays for DBOS replays).
    On `entering` the stage just became running: its visit's Items are planned, or, on a retry
    from its gate, the failed ones go again (with `approve` only the Items sent back go again,
    already started by `review_items`).

    A failed Item goes again in its family from where its child failed (issues 649, 652), never
    from its first stage when earlier ones finished. Its stage reruns it once by itself, unless
    its Entry failed as often as its List allows; an Item whose Entry went back to its List
    (ADR 0036) needs no person at the gate."""
    runner = _current()
    run = runner.storage.get_run(run_id)
    if run is None:
        raise KeyError(f"run not found: {run_id}")
    stage_id, stage = runner.storage.stage_def(run_id, index)
    if not fans(stage.config):
        return [], "plain"
    if run.stages[index].status != "running":
        return [], "wait"  # a child that ended after the stage moved on
    visit = run.send_backs
    rows = runner.storage.items(run_id, index, visit)
    if not rows:
        rows = _plan(runner, run, index, stage, visit)
    elif entering and not stage.config.get("approve"):
        for _, view in rows:  # one with a child goes again from where it failed, below
            if view.status in ("failed", "aborted"):
                child = view.child.id if view.child else None
                runner.storage.set_item(run_id, index, visit, view.key, "pending", child)
        rows = runner.storage.items(run_id, index, visit)
    # A child that ended while the stage was not running (one sent back from its gate before
    # the stage ran again) had its end ignored: settle it now.
    for _, view in rows:
        if view.status == "running" and view.child is not None:
            ended = runner.storage.get_run(view.child.id)
            if ended is not None and ended.status in TERMINAL:
                _take_item(runner, run_id, ended, ended.status)
    rows = runner.storage.items(run_id, index, visit)
    held = run.status == "paused" or runner.storage.stop_of(run_id) is not None
    live = sum(1 for _, v in rows if v.status == "running")
    most = int(stage.config.get("max_parallel") or 2)
    started: list[str] = []
    for item, view in rows:
        if held or live >= most:
            break
        again = view.status == "pending" and view.child is not None
        by_itself = view.status == "failed" and _retries(runner, run, stage, item, view)
        if again or by_itself:
            try:
                again_of = runner._again  # pyright: ignore[reportPrivateUsage]
                started.append(again_of(run, index, visit, view.key, retried=by_itself).id)
                live += 1
            except Illegal:  # the Item failed saying why; its siblings go on
                pass
        elif view.status == "pending":
            try:
                started.append(_start_item(runner, run, index, visit, item, stage))
                live += 1
            except _ItemRefused as exc:  # this Item fails; its siblings go on
                runner.storage.set_item(run_id, index, visit, view.key, "failed", None, str(exc))
    rows = runner.storage.items(run_id, index, visit)
    if any(v.status in ("pending", "running") for _, v in rows):
        return started, "wait"
    _join(runner, run, index, stage_id, [v for _, v in rows])
    approve = bool(stage.config.get("approve"))
    passed = all(_passes(i, v, approve) for i, v in rows)
    return started, "done" if passed else "failed"


def _passes(item: Item, view: ItemView, approve: bool) -> bool:
    """Whether a settled Item needs no person at its stage's items gate."""
    return (view.status == "done" and (view.approved or not approve)) or returned(item, view)


@DBOS.step(name="swarmify.resettled")
def _resettled(run_id: str, index: int) -> Literal["go", "wait"] | None:
    """The answer today's Item rules give the open items gate of the fan-out stage at `index`
    (issue 656): `go` on as continue would when no Item needs a person, `wait` for an Item
    whose child runs (a Fork adopted into the family) when no other Item needs one, else None,
    leaving the gate to a person."""
    runner = _current()
    run = runner.storage.get_run(run_id)
    if run is None or run.status != "waiting_gate" or run.over_budget:
        return None
    if index >= len(run.stages) or run.stages[index].status != "waiting":
        return None
    approve = bool(runner.storage.stage_def(run_id, index)[1].config.get("approve"))
    rows = runner.storage.items(run_id, index, run.send_backs)
    if not rows or not all(v.status == "running" or _passes(i, v, approve) for i, v in rows):
        return None
    return "wait" if any(v.status == "running" for _, v in rows) else "go"


def _retries(runner: Runner, run: Run, stage: StageDef, item: Item, view: ItemView) -> bool:
    """Whether the stage reruns a failed Item by itself: once, when a child worked it, and
    while its Entry has failures left in its List (ADR 0036)."""
    if view.child is None or view.retries:
        return False
    query = stage.config.get("from_list") or {}
    if item.entry is None or not query or runner.lists is None:
        return True
    try:
        return not runner.lists.spent(run.world_id, str(query["list"]), item.entry)
    except KeyError:  # the Entry (or its list) was deleted: nothing to work again
        return False


def _plan(
    runner: Runner, run: Run, index: int, stage: StageDef, visit: int
) -> list[tuple[Item, ItemView]]:
    """Record the Items of a new visit. A revisit whose note names Items (by key or title,
    whole words, any case) runs only those, except ones named only in a sentence that says to
    keep them (`_KEEP`); the others keep what their last visit gathered."""
    last = [i for i, _ in runner.storage.items(run.id, index)] if visit else []
    if stage.config.get("from_list") and last:
        source = last  # a revisit works the Entries it was sent back with, not a fresh claim
    elif stage.config.get("from_list"):
        source = _listed(runner, run, stage)
    elif runner.items is None:
        raise NotImplementedError("fan-out stages need items to read their source")
    else:
        source = runner.items(run, index, stage)
    items, keys = [], set()
    for item in source:
        key, n = item.key, 1
        while key in keys:  # two cards of one slug still get a folder each
            n, key = n + 1, f"{item.key}-{n + 1}"
        keys.add(key)
        items.append(Item(key, item.title, item.file, item.data, item.entry))
    note = run.send_back_note(stage.name)
    named = {i.key for i in items if any(_says(note, w) for w in (i.key, i.title))}
    asks = [c for c in re.split(r"[.!?](?:\s|$)|[;\n]", note) if not _KEEP.search(c)]
    redo = {i.key for i in items if any(_says(c, w) for c in asks for w in (i.key, i.title))}
    before = {v.key: v for _, v in runner.storage.items(run.id, index)} if visit else {}
    rows = [
        (i, before[i.key] if named and i.key not in redo and i.key in before else _fresh(i))
        for i in items
    ]
    runner.storage.add_items(run.id, index, visit, rows)
    return rows


def _listed(runner: Runner, run: Run, stage: StageDef) -> list[Item]:
    """The Items of a stage's `from_list` query (issue 541): its Entries, claimed for the run
    until each is handed to the child that works on it. Each Item is the Entry's file, or the
    Entry itself as JSON when it has none."""
    if runner.lists is None:
        raise NotImplementedError("a fan-out stage with from_list needs World Lists")
    query = stage.config["from_list"]
    entries = runner.lists.claim(
        run.world_id, str(query["list"]), run.id,
        status=query.get("status") or None, where=query.get("where") or None,
        order=str(query.get("order") or "-score"), take=int(query.get("take") or 1),
    )  # fmt: skip
    world = run_folder(runner.data_dir, run).parent.parent
    items = []
    for e in entries:
        file = world / e.file if e.file and (world / e.file).is_file() else None
        data = None if file else {"key": e.key, "title": e.title, "score": e.score, **e.fields}
        items.append(Item(safe_key(e.key), e.title, str(file) if file else None, data, e.key))
    return items


class _ItemRefused(Exception):
    """One Item cannot start: its Entry maps to no workflow, or another run holds it."""


def _child_of(runner: Runner, run: Run, item: Item, stage: StageDef) -> str:
    """The workflow an Item's child runs: the stage's `runs`, or with `runs_by` the one its
    Entry's field maps to. Hands the Entry to the child once it is known (`_start_item`)."""
    runs_by = stage.config.get("runs_by")
    if not runs_by or item.entry is None:
        return str(stage.config.get("runs") or "")
    assert runner.lists is not None  # `_listed` made the Item
    entry = runner.lists.get(run.world_id, str(stage.config["from_list"]["list"]), item.entry)
    value = entry.fields.get(runs_by["field"])
    found = runs_by["map"].get(str(value)) if value is not None else None
    if found is None:
        known = ", ".join(sorted(runs_by["map"]))
        raise _ItemRefused(
            f"Entry {entry.key!r} has {runs_by['field']} {value!r}, which runs_by maps to no"
            f" workflow (it maps {known})"
        )
    return str(found)


def _fresh(item: Item) -> ItemView:
    return ItemView(item.key, item.title, "pending")


# A note's sentence with one of these words names Items to keep, not to run again.
_KEEP = re.compile(r"\b(keeps?|kept|pass|passes|fine|leave|unchanged|as is|as they are)\b", re.I)


def _says(note: str, word: str) -> bool:
    return bool(word) and re.search(rf"(?<!\w){re.escape(word)}(?!\w)", note, re.I) is not None


def _start_item(
    runner: Runner, run: Run, index: int, visit: int, item: Item, stage: StageDef
) -> str:
    """Record the child run of one Item, with the Item as its given input, and link it. An
    Item from a list hands its Entry to the child, moved to the query's `on_start` status.
    Raises _ItemRefused when the Item cannot start."""
    pin = _child_pin(runner, run)
    try:
        pinned = pin(_child_of(runner, run, item, stage))
    except ValueError as exc:  # its workflow is archived, or fails today's check
        raise _ItemRefused(str(exc)) from exc
    now = datetime.now(UTC).isoformat()
    child = Run(
        new_id("run"), pinned.world_id, pinned.workflow_id, pinned.version,
        f"{pinned.name}: {item.title}", "queued", now, now, [], parent_run_id=run.id,
        baseline=run.baseline,
    )  # fmt: skip
    given = run_folder(runner.data_dir, child) / "given"
    given.mkdir(parents=True, exist_ok=True)
    name = str(stage.config.get("as_") or "item.md")
    try:
        if item.file:
            files = sorted(with_sidecar(Path(item.file)), key=lambda f: len(f.name))
            for file, target in zip(files, (name, name + ".md"), strict=False):
                shutil.copyfile(file, given / target)
        else:
            (given / name).write_text(json.dumps(item.data, indent=2, ensure_ascii=False) + "\n")
    except OSError as exc:  # an Entry's file deleted since the claim: the parent still holds it
        raise _ItemRefused(f"cannot give {item.title!r} to its child: {exc}") from exc
    # ponytail: a crash between these two leaves an unlinked queued child, as _start_child does
    child = runner.storage.add_run(child, pinned.stages)
    runner.storage.set_item(run.id, index, visit, item.key, "running", child.id)
    # Handed only once the child has a row: a crash before this leaves the Entry with the
    # parent, whose end frees it, never with a run id that never ends.
    if item.entry is not None and runner.lists is not None:
        query = stage.config["from_list"]
        try:
            runner.lists.hand(
                run.world_id, str(query["list"]), item.entry, run.id, child.id,
                query.get("on_start") or None,
            )  # fmt: skip
        except (KeyError, ValueError) as exc:
            runner.storage.save_state(child.id, replace(state_of(child), status="aborted"))
            raise _ItemRefused(str(exc).strip("'\"")) from exc
    return child.id


def _join(runner: Runner, run: Run, index: int, stage_id: str, views: list[ItemView]) -> None:
    """Write the stage's `items.json`: every Item with its status, child and gathered files."""
    folder = stage_folder(runner.data_dir, run, index) / "artifacts"
    folder.mkdir(parents=True, exist_ok=True)
    out = [
        {
            "key": v.key,
            "title": v.title,
            "status": v.status,
            "child_run_id": v.child.id if v.child else None,
            "files": sorted(
                str(p.relative_to(folder)) for p in (folder / v.key).rglob("*") if p.is_file()
            ),
        }
        for v in views
    ]
    path = folder / "items.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n")
    world = runner.data_dir / "worlds" / run.world_id
    runner.storage.record(
        Event.new(
            "artifact.created",
            world_id=run.world_id,
            run_id=run.id,
            payload={
                "type": "file",
                "path": str(path.relative_to(world)),
                "author": f"workflow:{run.stages[index].name}",
                "stage_id": stage_id,
            },
        )
    )


def _take_item(
    runner: Runner, run_id: str, child: Run, status: str
) -> tuple[int, str | None, bool] | None:
    """Settle the Item a fan-out child worked on: gather its `take` artifacts into the stage's
    `<key>/` folder, or record why it failed. None when no running visit waits on it."""
    found = runner.storage.item_of(child.id)
    run = runner.storage.get_run(run_id)
    if found is None or run is None or found[0] != run_id:
        return None
    _, index, visit, key = found
    stage = run.stages[index]
    current = {v.key: v for _, v in runner.storage.items(run_id, index, visit)}.get(key)
    if stage.status != "running" or visit != run.send_backs or current is None:
        return None
    if current.status != "running" or current.child is None or current.child.id != child.id:
        return None
    folder = stage_folder(runner.data_dir, run, index) / "artifacts" / key
    shutil.rmtree(folder, ignore_errors=True)  # what an earlier visit gathered gives way
    error: str | None = None
    if status != "done":
        failed = next((s.error for s in child.stages if s.status == "failed" and s.error), None)
        error = failed or f"child run {child.name} ended {status}"
    else:
        names = [
            str(n) for n in runner.storage.stage_def(run_id, index)[1].config.get("take") or []
        ]
        try:
            if names:
                if runner.take is None:
                    raise NotImplementedError("taking artifacts needs a take")
                runner.take(child, run, stage.id, names, key)
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            error = f"{type(exc).__name__}: {exc}"
    item = next(i for i, v in runner.storage.items(run_id, index, visit) if v.key == key)
    query = runner.storage.stage_def(run_id, index)[1].config.get("from_list") or {}
    if error is None and item.entry and query.get("on_finish") and runner.lists is not None:
        try:
            runner.lists.set_status(
                run.world_id, str(query["list"]), [item.entry], str(query["on_finish"]),
                by="run", run_id=run_id,
            )  # fmt: skip
        except KeyError:
            pass  # the Entry (or its list) was deleted once no live run held it: nothing to move
        except ValueError as exc:
            error = f"{type(exc).__name__}: {exc}"
    settled = "done" if error is None else ("aborted" if status == "aborted" else "failed")
    runner.storage.set_item(run_id, index, visit, key, settled, child.id, error)
    return index, None, True


@DBOS.step(name="swarmify.take")
def _take(run_id: str, child_run_id: str, status: str) -> tuple[int, str | None, bool] | None:
    """The stage a child ended for, its error and whether it is a fan-out stage's Item, after
    copying the artifacts it names into the stage. None when no running stage waits on this
    child."""
    runner = _current()
    child = runner.storage.get_run(child_run_id)
    if child is not None and (fan := _take_item(runner, run_id, child, status)) is not None:
        return fan
    run = runner.storage.get_run(run_id)
    stage = next(
        (s for s in (run.stages if run else []) if s.child and s.child.id == child_run_id),
        None,
    )
    if run is None or child is None or stage is None or stage.status != "running":
        return None
    if status != "done":
        return stage.index, f"child run {child.name} ended {status}", False
    names = [
        str(n) for n in runner.storage.stage_def(run_id, stage.index)[1].config.get("take") or []
    ]
    try:
        if names:
            if runner.take is None:
                raise NotImplementedError("taking artifacts needs a take")
            runner.take(child, run, stage.id, names)
    except Exception as exc:
        return stage.index, f"{type(exc).__name__}: {exc}", False
    return stage.index, None, False


@DBOS.step(name="swarmify.drop_change")
def _drop_change(change_id: str, reason: str) -> None:
    _current().storage.remove_change(change_id, reason)


@DBOS.step(name="swarmify.save")
def _save(run_id: str, state: RunState, error: str | None, gate_opened: bool) -> None:
    """Save the state; when a gate opened or the run ended, record the event and notify."""
    # ponytail: one step, so a crash between save, record and notify replays all three and the
    # world stream gets the run.updated and gate.opened or run.ended events twice. Split into
    # steps, or key events by (run, state), if duplicates start to matter.
    runner = _current()
    before = runner.storage.get_run(run_id)
    run = runner.storage.save_state(run_id, state, error)
    if run is None:
        return
    family_budget = before is not None and before.over_budget and run.parent_run_id is not None
    if before is not None and (closed := gate_closed(before, run)) and not family_budget:
        runner.notify(closed)  # a child's budget gate is its top run's: set_budget closes it
    if gate_opened:
        index = state.stages.index("waiting")
        _, stage = runner.storage.stage_def(run_id, index)
        shown = runner.preview_after(run, index)
        kind, ask = stage.config.get("kind") or "approve", stage.config.get("ask") or ""
        if stage.type == "connector":  # its publish was unsure, or its connector needs Setup
            kind, ask = connector_gate(error)
        if stage.type == "workflow":  # a fan-out stage whose Items settled: failed or to review
            views = [v for _, v in runner.storage.items(run_id, index)]
            kind, ask = items_gate(stage.config, views)
        at, visit, name = run, state.send_backs, stage.name
        if state.over_budget:
            top, shown = runner.top(run), None
            kind, ask = "budget", budget.ask(top.spent_usd, top.budget_usd or 0.0)
            if top.id != run.id:
                # One budget gate for the family, on its top run (ADR 0013): the first member
                # to stop announces it. Two stopping at once may both announce; never neither.
                over = [
                    m
                    for m in runner.family(top.id)
                    if (r := runner.storage.get_run(m))
                    and r.over_budget
                    and r.status not in TERMINAL
                ]
                if min(over, default=run.id) != run.id:
                    return
                active = next((s for s in top.stages if s.status in ("running", "waiting")), None)
                at, visit = top, top.send_backs
                index, name = (active.index, active.name) if active else (index, name)
        event = Event.new(
            "gate.opened",
            world_id=at.world_id,
            run_id=at.id,
            payload={
                "run_id": at.id,
                "name": at.name,
                "stage_index": index,
                "visit": visit,
                "stage": name,
                "kind": kind,
                "ask": ask,
                "publish": asdict(shown) if shown else None,
            },
        )
    elif state.status in TERMINAL:
        event = ended_event(run)
    else:
        return
    runner.storage.record(event)
    runner.notify(event)
    if run.status == "done" and any(s.config.get("check") is True for s in run.stages):
        try:  # a check run that passed leaves nothing to look at; a failed one stays
            runner.archive(run.id)
        except Exception:
            log.exception("could not archive the check run %s", run.id)


@DBOS.step(name="swarmify.execute")
def _execute(run_id: str, index: int) -> bool | str:
    """True when the stage raised a gate of its own instead of finishing (a retro's proposal),
    or the question it asks there (a connector stage's `posted` gate)."""
    runner = _current()
    _not_stopped(runner, run_id)
    stage_id, stage = runner.storage.stage_def(run_id, index)
    calls: dict[str, Callable[[Run, str, StageDef], Any] | None] = {
        "connector": runner.connector,
        "swarm": runner.swarm,
        "retro": runner.retro,
    }
    call = calls.get(stage.type)
    if call is None:
        raise NotImplementedError(f"{stage.type} stages cannot run yet")
    run = runner.storage.get_run(run_id)
    if run is None:
        raise KeyError(f"run not found: {run_id}")
    shown = runner.previews(run, stage, {}) if stage.type == "connector" else None
    unattended = stage.config.get("unattended") is True  # the owner's opt-out (ADR 0007)
    if (
        shown is not None
        and not shown.private
        and not unattended
        and not _gated(runner, run, index)
    ):
        # The editor refuses this too, but a connector can turn publish after the save.
        raise PermissionError(
            f"'{stage.name}' calls a publish connector, so it runs only right after an answered"
            " gate, or after publish stages that do (ADR 0007)"
        )
    if shown is None and stage.config.get("reuse") is True and _reused(runner, run, index):
        return False
    if stage.config.get("check") is True and runner.paid(run, stage):
        raise PermissionError(
            f"'{stage.name}' calls a paid tool and the Result Store has no result for it, so"
            " this check run stops instead of paying: seed it by running these stages once in"
            " a workflow without `check` (ADR 0038)"
        )
    try:
        raised = call(run, stage_id, stage)
    except OverBudget:
        if runner.storage.stop_of(run_id):  # read in the step, so a replay sees the same answer
            raise _Halted() from None
        raise
    if not raised:
        _record(runner, run_id, index)
    return raised if isinstance(raised, str) else bool(raised)


def _reused(runner: Runner, run: Run, index: int) -> bool:
    """Whether the stage at `index` of a `reuse: true` stage was laid in from its world's Result
    Store (ADR 0038), inside the step that would run it, so a replay sees the same answer.
    Never a publish (the caller's), a retro or a `never` tool. A failed lookup is a miss."""
    try:
        marker = runner.results.reuse(run, index)
    except Exception:
        log.exception("could not look up the result of stage %s of %s", index, run.id)
        return False
    if marker is None:
        return False
    stage = run.stages[index].name
    payload = {"run_id": run.id, "stage_index": index, "stage": stage, "reused_from": marker}
    runner.storage.record(
        Event.new("stage.reused", world_id=run.world_id, run_id=run.id, payload=payload)
    )
    return True


def _record(runner: Runner, run_id: str, index: int) -> None:
    """Store the finished stage's result in its world's Result Store (ADR 0038, record only),
    inside the step that ran it. A failure to record is logged and never fails the stage."""
    try:
        run = runner.storage.get_run(run_id)  # as it stands now: the Skill Packs it loaded
        if run is not None:
            spent = runner.stage_spend(run_id).get(run.stages[index].id, 0.0)
            runner.results.record(run, index, spent)
    except Exception:
        log.exception("could not record the result of stage %s of %s", index, run_id)


def _not_stopped(runner: Runner, run_id: str) -> None:
    """No stage starts, a publish least of all, on a run whose stop is set (kriflow#648), on
    every path: with or without a run slot, after a restart, an adoption or any event that came
    ahead of the stop's own message. Called inside the step that starts it, so a replay sees
    the same answer."""
    match runner.storage.stop_of(run_id):
        case "abort":
            raise _AbortedFirst()
        case "pause":
            raise _Halted()


@DBOS.step(name="swarmify.aborted")
def _aborted(run_id: str) -> bool:
    return _current().storage.stop_of(run_id) == "abort"


def _gated(runner: Runner, run: Run, index: int) -> bool:
    """Whether an answered gate comes right before the stage at `index`, with only finished
    publish stages between (issue 541): one answer lets every publish stage after it run."""
    while index > 0:
        index -= 1
        before = run.stages[index]
        if before.type == "gate":
            return before.status == "done"
        if before.type != "connector" or before.status != "done":
            return False
        # ponytail: asks the connector for a preview per earlier stage; fine for two or three
        if runner.previews(run, runner.storage.stage_def(run.id, index)[1], {}) is None:
            return False
    return False
