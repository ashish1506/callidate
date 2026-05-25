"""turns: add Sarvam STT/TTS billable inputs + per-turn cost columns

Revision ID: 0002_sarvam_cost
Revises: 0001_initial
Create Date: 2026-05-25 12:00:00.000000

Adds four nullable columns to ``turns`` so the persister can record what
Sarvam billed for, and what that worked out to in INR using the rate
knobs on ``Settings`` (BIBLE §C.3). All columns are nullable on purpose —
historical rows from before this migration, and turns where the audio /
TTS leg never ran (e.g. STT timeout), simply stay NULL.

    stt_audio_sec         — user-audio duration sent to Sarvam Saaras v3.
                            Numeric(7,3) — three decimal places so a
                            600 ms utterance is "0.600", not rounded.
    tts_char_count        — count of characters of LLM response handed
                            to Sarvam Bulbul v3 (TTS bills per char).
    sarvam_stt_cost_inr   — stt_audio_sec / 60 × stt_rate_per_min.
                            Numeric(10,4) — four decimal places mirrors
                            ``model_runs.cost_estimate_inr`` from §D.7.
    sarvam_tts_cost_inr   — tts_char_count / 1000 × tts_rate_per_1k.

No new index — the existing ``idx_turns_conversation`` / ``idx_turns_training``
covers admin-list and export reads; per-turn cost is a column on a row that
the admin detail view already loads. A future "spend by scenario" dashboard
that aggregates over millions of rows might want an index then, but adding
it pre-need would breach the §C.6 "no index without a query" discipline.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_sarvam_cost"
down_revision: str | Sequence[str] | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add four nullable cost-tracking columns to ``turns``."""
    op.add_column(
        "turns",
        sa.Column("stt_audio_sec", sa.Numeric(7, 3), nullable=True),
    )
    op.add_column(
        "turns",
        sa.Column("tts_char_count", sa.Integer(), nullable=True),
    )
    op.add_column(
        "turns",
        sa.Column("sarvam_stt_cost_inr", sa.Numeric(10, 4), nullable=True),
    )
    op.add_column(
        "turns",
        sa.Column("sarvam_tts_cost_inr", sa.Numeric(10, 4), nullable=True),
    )


def downgrade() -> None:
    """Drop the four cost-tracking columns."""
    op.drop_column("turns", "sarvam_tts_cost_inr")
    op.drop_column("turns", "sarvam_stt_cost_inr")
    op.drop_column("turns", "tts_char_count")
    op.drop_column("turns", "stt_audio_sec")
