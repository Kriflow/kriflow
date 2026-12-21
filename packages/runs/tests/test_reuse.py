"""Reuse in the runner behind `reuse: true` (kriflow#697, ADR 0038): a stage whose Result Key
already has a Stage Result is laid in from the Result Store and marked done with `reused_from`,
calling nothing and spending nothing. A workflow that does not opt in runs exactly as before.
Real DBOS on SQLite, fakes for the stage calls and the package facts."""

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from kriflow_kernel.sqlite import connect
from kriflow_runs import Run, RunChange, Runner, SqliteStorage, StageDef
from kriflow_runs.results import stage_folder
from runs_fakes import FakeNotifier, wait_for


class Maker:
    """Stands in for both stage calls: records each stage it makes and writes its output, which
    names the run (as real artifacts do) and the package version a connector stage runs at.
    A stage named in `failing` fails once."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.made: list[str] = []
        self.failing: set[str] = set()
        self.versions: dict[str, str] = {}
        self.sizes: dict[str, int] = {}
        """Bytes of padding a stage's output gets, by stage name."""

    def __call__(self, run: Run, stage_id: str, stage: StageDef) -> None:
        self.made.append(stage.name)
        if stage.name in self.failing:
            self.failing.discard(stage.name)
            raise RuntimeError(f"{stage.name} broke")
        index = next(s.index for s in run.stages if s.id == stage_id)
        out = stage_folder(self.data_dir, run, index) / "artifacts" / f"{stage.name}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        version = self.versions.get(str(stage.config.get("calls")), "")
        pad = "x" * self.sizes.get(stage.name, 0)
        out.write_text(f"---\nrun: {run.id}\n---\n{stage.name} {version}\n{pad}")

    def facts(self, _run: Run, stage: StageDef) -> dict[str, Any]:
        """A connector stage's package facts: `takes` is pure, `quote` is never."""
        if stage.type != "connector":
            return {}
        calls = str(stage.config["calls"])
        cache = "never" if calls == "quote" else "pure"
        return {"name": calls, "version": self.versions.get(calls, "1.0.0"), "cache": cache}


@pytest.fixture
def maker(tmp_path: Path) -> Maker:
    return Maker(tmp_path)


@pytest.fixture
def runner(
    tmp_path: Path, storage: SqliteStorage, notifier: FakeNotifier, maker: Maker
) -> Iterator[Runner]:
    runner = Runner(
        storage, tmp_path / "dbos.sqlite", maker, tmp_path, notifier, swarm=maker,
        poll_seconds=0.05,
    )  # fmt: skip
    runner.results.facts = maker.facts
    runner.check = lambda _run, stages: ([], stages)
    runner.launch()
    yield runner
    runner.shutdown()


def swarm(name: str, reuse: bool | None = True) -> StageDef:
    config: dict[str, Any] = {"goal": f"Make {name}.", "done_when": "Made."}
    return StageDef(name, "swarm", config if reuse is None else {**config, "reuse": reuse})


def connector(name: str, calls: str, reuse: bool | None = True, **more: Any) -> StageDef:
    config: dict[str, Any] = {"calls": calls, **more}
    return StageDef(name, "connector", config if reuse is None else {**config, "reuse": reuse})


def ended(runner: Runner, run: Run) -> Run:
    def over() -> bool:
        r = runner.get(run.id)
        return r is not None and r.status in ("done", "failed")

    wait_for(over)
    done = runner.get(run.id)
    assert done is not None
    return done


def run_once(runner: Runner, stages: list[StageDef]) -> Run:
    return ended(runner, runner.start("world_a", "wf", 1, "Short", stages))


def events(runner: Runner, kind: str) -> list[dict[str, Any]]:
    with closing(connect(runner.storage.path)) as conn:  # type: ignore[attr-defined]
        rows = conn.execute("SELECT payload FROM events WHERE type = ?", (kind,)).fetchall()
    return [json.loads(r[0]) for r in rows]


