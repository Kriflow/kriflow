# Kriflow

Kriflow was called Swarmify until November 2026. The code says Kriflow; the old names that are
stored on disk, wired into a box or read by installed packages stay, and the old settings and
commands keep working for now: see Names kept from Swarmify.

A swarm of Claude Code agents sharing one graphify memory per world, running gated workflows.
Use it for research briefs with cited sources, drafts you approve or send back, scheduled
monitors that return a typed list of what changed, or a weekly short video; what a workflow makes
comes from its stages and the connectors a world has, not from Kriflow itself.

Python core (FastAPI, uv workspace, one package per bounded context), React web skin (Vite, pnpm
workspace), one monorepo. Domain docs live in the Obsidian vault, see `CONTEXT.md`.

## Setup

1. Install [mise](https://mise.jdx.dev): `brew install mise`, then activate it in your shell
   (`echo 'eval "$(mise activate zsh)"' >> ~/.zshrc`). mise installs the pinned Python, Node, uv
   and pnpm from `mise.toml`; nothing else is needed globally.
2. `mise install` installs the toolchains.
3. `mise run install` installs Python and web dependencies (the connector sandbox's launcher
   among them) and Playwright's Chromium.
4. On Linux, install bubblewrap, socat and ripgrep for the connector sandbox
   (`apt install bubblewrap socat ripgrep`); Ubuntu 23.10 and later also need
   `sudo tools/allow-bwrap-userns.sh` (see The connector sandbox). macOS has what it needs.

Run pnpm through mise (`mise run ...` or `mise x -- pnpm ...`). A bare `pnpm` may resolve to
corepack, which cannot download the pinned pnpm and exits with an error that is easy to miss
behind a pipe, so the web tests silently never run.

## Tasks

| Task | What it does |
|---|---|
| `mise run dev` | API with reload on :8000 and Vite on :5173 (proxies `/api`) |
| `mise run lint` | ruff, ruff format, pyright, import-boundary check, tsc |
| `mise run test` | pytest with an 85 percent coverage gate, then Vitest (browser mode) |
| `mise run e2e` | builds the web skin and runs Playwright against the real API |
| `mise run gen-client` | regenerates `apps/web/src/api/schema.d.ts` from the OpenAPI schema |
| `uv run kriflow-eval` | the baseline against swarm eval, against the running API with the real model (see Eval below) |
| `uv run kriflow-mcp` | the Kriflow MCP server over stdio (`claude mcp add kriflow -- uv run kriflow-mcp`); over HTTP it is `/mcp` with an API token (see Sign-in) |

Data lives in `KRIFLOW_DATA_DIR` (default `~/.kriflow`, or an existing `~/.swarmify` while
`~/.kriflow` does not exist): `swarmify.db`, the DBOS system database
`dbos.sqlite`, and one folder per world under `worlds/<id>/`. The API streams every world's events at `GET /api/worlds/<id>/events` (SSE,
`?since=<seq>` starts after the `X-Event-Seq` every `/api` GET carries, the log position its
snapshot reflects, so a page loses nothing between its load and its subscribe; `Last-Event-ID`
resumes; with neither it starts at the head, and `?since=0` replays the whole log; every stream opens with an id-only frame naming the seq it starts after, so a
reconnect before the first event still resumes; `GET /api/events` takes the same for every world); the MCP server writes to the same database, so its actions show up there.

## Workflows

A workflow is YAML saved into a world. Every save is a new immutable version; runs pin the version
they started with. Stages are one of four types, each written as `- <type>: <stage name>`:

```yaml
name: Weekly brief
schedule: "0 8 * * 1"      # optional cron
budget_usd: 5              # optional
budget_warn_usd: 4         # optional, below budget_usd; 80 percent when left out
agents: 4                  # optional
stages:
  - swarm: research        # goal, done_when; optional tools, graphs, output_type, produces, model
    goal: Find what changed in heat pumps this week.
    done_when: 5 findings ranked, each with a source link
    tools: [web_search, graph]
    produces: [findings.md]
  - gate: pick             # ask; optional kind: pick | approve | confirm
    ask: Pick the finding worth a brief.
    kind: pick
  - connector: render      # calls (defaults to the stage name); optional input (or inputs: [a, b]), output, params
    calls: slides          # any connector the world has; params are its own (its Manifest says)
    input: findings.md
    output: brief.pdf
    params: {theme: plain}
  - workflow: trends       # runs: a workflow id; optional take: artifacts to copy from the child
    runs: wf_01HX...
    take: [brief.md]
```

Rules checked on every save and by the editor as you type, each reported with its stage and a
rule name: a publish connector must come right after a gate (ADR 0007); workflow stages may not
form a cycle and may nest at most two deep (ADR 0013); every connector must exist in the world and
allow the stage type; a connector's `input`, and each of its `inputs`, must be produced by an earlier stage (a stage names
`input` or `inputs`, not both); a swarm stage may `produce` only text files (`video.mp4` comes from
a connector stage, or a Build Session from a script, since swarm agents write text); and a connector stage
must pass its connector's own check (`connector_params`): the input, output and params its
Manifest declares, a publish stage's preview problems (the ones its gate would show), and the
rules of a package's `check` tool, and that the world has the Template a stage's `base` (a
build) or `project` (a direct render of a package declaring Templates) names. A typed input (see
Typed contracts) read from a swarm stage's `produces` needs that stage to declare the same
`output_type` (`output_type`, naming both stages and the type), and two connectors declaring one
type name with different schemas fail the stage that names it (`type_conflict`). So a broken stage is caught when
the workflow is saved, not after the stages before it spent the budget. The editor's planner is
told each connector's params and every typed input of the world's connectors, so it
drafts the `output_type` they need.
`POST /api/worlds/<id>/workflows` creates, `POST /api/workflows/<id>/versions` appends,
`POST /api/worlds/<id>/workflows/check` only reports (violations, the parsed model and, with a
`schedule`, `next_run_at`). The MCP server exposes `save_workflow`, `check_workflow`,
`list_workflows` and `get_workflow`.

### Workflow editor

The editor at `/worlds/<id>/workflows/new` (and `/<workflow id>`) has three views of one text:
**Planner** (the planner chat), **Stages** (a visual list: workflow fields, one card per stage
with its fields, move up and down, remove, add by type) and **YAML**. Every edit in any view
rewrites the YAML, which the other views project, and the check runs on each change. The
aside shows the stage rail, the schedule with its next run, the versions, and "Copy to another
world".

- **Starter workflows.** A new workflow opens on the first of four starters, the others one
  click away above the tabs: a research brief (one swarm writes a cited `brief.md`), a draft with
  approval (outline, draft, an approve gate), a scheduled monitor (every Monday, a `list[finding]`)
  and the weekly short (ranked ideas, then a pick). Each uses only stage types and tools every
  world has and passes the check as it stands; `<your topic>` and `<your question>` are yours to
  fill. Picking another replaces an untouched draft and asks first when you have edited it.
  `GET /api/workflows/starters` lists them (`kriflow_workflows.starters`).
- **Planner chat.** `POST /api/worlds/<id>/planner` with `{"message", "yaml", "workflow_id",
  "session_id"}` runs one turn of a Planner session on the AgentRuntime whose tools are the
  Kriflow MCP server's own `check_workflow`, `save_workflow`, `get_workflow`,
  `list_workflows` and `start_run` (only when asked to run a saved workflow), called in-process. It answers `{"reply", "yaml", "session_id", "saved"}`:
  `yaml` is the whole draft after the planner's changes (the editor adopts it, unsaved),
  `session_id` continues the conversation next turn, and `saved` is the version the planner
  saved when asked to. A session that fails or answers off-schema is a 502; send again.
- **Schedule.** `schedule` is a cron expression in UTC (five fields, or six with seconds
  first), checked on save with the same parser DBOS uses. Saving a version registers (or
  removes) a DBOS cron for the workflow; each fire starts an ordinary run of the current
  version, which appears on the runs page like any other. At launch the API makes DBOS's
  schedules match the workflows table, so a save from the MCP process while the API was down
  is picked up then. Deleting a world removes its schedules.
- **Save as workflow.** `POST /api/runs/<id>/workflow` (`{"name"}` optional) turns a done run's
  stages, exactly as the run recorded them, into a new workflow in its world; the run timeline
  has the button. An ad hoc run (T20) becomes repeatable the same way. Tasks the operator added
  to a swarm stage by hand (`added_by` `operator`) are kept: the saved stage's goal ends with
  "Also do these tasks:" and one line per task, so the next run's planner seeds them again.
- **Copy.** `POST /api/workflows/<id>/copy` with `{"world_id"}` saves the current version as a
  new workflow in that world, refused with the violations when the world lacks a connector.

## Runs

`POST /api/workflows/<id>/runs` (body `{"version": n}` optional, the current version otherwise)
starts a run pinned to that version; optional `budget_usd` (see Budget and baseline) and `agents`
(1 to 8 workers per swarm stage) override the workflow's. A run's worker count is `agents` in the
start body, else the workflow's `agents`, else the world's agent count; each swarm stage carries it
in its config, so forks and restarts keep it, and saving the run as a workflow writes it back as
`agents`. The world overview starts a workflow's run with one click, taking the budget and worker
fields above the list when filled. `POST /api/worlds/<id>/runs` with `{"goal": "..."}` (optional
`done_when`, `budget_usd`, `baseline`) starts an Ad Hoc Run: one swarm stage on the typed goal
with every connector of the world that swarm stages may use as its tools, no workflow pinned
(`workflow_id` and `workflow_version` are null, the runs page says `ad hoc`), its notes feeding
the world's graph like any run's. The world overview has the form, its button "Run this goal"
with an optional budget.

Every start of a run of a workflow version (start, promote, fork, a scheduled tick, a child run,
MCP `start_run` and `fork_run`) first runs today's workflow check on that version, since rules
and connectors change after a version is saved. A version with violations is refused: 409 over
HTTP with `detail` and `violations`, the reason in the skin, `{"violations": [...]}` from MCP; a
scheduled tick logs it and starts nothing, and a child run's workflow stage fails with it.
`GET /api/worlds/<id>/workflows` lists each workflow's current `violations`, and the world
overview marks a workflow that fails the check.

Each run is one DBOS workflow (ADR 0014) with the run id as
its workflow id and one DBOS step per side effect: load the run, save each new state, execute a
stage. A crash or restart resumes at the last completed step, so a finished stage never runs again.
Each stage at work holds one of its world's run slots, at most the world's run cap at once (two by
default, a world setting that takes effect live). A run waiting at a gate, paused or waiting on a
child run holds none, so runs left at gates never keep a new run from starting; a queued run reads
queued until its first stage gets a slot.

Run status is one of queued, running, waiting_gate, paused, done, failed, aborted; stage status one
of pending, running, waiting, done, failed, skipped. The rules live in `kriflow_runs.machine`, a
pure function from (stage kinds, state, event) to (next state, commands); the DBOS workflow only
executes the commands. Every state change appends a `run.updated` event carrying the whole run to
the world's stream, which the runs page and the run timeline render live.

A connector stage calls its connector (see Connectors below), a swarm stage runs its worker (see
Agents below), a gate waits for a person (see Gates below), and a workflow stage runs a child run
(see Child runs below).
`GET /api/worlds/<id>/runs` lists runs newest first; `GET /api/runs/<id>` returns one with its
stages and decisions. Each stage names the connector it `calls` (connector stages) and what it
`ask`s (gates), so a page can tell an audio stage from a publish stage and show a gate's question
after it was answered. The runs page filters by workflow (or ad hoc) and status, and shows each
run's duration.

### The run page

The run page reads the run, its events and its artifacts only (ADR 0002), top to bottom:

- **Status line**, one sentence: `<stage> is working · step i of n · m so far`, `Waiting for you:
  <the gate's ask>` with `Answer now` (the gate opens on the page), `Done in <duration>.` with where
  it was posted and `Open the post`, `Stopped at <stage>: <error>` with `Fork from here`, or
  `Paused at` / `Aborted at`. A failed or aborted run says its finished stages keep their artifacts,
  and `Nothing was posted.` when a publish stage did not run.
- **Result**: the run's latest primary output in place: a video or audio player, an image, a
  document's first lines with `Open`, or a list's item cards. At a review gate it is the thing under
  review.
- **Spend**: `$x of $y budget` with its bar; `Compare with one agent` opens the baseline note.
- **Stage rail**: a step per stage with its type, state and duration. Clicking one selects it and
  keeps it in the URL as `?stage=<id>`; by default the current stage, else the one that made the
  result, else the last.
- **Stage panel** for the selected step: a swarm's agents (what each does now, in words), whiteboard,
  verdict and artifacts; a gate's ask and your decision; a `timings.json` of takes, one per scene
  with its length, engine and any join with no silence; a Build Session's log in words, its tool's
  progress (`Rendered 412 of 870 frames`), what it made and its project folder; a video's progress and player; a
  publish stage's title, place, visibility, time, link and Outcome; the retro's proposal and how it
  went. Every connector stage keeps the raw call under `Technical details`.
- **Live log** of the selected stage in words; a JSON answer collapses to one line (`Planned 5
  tasks`) that opens.

## Budget and baseline

A run's Budget (Russ in the Pied Piper skin) is its spend ceiling in US dollars. One rule
(`Runner.budget_for`) sets it for every way a run starts (start, ad hoc, fork, promote, schedule):
`budget_usd` in the start body (`POST /api/workflows/<id>/runs` or `/api/worlds/<id>/runs`), else
the workflow's `budget_usd` (a fork keeps its source run's Budget), else 5 USD
(`budget.DEFAULT_USD`), then capped by the world's Monthly Budget (below). A child run spends its
parent's. Spend is the Agent SDK's estimate, not your bill.

- Cost hook: every model step of an agent session (one per tool call) adds an estimate priced
  from the step's token usage at the price of the model it ran on (`kriflow_swarm.sdk.PRICES`:
  Claude Opus 5.5, Sonnet 5.5 and Haiku 4.5; any other model is priced at the most expensive of
  them, so the Budget errs high), and the session's result trues the sum up to the SDK's own total.
  After each estimate the hooks ask the Budget, which refreshes the run's `spent_usd` (the run and
  every child run below it, ADR 0013) and streams it as `run.updated`.
