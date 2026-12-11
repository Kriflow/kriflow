# Learning: retro, skills, Skill Packs and scorecard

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
  both ([Skill Packs](#skill-packs)). The cast page lists them; a world skill's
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
  but reads the pinned pack's folder and runs its scripts ([Build Sessions](build-sessions.md#build-sessions)), read-only.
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

Back to the [README](../README.md).
