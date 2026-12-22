"""Independent analytical golden valuation fixtures for all supported conventions.

Each test independently computes expected cash flows, accrued interest, present
values, or sensitivities from first principles (without calling package
helpers) and checks exact agreement with ``at1radar`` to satisfy the v0.3
golden-reference exit gate across ``ACT_365``, ``ACT_ACT``, and ``THIRTY_360``.
"""

from __future__ import annotations

from datetime import date

import pytest

from at1radar.domain.instruments import CouponFrequency, DayCount
from at1radar.pricing.extension_cliff import (
    compute_risk_metrics,
    value_at_call_horizon,
)
from at1radar.pricing.state_pricing import DAYS_PER_YEAR, MarketAssumptions
from tests.conftest import make_instrument


def test_golden_act_365_annual_fixed_to_reset() -> None:
    # Annual ACT_365 bond: issued 2025-01-01, first call 2026-01-01 (365 days),
    # next call 2027-01-01 (365 days). Notional = 100,000; fixed = 6%;
    # reset benchmark = 3% + 500 bps = 8%. Discount rate = 3% + 4% = 7%.
    instrument = make_instrument(
        issue_date=date(2025, 1, 1),
        first_call_date=date(2026, 1, 1),
        subsequent_call_frequency_months=12,
        coupon_frequency=CouponFrequency.ANNUAL,
        day_count=DayCount.ACT_365,
        notional=100_000.0,
        current_coupon_rate=0.06,
        reset_margin_bps=500.0,
    )
    val_date = date(2025, 7, 2)  # 182 days since 2025-01-01; 183 days to 2026-01-01.
    market = MarketAssumptions(
        valuation_date=val_date,
        risk_free_rate=0.03,
        credit_spread=0.04,
        assumed_reset_benchmark_rate=0.03,
    )

    # Independent closed-form calculation:
    r = 0.07
    t1 = 183 / DAYS_PER_YEAR
    t2 = (183 + 365) / DAYS_PER_YEAR
    cf1_coupon = 100_000.0 * 0.06 * (365 / 365.0)
    cf2_coupon = 100_000.0 * 0.08 * (365 / 365.0)
    expected_h0_dirty = (cf1_coupon + 100_000.0) * ((1.0 + r) ** -t1)
    expected_h1_dirty = cf1_coupon * ((1.0 + r) ** -t1) + (cf2_coupon + 100_000.0) * (
        (1.0 + r) ** -t2
    )
    expected_accrued = 100_000.0 * 0.06 * (182 / 365.0)

    h0 = value_at_call_horizon(instrument, market, 0)
    h1 = value_at_call_horizon(instrument, market, 1)

    assert h0.dirty_present_value == pytest.approx(expected_h0_dirty, rel=1e-12)
    assert h1.dirty_present_value == pytest.approx(expected_h1_dirty, rel=1e-12)
    assert h0.accrued_interest == pytest.approx(expected_accrued, rel=1e-12)
    assert h0.clean_present_value == pytest.approx(expected_h0_dirty - expected_accrued, rel=1e-12)


def test_golden_act_act_semiannual_schedule() -> None:
    # Semiannual ACT_ACT (simplified days / 365.25): issued 2025-03-15,
    # first call 2026-03-15 (2 periods: 184 days, 181 days).
    instrument = make_instrument(
        issue_date=date(2025, 3, 15),
        first_call_date=date(2026, 3, 15),
        subsequent_call_frequency_months=12,
        coupon_frequency=CouponFrequency.SEMIANNUAL,
        day_count=DayCount.ACT_ACT,
        notional=200_000.0,
        current_coupon_rate=0.065,
        reset_margin_bps=450.0,
    )
    val_date = date(2025, 3, 15)
    market = MarketAssumptions(
        valuation_date=val_date,
        risk_free_rate=0.025,
        credit_spread=0.055,
        assumed_reset_benchmark_rate=0.03,
    )

    r = 0.08
    d1 = (date(2025, 9, 15) - date(2025, 3, 15)).days  # 184
    d2 = (date(2026, 3, 15) - date(2025, 9, 15)).days  # 181
    c1 = 200_000.0 * 0.065 * (d1 / 365.25)
    c2 = 200_000.0 * 0.065 * (d2 / 365.25)
    expected_pv = c1 * ((1.0 + r) ** -(d1 / 365.25)) + (c2 + 200_000.0) * (
        (1.0 + r) ** -((d1 + d2) / 365.25)
    )

    h0 = value_at_call_horizon(instrument, market, 0)
    assert h0.dirty_present_value == pytest.approx(expected_pv, rel=1e-12)
    assert h0.accrued_interest == pytest.approx(0.0, abs=1e-12)


def test_golden_thirty_360_us_semiannual_and_analytical_dv01() -> None:
    # Semiannual US 30/360: each 6-month coupon period has exact year fraction 0.5.
    instrument = make_instrument(
        issue_date=date(2025, 1, 15),
        first_call_date=date(2026, 1, 15),
        subsequent_call_frequency_months=12,
        coupon_frequency=CouponFrequency.SEMIANNUAL,
        day_count=DayCount.THIRTY_360,
        notional=100_000.0,
        current_coupon_rate=0.06,
        reset_margin_bps=400.0,
    )
    # Valuation on 2025-04-15 -> US 30/360 accrued fraction = 90 / 360 = 0.25 exactly.
    val_date = date(2025, 4, 15)
    market = MarketAssumptions(
        valuation_date=val_date,
        risk_free_rate=0.03,
        credit_spread=0.05,
        assumed_reset_benchmark_rate=0.03,
    )

    r = 0.08
    t1 = (date(2025, 7, 15) - val_date).days / DAYS_PER_YEAR
    t2 = (date(2026, 1, 15) - val_date).days / DAYS_PER_YEAR
    c1 = 100_000.0 * 0.06 * 0.5  # 3,000.00
    c2 = 100_000.0 * 0.06 * 0.5 + 100_000.0  # 103,000.00
    expected_dirty = c1 * ((1.0 + r) ** -t1) + c2 * ((1.0 + r) ** -t2)
    expected_accrued = 100_000.0 * 0.06 * 0.25  # 1,500.00

    # Exact analytical derivative dPV/dr per +1 bp:
    # d/dr [CF * (1+r)^(-t)] = -t * CF * (1+r)^(-t-1)
    expected_dv01 = (
        -t1 * c1 * ((1.0 + r) ** (-t1 - 1.0)) - t2 * c2 * ((1.0 + r) ** (-t2 - 1.0))
    ) / 10_000.0

    h0 = value_at_call_horizon(instrument, market, 0)
    risk = compute_risk_metrics(instrument, market, horizon=0)

    assert h0.dirty_present_value == pytest.approx(expected_dirty, rel=1e-12)
    assert h0.accrued_interest == pytest.approx(expected_accrued, rel=1e-12)
    assert h0.clean_present_value == pytest.approx(expected_dirty - expected_accrued, rel=1e-12)
    assert risk.dv01 == pytest.approx(expected_dv01, rel=1e-6)
    assert risk.cs01 == pytest.approx(expected_dv01, rel=1e-6)
