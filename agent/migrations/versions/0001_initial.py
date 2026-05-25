"""baseline schema: 9 tables + partial indexes (BIBLE §D)

Revision ID: 0001_initial
Revises:
Create Date: 2026-05-21 14:00:00.000000

Notes:
    - Mirrors **every** column, constraint, and index from BIBLE §D 1:1.
      The SQL block in the bible is the source of truth; this file is the
      executable form of that block (BIBLE §C.6 — "all schema lives in
      Alembic, db/init.sql only creates extensions").
    - All indexes carry a justification comment as required by §C.6 (no
      index without a query in the codebase using it). The comments are
      copied from §D so a future reader can trace each one back.
    - Partial indexes use `postgresql_where=` so the predicate is a Postgres
      expression rather than a SQLAlchemy WHERE clause (would otherwise emit
      a syntactically-invalid full index).
    - Default tenant: `'00000000-0000-0000-0000-000000000000'` (BIBLE §D
      closing paragraph). The column exists so multi-tenant migrations are
      additive when we graduate (Phase 9 / multi-tenancy ADR-0009).
    - The `uuid-ossp` and `pgcrypto` extensions are created by
      `db/init.sql` on first volume init; this migration assumes they
      already exist. We re-create them defensively (`IF NOT EXISTS`) so
      `alembic upgrade head --sql` on a fresh DB produces a runnable script.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# UUID literal used as the default tenant — kept as a module-level constant so
# every table's column definition references the same string (and any change
# is a single-line diff). See BIBLE §D closing paragraph.
DEFAULT_TENANT_ID = "'00000000-0000-0000-0000-000000000000'::uuid"


def upgrade() -> None:
    """Apply BIBLE §D baseline: 9 tables + indexes."""

    # Defensive extension creation. db/init.sql owns these on first volume
    # init, but offline `--sql` rendering against a brand-new DB benefits
    # from idempotent `IF NOT EXISTS`.
    op.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')
    op.execute('CREATE EXTENSION IF NOT EXISTS "pgcrypto"')

    # -------------------------------------------------------------------------
    # 1. scenarios — seed catalog (rows loaded by db/seed.sql).
    # -------------------------------------------------------------------------
    op.create_table(
        "scenarios",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("prompt_path", sa.String(255), nullable=False),
        sa.Column("default_speaker", sa.String(64)),
        sa.Column("default_pace", sa.Numeric(3, 2), server_default=sa.text("1.00")),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
    )

    # -------------------------------------------------------------------------
    # 2. prompt_versions — content-addressed prompt store (hash = sha256).
    # -------------------------------------------------------------------------
    op.create_table(
        "prompt_versions",
        sa.Column("hash", sa.String(64), primary_key=True),
        sa.Column(
            "scenario_id",
            sa.String(64),
            sa.ForeignKey("scenarios.id"),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index(
        "idx_prompt_versions_scenario",
        "prompt_versions",
        ["scenario_id", sa.text("created_at DESC")],
    )
    # Justification: admin needs "all prompt versions used for this scenario,
    # newest first" — single index covers list + lookup.

    # -------------------------------------------------------------------------
    # 3. conversations — one row per voice session.
    # -------------------------------------------------------------------------
    op.create_table(
        "conversations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        sa.Column(
            "scenario_id",
            sa.String(64),
            sa.ForeignKey("scenarios.id"),
            nullable=False,
        ),
        sa.Column("tester_name", sa.String(255), nullable=False),
        sa.Column("model_version", sa.String(128), nullable=False),
        sa.Column(
            "prompt_version",
            sa.String(64),
            sa.ForeignKey("prompt_versions.hash"),
            nullable=False,
        ),
        sa.Column("livekit_room", sa.String(255)),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column("ended_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("overall_rating", sa.SmallInteger()),
        sa.Column("notes", sa.Text()),
        sa.Column(
            "include_in_training",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("TRUE"),
        ),
        sa.Column("excluded_reason", sa.Text()),
        sa.Column("created_by", sa.String(255)),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
        sa.CheckConstraint(
            "overall_rating BETWEEN 1 AND 5",
            name="ck_conversations_overall_rating_range",
        ),
        sa.CheckConstraint(
            "include_in_training = TRUE OR excluded_reason IS NOT NULL",
            name="ck_conversations_exclude_requires_reason",
        ),
    )
    op.create_index(
        "idx_conversations_tenant_started",
        "conversations",
        ["tenant_id", sa.text("started_at DESC")],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: admin list, default sort by recency, filtered to live rows.

    op.create_index(
        "idx_conversations_scenario",
        "conversations",
        ["scenario_id", sa.text("started_at DESC")],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: admin filter "show me all exit_interview convos".

    op.create_index(
        "idx_conversations_tester",
        "conversations",
        ["tester_name", sa.text("started_at DESC")],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: per-tester history for personal review and PII access trail.

    op.create_index(
        "idx_conversations_training",
        "conversations",
        ["include_in_training", "scenario_id"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: export script's primary filter "all conversations marked
    # include for scenario X".

    # -------------------------------------------------------------------------
    # 4. turns — one row per request/response pair within a conversation.
    # -------------------------------------------------------------------------
    op.create_table(
        "turns",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("turn_index", sa.Integer(), nullable=False),
        sa.Column("user_audio_url", sa.String(512)),
        sa.Column("user_transcript", sa.Text()),
        sa.Column("llm_response", sa.Text()),
        sa.Column("tts_audio_url", sa.String(512)),
        sa.Column("stt_latency_ms", sa.Integer()),
        sa.Column("llm_latency_ms", sa.Integer()),
        sa.Column("tts_latency_ms", sa.Integer()),
        sa.Column("total_latency_ms", sa.Integer()),
        sa.Column("sarvam_stt_request_id", sa.String(128)),
        sa.Column("sarvam_tts_request_id", sa.String(128)),
        sa.Column(
            "include_in_training",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("TRUE"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
        sa.UniqueConstraint(
            "conversation_id",
            "turn_index",
            name="uq_turns_conversation_turn_index",
        ),
    )
    op.create_index(
        "idx_turns_conversation",
        "turns",
        ["conversation_id", "turn_index"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: admin detail view loads all turns of a conversation in order.
    # UNIQUE covers most reads; this index supports the WHERE deleted_at filter.

    op.create_index(
        "idx_turns_training",
        "turns",
        ["conversation_id"],
        postgresql_where=sa.text(
            "include_in_training = TRUE AND deleted_at IS NULL"
        ),
    )
    # Justification: export script joins conversations → turns and filters out
    # admin-excluded turns; partial index keeps the export hot path narrow.

    # -------------------------------------------------------------------------
    # 5. turn_feedback — at most one live (tester, admin) row per turn.
    # -------------------------------------------------------------------------
    op.create_table(
        "turn_feedback",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        sa.Column(
            "turn_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("reviewer_id", sa.String(255)),
        sa.Column("rating", sa.SmallInteger()),
        sa.Column("corrected_text", sa.Text()),
        sa.Column("tag", sa.String(32)),
        sa.Column("note", sa.Text()),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
        sa.CheckConstraint(
            "source IN ('tester', 'admin')",
            name="ck_turn_feedback_source",
        ),
        sa.CheckConstraint(
            "rating IN (-1, 0, 1)",
            name="ck_turn_feedback_rating_values",
        ),
        sa.CheckConstraint(
            "tag IN ("
            "'good',"
            "'tone',"
            "'factual',"
            "'language_mix',"
            "'hallucination',"
            "'off_policy',"
            "'guardrail_violation',"
            "'truncated',"
            "'other'"
            ")",
            name="ck_turn_feedback_tag",
        ),
        sa.CheckConstraint(
            "rating IS NOT NULL "
            "OR corrected_text IS NOT NULL "
            "OR tag IS NOT NULL",
            name="ck_turn_feedback_payload_present",
        ),
        sa.CheckConstraint(
            "source <> 'admin' OR reviewer_id IS NOT NULL",
            name="ck_turn_feedback_admin_requires_reviewer",
        ),
    )
    op.create_index(
        "uq_feedback_turn_source",
        "turn_feedback",
        ["turn_id", "source"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: each turn has at most one live rating per source (one
    # tester rating + one admin rating). Re-rating UPSERTs the existing row,
    # preserving audit history via updated_at + audit_log.

    op.create_index(
        "idx_feedback_turn",
        "turn_feedback",
        ["turn_id"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: detail-view lookup by turn (paired with uq above for
    # source-scoped reads).

    op.create_index(
        "idx_feedback_rating",
        "turn_feedback",
        ["rating", "source"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Justification: export filter by (rating, source).

    op.create_index(
        "idx_feedback_tag",
        "turn_feedback",
        ["tag"],
        postgresql_where=sa.text("deleted_at IS NULL AND tag IS NOT NULL"),
    )
    # Justification: cohort selection by tag for targeted fine-tune.

    # -------------------------------------------------------------------------
    # 6. events — per-turn structured telemetry for replay and dashboards.
    # -------------------------------------------------------------------------
    op.create_table(
        "events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        ),
        sa.Column(
            "turn_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("turns.id", ondelete="CASCADE"),
        ),
        sa.Column("type", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB()),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index(
        "idx_events_conversation",
        "events",
        ["conversation_id", "created_at"],
    )
    # Justification: chronological replay for a given conversation.

    op.create_index(
        "idx_events_type",
        "events",
        ["type", sa.text("created_at DESC")],
    )
    # Justification: dashboards by event type (e.g. count of "stt.timeout" last hour).

    # -------------------------------------------------------------------------
    # 7. model_runs — A/B + cost tracking per LLM invocation.
    # -------------------------------------------------------------------------
    op.create_table(
        "model_runs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        sa.Column(
            "turn_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("model_name", sa.String(128), nullable=False),
        sa.Column("model_revision", sa.String(128)),
        sa.Column(
            "prompt_hash",
            sa.String(64),
            sa.ForeignKey("prompt_versions.hash"),
            nullable=False,
        ),
        sa.Column("temperature", sa.Numeric(4, 3)),
        sa.Column("top_p", sa.Numeric(4, 3)),
        sa.Column("seed", sa.BigInteger()),
        sa.Column("input_tokens", sa.Integer()),
        sa.Column("output_tokens", sa.Integer()),
        sa.Column("cost_estimate_inr", sa.Numeric(10, 4)),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index("idx_model_runs_turn", "model_runs", ["turn_id"])
    # Justification: turn lookup (detail view) — joins back from turn → model_run.

    op.create_index("idx_model_runs_prompt_hash", "model_runs", ["prompt_hash"])
    # Justification: prompt-version analytics ("how did prompt X perform?").

    op.create_index(
        "idx_model_runs_model",
        "model_runs",
        ["model_name", "model_revision"],
    )
    # Justification: cross-model comparisons for A/B (e.g. gemma4:e4b vs e2b).

    # -------------------------------------------------------------------------
    # 8. failed_turns — dead letter for any stage failure (stt/llm/tts/persist).
    # -------------------------------------------------------------------------
    op.create_table(
        "failed_turns",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        # conversation_id intentionally nullable — the conversation may have
        # failed to persist before its UUID was committed.
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True)),
        sa.Column("turn_index", sa.Integer()),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("raw_payload", postgresql.JSONB(), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.Text()),
        sa.Column("request_id", sa.String(128)),
        sa.Column("retry_count", sa.Integer(), server_default=sa.text("0")),
        sa.Column("last_retry_at", sa.TIMESTAMP(timezone=True)),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index(
        "idx_failed_turns_recent",
        "failed_turns",
        [sa.text("created_at DESC")],
    )
    # Justification: dashboard "show me the last N failures".

    # -------------------------------------------------------------------------
    # 9. audit_log — PII access trail (Phase 6+).
    # -------------------------------------------------------------------------
    op.create_table(
        "audit_log",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("uuid_generate_v4()"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text(DEFAULT_TENANT_ID),
        ),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("resource_type", sa.String(64)),
        sa.Column("resource_id", postgresql.UUID(as_uuid=True)),
        sa.Column("metadata", postgresql.JSONB()),
        sa.Column("request_id", sa.String(128)),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index(
        "idx_audit_actor",
        "audit_log",
        ["actor", sa.text("created_at DESC")],
    )
    # Justification: "what did user Y do this week".

    op.create_index(
        "idx_audit_resource",
        "audit_log",
        ["resource_type", "resource_id"],
    )
    # Justification: "who accessed conversation X".


def downgrade() -> None:
    """Drop everything created in `upgrade()`.

    Reverse order honors the FK graph: tables that reference others go
    first. `op.drop_table` cascades to that table's own indexes and
    constraints, so explicit index drops are not needed.
    """
    op.drop_table("audit_log")
    op.drop_table("failed_turns")
    op.drop_table("model_runs")
    op.drop_table("events")
    op.drop_table("turn_feedback")
    op.drop_table("turns")
    op.drop_table("conversations")
    op.drop_table("prompt_versions")
    op.drop_table("scenarios")
    # Extensions left in place — they were created by db/init.sql and may
    # be shared with sibling databases on the same cluster (BIBLE §C.6).