def test_a_run_again_of_a_run_failed_at_stage_5_makes_only_stage_5_on(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm(f"s{i}") for i in range(1, 7)]
    maker.failing = {"s5"}
    first = run_once(runner, stages)
    assert first.status == "failed" and maker.made == ["s1", "s2", "s3", "s4", "s5"]

    maker.made.clear()
    again = run_once(runner, stages)
    assert again.status == "done" and maker.made == ["s5", "s6"]
    reused = [s.reused_from for s in again.stages]
    assert [r and r["run_id"] for r in reused] == [first.id] * 4 + [None, None]
    assert reused[0] is not None and reused[0]["stage_id"] == first.stages[0].id
    assert reused[0]["stage_name"] == "s1" and reused[0]["key"]
    # its files are laid in, the run's own ids filled in again
    text = (stage_folder(runner.data_dir, again, 0) / "artifacts" / "s1.md").read_text()
    assert f"run: {again.id}" in text and first.id not in text
    assert [e["stage"] for e in events(runner, "stage.reused")] == ["s1", "s2", "s3", "s4"]


def test_a_changed_package_version_misses_only_its_stages_and_what_follows(
    runner: Runner, maker: Maker
) -> None:
    stages = [
        connector("voice", "takes"),
        connector("render", "renderer", input="voice.md"),
        swarm("review"),
        connector("other", "takes", params={"line": 2}),
    ]
    run_once(runner, stages)
    maker.made.clear()
    maker.versions["renderer"] = "2.0.0"
    again = run_once(runner, stages)
    assert maker.made == ["render", "review"]
    assert [s.reused_from is not None for s in again.stages] == [True, False, False, True]


def test_a_pure_tool_is_called_once_across_two_runs_and_a_never_tool_every_time(
    runner: Runner, maker: Maker
) -> None:
    stages = [connector("quote", "quote"), connector("takes", "takes")]
    run_once(runner, stages)
    run_once(runner, stages)
    assert maker.made == ["quote", "takes", "quote"]


def test_a_missing_blob_is_a_miss_and_drops_the_row(
    runner: Runner, maker: Maker, tmp_path: Path
) -> None:
    stages = [connector("takes", "takes")]
    run_once(runner, stages)
    for blob in (tmp_path / "worlds" / "world_a" / "results" / "blobs").iterdir():
        blob.unlink()
    again = run_once(runner, stages)
    assert maker.made == ["takes", "takes"] and again.stages[0].reused_from is None


def test_a_workflow_without_reuse_behaves_exactly_as_before(runner: Runner, maker: Maker) -> None:
    stages = [swarm("write", reuse=None), connector("takes", "takes", reuse=None)]
    run_once(runner, stages)
    again = run_once(runner, stages)
    assert maker.made == ["write", "takes", "write", "takes"]
    assert all(s.reused_from is None for s in again.stages)
    assert events(runner, "stage.reused") == []


def test_a_stages_own_reuse_false_and_a_retro_are_always_made(runner: Runner, maker: Maker) -> None:
    stages = [swarm("write", reuse=False), connector("takes", "takes")]
    run_once(runner, stages)
    run_once(runner, stages)
    assert maker.made == ["write", "takes", "write"]


def test_make_again_a_rerun_with_no_note_makes_the_stage_fresh(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("write"), swarm("polish")]
    first = run_once(runner, stages)
    run_once(runner, stages)
    assert maker.made == ["write", "polish"]
    rerun = RunChange("rerun", first.stages[0].id, {})
    proposal = runner.propose(first.id, rerun)
    applied = runner.apply(first.id, rerun, proposal.revision, "operator")
    assert applied.fork is not None
    fork = runner.get(applied.fork.id)
    assert fork is not None
    fork = ended(runner, fork)
    # made fresh; what follows keys on what it made, so an identical make is still Reused
    assert maker.made == ["write", "polish", "write"]
    assert [s.reused_from is not None for s in fork.stages] == [False, True]


def test_a_reused_stage_takes_no_follow_up(runner: Runner) -> None:
    stages = [swarm("write")]
    run_once(runner, stages)
    again = run_once(runner, stages)
    proposal = runner.propose(again.id, RunChange("follow_up", again.stages[0].id, {"note": "x"}))
    assert proposal.violations == [
        "write was Reused, so no agent session is here to continue: make it again instead"
    ]
