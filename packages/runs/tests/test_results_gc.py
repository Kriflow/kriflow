"""The Result Store's sweep, its panel numbers and "Clear results older than" (kriflow#701, ADR
0038): a result an unarchived run links (made it or Reused it) is never dropped, archiving a run
releases its links, a paid result stays 90 days after its last use, the least recently used of
the rest go above the world's cap, a blob no row names is deleted, Standing Answers stay."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import test_reuse
from test_reuse import Maker, connector, run_once, swarm

from kriflow_runs import Runner, StageResult
from kriflow_runs.model import StandingAnswer

maker, runner = test_reuse.maker, test_reuse.runner  # the reuse tests' fixtures

WORLD = "world_a"
LATER = timedelta(hours=2)  # past the grace a just-written blob gets


def keys(runner: Runner) -> set[str]:
    return {r.key for r in runner.storage.results(WORLD)}


def made_by(runner: Runner, run_id: str) -> set[str]:
    return {r.key for r in runner.storage.results(WORLD) if r.run_id == run_id}


def blobs(tmp_path: Path) -> set[str]:
    return {p.name for p in (tmp_path / "worlds" / WORLD / "results" / "blobs").iterdir()}


def test_linked_results_stay_archiving_releases_them_and_paid_ones_stay_90_days(
    runner: Runner, tmp_path: Path
) -> None:
    runner.results.paid = lambda r: r.package == "takes"
    write = run_once(runner, [swarm("write")])
    other = run_once(runner, [swarm("other")])
    paid = run_once(runner, [connector("takes", "takes")])
    reuser = run_once(runner, [swarm("write")])  # Reuses write's result
    assert reuser.stages[0].reused_from is not None
    now = datetime.now(UTC) + LATER
    every = keys(runner)

    assert runner.results.sweep(WORLD, now, cap_bytes=0) == []  # every run still links its own
    assert keys(runner) == every

    for run in (write, other, paid):
        runner.archive(run.id)
    others = made_by(runner, other.id)
    assert set(runner.results.sweep(WORLD, now, cap_bytes=0)) == others
    assert keys(runner) == made_by(runner, write.id) | made_by(runner, paid.id)  # Reused, paid

    runner.archive(reuser.id)
    runner.results.sweep(WORLD, now + timedelta(days=91), cap_bytes=0)
    assert keys(runner) == set()  # released, and the paid one unused past 90 days
    assert blobs(tmp_path) == set()  # no row names them


def test_under_the_cap_nothing_goes_and_above_it_the_least_recently_used_go_first(
    runner: Runner,
) -> None:
    old = run_once(runner, [swarm("old")])
    new = run_once(runner, [swarm("new")])
    for run in (old, new):
        runner.archive(run.id)
    now = datetime.now(UTC) + LATER
    assert runner.results.sweep(WORLD, now, cap_bytes=10**9) == []
    size = runner.results.stats(WORLD)["size_bytes"]
    newest = made_by(runner, new.id)
    runner.results.sweep(WORLD, now, cap_bytes=size - 1)
    assert keys(runner) == newest


def test_a_blob_no_row_names_goes_but_one_just_written_stays(
    runner: Runner, tmp_path: Path
) -> None:
    run_once(runner, [swarm("write")])
    store = tmp_path / "worlds" / WORLD / "results" / "blobs"
    (store / ("f" * 64)).write_text("left behind")
    (store / ".part.x").write_text("being written")
    runner.results.sweep(WORLD, datetime.now(UTC), cap_bytes=10**9)
    assert "f" * 64 in blobs(tmp_path)  # may be a result being recorded right now
    runner.results.sweep(WORLD, datetime.now(UTC) + LATER, cap_bytes=10**9)
    assert "f" * 64 not in blobs(tmp_path) and ".part.x" in blobs(tmp_path)


def test_the_panel_counts_and_clear_older_than_keeps_linked_results_and_standing_answers(
    runner: Runner, maker: Maker
) -> None:
    kept = run_once(runner, [swarm("kept")])
    maker.sizes["big"] = 5000
    gone = run_once(runner, [swarm("small"), swarm("big")])
    runner.archive(gone.id)
    stats = runner.results.stats(WORLD)
    assert stats["results"] == 3 and stats["size_bytes"] > 5000
    biggest = stats["biggest"][0]
    assert biggest["stage"] == "big" and biggest["size_bytes"] > 5000
    assert set(biggest) >= {"key", "run_id", "package", "last_used_at", "spend_usd"}
    answer = StandingAnswer("sta_1", WORLD, "gate", "content", {}, "anuj", "t", kept.id, "s")
    runner.storage.add_standing_answer(answer)

    assert runner.results.clear(WORLD, datetime.now(UTC) - timedelta(days=1)) == 0  # all new
    assert runner.results.clear(WORLD, datetime.now(UTC) + LATER) == 2
    assert keys(runner) == made_by(runner, kept.id)  # the unarchived run's stay
    assert runner.storage.standing_answer(WORLD, "gate") == answer


def test_a_result_row_lists_and_its_size_counts_a_shared_blob_once(runner: Runner) -> None:
    run_once(runner, [swarm("a")])
    rows = runner.storage.results(WORLD)
    assert rows and all(isinstance(r, StageResult) for r in rows)
    on_disk = sum(
        os.stat(runner.results.blobs(WORLD) / b).st_size
        for b in {f["blob"] for r in rows for f in r.files.values()}
    )
    assert runner.results.stats(WORLD)["size_bytes"] == on_disk
