"""The retro's pure parts: evidence and recurrences folded from events, the answer parsed."""

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kriflow_kernel import Event
from kriflow_learning import (
    RECURRENCE,
    Recurrence,
    check_skill,
    evidence,
    gather,
    parse_retro,
    recurrences,
)
from kriflow_learning.retro import LOG_TAIL, frontmatter, prompt, published

SKILL = "---\nname: hooks\ndescription: Open on the hook.\n---\n\nWrite the hook first.\n"


def ev(type: str, payload: dict[str, Any], run_id: str | None = None) -> Event:
    return Event.new(type, world_id="world_1", payload=payload, run_id=run_id)


def run_event(run_id: str, decisions: list[dict], workflow_id: str = "wf_1", **over: Any) -> Event:
    stages = [
        {"id": f"{run_id}_s0", "name": "research", "type": "swarm"},
        {"id": f"{run_id}_s1", "name": "review", "type": "gate"},
    ]
    payload = {
        "id": run_id,
        "name": "Short",
        "workflow_id": workflow_id,
        "status": "done",
        "send_backs": sum(1 for d in decisions if d.get("send_back_to")),
        "stages": stages,
        "decisions": decisions,
        **over,
    }
    return ev("run.updated", payload, run_id)


def decision(stage: str, **over: Any) -> dict:
    return {"id": "dec", "stage_name": stage, "kind": "approve", "choice": None, "note": "", **over}


def test_evidence_folds_verdicts_decisions_and_operator_tasks_of_the_run() -> None:
    events = [
        run_event("run_1", [decision("review", send_back_to="research", note="Too long.")]),
        ev(
            "verdict.created",
            {
                "run_id": "run_1",
                "stage_id": "run_1_s0",
                "loop": 1,
                "passed": False,
                "reasons": ["thin"],
                "gaps": ["Find more"],
            },  # fmt: skip
            "run_1",
        ),
        ev(
            "verdict.created",
            {
                "run_id": "run_1",
                "stage_id": "run_1_s0",
                "loop": 2,
                "passed": True,
                "reasons": ["ok"],
                "gaps": [],
            },  # fmt: skip
            "run_1",
        ),
        ev(
            "task.updated",
            {
                "id": "t1",
                "run_id": "run_1",
                "stage_id": "run_1_s0",
                "title": "Check the source",
                "added_by": "operator",
            },
            "run_1",
        ),  # fmt: skip
        ev(
            "task.updated",
            {
                "id": "t1",
                "run_id": "run_1",
                "stage_id": "run_1_s0",
                "title": "Check the source",
                "added_by": "operator",
            },
            "run_1",
        ),  # fmt: skip
        ev(
            "task.updated",
            {
                "id": "t2",
                "run_id": "run_1",
                "stage_id": "run_1_s0",
                "title": "Planned",
                "added_by": "planner",
            },
            "run_1",
        ),  # fmt: skip
        run_event("run_2", [decision("review", kind="pick", choice="2")]),
        # The newest run.updated wins: the run ended later.
        run_event(
            "run_1",
            [decision("review", send_back_to="research", note="Too long.")],
            status="failed",
        ),  # fmt: skip
    ]
    e = evidence(events, "run_1")
    assert (e.name, e.status, e.send_backs, e.workflow_id) == ("Short", "failed", 1, "wf_1")
    assert e.verdicts == [
        "research loop 1: failed, because thin (gaps: Find more)",
        "research loop 2: passed, because ok",
    ]
    assert e.decisions == ["at review: sent back to research with the note: Too long."]
    assert [(i.kind, i.stage, i.what) for i in e.interventions] == [
        ("send_back", "review", "research"),
        ("task", "research", "Check the source"),
    ]
    assert evidence(events, "run_2").decisions == ["at review: picked 2"]
    unknown = evidence(events, "run_9")
    assert (unknown.name, unknown.verdicts, unknown.interventions) == ("run_9", [], [])


