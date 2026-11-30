-- The Skill Packs a world pins, as JSON {pack name: version} (issue 630). NULL: none, as for
-- every world until the operator pins one.
ALTER TABLE worlds ADD COLUMN skill_packs TEXT;