- At 80 percent a `budget.warning` event goes to the world's stream and the Notifier, once per
  budget value. A workflow may set its own warn amount with `budget_warn_usd` (below its
  `budget_usd`, which it then needs), and the start body may override it with `budget_warn_usd`
  (below the run's Budget, else 422). A fork, promote or scheduled run keeps the warn amount; a
  Budget cut below it by the Monthly Budget warns at 80 percent again. At 100 percent the agents stop: the session ends where it is (its id kept), further
  tool calls are denied, and the stage waits at a budget gate (`gate.opened` with kind `budget`,
  run status `waiting_gate`, `over_budget` true). An agent (planner, worker or judge) whose session
  would start over budget does not start.
- The budget gate takes money or an abort, never a decision. `POST /api/runs/<id>/budget` with
  `{"budget_usd": total}` sets the new total (not an increment, so a double click adds nothing
  twice; it must be above what was spent); the stopped stage runs again and its agent resumes its
  session. `POST /api/runs/<id>/abort` ends the run. The MCP server exposes `set_budget`.
- Monthly Budget: a world setting (`monthly_budget_usd`, none by default). Every run that starts
  gets its Budget cut down to what is left of the calendar month (the sum of the world's top
  runs' `spent_usd` this month, `GET /api/worlds/<id>/spend`); once that is spent, starting a run
  is refused with 409 until the budget is raised or the month turns, and a scheduled tick starts
  nothing.
- Baseline (Hooli in the Pied Piper skin): `{"baseline": true}` in the start body runs every swarm stage with
  one worker and no graph: no planner (the goal is its one task), no judge (so no typed
  projection), no graph tools and no graph-first rule. `GET /api/runs/<id>/baseline`
  returns the newest finished baseline of the same workflow, and the run page shows its cost and
  duration beside the run's own.

## Child runs

A workflow stage (`- workflow: <name>`, `runs: <workflow id>`, optional `take: [names]`) starts a
child run of that workflow's current version, in whatever world the workflow lives (ADR 0013).
The child is linked both ways: the stage carries `child` (id, world, name) and the child carries
`parent`. The parent's stage stays running and the parent waits on its control topic, as at a
gate, until the child's workflow sends its end. Then each name in `take` is copied from the
child's artifacts (the latest stage that made it wins, sidecars included, frontmatter kept as
provenance) into the parent stage's `artifacts/` folder, with an `artifact.created` event each,
and the parent moves on. A child that fails or is aborted, or a name it never made, fails the
stage with a plain error.

- A child spends its parent's budget: `GET /api/runs/<id>/agents` lists the agents of the run
  and of every run below it, so the run's estimated cost includes its children, and
  `RunControl.family` names the runs a Budget (T15) adds up.
- Aborting a run aborts every run below it; the parent ends aborted, not failed. Aborting only
  a child fails the parent's stage.
- Children wait on their own unpartitioned queue (`child-runs`); their stages take run slots of
  their world like any run's, and a parent waiting on its child holds none.
- Cycles and nesting deeper than two are refused when a workflow is saved; a run whose pinned
  workflows were edited since also stops a third level with an error.
- A send-back to a workflow stage starts a fresh child; a restart resumes the wait on the same
  one.
- A fan-out stage (`for_each`, ADR 0031) runs one child per Item, `max_parallel` at once, and
  raises an `items` gate (retry or continue) once every Item settled and some failed. An Item
  whose child failed is run again once by the stage itself (the Item's `retries` says so),
  forked in its family from the stage its child failed at, keeping what came before, inside the
  run's Budget (ADR 0036). A retry from the gate does the same; nothing reruns an Item from its
  first stage when earlier ones finished. A failed Item can also be retried at once, while its
  siblings still run (one may wait at a human gate for days):
  `POST /api/runs/<id>/items/<key>/retry` (optional `{"stage": "<name>"}` to run again from an
  earlier stage whose own earlier stages finished) forks its child from the first stage it did
  not finish, keeping what it finished, in the same family, and links the fork as the Item's
  child. `POST .../items/review` takes `from_stage` (Item key to stage) the same way. A Fork of a
  child run is refused (409): it would have no parent, so its Item goes again from the parent. A send-back to a fan-out stage whose note names Items (key or title, whole words, any
  case) reruns only those and keeps the others' last results; a note naming none reruns them all.
  An Item named only in a sentence (split at `.`, `!`, `?`, `;` or a new line) holding keep,
  pass, fine, leave, unchanged, as is or as they are is kept, so "Paragraph 2: redo it.
  Paragraphs 1 and 3 pass; keep them." reruns only paragraph 2.
- With `from_list` instead of `for_each` the Items are a World List query's Entries (`list`,
  `status`, `where`, `order`, `take`, `on_start`, `on_finish`). The parent claims the Entries no
  other run holds in one transaction and hands each to its child, which is given the Entry's
  file; a run that ends frees what it holds in the same transaction. No match finishes the stage
  at once, with no child. `runs_by: {field, map}` picks each child's workflow from an Entry
  field; an unmapped value fails that Item only. `on_start` is shown while the child holds the
  Entry and never stored, so a run that ends for any reason leaves the Entry in its real status
  (ADR 0036). A child that worked an Entry and failed counts it in the Entry's `failures` with
  the reason in `failure` and leaves it in its queue; at the list's `max_failures` (2 by
  default) it moves to the list's `parked` status, and no claim takes it until a person moves it
  (a person's move resets the count). A child aborted by a person moves its Entry to the list's
  first `review` status. Fields its agents wrote stay, labelled `unfinished` with the run and
  how it ended. An Entry already published, done or rejected stays there, with what happened
  noted. Such an Item's Entry is back with its List, so it needs no answer at the stage's gate.
- The runs page shows `child of <parent>` on each child, the run timeline links a workflow stage
  to its child and a child to its parent, and the gates inbox labels a child's gate with its
  parent.

## Gates

A gate stage pauses the run until a person answers. `GET /api/gates` is the inbox: every open
gate across all worlds and runs, newest first, each with its `ask`, `kind` and the earlier stages
it may send the run back to. The web skin shows it at `/gates` and renders each kind:

- `pick` takes a `choice` (idea cards arrive with the swarm; until then the pick is typed).
- `approve` approves, or names `send_back_to`, an earlier stage that runs again with the note in
  its context (`notes` on that stage). Each gate counts its own send-backs: it may send the run
  back `max_send_backs` times (2 when the workflow leaves it out), and the next is refused (409).
  The inbox shows how many revisions the gate has left. A stage that runs again with work
  already done revises it: a swarm stage gets one rework task saying so, with the note and its
  own previous artifacts as required reading (a Build Session, below, its last build).
  Only the note of the send-back that caused this visit reaches a stage: a later stage that
  reruns because the send-back named an earlier one gets no note, not an older one of its own.
- `confirm` takes a plain yes before anything goes out.

`POST /api/runs/<id>/decision` with `{"choice", "note", "send_back_to"}` answers the gate. Every
decision is a markdown artifact with frontmatter in the stage folder,
`worlds/<world>/runs/<run>/stage_<id>/decision.md`, and appears in the run's `decisions`.
The newest decision of each gate (its choice, the artifact it names and the note) is required
reading in the planner's and every worker's prompt of each later swarm stage; a gate whose newest
decision is a send-back is left out until it decides again.
`POST /api/runs/<id>/pause`, `/resume` and `/abort` act on the run; a pause lands at once at a gate.
Mid swarm or retro stage, pause and abort stop every agent at its next step, like a spent Budget:
a paused stage goes back to pending and runs again on resume, its agents resuming their sessions;
an aborted one fails. A connector stage, or a stage waiting on a child run, is not stopped midway:
the pause lands when it finishes. Abort cascades to child runs. A run whose workflow is not
there to read the abort (a queued run, or one whose workflow is gone, ended or of another
application version) is ended aborted at once by whoever aborts it. A person's abort always wins
(ADR 0034): once a run's stop is abort, no gate answer, send-back, resume or Run Change queued
ahead of the abort moves it on, and no stage starts, a publish least of all, on any path (with or
without a run slot, after a restart or an adoption); the run ends aborted instead. The MCP server
exposes `list_gates`, `decide_gate`, `pause_run`, `resume_run`, `abort_run` and `get_run`; it acts
on the API process's runs through DBOS's system database, so it needs the API running. It also
has `start_run` (the start body's fields), `fork_run` (`run_id`, `stage`) and `list_artifacts`
(`run_id`, optional `before`, as `GET /api/runs/<id>/artifacts`). The MCP process hosts no DBOS,
so a run it starts or forks is recorded queued and the API enqueues it on its next sweep (every
15 seconds, `Runner.adopt`).

The Runs context has a `Notifier` port (ADR 0012). `gate.opened` and `run.ended` are appended to
the world's event stream and handed to the notifier; the adapter logs a line until Slack ships
(T16), and tests use a recording fake.

## Connectors

A connector is an MCP server (a command line or an http(s) URL), the credential names it needs,
its kind (tool, stage or publish) and the stage types allowed to use it (swarm, connector). A
publish connector is only ever allowed in connector stages, and the editor makes it follow a gate.
Every world starts with the default packages, `connectors/python_script` and the Default List's
(see Default packages), and a world adds its own (any MCP server) on the Connectors page.

`web_search` and `graph` are not connectors but Agent Tools: the core gives them to swarm stages,
with no package, version or credentials. A swarm stage lists them in `tools` like a tool
connector (`tools: [web_search, graph]`); the Connectors page does not show them and no connector
may take their names.

`lists` is the Agent Tool of the world's World Lists: a stage that names it gets `read_list`
(statuses and Entries, filtered by status and fields, ordered by `score`, `time` or a numeric
field, `-` for descending), `add_entry` (a key already in the list returns its Entry unchanged,
`added` false), `set_entry_status` and `set_entry_fields`. A World List is declared per world with
its statuses (the first is where an Entry starts), which count as done and rejected, and which
wait for a person (`review`: while any Entry is in one, Needs you lists a `review` notice),
which only show while a run works on an Entry (`working`, never stored: setting one is refused
unless the run holding the Entry does it), where a failing Entry parks (`parked`, a status named
parked by default) and after how many failed runs (`max_failures`, 2):
`PUT /api/worlds/<w>/lists/<name>`, then `GET|POST .../entries`, `POST .../status` (several keys
at once, with a note), `GET|PATCH .../entries/<key>` (the Entry with its history). The MCP server
has the same calls (`declare_list`, `list_lists`, `read_list`, `get_entry`, `add_entry`,
`set_entry_status`, `set_entry_fields`). Every add and change is an `entry.added` or
`entry.changed` event on the world's stream with who and the note. The web skin's Lists page
(`/worlds/<w>/lists`, phone first) shows a list as status chips over cards: tick several and
move them to any status with one optional reason, or open an Entry's sheet to edit its score
and fields, move it, and open its file, the runs that held it and its history.
A list may also name its `published` status: when a run holding an Entry posts, a private
upload too, the Entry moves there and stays, with the post's links and whether each is public
in its `posted` field (#656). A gate's `entry`
(`{approve, send_back, reject}`) moves the run's Entries when a person answers on the web or
through a Remote Approval (reject: the run aborted at the gate), never when an agent answers
through MCP. One gate answer lets every publish stage right after it run (ADR 0007).

A connector's keys are Credentials of its package's Setup (see Connector Packages), stored in
`<data dir>/setup.json` with mode 600; the app refuses to read it when group or others can.
Values never enter the database, a run, a workflow or an API response. A command connector gets
exactly its own values as its process environment, merged over the MCP SDK's safe defaults (PATH,
USER, SHELL, TERM, LOGNAME), and runs in the connector sandbox (see The connector sandbox); a URL
connector gets them as request headers of the same name.

- `GET /api/worlds/<id>/connectors` lists the packages the world enables, each with the keys of
  its required Setup fields still `missing` for the world.
- `GET /api/worlds/<id>/packages/<name>/health` answers `[{"name", "ok", "message"}]`: first a
  GET of each Service the package declares (`[[services]]`, at each URL its Setting holds, a
  comma-separated list being several, plus the service's `health` path), then the checks of its
  health tool, the one its `health` field names, one per thing it depends on. It is `[]` for a
  package with neither, and 502 when the tool cannot be called. The connectors page shows them
  as up or down when it opens.
- Typed contracts (issue 133): a connector may declare named input types, each a JSON Schema
  (`types`, as `{"recipe": {...}}`), and which of a stage's inputs takes which (`input_types`, by
  position over `input` or `inputs`, null for an untyped one). A package declares them in its
  Manifest (`[types.<name>]`); an added connector gives them in its
  `POST /api/worlds/<id>/connectors` body, checked to be lower_snake_case names of valid
  schemas. A swarm stage promises a type with `output_type: <name>`: its judge then answers each
  item's `fields` in the type's schema (structured output), an answer that does not fit fails
  that judge session, and the artifact carries the value as a fenced JSON block before the
  readable body; its top-level text fields (a script's `description`, say) also go in the
  frontmatter beside the title, where a publish stage's `metadata` reads them. A single typed output is written as the stage's produced markdown file (the one
  named after the type, else the first), so the connector stage reading that file gets it; a
  `list[<name>]` writes `<name>-<slug>.md` files. A type name no connector declares (`idea`)
  keeps the generic projection. The check refuses a workflow, and a run start re-checks it
  (#102), when a typed input comes from a swarm stage without that `output_type`. Agents still
  work freely in notes; only the judge's projection is typed (ADR 0011).
- World-dependent types (issue 140): a connector may name a tool (`world_types` in its manifest
  or its `POST` body) that answers its types for one world. The registry calls it with `world`
  (the id) and `assets_path` (the world's assets folder) at the workflow check (only for a type
  some swarm stage promises), at the run-start re-check and when the judge projects, and expects
  `{"types": {name: schema}, "note": "..."}`. Only a type the connector declares may change, and
  only to a valid JSON Schema; a type it does not answer, or every type when the call fails,
  keeps the declared schema. `note`, when there is one, goes to the planner. The core passes the
  schema on unread: a voice package could list the world's voices in it, a publish connector the
  channels a world has keys for.
- `POST /api/worlds/<id>/connectors/test` starts the draft's server once, in the sandbox, and
  returns its tools, saving nothing. The add form's `network` lists the hosts it may reach
  (`api.example.com`, `*.example.com`); a server npx or uvx fetches also reaches its registry. `POST /api/worlds/<id>/connectors`, the connectors page's add form (issue
  211), writes a minimal Manifest for it and installs it as a local Connector Package (see
  below; its `source` is `local` and its version `0.0.N`, reusing a local version with the same
  Manifest), enables it in the world and saves the given key values as its shared Setup values:
  each key name becomes a required, shared Credential reaching the server as that name (an
  empty value takes the one the package or V1's `.env` holds already). It leaves a world as any
  package does, `DELETE /api/worlds/<id>/packages/<name>`. On upgrade from V1, every connector a
  world added becomes such a local package enabled for its world, its keys moved from `.env` to
  its Setup, so workflows calling it run unchanged.
- A connector stage calls the tool named like its connector (or `params.tool`) with `params`, its
  `input` (or `inputs`) and `output` artifact names and `idempotency_key` set to the stage id (`<stage id>.<n>`
  on the run's nth send-back), through the ConnectorTransport port. The call is recorded once per
  visit to the stage: a finished call is never repeated, a crash mid-job resumes polling instead
  of calling again, and a send-back that reruns the stage calls the connector again.
- A long job answers `{"job_id": ..., "poll": "<tool>"}`; Kriflow calls that tool with
  `{"job_id": ...}` every 2 s until it answers `status: done` or `failed`, with optional `progress`
  (0 to 1) and `message`. When the run is aborted it calls the tool once more with
  `{"job_id": ..., "cancel": true}`, which should stop the job (the render packages SIGTERM its
  process, then SIGKILL its process group after a short grace), and stops polling; the run ends
  aborted. The stage keeps one MCP session, so one process in its sandbox, for the
  call and its polls; a wrapper still keeps job state outside its process, since a job resumed
  after a restart is polled in a new session.
- Every change to a call appends a `connector_call.updated` event carrying the whole call, progress
  included; `GET /api/stages/<stage id>/call` returns the raw request and response, which the run
  page keeps under a connector stage's `Technical details`.

A connector stage's call also carries `output_path` (`worlds/<w>/runs/<run>/<stage>/artifacts/<output>`,
folder created; `output` must be a bare file name), `input_path` (the newest file named like
`input` any stage of the run left; the stage fails if there is none), `input_paths` (the same for
each of `inputs`, in their order, so one connector can take a script and its voice timings),
`assets_path` (the world's assets folder, see Assets below, for the connector to read) and
`frontmatter` (world, run, stage) for a sidecar. Workflow params may not set these five. When the call is done and the
output file exists, an `artifact.created` event announces it, typed by its sidecar.

### Connector Packages

A Connector Package is a folder with a `kriflow-connector.toml` (or `swarmify-connector.toml`,
never both) Manifest at its root and the
connector's code beside it (ADR 0019). It is installed once for the whole install (ADR 0023):
`POST /api/packages/review` (`{"source": ..., "ref": ...}`) fetches the package and answers what
installing it grants, running none of it: the source is an https git URL (no credentials in it,
cloned at `ref`, a tag, branch or commit, else its default branch, with none of the operator's
git config, hooks, filters or submodules), a folder of this repository (`connectors/<name>`), or
an absolute local path (cloned at `ref` when one is given); any other URL is refused, and so is a
symlink out of the package folder. It lists every permission the Manifest declares
(`network: api.example.org`; also `install_network`, `prepare_network`, `folders`, `services`,
`gpu`, `owned_folders`, `credentials` from secret Setup fields, `sign_in` for OAuth hosts and
`capabilities`), the
commit the ref resolved to, `upgrade` (what an upgrade adds and removes since the newest
installed version). `POST /api/packages` (`{"source", "ref", "commit", "approved"}`)
installs only when every declared permission is in `approved` (422 naming the rest), at the
reviewed commit; the Connectors page's Install a package form does both. It checks the
Manifest, copies the folder to
`<data dir>/packages/<name>/<version>/` and runs its `install` step there in the connector sandbox
with a bare environment (PATH and uv's Python, none of Kriflow's keys), so its dependencies land
beside it: it writes only that folder and reaches only its runtime's registry (PyPI for `uv`, npm
for `npm`) and the hosts `permissions.install_network` adds. A package of this repository shares
uv's and npm's caches; any other starts with empty ones, so it cannot plant a poisoned download
for the next install. An invalid Manifest is refused with a 422 naming the field (`config[1].options: ...`); a
version already installed, or a failing step, is refused with its reason, and nothing new is
left behind. `.swarmify-install.json`, written last, records the install (its `source` and
`installed_at`, and for git its `ref` and `commit`); a version folder without it does not count. `GET /api/packages` lists every
installed version with its `label`, `kind`, `about` and `state` (`installed`, or `invalid` with
the `problem` when its Manifest no longer passes), and the connectors page lists them under
Installed packages.

A git source may name a `subfolder` (`speech`), the package's folder when it is not
at the repository's root; the install record keeps it.

A private package installs from a local path, since a URL install is public only by design (no
credentials in the URL, none of the operator's git config). Clone it with your own credentials
into a folder under the data directory, then install that path at a ref, so the install records
the commit and an upgrade is a `git pull` and another install at the new ref:

```sh
git clone git@github.com:you/private_tool.git private_tool   # your own credentials, on the host
docker compose cp private_tool api:/data/sources/private_tool # in Docker; natively clone straight into <data dir>/sources
```

then review and install `/data/sources/private_tool` at `v1.2.0` from the Install a package form
(or `POST /api/packages/review` with `{"source": "/data/sources/private_tool", "ref": "v1.2.0"}`).
Kriflow clones the folder at that ref as it would a URL, running none of it, so uncommitted
changes there do not install. `docker compose cp` makes the copy root's, the user the api runs as,
so git does not refuse it as another user's repository. `KRIFLOW_PACKAGE_SOURCES`, when set, limits local
paths to the folders it lists, separated as `PATH` is (`/data/sources`): any other is refused
saying so. This repository's own folders (`connectors/<name>`) and the add form's local packages
always install; unset, any existing folder does, as before.

The curated index (ADR 0019, issue 226): one TOML file listing known packages, one
`[[packages]]` table each with `name`, `description`, `git`, an optional `subfolder`, the
recommended `ref`, its `permissions` as the review lists them and an optional `contract` (1
when absent). `GET /api/packages/index` answers each entry's `contract`, `runnable` and, when
this Kriflow cannot run it, the `problem`, beside `oldest_contract` and `newest_contract`. The format, and how authors
add a package by pull request, is in the README of
[Kriflow/packages](https://github.com/Kriflow/packages), which holds the index beside the
first-party packages.
`KRIFLOW_CONNECTOR_INDEX` says where it is read from: an https URL (no redirects, at most
1 MB, 10 s) or a local file, by default
`https://raw.githubusercontent.com/Kriflow/packages/main/index.toml`.
`GET /api/packages/index` answers its entries, or a 502 saying why it could not be read (not
reachable, too large, too slow, not TOML, or the first bad field). The connectors page's Browse
the index lists them with a search, and installing one opens the usual review: the index's
permissions are only a summary, and the operator approves what the clone declares.

Default packages (ADR 0023, issues 213 and 585): `python_script`, the core's own, installed from
`connectors/python_script`, and the packages the Default List names. The Default List
(`packages/connectors/src/kriflow_connectors/defaults.toml`) is the packages repository's git
URL, Kriflow/packages, and one release tag per package (`youtube-v1.6.1`, as
`<name>-v<version>`). On startup each listed version not installed yet is installed from git at
its tag, from its folder, trusted as the core's own (no permission review) and sharing uv's and
npm's caches; a version already installed is never fetched, so a start with every listed version
installed makes no network call. Moving a default to a new release is a one-line change of its
`ref` in a core pull request; the box never upgrades a package by itself.
`KRIFLOW_DEFAULT_PACKAGES` names another list of the same shape: an offline box or a
development checkout points it at a local clone (its git URL then a path, held to
`KRIFLOW_PACKAGE_SOURCES` when that is set), and the core's tests at a local repository of
tagged fixture packages. A Setup form of a version installed before the move, whose help link
points into the core's old `connectors/<name>`, answers the same page of Kriflow/packages.
On startup Kriflow installs each default whose version is not installed yet, and gives it to every
world once, enabled at that version: the worlds there on upgrade, and each new world as it is
made. A world's choice after that stands (disabling one keeps it disabled through restarts), and
a newer default version installs beside the old one without moving a world's pin. The first
install of a default carries what V1 kept for it into its shared Setup: a Setting's value from
the app's environment and a Credential's from the credentials file, each by its field's `env`
name. A default that does not install is logged and left out; the app still starts. The
workflow check holds a package's stages to its Manifest: an input and an output when it
declares them, and no params outside a closed `params` schema. A package declaring the `check`
capability adds rules a schema cannot say: its `check` tool is called with `{"config": <the
stage as written: calls, input, inputs, output, params>}` and answers `{"problems": [...]}`, each
reported as is; a check that fails is a problem itself, and one whose Setup is not done yet is
skipped.

Versions (issue 223): each saved workflow version records `packages`, the version of every
package it calls as its world pinned it then, and its runs use those versions, never the
world's current pin. Moving a world's pin (`PUT /api/worlds/{id}/packages/{name}`) first shows
the Manifest diff on the connectors page (`GET .../packages/{name}/switch?version=`: params,
Setup fields and permissions) and is refused while a newly required Setup field has no value; that version's Setup form
(`.../setup?version=`) fills it in before the switch.
`DELETE /api/packages/{name}/{version}` removes an installed version, refused with a 409 naming
every world that pins it and every workflow version saved with it. On startup, versions saved
before versions were recorded are stamped with their world's pins.

The Manifest, every section checked at install even where Kriflow does not act on it yet:

```toml
contract = 1                      # the Package Contract it was written for; absent is 1
name = "echo"                     # lower_snake_case; workflows call the connector by it
version = "1.0.0"                 # semver; installs side by side by version
label = "Echo"                    # what the UI shows
about = "Says back what it is given, as audio."
kind = "stage"                    # tool | stage | publish
stage_types = ["connector"]       # swarm and/or connector; a publish package only connector

# Planning
planner_notes = "Use echo to voice a short line."
input_types = ["line"]            # the declared type of each input, by position; "" for untyped
world_types = "echo_types"        # a tool answering its types for one world; needs [types]

# Running
runtime = "uv"                    # uv | npm | container
command = ["uv", "run", "server.py"]   # how to start its MCP server; or url = "https://..."
install = ["uv", "sync"]          # optional, run in the installed folder
health = "echo_health"            # optional tool answering {"checks": [...]}

capabilities = ["check"]          # publish | outcomes | build_session | check | remote_approvals | templates
# primary_metric = "views"        # with the outcomes capability

[params]                          # a JSON Schema of a stage's params, with descriptions
type = "object"
additionalProperties = false
properties.loud = { type = "boolean", description = "Say it louder" }

[[inputs]]                        # and [[outputs]]: what it reads and makes
description = "the line to say"
media_type = "text/markdown"      # a media type, as audio/wav or video/*

[types.line]                      # named input types, each a JSON Schema
type = "object"
properties.text = { type = "string" }

[[owned_folders]]                 # a folder of each world's assets it owns (Owned Folders, below)
folder = "echoes"                 # assets/echoes/ in each world that enables it
label = "Echoes"                  # the Assets page's heading for it
about = "Lines it says back, one clip each."   # optional: what goes there
accept = ["audio/wav"]            # optional media types an upload must be; any file when left out
confirm = "I may share these lines"            # optional: what the operator affirms to upload

# [templates]                     # with the templates capability (Templates, under Owned Folders)
# folder = "echoes"               # one of its owned_folders: each subfolder there is a Template
# require = ["package.json"]      # paths a Template must hold, on upload and on Save as Template
# strip = ["video.mp4"]           # paths Save as Template leaves out of a build
# guide = "TEMPLATE.md"           # a file the brief tells the builder to read first, if there
# prepare = ["npm", "ci"]         # run once in each added Template, in the sandbox
# prepare_network = ["registry.npmjs.org"]   # the only hosts prepare reaches
# form = {}                       # reserved for a declared creation form; accepted, not acted on

[setup]
test = "check_setup"              # a tool called with the candidate values before saving
help_url = "https://example.org/echo/setup"

[[config]]                        # one per Setup field
key = "api_key"                   # lower_snake_case, unique
label = "API key"
type = "string"                   # string | text | number | integer | boolean | choice | url | path | oauth
secret = true                     # a Credential; otherwise a Setting
required = true
scope = "shared"                  # shared (a world may override) | world
env = "ECHO_KEY"                  # the variable it reaches the connector as; default KEY upper-cased
help = "Any value works."
# also: default, options (choice only), min, max, pattern, renamed_from,
# and for type = "oauth" a [config.oauth] table: authorize_url, token_url, scopes, pkce, client, finish

[[config]]
key = "endpoint"
label = "Echo service URL"
type = "url"
default = "http://localhost:8099"

[[services]]                      # a program it calls that the operator runs
name = "echo_service"
url = "endpoint"                  # the [[config]] key holding its URL
health = "/health"

[reviews]                         # its Review Feed: what waits on the operator in its own app
label = "Echo things"             # Needs you says "3 Echo things need you"
url = "endpoint"                  # the [[config]] key holding its base URL
path = "/api/review-feed"         # added to it; the JSON it answers: kriflow_api/review_feeds.py

[permissions]                     # Credentials come from secret [[config]] fields, never listed
network = ["api.example.org"]     # hosts it reaches; "localhost" alone: its own loopback servers
services = ["echo_service"]       # Services whose URLs (its Setting's) it reaches
folders = ["echo-cache", "worlds/{world}/assets"]   # data directory folders it reads
install_network = ["downloads.example.org"]         # hosts its install step reaches too
gpu = true                        # the host's GPU, for a browser rendering 3D (GPU renders)
resources = ["seat"]              # Resources whose Slots its processes take (the sandbox's)
hold = ["seat"]                   # Resources the core holds a Slot of around each stage call
```

The full fixture is `packages/connectors/tests/fixtures/packages/echo`, and every rule has an
invalid fixture beside it in `fixtures/manifests`.

#### Package contracts

A Package Contract is everything a package relies on from the core: the Manifest schema, the
tools the core calls and the answers it reads, and what a package's process is given. Kriflow
runs a range of contracts, oldest to newest (`OLDEST_CONTRACT` and `NEWEST_CONTRACT` in
`kriflow_connectors/packages.py`). A Manifest's `contract` is checked before anything else of
it, so a package outside the range is refused for that, not for a field this Kriflow does not
know yet: "{name} {version} needs package contract {N}, and this Kriflow runs contracts 1 to 3.
Update Kriflow first, or install an older {name}." (or, below the oldest, "... was written for
package contract {N} ... Install a newer {name}."). The refusal shows at review and install
(422), for a default at startup (logged), on the installed list (`invalid` with that
`problem`), at enable and on a stage of a world that pins it. The index's optional `contract`
per entry marks one this Kriflow cannot run on Browse the index, Install turned off. A local
package the Connectors page writes carries the newest contract.

A core change that adds anything a package may declare or answer raises `NEWEST_CONTRACT` and
adds a line here; one that removes or renames something also raises `OLDEST_CONTRACT`, a
breaking change that needs an ADR.

| Contract | Since | What it added |
| --- | --- | --- |
| 1 | 2026-11-22 | The core as of the package contract: the Manifest, publish, outcomes and safe resume, check, Setup and sign-in, world types, long jobs, Build Sessions and Templates. |
| 2 | 2026-11-22 | World Logins: the Manifest's `[login] accepts`, `SWARMIFY_LOGIN_FILE` and the `SWARMIFY_LOGIN_*` values, the saved session file, Person Checks through `asks/`, `login_result` in a tool answer; and `SWARMIFY_STAGE_DIR`, the stage's folder, for every process started for a stage. |
| 3 | 2026-11-22 | The Manifest may be named `kriflow-connector.toml` (a folder with both names is refused), and every variable the core gives a package process also comes as `KRIFLOW_*` with the same value: `KRIFLOW_RUN_ID`, `_RUN_ROOT`, `_STAGE_ID`, `_STAGE_DIR`, `_ASSETS`, `_RESOURCE_<NAME>` and `_SLOTS`, `_GPU_LOCK`, `_MCP_URL`, `_API_TOKEN`, `_LOGIN_FILE` and the `KRIFLOW_LOGIN_*` values. The `SWARMIFY_*` names stay, forever. |

Once a world enables a package, the Connectors page draws its Setup form from the `[[config]]`
fields. Values live in `<data dir>/setup.json`, mode 600,
keyed by package, then `shared` or the world, then field key; Credentials (secret fields) are
never returned by the API, only whether they are set. For a world, a field resolves to the
world's value, else the shared one (a `scope = "world"` field has none), else its default, and a
value saved under a field's `renamed_from` key carries over. A world moving its pin from a
version that kept a field shared to one that sets it per world keeps a copy of the shared value
as its own, so it needs no new sign-in; the shared value stays for other worlds and older
versions. Before saving, the `[setup] test`
tool is called with no arguments in a process holding the candidate values, and answers
`{"ok": true|false, "message": "..."}`; anything but `ok: true` saves nothing and shows the
message. Every connector process gets exactly its own resolved values as environment variables
named by each field's `env`, and nothing else of the app's or another package's. A `path` value
that is relative reaches it taken from the data directory (`default = "remotion"` is
`<data dir>/remotion`), and the sandbox lets it read that folder, unless it is the data directory
or a folder holding it or the home folder.

#### OAuth sign-in

A field of `type = "oauth"` is an account Kriflow signs in to for the connector. Its
`[config.oauth]` table gives `authorize_url`, `token_url`, `scopes`, `pkce` (true unless set
false), `client = "operator"` and optionally `authorize_params`, extra query parameters for the
provider's sign-in page (some providers issue a refresh token only when asked this way), and
`authorize_settings`, query parameters whose values are other non-secret Setup fields of the
package, by key, as Meta's `authorize_settings = { config_id = "meta_config_id" }`. Sign-in
resolves each for the world (the world's value, else the shared one) and refuses to start,
naming the field, while one is empty. You register your own app with the provider; its client ID and secret are two
shared Credentials the form adds before the field, `<key>_client_id` and `<key>_client_secret`,
which only Kriflow uses. Register the redirect URI the form shows,
`<the address you open Kriflow at>/api/setup/oauth/callback`: Kriflow takes it from the
request (with `X-Forwarded-Host` and `X-Forwarded-Proto` behind Caddy or Tailscale Serve), so
sign in from the same address you registered.

**Sign in** sends the browser to the provider with a one-time `state` bound to your session and
a PKCE challenge; the provider sends it back to the callback, which checks the state (once, within
ten minutes, same session) and trades the code for the token set. The token set is stored as the
field's Credential in `setup.json` (shared, or the world's own for `scope = "world"`) and is never
returned by the API. Each time the connector's process starts it gets a current access token as
the field's `env`: one with five minutes or less left is refreshed first, keeping a rotated
refresh token. A refresh the provider refuses (revoked, or the app's secret changed) marks the
field **Needs sign-in**, and so does a connector reporting an auth failure: a tool error whose
message holds the word `auth_failed`, as `raise ToolError("auth_failed: token revoked")` does in
the Python MCP SDK. Signing in again clears it. Tokens are never logged.

A package can finish its own sign-in (ADR 0029), for a provider whose flow ends past the token
exchange, as Meta's does with a long-lived token swapped for a Page's. With `finish = true` in
`[config.oauth]`, after the exchange Kriflow calls the package's MCP tool `signed_in` with
`{"access_token": <the provider's>, "client_id": ..., "client_secret": ...}`, in the package's
sandbox with its declared network and its other Setup values in its environment (not the field
being signed in). It answers `{"access_token": "<the Credential to keep>", "expires_at": <unix
seconds or null>}`, and only that is stored, with no refresh token: a Credential without an
expiry is never refreshed. If the tool fails, nothing is stored and its message is the sign-in
error on the Connectors page; a message holding `auth_failed` asks to sign in again. Later
`auth_failed` errors from the connector mark the field **Needs sign-in** as for any other.

A provider may refuse a `*.ts.net` or other private address as a redirect URI; a package's README
says what its provider accepts. Then use the loopback fallback: register
`http://localhost:8000/api/setup/oauth/callback` (http is allowed for localhost at most
providers), forward the port from the device you sign in on with
`ssh -L 8000:localhost:8000 <host>`, open `http://localhost:8000` and sign in there. The token is
stored on the host either way, and refreshing needs no browser. The provider never calls the
redirect URI itself, the browser follows it, so Tailscale Serve is enough; Funnel is not needed.

### The connector sandbox

Every connector process (a stage's call and its polls, a publish preview, a Setup test, a check,
a health or world types call, a swarm stage's MCP server, a remote approver's listener) and every
install step runs in an OS sandbox, Anthropic's sandbox-runtime (ADR 0021): Seatbelt on macOS;
bubblewrap, socat and a seccomp filter on Linux, where `bwrap`, `socat` and `rg` must be installed
(the image has them). `packages/connectors/sandbox/launcher.mjs` starts it with what Kriflow
grants (`kriflow_connectors/sandbox.py`), and Kriflow refuses to start a connector it cannot
sandbox.

On Ubuntu 23.10 and later the host must also let bubblewrap make user namespaces with
capabilities, which bubblewrap and the seccomp helper inside it each do. Ubuntu strips them
(`kernel.apparmor_restrict_unprivileged_userns=1`), and from 25.04 its `bwrap-userns-restrict`
profile strips them from the helper's nested namespace even with that sysctl off, so every
install step fails with `apply-seccomp: write /proc/self/setgroups (nested userns is
capability-restricted ...)` or `bwrap: setting up uid map: Permission denied`. Run
`sudo tools/allow-bwrap-userns.sh` once: it replaces `bwrap-userns-restrict` with an AppArmor
profile granting `userns` to `/usr/bin/bwrap` alone (it persists across reboots) and leaves the
restriction on for every other program. A Docker host on such an Ubuntu needs it too, plus one
line in `.env`: a path profile cannot attach to the `bwrap` inside a container (the kernel logs
"disconnected path" and the namespace is still refused), so the script also loads
`swarmify-sandbox`, a container profile that is unconfined as before plus `userns`, and
`KRIFLOW_SANDBOX_APPARMOR=swarmify-sandbox` in `.env` gives it to the `sandbox` service (its
default `apparmor=unconfined` and seccomp profile do not lift the host's restriction). CI runs it on
GitHub's Ubuntu runners. Inside the sandbox nothing changes: the seccomp helper still refuses a
sandboxed command any user namespace of its own.

- Files: nothing of the data directory, the home folders or the temp folders is readable but its
  package folder (read only); for a stage's call, the run's other stage folders (read) and its own
  (read and write); its Owned Folders in the world (read and write); the data directory folders
  `permissions.folders` names, `{world}` being the world it runs for, and the folders its `path`
  Settings name and the links in them (read); and a scratch folder of its own, its HOME and
  TMPDIR. A local package (the add form's) may also use the folders its command names. The
  runtimes it needs stay readable: Python, uv, Node and the folders on its PATH.
- Network: only the hosts `permissions.network` names and those of its Services' URLs, through
  the sandbox's proxy, which also decides localhost and private addresses (a Service on
  `localhost:8881` is reached through it when the Setting names it). `localhost` alone in
  `network` lets it bind and reach its own loopback servers, as Remotion's server and the browser
  rendering it. A Node command reaches the network through the proxy too, which Node does
  only from 22.21 (`NODE_USE_ENV_PROXY`): the sandbox refuses to start a command whose PATH
  holds an older Node, which would fail every download with `ENOTFOUND`. A remote approver's
  listener also reaches Kriflow's `/mcp/remote_approvals` (at
  `KRIFLOW_INTERNAL_URL`, else `KRIFLOW_BASE_URL`).
- GPU: with `permissions.gpu`, on Linux, the GPU device files where the sandbox starts
  (`/dev/nvidia*`, `/dev/dri/renderD*` and `card*`, those there are) bound into its sandbox, and
  with them Unix sockets, which Chrome for Testing opens and the sandbox otherwise refuses. No process, granted or not,
  can reach the sandbox runner's socket: its folder is denied like the data directory. See GPU
  renders under Deployment for giving the `sandbox` service the GPU.
- Resources (ADR 0030): a shared thing only one process (or n) may use at once, the GPU or a
  one-seat service, named `[a-z][a-z0-9_]{0,31}`. A Manifest lists those its processes take in
  `permissions.resources`; `gpu = true` means the `gpu` Resource too. Each is a folder of Slot
  files, `<data>/sandbox/resources/<name>/<i>.lock`, shared by every world on the install. A
  process declaring it gets `KRIFLOW_RESOURCE_<NAME>` (the folder, writable in its sandbox) and
  `KRIFLOW_RESOURCE_<NAME>_SLOTS` (how many); without the declaration it gets neither. One Slot
  each by default; the operator sets more with `KRIFLOW_RESOURCES="gpu=1,seat=2"` in the API's
  environment. The protocol a process follows:
  1. Try an exclusive non-blocking `flock` on each `<i>.lock` in turn.
  2. None free: write `waiting/<id>.json` (`run`, `root`, `stage`, `package`, `since`), hold it
     locked too, say so in the log (`Waiting for the GPU`), and try again every half second.
  3. Holding Slot i: write `<i>.holder` with the same fields and remove the waiting note.
  4. Let go by removing `<i>.holder` and closing the file. The kernel lets go on any exit, a crash
     or a kill included, so nothing stays locked by a dead process; a note whose file nobody
     holds locked is stale and ignored.

  `kriflow_connectors/resources.py` is the core's copy (`hold`, `snapshot`); a package carries
  its own, as blender_render's `_slot` (it cannot import the core). Hold a Slot per process, not
  per job, so other jobs get the card between a long job's steps. `permissions.hold` asks the
  core to hold one Slot of each Resource it names around each whole call of a connector stage
  (for a package that cannot lock by itself); `hold` implies `resources`. A waiting stage says so
  on the run page (`waiting for gpu: held by <run> / <stage> for 3 min`, the stage's `waiting`),
  and `GET /api/resources` and the MCP tool `resources` list every Resource's Slots, holders and
  waiters. `KRIFLOW_GPU_LOCK` still names the gpu's first Slot (`gpu/0.lock`) for one release,
  for packages from before Resources.
- Run identity: every package process started for a stage (a connector stage's, a tool server
  lent to a swarm stage or a Build Session) gets `KRIFLOW_RUN_ID`, `KRIFLOW_RUN_ROOT` (the top
  run of its family, the run itself when it has no parent) and `KRIFLOW_STAGE_ID`, to scope what
  it makes to one run family, and `KRIFLOW_STAGE_DIR` (contract 2), the full path of the stage's
  folder (`<data dir>/worlds/<world>/runs/<run>/<stage>`). It grants nothing: a process confined
  to the stage (a connector stage's, a Build Session's tool servers, a swarm stage's tool server
  holding its World Login) reads the run's folder and writes the stage's, as before; a swarm
  stage's other tool servers are not confined to it and may neither read nor write it.
- Environment: its own Setup values and the few variables every process needs, never another
  package's nor the API's own (the sign-in password, the Claude token), whatever starts it. A
  tool's MCP server (a swarm stage's, a Build Session's) also gets `KRIFLOW_ASSETS`, the full
  path of its world's assets folder (`<data dir>/worlds/<world>/assets`), where its Owned Folders
  are (`$KRIFLOW_ASSETS/<folder>`). It grants nothing: what it may read and write there is still
  its Owned Folders and `permissions.folders`. Every `KRIFLOW_*` variable the core gives a
  package process (run identity and stage folder, assets, Resources, GPU lock, Remote Approvals,
  the World Login file and values) also comes as `SWARMIFY_*` with the same value, forever
  (contract 3): installed versions stay pinned and read the old names. Nor
  can it read another process's: on Linux the sandbox's PID namespace hides them, on macOS the
  launcher adds Seatbelt rules denying every process outside its own sandbox's (`process-info*`
  and the `kern.procargs` sysctls `ps eww` reads), which sandbox-runtime's profile leaves open.
- Every blocked attempt (a read, a write, a connection) is reported with the connector's name:
  for a stage's call in the step's live log on the run page (`Blocked by the sandbox: read
  /data/setup.json`), for a Setup test in the message the Connectors page shows, for an install
  step in its error there, and in the API's log always. The proxy reports connections by name
  everywhere. On Linux `observe.py`, a seccomp tripwire the command runs under, reports reads and
  writes outside the grants and connections past the proxy before the call goes on, so each is
  reported by the time the session ends (bubblewrap's mounts and network namespace are the wall;
  the tripwire only tells). On macOS what Seatbelt denies is reported through the system log,
  which drops some of its reports when the machine is busy or a process floods it: those attempts
  are blocked all the same, and what is reported is right, but a read, a write or a connection
  past the proxy may go unreported.
- Its last 50 stderr lines (each cut to 1000 characters) are kept in its scratch folder,
  `<data>/sandbox/<id>/stderr.log`, and still passed on. A tool's MCP server that fails to start
  (a swarm stage's, a Build Session's), whose stderr the Agent SDK's CLI drops, is logged on the
  stage under the agent with those lines: `Tool server <name> failed to start: <its stderr>`.
- A stage keeps one sandboxed process for its call and polls. A process it leaves running for a
  long job stays in the sandbox until it ends, without network once its session closes.

The fixture `packages/connectors/tests/fixtures/packages/intruder` tries to list another world's
folder, read `setup.json`, find another package's key in its environment and `/proc`, and reach a
host by name and an address directly; `packages/connectors/tests/test_sandbox.py` holds each one
refused, on macOS locally and on Linux in CI, and reported as each platform guarantees: every one
on Linux; on macOS the proxy's, and of Seatbelt's only that what it reports is right. On macOS it also looks for the API's
and a running connector's secrets in every process's arguments and environment (`sysctl`
`KERN_PROCARGS2` and `KERN_PROCARGS` for every PID, and `ps axeww`), with and without a
`localhost` grant, and finds none, where the same routes outside the sandbox find both.

Its limits: on macOS a process may still list the other processes (their IDs and short names,
`kern.proc.all`), not their arguments or environment; Seatbelt's log drops most of a flood of
denials, so a connector scanning every process is reported only in part; and a `localhost` grant
lets it reach any Mach service, none of which we know to hand out another process's environment. A
`localhost` grant also opens every loopback port on macOS, where each sandbox on Linux has a
loopback of its own, and there it also gives what Chromium needs and sandbox-runtime's profile
refuses (any Mach service but the clipboard, IOKit, sysctls, and its shared memory in the user's
temp folder): a render's browser runs in it, while its files, writes and network stay as granted.
sandbox-runtime keeps `/tmp/claude` writable for every sandboxed process. On Linux a write into a
hidden folder lands in the empty stand-in bubblewrap mounts there and is gone with the process,
never reaching the real folder (reported all the same). A denied read of a file that does not exist
is reported on Linux, not by Seatbelt.

## Build Sessions

Swarm agents have no shell (ADR 0018), so code is written and run in one place only: a Build
Session, a Capability any package may request (`capabilities = ["build_session"]`). Its Manifest
supplies the session and the tool to run on its result; the core runs the session and knows
nothing of what it builds. The fixture package
`packages/connectors/tests/fixtures/packages/sketch` shows one end to end.

```toml
capabilities = ["build_session"]

[permissions]
network = ["registry.npmjs.org"]       # the only hosts the session's Bash may reach

[build_session]
system = "system.md"                   # the session's system prompt, a file of the package
brief = "brief.md"                     # its task, with $input, $folder and the stage's $params
starter = "starter"                    # the folder a fresh build starts as a copy of
output = "page.html"                   # optional: the stage's output when it names none
tool = "publish_page"                  # called on the result as the stage's call, a long job
connector = "other_package"            # optional: whose tool it is; no server of its own then
arguments = { site = "$folder" }       # the tool's arguments, beside input_path and output_path
tools = ["preview"]                    # optional: tools of that package the session may call

[build_session.notes]
"palette.json" = "palette.md"          # added to the brief when an input has this name ($file, $name, $dir)
```

A stage calling such a package copies the starter (or, when the package also declares the
`templates` Capability, the world's Template its `base` param names, ADR 0028), without its
`node_modules` or `.git`, into a fresh `<stage folder>/build/`, and runs one session there as
agent `builder` with Bash, Read, Write, Edit, Glob and Grep, the package's system prompt and
brief, the stage's other inputs and the world's assets by path, the run's gate decisions as
required reading and the stage's `params.brief` (the operator's). It loads no skills, but the
Skill Packs its world pins are its to read and their scripts its to run, never to write: the
sandbox allows reads of each pinned install's folder (`<data dir>/skill-packs/<pack>/<version>`,
mounted read-only in the sandbox service, as the shared skills folder is), and the Read, Glob
and Grep rules allow the same; any other version stays denied with the rest of the data
directory. What is pinned is read off the World's marker links (`worlds/<id>/skill-packs/<pack>`,
Skill Packs, below), not off the skills it loads, so a pack with every skill archived, or one
that ships only shared files and scripts, is readable too. The Bash tripwire knows a readable
folder by its whole name (`v1` is not `v1.1`), lets it be followed by the shell's punctuation
(`cd <folder>; ls`), and refuses a path spelled in the command that leaves one, by `..`, quoted
or not, across a joined line, by a glob that can match `..` (`.?`, `.*`), or through a link such
as a marker. A marker counts only under its pack's name. It reads the command's text only: a write into a
pinned install, or a path a variable or a script puts together, is the sandbox's to deny, and
it does. The prompt also carries generated lines about each pinned pack: where it is, and which of
the connectors lent to the stage fills which of the pack's requests, or which the session fills
itself (the World's request table, Skill Packs, below); a World with no pin gets none. The
install of the package the session renders with (its `connector`, else its own) is readable too,
never writable, in the sandbox and the hooks alike, and named in the prompt (`The package <name>
this build renders with is installed at <path>: ...`): what that install brought, such as the
Chrome Headless Shell remotion_render downloads, serves the session's own tools (`remotion still
--browser-executable=...`), which then never download one. Another version of it, and every
other package, stay denied with the rest of the data directory. The session has a temp folder of
its own, `<data dir>/sandbox/tmp/<stage id>` (`CLAUDE_CODE_TMPDIR`, which the CLI's sandbox makes
its Bash's TMPDIR, rather than the `/tmp/claude` every session on the host shares), its to write
and read back. It stays with the visit, so a session paused or cut short goes on with what it
wrote there, and is removed when the session ends well or a new visit starts; one left untouched
for a week (a visit that never went on) is removed by the next build. The Read, Glob and Grep
rules let it read its own Claude Code tool-results folder (`<config>/projects/<cwd>/<session
id>/tool-results`, where the CLI keeps a long tool result), never another session's. Its Bash
reads nothing in the Claude Code config folder (`CLAUDE_CONFIG_DIR` as the session gets it, else
`~/.claude`; on the box `/root/.claude`, outside the data directory), where every session's
transcripts and tool-results and the login are: the sandbox denies it but the shell snapshots
each command sources, and the Bash tripwire refuses a command that names it. Its params `model` (over the
world's worker model, the Cast), `max_turns` (80) and `minutes` (20) set the session's model and
limits. It is logged, costed against the run's Budget and stopped by it like any agent; failing
twice, or running out of time, fails the stage with the builder's last log lines. Then the
package's `tool` runs on the build folder as the stage's call (on the timeline as usual; a
failed call fails the stage), its output becomes the stage's artifact, and the build folder stays
for a person to open, without its `node_modules` (`npm ci` brings them back). A restart with the
call under way resumes it rather than building again.

Tool servers: the session may call the tools `[build_session].tools` names on the package its
`tool` belongs to (`connector`, else its own), allowed as `mcp__<package>__<tool>` (a preview, as a
render package's stills; never `tool` itself, which only the core calls after the session), and
every tool of each package the stage's `params.tools` names, as `mcp__<package>__*`, as a swarm
stage's. Each server runs in the connector sandbox confined to the stage, as a connector stage's
process: it reads the run's folders and writes only the stage's, the build folder among them. A
package the build needs that the world has not enabled fails the stage before the session.

A send-back that reruns the stage revises, it does not start over: the last build is kept as
`<stage folder>/build.v<n>/` (n counting the run's visits from 1) with the output it made beside
it as `build.v<n>` plus the output's suffix, `build/` starts as a copy of it, and the prompt opens
with "This is a revision": the send-back note (when the send-back named this stage) and the
previous version are required reading, change what the note asks and keep the rest. Both stay
inside the stage folder, which the session may read. A stage never run starts fresh.

Pause, restart and resume: a visit's build, once started, is the same build until the visit ends
(`<stage folder>/build.visit` records which visit started it, from what Template and which kept
version). Pausing the run stops the builder at its next step; the stage runs again on resume, as
does a stage an api restart cut short (recovery on the next start), and neither seeds or copies
`build/` again: the builder continues its own Claude session, its plan and what it saw intact,
told "You were interrupted ... carry on" rather than given the brief again. A session that dies is
replaced the same way. When Claude Code no longer has the session's transcript, a new session
starts with the brief and the progress so far from the stage log. Only a new visit (a send-back or
a Rerun) starts a new session, revising the kept build as above. A pause during the render (the
call's long job) lands when the job ends, as the stage log says: on resume the run goes on from
the next stage and neither the build nor the render runs again. In Docker the transcripts live in
the `sandbox` service's `/root/.claude`, the volume's `claude-builds` subpath, so they survive
`docker compose up -d --build`. A restart mid-render polls the job again and never builds again;
a render job dies with the `sandbox` container, though, so a deploy that recreates it mid-render
fails the stage, and a Rerun revises the build and reuses the shots already rendered.

The session's sandbox:

- Bash runs in the Agent SDK's OS sandbox (Seatbelt on macOS, bubblewrap on Linux), with
  `allowUnsandboxedCommands: false` and `failIfUnavailable`, so a command never runs outside it.
  Writes reach only the build folder and the npm cache; the data directory is unreadable except
  the build folder, the npm cache and the stage's own world (the script, decisions and assets); the
  network reaches only the package's `permissions.network`.
- The PreToolUse hooks enforce the same paths without the sandbox: Write and Edit only inside
  the build folder, Read, Glob and Grep only inside it or the world's folder (resolved, so `..`
  and a symlink pointing out are outside), never a `.env`; a Bash command asking to leave the
  sandbox is refused, and one naming the data directory or a `.env` file too (a tripwire; the
  sandbox is the wall).
- The environment carries no keys: every name in the credentials file or declared by a
  connector, and `KRIFLOW_PASSWORD`, is blanked for the session, and the sandbox also unsets
  them and the model's own credentials for every command. The world's skills are not loaded
  (Claude Code refuses writes inside a plugin's folder, and the build folder is in the world's).
- `npm install` reuses one cache, `<data dir>/npm-cache`, so a run does not download everything.
- The session's shell has what the image has: `node` with `npm`, `npx` and `pnpm`, `python3` and
  `uv`, `git`, `rg`, and `ffmpeg` with `ffprobe` (Debian's build: libx264, aac and the usual
  filters). A script's Python dependencies come with `uv run --with <name> script.py`, or from
  the script's own inline `# /// script` list, into a uv cache the sessions keep to themselves
  (`<data dir>/sandbox/cache/uv-builds`); as with npm, the package index is reachable only when
  the package's `permissions.network` names it (`pypi.org`, `files.pythonhosted.org`).
- In Docker the session's Claude CLI runs in the `sandbox` service (`KRIFLOW_SANDBOX_CLI`, see
  Deployment), where its sandbox can start; the api container cannot start one.

Tests drive the builder with the scripted CLI (`apps/api/tests/test_build_session_http.py` with
the fixture package, `test_build_http.py` with a default package).

## Default packages

The first-party Connector Packages live in [Kriflow/packages](https://github.com/Kriflow/packages),
each a separate work with its Manifest, code, tests and README; this repository's `connectors/`
holds only the core's own, `python_script`. Kriflow installs the Default List's
versions on startup and enables
them for every world (but for one whose Manifest says `enable_by_default = false`), so workflows
call them by name with no setup beyond each one's Setup form. Each README covers its Setup, the
stage and its params, what it answers, the Services it calls and how its V1 settings carry over:

- [`speech`](https://github.com/Kriflow/packages/tree/main/speech): voices a script, one take per scene.
- [`remotion_render`](https://github.com/Kriflow/packages/tree/main/remotion_render): renders a script through one of the
  world's Remotion Templates.
- [`remotion_build`](https://github.com/Kriflow/packages/tree/main/remotion_build): a Build Session that writes a video
  project for the script, then renders it.
- [`hyperframes_render`](https://github.com/Kriflow/packages/tree/main/hyperframes_render) and
  [`hyperframes_build`](https://github.com/Kriflow/packages/tree/main/hyperframes_build): the same pair for HyperFrames
  (HTML and GSAP), installed but enabled only in the worlds that ask for them.
- [`blender_render`](https://github.com/Kriflow/packages/tree/main/blender_render) and
  [`blender_build`](https://github.com/Kriflow/packages/tree/main/blender_build): renders a Blender project's shots on
  the GPU, then its own finish step, into one video, and a Build Session that writes the project,
  checking its shots with stills; installed but enabled only in the worlds that ask for them.
- [`youtube`](https://github.com/Kriflow/packages/tree/main/youtube) and [`upload_post`](https://github.com/Kriflow/packages/tree/main/upload_post):
  publish connectors, with Outcomes.
- [`meta`](https://github.com/Kriflow/packages/tree/main/meta): Reels to a world's Instagram and Facebook Page, its
  Sign-in finished by the package (ADR 0029).
- [`slack`](https://github.com/Kriflow/packages/tree/main/slack): Remote Approvals, a gate answered from chat.
- [`python_script`](connectors/python_script/README.md): runs one of the world's Python scripts
  on a stage's input file, its stdout the output, with no network and no agent; installed but
  enabled only in the worlds that ask for it.

### Owned Folders on the Assets page

A package may own folders of each world's assets (`[[owned_folders]]` in its Manifest, ADR 0025),
as a voice package owns `voices/`, its clips and a file describing them. Kriflow knows nothing of what they mean; it lists, plays, uploads, renames and deletes
their files, and the package reads the folder through `assets_path` as before.
- Files the operator copies into an Owned Folder by hand (not through the Assets page) must be
  owned by the user the sandbox maps the connector to, `root` in the Docker setup
  (`chown -R root:root` there), or they are read-only inside its sandbox: a tool server opening
  its store there fails with errors such as sqlite's `attempt to write a readonly database`.
- The world's Assets page (sidebar, or More on a phone) shows each Owned Folder of the packages
  the world enables as a group of cards above Files: an audio file plays from its card, any other
  opens; each card's menu renames it in place or deletes it after a confirm naming the package.
  "Add to <label>" uploads a file (an audio folder also records one with the microphone; one that
  takes only `audio/wav` gets any audio the browser reads as a 16-bit mono WAV), named plainly and
  uniquely, after the operator ticks the folder's `confirm` when it declares one.
- Over HTTP: `GET /api/worlds/<id>/owned_folders` lists them (`path`, `folder`, `label`, `about`,
  `accept`, `confirm`, and `package`, its label; the first package to claim a folder keeps it),
  and their files are in `GET /api/worlds/<id>/assets` under each `path`.
  `PUT /api/worlds/<id>/assets/<name>?folder=<folder>` uploads into one, refused unless `name`
  is one of its `accept` types; renaming and deleting are the assets endpoints below. The body
  is streamed to disk, never held in memory.
- Templates over HTTP (each below): `GET /api/worlds/<id>/templates` lists them;
  `PUT /api/worlds/<id>/templates/<folder>/<name>[?replace=true]` uploads a zip as one;
  `GET /api/worlds/<id>/templates/<folder>/<name>/download` zips one back;
  `DELETE /api/worlds/<id>/templates/<folder>/<name>[?confirm=true]` answers the workflows that
  name it, deleting it only once confirmed; `POST /api/runs/<id>/stages/<stage>/template` saves a
  finished build as one.
- An Owned Folder a package's `[templates]` names holds its Templates (ADR 0028), one subfolder
  each, a group of rows on the Assets page. "Add a Template" uploads a zip, named from its file
  and editable, replacing a Template of that name only when Replace is ticked:
  `PUT /api/worlds/<id>/templates/<folder>/<name>[?replace=true]`. The zip is streamed to disk,
  refused for an entry outside its folder, a link or a device file, for unpacking to more than
  `KRIFLOW_TEMPLATE_MAX_BYTES` (1 GB by default), or for lacking a file the package's
  `require` names; a single top folder is unwrapped. Its `.template.json` records its origin,
  the package that added it, added time, size and a fingerprint of its files' paths and bytes
  (`node_modules` aside, the same one a build or render records), which
  `GET /api/worlds/<id>/templates` lists.
- "Save as Template" on a finished build step of a package declaring Templates saves its build
  folder as one, by name: `POST /api/runs/<id>/stages/<stage>/template` with `{name, replace}`.
  The copy leaves out the `build.v<n>` revisions, `node_modules`, `.git`, links and the paths
  the package's `strip` names, is refused for lacking a `require` file or for a name already
  there (unless `replace`) as an upload is, and records the run and stage as its origin. A step
  whose build call has not finished is refused.
- A package's `[templates]` may declare `prepare`, a command the core runs once in each Template
  added or replaced (as `npm ci`), in the sandbox from the Template's folder, the only one it
  writes, reaching only the hosts `prepare_network` names, as a background job. The Template's
  `prepare` says `preparing`, `ready` or `failed`, with `prepare_error` saying why, and its row on
  the Assets page shows it. Builds still start from a copy without `node_modules`. A Template
  still `preparing` when the API starts (its job died with the last process) is prepared again.
- A build package and its render package may declare the same Templates folder and share it.
  Each Template's `require`, `strip`, `guide` and `prepare` are those of the package that added
  it: an upload is added by the folder's first claimant, a saved build by its build package, and
  one whose record names none (placed by hand) follows the first claimant.
- The planner's world context lists each Template-capable package's Templates by name, so a
  drafted stage can name one as its `base` (or a direct render's `project`). The Run
  Assistant's `get_run` shows each stage's `template`, the name and fingerprint its call
  recorded, so it answers which Template a build started from.
- A package declaring Templates without a Build Session (`remotion_render`, `hyperframes_render`,
  which share their build package's folder) is a direct render: its stage's `project` names a
  Template of the world, which the core resolves to its folder and records on the stage's call
  (name and fingerprint), refusing one still `preparing` or `failed` with that state. Its
  sandbox reads the world's Templates in place and writes none of them; a package's Templates
  folder is never writable by its own process.

## Publishing

A publish connector posts to the outside world, so a publish stage runs only right after a gate
(ADR 0007, no override). The editor refuses to save a workflow that breaks this, and the runner
refuses to execute such a stage too (it fails the stage), which catches a connector that became
publish after the workflow was saved. The gate holds the rule; the connector says what goes out.

```yaml
  - gate: post it
    kind: confirm
    ask: Post this?
  - connector: publish
    calls: poster           # a publish connector; its README lists its params
    input: short.mp4        # the newest file of this name any earlier stage left in the run
    params:
      metadata: script.md   # optional: a file whose frontmatter the connector reads
```

`metadata` names a file an earlier stage of the run left (the newest of that name, like `input`);
the core hands its YAML frontmatter to the connector, which decides what to take from it (the
default publish packages take the title and description there over their params, so a daily
workflow posts each video under its own script's title). A missing file is a problem the gate
shows.

The gate before a publish stage carries `publish` in `GET /api/gates` (and MCP `list_gates`,
and the `gate.opened` event): the connector, its `fields` (each a `key`, `label`, `value`,
`editable` flag and optional `hint`, as the connector describes them) and any
`problems` that would stop the post. The gates inbox shows them under the ask, with the editable
ones as fields of the form, and disables "Confirm and post" and "Approve" while there are
problems; the server refuses those answers too (409 naming the problems), so a broken publish
stage is sent back or aborted, never reached. Answering the gate (`POST /api/runs/{id}/decision`,
optionally with `edits`, new values for editable fields by key, and `seen`, the values it showed)
records every field's value in the decision (its `publish` field and `decision.md`), refusing an
edit to a field that is not editable or that would stop the post, and a field that changed since
it was shown (a relative time that resolves differently now),
which the inbox then shows again; the publish stage sends exactly those values. A publish call is attempted at most once per visit to the stage: a call
interrupted by a crash is never repeated, it fails the stage asking you to check the platform.
After the call, `publish.md` (type `publish`, with the fields `sent`, `links`, `status` and the
post or job `id` in its frontmatter, and the fields and links again in its body) lands in the stage's `artifacts/` folder.

Every publish connector is a Connector Package (its own, or one a world added with kind
`publish` on the Connectors page) answering two MCP tools:

- `preview` gets `inputs` (the stage's input file names), `params` (the stage's, less
  `metadata`), `metadata` (the frontmatter of the file `params.metadata` names, else `{}`) and
  `edits` (by field key; apply only those to fields you mark editable), and answers
  `{"fields": [{"key", "label", "value", "editable", "hint"}], "problems": [...]}`. It is called
  when the workflow is saved or checked (its problems refuse the save; a preview that cannot be
  had then is left to the gate, and the Manifest's declared params are checked instead), when
  the gate opens, when it is answered, and before the post; a call that fails at the gate is a
  problem the gate shows. It needs no account: its process starts with whatever Setup there is.
- `publish` gets `fields` (every value as confirmed, by key), `idempotency_key` and
  `input_path`/`input_paths`, posts exactly those values, and answers `url` or `links` (platform
  to URL), and optionally `id`, `status: scheduled`, `failed` (platform to error: listed in
  the artifact, and when nothing was posted the stage fails), `public` (true when the post went
  out for everyone to see, now or at its time; false for a draft or a private or unlisted post)
  and `scheduled_for` (the ISO 8601 time a scheduled post goes live). It may answer a long job
  (`job_id` and `poll`, as any long job) whose last answer carries the same.

### Outcomes

Every six hours the API asks each publish connector a world enables that offers the `outcomes`
Capability for the Outcomes of all of the world's posts: `outcomes(posts)`, each post
`{connector, id, links}` (`id` the post's as its connector answered it, else the record's path),
answered `{post_id: {metric: number}}` for the posts it can read. A connector may claim posts
another made by their links, as a video site's package counting every post linking there.
Metrics a post gets from several
connectors add up. A changed Outcome is written into that `publish.md`, as `outcomes`,
`outcomes_at` and `primary_metric` in the frontmatter (a record from before keeps its `views`
readable until then) and as an `## Outcome` section in the body (replaced each time), because
graphify reads bodies only; each write appends `outcome.recorded`. The publish card shows it, and
the Scorecard ranks each run by each post's Primary Metric: the one the Manifest's
`primary_metric` names, the post's own connector's when it answered. A connector whose Setup is
not done is skipped. Beside the numbers a post may carry `visible` (true when everyone can see it
now) and `visibility_label` (the platform's own word, such as `unlisted`), and the answer a
`_notice` (what it could not read and how to fix it), which the Needs-you page shows. A post its
connector still reports not `visible` a day after it went out is listed there too, in the
connector's label and word, when the connector said it went out `public` or the stage left out a
param its `private_when` names and its run is done; a post `scheduled_for` later is not late yet.
Core decides on the booleans alone and never reads a platform's words.

## Retention

Each world keeps its run binaries (videos, images, anything under `runs/` that is not markdown)
for `retention_days`, 90 by default, 0 for forever: `PATCH /api/worlds/<id>` with
`{"retention_days": n}`, or the world's Settings page. Every six hours, alongside the outcome
write-back, files unchanged for longer are deleted. Markdown is never deleted: each deleted
file's sidecar (written if it had none) gains `deleted` in its frontmatter and a line in its
body, so the graph and the run timeline keep the record, and each deletion appends
`artifact.pruned`. `create_app(upkeep_seconds=...)` sets the interval.

Tests never reach a real service: the fake ConnectorTransport stands in for every MCP server,
and each package's own tests fake the HTTP API it calls.

## Whiteboard

Each swarm stage has a whiteboard of tasks after the beads model (ADR 0017): a task has a status
(open, claimed, done), an owner, dependencies on other tasks of the stage, a heartbeat, notes and
who added it. A task is claimable once every task it depends on is done. A claim is one
`BEGIN IMMEDIATE` transaction updating the row only while it has no owner, so of any number of
concurrent claims exactly one wins and the rest get a 409. The owner heartbeats, optionally with
partial notes; a swarm agent's session hooks also renew its claims on every tool call and model
step, so it need not heartbeat itself. A claim whose last heartbeat is older than two minutes
returns to open with its notes kept and a note saying why (the API sweeps every 15 seconds), so a
dead session's claims go back to the board. Every change appends a
`task.updated` event carrying the whole task, which the run page's whiteboard renders live.

| Action | HTTP | MCP |
|---|---|---|
| Add a task (`title`, optional `body`, `depends_on`, `added_by`) | `POST /api/runs/<run>/stages/<stage>/tasks` | `add_task` |
| List a stage's tasks | `GET /api/runs/<run>/stages/<stage>/tasks` | `list_tasks` |
| Claim, heartbeat, finish (`agent`, optional `note`) | `POST /api/tasks/<id>/claim`, `/heartbeat`, `/finish` | in-process agent tools (T07) |

Tasks can be added to a swarm stage that has not ended; the run page's whiteboard has an add form
for this. The HTTP claim, heartbeat and finish stay alongside the agents' in-process tools, for
operators and for agents outside Kriflow (a Claude Code session driving a stage by hand).

## Agents

A swarm stage runs the world's Cast (see Settings and cast below) through the AgentRuntime port:
the planner, then one worker per ready task up to the world's agent count (`worker-1` to
`worker-n`; Worker 1 to n on the page, or Gilfoyle, Dinesh, Jared and Big Head in the Pied Piper skin), each in its own thread over the
shared whiteboard, then the judge. The adapter is the Claude Agent SDK, whose wheel bundles the
`claude` CLI; sessions run on your Claude subscription (ADR 0010), so for a headless host run
`claude setup-token` once and export `CLAUDE_CODE_OAUTH_TOKEN`. The planner seeds an empty
whiteboard, the workers work it, and the judge decides when the stage is done (see Planner and
judge below). An agent's standing prompt from the cast is added to its system prompt and its
cast tools narrow the stage's `tools`.

Models: a session runs on the most specific choice of a swarm stage's `model` (all its agents),
the Cast's model for the role (`planner_model`, `worker_model`, `judge_model`, `retro_model`),
the world's `model`, then the global default: `KRIFLOW_MODEL`, else `claude-opus-5-5`. The
planner chat runs on the world's model. `GET /api/models` lists the priced models and the global
default. The model a session reports at its start is stored on the agent (`model`) and logged, and
the run page shows it beside each agent.

- In-process tools (`mcp__swarmify__<name>`): `query_graph`, `list_tasks`, `claim_task` (the named
  task or the next ready one), `heartbeat`, `finish_task`, `add_task`, `list_assets` (the
  world's assets by path, read-only), `write_note`, `write_artifact`. Notes land in `worlds/<w>/runs/<run>/<stage>/notes/`, artifacts in
  `.../artifacts/`, each as markdown with frontmatter (a non-markdown artifact gets a `.md`
  sidecar), and each write appends an `artifact.created` event. Graph tools (`query_graph`,
  `get_node`, `get_neighbors`, `god_nodes`, `shortest_path`, `graph_stats`) are described under
  Graph below.
- Allowlist: the tools above, `Skill`, `Read` (inside the world folder only), plus per stage
  the Agent Tool `web_search` (WebSearch, WebFetch) and any connector named in `tools` (`mcp__<name>__*`, its
  server and credentials passed to the session).
- Hooks: a PreToolUse hook writes every tool call to the stage's live log, denies anything outside
  the allowlist and denies a claim until the agent has queried the graph. Each step's estimated
  cost (not billing) is added to the agent and checked against the Budget (see Budget and
  baseline); the run's `spent_usd` is the sum over it and its child runs.
- Skills: the world folder is passed as a local plugin with host settings off
  (`setting_sources=[]`, ADR 0016), so `worlds/<w>/skills/<name>/SKILL.md` loads as
  `<world id>:<name>` and nothing from `~/.claude` does. The init message's skill list is stored on
  the agent and logged; plugin errors are logged as errors.
- Sessions: the session id is stored on the agent the moment the session starts. A session that
  dies is replaced once by a session resuming that id; when both die the stage fails. A retried
  stage whose worker finished does not run it again.

`GET /api/runs/<id>/agents` lists a run's agents (status, session, skills, cost) and `GET
/api/runs/<run>/stages/<stage>/log` a stage's live log; `agent.updated` and `agent.logged` events
stream both, and the run page shows them under the timeline.

Tests drive the real SDK client with `kriflow_swarm.fake.Script`, a scripted `claude` CLI behind
the SDK's Transport seam: it answers the initialize handshake, fires the registered hook callbacks
and calls in-process tools over the control protocol, so hooks and tools run for real without a
model. The e2e server (`tests/e2e/scripted_app.py`) runs the same script.

## Graph

Each world's graph is `worlds/<w>/graphify-out/graph.json`, built by graphify (`graphifyy`, a
dependency of `packages/memory`) from the world's files.

- GraphWriter (Anton in the Pied Piper skin, ADR 0003) is the only writer. It polls the world folders every
  2 s, waits until a world has been quiet for 30 s after its last change, then runs
  `python -m graphify extract <world> --backend claude-cli --exclude graphify-out/ --exclude
  assets/` (assets are files, not knowledge, so adding one triggers no rebuild either). One thread
  does every rebuild in turn: serialized per world, queued across worlds. A queued world is
  snapshotted as its rebuild starts, so changes made while it waited are absorbed by that one
  rebuild rather than queueing another. Each rebuild appends `graph.rebuilt` (`nodes`, `edges`,
  `nodes_added`, `edges_added`, `seconds`, `input_tokens`, `output_tokens`) or `graph.failed`
  (`error`, `seconds`, `shrink`) to the world's stream. `shrink` means graphify's shrink guard
  refused a semantic shrink (a file re-extracted to fewer nodes than before). A refusal over failed
  chunks is a plain failure, `shrink` false, since the next rebuild retries them. A shrink keeps
  refusing until it is accepted, which appends `graph.shrink_accepted` and reruns that world at
  once with `--allow-partial`, once. A deleted world leaves the queue; a rebuild still running
  when its world is deleted records nothing and removes the folder graphify recreated. It runs
  inside the API process; with
  `KRIFLOW_GRAPH_WRITER=external` the API leaves it to a `kriflow-graph-writer` process instead
  (the compose file does this). graphify's Claude CLI backend needs `claude` on PATH and logged in.
- GraphIndex port: `McpGraphIndex` runs one `python -m graphify.serve` stdio process for every
  world, picking the graph per call with `project_path`; `FakeGraphIndex` answers from the graph
  file for tests.
- Agents' graph tools take an optional `world`: their own world by default, or a world the stage
  lists under `graphs` (by name or id). Any other world or path is refused, and every answer is
  labelled with the name of the world it came from, `[world Market]` (ADR 0009).
- Cross-world access is read-only by construction: the write tools (`write_note`,
  `write_artifact`, `add_task`) take no world and always land in the stage's own world, and
  Write, Edit and Bash are outside every allowlist.
- `GET /api/worlds/<id>/graph` returns size, god nodes, `communities` (graphify's largest
  clusters, each with its most connected nodes) and `surprises` (graphify's surprising
  connections, across notes or clusters), each node with the `source_file` it came from and the
  `run_id` that wrote it, the last rebuild (with its estimated
  `cost_usd`) and the last failure, whether an accepted shrink is still rebuilding (`accepted`),
  and `spent`: every rebuild's count, seconds and estimated cost, refused ones included. Cost is
  priced from graphify's token counts at the rates of `GRAPHIFY_CLAUDE_CLI_MODEL` (the dearest
  model when unset), so it errs high; the Claude CLI backend itself bills the plan.
  `POST /api/worlds/<id>/graph/accept-shrink` accepts a shrink (202, or 409 when the last rebuild
  was not a shrink refusal). `POST /api/worlds/<id>/graph/query` (`{"question": ...}`) asks the
  graph. The page is `/worlds/<id>/graph` (Middle-out): the query box, god nodes, communities
  and surprising connections, each node a question to ask with links to its run and its note.
  It shows a shrink refusal with an "Accept the shrink" button, and reloads on `graph.rebuilt`
  and `graph.failed`.
- Real graphify runs only in the opt-in test, which spends Claude subscription tokens:
  `KRIFLOW_GRAPHIFY=1 uv run pytest packages/memory/tests/test_graphify_live.py --no-cov`.

In Docker the graph writer is its own container; see Deployment.

## Planner and judge

A swarm stage runs three kinds of agent session on the same runtime: `planner` (Richard in the
Pied Piper skin), `worker-1` (Gilfoyle) and `judge` (Erlich). Planner and judge are short sessions that may
only read (`query_graph`, `list_tasks`, `Skill`, `Read`) and must answer structured JSON
(`--json-schema`, the SDK's `output_format`); an answer that does not parse counts as a failed
session, replaced once like any other.

1. **Plan.** On an empty whiteboard the planner answers `{"tasks": [{"title", "body", "after"}]}`
   (`after`: indexes of earlier tasks it depends on); the tasks land in one transaction,
   `added_by: planner`.
2. **Work.** The worker runs while any task is not done. A worker that ends with tasks left fails
   the stage, so the judge only sees a worked-out board.
3. **Judge.** The judge gets the goal, `done_when`, the whiteboard and every note of the stage with
   numbered paragraphs, and answers `{"passed", "reasons", "gaps", "items"}`. Each verdict is a row
   (`verdict.created` event) and an artifact `artifacts/verdict-<loop>.md`. A fail adds its gaps as
   open tasks (`added_by: judge`; a fail without gaps gets one per reason) and the stage loops.
   Three gap loops are allowed: the fourth failed verdict fails the stage.
4. **Project.** On a pass with an `output_type` (`idea`, or `list[idea]` for several, or a type
   a connector declares, see Typed contracts under Connectors), each item
   becomes `artifacts/<type>-<slug>.md` with frontmatter `type`, `author`, `run`, `stage`, `title`,
   `rank`, `reason` (why the judge ranked it so, shown on the pick card), its fields (an idea's
   `hook` and `why`) and `sources: ["<note path>#p<n>"]`, keeping only
   references to a real paragraph of one of the stage's notes, quoted under Sources in the body
   (ADR 0011). A single type keeps the best ranked item.

A retried stage resumes from what is stored: a seeded board is not planned again, a worked board is
not worked again, a passing verdict is projected again from its stored items without a new judge
session. `GET /api/runs/<run>/stages/<stage>/verdicts` lists the verdicts and
`GET /api/runs/<run>/stages/<stage>/artifacts` the stage's artifact files with their frontmatter;
the run page shows both under the timeline, live.

Scripts can answer for a session with `Answer(data)` (the structured output) and refer to the task
just claimed with `LAST`; `Script(..., cycle=True)` repeats the step lists per run.

## Settings and cast

Each world has five settings on `/worlds/<id>/settings`, read with `GET /api/worlds/<id>` and
changed with `PATCH /api/worlds/<id>` (any subset of `monthly_budget_usd` (null removes it),
`run_cap` (1 to 8), `retention_days` (0 to 3650, 0 keeps binaries forever), `agent_count` (1 to
8), `model` (a model id, null for the global default), and the per-role `<role>_model` the cast
page sets); every change is a `world.updated` event. The monthly budget caps each new run's Budget (see
Budget and baseline), the run cap is how many of the world's stages are at work at once and applies at once, the
retention is read by the retention job, and the agent count is how many workers the cast has.

The Cast is the world's agents: `planner`, `worker-1` to `worker-<agent_count>` and `judge`
(Planner, Worker 1 to n and Judge on the page, ADR 0004). The Pied Piper names (Richard,
Gilfoyle, Dinesh, Jared, Big Head and Erlich, with Anton for the GraphWriter, Russ for the Budget
and Hooli for a baseline) are an opt-in local skin: Settings, Names, "Pied Piper names", kept in
that browser only. `GET
/api/worlds/<id>/cast` lists them at their current version with a record folded from the world's
event stream, no extra storage: tasks done (`task.updated`), stages passed on the judge's first
verdict out of stages judged (`verdict.created`), send-backs to stages the agent worked
(`run.updated` decisions) and estimated cost (`agent.updated`). `PUT /api/worlds/<id>/cast/<name>`
with `{"prompt", "tools", "confirm": true}` appends a version of the agent's standing prompt and
allowed stage tools (`tools` null means any the stage allows); it is refused without `confirm`
or when nothing changed, and `GET /api/worlds/<id>/cast/<name>/versions` lists every version,
version 1 being the default. The page is `/worlds/<id>/cast`: each edit asks for confirmation
naming the version it becomes, and applies to every stage that starts from then on. The page also
picks a model per role (planner, worker, judge, retro), over the world's (see Agents).

### Sprite packs

The Office skin draws the cast from a sprite pack: a folder named by the pack's id holding a
`pack.toml` manifest (`name`, `licence`, `author`, `frame = [w, h]`, `[characters.<id>]` with a
`name` and `[characters.<id>.poses]` listing frame files per pose, idle required, and an
optional `[casting.<agent name or role>]` of `character`, `name`, `colour`, `catchphrase`) and
one folder of transparent PNG frames per character. Kriflow ships one,
`packages/worlds/src/kriflow_worlds/sprite_packs/kenney-toon` (Kenney Toon Characters, CC0);
install another by copying its folder into `<data dir>/sprite-packs/`, where a pack of the same
id wins over the bundled one. Packs with art you may not redistribute stay there, never in this
repo. `GET /api/sprite-packs` lists them with any `problems` (an unreadable manifest, a missing
frame or idle pose, an unknown room style or prop, a missing prop file) and
`GET /api/sprite-packs/<id>/<path>` serves one file of a pack, never one outside its folder.

A pack's `[room]` says how the office room is drawn to match its characters: `style = "cartoon"`
(the default, the flat vector room with depth) or `"pixel"`, a flat-on room laid out in art
pixels and scaled by one whole number to fit the screen, so characters (at `frame` size), props
and text (Pixelify Sans) share one pixel size. The pixel room draws everything it needs in code,
so a pack only needs characters; `[room.props]` may give its own file for any of `table_on`,
`table_off`, `laptop_on`, `laptop_off`, `cup`, `cooler`, `fridge`, `kitchen`, `bookshelf`,
`clock`, `cart` and `floor_tile` (a path in the pack, drawn at one art pixel per pixel).
`poses_side` says whether the characters have side-facing frames.

## Notifications

Each world has at most one Channel: a Slack incoming webhook, set on the world's settings page
(`/worlds/<id>/settings`). A Notification goes out when a gate opens (a budget pause is a gate of
kind `budget`), on `budget.warning` at 80 percent, and when a run is done, failed or aborted. Each
message carries a deep link: gates to `/gates`, everything else to the run timeline.

- `KRIFLOW_BASE_URL` (default `http://localhost:8000`) is where the links point; set it to the
  address you open the app at, such as `http://mac-mini.local:8000`.
- `GET` and `PUT /api/worlds/<id>/notifications` (`{"slack_webhook": "https://hooks.slack.com/..."}`,
  blank removes it) read and set the webhook. The URL is a credential: it is returned only as
  scheme, host and its last four characters. `POST /api/worlds/<id>/notifications/test` posts a
  test message (409 with no webhook, 502 when Slack refuses).
- `packages/notifications` holds `Notifications`, the Slack adapter of the Runs Notifier port, and
  `FakeSlack`, a real HTTP server on localhost that tests point the webhook at. A Slack outage is
  logged and never fails a run; the event is still on the world's stream.
- To get a webhook: create a Slack app at api.slack.com/apps, turn on Incoming Webhooks, add one
  to your channel and paste its URL into the settings page.

### Push notifications

Web Push is the second adapter of the same Notifier port: every browser the operator turns it on
in (Settings, Notifications) gets a system notification when a gate opens (title: the run's
name, body: the gate's ask, a tap opens the gate), when a run fails, when a budget warns or is
spent, and for each new Needs-you notice (sign-in, outcomes, visibility, network; checked every
minute). One notification per gate; a later one for the same gate or run replaces it. Each device
switches the four kinds (gates, failures, budget, notices) on or off.

- Needs https (the Tailscale address below) or `localhost`. On an iPhone or iPad it works only in
  the installed app (Share, Add to Home Screen, iOS 16.4 or later); Settings says so there.
- The server signs pushes with a VAPID key pair. Without env it makes one on first start and keeps
  it in `<data_dir>/vapid.json` (mode 600); the private key never leaves the server. To pin a pair
  instead, `uv run python tools/vapid_keys.py` prints `KRIFLOW_VAPID_PUBLIC_KEY`,
  `KRIFLOW_VAPID_PRIVATE_KEY` and `KRIFLOW_VAPID_SUBJECT` lines for `.env`. Changing the pair
  ends every subscription; each device turns it on again.
- `KRIFLOW_VAPID_SUBJECT` is the contact push services may write to, `mailto:you@example.com`
  or an https URL. Unset, it is the https origin of `KRIFLOW_BASE_URL`, else a localhost
  placeholder Apple may refuse: set it for iPhones.
- `GET /api/push/key` is the public key; `GET`, `POST /api/push/subscriptions` and
  `PATCH`, `DELETE /api/push/subscriptions/<id>` list, add (the browser's `PushSubscription` and a
  label), switch kinds and remove devices; `POST /api/push/test/<id>` sends a test (404 when the
  browser has dropped it, 502 when the push service refuses). A 404 or 410 from the push service
  deletes the subscription. Endpoints, keys and payloads are never returned or logged.

## Library, pins, forks and promotes

The Library is every artifact of a world across its runs, read from the files (ADR 0001): the
typed artifacts the judge projected, the files workers and connectors left, every verdict and
every gate decision. `GET /api/worlds/<id>/library` lists them newest first, each with its type,
title, frontmatter fields, run, workflow version and stage; the page is `/worlds/<id>/library`,
filterable by type, workflow, stage, run and date, and it reloads on `artifact.created`.

- **Pin.** `POST /api/worlds/<id>/pins` (`{"path": "<path in the world folder>", "pinned": true}`)
  marks an artifact as required reading; `pinned: false` clears it. The flag is `pinned: true` in
  the markdown's frontmatter (a binary's in its sidecar), so it survives any database, and every
  change appends `artifact.pinned`. The planner and the worker of every later swarm stage of the
  world get the pinned paths in their prompts under "Pinned references, required reading"; the
  judge does not, it judges the stage's own notes.
- **Fork.** `POST /api/runs/<id>/fork` (`{"stage": n}`) starts a new run of the same workflow
  version that copies the source up to stage `n` and runs on from there: the earlier stages'
  rows keep their status and times, their folders (notes, artifacts, decisions) are copied under
  the fork's own stage ids, and the fork never runs them again. Every stage before `n` must have
  finished (409 otherwise), and a child run is refused (409): its Item goes again from its
  parent. The fork carries `forked_from` and `fork_stage_index`; the source
  lists it under `forks`. The run page offers "Fork from here" on a selected finished stage (and a
  failed run's status line on the stage that failed), so a
  pick gate can be answered differently without redoing the research.
- **Promote.** `POST /api/workflows/<id>/promote` (`{"artifact": "<path>", "stage": n, "version":
  optional}`) starts a run at stage `n` with a Library artifact as its input: stages before `n`
  are inserted `skipped`, the file (with its sidecar, frontmatter kept as provenance) lands in the
  last skipped stage's `artifacts/` folder where later stages' `input` finds it (renamed to stage
  `n`'s `input`, or its one `inputs`, when it names one, so `script-the-chase.md` reaches a render
  that takes `script.md`), and the run carries `promoted_from`. A stage with several `inputs` is
  refused (422): one file cannot stand in for them. `n` must skip at least one stage and start at or before the last (422). The
  Library's "Promote..." picks the workflow and the stage.

### Assets

Each world has `worlds/<id>/assets/`: the operator's reusable files, such as music beds, sound
effects and logos. Nothing is seeded; a new world's folder is empty. Add files on the world's
Assets page (Files, "Upload files"), with `PUT /api/worlds/<id>/assets/<name>` (the body is the
file, `name` a plain file name; the same name replaces it) or by dropping them into the folder,
subfolders included. `GET /api/worlds/<id>/assets` lists them by path (`assets/<name>`) with their
size, and `GET /api/worlds/<id>/files/<path>` serves one, as it serves run files. The page previews
each (an image's thumbnail, an audio player, a video's first frame), and renames
(`PATCH /api/worlds/<id>/assets/<path>` with `{"name"}`, in the same folder, never over another
file) or deletes one (`DELETE /api/worlds/<id>/assets/<path>`). Both refuse paths outside
`assets/`. A package's Owned Folders are assets too, shown as their own groups (Owned Folders on
the Assets page).

Agents never write there. Swarm agents list them (`list_assets`) to name one in a script; a
connector stage gets the folder as `assets_path` (a package gives its Owned Folders a meaning,
see Owned Folders on the Assets page); a Build Session reads them (its
sandbox and hooks allow reads in the world's folder and writes only in the build folder) and is
given their paths to copy into `public/`. Nothing about them is video-specific, and they are
kept out of the graph.

Free CC0 (public domain, no credit needed) beds and effects: [Freesound](https://freesound.org)
with the "Creative Commons 0" license filter, [Kenney's audio packs](https://kenney.nl/assets/category:Audio),
[OpenGameArt](https://opengameart.org) filtered to CC0, and the [Free Music
Archive](https://freemusicarchive.org) filtered to CC0. Check each file's license on its page.

## Learning: retro, skills, scorecard

Every run but a baseline ends with a Retro stage (ADR 0008): a judge-style session that reads the
run's verdicts, send-backs and gate notes, the skills the agents load and the earlier retros, and
answers with at most one Skill Proposal (a new, changed or retired skill, with the evidence lines
that call for it) or nothing. The retro runs through the swarm's session seam, so it is logged,
costed against the Budget and resumable like any agent (named `retro`). A proposal is written as
`artifacts/proposal.md` of the retro stage (type `skill_proposal`, in the Library) and the stage
waits at a gate of kind `skill`; a quiet retro just finishes the run.

A run that fails (not one aborted) still runs its Retro, since failed runs have the most to teach:
the stages between the failed one and the Retro are skipped, the Retro reads the failed stage's
error and the last 30 lines of its log, and the run ends failed once the Retro finishes or its
proposal is decided.

- `GET /api/runs/<id>/proposal` is what the gate shows; `POST /api/proposals/<id>/decide` with
  `{"approve", "content", "apply_workflow", "note"}` approves it (writing `content`, the SKILL.md
  as edited, as the next version of the world's skill) or rejects it with `note` as why, then
  answers the run's gate (`POST /api/runs/<id>/decision` refuses a skill gate with 409). The
  proposal is decided before anything is written, so a refused or repeated decision writes no
  skill and no workflow version. The gates inbox renders the proposal with its evidence, the editable
  SKILL.md and Approve and Reject.
- Skills: a world's own live in `worlds/<id>/skills/<name>/SKILL.md`, every version in
  `skill_versions` with the run that produced it (`GET /api/worlds/<id>/skills`, each with
  `source`, `version` and `run_id`; `GET .../skills/<name>/versions`). The shared folder
  `<data dir>/skills/<name>/SKILL.md` is read by every world: before agents start, each shared
  skill the world has not overridden is linked into the world's folder, so the plugin loads it
  (ADR 0016) and a world skill of the same name wins. A Skill Pack the world pins comes before
  both (Skill Packs, below). The cast page lists them; a world skill's
  History lists its versions, and Restore writes an older version's content as the next version
  (`POST /api/worlds/<id>/skills` with note `Restored v<n>.`), so the rollback is in the history too.
- Promote: the Library's "Make a skill..." turns any note or artifact into a SKILL.md draft
  (title as description, body as the procedure) you edit and save with
  `POST /api/worlds/<id>/skills` (`{"name", "content", "run_id", "note"}`), version 1 or the next.
- Workflow Suggestion: when the same manual intervention (a send-back from one gate to one
  stage, the same note at a gate, or a task you added with the same title) recurs in three runs
  of a workflow, the retro gets the recurrence and the pinned YAML and may answer with the whole
  YAML changed; the gate shows it and `apply_workflow: true` saves it as the workflow's next
  version (refused with 422, nothing decided, when it breaks a rule).
- Scorecard: `GET /api/workflows/<id>/scorecard`, a read model over the world's events with no
  storage, lists every run of the workflow oldest first with first-try acceptance (stages passed
  on the judge's first verdict out of stages judged), send-backs, estimated cost, duration and
  outcome (the published artifacts' latest view counts). The page is
  `/worlds/<id>/workflows/<wf>/scorecard`, linked from the editor and the world overview, with a
  trend line comparing the last three swarm runs with the ones before.
- A child run a workflow stage starts has no Retro of its own, and the parent's Retro reads only
  the parent's verdicts, so a child's send-backs reach no retro yet.
- `create_app(retro=False)` leaves the Retro stage out; tests that script no retro session use it.

### Skill Packs

A Skill Pack is a pinned release of skills kept outside Kriflow, in a git repo of its own, laid
out as Claude Code's plugin marketplaces are: `.claude-plugin/marketplace.json` names its plugins
and their folders (`"source": "./plugins/craft"`), each holding `skills/<name>/SKILL.md`, beside
whatever shared files the skills cite (conventions, lists, scripts). A repo with no marketplace
manifest is one folder of skills, `skills/<name>/SKILL.md` at its root. Only this default
layout is read: a plugin's custom `skills` paths (in its `plugin.json` or its marketplace entry)
are not, and a plugin listed twice counts once. The skills are read off the install every time,
so an install made before this rule (issue 638) lists its skills by it from the next stage on;
an install whose manifest no longer parses lists none, logged, and install refuses such a
manifest. Kriflow installs a
release once, a World pins the version it runs, and every agent of that World loads the pack's
skills from that one install. Kriflow reads two things in the tree and no more: where the skill
folders are, and the ids in the one list of requests a World's table names (Requests, below).
All else in it is opaque. There is no page for this yet;
the operator uses `kriflow-skill-packs` in the api container (it calls `/api/skill-packs`, with
an API token of the whole server from the Tokens page in `KRIFLOW_API_TOKEN`), or the same
endpoints from a signed-in session.

```sh
ks() { docker compose exec -e KRIFLOW_API_TOKEN -e KRIFLOW_SKILL_PACK_TOKEN api kriflow-skill-packs "$@"; }
ks install https://github.com/you/craft v1.2.0   # POST /api/skill-packs {"source", "tag", "name"?, "token"?}
ks list                                          # GET  /api/skill-packs
ks pin <world id> craft v1.2.0                   # PUT  /api/skill-packs/craft/pins/<world id> {"version"}
ks unpin <world id> craft                        # DELETE /api/skill-packs/craft/pins/<world id>
ks uninstall craft v1.1.0                        # DELETE /api/skill-packs/craft/versions/v1.1.0
ks requests <world id> craft requests.json render=renderer voice=tts
                                                 # PUT  /api/skill-packs/craft/requests/<world id> {"file", "fills"}
ks suggestions                                   # GET  /api/skill-packs/suggestions
```

- A pack's skills are exactly the ones Claude Code's plugin loader would list: for each plugin the
  marketplace manifest names by a `./` path inside the pack, `<plugin>/skills/<name>/SKILL.md`,
  one level deep, no hidden name. A skill of a vendored submodule, of a hidden folder (`.claude/
  skills/...`) or of a folder no plugin is stays in the install as a file the skills may cite,
  never loaded. A plugin whose source is not a path in the pack (a GitHub repo) lists nothing; a
  manifest that does not parse refuses the install with a 422.
- Install: the source is an https git URL (no credentials in it) or the absolute path of a local
  repo, and the tag is the release: a branch or a commit is refused. The tree at that tag lands
  whole and unchanged in `<data dir>/skill-packs/<pack>/<tag>/` (without `.git`), so a skill's
  relative references to its own files and to the pack's shared files keep working. The pack's
  name is the repo's unless `--name` gives one. Versions sit side by side and an installed one is
  never written again: installing it a second time answers 409. The pack's git submodules, and
  theirs, come with it at the commits the tag pins (also without `.git`), so a link from a skill
  into a submodule's files resolves; a submodule's URL is https (no credentials in it) or a path
  relative to the pack's, anything else refuses the install, and the token is sent only to the
  source's own host, never to a submodule kept elsewhere. Two skills with one name in the
  pack, a symlink that leaves the pack (an absolute one, or one into a sibling version, too) or
  a symlink to nothing in it refuse the install with a 422, and nothing is left behind. git
  runs with none of the operator's git config or hooks.
- The commit the tag pointed at is recorded beside the install
  (`<data dir>/skill-packs/<pack>/.<tag>.json`, never in the tree) and shown as `commit` by
  install and list; an install made before this was recorded shows `null`. Installing a tag
  again asks the source where the tag points now: the 409 says the commit installed and, when
  the tag was moved, the commit it points at now. Nothing is rewritten: to take a moved tag,
  uninstall the version and install it again, or better, ask for a new tag.
- Uninstall removes one version, its folder and its commit record. It answers 409 and removes
  nothing while any World pins that version (the answer names the Worlds), and 404 for a version
  that is not installed. Never delete an install's folder by hand.
- A private repo: either set `KRIFLOW_SKILL_PACK_TOKEN` where you run the command (a GitHub
  access token with read access to the repo, such as `KRIFLOW_SKILL_PACK_TOKEN=$(gh auth token)`
  on the host, passed through by `-e` above). It travels in the install request's body to git's
  environment as a basic-auth header for that host only, for that one clone, and is never
  written to disk, logged or put on a command line. Or clone the repo with your own credentials
  and install the copy by path, as for a private Connector Package:
  `docker compose cp craft api:/data/sources/craft`, then `ks install /data/sources/craft v1.2.0`.
- List answers `installed` (every version with the skills found in it and its `commit`) and
  `worlds` (each World's `pins`, pack to version, the names of its own skills a pack
  `set_aside`, and its `requests` table). A `<name>.<n>` in `set_aside` is a second copy kept
  in `archived-skills` (Precedence, below): never loaded or restored, yours to look at there. A new
  World pins nothing. The pin is one of the World's settings (`skill_packs` on
  `GET /api/worlds/<id>`), changed only by pin and unpin: the settings form does not take it.
- Pin: refused with 422 when that version is not installed (the answer lists the ones that
  are), or when another pack the World pins has a skill of the same name. From the next stage on
  the World's agents load the pack's skills; `GET /api/worlds/<id>/skills` lists them with
  `source: "pack"` and `pack: "<pack>@<version>"`.
- Precedence, highest first: a pinned pack's skill, the World's own, a shared one. This is the
  one place the World does not win, on purpose: the pack is the released craft. A World skill
  of the same name is set aside, moved to `worlds/<id>/archived-skills/<name>` and listed under
  `?archived=true` with `set_aside_by`; nothing is lost, and its versions stay. It is set aside
  only while a pinned pack has a skill of its name: after an unpin, an upgrade that dropped the
  skill, or an install that vanished from disk, the next sync moves it back and it loads again.
  A sync never deletes or overwrites anything in `archived-skills`: a second folder of a
  set-aside (or archived) name that someone makes by hand in the skills folder is moved beside
  the first as `<name>.1`, `<name>.2`, kept and never loaded, and named in the list answer's
  `set_aside` for that World. Any other skill folder left in `archived-skills` whose name is
  neither archived nor a pinned pack skill's is moved back by the next sync and loads as the
  World's own, in place of a shared skill of that name.
- A link in a World's skills folder is ours by how it is spelled or by where it leads: one
  into the shared skills or the packs folder that does not lead where the shared folder and the
  pins ask is removed at the next sync. The link Kriflow writes names the shared or pack
  skill's own path, so a shared skill that is itself a link to a checkout elsewhere leaves the
  Worlds when it leaves the shared folder. A link made by hand to anywhere else stays.
- Nothing in a World edits a pack skill. `POST /api/worlds/<id>/skills` for one answers 422, and
  a Retro that proposes changing one records an upstream suggestion instead: the proposal with
  its evidence, its `pack` set, shown at the retro gate and in `proposal.md` as a suggestion for
  the pack's own repo. Approving it writes nothing to the World. A proposal made against the
  World's own skill before a pack of that name was pinned, and approved after, becomes an
  upstream suggestion for that pack in the same way. A Retro changes the World's own
  skills as before. A pack skill can still be archived for one World (no stage there loads it).
- `ks suggestions` lists every World's upstream suggestions, pending or approved, oldest first,
  so they can be taken to the pack's repo: `pack`, `version`, `world_id` and `world`, `skill`,
  `action`, `summary`, `status`, `proposal_id` and `path`, the proposal with its evidence as a
  file relative to the data dir.
- Upgrade: install the new tag, then pin it. Each World moves when you pin it, never by itself,
  and the old version stays installed for the Worlds still on it. A skill the new version
  dropped brings back the World's own it had set aside.
- Unpin: the pack's skills leave the World and every skill it had set aside loads again.
- Swarm, planner and judge agents may Read the pinned pack's whole folder, so a skill's
  reference files and the pack's shared files open by path, and their prompts carry the same
  generated line a Build Session's does, `The Skill Pack <pack> <version> is at <path>: yours to
  read.` (no scripts: they have no shell), and the fill lines for the stage's own `tools`. A Build Session loads no skills
  but reads the pinned pack's folder and runs its scripts (Build Sessions, above), read-only.
  A version the World does not pin is readable by neither. Both read the pin off one marker
  link per pinned pack, `worlds/<id>/skill-packs/<pack>` to the install, which the sync writes
  and keeps equal to the pins: a pinned pack stays readable when the World has archived every
  one of its skills, or when it ships none.
- Requests: a pack may ship a machine-readable list of the requests its skills make of tools,
  a JSON or YAML file anywhere in its tree. Kriflow reads it as data and only for the ids: the
  list is the document itself or, in a mapping, its `requests`, and a request is a string or an
  object whose `id`, `name` or `request` is one. A list under another top-level key is named
  with the file, `<file>#<key>` (`tools/list.json#orders`): that key is then the only one read,
  and it must hold a list. `ks requests <world id> <pack> <file>
  <request>=<connector> ...` sets the World's request table for a pack it pins: where that list
  is in the install, and which connector fills which request in this World, or `session`, which
  says the session fills it itself with the pack's own skills in its own shell (so no
  connector may be named `session`: adding or enabling one is refused, and a connector given
  that name before the reservation must be renamed), replaced whole
  (422 when the World does not pin the pack, the pinned version has no such file, or the list
  has no such request). It is one of the World's settings (`skill_pack_requests`), changed only
  here, and dropped for a pack on unpin. A Build Session's prompt then carries generated lines,
  never hand-written: `The Skill Pack <pack> <version> is at <path>: ...` for each pinned pack,
  and `Its request <id> is filled by the connector <name>.` for each request in the table that
  the pinned version's list still names and whose connector is lent to that stage (the
  package's own `[build_session].tools` connector, and each one `params.tools` names), or `Its
  request <id> is filled by this session itself, with the pack's own skills.` for each one filled
  by `session`. Nothing lent, or no table, gives the path line alone; no pin gives no lines.
- A run records the packs its stages loaded as `skill_packs` (pack to version, the World's pins
  when each such stage started) on `GET /api/runs/<id>`, beside the Connector Package versions
  its workflow version pins.
- The shared folder `<data dir>/skills` works as before, for skills with no releases.

## Eval: baseline against swarm

The swarm evidence eval (ADR 0020): for which kinds of task does a swarm earn its cost over one
agent? `kriflow-eval` runs fixed tasks (in `kriflow_learning.evals`), each naming the starter
workflow it exercises: research briefs (heat pumps in cold climates), drafts (a beginner's guide
to composting), typed lists from the scheduled monitor (AI regulation) and the weekly short (home
espresso). The first three are the task kinds, 8 tasks each; one eval runs one kind, each task k
times on the baseline arm (one agent a swarm stage) and k times on the swarm arm (3 agents a
stage), following Anthropic's agent evaluation guidance. It is separate from the test suite and
spends real model time, so it runs only when you ask:

```sh
mise run dev:api                                      # the API with the real model, in one shell
uv run kriflow-eval --kind research-briefs           # 8 tasks, 2 trials an arm; prints the verdict
uv run kriflow-eval --kind typed-lists --tasks 2 --k 1   # a smoke run
```

`--kind` is `research-briefs`, `long-form-writing` or `typed-lists`.

Options: `--api` (default `KRIFLOW_BASE_URL` or `http://localhost:8000`, signing in with
`KRIFLOW_PASSWORD` when set), `--budget` (USD a trial, default 5, since the swarm's research stage alone
spends about 3), `--timeout` (seconds a trial, default 2700) and `--clean` (delete the trial
worlds afterwards).

- Fresh world per trial: each trial creates its own world (`Eval <task> <arm> <n>`), saves the
  eval workflow there and starts one run, `{"agents": 1}` for the baseline arm and `{"agents": 3}`
  for the swarm, so the arms differ only in their workers a stage. The eval
  workflow is the task's starter on the task's topic with no gate, schedule, render or publish,
  so a trial never posts anything and never waits on you.
- Outputs are graded, not the path, and each must name the task's topic: one of its topic words
  or listed synonyms, matched by word stem (so "biking" names "bike"). A research brief's
  `brief.md` must be 250 to 1000 words citing at least 3 distinct links; a draft needs
  `outline.md` and a `draft.md` of 500 to 1200 words; a monitor's typed list must project 3 to 10
  `finding-*.md` items, each with a source link; the weekly short's `ideas.md` must rank at least
  5 ideas as a numbered list and its `script.md` be 60 to 200 words. A trial is accepted when its
  run is done and every check passed. A retro proposal is rejected so the run can end; a spent
  budget or the timeout aborts the trial, which then fails.
- A blind pairwise judge then decides quality, since both arms usually pass every check: after
  each pair of trials (the same task and trial number on each arm) the harness calls
  `POST /api/evals/judge` (`{"task_id", "index", "baseline": {"world_id", "run_id"}, "swarm":
  {...}}`), and one judge session sees what each side's workflow left (the brief, the outline
and draft, every finding, or the ideas and script) as A and B, arm
  labels removed and the order shuffled per task (seeded by the task id, so it is the same every
  run). It answers A, B or tie with a reason; a pair it fails to judge is left undecided.
- The report gives, per arm, first-try acceptance, pass at k (any of a task's k trials passed)
  and pass to the k (all k passed), averaged over tasks, the mean estimated cost a trial, the mean
  time to an accepted output (the Retro stage left out), and the judge's wins, losses and ties
  with the cost a win (the arm's whole cost over its wins). A kind is a swarm win only past a bar
  fixed in advance: the judge prefers the swarm in more than 60% of the decided pairs (ties left
  out), that share is significant (one-sided sign test, p under 0.05), and the swarm's cost a win
  is at most 3 times the baseline's. The verdict sentence says so with the wins, p, the cost a
  win, acceptance, time and cost a trial.
- `POST /api/evals` (`{"k", "kind", "trials", "judgements"}`) summarizes and stores the report as `report.md` (type
  `eval`, the whole report in its frontmatter, tables in its body) in the `Evals` world, made on
  the first report, so it shows in that world's Library and graph. `GET /api/evals` lists the
  reports newest first; the web skin shows them at `/evals`, linked from the worlds page, with
  each kind's newest verdict first, then every report with the judge's picks and reasons, and each trial linking to its run.

Tests drive the harness against the real app with the scripted CLI behind the Agent SDK, so the
suite checks the whole loop with no model.

## Sign-in

One operator account per install. Its password is `KRIFLOW_PASSWORD`: at every start the api
stores a scrypt hash of it (a salt of its own, in `swarmify.db`) unless the stored hash already
matches, so changing it in `.env` and restarting changes the password and signs every browser
out. Once stored, the variable may be dropped natively and the password stays; with none set or
stored there is no sign-in, which is right only on `127.0.0.1`.

- The skin shows a sign-in page that asks only for the password. `POST /api/session`
  (`{"password"}`) sets the session cookie, a random id signed with the install's secret, valid
  30 days on that browser: HttpOnly, SameSite Lax, and Secure when the request came over https
  (directly or with `X-Forwarded-Proto: https` from a proxy). `GET /api/session` says whether
  the browser is signed in; `DELETE /api/session` signs out, which ends that session on the
  server too. Ten wrong passwords within 15 minutes are answered 429 with `Retry-After` until the
  oldest leaves the window.
- Every other `/api` path and `/mcp` answers 401 without a session; the skin's static files and
  `/api/health` stay open.
- API tokens are for the MCP server and scripts, so tools never hold the password. The API
  tokens row of any world's Settings page (tokens are the install's, not the world's) creates
  one with a name and shows it once (`POST /api/tokens`); only its SHA-256 is kept. The Sign-in
  row below it signs the browser out. `GET /api/tokens` lists them without secrets,
  `DELETE /api/tokens/<id>` revokes one at once. A token opens only the MCP server over HTTP,
  `/mcp` (Streamable HTTP, stateless, the same tools as `kriflow-mcp`), sent as
  `Authorization: Bearer <token>`; the rest of the API refuses it, but for `/api/drain` (the
  deploy command) and `/api/skill-packs` (the operator's install and pin commands), which a
  token of the whole server reaches. For Claude Code:
  `claude mcp add --transport http kriflow http://<host>:8000/mcp --header "Authorization: Bearer swm_..."`.
- Upgrading from basic auth needs no step: the `KRIFLOW_PASSWORD` already in `.env` becomes the
  operator password on the first start, and the browser asks for it once on the new sign-in page
  (no user name).

### Reaching an install over Tailscale

Tailscale puts your devices on a private network, so a phone away from home reaches the install
without opening a port on the router.

1. Install Tailscale on the host and on each device you use, signed in to the same tailnet
   (`curl -fsSL https://tailscale.com/install.sh | sh`, then `sudo tailscale up` on Debian; the
   app on a Mac or phone).
2. The install is now at `http://<host name>:8000` from those devices (MagicDNS), as on the LAN.
3. For https, turn on HTTPS certificates in the tailnet's admin console and run
   `sudo tailscale serve --bg 8000` on the host: the install is at
   `https://<host name>.<tailnet>.ts.net` with a real certificate, and the session cookie is
   Secure there. `tailscale serve status` shows it, `tailscale serve --https=443 off` stops it.
4. To keep it off the LAN, set `KRIFLOW_BIND=127.0.0.1` in `.env`: only `tailscale serve` on the
   host reaches it then.

Do not use `tailscale funnel`, which publishes the install to the whole internet. Set
`KRIFLOW_BASE_URL` to the address you open, so Slack links point there. Push notifications need
this https address (README, Push notifications).

## Deployment

The same `compose.yaml` runs on the Mac (Docker Desktop) and on a Debian VM (Docker Engine with the
compose plugin, `apt install docker.io docker-compose-plugin` or Docker's own apt repo). `web`
(Caddy, `docker/Caddyfile`) serves the built skin and proxies `/api`, event streams unbuffered,
to `api`; it is the only service with a published port. `api` (API and runner) and `graph-writer`
(the GraphWriter, ADR 0003) share one volume, `data`, mounted at `/data`; `sandbox` runs every
connector process (see below) with the folders of it they use. The compose project's network is named `swarmify`,
which a package's own compose file joins for the Services it runs (its README says how). The skin has its own image, so a UI-only change rebuilds and
restarts only `web`: runs in the api (an agent session, a Build Session) carry on. One image
serves `api` and `graph-writer`. It holds the runtimes packages install with, uv's Python and
Node with `npm` and `npx`, and nothing a single package needs (ADR 0026): a package's install
step fetches its own dependencies, a headless browser included, into `/data/packages`. Beside
them are the shared libraries and fonts such a browser needs, `libsm6` (with `libice6`), the only
libraries a package's unpacked Blender linux build links against that the image would otherwise
lack, so it runs without root in the connector sandbox and a Build Session, bubblewrap, socat and ripgrep for
the connector sandbox and Build Sessions, ffmpeg for a Build Session's shell, the sandbox's launcher, and the Claude Code CLI the
Agent SDK bundles, linked to `/usr/local/bin/claude` for graphify.

1. On any machine where you can open a browser and are logged in to Claude Code, run
   `claude setup-token`. It prints a one-year OAuth token for your Pro, Max, Team or Enterprise
   subscription and does not save it. It is for your own use only (ADR 0010); renew it yearly.
2. Next to `compose.yaml`, write `.env` (mode 600, it is in `.gitignore`):

   ```sh
   CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...   # from step 1, both containers get it
   KRIFLOW_PASSWORD=pick-a-long-one          # the operator's sign-in password, required
   KRIFLOW_BASE_URL=http://192.168.1.20:8000 # optional: where Slack deep links point
   KRIFLOW_BIND=0.0.0.0                      # optional: 127.0.0.1 keeps it off the LAN
   KRIFLOW_PORT=8000                         # optional: the host port
   KRIFLOW_PACKAGE_SOURCES=/data/sources     # optional: where local-path package installs may come from
   KRIFLOW_VAPID_SUBJECT=mailto:you@example.com  # optional: push contact, set it for iPhones
   # optional, else made once in /data/vapid.json: uv run python tools/vapid_keys.py
   KRIFLOW_VAPID_PUBLIC_KEY=
   KRIFLOW_VAPID_PRIVATE_KEY=
   BUILDX_NO_DEFAULT_ATTESTATIONS=1           # keeps an unchanged api image the same image
   ```

   With the containerd image store (Docker Desktop, Docker Engine 29 and later) every build
   otherwise attaches a fresh provenance attestation, which gives the api image a new id and
   makes `up -d --build` restart the api even when nothing in it changed.

   The api and graph-writer containers refuse to start without the token or the password, naming
   the missing one (`docker/needs.sh`).
3. `docker compose up -d --build`, then open `http://<host>:8000` from any device on the LAN,
   phone included, and sign in. `docker compose logs -f` shows every service; the api container
   is healthy once `/api/health` answers (open without signing in, like the skin's files). The
   first start installs the default packages into the volume (`/data/packages`), fetching their
   dependencies, so it needs the network once.
4. Start the Services a package calls (a model server, say) from the compose file in its folder,
   as its README says, and set its Setup on the Connectors page.

   A connector process runs in the `sandbox` service, which is on the `swarmify` network, so it
   reaches a container there by its service name. A Service's compose file joins that network
   (`networks: default: {name: swarmify, external: true}`, as the speech package's `compose.yaml`),
   and the package names the address in a `url` Setting its `[[services]]` table points at
   (`http://kokoro:8880`): the sandbox's proxy lets it reach that host and port, and the
   Connectors page checks its `health`. A fixed host may instead be listed in
   `permissions.network` (`kokoro:8880`). A container on any other network is not reachable.

- Updating: `git pull`, then `python3 tools/deploy.py` (add `--backup LABEL` when the update
  changes stored data, see Backups), and each package's compose command. Safe at any time, with
  no need to wait for a quiet moment: it builds every image while the api serves, then drains
  the api (no new stage starts, and the stages at work finish; runs at a gate, waiting for a
  time, on a child run or queued wait and go on after), stops the api, recreates the services
  and waits until the new api answers, then says what it waited for. The drain waits up to
  `KRIFLOW_DRAIN_SECONDS` (`.env`, 1200 by default; `--seconds N` for one deploy). At that
  limit it cancels the drain and stops, deploying nothing, and lists the stages still at work;
  `--cut` deploys anyway, and those stages run again from their start after the update. It needs
  `KRIFLOW_API_TOKEN` in its environment: an API token from the Tokens page (one for every
  world). For a UI-only update `python3 tools/deploy.py --web-only` rebuilds and restarts only
  `web`, with no drain. While the api drains, Needs you says it is updating.
  A plain `docker compose up -d`, `restart` or `stop` drains too: the api gets 21 minutes to
  stop (`stop_grace_period`; raise it with the limit). `kriflow-drain status|start|cancel
  [--seconds N]`, run in the api container (`docker compose exec -e KRIFLOW_API_TOKEN api
  kriflow-drain status`), reads, starts or cancels a drain by hand. The deploy command itself
  calls the old name, `swarmify-drain`, with the token as `SWARMIFY_API_TOKEN`, which every
  build has, the one it replaces too.
- A deploy never strands a run (ADR 0034). The DBOS application version never changes (a change
  to a run workflow's steps goes through `DBOS.patch`), and at launch the api adopts every run
  workflow left pending under another version, so it reads the gate answers and aborts sent
  meanwhile. A live run with no workflow that will ever read it ends failed, its stage saying
  `Stuck: ...` and that a fork goes on, with `run.ended` notified: at launch, or at once when
  its workflow raises (a replay that left its recorded steps), so no answer is taken for it.
- Sign-in is enforced in one place, the api (`auth.py`). `web` passes `/api` and `/mcp`
  straight through and serves the skin's static files to anyone, so the sign-in page loads; no
  data comes back without a session or, on `/mcp`, an API token. While the api is down the
  skin loads and every call answers 502.

- Upgrading from V1, where some Services ran from this file: run
  `docker compose up -d --build --remove-orphans` once, which stops them, then start them from
  their package's compose file (its README, Upgrading from V1).
- Moving to Proxmox is a copy: the repo and `.env` onto the VM, `docker compose up -d --build`.
  To carry data across, stop both services and copy the volume, for example
  `docker run --rm -v swarmify_data:/data -v "$PWD":/out debian tar czf /out/data.tgz -C /data .`
  and the reverse `tar xzf` on the VM.
- Backups: back up only when a deploy changes stored data (a migration, a new data layout), not
  on every deploy, with `python3 tools/backup_data.py LABEL [--dest /backups/swarmify] [--keep 3] [--dry-run]`
  on the host, as a user in the docker group. It writes
  `DEST/swarmify-data-backup-LABEL-YYYYMMDD-HHMM.tar.zst` from the `swarmify_data` volume in a
  throwaway container of the api image: each SQLite file copied with SQLite's backup API, the
  rest as is, less what can be made again (`node_modules`, `npm-cache`, `sandbox/cache`, a run's
  `build` and `frames` folders; a world's Owned Folders are kept whole). The tar streams through `zstd -T0 -1`
  on every core (a `.tgz` through `gzip -1` from an api image older than zstd); older `.tgz`
  backups still count toward keeping 3. The backups that keeping 3 deletes
  anyway (all but the newest 2) go first, once the 2 that stay read back whole. It refuses to
  start if the archive (media and archives counted 1:1, the rest 3:1) would leave under 10 GB
  free after that, reads the new archive back in full, and only then deletes all but the newest
  3. `--dry-run` prints the whole plan, sizes, what it would keep, delete and write, even when it
  refuses.
- A package's Setup lives in the volume's `/data/setup.json`, set from the connectors page as
  natively.
- The connector sandbox (see The connector sandbox) and a Build Session's Bash sandbox with
  bubblewrap, which needs unprivileged user, mount, PID and network namespaces and a fresh `/proc`:
  Docker's default seccomp profile, AppArmor's `docker-default` and its masked `/proc` paths
  refuse each. So `api`, which holds the Claude token, the sign-in password and every Setup value,
  keeps Docker's defaults and starts no sandbox: it hands every connector process, install step
  and Build Session CLI to the `sandbox` service over a socket in the `sandbox-socket` volume
  (`KRIFLOW_SANDBOX_RUNNER`, `kriflow_connectors/runner.py`, which starts nothing but the
  sandbox's launcher and the Claude CLI). `sandbox` alone gets the narrowest exceptions that work
  everywhere: `docker/seccomp-sandbox.json` (Docker's default profile plus `clone`, `mount`,
  `pivot_root`, `umount2` and `unshare`, which it allows only with `CAP_SYS_ADMIN`, never given),
  `apparmor=unconfined` (`docker-default` denies every mount; a host profile would have to be
  installed on each host) and `systempaths=unconfined` (the kernel refuses a fresh `/proc` over a
  masked one). It holds nothing at rest worth stealing: no token, password or `setup.json`, only
  the folders of `data` the sandboxed processes use (`packages`, `worlds`, `npm-cache` and
  `sandbox`, which the one-shot `folders` service makes first),
  each process bringing the values it is given. A folder a `path` Setting names must be one of
  those to exist there. It needs Docker Engine 26 or later for volume subpaths, and on an Ubuntu
  23.10 or later host `sudo tools/allow-bwrap-userns.sh` once and
  `KRIFLOW_SANDBOX_APPARMOR=swarmify-sandbox` in `.env` (see The connector sandbox).
- A Template is uploaded on its world's Assets page as a zip, so nothing needs copying into the
  container for it.
- GPU renders: in Docker a render's browser draws 3D in software unless the `sandbox` service has
  the host's GPU; on the desktop box (RTX 2070 Super) a 3D scene rendered at 0.33 frames a
  second in software and 3.3 on the GPU (2026-11-03). With an NVIDIA GPU and the NVIDIA
  Container Toolkit (whose CDI spec, `/var/run/cdi/nvidia.yaml`, it keeps current), run
  `python3 tools/gpu_compose.py` and add `COMPOSE_FILE=compose.yaml:compose.gpu.yaml` to `.env`.
  It writes `compose.gpu.yaml` (host-specific, not in git; write it again after a driver update),
  handing `sandbox` the GPU's device files and the driver's files and sonames from the spec, and
  nothing under `/proc`: neither `--gpus` nor CDI will do, as the toolkit mounts or binds files
  there, over which bubblewrap cannot mount a fresh `/proc`, and no connector would start.
  The launcher finds the device files in the `sandbox` container and binds those into a granted
  process's sandbox. remotion_render (`permissions.gpu`) then renders with
  Chrome for Testing on ANGLE's EGL backend; without a GPU it renders as before. Its Render
  concurrency Setting can go up with the GPU: 4 tabs rendered fastest there.
- Sign-in works natively too: `KRIFLOW_PASSWORD=... uv run uvicorn --factory
  kriflow_api.main:create_app --host 0.0.0.0` puts the Mac on the LAN behind the same sign-in
  page. With no password set or stored there is no sign-in, which is right only on `127.0.0.1`.
  For access from outside the house use Tailscale (see Sign-in) rather than opening the port.
- Docker Desktop on a Mac stuck at "load metadata" on every pull is its `desktop` credential helper
  hanging. Pulling public images needs no credentials, so point Docker at a config without it:
  `mkdir -p /tmp/dockercfg && ln -sf ~/.docker/cli-plugins /tmp/dockercfg/ &&
  echo '{"currentContext":"desktop-linux"}' > /tmp/dockercfg/config.json`, then prefix the
  commands with `DOCKER_CONFIG=/tmp/dockercfg`.

### Names kept from Swarmify

Kriflow was Swarmify until November 2026 (kriflow#564). The code, settings, commands and docs
say Kriflow, but a name that is stored on disk, joins two compose projects, or is read by an
installed package keeps the old name on purpose. Renaming one would start the app on an empty
volume, lose pending runs, sign every device out or break a pinned package, so do not "finish"
the rename; `tools/test_frozen_names.py` fails if one changes.

Kept forever:

- Compose project `swarmify` (pinned with `name:` in `compose.yaml`), its volumes
  `swarmify_data` and `swarmify_sandbox-socket`, its `swarmify-*` images and containers, the
  network `swarmify` (the speech package's compose file and Motionlib's join it), the speech
  project `swarmify-speech` and its `swarmify_speech-models` volume, the socket folder
  `/run/swarmify`, the AppArmor profile `swarmify-sandbox`.
- Stored files and records: `swarmify.db`, `dbos.sqlite`, `vapid.json`, each installed
  version's `.swarmify-install.json`, the backup prefix `swarmify-data-backup-` (keep 3 counts by
  it) and the backup tool's defaults; on the box, the checkout `/data/swarmify` and
  `/home/dispatch/swarmify-backups`.
- DBOS names, which recovery and schedules find runs by: the application `swarmify`, the
  workflow and step names `swarmify.*`, the wake message and the application version.
- The whiteboard's system author `swarmify` (shown as "the swarm"), the in-process tool server
  `swarmify` (`mcp__swarmify__<tool>` in agent logs and session transcripts), the session cookie
  `swarmify_session`, the API token prefix `swm_`.
- `SWARMIFY_OBSERVE_NONCE` and the `swarmify-blocked` stderr marker inside the sandbox; a
  package's own Setting names (as `SWARMIFY_RENDER_CONCURRENCY`) are the package's to rename.
- Old module paths: `swarmify_<context>[.x]` imports resolve to `kriflow_<context>[.x]`
  (`kriflow_kernel/rename.py`), because DBOS records pickled before the rename name them.
- Package process variables under both names (contract 3), and `swarmify-connector.toml` read
  beside `kriflow-connector.toml`: installed versions and Motionlib read the old names.
- The web's `swarmify.*` browser keys, copied to `kriflow.*` and left in place for a rollback.

Kept for now, until a later release removes them (at least 30 days and two deploys after the
box moved, and only once the api's startup line "Read old settings: ..." no longer appears):

- Every operator setting under its old name: `KRIFLOW_<X>` is read first, then `SWARMIFY_<X>`,
  in the api and in `compose.yaml` (`${KRIFLOW_<X>:-${SWARMIFY_<X>:-default}}`). An `.env` may
  switch one key at a time; the new name wins. The bind address, port and AppArmor setting are
  read by compose alone, so the startup line cannot name them: check `.env` for `SWARMIFY_`.
- The commands `swarmify-mcp`, `swarmify-eval`, `swarmify-drain` and `swarmify-graph-writer`
  beside their `kriflow-*` names; `tools/deploy.py` drains with `swarmify-drain` until then.
- The data dir default: `~/.kriflow`, or `~/.swarmify` while only that one exists.
- The two sign-in help lines naming `SWARMIFY_PASSWORD` in parentheses.

## Layout

- `packages/kernel` shared kernel: ids, the event envelope and its append-only log, SQLite
  access and the migration runner. The only package other packages may import.
- Migrations are numbered SQL files, `NNNN_name.sql`, applied in order and each recorded in the
  `migrations` table, so a lower number merged after a higher one still runs. Numbers are unique
  across the repo (take the next free one, renumber on rebase if another ticket took it): each package ships its own `migrations/` folder
  (kernel 0001, worlds 0002, 0019, 0020 and 0021, workflows 0003, runs 0004, connectors 0005, swarm 0006 and 0007,
  runs 0008, 0010, 0013 and 0017, swarm 0009, notifications 0016, learning 0022, the api's operator 0031, ...) and the composition root passes them all to `migrate` once.
  Adapters never migrate.
- `packages/<context>` one package per bounded context (worlds, workflows, runs, swarm, memory,
  connectors, learning, notifications). `packages/learning` declares its Storage port and `Ask`,
  the one question the Retro puts to the agent runtime, which the composition root answers with
  `Swarm.ask`. `packages/swarm` also declares AgentRuntime, with the
  Agent SDK adapter `SdkRuntime`; `packages/memory` writes notes and artifacts as files and declares GraphIndex, with
  `McpGraphIndex` and `FakeGraphIndex`, plus the GraphWriter. `tools/check_imports.py` fails CI if a context imports
  anything but the kernel and itself. Each context declares its ports in `ports.py` (ADR 0012);
  `packages/worlds`, `packages/workflows`, `packages/runs`, `packages/connectors`, `packages/swarm`,
  `packages/learning` and `packages/notifications` each have a Storage port with a SQLite adapter.
  Workflows learns which connectors a world allows through a function the composition root passes
  in, backed by the connector registry. `packages/connectors` also declares ConnectorTransport, with
  the MCP adapter and `FakeTransport` for tests, and holds the connector sandbox: its launcher in
  `packages/connectors/sandbox` (Node, on Anthropic's sandbox-runtime, a pnpm workspace member),
  `sandbox.py`, `observe.py` and the Docker runner, `runner.py`.
- `apps/api` FastAPI composition root; serves `apps/web/dist` at `/` when it exists (natively
  and in the e2e suite; in Docker the `web` container serves it). Also home of
  the `kriflow-mcp` server, which exposes the same actions as MCP tools. Both delete a world
  through one `world_deleter`: its folder, schedules, live runs (cancelled through DBOS) and every
  context's rows.
- `apps/web` React skin with a typed client generated by openapi-typescript.
- `connectors/` the core's own Connector Package, `python_script`, outside the uv workspace;
  the other first-party packages live in Kriflow/packages, and Kriflow installs both as default
  packages (see Default packages).
- `tests/e2e` Playwright for Python against the real API. `test_phone.py` opens every page at
  390 by 844 signed in and fails if any scrolls sideways.

## License

Kriflow is licensed under the GNU Affero General Public License 3.0 (`AGPL-3.0-only`, see
`LICENSE`, ADR 0022): use, change and self-host it freely, and if you run a modified Kriflow as a
network service, publish your changes under the same license.

A Connector Package is a separate program that talks to Kriflow over MCP, so it is a separate
work under its own license. Connector authors choose that license themselves and may publish
their packages under MIT or any other license.
