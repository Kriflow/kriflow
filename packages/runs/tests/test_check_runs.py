"""Check runs (kriflow#704, ADR 0038): a stage of a `check` run that calls a paid tool and
misses the Result Store fails the run instead of paying; one whose paid results were seeded
spends nothing and archives itself. Real DBOS on SQLite, the Standing Answer tests' fakes."""

from datetime import UTC, datetime

import test_standing
from test_standing import Maker, at, connector, start

from kriflow_runs import Runner, StageDef
from runs_fakes import FakeNotifier

maker, runner = test_standing.maker, test_standing.runner  # its fixtures
WORLD = test_standing.WORLD


def checked(name: str) -> StageDef:
    return connector(name, check=True)


def test_a_check_run_never_pays_and_archives_itself_once_it_passes(
    runner: Runner, maker: Maker, notifier: FakeNotifier
) -> None:
    runner.paid = lambda _run, stage: stage.name == "voice"
    check = [checked("voice"), checked("render")]

    failed = at(runner, start(runner, check).id, "failed")
    assert maker.made == [] and failed.archived_at is None
    assert "paid tool" in (failed.stages[0].error or "")

    def ended() -> list[str]:  # told just after the status is saved
        return [
            e.payload["status"]
            for e in notifier.events
            if e.type == "run.ended" and e.run_id == failed.id
        ]

    test_standing.wait_for(lambda: ended() != [])
    assert ended() == ["failed"]  # it stays, and tells

    at(runner, start(runner, [connector("voice"), connector("render")]).id, "done")  # the seed
    assert maker.made == ["voice", "render"]

    passed = at(runner, start(runner, check).id, "done")
    assert maker.made == ["voice", "render"]  # both Reused: `check` is not in a key
    test_standing.wait_for(lambda: runner.get(passed.id).archived_at is not None)  # type: ignore[union-attr]


def test_a_free_stage_of_a_check_run_runs_on_a_miss(runner: Runner, maker: Maker) -> None:
    runner.paid = lambda _run, stage: stage.name == "voice"
    passed = at(runner, start(runner, [checked("render")]).id, "done")
    assert maker.made == ["render"]
    test_standing.wait_for(lambda: runner.get(passed.id).archived_at is not None)  # type: ignore[union-attr]


def test_the_results_the_last_passed_check_reused_are_pinned_from_gc(
    runner: Runner, maker: Maker
) -> None:
    runner.paid = lambda _run, stage: stage.name == "voice"
    seed = at(runner, start(runner, [connector("voice")]).id, "done")
    runner.archive(seed.id)
    assert runner.storage.linked_keys(WORLD) == set()  # type: ignore[attr-defined]

    passed = at(runner, start(runner, [checked("voice")]).id, "done")
    test_standing.wait_for(lambda: runner.get(passed.id).archived_at is not None)  # type: ignore[union-attr]
    (key,) = runner.storage.linked_keys(WORLD)  # type: ignore[attr-defined]
    assert passed.stages[0].reused_from and passed.stages[0].reused_from["key"] == key
    assert runner.results.sweep(WORLD, datetime.now(UTC), 0) == []
