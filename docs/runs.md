# Runs, budgets and gates

## Runs

`POST /api/workflows/<id>/runs` (body `{"version": n}` optional, the current version otherwise)
starts a run pinned to that version; optional `budget_usd` (see [Budget and baseline](#budget-and-baseline)) and `agents`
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

A connector stage calls its connector (see [Connectors](connectors.md#connectors)), a swarm stage runs its worker (see [Agents](agents.md#agents)), a gate waits for a person (see [Gates](#gates)), and a workflow stage runs a child run
(see [Child runs](#child-runs)).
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
- `setup` is no decision: a connector stage whose package needs its Setup or a sign-in again (a
  required value missing, a refresh the provider refused, or the connector reporting
  `auth_failed`) waits here instead of failing the run, its `ask` saying which, as
  `youtube needs sign-in on the Connectors page`. Nothing was called. The run keeps its Entries
  and counts no failure, the wait survives a restart, and `gate.opened` with kind `setup` reaches
  the Notifier once per wait. Saving that package's Setup or finishing its sign-in on the
  Connectors page runs every stage waiting for it again by itself (`RunControl.resume_setup_waits`),
  and so does each upkeep, from launch on, for a Setup fixed while the api was down or off the
  page. `{"choice": "retry"}` runs it again at once; abort ends the run as at any gate. Every other
  connector error fails the stage as before.

`POST /api/runs/<id>/decision` with `{"choice", "note", "send_back_to"}` answers the gate. Every
decision is a markdown artifact with frontmatter in the stage folder,
`worlds/<world>/runs/<run>/stage_<id>/decision.md`, and appears in the run's `decisions`.
The newest decision of each gate (its choice, the artifact it names and the note) is required
reading in the planner's and every worker's prompt of each later swarm stage; a gate whose newest
decision is a send-back is left out until it decides again.
A gate leaves `decision.md` as an artifact a later connector stage may take: `inputs: [..., decision.md]`
passes the check, and at run time resolves to the gate's newest answer (a gate answered again
writes `decision-2.md` and so on beside the first, and the newest of them is the input).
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

Back to the [README](../README.md).
