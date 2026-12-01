"""Deploys never strand durable run workflows (kriflow#644, ADR 0034). DBOS recovers and dequeues
only the workflows of the running application version, so launch adopts every run workflow left
in flight under another one; a live run that no workflow will ever read is ended as stuck at
launch, never left waiting; and abort ends a run its workflow is not there to end."""

from pathlib import Path

import pytest
from dbos import DBOS
from pytest import MonkeyPatch

from kriflow_runs import Run, RunControl, Runner, SqliteStorage, StageDef, control, runner
from kriflow_runs.machine import GateAnswered, Illegal, RunState
from runs_fakes import FakeConnector, FakeNotifier, wait_for

STAGES = [StageDef("render", "connector"), StageDef("pick", "gate"), StageDef("post", "connector")]


def status(storage: SqliteStorage, run_id: str) -> str | None:
    return getattr(storage.get_run(run_id), "status", None)


def make(
    storage: SqliteStorage,
    connector: FakeConnector,
    tmp_path: Path,
    notifier: FakeNotifier | None = None,
) -> Runner:
    return Runner(
        storage, tmp_path / "dbos.sqlite", connector, tmp_path, notifier, poll_seconds=0.05
    )


def mcp(storage: SqliteStorage, tmp_path: Path, notifier: FakeNotifier) -> RunControl:
    """Acts as the MCP process does: through DBOS's system database, hosting no workflow."""
    return RunControl(storage, tmp_path / "dbos.sqlite", tmp_path, notifier)


def at_gate_under_old_version(
    storage: SqliteStorage, connector: FakeConnector, tmp_path: Path, monkeypatch: MonkeyPatch
) -> list[Run]:
    """Two runs waiting at their gate, started by an app of application version "5"."""
    with monkeypatch.context() as m:
        m.setattr(runner, "APP_VERSION", "5")
        m.setattr(control, "APP_VERSION", "5")  # what `stranded` judges by
        old = make(storage, connector, tmp_path)
        old.launch()
        runs = [old.start("world_1", "wf_1", 1, f"Old {i}", STAGES) for i in range(2)]
        for run in runs:
            wait_for(lambda run_id=run.id: status(storage, run_id) == "waiting_gate")
        versions = {w.app_version for w in DBOS.list_workflows(workflow_ids=[r.id for r in runs])}
        assert versions == {"5"}
        old.shutdown()
    return runs


def test_runs_at_a_gate_go_on_after_a_deploy_changes_the_application_version(
    tmp_path: Path,
    storage: SqliteStorage,
    connector: FakeConnector,
    notifier: FakeNotifier,
    monkeypatch: MonkeyPatch,
) -> None:
    queued, answered_after = at_gate_under_old_version(storage, connector, tmp_path, monkeypatch)
    outside = mcp(storage, tmp_path, notifier)
    outside.decide(queued.id)  # answered while no app runs: the message waits in DBOS
    outside.close()

    new = make(storage, connector, tmp_path)
    new.launch()
    try:
        wait_for(lambda: status(storage, queued.id) == "done")
        assert status(storage, answered_after.id) == "waiting_gate"
        new.decide(answered_after.id)
        wait_for(lambda: status(storage, answered_after.id) == "done")
        ids = [queued.id, answered_after.id]
        assert {w.app_version for w in DBOS.list_workflows(workflow_ids=ids)} == {"6"}
    finally:
        new.shutdown()
    assert sorted(name for _, name in connector.calls) == ["post", "post", "render", "render"]


def test_an_abort_queued_for_an_orphaned_run_ends_it_aborted_after_the_deploy(
    tmp_path: Path,
    storage: SqliteStorage,
    connector: FakeConnector,
    notifier: FakeNotifier,
    monkeypatch: MonkeyPatch,
) -> None:
    """run_01M7GWZP... on the box: its abort was sent to a workflow nothing executed."""
    run, _ = at_gate_under_old_version(storage, connector, tmp_path, monkeypatch)
    outside = mcp(storage, tmp_path, notifier)
    outside.client.send(run.id, {"action": "abort"}, topic="control")  # as the old code did
    outside.close()

    new = make(storage, connector, tmp_path)
    new.launch()
    try:
        wait_for(lambda: status(storage, run.id) == "aborted")
    finally:
        new.shutdown()
    assert [name for _, name in connector.calls].count("post") == 0


def test_abort_from_outside_ends_a_run_of_another_version_at_once(
    tmp_path: Path,
    storage: SqliteStorage,
    connector: FakeConnector,
    notifier: FakeNotifier,
    monkeypatch: MonkeyPatch,
) -> None:
    """No app executes the run's workflow, so abort ends the run itself and cancels the
    workflow: the next launch does not bring it back."""
    run, other = at_gate_under_old_version(storage, connector, tmp_path, monkeypatch)
    outside = mcp(storage, tmp_path, notifier)
    aborted = outside.abort(run.id, person=True)
    outside.close()
    assert aborted.status == "aborted" and status(storage, run.id) == "aborted"
    assert [s.status for s in aborted.stages] == ["done", "failed", "pending"]
    types = [e.type for e in notifier.events]
    assert types == ["gate.closed", "run.ended"]
    assert notifier.events[0].payload["resolution"] == {"outcome": "aborted"}

    new = make(storage, connector, tmp_path)
    new.launch()
    try:
        assert DBOS.get_workflow_status(run.id).status == "CANCELLED"  # type: ignore[union-attr]
        new.decide(other.id)
        wait_for(lambda: status(storage, other.id) == "done")
        assert status(storage, run.id) == "aborted"
    finally:
        new.shutdown()


