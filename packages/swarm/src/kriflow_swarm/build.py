"""The one kind of coding session Kriflow runs: a Build Session (ADR 0018), which a connector
package requests in its Manifest, supplying the system prompt, the brief, the starter files and the
network domains; the core knows nothing of what it builds.

Swarm agents have no shell. A build session does, inside its build folder only: the Agent SDK's OS
sandbox (Seatbelt on macOS, bubblewrap on Linux) runs every Bash command with no way out
(`allowUnsandboxedCommands: false`, `failIfUnavailable`), writes limited to the build folder, the
npm cache, the pnpm store, a uv cache, a Bun cache and a temp folder of its own, reads of the data
directory and of the Claude Code config folder (every session's transcripts and tool-results, the
login) denied except those, the stage's own world (its read-only `assets/` included), the Skill
Packs that world pins (`packs`, read-only, scripts included) and the install of the package it
renders with (`installs`, read-only, its programs runnable), and network limited to the domains the
package declares (`permissions.network`). The PreToolUse hooks enforce the same path rules on the
file tools, so a sandbox that is off or misconfigured still cannot write outside the folder or read
the data directory's `.env`; for Bash they refuse an unsandboxed command and, as a tripwire, one
that names the data directory or a `.env` file. The environment carries no connector keys: the
composition root blanks them, and the sandbox unsets them and the model credentials for every
command.
"""

import fnmatch
import os
import re
import shutil
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from kriflow_swarm.model import AgentRole
from kriflow_swarm.ports import Storage

TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep"]
MODEL_CREDENTIALS = ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"]
"""The CLI needs these to reach the model; its Bash commands do not."""
WRITES = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path"}
READS = {"Read": "file_path", "Glob": "path", "Grep": "path"}
_ENV = re.compile(r"(?<![\w.-])\.env(?![\w.-])")
_CLIMBS = "\0"
"""Left in a Bash command where a path starting at a readable folder leaves it."""
_TAIL = r"""(?![\w.+-])([^\s|;&)<>:]*)"""
"""After a readable folder's name in a Bash command: the name ends there (`v1` is not in `v1.1`
or `v10`), and the rest of its path runs to a space or the shell's punctuation, quotes kept."""
_SPELLED = re.compile(r"""['"\\]""")
_HOP = re.compile(r"(?<![\w.^~])\.\.(?![\w.])")
"""A `..` standing alone in a Bash command, as a path's hop does; `HEAD~2..HEAD` has none."""


def _leaves(folder: Path, tail: str, command: str, roots: Sequence[Path]) -> bool:
    """Whether `folder` + `tail`, as a Bash command spells it, is a path out of every root.
    Resolved on disk with quotes and backslashes dropped, so `..`, a link on the way (the world's
    marker link to a pinned Skill Pack) and a hop spelled `"../x"` or `.\\.` all count. A tail
    the shell puts together cannot be read, so it leaves: braces around a `..`, a glob that can
    match `..` (`.?`, `.*`), and a `$` or a backtick when the command has a hop to put in."""
    plain = _SPELLED.sub("", tail).rstrip("`")
    globbed = any(
        s.startswith(".") and set("*?[") & set(s) and fnmatch.fnmatchcase("..", s)
        for s in plain.split("/")
    )
    built = set("$`") & set(tail.rstrip("`")) and _HOP.search(command)
    if ("{" in tail and ".." in tail) or globbed or built:
        return True
    try:
        target = Path(str(folder) + plain).resolve()
    except (OSError, RuntimeError, ValueError):  # a link loop, a name too long
        return True
    return not any(target.is_relative_to(r) for r in roots)


SKILLS = "skills"
"""The data folder's shared skills, which a world's skills folder links into."""
PACKS = "skill-packs"
"""The data folder's Skill Pack installs, one folder per pack and version."""
ASSET_FOLDER_LIMIT = 50
"""An asset subfolder holding more files than this is one line in the prompt."""
ROLE: AgentRole = "worker"
AGENT = "builder"
MAX_TURNS = 80
MINUTES: float | None = None
"""A build stage's defaults; its params `max_turns` and `minutes` override them. No time
limit by default: the run's Budget and `max_turns` bound a session."""
CONTINUE = (
    "You were interrupted (the run was paused, or Kriflow restarted). Your build folder is as you"
    " left it. Carry on from where you stopped and finish the task."
)
"""The prompt of a session that continues the builder's stored session; it has the brief."""


def refused(connector: str, cause: str) -> str:
    """The turn a builder gets when `connector`, called on its build, refused it with a cause it
    can fix (issue 651): told once, then the connector is called again."""
    return (
        f"{connector} refused your build when Kriflow called it: {cause}. Fix what it names in"
        f" your build folder, then end your turn; Kriflow calls {connector} again once, and a"
        " second refusal fails the stage."
    )


