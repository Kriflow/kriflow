"""A run records the Skill Packs its stages loaded, beside the package versions it pins: the
composition root tells it at each stage that loads skills, and a Fork keeps its source's."""

from contextlib import closing

from kriflow_kernel import Event
from kriflow_kernel.events import read_after
from kriflow_kernel.sqlite import connect
from kriflow_runs import Runner, StageDef
from runs_fakes import wait_for

REVIEW = StageDef("review", "gate", {"ask": "Approve?", "kind": "approve"})
RENDER = StageDef("render", "connector", {"calls": "maker"})


def updates(runner: Runner) -> list[Event]:
    with closing(connect(runner.storage.path)) as conn:  # type: ignore[attr-defined]
        return [e for e in read_after(conn, "world_a", 0) if e.type == "run.updated"]


def test_a_run_records_the_pack_versions_it_used_and_a_fork_keeps_them(runner: Runner) -> None:
    run = runner.start("world_a", "wf", 1, "Short", [REVIEW, RENDER])
    assert run.skill_packs == {}
    recorded = runner.record_skill_packs(run.id, {"craft": "v1"})
    assert recorded is not None and recorded.skill_packs == {"craft": "v1"}
    assert updates(runner)[-1].payload["skill_packs"] == {"craft": "v1"}
    count = len(updates(runner))
    runner.record_skill_packs(run.id, {"craft": "v1"})  # the same again: no new event
    kept = runner.record_skill_packs(run.id, {})  # a stage after an unpin: what was used stays
    assert kept is not None and kept.skill_packs == {"craft": "v1"}
    assert len(updates(runner)) == count
    again = runner.record_skill_packs(run.id, {"craft": "v2", "other": "1.0"})  # a pin moved
    assert again is not None and again.skill_packs == {"craft": "v2", "other": "1.0"}
    assert runner.record_skill_packs("run_nope", {"craft": "v1"}) is None

    wait_for(lambda: (r := runner.get(run.id)) is not None and r.status == "waiting_gate")
    runner.decide(run.id, "approve")
    wait_for(lambda: (r := runner.get(run.id)) is not None and r.status in ("done", "failed"))
    fork = runner.fork(run.id, 1)
    assert fork.skill_packs == {"craft": "v2", "other": "1.0"}
