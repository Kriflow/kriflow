# Publishing, Outcomes and retention

## Publishing

A publish connector posts to the outside world, so a publish stage runs only right after a gate
(ADR 0007, no override). The editor refuses to save a workflow that breaks this, and the runner
refuses to execute such a stage too (it fails the stage), which catches a connector that became
publish after the workflow was saved. The gate holds the rule; the connector says what goes out.

Two exceptions. A private post (every `private_when` param set on the stage) needs no gate. And a
workflow's owner may mark a publish stage `unattended: true` to run it with no person at all: it
posts whatever the stages before it made (ADR 0007, amended 2026-12-20). The flag is per stage, so
a second publish stage after it needs its own, and it is never a default.
The same flag on a stage that renders an earlier build (`params.from`) waives the gate the
workflow check otherwise wants between the build and that render.

```yaml
  - gate: post it
    kind: confirm
    ask: Post this?
  - connector: publish
    calls: poster           # a publish connector; its README lists its params
    input: short.mp4        # the newest file of this name any earlier stage left in the run
    params:
      metadata: script.md   # optional: a file whose frontmatter the connector reads
```

`metadata` names a file an earlier stage of the run left (the newest of that name, like `input`);
the core hands its YAML frontmatter to the connector, which decides what to take from it (the
default publish packages take the title and description there over their params, so a daily
workflow posts each video under its own script's title). A missing file is a problem the gate
shows.

The gate before a publish stage carries `publish` in `GET /api/gates` (and MCP `list_gates`,
and the `gate.opened` event): the connector, its `fields` (each a `key`, `label`, `value`,
`editable` flag and optional `hint`, as the connector describes them) and any
`problems` that would stop the post. The gates inbox shows them under the ask, with the editable
ones as fields of the form, and disables "Confirm and post" and "Approve" while there are
problems; the server refuses those answers too (409 naming the problems), so a broken publish
stage is sent back or aborted, never reached. Answering the gate (`POST /api/runs/{id}/decision`,
optionally with `edits`, new values for editable fields by key, and `seen`, the values it showed)
records every field's value in the decision (its `publish` field and `decision.md`), refusing an
edit to a field that is not editable or that would stop the post, and a field that changed since
it was shown (a relative time that resolves differently now),
which the inbox then shows again; the publish stage sends exactly those values. A publish call is attempted at most once per visit to the stage: a call
interrupted by a crash is never repeated, it fails the stage asking you to check the platform.
After the call, `publish.md` (type `publish`, with the fields `sent`, `links`, `status` and the
post or job `id` in its frontmatter, and the fields and links again in its body) lands in the stage's `artifacts/` folder.

Every publish connector is a Connector Package (its own, or one a world added with kind
`publish` on the Connectors page) answering two MCP tools:

- `preview` gets `inputs` (the stage's input file names), `params` (the stage's, less
  `metadata`), `metadata` (the frontmatter of the file `params.metadata` names, else `{}`) and
  `edits` (by field key; apply only those to fields you mark editable), and answers
  `{"fields": [{"key", "label", "value", "editable", "hint"}], "problems": [...]}`. It is called
  when the workflow is saved or checked (its problems refuse the save; a preview that cannot be
  had then is left to the gate, and the Manifest's declared params are checked instead), when
  the gate opens, when it is answered, and before the post; a call that fails at the gate is a
  problem the gate shows. It needs no account: its process starts with whatever Setup there is.
- `publish` gets `fields` (every value as confirmed, by key), `idempotency_key` and
  `input_path`/`input_paths`, posts exactly those values, and answers `url` or `links` (platform
  to URL), and optionally `id`, `status: scheduled`, `failed` (platform to error: listed in
  the artifact, and when nothing was posted the stage fails), `public` (true when the post went
  out for everyone to see, now or at its time; false for a draft or a private or unlisted post)
  and `scheduled_for` (the ISO 8601 time a scheduled post goes live). It may answer a long job
  (`job_id` and `poll`, as any long job) whose last answer carries the same.

### Outcomes

Every six hours the API asks each publish connector a world enables that offers the `outcomes`
Capability for the Outcomes of all of the world's posts: `outcomes(posts)`, each post
`{connector, id, links}` (`id` the post's as its connector answered it, else the record's path),
answered `{post_id: {metric: number}}` for the posts it can read. A connector may claim posts
another made by their links, as a video site's package counting every post linking there.
Metrics a post gets from several
connectors add up. A changed Outcome is written into that `publish.md`, as `outcomes`,
`outcomes_at` and `primary_metric` in the frontmatter (a record from before keeps its `views`
readable until then) and as an `## Outcome` section in the body (replaced each time), because
graphify reads bodies only; each write appends `outcome.recorded`. The publish card shows it, and
the Scorecard ranks each run by each post's Primary Metric: the one the Manifest's
`primary_metric` names, the post's own connector's when it answered. A connector whose Setup is
not done is skipped. Beside the numbers a post may carry `visible` (true when everyone can see it
now) and `visibility_label` (the platform's own word, such as `unlisted`), and the answer a
`_notice` (what it could not read and how to fix it), which the Needs-you page shows. A post its
connector still reports not `visible` a day after it went out is listed there too, in the
connector's label and word, when the connector said it went out `public` or the stage left out a
param its `private_when` names and its run is done; a post `scheduled_for` later is not late yet.
Core decides on the booleans alone and never reads a platform's words.

## Retention

Each world keeps its run binaries (videos, images, anything under `runs/` that is not markdown)
for `retention_days`, 90 by default, 0 for forever: `PATCH /api/worlds/<id>` with
`{"retention_days": n}`, or the world's Settings page. Every six hours, alongside the outcome
write-back, files unchanged for longer are deleted. Markdown is never deleted: each deleted
file's sidecar (written if it had none) gains `deleted` in its frontmatter and a line in its
body, so the graph and the run timeline keep the record, and each deletion appends
`artifact.pruned`. `create_app(upkeep_seconds=...)` sets the interval.

Tests never reach a real service: the fake ConnectorTransport stands in for every MCP server,
and each package's own tests fake the HTTP API it calls.

Back to the [README](../README.md).
