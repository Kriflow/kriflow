"""Ports of the Runs context (ADR 0012): Storage (SQLite now, Postgres is the seam) and
Notifier (Slack in the Notifications context, a log line standalone, a recording fake in tests)."""

from typing import Any, Protocol

from kriflow_kernel import Event
from kriflow_runs.machine import RunState
from kriflow_runs.model import (
    AppliedChange,
    Decision,
    Gate,
    Item,
    ItemView,
    Run,
    StageDef,
    StageResult,
    StandingAnswer,
)


class Storage(Protocol):
    def add_run(self, run: Run, stages: list[StageDef], skipped: int = 0) -> Run:
        """Insert a queued run, its stages and a `run.updated` event in one transaction. The
        first `skipped` stages are inserted skipped (a promote), the rest pending."""
        ...

    def fork(self, run: Run, source: Run, index: int, stages: list[StageDef] | None = None) -> Run:
        """Insert `run` as a fork of `source`: the stages before `index` copied with their
        status, times and decisions, the rest pending (from `stages`, the whole list, when
        given, else the source's); the lineage recorded on the run."""
        ...

    def fork_change(
        self, run: Run, source: Run, index: int, stages: list[StageDef], change: AppliedChange
    ) -> Run | None:
        """Insert `run` as a fork of `source` at `index` with `stages` (the whole list) from
        `index` on, the stage at `index` skipped when `change` is a Skip, and record `change` on
        `source` as the change that made it, with its `run.changed` and both runs'
        `run.updated` events, in one transaction. None, with nothing written, when `source`
        moved past the revision before `change.revision`."""
        ...

    def save_state(self, run_id: str, state: RunState, error: str | None = None) -> Run | None:
        """Write the run's new state and its `run.updated` event in one transaction.

        Stamps started_at and ended_at on stages whose status changed; `error` lands on a stage
        that just failed. None when the run no longer exists.
        """
        ...

    def add_decision(self, run_id: str, decision: Decision, visit: int, revision: int) -> None:
        """`visit` is the run's send-back count, which tells visits to one gate apart. Moves the
        run past `revision`. Raises Illegal, with nothing written, when this visit already has a
        decision or the run is no longer at `revision` (a Run Change landed meanwhile)."""
        ...

    def add_change(self, change: AppliedChange, revision: int) -> bool:
        """Write a Stage Edit's payload to its stage, record the change and its `run.changed` and
        `run.updated` events in one transaction, moving the run to `change.revision`. False, with
        nothing written, when the run is no longer at `revision` or the edited stage has
        started."""
        ...

    def set_spent(self, run_id: str, usd: float) -> Run | None:
        """Write the run's estimated spend; a change appends `run.updated`."""
        ...

    def set_budget(self, run_id: str, usd: float) -> Run | None:
        """Write the run's Budget; a change appends `run.updated`."""
        ...

    def mark_warned(self, run_id: str, budget_usd: float) -> bool:
        """Record that the budget warning went out for this budget. False when it already
        had, so of any number of concurrent callers exactly one warns."""
        ...

    def set_stop(self, run_id: str, stop: str | None) -> None:
        """Ask the run's agents to stop mid-stage (`pause` or `abort`), or let them go (None)."""
        ...

    def stop_of(self, run_id: str) -> str | None:
        """The stop asked for by `set_stop`, None when none is."""
        ...

    def latest_baseline(self, workflow_id: str | None) -> Run | None:
        """The newest finished baseline run of the workflow, any version. None for an ad hoc
        run, which has no workflow to be measured against."""
        ...

    def last_run_seconds(self, run: Run) -> float | None:
        """How long the newest done run of `run`'s workflow created before it took, baselines
        aside. None for an ad hoc run or a first run."""
        ...

    def spent_in_month(self, world_id: str, month: str) -> float:
        """The estimated spend of the world's top runs created in `month` (`YYYY-MM`). Child
        runs are counted through their parent's spend (ADR 0013)."""
        ...

    def set_child(self, run_id: str, index: int, child_run_id: str) -> None:
        """Link the workflow stage at `index` to the child run it started."""
        ...

    def add_items(
        self, run_id: str, index: int, visit: int, items: list[tuple[Item, ItemView]]
    ) -> None:
        """Record the Items of a fan-out stage's visit, in order (ADR 0031)."""
        ...

    def items(
        self, run_id: str, index: int, visit: int | None = None
    ) -> list[tuple[Item, ItemView]]:
        """The Items of a fan-out stage's visit, its latest when `visit` is None."""
        ...

    def set_item(
        self,
        run_id: str,
        index: int,
        visit: int,
        key: str,
        status: str,
        child_run_id: str | None,
        error: str | None = None,
        retried: bool = False,
    ) -> None:
        """Set an Item's status and child; any new status clears its approval. `retried`
        counts a rerun its stage made by itself."""
        ...

    def approve_items(self, run_id: str, index: int, visit: int, keys: list[str]) -> None:
        """Mark the Items approved at a fan-out stage's `approve` gate; `set_item` clears it."""
        ...

    def item_of(self, child_run_id: str) -> tuple[str, int, int, str] | None:
        """(run, stage index, visit, item key) of the Item a child run works on, if any."""
        ...

    def remove_change(self, change_id: str, reason: str) -> None:
        """Drop a Rerun or Skip the run could no longer take when it heard of it, with a
        `run.changed` event saying why and `run.updated`, so it is not shown as applied."""
        ...

    def remove_decision(self, decision_id: str) -> None:
        """Undo `add_decision` when the decision could not reach the run."""
        ...

    def record(self, event: Event) -> None:
        """Append one event to the world's stream."""
        ...

    def get_run(self, run_id: str) -> Run | None: ...

    def stage_def(self, run_id: str, index: int) -> tuple[str, StageDef]:
        """The stage id and its definition."""
        ...

    def list_runs(
        self,
        world_id: str,
        limit: int | None = None,
        before: str | None = None,
        archived: bool | None = None,
    ) -> list[Run]:
        """Newest first; with `limit`, at most that many, and with `before`, only the runs listed
        after that run id. `archived` False keeps only shown runs, True only archived ones, None
        every run."""
        ...

    def set_archived(self, run_ids: list[str], archived_at: str | None) -> list[Run]:
        """Set when the runs were archived (None: shown again), each appending `run.updated`, in
        one transaction. Returns the runs that exist."""
        ...

    def record_skill_packs(self, run_id: str, packs: dict[str, str]) -> Run | None:
        """Add the Skill Pack versions a stage loaded to what the run recorded, appending
        `run.updated` when that changed it. None for an unknown run."""
        ...

    def open_gates(self) -> list[Gate]:
        """Every gate waiting on a person, across all worlds, newest first."""
        ...

    def child_run_ids(self, run_id: str) -> list[str]: ...

    def queued_run_ids(self) -> list[str]: ...

    def active_run_ids(self, world_id: str | None = None) -> list[str]:
        """Runs of the world, or with None of every world, that have not ended."""
        ...

    def delete_world(self, world_id: str) -> None: ...

    def add_result(self, result: StageResult) -> None:
        """Store a Stage Result under its world and key; a newer one of the same key wins."""
        ...

    def result(self, world_id: str, key: str) -> StageResult | None: ...

    def drop_result(self, world_id: str, key: str) -> None: ...

    def results(self, world_id: str) -> list[StageResult]:
        """Every Stage Result of the world."""
        ...

    def linked_keys(self, world_id: str) -> set[str]:
        """The keys of the world's results an unarchived run links: it made the result, or a
        stage of it was Reused from it; and those the last passed run of each Check Workflow
        Reused, archived as it is (its fixtures are pinned from GC)."""
        ...

    def set_reused(self, run_id: str, index: int, reused_from: dict[str, Any]) -> None:
        """Mark the stage at `index` Reused from another run's result (ADR 0038); its next
        visit (pending or running again) clears it."""
        ...

    def use_result(self, world_id: str, key: str, at: str) -> None:
        """Record that a run used the result `at` (for the Result Store's sweep)."""
        ...

    def add_standing_answer(self, answer: StandingAnswer) -> None: ...

    def standing_answer(self, world_id: str, gate_key: str) -> StandingAnswer | None:
        """The world's latest Standing Answer of `gate_key`, None when it has none."""
        ...

    def blob_hash(self, path: str, size: int, mtime_ns: int) -> str | None:
        """A large file's remembered sha256, while its size and mtime are unchanged."""
        ...

    def set_blob_hash(self, path: str, size: int, mtime_ns: int, sha256: str) -> None: ...


class Notifier(Protocol):
    def notify(self, event: Event) -> None:
        """Tell a person: `gate.opened` (kind `budget` at 100 percent of the Budget),
        `budget.warning` (the warn amount) or `run.ended`. Payloads carry run id and name.
        `gate.closed` says how an open gate ended, for a Remote Approval to update its message.
        May raise (Slack is down); callers log it and go on."""
        ...
