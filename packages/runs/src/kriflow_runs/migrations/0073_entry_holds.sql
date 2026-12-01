-- A failed or aborted run releases its List Entries (issue 652, ADR 0036). A working status
-- ("making") shows only while a live run holds the Entry: `list_entries.working` is what the
-- holding run shows, cleared with the hold. A list names its working statuses, where a failing
-- Entry parks and after how many failed runs. A fan-out Item counts the reruns it made by itself.
ALTER TABLE world_lists ADD COLUMN working TEXT NOT NULL DEFAULT '[]';
ALTER TABLE world_lists ADD COLUMN parked TEXT;
ALTER TABLE world_lists ADD COLUMN max_failures INTEGER NOT NULL DEFAULT 2;
ALTER TABLE list_entries ADD COLUMN working TEXT;
ALTER TABLE fanout_items ADD COLUMN retries INTEGER NOT NULL DEFAULT 0;
-- A release reads the fields a run's agents set from its events.
CREATE INDEX IF NOT EXISTS events_run_type ON events (run_id, type);

-- A list's working statuses: each status a from_list stage of the world named as `on_start`,
-- unless the list keeps Entries there (done, rejected, review, published).
CREATE TEMP TABLE starts AS
SELECT DISTINCT r.world_id, json_extract(s.config, '$.from_list.list') AS name,
       json_extract(s.config, '$.from_list.on_start') AS status
FROM run_stages s JOIN runs r ON r.id = s.run_id
WHERE json_extract(s.config, '$.from_list.list') IS NOT NULL;

UPDATE world_lists SET working = (
  SELECT json_group_array(t.status) FROM starts t
  WHERE t.world_id = world_lists.world_id AND t.name = world_lists.name AND t.status IN
    (SELECT value FROM json_each(world_lists.statuses))
  AND t.status NOT IN (SELECT value FROM json_each(world_lists.done)
    UNION SELECT value FROM json_each(world_lists.rejected)
    UNION SELECT value FROM json_each(world_lists.review)
    UNION SELECT coalesce(world_lists.published, ''))
)
WHERE EXISTS (SELECT 1 FROM starts t WHERE t.world_id = world_lists.world_id
              AND t.name = world_lists.name AND t.status IS NOT NULL);
UPDATE world_lists SET working = '[]' WHERE working IS NULL;

-- A list a fan-out works gets a parked status; one that declares `parked` parks there.
UPDATE world_lists SET statuses = json_insert(statuses, '$[#]', 'parked')
WHERE EXISTS (SELECT 1 FROM starts t WHERE t.world_id = world_lists.world_id
              AND t.name = world_lists.name)
  AND 'parked' NOT IN (SELECT value FROM json_each(statuses));
UPDATE world_lists SET parked = 'parked'
WHERE 'parked' IN (SELECT value FROM json_each(statuses))
  AND 'parked' NOT IN (SELECT value FROM json_each(working));

-- An Entry stored in a working status goes back to the status it was in before its last move
-- there (the list's first other status when none is on record); a live run holding it shows
-- the working status instead. The move is an event, as every change of an Entry is.
CREATE TEMP TABLE stuck AS
SELECT e.world_id, e.list, e.key, e.status AS was,
  coalesce(
    (SELECT json_extract(v.payload, '$.from') FROM events v
     WHERE v.world_id = e.world_id AND v.type = 'entry.changed'
       AND json_extract(v.payload, '$.list') = e.list
       AND json_extract(v.payload, '$.key') = e.key
       AND json_extract(v.payload, '$.to') = e.status
       AND json_extract(v.payload, '$.from') IN (SELECT value FROM json_each(l.statuses))
       AND json_extract(v.payload, '$.from') NOT IN (SELECT value FROM json_each(l.working))
     ORDER BY v.seq DESC LIMIT 1),
    (SELECT value FROM json_each(l.statuses)
     WHERE value NOT IN (SELECT value FROM json_each(l.working)) ORDER BY key LIMIT 1)
  ) AS back,
  EXISTS (SELECT 1 FROM runs r WHERE r.id = e.claimed_by
          AND r.status NOT IN ('done', 'failed', 'aborted')) AS live
FROM list_entries e JOIN world_lists l ON l.world_id = e.world_id AND l.name = e.list
WHERE e.status IN (SELECT value FROM json_each(l.working));

INSERT INTO events (id, world_id, run_id, ts, type, payload)
SELECT 'evt_' || upper(hex(randomblob(13))), world_id, NULL,
  strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'), 'entry.changed',
  CASE WHEN live THEN json_object('list', list, 'key', key, 'by', 'kriflow', 'note',
    'keeps ' || back || '; ' || was || ' shows only while its run works on it (issue 652)')
  ELSE json_object('list', list, 'key', key, 'from', was, 'to', back, 'by', 'kriflow', 'note',
    'no live run works on it, so it shows ' || back || ' again (issue 652)') END
FROM stuck WHERE back IS NOT NULL;

UPDATE list_entries SET
  working = CASE WHEN (SELECT live FROM stuck s WHERE s.world_id = list_entries.world_id
                       AND s.list = list_entries.list AND s.key = list_entries.key)
            THEN status END,
  claimed_by = CASE WHEN (SELECT live FROM stuck s WHERE s.world_id = list_entries.world_id
                          AND s.list = list_entries.list AND s.key = list_entries.key)
               THEN claimed_by END,
  status = (SELECT back FROM stuck s WHERE s.world_id = list_entries.world_id
            AND s.list = list_entries.list AND s.key = list_entries.key)
WHERE EXISTS (SELECT 1 FROM stuck s WHERE s.world_id = list_entries.world_id
              AND s.list = list_entries.list AND s.key = list_entries.key AND s.back IS NOT NULL);

DROP TABLE starts;
DROP TABLE stuck;
