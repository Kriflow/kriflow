"""FastAPI composition root. Serves the API under /api and the built web skin at /.

Run with `uvicorn --factory kriflow_api.main:create_app`; importing this module touches no disk.
The GraphWriter runs in the API process unless `KRIFLOW_GRAPH_WRITER=external` says a
`kriflow-graph-writer` process does it instead; never both (ADR 0003).
`KRIFLOW_DATA_DIR` (default `~/.kriflow`, settings.py) holds `swarmify.db`, the DBOS system
database `dbos.sqlite`, `worlds/<id>/` and the operator's `sprite-packs/`. DBOS launches in the
lifespan, so runs execute only while the app is served (or inside `with TestClient(app)`).
`KRIFLOW_DRAIN_SECONDS` (default 1200) is how long a stop waits for the stages at work (a
Drain, Safe Deploys) before it stops anyway; compose's stop grace period must outlast it.
`KRIFLOW_PASSWORD` is the operator's sign-in password (auth.py); the MCP server is also served
over HTTP at `/mcp`, for API tokens, and its Remote Approvals part at `/mcp/remote_approvals`, for
the connectors that offer them (remote.py).
"""

import asyncio
import json
import logging
import os
import re
import shutil
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from dataclasses import asdict, replace
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, Protocol

import yaml
from anyio import to_thread
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from jsonschema.exceptions import best_match
from jsonschema.validators import validator_for
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from kriflow_api import (
    agents,
    assistant,
    auth,
    backfill,
    check_workflows,
    connectors,
    drain,
    evals,
    fanout,
    graph,
    learning,
    library,
    lists,
    logins,
    mcp,
    notifications,
    person_checks,
    planner,
    remote,
    review_feeds,
    runs,
    save_to_workflow,
    skill_packs,
    tasks,
    upkeep,
    workflows,
    worlds,
)
from kriflow_connectors import (
    FILES,
    REUSED_FROM,
    ConnectorError,
    Connectors,
    ConnectorTransport,
    Credentials,
    Fixable,
    JobCancelled,
    McpTransport,
    NeedsSetup,
    Packages,
    Unsure,
    accepts_login,
    build_session,
    publish,
    resources,
    setup,
)
from kriflow_connectors import MIGRATIONS as CONNECTORS_MIGRATIONS
from kriflow_connectors import Connector as ConnectorDef
from kriflow_connectors import SqliteStorage as ConnectorStorage
from kriflow_connectors import cache as connector_cache
from kriflow_connectors import environment as files_params
from kriflow_kernel import AGENT_TOOLS, Event, scrub, settings
from kriflow_kernel import MIGRATIONS as KERNEL_MIGRATIONS
from kriflow_kernel.sqlite import connect, migrate
from kriflow_learning import MIGRATIONS as LEARNING_MIGRATIONS
from kriflow_learning import RETRO_TYPES, SCORECARD_TYPES, Learning
from kriflow_learning import SqliteStorage as LearningStorage
from kriflow_memory import (
    DEBOUNCE,
    ArtifactFile,
    GraphIndex,
    GraphWriter,
    McpGraphIndex,
    Memory,
    run_graphify,
)
from kriflow_memory.writer import Extract
from kriflow_notifications import MIGRATIONS as NOTIFICATIONS_MIGRATIONS
from kriflow_notifications import Notifications, PushStorage, push
from kriflow_notifications import SqliteStorage as ChannelStorage
from kriflow_runs import (
    DEFAULT_CAP,
    DRAIN_SECONDS,
    UNSPOILED,
    AppliedChange,
    Connector,
    Gate,
    Illegal,
    Notifier,
    OverBudget,
    Previews,
    PublishField,
    PublishPreview,
    Run,
    RunChange,
    RunControl,
    Runner,
    StageDef,
    StageResult,
    WorldLists,
    setup_wait,
)
from kriflow_runs import MIGRATIONS as RUNS_MIGRATIONS
from kriflow_runs import SqliteStorage as RunStorage
from kriflow_swarm import MIGRATIONS as SWARM_MIGRATIONS
from kriflow_swarm import AgentRuntime, CastEntry, Refused, SdkRuntime, Stopped, Swarm, build
from kriflow_swarm import SqliteStorage as TaskStorage
from kriflow_swarm.network import ASKED, NetworkWait, Patient
from kriflow_swarm.sdk import PRICES, default_model
from kriflow_workflows import MIGRATIONS as WORKFLOWS_MIGRATIONS
from kriflow_workflows import ConnectorRef, Workflows, WorkflowVersion
from kriflow_workflows import SqliteStorage as WorkflowStorage
from kriflow_worlds import BUNDLED, SpritePacks, SqliteStorage, Worlds
from kriflow_worlds import MIGRATIONS as WORLDS_MIGRATIONS

log = logging.getLogger(__name__)
VERSION = version("kriflow-api")
REPO = Path(__file__).parents[4]
"""This repository, whose `connectors/` folder holds the core's own package, python_script."""
WEB_DIST = Path(settings.setting("WEB_DIST") or REPO / "apps/web/dist")


def data_dir() -> Path:
    return settings.data_dir()


def migrated_db(root: Path) -> Path:
    db = root / "swarmify.db"
    with closing(connect(db)) as conn:
        migrate(
            conn,
            KERNEL_MIGRATIONS,
            WORLDS_MIGRATIONS,
            WORKFLOWS_MIGRATIONS,
            RUNS_MIGRATIONS,
            CONNECTORS_MIGRATIONS,
            SWARM_MIGRATIONS,
            NOTIFICATIONS_MIGRATIONS,
            LEARNING_MIGRATIONS,
            auth.MIGRATIONS,
        )
    return db


def world_service(root: Path, on_create: Callable[[str], None] = lambda _world_id: None) -> Worlds:
    return Worlds(SqliteStorage(migrated_db(root)), root, on_create)


def connector_service(
    root: Path, transport: ConnectorTransport | None = None, poll_seconds: float = 2.0
) -> Connectors:
    """Credentials live in `<data_dir>/.env`, mode 600 (`~/.kriflow/.env` by default)."""
    return Connectors(
        ConnectorStorage(migrated_db(root)),
        transport or McpTransport(),
        Credentials(root / ".env"),
        poll_seconds,
        Packages(root / "packages", REPO),
    )


class WorldTypes(Mapping[str, Any]):
    """A connector's declared types as it answers them for one world (issue 140), asked only
    when the check reads a schema, so checking a workflow that promises none starts nothing."""

    def __init__(self, registry: Connectors, world_id: str, connector: ConnectorDef) -> None:
        self.registry, self.world_id, self.connector = registry, world_id, connector
        self.answered: dict[str, Any] | None = None

    def __getitem__(self, name: str) -> Any:
        if name not in self.connector.types:
            raise KeyError(name)
        if self.answered is None:
            self.answered = self.registry.for_world(self.world_id, self.connector)[0]
        return self.answered[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.connector.types)

    def __len__(self) -> int:
        return len(self.connector.types)


def workflow_service(
    root: Path, registry: Connectors | None = None, control: RunControl | None = None
) -> Workflows:
    """Workflows learns what a world's connectors allow from the registry, by name. With a
    `control`, every saved version's `schedule` becomes (or removes) a DBOS cron for it, and an
    archived workflow has none."""
    registry = registry or connector_service(root)

    def refs(world_id: str, pins: Mapping[str, str]) -> dict[str, ConnectorRef]:
        def problems(config: dict[str, Any]) -> list[str]:
            return registry.stage_problems(world_id, config, pins)

        return {
            c.name: ConnectorRef(
                c.name,
                c.kind,
                frozenset(c.stage_types),
                problems,
                WorldTypes(registry, world_id, c),
                tuple(c.input_types),
                c.version,
                (c.manifest or {}).get("private_when", {}),
                "build_session" in (c.manifest or {}).get("capabilities", []),
                accepts_login(c),
                tuple(a for o in (c.manifest or {}).get("outputs", []) for a in o.get("also", [])),
            )
            for c in registry.list_all(world_id, pins)
        }

    def on_saved(version: WorkflowVersion) -> None:
        if control is not None:
            workflow = workflows.get(version.workflow_id)
            live = workflow is not None and workflow.archived_at is None
            control.schedule(version.workflow_id, version.model.schedule if live else None)

    workflows = Workflows(WorkflowStorage(migrated_db(root)), refs, on_saved, registry.logins.names)
    return workflows


def unschedule_world(workflows: Workflows, control: RunControl, world_id: str) -> None:
    """Drop the DBOS schedules of a world's workflows; call before the workflows go."""
    for workflow in workflows.list_all(world_id):
        control.schedule(workflow.id, None)


class WorldRows(Protocol):
    def delete_world(self, world_id: str) -> None: ...


