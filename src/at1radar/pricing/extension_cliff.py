"""Extension-cliff workbench: multi-call ladders, call economics, Greeks, and surfaces.

This module generalizes deterministic AT1 state valuation from two fixed states
to arbitrary future call horizons ``0..N-1``, supports seasoned valuation dates
on or after the first call date, adds settlement and accrued-interest
conventions (clean vs. dirty price), computes break-even reset and refinancing
spread thresholds, calculates central-difference risk sensitivities
(``DV01``, ``CS01``, ``Reset-DV01``, ``Net Rate DV01``, ``Yield-to-Call``), and
evaluates 2D rate/spread/reset sensitivity surfaces.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from enum import StrEnum
from math import isfinite
from typing import Any

import pandas as pd

from at1radar import __version__
from at1radar.cashflows.schedule import compute_accrued_interest, generate_coupon_schedule
from at1radar.dates import add_months, months_between
from at1radar.domain.instruments import AT1Instrument
from at1radar.envelope import ResultEnvelope
from at1radar.pricing.state_pricing import DAYS_PER_YEAR, MarketAssumptions

BPS_PER_UNIT = 10_000.0


class SensitivityAxis(StrEnum):
    """Market parameters that can vary along a 2D sensitivity surface."""

    RISK_FREE_RATE = "risk_free_rate"
    CREDIT_SPREAD = "credit_spread"
    RESET_BENCHMARK_RATE = "reset_benchmark_rate"


@dataclass(frozen=True)
class HorizonValuation:
    """Valuation outcome for one deterministic call horizon ``k >= 0``."""

    horizon: int
    call_date: date
    settlement_date: date
    years_to_call: float
    dirty_present_value: float
    accrued_interest: float
    clean_present_value: float
    dirty_price_pct: float
    clean_price_pct: float
    accrued_pct: float
    incremental_extension_pv: float
    incremental_extension_pts: float
    cumulative_extension_pv: float
    cumulative_extension_pts: float
    num_cashflows: int
    cashflows: pd.DataFrame


@dataclass(frozen=True)
class RiskMetrics:
    """Central-difference rate/spread sensitivities and yield-to-call for one horizon."""

    horizon: int
    call_date: date
    dv01: float
    cs01: float
    reset_dv01: float
    net_rate_dv01: float
    dv01_pts: float
    cs01_pts: float
    reset_dv01_pts: float
    net_rate_dv01_pts: float
    yield_to_call: float


@dataclass(frozen=True)
class CallEconomics:
    """Deterministic call-vs-extend economic thresholds between horizon 0 and horizon ``k``."""

    comparison_horizon: int
    base_call_date: date
    extended_call_date: date
    extension_pv_impact: float
    extension_pts_impact: float
    break_even_reset_benchmark_rate: float
    current_reset_benchmark_rate: float
    reset_rate_gap_bps: float
    refinancing_spread_threshold_bps: float
    current_credit_spread_bps: float
    contractual_reset_margin_bps: float
    spread_vs_threshold_bps: float


@dataclass(frozen=True)
class ExtensionLadderResult:
    """Full call-horizon ladder, call economics, and per-horizon sensitivities."""

    instrument: AT1Instrument
    market: MarketAssumptions
    settlement_date: date
    settlement_days: int
    horizons: tuple[HorizonValuation, ...]
    call_economics: CallEconomics | None
    risk_metrics: tuple[RiskMetrics, ...]
    model_version: str

    def to_dataframe(self) -> pd.DataFrame:
        """Return a tidy DataFrame summarizing every call horizon in the ladder."""
        metrics_by_h = {m.horizon: m for m in self.risk_metrics}
        rows: list[dict[str, Any]] = []
        for item in self.horizons:
            risk = metrics_by_h[item.horizon]
            rows.append(
                {
                    "horizon": item.horizon,
                    "call_date": item.call_date,
                    "years_to_call": item.years_to_call,
                    "dirty_price_pct": item.dirty_price_pct,
                    "clean_price_pct": item.clean_price_pct,
                    "accrued_pct": item.accrued_pct,
                    "dirty_present_value": item.dirty_present_value,
                    "clean_present_value": item.clean_present_value,
                    "incremental_extension_pts": item.incremental_extension_pts,
                    "cumulative_extension_pts": item.cumulative_extension_pts,
                    "dv01_pts": risk.dv01_pts,
                    "cs01_pts": risk.cs01_pts,
                    "reset_dv01_pts": risk.reset_dv01_pts,
                    "net_rate_dv01_pts": risk.net_rate_dv01_pts,
                    "yield_to_call": risk.yield_to_call,
                    "num_cashflows": item.num_cashflows,
                }
            )
        return pd.DataFrame(rows)

    def to_envelope(self) -> ResultEnvelope:
        """Package the extension ladder into a versioned :class:`ResultEnvelope`."""
        ccy = self.instrument.currency.value
        metrics_by_h = {m.horizon: m for m in self.risk_metrics}
        horizon_records = [
            {
                "horizon": h.horizon,
                "call_date": h.call_date.isoformat(),
                "years_to_call": h.years_to_call,
                "dirty_present_value": h.dirty_present_value,
                "accrued_interest": h.accrued_interest,
                "clean_present_value": h.clean_present_value,
                "dirty_price_pct": h.dirty_price_pct,
                "clean_price_pct": h.clean_price_pct,
                "accrued_pct": h.accrued_pct,
                "incremental_extension_pv": h.incremental_extension_pv,
                "incremental_extension_pts": h.incremental_extension_pts,
                "cumulative_extension_pv": h.cumulative_extension_pv,
                "cumulative_extension_pts": h.cumulative_extension_pts,
                "num_cashflows": h.num_cashflows,
                "risk_metrics": {
                    "dv01": metrics_by_h[h.horizon].dv01,
                    "cs01": metrics_by_h[h.horizon].cs01,
                    "reset_dv01": metrics_by_h[h.horizon].reset_dv01,
                    "net_rate_dv01": metrics_by_h[h.horizon].net_rate_dv01,
                    "dv01_pts": metrics_by_h[h.horizon].dv01_pts,
                    "cs01_pts": metrics_by_h[h.horizon].cs01_pts,
                    "reset_dv01_pts": metrics_by_h[h.horizon].reset_dv01_pts,
                    "net_rate_dv01_pts": metrics_by_h[h.horizon].net_rate_dv01_pts,
                    "yield_to_call": metrics_by_h[h.horizon].yield_to_call,
                },
            }
            for h in self.horizons
        ]
        econ_payload: dict[str, Any] | None = None
        if self.call_economics is not None:
            e = self.call_economics
            econ_payload = {
                "comparison_horizon": e.comparison_horizon,
                "base_call_date": e.base_call_date.isoformat(),
                "extended_call_date": e.extended_call_date.isoformat(),
                "extension_pv_impact": e.extension_pv_impact,
                "extension_pts_impact": e.extension_pts_impact,
                "break_even_reset_benchmark_rate": e.break_even_reset_benchmark_rate,
                "current_reset_benchmark_rate": e.current_reset_benchmark_rate,
                "reset_rate_gap_bps": e.reset_rate_gap_bps,
                "refinancing_spread_threshold_bps": e.refinancing_spread_threshold_bps,
                "current_credit_spread_bps": e.current_credit_spread_bps,
                "contractual_reset_margin_bps": e.contractual_reset_margin_bps,
                "spread_vs_threshold_bps": e.spread_vs_threshold_bps,
            }

        return ResultEnvelope(
            kind="extension_ladder",
            as_of_date=self.market.valuation_date,
            source={
                "instrument_id": self.instrument.instrument_id,
                "isin": self.instrument.isin,
                "is_synthetic": self.instrument.is_synthetic,
                "terms_source": self.instrument.terms_source,
                "terms_source_url": self.instrument.terms_source_url,
                "terms_source_sha256": self.instrument.terms_source_sha256,
                "terms_verified_date": self.instrument.terms_verified_date.isoformat(),
                "trigger_basis": (
                    self.instrument.trigger_basis.value
                    if self.instrument.trigger_basis is not None
                    else None
                ),
            },
            units={
                "present_value": ccy,
                "price": "pct_of_notional",
                "rates": "decimal_per_annum",
                "spreads": "bps",
                "sensitivities": f"{ccy}_per_1bp_and_pts_per_1bp",
            },
            assumptions={
                "valuation_date": self.market.valuation_date.isoformat(),
                "settlement_date": self.settlement_date.isoformat(),
                "settlement_days": self.settlement_days,
                "risk_free_rate": self.market.risk_free_rate,
                "credit_spread": self.market.credit_spread,
                "total_discount_rate": self.market.discount_rate,
                "assumed_reset_benchmark_rate": self.market.assumed_reset_benchmark_rate,
                "discounting": f"(1 + r_f + s)^-t with t = actual days / {DAYS_PER_YEAR}",
            },
            payload={
                "instrument": self.instrument.model_dump(mode="json"),
                "horizons": horizon_records,
                "call_economics": econ_payload,
            },
            model_version=self.model_version,
        )


@dataclass(frozen=True)
class SensitivitySurface:
    """2D valuation and extension-impact grid across two market parameters."""

    instrument_id: str
    x_axis: SensitivityAxis
    y_axis: SensitivityAxis
    x_values: tuple[float, ...]
    y_values: tuple[float, ...]
    horizon: int
    dirty_price_grid_pct: tuple[tuple[float, ...], ...]
    clean_price_grid_pct: tuple[tuple[float, ...], ...]
    extension_impact_grid_pts: tuple[tuple[float, ...], ...]
    table: pd.DataFrame


def settlement_date_for(valuation_date: date, settlement_days: int = 0) -> date:
    """Return the settlement date as ``valuation_date + settlement_days`` calendar days."""
    if settlement_days < 0:
        raise ValueError(f"settlement_days must be non-negative, got {settlement_days}")
    return valuation_date + timedelta(days=settlement_days)


def call_date_for_horizon(
    instrument: AT1Instrument,
    horizon: int,
    *,
    settlement_date: date,
) -> date:
    """Return the contractual call date at ``horizon`` steps after the next eligible call.

    Horizon ``0`` is the earliest contractual call date strictly after
    ``settlement_date`` (which is ``instrument.first_call_date`` whenever
    ``settlement_date < instrument.first_call_date``, or the next upcoming
    subsequent call date for seasoned instruments on or after first call).
    All dates are anchored at ``instrument.issue_date`` so month-end schedules
    stay aligned with contractual coupon payment dates.
    """
    if horizon < 0:
        raise ValueError(f"horizon must be non-negative, got {horizon}")
    if settlement_date < instrument.issue_date:
        raise ValueError(
            f"settlement_date ({settlement_date}) must be on or after issue_date "
            f"({instrument.issue_date})"
        )

    first_call_months = months_between(instrument.issue_date, instrument.first_call_date)
    step = instrument.subsequent_call_frequency_months

    skip = 0
    while add_months(instrument.issue_date, first_call_months + skip * step) <= settlement_date:
        skip += 1

    return add_months(instrument.issue_date, first_call_months + (skip + horizon) * step)


def solve_yield_to_call(
    cashflows: pd.DataFrame,
    target_dirty_pv: float,
    *,
    tol: float = 1e-12,
    max_iter: int = 200,
) -> float:
    """Solve annualized yield ``y`` such that ``sum(CF_i * (1 + y)^(-t_i)) == target_dirty_pv``.

    Uses safeguarded bisection on ``y > -1`` so convergence is deterministic
    and independent of starting guesses.
    """
    if not isfinite(target_dirty_pv) or target_dirty_pv <= 0.0:
        raise ValueError(f"target_dirty_pv must be finite and positive, got {target_dirty_pv}")
    if cashflows.empty:
        raise ValueError("cannot solve yield_to_call on an empty cash-flow schedule")

    times: list[float] = [float(t) for t in cashflows["years_to_payment"].tolist()]
    amounts: list[float] = [float(c) for c in cashflows["total_cashflow"].tolist()]

    def _pv_diff(rate: float) -> float:
        return (
            sum(c * ((1.0 + rate) ** -t) for c, t in zip(amounts, times, strict=True))
            - target_dirty_pv
        )

    low = -0.95
    high = 1.0
    while _pv_diff(high) > 0.0 and high < 100.0:
        high *= 2.0
    if _pv_diff(low) < 0.0 or _pv_diff(high) > 0.0:
        raise ValueError("yield_to_call root is outside the supported bracket (-0.95, 100.0)")

    for _ in range(max_iter):
        mid = 0.5 * (low + high)
        val = _pv_diff(mid)
        if abs(val) <= tol or (high - low) <= tol:
            return mid
        if val > 0.0:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


def value_at_call_horizon(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    horizon: int,
    *,
    settlement_days: int = 0,
) -> HorizonValuation:
    """Value an AT1 instrument assuming redemption at call horizon ``k >= 0``.

    Supports both pre-first-call and seasoned (post-first-call) valuation dates
    and returns both dirty and clean (ex-accrued) values discounted to the
    settlement date.
    """
    settlement = settlement_date_for(market.valuation_date, settlement_days)
    if settlement < instrument.issue_date:
        raise ValueError(
            f"settlement_date ({settlement}) must be on or after the issue date "
            f"({instrument.issue_date})"
        )

    call_date = call_date_for_horizon(instrument, horizon, settlement_date=settlement)
    schedule = generate_coupon_schedule(
        instrument=instrument,
        valuation_date=settlement,
        terminal_call_date=call_date,
        assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate,
    )

    days = pd.to_datetime(schedule["payment_date"]) - pd.Timestamp(settlement)
    years_to_payment = days.dt.days / DAYS_PER_YEAR
    discount_factors = (1.0 + market.discount_rate) ** -years_to_payment
    cashflows = schedule.assign(
        years_to_payment=years_to_payment,
        discount_factor=discount_factors,
        present_value=schedule["total_cashflow"] * discount_factors,
    )

    dirty_pv = float(cashflows["present_value"].sum(skipna=False))
    if not isfinite(dirty_pv):
        raise ValueError("valuation produced a non-finite present value; check the inputs")

    accrued_interest, _, _, _ = compute_accrued_interest(
        instrument=instrument,
        settlement_date=settlement,
        assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate,
    )
    clean_pv = dirty_pv - accrued_interest
    notional = instrument.notional

    return HorizonValuation(
        horizon=horizon,
        call_date=call_date,
        settlement_date=settlement,
        years_to_call=(call_date - settlement).days / DAYS_PER_YEAR,
        dirty_present_value=dirty_pv,
        accrued_interest=accrued_interest,
        clean_present_value=clean_pv,
        dirty_price_pct=100.0 * dirty_pv / notional,
        clean_price_pct=100.0 * clean_pv / notional,
        accrued_pct=100.0 * accrued_interest / notional,
        incremental_extension_pv=0.0,
        incremental_extension_pts=0.0,
        cumulative_extension_pv=0.0,
        cumulative_extension_pts=0.0,
        num_cashflows=len(cashflows),
        cashflows=cashflows,
    )


def break_even_reset_benchmark_rate(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    *,
    horizon: int = 1,
    settlement_days: int = 0,
) -> float:
    """Exact reset benchmark rate ``b*`` where ``PV(horizon) == PV(0)``.

    Because post-reset coupon cash flows are linear in the assumed reset
    benchmark rate, ``b*`` has an exact closed-form solution for both
    pre-first-call and seasoned instruments.
    """
    if horizon < 1:
        raise ValueError(f"horizon must be at least 1 to compute break-even reset, got {horizon}")

    zero_reset_market = replace(market, assumed_reset_benchmark_rate=0.0)
    h0 = value_at_call_horizon(instrument, zero_reset_market, 0, settlement_days=settlement_days)
    hk = value_at_call_horizon(
        instrument, zero_reset_market, horizon, settlement_days=settlement_days
    )

    def _post_reset_annuity(cf: pd.DataFrame) -> float:
        post = cf[cf["is_post_reset"]]
        if post.empty:
            return 0.0
        return float((instrument.notional * post["year_fraction"] * post["discount_factor"]).sum())

    slope_diff = _post_reset_annuity(hk.cashflows) - _post_reset_annuity(h0.cashflows)
    if slope_diff <= 0.0:
        raise ValueError("cannot compute break-even reset rate: no incremental post-reset coupons")

    return (h0.dirty_present_value - hk.dirty_present_value) / slope_diff


def refinancing_spread_threshold_bps(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    *,
    horizon: int = 1,
    settlement_days: int = 0,
    tol: float = 1e-12,
    max_iter: int = 200,
) -> float:
    """Credit spread ``s*`` (in bps) where ``PV(horizon, s*) == PV(0, s*)``.

    Above ``s*``, extending to ``horizon`` reduces dirty PV relative to calling
    at horizon 0 (i.e., refinancing at current market spread would cost the
    issuer more than leaving the bond outstanding at its reset coupon).
    """
    if horizon < 1:
        raise ValueError(
            f"horizon must be at least 1 to compute refinancing spread threshold, got {horizon}"
        )

    def _ext_diff(credit_spread: float) -> float:
        test_market = replace(market, credit_spread=credit_spread)
        v0 = value_at_call_horizon(
            instrument, test_market, 0, settlement_days=settlement_days
        ).dirty_present_value
        vk = value_at_call_horizon(
            instrument, test_market, horizon, settlement_days=settlement_days
        ).dirty_present_value
        return vk - v0

    # Keep r_f + s strictly above -1.
    low = -market.risk_free_rate - 0.90
    high = 1.0
    while _ext_diff(high) > 0.0 and high < 50.0:
        high *= 2.0

    f_low = _ext_diff(low)
    f_high = _ext_diff(high)
    if f_low < 0.0 or f_high > 0.0:
        raise ValueError(
            "refinancing spread threshold does not exist in the supported spread range"
        )

    for _ in range(max_iter):
        mid = 0.5 * (low + high)
        f_mid = _ext_diff(mid)
        if abs(f_mid) <= tol or (high - low) <= 1e-14:
            return mid * BPS_PER_UNIT
        if f_mid > 0.0:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high) * BPS_PER_UNIT


def compute_call_economics(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    *,
    horizon: int = 1,
    settlement_days: int = 0,
) -> CallEconomics:
    """Compute call-vs-extend thresholds comparing ``horizon`` against horizon 0."""
    h0 = value_at_call_horizon(instrument, market, 0, settlement_days=settlement_days)
    hk = value_at_call_horizon(instrument, market, horizon, settlement_days=settlement_days)
    be_reset = break_even_reset_benchmark_rate(
        instrument, market, horizon=horizon, settlement_days=settlement_days
    )
    refi_spread_bps = refinancing_spread_threshold_bps(
        instrument, market, horizon=horizon, settlement_days=settlement_days
    )
    current_spread_bps = market.credit_spread * BPS_PER_UNIT
    ext_pv = hk.dirty_present_value - h0.dirty_present_value
    ext_pts = hk.dirty_price_pct - h0.dirty_price_pct

    return CallEconomics(
        comparison_horizon=horizon,
        base_call_date=h0.call_date,
        extended_call_date=hk.call_date,
        extension_pv_impact=ext_pv,
        extension_pts_impact=ext_pts,
        break_even_reset_benchmark_rate=be_reset,
        current_reset_benchmark_rate=market.assumed_reset_benchmark_rate,
        reset_rate_gap_bps=(market.assumed_reset_benchmark_rate - be_reset) * BPS_PER_UNIT,
        refinancing_spread_threshold_bps=refi_spread_bps,
        current_credit_spread_bps=current_spread_bps,
        contractual_reset_margin_bps=instrument.reset_margin_bps,
        spread_vs_threshold_bps=current_spread_bps - refi_spread_bps,
    )


def compute_risk_metrics(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    horizon: int = 0,
    *,
    settlement_days: int = 0,
    bump_bps: float = 1.0,
) -> RiskMetrics:
    """Compute central-difference DV01, CS01, Reset-DV01, Net Rate DV01, and YTC."""
    if not isfinite(bump_bps) or bump_bps <= 0.0:
        raise ValueError(f"bump_bps must be finite and positive, got {bump_bps}")

    bump = bump_bps / BPS_PER_UNIT
    base = value_at_call_horizon(instrument, market, horizon, settlement_days=settlement_days)

    def _pv(m: MarketAssumptions) -> float:
        return value_at_call_horizon(
            instrument, m, horizon, settlement_days=settlement_days
        ).dirty_present_value

    dv01 = (
        _pv(replace(market, risk_free_rate=market.risk_free_rate + bump))
        - _pv(replace(market, risk_free_rate=market.risk_free_rate - bump))
    ) / (2.0 * bump_bps)
    cs01 = (
        _pv(replace(market, credit_spread=market.credit_spread + bump))
        - _pv(replace(market, credit_spread=market.credit_spread - bump))
    ) / (2.0 * bump_bps)
    reset_dv01 = (
        _pv(
            replace(market, assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate + bump)
        )
        - _pv(
            replace(market, assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate - bump)
        )
    ) / (2.0 * bump_bps)
    net_rate_dv01 = (
        _pv(
            replace(
                market,
                risk_free_rate=market.risk_free_rate + bump,
                assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate + bump,
            )
        )
        - _pv(
            replace(
                market,
                risk_free_rate=market.risk_free_rate - bump,
                assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate - bump,
            )
        )
    ) / (2.0 * bump_bps)

    notional = instrument.notional
    ytc = solve_yield_to_call(base.cashflows, base.dirty_present_value)

    return RiskMetrics(
        horizon=horizon,
        call_date=base.call_date,
        dv01=dv01,
        cs01=cs01,
        reset_dv01=reset_dv01,
        net_rate_dv01=net_rate_dv01,
        dv01_pts=100.0 * dv01 / notional,
        cs01_pts=100.0 * cs01 / notional,
        reset_dv01_pts=100.0 * reset_dv01 / notional,
        net_rate_dv01_pts=100.0 * net_rate_dv01 / notional,
        yield_to_call=ytc,
    )


def build_extension_ladder(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    *,
    num_horizons: int = 5,
    settlement_days: int = 0,
) -> ExtensionLadderResult:
    """Build a call-horizon extension ladder across horizons ``0..num_horizons-1``."""
    if num_horizons < 1:
        raise ValueError(f"num_horizons must be at least 1, got {num_horizons}")

    settlement = settlement_date_for(market.valuation_date, settlement_days)
    raw_horizons = [
        value_at_call_horizon(instrument, market, h, settlement_days=settlement_days)
        for h in range(num_horizons)
    ]

    h0 = raw_horizons[0]
    linked: list[HorizonValuation] = []
    for idx, current in enumerate(raw_horizons):
        prev = raw_horizons[idx - 1] if idx > 0 else current
        incr_pv = current.dirty_present_value - prev.dirty_present_value
        incr_pts = current.dirty_price_pct - prev.dirty_price_pct
        cum_pv = current.dirty_present_value - h0.dirty_present_value
        cum_pts = current.dirty_price_pct - h0.dirty_price_pct
        linked.append(
            replace(
                current,
                incremental_extension_pv=incr_pv,
                incremental_extension_pts=incr_pts,
                cumulative_extension_pv=cum_pv,
                cumulative_extension_pts=cum_pts,
            )
        )

    risk_metrics = tuple(
        compute_risk_metrics(instrument, market, h, settlement_days=settlement_days)
        for h in range(num_horizons)
    )
    economics = (
        compute_call_economics(instrument, market, horizon=1, settlement_days=settlement_days)
        if num_horizons >= 2
        else None
    )

    return ExtensionLadderResult(
        instrument=instrument,
        market=market,
        settlement_date=settlement,
        settlement_days=settlement_days,
        horizons=tuple(linked),
        call_economics=economics,
        risk_metrics=risk_metrics,
        model_version=__version__,
    )


def _with_axis_value(
    market: MarketAssumptions,
    axis: SensitivityAxis,
    value: float,
) -> MarketAssumptions:
    if axis is SensitivityAxis.RISK_FREE_RATE:
        return replace(market, risk_free_rate=value)
    if axis is SensitivityAxis.CREDIT_SPREAD:
        return replace(market, credit_spread=value)
    return replace(market, assumed_reset_benchmark_rate=value)


def compute_sensitivity_surface(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    *,
    x_axis: SensitivityAxis,
    y_axis: SensitivityAxis,
    x_values: Sequence[float],
    y_values: Sequence[float],
    horizon: int = 1,
    settlement_days: int = 0,
) -> SensitivitySurface:
    """Evaluate dirty price, clean price, and extension impact on a 2D parameter grid."""
    if x_axis is y_axis:
        raise ValueError(f"x_axis and y_axis must be distinct, both were '{x_axis.value}'")
    if not x_values or not y_values:
        raise ValueError("x_values and y_values must both be non-empty")
    if horizon < 0:
        raise ValueError(f"horizon must be non-negative, got {horizon}")

    xs = tuple(float(v) for v in x_values)
    ys = tuple(float(v) for v in y_values)

    dirty_rows: list[tuple[float, ...]] = []
    clean_rows: list[tuple[float, ...]] = []
    ext_rows: list[tuple[float, ...]] = []
    records: list[dict[str, float]] = []

    for y_val in ys:
        dirty_row: list[float] = []
        clean_row: list[float] = []
        ext_row: list[float] = []
        for x_val in xs:
            point_market = _with_axis_value(_with_axis_value(market, x_axis, x_val), y_axis, y_val)
            h0 = value_at_call_horizon(instrument, point_market, 0, settlement_days=settlement_days)
            hk = (
                h0
                if horizon == 0
                else value_at_call_horizon(
                    instrument, point_market, horizon, settlement_days=settlement_days
                )
            )
            ext_pts = hk.dirty_price_pct - h0.dirty_price_pct
            dirty_row.append(hk.dirty_price_pct)
            clean_row.append(hk.clean_price_pct)
            ext_row.append(ext_pts)
            records.append(
                {
                    "x_value": x_val,
                    "y_value": y_val,
                    "dirty_price_pct": hk.dirty_price_pct,
                    "clean_price_pct": hk.clean_price_pct,
                    "extension_impact_pts": ext_pts,
                }
            )
        dirty_rows.append(tuple(dirty_row))
        clean_rows.append(tuple(clean_row))
        ext_rows.append(tuple(ext_row))

    return SensitivitySurface(
        instrument_id=instrument.instrument_id,
        x_axis=x_axis,
        y_axis=y_axis,
        x_values=xs,
        y_values=ys,
        horizon=horizon,
        dirty_price_grid_pct=tuple(dirty_rows),
        clean_price_grid_pct=tuple(clean_rows),
        extension_impact_grid_pts=tuple(ext_rows),
        table=pd.DataFrame(records),
    )
