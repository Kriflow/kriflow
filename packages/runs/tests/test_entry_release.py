"""A run that ends failed or aborted releases its List Entries, and a failed Item recovers
without a person (issue 652, with issue 649's in-family rerun). The list stays true by
construction: a working status shows only while a live run holds the Entry, what a run wrote is
kept labelled, a failure returns the Entry to its queue and parks it after the List's limit, a
person's abort returns it to review, and an outward effect is recorded, never reversed.

A non-video example: support tickets, each worked by a child run of three stages (look, draft,
check). Real DBOS on SQLite; fake pin and connector behind it."""

import shutil
import time
from contextlib import closing
from pathlib import Path

import pytest

from kriflow_kernel import MIGRATIONS as KERNEL_MIGRATIONS
from kriflow_kernel.sqlite import connect, migrate
from kriflow_runs import (
    MIGRATIONS,
    Illegal,
    Pinned,
    Run,
    Runner,
    SqliteStorage,
    StageDef,
    WorldLists,
)  # fmt: skip
from kriflow_runs import runner as runs_runner
from kriflow_runs.control import defs
from kriflow_runs.lists import release
from runs_fakes import FakeNotifier, wait_for

WORLD = "world_a"
STATUSES = ["open", "working", "review", "closed", "rejected", "parked"]
LOOK, DRAFT, CHECK = (StageDef(n, "connector", {"calls": n}) for n in ("look", "draft", "check"))
ASK = StageDef("ok", "gate", {"ask": "Good reply?", "kind": "approve"})


class Desk:
    """The connector: records (ticket, stage) per call and fails a stage of a ticket while
    `failing[(ticket, stage)]` is above zero. `before` runs first, as an agent would."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.failing: dict[tuple[str, str], int] = {}
        self.before: dict[str, object] = {}

    def __call__(self, run: Run, _stage_id: str, stage: StageDef) -> None:
        ticket = run.name.rsplit(" ", 1)[-1]
        self.calls.append((ticket, stage.name))
        if (act := self.before.get(stage.name)) is not None:
            act(run)  # type: ignore[operator]
        if self.failing.get((ticket, stage.name), 0) > 0:
            self.failing[ticket, stage.name] -= 1
            raise RuntimeError(f"{stage.name} broke on {ticket}")

    def count(self, ticket: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for t, s in self.calls:
            if t == ticket:
                out[s] = out.get(s, 0) + 1
        return out


def fan(take: int = 1, approve: bool = False, **query: object) -> StageDef:
    from_list = {"list": "tickets", "status": ["open"], "order": "rank", "take": take}
    config = {"from_list": {**from_list, "on_start": "working", **query}, "runs": "wf_reply"}
    config |= {"max_parallel": 4, "as_": "item.md"} | ({"approve": True} if approve else {})
    return StageDef("each ticket", "workflow", config)


@pytest.fixture
def desk(runner: Runner) -> Desk:
    fake = Desk()
    runner.connector = fake
    return fake


@pytest.fixture
def lists(runner: Runner, storage: SqliteStorage) -> WorldLists:
    lists = WorldLists(storage.path)
    runner.lists = lists
    lists.declare(
        WORLD, "tickets", STATUSES, done=["closed"], rejected=["rejected"], review=["review"],
        working=["working"],
    )  # fmt: skip
    for key, rank in (("t-a", 3), ("t-b", 1), ("t-c", 2)):
        lists.add(WORLD, "tickets", key, f"Ticket {key}", fields={"rank": rank})
    return lists


def library(runner: Runner, *stages: StageDef) -> None:
    runner.pin = lambda wf, _v=None: Pinned(WORLD, wf, 1, "reply", list(stages))


def fetch(runner: Runner, run_id: str) -> Run:
    run = runner.get(run_id)
    assert run is not None
    return run


def at(runner: Runner, run_id: str, status: str) -> Run:
    wait_for(lambda: fetch(runner, run_id).status == status, 20)
    return fetch(runner, run_id)


def kids(runner: Runner, run_id: str) -> list[Run]:
    found = [fetch(runner, c) for c in runner.storage.child_run_ids(run_id)]
    return sorted(found, key=lambda r: r.created_at)


def notes(lists: WorldLists, key: str) -> list[str]:
    return [e.payload.get("note", "") for e in lists.history(WORLD, "tickets", key)]


def test_the_working_status_shows_only_while_a_live_run_holds_the_entry(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rule 1: on_start is shown by the hold, never stored. Once the run ends, for any
    reason, the Entry shows its real status again."""
    library(runner, LOOK, ASK)
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    wait_for(lambda: [c.status for c in kids(runner, parent.id)] == ["waiting_gate"])
    (child,) = kids(runner, parent.id)
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.real_status, entry.claimed_by) == ("working", "open", child.id)
    assert [e.key for e in lists.read(WORLD, "tickets", status=["working"])] == ["t-b"]
    with pytest.raises(ValueError, match="only while a run works on it"):
        lists.set_status(WORLD, "tickets", ["t-a"], "working")
    with pytest.raises(ValueError, match="only while a run works on it"):
        lists.add(WORLD, "tickets", "t-d", "Ticket t-d", status="working")

    runner.decide(child.id)  # an agent's answer: no Entry move, no on_finish
    at(runner, parent.id, "done")
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.real_status, entry.claimed_by) == ("open", "open", None)
    assert lists.read(WORLD, "tickets", status=["working"]) == []


