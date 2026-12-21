-- Disposable Runs, reuse (kriflow#697, ADR 0038): a stage of a `reuse: true` workflow whose
-- Result Key already had a Stage Result is `done` with this marker, JSON {run_id, stage_id,
-- stage_name, stage_index, key, made_at, saved_usd}: the run and stage that made it. NULL for
-- every stage that was made, and for every stage of a workflow that does not opt in.
ALTER TABLE run_stages ADD COLUMN reused_from TEXT;
