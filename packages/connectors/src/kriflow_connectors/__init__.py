"""Connectors context: the only way the swarm touches anything outside the box.

A Connector is an MCP server plus its credentials plus the stage types allowed to use it. Every
one is an installed Connector Package, giving a world a Connector named as the package only once
the world enables it at a pinned version (ADR 0023). The "add an
MCP server" form writes a minimal Manifest and installs it as a local package (issue 211). This
repository's own packages are the defaults every world is given once (`install_defaults`).
A connector stage calls one Tool through the ConnectorTransport port with the stage id as its
Idempotency Key, records the raw call and response, and polls a long job until it ends,
appending a `connector_call.updated` event per change so the timeline shows progress.

A long job is a tool answer carrying `job_id` and `poll`, the tool to poll with
`{"job_id": ...}`; each poll answers `status` (running, done or failed) and optionally
`progress` (0 to 1), `message` and `error`.
"""

import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import stat
import threading
import time
import tomllib
from collections.abc import Callable, Collection, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import httpx
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for

from kriflow_connectors import build_session, cache, oauth, publish, resources, safefile, setup
from kriflow_connectors import environment as files_params
from kriflow_connectors.credentials import Credentials
from kriflow_connectors.environment import FILES, Environment
from kriflow_connectors.fake import FakeTransport
from kriflow_connectors.logins import FileSecrets, Handed, Logins
from kriflow_connectors.mcp_transport import Caller, McpTransport
from kriflow_connectors.model import (
    KINDS,
    STAGE_TYPES,
    Call,
    Connector,
    ConnectorError,
    Fixable,
    HealthCheck,
    JobCancelled,
    KeyCheck,
    NeedsSetup,
    Tool,
    Unsure,
)
from kriflow_connectors.packages import (
    LOCAL,
    ContractError,
    InstallError,
    ManifestError,
    Package,
    Packages,
    manifest_diff,
    read_manifest,
    resource_names,
    version_key,
)
from kriflow_connectors.person_check import PersonChecks
from kriflow_connectors.ports import ConnectorTransport, Storage
from kriflow_connectors.sandbox import (
    REGISTRIES,
    STDERR,
    Confined,
    Grants,
    SandboxUnavailable,
    domain,
)
from kriflow_connectors.setup import SetupStore
from kriflow_connectors.sqlite import MIGRATIONS, SqliteStorage
from kriflow_kernel import AGENT_TOOLS, SESSION_FILL, new_id, posts_privately, scrub
from kriflow_kernel import settings as kernel_settings

__all__ = [
    "CURVES",
    "DEFAULT_LIST",
    "FILES",
    "KINDS",
    "MIGRATIONS",
    "REUSED_FROM",
    "STAGE_TYPES",
    "VISIBILITY_LABEL",
    "VISIBLE",
    "Call",
    "Connector",
    "ConnectorError",
    "ConnectorTransport",
    "Connectors",
    "ContractError",
    "Credentials",
    "Environment",
    "FakeTransport",
    "Fixable",
    "HealthCheck",
    "InstallError",
    "JobCancelled",
    "KeyCheck",
    "Logins",
    "ManifestError",
    "McpTransport",
    "NeedsSetup",
    "Package",
    "Packages",
    "SetupStore",
    "SqliteStorage",
    "Storage",
    "Tool",
    "Unsure",
    "accepts_login",
    "read_manifest",
]

log = logging.getLogger(__name__)
DEFAULTS = "connectors"
"""The folder of this repository holding the core's own packages."""
CORE_DEFAULTS = ("python_script",)
"""The core's own default packages, installed from their folders of `connectors/`."""
DEFAULT_LIST = Path(__file__).with_name("defaults.toml")
"""The Default List the core ships (issue 585): the packages repository and a tag per package."""
PREFLIGHT_SECONDS = 30.0
"""How long a Preflight call may take before it is let go, failing nothing."""
PREFLIGHT_KEEP = 600.0
"""How long a passing Preflight answer is kept (spec Disposable Runs, section 14)."""
_TAG = re.compile(r"^([a-z][a-z0-9_]{0,59})-v(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$")


def default_list() -> tuple[str, list[tuple[str, str, str]]]:
    """The Default List `KRIFLOW_DEFAULT_PACKAGES` names, else DEFAULT_LIST: its git URL and
    each package's name, release tag and the version that tag names (`<name>-v<version>`), so
    an installed version is known without a fetch. Raises ValueError saying what is wrong."""
    file = Path(kernel_settings.setting("DEFAULT_PACKAGES") or DEFAULT_LIST).expanduser()
    try:
        data = tomllib.loads(file.read_text())
        git, entries = str(data["git"]), data.get("packages", [])
        listed = []
        for entry in entries:
            name, ref = str(entry["name"]), str(entry["ref"])
            tag = _TAG.fullmatch(ref)
            if tag is None or tag[1] != name:
                raise ValueError(f"{ref} is not a release tag of {name}, as {name}-v1.2.0")
            listed.append((name, ref, tag[2]))
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise ValueError(f"{file}: {exc!r}") from exc
    return git, listed


NAME = re.compile(r"^[a-z][a-z0-9_]{0,59}$")
TYPE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
"""A declared type's name, as a swarm stage's `output_type` names it."""


KEY_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,59}$")
"""A key name the add form takes; lower-cased, it is its Setup field's key."""
_RUNTIMES = {
    "npx": "npm",
    "node": "npm",
    "npm": "npm",
    "bun": "bun",
    "bunx": "bun",
    "docker": "container",
    "podman": "container",
}


AGAIN = "post again: a person checked it did not go out"
"""A publish call's error once Post it now was answered at its gate: it calls again, new key."""
REUSED_FROM = "reused_from"
"""In a call's request: the run whose call, under the same content-derived Idempotency Key,
this one's record was taken from (ADR 0038)."""
_UNSURE = re.compile(r"\bunsure:\s*(.*)", re.S)


def _unsure(error: str | None) -> str | None:
    """Why a publish call could not tell whether it posted, from its `unsure:` error; else None."""
    found = _UNSURE.search(error or "")
    return found.group(1).strip().rstrip(".") if found else None


_FIXABLE = re.compile(r"(?:^|: )fixable:\s*(.*)", re.M | re.S)
"""`fixable:` starting the error, a line of it, or what a wrapper put after its own `...: `
(remotion_render's job says `could not deliver <file>: fixable: ...`); never mid-sentence, so
`not fixable: ...` is a plain refusal."""


def _fixable(connector: Connector, error: str | None) -> str | None:
    """The cause a stage connector's `fixable:` refusal names; else None, and always for a
    publish or notify connector, whose calls go outward and are never sent back (issue 651)."""
    outward = connector.kind in ("publish", "notify")
    found = None if outward else _FIXABLE.search(error or "")
    return found.group(1).strip().rstrip(".") if found else None


def _ask(connector: Connector, config: dict[str, Any], why: str) -> str:
    """The question of the "Did this post go out?" gate, naming where to look."""
    label = str(connector.manifest.get("label") or connector.name)
    platforms = (config.get("confirmed") or {}).get("platforms")
    if isinstance(platforms, list) and platforms:
        label_of = " and ".join(str(p).capitalize() for p in platforms)
    else:
        label_of = label
    return (
        f"{label} was cut off while posting and could not check whether it posted: {why}."
        f" Look for it on {label_of}, then answer."
    )


DOMAIN = re.compile(r"^(\*\.)?[a-z0-9.-]+(:\d+)?$")
"""A network permission, as the Manifest's: `api.example.com`, `*.example.com`, `host:8080`."""
FETCHERS = {"npx": "npm", "uvx": "uv", "bunx": "bun"}
"""Commands that fetch the server they start from their runtime's registry first."""


def _network(command: list[str], declared: list[str]) -> list[str]:
    """A local package's network: the hosts declared for it, and its registry when npx or uvx
    fetches it (a V1 connector moved to a package declared none)."""
    fetcher = FETCHERS.get(Path(command[0]).name) if command else None
    return list(dict.fromkeys([*declared, *(REGISTRIES[fetcher] if fetcher else [])]))


def _local_manifest(c: Connector) -> dict[str, Any]:
    """The minimal Manifest of a connector the add form drafted: each key name a required,
    shared Credential reaching the process as that name, and the network domains it declared."""
    server = c.url or shlex.join(c.command)
    m: dict[str, Any] = {
        "name": c.name,
        "version": "0.0.0",  # install_local picks the real one
        "label": c.name,
        "about": f"An MCP server added on the Connectors page: {server}",
        "kind": c.kind,
        "stage_types": c.stage_types,
        "runtime": "uv" if c.url else _RUNTIMES.get(Path(c.command[0]).name, "uv"),
        **({"url": c.url} if c.url else {"command": c.command}),
        "config": [
            {"key": n.lower(), "label": n, "type": "string", "secret": True, "required": True}
            | {"scope": "shared", "env": n}
            for n in c.credentials
        ],
    }
    if c.types:
        m["types"] = c.types
    if c.input_types:
        m["input_types"] = [t or "" for t in c.input_types]  # TOML has no null: "" is untyped
    if c.world_types:
        m["world_types"] = c.world_types
    if network := _network(c.command, c.manifest.get("permissions", {}).get("network", [])):
        m["permissions"] = {"network": network}
    return m


Stage = tuple[str, str]
"""The run and stage a connector stage's call is for."""
Blocked = Callable[[Connector, Stage | None, list[str]], None]
"""Told what the sandbox blocked a connector process from doing: the run log hears of it."""


def _log_blocked(connector: Connector, stage: Stage | None, lines: list[str]) -> None:
    where = f" in run {stage[0]}" if stage else ""
    log.warning("the sandbox blocked %s%s: %s", connector.name, where, "; ".join(lines))


