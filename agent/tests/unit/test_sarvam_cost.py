"""Unit tests for the pure cost-estimate helper (BIBLE §D.4).

``estimate_costs`` lives in :mod:`app.services.sarvam_cost`. It is a
pure function (no I/O, no Settings import) so these tests pin the
formula at the boundary the persister depends on. Future rate changes
on the sarvam.ai pricing page move the Settings defaults; this file
asserts the math stays the same.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.sarvam_cost import SarvamTurnCost, estimate_costs

# Default rates used across the tests — line up with
# ``Settings.sarvam_*_rate_inr_*`` so a global rate change updates one
# place. The rate values themselves are *not* under test here; the
# arithmetic is.
_STT_RATE = 0.50  # ₹ / minute of user audio
_TTS_RATE = 1.00  # ₹ / 1000 characters of synthesised text


def _estimate(stt_audio_sec: float | None, tts_char_count: int | None) -> SarvamTurnCost:
    """Convenience wrapper — pins the rate args so each test stays terse."""
    return estimate_costs(
        stt_audio_sec,
        tts_char_count,
        stt_rate_inr_per_min=_STT_RATE,
        tts_rate_inr_per_1k_chars=_TTS_RATE,
    )


def test_estimate_returns_zero_for_none_inputs() -> None:
    """A turn whose STT and TTS legs never ran has zero cost — not NaN."""
    out = _estimate(None, None)
    assert out.stt_inr == Decimal("0.0000")
    assert out.tts_inr == Decimal("0.0000")


def test_estimate_returns_zero_for_zero_inputs() -> None:
    """Zero is a valid measurement (e.g. silence-only audio) → ₹0."""
    out = _estimate(0.0, 0)
    assert out.stt_inr == Decimal("0.0000")
    assert out.tts_inr == Decimal("0.0000")


def test_estimate_typical_one_minute_conversation() -> None:
    """Per-call cost calculation matches the cost-estimate doc.

    25 s STT + 350 TTS chars at default rates ≈ ₹0.21 + ₹0.35 — the
    "realistic" per-call total the cost evaluation quoted.
    """
    out = _estimate(25.0, 350)
    # STT: 25 / 60 × 0.50 = 0.208333… → quantize to 0.2083.
    assert out.stt_inr == Decimal("0.2083")
    # TTS: 350 / 1000 × 1.00 = 0.35 → quantize to 0.3500.
    assert out.tts_inr == Decimal("0.3500")


def test_estimate_full_minute_conservative() -> None:
    """Conservative-high arm of the cost estimate: 60s STT + 500 TTS chars."""
    out = _estimate(60.0, 500)
    # STT: 60 / 60 × 0.50 = 0.5000.
    assert out.stt_inr == Decimal("0.5000")
    # TTS: 500 / 1000 × 1.00 = 0.5000.
    assert out.tts_inr == Decimal("0.5000")


def test_estimate_clamps_negative_inputs_to_zero() -> None:
    """A negative input is a bug upstream — the persister should not crash."""
    out = _estimate(-1.5, -10)
    assert out.stt_inr == Decimal("0.0000")
    assert out.tts_inr == Decimal("0.0000")


def test_estimate_round_half_up_at_quantisation_boundary() -> None:
    """0.00005 rounds *up* to 0.0001 (banker's rounding would round to 0.0000).

    Picked because ₹0.00005 is the smallest measurable per-call cost
    increment and a dashboard SUM(...) that under-rounds across 1,000
    turns drifts by ~₹0.05. Half-up is the boring, expected behaviour.
    """
    # 0.006 s × 0.5 / 60 = 0.00005 → 0.0001 with ROUND_HALF_UP.
    out = estimate_costs(
        0.006,
        None,
        stt_rate_inr_per_min=0.5,
        tts_rate_inr_per_1k_chars=0.0,
    )
    assert out.stt_inr == Decimal("0.0001")


def test_estimate_scales_with_rate() -> None:
    """Doubling the rate doubles the cost — sanity check on the formula."""
    cheap = estimate_costs(
        60.0,
        1000,
        stt_rate_inr_per_min=0.25,
        tts_rate_inr_per_1k_chars=0.50,
    )
    pricey = estimate_costs(
        60.0,
        1000,
        stt_rate_inr_per_min=0.50,
        tts_rate_inr_per_1k_chars=1.00,
    )
    assert pricey.stt_inr == cheap.stt_inr * 2
    assert pricey.tts_inr == cheap.tts_inr * 2


@pytest.mark.parametrize(
    ("stt_sec", "expected_inr"),
    [
        (60.0, Decimal("0.5000")),
        (30.0, Decimal("0.2500")),
        (6.0, Decimal("0.0500")),
        (0.6, Decimal("0.0050")),
    ],
)
def test_estimate_stt_is_linear_in_seconds(stt_sec: float, expected_inr: Decimal) -> None:
    """STT cost is ₹ / minute × (seconds / 60). Pinned at four input scales."""
    out = estimate_costs(
        stt_sec,
        None,
        stt_rate_inr_per_min=0.50,
        tts_rate_inr_per_1k_chars=0.0,
    )
    assert out.stt_inr == expected_inr
