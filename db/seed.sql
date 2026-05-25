-- =============================================================================
-- Callidate — Scenarios seed (Stage 1.1)
--
-- Source of truth for the four HR voice scenarios + their default Bulbul
-- (Sarvam TTS) speaker. Verified against:
--   - BIBLE §D (schema column types)
--   - callidate-tech-stack memory (default_speaker mapping)
--   - PROMPTS.md Stage 1.1 (speaker assignments)
--
-- Idempotent on two dimensions:
--   1. Wrapped in a DO block that no-ops if the `scenarios` table does not
--      exist yet (Stage 1.2's Alembic baseline creates it). This makes the
--      file safe to mount into `/docker-entrypoint-initdb.d/` from Stage 1.2
--      onward even though the table is created later by Alembic.
--   2. `ON CONFLICT (id) DO NOTHING` so re-running after manual edits in
--      psql does not blow away admin tweaks.
--
-- Speaker rationale (Sarvam bulbul:v3 voices):
--   - candidate_screening → aditya  (neutral male; interview-room tone)
--   - employee_query      → priya   (warm female; helpdesk register)
--   - onboarding          → neha    (warm female; welcoming)
--   - exit_interview      → priya   (warm female; non-confrontational)
-- =============================================================================

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'scenarios'
    ) THEN
        RAISE NOTICE
            'db/seed.sql: scenarios table not found — run `alembic upgrade head` first (Stage 1.2).';
        RETURN;
    END IF;

    INSERT INTO scenarios (id, name, description, prompt_path, default_speaker, default_pace)
    VALUES
        ('candidate_screening',
         'Candidate Screening',
         'Initial HR conversation with a job candidate — competency and culture-fit signals.',
         'prompts/candidate_screening.md',
         'aditya',
         1.00),
        ('employee_query',
         'Employee Query',
         'HR helpdesk: policy lookups, payroll questions, benefits walk-throughs.',
         'prompts/employee_query.md',
         'priya',
         1.00),
        ('onboarding',
         'Onboarding',
         'Day-one welcome and orientation for a new joiner.',
         'prompts/onboarding.md',
         'neha',
         1.00),
        ('exit_interview',
         'Exit Interview',
         'Structured offboarding conversation capturing leave reasons and feedback.',
         'prompts/exit_interview.md',
         'priya',
         1.00)
    ON CONFLICT (id) DO NOTHING;

    RAISE NOTICE 'db/seed.sql: scenarios seeded (4 rows; on-conflict no-op).';
END
$$;
