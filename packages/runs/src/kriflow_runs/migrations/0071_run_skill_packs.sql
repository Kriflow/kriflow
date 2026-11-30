-- The Skill Packs the run's stages loaded, as JSON {pack name: version} (issue 630): the
-- world's pins as they stood when each stage that loads skills started. NULL: none.
ALTER TABLE runs ADD COLUMN skill_packs TEXT;
