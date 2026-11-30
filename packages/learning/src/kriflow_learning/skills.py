"""Skill files: the shared folder `<data>/skills/<name>/SKILL.md` every world reads, and each
world's own `worlds/<id>/skills/<name>/SKILL.md`, which wins on conflict.

Agents load only the world folder, as a local plugin (ADR 0016), so `sync` links every shared
skill the world has not overridden into the world's skills folder. A link is how a shared skill
is told apart from a world's own; writing a world version replaces the link with a real folder.

An archived skill is kept out of that folder: a shared one is not linked, the world's own moves
to `worlds/<id>/archived-skills/<name>` until it is restored.

A Skill Pack the world pins (`packs`) is linked in the same way, and its skills win: over a
shared skill of the same name, and over the world's own, which is set aside in that same
`archived-skills` folder for as long as the pack has a skill of its name. A link's target tells
a pack skill from a shared one. A link is written to the shared or pack skill's own path, never
to where that leads, so a shared skill that is itself a link elsewhere is still dropped here
when it goes. A pack skill is never written here. Nothing in `archived-skills`
is ever deleted or overwritten by a sync.
"""

import logging
import os
import shutil
from collections.abc import Callable, Collection, Mapping
from pathlib import Path

from kriflow_learning.model import SKILL_NAME, Skill, Source
from kriflow_learning.packs import PACKS, SKILL_FILE, SkillPacks
from kriflow_learning.retro import frontmatter

log = logging.getLogger(__name__)


class PackSkill(ValueError):
    """A write to a skill a pinned Skill Pack owns: such a change goes to the pack's repo."""