def _preview_args(
    config: dict[str, Any],
    metadata: dict[str, Any] | None = None,
    edits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A publish connector's `preview` arguments for a stage (`kriflow_connectors.publish`)."""
    return {
        "inputs": [config["input"]] if config.get("input") else list(config.get("inputs") or []),
        "params": _without_login(config.get("params")),
        "metadata": metadata or {},
        "edits": edits or {},
    }


LOGIN = "login"
"""A connector stage's param naming the World Login it signs in as; the core takes it out before
the package's params check and its tool call."""
LOGIN_ENV = tuple(
    kernel_settings.both(
        dict.fromkeys(
            [
                "SWARMIFY_LOGIN_NAME",
                "SWARMIFY_LOGIN_DOMAINS",
                "SWARMIFY_LOGIN_USERNAME",
                "SWARMIFY_LOGIN_PASSWORD",
                "SWARMIFY_LOGIN_TOTP",
                "SWARMIFY_LOGIN_SESSION",
            ],
            "",
        )
    )
)
"""What the process of a stage that names a login gets, and only it, under both names
(KRIFLOW_ and SWARMIFY_): the login's name, its domains (comma-separated), username, password,
authenticator secret (when it has one) and the path of its Saved Session file. A coding session
never sees these names."""
SESSION_IN, SESSION_OUT = "login-session.json", "login-session.out.json"
LOGIN_FILE = "login.json"
"""The login's values for the launcher to hand its process (`_place_session`); gone once read."""
"""The Saved Session the core hands a login's process, mode 600 in its own scratch folder (its
HOME), and the updated one the process writes beside it, kept once it ends; both deleted then."""
SCAN_BYTES = 5 * 1024 * 1024
"""The largest text file of a stage holding a login that is scanned for its secrets."""
LOGIN_RESULT = "login_result"
"""A tool answer's key saying what came of its sign-in (logins.RESULTS), for `login.used`."""


SESSION_BYTES = 1024 * 1024
"""The largest Saved Session a process may hand back."""


def _saved_session(home: Path) -> str | None:
    """The session a login's process wrote back, when it is a regular file in its own HOME (never
    a link it planted to another file), under SESSION_BYTES and shaped as Playwright's storage
    state: a JSON object with a `cookies` list (and an `origins` list, if any). None otherwise."""
    try:
        raw = safefile.read(home, SESSION_OUT, SESSION_BYTES)
        state = json.loads(raw.decode())
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
        return None
    if not isinstance(state.get("origins", []), list):
        return None
    return raw.decode()


def _scrub_files(folder: Path, stage_id: str, since: float | None = None) -> None:
    """Every UTF-8 text file under `folder` (under SCAN_BYTES; with `since`, only those changed
    from then on) with the stage's secrets replaced, read and written without following a link
    the stage's process left there."""
    if not folder.is_dir() or folder.is_symlink():
        return
    for rel in safefile.files(folder):
        try:
            *dirs, name = rel.parts
            with safefile.folder(folder, Path(*dirs) if dirs else "") as at:
                changed = os.stat(name, dir_fd=at, follow_symlinks=False).st_mtime
                if since is not None and changed < since:
                    continue
                said = safefile.read_at(at, name, SCAN_BYTES).decode()
                if (clean := scrub.text(said, stage_id)) != said:
                    mode = stat.S_IMODE(os.stat(name, dir_fd=at, follow_symlinks=False).st_mode)
                    safefile.write(at, name, clean.encode(), mode)
        except (OSError, UnicodeDecodeError):
            continue


def _without_login(params: Any) -> dict[str, Any]:
    return {k: v for k, v in dict(params or {}).items() if k != LOGIN}


def accepts_login(connector: Connector) -> bool:
    """Its Manifest says `[login] accepts = true`: only such a package ever receives one."""
    return bool(connector.manifest.get("login", {}).get("accepts"))


@dataclass
class _Handoff:
    """A login handed to one process: where its session files are, and what came of it."""

    world_id: str
    stage: Stage
    package: str
    login: str
    home: Path
    result: str = "received"


NOTICE = "_notice"
"""The key of an outcomes answer that is not a post: what the connector could not read."""
VISIBLE, VISIBILITY_LABEL = "visible", "visibility_label"
"""The keys of a post's outcomes that are not metrics: whether everyone can see it, and the
platform's word for that."""
CURVES = "curves"
"""The key of a post's outcomes that holds its curves: named lists of [x, y] points, stored as
answered and never added up like numbers."""
Curves = dict[str, list[list[float]]]


def _curves(value: Any) -> Curves:
    """An outcome's `curves`, checked: each a list of [x, y] number pairs, else ValueError."""
    if not isinstance(value, dict):
        raise ValueError(f"curves are not named: {value!r}")
    return {str(k): [[_number(x), _number(y)] for x, y in points] for k, points in value.items()}


def _number(value: Any) -> float:
    """An outcome's value: a number (a whole one kept whole), else ValueError."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"not a number: {value!r}")
    return int(value) if float(value).is_integer() else float(value)


def _is_schema(schema: dict[str, Any]) -> bool:
    try:
        validator_for(schema).check_schema(schema)
    except SchemaError:
        return False
    return True


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _progress(value: Any, before: float | None) -> float | None:
    try:
        return min(max(float(value), 0.0), 1.0)
    except (TypeError, ValueError):
        return before


def _manifest_problems(
    manifest: dict[str, Any], config: dict[str, Any], params: dict[str, Any]
) -> list[str]:
    """A stage's input, output and params against what its connector's manifest declares."""
    name, out = manifest["name"], []
    # a build stage rendering an earlier stage's build (`from`) reads no input of its own
    taken = "build_session" in manifest and params.get(build_session.FROM)
    if manifest.get("inputs") and not (config.get("input") or config.get("inputs") or taken):
        out.append(f"{name} needs an input, {manifest['inputs'][0]['description']}")
    if manifest.get("outputs") and not config.get("output"):
        out.append(f"{name} needs an output, {manifest['outputs'][0]['description']}")
    schema = manifest.get("params") or {}
    props = schema.get("properties") or {}
    for k in schema.get("required") or []:
        if k not in params:
            said = props.get(k, {}).get("description")
            out.append(f"{name} needs params.{k}" + (f", {said}" if said else ""))
    if schema.get("additionalProperties") is False:
        allowed = {*props, "tool"}
        out += [f"{name} does not take params.{k}" for k in params if k not in allowed]
    return out


class Connectors:
    def __init__(
        self,
        storage: Storage,
        transport: ConnectorTransport,
        credentials: Credentials,
        poll_seconds: float = 2.0,
        packages: Packages | None = None,
        on_blocked: Blocked = _log_blocked,
    ) -> None:
        self.storage = storage
        self.transport = transport
        self.credentials = credentials
        self.poll_seconds = poll_seconds
        self.data_dir = credentials.path.parent  # credentials live in `<data dir>/.env`
        self.packages = packages or Packages(self.data_dir / "packages", self.data_dir)
        self.on_blocked = on_blocked
        self.aborted: Callable[[str], bool] = lambda _run_id: False
        """Whether a run was aborted, asked between polls so a long job stops with its run."""
        self.root_of: Callable[[str], str] = lambda run_id: run_id
        """The id of the top run of a run's family (the run itself when it has no parent)."""
        self._watched: list[tuple[Connector, Confined]] = []
        """Processes others start (a swarm stage's agents), whose blocks `drain` reports."""
        self._since: dict[str, float] = {}
        """When each stage holding a login was first handed it: settle scans what the world's
        assets changed since."""
        self._handoffs: dict[Stage, list[_Handoff]] = {}
        """Logins handed to processes others start, by stage, settled when it ends (`settle`)."""
        self.setups = SetupStore(self.data_dir / "setup.json")
        self.logins = Logins(storage, FileSecrets(self.data_dir / "secrets.json"))
        self.checks = PersonChecks(self.data_dir, storage.append_event)
        """Person Checks the processes of stages open (person_check.py)."""
        """The world's World Logins; their secrets in their own mode-600 file, so deleting one
        never touches Setup."""
        self._sign_ins: dict[str, dict[str, Any]] = {}
        """Sign-ins under way by their `state`, each bound to the browser session it began in."""
        self._tokens = threading.Lock()
        """One refresh at a time, so a rotated refresh token is never spent twice."""
        self.defaults: dict[str, str] = {}
        self.released: set[str] = set()
        """The default packages `install_defaults` installed a version of this launch: a
        Default List release, which starts the Check Workflows that call them (ADR 0038)."""
        """Default package name to the version a world is given (`install_defaults`)."""
        self._preflights: dict[tuple[str, ...], tuple[float, list[HealthCheck]]] = {}
        """Preflight answers kept for PREFLIGHT_KEEP seconds, by package version, world and
        Setup revision (`preflight`)."""

    # Registry

    def list_all(self, world_id: str, pins: Mapping[str, str] | None = None) -> list[Connector]:
        """The packages the world enables, by name. A run passes `pins`,
        the package versions its workflow version recorded (issue 223), which win over the
        world's current pins."""
        enabled = self.storage.enabled_packages(world_id)
        packaged = []
        for n, v in enabled.items():
            recorded = (pins or {}).get(n, v)
            c = self.package_connector(world_id, n, recorded)
            if c is None and recorded != v:
                # a recorded version gone unusable (issue 366) falls back to the world's pin
                log.warning(
                    "%s: %s %s is unusable, so its pin %s is used", world_id, n, recorded, v
                )
                c = self.package_connector(world_id, n, v)
            packaged.append(c)
        return [c for c in packaged if c]

    # Connector Packages a world enables (ADR 0023)

    def package_connector(self, world_id: str, name: str, version: str) -> Connector | None:
        """The Connector an installed package version gives a world, read from its Manifest;
        None, logged, when that version is gone or its Manifest no longer passes."""
        try:
            m = self.packages.manifest(name, version)
        except (InstallError, ManifestError) as exc:
            log.warning("%s enables %s %s, which is unusable: %s", world_id, name, version, exc)
            return None
        return Connector(
            f"package_{name}",
            world_id,
            name,
            m["kind"],
            m.get("command", []),
            m.get("url"),
            [
                setup.env_name(f)
                for f in setup.fields(m)
                if setup.secret(f) and "client_of" not in f
            ],
            stage_types=m["stage_types"],
            about=m["about"],
            types=m.get("types", {}),
            input_types=[t or None for t in m.get("input_types", [])],
            health=m.get("health"),
            world_types=m.get("world_types"),
            version=version,
            folder=str(self.packages.root / name / version),
            manifest=m,
        )

    def enabled(self, world_id: str) -> dict[str, str]:
        """Package name to the version the world pins, for each package it enables."""
        return self.storage.enabled_packages(world_id)

    def enable(self, world_id: str, name: str, version: str) -> None:
        """Enable an installed package in the world at `version`, or move its pin there.
        Raises ValueError when that version is not installed or valid, or the name is taken."""
        if name in AGENT_TOOLS:
            raise ValueError(f"'{name}' is an Agent Tool the core gives swarm stages")
        if name == SESSION_FILL:
            raise ValueError(f"'{name}' is reserved: a Skill Pack request filled by the session")
        new, old = self._manifests(world_id, name, version)
        self._to_world(world_id, name, old, new)
        needs = self.switch(world_id, name, version)["needs"]
        if needs:
            raise ValueError(f"{name} {version} needs a value for {', '.join(needs)} first")
        self.storage.enable_package(world_id, name, version, _now())

    def switch(self, world_id: str, name: str, version: str) -> dict[str, Any]:
        """What moving the world's pin of `name` to `version` changes in its Manifest (params,
        Setup fields, permissions), from the pinned version (none when not enabled), and
        `needs`: the labels of newly required Setup fields with no value in this world, which
        hold a switch back (a first enable sets them up after). Raises ValueError when a
        version is not installed or valid."""
        pinned = self.storage.enabled_packages(world_id).get(name)
        new, old = self._manifests(world_id, name, version)
        diff = manifest_diff(new if pinned and not old else old, new)  # unusable: no diff
        labels = {f["key"]: f["label"] for f in setup.fields(new)}
        unset = setup.missing(new, setup.resolve(new, *self.setups.values(name, world_id)))
        # a first enable never waits: its Setup form is filled in once it is enabled
        needs = [labels[k] for k in diff["required"] if pinned and k in unset]
        return {"from": pinned, "to": version, **diff, "needs": needs}

    def _manifests(
        self, world_id: str, name: str, version: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """The Manifest of `version` and of the world's pin: {} when it pins none, or pins a
        version gone or no longer valid, which a switch moves away from (issue 366). Raises
        ValueError when `version` is not installed or valid."""
        try:
            new = self.packages.manifest(name, version)
        except (InstallError, ManifestError) as exc:
            raise ValueError(str(exc)) from exc
        pinned = self.storage.enabled_packages(world_id).get(name)
        try:
            return new, self.packages.manifest(name, pinned) if pinned else {}
        except (InstallError, ManifestError) as exc:
            log.warning(
                "%s moves %s away from %s, which is unusable: %s", world_id, name, pinned, exc
            )
            return new, {}

    def _to_world(self, world_id: str, name: str, old: dict[str, Any], new: dict[str, Any]) -> None:
        """A field the pinned Manifest `old` kept shared and `new` sets per world starts as a
        copy of the shared value in a world with none of its own, so the world moving its pin
        keeps the sign-in or Setting it used. Copied, never moved: other worlds, and older
        versions that saved workflow versions recorded, still read the shared one."""
        if not old:  # a first enable
            return
        was = {f["key"]: f for f in setup.fields(old)}
        shared, world = self.setups.values(name, world_id)
        for f in setup.fields(new):
            before = was.get(f["key"]) or was.get(f.get("renamed_from", ""))
            if setup.scope(f) != "world" or not before or setup.scope(before) != "shared":
                continue
            value = setup.stored(before, shared)
            if value is not None and setup.stored(f, world) is None:
                self.setups.put_value(name, world_id, f["key"], value)
                log.info("%s's %s is now set per world: %s keeps a copy", name, f["key"], world_id)

    def pinned_by(self, name: str, version: str) -> list[str]:
        """The worlds that pin `name` at `version`."""
        return self.storage.package_pinned_by(name, version)

    def disable(self, world_id: str, name: str) -> bool:
        """Stop the world using the package; other worlds keep theirs. False if not enabled."""
        return self.storage.disable_package(world_id, name)

    # Default packages (ADR 0023): this repository's own, given to every world

    def install_defaults(self) -> dict[str, str]:
        """Install each default package whose version is not installed yet, and keep them as
        the defaults worlds are given, but for those whose Manifest says
        `enable_by_default = false`, which a world enables when it wants them. The defaults are
        the core's own packages (CORE_DEFAULTS, folders of `connectors/`) and the Default List
        (`default_list`): each listed package installed from git at its release tag, trusted as
        the core's own and sharing uv's and npm's caches. A listed version already installed
        is never fetched. A core one whose installed Manifest differs from its folder's under
        the same version is logged, shown as the version's `problem` and left out (issue
        366). The first install of a package carries what V1 kept for it into its shared
        Setup: a Setting from the app's env and a Credential from the credentials file, each
        found by its field's `env` name, and an oauth field's V1 refresh token (`_carry`).
        One that does not install is logged and left out; the others still are."""
        for name in CORE_DEFAULTS:
            source = f"{DEFAULTS}/{name}"
            try:
                m = read_manifest(self.packages.repo / source)
                self._default(m["name"], m["version"], lambda s=source: self.packages.install(s))
                if self.packages.manifest(m["name"], m["version"]) != m:  # issue 366
                    problem = f"{source} changed its Manifest but not its version {m['version']}"
                    log.error("the default package %s is left out: %s", m["name"], problem)
                    self.packages.problems[(m["name"], m["version"])] = problem
                    self.defaults.pop(m["name"], None)
            except (ManifestError, InstallError) as exc:
                log.error("the default package %s did not install: %s", source, exc)
        try:
            git, listed = default_list()
        except ValueError as exc:
            log.error("the Default List was not read, so no listed default installs: %s", exc)
            git, listed = "", []
        for name, ref, version in listed:

            def fetch(name: str = name, ref: str = ref) -> Package:
                return self.packages.install(git, ref=ref, subfolder=name, shared_caches=True)

            try:
                self._default(name, version, fetch)
            except (ManifestError, InstallError) as exc:
                log.error("the default package %s %s did not install: %s", name, version, exc)
        return self.defaults

    def _default(self, name: str, version: str, install: Callable[[], Package]) -> None:
        """`name` at `version` installed (by `install` when it is not yet), carried over from V1
        on its first install, and kept as a default unless its Manifest says otherwise. Raises
        ManifestError or InstallError."""
        first = not (self.packages.root / name).is_dir()
        try:
            m = self.packages.manifest(name, version)
        except InstallError:
            install()
            self.released.add(name)
            m = self.packages.manifest(name, version)  # the tag may hold another version
        if first:
            self._carry(m)
        if m.get("enable_by_default", True):
            self.defaults[name] = version

    def _carry(self, m: dict[str, Any]) -> None:
        try:
            shared, _ = self.setups.values(m["name"], "")
            saved = self.credentials.read()
        except PermissionError as exc:
            log.error("%s's Setup was not carried over from V1: %s", m["name"], exc)
            return
        carried = dict(shared)
        for f in setup.fields(m):
            if f["key"] in carried or setup.scope(f) == "world":
                continue
            if f["type"] == "oauth":
                # V1 kept a sign-in as <KEY>_REFRESH_TOKEN beside its app's <KEY>_CLIENT_ID and
                # <KEY>_CLIENT_SECRET (carried as the client fields): a token set refreshed on
                # first use, so no new sign-in is needed.
                if refresh := saved.get(f"{f['key'].upper()}_REFRESH_TOKEN"):
                    carried[f["key"]] = {"refresh_token": refresh, "expires_at": 0}
                continue
            env = setup.env_name(f)
            raw = saved.get(env) if f.get("secret") else os.environ.get(env)
            if not raw:
                continue
            try:
                carried[f["key"]] = setup.coerce(f, raw)
            except ValueError as exc:
                log.warning("%s's %s was not carried over: %s", m["name"], env, exc)
        for key in carried.keys() - shared.keys():
            self.setups.put_value(m["name"], None, key, carried[key])

    def offer_defaults(self, world_id: str, recorded: Collection[tuple[str, str]] = ()) -> None:
        """Enable in the world each default package it has not been given yet, at the default
        version; given once, the world's own choice stands, disabling it included. One it was
        only given follows a newer default (issue 391): nothing of it saved in the world's own
        Setup and no saved workflow version of the world recording its pin (`recorded`, the
        package name and version pairs they record)."""
        given = self.storage.offered_defaults(world_id)
        for name, version in self.defaults.items():
            if name in given:
                self._follow(world_id, name, version, recorded)
                continue
            if name not in self.storage.enabled_packages(world_id):
                try:
                    self.enable(world_id, name, version)
                except ValueError as exc:
                    log.warning("%s was not given the default package %s: %s", world_id, name, exc)
            self.storage.offer_default(world_id, name, _now())

    def _follow(
        self, world_id: str, name: str, version: str, recorded: Collection[tuple[str, str]]
    ) -> None:
        pinned = self.storage.enabled_packages(world_id).get(name)
        if (
            not pinned
            or version_key(pinned) >= version_key(version)
            or (name, pinned) in recorded
            or self.setups.values(name, world_id)[1]
        ):
            return
        new, old = self._manifests(world_id, name, version)
        self._to_world(world_id, name, old, new)
        self.storage.enable_package(world_id, name, version, _now())
        log.info("%s follows the default %s from %s to %s", world_id, name, pinned, version)

    # Setup of a package a world enables (ADR 0024)

    def setup_values(
        self, world_id: str, name: str, version: str | None = None
    ) -> tuple[Connector, setup.Values, setup.Values]:
        """The enabled package's Connector, at the pinned version or the installed `version` a
        switch moves to (whose new fields are filled in before it), its shared Setup values and
        the world's own. Raises ValueError when the world does not enable it."""
        connector = self.find(world_id, name, {name: version} if version else None)
        if connector is None or connector.version is None:
            raise ValueError(f"this world does not enable {name}")
        if version and connector.version != version:  # list_all fell back to the pin
            raise ValueError(f"{name} {version} is not installed or no longer valid")
        return connector, *self.setups.values(name, world_id)

    def save_setup(
        self,
        world_id: str,
        name: str,
        shared: dict[str, Any],
        world: dict[str, Any],
        version: str | None = None,
    ) -> KeyCheck | None:
        """Set the package's shared values and the world's own, for the fields its Manifest
        declares. An empty value clears a Setting; an empty Credential keeps the saved one and
        None clears it. Every required field must then resolve for this world. When the package
        declares a `[setup] test` tool, it runs with the candidate values first: the values are
        saved only when it answers `ok`, and its `message` is returned either way. Raises
        ValueError naming the first bad field."""
        connector, now_shared, now_world = self.setup_values(world_id, name, version)
        declared = {f["key"]: f for f in setup.fields(connector.manifest)}
        for values, new, where in ((now_shared, shared, "shared"), (now_world, world, "world")):
            for f in declared.values():  # carry a renamed field's value to its key
                old = f.get("renamed_from")
                if old in values and f["key"] not in values:
                    values[f["key"]] = values.pop(old)
            for key, raw in new.items():
                field = declared.get(key)
                if field is None:
                    raise ValueError(f"{name} has no Setup field {key}")
                if where == "shared" and setup.scope(field) == "world":
                    raise ValueError(f"{field['label']}: is set per world, not shared")
                if setup.secret(field) and raw == "":
                    continue
                value = setup.coerce(field, raw)
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = value
        resolved = setup.resolve(connector.manifest, now_shared, now_world)
        gaps = setup.missing(connector.manifest, resolved)
        if gaps := [k for k in gaps if declared[k]["type"] != "oauth"]:  # signed in apart
            raise ValueError(f"{declared[gaps[0]]['label']}: is required")
        check = None
        if test := connector.manifest.get("setup", {}).get("test"):
            env = setup.environment(
                connector.manifest,
                self._signed_in(connector, now_shared, now_world),
                self.data_dir,
            )
            blocked: list[str] = []
            try:
                answer = self._tool(connector, test, {}, env, blocked=blocked)
                ok = answer.get("ok") is True
                said = str(answer.get("message") or "")
                check = KeyCheck(ok, said or ("The setup works." if ok else "The test failed."))
            except ConnectorError as exc:
                check = KeyCheck(False, str(exc))
            if blocked:  # the Connectors page shows the test's message
                said = f"{check.message} The sandbox blocked: {'; '.join(blocked)}."
                check = KeyCheck(check.ok, said)
            if not check.ok:
                return check
        self.setups.put(name, world_id, now_shared, now_world)
        return check

    # OAuth sign-in for an `oauth` Setup field (spec V2, OAuth)

    def start_sign_in(
        self, world_id: str, name: str, key: str, redirect_uri: str, bound_to: str
    ) -> str:
        """Where to send the browser to sign in to the package's oauth field `key`. The one-time
        state is bound to `bound_to`, a digest of the session asking, and lasts ten minutes.
        Raises ValueError when the field is unknown, or its app's client ID or a Setting its
        `authorize_settings` names is not saved."""
        connector, shared, world = self.setup_values(world_id, name)
        field = self._oauth_field(connector, key)
        client_id = shared.get(f"{key}_client_id")
        if not client_id:
            raise ValueError(f"{field['label']}: save its client ID first, then sign in")
        resolved = setup.resolve(connector.manifest, shared, world)
        labels = {f["key"]: f["label"] for f in connector.manifest["config"]}
        settings = {}
        for param, setting in field["oauth"].get("authorize_settings", {}).items():
            if not resolved.get(setting):
                raise ValueError(f"{field['label']}: set {labels[setting]} first, then sign in")
            settings[param] = str(resolved[setting])
        state, verifier = secrets.token_urlsafe(32), oauth.new_verifier()
        now = time.monotonic()
        self._sign_ins = {s: p for s, p in self._sign_ins.items() if p["until"] > now}
        self._sign_ins[state] = {
            "world_id": world_id,
            "name": name,
            "key": key,
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "bound_to": bound_to,
            "until": now + 600,
        }
        return oauth.authorize_url(field, client_id, redirect_uri, state, verifier, settings)

    def sign_in_for(self, state: str, bound_to: str) -> dict[str, Any]:
        """The sign-in `state` names, used up, when it is current and began in the same session.
        Raises ValueError otherwise."""
        pending = self._sign_ins.pop(state, None)
        if (
            pending is None
            or pending["until"] < time.monotonic()
            or not hmac.compare_digest(pending["bound_to"], bound_to)
        ):
            raise ValueError(
                "This sign-in is stale or began in another browser. Start it again from the"
                " Connectors page."
            )
        return pending

    def finish_sign_in(self, pending: dict[str, Any], code: str) -> None:
        """Trade the provider's code for the token set and store it as the field's Credential:
        shared, or the world's own for a field set per world. A field with `finish` stores what
        the package's `signed_in` tool makes of it instead (`_finish`). Raises ValueError (or
        oauth.SignInNeeded) saying why, never with a token in it."""
        world_id, name, key = pending["world_id"], pending["name"], pending["key"]
        connector, shared, _ = self.setup_values(world_id, name)
        field = self._oauth_field(connector, key)
        client = (
            str(shared.get(f"{key}_client_id", "")),
            str(shared.get(f"{key}_client_secret", "")),
        )
        tokens = oauth.exchange(field, client, code, pending["verifier"], pending["redirect_uri"])
        if field["oauth"].get("finish"):
            tokens = self._finish(connector, field, client, tokens["access_token"])
        self.setups.put_value(name, self._token_world(connector, field), key, tokens)
        log.info("%s signed in to %s for %s", world_id, name, key)

    def _finish(
        self, connector: Connector, field: dict[str, Any], client: tuple[str, str], token: str
    ) -> dict[str, Any]:
        """The Credential the package's `signed_in` tool makes of the provider's access token
        (ADR 0029), run in its process with its other Setup values. Raises ValueError, or
        oauth.SignInNeeded for an `auth_failed` one, with the tool's message, tokens blanked."""
        resolved = self._signed_in(
            connector, *self.setups.values(connector.name, str(connector.world_id))
        )
        resolved.pop(field["key"], None)
        env = setup.environment(connector.manifest, resolved, self.data_dir)
        arguments = {"access_token": token, "client_id": client[0], "client_secret": client[1]}
        try:
            out = self._tool(connector, "signed_in", arguments, env, marks=False)
        except ConnectorError as exc:
            why = str(exc).replace(token, "[token]")
            if client[1]:
                why = why.replace(client[1], "[secret]")
            if oauth.is_auth_failure(why):
                raise oauth.SignInNeeded(f"{field['label']}: {why}") from None
            raise ValueError(f"{field['label']}: {why}") from None
        expires = out.get("expires_at")
        if not isinstance(out.get("access_token"), str) or not (
            expires is None or isinstance(expires, int | float)
        ):
            raise ValueError(f"{field['label']}: {connector.name} answered no Credential")
        kept = {"access_token": out["access_token"]}
        return kept if expires is None else {**kept, "expires_at": expires}

    def sign_in_needed(self, connector: Connector) -> list[str]:
        """Keys of the package's oauth fields whose token set the provider refused."""
        if connector.version is None or connector.world_id is None:
            return []
        try:
            shared, world = self.setups.values(connector.name, connector.world_id)
        except PermissionError:
            return []
        resolved = setup.resolve(connector.manifest, shared, world)
        return [
            f["key"]
            for f in setup.fields(connector.manifest)
            if setup.needs_sign_in(f, resolved.get(f["key"]))
        ]

    def _oauth_field(self, connector: Connector, key: str) -> dict[str, Any]:
        for f in connector.manifest.get("config", []):
            if f["key"] == key and f["type"] == "oauth":
                return dict(f)
        raise ValueError(f"{connector.name} has no sign-in field {key}")

    def _token_world(self, connector: Connector, field: dict[str, Any]) -> str | None:
        # ponytail: a shared oauth field signs in once for every world; no per-world override.
        return connector.world_id if setup.scope(field) == "world" else None

    def _signed_in(
        self, connector: Connector, shared: setup.Values, world: setup.Values
    ) -> setup.Values:
        """The package's resolved values with each oauth token set swapped for a current access
        token: refreshed first when it is near expiry, the refreshed set stored (and set in
        `shared` or `world`). A refused refresh marks the field for sign-in again."""
        resolved = setup.resolve(connector.manifest, shared, world)
        with self._tokens:
            for f in connector.manifest.get("config", []):
                tokens = resolved.get(f["key"])
                if f["type"] != "oauth" or not isinstance(tokens, dict):
                    continue
                where = world if setup.scope(f) == "world" else shared
                key = f["key"]
                client = (
                    str(shared.get(f"{key}_client_id", "")),
                    str(shared.get(f"{key}_client_secret", "")),
                )
                try:
                    now = oauth.fresh(f, client, tokens)
                except oauth.SignInNeeded as exc:
                    if not tokens.get("needs_sign_in"):  # said once, when the mark is stored
                        log.warning("%s needs sign-in again: %s", connector.name, exc)
                    now = {**tokens, "needs_sign_in": True}
                except ValueError as exc:
                    raise ConnectorError(str(exc)) from None
                if now != tokens:
                    where[key] = now
                    self.setups.put_value(connector.name, self._token_world(connector, f), key, now)
                resolved[key] = now if now.get("needs_sign_in") else now["access_token"]
        return resolved

    def _tool(
        self,
        connector: Connector,
        tool: str,
        arguments: dict[str, Any],
        env: dict[str, str],
        stage: Stage | None = None,
        blocked: list[str] | None = None,
        marks: bool = True,
        grants: Grants | None = None,
    ) -> dict[str, Any]:
        """Call one tool in a session of its own (`_open`)."""
        with self._open(connector, env, stage, blocked, marks, grants=grants) as call:
            return call(tool, arguments)

    @contextmanager
    def _open(
        self,
        connector: Connector,
        env: dict[str, str],
        stage: Stage | None = None,
        blocked: list[str] | None = None,
        marks: bool = True,
        login: str | None = None,
        grants: Grants | None = None,
    ) -> Iterator[Caller]:
        """A session with the connector's process, in the sandbox (`confine`); what the sandbox
        blocked is reported after each call and at the end (and added to `blocked`). A
        package's tool failing with an `auth_failed` message marks its oauth fields for sign-in
        again (oauth.is_auth_failure), unless `marks` is False, as for a sign-in's own call.
        `login`, the World Login the stage names, is handed to this process alone (`_hand`)."""
        handoff, extra, handed = None, None, None
        if login is not None:
            assert stage is not None  # only a stage names a login
            extra, handed = self._hand(connector, login, stage)
            env = dict(env)  # the login file's name joins it once placed
        confined, sandboxed = self.confine(connector, env, stage, extra=extra, grants=grants)
        if handed is not None:
            assert stage is not None
            handoff = self._place_session(connector, confined, handed, env, stage)
        if stage is not None and confined is not None:
            self._watch(connector, confined, stage, handed)

        def report() -> None:
            whose = {"run_id": stage[0]} if stage else {"world_id": connector.world_id}
            if confined and (lines := scrub.value(confined.blocked(), **whose)):
                self.on_blocked(connector, stage, lines)
                if blocked is not None:
                    blocked.extend(lines)

        def caller(call: Caller) -> Caller:
            def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                try:
                    answer = call(name, arguments)
                    said = answer.get(LOGIN_RESULT) if isinstance(answer, dict) else None
                    if handoff is not None and isinstance(said, str):
                        handoff.result = said
                    if stage is not None and (why := self.checks.failure(stage[1])):
                        raise ConnectorError(why)
                    return answer
                except ConnectorError as exc:
                    if marks and connector.version is not None and oauth.is_auth_failure(str(exc)):
                        if self._needs_sign_in(connector):  # a stage waits for the sign-in
                            raise NeedsSetup(str(exc), connector.name, sign_in=True) from exc
                    raise
                finally:
                    report()

            return tool

        try:
            with self.transport.session(sandboxed, env) as call:
                yield caller(call)
        finally:
            report()
            if confined is not None:
                self.checks.unwatch(confined.folder / "home")
            if handoff is not None:
                self._settle_login(handoff)

    def _watch(
        self, connector: Connector, confined: Confined, stage: Stage, handed: Handed | None
    ) -> None:
        """Watch a stage process's scratch folder for the Person Checks it asks for."""
        assert connector.world_id is not None
        login = handed.login if handed else None
        site = login.domains[0] if login else None
        self.checks.watch(
            confined.folder / "home", connector.world_id, stage, connector.name,
            login.name if login else None, site,
        )  # fmt: skip

    # World Logins (spec: World Logins And Browser Connector)

    def _hand(self, connector: Connector, login: str, stage: Stage) -> tuple[Grants, Handed]:
        """The login's values, and the network it adds (its domains), for a package that
        accepts one (`_place_session` writes them for its process). Raises ConnectorError when
        it does not, or the world has no such login any more."""
        if not accepts_login(connector):
            raise ConnectorError(f"{connector.name} does not accept a login")
        if not connector.command:
            raise ConnectorError(f"{connector.name}: a login reaches only a package the box runs")
        assert connector.world_id is not None
        try:
            handed = self.logins.hand(connector.world_id, login)
        except KeyError:
            raise ConnectorError(
                f"this world has no login named {login} any more: add it on Settings, or take"
                " it out of the stage"
            ) from None
        # its values are the stage's secrets now: scrubbed wherever its output goes
        run_id, stage_id = stage
        self._since.setdefault(stage_id, time.time() - 1)
        secrets_ = [handed.password, handed.totp, *scrub.cookies(handed.session)]
        scrub.add(stage_id, run_id, login, secrets_, handed.login.username, connector.world_id)
        return Grants(domains=list(handed.login.domains)), handed

    def _place_session(
        self,
        connector: Connector,
        confined: Confined | None,
        handed: Handed,
        env: dict[str, str],
        stage: Stage,
    ) -> _Handoff:
        """The login's values and its Saved Session written, mode 600, in the process's own
        scratch folder before it starts. Only the file's path joins `env` (SWARMIFY_LOGIN_FILE),
        which may reach an agent runtime's command line; the sandbox's launcher reads the file,
        deletes it and hands the values to the process as its environment (LOGIN_ENV)."""
        assert confined is not None and connector.world_id is not None  # `_hand` checked
        home = confined.folder / "home"
        if handed.session is not None:
            safefile.write_in(home, SESSION_IN, handed.session.encode())
        values = kernel_settings.both(
            {
                "SWARMIFY_LOGIN_NAME": handed.login.name,
                "SWARMIFY_LOGIN_DOMAINS": ",".join(handed.login.domains),
                "SWARMIFY_LOGIN_USERNAME": handed.login.username,
                "SWARMIFY_LOGIN_PASSWORD": handed.password,
                **({"SWARMIFY_LOGIN_TOTP": handed.totp} if handed.totp else {}),
                "SWARMIFY_LOGIN_SESSION": str(home / SESSION_IN),
            }
        )
        safefile.write_in(home, LOGIN_FILE, json.dumps(values).encode())
        env.update(kernel_settings.both({"SWARMIFY_LOGIN_FILE": str(home / LOGIN_FILE)}))
        return _Handoff(connector.world_id, stage, connector.name, handed.login.name, home)

    def _settle_login(self, handoff: _Handoff) -> None:
        """Once the process ended: keep the session it saved, delete both session files at once
        (not at the scratch folder's daily prune) and record `login.used`, with no values."""
        saved = _saved_session(handoff.home)
        if saved is not None:
            self.logins.keep_session(handoff.world_id, handoff.login, saved)
            run_id, stage_id = handoff.stage
            scrub.add(
                stage_id, run_id, handoff.login, scrub.cookies(saved), world_id=handoff.world_id
            )
        for name in (SESSION_IN, SESSION_OUT, LOGIN_FILE):
            safefile.remove(handoff.home, name)
        run_id, stage_id = handoff.stage
        self.logins.used(
            handoff.world_id, run_id, stage_id, handoff.package, handoff.login, handoff.result
        )

    def settle(self, world_id: str, run_id: str, stage_id: str) -> None:
        """A stage has ended: the logins its swarm's tool servers received settle, a secret in
        any text file it wrote is replaced (UTF-8 files under 5 MB; binaries are skipped), and
        its secrets are forgotten."""
        self.checks.unwatch_stage(stage_id)
        for handoff in self._handoffs.pop((run_id, stage_id), []):
            self._settle_login(handoff)
        since = self._since.pop(stage_id, None)
        if scrub.holds(stage_id):
            world = self.data_dir / "worlds" / world_id
            _scrub_files(world / "runs" / run_id / stage_id, stage_id)
            # its packages' Owned Folders are the world's assets: what changed while it ran
            _scrub_files(world / "assets", stage_id, since)
        scrub.drop(stage_id)

    # The sandbox (ADR 0021)

    def confine(
        self,
        connector: Connector,
        env: Mapping[str, str],
        stage: Stage | None = None,
        argv: list[str] | None = None,
        extra: Grants | None = None,
        session: bool = True,
        grants: Grants | None = None,
    ) -> tuple[Confined | None, Connector]:
        """The connector with its command (or `argv`) wrapped to run in the sandbox with what it
        may use (`grants`, made by `environment` or else here the same way, plus `extra`), and
        where its blocked attempts land; a URL connector, which runs elsewhere, as it is. Raises
        ConnectorError when the sandbox cannot start."""
        command = argv or connector.command
        if not command:
            return None, connector
        grants = grants or self.grants(connector, env, stage)
        if extra:
            grants = replace(
                grants,
                reads=[*grants.reads, *extra.reads],
                writes=[*grants.writes, *extra.writes],
                domains=[*grants.domains, *extra.domains],
                env={**grants.env, **extra.env},
            )
        cwd = Path(connector.folder) if connector.folder else None
        try:
            confined = self.packages.sandbox.wrap(command, cwd, grants, env, session=session)
        except SandboxUnavailable as exc:
            raise ConnectorError(f"{connector.name}: {exc}") from exc
        return confined, replace(connector, command=confined.argv, folder=str(confined.cwd))

    def environment(
        self,
        connector: Connector,
        stage: Stage | None = None,
        config: dict[str, Any] | None = None,
    ) -> Environment:
        """What the package's process gets for its world and, given one, the run's stage (spec
        Disposable Runs, section 15): its Setup env, where the world's assets are
        (`SWARMIFY_ASSETS`, for a process the box starts), the call's files params
        (`files_params.files`, with `config`'s own params) and its sandbox grants (`grants`). A
        stage call, a Build Session's lent tools and its render, `health` and Preflight all take
        it from here, so none is missing a key or a grant another has. Raises ConnectorError as
        `_env` does."""
        env = self._env(connector)
        params = dict((config or {}).get("params") or {})
        if connector.world_id and connector.command:
            world = self.data_dir / "worlds" / connector.world_id
            env.update(kernel_settings.both({"SWARMIFY_ASSETS": str(world / "assets")}))
            params = files_params.files(world, connector.world_id, stage, config)
        return Environment(env, params, self.grants(connector, env, stage))

    def grants(
        self, connector: Connector, env: Mapping[str, str], stage: Stage | None = None
    ) -> Grants:
        """What a connector's process may use besides its package folder (ADR 0021): its
        Owned Folders (read and write, but its Templates folder read only), the data directory's
        folders its Manifest declares and the folders its `path` Settings name, and links in
        those (read), the run's folders when it runs for a stage (reading the run's, writing its
        stage's), and the hosts its Manifest declares plus those of its Services' URLs. A local
        package (the add form's) may also use the folders its command names."""
        m, world_id = connector.manifest, connector.world_id or ""
        world = self.data_dir / "worlds" / world_id
        permissions = m.get("permissions", {})
        network, gpu = list(permissions.get("network", [])), permissions.get("gpu", False)
        grants = Grants(domains=network, gpu=gpu, resources=resource_names(m))
        for f in m.get("owned_folders", []):
            folder = world / "assets" / f["folder"]
            folder.mkdir(parents=True, exist_ok=True)
            grants.reads.append(folder)
            # its Templates it only reads: a render reads one in place, the core adds them
            if f["folder"] != m.get("templates", {}).get("folder"):
                grants.writes.append(folder)
        for name in permissions.get("folders", []):
            grants.reads.append(self.data_dir / name.replace("{world}", world_id))
        by_key = {f["key"]: f for f in setup.fields(m)}
        for f in by_key.values():
            if f["type"] == "path" and (folder := self._grantable(env.get(setup.env_name(f)))):
                grants.reads.append(folder)
                # a link the operator put in it (a template kept in its own folder) is followed
                links = (p for p in folder.iterdir() if p.is_symlink())
                grants.reads += [t for p in links if (t := self._grantable(str(p)))]
        for service in m.get("services", []):
            urls = env.get(setup.env_name(by_key[service["url"]]), "")
            grants.domains += [h for u in urls.split(",") if (h := domain(u))]
        if connector.version and self.packages.source(connector.name, connector.version) == LOCAL:
            for arg in connector.command:
                if not arg.startswith("/"):
                    continue
                named = Path(arg)
                if folder := self._grantable(str(named.parent if named.is_file() else named)):
                    grants.reads.append(folder)
                    if not named.is_file():  # a folder it works in, as a notes server's
                        grants.writes.append(folder)
        if stage:
            run = world / "runs" / stage[0]
            (run / stage[1]).mkdir(parents=True, exist_ok=True)
            grants.reads.append(run)
            grants.writes.append(run / stage[1])
            grants.env = self.identity(world_id, stage)
        return grants

    def identity(self, world_id: str, stage: Stage) -> dict[str, str]:
        """What tells a package process the run, the top run and the stage it works for, and
        where that stage's folder is (writable only by a process confined to the stage)."""
        run_id, stage_id = stage
        folder = self.data_dir / "worlds" / world_id / "runs" / run_id / stage_id
        return kernel_settings.both(
            {
                "SWARMIFY_RUN_ID": run_id,
                "SWARMIFY_RUN_ROOT": self.root_of(run_id),
                "SWARMIFY_STAGE_ID": stage_id,
                "SWARMIFY_STAGE_DIR": str(folder),
            }
        )

    def _grantable(self, value: str | None) -> Path | None:
        """A folder an operator named (a `path` Setting, a local package's command) when the
        sandbox may grant it: an existing folder, never the data directory, one holding it or
        the home folder, nor the sandbox's own folder. Files are never granted, so no
        `setup.json` or `.env` either."""
        if not value:
            return None
        path = Path(value).expanduser().resolve()
        data, home = self.data_dir.resolve(), Path.home().resolve()
        if not path.is_dir() or data.is_relative_to(path) or home.is_relative_to(path):
            return None
        return None if path.is_relative_to(self.packages.sandbox.scratch) else path

    def drain(self) -> None:
        """Report what the sandbox blocked in the processes others started, and forget those
        whose scratch folder is gone."""
        for connector, confined in self._watched:
            if lines := confined.blocked():
                self.on_blocked(connector, None, lines)
        self._watched = [(c, w) for c, w in self._watched if w.folder.is_dir()]

    def _needs_sign_in(self, connector: Connector) -> bool:
        """Mark each of the package's oauth fields signed in for sign-in again; False when it
        has none signed in, so no sign-in can fix the failure."""
        assert connector.world_id is not None
        marked_any = False
        with self._tokens:
            shared, world = self.setups.values(connector.name, connector.world_id)
            for f in connector.manifest.get("config", []):
                where = world if setup.scope(f) == "world" else shared
                tokens = where.get(f["key"])
                if f["type"] == "oauth" and isinstance(tokens, dict):
                    marked = {**tokens, "needs_sign_in": True}
                    self.setups.put_value(
                        connector.name, self._token_world(connector, f), f["key"], marked
                    )
                    marked_any = True
                    log.warning(
                        "%s reported an auth failure: %s needs sign-in", connector.name, f["key"]
                    )
        return marked_any

    def find(
        self, world_id: str, name: str, pins: Mapping[str, str] | None = None
    ) -> Connector | None:
        return next((c for c in self.list_all(world_id, pins) if c.name == name), None)

    def type_schema(
        self, world_id: str, name: str, pins: Mapping[str, str] | None = None
    ) -> dict[str, Any] | None:
        """The JSON Schema of type `name` as the world's connectors declare it for this world;
        None when none does, or two declare it differently (the workflow check reports that)."""
        found = [
            self.for_world(world_id, c)[0][name]
            for c in self.list_all(world_id, pins)
            if name in c.types
        ]
        return found[0] if found and all(f == found[0] for f in found) else None

    def for_world(self, world_id: str, connector: Connector) -> tuple[dict[str, Any], str]:
        """The connector's declared types as it answers them for this world, and its note for
        the planner (issue 140). Its `world_types` tool gets the world's id and assets folder;
        each type it declares and answers with a JSON Schema takes that schema, every other
        keeps the declared one, as do all when the tool fails. The core never reads inside a
        schema, so a world-dependent enum means nothing to it."""
        if not connector.world_types:
            return connector.types, ""
        assets = self.data_dir / "worlds" / world_id / "assets"  # the run's `assets_path`
        args = {"world": world_id, "assets_path": str(assets)}
        try:
            answer = self._tool(connector, connector.world_types, args, self._env(connector))
        except ConnectorError as exc:
            log.warning("%s could not answer its types for %s: %s", connector.name, world_id, exc)
            return connector.types, ""
        answered = answer.get("types")
        types = dict(connector.types)
        for name, schema in answered.items() if isinstance(answered, dict) else ():
            if name in types and isinstance(schema, dict) and _is_schema(schema):
                types[name] = schema
        note = answer.get("note")
        return types, note.strip() if isinstance(note, str) else ""

    def draft(
        self,
        world_id: str,
        name: str,
        kind: str,
        server: str,
        credentials: list[str],
        stage_types: list[str],
        declared: dict[str, Any] | None = None,
        input_types: list[str | None] | None = None,
        world_types: str | None = None,
        network: list[str] | None = None,
    ) -> Connector:
        """A validated, unsaved connector, as the add form describes it, `network` the hosts
        its sandbox lets it reach (ADR 0021), its registry's added when npx or uvx fetches it.
        Raises ValueError naming the first problem."""
        name, server = name.strip(), server.strip()
        if not NAME.match(name):
            raise ValueError("a name is lower_snake_case, as workflows call it: fal_video")
        if name in AGENT_TOOLS:
            raise ValueError(f"'{name}' is an Agent Tool the core gives swarm stages")
        if name == SESSION_FILL:
            raise ValueError(f"'{name}' is reserved: a Skill Pack request filled by the session")
        if name in self.storage.enabled_packages(world_id):
            raise ValueError(f"'{name}' is a Connector Package this world enables already")
        if kind not in KINDS:
            raise ValueError(f"kind is one of {', '.join(KINDS)}")
        if not server:
            raise ValueError("give an MCP command or a URL")
        url = server if server.startswith(("http://", "https://")) else None
        try:
            command = [] if url else shlex.split(server)
        except ValueError as exc:
            raise ValueError(f"cannot read the command: {exc}") from exc
        bad = [n for n in credentials if not KEY_NAME.match(n)]
        if bad:
            raise ValueError(f"credential names are UPPER_SNAKE_CASE: {', '.join(bad)}")
        types = [t for t in STAGE_TYPES if t in stage_types]
        if not types or len(types) != len(set(stage_types)):
            raise ValueError(f"allowed stage types are some of {', '.join(STAGE_TYPES)}")
        if kind == "publish" and types != ["connector"]:
            raise ValueError("a publish connector runs only in connector stages, after a gate")
        declared, input_types = declared or {}, input_types or []
        for type_name, schema in declared.items():
            if not TYPE_NAME.match(type_name):
                raise ValueError(f"a type name is lower_snake_case, as output_type: {type_name!r}")
            try:
                validator_for(schema).check_schema(schema)
            except SchemaError as exc:
                raise ValueError(f"type {type_name} is not a JSON Schema: {exc.message}") from exc
        unknown = [t for t in input_types if t is not None and t not in declared]
        if unknown:
            raise ValueError(f"input types it does not declare: {', '.join(unknown)}")
        world_types = (world_types or "").strip() or None
        if world_types and not declared:
            raise ValueError("world_types answers declared types: declare types first")
        hosts = [h.strip().lower() for h in network or [] if h.strip()]
        if bad := [h for h in hosts if not DOMAIN.match(h)]:
            raise ValueError(f"network domains are hosts, as api.example.com: {', '.join(bad)}")
        hosts = _network(command, hosts)
        return Connector(
            new_id("conn"),
            world_id,
            name,
            kind,  # type: ignore[arg-type]  # checked against KINDS above
            command,
            url,
            list(dict.fromkeys(credentials)),
            types,
            created_at=_now(),
            types=declared,
            input_types=list(input_types),
            world_types=world_types,
            manifest={"permissions": {"network": hosts}} if hosts else {},
        )

    def test(self, connector: Connector, secrets: dict[str, str]) -> list[Tool]:
        """Start a drafted server once with its keys, in the sandbox with the network domains
        it declares, and return its tools. Saves nothing."""
        env = self._env(connector, self._keys(connector, secrets))
        confined, sandboxed = self.confine(connector, env)
        try:
            return self.transport.list_tools(sandboxed, env)
        finally:
            if confined and (lines := confined.blocked()):
                self.on_blocked(connector, None, lines)

    def add(self, connector: Connector, secrets: dict[str, str]) -> Connector:
        """Install a drafted connector as a local Connector Package, enable it in its world and
        save its keys as the package's shared Setup values. Raises ManifestError, or
        PermissionError for a setup or credentials file others can read."""
        assert connector.world_id is not None
        keys = self._keys(connector, secrets)  # surfaces a bad file mode before anything is saved
        shared, world = self.setups.values(connector.name, connector.world_id)
        version = self.packages.install_local(_local_manifest(connector)).version
        self.storage.enable_package(connector.world_id, connector.name, version, _now())
        self.setups.put(
            connector.name,
            connector.world_id,
            shared | {k.lower(): v for k, v in keys.items()},
            world,
        )
        found = self.find(connector.world_id, connector.name)
        assert found is not None
        return found

    def _keys(self, connector: Connector, secrets: dict[str, str]) -> dict[str, str]:
        """Each of a drafted connector's key names to its value: as entered, else its package's
        saved one, else the credentials file's. Names with none are left out."""
        assert connector.world_id is not None
        saved, _ = self.setups.values(connector.name, connector.world_id)
        file = self.credentials.read()
        out = {}
        for n in connector.credentials:
            if value := secrets.get(n) or saved.get(n.lower()) or file.get(n):
                out[n] = value
        return out

    def adopt_world_connectors(self) -> None:
        """The one-time move of every connector a world added before Connector Packages (issue
        211): each becomes a local package enabled for its world, its keys copied from the
        credentials file into its Setup, and its row goes, so workflows calling it by name run
        unchanged. The keys then leave the file unless a row still there uses them. A row that
        cannot move is logged and kept. The rows are read from the `connectors` table of
        migration 0005 (`Storage.world_connectors`), left only for this move."""
        moved: set[str] = set()
        for c in self.storage.world_connectors():
            try:
                self.add(c, {})
            except (ValueError, InstallError) as exc:  # ManifestError is a ValueError
                log.warning("could not move %s of %s to a package: %s", c.name, c.world_id, exc)
                continue
            self.storage.delete_connector(c.id)
            moved.update(c.credentials)
        kept = {n for c in self.storage.world_connectors() for n in c.credentials}
        self.credentials.remove(moved - kept)

    def require_setup(self, connector: Connector) -> None:
        """Raise NeedsSetup when the package could not start for its Setup, as `_env` does."""
        if connector.version is not None:
            self._env(connector)

    def missing(self, connector: Connector) -> list[str]:
        """The keys of the package's required Setup fields that resolve to nothing in its
        world."""
        try:
            return setup.missing(connector.manifest, self._resolved(connector))
        except PermissionError:
            return [f["key"] for f in setup.fields(connector.manifest) if f.get("required")]

    def delete_world(self, world_id: str) -> None:
        self.storage.delete_world(world_id)
        self.setups.delete_world(world_id)
        self.logins.delete_world(world_id)

    def secret_names(self, world_id: str) -> list[str]:
        """Every key name a coding session must not see: those in the file and those any of
        the world's connectors declares."""
        try:
            saved = set(self.credentials.read())
        except PermissionError:
            saved = set()
        named = {n for c in self.list_all(world_id) for n in c.credentials}
        return sorted(
            saved | named | set(LOGIN_ENV) | {"SWARMIFY_LOGIN_FILE", "KRIFLOW_LOGIN_FILE"}
        )

    def agent_servers(
        self,
        world_id: str,
        names: list[str],
        pins: Mapping[str, str] | None = None,
        stage: Stage | None = None,
        run: Stage | None = None,
        login: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """The standard MCP server config of each named connector that has a server, with its
        credentials: what a swarm stage's agents or a Build Session connect to. With `stage`
        each runs confined to it, as a connector stage's process: reading the run's folders and
        writing the stage's (a build's folder in it). A command's process also gets
        `SWARMIFY_ASSETS`, the world's assets folder, where its Owned Folders are; it grants
        nothing. A command's config also names, as `stderr`, the file its last stderr lines land
        in, for the session to show when it fails to start; not MCP's, so the runtime takes it
        out before handing the config on. `run`, the (run, stage) it works for without being
        confined to it (a swarm stage's), names its run identity and lends it the run's folders
        to read, never to write; every command's process
        gets its Manifest's Resources. `login`, the World Login a swarm stage names, goes to
        each server whose package accepts one, which then runs confined to the stage. Raises
        ConnectorError when one is missing a credential or the login is gone."""
        servers: dict[str, dict[str, Any]] = {}
        for name in names:
            connector = self.find(world_id, name, pins)
            if connector is None or not connector.has_server:
                continue
            if connector.url:
                headers = self._env(connector)
                servers[name] = {"type": "http", "url": connector.url, "headers": headers}
                continue
            where, handed = stage, None
            made = self.environment(connector, where)
            env = made.env
            if login is not None and accepts_login(connector) and (where := stage or run):
                known, handed = self._hand(connector, login, where)
            elif run and not stage:  # its run's folders to read (an earlier stage's files)
                folder = self.data_dir / "worlds" / world_id / "runs" / run[0]
                folder.mkdir(parents=True, exist_ok=True)
                known = Grants(reads=[folder], env=self.identity(world_id, run))
            else:
                known = None
            grants = made.grants if where == stage else None  # a login confines to `run`
            confined, sandboxed = self.confine(connector, env, where, extra=known, grants=grants)
            assert confined is not None  # it has a command
            self._watched.append((connector, confined))
            if handed is not None and where is not None:
                handoff = self._place_session(connector, confined, handed, env, where)
                self._handoffs.setdefault(where, []).append(handoff)
            if where := stage or run:
                self._watch(connector, confined, where, handed)
            servers[name] = {
                "type": "stdio",
                "command": sandboxed.command[0],
                "args": sandboxed.command[1:],
                "env": env,
                "stderr": str(confined.folder / STDERR),
            }
        return servers

    def _resolved(self, connector: Connector) -> setup.Values:
        assert connector.world_id is not None
        shared, world = self.setups.values(connector.name, connector.world_id)
        return setup.resolve(connector.manifest, shared, world)

    def _env(
        self, connector: Connector, extra: dict[str, str] | None = None, complete: bool = True
    ) -> dict[str, str]:
        """The process environment. A package's must hold every required Setup value unless
        `complete` is False, as for a publish `preview`, which needs no account. A connector the
        add form drafted, not yet a package, gets the keys in `extra`."""
        if connector.version is not None:
            # A package gets exactly its own Setup values for the world it runs for (ADR 0024).
            assert connector.world_id is not None
            # ponytail: the access token is fresh when the process starts; a swarm stage's agents
            # holding one server longer than the token lives would need the server to re-read it.
            resolved = self._signed_in(
                connector, *self.setups.values(connector.name, connector.world_id)
            )
            if complete and (gaps := setup.missing(connector.manifest, resolved)):
                oauth_keys = {
                    f["key"] for f in setup.fields(connector.manifest) if f["type"] == "oauth"
                }
                raise NeedsSetup(
                    f"{connector.name} needs its Setup on the Connectors page: {', '.join(gaps)}",
                    connector.name,
                    sign_in=any(k in oauth_keys for k in gaps),
                )
            return setup.environment(connector.manifest, resolved, self.data_dir)
        values = extra or {}
        missing = [n for n in connector.credentials if not values.get(n)]
        if missing:
            raise ConnectorError(f"{connector.name} needs {', '.join(missing)}")
        return {n: values[n] for n in connector.credentials}

    def health(self, connector: Connector) -> list[HealthCheck]:
        """Whether each Service a package declares answers, then what the connector's `health`
        tool finds. Empty for one with neither. Raises ConnectorError when the tool cannot be
        called."""
        checks = self.services(connector)
        if not connector.health:
            return checks
        made = self.environment(connector)
        answer = self._tool(connector, connector.health, {}, made.env, grants=made.grants)
        return checks + [
            HealthCheck(str(c.get("name", "")), bool(c.get("ok")), str(c.get("message", "")))
            for c in answer.get("checks") or []
            if isinstance(c, dict)
        ]

    def preflight(self, connector: Connector) -> list[HealthCheck]:
        """The checks that failed when the package was asked, before a run's first stage, whether
        the run can work (spec Disposable Runs, section 14): its Manifest's `preflight` tool, else
        its `health` tool, called as a stage's process is (`environment`) with
        `preflight: true`. Only a check answered with `ok: false` counts: no such tool, a call
        that errors or outlasts PREFLIGHT_SECONDS, or an answer of another shape is logged and
        fails nothing, so a run that works today still does. A passing answer is kept for
        PREFLIGHT_KEEP seconds per (package version, world, Setup revision); a failing one is
        not, so a fix outside Setup (a file put back) counts at once."""
        tool = cache.preflight(connector.manifest) or connector.health
        if not tool or not connector.world_id:
            return []
        try:
            values = self.setups.values(connector.name, connector.world_id)
        except PermissionError:
            values = ({}, {})
        revision = hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode())
        key = (connector.name, str(connector.version), connector.world_id, revision.hexdigest())
        now = time.monotonic()
        if (kept := self._preflights.get(key)) and now - kept[0] < PREFLIGHT_KEEP:
            return kept[1]

        def ask() -> dict[str, Any]:
            made = self.environment(connector)
            arguments = {**made.params, "preflight": True}
            return self._tool(connector, tool, arguments, made.env, grants=made.grants)

        # ponytail: a call past the timeout is left to finish in its thread; its process ends
        # with it. Cancel the session instead if hung preflights ever pile up.
        pool = ThreadPoolExecutor(1)
        try:
            answer = pool.submit(ask).result(timeout=PREFLIGHT_SECONDS)
        except Exception as exc:
            log.warning("%s: preflight %s fails nothing: %s", connector.name, tool, exc)
            return []
        finally:
            pool.shutdown(wait=False)
        checks = answer.get("checks") if isinstance(answer, dict) else None
        if not isinstance(checks, list):
            log.warning("%s: preflight %s answered no checks list", connector.name, tool)
            return []
        failed = [
            HealthCheck(str(c.get("name", "")), False, str(c.get("message", "")))
            for c in checks
            if isinstance(c, dict) and c.get("ok") is False
        ]
        if not failed:
            self._preflights[key] = (now, [])
        return failed

    def services(self, connector: Connector) -> list[HealthCheck]:
        """A GET of each declared Service's `health` path, one check per URL its Setting holds
        (a comma-separated list is several, as one per engine). Kriflow never starts or
        stops a Service (ADR 0026); the operator runs them."""
        try:
            resolved = self._resolved(connector)
        except PermissionError:
            resolved = {}
        checks = []
        with httpx.Client(timeout=3) as http:
            for service in connector.manifest.get("services", []):
                for url in str(resolved.get(service["url"]) or "").split(","):
                    if not (url := url.strip().rstrip("/")):
                        continue
                    try:
                        http.get(url + service.get("health", "")).raise_for_status()
                        checks.append(HealthCheck(url, True, "up"))
                    except (httpx.HTTPError, httpx.InvalidURL) as exc:
                        checks.append(HealthCheck(url, False, str(exc) or type(exc).__name__))
        return checks

    def review_feeds(self, world_id: str) -> list[tuple[str, str, str]]:
        """(package, label, URL) of each Review Feed (Manifest `reviews`) the world's packages
        declare whose URL Setting is filled in. None filled in is the feature off."""
        out = []
        for c in self.list_all(world_id):
            if not (feed := c.manifest.get("reviews")):
                continue
            try:
                base = str(self._resolved(c).get(feed["url"]) or "").strip().rstrip("/")
            except PermissionError:
                continue
            if base:
                out.append((c.name, feed["label"], base + feed.get("path", "")))
        return out

    # Remote Approvals: a notify connector posts gates and delivers their answers

    def remote_approvers(self, world_id: str) -> list[Connector]:
        """The world's connectors offering the `remote_approvals` Capability with their Setup
        done: those a gate is posted through."""
        return [
            c
            for c in self.list_all(world_id)
            if "remote_approvals" in c.manifest.get("capabilities", []) and not self.missing(c)
        ]

    def ask(self, connector: Connector, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call one of a connector's Capability tools, as `post_gate`. Raises ConnectorError."""
        return self._tool(connector, tool, arguments, self._env(connector))

    def listeners(self) -> list[tuple[Connector, dict[str, str]]]:
        """Each long-lived process (a Manifest's `listen`) to keep running, with its Setup
        values: one per package version some world enables with its Setup done, and per distinct
        set of values, so worlds sharing them share one process."""
        found: dict[str, tuple[Connector, dict[str, str]]] = {}
        for package in self.packages.list():
            if package.state != "installed":
                continue
            for world_id in self.pinned_by(package.name, package.version):
                connector = self.package_connector(world_id, package.name, package.version)
                if connector is None or "listen" not in connector.manifest:
                    continue
                try:
                    env = self._env(connector)
                except (ConnectorError, PermissionError):
                    continue  # its Setup is not done in this world
                key = repr((package.name, package.version, sorted(env.items())))
                found.setdefault(key, (connector, env))
        return list(found.values())

    # Publish stages (ADR 0007)

    def is_publish(
        self, world_id: str, config: dict[str, Any], pins: Mapping[str, str] | None = None
    ) -> bool:
        connector = self.find(world_id, str(config.get("calls", "")), pins)
        return connector is not None and connector.kind == "publish"

    def posts_privately(
        self, world_id: str, config: dict[str, Any], pins: Mapping[str, str] | None = None
    ) -> bool:
        """Whether the stage's own params keep its post private, by its connector's Manifest."""
        connector = self.find(world_id, str(config.get("calls", "")), pins)
        private_when = (connector.manifest or {}).get("private_when", {}) if connector else {}
        return posts_privately(private_when, config.get("params") or {})

    def publish_preview(
        self,
        world_id: str,
        config: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        edits: dict[str, Any] | None = None,
        pins: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """What a connector stage will post, as its connector's `preview` answers it, when it
        calls a publish connector; else None. A preview that cannot be had is a problem."""
        connector = self.find(world_id, str(config.get("calls", "")), pins)
        if connector is None or connector.kind != "publish":
            return None
        args = _preview_args(config, metadata, edits)
        try:
            raw = self._tool(connector, "preview", args, self._env(connector, complete=False))
        except ConnectorError as exc:
            raw = {"fields": [], "problems": [f"{connector.name} preview failed: {exc}"]}
        shown = publish.checked_preview(raw)
        if connector.version is not None:  # a gate must not be approved for a post that cannot go
            try:
                self._env(connector)
            except ConnectorError as exc:
                shown["problems"].append(str(exc))
        # The gate's edits stand even when a connector forgets to apply them.
        for f in shown["fields"]:
            if f["editable"] and f["key"] in (edits or {}):
                f["value"] = (edits or {})[f["key"]]
        return {"connector": connector.name, **shown}

    def stage_problems(
        self, world_id: str, config: dict[str, Any], pins: Mapping[str, str] | None = None
    ) -> list[str]:
        """What would stop a connector stage, found when its workflow is checked rather than
        after the stages before it have spent the run's budget, at the package versions `pins`
        names (a run's workflow version's) over the world's."""
        connector = self.find(world_id, str(config.get("calls", "")), pins)
        if connector is None:
            return []
        params = _without_login(config.get("params"))  # the core's, never the package's
        config = {**config, "params": params}
        if connector.kind == "publish":
            # Its own preview says what would stop it, as the gate's will. One that cannot answer
            # (its process not starting) is left to the gate, which previews again and says why;
            # its Manifest is checked meanwhile.
            try:
                args, env = _preview_args(config), self._env(connector, complete=False)
                raw = self._tool(connector, "preview", args, env)
            except ConnectorError:
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("fields"), list):
                return publish.checked_preview(raw)["problems"]
        manifest = connector.manifest
        session = manifest.get("build_session")
        if session and not config.get("output"):
            config = {**config, "output": session.get("output")}  # its default output, if any
        out = _manifest_problems(manifest, config, params) if manifest else []
        # The world's Template a build starts from (`base`) or a direct render reads (`project`)
        param = build_session.BASE if session else build_session.PROJECT
        if "templates" in manifest and params.get(param):
            world = self.data_dir / "worlds" / world_id
            try:
                build_session.template(manifest, world, str(params[param]), param)
            except ValueError as exc:
                out.append(str(exc))
        if "check" in manifest.get("capabilities", []):
            # The Check capability: rules a JSON Schema cannot say, as a template that exists.
            # Until its Setup is done it cannot run; the Connectors page says what is missing.
            try:
                env = self._env(connector)
            except ConnectorError:
                return out
            try:
                answer = self._tool(connector, "check", {"config": config}, env)
                out += [str(p) for p in answer.get("problems") or []]
            except ConnectorError as exc:
                out.append(f"{connector.name} check failed: {exc}")
        return out

    def publish_result(self, call: Call) -> dict[str, Any]:
        """A finished publish call's links, normalized across connectors."""
        return publish.result(call.connector, call.response or {})

    # Outcomes

    def outcome_reporters(self, world_id: str) -> list[Connector]:
        """The world's publish connectors offering the `outcomes` Capability."""
        return [
            c
            for c in self.list_all(world_id)
            if c.kind == "publish" and "outcomes" in c.manifest.get("capabilities", [])
        ]

    def outcomes(
        self, connector: Connector, posts: list[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, float | bool | str | Curves]], str | None]:
        """The connector's `outcomes` answer for the world's posts (`{connector, id, links}`
        each): metrics by post id, for the posts it claims, each a number but `visible` (a
        boolean: everyone can see the post), `visibility_label` (the platform's word for
        it) and `curves` (named lists of [x, y] points), and the answer's `_notice`, what it
        could not read and how to fix it (publish.py).
        Raises ConnectorError, as when its Setup is not done or it answers anything else."""
        answer = self._tool(connector, "outcomes", {"posts": posts}, self._env(connector))

        def value(metric: str, n: Any) -> float | bool | str | Curves:
            if metric == CURVES:
                return _curves(n)
            if metric == VISIBLE and isinstance(n, bool):
                return n
            if metric == VISIBILITY_LABEL and isinstance(n, str):
                return n
            if metric in (VISIBLE, VISIBILITY_LABEL):
                raise ValueError(f"{metric} cannot be {n!r}")
            return _number(n)

        try:
            answer = dict(answer)
            notice = answer.pop(NOTICE, None)
            if notice is not None and not isinstance(notice, str):
                raise ValueError(f"not a notice: {notice!r}")
            found = {
                str(post): {str(m): value(str(m), n) for m, n in metrics.items()}
                for post, metrics in answer.items()
            }
        except (AttributeError, TypeError, ValueError) as exc:
            raise ConnectorError(f"{connector.name} outcomes answered {answer!r}"[:300]) from exc
        return found, notice

    # Connector stages

    def call_for(self, stage_id: str) -> Call | None:
        return self.storage.get_call(stage_id)

    def run_stage(
        self,
        world_id: str,
        run_id: str,
        stage_id: str,
        config: dict[str, Any],
        visit: int = 0,
        pins: Mapping[str, str] | None = None,
        content_key: str | None = None,
    ) -> Call:
        """Call the stage's connector once per visit to the stage, `visit` being the run's send-back
        count, at the package version `pins` (the workflow version's) names. A finished call is
        returned as recorded; a long job interrupted by a crash resumes polling instead of calling
        again. A call from an earlier visit is replaced: the stage reruns after a send-back.

        `content_key`, a content-derived Idempotency Key (ADR 0038, given only for an outward
        effect in a workflow with reuse on), is the call's key in place of the stage id, and the
        world's call under it counts as this stage's: done, the stage finishes with its response
        and calls nothing (`reused_from` in its request names the run that made it); cut off or
        failed, this stage goes on from it as a replay of that call would."""
        named = (config.get("params") or {}).get(LOGIN)
        login = str(named) if named else None
        config = {**config, "params": _without_login(config.get("params"))}
        done = self.storage.get_call(stage_id)
        if done is not None and done.visit != visit:
            done = None
        if done is None and content_key is not None:
            done = self._made_before(world_id, run_id, stage_id, visit, content_key)
        if done is not None and done.status == "done":
            return done
        name = str(config.get("calls", ""))
        connector = self.find(world_id, name, pins)
        if connector is None:
            enabled = self.enabled(world_id)
            if name in enabled:  # pinned but unusable (a contract this core does not run): why
                try:
                    self.packages.manifest(name, (pins or {}).get(name, enabled[name]))
                except (InstallError, ManifestError) as exc:
                    raise ConnectorError(str(exc)) from exc
            raise ConnectorError(f"no connector named '{name}' in this world")
        if "connector" not in connector.stage_types:
            raise ConnectorError(f"connector '{name}' is not allowed in connector stages")
        if not connector.has_server:
            raise ConnectorError(f"connector '{name}' has no MCP server installed yet")
        # a new key per visit, so a connector that dedupes on it does the rework
        key = content_key or (f"{stage_id}.{visit}" if visit else stage_id)
        if (
            done is not None
            and done.status == "failed"
            and done.visit == visit  # sent back in this visit; a Rerun is a call of its own
            and _fixable(connector, done.error)
        ):
            key = f"{key}.fix"  # called again after the fix: never the refusal from a cache
        elif done is not None and done.status == "running" and connector.kind != "publish":
            key = str(done.request.get("idempotency_key") or key)  # cut off: the same call
        if connector.kind == "publish":
            if not isinstance(config.get("confirmed"), dict):
                raise ConnectorError(f"{name} publishes only the values a gate confirmed")
            if done is not None and done.error == AGAIN:  # Post it now: a fresh Publish Record
                key = f"{key}.again{done.attempts}"
            elif done is not None and done.status in ("running", "failed"):
                # Cut off mid-call: the post may be out already. Never risk posting twice.
                why = _unsure(done.error)
                if why is None and "safe_resume" not in connector.manifest.get("capabilities", []):
                    why = "it does not say whether it can resume safely"
                if why is not None:
                    raise Unsure(_ask(connector, config, why))
                key = str(done.request.get("idempotency_key") or key)
        made = self.environment(connector, (run_id, stage_id))
        call = done
        # One process for the call and the polls of its long job, so the sandbox it runs in,
        # and the network it grants, lasts as long as the job.
        with (
            self._held(connector, (run_id, stage_id)),
            self._open(
                connector, made.env, (run_id, stage_id), login=login, grants=made.grants
            ) as tool,
        ):
            if call is None or call.status != "polling":
                call = self._call(
                    connector, world_id, run_id, stage_id, visit, config, tool, call, key
                )
            while call.status == "polling":
                time.sleep(self.poll_seconds)
                if self.aborted(run_id):
                    self._cancel(connector, call, tool)
                call = self._poll(connector, call, tool)
        return call

    def _made_before(
        self, world_id: str, run_id: str, stage_id: str, visit: int, content_key: str
    ) -> Call | None:
        """The world's call under `content_key`, recorded as this stage's: its job, if it still
        runs, stays its maker's (cut off, as far as this stage knows)."""
        made = self.storage.call_by_content(world_id, content_key)
        if made is None:
            return None
        now = _now()
        return self.storage.save_call(
            replace(
                made,
                idempotency_key=stage_id,
                run_id=run_id,
                visit=visit,
                status="running" if made.status == "polling" else made.status,
                job_id=None,
                poll_tool=None,
                request={**made.request, REUSED_FROM: made.request.get(REUSED_FROM, made.run_id)},
                started_at=now,
                updated_at=now,
            )
        )

    def answer_unsure(self, stage_id: str, links: dict[str, str] | None) -> None:
        """A person's answer at the "Did this post go out?" gate of the stage's publish call:
        the links they found (It posted), recorded as its answer, so the stage finishes without
        posting; or None (Post it now): the stage calls again under a new key. KeyError when the
        stage made no call."""
        call = self.storage.get_call(stage_id)
        if call is None:
            raise KeyError(f"no call for stage {stage_id}")
        if links:
            response = {"links": links, "recorded_by": "person"}
            call = replace(call, status="done", response=response, error=None, progress=1.0)
        else:
            call = replace(call, status="failed", error=AGAIN)
        self.storage.save_call(replace(call, updated_at=_now()))

    @contextmanager
    def _held(self, connector: Connector, stage: Stage) -> Iterator[None]:
        """One Slot of each Resource the Manifest's `hold` names, held around the whole call
        (ADR 0030); the wait is logged once and shows on the stage through its waiting note."""
        identity = self.identity(connector.world_id or "", stage)
        note = {
            "run": identity["SWARMIFY_RUN_ID"],
            "root": identity["SWARMIFY_RUN_ROOT"],
            "stage": identity["SWARMIFY_STAGE_ID"],
            "package": connector.name,
        }
        root = self.packages.sandbox.resources
        with ExitStack() as stack:
            for name in connector.manifest.get("permissions", {}).get("hold", []):
                place, slots = resources.folder(root, name)
                said = functools.partial(log.info, "%s waits for %s", connector.name, name)
                stop = functools.partial(self.aborted, stage[0])
                try:
                    stack.enter_context(resources.hold(place, slots, note, said, stop))
                except InterruptedError as exc:
                    raise JobCancelled(f"{connector.name}: the run was aborted") from exc
            yield

    def _cancel(self, connector: Connector, call: Call, call_tool: Caller) -> NoReturn:
        """Cancel the job of an aborted run: its poll tool, called with `cancel: true`, stops the
        job's process (SIGTERM, then SIGKILL after a short grace). Records the call failed and
        raises JobCancelled, so the stage stops as aborted."""
        assert call.poll_tool is not None
        try:
            call_tool(call.poll_tool, {"job_id": call.job_id, "cancel": True})
        except Exception as exc:  # a package that cannot cancel: its job runs on, unwatched
            log.warning("%s could not cancel job %s: %s", connector.name, call.job_id, exc)
        self._fail(call, "the run was aborted, so its job was cancelled")
        raise JobCancelled(f"{connector.name}: the run was aborted")

    def _call(
        self,
        connector: Connector,
        world_id: str,
        run_id: str,
        stage_id: str,
        visit: int,
        config: dict[str, Any],
        call_tool: Caller,
        before: Call | None,
        idempotency_key: str,
    ) -> Call:
        params = dict(config.get("params") or {})
        tool = str(params.pop("tool", connector.name))
        request: dict[str, Any] = {**params, "idempotency_key": idempotency_key}
        for key in ("input", "inputs", "output"):
            if config.get(key):
                request[key] = config[key]
        if connector.kind == "publish":
            tool = "publish"
            request = {"fields": config["confirmed"], "idempotency_key": idempotency_key}
            request.update({k: params[k] for k in ("input_path", "input_paths") if k in params})
        now = _now()
        call = self.storage.save_call(
            Call(
                stage_id,
                world_id,
                run_id,
                connector.name,
                tool,
                request,
                "running",
                before.started_at if before else now,
                now,
                attempts=(before.attempts if before else 0) + 1,
                visit=visit,
                template=config.get("template"),
            )
        )
        try:
            response = call_tool(tool, request)
        except Exception as exc:
            self._fail(call, str(exc))
            if connector.kind == "publish" and (why := _unsure(str(exc))) is not None:
                raise Unsure(_ask(connector, config, why)) from exc
            if (cause := _fixable(connector, str(exc))) is not None:
                raise Fixable(str(exc), cause) from exc
            raise
        if response.get("job_id") and response.get("poll"):
            return self.storage.save_call(
                replace(
                    call,
                    status="polling",
                    response=response,
                    job_id=str(response["job_id"]),
                    poll_tool=str(response["poll"]),
                    progress=_progress(response.get("progress"), 0.0),
                    message=response.get("message"),
                    updated_at=_now(),
                )
            )
        call = replace(call, response=response, updated_at=_now())
        if connector.kind == "publish":
            self._check_posted(connector, call, publish.result(connector.name, response))
        return self.storage.save_call(replace(call, status="done", progress=1.0))

    def _check_posted(self, connector: Connector, call: Call, out: dict[str, Any]) -> None:
        if not out["links"] and out["status"] != "scheduled" and out["failed"]:
            error = "; ".join(f"{p}: {e}" for p, e in out["failed"].items())
            self._fail(call, error)
            raise ConnectorError(f"{connector.name}: nothing was posted. {error}")

    def _poll(self, connector: Connector, call: Call, call_tool: Caller) -> Call:
        assert call.poll_tool is not None and call.job_id is not None
        try:
            answer = call_tool(call.poll_tool, {"job_id": call.job_id})
        except Exception as exc:
            self._fail(call, str(exc))
            raise
        call = replace(
            call,
            response=answer,
            polls=call.polls + 1,
            progress=_progress(answer.get("progress"), call.progress),
            message=answer.get("message", call.message),
            updated_at=_now(),
        )
        status = answer.get("status")
        if status == "failed":
            error = str(answer.get("error") or "the job failed")
            self._fail(call, error)
            if (cause := _fixable(connector, error)) is not None:
                raise Fixable(f"{connector.name}: {error}", cause)
            raise ConnectorError(f"{connector.name}: {error}")
        if status == "done":
            if connector.kind == "publish":  # its last answer carries what was posted
                self._check_posted(connector, call, publish.result(connector.name, answer))
            call = replace(call, status="done", progress=1.0)
        return self.storage.save_call(call)

    def _fail(self, call: Call, error: str) -> None:
        self.storage.save_call(replace(call, status="failed", error=error, updated_at=_now()))
