"""Skill Packs: pinned releases of skills kept outside Kriflow, installed once under
`<data>/skill-packs/<pack>/<version>/` and loaded by the Worlds that pin them.

An install is a git repo's tree at a tag, whole and unchanged, so a skill's relative references
to its own files and to the pack's shared files keep working. Kriflow reads two things in the
tree and no more: where its skills are, every `skills/<name>/SKILL.md` at any depth, and the ids
in the one list of requests a World's table names (`requests`). All else in it is opaque.
Versions sit side by side; an installed version is never written again, and the commit its tag
pointed at is kept beside it, in `<pack>/.<version>.json`, never in the tree.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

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
    commit: str | None = None
    """The commit the tag pointed at when it was installed; None for an install made before
    this was recorded."""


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


def request_ids(listed: object) -> list[str]:
    """The request ids in a pack's machine-readable list, read as data and nothing more: the
    list is the document itself or, in a mapping, its `requests`, and a request is a string or
    a mapping whose `id`, `name` or `request` is one. Any other list in the file is not read
    (a list under another key is named by the table: `SkillPacks.requests`)."""
    if isinstance(listed, dict):
        listed = listed.get("requests")
    found = []
    for item in listed if isinstance(listed, list) else ():
        if isinstance(item, dict):
            item = next((item[k] for k in ("id", "name", "request") if k in item), None)
        if isinstance(item, str):
            found.append(item)
    return found


def _check(tree: Path) -> None:
    """Raise PackError for two skills with one name, or a link that leaves the tree: a reader
    allowed the pack's folder must never follow one out of it. `tree` is named as the install
    will be, so a link resolves here as it will there."""
    root = tree.resolve()
    for folder, dirs, files in os.walk(tree):
        for name in [*dirs, *files]:
            path = Path(folder) / name
            if not path.is_symlink():
                continue
            try:
                inside = not os.path.isabs(os.readlink(path)) and path.resolve().is_relative_to(
                    root
                )
            except (OSError, RuntimeError):  # a loop of links leads nowhere in the pack
                inside = False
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
        env = git_env(url, token)
        if final.exists():
            raise PackError(self._installed_already(name, tag, env, url))
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".incoming-") as temp:
            # Named as the install will be: `_check` resolves links here as they will resolve
            # there, so `../<this name>/x` is no way into a sibling version.
            tree = Path(temp) / tag
            clone = ["clone", "--quiet", "--depth", "1", "--no-recurse-submodules", "--template="]
            try:
                _git(env, *clone, "--branch", tag, "--", url, str(tree))
            except PackError as exc:
                if "Remote branch" in str(exc):  # git's words for no such tag or branch
                    raise PackError(f"{source} has no tag {tag}") from exc
                raise
            try:
                ref = f"refs/tags/{tag}^{{commit}}"
                commit = _git(env, "-C", str(tree), "rev-parse", "--verify", "--quiet", ref)
            except PackError as exc:  # a branch of that name: not a release
                raise PackError(f"{source} has no tag {tag}") from exc
            shutil.rmtree(tree / ".git")  # the release's tree, not its history or its remote
            _check(tree)
            final.parent.mkdir(exist_ok=True)
            tree.rename(final)
        self._record(name, tag).write_text(json.dumps({"commit": commit}) + "\n")
        return self.get(name, tag) or SkillPack(name, tag, [], commit)

    def _record(self, name: str, version: str) -> Path:
        """Where the install's commit is kept: beside the tree, a name no version can have."""
        return self.root / name / f".{version}.json"

    def _installed_already(self, name: str, tag: str, env: dict[str, str], url: str) -> str:
        """Why the version does not install twice, saying plainly when the source's tag no
        longer points at the commit installed. A source that cannot be asked says only that."""
        said = f"{name} {tag} is already installed"
        have = pack.commit if (pack := self.get(name, tag)) else None
        if not have:
            return said
        try:
            listed = _git(env, "ls-remote", "--tags", "--", url, f"refs/tags/{tag}*")
        except PackError:
            return f"{said}, at commit {have[:12]}"
        refs = {ref: sha for sha, _, ref in (line.partition("\t") for line in listed.splitlines())}
        now = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")  # peeled first
        if now is None:
            return f"{said}, at commit {have[:12]}"
        if now == have:
            return f"{said}, at commit {have[:12]}, where the tag still points"
        return (
            f"{said}, at commit {have[:12]}, and the tag was moved: it now points at {now[:12]}."
            " An installed version is never rewritten: uninstall it and install the tag again to"
            " take the moved one, or ask the pack for a new tag."
        )

    def uninstall(self, name: str, version: str) -> SkillPack:
        """Remove one installed version. Raises KeyError when it is not installed. Whether a
        World still pins it is the caller's to check (Learning.uninstall_pack)."""
        pack = self.get(name, version)
        if pack is None:
            raise KeyError(f"{name} {version} is not installed")
        shutil.rmtree(self.folder(name, version))
        self._record(name, version).unlink(missing_ok=True)
        if not any(self.folder(name, version).parent.iterdir()):
            self.folder(name, version).parent.rmdir()
        return pack

    def get(self, name: str, version: str) -> SkillPack | None:
        if not (PACK_NAME.fullmatch(name) and VERSION.fullmatch(version)):
            return None
        folder = self.folder(name, version)
        if not folder.is_dir():
            return None
        try:
            commit = json.loads(self._record(name, version).read_text()).get("commit")
        except (OSError, ValueError, AttributeError):
            commit = None
        return SkillPack(name, version, sorted(find_skills(folder)), commit)

    def requests(self, name: str, version: str, file: str) -> list[str] | None:
        """The request ids the version's machine-readable list `file` (JSON or YAML, a path in
        the install) names; None when the version or the file is not there, leaves the install
        or does not parse. `file` may end in `#<key>`: the list is then the document's top-level
        `<key>` and nothing else, and None when the document has no list there."""
        file, _, key = file.partition("#")
        folder = self.folder(name, version).resolve()
        path = (folder / file).resolve()
        if not (path.is_relative_to(folder) and path.is_file()):
            return None
        try:
            listed = yaml.safe_load(path.read_text())
        except (OSError, ValueError, yaml.YAMLError):
            return None
        if key:
            listed = listed.get(key) if isinstance(listed, dict) else None
            if not isinstance(listed, list):
                return None
        return request_ids(listed)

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
