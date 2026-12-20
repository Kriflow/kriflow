# Build Sessions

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
[Skill Packs](learning.md#skill-packs)), not off the skills it loads, so a pack with every skill archived, or one
that ships only shared files and scripts, is readable too. The Bash tripwire knows a readable
folder by its whole name (`v1` is not `v1.1`), lets it be followed by the shell's punctuation
(`cd <folder>; ls`), and refuses a path spelled in the command that leaves one, by `..`, quoted
or not, across a joined line, by a glob that can match `..` (`.?`, `.*`), or through a link such
as a marker. A marker counts only under its pack's name. It reads the command's text only: a write into a
pinned install, or a path a variable or a script puts together, is the sandbox's to deny, and
it does. The prompt also carries generated lines about each pinned pack: where it is, and which of
the connectors lent to the stage fills which of the pack's requests, or which the session fills
itself (the World's request table, [Skill Packs](learning.md#skill-packs)); a World with no pin gets none. The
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
`~/.claude`; in Docker `/root/.claude`, outside the data directory), where every session's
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
- The session's shell has what the image has: `node` with `npm`, `npx` and `pnpm`, `bun` and
  `bunx`, `python3` and `uv`, `git`, `rg`, and `ffmpeg` with `ffprobe` (Debian's build: libx264, aac and the usual
  filters). A script's Python dependencies come with `uv run --with <name> script.py`, or from
  the script's own inline `# /// script` list, into a uv cache the sessions keep to themselves
  (`<data dir>/sandbox/cache/uv-builds`); as with npm, the package index is reachable only when
  the package's `permissions.network` names it (`pypi.org`, `files.pythonhosted.org`).
  `bun install` writes to a Bun cache the sessions keep to themselves too
  (`<data dir>/sandbox/cache/bun-builds`, `BUN_INSTALL_CACHE_DIR`), writable as the npm cache is;
  `registry.npmjs.org` in `permissions.network` lets it download.
- In Docker the session's Claude CLI runs in the `sandbox` service (`KRIFLOW_SANDBOX_CLI`, see [Deployment](deployment.md#deployment)), where its sandbox can start; the api container cannot start one.

Tests drive the builder with the scripted CLI (`apps/api/tests/test_build_session_http.py` with
the fixture package, `test_build_http.py` with a default package).

Back to the [README](../README.md).