def test_a_transient_failure_recovers_in_its_family_from_where_it_failed_without_a_person(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rules 3 and 5: the failed run returns the Entry with a failure count and its reason; the
    stage reruns the Item once by itself from its failed stage, keeping the paid ones."""
    library(runner, LOOK, DRAFT, CHECK)
    desk.failing["t-b", "check"] = 1
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan(on_finish="closed")])
    done = at(runner, parent.id, "done")
    (item,) = done.stages[0].items
    first, second = kids(runner, parent.id)
    assert (item.status, item.retries, item.child and item.child.id) == ("done", 1, second.id)
    assert second.parent_run_id == parent.id and second.forked_from is not None
    assert second.forked_from.id == first.id
    assert desk.count("t-b") == {"look": 1, "draft": 1, "check": 2}
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.claimed_by, entry.fields["failures"]) == ("closed", None, 1)
    assert f"run {first.id} failed: RuntimeError: check broke on t-b" in entry.fields["failure"]
    assert any(n.startswith(f"run {first.id} failed") for n in notes(lists, "t-b"))


def test_an_item_that_fails_again_parks_its_entry_and_its_stage_goes_on(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rules 3 and 5: the second failure reaches the List's limit (2 by default), so the Entry
    goes to parked with the reason and is retried no more. Its Entry is back with its List, so
    the parent does not wait at a gate for a person."""
    library(runner, LOOK, DRAFT, CHECK)
    desk.failing["t-b", "check"] = 9
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    done = at(runner, parent.id, "done")
    assert [(i.status, i.retries) for i in done.stages[0].items] == [("failed", 1)]
    assert desk.count("t-b") == {"look": 1, "draft": 1, "check": 2}
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.claimed_by, entry.fields["failures"]) == ("parked", None, 2)
    assert "check broke on t-b" in entry.fields["failure"]
    moves = [(e.payload.get("from"), e.payload.get("to"))
             for e in lists.history(WORLD, "tickets", "t-b") if "to" in e.payload]  # fmt: skip
    assert moves[-1] == ("working", "parked")
    again = runner.start(WORLD, "wf_p", 1, "Inbox", [fan(status=["open", "parked"], take=3)])
    at(runner, again.id, "done")
    assert lists.get(WORLD, "tickets", "t-b").runs == [parent.id, *(c.id for c in
                                                       kids(runner, parent.id))]  # fmt: skip


