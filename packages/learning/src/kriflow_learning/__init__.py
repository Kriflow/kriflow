"""Learning context: how a world gets better run over run (ADR 0008).

Skills are versioned procedures agents load when they match a stage; every version is stored
with the run that produced it, and the current SKILL.md lives in the world folder (shared skills
in `<data>/skills`, the world's own winning on conflict). A Skill Pack is a pinned release of
skills kept outside Kriflow, installed once under `<data>/skill-packs`; a world pins a version,
its skills load before the world's own, and nothing in a world edits or shadows them.

The Retro is the stage after every run:
a judge-style session over the run's verdicts, send-backs and gate notes and the earlier retros,
proposing at most one skill change with evidence, plus a workflow change when the same manual
intervention recurred in three runs. A proposal waits at a gate; approval writes a skill version,
rejection records why. The Scorecard is a read model over events, no storage.

Learning reads events and files; it changes behaviour only through that gate, which Runs owns.
"""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from kriflow_kernel import Event, new_id
from kriflow_learning.model import (
    ACTIONS,
    SKILL_NAME,
    Proposal,
    RunScore,
    Skill,
    SkillChange,
    SkillVersion,
    WorkflowSuggestion,
)
from kriflow_learning.packs import PackError, SkillPack, SkillPacks
from kriflow_learning.ports import Ask, MemoryPins, Pins, Storage
from kriflow_learning.retro import (
    RECURRENCE,
    RETRO_SCHEMA,
    SYSTEM,
    Evidence,
    Recurrence,
    Retro,
    check_skill,
    evidence,
    parse_retro,
    prompt,
    proposal_markdown,
    published,
    recurrences,
)
from kriflow_learning.scorecard import scorecard
from kriflow_learning.skills import PackSkill, SkillFiles
from kriflow_learning.sqlite import MIGRATIONS, SqliteStorage

__all__ = [
    "ACTIONS",
    "MIGRATIONS",
    "RECURRENCE",
    "RETRO_SCHEMA",
    "SKILL_NAME",
    "Ask",
    "Evidence",
    "Learning",
    "MemoryPins",
    "PackError",
    "PackSkill",
    "Pins",
    "Proposal",
    "Recurrence",
    "Retro",
    "RunScore",
    "Skill",
    "SkillChange",
    "SkillFiles",
    "SkillPack",
    "SkillPacks",
    "SkillVersion",
    "SqliteStorage",
    "Storage",
    "WorkflowSuggestion",
    "check_skill",
    "evidence",
    "parse_retro",
    "recurrences",
    "scorecard",
]

