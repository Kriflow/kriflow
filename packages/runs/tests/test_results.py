"""Result Keys, the Result Store and Standing Answers, record only (kriflow#694, ADR 0038)."""

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kriflow_kernel import scrub
from kriflow_runs import KEY_EXCLUDED, Results, Run, SqliteStorage, StageDef
from kriflow_runs import results as results_mod
from kriflow_runs.model import AppliedChange, Decision, RunStageView
from kriflow_runs.results import run_folder, stage_folder
from runs_fakes import migrated

QUOTE = {"calls": "voices", "params": {"tool": "quote"}, "output": "quote.json"}
TAKES = {"calls": "voices", "input": "script.md", "params": {"tool": "takes"}, "output": "t.wav"}
PITCH = {"goal": "Pitch three ideas", "done_when": "three", "agents": 1, "model": None}
REVIEW = {"ask": "Good?", "kind": "approve"}


def make_run(run_id: str, stages: list[tuple[str, str, dict[str, Any]]], **more: Any) -> Run:
    views = [
        RunStageView(f"{run_id}-s{i}", i, name, kind, "done", config=config)
        for i, (name, kind, config) in enumerate(stages)
    ]
    return Run(run_id, "world_a", "wf", 1, "Short", "running", "t", "t", views, **more)


class Facts:
    """The composition root's facts, as a test sets them."""

    def __init__(self) -> None:
        self.version = "1.0.0"
        self.settings: dict[str, Any] = {"engine": "http://tts"}
        self.models = ["opus"]
        self.cache = {"quote": "never", "takes": "pure"}

    def __call__(self, run: Run, stage: StageDef) -> dict[str, Any]:
        if stage.type == "swarm":
            return {"models": self.models}
        if stage.type != "connector":
            return {}
        tool = stage.config["params"]["tool"]
        return {
            "name": "voices",
            "version": self.version,
            "settings": self.settings,
            "cache": self.cache[tool],
        }


@pytest.fixture
def store(tmp_path: Path) -> Results:
    return Results(SqliteStorage(migrated(tmp_path)), tmp_path, Facts())


def write(store: Results, run: Run, index: int, name: str, text: str) -> Path:
    path = stage_folder(store.data_dir, run, index) / "artifacts" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def pipeline(store: Results, run_id: str = "run_1", **more: Any) -> Run:
    """script (agents), quote (a `never` tool), review (gate), takes (a `pure` tool), cut."""
    run = make_run(
        run_id,
        [
            ("script", "swarm", PITCH),
            ("quote", "connector", QUOTE),
            ("review", "gate", REVIEW),
            ("takes", "connector", TAKES),
            ("cut", "swarm", {**PITCH, "goal": "Cut it"}),
        ],
        **more,
    )
    write(store, run, 0, "script.md", "---\ntype: script\n---\n\nHello.\n")
    write(store, run, 1, "quote.json", '{"usd": 1}')
    write(store, run, 3, "t.wav", "take")
    return run


def answered(run: Run, note: str = "", send_back_to: str | None = None, index: int = 2) -> Run:
    decision = Decision(
        f"dec_{len(run.decisions)}", index, run.stages[index].name, "approve", None, note,
        send_back_to, "", f"2026-12-21T00:00:0{len(run.decisions)}", by="anuj",
    )  # fmt: skip
    return replace(run, decisions=[*run.decisions, decision])


def key(store: Results, run: Run, index: int) -> str:
    return store.stage_key(run, index)[0]


