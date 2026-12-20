# The connector sandbox

## The connector sandbox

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
  runtimes it needs stay readable: Python, uv, Node, Bun and the folders on its PATH.
- Network: only the hosts `permissions.network` names and those of its Services' URLs, through
  the sandbox's proxy, which also decides localhost and private addresses (a Service on
  `localhost:8881` is reached through it when the Setting names it). `localhost` alone in
  `network` lets it bind and reach its own loopback servers, as Remotion's server and the browser
  rendering it. A Node command reaches the network through the proxy too, which Node does
  only from 22.21 (`NODE_USE_ENV_PROXY`): the sandbox refuses to start a command whose PATH
  holds an older Node, which would fail every download with `ENOTFOUND`. Bun reads the proxy
  from `HTTPS_PROXY` as it is. A remote approver's
  listener also reaches Kriflow's `/mcp/remote_approvals` (at
  `KRIFLOW_INTERNAL_URL`, else `KRIFLOW_BASE_URL`).
- GPU: with `permissions.gpu`, on Linux, the GPU device files where the sandbox starts
  (`/dev/nvidia*`, `/dev/dri/renderD*` and `card*`, those there are) bound into its sandbox, and
  with them Unix sockets, which Chrome for Testing opens and the sandbox otherwise refuses. No process, granted or not,
  can reach the sandbox runner's socket: its folder is denied like the data directory. See [GPU renders under Deployment](deployment.md#deployment) for giving the `sandbox` service the GPU.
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

Back to the [README](../README.md).
