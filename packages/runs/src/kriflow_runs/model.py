"""The Runs language: a Run of a pinned workflow version, its Stages in order, and the
Decisions people made at its gates."""

import re
from dataclasses import dataclass, field
from typing import Any

from kriflow_runs.machine import RunStatus, StageStatus


@dataclass(frozen=True)
class StageDef:
    """A stage as the pinned workflow version defines it. `config` is every other field."""

    name: str
    type: str
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunLink:
    """Another run, as a link to it: runs may cross worlds, so the world comes along."""

    id: str
    world_id: str
    name: str
    workflow_version: int | None = field(default=None, compare=False)
    """The workflow version the run ran, where the link is read with the run (a fork's source).
    Not part of its identity: two links to one run are equal."""


@dataclass(frozen=True)
class Item:
    """One Item of a Fan-out Stage (ADR 0031), as its source gives it: a card's `file` (its
    absolute path) or a JSON list's element `data`. `key` names its folder of gathered files.
    `entry` is the key of the World List Entry it came from, for a stage with `from_list`."""

    key: str
    title: str
    file: str | None = None
    data: Any = None
    entry: str | None = None


def safe_key(key: str) -> str:
    """An Item key that names a folder: letters, digits, dot, dash and underscore."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip(".-")[:80] or "item"


def fans(config: dict[str, Any]) -> bool:
    """Whether a workflow stage's config makes it a Fan-out Stage: over `for_each` or a
    `from_list` query."""
    return bool(config.get("for_each") or config.get("from_list"))


@dataclass(frozen=True)
class ItemView:
    """An Item of a fan-out stage's latest visit as the timeline shows it, with its child run."""

    key: str
    title: str
    status: str
    """pending, running, done, failed or aborted."""
    child: RunLink | None = None
    error: str | None = None
    approved: bool = False
    """Approved at its stage's `approve` items gate; a stage with `approve` finishes only once
    every Item is."""
    retries: int = 0
    """How often its stage ran it again by itself after its child failed (issue 652)."""


POSTED = "posted"
"""The kind of the "Did this post go out?" gate a connector stage raises when its publish could not
tell whether it posted. Its choices: `posted` (the links a person found are recorded) or `post`
(post again, under a new key); either runs the stage again. Abort ends the run as at any gate."""
POSTED_CHOICES = ("posted", "post")
SETUP = "setup"
"""The kind of the gate a connector stage waits at when its connector needs its Setup or a
sign-in again on the Connectors page: nothing was called. Saving that Setup or finishing the
sign-in runs the stage again by itself (RunControl.resume_setup_waits); choice `retry` runs it
again now, and Abort ends the run as at any gate. A connector stage answers it with
`setup_wait`."""
_SETUP_WAIT = "waiting: "


def setup_wait(why: str) -> str:
    """What a connector stage answers to wait at a `setup` gate saying `why`, in place of a
    `posted` gate's question. Kept as the waiting stage's error, so it reads plainly there."""
    return _SETUP_WAIT + why


def connector_gate(error: str | None) -> tuple[str, str]:
    """The kind and ask of the gate a connector stage waits at, from the question it answered,
    which its stage keeps as its error: `setup` or `posted`."""
    if error and error.startswith(_SETUP_WAIT):
        return SETUP, error.removeprefix(_SETUP_WAIT)
    return POSTED, error or ""


def items_gate(config: dict[str, Any], items: list[ItemView]) -> tuple[str, str]:
    """The kind and ask of the gate a fan-out stage raised once every Item settled: `items`
    when some failed, or `approve_items` on a stage with `approve` until every Item is approved
    (failed ones are sent back with a note there, not retried)."""
    if not config.get("approve"):
        return "items", items_ask(items)
    left = [i for i in items if not i.approved]
    lines = [item_line(i) for i in left if i.status != "done"]
    return "approve_items", "\n".join(
        [
            f"{len(left)} of {len(items)} items wait for review:",
            *lines,
            "Approve each item, or send it back with a note to make it again.",
        ]
    )


def item_line(item: ItemView) -> str:
    """An Item as a gate's ask lists it: its name and only the first line of its error, cut to
    about 120 characters. The full error, often a whole traceback, stays on the Item."""
    reason = (item.error or "").strip().split("\n", 1)[0].strip() or item.status
    if len(reason) > 120:
        reason = reason[:119].rstrip() + "…"
    return f"- {item.title} ({item.key}): {reason}"