def test_the_same_intervention_in_three_runs_recurs_and_in_two_does_not() -> None:
    sent = [decision("review", send_back_to="research", note="Shorter.")]
    noted = [decision("review", note="Fewer words!")]
    events = [
        run_event("run_1", sent),
        run_event("run_2", sent),
        run_event("run_3", [decision("review", send_back_to="research", note="Other note")]),
        run_event("run_4", noted),
        run_event("run_5", [decision("review", note="  fewer   words ")]),
        run_event("run_6", noted, workflow_id="wf_other"),
        run_event("run_7", sent, workflow_id="wf_other"),
    ]
    assert recurrences(events, "wf_1") == [
        Recurrence("send_back", "review", "research", ["run_1", "run_2", "run_3"])
    ]
    assert recurrences(events, "wf_other") == []
    events.append(run_event("run_8", noted))
    assert [r.kind for r in recurrences(events, "wf_1")] == ["note", "send_back"]


@given(st.integers(min_value=0, max_value=6))
def test_a_task_title_recurs_at_exactly_the_threshold(n: int) -> None:
    events = []
    for i in range(n):
        run_id = f"run_{i}"
        events.append(run_event(run_id, []))
        events.append(
            ev(
                "task.updated",
                {
                    "id": f"t{i}",
                    "run_id": run_id,
                    "stage_id": f"{run_id}_s0",
                    "title": "Check the source.",
                    "added_by": "operator",
                },
                run_id,
            )  # fmt: skip
        )
    found = recurrences(events, "wf_1")
    assert bool(found) == (n >= RECURRENCE)
    if found:
        assert found[0].what == "check the source" and len(found[0].runs) == n


def test_the_prompt_carries_evidence_skills_priors_and_the_yaml_only_when_something_recurs() -> (
    None
):
    e = evidence([run_event("run_1", [decision("review", note="Tighter.")])], "run_1")
    text = prompt(
        e, [], [("hooks", SKILL)], ["2026-10-20 run run_0: nothing (rejected)"], "name: x"
    )
    assert "at review: approved with the note: Tighter." in text
    assert "## hooks" in text and "Write the hook first." in text
    assert "run run_0: nothing (rejected)" in text and "name: x" not in text
    rec = [Recurrence("send_back", "review", "research", ["run_1", "run_2", "run_3"])]
    text = prompt(e, rec, [], [], "name: x")
    assert "(none yet)" in text and "name: x" in text and "send_back at review: research" in text


def test_parse_accepts_nothing_and_one_skill_change_with_evidence() -> None:
    assert parse_retro(None) == parse_retro({}) == parse_retro({"skill": None, "workflow": None})
    assert parse_retro({}).skill is None and parse_retro({}).workflow is None
    out = parse_retro(
        {
            "skill": {
                "action": "new",
                "name": "hooks",
                "content": SKILL,
                "summary": " Hook first ",
                "evidence": ["review: sent back", " "],
            },  # fmt: skip
            "workflow": {"summary": "Add a check", "yaml": "name: y\n", "evidence": ["x"]},
        }
    )
    assert out.skill is not None and out.workflow is not None
    assert (out.skill.action, out.skill.name, out.skill.summary) == ("new", "hooks", "Hook first")
    assert out.skill.evidence == ["review: sent back"] and out.workflow.yaml == "name: y\n"
    retired = parse_retro({"skill": {"action": "retired", "name": "hooks", "evidence": ["e"]}})
    assert retired.skill is not None and retired.skill.content == ""


@pytest.mark.parametrize(
    "bad",
    [
        "no",
        {"skill": "x"},
        {"skill": {"action": "edit", "name": "hooks", "content": SKILL, "evidence": ["e"]}},
        {"skill": {"action": "new", "name": "hooks", "content": SKILL, "evidence": []}},
        {"skill": {"action": "new", "name": "Hooks", "content": SKILL, "evidence": ["e"]}},
        {"skill": {"action": "new", "name": "hooks", "content": "just text", "evidence": ["e"]}},
        {"skill": {"action": "new", "name": "other", "content": SKILL, "evidence": ["e"]}},
        {"skill": {"action": "retired", "name": "", "evidence": ["e"]}},
        {"workflow": {"summary": "s", "yaml": "  ", "evidence": ["e"]}},
        {"workflow": {"summary": "s", "yaml": "name: y", "evidence": []}},
        {"workflow": []},
    ],
)
def test_a_malformed_answer_is_refused(bad: Any) -> None:
    with pytest.raises(ValueError):
        parse_retro(bad)


