# Eval: baseline against swarm

## Eval: baseline against swarm

The swarm evidence eval (ADR 0020): for which kinds of task does a swarm earn its cost over one
agent? `kriflow-eval` runs fixed tasks (in `kriflow_learning.evals`), each naming the starter
workflow it exercises: research briefs (heat pumps in cold climates), drafts (a beginner's guide
to composting), typed lists from the scheduled monitor (AI regulation) and the weekly short (home
espresso). The first three are the task kinds, 8 tasks each; one eval runs one kind, each task k
times on the baseline arm (one agent a swarm stage) and k times on the swarm arm (3 agents a
stage), following Anthropic's agent evaluation guidance. It is separate from the test suite and
spends real model time, so it runs only when you ask:

```sh
mise run dev:api                                      # the API with the real model, in one shell
uv run kriflow-eval --kind research-briefs           # 8 tasks, 2 trials an arm; prints the verdict
uv run kriflow-eval --kind typed-lists --tasks 2 --k 1   # a smoke run
```

`--kind` is `research-briefs`, `long-form-writing` or `typed-lists`.

Options: `--api` (default `KRIFLOW_BASE_URL` or `http://localhost:8000`, signing in with
`KRIFLOW_PASSWORD` when set), `--budget` (USD a trial, default 5, since the swarm's research stage alone
spends about 3), `--timeout` (seconds a trial, default 2700) and `--clean` (delete the trial
worlds afterwards).

- Fresh world per trial: each trial creates its own world (`Eval <task> <arm> <n>`), saves the
  eval workflow there and starts one run, `{"agents": 1}` for the baseline arm and `{"agents": 3}`
  for the swarm, so the arms differ only in their workers a stage. The eval
  workflow is the task's starter on the task's topic with no gate, schedule, render or publish,
  so a trial never posts anything and never waits on you.
- Outputs are graded, not the path, and each must name the task's topic: one of its topic words
  or listed synonyms, matched by word stem (so "biking" names "bike"). A research brief's
  `brief.md` must be 250 to 1000 words citing at least 3 distinct links; a draft needs
  `outline.md` and a `draft.md` of 500 to 1200 words; a monitor's typed list must project 3 to 10
  `finding-*.md` items, each with a source link; the weekly short's `ideas.md` must rank at least
  5 ideas as a numbered list and its `script.md` be 60 to 200 words. A trial is accepted when its
  run is done and every check passed. A retro proposal is rejected so the run can end; a spent
  budget or the timeout aborts the trial, which then fails.
- A blind pairwise judge then decides quality, since both arms usually pass every check: after
  each pair of trials (the same task and trial number on each arm) the harness calls
  `POST /api/evals/judge` (`{"task_id", "index", "baseline": {"world_id", "run_id"}, "swarm":
  {...}}`), and one judge session sees what each side's workflow left (the brief, the outline
and draft, every finding, or the ideas and script) as A and B, arm
  labels removed and the order shuffled per task (seeded by the task id, so it is the same every
  run). It answers A, B or tie with a reason; a pair it fails to judge is left undecided.
- The report gives, per arm, first-try acceptance, pass at k (any of a task's k trials passed)
  and pass to the k (all k passed), averaged over tasks, the mean estimated cost a trial, the mean
  time to an accepted output (the Retro stage left out), and the judge's wins, losses and ties
  with the cost a win (the arm's whole cost over its wins). A kind is a swarm win only past a bar
  fixed in advance: the judge prefers the swarm in more than 60% of the decided pairs (ties left
  out), that share is significant (one-sided sign test, p under 0.05), and the swarm's cost a win
  is at most 3 times the baseline's. The verdict sentence says so with the wins, p, the cost a
  win, acceptance, time and cost a trial.
- `POST /api/evals` (`{"k", "kind", "trials", "judgements"}`) summarizes and stores the report as `report.md` (type
  `eval`, the whole report in its frontmatter, tables in its body) in the `Evals` world, made on
  the first report, so it shows in that world's Library and graph. `GET /api/evals` lists the
  reports newest first; the web skin shows them at `/evals`, linked from the worlds page, with
  each kind's newest verdict first, then every report with the judge's picks and reasons, and each trial linking to its run.

Tests drive the harness against the real app with the scripted CLI behind the Agent SDK, so the
suite checks the whole loop with no model.

Back to the [README](../README.md).
