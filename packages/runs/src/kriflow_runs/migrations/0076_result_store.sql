-- Disposable Runs, record only (kriflow#694, ADR 0038): each world's Result Store and Standing
-- Answers. A Stage Result is what one finished stage made, keyed by its Result Key: its files as
-- {path in the stage folder: {blob, size, raw}} (blobs at worlds/<world>/results/blobs/<sha256>),
-- the hash of that map, who made it and the key's input JSON, scrubbed, for "why did this miss?".
CREATE TABLE stage_results (
    world_id TEXT NOT NULL,
    key TEXT NOT NULL,
    stage_type TEXT NOT NULL,
    package TEXT,
    version TEXT,
    files TEXT NOT NULL,
    result_hash TEXT NOT NULL,
    run_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    spend_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    key_input TEXT NOT NULL,
    PRIMARY KEY (world_id, key)
);

-- A person's answer to a gate, bound to the gate's key and Content Hash; the latest wins.
CREATE TABLE standing_answers (
    id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL,
    gate_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    answer TEXT NOT NULL,
    by TEXT,
    at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    stage_id TEXT NOT NULL
);
CREATE INDEX standing_answers_gate ON standing_answers (world_id, gate_key, at);

-- A large file's hash remembered by (path, size, mtime), so a render is hashed once.
CREATE TABLE blob_hashes (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL
);
