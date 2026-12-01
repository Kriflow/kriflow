-- Issue 656: a run whose publish stage succeeded publishes its Entry, a private upload too.
-- Before the fix a private upload left the Entry in its working status, which 0073 then sent
-- back to its queue, so a pickup would make it again. An Entry no run holds, whose last holding
-- run ended with a publish call that went through (its call is done and its publish artifact
-- recorded), moves to its list's published status with the post's links and whether it went out
-- for everyone in `posted`. An Entry already published, done or rejected stays where it is, as
-- does one in a list without a published status. Each move is an entry.changed event.

-- The connectors context owns this table; a database without that context (a runs-only test
-- database) has no post to find.
CREATE TABLE IF NOT EXISTS connector_calls (
  idempotency_key TEXT PRIMARY KEY, world_id TEXT, run_id TEXT, connector TEXT, status TEXT,
  response TEXT
);

CREATE TEMP TABLE posts AS
SELECT e.world_id, e.list, e.key, e.status AS was, l.published AS went, c.run_id, c.connector,
       c.response
FROM list_entries e
JOIN world_lists l ON l.world_id = e.world_id AND l.name = e.list
JOIN runs r ON r.id = json_extract(e.runs, '$[#-1]')
JOIN connector_calls c ON c.run_id = r.id AND c.status = 'done'
WHERE l.published IS NOT NULL AND e.claimed_by IS NULL
  AND r.status IN ('done', 'failed', 'aborted')
  AND e.status != l.published
  AND e.status NOT IN (SELECT value FROM json_each(l.done) UNION SELECT value FROM json_each(l.rejected))
  AND EXISTS (SELECT 1 FROM events v WHERE v.run_id = c.run_id AND v.type = 'artifact.created'
              AND json_extract(v.payload, '$.type') = 'publish'
              AND json_extract(v.payload, '$.stage_id') = c.idempotency_key);

-- Each post's links by platform, as publish.result reads them: `links`, else `url` under the
-- connector's name.
CREATE TEMP TABLE posted AS
SELECT p.world_id, p.list, p.key, j.key AS platform, j.value AS url, p.response
FROM posts p, json_each(p.response, '$.links') j
WHERE json_type(p.response, '$.links') = 'object'
UNION ALL
SELECT p.world_id, p.list, p.key, p.connector, json_extract(p.response, '$.url'), p.response
FROM posts p
WHERE json_type(p.response, '$.links') IS NOT 'object' AND json_extract(p.response, '$.url') IS NOT NULL;

UPDATE list_entries SET
  status = (SELECT p.went FROM posts p WHERE p.world_id = list_entries.world_id
            AND p.list = list_entries.list AND p.key = list_entries.key LIMIT 1),
  working = NULL,
  fields = json_set(fields, '$.posted', (
    SELECT json_object(
      'links', json_group_object(k.platform, k.url),
      'public', json_group_object(k.platform, CASE json_type(k.response, '$.public')
        WHEN 'true' THEN json('true') WHEN 'false' THEN json('false') END))
    FROM posted k WHERE k.world_id = list_entries.world_id AND k.list = list_entries.list
      AND k.key = list_entries.key)),
  updated_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
WHERE EXISTS (SELECT 1 FROM posts p WHERE p.world_id = list_entries.world_id
              AND p.list = list_entries.list AND p.key = list_entries.key);

INSERT INTO events (id, world_id, run_id, ts, type, payload)
SELECT 'evt_' || upper(hex(randomblob(13))), m.world_id, NULL,
  strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'), 'entry.changed',
  json_object('list', m.list, 'key', m.key, 'from', m.was, 'to', m.went,
    'fields', json_object('posted', json(json_extract(e.fields, '$.posted'))), 'by', 'kriflow',
    'note', 'run ' || m.run_id || ' posted it, so it is ' || m.went
      || ' (issue 656: a private upload was not moved before)')
FROM (SELECT DISTINCT world_id, list, key, was, went, run_id FROM posts) m
JOIN list_entries e ON e.world_id = m.world_id AND e.list = m.list AND e.key = m.key;

DROP TABLE posts;
DROP TABLE posted;