def items_ask(items: list[ItemView]) -> str:
    """What a fan-out stage's `items` gate asks once every Item settled and some failed."""
    failed = [i for i in items if i.status in ("failed", "aborted")]
    lines = [item_line(i) for i in failed]
    return "\n".join(
        [
            f"{len(failed)} of {len(items)} items did not finish:",
            *lines,
            "Retry the failed items, continue without them, or abort.",
        ]
    )


@dataclass(frozen=True)
class Pinned:
    """A workflow version as Runs needs it to start a run of it."""

    world_id: str
    workflow_id: str
    version: int
    name: str
    stages: list[StageDef]
    budget_usd: float | None = None
    """The workflow's default Budget."""
    schedule: str | None = None
    """The version's cron, if any: a tick that fires after the schedule was dropped finds None."""
    budget_warn_usd: float | None = None
    """The workflow's warn amount: the spend at which `budget.warning` fires."""
    skip_when_live: bool = False
    """A schedule tick starts nothing, and says so in the log, while a run of it works; one that
    waits for a person at a gate, or on children that all do, does not count (ADR 0037)."""


@dataclass(frozen=True)
class Decision:
    """What a person decided at a gate. `path` is the decision artifact on disk (ADR 0001)."""

    id: str
    stage_index: int
    stage_name: str
    kind: str
    choice: str | None
    note: str
    send_back_to: str | None
    path: str
    decided_at: str
    artifact: str | None = None
    """The artifact the choice names, as a path in the world folder: the card picked at a pick
    gate, or what an approve gate approved (story 53)."""
    publish: dict[str, Any] | None = None
    """At a gate before a publish stage: every field's value as confirmed, by key, which is what
    the stage posts."""
    by: str | None = None
    """Who answered from outside the web UI (a Remote Approval), as its connector names them,
    such as "anuj in chat"; None for an answer given in Kriflow."""
    artifacts: list[str] = field(default_factory=list)
    """At a pick gate: the cards picked, as paths in the world folder, in pick order; the first
    is `artifact`. Empty for a pick by name alone."""
    parked: list[str] = field(default_factory=list)
    """The cards the pick gate offered that were neither picked nor rejected."""
    rejected: list[dict[str, str]] = field(default_factory=list)
    """The cards the operator rejected at the gate, each `{"artifact": path, "reason": why}`
    (the reason may be "")."""
    titles: dict[str, str] = field(default_factory=dict)
    """The title of each card named above, by path, as the decision artifact lists them."""
    reused_from: dict[str, Any] | None = None
    """An answer no one gave in this run (ADR 0038): a Standing Answer replayed,
    `{standing_answer, run_id, stage_id, by, at}` naming who gave it, when and in which run; or
    `{auto: "nothing to spend"}`, a confirm gate that answered itself. None otherwise."""

    def cards(self) -> dict[str, Any]:
        """The pick's cards as the decision row stores them."""
        return {
            "artifacts": self.artifacts,
            "parked": self.parked,
            "rejected": self.rejected,
            "titles": self.titles,
        }


@dataclass(frozen=True)
class RunStageView:
    """A stage of a run as the timeline shows it. `id` is the connector idempotency key.

    `notes` are the send-back notes addressed to this stage: its context when it runs again.
    """

    id: str
    index: int
    name: str
    type: str
    status: StageStatus
    started_at: str | None = None
    ended_at: str | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    child: RunLink | None = None
    """The child run a workflow stage started, while that visit to the stage lasts."""
    calls: str | None = None
    """The connector a connector stage calls, so a skin can show what it made."""
    ask: str | None = None
    """What a gate asks, kept after it was answered."""
    inputs: list[str] = field(default_factory=list)
    """The artifact names a connector stage takes (its `input` or `inputs`), so a skin can show
    what went in."""
    config: dict[str, Any] = field(default_factory=dict)
    """The stage's definition as this run holds it, Stage Edits included."""
    network: str | None = None
    """Why the running stage is waiting for the network, while it is."""
    items: list[ItemView] = field(default_factory=list)
    """A fan-out stage's Items of its latest visit, each with its child run (ADR 0031)."""
    waiting: str | None = None
    """What Resource the running stage waits for and who holds it, while it does (ADR 0030)."""
    runs_at: str | None = None
    """For a running stage with `not_before`: when it runs, the next such local time at or after
    its visit started (ISO, UTC). Until then it holds no slot and does nothing."""
    reused_from: dict[str, Any] | None = None
    """For a `done` stage of a `reuse: true` workflow that was Reused (ADR 0038): the run and
    stage that made its result, `run_id`, `stage_id`, `stage_name`, `stage_index`, its `key`,
    `made_at` and `saved_usd`, what making it spent. None for a stage that was made."""