def test_failures_count_across_runs_up_to_the_lists_limit(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rule 3: below the limit the Entry goes back to its queue and the next run claims it.
    A list declared without a parked status gains one when a fan-out claims from it, so the
    Entry parks at the limit there too."""
    lists.declare(WORLD, "tickets", STATUSES[:-1], working=["working"], max_failures=3)
    library(runner, LOOK, CHECK)
    desk.failing["t-b", "check"] = 9
    first = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    at(runner, first.id, "done")
    declared = lists.get_list(WORLD, "tickets")
    assert (declared.statuses[-1], declared.parked) == ("parked", "parked")
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.fields["failures"]) == ("open", 2)

    second = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    at(runner, second.id, "done")
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.fields["failures"]) == ("parked", 3)
    assert desk.count("t-b")["check"] == 3  # its second run tried it once: the limit
    third = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    at(runner, third.id, "done")
    assert lists.get(WORLD, "tickets", "t-c").claimed_by is None
    assert "t-c" in [c.name.rsplit(" ", 1)[-1] for c in kids(runner, third.id)]

    lists.set_status(WORLD, "tickets", ["t-b"], "open", note="fixed the template")
    assert "failures" not in lists.get(WORLD, "tickets", "t-b").fields  # a person's move


def test_only_a_run_end_or_a_person_writes_the_failure_fields(lists: WorldLists) -> None:
    """Rule 3: `failures`, `failure` and `unfinished` bound and label a run's work, so an agent
    of a run cannot write them (it could reset the bound); a person can."""
    for field in ("failures", "failure", "unfinished"):
        with pytest.raises(ValueError, match=f"{field}"):
            lists.set_fields(WORLD, "tickets", "t-b", {field: None}, by="agent", run_id="run_x")
    lists.set_fields(WORLD, "tickets", "t-b", {"failures": 1, "draft": "d"}, by="operator")
    assert lists.get(WORLD, "tickets", "t-b").fields["failures"] == 1


def test_a_persons_abort_returns_the_entry_to_review_with_a_note(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rule 3: an abort is a person's call, so the Entry waits for a person, not the queue."""
    library(runner, LOOK, ASK)
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    wait_for(lambda: [c.status for c in kids(runner, parent.id)] == ["waiting_gate"])
    (child,) = kids(runner, parent.id)
    runner.abort(child.id, person=True)
    at(runner, parent.id, "done")  # its Entry is with its List, no gate waits for it
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.claimed_by) == ("review", None)
    assert "failures" not in entry.fields
    assert f"run {child.id} was aborted" in notes(lists, "t-b")[-1]


def test_what_a_failed_run_wrote_is_kept_and_labelled_with_the_run(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rule 2: fields an agent wrote stay, labelled with the run and how it ended, so they are
    never taken for finished work. A run that later finishes drops the label."""
    library(runner, DRAFT, CHECK)
    desk.failing["t-b", "check"] = 1

    def write(run: Run) -> None:
        lists.set_fields(WORLD, "tickets", "t-b", {"draft": run.id}, by="writer", run_id=run.id)

    desk.before["draft"] = write
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan(), ASK])
    wait_for(lambda: len(kids(runner, parent.id)) == 2)
    first = kids(runner, parent.id)[0]
    labelled = [e.payload["fields"].get("unfinished") for e in
                lists.history(WORLD, "tickets", "t-b") if "fields" in e.payload]  # fmt: skip
    assert {"run": first.id, "ended": "failed", "fields": ["draft"]} in labelled
    at(runner, parent.id, "waiting_gate")
    fields = lists.get(WORLD, "tickets", "t-b").fields
    assert fields["draft"] == first.id and "unfinished" not in fields  # its retry wrote none


def test_a_published_entry_stays_published_when_its_run_fails_after(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Rule 4: an outward effect is recorded, never reversed: no park, no move back."""
    lists.declare(
        WORLD, "tickets", STATUSES, done=["closed"], review=["review"], working=["working"],
        published="closed",
    )  # fmt: skip
    library(runner, DRAFT, CHECK)
    desk.failing["t-b", "check"] = 9
    desk.before["draft"] = lambda run: lists.published(WORLD, run.id, {"forum": "https://f/1"})
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
    at(runner, parent.id, "done")
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.fields["posted"]["links"], entry.fields["failures"]) == (
        "closed", {"forum": "https://f/1"}, 2,
    )  # fmt: skip
    assert "published before it failed" in notes(lists, "t-b")[-1]


