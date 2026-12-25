# Connectors and Connector Packages

## Connectors

A connector is an MCP server (a command line or an http(s) URL), the credential names it needs,
its kind (tool, stage or publish) and the stage types allowed to use it (swarm, connector). A
publish connector is only ever allowed in connector stages, and the editor makes it follow a gate.
Every world starts with the default packages, `connectors/python_script` and the Default List's
(see [Default packages](#default-packages)), and a world adds its own (any MCP server) on the Connectors page.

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

A connector's keys are Credentials of its package's Setup (see [Connector Packages](#connector-packages)), stored in
`<data dir>/setup.json` with mode 600; the app refuses to read it when group or others can.
Values never enter the database, a run, a workflow or an API response. A command connector gets
exactly its own values as its process environment, merged over the MCP SDK's safe defaults (PATH,
USER, SHELL, TERM, LOGNAME), and runs in the connector sandbox (see [The connector sandbox](sandbox.md#the-connector-sandbox)); a URL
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
`assets_path` (the world's assets folder, see [Assets](library.md#assets), for the connector to read) and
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
for `npm` and `bun`) and the hosts `permissions.install_network` adds. A package of this repository shares
uv's, npm's and Bun's caches; any other starts with empty ones, so it cannot plant a poisoned download
for the next install. A Bun package installs with `install = ["bun", "install", "--frozen-lockfile"]`
beside its `bun.lock`, and its `command` names `bun` (`["bun", "server.ts"]`): Bun is in the
image (the version `mise.toml` pins, its checksum checked at build), and natively the one on
PATH, as Node is. Its shared cache is `BUN_INSTALL_CACHE_DIR` (`/data/sandbox/cache/bun` in
Docker), else `~/.bun/install/cache`. An invalid Manifest is refused with a 422 naming the field (`config[1].options: ...`); a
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
its tag, from its folder, trusted as the core's own (no permission review) and sharing uv's,
npm's and Bun's caches; a version already installed is never fetched, so a start with every listed version
installed makes no network call. Moving a default to a new release is a one-line change of its
`ref` in a core pull request; an install never upgrades a package by itself.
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
runtime = "uv"                    # uv | npm | bun | container
command = ["uv", "run", "server.py"]   # how to start its MCP server; or url = "https://..."
install = ["uv", "sync"]          # optional, run in the installed folder
health = "echo_health"            # optional tool answering {"checks": [...]}
preflight = "echo_ready"          # contract 5, optional: answers as health, called at run start

capabilities = ["check"]          # publish | outcomes | build_session | check | remote_approvals | templates
# primary_metric = "views"        # with the outcomes capability

[params]                          # a JSON Schema of a stage's params, with descriptions
type = "object"
additionalProperties = false
properties.loud = { type = "boolean", description = "Say it louder" }

[[inputs]]                        # and [[outputs]]: what it reads and makes
description = "the line to say"
media_type = "text/markdown"      # a media type, as audio/wav or video/*
# also = ["echo.json"]            # an output only: files its tool leaves beside the stage's output,
                                  # which a later stage may name as inputs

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

[cache]                           # contract 5 (ADR 0038): reusing its tools' results
echo = "pure"                     # per tool: "pure" (its result may be Reused) or "never", the default
echo_post = "never"
reads = ["soundlib"]              # world asset folders its pure tools read; fingerprints join the key
settings = ["endpoint"]           # non-secret [[config]] keys that change output; values join the key
epoch = "0.9.0"                   # keys use this version: results equal what 0.9.0 made
session_epoch = "0.9.0"           # a build package's Build Session key, else as epoch (or version)
effect = ["echo_post"]            # tools with an outward effect: never Reused, never pure
paid = ["echo"]                   # tools that spend money: their results are kept 90 days
```

A `pure` tool writes only into its stage's folder (its output, sidecar, `also` files and any
working files there, which the Result Store records whole), nothing to Owned Folders, world
assets or other stages, and reads world assets only from `reads`; a tool that cannot keep that
is `never`. A package's tests check it with
`kriflow_connectors.cache.pure_writes(world, output_path, call)`, which answers every file of the
world the call wrote, changed or removed outside its stage's folder. `kriflow_connectors.cache` also reads the rest for the core: `policy`,
`key_identity`, `session_identity`, `effect`, `paid`, `reads`, `settings` and `preflight`.
Below contract 5 every tool is `never` and keys use the version.

The full fixture is `packages/connectors/tests/fixtures/packages/echo`, and every rule has an
invalid fixture beside it in `fixtures/manifests`.

#### Package contracts

A Package Contract is everything a package relies on from the core: the Manifest schema, the
tools the core calls and the answers it reads, and what a package's process is given. Kriflow
runs a range of contracts, oldest to newest (`OLDEST_CONTRACT` and `NEWEST_CONTRACT` in
`kriflow_connectors/packages.py`). A Manifest's `contract` is checked before anything else of
it, so a package outside the range is refused for that, not for a field this Kriflow does not
know yet: "{name} {version} needs package contract {N}, and this Kriflow runs contracts 1 to 5.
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
| 4 | 2026-12-20 | An `[[outputs]]` entry may say `also = [...]`: the files its tool leaves beside the stage's output, which the workflow check counts as made by that stage, so a later stage may name them as inputs. |
| 5 | 2026-12-21 | The Manifest may declare `[cache]` (each tool `pure` or `never`, `reads`, `settings`, `epoch`, `session_epoch`, `effect`, `paid`) and `preflight`, for reusing stage results (ADR 0038). Below 5 every tool is `never`. |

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
the Python MCP SDK. Signing in again clears it. Tokens are never logged. A connector stage that
meets either, or a required value left empty, waits at a `setup` gate until the sign-in or Setup
is saved, then runs again by itself (see [Gates](runs.md#gates)); the Connectors service raises
`NeedsSetup`, a `ConnectorError`, for it.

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
- [`python_script`](../connectors/python_script/README.md): runs one of the world's Python scripts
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

Back to the [README](../README.md).
