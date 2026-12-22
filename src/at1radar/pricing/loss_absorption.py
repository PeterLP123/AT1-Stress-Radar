"""Deterministic AT1 coupon-cancellation and contractual loss-absorption states.

This module models transparent, deterministic cash-flow consequences of four
capital-stress events without assigning opaque probabilities or recovery
forecasts:

- ``coupon_cancellation``: non-cumulative omission of ``k`` scheduled coupons
  on/after ``event_date`` (zero recovery).
- ``temporary_write_down``: notional haircut on/after ``event_date`` reducing
  both subsequent coupons and redemption principal, with optional deterministic
  write-up on ``write_up_date``.
- ``permanent_write_down``: irreversible notional haircut on/after ``event_date``.
- ``equity_conversion``: stops bond cash flows after ``event_date`` and records
  an explicit user-supplied conversion payoff fraction at ``event_date``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from math import isfinite

import pandas as pd

from at1radar import __version__
from at1radar.domain.instruments import AT1Instrument, LossAbsorptionType
from at1radar.envelope import ResultEnvelope
from at1radar.pricing.extension_cliff import (
    HorizonValuation,
    settlement_date_for,
    value_at_call_horizon,
)
from at1radar.pricing.state_pricing import DAYS_PER_YEAR, MarketAssumptions


class LossAbsorptionEvent(StrEnum):
    """Deterministic capital-action or distribution-restriction event types."""

    COUPON_CANCELLATION = "coupon_cancellation"
    TEMPORARY_WRITE_DOWN = "temporary_write_down"
    PERMANENT_WRITE_DOWN = "permanent_write_down"
    EQUITY_CONVERSION = "equity_conversion"


@dataclass(frozen=True)
class LossAbsorptionSpec:
    """Explicit deterministic parameters for one AT1 loss-absorption state."""

    event_type: LossAbsorptionEvent
    event_date: date
    cancelled_coupon_periods: int = 0
    write_down_fraction: float = 0.0
    write_up_date: date | None = None
    write_up_fraction: float = 0.0
    conversion_recovery_pct_of_notional: float | None = None

    def __post_init__(self) -> None:
        if self.cancelled_coupon_periods < 0:
            raise ValueError(
                f"cancelled_coupon_periods must be >= 0, got {self.cancelled_coupon_periods}"
            )
        if not isfinite(self.write_down_fraction) or not (0.0 <= self.write_down_fraction <= 1.0):
            raise ValueError(
                f"write_down_fraction must be in [0, 1], got {self.write_down_fraction}"
            )
        if not isfinite(self.write_up_fraction) or not (0.0 <= self.write_up_fraction <= 1.0):
            raise ValueError(f"write_up_fraction must be in [0, 1], got {self.write_up_fraction}")

        if self.event_type is LossAbsorptionEvent.COUPON_CANCELLATION:
            if self.cancelled_coupon_periods < 1:
                raise ValueError("coupon_cancellation requires cancelled_coupon_periods >= 1")
        elif self.event_type is LossAbsorptionEvent.PERMANENT_WRITE_DOWN:
            if self.write_down_fraction <= 0.0:
                raise ValueError("permanent_write_down requires write_down_fraction > 0")
            if self.write_up_date is not None or self.write_up_fraction > 0.0:
                raise ValueError("permanent_write_down cannot include a write-up")
        elif self.event_type is LossAbsorptionEvent.TEMPORARY_WRITE_DOWN:
            if self.write_down_fraction <= 0.0:
                raise ValueError("temporary_write_down requires write_down_fraction > 0")
            if self.write_up_fraction > self.write_down_fraction:
                raise ValueError(
                    f"write_up_fraction ({self.write_up_fraction}) cannot exceed "
                    f"write_down_fraction ({self.write_down_fraction})"
                )
            if self.write_up_fraction > 0.0 and self.write_up_date is None:
                raise ValueError(
                    "temporary_write_down with write_up_fraction > 0 needs write_up_date"
                )
            if self.write_up_date is not None and self.write_up_date <= self.event_date:
                raise ValueError("write_up_date must be strictly after event_date")
        elif self.event_type is LossAbsorptionEvent.EQUITY_CONVERSION:
            rec = self.conversion_recovery_pct_of_notional
            if rec is None or not isfinite(rec) or not (0.0 <= rec <= 1.0):
                raise ValueError(
                    "equity_conversion requires conversion_recovery_pct_of_notional in [0, 1]"
                )


@dataclass(frozen=True)
class LossAbsorptionValuationResult:
    """Comparison of unshocked baseline vs. deterministic loss-absorption state."""

    instrument: AT1Instrument
    market: MarketAssumptions
    spec: LossAbsorptionSpec
    horizon: int
    settlement_date: date
    baseline: HorizonValuation
    stressed_dirty_pv: float
    stressed_dirty_price_pct: float
    pv_loss: float
    price_loss_pts: float
    stressed_cashflows: pd.DataFrame
    mechanism_matches_contract: bool
    notes: tuple[str, ...]
    model_version: str = __version__

    def to_envelope(self) -> ResultEnvelope:
        """Package the loss-absorption valuation into a versioned :class:`ResultEnvelope`."""
        ccy = self.instrument.currency.value
        return ResultEnvelope(
            kind="loss_absorption_valuation",
            as_of_date=self.market.valuation_date,
            source={
                "instrument_id": self.instrument.instrument_id,
                "is_synthetic": self.instrument.is_synthetic,
                "contractual_loss_absorption": self.instrument.loss_absorption_type.value,
                "coupon_discretion": self.instrument.coupon_discretion,
            },
            units={
                "present_value": ccy,
                "price": "pct_of_notional",
            },
            assumptions={
                "valuation_date": self.market.valuation_date.isoformat(),
                "settlement_date": self.settlement_date.isoformat(),
                "horizon": self.horizon,
                "event_type": self.spec.event_type.value,
                "event_date": self.spec.event_date.isoformat(),
                "cancelled_coupon_periods": self.spec.cancelled_coupon_periods,
                "write_down_fraction": self.spec.write_down_fraction,
                "write_up_date": (
                    self.spec.write_up_date.isoformat()
                    if self.spec.write_up_date is not None
                    else None
                ),
                "write_up_fraction": self.spec.write_up_fraction,
                "conversion_recovery_pct_of_notional": (
                    self.spec.conversion_recovery_pct_of_notional
                ),
                "discount_rate": self.market.discount_rate,
            },
            payload={
                "baseline_dirty_pv": self.baseline.dirty_present_value,
                "baseline_dirty_price_pct": self.baseline.dirty_price_pct,
                "stressed_dirty_pv": self.stressed_dirty_pv,
                "stressed_dirty_price_pct": self.stressed_dirty_price_pct,
                "pv_loss": self.pv_loss,
                "price_loss_pts": self.price_loss_pts,
                "mechanism_matches_contract": self.mechanism_matches_contract,
                "notes": list(self.notes),
                "num_stressed_cashflows": len(self.stressed_cashflows),
            },
            model_version=self.model_version,
        )


def _mechanism_matches(instrument: AT1Instrument, event_type: LossAbsorptionEvent) -> bool:
    if event_type is LossAbsorptionEvent.COUPON_CANCELLATION:
        return instrument.coupon_discretion
    mapping = {
        LossAbsorptionEvent.TEMPORARY_WRITE_DOWN: LossAbsorptionType.TEMPORARY_WRITE_DOWN,
        LossAbsorptionEvent.PERMANENT_WRITE_DOWN: LossAbsorptionType.PERMANENT_WRITE_DOWN,
        LossAbsorptionEvent.EQUITY_CONVERSION: LossAbsorptionType.EQUITY_CONVERSION,
    }
    return instrument.loss_absorption_type is mapping[event_type]


def value_loss_absorption_state(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    spec: LossAbsorptionSpec,
    *,
    horizon: int = 1,
    settlement_days: int = 0,
    allow_counterfactual_mechanism: bool = False,
) -> LossAbsorptionValuationResult:
    """Value an AT1 under a deterministic coupon-cancellation or loss-absorption event."""
    settlement = settlement_date_for(market.valuation_date, settlement_days)
    baseline = value_at_call_horizon(
        instrument, market, horizon=horizon, settlement_days=settlement_days
    )
    matches = _mechanism_matches(instrument, spec.event_type)
    if not matches and not allow_counterfactual_mechanism:
        raise ValueError(
            f"event '{spec.event_type.value}' does not match instrument contractual terms "
            f"(loss_absorption_type='{instrument.loss_absorption_type.value}', "
            f"coupon_discretion={instrument.coupon_discretion}); pass "
            "allow_counterfactual_mechanism=True to override"
        )

    notes: list[str] = []
    if not matches:
        notes.append(
            f"Counterfactual override: simulated '{spec.event_type.value}' on an instrument "
            f"with contractual loss_absorption_type='{instrument.loss_absorption_type.value}'."
        )

    df = baseline.cashflows.copy()
    if spec.event_type is LossAbsorptionEvent.COUPON_CANCELLATION:
        cancelled_left = spec.cancelled_coupon_periods
        new_coupons: list[float] = []
        for payment_date, coupon_cf in zip(
            df["payment_date"].tolist(), df["coupon_cashflow"].tolist(), strict=True
        ):
            if payment_date >= spec.event_date and cancelled_left > 0:
                new_coupons.append(0.0)
                cancelled_left -= 1
            else:
                new_coupons.append(float(coupon_cf))
        df["coupon_cashflow"] = new_coupons
        df["total_cashflow"] = df["coupon_cashflow"] + df["principal_cashflow"]
        df["present_value"] = df["total_cashflow"] * df["discount_factor"]
        notes.append(
            "Coupons cancelled non-cumulatively (zero recovery) under discretionary/MDA stress."
        )

    elif spec.event_type in (
        LossAbsorptionEvent.PERMANENT_WRITE_DOWN,
        LossAbsorptionEvent.TEMPORARY_WRITE_DOWN,
    ):
        reduced_factor = 1.0 - spec.write_down_fraction
        restored_factor = 1.0 - spec.write_down_fraction + spec.write_up_fraction
        factors: list[float] = []
        for payment_date in df["payment_date"].tolist():
            if payment_date < spec.event_date:
                factors.append(1.0)
            elif (
                spec.event_type is LossAbsorptionEvent.TEMPORARY_WRITE_DOWN
                and spec.write_up_date is not None
                and payment_date >= spec.write_up_date
            ):
                factors.append(restored_factor)
            else:
                factors.append(reduced_factor)
        factor_series = pd.Series(factors, index=df.index, dtype=float)
        df["coupon_cashflow"] = df["coupon_cashflow"] * factor_series
        df["principal_cashflow"] = df["principal_cashflow"] * factor_series
        df["total_cashflow"] = df["coupon_cashflow"] + df["principal_cashflow"]
        df["present_value"] = df["total_cashflow"] * df["discount_factor"]
        notes.append(
            f"Deterministic {spec.event_type.value}: {spec.write_down_fraction:.1%} notional "
            f"haircut from {spec.event_date}."
        )

    else:  # EQUITY_CONVERSION
        assert spec.conversion_recovery_pct_of_notional is not None
        pre_df = df[df["payment_date"] < spec.event_date].copy()
        # Any scheduled coupon strictly before event_date survives; principal does not.
        pre_df["principal_cashflow"] = 0.0
        pre_df["total_cashflow"] = pre_df["coupon_cashflow"]
        pre_df["present_value"] = pre_df["total_cashflow"] * pre_df["discount_factor"]

        conv_payoff = instrument.notional * spec.conversion_recovery_pct_of_notional
        conv_days = max(0, (spec.event_date - settlement).days)
        conv_years = conv_days / DAYS_PER_YEAR
        conv_df_factor = (1.0 + market.discount_rate) ** -conv_years
        conv_row = pd.DataFrame(
            [
                {
                    "payment_date": spec.event_date,
                    "period_start": spec.event_date,
                    "period_end": spec.event_date,
                    "year_fraction": 0.0,
                    "coupon_rate": 0.0,
                    "coupon_cashflow": 0.0,
                    "principal_cashflow": conv_payoff,
                    "total_cashflow": conv_payoff,
                    "is_post_reset": spec.event_date >= instrument.first_call_date,
                    "years_to_payment": conv_years,
                    "discount_factor": conv_df_factor,
                    "present_value": conv_payoff * conv_df_factor,
                }
            ]
        )
        df = pd.concat([pre_df, conv_row], ignore_index=True)
        notes.append(
            "Deterministic equity conversion: explicit user-supplied conversion payoff "
            f"({spec.conversion_recovery_pct_of_notional:.1%} of notional at {spec.event_date}), "
            "not a recovery estimate."
        )

    stressed_pv = float(df["present_value"].sum(skipna=False))
    stressed_price_pct = 100.0 * stressed_pv / instrument.notional
    pv_loss = stressed_pv - baseline.dirty_present_value
    price_loss_pts = stressed_price_pct - baseline.dirty_price_pct

    return LossAbsorptionValuationResult(
        instrument=instrument,
        market=market,
        spec=spec,
        horizon=horizon,
        settlement_date=settlement,
        baseline=baseline,
        stressed_dirty_pv=stressed_pv,
        stressed_dirty_price_pct=stressed_price_pct,
        pv_loss=pv_loss,
        price_loss_pts=price_loss_pts,
        stressed_cashflows=df,
        mechanism_matches_contract=matches,
        notes=tuple(notes),
    )