def test_a_failed_item_is_retried_from_a_named_stage_in_its_family(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Issue 649: a retry may name the child's stage to run again from; the earlier ones are
    kept, the fork is the Item's child in the family. A plain Fork of a child is refused."""
    library(runner, LOOK, DRAFT, CHECK, ASK)
    lists.declare(WORLD, "tickets", STATUSES, working=["working"], max_failures=9)
    desk.failing["t-b", "check"] = 2
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan(take=2)])
    wait_for(lambda: [(i.status, i.retries) for i in fetch(runner, parent.id).stages[0].items]
             == [("failed", 1), ("running", 0)])  # fmt: skip
    link = fetch(runner, parent.id).stages[0].items[0].child
    assert link is not None
    failed = fetch(runner, link.id)
    assert failed.status == "failed"
    with pytest.raises(Illegal, match="Inbox"):
        runner.fork(failed.id, 1)
    with pytest.raises(Illegal, match="check has not finished"):
        runner.retry_item(parent.id, "t-b", stage="ok")
    with pytest.raises(Illegal, match="no stage"):
        runner.retry_item(parent.id, "t-b", stage="nope")

    child = runner.retry_item(parent.id, "t-b", stage="draft")
    assert child.parent_run_id == parent.id and child.forked_from is not None
    assert child.forked_from.id == failed.id
    item = next(i for i in fetch(runner, parent.id).stages[0].items if i.key == "t-b")
    assert item.child is not None and item.child.id == child.id
    assert lists.get(WORLD, "tickets", "t-b").claimed_by == child.id  # handed to the fork
    wait_for(lambda: fetch(runner, child.id).status == "waiting_gate")
    assert desk.count("t-b") == {"look": 1, "draft": 2, "check": 3}
    top = [r.id for r in runner.storage.list_runs(WORLD) if r.parent_run_id is None]
    assert top == [parent.id]