def test_check_skill_wants_the_spec_frontmatter() -> None:
    check_skill("hooks", SKILL)
    assert frontmatter("---\nname: 'a'\ndescription: \"b: c\"\n---\nbody") == {
        "name": "a",
        "description": "b: c",
    }
    assert frontmatter("no fences") == {}
    for name, content in [
        ("a" * 65, SKILL),
        ("hooks", "---\nname: hooks\n---\n"),
        ("hooks", "---\nname: hook\ndescription: d\n---\n"),
    ]:
        with pytest.raises(ValueError):
            check_skill(name, content)


def test_a_failed_run_shows_the_retro_its_failure_and_the_failed_stages_log_tail() -> None:
    stages = [
        {"id": "s0", "name": "research", "type": "swarm", "status": "failed", "error": "Boom"},
        {"id": "s1", "name": "retro", "type": "retro", "status": "running", "error": None},
    ]
    log = [
        ev(
            "agent.logged",
            {
                "stage_id": "s0",
                "agent": "worker-1",
                "kind": "tool",
                "tool": "web_search",
                "detail": "",
            },
            "run_1",
        ),  # fmt: skip
        *[
            ev(
                "agent.logged",
                {
                    "stage_id": "s0",
                    "agent": "worker-1",
                    "kind": "error",
                    "tool": None,
                    "detail": f"died {n}",
                },
                "run_1",
            )  # fmt: skip
            for n in range(LOG_TAIL)
        ],
        ev(
            "agent.logged",
            {
                "stage_id": "s1",
                "agent": "retro",
                "kind": "session",
                "tool": None,
                "detail": "Started.",
            },
            "run_1",
        ),  # fmt: skip
    ]
    events = [run_event("run_1", [], status="running", stages=stages), *log]
    e = evidence(events, "run_1")
    assert e.status == "failed"
    assert e.failure[0] == "research failed: Boom"
    assert e.failure[1:] == [f"worker-1 error: died {n}" for n in range(LOG_TAIL)]
    text = prompt(e, [], [], [], None)
    assert "which ended failed" in text and "# The failure" in text and "died 0" in text
    quiet = evidence([run_event("run_2", [])], "run_2")
    assert "# The failure" not in prompt(quiet, [], [], [], None)


def test_a_multi_pick_shows_the_retro_its_picks_rejects_with_reasons_and_parked_cards() -> None:
    titles = {"a": "Card A", "b": "Card B", "c": "Card C", "d": "Card D"}
    picked = decision(
        "review", kind="pick", choice="Card A", artifacts=["a", "b"], parked=["c"],
        rejected=[{"artifact": "d", "reason": "done before"}], titles=titles,
    )  # fmt: skip
    assert evidence([run_event("run_3", [picked])], "run_3").decisions == [
        "at review: picked Card A, Card B; rejected Card D because done before; parked Card C"
    ]


def test_the_prompt_carries_how_earlier_runs_of_the_workflow_did_once_published() -> None:
    """The retro runs before its own run's outcomes exist, so it reads its workflow's earlier
    ones from `outcome.recorded`: each run's latest value of each Primary Metric."""
    old = run_event("run_0", [], created_at="2026-11-01T00:00:00+00:00", name="First")
    now = run_event("run_1", [], created_at="2026-11-02T00:00:00+00:00")
    other = run_event("run_9", [], workflow_id="wf_2", created_at="2026-11-01T00:00:00+00:00")
    seen = {"path": "runs/run_0/s/artifacts/publish.md", "primary": "views"}
    events = [
        old, now, other,
        ev("outcome.recorded", {**seen, "metrics": {"views": 10}}, "run_0"),
        ev("outcome.recorded", {**seen, "metrics": {"views": 1200}}, "run_0"),
        ev("outcome.recorded", {**seen, "metrics": {"views": 5}}, "run_9"),
    ]  # fmt: skip
    lines = published(events, "wf_1")
    assert lines == ["First (run_0): views 1200"]
    text = prompt(evidence(events, "run_1"), [], [], [], None, lines)
    assert "# How earlier runs of this workflow did once published" in text
    assert "First (run_0): views 1200" in text
    assert "(none published yet)" in prompt(evidence(events, "run_1"), [], [], [], None)


