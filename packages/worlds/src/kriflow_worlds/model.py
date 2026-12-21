from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from kriflow_worlds.packs import Casting

RETENTION_DAYS = 90
"""How long a new world keeps run binaries. 0 keeps them forever."""
RESULT_STORE_GB = 50
"""How large a new world's Result Store may grow before its sweep drops unused results."""
RUN_CAP = 2
"""How many runs of a new world execute at once."""
AGENT_COUNT = 4
"""How many workers a new world's cast has, besides its planner and judge."""
MODEL_ROLES = ("planner", "worker", "judge", "retro")
"""The roles the Cast may give a model of their own."""
View = Literal["plain", "office"]
"""How a world's page looks: the plain lists or the Office skin."""
VIEWS: tuple[View, ...] = get_args(View)
DEFAULT_PACK = "kenney-toon"
"""The bundled sprite pack, which a world draws with until it picks its own."""


@dataclass(frozen=True)
class Skin:
    """How the web app draws a world: its view, its sprite pack and the operator's own casting of
    each agent by name, which wins over the pack's. Skin names never reach code or logs (ADR
    0004)."""

    view: View = "plain"
    pack: str = DEFAULT_PACK
    cast: dict[str, Casting] = field(default_factory=dict)


@dataclass(frozen=True)
class World:
    id: str
    name: str
    purpose: str
    created_at: str
    retention_days: int = RETENTION_DAYS
    monthly_budget_usd: float | None = None
    """The world's spend ceiling per calendar month across all its runs. None: no ceiling."""
    run_cap: int = RUN_CAP
    agent_count: int = AGENT_COUNT
    model: str | None = None
    """The model the world's sessions run on. None: the global default."""
    planner_model: str | None = None
    worker_model: str | None = None
    judge_model: str | None = None
    retro_model: str | None = None
    """Per-role overrides of `model`, set on the Cast. None: the world's model."""
    skin: Skin = field(default_factory=Skin)
    skill_packs: dict[str, str] = field(default_factory=dict)
    """The Skill Packs the world pins, pack name to version. Empty until the operator pins one;
    Learning checks a pin against the installs and links its skills in."""
    skill_pack_requests: dict[str, Any] = field(default_factory=dict)
    """For each pinned pack, where its list of requests is (`file`) and which connector fills
    which request in this world (`fills`, request id to connector name). Learning sets and
    reads it; a Build Session's brief is told what follows from it."""
    result_store_gb: int = RESULT_STORE_GB
    """The cap of the world's Result Store; the sweep drops the least recently used unlinked,
    unpaid results above it."""

    def model_for(self, role: str | None) -> str | None:
        """The role's override, else the world's model; None leaves it to the global default.
        A workflow stage's own model wins over both, where the stage is run."""
        return getattr(self, f"{role}_model", None) or self.model


@dataclass(frozen=True)
class Record:
    """An agent's track record, folded from the world's event stream."""

    tasks_done: int = 0
    judged: int = 0
    """Stages the agent finished a task in that the judge gave a first verdict on."""
    first_try: int = 0
    """Of those, how many the judge passed on the first verdict."""
    send_backs: int = 0
    """Send-backs to stages the agent finished a task in."""
    cost_usd: float = 0.0
    """The runtime's estimate across every session, not billing."""


@dataclass(frozen=True)
class CastEdit:
    """One stored version of an agent's prompt and tools. Version 1 is never stored."""

    name: str
    number: int
    prompt: str
    tools: list[str] | None
    created_at: str


@dataclass(frozen=True)
class CastMember:
    """An agent of the world's cast at its current version, with its record."""

    name: str
    role: str
    version: int
    prompt: str
    tools: list[str] | None
    """Stage tool names the agent may use; None: any tool the stage allows."""
    updated_at: str | None
    record: Record = field(default_factory=Record)
