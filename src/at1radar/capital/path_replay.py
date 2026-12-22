"""Counterfactual capital stress-path replay into contractual AT1 states.

Maps published bank-level capital stress trajectories (such as EBA adverse
stress-test paths) into deterministic MDA coupon-cancellation or contractual
loss-absorption valuations while enforcing:

- Strict entity, LEI, and prudential consolidation-scope reconciliation.
- Explicit counterfactual framing (never labelled as a forecast).
- Management-action non-double-counting guard.
- Always-visible contractual coupon discretion notice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd

from at1radar import __version__
from at1radar.capital.mda import (
    BPS_PER_UNIT,
    CapitalLadderResult,
    MdaStatus,
    ReconciliationStatus,
    compute_mda_stack,
    evaluate_capital_ladder,
)
from at1radar.domain.capital import CapitalStressPath, IssuerState
from at1radar.domain.instruments import AT1Instrument, LossAbsorptionType
from at1radar.envelope import ResultEnvelope
from at1radar.pricing.extension_cliff import HorizonValuation, value_at_call_horizon
from at1radar.pricing.loss_absorption import (
    LossAbsorptionEvent,
    LossAbsorptionSpec,
    LossAbsorptionValuationResult,
    value_loss_absorption_state,
)
from at1radar.pricing.state_pricing import MarketAssumptions

COUNTERFACTUAL_DISCLAIMER = (
    "Counterfactual supervisory stress scenario only — not a forecast of future "
    "bank capital, distributions, or regulatory intervention."
)


@dataclass(frozen=True)
class CapitalPathPointResult:
    """Evaluated capital-threshold distances for one point along a stress path."""

    year: int
    reference_date: date
    cet1_ratio: float
    mda_trigger_cet1: float | None
    mda_headroom_bps: float | None
    mda_breached: bool | None
    contractual_cet1_trigger: float
    trigger_distance_bps: float
    trigger_breached: bool


@dataclass(frozen=True)
class CapitalPathReplayResult:
    """Auditable result of replaying a counterfactual capital stress path on an AT1."""

    instrument: AT1Instrument
    issuer_state: IssuerState
    stress_path: CapitalStressPath
    reconciliation_status: ReconciliationStatus
    reconciliation_notes: tuple[str, ...]
    counterfactual_disclaimer: str
    management_action_guard: str
    coupon_discretion_notice: str
    capital_ladder: CapitalLadderResult
    trajectory: tuple[CapitalPathPointResult, ...]
    first_mda_breach_date: date | None
    first_trigger_breach_date: date | None
    triggered_event: LossAbsorptionEvent | None
    baseline_valuation: HorizonValuation | None
    loss_absorption_valuation: LossAbsorptionValuationResult | None
    model_version: str = __version__

    @property
    def is_reconciled(self) -> bool:
        """True only when instrument, issuer state, and stress path all reconciled."""
        return self.reconciliation_status is ReconciliationStatus.RECONCILED

    def trajectory_dataframe(self) -> pd.DataFrame:
        """Return a tidy DataFrame of the point-by-point counterfactual trajectory."""
        return pd.DataFrame(
            [
                {
                    "year": p.year,
                    "reference_date": p.reference_date,
                    "cet1_ratio": p.cet1_ratio,
                    "mda_trigger_cet1": p.mda_trigger_cet1,
                    "mda_headroom_bps": p.mda_headroom_bps,
                    "mda_breached": p.mda_breached,
                    "contractual_cet1_trigger": p.contractual_cet1_trigger,
                    "trigger_distance_bps": p.trigger_distance_bps,
                    "trigger_breached": p.trigger_breached,
                }
                for p in self.trajectory
            ]
        )

    def to_envelope(self) -> ResultEnvelope:
        """Package the stress-path replay into a versioned :class:`ResultEnvelope`."""
        val_summary: dict[str, Any] | None = None
        if self.loss_absorption_valuation is not None:
            lv = self.loss_absorption_valuation
            val_summary = {
                "event_type": lv.spec.event_type.value,
                "event_date": lv.spec.event_date.isoformat(),
                "baseline_dirty_pv": lv.baseline.dirty_present_value,
                "baseline_dirty_price_pct": lv.baseline.dirty_price_pct,
                "stressed_dirty_pv": lv.stressed_dirty_pv,
                "stressed_dirty_price_pct": lv.stressed_dirty_price_pct,
                "pv_loss": lv.pv_loss,
                "price_loss_pts": lv.price_loss_pts,
            }
        elif self.baseline_valuation is not None:
            bv = self.baseline_valuation
            val_summary = {
                "event_type": None,
                "event_date": None,
                "baseline_dirty_pv": bv.dirty_present_value,
                "baseline_dirty_price_pct": bv.dirty_price_pct,
                "stressed_dirty_pv": bv.dirty_present_value,
                "stressed_dirty_price_pct": bv.dirty_price_pct,
                "pv_loss": 0.0,
                "price_loss_pts": 0.0,
            }

        return ResultEnvelope(
            kind="capital_stress_path_replay",
            as_of_date=self.issuer_state.as_of_date,
            source={
                "instrument_id": self.instrument.instrument_id,
                "issuer_id": self.issuer_state.identity.issuer_id,
                "issuer_lei": self.issuer_state.identity.issuer_lei,
                "prudential_scope": self.issuer_state.identity.prudential_scope.value,
                "scenario_name": self.stress_path.scenario_name,
                "scenario_label": self.stress_path.scenario_label,
                "is_counterfactual": self.stress_path.is_counterfactual,
                "includes_management_actions": self.stress_path.includes_management_actions,
                "path_provenance": self.stress_path.provenance.model_dump(mode="json"),
            },
            units={
                "capital_ratios": "decimal_ratio_of_rwa",
                "headroom_and_distances": "bps",
                "present_value": self.instrument.currency.value,
                "price": "pct_of_notional",
            },
            assumptions={
                "counterfactual_disclaimer": self.counterfactual_disclaimer,
                "management_action_guard": self.management_action_guard,
                "coupon_discretion_notice": self.coupon_discretion_notice,
            },
            payload={
                "reconciliation_status": self.reconciliation_status.value,
                "reconciliation_notes": list(self.reconciliation_notes),
                "first_mda_breach_date": (
                    self.first_mda_breach_date.isoformat()
                    if self.first_mda_breach_date is not None
                    else None
                ),
                "first_trigger_breach_date": (
                    self.first_trigger_breach_date.isoformat()
                    if self.first_trigger_breach_date is not None
                    else None
                ),
                "triggered_event": (
                    self.triggered_event.value if self.triggered_event is not None else None
                ),
                "trajectory": [
                    {
                        "year": p.year,
                        "reference_date": p.reference_date.isoformat(),
                        "cet1_ratio": p.cet1_ratio,
                        "mda_trigger_cet1": p.mda_trigger_cet1,
                        "mda_headroom_bps": p.mda_headroom_bps,
                        "mda_breached": p.mda_breached,
                        "contractual_cet1_trigger": p.contractual_cet1_trigger,
                        "trigger_distance_bps": p.trigger_distance_bps,
                        "trigger_breached": p.trigger_breached,
                    }
                    for p in self.trajectory
                ],
                "valuation": val_summary,
            },
            model_version=self.model_version,
        )


def _contractual_event_for(instrument: AT1Instrument) -> LossAbsorptionEvent:
    mapping = {
        LossAbsorptionType.TEMPORARY_WRITE_DOWN: LossAbsorptionEvent.TEMPORARY_WRITE_DOWN,
        LossAbsorptionType.PERMANENT_WRITE_DOWN: LossAbsorptionEvent.PERMANENT_WRITE_DOWN,
        LossAbsorptionType.EQUITY_CONVERSION: LossAbsorptionEvent.EQUITY_CONVERSION,
    }
    return mapping[instrument.loss_absorption_type]


def replay_capital_stress_path(
    instrument: AT1Instrument,
    issuer_state: IssuerState,
    stress_path: CapitalStressPath,
    market: MarketAssumptions,
    *,
    horizon: int = 1,
    settlement_days: int = 0,
    write_down_fraction_on_trigger: float = 1.0,
    conversion_recovery_on_trigger: float = 0.25,
) -> CapitalPathReplayResult:
    """Replay a counterfactual capital stress path into contractual AT1 states."""
    ladder = evaluate_capital_ladder(instrument, issuer_state)
    mgmt_guard = (
        "Published stress path already embeds reported management actions; replay "
        "applies no secondary management-action add-back to avoid double-counting."
        if stress_path.includes_management_actions
        else "Published stress path assumes a static balance sheet without embedded "
        "management actions."
    )

    notes = list(ladder.reconciliation_notes)
    status = ladder.reconciliation_status
    if status is ReconciliationStatus.RECONCILED:
        if stress_path.issuer_id != issuer_state.identity.issuer_id:
            status = ReconciliationStatus.BLOCKED_ISSUER_MISMATCH
            notes.append(
                f"Stress path issuer_id '{stress_path.issuer_id}' does not match "
                f"issuer state '{issuer_state.identity.issuer_id}'."
            )
        elif stress_path.issuer_lei != issuer_state.identity.issuer_lei:
            status = ReconciliationStatus.BLOCKED_LEI_MISMATCH
            notes.append(
                f"Stress path LEI '{stress_path.issuer_lei}' does not match "
                f"issuer state LEI '{issuer_state.identity.issuer_lei}'."
            )
        elif stress_path.prudential_scope is not issuer_state.identity.prudential_scope:
            status = ReconciliationStatus.BLOCKED_SCOPE_MISMATCH
            notes.append(
                f"Stress path prudential_scope '{stress_path.prudential_scope.value}' does "
                f"not match issuer state scope '{issuer_state.identity.prudential_scope.value}'."
            )

    if status is not ReconciliationStatus.RECONCILED:
        return CapitalPathReplayResult(
            instrument=instrument,
            issuer_state=issuer_state,
            stress_path=stress_path,
            reconciliation_status=status,
            reconciliation_notes=tuple(notes),
            counterfactual_disclaimer=COUNTERFACTUAL_DISCLAIMER,
            management_action_guard=mgmt_guard,
            coupon_discretion_notice=ladder.coupon_discretion_notice,
            capital_ladder=ladder,
            trajectory=(),
            first_mda_breach_date=None,
            first_trigger_breach_date=None,
            triggered_event=None,
            baseline_valuation=None,
            loss_absorption_valuation=None,
        )

    trajectory: list[CapitalPathPointResult] = []
    first_mda_breach: date | None = None
    mda_breach_count = 0
    first_trigger_breach: date | None = None

    for point in stress_path.points:
        point_state = issuer_state.model_copy(
            update={
                "as_of_date": point.reference_date,
                "reported_cet1_ratio": point.cet1_ratio,
                "reported_at1_ratio": (
                    point.at1_ratio
                    if point.at1_ratio is not None
                    else issuer_state.reported_at1_ratio
                ),
                "reported_t2_ratio": (
                    point.t2_ratio if point.t2_ratio is not None else issuer_state.reported_t2_ratio
                ),
            }
        )
        point_mda = compute_mda_stack(point_state)
        mda_available = point_mda.status is MdaStatus.AVAILABLE
        mda_breached = point_mda.mda_breached if mda_available else None
        if mda_breached is True:
            mda_breach_count += 1
            if first_mda_breach is None:
                first_mda_breach = point.reference_date

        trig_dist = point.cet1_ratio - instrument.contractual_cet1_trigger
        trig_breached = point.cet1_ratio < instrument.contractual_cet1_trigger
        if trig_breached and first_trigger_breach is None:
            first_trigger_breach = point.reference_date

        trajectory.append(
            CapitalPathPointResult(
                year=point.year,
                reference_date=point.reference_date,
                cet1_ratio=point.cet1_ratio,
                mda_trigger_cet1=point_mda.mda_trigger_cet1,
                mda_headroom_bps=point_mda.mda_headroom_bps,
                mda_breached=mda_breached,
                contractual_cet1_trigger=instrument.contractual_cet1_trigger,
                trigger_distance_bps=trig_dist * BPS_PER_UNIT,
                trigger_breached=trig_breached,
            )
        )

    baseline_val = value_at_call_horizon(
        instrument, market, horizon=horizon, settlement_days=settlement_days
    )
    triggered_event: LossAbsorptionEvent | None = None
    loss_val: LossAbsorptionValuationResult | None = None

    if first_trigger_breach is not None:
        triggered_event = _contractual_event_for(instrument)
        if triggered_event is LossAbsorptionEvent.EQUITY_CONVERSION:
            spec = LossAbsorptionSpec(
                event_type=triggered_event,
                event_date=first_trigger_breach,
                conversion_recovery_pct_of_notional=conversion_recovery_on_trigger,
            )
        else:
            spec = LossAbsorptionSpec(
                event_type=triggered_event,
                event_date=first_trigger_breach,
                write_down_fraction=write_down_fraction_on_trigger,
            )
        loss_val = value_loss_absorption_state(
            instrument,
            market,
            spec,
            horizon=horizon,
            settlement_days=settlement_days,
        )
    elif first_mda_breach is not None and instrument.coupon_discretion:
        triggered_event = LossAbsorptionEvent.COUPON_CANCELLATION
        cancelled_periods = max(1, mda_breach_count * instrument.coupon_frequency.periods_per_year)
        spec = LossAbsorptionSpec(
            event_type=LossAbsorptionEvent.COUPON_CANCELLATION,
            event_date=first_mda_breach,
            cancelled_coupon_periods=cancelled_periods,
        )
        loss_val = value_loss_absorption_state(
            instrument,
            market,
            spec,
            horizon=horizon,
            settlement_days=settlement_days,
        )

    return CapitalPathReplayResult(
        instrument=instrument,
        issuer_state=issuer_state,
        stress_path=stress_path,
        reconciliation_status=ReconciliationStatus.RECONCILED,
        reconciliation_notes=tuple(notes),
        counterfactual_disclaimer=COUNTERFACTUAL_DISCLAIMER,
        management_action_guard=mgmt_guard,
        coupon_discretion_notice=ladder.coupon_discretion_notice,
        capital_ladder=ladder,
        trajectory=tuple(trajectory),
        first_mda_breach_date=first_mda_breach,
        first_trigger_breach_date=first_trigger_breach,
        triggered_event=triggered_event,
        baseline_valuation=baseline_val,
        loss_absorption_valuation=loss_val,
    )
