-- More than one missing-title row may share a company. Real titles stay unique.
-- Missing titles sit outside this index, so rows that already duplicate a blank
-- name do not fail the migration. The old constraint is removed only after the
-- index exists, and only if creating the index succeeded.
CREATE UNIQUE INDEX IF NOT EXISTS uq_company_real_position
    ON applications (company_id, position)
    WHERE btrim(regexp_replace(lower(coalesce(position, '')), '[^a-z0-9]+', ' ', 'g')) NOT IN ('', 'n a', 'na', 'none', 'pending', 'pending title', 'tbd', 'unknown', 'unknown position');

ALTER TABLE applications DROP CONSTRAINT IF EXISTS unique_company_position;

DROP INDEX IF EXISTS unique_company_position;
