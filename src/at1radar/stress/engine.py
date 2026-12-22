"""Deterministic scenario stress engine and order-independent factor attribution.

Methodology
-----------
Given a base market state ``(rf_0, cs_0, reset_0, call_0)`` and a
:class:`~at1radar.domain.scenarios.Scenario` producing a stressed state
``(rf_1, cs_1, reset_1, call_1)``:

1. Direct revaluation produces ``V_base`` and ``V_stressed``, with total change
   ``delta_V = V_stressed - V_base``.
2. Each modelled shock channel is evaluated **standalone** (one at a time from
   the base state), so attribution is completely symmetric and order-independent:

   - ``risk_free_rate``: ``V(rf_1, cs_0, reset_0, call_0) - V_base``
   - ``credit_spread``: ``V(rf_0, cs_1, reset_0, call_0) - V_base``
   - ``reset_rate``: ``V(rf_0, cs_0, reset_1, call_0) - V_base``
   - ``call_state``: ``V(rf_0, cs_0, reset_0, call_1) - V_base``

3. Any joint convexity / duration-extension amplification is reported explicitly
   as ``interaction = delta_V - sum(standalone impacts)``.

By construction, the standalone effects plus the explicit interaction term
reconcile identically to the direct stressed revaluation.

Equity and CET1 shocks on a scenario are preserved as
:class:`InformationalShock` records and are **not** applied to cash flows or
discounting until an as-of-dated issuer capital state is modelled.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from at1radar import __version__
from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState, Scenario
from at1radar.pricing.state_pricing import (
    MarketAssumptions,
    StateValuationResult,
    value_state_from_market,
)

BPS_PER_UNIT = 10_000.0
ATTRIBUTION_METHOD = "standalone_with_explicit_interaction"


class AttributionFactor(StrEnum):
    """Named factor channels in a stress-test value decomposition."""

    RISK_FREE_RATE = "risk_free_rate"
    CREDIT_SPREAD = "credit_spread"
    RESET_RATE = "reset_rate"
    CALL_STATE = "call_state"
    INTERACTION = "interaction"


_FACTOR_LABELS: dict[AttributionFactor, str] = {
    AttributionFactor.RISK_FREE_RATE: "Risk-free rate shock",
    AttributionFactor.CREDIT_SPREAD: "Credit spread shock",
    AttributionFactor.RESET_RATE: "Reset benchmark shock",
    AttributionFactor.CALL_STATE: "Call / extension state change",
    AttributionFactor.INTERACTION: "Nonlinear cross-factor interaction",
}


@dataclass(frozen=True)
class FactorAttribution:
    """Value change attributed to a single factor or cross-factor interaction."""

    factor: AttributionFactor
    label: str
    pv_impact: float
    price_impact_pts: float
    is_interaction: bool = False


@dataclass(frozen=True)
class InformationalShock:
    """Scenario shock carried as context only (not applied to valuation in v0.2)."""

    name: str
    value: float
    note: str


@dataclass(frozen=True)
class StressTestResult:
    """Complete, auditable outcome of running one stress scenario on one instrument."""

    instrument: AT1Instrument
    scenario: Scenario
    base_market: MarketAssumptions
    stressed_market: MarketAssumptions
    base_call_state: CallState
    base_valuation: StateValuationResult
    stressed_valuation: StateValuationResult
    pv_change: float
    price_change_pts: float
    attribution: tuple[FactorAttribution, ...]
    informational_shocks: tuple[InformationalShock, ...]
    reconciliation_diff_pv: float
    reconciliation_diff_bps: float
    attribution_method: str
    model_version: str

    @property
    def attribution_by_factor(self) -> dict[AttributionFactor, FactorAttribution]:
        """Lookup attribution entries by factor key."""
        return {entry.factor: entry for entry in self.attribution}


def apply_scenario_to_market(
    base_market: MarketAssumptions,
    scenario: Scenario,
) -> MarketAssumptions:
    """Return shocked :class:`MarketAssumptions` by applying scenario bps shocks."""
    return MarketAssumptions(
        valuation_date=base_market.valuation_date,
        risk_free_rate=base_market.risk_free_rate
        + scenario.risk_free_rate_shock_bps / BPS_PER_UNIT,
        credit_spread=base_market.credit_spread + scenario.credit_spread_shock_bps / BPS_PER_UNIT,
        assumed_reset_benchmark_rate=base_market.assumed_reset_benchmark_rate
        + scenario.reset_rate_shock_bps / BPS_PER_UNIT,
    )


def _extract_informational_shocks(scenario: Scenario) -> tuple[InformationalShock, ...]:
    shocks: list[InformationalShock] = []
    if scenario.issuer_equity_shock is not None:
        shocks.append(
            InformationalShock(
                name="issuer_equity_shock",
                value=scenario.issuer_equity_shock,
                note=(
                    "Informational only in v0.2: issuer equity shocks are not applied to "
                    "cash flows or discounting without an issuer balance-sheet state."
                ),
            )
        )
    if scenario.cet1_ratio_shock is not None:
        shocks.append(
            InformationalShock(
                name="cet1_ratio_shock",
                value=scenario.cet1_ratio_shock,
                note=(
                    "Informational only in v0.2: CET1 shocks are not applied to coupon "
                    "cancellation or trigger mechanics without an as-of-dated issuer capital state."
                ),
            )
        )
    return tuple(shocks)


def run_stress_scenario(
    instrument: AT1Instrument,
    scenario: Scenario,
    market: MarketAssumptions,
    *,
    base_call_state: CallState = CallState.CALLED_AT_FIRST_CALL,
) -> StressTestResult:
    """Run a named stress scenario on an instrument and decompose the value change.

    Parameters
    ----------
    instrument:
        AT1 instrument under evaluation.
    scenario:
        Named stress scenario defining market shocks and target call state.
    market:
        Unshocked base market assumptions (valuation date, risk-free rate,
        credit spread, assumed reset benchmark).
    base_call_state:
        Deterministic call state for the unshocked baseline (defaults to
        :attr:`CallState.CALLED_AT_FIRST_CALL`).
    """
    stressed_market = apply_scenario_to_market(market, scenario)
    base_valuation = value_state_from_market(instrument, base_call_state, market)
    stressed_valuation = value_state_from_market(
        instrument, scenario.call_assumption, stressed_market
    )

    base_pv = base_valuation.present_value
    pv_change = stressed_valuation.present_value - base_pv
    price_change_pts = (
        stressed_valuation.model_price_pct_of_notional - base_valuation.model_price_pct_of_notional
    )

    rf_only_market = MarketAssumptions(
        valuation_date=market.valuation_date,
        risk_free_rate=stressed_market.risk_free_rate,
        credit_spread=market.credit_spread,
        assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate,
    )
    cs_only_market = MarketAssumptions(
        valuation_date=market.valuation_date,
        risk_free_rate=market.risk_free_rate,
        credit_spread=stressed_market.credit_spread,
        assumed_reset_benchmark_rate=market.assumed_reset_benchmark_rate,
    )
    reset_only_market = MarketAssumptions(
        valuation_date=market.valuation_date,
        risk_free_rate=market.risk_free_rate,
        credit_spread=market.credit_spread,
        assumed_reset_benchmark_rate=stressed_market.assumed_reset_benchmark_rate,
    )

    standalone_pv: dict[AttributionFactor, float] = {
        AttributionFactor.RISK_FREE_RATE: (
            value_state_from_market(instrument, base_call_state, rf_only_market).present_value
            - base_pv
        ),
        AttributionFactor.CREDIT_SPREAD: (
            value_state_from_market(instrument, base_call_state, cs_only_market).present_value
            - base_pv
        ),
        AttributionFactor.RESET_RATE: (
            value_state_from_market(instrument, base_call_state, reset_only_market).present_value
            - base_pv
        ),
        AttributionFactor.CALL_STATE: (
            value_state_from_market(instrument, scenario.call_assumption, market).present_value
            - base_pv
        ),
    }
    interaction_pv = pv_change - sum(standalone_pv.values())

    notional = instrument.notional
    attribution_entries: list[FactorAttribution] = [
        FactorAttribution(
            factor=factor,
            label=_FACTOR_LABELS[factor],
            pv_impact=pv_impact,
            price_impact_pts=100.0 * pv_impact / notional,
            is_interaction=False,
        )
        for factor, pv_impact in standalone_pv.items()
    ]
    attribution_entries.append(
        FactorAttribution(
            factor=AttributionFactor.INTERACTION,
            label=_FACTOR_LABELS[AttributionFactor.INTERACTION],
            pv_impact=interaction_pv,
            price_impact_pts=100.0 * interaction_pv / notional,
            is_interaction=True,
        )
    )
    attribution = tuple(attribution_entries)
    attributed_sum = sum(entry.pv_impact for entry in attribution)
    reconciliation_diff_pv = pv_change - attributed_sum
    reconciliation_diff_bps = BPS_PER_UNIT * reconciliation_diff_pv / notional

    return StressTestResult(
        instrument=instrument,
        scenario=scenario,
        base_market=market,
        stressed_market=stressed_market,
        base_call_state=base_call_state,
        base_valuation=base_valuation,
        stressed_valuation=stressed_valuation,
        pv_change=pv_change,
        price_change_pts=price_change_pts,
        attribution=attribution,
        informational_shocks=_extract_informational_shocks(scenario),
        reconciliation_diff_pv=reconciliation_diff_pv,
        reconciliation_diff_bps=reconciliation_diff_bps,
        attribution_method=ATTRIBUTION_METHOD,
        model_version=__version__,
    )


def run_stress_scenarios(
    instrument: AT1Instrument,
    scenarios: Sequence[Scenario],
    market: MarketAssumptions,
    *,
    base_call_state: CallState = CallState.CALLED_AT_FIRST_CALL,
) -> list[StressTestResult]:
    """Run multiple named scenarios against the same instrument and base market."""
    return [
        run_stress_scenario(
            instrument=instrument,
            scenario=scenario,
            market=market,
            base_call_state=base_call_state,
        )
        for scenario in scenarios
    ]