def readable(build: Path, world_folder: Path) -> list[Path]:
    """What the session may read besides its own folder: the world's assets and the run's other
    stage folders (the script, the narration takes, the decisions). Never a folder that holds the
    build folder: bubblewrap mounts a read-only path over the writable build folder inside it,
    and the sandbox then cannot start, so every command fails. The build folder itself is in
    `allowRead` too (`sandbox`): Seatbelt no longer lets its write imply read (issue 332), and
    bubblewrap keeps it writable."""
    stage = build.parent
    run = stage.parent
    others = sorted(d for d in run.iterdir() if d.is_dir() and d != stage) if run.is_dir() else []
    assets = world_folder / "assets"
    return ([assets] if assets.is_dir() else []) + others


def packs(world_folder: Path, data_dir: Path) -> list[Path]:
    """The installs of the Skill Packs the world pins, read off its `skill-packs` folder:
    Learning leaves one marker link per pinned pack there, to `<data>/skill-packs/<pack>/
    <version>/`, whichever of the pack's skills the world loads. The whole install is the answer,
    so a skill's reference files and the pack's shared files and scripts come with it. Resolved,
    and only a link named as its pack, to a version's folder itself, counts; no packs folder or
    no marker gives none."""
    root = (data_dir / PACKS).resolve()
    marks = world_folder / PACKS
    found = set()
    for link in marks.iterdir() if marks.is_dir() else ():
        target = link.resolve()
        named = link.name == target.parent.name  # one marker a pack: another name is not ours
        if link.is_symlink() and target.is_dir() and target.parent.parent == root and named:
            found.add(target)
    return sorted(found)


_RUNTIME = os.environ.get("XDG_RUNTIME_DIR") if sys.platform == "linux" else None
PNPM_LOCKS = Path(_RUNTIME or "/tmp") / f"pnpm-store-operation-locks-{os.getuid()}"
"""Where pnpm locks its store while it writes to it, a path no setting moves (on Linux under
XDG_RUNTIME_DIR when that is set): writable in the session, and made before it, since bubblewrap
cannot bind a folder that is not there."""


def pnpm_env(store: Path) -> dict[str, str]:
    """What points the session's pnpm at the one shared store: with the global virtual store a
    build's node_modules holds links into it rather than copies, so builds share one copy of each
    package. Links, not hardlinks: the sandbox mounts the build folder and the store apart, and a
    hardlink cannot cross mounts."""
    return {
        "pnpm_config_store_dir": str(store),
        "pnpm_config_enable_global_virtual_store": "true",
        "pnpm_config_cache_dir": str(store / "cache"),
        "pnpm_config_state_dir": str(store / "state"),
        # packages' build scripts stay skipped, as `npm ci --ignore-scripts`, without failing
        "pnpm_config_strict_dep_builds": "false",
    }


def sandbox(
    build: Path,
    world_folder: Path,
    data_dir: Path,
    cache: Path,
    secrets: list[str],
    domains: Sequence[str] = (),
    store: Path | None = None,
    uv: Path | None = None,
    bun: Path | None = None,
) -> dict[str, Any]:
    """The session's SandboxSettings. `secrets` are the connector key names to unset, `domains`
    the only hosts its Bash may reach (the package's `permissions.network`), `store` the shared
    pnpm store (`pnpm_env`), `uv` the cache `uv run` writes a script's dependencies to
    (`UV_CACHE_DIR`) and `bun` Bun's install cache (`BUN_INSTALL_CACHE_DIR`): the sessions'
    own, never the ones package installs trust. The installs a
    session may read come from `lend`, which `Swarm.build` applies, so the two never drift."""
    build, world_folder, data_dir, cache = (
        p.resolve() for p in (build, world_folder, data_dir, cache)
    )
    shared = [str(cache), *([str(store.resolve()), str(PNPM_LOCKS.resolve())] if store else [])]
    shared += [str(p.resolve()) for p in (uv, bun) if p]
    return {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "network": {"allowedDomains": list(domains)},
        "filesystem": {
            "allowWrite": [str(build), *shared],
            "denyRead": [str(data_dir)],
            "allowRead": [
                str(build),
                *shared,
                *map(str, readable(build, world_folder)),
                *map(str, packs(world_folder, data_dir)),  # read-only: never in allowWrite
            ],
        },
        "credentials": {
            "envVars": [{"name": n, "mode": "deny"} for n in [*secrets, *MODEL_CREDENTIALS]]
        },
    }


