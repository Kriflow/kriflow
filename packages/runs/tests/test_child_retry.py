"""A failed stage of a child run whose parent has ended is retried (the incident of 2026-12-05):
the Fork stays in the parent's family, takes over the Item and its Entry, and its end settles
both. Real DBOS on SQLite; a connector that fails until the world is signed in behind it."""

from pathlib import Path

import pytest

from kriflow_runs import (
    Illegal,
    Pinned,
    Run,
    RunChange,
    Runner,
    SqliteStorage,
    StageDef,
    WorldLists,
)
from runs_fakes import FakeConnector, wait_for

WORLD = "world_a"
WORK = StageDef("work", "connector", {"calls": "reply"})
UPLOAD = StageDef("upload", "connector", {"calls": "reply"})


class SignIn(FakeConnector):
    """Fails the `upload` stage, as a connector without Setup does, until `signed_in`."""

    signed_in = False

    def __call__(self, run: Run, stage_id: str, stage: StageDef) -> None:
        super().__call__(run, stage_id, stage)
        if stage.name == "upload" and not self.signed_in:
            raise RuntimeError("ConnectorError: youtube needs its Setup on the Connectors page")


@pytest.fixture
def connector() -> SignIn:
    return SignIn()


@pytest.fixture
def lists(runner: Runner, storage: SqliteStorage, tmp_path: Path) -> WorldLists:
    lists = WorldLists(storage.path)
    runner.lists = lists
    lists.declare(WORLD, "topics", ["open", "working", "made"], done=["made"], parked=None)
    lists.add(WORLD, "topics", "t-a", "Topic A", fields={"rank": 1})
    return lists


def fetch(runner: Runner, run_id: str) -> Run:
    run = runner.get(run_id)
    assert run is not None
    return run


def at(runner: Runner, run_id: str, status: str) -> Run:
    wait_for(lambda: fetch(runner, run_id).status == status, 20)
    return fetch(runner, run_id)


def incident(runner: Runner, lists: WorldLists) -> tuple[Run, Run]:
    """A done parent whose one Item's child failed at `upload`, twice (its Entry spent)."""

    def pin(workflow_id: str, _version: int | None = None) -> Pinned:
        return Pinned(WORLD, workflow_id, 1, "video", [WORK, UPLOAD])

    runner.pin = pin
    query = {"list": "topics", "status": ["open"], "take": 1, "on_start": "working"}
    query |= {"on_finish": "made"}
    fan = StageDef("each", "workflow", {"from_list": query, "runs": "wf_video", "as_": "item.md"})
    parent = at(runner, runner.start(WORLD, "wf_p", 1, "Pickup", [fan]).id, "done")
    (item,) = parent.stages[0].items
    assert item.status == "failed" and item.child is not None
    child = at(runner, item.child.id, "failed")
    assert lists.get(WORLD, "topics", "t-a").claimed_by is None
    return parent, child


def test_a_failed_stage_of_a_child_of_an_ended_parent_retries_and_settles_item_and_entry(
    runner: Runner, lists: WorldLists, connector: SignIn
) -> None:
    parent, child = incident(runner, lists)
    connector.signed_in = True  # the person signed in
    upload = next(s for s in child.stages if s.name == "upload")

    retry = runner.fork(child.id, upload.index)

    assert retry.parent_run_id == parent.id and retry.budget_usd is None
    done = at(runner, retry.id, "done")
    assert [s.status for s in done.stages] == ["done", "done"]
    (item,) = fetch(runner, parent.id).stages[0].items
    assert (item.status, item.child.id if item.child else None) == ("done", retry.id)
    entry = lists.get(WORLD, "topics", "t-a")
    assert (entry.status, entry.claimed_by) == ("made", None)


def test_the_retry_by_a_run_change_works_too_and_a_failed_retry_settles_the_item_failed(
    runner: Runner, lists: WorldLists, connector: SignIn
) -> None:
    parent, child = incident(runner, lists)
    upload = next(s for s in child.stages if s.name == "upload")
    change = RunChange("rerun", upload.id)
    proposal = runner.propose(child.id, change)
    assert not proposal.violations  # the family check no longer refuses it

    applied = runner.apply(child.id, change, proposal.revision, "operator")
    assert applied.fork is not None
    retry_id = applied.fork.id
    assert fetch(runner, retry_id).parent_run_id == parent.id
    at(runner, retry_id, "failed")  # still not signed in
    (item,) = fetch(runner, parent.id).stages[0].items
    assert item.status == "failed"


def test_a_child_of_a_parent_still_running_is_still_refused_a_fork(
    runner: Runner, lists: WorldLists
) -> None:
    def pin(workflow_id: str, _version: int | None = None) -> Pinned:
        return Pinned(WORLD, workflow_id, 1, "video", [StageDef("hold", "gate", {"ask": "Ok?"})])

    runner.pin = pin
    query = {"list": "topics", "status": ["open"], "take": 1}
    fan = StageDef("each", "workflow", {"from_list": query, "runs": "wf_video", "as_": "item.md"})
    parent = runner.start(WORLD, "wf_p", 1, "Pickup", [fan])
    wait_for(lambda: bool(runner.storage.child_run_ids(parent.id)))
    child_id = runner.storage.child_run_ids(parent.id)[0]
    at(runner, child_id, "waiting_gate")
    with pytest.raises(Illegal, match="child of"):
        runner.fork(child_id, 0)