@dataclass(frozen=True)
class RunChange:
    """One edit to a live run, as proposed (ADR 0027). `stage` is the target stage's id; a
    `stage_edit`'s `payload` is the stage's new config, an `artifact_edit`'s the `path` of a file
    in the stage's artifacts folder and its new `text`, a `rerun`'s its `note` (a
    `follow_up`'s too: the change asked of a finished swarm stage, whose agents continue their
    sessions), a `skip` has none and a `restructure`'s is `stages`, the new list from that
    stage on, each a workflow stage's fields (`name`, `type` and its config). A `message`'s is
    the `text` a person sends the running stage's agents, `to` (one agent, or None for everyone
    still working) and `interrupt`."""

    kind: str
    stage: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChangeProposal:
    """What a Run Change would do, with nothing written: the stage's config before and after,
    the `violations` that would refuse it, and the run's `revision` it was made against, which
    applying it must name."""

    change: RunChange
    stage_name: str
    before: dict[str, Any]
    after: dict[str, Any]
    violations: list[str]
    revision: int
    in_place: bool = True
    """Applies to this run; False once it would continue as a Fork."""
    read_by: list[str] = field(default_factory=list)
    """The finished stages that already read the file an Artifact Edit changes, to re-run."""
    cost_usd: float | None = None
    """A Rerun's estimate: the stages it resets at their average cost so far."""
    budget_left_usd: float | None = None
    """What the run's Budget has left, None when it has none."""
    fork_from: str | None = None
    """The stage the Fork runs anew from: the first one changed, or the first that has not
    finished when that comes earlier, since a Fork copies only finished stages."""


@dataclass(frozen=True)
class AppliedChange:
    """A Run Change as recorded: who applied it and when. `revision` is the run's revision it
    made."""

    id: str
    run_id: str
    kind: str
    stage_id: str
    stage_index: int
    stage_name: str
    payload: dict[str, Any]
    before: dict[str, Any]
    by: str
    at: str
    revision: int
    fork: RunLink | None = None
    """The Fork the run continues in, for a Restructure or a change to a run that had ended."""


@dataclass(frozen=True)
class Run:
    id: str
    world_id: str
    workflow_id: str | None
    """None for an Ad Hoc Run: one started from a typed goal with no saved workflow."""
    workflow_version: int | None
    name: str
    status: RunStatus
    created_at: str
    updated_at: str
    stages: list[RunStageView]
    send_backs: int = 0
    parent_run_id: str | None = None
    decisions: list[Decision] = field(default_factory=list)
    parent: RunLink | None = None
    forked_from: RunLink | None = None
    """The run this one was forked from; `fork_stage_index` is the first stage that runs anew."""
    fork_stage_index: int | None = None
    forks: list[RunLink] = field(default_factory=list)
    promoted_from: str | None = None
    """The Library artifact (a path in the world folder) a promoted run started from."""
    budget_usd: float | None = None
    """The Budget, on the top run only: a child run spends its parent's (ADR 0013)."""
    spent_usd: float = 0.0
    """Estimated agent cost of this run and every run below it. An estimate, not billing."""
    over_budget: bool = False
    """The Budget is spent and the waiting stage is a budget gate: add money or abort."""
    baseline: bool = False
    """Baseline mode: one agent and no graph, to measure the swarm against."""
    revision: int = 0
    """Counts every stage status change, gate answer and applied Run Change, so a proposal made
    against an older one is refused."""
    changes: list[AppliedChange] = field(default_factory=list)
    """Every Run Change applied to the run, oldest first."""
    forked_by: AppliedChange | None = None
    """The Run Change, applied to `forked_from`, that made this Fork."""
    budget_warn_usd: float | None = None
    """The spend at which `budget.warning` fires, on the top run only; None warns at 80 percent."""
    last_run_seconds: float | None = None
    """How long the previous finished run of the same workflow took, first stage start to last
    stage end; None on a first run. Filled only when one run is served, not on events."""
    archived_at: str | None = None
    """When the finished run (with its family) was archived: left out of the runs list, still
    served by id. None while shown."""
    again_from: dict[str, Any] | None = None
    """The run this one runs again (ADR 0038): `run_id`, `name` and `workflow_version` of it,
    `fresh`, the stage made fresh (a Make again), or None, and `at` and `by`."""
    skill_packs: dict[str, str] = field(default_factory=dict)
    """The Skill Packs the run's stages loaded, pack name to version: the world's pins as they
    stood when each stage that loads skills started (the latest, had a pin moved mid-run). The
    connector package versions are the workflow version's."""

    def send_back_note(self, stage_name: str) -> str:
        """The note of the send-back, Rerun or Follow-up that caused this visit, when it named
        `stage_name`; empty when the stage reruns because it named an earlier stage. A Fork a
        Rerun or Follow-up made counts it."""
        cause = self.visit_cause(stage_name)
        return cause.note if cause else ""

    def visit_cause(self, stage_name: str) -> "Cause | None":
        """What sent the run back to `stage_name` for this visit, when the latest send-back,
        Rerun or Follow-up named it: its kind, note, who and when. None on a first visit or
        when the stage runs again because an earlier stage was named."""
        sent = [
            Cause("send_back", d.note, d.by, d.decided_at, d.send_back_to)
            for d in self.decisions
            if d.send_back_to
        ]
        made = [self.forked_by] if self.forked_by else []
        sent += [
            Cause(c.kind, c.payload["note"], c.by, c.at, c.stage_name)
            for c in [*self.changes, *made]
            if c.kind in RERUNS
        ]
        if (again := self.again_from) and again.get("fresh"):  # Run Again making it fresh
            sent.append(Cause(AGAIN, "", again.get("by"), again["at"], again["fresh"]))
        last = max(sent, key=lambda c: c.at, default=None)
        return last if last and last.stage == stage_name else None


