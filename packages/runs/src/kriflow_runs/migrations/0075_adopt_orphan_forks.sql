-- Issue 656 (ADR 0036): before issue 523 a person could Fork a failed fan-out child as a plain
-- run, with no parent and no Entry, so its parent's gate and its Item's Entry never heard of it
-- and the Entry could be made a second time. Such a Fork that still runs joins its family: it
-- becomes the child of its source's parent and that Item's child, and takes the Entry's hold
-- when no run holds it, showing the stage's on_start while it works. The newest live Fork of a
-- source wins. A Fork or a parent that ended is left as it is. Launch then settles the parent's
-- open items gate again, so the parent waits for the Fork (runner.resettle).
CREATE TEMP TABLE adopt AS
SELECT f.id AS fork, s.id AS source, p.id AS parent, p.world_id, i.stage_index, i.visit,
       i.item_key, json_extract(i.source, '$.entry') AS entry,
       json_extract(st.config, '$.from_list.list') AS list,
       json_extract(st.config, '$.from_list.on_start') AS on_start
FROM runs f
JOIN runs s ON s.id = f.forked_from_run_id
JOIN runs p ON p.id = s.parent_run_id
JOIN fanout_items i ON i.run_id = p.id AND i.child_run_id = s.id AND i.visit = p.send_backs
  AND i.status IN ('failed', 'aborted')
JOIN run_stages st ON st.run_id = p.id AND st.idx = i.stage_index
WHERE f.parent_run_id IS NULL
  AND f.status NOT IN ('done', 'failed', 'aborted')
  AND p.status NOT IN ('done', 'failed', 'aborted')
  AND f.id = (SELECT max(g.id) FROM runs g WHERE g.forked_from_run_id = s.id
              AND g.parent_run_id IS NULL AND g.status NOT IN ('done', 'failed', 'aborted'));

UPDATE runs SET parent_run_id = (SELECT a.parent FROM adopt a WHERE a.fork = runs.id)
WHERE id IN (SELECT fork FROM adopt);

UPDATE fanout_items SET status = 'running', error = NULL,
  child_run_id = (SELECT a.fork FROM adopt a WHERE a.parent = fanout_items.run_id
                  AND a.stage_index = fanout_items.stage_index AND a.visit = fanout_items.visit
                  AND a.item_key = fanout_items.item_key)
WHERE EXISTS (SELECT 1 FROM adopt a WHERE a.parent = fanout_items.run_id
              AND a.stage_index = fanout_items.stage_index AND a.visit = fanout_items.visit
              AND a.item_key = fanout_items.item_key);

-- The Entries no run holds, each with the working status its Fork shows.
CREATE TEMP TABLE hand AS
SELECT a.fork, a.source, e.world_id, e.list, e.key, e.status AS was,
  CASE WHEN a.on_start IN (SELECT value FROM json_each(l.working)) AND a.on_start != e.status
       THEN a.on_start END AS shows
FROM adopt a
JOIN list_entries e ON e.world_id = a.world_id AND e.list = a.list AND e.key = a.entry
JOIN world_lists l ON l.world_id = e.world_id AND l.name = e.list
WHERE e.claimed_by IS NULL;

UPDATE list_entries SET
  claimed_by = (SELECT h.fork FROM hand h WHERE h.world_id = list_entries.world_id
                AND h.list = list_entries.list AND h.key = list_entries.key),
  working = (SELECT h.shows FROM hand h WHERE h.world_id = list_entries.world_id
             AND h.list = list_entries.list AND h.key = list_entries.key),
  runs = json_insert(runs, '$[#]', (SELECT h.fork FROM hand h WHERE h.world_id = list_entries.world_id
                                    AND h.list = list_entries.list AND h.key = list_entries.key)),
  updated_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
WHERE EXISTS (SELECT 1 FROM hand h WHERE h.world_id = list_entries.world_id
              AND h.list = list_entries.list AND h.key = list_entries.key);

INSERT INTO events (id, world_id, run_id, ts, type, payload)
SELECT 'evt_' || upper(hex(randomblob(13))), h.world_id, h.fork,
  strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'), 'entry.changed',
  CASE WHEN h.shows IS NULL THEN
    json_object('list', h.list, 'key', h.key, 'claimed_by', h.fork, 'by', 'kriflow', 'note',
      'run ' || h.fork || ', a fork of ' || h.source || ', joins its family as the Item''s child'
      || ' and holds it (issue 656)')
  ELSE
    json_object('list', h.list, 'key', h.key, 'claimed_by', h.fork, 'from', h.was, 'to', h.shows,
      'by', 'kriflow', 'note',
      'run ' || h.fork || ', a fork of ' || h.source || ', joins its family as the Item''s child'
      || ' and holds it (issue 656)')
  END
FROM hand h;

DROP TABLE adopt;
DROP TABLE hand;
