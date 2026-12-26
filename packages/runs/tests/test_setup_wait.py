"""A connector stage whose connector needs its Setup or sign-in again waits at a gate of kind
`setup` instead of failing the run (the 2026-12-22 YouTube sign-in that lapsed): the inbox
lists it and the Notifier hears of it once, the run keeps its Entry with no failure counted,
the wait survives a restart, and once the Setup is saved the stage runs again by itself.
Real DBOS on SQLite."""

from pathlib import Path

import pytest

from kriflow_runs import (
    Illegal,
    Pinned,
    Run,
    RunLink,
    Runner,
    SqliteStorage,
    StageDef,
    WorldLists,
)
from kriflow_runs.model import setup_wait
from runs_fakes import FakeConnector, FakeNotifier, wait_for

WORLD = "world_1"
RENDER = StageDef("render", "connector", {"calls": "render"})
PUBLISH = StageDef("youtube", "connector", {"calls": "youtube"})
WHY = "youtube needs sign-in on the Connectors page"


class SignedOut(FakeConnector):
    """The `youtube` stage waits for sign-in, as the core's connector stage answers for a
    NeedsSetup, until `signed_in`."""

    signed_in = False

    def __call__(self, run: Run, stage_id: str, stage: StageDef) -> str | None:  # type: ignore[override]
        super().__call__(run, stage_id, stage)
        if stage.name == "youtube" and not self.signed_in:
            return setup_wait(WHY)
        return None


@pytest.fixture
def connector() -> SignedOut:
    return SignedOut()


def fetch(runner: Runner, run_id: str) -> Run:
    run = runner.get(run_id)
    assert run is not None
    return run


def at(runner: Runner, run_id: str, status: str) -> Run:
    wait_for(lambda: fetch(runner, run_id).status == status, 20)
    return fetch(runner, run_id)


def ready(names: list[str]):  # type: ignore[no-untyped-def]
    """`ready` for resume_setup_waits: the connectors whose Setup is complete, in any world."""
    return lambda _world, name: name in names


def test_a_stage_that_needs_sign_in_waits_and_runs_again_once_it_is_saved(
    runner: Runner, connector: SignedOut, notifier: FakeNotifier
) -> None:
    run = at(runner, runner.start(WORLD, "wf_1", 1, "Pilot", [RENDER, PUBLISH]).id, "waiting_gate")
    assert [s.status for s in run.stages] == ["done", "waiting"]
    (gate,) = runner.gates()
    assert (gate.kind, gate.ask, gate.stage_name) == ("setup", WHY, "youtube")
    wait_for(lambda: any(e.type == "gate.opened" for e in notifier.events))
    (opened,) = [e for e in notifier.events if e.type == "gate.opened"]
    assert (opened.payload["kind"], opened.payload["ask"]) == ("setup", WHY)
    assert not any(e.type == "run.ended" for e in notifier.events)

    assert runner.resume_setup_waits(ready(["render"])) == []  # not this one's connector
    assert fetch(runner, run.id).status == "waiting_gate"
    connector.signed_in = True
    assert runner.resume_setup_waits(ready(["youtube"])) == [run.id]
    done = at(runner, run.id, "done")
    assert [name for _, name in connector.calls] == ["render", "youtube", "youtube"]
    assert done.stages[1].error is None and done.decisions == []
    assert [e.type for e in notifier.events].count("gate.opened") == 1


def test_a_person_may_try_again_or_abort_but_not_answer_otherwise(
    runner: Runner, connector: SignedOut
) -> None:
    run = at(runner, runner.start(WORLD, "wf_1", 1, "Pilot", [PUBLISH]).id, "waiting_gate")
    with pytest.raises(ValueError, match="takes choice retry"):
        runner.decide(run.id, choice="posted")
    with pytest.raises(Illegal, match="cannot send back"):
        runner.decide(run.id, choice="retry", send_back_to="youtube")
    runner.decide(run.id, choice="retry", person=True)  # still signed out: it waits again
    wait_for(lambda: len(connector.calls) == 2)
    again = at(runner, run.id, "waiting_gate")
    assert runner.gates()[0].kind == "setup" and again.decisions[0].kind == "setup"
    runner.abort(run.id, person=True)
    assert at(runner, run.id, "aborted").stages[0].status == "failed"
    assert runner.gates() == []


def test_the_wait_survives_a_restart(
    tmp_path: Path, storage: SqliteStorage, connector: SignedOut, notifier: FakeNotifier
) -> None:
    first = Runner(storage, tmp_path / "dbos.sqlite", connector, tmp_path, poll_seconds=0.05)
    first.launch()
    run = at(first, first.start(WORLD, "wf_1", 1, "Pilot", [PUBLISH]).id, "waiting_gate")
    first.shutdown()

    second = Runner(
        storage, tmp_path / "dbos.sqlite", connector, tmp_path, notifier, poll_seconds=0.05
    )
    second.launch()
    try:
        assert fetch(second, run.id).status == "waiting_gate"
        assert second.gates()[0].kind == "setup"
        connector.signed_in = True
        assert second.resume_setup_waits(ready(["youtube"])) == [run.id]
        at(second, run.id, "done")
    finally:
        second.shutdown()


def test_a_child_waiting_for_sign_in_keeps_its_entry_and_counts_no_failure(
    runner: Runner, storage: SqliteStorage, connector: SignedOut
) -> None:
    """The fan-out Pilot of 2026-12-22: the child failed, the parent retried it the next day,
    and the Entry was parked after two failures. Waiting, nothing fails or is retried."""
    lists = WorldLists(storage.path)
    runner.lists = lists
    lists.declare(WORLD, "topics", ["open", "working", "made"], done=["made"], parked=None)
    lists.add(WORLD, "topics", "t-a", "Topic A", fields={"rank": 1})

    def pin(workflow_id: str, _version: int | None = None) -> Pinned:
        return Pinned(WORLD, workflow_id, 1, "short", [RENDER, PUBLISH])

    runner.pin = pin
    query = {"list": "topics", "status": ["open"], "take": 1, "on_start": "working"}
    query |= {"on_finish": "made"}
    fan = StageDef("each", "workflow", {"from_list": query, "runs": "wf_short", "as_": "item.md"})
    parent = runner.start(WORLD, "wf_p", 1, "Pilot", [fan])

    def linked() -> RunLink | None:  # an Item is listed before its child run is linked
        items = fetch(runner, parent.id).stages[0].items
        return items[0].child if items else None

    wait_for(lambda: linked() is not None, 20)
    child = linked()
    assert child is not None
    at(runner, child.id, "waiting_gate")
    entry = lists.get(WORLD, "topics", "t-a")
    assert (entry.claimed_by, entry.fields.get("failures")) == (child.id, None)
    assert fetch(runner, parent.id).status == "running"

    connector.signed_in = True
    assert runner.resume_setup_waits(ready(["youtube"])) == [child.id]
    at(runner, parent.id, "done")
    entry = lists.get(WORLD, "topics", "t-a")
    assert (entry.status, entry.claimed_by, entry.fields.get("failures")) == ("made", None, None)
