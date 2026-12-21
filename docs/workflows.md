# Workflows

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
rule name: a publish connector must come right after a gate unless the stage sets `unattended: true` (ADR 0007); workflow stages may not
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

Back to the [README](../README.md).
