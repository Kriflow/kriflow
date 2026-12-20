"""The connector sandbox (ADR 0021): every connector process and install step runs inside
Anthropic's sandbox-runtime (Seatbelt on macOS; bubblewrap, socat and a seccomp filter on Linux),
the layer the Agent SDK puts a Build Session's Bash in (ADR 0018).

`Sandbox.wrap` turns a command into one that `sandbox/launcher.mjs` starts inside it, with:

- reads: everything but the data directory, the home folders and the temp folders, of which only
  its package folder, the runtimes, its own scratch folder and what `Grants.reads` names are left;
- writes: only its scratch folder (its HOME and TMPDIR) and what `Grants.writes` names;
- network: only `Grants.domains`, through sandbox-runtime's proxy; a bare `localhost` lets it bind
  and reach its own loopback servers (a render's browser talking to its bundle);
- devices: on Linux, with `Grants.gpu`, the GPU device files of the host the sandbox starts on
  (the launcher finds them there) and Unix sockets, which a GPU browser opens; the sandbox
  runner's socket stays out of reach, its folder denied to every process;
- Resources (ADR 0030): for each in `Grants.resources` (`gpu` with `Grants.gpu`) it writes the
  Resource's folder of Slot files, named by `SWARMIFY_RESOURCE_<NAME>` with its Slot count in
  `SWARMIFY_RESOURCE_<NAME>_SLOTS` (resources.py); `SWARMIFY_GPU_LOCK` names the gpu's first
  Slot, for packages from before Resources;
- environment: what the caller gives it, which for a connector is its own Setup values only, and
  no other process's (Linux's PID namespace; on macOS, launcher.mjs's Seatbelt rules).

Its last stderr lines land in `stderr.log` beside it (`STDERR`). Every attempt the sandbox blocks
lands in the launcher's `blocked.jsonl`, which `Confined.blocked`
reads: proxy denials everywhere, Seatbelt's file denials on macOS, and on Linux the reads and
writes `observe.py` sees. With `KRIFLOW_SANDBOX_RUNNER` set to a socket, the launcher runs in the
sandbox runner container instead (`runner.py`), so the API container keeps Docker's default
seccomp and AppArmor profiles (issue 109).
"""

import functools
import json
import os
import secrets
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from kriflow_connectors import resources
from kriflow_kernel.settings import both, setting

HERE = Path(__file__).parent
LAUNCHER = HERE.parents[1] / "sandbox" / "launcher.mjs"
OBSERVER = HERE / "observe.py"
SECCOMP = LAUNCHER.parent / "node_modules/@anthropic-ai/sandbox-runtime/vendor/seccomp"
"""sandbox-runtime's `apply-seccomp` helpers, which bubblewrap starts in the sandbox on Linux."""
RUNNER = "SANDBOX_RUNNER"
"""A setting (KRIFLOW_ or SWARMIFY_)."""
GPU_LOCK = "SWARMIFY_GPU_LOCK"
"""Names, to a process granted the GPU, the gpu Resource's first Slot file (`gpu/0.lock`): a
package from before Resources holds an exclusive `flock` on it around each process it runs on the
card. Kept for one release (ADR 0030)."""
REGISTRIES = {
    "uv": ["pypi.org", "files.pythonhosted.org"],
    "npm": ["registry.npmjs.org"],
    "bun": ["registry.npmjs.org"],
    "container": [],
}
"""What an install step reaches by its runtime (ADR 0026); a Manifest adds `install_network`."""
LOCAL = "localhost"
SHOWN = 20
"""Blocked attempts logged per process; more are counted, not listed."""
QUIET = ("/.CFUserTextEncoding", "/Library/Preferences/", "/C/com.apple.", "/T/xcrun_db")
QUIET += ("/var/cache/fontconfig/",)
"""What system libraries probe in every process that uses them: macOS's own and its developer
tools' shims (git, python3) the home folder's preferences and Apple's caches, fontconfig (a
browser's fonts) its system cache. Their denial says nothing."""
PROXIED_NODE = ((22, 21), (23,), (24, 5))
"""The Node versions that send a process's own connections through the sandbox's proxy when told
to (`NODE_USE_ENV_PROXY`): 22.21 up to 23, and 24.5 on. An older one dials every host itself,
which the sandbox refuses (`ENOTFOUND`, `EPERM`), so a Node install step or connector would fail."""
STDERR = "stderr.log"
"""The file in a process's scratch folder holding its last stderr lines (at most 50, the
launcher's), which the Agent SDK's CLI drops for an MCP server."""
KEEP_SECONDS = 24 * 3600
"""How long a process's scratch folder outlives it, as a long job may still use it."""