def orphan(storage: SqliteStorage, run_id: str) -> Run:
    """A run waiting at its gate in swarmify.db with no DBOS workflow at all."""
    stub = Run(run_id, "world_1", "wf_1", 1, "Orphan", "queued", "t", "t", [])
    storage.add_run(stub, STAGES)
    saved = storage.save_state(run_id, RunState("waiting_gate", ("done", "waiting", "pending")))
    assert saved is not None
    return saved


def test_abort_ends_a_run_whose_workflow_is_gone(
    tmp_path: Path, storage: SqliteStorage, connector: FakeConnector, notifier: FakeNotifier
) -> None:
    r = make(storage, connector, tmp_path, notifier=notifier)
    r.launch()
    try:
        run = orphan(storage, "run_orphan")
        assert r.stranded(run.id) == "it has no workflow"
        assert r.abort(run.id).status == "aborted"
        assert status(storage, run.id) == "aborted"
        assert "run.ended" in [e.type for e in notifier.events]
    finally:
        r.shutdown()


@pytest.mark.parametrize("cancelled", [False, True])
def test_launch_ends_a_live_run_no_workflow_will_read_as_stuck(
    tmp_path: Path,
    storage: SqliteStorage,
    connector: FakeConnector,
    notifier: FakeNotifier,
    cancelled: bool,
) -> None:
    """Never silently: the run fails, its stage says why and how to go on, and run.ended is
    recorded and notified. A run whose workflow will read goes on."""
    first = make(storage, connector, tmp_path)
    first.launch()
    fine = first.start("world_1", "wf_1", 1, "Fine", STAGES)
    wait_for(lambda: status(storage, fine.id) == "waiting_gate")
    if cancelled:
        stuck = first.start("world_1", "wf_1", 1, "Stuck", STAGES)
        wait_for(lambda: status(storage, stuck.id) == "waiting_gate")
        DBOS.cancel_workflow(stuck.id)
    else:
        stuck = orphan(storage, "run_orphan")
    first.shutdown()

    second = make(storage, connector, tmp_path, notifier=notifier)
    second.launch()
    try:
        ended = storage.get_run(stuck.id)
        assert ended is not None and ended.status == "failed"
        why = ended.stages[1].error or ""
        assert why.startswith("Stuck: no workflow will read this run's messages")
        assert ("CANCELLED" in why) == cancelled and "Fork it" in why
        assert [e.payload["run_id"] for e in notifier.events if e.type == "run.ended"] == [stuck.id]
        second.decide(fine.id)
        wait_for(lambda: status(storage, fine.id) == "done")
    finally:
        second.shutdown()


def test_a_run_whose_workflow_raises_ends_stuck_at_once(
    tmp_path: Path,
    storage: SqliteStorage,
    connector: FakeConnector,
    notifier: FakeNotifier,
    monkeypatch: MonkeyPatch,
) -> None:
    """As a replay that leaves its recorded steps does (DBOSUnexpectedStepError): the run ends
    failed, stuck, when its workflow dies, not at the next launch, and takes no more answers."""
    r = make(storage, connector, tmp_path, notifier=notifier)
    r.launch()
    try:
        run = r.start("world_1", "wf_1", 1, "Dies", STAGES)
        wait_for(lambda: status(storage, run.id) == "waiting_gate")
        real = runner.transition

        def dies(kinds, state, event):  # type: ignore[no-untyped-def]
            if isinstance(event, GateAnswered):
                raise RuntimeError("replay diverged")
            return real(kinds, state, event)

        monkeypatch.setattr(runner, "transition", dies)
        r.decide(run.id)
        wait_for(lambda: status(storage, run.id) == "failed")
        ended = storage.get_run(run.id)
        assert ended is not None
        why = ended.stages[1].error or ""
        assert why.startswith("Stuck:") and "RuntimeError: replay diverged" in why
        assert "run.ended" in [e.type for e in notifier.events]
        with pytest.raises(Illegal):
            r.decide(run.id)
    finally:
        r.shutdown()


def test_launch_goes_on_when_one_stuck_run_cannot_be_ended(
    tmp_path: Path,
    storage: SqliteStorage,
    connector: FakeConnector,
    notifier: FakeNotifier,
    monkeypatch: MonkeyPatch,
) -> None:
    bad, good = orphan(storage, "run_bad"), orphan(storage, "run_good")
    real = RunControl.end_stuck

    def end_stuck(self: RunControl, run: Run, why: str, cancel: bool = True) -> Run:
        if run.id == bad.id:
            raise RuntimeError("database is locked")
        return real(self, run, why, cancel)

    monkeypatch.setattr(RunControl, "end_stuck", end_stuck)
    r = make(storage, connector, tmp_path, notifier=notifier)
    r.launch()  # does not raise
    try:
        assert status(storage, bad.id) == "waiting_gate"
        assert status(storage, good.id) == "failed"
    finally:
        r.shutdown()
