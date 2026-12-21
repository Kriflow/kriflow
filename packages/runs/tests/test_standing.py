"""Standing Answers at gates (kriflow#699, ADR 0038): in a `reuse: true` workflow a gate whose
content a person already answered is answered by that answer, through the same decide path,
with no notice to anyone; a confirm gate with nothing to spend after it answers itself. Budget
gates, `reuse: false` gates, a gate asked again and workflows that do not opt in always ask.
Real DBOS on SQLite, fakes for the stage calls, the previews and the package facts."""

import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from kriflow_kernel.events import read_after
from kriflow_kernel.sqlite import connect
from kriflow_runs import (
    PublishField,
    PublishPreview,
    Run,
    Runner,
    SqliteStorage,
    StageDef,
    WorldLists,
)
from kriflow_runs.results import stage_folder
from runs_fakes import FakeNotifier, wait_for

WORLD = "world_a"


class Maker:
    """Both stage calls: records each stage it makes and writes `<name>.md`. A stage named
    `hold` (a `never` tool) waits for `release`. `publish` is a publish connector."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.made: list[str] = []
        self.release = threading.Event()
        self.release.set()
        self.schedule = "2099-01-01"

    def __call__(self, run: Run, stage_id: str, stage: StageDef) -> None:
        self.made.append(stage.name)
        if stage.name == "hold":
            self.release.wait(10)
        index = next(s.index for s in run.stages if s.id == stage_id)
        out = stage_folder(self.data_dir, run, index) / "artifacts" / f"{stage.name}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        note = run.send_back_note(stage.name)  # what was asked shows in what is made
        out.write_text(f"---\nrun: {run.id}\ntitle: {stage.name}\n---\n{stage.name} {note}\n")

    def facts(self, _run: Run, stage: StageDef) -> dict[str, Any]:
        if stage.type != "connector":
            return {}
        never = stage.name in ("hold", "publish")
        return {"name": stage.name, "version": "1", "cache": "never" if never else "pure"}

    def previews(self, _run: Run, stage: StageDef, edits: dict[str, Any]) -> PublishPreview | None:
        if stage.config.get("calls") != "publish":
            return None
        title = edits.get("title", "A title")
        return PublishPreview(
            "publish",
            [
                PublishField("title", "Title", title, editable=True),
                PublishField("schedule", "Goes public", self.schedule),
            ],
        )


@pytest.fixture
def maker(tmp_path: Path) -> Maker:
    return Maker(tmp_path)


@pytest.fixture
def runner(
    tmp_path: Path, storage: SqliteStorage, notifier: FakeNotifier, maker: Maker
) -> Iterator[Runner]:
    runner = Runner(
        storage, tmp_path / "dbos.sqlite", maker, tmp_path, notifier, swarm=maker,
        poll_seconds=0.05, previews=maker.previews,
    )  # fmt: skip
    runner.results.facts = maker.facts
    runner.check = lambda _run, stages: ([], stages)
    runner.launch()
    yield runner
    maker.release.set()
    runner.shutdown()


def swarm(name: str, reuse: bool | None = True) -> StageDef:
    config: dict[str, Any] = {"goal": f"Make {name}.", "done_when": "Made."}
    return StageDef(name, "swarm", config if reuse is None else {**config, "reuse": reuse})


def connector(name: str, reuse: bool | None = True, **more: Any) -> StageDef:
    config: dict[str, Any] = {"calls": name, **more}
    return StageDef(name, "connector", config if reuse is None else {**config, "reuse": reuse})


def gate(name: str, kind: str = "approve", reuse: bool | None = True, **more: Any) -> StageDef:
    config: dict[str, Any] = {"ask": f"{name}?", "kind": kind, **more}
    return StageDef(name, "gate", config if reuse is None else {**config, "reuse": reuse})


def fetch(runner: Runner, run_id: str) -> Run:
    run = runner.get(run_id)
    assert run is not None
    return run


def at(runner: Runner, run_id: str, *status: str) -> Run:
    wait_for(lambda: fetch(runner, run_id).status in status, 20)
    return fetch(runner, run_id)


def start(runner: Runner, stages: list[StageDef]) -> Run:
    return runner.start(WORLD, "wf", 1, "Short", stages)


def opened(runner: Runner, run: Run) -> list[Any]:
    with closing(connect(runner.storage.path)) as conn:  # type: ignore[attr-defined]
        found = read_after(conn, WORLD, 0)
    return [e for e in found if e.type == "gate.opened" and e.run_id == run.id]


def test_a_gate_a_person_answered_answers_itself_in_a_later_run_without_telling_anyone(
    runner: Runner, maker: Maker, notifier: FakeNotifier
) -> None:
    stages = [swarm("write"), gate("review"), connector("render")]
    first = at(runner, start(runner, stages).id, "waiting_gate")
    runner.decide(first.id, note="Looks right.", person=True)
    at(runner, first.id, "done")

    again = at(runner, start(runner, stages).id, "done")
    assert maker.made == ["write", "render"]  # both Reused the second time
    (decision,) = again.decisions
    assert decision.note == "Looks right." and decision.reused_from is not None
    assert decision.reused_from["run_id"] == first.id and decision.reused_from["by"] is None
    assert opened(runner, again) == [] and len(opened(runner, first)) == 1
    told = [e for e in notifier.events if e.run_id == again.id and e.type == "gate.opened"]
    assert told == []
    text = Path(decision.path).read_text()
    assert "Reused: the answer the operator gave at" in text and first.id in text


def test_a_send_back_replays_and_its_note_reaches_the_target(runner: Runner, maker: Maker) -> None:
    stages = [swarm("write"), gate("review")]
    first = at(runner, start(runner, stages).id, "waiting_gate")
    runner.decide(first.id, send_back_to="write", note="Shorter.", person=True)
    wait_for(lambda: fetch(runner, first.id).status == "waiting_gate" and len(maker.made) == 2)
    runner.decide(first.id, person=True)
    at(runner, first.id, "done")

    again = at(runner, start(runner, stages).id, "done")
    assert maker.made == ["write", "write"]  # the second run made nothing
    sent, approved = again.decisions
    assert (sent.send_back_to, sent.note) == ("write", "Shorter.")
    assert sent.reused_from and approved.reused_from and approved.send_back_to is None
    assert again.send_backs == 1  # counted against max_send_backs as the original was


def test_a_changed_publish_preview_asks_again_and_an_unchanged_one_replays_its_edit(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("write"), gate("go", kind="confirm"), connector("publish", reuse=None)]
    first = at(runner, start(runner, stages).id, "waiting_gate")
    runner.decide(first.id, edits={"title": "Mine"}, person=True)
    at(runner, first.id, "done")

    again = at(runner, start(runner, stages).id, "done")
    (decision,) = again.decisions
    assert decision.reused_from and decision.publish == {"title": "Mine", "schedule": "2099-01-01"}
    assert maker.made.count("publish") == 2  # a publish is never Reused

    maker.schedule = "2099-01-02"  # a relative schedule resolving to another day
    third = at(runner, start(runner, stages).id, "waiting_gate")
    assert third.decisions == []
    wait_for(lambda: len(opened(runner, third)) == 1)  # recorded just after the save


def test_reuse_false_gates_budget_gates_and_workflows_that_do_not_opt_in_always_ask(
    runner: Runner,
) -> None:
    for stages in ([swarm("write"), gate("moment", reuse=False)], [gate("plain", reuse=None)]):
        first = at(runner, start(runner, stages).id, "waiting_gate")
        runner.decide(first.id, person=True)
        at(runner, first.id, "done")
        again = at(runner, start(runner, stages).id, "waiting_gate")
        assert again.decisions == []
        wait_for(lambda run=again: len(opened(runner, run)) == 1)  # recorded after the save
        runner.abort(again.id)


def test_ask_me_again_opens_the_gate_and_the_new_answer_is_reused_from_then_on(
    runner: Runner,
) -> None:
    stages = [swarm("write"), gate("review"), swarm("polish")]
    first = at(runner, start(runner, stages).id, "waiting_gate")
    runner.decide(first.id, note="First take.", person=True)
    at(runner, first.id, "done")
    second = at(runner, start(runner, stages).id, "done")
    assert second.decisions[0].note == "First take."

    applied = runner.ask_again(second.id, second.stages[1].id, "operator")
    assert applied.fork is not None  # the run had ended: it opens in the Fork
    fork = at(runner, applied.fork.id, "waiting_gate")
    wait_for(lambda: len(opened(runner, fork)) == 1)
    runner.decide(fork.id, note="Second take.", person=True)
    at(runner, fork.id, "done")

    third = at(runner, start(runner, stages).id, "done")
    assert third.decisions[0].note == "Second take."
    with pytest.raises(ValueError, match="only a gate"):
        runner.ask_again(third.id, third.stages[0].id, "operator")


def test_a_confirm_gate_with_nothing_to_spend_after_it_answers_itself(
    runner: Runner, maker: Maker
) -> None:
    stages = [swarm("quote"), gate("spend", kind="confirm"), connector("takes", input="quote.md")]
    first = at(runner, start(runner, stages).id, "waiting_gate")
    runner.decide(first.id)  # an agent's answer: no Standing Answer is kept
    at(runner, first.id, "done")

    again = at(runner, start(runner, stages).id, "done")
    (decision,) = again.decisions
    assert decision.reused_from == {"auto": "nothing to spend"}
    assert maker.made == ["quote", "takes"]
    assert opened(runner, again) == []


def test_a_reused_answer_moves_the_entries_the_run_holds_named_as_reused(
    runner: Runner, maker: Maker, storage: SqliteStorage
) -> None:
    lists = WorldLists(storage.path)
    runner.lists = lists
    lists.declare(WORLD, "ideas", ["open", "approved"])
    stages = [connector("hold"), gate("review", entry={"approve": "approved"})]
    for key in ("a", "b"):
        lists.add(WORLD, "ideas", key, f"Idea {key}")
    maker.release.clear()
    first = start(runner, stages)
    lists.claim(WORLD, "ideas", first.id, status=["open"], order="key")
    maker.release.set()
    at(runner, first.id, "waiting_gate")
    runner.decide(first.id, person=True)
    at(runner, first.id, "done")

    maker.release.clear()
    again = start(runner, stages)
    wait_for(lambda: maker.made.count("hold") == 2)
    (held,) = lists.claim(WORLD, "ideas", again.id, status=["open"], order="key")
    maker.release.set()
    at(runner, again.id, "done")
    assert lists.get(WORLD, "ideas", held.key).status == "approved"
    history = lists.history(WORLD, "ideas", held.key)
    moves = [(e.payload.get("to"), e.payload.get("by")) for e in history]
    assert ("approved", "operator, reused") in moves