def world_deleter(
    worlds: Worlds, workflows: Workflows, control: RunControl, *contexts: WorldRows
) -> Callable[[str], bool]:
    """The one world delete, for HTTP and MCP alike: the world's row and folder, its
    schedules, its live runs (cancelled through DBOS, wherever they run), then every other
    context's rows. The delete returns False for an unknown world."""

    def delete(world_id: str) -> bool:
        if not worlds.delete(world_id):
            return False
        unschedule_world(workflows, control, world_id)  # before the workflows go
        workflows.delete_world(world_id)
        control.delete_world(world_id)
        for context in contexts:
            context.delete_world(world_id)
        return True

    return delete


def drain_seconds() -> float:
    return float(settings.setting("DRAIN_SECONDS") or DRAIN_SECONDS)


def base_url() -> str:
    """Where deep links in Notifications point: the web skin as the operator reaches it."""
    return settings.setting("BASE_URL", "http://localhost:8000")


def internal_url() -> str:
    """Where a connector process reaches the API: `KRIFLOW_INTERNAL_URL`, as `http://api:8000`
    from the sandbox runner in Docker, else the operator's own `base_url`."""
    return settings.setting("INTERNAL_URL") or base_url()


class PinsOfWorlds:
    """Each world's Skill Pack pins and request table, kept with its settings (Worlds), as
    Learning reads and sets them."""

    def __init__(self, worlds: Worlds) -> None:
        self.worlds = worlds

    def get(self, world_id: str) -> Mapping[str, str]:
        world = self.worlds.get(world_id)
        return world.skill_packs if world else {}

    def set(self, world_id: str, pins: dict[str, str]) -> None:
        self.worlds.configure(world_id, {"skill_packs": pins})

    def all(self) -> Mapping[str, Mapping[str, str]]:
        return {w.id: w.skill_packs for w in self.worlds.list_all()}

    def requests(self, world_id: str) -> dict[str, dict[str, Any]]:
        world = self.worlds.get(world_id)
        return world.skill_pack_requests if world else {}

    def set_requests(self, world_id: str, table: dict[str, dict[str, Any]]) -> None:
        self.worlds.configure(world_id, {"skill_pack_requests": table})


def learning_service(root: Path, worlds: Worlds | None = None) -> Learning:
    """Skills (shared ones in `<data_dir>/skills`, a world's own in its folder, the Skill Packs
    in `<data_dir>/skill-packs` that `worlds` pin), retro proposals and the scorecard."""
    pins = PinsOfWorlds(worlds) if worlds else None
    return Learning(LearningStorage(migrated_db(root)), root, pins)


def notification_service(root: Path) -> Notifications:
    """The Notifier: each world's Slack Channel, set on its settings page."""
    return Notifications(ChannelStorage(migrated_db(root)), base_url())


class Fanout:
    """One Notifier that tells each of `notifiers` in turn."""

    def __init__(self, *notifiers: Notifier) -> None:
        self.notifiers = notifiers

    def notify(self, event: Event) -> None:
        for notifier in self.notifiers:
            notifier.notify(event)


def run_storage(root: Path) -> RunStorage:
    """The runs' storage, whose monthly spend counts the Run Assistant's too."""
    return assistant.RunsWithAssistant(migrated_db(root))


def task_board(root: Path) -> TaskStorage:
    return TaskStorage(migrated_db(root))


def world_lists(root: Path) -> WorldLists:
    return WorldLists(migrated_db(root))


def utc_now() -> datetime:
    return datetime.now(UTC)


SWEEP_SECONDS = 15.0
PUSH_NOTICE_SECONDS = 60.0
"""How often the Needs-you notices are checked for new ones to push."""
"""How often silent claims are returned to open. Well under the two-minute heartbeat timeout."""


def frontmatter(text: str) -> dict[str, Any]:
    """The YAML between a markdown file's leading `---` fences; {} when there is none."""
    if not text.startswith("---\n"):
        return {}
    try:
        front = yaml.safe_load(text[4:].split("\n---", 1)[0])
    except yaml.YAMLError:
        return {}
    return {k: _whole(v) for k, v in front.items()} if isinstance(front, dict) else {}


