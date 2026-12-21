-- Run Again (kriflow#703, ADR 0038): the run this one runs again, JSON {run_id, name,
-- workflow_version, fresh, at, by}, `fresh` the stage it made fresh (a Make again salt on its
-- key) or null. NULL for every run that is not a Run Again.
ALTER TABLE runs ADD COLUMN again_from TEXT;
