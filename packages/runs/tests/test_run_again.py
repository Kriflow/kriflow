"""Run Again (kriflow#703, ADR 0038): a new run of the workflow's current version with the same
given inputs, every stage whose key has a result Reused, optionally one stage made fresh. It
records `again_from` and shows in the source's lineage. A workflow without `reuse` keeps
today's Fork onto the current version. Real DBOS on SQLite, the reuse tests' fakes."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_reuse
from test_reuse import Maker, ended, swarm

from kriflow_runs import Illegal, Pinned, Run, Runner, StageDef
from kriflow_runs.results import run_folder

maker, runner = test_reuse.maker, test_reuse.runner  # the reuse tests' fixtures
WORLD = "world_a"


def saved(runner: Runner, stages: list[StageDef], version: int = 1) -> None:
    """The workflow `wf` as saved now: `version` is its current one."""
    runner.pin = lambda _id, n=None: Pinned(WORLD, "wf", n or version, "Short", stages)


def first(runner: Runner, stages: list[StageDef]) -> Run:
    saved(runner, stages)
    return ended(runner, runner.start(WORLD, "wf", 1, "Short", stages))


def fetch(runner: Runner, run_id: str) -> Run:
    run = runner.get(run_id)
    assert run is not None
    return run


def test_a_failed_run_runs_again_on_the_current_version_making_only_what_is_new(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("write"), swarm("voice"), swarm("cut")]
    maker.failing = {"cut"}
    source = first(runner, stages)
    assert source.status == "failed"
    saved(runner, [*stages[:2], swarm("cut")], version=2)  # a fix saved since
    maker.made.clear()

    again = runner.run_again(source.id, by="anuj")

    assert again.workflow_version == 2 and again.forked_from is None
    assert again.again_from is not None and again.again_from["run_id"] == source.id
    assert (again.again_from["fresh"], again.again_from["by"]) == (None, "anuj")
    done = ended(runner, again)
    assert done.status == "done" and maker.made == ["cut"]
    assert [s.reused_from is not None for s in done.stages] == [True, True, False]
    assert fetch(runner, source.id).status == "failed"  # the source stays as it was
    assert [f.id for f in fetch(runner, source.id).forks] == [again.id]  # lineage


def test_making_a_stage_fresh_makes_it_and_reuses_the_rest(runner: Runner, maker: Maker) -> None:
    source = first(runner, [swarm("write"), swarm("voice"), swarm("cut")])
    maker.made.clear()

    again = ended(runner, runner.run_again(source.id, "voice"))

    assert again.again_from is not None and again.again_from["fresh"] == "voice"
    # made afresh; what follows keys on what it made, so an identical make is still Reused
    assert maker.made == ["voice"]
    assert [s.reused_from is not None for s in again.stages] == [True, False, True]
    with pytest.raises(Illegal, match="no stage 'nope'"):
        runner.run_again(source.id, "nope")


def test_the_given_inputs_go_with_it(runner: Runner, tmp_path: Path) -> None:
    source = first(runner, [swarm("write")])
    given = run_folder(tmp_path, source) / "given" / "item.md"
    given.parent.mkdir(parents=True)
    given.write_text("the topic")

    again = runner.run_again(source.id)

    assert (run_folder(tmp_path, again) / "given" / "item.md").read_text() == "the topic"
    ended(runner, again)


def test_a_workflow_without_reuse_forks_onto_the_current_version_as_before(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("write", reuse=None), swarm("cut", reuse=None)]
    maker.failing = {"cut"}
    source = first(runner, stages)
    saved(runner, stages, version=2)
    maker.made.clear()

    again = runner.run_again(source.id)

    assert again.again_from is None and again.forked_from is not None
    assert (again.forked_from.id, again.fork_stage_index, again.workflow_version) == (
        source.id,
        1,
        2,
    )
    assert ended(runner, again).status == "done" and maker.made == ["cut"]


def test_fork_onto_the_current_version_is_run_again_where_the_workflow_reuses(
    runner: Runner, maker: Maker
) -> None:
    source = first(runner, [swarm("write"), swarm("cut")])
    maker.made.clear()

    again = runner.fork(source.id, 1, current=True)  # the API and MCP alias

    assert again.forked_from is None and again.again_from is not None
    assert again.again_from["fresh"] == "cut"  # a finished stage forked from is made fresh
    assert ended(runner, again).status == "done" and maker.made == ["cut"]
    plain = runner.fork(source.id, 1)  # a Fork on the run's own version is still a Fork
    assert plain.forked_from is not None and plain.again_from is None
    ended(runner, plain)


def test_a_run_with_no_saved_workflow_is_refused(runner: Runner) -> None:
    ad_hoc = ended(runner, runner.start(WORLD, None, None, "Goal", [swarm("goal")]))
    with pytest.raises(Illegal, match="no saved workflow"):
        runner.run_again(ad_hoc.id)
    with pytest.raises(KeyError):
        runner.run_again("run_nope")


def test_an_old_run_reads_back_with_no_again_from(runner: Runner) -> None:
    source: Any = first(runner, [swarm("write")])
    assert source.again_from is None and source.visit_cause("write") is None


def test_making_an_outward_effect_fresh_never_posts_again(runner: Runner) -> None:
    """Its content-derived key holds no Make again salt: the post already made is found."""
    source = first(runner, [swarm("write"), swarm("post")])
    again = runner.run_again(source.id, "post")
    plain = replace(again, again_from=None)
    sent = {"title": "Hi"}
    assert runner.results.effect_key(again, 1, "meta", "publish", sent) == (
        runner.results.effect_key(plain, 1, "meta", "publish", sent)
    )
    assert runner.results.stage_key(again, 1)[0] != runner.results.stage_key(plain, 1)[0]
    ended(runner, again)