class SandboxUnavailable(OSError):
    """The sandbox cannot start here: no Node, or the launcher's dependencies not installed."""


@dataclass
class Grants:
    """What one process may use besides its package folder."""

    reads: list[Path] = field(default_factory=list)
    writes: list[Path] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    gpu: bool = False
    """The host's GPU (Manifest `permissions.gpu`): a browser rendering 3D on it, not in
    software. Implies the `gpu` Resource."""
    resources: list[str] = field(default_factory=list)
    """The Resources its processes take Slots of (Manifest `permissions.resources`)."""
    env: dict[str, str] = field(default_factory=dict)
    """Variables the core sets for it, as its run identity (`SWARMIFY_RUN_ID`)."""


def domain(url: str) -> str | None:
    """A URL's host and port as a network permission, as `kokoro:8880`; None for no host."""
    parts = urlsplit(url.strip())
    if not parts.hostname:
        return None
    return f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname


@dataclass
class Confined:
    """A command wrapped to run in the sandbox, and where its blocked attempts land."""

    argv: list[str]
    folder: Path
    cwd: Path
    read: int = 0

    def blocked(self) -> list[str]:
        """The attempts blocked since the last call, each once, as `read /path` or
        `deny network-outbound example.com:443 (...)`; the noise a runtime makes probing what
        it may not use (sysctls, Mach services, its own caches) left out."""
        file = self.folder / "blocked.jsonl"
        try:
            lines = file.read_text().splitlines()
        except FileNotFoundError:
            return []
        new, self.read = lines[self.read :], len(lines)
        out: list[str] = []
        for raw in new:
            try:
                line = str(json.loads(raw)["line"])
            except (ValueError, KeyError, TypeError):
                continue
            said = _said(line)
            if said and said not in out:
                out.append(said)
        if len(out) > SHOWN:
            out = [*out[:SHOWN], f"and {len(out) - SHOWN} more"]
        return out


@functools.cache
def _version(node: str) -> tuple[int, ...]:
    """The version of the Node at `node`, as (22, 23, 4); () when it does not say."""
    try:
        said = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30)
        return tuple(int(n) for n in said.stdout.strip().removeprefix("v").split("."))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ()


def _said(line: str) -> str | None:
    """One blocked attempt in words, or None for one not worth a person's attention."""
    if line.startswith(("read ", "write ", "connect ")):  # observe.py, on Linux
        return None if any(q in line for q in QUIET) else line
    if line.startswith("deny network-outbound "):  # the proxy
        return "connect " + line.removeprefix("deny network-outbound ")
    # Seatbelt: `Python(123) deny(1) file-read-data /path`
    _, _, rest = line.partition(" deny(1) ")
    op, _, target = rest.partition(" ")
    if any(q in target for q in QUIET):
        return None
    if op == "file-read-data" and target.startswith("/"):
        return f"read {target}"
    if op.startswith("file-write") and target.startswith("/"):
        return f"write {target}"
    if op == "network-outbound" and target.startswith("remote:"):  # past the proxy
        return f"connect {target.removeprefix('remote:')}"
    if op == "sysctl-read" and target.startswith("kern.procargs"):  # `kern.procargs2.<pid>`
        return f"read the environment of process {target.rpartition('.')[2]}"
    return None


def _around(reads: list[Path], writes: list[Path]) -> list[Path]:
    """`reads` with each folder holding a writable one replaced by what else is in it, down to
    the writable one: bubblewrap mounts a readable folder read-only, over a writable one inside
    it bound before, so the stage folder of a run granted whole would be read-only."""
    out: list[Path] = []
    for read in reads:
        inside = [w for w in writes if w != read and w.is_relative_to(read)]
        if not inside:
            out.append(read)
        elif read.is_dir():
            children = [c.resolve() for c in read.iterdir()]
            out += _around([c for c in children if c not in inside], inside)
    return out