AGAIN = "again"
"""The cause of a stage a Run Again makes fresh (ADR 0038): a Make again, salting its key, a
gate asking again; never a deliberate re-post, which takes a Rerun of the publish stage."""
RERUNS = ("rerun", "follow_up")
"""The Run Changes that send the run back to a finished stage: a Rerun starts its agents
afresh, a Follow-up continues their sessions with the person's words (both ADR 0027)."""


@dataclass(frozen=True)
class Cause:
    """What started a stage's visit: a gate's send-back, a Rerun or a Follow-up, with its note,
    who gave it (None for an answer given in Kriflow) and when."""

    kind: str
    note: str
    by: str | None
    at: str
    stage: str | None


@dataclass(frozen=True)
class PublishField:
    """One value a publish connector will send, as the gate shows it. `editable` ones the person
    may change before confirming; `hint` is the connector's note on it, like when a schedule
    goes public."""

    key: str
    label: str
    value: Any = None
    editable: bool = False
    hint: str = ""


@dataclass(frozen=True)
class PublishPreview:
    """What the publish stage right after a gate will post, as its connector describes it (ADR
    0007): the fields it sends and the `problems` that would stop the post."""

    connector: str
    fields: list[PublishField] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    private: bool = False
    """The stage posts privately (its connector's `private_when`), so no gate need precede it."""

    def values(self) -> dict[str, Any]:
        return {f.key: f.value for f in self.fields}


@dataclass(frozen=True)
class Gate:
    """An open gate as the inbox lists it: which run waits, what it asks, how to answer."""

    run_id: str
    world_id: str
    run_name: str
    stage_id: str
    stage_index: int
    stage_name: str
    kind: str
    ask: str
    opened_at: str
    send_backs_left: int
    earlier_stages: list[str]
    parent_run_id: str | None = None
    parent: RunLink | None = None
    max_send_backs: int = 2
    """How many send-backs the gate allows in all, its workflow's `max_send_backs`."""
    publish: PublishPreview | None = None
    """Set when the next stage publishes: exactly what confirming sends out."""
    budget_usd: float | None = None
    """For a `budget` gate: the Budget that was spent, and the spend so far."""
    spent_usd: float | None = None
    item: str | None = None
    """For a gate of a fan-out stage's child run: the title of the Item the child works on."""
    picks: int = 1
    """For a pick gate: how many cards it takes in one answer, its workflow's `picks`."""


@dataclass(frozen=True)
class StageResult:
    """What one finished stage made, stored once in its world's Result Store under its Result
    Key (ADR 0038). `files` maps each file's path in the stage folder to its `blob` (sha256),
    `size` and `raw` (stored byte for byte; else normalized text, its run's ids placeholders).
    `result_hash` is the hash of the path to blob map: the result's identity."""

    world_id: str
    key: str
    stage_type: str
    package: str | None
    version: str | None
    files: dict[str, dict[str, Any]]
    result_hash: str
    run_id: str
    stage_id: str
    spend_usd: float
    created_at: str
    last_used_at: str
    key_input: dict[str, Any]


@dataclass(frozen=True)
class StandingAnswer:
    """A person's answer to a gate, bound to the gate's key and the Content Hash of what it
    showed rather than to a run (ADR 0038). `answer` holds the Decision's fields minus who,
    when and ids, its run and stage ids as placeholders."""

    id: str
    world_id: str
    gate_key: str
    content_hash: str
    answer: dict[str, Any]
    by: str | None
    at: str
    run_id: str
    stage_id: str