def test_migration_derives_working_statuses_and_frees_entries_stuck_in_them(
    tmp_path: Path,
) -> None:
    """Rule 1's migration: a status some from_list stage named as on_start is a working
    status; an Entry stored in one goes back to the status it had before, or shows it while a
    live run holds it. Lists a fan-out works gain a parked status."""
    old = tmp_path / "old"
    old.mkdir()
    for f in MIGRATIONS.glob("*.sql"):
        # the runs' own columns from later (0077, 0078, 0080) too, so today's Storage writes runs
        if int(f.name[:4]) < 73 or int(f.name[:4]) in (77, 78, 80):
            shutil.copy(f, old / f.name)
    db = tmp_path / "swarmify.db"
    with closing(connect(db)) as conn:
        migrate(conn, KERNEL_MIGRATIONS, old)
    storage = SqliteStorage(db)
    now = "2026-11-28T00:00:00+00:00"
    config = '{"from_list": {"list": "topics", "on_start": "making"}, "runs": "wf_make"}'
    stage = StageDef("make", "workflow", {})
    live = storage.add_run(Run("run_live", WORLD, "wf", 1, "Live", "running", now, now, []),
                           [stage])  # fmt: skip
    gone = storage.add_run(Run("run_gone", WORLD, "wf", 1, "Gone", "failed", now, now, []),
                           [stage])  # fmt: skip
    with closing(connect(db)) as conn:
        conn.execute("UPDATE run_stages SET config = ?", (config,))
        conn.execute(
            "INSERT INTO world_lists (world_id, name, statuses, done, created_at, updated_at)"
            ' VALUES (?, \'topics\', \'["new", "approved", "making", "made"]\','
            " '[\"made\"]', ?, ?)",
            (WORLD, now, now),
        )
        for key, status, holder in (
            ("stuck", "making", None), ("held", "making", live.id), ("ready", "approved", None),
            ("lost", "making", None),
        ):  # fmt: skip
            conn.execute(
                "INSERT INTO list_entries (world_id, list, key, title, status, claimed_by,"
                " created_at, updated_at) VALUES (?, 'topics', ?, ?, ?, ?, ?, ?)",
                (WORLD, key, key, status, holder, now, now),
            )
        for key, run in (("stuck", gone.id), ("held", live.id)):
            conn.execute(
                "INSERT INTO events (id, world_id, run_id, ts, type, payload) VALUES"
                " (?, ?, ?, ?, 'entry.changed', ?)",
                (f"evt_{key}", WORLD, run, now,
                 f'{{"list": "topics", "key": "{key}", "from": "approved", "to": "making",'
                 ' "by": "run", "note": ""}'),
            )  # fmt: skip
        conn.commit()
        migrate(conn, KERNEL_MIGRATIONS, MIGRATIONS)
    lists = WorldLists(db)
    declared = lists.get_list(WORLD, "topics")
    assert (declared.working, declared.parked, declared.max_failures) == (["making"], "parked", 2)
    assert declared.statuses == ["new", "approved", "making", "made", "parked"]
    shown = {e.key: (e.status, e.real_status, e.claimed_by) for e in lists.read(WORLD, "topics")}
    assert shown == {
        "stuck": ("approved", "approved", None),
        "held": ("making", "approved", live.id),
        "ready": ("approved", "approved", None),
        "lost": ("new", "new", None),  # no move into making on record: the list's first
    }
    last = lists.history(WORLD, "topics", "stuck")[-1].payload
    assert (last["from"], last["to"], last["by"]) == ("making", "approved", "kriflow")
    assert "issue 652" in last["note"]


def test_a_private_upload_publishes_the_entry_with_its_link_and_says_it_is_not_public(
    lists: WorldLists,
) -> None:
    """Issue 656: three SystemDesign topics were uploaded to YouTube as private videos and stayed
    in their working status. A post that went through publishes its Entry, a private one too,
    and records where it went and whether everyone can see it. Fields at their cap still move."""
    lists.declare(WORLD, "tickets", STATUSES, done=["closed"], published="closed")
    lists.set_fields(WORLD, "tickets", "t-a", {"links": ["https://source.example/1"]})
    lists.set_fields(WORLD, "tickets", "t-c", {"pad": "y" * 3960})
    lists.claim(WORLD, "tickets", "run_1", order="rank", take=2)  # t-b, t-c
    lists.claim(WORLD, "tickets", "run_2", order="rank")  # t-a
    lists.published(WORLD, "run_2", {"youtube": "https://youtu.be/a"}, public=False)
    moved = lists.published(WORLD, "run_1", {"youtube": "https://youtu.be/b"}, public=True)
    assert [(e.key, e.status) for e in moved] == [("t-b", "closed"), ("t-c", "closed")]
    a = lists.get(WORLD, "tickets", "t-a")
    assert (a.status, a.fields["posted"]) == (
        "closed", {"links": {"youtube": "https://youtu.be/a"}, "public": {"youtube": False}},
    )  # fmt: skip
    assert a.fields["links"] == ["https://source.example/1"]  # the topic's sources stay
    assert "posted" not in lists.get(WORLD, "tickets", "t-c").fields


