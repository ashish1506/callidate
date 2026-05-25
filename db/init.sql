-- =============================================================================
-- Callidate — Postgres extension bootstrap (Stage 1.1)
--
-- Loaded by Postgres at first volume init via the Compose bind mount
-- (`/docker-entrypoint-initdb.d/00-init.sql`). Idempotent: every statement
-- guards with IF NOT EXISTS so re-mounting against an existing volume is a
-- no-op.
--
-- BIBLE §C.6: "Migrations from day one. `db/init.sql` only creates
-- extensions; all schema lives in Alembic." Do NOT add table DDL here —
-- Alembic owns it (Stage 1.2's 0001_initial.py).
-- =============================================================================

-- uuid_generate_v4() for primary keys (conversations, turns, …).
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- gen_random_uuid() + cryptographic helpers for HMAC / signed-URL plumbing.
CREATE EXTENSION IF NOT EXISTS "pgcrypto";
