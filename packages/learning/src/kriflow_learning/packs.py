"""Skill Packs: pinned releases of skills kept outside Kriflow, installed once under
`<data>/skill-packs/<pack>/<version>/` and loaded by the Worlds that pin them.

An install is a git repo's tree at a tag, whole and unchanged, so a skill's relative references
to its own files and to the pack's shared files keep working. Kriflow treats the tree as opaque:
a pack's skills are every `skills/<name>/SKILL.md` found in it, at any depth, and nothing else in
it is read. Versions sit side by side; an installed version is never written again.
"""

import base64
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

PACKS = "skill-packs"
SKILL_FILE = "SKILL.md"
PACK_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
"""A tag as a folder name: never an option, never a path."""
GIT_SECONDS = 300


class PackError(ValueError):
    """Why a Skill Pack did not install."""


@dataclass(frozen=True)
class SkillPack:
    """One installed version of a Skill Pack and the names of the skills found in it."""

    name: str
    version: str
    skills: list[str]


def git_env(source: str, token: str | None) -> dict[str, str]:
    """git's environment for a clone: none of the operator's git config, no prompt, an empty
    HOME, only https and local paths. `token` (a private repo's access token) reaches git here
    and nowhere else, as a basic-auth header for the source's host only: never on a command
    line, never written to disk."""
    env = {"PATH": os.environ.get("PATH", ""), "LANG": "C", "GIT_TERMINAL_PROMPT": "0"}
    env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    env |= {"GIT_ALLOW_PROTOCOL": "https:file"}
    url = urlsplit(source)
    if token and url.scheme == "https":
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.https://{url.netloc}/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }
    return env


def _git(env: dict[str, str], *args: str) -> str:
    with tempfile.TemporaryDirectory() as home:
        try:
            done = subprocess.run(
                ["git", "-c", f"core.hooksPath={os.devnull}", *args],
                env={**env, "HOME": home},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=GIT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PackError(f"git did not run: {exc}") from exc
    if done.returncode != 0:
        raise PackError(f"git {args[0]} failed: {done.stderr.strip()[-600:]}")
    return done.stdout.strip()


def _source(source: str) -> str:
    """The clone source: an https URL with no credentials in it, or an existing local folder."""
    url = urlsplit(source)
    if url.scheme == "https":
        if url.username or url.password:
            raise PackError("no credentials in the URL: pass the token apart (README, Skill Packs)")
        return source
    if url.scheme or not Path(source).is_absolute() or not Path(source).is_dir():
        raise PackError(f"a pack installs from an https git URL or an absolute folder: {source}")
    return source


def find_skills(tree: Path) -> dict[str, list[Path]]:
    """Every skill folder in a pack's tree by name: the parents of `skills/<name>/SKILL.md`."""
    # ponytail: walks the whole tree on each call; write an index beside the install if a pack
    # ever grows past a few thousand files.
    found: dict[str, list[Path]] = {}
    for path in sorted(tree.rglob(f"skills/*/{SKILL_FILE}")):
        if path.is_file():
            found.setdefault(path.parent.name, []).append(path.parent)
    return found


def _check(tree: Path) -> None:
    """Raise PackError for two skills with one name, or a link that leaves the tree: a reader
    allowed the pack's folder must never follow one out of it."""
    root = tree.resolve()
    for folder, dirs, files in os.walk(tree):
        for name in [*dirs, *files]:
            path = Path(folder) / name
            if not path.is_symlink():
                continue
            inside = not os.path.isabs(os.readlink(path)) and path.resolve().is_relative_to(root)
            if not inside:
                raise PackError(f"{path.relative_to(tree)} is a link out of the pack")
    for name, folders in find_skills(tree).items():
        if len(folders) > 1:
            where = ", ".join(str(f.relative_to(tree)) for f in folders)
            raise PackError(f"two skills named {name} in one pack: {where}")


class SkillPacks:
    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir / PACKS

    def folder(self, name: str, version: str) -> Path:
        return self.root / name / version

    def install(
        self, source: str, tag: str, name: str | None = None, token: str | None = None
    ) -> SkillPack:
        """Install the pack at `source` (an https git URL or a local repo's folder) at the tag
        `tag`, as `name` (the repo's name when left out). Raises PackError, leaving nothing
        behind, for a tag the repo lacks (a branch is not a release), a version installed
        already, two skills with one name or a link out of the pack."""
        if not VERSION.fullmatch(tag):
            raise PackError(f"not a tag: {tag!r}")
        url = _source(source)
        name = name or Path(urlsplit(url).path).name.removesuffix(".git").lower()
        if not PACK_NAME.fullmatch(name):
            raise PackError(f"not a pack name: {name!r} (lowercase letters, digits, . _ -)")
        final = self.folder(name, tag)
        if final.exists():
            raise PackError(f"{name} {tag} is already installed")
        self.root.mkdir(parents=True, exist_ok=True)
        env = git_env(url, token)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".incoming-") as temp:
            tree = Path(temp) / "tree"
            clone = ["clone", "--quiet", "--depth", "1", "--no-recurse-submodules", "--template="]
            try:
                _git(env, *clone, "--branch", tag, "--", url, str(tree))
            except PackError as exc:
                if "Remote branch" in str(exc):  # git's words for no such tag or branch
                    raise PackError(f"{source} has no tag {tag}") from exc
                raise
            try:
                _git(env, "-C", str(tree), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}")
            except PackError as exc:  # a branch of that name: not a release
                raise PackError(f"{source} has no tag {tag}") from exc
            shutil.rmtree(tree / ".git")  # the release's tree, not its history or its remote
            _check(tree)
            final.parent.mkdir(exist_ok=True)
            tree.rename(final)
        return SkillPack(name, tag, sorted(find_skills(final)))

    def get(self, name: str, version: str) -> SkillPack | None:
        if not (PACK_NAME.fullmatch(name) and VERSION.fullmatch(version)):
            return None
        folder = self.folder(name, version)
        return SkillPack(name, version, sorted(find_skills(folder))) if folder.is_dir() else None

    def installed(self) -> list[SkillPack]:
        """Every installed version, by pack and version. No packs folder yet means none."""
        found = [
            (p.parent.name, p.name)
            for p in self.root.glob("*/*")
            if p.is_dir() and not p.parent.name.startswith(".")
        ]
        return [pack for n, v in sorted(found) if (pack := self.get(n, v)) is not None]

    def skills(self, name: str, version: str) -> dict[str, Path]:
        """The version's skill folders by skill name; none when it is not installed."""
        folder = self.folder(name, version)
        return {n: folders[0] for n, folders in find_skills(folder).items()}
