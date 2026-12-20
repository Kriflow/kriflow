# Kriflow

Kriflow runs a swarm of Claude Code agents on gated workflows you define, and gives each
project (a World) one shared memory graph that every run reads and adds to. You write a workflow
once (research, draft, review, render, publish) and Kriflow runs it on demand or on a schedule,
stops at the gates where a person approves, picks or sends work back, and keeps every artifact,
decision and cost on disk. Use it for research briefs with cited sources, drafts you approve
before they go out, scheduled monitors that return a typed list of what changed, or a weekly
short video. It is for one operator self-hosting on a Mac or a Linux box with a Claude
subscription; what a workflow can make comes from the Connector Packages a World enables, not
from Kriflow itself.

![A run waiting at a gate: the video to review, the budget spent so far and the stage rail](docs/screenshots/run-page/at-a-gate.png)

Kriflow was called Swarmify until November 2026; some stored names keep the old one on purpose
(see [Names kept from Swarmify](docs/deployment.md#names-kept-from-swarmify)).

## Quick start

You need [mise](https://mise.jdx.dev) (`brew install mise`, then activate it in your shell) and
Claude Code logged in on the machine, since agent sessions run on your Claude subscription.

```sh
git clone https://github.com/Kriflow/kriflow && cd kriflow
mise install          # pinned Python, Node, uv, pnpm and Bun from mise.toml
mise run install      # Python and web dependencies, Playwright's Chromium
mise run dev          # API on :8000, web on http://localhost:5173
```

On Linux the connector sandbox also needs `apt install bubblewrap socat ripgrep` (and on Ubuntu
23.10 or later `sudo tools/allow-bwrap-userns.sh` once). Details: [Developing Kriflow](docs/development.md).

To look around with no model and no spend, build the skin and serve a seeded demo world:

```sh
mise x -- pnpm --filter web build
uv run python tools/demo.py       # http://localhost:8000
```

To run it for real on a host (Docker, any device on your network, sign-in):

```sh
claude setup-token                # prints a token for your subscription
printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\nKRIFLOW_PASSWORD=%s\n' '<token>' '<a long password>' > .env
chmod 600 .env
docker compose up -d --build      # then open http://<host>:8000 and sign in
```

The full `.env` reference, updates, backups and GPU renders are in [Deployment](docs/deployment.md).

## Key ideas

- **World**: a project with its own folder, settings, budget, assets, skills and memory graph.
- **Workflow**: YAML saved into a World, versioned on every save. Its stages are one of four
  types: `swarm` (agents work a goal), `gate` (a person decides), `connector` (calls a tool, such
  as a renderer or a publisher) and `workflow` (runs another workflow as a child run).
- **Run**: one execution of a pinned workflow version. It survives restarts, spends against a
  Budget and can be paused, forked from any finished stage or aborted.
- **Gate**: `pick`, `approve` (or send back with a note) or `confirm`. Anything that posts to the
  outside world must come right after a gate.
- **Cast**: the agents of a swarm stage: a planner seeds a whiteboard of tasks, workers claim
  them, and a judge decides when the stage is done.
- **Graph**: each World's memory, built by graphify from its files; agents query it first.
- **Connector Package**: an MCP server with a Manifest, installed once and enabled per World. It
  runs in an OS sandbox with only the network, folders and credentials it declares.
- **Retro**: every run ends by proposing at most one skill change, which you approve or reject.

## Index of files

| Path | What lives there |
|---|---|
| [`apps/api`](apps/api) | FastAPI composition root, the runner and the `kriflow-mcp` MCP server |
| [`apps/web`](apps/web) | React skin (Vite) with a typed client generated from the OpenAPI schema |
| [`packages/kernel`](packages/kernel) | Shared kernel: ids, the event log, SQLite access, migrations. The only package others import |
| [`packages/worlds`](packages/worlds) | Worlds, their settings, assets and sprite packs |
| [`packages/workflows`](packages/workflows) | Workflow YAML, versions, the save-time check, schedules, starters |
| [`packages/runs`](packages/runs) | The run state machine, gates, budgets, child runs, the Notifier port |
| [`packages/swarm`](packages/swarm) | Agent sessions on the Claude Agent SDK, the whiteboard, planner and judge |
| [`packages/memory`](packages/memory) | Notes and artifacts as files, the graph index and the GraphWriter |
| [`packages/connectors`](packages/connectors) | Connector Packages, the MCP transport, the connector sandbox |
| [`packages/learning`](packages/learning) | Retro, skills, Skill Packs, scorecard and the eval harness |
| [`packages/notifications`](packages/notifications) | Slack and Web Push adapters of the Notifier port |
| [`connectors/python_script`](connectors/python_script) | The core's own Connector Package; the rest live in [Kriflow/packages](https://github.com/Kriflow/packages) |
| [`tests/e2e`](tests/e2e) | Playwright tests against the real API, phone width included |
| [`tools`](tools) | Deploy, backup, GPU compose and VAPID key scripts, import-boundary checks, the demo server |
| [`docker`](docker) | Caddyfile, the sandbox's seccomp profile and container helpers |
| [`docs`](docs) | The detailed docs below, screenshots and design passes |
| [`design`](design) | UI mockup and progress screenshots |
| [`patches`](patches) | pnpm patch for Anthropic's sandbox-runtime |
| [`compose.yaml`](compose.yaml), [`Dockerfile`](Dockerfile) | The Docker deployment: `web`, `api`, `graph-writer`, `sandbox` |
| [`mise.toml`](mise.toml) | Pinned toolchains and the `install`, `dev`, `lint`, `test`, `e2e` tasks |
| [`pyproject.toml`](pyproject.toml), [`package.json`](package.json) | The uv and pnpm workspaces |
| [`CLAUDE.md`](CLAUDE.md), [`CONTEXT.md`](CONTEXT.md) | Notes for coding agents working on this repo |

## Docs

- [Developing Kriflow](docs/development.md): setup, mise tasks, the data directory and event streams
- [Workflows](docs/workflows.md): the YAML, the save-time rules, the editor, schedules
- [Runs, budgets and gates](docs/runs.md): the run page, Budget and baseline, child runs and fan-out, gates
- [Agents, whiteboard and graph](docs/agents.md): the Cast, models, tools, planner and judge, sprite packs
- [Connectors and Connector Packages](docs/connectors.md): the Manifest, installing, contracts, OAuth, default packages, Owned Folders and Templates
- [The connector sandbox](docs/sandbox.md): what a connector process may read, write and reach, and Resources
- [Build Sessions](docs/build-sessions.md): how code is written and run for a stage
- [Publishing, Outcomes and retention](docs/publishing.md)
- [Library, pins, forks, promotes and assets](docs/library.md)
- [Learning: retro, skills, Skill Packs and scorecard](docs/learning.md)
- [Notifications](docs/notifications.md): Slack and push
- [Sign-in and remote access](docs/sign-in.md): password, API tokens, Tailscale
- [Deployment](docs/deployment.md): Docker, updates, backups, GPU renders, names kept from Swarmify
- [Eval: baseline against swarm](docs/eval.md)
- [Architecture and layout](docs/architecture.md): bounded contexts, ports, migrations
- [Issue tracker conventions](docs/agents/issue-tracker.md)

## License

Kriflow is licensed under the GNU Affero General Public License 3.0 (`AGPL-3.0-only`, see
[`LICENSE`](LICENSE)): use, change and self-host it freely, and if you run a modified Kriflow as
a network service, publish your changes under the same license.

A Connector Package is a separate program that talks to Kriflow over MCP, so it is a separate
work under its own license. Connector authors choose that license themselves and may publish
their packages under MIT or any other license.