def test_each_keyed_field_changes_the_key_and_only_its_flip_does(store: Results) -> None:
    run = answered(pipeline(store))
    facts: Facts = store.facts  # type: ignore[assignment]
    takes, cut = key(store, run, 3), key(store, run, 4)
    assert key(store, run, 3) == takes and key(store, run, 4) == cut  # stable

    def flips(change: Any, undo: Any, *indexes: int) -> None:
        before = {i: key(store, run, i) for i in indexes}
        change()
        assert all(key(store, run, i) != before[i] for i in indexes)
        undo()
        assert all(key(store, run, i) == before[i] for i in indexes)

    def edit(name: str, text: str, index: int) -> Any:
        path = stage_folder(store.data_dir, run, index) / "artifacts" / name
        old = path.read_text()
        return lambda: path.write_text(text), lambda: path.write_text(old)

    def setattr_(attr: str, value: Any) -> Any:
        old = getattr(facts, attr)
        return lambda: setattr(facts, attr, value), lambda: setattr(facts, attr, old)

    flips(*edit("script.md", "---\ntype: script\n---\n\nBye.\n", 0), 3, 4)  # an input
    flips(*setattr_("version", "1.0.1"), 3)  # the package version (or its epoch)
    flips(*setattr_("settings", {"engine": "http://other"}), 3)  # a listed Setting
    flips(*setattr_("models", ["sonnet"]), 4)  # the model an agent stage resolves to
    flips(*edit("t.wav", "other take", 3), 4)  # a pure tool's result, read by later agents
    assert key(store, run, 3) == takes and key(store, run, 4) == cut

    def config(index: int, **fields: Any) -> int:
        nonlocal run
        stages = list(run.stages)
        stages[index] = replace(stages[index], config={**stages[index].config, **fields})
        changed = replace(run, stages=stages)
        assert key(store, changed, index) != key(store, run, index)
        return index

    config(3, params={"tool": "takes", "take": 2})
    config(4, agents=3)
    config(4, goal="Cut it shorter")
    skilled = replace(run, skill_packs={"craft": "v2"})
    assert key(store, skilled, 4) != cut and key(store, skilled, 3) == takes
    # the gate's answer is what later stages read of it; a send-back's note keys its target
    assert key(store, answered(run, note="tighter"), 4) != cut
    sent = answered(run, note="warmer", send_back_to="script")
    assert key(store, sent, 0) != key(store, run, 0)
    assert key(store, answered(run, note="", send_back_to="script"), 0) != key(store, sent, 0)


def test_a_never_tools_answer_does_not_move_later_keys_but_its_ask_does(store: Results) -> None:
    run = answered(pipeline(store))
    cut = key(store, run, 4)
    write(store, run, 1, "quote.json", '{"usd": 2, "at": "now"}')  # a live quote, re-made
    assert key(store, run, 4) == cut
    stages = list(run.stages)
    stages[1] = replace(stages[1], config={**QUOTE, "params": {"tool": "quote", "step": "takes"}})
    assert key(store, replace(run, stages=stages), 4) != cut


def test_excluded_fields_never_change_a_key_or_a_gates_hash(store: Results) -> None:
    run = answered(pipeline(store))
    keys = [key(store, run, i) for i in range(5)]
    gate = store.gate_hash(run, 2, {"title": "x"})
    for field in KEY_EXCLUDED:
        stages = [replace(s, config={**s.config, field: 7}) for s in run.stages]
        moved = replace(run, stages=stages)
        assert [key(store, moved, i) for i in range(5)] == keys, field
        assert store.gate_hash(moved, 2, {"title": "x"}) == gate, field
    assert store.gate_hash(run, 2, {"title": "y"}) != gate  # what the gate showed is in it


def test_a_publish_gates_content_covers_the_bytes_of_what_it_posts(store: Results) -> None:
    run = answered(pipeline(store))
    cut = write(store, run, 1, "script.md", "the cut")  # a `never` tool's: keyed by its ask
    gate, plain = store.gate_hash(run, 2, {"title": "x"}), store.gate_hash(run, 2)
    cut.write_text("another cut")
    assert store.gate_hash(run, 2, {"title": "x"}) != gate  # a new cut is asked about again
    assert store.gate_hash(run, 2) == plain  # a gate before no publish reads only identities


def test_no_secret_reaches_the_key_input(store: Results) -> None:
    run = pipeline(store)
    password = "hunter2-very-secret"
    stages = list(run.stages)
    stages[3] = replace(stages[3], config={**TAKES, "params": {"tool": "takes", "pw": password}})
    run = replace(run, stages=stages)
    scrub.add(run.stages[3].id, run.id, "studio", [password])
    try:
        made = store.stage_key(run, 3)[1]
        result = store.record(run, 3)
    finally:
        scrub.drop(run.stages[3].id)
    assert password not in str(made) and password not in str(result.key_input)
    assert "[secret: studio]" in str(made)