def test_the_retro_sees_the_messages_people_sent_a_running_stage() -> None:
    """Issue 534: a Message is a Run Change; the retro reads it as an intervention, and the
    same message in three runs recurs."""
    message = {
        "kind": "message",
        "stage_name": "research",
        "payload": {"text": "Skip anything older than 30 days.", "to": None, "interrupt": False},
    }
    rerun = {"kind": "rerun", "stage_name": "research", "payload": {"note": "Again."}}
    events = [run_event(f"run_{i}", [], changes=[message, rerun]) for i in (1, 2, 3)]

    e = evidence(events, "run_1")
    assert [(i.kind, i.stage, i.what) for i in e.interventions] == [
        ("message", "research", "Skip anything older than 30 days.")
    ]
    text = prompt(e, [], [], [], None)
    assert (
        "# Messages people sent the agents while a stage ran\n"
        "- research: Skip anything older than 30 days."
    ) in text
    (r,) = recurrences(events, "wf_1")
    assert (r.kind, r.stage, r.runs) == ("message", "research", ["run_1", "run_2", "run_3"])


def test_the_retro_sees_the_follow_ups_people_asked_of_a_finished_stage() -> None:
    """Issue 535: a Follow-up is a Run Change the retro reads as an intervention."""
    note = {"note": "Cut the third point."}
    follow = {"kind": "follow_up", "stage_name": "draft", "payload": note}
    e = evidence([run_event("run_1", [], changes=[follow])], "run_1")
    assert [(i.kind, i.stage, i.what) for i in e.interventions] == [
        ("follow_up", "draft", "Cut the third point.")
    ]
    assert "- draft: Cut the third point." in prompt(e, [], [], [], None)


def test_what_a_retro_gathers_folds_the_same_as_the_whole_stream() -> None:
    """A retro reads the world's stream once and keeps only what its folds read: the newest
    snapshot of each run, the tasks people added, its own run's log, verdicts and outcomes."""
    failed = [{"id": "s0", "name": "research", "type": "swarm", "status": "failed", "error": "x"}]
    seen = {"path": "runs/run_0/s/artifacts/publish.md", "primary": "views"}
    added = {"run_id": "run_1", "stage_id": "s0", "title": "Shorter", "added_by": "operator"}
    line = {"agent": "w", "kind": "error"}
    events = [
        run_event("run_0", [], created_at="2026-11-01T00:00:00+00:00", log="x" * 1000),
        run_event("run_1", [], status="running", created_at="2026-11-02"),
        run_event("run_0", [decision("review", send_back_to="research")], created_at="2026-11-01"),
        ev("task.updated", {"id": "t1", **added}),
        ev("task.updated", {"id": "t2", **added, "added_by": "planner"}),
        ev("agent.logged", {**line, "stage_id": "s0", "detail": "a"}, "run_1"),
        ev("agent.logged", {**line, "stage_id": "s9", "detail": "b"}, "run_0"),
        ev("verdict.created", {"run_id": "run_1", "stage_id": "s0", "loop": 1, "passed": False}),
        ev("outcome.recorded", {**seen, "metrics": {"views": 7}}, "run_0"),
        run_event("run_1", [], status="running", stages=failed, created_at="2026-11-02"),
    ]  # fmt: skip
    kept = gather(events, "run_1")
    assert len(kept) == 6  # one snapshot per run, one person's task, run_1's log line
    assert evidence(kept, "run_1") == evidence(events, "run_1")
    assert recurrences(kept, "wf_1") == recurrences(events, "wf_1")
    assert published(kept, "wf_1") == published(events, "wf_1") == ["Short (run_0): views 7"]
