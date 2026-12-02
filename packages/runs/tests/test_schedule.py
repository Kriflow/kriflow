"""Workflow schedules on real DBOS cron (ADR 0014): a fired schedule starts an ordinary run."""

import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from kriflow_kernel import new_id
from kriflow_runs import Pinned, Run, Runner, SqliteStorage, StageDef
from kriflow_runs.control import SCHEDULED_WORKFLOW
from kriflow_runs.machine import RunState, RunStatus
from kriflow_runs.runner import _current, _start_tick
from runs_fakes import FakeConnector, FakeNotifier, wait_for

PICK = StageDef("pick", "gate", {"ask": "Pick one.", "kind": "pick"})
EVERY_SECOND = "* * * * * *"


def pin(workflow_id: str, number: int | None = None) -> Pinned:
    if workflow_id == "wf_stale":  # saved before a rule it now breaks
        raise ValueError("a swarm stage cannot build a video")
    if workflow_id not in ("wf_1", "wf_dropped", "wf_live"):
        raise KeyError(workflow_id)
    # wf_dropped's current version no longer has a schedule, but DBOS still holds the old cron.
    cron = None if workflow_id == "wf_dropped" else EVERY_SECOND
    return Pinned(
        "world_1", workflow_id, 2, "Weekly short", [PICK], budget_usd=5.0, schedule=cron,
        skip_when_live=workflow_id == "wf_live",
    )  # fmt: skip


@pytest.fixture
def runner(
    tmp_path: Path, storage: SqliteStorage, connector: FakeConnector, notifier: FakeNotifier
) -> Iterator[Runner]:
    runner = Runner(
        storage, tmp_path / "dbos.sqlite", connector, tmp_path, notifier, poll_seconds=0.05, pin=pin
    )
    runner.launch()
    yield runner
    runner.shutdown()


def test_a_schedule_starts_runs_of_the_current_version_until_removed(runner: Runner) -> None:
    assert runner.schedules() == {}
    runner.schedule("wf_1", EVERY_SECOND)
    assert runner.schedules() == {"wf_1": EVERY_SECOND}

    wait_for(lambda: len(runner.list_all("world_1")) >= 1)
    run = runner.list_all("world_1")[-1]
    assert (run.workflow_id, run.workflow_version, run.name) == ("wf_1", 2, "Weekly short")
    assert run.budget_usd == 5.0
    wait_for(lambda: runner.get(run.id) is not None and runner.get(run.id).status == "waiting_gate")  # type: ignore[union-attr]

    runner.schedule("wf_1", None)
    assert runner.schedules() == {}
    time.sleep(1.5)  # past DBOS's next scheduler poll, so the cron thread has stopped
    # A tick enqueued before that still starts its run, later on a slow machine: let it land.
    wait_for(
        lambda: (
            not runner.client.list_workflows(
                name=SCHEDULED_WORKFLOW, status=["ENQUEUED", "PENDING"], load_input=False
            )
        )
    )
    count = len(runner.list_all("world_1"))
    time.sleep(2.5)
    assert len(runner.list_all("world_1")) == count


def test_a_fired_schedule_for_a_deleted_workflow_starts_nothing(runner: Runner) -> None:
    runner.schedule("wf_gone", EVERY_SECOND)
    time.sleep(2.5)
    assert runner.list_all("world_1") == []


def test_a_tick_of_a_version_that_fails_todays_check_logs_it_and_starts_nothing(
    runner: Runner, caplog: pytest.LogCaptureFixture
) -> None:
    runner.schedule("wf_stale", EVERY_SECOND)
    wait_for(lambda: "fails today's workflow check" in caplog.text)
    assert "cannot build a video" in caplog.text
    assert runner.list_all("world_1") == []


def test_a_tick_after_the_version_dropped_its_schedule_starts_nothing(runner: Runner) -> None:
    runner.schedule("wf_dropped", EVERY_SECOND)
    time.sleep(2.5)
    assert runner.list_all("world_1") == []


def test_sync_makes_dbos_schedules_match_the_workflows(runner: Runner) -> None:
    runner.schedule("wf_old", "0 8 * * 1")
    runner.schedule("wf_1", "0 8 * * 1")
    runner.sync_schedules({"wf_1": "0 9 * * 1", "wf_new": "0 10 * * 2"})
    assert runner.schedules() == {"wf_1": "0 9 * * 1", "wf_new": "0 10 * * 2"}
    with pytest.raises(ValueError):
        runner.schedule("wf_1", "every monday")
    assert "wf_1" not in runner.schedules()


def test_a_busy_database_fails_the_schedule_instead_of_deferring_it(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(_name: str) -> None:
        raise OperationalError("DELETE", {}, Exception("database is locked"))

    monkeypatch.setattr(runner.client, "delete_schedule", locked)
    with pytest.raises(OperationalError, match="database is locked"):
        runner.schedule("wf_1", EVERY_SECOND)


def test_skip_when_live_skips_and_logs_ticks_while_a_run_is_live(
    runner: Runner, caplog: pytest.LogCaptureFixture
) -> None:
    """A tick is skipped while a run of the workflow works; once that run waits at its gate for a
    person, ticks start runs again (issue 622, ADR 0037)."""
    caplog.set_level(logging.INFO, logger="kriflow_runs.runner")
    first = _run("running")
    runner.schedule("wf_live", EVERY_SECOND)
    wait_for(lambda: caplog.text.count("skipped: a run of it is working") >= 2, 30)
    assert [r.id for r in runner.list_all("world_1")] == [first]

    runner.storage.save_state(first, RunState("waiting_gate", ("waiting",)))
    wait_for(lambda: len(runner.list_all("world_1")) >= 2, 30)
    runner.schedule("wf_live", None)


def test_a_run_waiting_at_a_gate_while_a_run_below_it_works_skips_the_tick(
    runner: Runner,
) -> None:
    """A parent at its gate whose child still works counts as working: its family is."""
    parent = _run("waiting_gate")
    child = _run("running", workflow_id="wf_child", parent=parent)
    assert _start_tick("wf_live", "t1") is None
    runner.storage.save_state(child, RunState("waiting_gate", ("waiting",)))
    assert _start_tick("wf_live", "t2") is not None


def test_a_parent_whose_children_all_wait_at_gates_lets_the_tick_start(runner: Runner) -> None:
    """A parent on its workflow stage runs only to wait on its children: when every live child
    waits for a person, the family does, as a daily pilot's does."""
    parent = _run("running")
    child = _run("running", workflow_id="wf_child", parent=parent)
    _run("done", workflow_id="wf_child", parent=parent)
    assert _start_tick("wf_live", "t1") is None
    runner.storage.save_state(child, RunState("waiting_gate", ("waiting",)))
    assert _start_tick("wf_live", "t2") is not None


def test_a_paused_run_still_holds_the_tick_back(runner: Runner) -> None:
    _run("paused")
    assert _start_tick("wf_live", "t1") is None


def _run(status: RunStatus, workflow_id: str = "wf_live", parent: str | None = None) -> str:
    now = datetime.now(UTC).isoformat()
    run = Run(
        new_id("run"), "world_1", workflow_id, 2, "Weekly short", "queued", now, now, [],
        parent_run_id=parent,
    )  # fmt: skip
    run_id = _current().storage.add_run(run, [PICK]).id
    _current().storage.save_state(run_id, RunState(status, ("pending",)))
    return run_id
