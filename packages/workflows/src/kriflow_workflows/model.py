"""The Workflows language: Workflow, Workflow Version, the four Stage types, and a Violation."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

STAGE_TYPES = ("swarm", "gate", "connector", "workflow")
MAX_PARALLEL = 8
"""The most children a Fan-out Stage runs at once."""
GATE_KINDS = ("pick", "approve", "confirm")
GATE_ANSWERS = ("approve", "send_back", "reject")
"""The answers a gate's `entry` may move its run's Entry on."""
PICKS_MAX = 10
"""The most cards a pick gate takes in one answer."""


@dataclass(frozen=True)
class SwarmStage:
    """Agents pursue `goal` through a whiteboard until the judge passes `done_when`."""

    name: str
    goal: str
    done_when: str
    tools: list[str] = field(default_factory=list)
    graphs: list[str] = field(default_factory=list)
    output_type: str | None = None
    produces: list[str] = field(default_factory=list)
    model: str | None = None
    """The model the stage's agents run on, over the world's and the Cast's choice."""
    agents: int = 1
    """How many workers run the stage (ADR 0020). One works the tasks alone, with no one to
    contend with for a claim; several share the whiteboard as a swarm."""
    not_before: str | None = None
    """A local time with its timezone (`17:00 America/Toronto`): the stage waits for the next
    such time at or after its turn comes."""
    login: str | None = None
    """The World Login its tools that accept one sign in as; only they ever receive it."""
    reuse: bool | None = None
    """Whether the stage may be Reused from its world's Result Store (ADR 0038): its own
    `reuse`, else the workflow's, copied in at parse time. None when neither says, so a stage
    config of a workflow that does not opt in is as before."""
    check: bool | None = None
    """True in a check workflow (ADR 0038), copied in at parse time; None elsewhere."""
    type: Literal["swarm"] = "swarm"


@dataclass(frozen=True)
class GateStage:
    """The run stops until a person answers `ask`: pick one, approve or send back, confirm."""

    name: str
    ask: str
    kind: str = "approve"
    max_send_backs: int | None = None
    """How often an approve gate may send the run back (None: twice); the next is refused."""
    picks: int | None = None
    """How many cards a pick gate takes in one answer, 1 to 10 (None: one); the cards offered
    and not picked are Parked."""
    entry: dict[str, str] = field(default_factory=dict)
    """The status the run's Entry moves to per answer (approve, send_back, reject: the run
    aborted at the gate), when a person gives it (issue 541)."""
    reuse: bool | None = None
    """Whether the stage may be Reused from its world's Result Store (ADR 0038): its own
    `reuse`, else the workflow's, copied in at parse time. None when neither says, so a stage
    config of a workflow that does not opt in is as before."""
    check: bool | None = None
    """True in a check workflow (ADR 0038), copied in at parse time; None elsewhere."""
    type: Literal["gate"] = "gate"


@dataclass(frozen=True)
class ConnectorStage:
    """One idempotent call to connector `calls`, from `input` artifact (or several, `inputs`) to
    `output` artifact."""

    name: str
    calls: str
    input: str | None = None
    output: str | None = None
    params: dict[str, object] = field(default_factory=dict)
    inputs: list[str] = field(default_factory=list)
    not_before: str | None = None
    """A local time with its timezone (`17:00 America/Toronto`): the stage waits for the next
    such time at or after its turn comes."""
    unattended: bool = False
    """The owner's opt-out of the gate this stage would need before it, so a workflow can run with
    no person at all: a publish stage posts (ADR 0007), and a stage rendering an earlier build
    (`params.from`) renders it, with no gate between. Written in the workflow, never defaulted."""
    reuse: bool | None = None
    """Whether the stage may be Reused from its world's Result Store (ADR 0038): its own
    `reuse`, else the workflow's, copied in at parse time. None when neither says, so a stage
    config of a workflow that does not opt in is as before."""
    check: bool | None = None
    """True in a check workflow (ADR 0038), copied in at parse time; None elsewhere."""
    type: Literal["connector"] = "connector"


@dataclass(frozen=True)
class WorkflowStage:
    """Runs workflow `runs` as a child run and takes the named artifacts from it. With
    `for_each` it is a Fan-out Stage (ADR 0031): one child run per Item of an earlier stage's
    cards, the cards picked at a pick gate, or the elements of a JSON list file, each given its
    Item as file `as_` (`as` in YAML), at most `max_parallel` at once. With `approve` the stage
    ends at an items gate once every Item settled: a person approves or sends back each Item
    with a note, and the stage finishes only when every Item is approved.

    With `from_list` its Items are the Entries of a World List query instead (issue 541):
    `list`, `status`, `where` (fields equal), `order`, `take` (how many, one when left out),
    `on_start` (the status an Entry shows while its child works on it, never stored, ADR 0036)
    and `on_finish` (the status it moves to when its child finishes). Each Entry is claimed for
    the child that works on it, and its file is the child's given input. `runs_by` then picks
    each Item's workflow from an Entry field through a map (`field`, `map`) instead of one
    `runs`."""

    name: str
    runs: str
    take: list[str] = field(default_factory=list)
    for_each: str | None = None
    as_: str | None = None
    max_parallel: int | None = None
    approve: bool = False
    not_before: str | None = None
    """A local time with its timezone (`17:00 America/Toronto`): the stage waits for the next
    such time at or after its turn comes."""
    from_list: dict[str, Any] | None = None
    runs_by: dict[str, Any] | None = None
    reuse: bool | None = None
    """Whether the stage may be Reused from its world's Result Store (ADR 0038): its own
    `reuse`, else the workflow's, copied in at parse time. None when neither says, so a stage
    config of a workflow that does not opt in is as before."""
    check: bool | None = None
    """True in a check workflow (ADR 0038), copied in at parse time; None elsewhere."""
    type: Literal["workflow"] = "workflow"


