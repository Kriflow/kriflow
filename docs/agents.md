# Agents, whiteboard and graph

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

A swarm stage runs the world's Cast (see [Settings and cast](#settings-and-cast)) through the AgentRuntime port:
the planner, then one worker per ready task up to the world's agent count (`worker-1` to
`worker-n`; Worker 1 to n on the page, or Gilfoyle, Dinesh, Jared and Big Head in the Pied Piper skin), each in its own thread over the
shared whiteboard, then the judge. The adapter is the Claude Agent SDK, whose wheel bundles the
`claude` CLI; sessions run on your Claude subscription (ADR 0010), so for a headless host run
`claude setup-token` once and export `CLAUDE_CODE_OAUTH_TOKEN`. The planner seeds an empty
whiteboard, the workers work it, and the judge decides when the stage is done (see [Planner and judge](#planner-and-judge)). An agent's standing prompt from the cast is added to its system prompt and its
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
  cost (not billing) is added to the agent and checked against the Budget (see [Budget and baseline](runs.md#budget-and-baseline)); the run's `spent_usd` is the sum over it and its child runs.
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

In Docker the graph writer is its own container; see [Deployment](deployment.md#deployment).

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
   a connector declares, see [Typed contracts under Connectors](connectors.md#connectors)), each item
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
picks a model per role (planner, worker, judge, retro), over the world's (see [Agents](#agents)).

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

Back to the [README](../README.md).
