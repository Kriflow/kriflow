-- The Skill Pack, as <pack>@<version>, that owns the skill a Retro proposed to change (issue
-- 630): such a proposal is an upstream suggestion and writes nothing to the world. NULL for a
-- change to the world's own skills.
ALTER TABLE skill_proposals ADD COLUMN pack TEXT;
