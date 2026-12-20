# Developing Kriflow

## Setup

1. Install [mise](https://mise.jdx.dev): `brew install mise`, then activate it in your shell
   (`echo 'eval "$(mise activate zsh)"' >> ~/.zshrc`). mise installs the pinned Python, Node, uv,
   pnpm and Bun from `mise.toml`; nothing else is needed globally.
2. `mise install` installs the toolchains.
3. `mise run install` installs Python and web dependencies (the connector sandbox's launcher
   among them) and Playwright's Chromium.
4. On Linux, install bubblewrap, socat and ripgrep for the connector sandbox
   (`apt install bubblewrap socat ripgrep`); Ubuntu 23.10 and later also need
   `sudo tools/allow-bwrap-userns.sh` (see [The connector sandbox](sandbox.md#the-connector-sandbox)). macOS has what it needs.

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
| `uv run kriflow-eval` | the baseline against swarm eval, against the running API with the real model (see [Eval](eval.md#eval-baseline-against-swarm)) |
| `uv run kriflow-mcp` | the Kriflow MCP server over stdio (`claude mcp add kriflow -- uv run kriflow-mcp`); over HTTP it is `/mcp` with an API token (see [Sign-in](sign-in.md#sign-in)) |

Data lives in `KRIFLOW_DATA_DIR` (default `~/.kriflow`, or an existing `~/.swarmify` while
`~/.kriflow` does not exist): `swarmify.db`, the DBOS system database
`dbos.sqlite`, and one folder per world under `worlds/<id>/`. The API streams every world's events at `GET /api/worlds/<id>/events` (SSE,
`?since=<seq>` starts after the `X-Event-Seq` every `/api` GET carries, the log position its
snapshot reflects, so a page loses nothing between its load and its subscribe; `Last-Event-ID`
resumes; with neither it starts at the head, and `?since=0` replays the whole log; every stream opens with an id-only frame naming the seq it starts after, so a
reconnect before the first event still resumes; `GET /api/events` takes the same for every world); the MCP server writes to the same database, so its actions show up there.

Back to the [README](../README.md).