RETRO = "retro"
"""The agent name the retro session runs under."""
PRIORS = 8
"""How many earlier proposals the retro reads."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Learning:
    def __init__(self, storage: Storage, data_dir: Path, pins: Pins | None = None) -> None:
        """`pins` keeps each world's Skill Pack pins (with the world's settings, which Worlds
        owns); in memory when left out."""
        self.storage = storage
        self.pins = pins or MemoryPins()
        self.files = SkillFiles(data_dir, self.pins.get)
        self.packs = self.files.packs
        self.data_dir = data_dir

    # Skill Packs

    def pin_pack(self, world_id: str, pack: str, version: str) -> None:
        """Pin the world to one installed version of the pack, replacing its pin: its skills
        load from the next stage on, over the world's own and shared ones of the same names.
        Raises ValueError, changing nothing, for a version that is not installed or a skill
        name another pack the world pins already has."""
        if self.packs.get(pack, version) is None:
            have = [p.version for p in self.packs.installed() if p.name == pack]
            raise ValueError(
                f"{pack} {version} is not installed"
                + (f" (installed: {', '.join(have)})" if have else "")
            )
        pins = {**self.pins.get(world_id), pack: version}
        names = set(self.packs.skills(pack, version))
        for other, at in pins.items():
            if other != pack and (clash := sorted(names & set(self.packs.skills(other, at)))):
                raise ValueError(f"{', '.join(clash)}: also in the pinned Skill Pack {other}@{at}")
        self._repin(world_id, pins)

    def unpin_pack(self, world_id: str, pack: str) -> None:
        """Remove the world's pin of the pack: its skills leave the world, and each of the
        world's own it had set aside loads again. Raises KeyError when the pack is not pinned."""
        pins = dict(self.pins.get(world_id))
        del pins[pack]
        self._repin(world_id, pins)

    def set_aside(self, world_id: str) -> list[Skill]:
        """The world's own skills a pinned pack's skill of the same name set aside."""
        return self.files.list_set_aside(world_id, self.storage.archived(world_id))

    def _repin(self, world_id: str, pins: dict[str, str]) -> None:
        before = set(self.files.pack_skills(world_id))
        self.pins.set(world_id, pins)
        kept = self.storage.archived(world_id)
        for name in before - set(self.files.pack_skills(world_id)) - set(kept):
            self.files.restore(world_id, name)  # set aside by a pack skill that is gone now
        self.sync(world_id)

    # Skills

    def sync(self, world_id: str) -> None:
        """Make the shared skills the world has not overridden loadable from its folder, and
        keep archived ones out of it. Call it before agents start."""
        self.files.sync(world_id, self.storage.archived(world_id))

    def skills(self, world_id: str, archived: bool = False) -> list[Skill]:
        """Every skill the world's agents load, with the world's version and run for its own;
        with `archived`, also the archived ones (their `archived_at` set) and the world's own a
        pinned Skill Pack set aside (their `set_aside_by` set), by name."""
        latest = {v.name: v for v in self.storage.versions(world_id)}
        kept = self.storage.archived(world_id)
        listed = self.files.list(world_id, kept)
        if archived:
            listed += [
                replace(s, archived_at=kept[s.name])
                for s in self.files.list_archived(world_id, kept)
            ]
            listed += self.files.list_set_aside(world_id, kept)
        out = []
        for skill in sorted(listed, key=lambda s: s.name):
            v = latest.get(skill.name) if skill.source == "world" else None
            if v is not None and not v.retired:
                skill = replace(skill, version=v.number, run_id=v.run_id, created_at=v.created_at)
            out.append(skill)
        return out

    def archive_skill(self, world_id: str, name: str) -> Skill:
        """Keep the skill out of every stage that starts from now on, its own or a shared one;
        its versions stay. Raises KeyError when the world has no such skill, ValueError when
        it is archived already."""
        if name in self.storage.archived(world_id):
            raise ValueError(f"{name} is already archived")
        if name not in {s.name for s in self.files.list(world_id)}:
            raise KeyError(f"the world has no skill named {name}")
        at = _now()
        event = Event.new("skill.archived", world_id=world_id, payload={"name": name, "at": at})
        if not self.storage.archive(world_id, name, at, event):
            raise ValueError(f"{name} is already archived")
        self.sync(world_id)
        return self._skill(world_id, name, archived=True)

    def restore_skill(self, world_id: str, name: str) -> Skill:
        """Load the archived skill again from the next stage on. Raises ValueError when it is
        not archived."""
        event = Event.new("skill.restored", world_id=world_id, payload={"name": name})
        if not self.storage.restore(world_id, name, event):
            raise ValueError(f"{name} is not archived")
        if not self.files.pack_of(world_id, name):  # a pack skill's namesake stays set aside
            self.files.restore(world_id, name)
        self.sync(world_id)
        return self._skill(world_id, name)

    def _skill(self, world_id: str, name: str, archived: bool = False) -> Skill:
        return next(s for s in self.skills(world_id, archived) if s.name == name)

    def versions(self, world_id: str, name: str) -> list[SkillVersion]:
        return self.storage.versions(world_id, name)

    def write_skill(
        self, world_id: str, name: str, content: str, run_id: str | None = None, note: str = ""
    ) -> Skill:
        """Write the world's skill as its next version (1 for a new one) and make it current.
        Raises ValueError for a name or content the agents would not load, PackSkill (one too)
        for a skill of a Skill Pack the world pins: nothing is written."""
        check_skill(name, content)
        self.files.refuse_pack(world_id, name)
        if name in self.storage.archived(world_id):
            self.restore_skill(world_id, name)  # a new version is a decision to load it again
        self._version(world_id, name, content, run_id, note, retired=False)
        self.files.write(world_id, name, content)
        return self._skill(world_id, name)

    def retire_skill(
        self, world_id: str, name: str, run_id: str | None = None, note: str = ""
    ) -> SkillVersion:
        """Remove the world's own skill; a shared one of that name applies again. Raises
        PackSkill for a skill of a Skill Pack the world pins."""
        self.files.refuse_pack(world_id, name)
        if self.files.read(world_id, name) is None:
            raise ValueError(f"the world has no skill named {name}")
        version = self._version(world_id, name, "", run_id, note, retired=True)
        self.files.remove(world_id, name)
        self.sync(world_id)
        return version

    def _version(
        self, world_id: str, name: str, content: str, run_id: str | None, note: str, retired: bool
    ) -> SkillVersion:
        earlier = self.storage.versions(world_id, name)
        number = earlier[-1].number + 1 if earlier else 1
        version = SkillVersion(
            new_id("skill"), world_id, name, number, content, run_id, note, retired, _now()
        )
        payload = {k: v for k, v in asdict(version).items() if k != "content"}
        event = Event.new("skill.updated", world_id=world_id, run_id=run_id, payload=payload)
        return self.storage.add_version(version, event)

    # Retro

    def retro(
        self,
        world_id: str,
        run_id: str,
        stage_id: str,
        workflow_id: str | None,
        workflow_yaml: str | None,
        events: list[Event],
        ask: Ask,
    ) -> Proposal | None:
        """Run the retro session over the run's evidence. Returns the proposal it recorded, or
        None when it proposed nothing. A proposal is also a `proposal.md` artifact of the stage.
        One against a skill of a Skill Pack the world pins is recorded as an upstream suggestion
        (its `pack` set), with its evidence: no decision on it writes a world file."""
        run = evidence(events, run_id)
        recurring = recurrences(events, workflow_id) if workflow_id else []
        skills = [(s.name, s.content) for s in self.skills(world_id)]
        priors = [
            f"{p.created_at[:10]} run {p.run_id}: {_summary(p)} ({p.status}"
            + (f", {p.note}" if p.note else "")
            + ")"
            for p in self.storage.list_proposals(world_id)[-PRIORS:]
        ]
        outcomes = published(events, workflow_id, PRIORS) if workflow_id else []
        text = prompt(run, recurring, skills, priors, workflow_yaml, outcomes)
        retro: Retro = ask(SYSTEM, text, RETRO_SCHEMA, parse_retro)
        skill = self._settle(retro.skill, {name for name, _ in skills})
        # A workflow change is only ever drawn from a recurrence Learning itself found.
        workflow = retro.workflow if recurring else None
        if skill is None and workflow is None:
            return None
        pack = self.files.pack_of(world_id, skill.name) if skill else None
        return self._propose(world_id, run_id, stage_id, skill, workflow, pack)

    @staticmethod
    def _settle(skill: SkillChange | None, names: set[str]) -> SkillChange | None:
        """The action against what the world has: a new skill that exists is a change, a change
        to one that does not is new, and retiring what is not there is nothing."""
        if skill is None:
            return None
        if skill.action == "retired":
            return skill if skill.name in names else None
        action = "changed" if skill.name in names else "new"
        return replace(skill, action=action)

    def _propose(
        self,
        world_id: str,
        run_id: str,
        stage_id: str,
        skill: SkillChange | None,
        workflow: WorkflowSuggestion | None,
        pack: str | None = None,
    ) -> Proposal:
        folder = self.data_dir / "worlds" / world_id / "runs" / run_id / stage_id / "artifacts"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "proposal.md"
        proposal = Proposal(
            new_id("prop"),
            world_id,
            run_id,
            stage_id,
            skill,
            workflow,
            "pending",
            "",
            str(path.relative_to(self.data_dir / "worlds" / world_id)),
            _now(),
            pack=pack,
        )
        front = {
            "type": "skill_proposal",
            "author": RETRO,
            "run": run_id,
            "stage": stage_id,
            "created": proposal.created_at,
            "title": _summary(proposal),
            "skill": skill.name if skill else None,
            "action": skill.action if skill else None,
            "pack": pack,
        }
        lines = [f"{k}: {json.dumps(v)}" for k, v in front.items() if v is not None]
        path.write_text(
            "---\n" + "\n".join(lines) + "\n---\n\n" + proposal_markdown(skill, workflow, pack)
        )
        event = Event.new(
            "proposal.created",
            world_id=world_id,
            run_id=run_id,
            payload={"id": proposal.id, "run_id": run_id, "summary": _summary(proposal)},
        )
        return self.storage.add_proposal(proposal, event)

    def pending(self, run_id: str) -> Proposal | None:
        return self.storage.pending(run_id)

    def proposal(self, proposal_id: str) -> Proposal | None:
        return self.storage.get_proposal(proposal_id)

    def proposals(self, world_id: str) -> list[Proposal]:
        return self.storage.list_proposals(world_id)

    def decide(
        self, proposal_id: str, approve: bool, content: str | None = None, note: str = ""
    ) -> Proposal:
        """Approve the proposal, writing its skill (as edited to `content` when given) as a new
        version of the world's skills, or reject it with `note` saying why. An upstream suggestion
        (a change to a Skill Pack's skill) is only recorded as decided. Raises KeyError for
        an unknown proposal, ValueError when it was decided already or the edited skill is not
        loadable. The run's gate is Runs' to answer."""
        proposal = self.storage.get_proposal(proposal_id)
        if proposal is None:
            raise KeyError(f"proposal not found: {proposal_id}")
        if proposal.status != "pending":
            raise ValueError(f"the proposal was already {proposal.status}")
        note = note.strip()
        if approve and proposal.skill is not None and proposal.pack is None:
            skill = proposal.skill
            if skill.action == "retired":
                self.retire_skill(proposal.world_id, skill.name, proposal.run_id, note)
            else:
                text = content if content is not None else skill.content
                self.write_skill(proposal.world_id, skill.name, text, proposal.run_id, note)
        status = "approved" if approve else "rejected"
        event = Event.new(
            "proposal.decided",
            world_id=proposal.world_id,
            run_id=proposal.run_id,
            payload={"id": proposal_id, "status": status, "note": note},
        )
        decided = self.storage.decide_proposal(proposal_id, status, note, _now(), event)
        if decided is None:
            raise ValueError("the proposal was decided meanwhile")
        return decided

    def delete_world(self, world_id: str) -> None:
        self.storage.delete_world(world_id)


def _summary(p: Proposal) -> str:
    parts = []
    if p.skill:
        upstream = f"upstream suggestion for Skill Pack {p.pack}, " if p.pack else ""
        parts.append(f"{upstream}{p.skill.action} skill {p.skill.name}: {p.skill.summary}")
    if p.workflow:
        parts.append(f"workflow: {p.workflow.summary}")
    return "; ".join(parts) or "nothing proposed"