def _whole(value: Any) -> Any:
    """A string with its UTF-16 surrogate pairs joined. Frontmatter is written with json.dumps,
    which escapes an emoji as two `\\u` halves, and YAML decodes each half alone into a lone
    surrogate that cannot be encoded, so a title with an emoji broke every response holding it."""
    if not isinstance(value, str):
        return value
    return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def publish_config(
    world_folder: Path, run: Run, stage: StageDef
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """A publish stage's config, the frontmatter of the file its `params.metadata` names (an
    earlier stage's, like script.md, for its connector to read), and the problem finding that
    file, if any."""
    params = dict(stage.config.get("params") or {})
    name, metadata, problem = params.pop("metadata", None), {}, None
    if name:
        try:
            metadata = frontmatter(
                run_file(world_folder, run, str(name)).read_text(errors="replace")
            )
        except ConnectorError as exc:
            problem = f"params.metadata: {exc}"
    return {**stage.config, "params": params}, metadata, problem


def recorded_pins(workflows: Workflows, run: Run) -> dict[str, str]:
    """The package versions the run's workflow version recorded (issue 223): the run resolves
    those packages at them, never at the world's current pin."""
    if not (run.workflow_id and run.workflow_version):
        return {}
    version = workflows.version(run.workflow_id, run.workflow_version)
    return version.packages if version else {}


def preflight(
    registry: Connectors, pins: Callable[[Run], dict[str, str]]
) -> Callable[[Run], list[str]]:
    """Runs asks, before a run's first stage, each package its stages call, once and at the
    version the run's workflow version recorded (spec Disposable Runs, section 14), all at once:
    the checks that failed, as `package: check: message`."""

    def failed(run: Run) -> list[str]:
        recorded = pins(run)
        named = {str(s.config["calls"]) for s in run.stages if s.config.get("calls")}
        found = [c for n in sorted(named) if (c := registry.find(run.world_id, n, recorded))]
        if not found:
            return []
        with ThreadPoolExecutor(len(found)) as pool:
            answers = list(pool.map(registry.preflight, found))
        return [
            f"{c.name}: {check.name}: {check.message}".rstrip(": ")
            for c, checks in zip(found, answers, strict=True)
            for check in checks
        ]

    return failed


def previews(
    registry: Connectors, worlds: Worlds, pins: Callable[[Run], dict[str, str]]
) -> Previews:
    """Runs learns what a stage will publish from the registry, which knows connector kinds,
    at the package versions `pins` gives for the run."""

    def preview(run: Run, stage: StageDef, edits: dict[str, Any]) -> PublishPreview | None:
        recorded = pins(run)
        if not registry.is_publish(run.world_id, stage.config, recorded):
            return None
        config, metadata, problem = publish_config(worlds.folder(run.world_id), run, stage)
        shown = registry.publish_preview(run.world_id, config, metadata, edits, recorded)
        assert shown is not None  # is_publish above
        if problem:
            shown["problems"].append(problem)
        fields = [PublishField(**f) for f in shown["fields"]]
        private = registry.posts_privately(run.world_id, stage.config, recorded)
        return PublishPreview(shown["connector"], fields, shown["problems"], private)

    return preview


FENCE = re.compile(r"```json[ \t]*\n(.*?)\n```", re.S)
"""A declared type's fields in a markdown artifact, as the judge projects them (issue 133)."""


def text_check(
    registry: Connectors, pins: Callable[[Run], dict[str, str]]
) -> Callable[[Run, str, str, str], list[str]]:
    """An Artifact Edit's new text as its readers parse it: JSON and YAML must parse, and a
    markdown artifact keeps the type it declared before the edit and, when a connector declares
    that type, carries fields that fit its schema at the package versions `pins` gives."""

    def check(run: Run, name: str, old: str, text: str) -> list[str]:
        suffix = Path(name).suffix.lower()
        try:
            if suffix == ".json":
                json.loads(text)
            elif suffix in (".yaml", ".yml"):
                yaml.safe_load(text)
        except (ValueError, yaml.YAMLError) as exc:
            return [f"{name} does not parse: {exc}"]
        kind = frontmatter(old).get("type") if suffix == ".md" else None
        if kind is None:
            return []
        if frontmatter(text).get("type") != kind:
            return [f"{name} must keep type {kind}"]
        schema = registry.type_schema(run.world_id, str(kind), pins(run))
        if schema is None:
            return []
        try:
            fields = json.loads(found.group(1)) if (found := FENCE.search(text)) else None
        except ValueError:
            fields = None
        if fields is None:
            return [f"{name} no longer fits type {kind}: its fields need a JSON block"]
        wrong = best_match(validator_for(schema)(schema).iter_errors(fields))
        if wrong is None:
            return []
        at = "/".join(str(p) for p in wrong.absolute_path) or "the top"
        return [f"{name} no longer fits type {kind} at {at}: {wrong.message}"]

    return check


def run_control(root: Path, notifier: Notifier | None = None) -> RunControl:
    """Act on runs from a process that does not host DBOS, such as the MCP server."""
    worlds = world_service(root)
    workflows = workflow_service(root)

    def monthly(world_id: str) -> float | None:
        world = worlds.get(world_id)
        return world.monthly_budget_usd if world else None

    control = RunControl(
        run_storage(root),
        root / "dbos.sqlite",
        root,
        notifier or notification_service(root),
        previews(connector_service(root), worlds, lambda run: recorded_pins(workflows, run)),
        monthly=monthly,
    )
    control.lists = world_lists(root)
    return control


@contextmanager
def scrubbed(stage_id: str) -> Iterator[None]:
    """A stage's error with the secrets it holds (a World Login's) replaced, as the run records
    it; the original is not chained, so no traceback carries it either."""
    try:
        yield
    except Exception as exc:
        said = str(exc)
        clean = scrub.text(said, stage_id)
        if clean == said:
            raise
        try:
            again = type(exc)(clean)
        except Exception:
            again = ConnectorError(clean)
        raise again from None


def run_file(world_folder: Path, run: Run, name: str) -> Path:
    """The newest file called `name` any stage of the run left, for a stage's `input`."""
    return files_params.run_file(world_folder, run.id, name)


def with_files(world_folder: Path, run: Run, stage_id: str, config: dict[str, Any]) -> dict:
    """The stage's config with the run-owned files params (`FILES`) in its params, as the one
    environment builder makes them (`kriflow_connectors.environment.files`)."""
    return {
        **config,
        "params": files_params.files(world_folder, run.world_id, (run.id, stage_id), config),
    }


class SpaFiles(StaticFiles):
    """The built skin, answering unknown non-API paths with index.html so deep links load."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or path == "api" or path.startswith("api/"):
                raise
            return await super().get_response("index.html", scope)
        # The installed app (issue 458): its manifest typed, its service worker always revalidated
        # so a deploy reaches phones, and allowed to control the whole app.
        if path == "manifest.webmanifest":
            response.headers["content-type"] = "application/manifest+json"
        elif path == "sw.js":
            response.headers["cache-control"] = "no-cache"
            response.headers["service-worker-allowed"] = "/"
        return response


class McpEndpoint:
    """`/mcp`, handed to the session manager of the lifespan that is running."""

    def __init__(self, tools: MCPServer) -> None:
        self.tools = tools

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.tools.session_manager.handle_request(scope, receive, send)


class Health(BaseModel):
    version: str


class Models(BaseModel):
    default: str
    models: list[str]


def create_app(
    root: Path | None = None,
    connector: Connector | None = None,
    transport: ConnectorTransport | None = None,
    poll_seconds: float = 2.0,
    clock: Callable[[], datetime] = utc_now,
    sweep_seconds: float = SWEEP_SECONDS,
    runtime: AgentRuntime | None = None,
    graph_index: GraphIndex | None = None,
    extract: Extract = run_graphify,
    graph_debounce: float = DEBOUNCE,
    graph_poll: float = 2.0,
    notifier: Notifier | None = None,
    upkeep_seconds: float = upkeep.UPKEEP_SECONDS,
    retro: bool = True,
    network: NetworkWait | None = None,
) -> FastAPI:
    """`transport` swaps the MCP transport (tests pass the fake), `poll_seconds` is the wait
    between long-job polls, and `connector` replaces the connector stage call altogether.
    `clock` stamps claims and heartbeats and decides when a claim has gone silent. `runtime`
    runs agent sessions: the Agent SDK by default, a scripted transport in tests.
    `notifier` receives `gate.opened`, `budget.warning` and `run.ended`; each world's Slack
    Channel by default. Every `upkeep_seconds` the view counts are written back and old
    binaries pruned. `retro` ends every run but a baseline with the Retro stage (ADR 0008); tests
    that script no retro session turn it off. `network` waits for the model API after a session
    lost it (a probe of the API with backoff, for KRIFLOW_NETWORK_WAIT_HOURS, by default)."""
    root = root or data_dir()
    registry = connector_service(root, transport, poll_seconds)
    # Every world is given this repository's default packages once (ADR 0023): those there now
    # on upgrade, each new one as it is made. Installed first, so their V1 keys are carried
    # before the move below takes the keys of the connectors worlds added.
    registry.install_defaults()
    registry.adopt_world_connectors()  # V1's world-added connectors become local packages
    whiteboard = task_board(root)
    lists_svc = world_lists(root)

    def blocked(connector: ConnectorDef, stage: tuple[str, str] | None, lines: list[str]) -> None:
        """What the sandbox blocked (ADR 0021) goes to the API's log, and for a stage's call to
        the stage's run log too, under the connector's name."""
        connectors_log(connector, stage, lines)
        if stage and connector.world_id:
            run_id, stage_id = stage
            whiteboard.agent(connector.world_id, run_id, stage_id, connector.name, "worker")
            for line in lines:
                whiteboard.log(
                    stage_id, connector.name, "denied", f"Blocked by the sandbox: {line}"
                )
            whiteboard.update_agent(stage_id, connector.name, status="done")

    connectors_log, registry.on_blocked = registry.on_blocked, blocked
    world_svc = world_service(root, on_create=registry.offer_defaults)
    # A default a world was only given follows a newer one (issue 391), unless a saved
    # workflow version of the world records its pin.
    saved = WorkflowStorage(migrated_db(root)).all_versions()
    for world in world_svc.list_all():
        recorded = {p for w, v in saved if w == world.id for p in v.packages.items()}
        registry.offer_defaults(world.id, recorded)
    memory = Memory(migrated_db(root), root)
    channels = notification_service(root)
    # Web Push to the operator's browsers (issue 459). Its notify only queues, so it goes first.
    push_keys = push.load_keys(root, dict(os.environ), base_url())
    web_push = push.WebPush(
        PushStorage(migrated_db(root)),
        push.sender(push_keys),
        lambda run_id, index: (
            g.stage_id if (g := open_gate(run_id)) and g.stage_index == index else None
        ),
    )
    learning_svc = learning_service(root, world_svc)

    def load_skills(run: Run) -> None:
        """Before a stage's agents start: the world's skills folder as it should load (shared
        skills and pinned Skill Packs linked in), and the pack versions recorded on the run."""
        learning_svc.sync(run.world_id)
        if packs := dict(learning_svc.pins.get(run.world_id)):
            runner.record_skill_packs(run.id, packs)

    def builder_session(run_id: str, stage_id: str) -> str | None:
        """The session the stage's builder last ran, if any."""
        agents = whiteboard.list_agents(run_id)
        found = (a for a in agents if a.stage_id == stage_id and a.name == build.AGENT)
        return next((a.session_id for a in found), None)

    def build_stage(
        run: Run, stage_id: str, stage: StageDef, package: ConnectorDef, recorded: dict[str, str]
    ) -> None:
        """A Build Session (ADR 0018), as the stage's package asks in its Manifest: seed
        `<stage>/build/` from its starter or the world's Template `base` names (ADR 0028), its
        name and fingerprint recorded on the call (or, on a send-back, from the last build, to
        revise), run one sandboxed coding session in it
        (kriflow_swarm.build) with the package's prompts and network, then call its `tool` on
        the result as the stage's call, a long job, on its `connector` (another package whose
        tool it reuses) or itself. A call already running or done for this visit skips the
        session, so a restart resumes the call. A visit whose build started and stopped part way
        (a pause, a restart) keeps its folder as the builder left it, `build.visit` beside it
        saying so, and the builder continues its session. The folder stays, without its node_modules
        once the call is done, for a person to open. A stage whose `from` names an earlier stage
        of the package runs no session: its call renders that stage's build folder as it is."""
        session = package.manifest["build_session"]
        source = Path(package.folder or "")
        folder = world_svc.folder(run.world_id)
        output = stage.config.get("output") or session.get("output", "")
        config = with_files(folder, run, stage_id, {**stage.config, "output": output})
        schema = (package.manifest.get("params") or {}).get("properties") or {}
        defaults = {k: p["default"] for k, p in schema.items() if "default" in p}
        params = {**defaults, **config["params"]}
        # the first input is `input` or the first of `inputs`; the rest are the builder's to read
        first, *others = params.get("input_paths") or [params.get("input_path") or ""]
        taken = params.get(build_session.FROM)
        if not first and package.manifest.get("inputs") and not taken:
            said = package.manifest["inputs"][0]["description"]
            raise ConnectorError(f"{package.name} needs an input, {said}")
        if first:
            params["input_path"] = first
        project = folder / "runs" / run.id / stage_id / "build"
        call = registry.call_for(stage_id)
        template = call.template if call is not None else None
        if taken:
            # `from` names an earlier stage of the package (a preview approved at a gate): its
            # build folder is rendered as it stands, at this stage's quality, with no session.
            index = next(s.index for s in run.stages if s.id == stage_id)
            origin = next((s for s in run.stages if s.name == taken and s.index < index), None)
            if origin is None:
                raise ConnectorError(f"from: no earlier stage named {taken}")
            project = folder / "runs" / run.id / origin.id / "build"
            if not project.is_dir():
                raise ConnectorError(f"the stage {taken} left no build to render")
            built = registry.call_for(origin.id)
            template = built.template if built is not None else None
        values = {**params, "input": first, "folder": project}
        made = Path(params["output_path"]) if output else None
        # What the visit's build started from, written when it starts: a re-entry of the visit
        # (a pause, a restart) finds it and goes on with the folder and session as they are.
        mark = project.with_name("build.visit")
        # the session's own TMPDIR, apart from the `/tmp/claude` sessions share: kept with the
        # visit (a pause or a restart goes on with what it wrote), gone when it ends well or a
        # new visit starts
        tmp = root / "sandbox/tmp" / stage_id
        started = json.loads(mark.read_text()) if mark.is_file() else {}
        started = started if started.get("visit") == run.send_backs else {}

        def builder(previous: Path | None, template: Any, resume: bool, fix: str = "") -> None:
            """The visit's Build Session: from `previous` (a kept build it revises) and
            `template`, continuing the builder's stored session when `resume`, told `fix` (a
            refusal of the render to fix) instead of to carry on."""
            try:
                limits = {k: float(params[k]) for k in ("max_turns", "minutes") if k in params}
            except ValueError as exc:
                raise ConnectorError(str(exc)) from exc
            guide = ""
            # the guide of the package that added the Template, in a folder packages share
            if template and "templates" in package.manifest:
                found = folder / "assets" / package.manifest["templates"]["folder"]
                adder = library.adder(registry.list_all(run.world_id), found / template["name"])
                guide = (adder or package).manifest["templates"].get("guide", "")
            inputs = [Path(p) for p in [first, *others] if p]
            world = world_svc.get(run.world_id)
            load_skills(run)  # the pinned Skill Packs' links are what the sandbox reads below
            cache, store = root / "npm-cache", root / "pnpm-store"
            # uv's cache for the sessions' scripts (`uv run --with ...`) and Bun's for their
            # `bun install`: beside the ones package installs use and apart from them, so a
            # session cannot plant a download an install trusts
            uv_cache = root / "sandbox/cache/uv-builds"
            bun_cache = root / "sandbox/cache/bun-builds"
            build.sweep(tmp.parent, tmp)
            for made_here in (store, build.PNPM_LOCKS, uv_cache, bun_cache):
                made_here.mkdir(mode=0o700, parents=True, exist_ok=True)
            secrets = registry.secret_names(run.world_id) + [
                "KRIFLOW_PASSWORD",
                "SWARMIFY_PASSWORD",
            ]
            domains = package.manifest.get("permissions", {}).get("network", [])
            revises = [previous] if previous else []
            if previous and made:
                video = previous.with_name(previous.name + made.suffix)
                revises += [video] if video.is_file() else []  # none when its render failed
            # Its tool servers, confined to the stage: the `[build_session].tools` of the package
            # it renders with (a preview, never the render) and every package `params.tools`
            # names, whole, as a swarm stage's.
            render, lent = session.get("connector", package.name), list(params.get("tools") or [])
            enabled = {n: registry.find(run.world_id, n, recorded) for n in [render, *lent]}
            for name, connector in enabled.items():
                if connector is None:
                    raise ConnectorError(f"{package.name} needs {name}, not enabled for this world")
            # The install it renders with is its to read and run, read-only.
            renders = enabled[render]
            installs = {render: Path(renders.folder)} if renders and renders.folder else {}
            named = [render] if session.get("tools") else []
            servers = registry.agent_servers(
                run.world_id, [*named, *lent], recorded, (run.id, stage_id)
            )
            tools = [f"mcp__{render}__{t}" for t in session.get("tools", [])]
            tools += [f"mcp__{name}__*" for name in lent]
            try:
                swarm.build(
                    run.world_id,
                    run.id,
                    stage_id,
                    stage.name,
                    folder,
                    project,
                    system=(source / session["system"]).read_text(),
                    task=build_session.task(
                        package.manifest,
                        source,
                        values,
                        inputs,
                        (template or {}).get("name", ""),
                        guide,
                    ),
                    inputs=[Path(p) for p in others],
                    brief=str(params.get("brief") or ""),
                    # generated: where the pinned Skill Packs are, and which of the connectors
                    # lent to this stage fills which of their requests in this world
                    packs=learning_svc.brief_lines(run.world_id, [*named, *lent]),
                    sandbox=build.sandbox(
                        project, folder, root, cache, secrets, domains, store, uv_cache, bun_cache
                    ),
                    installs=installs,
                    servers=servers,
                    tools=tools,
                    env={
                        # blanked for the CLI too, but its own sign-in: a connector may declare
                        # it (seat_on_mars_story does); the sandbox still denies it to Bash
                        **dict.fromkeys(set(secrets) - set(build.MODEL_CREDENTIALS), ""),
                        "npm_config_cache": str(cache),
                        "UV_CACHE_DIR": str(uv_cache),
                        "BUN_INSTALL_CACHE_DIR": str(bun_cache),
                        **build.pnpm_env(store),
                    },
                    data_dir=root,
                    model=params.get("model") or (world.model_for("worker") if world else None),
                    max_turns=int(limits.get("max_turns", build.MAX_TURNS)),
                    minutes=limits.get("minutes", build.MINUTES),
                    revises=revises,
                    note=run.send_back_note(stage.name),
                    resume=resume,
                    tmp=tmp,
                    fix=fix,
                )
            except Stopped as exc:
                raise OverBudget(str(exc)) from exc
            shutil.rmtree(tmp, ignore_errors=True)

        renders = str(session.get("connector", package.name))

        def again(cause: str) -> str:
            said = "refused the build again after it was sent back once to fix it"
            return f"{renders} {said}: {cause}"

        # In a workflow with reuse on (ADR 0038), the session's result (the build folder) and
        # the render's are keyed apart: the session by the package's `session_epoch` (else its
        # key identity), the render by the build it renders and its tool's package identity.
        # A render-only fix then renders the stored build again, with no new session.
        index = next(s.index for s in run.stages if s.id == stage_id)
        reusing = stage.config.get("reuse") is True
        session_keyed: tuple[str, dict[str, Any]] | None = None
        session_template: dict[str, str] | None = None
        if reusing and not taken:
            base = params.get(build_session.BASE)
            if base and "templates" in package.manifest:
                try:
                    found = build_session.template(package.manifest, folder, str(base))
                    session_template = {
                        "name": str(base),
                        "fingerprint": build_session.fingerprint(found),
                    }
                except ValueError:
                    pass  # no such Template: the seeding below says so
            _, whole = runner.results.stage_key(run, index)
            identity = connector_cache.session_identity(
                {**package.manifest, "version": package.version}
            )
            session_keyed = runner.results.part_key(
                run,
                index,
                "session",
                facts={**whole["facts"], "version": identity},
                stage={k: v for k, v in whole.items() if k != "facts"},
                model=params.get("model") or None,
                template=session_template,
            )

        def reused_said(said: str) -> None:
            whiteboard.agent(run.world_id, run.id, stage_id, build.AGENT, "worker")
            whiteboard.log(stage_id, build.AGENT, "session", said)
            whiteboard.update_agent(stage_id, build.AGENT, status="done")

        def keep_session() -> None:
            """Store the build a session finished, under the session's key."""
            if session_keyed is None:
                return
            try:
                spent = runner.stage_spend(run.id).get(stage_id, 0.0)
                runner.results.record(run, index, spent, session_keyed, "build")
            except Exception:
                log.exception("could not record the build session of %s", stage_id)

        if not taken and (call is None or call.visit != run.send_backs or call.status == "failed"):
            try:
                if started:
                    template, kept = started["template"], started["previous"]
                    previous = project.with_name(kept) if kept else None
                    resume = builder_session(run.id, stage_id) not in (None, started["session"])
                else:
                    # A send-back or Rerun revises the last build, kept as build.v<n> (n counting
                    # visits from 1), even one whose render failed; a stage never run starts
                    # fresh.
                    last = call if call is not None and call.visit != run.send_backs else None
                    previous = project.with_name(f"build.v{last.visit + 1}") if last else None
                    stored = (
                        runner.results.lookup(run.world_id, session_keyed[0])
                        if session_keyed is not None
                        else None
                    )
                    if previous and (previous.exists() or project.exists()):
                        build_session.keep(project, previous, made)
                    else:
                        previous, template = None, None
                    if stored is not None:  # the session's build is in the Result Store
                        shutil.rmtree(project, ignore_errors=True)
                        runner.results.materialize(stored, run, index, "build")
                        template = session_template
                        said = (
                            f"The build session is reused from run {stored.run_id}: its key"
                            " is unchanged, so only the render runs."
                        )
                        reused_said(said)
                    elif previous is None:
                        base = params.get(build_session.BASE)
                        start = source / session["starter"]
                        if base and "templates" in package.manifest:
                            start = build_session.template(package.manifest, folder, str(base))
                            fingerprint = build_session.fingerprint(start)
                            template = {"name": str(base), "fingerprint": fingerprint}
                        build_session.seed(project, start)
                    started = {
                        "visit": run.send_backs,
                        "session": builder_session(run.id, stage_id),
                        "template": template,
                        "previous": previous.name if previous else None,
                        **({"reused": stored.run_id} if stored is not None else {}),
                    }
                    mark.write_text(json.dumps(started))
                    shutil.rmtree(tmp, ignore_errors=True)  # an earlier visit's, cut short
                    resume = False
            except ValueError as exc:
                raise ConnectorError(str(exc)) from exc
            fix = ""
            if cause := started.get("fixing"):  # sent back by a refusal: the fix goes on
                if call is not None and call.attempts > started["attempts"]:
                    raise ConnectorError(again(call.error or cause))  # refused after the fix
                fix = build.refused(renders, cause)
            # a fix session that ended is not told again; a reused build needs none but a fix
            if not started.get("fixed") and (fix or not started.get("reused")):
                builder(previous, template, resume, fix)
                keep_session()
        arguments = session.get("arguments", {})
        then = {
            "calls": session.get("connector", package.name),
            "output": output,
            "template": template,
            "params": {
                "tool": session["tool"],
                **{k: build_session.fill(v, values) for k, v in arguments.items()},
                # the files params the builder made; the render takes the first input alone,
                # the rest were the builder's to read
                **{k: params[k] for k in FILES if k in params and k != "input_paths"},
            },
        }

        def render() -> None:
            """Calls the render; after a fix, any refusal but an abort fails the stage, saying
            the build was sent back once already (ADR 0035)."""
            try:
                registry.run_stage(run.world_id, run.id, stage_id, then, run.send_backs, recorded)
            except JobCancelled:
                raise
            except ConnectorError as exc:
                if not started.get("fixing"):
                    raise
                said = exc.cause if isinstance(exc, Fixable) else str(exc)
                raise ConnectorError(again(said)) from exc

        # The render's own result is keyed only when its tool is `pure`: the build it renders
        # (as it stands before the render), the stage's inputs, the tool and its package.
        renderer = registry.find(run.world_id, renders, recorded) if reusing else None
        pure_render = (
            renderer is not None
            and renderer.version is not None
            and connector_cache.policy(renderer.manifest, str(session["tool"])) == "pure"
        )

        def render_key() -> tuple[str, dict[str, Any]]:
            assert renderer is not None
            built = next(s.index for s in run.stages if s.name == taken) if taken else index
            return runner.results.part_key(
                run,
                index,
                "render",
                build=runner.results.result_hash(run, built, "build"),
                inputs=runner.results.stage_key(run, index)[1].get("inputs"),
                facts={
                    "name": renders,
                    "version": connector_cache.key_identity(
                        {**renderer.manifest, "version": renderer.version}
                    ),
                },
                tool=session["tool"],
                arguments=then["params"],
            )

        render_keyed = render_key() if pure_render else None
        rendered = runner.results.lookup(run.world_id, render_keyed[0]) if render_keyed else None
        if rendered is not None:  # the same build rendered by the same tool: laid in as made
            runner.results.materialize(rendered, run, index, "artifacts")
            said = (
                f"The render is reused from run {rendered.run_id}: the build it renders and its"
                " tool are unchanged."
            )
            reused_said(said)
        else:
            try:
                render()
            except Fixable as exc:
                # A cause the build can fix (issue 651, ADR 0035): back to the builder once, inside
                # the run's budget, then called again; recorded first, so a restart goes on with it.
                if taken:
                    raise ConnectorError(f"{renders} refused the build: {exc.cause}") from exc
                refused = registry.call_for(stage_id)
                attempts = refused.attempts if refused is not None else 0
                started = {**started, "fixing": exc.cause, "attempts": attempts}
                mark.write_text(json.dumps(started))
                said = (
                    f"{renders} refused the build: {exc.cause}. The builder is told and fixes it,"
                    f" once; then {renders} is called again."
                )
                whiteboard.log(stage_id, build.AGENT, "session", said)
                kept = started.get("previous")
                previous = project.with_name(kept) if kept else None
                resume = builder_session(run.id, stage_id) is not None
                fix = build.refused(renders, exc.cause)
                builder(previous, started.get("template", template), resume, fix)
                keep_session()
                started["fixed"] = True
                mark.write_text(json.dumps(started))
                render_keyed = render_key() if pure_render else None  # the fixed build
                render()
            if render_keyed is not None:
                try:
                    runner.results.record(run, index, 0.0, render_keyed, "artifacts")
                except Exception:
                    log.exception("could not record the render of %s", stage_id)
        # sent during the render, which ran on; a `from` stage has no builder to say it (#661)
        if runner.storage.stop_of(run.id) == "pause" and not taken:
            said = (
                "The run was paused during the render, so it pauses now that the render is done."
                " On resume it goes on from the next stage; the build and the render do not run"
                " again."
            )
            whiteboard.log(stage_id, build.AGENT, "session", said)
        if made and made.is_file():
            memory.record(run.world_id, run.id, stage_id, package.name, made)
        shutil.rmtree(project / "node_modules", ignore_errors=True)

    def pins(run: Run) -> dict[str, str]:
        return recorded_pins(workflow_svc, run)

    def effect_key(
        run: Run, stage_id: str, stage: StageDef, connector: str, tool: str, sent: Any
    ) -> str | None:
        """An outward-effect call's content-derived Idempotency Key (ADR 0038), only in a
        workflow with reuse on; None keeps the stage-id keys of every other workflow."""
        if stage.config.get("reuse") is not True:
            return None
        index = next(s.index for s in run.stages if s.id == stage_id)
        return runner.results.effect_key(run, index, connector, tool, dict(sent or {}))

    def said_before(run: Run, stage_id: str, connector: str, made_by: str) -> None:
        said = f"Already done by run {made_by} with the same content, so nothing was called again."
        whiteboard.agent(run.world_id, run.id, stage_id, connector, "worker")
        whiteboard.log(stage_id, connector, "result", said)
        whiteboard.update_agent(stage_id, connector, status="done")

    def call_connector(run: Run, stage_id: str, stage: StageDef) -> None:
        recorded = pins(run)
        called = registry.find(run.world_id, str(stage.config.get("calls", "")), recorded)
        if called is not None and "build_session" in called.manifest.get("capabilities", []):
            return build_stage(run, stage_id, stage, called, recorded)
        if not registry.is_publish(run.world_id, stage.config, recorded):
            folder = world_svc.folder(run.world_id)
            config = with_files(folder, run, stage_id, stage.config)
            project = config["params"].get(build_session.PROJECT)
            if called is not None and "templates" in called.manifest and project:
                # A direct render reads the world's Template `project` names in place (ADR 0028),
                # once prepared; its call records which, as a build's does.
                try:
                    found = build_session.template(
                        called.manifest, folder, str(project), build_session.PROJECT
                    )
                    build_session.prepared(found)
                except ValueError as exc:
                    raise ConnectorError(str(exc)) from exc
                config["params"][build_session.PROJECT] = str(found)
                fingerprint = build_session.fingerprint(found)
                config["template"] = {"name": str(project), "fingerprint": fingerprint}
            key = None
            asked = stage.config.get("params") or {}
            tool = str(asked.get("tool") or stage.config["calls"])
            if called is not None and connector_cache.effect(called.manifest, tool):
                key = effect_key(run, stage_id, stage, called.name, tool, asked)
            call = registry.run_stage(
                run.world_id, run.id, stage_id, config, run.send_backs, recorded, key
            )
            if made_by := call.request.get(REUSED_FROM):
                index = next(s.index for s in run.stages if s.id == stage_id)
                found_result = runner.results.lookup(
                    run.world_id, runner.results.stage_key(run, index)[0]
                )
                if found_result is not None:  # the files the first call's stage left
                    runner.results.materialize(found_result, run, index)
                said_before(run, stage_id, call.connector, made_by)
            output = Path(config["params"].get("output_path") or "")
            if output.is_file():  # announce what the connector left as an artifact
                memory.record(run.world_id, run.id, stage_id, str(stage.config["calls"]), output)
            return
        # A publish stage posts the input file with the values confirmed at the gate before it,
        # then records what went out as an artifact.
        index = next(s.index for s in run.stages if s.id == stage_id)
        confirmed = next(
            (d.publish for d in reversed(run.decisions) if d.stage_index == index - 1), None
        )
        folder = world_svc.folder(run.world_id)
        config, metadata, problem = publish_config(folder, run, stage)
        if problem:
            raise ConnectorError(problem)
        shown = registry.publish_preview(run.world_id, config, metadata, confirmed, recorded)
        assert shown is not None  # is_publish above
        made = registry.call_for(stage_id)  # a call finished: what it posted is recorded as is
        if called is not None and not (made and made.status == "done"):
            registry.require_setup(called)  # a missing sign-in waits; other problems fail it
        if shown["problems"] and not (
            made and made.status == "done" and made.visit == run.send_backs
        ):
            raise ConnectorError("; ".join(shown["problems"]))
        # What was confirmed goes out as is (a resolved schedule stays fixed); the fresh preview
        # only fills in a decision recorded before a field existed.
        fields = [
            {**f, "value": (confirmed or {}).get(f["key"], f["value"])} for f in shown["fields"]
        ]
        config["confirmed"] = {**{f["key"]: f["value"] for f in fields}, **(confirmed or {})}
        if config.get("input"):
            config["params"]["input_path"] = str(run_file(folder, run, str(config["input"])))
        if config.get("inputs"):
            config["params"]["input_paths"] = [
                str(run_file(folder, run, str(n))) for n in config["inputs"]
            ]
        key = None
        if called is not None:
            key = effect_key(run, stage_id, stage, called.name, "publish", config["confirmed"])
        call = registry.run_stage(
            run.world_id, run.id, stage_id, config, run.send_backs, recorded, key
        )
        out = registry.publish_result(call)
        made_by = call.request.get(REUSED_FROM)
        if made_by:
            said_before(run, stage_id, call.connector, made_by)
        elif out["already_posted"] or out["recorded_by"]:
            said = (
                "A person found the post and gave its links, so nothing was posted again."
                if out["recorded_by"]
                else "Found the post an earlier try made, so nothing new was posted."
            )
            whiteboard.agent(run.world_id, run.id, stage_id, call.connector, "worker")
            whiteboard.log(stage_id, call.connector, "result", said)
            whiteboard.update_agent(stage_id, call.connector, status="done")
        private_when = (called.manifest or {}).get("private_when", {}) if called else {}
        memory.write_artifact(
            run.world_id,
            run.id,
            stage_id,
            "publish",
            "publish.md",
            publish.markdown(shown["connector"], fields, out),
            kind="publish",
            fields={
                "connector": shown["connector"],
                "title": config["confirmed"].get("title") or f"Posted to {shown['connector']}",
                "sent": fields,
                "status": out["status"],
                "links": out["links"],
                "id": out["id"],
                # for upkeep.hidden_posts: the connector's word that the post went out for
                # everyone and when it goes live, and whether the stage said who sees it itself
                # (every param its connector's `private_when` names), not a connector default
                **{k: out[k] for k in ("public", "scheduled_for") if out[k] is not None},
                "visibility_said": all(k in config["params"] for k in private_when),
                **{
                    k: out[k]
                    for k in ("already_posted", "recorded_by", "comments", "comment_failed")
                    if out[k]
                },
                # not a Publish Record of its own: the post is its maker's (ADR 0038)
                **({REUSED_FROM: made_by} if made_by else {}),
            },
        )
        try:  # the post is out, a private upload too (issue 656): a failure here must not
            # fail the stage and post again
            lists_svc.published(run.world_id, run.id, out["links"], out["public"])
        except Exception:
            log.warning("run %s posted, but its Entries did not move", run.id, exc_info=True)

    def connector_stage(run: Run, stage_id: str, stage: StageDef) -> str | None:
        try:
            with scrubbed(stage_id):
                call_connector(run, stage_id, stage)
        except Unsure as exc:  # it waits at the "Did this post go out?" gate with this question
            return str(exc)
        except NeedsSetup as exc:  # nothing was done: it waits for the Setup, not failing the run
            log.warning("run %s waits at %s: %s", run.id, stage.name, exc)
            return setup_wait(exc.wait)
        except JobCancelled as exc:  # stopped as agents are, so the run ends aborted, not failed
            raise OverBudget(str(exc)) from exc
        finally:
            registry.settle(run.world_id, run.id, stage_id)

    worlds_dir = root / "worlds"
    worlds_dir.mkdir(parents=True, exist_ok=True)
    index = graph_index or McpGraphIndex(worlds_dir)
    writer = GraphWriter(migrated_db(root), worlds_dir, extract, graph_debounce)
    memory = Memory(migrated_db(root), root)
    stage_logins: dict[str, str] = {}
    """The World Login each running swarm stage names, by stage id."""

    def stage_servers(
        world_id: str,
        names: list[str],
        pins: Mapping[str, str] | None = None,
        run: tuple[str, str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """A swarm stage's tool servers; those that accept a login get the one it names."""
        login = stage_logins.get(run[1]) if run else None
        return registry.agent_servers(world_id, names, pins, run=run, login=login)

    swarm = Swarm(
        whiteboard,
        runtime or SdkRuntime(sandboxed_cli=settings.setting("SANDBOX_CLI") or None),
        memory,
        graphs=graph.WorldGraphs(world_svc, index),
        servers=stage_servers,
        clock=clock,
        budget=lambda run_id: runner.check_stop(run_id),  # the Budget, pause and abort live in Runs
        network=network,
        lists=lists.AgentLists(lists_svc),
    )

    def run_swarm(run: Run, stage_id: str, stage: StageDef) -> None:
        folder = world_svc.folder(run.world_id)
        load_skills(run)  # shared and pack skills the world lacks load from its folder
        cause = run.visit_cause(stage.name)  # an older send-back's note no longer applies
        note = cause.note if cause else ""
        # The Cast as it stands when the stage starts: an edit reaches every later stage.
        # The stage's worker count (its `agents` or the start's), one when it has none (ADR 0020).
        members = world_svc.cast(run.world_id, stage.config.get("agents") or 1) or []
        world = world_svc.get(run.world_id)
        staged = stage.config.get("model")  # the stage's model wins over the world's choice

        def model(role: str) -> str | None:
            return staged or (world.model_for(role) if world else None)

        cast = [CastEntry(m.name, m.role, m.prompt, m.tools, model(m.role)) for m in members]  # type: ignore[arg-type]
        config = {**stage.config, "packages": pins(run)}  # the agents' connector versions
        # generated, as a Build Session's: where the pinned Skill Packs are, and which of the
        # stage's connectors fills which of their requests; these agents have no shell
        lent = [str(t) for t in stage.config.get("tools") or []]
        config["packs"] = learning_svc.brief_lines(run.world_id, lent, shell=False)
        promised = "".join(str(config.get("output_type") or "").split())
        schema = registry.type_schema(
            run.world_id, promised.removeprefix("list[").removesuffix("]"), config["packages"]
        )
        if schema is not None:  # a type a connector declares: the judge projects its schema
            config["output_schema"] = schema
        if promised.removeprefix("list[").removesuffix("]") == "idea":
            # What the world made, from its files, so research never repeats it however far
            # behind the graph is. Failed and aborted runs made nothing.
            others = runner.list_all(run.world_id)
            made = {r.id: r.status for r in others if r.id != run.id and r.status in UNSPOILED}
            promoted = {r.promoted_from for r in others if r.promoted_from}  # unparks a card
            config["made"] = memory.made(run.world_id, made, promoted)
        if login := stage.config.get("login"):
            # checked again at the start: a login deleted since the save fails the stage here
            if login not in registry.logins.names(run.world_id):
                raise ConnectorError(
                    f"this world has no login named {login} any more: add it on Settings, or"
                    " take it out of the stage"
                )
            stage_logins[stage_id] = str(login)
        try:
            with scrubbed(stage_id):
                swarm.run_stage(
                    run.world_id,
                    run.id,
                    stage_id,
                    stage.name,
                    config,
                    folder,
                    [note] if note else [],
                    run.send_backs,
                    baseline=run.baseline,
                    cast=cast,
                    cause=None if cause is None else asdict(cause),
                )
                # a Person Check stopped or unanswered fails the stage (person_check.py)
                if why := registry.checks.failure(stage_id):
                    raise ConnectorError(why)
        except Stopped as exc:
            raise OverBudget(str(exc)) from exc
        finally:
            stage_logins.pop(stage_id, None)
            registry.settle(run.world_id, run.id, stage_id)

    def run_retro(run: Run, stage_id: str, stage: StageDef) -> bool:
        """The Retro stage: a judge-style session over the world's events, through the swarm's
        session seam so it is logged, costed and budgeted like any agent. True when it recorded
        a proposal, which then waits at the stage's skill gate."""
        folder = world_svc.folder(run.world_id)
        yaml = None
        if run.workflow_id and run.workflow_version:
            version = workflow_svc.version(run.workflow_id, run.workflow_version)
            yaml = version.yaml if version else None

        world = world_svc.get(run.world_id)
        model = world.model_for("retro") if world else None

        def ask(system: str, prompt: str, schema: dict[str, Any], parse: Any) -> Any:
            try:
                return swarm.ask(
                    run.world_id, run.id, stage_id, stage.name, folder, "retro",
                    system, prompt, schema, parse, model,
                )  # fmt: skip
            except Stopped as exc:
                raise OverBudget(str(exc)) from exc

        load_skills(run)
        events = world_svc.events_of(run.world_id, RETRO_TYPES)
        made = learning_svc.retro(
            run.world_id, run.id, stage_id, run.workflow_id, yaml, events, ask
        )
        return made is not None

    def spend(run_ids: list[str]) -> float:
        """The agents' estimated cost of these runs: what their Budget counts."""
        return sum(a.cost_usd for r in run_ids for a in whiteboard.list_agents(r))

    def stage_spend(run_id: str) -> dict[str, float]:
        """The agents' estimated cost of the run by stage id, for what a Rerun costs again."""
        by_stage: dict[str, float] = {}
        for a in whiteboard.list_agents(run_id):
            by_stage[a.stage_id] = by_stage.get(a.stage_id, 0.0) + a.cost_usd
        return by_stage

    def take(child: Run, run: Run, stage_id: str, names: list[str], folder: str = "") -> None:
        stage = next(s.name for s in run.stages if s.id == stage_id)
        source = (child.world_id, child.id, [s.id for s in child.stages])
        author = f"workflow:{stage}"
        memory.copy_artifacts(source, names, run.world_id, run.id, stage_id, author, folder)

    def setting(world_id: str, name: str) -> Any:
        world = world_svc.get(world_id)
        return getattr(world, name) if world else None

    def open_gate(run_id: str) -> Gate | None:
        return next((g for g in runner.storage.open_gates() if g.run_id == run_id), None)

    def cards(run_id: str, index: int) -> list[ArtifactFile]:
        run = runner.get(run_id)
        return agents.run_artifacts(memory, run, index) if run else []

    # Each world's Slack webhook stays the Channel until the world sets up a remote approver.
    approvers = remote.RemoteApprovals(
        migrated_db(root), registry, channels, open_gate, cards, base_url()
    )
    runner = Runner(
        run_storage(root),
        root / "dbos.sqlite",
        connector or connector_stage,
        root,
        notifier or Fanout(web_push, approvers),
        swarm=run_swarm,
        take=take,
        previews=previews(registry, world_svc, pins),
        spend=spend,
        monthly=lambda w: setting(w, "monthly_budget_usd"),
        cap_for=lambda w: setting(w, "run_cap") or DEFAULT_CAP,
        retro=run_retro,
        worlds=lambda: [w.id for w in world_svc.list_all()],
        poll_seconds=max(0.05, min(poll_seconds, 1.0)),
        items=lambda run, index, stage: fanout.items(memory, run, index, stage),
    )
    runner.lists = lists_svc
    workflow_svc = workflow_service(root, registry, runner)
    runner.pin = runs.pinner(workflow_svc)
    runner.preflight = preflight(registry, lambda run: recorded_pins(workflow_svc, run))
    registry.aborted = lambda run_id: runner.storage.stop_of(run_id) == "abort"
    registry.root_of = lambda run_id: runner.top(run).id if (run := runner.get(run_id)) else run_id
    runner.check = runs.checker(workflow_svc)
    runner.check_text = text_check(registry, pins)
    runner.stage_spend = stage_spend

    def key_facts(run: Run, stage: StageDef) -> dict[str, Any]:
        """What a stage's Result Key reads of other contexts (ADR 0038): a swarm stage's
        models as they resolve now, a connector stage's package at the version its run
        recorded, its epoch and listed non-secret Settings, and its tool's Cache Policy."""
        if stage.type == "swarm":
            world = world_svc.get(run.world_id)
            staged = stage.config.get("model")
            members = world_svc.cast(run.world_id, stage.config.get("agents") or 1) or []
            roles = {m.role for m in members} or {"worker"}
            return {
                "models": sorted(
                    {staged or (world.model_for(r) if world else None) or default_model()
                     for r in roles}
                )
            }  # fmt: skip
        if stage.type != "connector":
            return {}
        recorded = pins(run)
        called = registry.find(run.world_id, str(stage.config.get("calls", "")), recorded)
        if called is None or called.version is None:
            return {}
        manifest = called.manifest
        tool = str((stage.config.get("params") or {}).get("tool") or called.name)
        values: dict[str, Any] = {}
        if connector_cache.settings(manifest):
            _, shared, own = registry.setup_values(run.world_id, called.name, called.version)
            values = setup.resolve(manifest, shared, own)
        return setup.cache_facts(manifest, called.version, tool, values)

    runner.results.facts = key_facts

    def paid_result(result: StageResult) -> bool:
        """Whether the tool that made `result` is one its package marks `paid` today."""
        if result.package is None:
            return False
        called = registry.find(result.world_id, result.package)
        params = result.key_input.get("config", {}).get("params") or {}
        tool = str(params.get("tool") or result.package)
        return called is not None and connector_cache.paid(called.manifest, tool)

    runner.results.paid = paid_result

    def paid_stage(run: Run, stage: StageDef) -> bool:
        """Whether a connector stage calls a tool its package marks `paid`, at the version its
        run recorded (a check run's such stage must be Reused)."""
        if stage.type != "connector":
            return False
        called = registry.find(run.world_id, str(stage.config.get("calls", "")), pins(run))
        if called is None or called.version is None:  # only a package declares `paid`
            return False
        tool = str((stage.config.get("params") or {}).get("tool") or called.name)
        return connector_cache.paid(called.manifest, tool)

    runner.paid = paid_stage
    runner.results.packs = lambda world_id: dict(learning_svc.pins.get(world_id))
    runner.offered = lambda run, index: [
        c.path for c in remote.offered(agents.run_artifacts(memory, run, index))
    ]
    # On upgrade: versions saved before they recorded package versions take the world's pins.
    workflow_svc.stamp(registry.enabled)

    def swarm_tools(world_id: str) -> list[str]:
        """The Agent Tools and the world's connectors a swarm stage may use: an Ad Hoc Run's
        tools."""
        world = [c.name for c in registry.list_all(world_id) if "swarm" in c.stage_types]
        return [*AGENT_TOOLS, *world]

    async def sweep() -> None:
        while True:
            try:
                await to_thread.run_sync(lambda: whiteboard.expire(clock()))
                # Runs the MCP process started wait queued for this process to enqueue them.
                await to_thread.run_sync(runner.adopt)
                await to_thread.run_sync(listeners.sync)
                await to_thread.run_sync(registry.drain)
            except Exception:
                log.exception("sweep failed, retrying next tick")
            await asyncio.sleep(sweep_seconds)

    def workflow_of(world_id: str, run_id: str) -> str | None:
        run = runner.get(run_id)
        if run is None or run.world_id != world_id or run.workflow_id is None:
            return None  # an Ad Hoc Run has no workflow, and its name is its goal
        workflow = workflow_svc.get(run.workflow_id)
        return workflow.name if workflow else None

    def family(run_id: str) -> set[str]:
        """The run's id and those of the runs it came from."""
        ids: set[str] = set()
        run = runner.get(run_id)
        while run and run.id not in ids:
            ids.add(run.id)
            run = runner.get(run.parent_run_id) if run.parent_run_id else None
        return ids or {run_id}

    feeds = review_feeds.ReviewFeeds(world_svc, registry, workflow_of)
    outcome_notices: dict[str, str] = {}  # by connector, from the last upkeep
    notices = upkeep.notice_source(
        world_svc,
        memory,
        registry,
        lambda run_id: r.status if (r := runner.get(run_id)) else None,
        outcome_notices,
        clock,
        swarm.waiting,
        lists_svc,
        feeds.notices,
    )

    def setup_ready(world_id: str, name: str) -> bool:
        found = registry.find(world_id, name)
        return found is not None and not registry.missing(found)

    def resume_setup_waits() -> None:
        """Stages waiting for a connector's Setup run again once it is complete."""
        try:
            runner.resume_setup_waits(setup_ready)
        except Exception:
            log.exception("could not run the stages waiting for Setup again")

    def upkeep_once() -> None:
        resume_setup_waits()  # a Setup fixed while the api was down, or off the Connectors page
        upkeep.record_outcomes(world_svc, memory, registry, clock(), outcome_notices)
        upkeep.prune(world_svc, memory, clock())
        upkeep.sweep_results(world_svc, runner.results, clock())

    async def push_notices() -> None:
        """New Needs-you notices go to the browsers that asked for them."""
        while True:
            try:
                # Review Feeds are read here, never on a page load: Needs you shows the last.
                if text := await to_thread.run_sync(feeds.refresh):
                    web_push.alert(text)
                if await to_thread.run_sync(lambda: web_push.storage.targets("notices")):
                    found = await to_thread.run_sync(notices)
                    web_push.notices(
                        push.Notice(**n.model_dump(exclude={"url"}))
                        for n in found
                        if n.kind != "feed"  # pushed by item, above
                    )
            except Exception:
                log.exception("checking notices to push failed, retrying next tick")
            await asyncio.sleep(PUSH_NOTICE_SECONDS)

    async def upkeep_loop() -> None:
        # ponytail: an in-process interval, restarted with the app; both jobs are idempotent, so
        # a missed tick only delays them. Move to DBOS cron if they must run at fixed times.
        # Runs once at launch too, so an app restarted more often than the interval still does it.
        while True:
            try:
                await to_thread.run_sync(upkeep_once)
            except Exception:
                log.exception("upkeep failed, retrying next tick")
            await asyncio.sleep(upkeep_seconds)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # DBOS refuses its sync API on a running event loop, so launch and stop in a thread.
        await to_thread.run_sync(runner.launch)
        # The workflows table decides what is scheduled; DBOS's schedules follow it.
        await to_thread.run_sync(lambda: runner.sync_schedules(workflow_svc.scheduled()))
        sweeper = asyncio.create_task(sweep())
        # A Template's prepare the last process died in runs again (ADR 0028).
        await to_thread.run_sync(
            lambda: library.prepare_unfinished(
                [(world_svc.folder(w.id), registry.list_all(w.id)) for w in world_svc.list_all()],
                registry.packages.prepare,
            )
        )
        if registry.released:  # a Default List release: the checks that call it (ADR 0038)
            released = set(registry.released)
            registry.released.clear()
            await to_thread.run_sync(
                lambda: check_workflows.start_checks(runner, world_svc, workflow_svc, released)
            )
        upkeeper = asyncio.create_task(upkeep_loop())
        pusher = asyncio.create_task(push_notices())
        stop = threading.Event()
        # The GraphWriter's one thread: every world's rebuilds in turn (ADR 0003).
        rebuilds = threading.Thread(
            target=writer.run, args=(stop, graph_poll), name="graph-writer", daemon=True
        )
        if settings.setting("GRAPH_WRITER") != "external":
            rebuilds.start()
        # A session manager runs once, and a test may enter the lifespan twice: a fresh one each.
        for server in (tools, approvals):
            server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
        async with tools.session_manager.run(), approvals.session_manager.run():
            yield
        # A stop signal drains: no new stage starts, those at work finish up to the limit.
        await to_thread.run_sync(lambda: runner.drain(drain_seconds()))
        await to_thread.run_sync(runner.wait_drained)
        stop.set()
        for task in (sweeper, upkeeper, pusher):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if rebuilds.is_alive():
            await to_thread.run_sync(lambda: rebuilds.join(5))
        await to_thread.run_sync(listeners.stop)
        await to_thread.run_sync(approvers.flush)
        await to_thread.run_sync(index.close)
        await to_thread.run_sync(runner.shutdown)

    app = FastAPI(title="Kriflow", version=VERSION, lifespan=lifespan)

    @app.get("/api/health")
    def health() -> Health:
        return Health(version=VERSION)

    @app.get("/api/models")
    def models() -> Models:
        """The models a world, a role or a stage may choose, and the one used when none does
        (`KRIFLOW_MODEL`, else Claude Opus 5.5). Any other model id is priced at the most
        expensive of these."""
        return Models(default=default_model(), models=list(PRICES))

    delete = world_deleter(
        world_svc, workflow_svc, runner, registry, whiteboard, channels, learning_svc, lists_svc
    )
    app.include_router(worlds.router(world_svc, delete, lambda w: runner.set_cap(w.id)))
    app.include_router(worlds.events_router(world_svc))
    app.include_router(worlds.packs_router(SpritePacks(BUNDLED, root / "sprite-packs")))
    app.include_router(workflows.router(workflow_svc, world_svc))

    def send_message(run_id: str, change: RunChange, by: str) -> AppliedChange:
        """A Message: who gets it is checked first, then it is recorded as a Run Change, then
        it lands in each agent's inbox (the swarm's)."""
        to = change.payload.get("to") or None
        try:
            names = swarm.recipients(run_id, change.stage, to)
        except Refused as exc:
            raise Illegal(str(exc)) from exc
        applied = runner.message(run_id, change, by)
        p = applied.payload
        # The names checked above, not a second check: an agent that finished meanwhile still
        # gets it queued, so the recorded change and the log agree.
        swarm.message(run_id, change.stage, applied.id, p["text"], p["to"], p["interrupt"], names)
        return applied

    app.include_router(
        runs.router(
            runner,
            workflow_svc,
            world_svc,
            swarm_tools,
            retro,
            whiteboard.list_tasks,
            swarm.waiting,
            lambda: resources.waits(registry.packages.sandbox.resources),
            send_message,
            registry.answer_unsure,
        )  # fmt: skip
    )

    @app.get("/api/resources")
    def list_resources() -> list[dict[str, Any]]:
        """Every Resource with its Slots, their holders and its waiters (ADR 0030); install-wide.
        Each note names its run, top run, stage, package and since (Unix seconds)."""
        return resources.snapshot(registry.packages.sandbox.resources)

    app.include_router(connectors.router(registry, world_svc, workflow_svc, resume_setup_waits))

    def run_label(run_id: str, stage_id: str) -> tuple[str, str] | None:
        run = runner.get(run_id)
        stage = next((s for s in run.stages if s.id == stage_id), None) if run else None
        return (run.name, stage.name) if run and stage else None

    app.include_router(logins.router(registry.logins, world_svc, workflow_svc, run_label))
    app.include_router(person_checks.router(registry.checks, run_label))
    app.add_exception_handler(RequestValidationError, logins.no_echo)
    app.include_router(tasks.router(whiteboard, runner.get, clock))
    app.include_router(lists.router(lists_svc, lambda w: world_svc.get(w) is not None))
    app.include_router(agents.router(whiteboard, memory, runner.get, runner.family))
    app.include_router(graph.router(world_svc, index, writer))
    app.include_router(graph.stalled_router(world_svc, writer))
    # The Updating notice shows on the page only: pushing it would ring phones every deploy.
    app.include_router(upkeep.notices_router(drain.with_updating(runner, notices)))
    app.include_router(drain.router(runner, drain_seconds()))
    app.include_router(backfill.router(runner, world_svc))
    app.include_router(check_workflows.router(runner, world_svc, workflow_svc))
    app.include_router(review_feeds.router(feeds, family))
    app.include_router(
        library.router(
            memory,
            world_svc,
            runner.list_all,
            registry.list_all,
            workflow_svc,
            runner.get,
            lambda run, calls: registry.find(run.world_id, calls, pins(run)),
            registry.call_for,
            registry.packages.prepare,
        )
    )
    app.include_router(notifications.router(channels, world_svc))
    app.include_router(notifications.push_router(web_push, push_keys.public))
    app.include_router(
        learning.router(
            learning_svc,
            world_svc,
            workflow_svc,
            runner,
            lambda world_id: world_svc.events_of(world_id, SCORECARD_TYPES),
        )
    )
    app.include_router(skill_packs.router(learning_svc, world_svc))
    # Sessions someone waits on wait for the network only briefly, then say it is down.
    asked = Patient(swarm.runtime, replace(swarm.network, first=5, most=30, limit=ASKED))
    app.include_router(evals.router(world_svc, memory, asked))
    conversations = assistant.Conversations(migrated_db(root))
    reads = (
        runner, world_svc, workflow_svc, whiteboard, index, asked, conversations,
        registry.call_for,
    )  # fmt: skip
    asker = assistant.RunAssistant(*reads, cards=cards)
    tools = mcp.server(
        world_svc,
        workflow_svc,
        whiteboard,
        runner,
        delete,
        memory=memory,
        lists=lists_svc,
        retro=retro,
        ask=asker.ask,
        logins=registry.logins,
    )
    app.include_router(planner.router(world_svc, asked, tools, registry))
    app.include_router(assistant.router(*reads, cards=cards))
    app.include_router(save_to_workflow.router(*reads))
    # The same tools over Streamable HTTP for scripts and remote connectors, with an API token.
    # Stateless: each request stands alone, so nothing is lost when the api restarts.
    app.router.routes.append(Route("/mcp", McpEndpoint(tools)))
    approvals = mcp.approvals_server(runner, asker, registry)
    app.router.routes.append(Route(remote.PATH, McpEndpoint(approvals)))
    operator = auth.Operator(migrated_db(root))
    listeners = remote.Listeners(
        registry,
        lambda name: operator.provision(f"{name} remote approvals", remote.SCOPE),
        internal_url().rstrip("/") + remote.PATH,
    )
    if old := settings.old_settings_line():
        log.warning(old)
    if password := settings.setting("PASSWORD"):
        operator.set_password(password)
    app.include_router(auth.router(operator, world_exists=lambda w: world_svc.get(w) is not None))
    if WEB_DIST.is_dir():
        app.mount("/", SpaFiles(directory=WEB_DIST, html=True), name="web")
    app.add_middleware(worlds.EventCursor, worlds=world_svc)
    if operator.enabled:
        app.add_middleware(auth.SignedIn, operator=operator)
    return app
