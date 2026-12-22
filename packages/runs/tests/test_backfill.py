"""The backfill (kriflow#702, ADR 0038 decision 5): the finished stages of runs since a time
whose files still exist are keyed into the Result Store, and their gates' answers kept as
Standing Answers, exactly as recording them live would have. Idempotent, and it never changes
a run. Real DBOS on SQLite, the Standing Answer tests' fakes."""

from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest
import test_standing
from test_standing import Maker, at, connector, gate, start, swarm

from kriflow_kernel.sqlite import connect
from kriflow_runs import Run, Runner
from kriflow_runs.results import stage_folder

maker, runner = test_standing.maker, test_standing.runner  # its fixtures
WORLD = "world_a"
LONG_AGO = "2000-01-01T00:00:00+00:00"


def forget(runner: Runner) -> None:
    """The store as it was before recording began: no results, no Standing Answers."""
    with closing(connect(runner.storage.path)) as conn:  # type: ignore[attr-defined]
        conn.execute("DELETE FROM stage_results")
        conn.execute("DELETE FROM standing_answers")
        conn.commit()


def stored(runner: Runner) -> tuple[set[str], set[str]]:
    with closing(connect(runner.storage.path)) as conn:  # type: ignore[attr-defined]
        keys = {r[0] for r in conn.execute("SELECT key FROM stage_results")}
        gates = {r[0] for r in conn.execute("SELECT gate_key FROM standing_answers")}
    return keys, gates


def answered(runner: Runner, stages: list) -> Run:
    run = at(runner, start(runner, stages).id, "waiting_gate")
    runner.decide(run.id, note="Good.", person=True)
    return at(runner, run.id, "done", "failed")


def test_it_keys_what_recording_live_would_have_once_and_never_changes_a_run(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("write"), gate("review"), connector("render")]
    run = answered(runner, stages)
    live = stored(runner)
    assert live[0] and live[1]
    forget(runner)
    before = runner.get(run.id)

    assert runner.backfill(WORLD, LONG_AGO) == {"runs": 1, "stages": 2, "answers": 1}

    assert stored(runner) == live
    assert runner.get(run.id) == before
    assert runner.backfill(WORLD, LONG_AGO) == {"runs": 1, "stages": 0, "answers": 0}
    forget(runner)
    assert runner.backfill(WORLD, "2999-01-01T00:00:00+00:00")["runs"] == 0  # too old


def test_a_pruned_or_reused_stage_and_a_reused_answer_are_left_out(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("write"), gate("review"), connector("render")]
    first = answered(runner, stages)
    again = at(runner, start(runner, stages).id, "done")  # all Reused, its answer too
    sidecar = stage_folder(runner.data_dir, first, 2) / "artifacts" / "render.mp4.md"
    sidecar.write_text("---\ntype: file\ndeleted: 2026-12-01T00:00:00+00:00\n---\nGone.\n")
    assert all(s.reused_from for s in again.stages if s.type != "gate")
    forget(runner)

    counts = runner.backfill(WORLD, LONG_AGO)

    assert counts == {"runs": 2, "stages": 1, "answers": 1}  # write and review of the first


def test_each_file_is_read_at_most_twice_however_many_stages_follow_it(
    runner: Runner, maker: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every stage's key reads the files of every stage before it: a run's frames were read
    and hashed once per later stage, and its backfill took an hour. Now once for the hash and
    once to store it."""
    run = at(runner, start(runner, [swarm(n) for n in "abcde"]).id, "done")
    forget(runner)
    runner.results._hashes.clear()  # a fresh process
    reads: Counter[str] = Counter()
    read = runner.results._file

    def counted(file: Path, run: Run) -> tuple[str, bool, bytes | None]:
        reads[file.name] += 1
        return read(file, run)

    monkeypatch.setattr(runner.results, "_file", counted)

    assert runner.backfill(WORLD, LONG_AGO) == {"runs": 1, "stages": 5, "answers": 0}
    assert reads["a.md"] == 2, reads
    assert max(reads.values()) <= 2
    assert runner.get(run.id) is not None
