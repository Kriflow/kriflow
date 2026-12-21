-- Disposable Runs, the Result Store's sweep (kriflow#701, ADR 0038): how many GB a world's Result
-- Store may hold before the nightly sweep drops its least recently used unlinked, unpaid results.
ALTER TABLE worlds ADD COLUMN result_store_gb INTEGER NOT NULL DEFAULT 50;