class Sandbox:
    """Wraps commands for one data directory. `scratch` holds each process's own folder (its
    plan, its blocked attempts and its HOME), shared with the runner container in Docker."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.scratch = self.data_dir / "sandbox"
        self.resources = self.scratch / "resources"
        self.runner = setting(RUNNER) or None

    def wrap(
        self,
        argv: list[str],
        cwd: Path | None,
        grants: Grants,
        names: Iterable[str] = (),
        *,
        session: bool = False,
        path: str | None = None,
    ) -> Confined:
        """`argv`, run from `cwd` (its package folder; None for its own scratch folder, as for a
        command the add form drafted), as a command that runs it in the sandbox
        with `grants` and, of the environment it is started with, only the variables `names`
        (its Setup values) and the few every process needs (launcher.mjs). `session` marks an
        MCP server over stdio; `path`, the PATH it gets when not ours, whose folders it may read.
        Raises SandboxUnavailable when the sandbox cannot start here."""
        node = shutil.which("node")
        if node is None:
            raise SandboxUnavailable("the connector sandbox needs Node (node on PATH)")
        # the Node the command finds, whose network goes through the proxy only from 22.21
        theirs = shutil.which("node", path=path or os.environ.get("PATH", ""))
        version = _version(theirs) if theirs else PROXIED_NODE[0]
        low, high, again = PROXIED_NODE
        if not (low <= version < high or version >= again):
            raise SandboxUnavailable(
                f"the connector sandbox needs Node 22.21 or later ({theirs} is"
                f" {'.'.join(map(str, version))}): older Node ignores the sandbox's proxy"
            )
        if not (LAUNCHER.parent / "node_modules" / "@anthropic-ai").is_dir():
            raise SandboxUnavailable(
                f"the connector sandbox is not installed: run pnpm install ({LAUNCHER.parent})"
            )
        self.prune()
        folder = self.scratch / f"{int(time.time())}-{secrets.token_hex(6)}"
        home = folder / "home"
        home.mkdir(parents=True)
        cwd = cwd.resolve() if cwd else home
        writes = [home, *(p.resolve() for p in grants.writes)]
        env = {**grants.env, "HOME": str(home), "TMPDIR": str(home)}
        named: list[str] = [*grants.resources, *(["gpu"] if grants.gpu else [])]
        held: dict[str, str] = {}
        for name in dict.fromkeys(named):
            place, slots = resources.folder(self.resources, name)  # not a dated folder: kept
            writes.append(place)
            held[resources.env_name(name)] = str(place)
            held[resources.env_name(name) + "_SLOTS"] = str(slots)
            if name == "gpu":
                held[GPU_LOCK] = str(place / "0.lock")
        env.update(both(held))  # under KRIFLOW_ too (kriflow#595)
        what = [cwd, home, *_around([p.resolve() for p in grants.reads], writes), *writes]
        reads = self._readable(what, path or os.environ.get("PATH", ""), cwd)  # and writes
        denied = self.denied()
        hosts = list(dict.fromkeys(grants.domains))
        nonce = secrets.token_hex(16)
        observe = self._observer(denied, reads, writes) if sys.platform == "linux" else None
        plan: dict[str, object] = {
            "sandbox": {
                "network": {
                    "allowedDomains": [h for h in hosts if h != LOCAL],
                    "deniedDomains": [],
                    "allowLocalBinding": LOCAL in hosts,
                },
                "filesystem": {
                    "denyRead": [str(p) for p in denied],
                    "allowRead": [str(p) for p in reads],
                    "allowWrite": [str(p) for p in writes],
                    "denyWrite": [],
                },
            },
            "env": {
                **env,
                "PYTHONDONTWRITEBYTECODE": "1",  # its package folder is read-only
                "NODE_USE_ENV_PROXY": "1",  # Node reaches the network through the proxy too
                "npm_config_update_notifier": "false",  # npx asks the registry for none
                # for observe.py alone, which takes it out before the command starts; with no
                # observer (macOS) nothing reads it, so the command is not handed it
                **({"SWARMIFY_OBSERVE_NONCE": nonce} if observe else {}),
            },
            "cwd": str(cwd),
            "pass": sorted(set(names)),
            "blocked": str(folder / "blocked.jsonl"),
            "stderr": str(folder / STDERR),
            "nonce": nonce,
            "session": session,
            "observe": observe,
            "gpu": grants.gpu,  # the launcher binds the GPU's device files where it starts
        }
        (folder / "plan.json").write_text(json.dumps(plan))
        command = [node, str(LAUNCHER), str(folder / "plan.json"), "--", *argv]
        if self.runner:
            command = [sys.executable, "-m", "kriflow_connectors.runner", self.runner, *command]
        return Confined(command, folder, cwd)

    def denied(self) -> list[Path]:
        """The folders a sandboxed process cannot read but where granted: the data directory,
        every home folder, the temp folders and the sandbox runner's (its socket), as they really
        are (symlinks resolved)."""
        roots = [self.data_dir, Path.home(), Path(tempfile.gettempdir()), Path("/tmp")]
        roots += [Path(p) for p in ("/Users", "/Volumes", "/var/folders", "/home", "/root")]
        roots += [Path(p) for p in ("/mnt", "/media", "/srv")]  # a server's own data
        if runner := setting(RUNNER):  # its socket runs any command it is handed
            roots.append(Path(runner).parent)
        return list(dict.fromkeys(p.resolve() for p in roots if p.exists()))

    def _readable(self, grants: list[Path], path: str, cwd: Path) -> list[Path]:
        """The grants plus the runtimes a package's command needs (the Python its `.venv` was
        made from, uv, Node, the folders on its PATH) and what Kriflow's own install lends the
        sandbox (the read tripwire, the Python that runs it, Kriflow's environment, whose Python
        a local package's command may name, with the source folders its `.pth` files add for an
        editable install, and on Linux sandbox-runtime's seccomp helper) where they live inside a
        denied folder, as in a home folder. Each is located directly, never from `sys.path`,
        which under pytest and `uvicorn --reload` holds the checkout itself. A folder holding a
        denied one (`/`, the home folder itself) is never granted, nor the folder above one on
        PATH (`~/.cargo` holds crates.io's token beside its `bin`)."""
        found = [Path(sys.base_prefix), Path(sys.prefix), OBSERVER]
        if sys.platform == "linux":
            found.append(SECCOMP)  # resolved below: pnpm keeps it in the root node_modules
        for pth in Path(sysconfig.get_path("purelib")).glob("*.pth"):
            found += [Path(line) for line in pth.read_text().splitlines() if line.startswith("/")]
        found += [Path(p) for p in path.split(os.pathsep) if p.startswith("/")]
        venv = cwd / ".venv" / "pyvenv.cfg"
        if venv.is_file():  # `home = <its Python's bin>`
            for key, _, value in (line.partition("=") for line in venv.read_text().splitlines()):
                if key.strip() == "home" and value.strip().startswith("/"):
                    found.append(Path(value.strip()).parent)
        uv_pythons = os.environ.get("UV_PYTHON_INSTALL_DIR")
        found.append(Path(uv_pythons) if uv_pythons else Path.home() / ".local/share/uv/python")
        for tool in ("node", "uv", "git"):
            if where := shutil.which(tool):
                found.append(Path(where).resolve().parents[1])
        denied = self.denied()
        out = [p.resolve() for p in grants]
        for p in (p.resolve() for p in found if p.exists()):
            if any(d.is_relative_to(p) for d in denied):
                continue  # it would open what is denied
            if any(p.is_relative_to(d) for d in denied):
                out.append(p)
        return list(dict.fromkeys(out))

    @staticmethod
    def _observer(denied: list[Path], reads: list[Path], writes: list[Path]) -> list[str]:
        rules = {
            "denied": [str(p) for p in denied],
            "readable": [str(p) for p in reads],
            "writable": [str(p) for p in writes],
        }
        python = str(Path(sys.executable).resolve())
        return [python, str(OBSERVER), json.dumps(rules), "--"]

    def prune(self) -> None:
        """Remove the scratch folders of processes started more than a day ago."""
        if not self.scratch.is_dir():
            return
        cutoff = time.time() - KEEP_SECONDS
        for folder in self.scratch.iterdir():
            started = folder.name.split("-", 1)[0]
            if started.isdigit() and int(started) < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
