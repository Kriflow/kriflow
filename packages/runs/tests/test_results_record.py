"""Phase 1, record only (kriflow#694): a run records each finished stage's result and each
person's gate answer, and otherwise behaves exactly as before."""

from contextlib import closing
from typing import Any

from kriflow_kernel.sqlite import connect
from kriflow_runs import Run, Runner, StageDef
from kriflow_runs.results import stage_folder
from runs_fakes import FakeConnector, wait_for

REVIEW = StageDef("review", "gate", {"ask": "Approve?", "kind": "approve"})
RENDER = StageDef("render", "connector", {"calls": "maker"})
BOOM = StageDef("explode", "connector", {"calls": "maker"})


def rows(runner: Runner, table: str) -> list[Any]:
    with closing(connect(runner.storage.path)) as conn:  # type: ignore[attr-defined]
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]  # noqa: S608


def ended(runner: Runner, run: Run) -> Run:
    wait_for(lambda: (r := runner.get(run.id)) is not None and r.status in ("done", "failed"))
    done = runner.get(run.id)
    assert done is not None
    return done


def test_a_run_records_finished_stages_and_a_persons_answer(
    runner: Runner, connector: FakeConnector
) -> None:
    def make(run: Run, stage_id: str, stage: StageDef) -> None:
        connector(run, stage_id, stage)
        index = next(s.index for s in run.stages if s.id == stage_id)
        out = stage_folder(runner.data_dir, run, index) / "artifacts" / "cut.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"---\nrun: {run.id}\n---\nA cut.\n")

    runner.connector = make
    run = runner.start("world_a", "wf", 1, "Short", [REVIEW, RENDER, BOOM])
    wait_for(lambda: (r := runner.get(run.id)) is not None and r.status == "waiting_gate")
    runner.decide(run.id, "approve", note="ship it", person=True)
    done = ended(runner, run)
    # unchanged: the run goes as before, failing at its exploding stage
    assert done.status == "failed" and [s.status for s in done.stages] == [
        "done", "done", "failed",
    ]  # fmt: skip
    results = rows(runner, "stage_results")
    assert [r["stage_id"] for r in results] == [done.stages[1].id]  # a failure is never stored
    assert '"artifacts/cut.md"' in results[0]["files"] and run.id not in results[0]["files"]
    answers = rows(runner, "standing_answers")
    assert len(answers) == 1 and '"note": "ship it"' in answers[0]["answer"]


def test_an_agents_answer_is_not_kept_and_a_recording_fault_fails_nothing(
    runner: Runner,
) -> None:
    def broken(_run: Run, _stage: StageDef) -> dict[str, Any]:
        raise RuntimeError("the registry is down")

    runner.results.facts = broken
    run = runner.start("world_a", "wf", 1, "Short", [REVIEW, RENDER])
    wait_for(lambda: (r := runner.get(run.id)) is not None and r.status == "waiting_gate")
    runner.decide(run.id, "approve")  # not a person's
    assert ended(runner, run).status == "done"
    assert rows(runner, "stage_results") == [] and rows(runner, "standing_answers") == []
