"""Pure helper that turns Sarvam billable inputs into per-turn INR cost.

Two inputs Sarvam bills on:

  * **STT** — Saaras v3 streaming bills per *second of audio sent*. The
    persister captures the user-audio duration in
    :class:`app.domain.persistence.PerTurnAudioCapture` and passes it
    through ``stt_audio_sec``.
  * **TTS** — Bulbul v3 bills per *character of text submitted*. The
    persister passes the length of the assistant text through
    ``tts_char_count``.

Rates ride on :class:`app.config.Settings` (``sarvam_stt_rate_inr_per_min``,
``sarvam_tts_rate_inr_per_1k_chars``) so an ops change to the rate card
does not require a code edit. Defaults are the public sarvam.ai rate card
as of 2026-05-25 — verify on the dashboard usage tab before relying.

This helper is deliberately pure (no I/O, no Settings import, no logging)
so the unit test exercises it with explicit rates and the call site in
``app.domain.persistence`` reads the rates from Settings exactly once.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

__all__ = ["SarvamTurnCost", "estimate_costs"]

# Quantisation pattern matches the §D.4 ``NUMERIC(10,4)`` column shape so
# the value persisted in Postgres is the same value the test asserts on
# (without trailing-digit drift from Decimal arithmetic).
_INR_QUANT = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class SarvamTurnCost:
    """The two cost values written onto a ``turns`` row."""

    stt_inr: Decimal
    tts_inr: Decimal


def estimate_costs(
    stt_audio_sec: float | None,
    tts_char_count: int | None,
    *,
    stt_rate_inr_per_min: float,
    tts_rate_inr_per_1k_chars: float,
) -> SarvamTurnCost:
    """Estimate STT + TTS INR cost for a single turn.

    Either input may be ``None`` — that arm of the turn never ran (e.g.
    STT timed out before audio was captured, or the LLM produced no text
    to synthesise) and its INR contribution is :class:`Decimal` ``0``.

    Negative inputs are clamped to zero rather than raising — the caller
    is the persister, deep in the asyncio flush path, and a single
    misbehaving turn should not crash the session loop. A negative value
    is a bug upstream; the cost column simply records "no spend" for
    that turn.

    The two rates are passed in as floats so the caller (the persister)
    can pull them straight from ``Settings`` without intermediate
    conversion. Internally they are widened to :class:`Decimal` for
    monetary math so a fractional rate (e.g. ₹0.35/min) round-trips
    exactly.
    """
    stt_sec = max(float(stt_audio_sec or 0.0), 0.0)
    tts_chars = max(int(tts_char_count or 0), 0)

    stt_rate_per_min = Decimal(str(stt_rate_inr_per_min))
    tts_rate_per_1k = Decimal(str(tts_rate_inr_per_1k_chars))

    # STT: ₹/min × (sec / 60). String conversion of the float keeps the
    # quantisation honest — Decimal(float) carries the binary-float
    # round-off into the result (e.g. 0.1 → 0.1000000000000000055…).
    stt_inr = (Decimal(str(stt_sec)) / Decimal(60) * stt_rate_per_min).quantize(
        _INR_QUANT,
        rounding=ROUND_HALF_UP,
    )
    # TTS: ₹/1000 chars × (chars / 1000).
    tts_inr = (Decimal(tts_chars) / Decimal(1000) * tts_rate_per_1k).quantize(
        _INR_QUANT,
        rounding=ROUND_HALF_UP,
    )

    return SarvamTurnCost(stt_inr=stt_inr, tts_inr=tts_inr)