def children(stage: WorkflowStage) -> list[str]:
    """The workflows a workflow stage may start: its `runs`, or every one `runs_by` maps to."""
    return (
        [stage.runs] if stage.runs else sorted(set((stage.runs_by or {}).get("map", {}).values()))
    )


Stage = SwarmStage | GateStage | ConnectorStage | WorkflowStage


@dataclass(frozen=True)
class WorkflowModel:
    name: str
    stages: list[Stage]
    schedule: str | None = None
    budget_usd: float | None = None
    agents: int | None = None
    """The worker count of every swarm stage that does not set its own; one when left out."""
    given: list[str] = field(default_factory=list)
    """The files a run of it is given before its first stage (a Fan-out Stage's Item), which
    its stages may name as inputs."""
    budget_warn_usd: float | None = None
    """Spend at which `budget.warning` fires, below `budget_usd`; 80 percent of it when left out."""
    skip_when_live: bool = False
    """A schedule tick is skipped, and logged, while a run of the workflow works; one waiting
    for a person at a gate does not hold the next tick back (ADR 0037)."""
    reuse: bool | None = None
    """`reuse: true` opts the workflow in to Reuse (ADR 0038): each stage that does not say
    otherwise is copied `reuse` at parse time. Off when left out."""
    check: bool = False
    """`check: true` makes it a Check Workflow (ADR 0038): fixture inputs run end to end after
    each deploy and package release, spending nothing (a `paid` tool's result must be Reused)
    and with no agent stage; on by itself it turns `reuse` on. Each stage is copied `check`."""


@dataclass(frozen=True)
class Violation:
    """One named rule the workflow breaks. `stage` names the offending stage when there is one."""

    rule: str
    message: str
    stage: str | None = None


@dataclass(frozen=True)
class ConnectorRef:
    """What Workflows needs to know about a connector: its kind, the stage types it allows and
    `problems`, the connector's own check of a connector stage's config (calls, input, inputs,
    output, params), which names every problem that would stop the call."""

    name: str
    kind: str  # tool, stage or publish
    stage_types: frozenset[str]
    problems: Callable[[dict[str, Any]], list[str]] = field(
        default=lambda _: [], compare=False, repr=False
    )
    types: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)
    """The input types it declares, each a JSON Schema by name (issue 133), as this world's
    connector answers them (issue 140); the check reads only the schemas of promised types."""
    input_types: Sequence[str | None] = ()
    """The declared type of a stage's `input`, or of each of its `inputs` in order."""
    version: str | None = None
    """The Connector Package version the world pins; None for a connector that is no package.
    A saved version records it for every package it calls."""
    private_when: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)
    """For a publish connector, the params that keep a post private (a draft only the operator
    sees). A stage that sets every one of them needs no gate before it (ADR 0007 amended)."""
    builds: bool = False
    """It requests a Build Session, so a stage of it may name in `params.from` an earlier stage
    of it whose build folder it renders instead of building one."""
    accepts_login: bool = False
    """Its Manifest says `[login] accepts = true`: a stage may name a World Login for it."""
    also: Sequence[str] = ()
    """The files its tool leaves beside a stage's output (its Manifest outputs' `also`), which
    a later stage may take as inputs."""


@dataclass(frozen=True)
class Workflow:
    id: str
    world_id: str
    name: str
    current_version: int
    created_at: str
    archived_at: str | None = None
    """When it was archived: hidden from lists, no schedule, no new runs. None while live."""


@dataclass(frozen=True)
class WorkflowVersion:
    """An immutable snapshot. Runs pin the version they started with."""

    id: str
    workflow_id: str
    number: int
    yaml: str
    created_at: str
    model: WorkflowModel
    packages: dict[str, str] = field(default_factory=dict)
    """The Connector Package version of each package it calls (issue 223), as saved: its runs
    use these, never the world's current pin."""


def calls(model: WorkflowModel) -> set[str]:
    """Every connector the workflow calls: connector stages' `calls`, swarm stages' `tools`."""
    names: set[str] = set()
    for stage in model.stages:
        if isinstance(stage, ConnectorStage):
            names.add(stage.calls)
        elif isinstance(stage, SwarmStage):
            names.update(stage.tools)
    return names


def login_of(stage: Stage) -> str | None:
    """The World Login a stage names: a connector stage's `params.login`, a swarm stage's
    `login`."""
    if isinstance(stage, ConnectorStage):
        named = stage.params.get("login")
        return None if named is None else str(named)
    return stage.login if isinstance(stage, SwarmStage) else None


def logins_named(model: WorkflowModel) -> set[str]:
    """Every World Login the workflow's stages name."""
    return {n for s in model.stages if (n := login_of(s))}