CONFIG = "CLAUDE_CONFIG_DIR"
SNAPSHOTS = "shell-snapshots"
"""In the config folder: the login shell's snapshot each Bash command sources first."""


def config(env: Mapping[str, str] | None = None) -> Path:
    """The Claude Code config folder of a session given `env`: its CLAUDE_CONFIG_DIR, else the
    one this process has (the SDK hands the session this process's environment under `env`),
    else `~/.claude`."""
    named = (env or {}).get(CONFIG) or os.environ.get(CONFIG) or "~/.claude"
    return Path(named).expanduser().resolve()


def lend(
    settings: dict[str, Any],
    installs: Sequence[Path],
    own: Sequence[Path] = (),
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """`settings` (from `sandbox`) with `installs` readable too, never writable: package
    installs the session may read and run programs from; `own` (its temp folder) readable
    and writable; and `config_dir` (`config()` when None), the session's Claude Code config
    folder, denied: every session's transcripts and tool-results, other Worlds' too, and the
    login are there. The session reads its own tool-results with the Read tool (`refusal`).
    Only the shell snapshots stay readable, which every Bash command sources first."""
    fs = settings["filesystem"]
    home = (config_dir or config()).resolve()
    mine = [str(p.resolve()) for p in own]
    read = [*fs["allowRead"], *(str(p.resolve()) for p in installs), *mine]
    read.append(str(home / SNAPSHOTS))
    write = [*fs["allowWrite"], *mine]
    return {
        **settings,
        "filesystem": {
            **fs,
            "allowWrite": list(dict.fromkeys(write)),
            "allowRead": list(dict.fromkeys(read)),
            "denyRead": list(dict.fromkeys([*fs["denyRead"], str(home)])),
        },
    }


TMP = "CLAUDE_CODE_TMPDIR"
"""Where the CLI keeps its temp files; its sandbox sets Bash's TMPDIR to it, so a session given
a folder of its own here no longer shares `/tmp/claude` with every session on the host."""


TMP_DAYS = 7
"""How long a session's temp folder may sit untouched before another build removes it."""


def sweep(folder: Path, keep: Path, days: float = TMP_DAYS) -> None:
    """Remove the temp folders in `folder`, but `keep`, untouched for `days`: a visit paused,
    failed or cut short keeps its own for when it goes on, and one that never does leaves it."""
    # ponytail: the folder's own mtime, which a file made at its top moves; a session writing only
    # deeper for a week loses it, read each file's time if that ever happens
    cutoff = time.time() - days * 86400
    for old in folder.iterdir() if folder.is_dir() else ():
        if old != keep and old.is_dir() and old.stat().st_mtime < cutoff:
            shutil.rmtree(old, ignore_errors=True)


def _results(path: str, cwd: Path, session: str | None, config_dir: Path) -> bool:
    """Whether `path` is in the session's own tool-results folder, where Claude Code keeps a
    tool result too long for the conversation: `<config>/projects/<cwd's name>/<session>/
    tool-results/`. Matched by the session id rather than the CLI's name for the cwd, which it
    hashes when long."""
    if not session or not path:
        return False
    config = config_dir.resolve()
    target = Path(path).expanduser()
    target = (target if target.is_absolute() else cwd / target).resolve()
    if not target.is_relative_to(config / "projects"):
        return False
    parts = target.relative_to(config / "projects").parts
    return len(parts) >= 3 and parts[1:3] == (session, "tool-results")


def _within(path: str, cwd: Path, *roots: Path) -> bool:
    """Resolved, so `..` and a symlink pointing out count as outside. No path is outside."""
    if not path:
        return False
    target = Path(path).expanduser()
    target = (target if target.is_absolute() else cwd / target).resolve()
    return any(target.is_relative_to(r) for r in roots)


def refusal(
    tool: str,
    input: dict[str, Any],
    build: Path,
    world_folder: Path,
    data_dir: Path,
    installs: Sequence[Path] = (),
    own: Sequence[Path] = (),
    session: str | None = None,
    config_dir: Path | None = None,
) -> str | None:
    """Why the build session may not make this call, by the path rules; None allows it.
    `installs` are readable as the pinned Skill Packs are (`sandbox`); `own` folders (its temp
    folder) and the `session`'s own tool-results folder, in `config_dir` (`config()` when None),
    are readable too.
    A Glob or Grep pattern is not resolved through links below its `path`: the CLI's Glob and
    Grep run its ripgrep without `--follow`, which lists and searches no symlink (checked on
    the bundled 2.1.310), so a link the session makes to another World shows nothing.
    The Bash check is a tripwire on the command's text; the sandbox is the wall. It reads reads
    only, and only paths spelled in the command: a write into a readable folder, or a path a
    variable or a script puts together, is the sandbox's to deny."""
    build, world_folder, data_dir = build.resolve(), world_folder.resolve(), data_dir.resolve()
    pinned = [*packs(world_folder, data_dir), *(p.resolve() for p in installs)]
    pinned += [p.resolve() for p in own]
    home = (config_dir or config()).resolve()
    if tool in WRITES:
        if not _within(str(input.get(WRITES[tool]) or ""), build, build):
            return f"{tool} is limited to the build folder {build}."
    elif tool in READS:
        path = str(input.get(READS[tool]) or build)
        pattern = str(input.get("pattern") or "") if tool == "Glob" else ""
        roots = (build, world_folder, data_dir / SKILLS, *pinned)
        climbs = pattern.startswith(("/", "~")) or ".." in Path(pattern).parts
        mine = _results(path, build, session, home)
        if not (_within(path, build, *roots) or mine) or climbs:
            return (
                f"{tool} is limited to the build folder, this world's folder, the Skill Packs"
                " it pins, the install it renders with, its temp folder and its own"
                " tool-results."
            )
        if _ENV.search(path):
            return "A .env file is never readable here."
    elif tool == "Bash":
        if input.get("dangerouslyDisableSandbox"):
            return "Bash runs only inside the sandbox."
        # A backslash and a newline join two lines: gone, as the shell reads them.
        command = str(input.get("command") or "").replace("\\\n", "")
        # Inside the data directory, but readable: gone from the text read on below, with the
        # rest of its path, unless that path leaves what is readable.
        roots = (build, world_folder, data_dir / SKILLS, *pinned)

        def seen(match: re.Match[str], folder: Path) -> str:
            tail = match.group(1)
            return _CLIMBS if _leaves(folder, tail, command, roots) else tail

        for folder in (build, world_folder, *pinned):
            named = re.escape(str(folder)) + _TAIL
            command = re.sub(named, lambda m, f=folder: seen(m, f), command)
        if _CLIMBS in command:
            return "Bash may not leave a readable folder, by `..` or by a link."
        names = set()
        for denied in (data_dir, home):
            names.add(str(denied))
            if denied.is_relative_to(Path.home()):
                names.add(f"~/{denied.relative_to(Path.home())}")
        if any(n in command for n in names) or _ENV.search(command):
            return "Bash may not name the data directory, the Claude Code config or a .env file."
    return None


def collapse(world_folder: Path, names: Sequence[str]) -> list[str]:
    """The world's assets (`names` relative to its folder) as prompt lines: each file, except
    that a top asset subfolder holding over ASSET_FOLDER_LIMIT files is one line,
    `folder/ (N files)`."""
    top = Counter(Path(n).parts[1] for n in names if len(Path(n).parts) > 2)
    big = {f for f, n in top.items() if n > ASSET_FOLDER_LIMIT}
    lines = [
        str(world_folder / n)
        for n in names
        if len(Path(n).parts) <= 2 or Path(n).parts[1] not in big
    ]
    return lines + [f"{world_folder / 'assets' / f}/ ({top[f]} files)" for f in sorted(big)]


def prompt(
    task: str,
    brief: str,
    decisions: list[str],
    inputs: Sequence[Path] = (),
    assets: Sequence[Path | str] = (),
    packs: Sequence[str] = (),
    installs: Mapping[str, Path] | None = None,
) -> str:
    """The package's `task` for this stage, then what the core adds to every Build Session:
    the stage's other input files, the world's assets, the run's decisions, `packs` (lines
    generated about the Skill Packs the world pins, given whole), a line for each of the
    `installs` it may read and run (package name to folder), and the operator's `brief`."""
    lines = [
        task,
        f"The stage's other inputs, also yours to read: {', '.join(map(str, inputs))}."
        if inputs
        else "",
        "The world's assets, read-only files the operator added (music beds, sound effects,"
        f" logos): {', '.join(map(str, assets))}."
        if assets
        else "",
        *decisions,
        *packs,
        *(
            f"The package {name} this build renders with is installed at {folder.resolve()}:"
            " yours to read, its programs yours to run, never to write."
            for name, folder in (installs or {}).items()
        ),
        f"The operator's brief: {brief}" if brief else "",
    ]
    return "\n".join(line for line in lines if line)


def last_lines(board: Storage, stage_id: str, n: int = 10) -> str:
    """The build agent's last log lines, for a failed stage's message."""
    entries = [e for e in board.list_log(stage_id) if e.agent == AGENT][-n:]
    return "\n".join(f"{e.kind}: {e.tool or ''} {e.detail}".strip() for e in entries)