class SkillFiles:
    def __init__(
        self, data_dir: Path, pins: Callable[[str], Mapping[str, str]] = lambda _world_id: {}
    ) -> None:
        """`pins` answers a world's pinned Skill Packs, pack name to version."""
        self.data_dir = data_dir
        self.shared = data_dir / "skills"
        self.packs = SkillPacks(data_dir)
        self.pins = pins

    def world_dir(self, world_id: str) -> Path:
        return self.data_dir / "worlds" / world_id / "skills"

    def archive_dir(self, world_id: str) -> Path:
        return self.data_dir / "worlds" / world_id / "archived-skills"

    def shared_names(self) -> list[str]:
        return sorted(p.parent.name for p in self.shared.glob(f"*/{SKILL_FILE}") if p.is_file())

    def pack_skills(self, world_id: str) -> dict[str, tuple[Path, str]]:
        """The skills of the world's pinned Skill Packs by name: each one's folder in the
        install and its pack as `<pack>@<version>`. A pin whose install is gone gives none."""
        found: dict[str, tuple[Path, str]] = {}
        for pack, version in sorted(self.pins(world_id).items()):
            for name, folder in self.packs.skills(pack, version).items():
                found.setdefault(name, (folder, f"{pack}@{version}"))
        return found

    def pack_of(self, world_id: str, name: str) -> str | None:
        """The pinned Skill Pack, as `<pack>@<version>`, that owns the skill; None for none."""
        owner = self.pack_skills(world_id).get(name)
        return owner[1] if owner else None

    def sync(self, world_id: str, archived: Collection[str]) -> None:
        """Link the pinned packs' skills and the shared skills the world lacks; drop links whose
        skill is gone or no longer the one to load. A pack skill wins: the world's own of its
        name moves to the archive folder, set aside, and is back once no pinned pack has a skill
        of its name (an unpin, an upgrade that dropped it, an install that is gone). Keep every
        `archived` name out: no link, and the world's own moved to the archive folder. Leave one
        marker link per pinned pack in the world's `skill-packs` folder (`marks`)."""
        # ponytail: symlinks, so both folders must share a filesystem (they do: one data dir).
        # Copy instead if the data dir ever spans volumes.
        folder = self.world_dir(world_id)
        if not folder.parent.is_dir():
            return
        folder.mkdir(exist_ok=True)
        want = {name: self.shared / name for name in self.shared_names()}
        packed = {name: path for name, (path, _pack) in self.pack_skills(world_id).items()}
        want = {n: p for n, p in (want | packed).items() if n not in archived}
        ours = {r for root in (self.shared, self.packs.root) for r in (root, root.resolve())}
        for link in folder.iterdir():
            if link.is_symlink():
                # Ours by how it is spelled or by where it leads: a shared skill that is itself
                # a link elsewhere is ours by its spelling, a relative link into the packs
                # folder by its target. One of ours goes unless it leads where the wanted does.
                spelled = Path(os.path.normpath(folder / os.readlink(link)))
                target = link.resolve()
                made_here = any(p.is_relative_to(r) for p in (spelled, target) for r in ours)
                wanted = link.name in want and want[link.name].resolve() == target
                stale = link.name in archived or not (link / SKILL_FILE).is_file()
                # A link someone made by hand stays, unless a pack skill takes its name.
                if stale or ((made_here or link.name in packed) and not wanted):
                    link.unlink()
            elif link.is_dir() and (link.name in archived or link.name in packed):
                self._keep(world_id, link)
        kept = self.archive_dir(world_id)
        for own in sorted(kept.iterdir()) if kept.is_dir() else ():
            # Kept for no reason any more: neither archived nor under a pack skill of its name.
            back = folder / own.name
            free = SKILL_NAME.fullmatch(own.name) and own.name not in {*archived, *packed}
            if free and own.is_dir() and (back.is_symlink() or not back.exists()):
                back.unlink(missing_ok=True)
                own.rename(back)
        for name, source in want.items():
            target = folder / name
            if not target.exists() and not target.is_symlink():
                target.symlink_to(source, target_is_directory=True)
        self._mark(world_id)

    def _keep(self, world_id: str, own: Path) -> None:
        """Move the world's own skill folder to the archive folder. A copy kept there already
        stays as it is: the newcomer goes beside it as `<name>.<n>`, which is no skill's name,
        so nothing ever loads or replaces it."""
        kept = self.archive_dir(world_id) / own.name
        n = 0
        while kept.exists() or kept.is_symlink():
            n += 1
            kept = kept.with_name(f"{own.name}.{n}")
        kept.parent.mkdir(exist_ok=True)
        own.rename(kept)
        if n:  # never loaded or restored: said here, and listed by `spare`
            log.warning(
                "world %s: a second copy of the skill %s is kept at %s", world_id, own.name, kept
            )

    def spare(self, world_id: str) -> list[str]:
        """The second copies `_keep` left in the archive folder, as `<name>.<n>`: kept, never
        loaded, never restored. Named so the operator can find them without the log."""
        kept = self.archive_dir(world_id)
        return sorted(p.name for p in kept.glob("*.[0-9]*") if not SKILL_NAME.fullmatch(p.name))

    def _aside(self, world_id: str, path: Path) -> None:
        """Move what is in a marker's way beside it as `.<name>.<n>`, a name no pack has: never
        removed."""
        aside = next(
            a for n in range(1, 10_000) if not (a := path.with_name(f".{path.name}.{n}")).exists()
        )
        path.rename(aside)
        log.warning("world %s: %s was in the way of a marker, now %s", world_id, path, aside)

    def marks(self, world_id: str) -> Path:
        """The world's marker folder: one link per pack it pins, `<pack>` to the pinned install,
        whichever of the pack's skills the world loads. What may read a pinned pack reads the
        pin here (Swarm does, knowing nothing of Learning)."""
        return self.data_dir / "worlds" / world_id / PACKS

    def _mark(self, world_id: str) -> None:
        pinned = {
            pack: folder.resolve()
            for pack, version in self.pins(world_id).items()
            if (folder := self.packs.folder(pack, version)).is_dir()
        }
        marks = self.marks(world_id)
        if not (pinned or marks.is_dir()):
            return
        if not marks.is_dir() and (marks.exists() or marks.is_symlink()):
            self._aside(world_id, marks)  # a file where the folder goes would fail every sync
        marks.mkdir(exist_ok=True)
        for link in marks.iterdir():
            if link.is_symlink() and pinned.get(link.name) != link.resolve():
                link.unlink()
        for pack, folder in pinned.items():
            mark = marks / pack
            if not mark.is_symlink() and mark.exists():
                # Not ours: a folder or file made by hand where the marker goes would leave the
                # pinned pack unreadable.
                self._aside(world_id, mark)
            if not mark.is_symlink():
                mark.symlink_to(folder, target_is_directory=True)

    def read(self, world_id: str, name: str) -> str | None:
        path = self.world_dir(world_id) / name / SKILL_FILE
        return path.read_text() if path.is_file() else None

    def write(self, world_id: str, name: str, content: str) -> Path:
        """Write the world's own SKILL.md, replacing a link to a shared skill. Raises PackSkill
        for a skill a pinned Skill Pack owns, loaded or archived: nothing is written."""
        self.refuse_pack(world_id, name)
        folder = self.world_dir(world_id) / name
        if folder.is_symlink():
            folder.unlink()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / SKILL_FILE
        path.write_text(content if content.endswith("\n") else content + "\n")
        return path

    def refuse_pack(self, world_id: str, name: str) -> None:
        """Raise PackSkill when a pinned Skill Pack owns the skill."""
        if pack := self.pack_of(world_id, name):
            raise PackSkill(
                f"{name} is a skill of the Skill Pack {pack}: a World cannot edit or shadow it."
                " Take the change to the pack's own repo, then pin its next release."
            )

    def remove(self, world_id: str, name: str) -> None:
        """Remove the world's own skill; a shared one of that name applies again on sync."""
        folder = self.world_dir(world_id) / name
        if folder.is_symlink():
            folder.unlink()
        elif folder.is_dir():
            shutil.rmtree(folder)

    def list_archived(self, world_id: str, archived: Collection[str]) -> list[Skill]:
        """The `archived` skills still on disk: a pinned pack's, else the world's own kept
        aside, else the shared one."""
        packed = self.pack_skills(world_id)
        out = []
        for name in sorted(archived):
            own = self.archive_dir(world_id) / name / SKILL_FILE
            shared = self.shared / name / SKILL_FILE
            if name in packed:
                out.append(self._skill(packed[name][0] / SKILL_FILE, "pack", packed[name][1]))
            elif own.is_file():
                out.append(self._skill(own, "world"))
            elif shared.is_file():
                out.append(self._skill(shared, "shared"))
        return out

    def list_set_aside(self, world_id: str, archived: Collection[str]) -> list[Skill]:
        """The world's own skills a pinned pack's skill of the same name set aside: kept on disk,
        not loaded, each naming the pack. An `archived` name is listed as archived instead."""
        out = []
        for name, (_folder, pack) in sorted(self.pack_skills(world_id).items()):
            own = self.archive_dir(world_id) / name / SKILL_FILE
            if name not in archived and own.is_file():
                out.append(self._skill(own, "world", set_aside_by=pack))
        return out

    def list(self, world_id: str, archived: Collection[str]) -> list[Skill]:
        """Every skill the world's agents load, by name: its own, and the pinned packs' and the
        shared ones linked in."""
        self.sync(world_id, archived)
        packed = self.pack_skills(world_id)
        out = []
        for path in sorted(self.world_dir(world_id).glob(f"*/{SKILL_FILE}")):
            if not path.is_file():
                continue
            name = path.parent.name
            if not path.parent.is_symlink():
                out.append(self._skill(path, "world"))
            elif name in packed and path.parent.resolve() == packed[name][0].resolve():
                out.append(self._skill(path, "pack", packed[name][1]))
            else:
                out.append(self._skill(path, "shared"))
        return out

    def _skill(
        self, path: Path, source: Source, pack: str | None = None, set_aside_by: str | None = None
    ) -> Skill:
        content = path.read_text()
        return Skill(
            path.parent.name,
            frontmatter(content).get("description", ""),
            source,
            str(path.relative_to(self.data_dir)),
            content,
            pack=pack,
            set_aside_by=set_aside_by,
        )