def test_a_frontmatter_artifact_of_two_runs_is_one_blob_and_lays_back_into_a_third(
    store: Results,
) -> None:
    blobs = set()
    for run_id, created in (("run_a", "2026-12-20T10:00:00Z"), ("run_b", "2026-12-21T11:00:00Z")):
        run = pipeline(store, run_id)
        folder = stage_folder(store.data_dir, run, 0)
        text = (
            f'---\ntype: "script"\nrun: "{run.id}"\nstage: "{run.stages[0].id}"\n'
            f'created: "{created}"\n---\n\nSee {folder}/artifacts/notes.md and {run.id}.\n'
        )
        write(store, run, 0, "script.md", text)
        result = store.record(run, 0)
        blobs.add(result.files["artifacts/script.md"]["blob"])
    assert len(blobs) == 1
    stored = (store.blobs("world_a") / blobs.pop()).read_text()
    assert "run_a" not in stored and "run_b" not in stored and "2026-12-2" not in stored

    third = pipeline(store, "run_c")
    found = store.lookup("world_a", result.key)
    assert found is not None
    store.materialize(found, third, 0)
    laid = (stage_folder(store.data_dir, third, 0) / "artifacts/script.md").read_text()
    assert 'run: "run_c"' in laid and f'stage: "{third.stages[0].id}"' in laid
    assert f"{stage_folder(store.data_dir, third, 0)}/artifacts/notes.md" in laid
    assert "run_b" not in laid and 'created: "{kriflow' not in laid


def test_a_large_file_is_linked_not_copied_and_a_missing_blob_is_a_miss(
    store: Results, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(results_mod, "REWRITE_BYTES", 8)
    run = pipeline(store)
    render = write(store, run, 3, "t.wav", "a render, byte for byte")
    result = store.record(run, 3)
    blob = store.blobs("world_a") / result.files["artifacts/t.wav"]["blob"]
    assert os.path.samefile(blob, render) and result.files["artifacts/t.wav"]["raw"]
    hashed = store.storage.blob_hash(str(render), render.stat().st_size, render.stat().st_mtime_ns)
    assert hashed == result.files["artifacts/t.wav"]["blob"]  # remembered: hashed once

    other = pipeline(store, "run_2")
    store.materialize(result, other, 3)
    assert os.path.samefile(stage_folder(store.data_dir, other, 3) / "artifacts/t.wav", blob)

    blob.unlink()
    assert store.lookup("world_a", result.key) is None
    assert store.storage.result("world_a", result.key) is None  # the row is dropped


def test_standing_answers_latest_wins_and_hold_no_run_ids(store: Results) -> None:
    run = answered(pipeline(store))
    first = store.record_answer(run, 2, run.decisions[-1])
    picked = f"worlds/world_a/runs/{run.id}/{run.stages[0].id}/artifacts/script.md"
    later = replace(run.decisions[-1], artifact=picked, decided_at="2026-12-22T00:00:00")
    second = store.record_answer(run, 2, later)
    assert first.gate_key == second.gate_key
    assert store.standing_answer("world_a", first.gate_key) == second
    assert run.id not in str(second.answer)
    assert store.answer_for(second, run)["artifact"] == picked
    assert store.standing_answer("world_b", first.gate_key) is None


def test_given_files_key_an_agent_stage(store: Results) -> None:
    run = pipeline(store)
    given = run_folder(store.data_dir, run) / "given"
    given.mkdir(parents=True)
    (given / "item.md").write_text("one item")
    one = key(store, run, 0)
    (given / "item.md").write_text("another item")
    assert key(store, run, 0) != one


def test_an_effect_key_is_the_same_post_in_any_run_and_moves_with_what_goes_out(
    store: Results,
) -> None:
    first, second = pipeline(store, "run_1"), pipeline(store, "run_2")
    fields = {"title": "Hi", "file": f"{run_folder(store.data_dir, first)}/x"}

    def effect(run: Run, sent: dict[str, Any] = fields) -> str:
        return store.effect_key(run, 3, "yt", "publish", sent)

    moved = {**fields, "file": f"{run_folder(store.data_dir, second)}/x"}
    assert effect(first) == effect(second, moved)  # run values are placeholders
    assert effect(first, {**fields, "title": "Bye"}) != effect(first)
    assert store.effect_key(first, 3, "yt", "comment", fields) != effect(first)
    write(store, second, 0, "script.md", "---\ntype: script\n---\n\nOther.\n")
    assert effect(second, moved) != effect(first)  # another input
    again = AppliedChange(
        "chg", "run_1", "rerun", "run_1-s3", 3, "takes", {"note": ""}, {}, "anuj", "2026-12-21", 1
    )  # a Rerun with no note: made again on purpose
    assert effect(replace(first, changes=[again])) != effect(first)
