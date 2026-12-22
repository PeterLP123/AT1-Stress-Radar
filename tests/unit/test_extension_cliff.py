"""Tests for the v0.3 extension-cliff engine, call economics, Greeks, and surfaces."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from at1radar.cashflows.schedule import ScheduleError, compute_accrued_interest
from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState
from at1radar.envelope import RESULT_ENVELOPE_SCHEMA_VERSION
from at1radar.pricing.extension_cliff import (
    SensitivityAxis,
    break_even_reset_benchmark_rate,
    build_extension_ladder,
    call_date_for_horizon,
    compute_call_economics,
    compute_risk_metrics,
    compute_sensitivity_surface,
    refinancing_spread_threshold_bps,
    settlement_date_for,
    solve_yield_to_call,
    value_at_call_horizon,
)
from at1radar.pricing.state_pricing import MarketAssumptions, value_both_states_from_market
from tests.conftest import VALUATION_DATE, make_instrument

BASE_MARKET = MarketAssumptions(
    valuation_date=VALUATION_DATE,
    risk_free_rate=0.03,
    credit_spread=0.05,
    assumed_reset_benchmark_rate=0.03,
)


def test_call_date_for_horizon_pre_first_call_and_seasoned(
    alpha_instrument: AT1Instrument,
) -> None:
    assert call_date_for_horizon(alpha_instrument, 0, settlement_date=VALUATION_DATE) == date(
        2027, 3, 15
    )
    assert call_date_for_horizon(alpha_instrument, 1, settlement_date=VALUATION_DATE) == date(
        2032, 3, 15
    )
    assert call_date_for_horizon(alpha_instrument, 2, settlement_date=VALUATION_DATE) == date(
        2037, 3, 15
    )

    # On the first call date itself, horizon 0 rolls forward to the next call date.
    assert call_date_for_horizon(
        alpha_instrument, 0, settlement_date=alpha_instrument.first_call_date
    ) == date(2032, 3, 15)
    assert call_date_for_horizon(alpha_instrument, 1, settlement_date=date(2028, 1, 10)) == date(
        2037, 3, 15
    )


def test_call_date_for_horizon_preserves_month_end_anchor() -> None:
    instrument = make_instrument(
        issue_date=date(2024, 8, 31),
        first_call_date=date(2025, 2, 28),
        subsequent_call_frequency_months=6,
    )
    dates = [
        call_date_for_horizon(instrument, h, settlement_date=date(2024, 8, 31)) for h in range(4)
    ]
    assert dates == [
        date(2025, 2, 28),
        date(2025, 8, 31),
        date(2026, 2, 28),
        date(2026, 8, 31),
    ]


def test_horizons_zero_and_one_match_two_state_pricing(alpha_instrument: AT1Instrument) -> None:
    states = value_both_states_from_market(alpha_instrument, BASE_MARKET)
    h0 = value_at_call_horizon(alpha_instrument, BASE_MARKET, 0)
    h1 = value_at_call_horizon(alpha_instrument, BASE_MARKET, 1)

    assert h0.dirty_present_value == pytest.approx(
        states[CallState.CALLED_AT_FIRST_CALL].present_value
    )
    assert h1.dirty_present_value == pytest.approx(
        states[CallState.EXTENDED_TO_NEXT_CALL].present_value
    )
    assert h0.call_date == states[CallState.CALLED_AT_FIRST_CALL].terminal_date
    assert h1.call_date == states[CallState.EXTENDED_TO_NEXT_CALL].terminal_date


def test_accrued_interest_zero_on_coupon_date_and_positive_mid_period(
    alpha_instrument: AT1Instrument,
) -> None:
    accr_issue, frac_issue, start, end = compute_accrued_interest(
        alpha_instrument, alpha_instrument.issue_date, 0.03
    )
    assert accr_issue == 0.0
    assert frac_issue == 0.0
    assert start == date(2022, 3, 15)
    assert end == date(2022, 9, 15)

    accr_coupon, _, _, _ = compute_accrued_interest(alpha_instrument, date(2025, 3, 15), 0.03)
    assert accr_coupon == 0.0

    # Valuation mid-period produces positive accrued and clean = dirty - accrued.
    h0 = value_at_call_horizon(alpha_instrument, BASE_MARKET, 0)
    assert h0.accrued_interest > 0.0
    assert h0.clean_present_value == pytest.approx(h0.dirty_present_value - h0.accrued_interest)
    assert h0.clean_price_pct == pytest.approx(h0.dirty_price_pct - h0.accrued_pct)


def test_seasoned_post_first_call_valuation_and_settlement_offset(
    alpha_instrument: AT1Instrument,
) -> None:
    seasoned_market = replace(BASE_MARKET, valuation_date=date(2028, 6, 1))
    ladder = build_extension_ladder(
        alpha_instrument, seasoned_market, num_horizons=3, settlement_days=2
    )

    assert ladder.settlement_date == date(2028, 6, 3)
    assert ladder.horizons[0].call_date == date(2032, 3, 15)
    assert ladder.horizons[1].call_date == date(2037, 3, 15)
    assert ladder.horizons[2].call_date == date(2042, 3, 15)
    for h in ladder.horizons:
        assert h.cashflows["is_post_reset"].all()
        assert h.dirty_present_value == pytest.approx(float(h.cashflows["present_value"].sum()))
        assert h.accrued_interest > 0.0


def test_extension_ladder_reconciles_to_cashflows_and_incremental_sums(
    beta_instrument: AT1Instrument,
) -> None:
    ladder = build_extension_ladder(beta_instrument, BASE_MARKET, num_horizons=5)
    assert len(ladder.horizons) == 5
    assert len(ladder.risk_metrics) == 5
    assert ladder.call_economics is not None

    running_pv = 0.0
    for h in ladder.horizons:
        assert h.dirty_present_value == pytest.approx(float(h.cashflows["present_value"].sum()))
        running_pv += h.incremental_extension_pv
        assert running_pv == pytest.approx(h.cumulative_extension_pv)

    df = ladder.to_dataframe()
    assert len(df) == 5
    assert list(df["horizon"]) == [0, 1, 2, 3, 4]


@pytest.mark.parametrize("valuation_date", [VALUATION_DATE, date(2028, 6, 1)])
def test_break_even_reset_and_refinancing_spread_reprice_to_indifference(
    alpha_instrument: AT1Instrument,
    valuation_date: date,
) -> None:
    market = replace(BASE_MARKET, valuation_date=valuation_date)
    econ = compute_call_economics(alpha_instrument, market, horizon=1)

    # Repricing at the break-even reset benchmark makes PV(1) == PV(0).
    be_market = replace(market, assumed_reset_benchmark_rate=econ.break_even_reset_benchmark_rate)
    v0_be = value_at_call_horizon(alpha_instrument, be_market, 0).dirty_present_value
    v1_be = value_at_call_horizon(alpha_instrument, be_market, 1).dirty_present_value
    assert v1_be == pytest.approx(v0_be, abs=1e-8)

    # Repricing at the refinancing spread threshold makes PV(1) == PV(0).
    refi_market = replace(market, credit_spread=econ.refinancing_spread_threshold_bps / 10_000.0)
    v0_refi = value_at_call_horizon(alpha_instrument, refi_market, 0).dirty_present_value
    v1_refi = value_at_call_horizon(alpha_instrument, refi_market, 1).dirty_present_value
    assert v1_refi == pytest.approx(v0_refi, abs=1e-7)

    # Spread above threshold penalizes extension; spread below rewards extension.
    wide_market = replace(market, credit_spread=refi_market.credit_spread + 0.01)
    tight_market = replace(market, credit_spread=max(0.0, refi_market.credit_spread - 0.01))
    assert (
        value_at_call_horizon(alpha_instrument, wide_market, 1).dirty_present_value
        < value_at_call_horizon(alpha_instrument, wide_market, 0).dirty_present_value
    )
    assert (
        value_at_call_horizon(alpha_instrument, tight_market, 1).dirty_present_value
        > value_at_call_horizon(alpha_instrument, tight_market, 0).dirty_present_value
    )


def test_risk_metrics_and_yield_to_call(alpha_instrument: AT1Instrument) -> None:
    r0 = compute_risk_metrics(alpha_instrument, BASE_MARKET, horizon=0)
    r1 = compute_risk_metrics(alpha_instrument, BASE_MARKET, horizon=1)

    assert r0.dv01 < 0.0
    assert r0.cs01 == pytest.approx(r0.dv01)
    assert r0.reset_dv01 == pytest.approx(0.0, abs=1e-12)
    assert r0.net_rate_dv01 == pytest.approx(r0.dv01)
    assert r0.yield_to_call == pytest.approx(BASE_MARKET.discount_rate, abs=1e-9)

    # Extended horizon has longer spread duration and positive reset-DV01 offsetting rate duration.
    assert r1.cs01 < r0.cs01
    assert r1.reset_dv01 > 0.0
    assert abs(r1.net_rate_dv01) < abs(r1.dv01)
    assert r1.yield_to_call == pytest.approx(BASE_MARKET.discount_rate, abs=1e-9)

    # Solving YTC at a lower observed dirty PV produces a higher yield.
    h0 = value_at_call_horizon(alpha_instrument, BASE_MARKET, 0)
    lower_pv_ytc = solve_yield_to_call(h0.cashflows, h0.dirty_present_value * 0.95)
    assert lower_pv_ytc > BASE_MARKET.discount_rate


def test_sensitivity_surface_grid_and_monotonicity(alpha_instrument: AT1Instrument) -> None:
    surface = compute_sensitivity_surface(
        alpha_instrument,
        BASE_MARKET,
        x_axis=SensitivityAxis.CREDIT_SPREAD,
        y_axis=SensitivityAxis.RESET_BENCHMARK_RATE,
        x_values=[0.03, 0.05, 0.07],
        y_values=[0.02, 0.04],
        horizon=1,
    )
    assert len(surface.dirty_price_grid_pct) == 2
    assert len(surface.dirty_price_grid_pct[0]) == 3
    assert len(surface.table) == 6

    # Higher spread (left->right) lowers price; higher reset (row 0->1) raises price.
    for row in surface.dirty_price_grid_pct:
        assert row[0] > row[1] > row[2]
    for col in range(3):
        assert surface.dirty_price_grid_pct[1][col] > surface.dirty_price_grid_pct[0][col]


def test_envelope_export_contains_provenance_units_and_payload(
    alpha_instrument: AT1Instrument, tmp_path: Path
) -> None:
    ladder = build_extension_ladder(alpha_instrument, BASE_MARKET, num_horizons=3)
    out = ladder.to_envelope().write_json(tmp_path / "envelope.json")
    data = json.loads(out.read_text(encoding="utf-8"))

    assert data["schema_version"] == RESULT_ENVELOPE_SCHEMA_VERSION
    assert data["model_version"] == ladder.model_version
    assert data["kind"] == "extension_ladder"
    assert data["as_of_date"] == VALUATION_DATE.isoformat()
    assert data["source"]["instrument_id"] == alpha_instrument.instrument_id
    assert data["units"]["price"] == "pct_of_notional"
    assert len(data["payload"]["horizons"]) == 3
    assert data["payload"]["call_economics"] is not None


def test_extension_cliff_validation_guards(alpha_instrument: AT1Instrument) -> None:
    with pytest.raises(ValueError, match="non-negative"):
        settlement_date_for(VALUATION_DATE, -1)
    with pytest.raises(ValueError, match="non-negative"):
        call_date_for_horizon(alpha_instrument, -1, settlement_date=VALUATION_DATE)
    with pytest.raises(ValueError, match="on or after issue_date"):
        call_date_for_horizon(alpha_instrument, 0, settlement_date=date(2020, 1, 1))
    with pytest.raises(ValueError, match="at least 1"):
        build_extension_ladder(alpha_instrument, BASE_MARKET, num_horizons=0)
    with pytest.raises(ValueError, match="at least 1"):
        break_even_reset_benchmark_rate(alpha_instrument, BASE_MARKET, horizon=0)
    with pytest.raises(ValueError, match="at least 1"):
        refinancing_spread_threshold_bps(alpha_instrument, BASE_MARKET, horizon=0)
    with pytest.raises(ValueError, match="distinct"):
        compute_sensitivity_surface(
            alpha_instrument,
            BASE_MARKET,
            x_axis=SensitivityAxis.CREDIT_SPREAD,
            y_axis=SensitivityAxis.CREDIT_SPREAD,
            x_values=[0.04],
            y_values=[0.05],
        )
    with pytest.raises(ValueError, match="non-empty"):
        compute_sensitivity_surface(
            alpha_instrument,
            BASE_MARKET,
            x_axis=SensitivityAxis.CREDIT_SPREAD,
            y_axis=SensitivityAxis.RISK_FREE_RATE,
            x_values=[],
            y_values=[0.03],
        )
    with pytest.raises(ScheduleError, match="on or after issue_date"):
        compute_accrued_interest(alpha_instrument, date(2020, 1, 1), 0.03)
