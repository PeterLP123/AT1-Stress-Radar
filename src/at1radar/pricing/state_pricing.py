"""Simplified deterministic state valuation for AT1 instruments.

Two transparent states are supported:

- ``called_at_first_call``: the instrument is redeemed at par on the first
  call date.
- ``extended_to_next_call``: the call is skipped once; the instrument is
  redeemed at par on the first call date plus the instrument's subsequent
  call frequency.

Each state is valued by discounting the contractual cash flows with a single
flat annual rate. Discount factors are ``(1 + r) ** -t`` where ``t`` is
actual days from the valuation date to payment divided by 365.25.

The result is deliberately called a *model value* (or simplified state
value), not a fair value: there is no curve, no credit model, no call
probability weighting, and no coupon-cancellation risk. See
``docs/methodology.md``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isfinite

import pandas as pd

from at1radar.cashflows.schedule import generate_coupon_schedule
from at1radar.dates import add_months, months_between
from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState

DAYS_PER_YEAR = 365.25
"""Days-per-year convention used to convert calendar days to discounting time."""


@dataclass(frozen=True)
class MarketAssumptions:
    """Market inputs with explicit risk-free and credit-spread components.

    All rates are decimals (e.g. ``0.03`` = 3% per annum). The effective flat
    annual discount rate is ``risk_free_rate + credit_spread``.
    """

    valuation_date: date
    risk_free_rate: float
    credit_spread: float
    assumed_reset_benchmark_rate: float

    def __post_init__(self) -> None:
        for field_name, value in (
            ("risk_free_rate", self.risk_free_rate),
            ("credit_spread", self.credit_spread),
            ("assumed_reset_benchmark_rate", self.assumed_reset_benchmark_rate),
        ):
            if not isfinite(value):
                raise ValueError(f"{field_name} must be finite, got {value}")
        if not isfinite(self.discount_rate):
            raise ValueError(
                f"total discount rate (risk_free_rate + credit_spread) must be finite, "
                f"got {self.discount_rate}"
            )
        if self.discount_rate <= -1.0:
            raise ValueError(
                f"total discount rate (risk_free_rate + credit_spread) must be greater "
                f"than -1, got {self.discount_rate}"
            )

    @property
    def discount_rate(self) -> float:
        """Combined annual discount rate (``risk_free_rate + credit_spread``)."""
        return self.risk_free_rate + self.credit_spread


@dataclass(frozen=True)
class StateValuationResult:
    """Outcome of valuing one instrument under one deterministic call state.

    ``present_value`` is in instrument currency;
    ``model_price_pct_of_notional`` is the same value expressed as a
    percentage of notional (100.0 == par).
    """

    state: CallState
    terminal_date: date
    present_value: float
    model_price_pct_of_notional: float
    num_cashflows: int
    assumptions: dict[str, str | float]
    cashflows: pd.DataFrame


def terminal_date_for_state(instrument: AT1Instrument, state: CallState) -> date:
    """Redemption date implied by a deterministic call state.

    Extension is anchored at the issue date (not the first call date) so that
    month-end instruments stay on the coupon schedule after a skipped call.
    """
    if state is CallState.CALLED_AT_FIRST_CALL:
        return instrument.first_call_date
    return add_months(
        instrument.issue_date,
        months_between(instrument.issue_date, instrument.first_call_date)
        + instrument.subsequent_call_frequency_months,
    )


def _value_state_core(
    instrument: AT1Instrument,
    state: CallState,
    valuation_date: date,
    discount_rate: float,
    assumed_reset_benchmark_rate: float,
    assumptions: dict[str, str | float],
) -> StateValuationResult:
    """Shared deterministic schedule-and-discounting core."""
    if valuation_date < instrument.issue_date:
        raise ValueError(
            f"valuation_date ({valuation_date}) must be on or after the issue date "
            f"({instrument.issue_date})"
        )
    if valuation_date >= instrument.first_call_date:
        raise ValueError(
            f"valuation_date ({valuation_date}) must be before the first call date "
            f"({instrument.first_call_date}); later valuation dates are out of scope"
        )

    terminal_date = terminal_date_for_state(instrument, state)
    cashflows = generate_coupon_schedule(
        instrument=instrument,
        valuation_date=valuation_date,
        terminal_call_date=terminal_date,
        assumed_reset_benchmark_rate=assumed_reset_benchmark_rate,
    )

    days = pd.to_datetime(cashflows["payment_date"]) - pd.Timestamp(valuation_date)
    years_to_payment = days.dt.days / DAYS_PER_YEAR
    discount_factors = (1.0 + discount_rate) ** -years_to_payment
    cashflows = cashflows.assign(
        years_to_payment=years_to_payment,
        discount_factor=discount_factors,
        present_value=cashflows["total_cashflow"] * discount_factors,
    )
    present_value = float(cashflows["present_value"].sum(skipna=False))
    if not isfinite(present_value):
        raise ValueError("valuation produced a non-finite present value; check the inputs")

    return StateValuationResult(
        state=state,
        terminal_date=terminal_date,
        present_value=present_value,
        model_price_pct_of_notional=100.0 * present_value / instrument.notional,
        num_cashflows=len(cashflows),
        assumptions=assumptions,
        cashflows=cashflows,
    )


def value_state(
    instrument: AT1Instrument,
    state: CallState,
    valuation_date: date,
    flat_discount_rate: float,
    assumed_reset_benchmark_rate: float,
) -> StateValuationResult:
    """Value an instrument under one deterministic call state using a flat rate.

    Parameters
    ----------
    instrument:
        The AT1 instrument to value.
    state:
        Which deterministic call state to assume.
    valuation_date:
        Must be on or after issue and before the first call date. Pricing
        outside that interval is out of scope for this prototype.
    flat_discount_rate:
        Single flat annual discount rate as a decimal (e.g. ``0.08``).
    assumed_reset_benchmark_rate:
        Decimal benchmark rate assumed constant after the first reset.
    """
    if not isfinite(flat_discount_rate):
        raise ValueError(f"flat_discount_rate must be finite, got {flat_discount_rate}")
    if not isfinite(assumed_reset_benchmark_rate):
        raise ValueError(
            f"assumed_reset_benchmark_rate must be finite, got {assumed_reset_benchmark_rate}"
        )
    if flat_discount_rate <= -1.0:
        raise ValueError(f"flat_discount_rate must be greater than -1, got {flat_discount_rate}")

    return _value_state_core(
        instrument=instrument,
        state=state,
        valuation_date=valuation_date,
        discount_rate=flat_discount_rate,
        assumed_reset_benchmark_rate=assumed_reset_benchmark_rate,
        assumptions={
            "discount_mode": "flat",
            "valuation_date": valuation_date.isoformat(),
            "flat_discount_rate": flat_discount_rate,
            "assumed_reset_benchmark_rate": assumed_reset_benchmark_rate,
            "reset_margin_bps": instrument.reset_margin_bps,
            "discounting": f"(1 + r)^-t with t = actual days / {DAYS_PER_YEAR}",
        },
    )


def value_state_from_market(
    instrument: AT1Instrument,
    state: CallState,
    market: MarketAssumptions,
) -> StateValuationResult:
    """Value an instrument under one call state with split risk-free and spread rates.

    Discounting uses ``r = market.risk_free_rate + market.credit_spread`` so
    that risk-free and credit-spread shocks can be varied and attributed
    independently while remaining directly comparable to flat-rate mode.
    """
    return _value_state_core(
        instrument=instrument,
        state=state,
        valuation_date=market.valuation_date,
        discount_rate=market.discount_rate,
        assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate,
        assumptions={
            "discount_mode": "decomposed",
            "valuation_date": market.valuation_date.isoformat(),
            "risk_free_rate": market.risk_free_rate,
            "credit_spread": market.credit_spread,
            "total_discount_rate": market.discount_rate,
            "assumed_reset_benchmark_rate": market.assumed_reset_benchmark_rate,
            "reset_margin_bps": instrument.reset_margin_bps,
            "discounting": f"(1 + r_f + s)^-t with t = actual days / {DAYS_PER_YEAR}",
        },
    )


def value_both_states(
    instrument: AT1Instrument,
    valuation_date: date,
    flat_discount_rate: float,
    assumed_reset_benchmark_rate: float,
) -> dict[CallState, StateValuationResult]:
    """Value an instrument under both deterministic call states (flat-rate mode)."""
    return {
        state: value_state(
            instrument=instrument,
            state=state,
            valuation_date=valuation_date,
            flat_discount_rate=flat_discount_rate,
            assumed_reset_benchmark_rate=assumed_reset_benchmark_rate,
        )
        for state in CallState
    }


def value_both_states_from_market(
    instrument: AT1Instrument,
    market: MarketAssumptions,
) -> dict[CallState, StateValuationResult]:
    """Value an instrument under both deterministic call states (decomposed mode)."""
    return {
        state: value_state_from_market(
            instrument=instrument,
            state=state,
            market=market,
        )
        for state in CallState
    }
