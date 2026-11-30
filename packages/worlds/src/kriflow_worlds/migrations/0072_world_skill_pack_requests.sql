-- A world's request table for the Skill Packs it pins (issue 634), as JSON
-- {pack name: {"file": the pack's list of requests, "fills": {request id: connector name}}}.
-- NULL: none, as for every world until the operator sets one.
ALTER TABLE worlds ADD COLUMN skill_pack_requests TEXT;