def test_a_published_entry_is_not_moved_on_by_its_queries_on_finish(
    runner: Runner, desk: Desk, lists: WorldLists
) -> None:
    """Issue 656: a run whose publish went through leaves its Entry published, whatever the
    fan-out's on_finish says, at the child's end as at the parent's settling of the Item."""
    lists.declare(
        WORLD, "tickets", STATUSES, done=["closed"], review=["review"], working=["working"],
        published="closed",
    )  # fmt: skip
    library(runner, DRAFT, CHECK)
    desk.before["draft"] = lambda run: lists.published(WORLD, run.id, {"forum": "https://f/1"})
    parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan(on_finish="review")])
    at(runner, parent.id, "done")
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.claimed_by) == ("closed", None)


def test_a_later_run_moves_a_released_published_entry_on(lists: WorldLists) -> None:
    """Issue 656 follow-up: Bowl Cut Science's Channel learn judged four published Pilots days
    after their runs ended, and each move to a verdict status was dropped without a word. The
    guard keeps the runs that worked an Entry from undoing its post; a run that never held it
    moves it on."""
    lists.declare(
        WORLD, "tickets", [*STATUSES, "passed"], done=["closed", "passed"], published="closed"
    )
    lists.claim(WORLD, "tickets", "run_1", order="rank")  # t-b
    lists.published(WORLD, "run_1", {"forum": "https://f/1"})
    held = lists.set_status(WORLD, "tickets", ["t-b"], "rejected", by="run", run_id="run_1")
    assert [e.status for e in held] == ["closed"]  # its own run never undoes the post
    with lists._conn() as conn:  # run_1 ends
        release(conn, "run_1")
    moved = lists.set_status(WORLD, "tickets", ["t-b"], "passed", by="run", run_id="run_learn")
    assert [(e.key, e.status) for e in moved] == [("t-b", "passed")]
    assert lists.get(WORLD, "tickets", "t-b").status == "passed"


def test_an_items_gate_opened_under_older_rules_is_settled_again_at_launch(
    runner: Runner, desk: Desk, lists: WorldLists, notifier: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Issue 656: run_01M89CNH... waited at "make the video" for an Item whose Entry went back
    to its List, a gate opened before that rule. After a deploy the stage goes on as continue
    would, and nothing runs again."""
    library(runner, LOOK, DRAFT, CHECK)
    desk.failing["t-b", "check"] = 9
    with monkeypatch.context() as m:
        m.setattr(runs_runner, "returned", lambda _item, _view: False)  # the rules before 652
        parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
        at(runner, parent.id, "waiting_gate")
        runner.shutdown()
    calls = len(desk.calls)
    assert lists.get(WORLD, "tickets", "t-b").status == "parked"

    runner.launch()
    done = at(runner, parent.id, "done")
    assert [i.status for i in done.stages[0].items] == ["failed"]
    assert desk.calls[calls:] == []
    closed = [e.payload["resolution"] for e in notifier.events if e.type == "gate.closed"]
    assert closed == [{"outcome": "settled", "by": "Kriflow"}]


def test_an_items_gate_with_an_item_that_needs_a_person_stays_open_at_launch(
    runner: Runner, desk: Desk, lists: WorldLists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 656: Bowl Cut Science's run_01M7M18F... waits at "make shorts" for a decision a
    person must make. Launch settles the gate again and leaves it open."""
    library(runner, LOOK, DRAFT, CHECK)
    desk.failing["t-b", "check"] = 9
    with monkeypatch.context() as m:
        m.setattr(runs_runner, "returned", lambda _item, _view: False)
        parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan(take=2, approve=True)])
        at(runner, parent.id, "waiting_gate")
        runner.shutdown()
    calls = len(desk.calls)

    runner.launch()
    time.sleep(1)  # ponytail: nothing to observe when the gate stays; time for the workflow
    run = fetch(runner, parent.id)
    assert (run.status, run.stages[0].status) == ("waiting_gate", "waiting")
    assert [(i.key, i.status, i.approved) for i in run.stages[0].items] == [
        ("t-b", "failed", False), ("t-c", "done", False),
    ]  # fmt: skip
    assert desk.calls[calls:] == []


