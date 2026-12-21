-- Disposable Runs, Standing Answers at gates (kriflow#699, ADR 0038): a gate answer a run did
-- not ask a person for, JSON. A Standing Answer's: {standing_answer, run_id, stage_id, by, at},
-- the earlier answer it replays; a confirm gate that answered itself: {auto: "nothing to
-- spend"}. NULL for every answer a person or an agent gave in the run.
ALTER TABLE gate_decisions ADD COLUMN reused_from TEXT;
