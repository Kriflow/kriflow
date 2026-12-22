# Deployment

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
Node with `npm` and `npx`, Bun with `bunx` (a pinned release, its sha256 checked at build), and
nothing a single package needs (ADR 0026): a package's install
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
   KRIFLOW_SANDBOX_MEMORY=48g                # optional: the sandbox's memory ceiling, see below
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
  changes stored data, see [Backups](#deployment)), and each package's compose command. Safe at any time, with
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
- The `sandbox` service has a memory ceiling, swap included (`mem_limit` and `memswap_limit`):
  a job that runs away (a render whose workers grow) is killed by the kernel inside that
  container, the stage failing, instead of the whole host swapping until it stops answering, as
  it did twice on 2026-12-21. `tools/deploy.py` sets it to three quarters of the host's RAM
  (`/proc/meminfo`) unless `KRIFLOW_SANDBOX_MEMORY` is in `.env` or the environment (`48g`,
  `12000m`; `0` for none), so an existing install gets it on its next deploy with no `.env`
  change. A plain `docker compose up` reads only `.env`, and without the variable starts the
  sandbox with no ceiling, as before: set it in `.env` on a host deployed by hand. On Docker
  Desktop the VM's own memory is the ceiling.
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
- The connector sandbox (see [The connector sandbox](sandbox.md#the-connector-sandbox)) and a Build Session's Bash sandbox with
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
  `KRIFLOW_SANDBOX_APPARMOR=swarmify-sandbox` in `.env` (see [The connector sandbox](sandbox.md#the-connector-sandbox)).
- A Template is uploaded on its world's Assets page as a zip, so nothing needs copying into the
  container for it.
- GPU renders: in Docker a render's browser draws 3D in software unless the `sandbox` service has
  the host's GPU; on one test host (an RTX 2070 Super) a 3D scene rendered at 0.33 frames a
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
- Once, on the deploy that brings reuse (Disposable Runs, ADR 0038), key the last 30 days of
  runs into each world's Result Store by hand: `docker compose exec -T -e KRIFLOW_API_TOKEN api
  kriflow-backfill` (`--days N` for another window). It keys finished stages whose files still
  exist and keeps their gates' answers as Standing Answers, never changes a run and is safe to
  run again. It runs in the api in the background: the command polls it, shows progress and
  prints the summary when it is done. Stopped early, run it again to follow the same job;
  `GET /api/results/backfill` reads it too.
- Sign-in works natively too: `KRIFLOW_PASSWORD=... uv run uvicorn --factory
  kriflow_api.main:create_app --host 0.0.0.0` puts the Mac on the LAN behind the same sign-in
  page. With no password set or stored there is no sign-in, which is right only on `127.0.0.1`.
  For access from outside the house use Tailscale (see [Sign-in](sign-in.md#sign-in)) rather than opening the port.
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
  network `swarmify` (the speech package's compose file, and other packages' Services, join it), the speech
  project `swarmify-speech` and its `swarmify_speech-models` volume, the socket folder
  `/run/swarmify`, the AppArmor profile `swarmify-sandbox`.
- Stored files and records: `swarmify.db`, `dbos.sqlite`, `vapid.json`, each installed
  version's `.swarmify-install.json`, the backup prefix `swarmify-data-backup-` (keep 3 counts by
  it) and the backup tool's defaults.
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
  beside `kriflow-connector.toml`: installed versions, and programs built against them, read the old names.
- The web's `swarmify.*` browser keys, copied to `kriflow.*` and left in place for a rollback.

Kept for now, until a later release removes them (at least 30 days and two deploys after an
install moved to the new names, and only once the api's startup line "Read old settings: ..." no longer appears):

- Every operator setting under its old name: `KRIFLOW_<X>` is read first, then `SWARMIFY_<X>`,
  in the api and in `compose.yaml` (`${KRIFLOW_<X>:-${SWARMIFY_<X>:-default}}`). An `.env` may
  switch one key at a time; the new name wins. The bind address, port and AppArmor setting are
  read by compose alone, so the startup line cannot name them: check `.env` for `SWARMIFY_`.
- The commands `swarmify-mcp`, `swarmify-eval`, `swarmify-drain` and `swarmify-graph-writer`
  beside their `kriflow-*` names; `tools/deploy.py` drains with `swarmify-drain` until then.
- The data dir default: `~/.kriflow`, or `~/.swarmify` while only that one exists.
- The two sign-in help lines naming `SWARMIFY_PASSWORD` in parentheses.

Back to the [README](../README.md).