def test_an_orphan_fork_of_a_failed_item_joins_its_family_and_publishes_its_entry(
    runner: Runner, desk: Desk, lists: WorldLists, storage: SqliteStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Issue 656: run_01M8QXEZ... is a plain Fork, made before issue 523, of the failed child
    of the notification-system Item. Migration 0075 makes it the Item's child holding the
    Entry; launch has the parent wait for it; its publish reaches the Entry."""
    lists.declare(
        WORLD, "tickets", STATUSES, done=["closed"], review=["review"], working=["working"],
        published="closed", max_failures=9,
    )  # fmt: skip
    library(runner, LOOK, CHECK, ASK, DRAFT)
    desk.failing["t-b", "check"] = 1
    desk.before["draft"] = lambda run: lists.published(WORLD, run.id, {"forum": "https://f/1"})
    with monkeypatch.context() as m:
        m.setattr(runs_runner, "returned", lambda _item, _view: False)
        m.setattr(runs_runner, "_retries", lambda *_args: False)  # the rules before 649
        parent = runner.start(WORLD, "wf_p", 1, "Inbox", [fan()])
        at(runner, parent.id, "waiting_gate")
        (failed,) = kids(runner, parent.id)
        orphan = runner._new_fork(failed)  # pyright: ignore[reportPrivateUsage]
        orphan = storage.fork(orphan, failed, 1, defs(failed))  # no parent, as before 523
        runner._enqueue(orphan)  # pyright: ignore[reportPrivateUsage]
        at(runner, orphan.id, "waiting_gate")
        runner.shutdown()
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.claimed_by) == ("open", None)  # a pickup could make it again

    with closing(connect(storage.path)) as conn:
        conn.executescript((MIGRATIONS / "0075_adopt_orphan_forks.sql").read_text())
    runner.launch()
    adopted = fetch(runner, orphan.id)
    assert adopted.parent_run_id == parent.id
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.real_status, entry.claimed_by) == ("working", "open", orphan.id)
    assert "joins its family" in notes(lists, "t-b")[-1]
    wait_for(lambda: fetch(runner, parent.id).status == "running")
    (item,) = fetch(runner, parent.id).stages[0].items
    assert (item.status, item.child and item.child.id) == ("running", orphan.id)

    runner.decide(orphan.id)
    at(runner, parent.id, "done")
    entry = lists.get(WORLD, "tickets", "t-b")
    assert (entry.status, entry.claimed_by) == ("closed", None)
    assert entry.fields["posted"]["links"] == {"forum": "https://f/1"}
    (item,) = fetch(runner, parent.id).stages[0].items
    assert (item.status, item.child and item.child.id) == ("done", orphan.id)
    assert desk.count("t-b") == {"look": 1, "check": 2, "draft": 1}


def test_migration_publishes_entries_whose_last_run_posted(tmp_path: Path) -> None:
    """Issue 656's corrective migration: an Entry whose last holding run ended with a publish
    call that went through moves to its list's published status, with the links and whether
    the post is public, and an event that says why. Others stay; a second pass changes none."""
    old = tmp_path / "old"
    old.mkdir()
    for f in MIGRATIONS.glob("*.sql"):
        if int(f.name[:4]) < 74:
            shutil.copy(f, old / f.name)
    db = tmp_path / "swarmify.db"
    now = "2026-11-29T00:00:00+00:00"
    with closing(connect(db)) as conn:
        migrate(conn, KERNEL_MIGRATIONS, old)
        conn.execute(  # as the connectors context keeps it
            "CREATE TABLE connector_calls (idempotency_key TEXT PRIMARY KEY, world_id TEXT,"
            " run_id TEXT, connector TEXT, tool TEXT, status TEXT, response TEXT)"
        )
        for name, published in (("topics", "published"), ("notes", None)):
            conn.execute(
                "INSERT INTO world_lists (world_id, name, statuses, done, published, working,"
                ' created_at, updated_at) VALUES (?, ?, \'["approved", "making",'
                ' "published"]\', \'["published"]\', ?, \'["making"]\', ?, ?)',
                (WORLD, name, published, now, now),
            )
        for run_id, status in (("run_up", "done"), ("run_shy", "done"), ("run_none", "done"),
                               ("run_live", "running"), ("run_note", "done")):  # fmt: skip
            conn.execute(
                "INSERT INTO runs (id, world_id, workflow_id, workflow_version, name, status,"
                " created_at, updated_at) VALUES (?, ?, 'wf', 1, ?, ?, ?, ?)",
                (run_id, WORLD, run_id, status, now, now),
            )
        entries = (
            ("topics", "uploaded", '["run_old", "run_up"]', '{"links": ["https://src/1"]}'),
            ("topics", "private", '["run_shy"]', "{}"),
            ("topics", "unposted", '["run_none"]', "{}"),
            ("topics", "running", '["run_live"]', "{}"),
            ("notes", "nolist", '["run_note"]', "{}"),
        )
        for name, key, runs, fields in entries:
            conn.execute(
                "INSERT INTO list_entries (world_id, list, key, title, status, runs, fields,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 'approved', ?, ?, ?, ?)",
                (WORLD, name, key, key, runs, fields, now, now),
            )
        calls = (
            ("stage_up", "run_up", '{"links": {"youtube": "https://youtu.be/u"}, "public": true}'),
            ("stage_shy", "run_shy", '{"url": "https://youtu.be/s", "public": false}'),
            ("stage_none", "run_none", '{"url": "https://youtu.be/n"}'),  # no publish artifact
            ("stage_live", "run_live", '{"url": "https://youtu.be/l"}'),
            ("stage_note", "run_note", '{"url": "https://youtu.be/o"}'),
        )
        for key, run_id, response in calls:
            conn.execute(
                "INSERT INTO connector_calls VALUES (?, ?, ?, 'youtube', 'publish', 'done', ?)",
                (key, WORLD, run_id, response),
            )
            if key != "stage_none":
                conn.execute(
                    "INSERT INTO events (id, world_id, run_id, ts, type, payload) VALUES"
                    " (?, ?, ?, ?, 'artifact.created', ?)",
                    (f"evt_{key}", WORLD, run_id, now,
                     f'{{"type": "publish", "stage_id": "{key}"}}'),
                )  # fmt: skip
        conn.commit()
        migrate(conn, KERNEL_MIGRATIONS, MIGRATIONS)
        script = (MIGRATIONS / "0074_published_entries.sql").read_text()
        conn.executescript(script)  # a second pass finds nothing to move
    lists = WorldLists(db)
    shown = {(e.list, e.key): (e.status, e.fields.get("posted"))
             for n in ("topics", "notes") for e in lists.read(WORLD, n)}  # fmt: skip
    assert shown == {
        ("topics", "uploaded"): (
            "published", {"links": {"youtube": "https://youtu.be/u"}, "public": {"youtube": True}},
        ),
        ("topics", "private"): (
            "published", {"links": {"youtube": "https://youtu.be/s"}, "public": {"youtube": False}},
        ),
        ("topics", "unposted"): ("approved", None),
        ("topics", "running"): ("approved", None),
        ("notes", "nolist"): ("approved", None),
    }  # fmt: skip
    assert lists.get(WORLD, "topics", "uploaded").fields["links"] == ["https://src/1"]
    history = [e.payload for e in lists.history(WORLD, "topics", "private")]
    moves = [p for p in history if p.get("to") == "published"]
    assert len(moves) == 1
    assert (moves[0]["from"], moves[0]["by"]) == ("approved", "kriflow")
    assert "run run_shy posted it" in moves[0]["note"]
