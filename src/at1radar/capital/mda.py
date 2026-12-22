"""EU CRD V / CRR2 MDA stack calculator and entity-reconciled capital ladder.

Key guardrails enforced here:
- **Entity basis is part of the number:** mismatched issuer IDs, LEIs, or
  prudential consolidation scopes (e.g. consolidated capital ratio vs. solo
  contractual trigger) block the comparison instead of emitting a misleading
  headroom number.
- **Missing data stays missing:** Maximum Distributable Amount (MDA) proximity
  is calculated only when the full applicable requirement, buffer, and
  capital-stack inputs (including AT1 and Tier 2 ratios needed to compute
  Pillar 1 / P2R shortfall spillover into CET1) are present.
- **P2G stays non-binding:** Pillar 2 Guidance is tracked separately from the
  binding MDA threshold.
- **Coupon discretion is always visible:** discretionary cancellation risk is
  explicitly surfaced even when regulatory MDA headroom is positive.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from at1radar import __version__
from at1radar.domain.capital import IssuerState
from at1radar.domain.instruments import AT1Instrument
from at1radar.envelope import ResultEnvelope

BPS_PER_UNIT = 10_000.0

COUPON_DISCRETION_NOTICE = (
    "Contractual AT1 coupons are fully discretionary and non-cumulative: the issuer "
    "or supervisor may cancel distributions even when reported MDA headroom is positive."
)
NO_COUPON_DISCRETION_NOTICE = (
    "Instrument terms mark coupon_discretion=False (non-standard for regulatory AT1)."
)


class MdaStatus(StrEnum):
    """Availability status of the binding CET1 MDA calculation."""

    AVAILABLE = "available"
    BLOCKED_MISSING_INPUTS = "blocked_missing_inputs"


class ReconciliationStatus(StrEnum):
    """Outcome of reconciling an AT1 instrument against an issuer capital state."""

    RECONCILED = "reconciled"
    BLOCKED_ISSUER_MISMATCH = "blocked_issuer_mismatch"
    BLOCKED_LEI_MISMATCH = "blocked_lei_mismatch"
    BLOCKED_MISSING_TRIGGER_BASIS = "blocked_missing_trigger_basis"
    BLOCKED_SCOPE_MISMATCH = "blocked_scope_mismatch"


@dataclass(frozen=True)
class MdaStackResult:
    """Binding CET1 MDA threshold stack including AT1/T2 P1+P2R shortfall spillover."""

    status: MdaStatus
    missing_inputs: tuple[str, ...]
    reported_cet1_ratio: float
    pillar1_cet1: float
    p2r_cet1: float | None
    at1_bucket_requirement: float | None
    t2_bucket_requirement: float | None
    at1_shortfall_to_cet1: float | None
    t2_shortfall_to_cet1: float | None
    total_shortfall_to_cet1: float | None
    combined_buffer_requirement: float | None
    mda_trigger_cet1: float | None
    mda_headroom: float | None
    mda_headroom_bps: float | None
    mda_breached: bool | None
    p2g_guidance: float | None
    p2g_non_binding_threshold: float | None
    p2g_headroom_bps: float | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the MDA stack into a JSON-friendly dictionary."""
        return {
            "status": self.status.value,
            "missing_inputs": list(self.missing_inputs),
            "reported_cet1_ratio": self.reported_cet1_ratio,
            "pillar1_cet1": self.pillar1_cet1,
            "p2r_cet1": self.p2r_cet1,
            "at1_bucket_requirement": self.at1_bucket_requirement,
            "t2_bucket_requirement": self.t2_bucket_requirement,
            "at1_shortfall_to_cet1": self.at1_shortfall_to_cet1,
            "t2_shortfall_to_cet1": self.t2_shortfall_to_cet1,
            "total_shortfall_to_cet1": self.total_shortfall_to_cet1,
            "combined_buffer_requirement": self.combined_buffer_requirement,
            "mda_trigger_cet1": self.mda_trigger_cet1,
            "mda_headroom": self.mda_headroom,
            "mda_headroom_bps": self.mda_headroom_bps,
            "mda_breached": self.mda_breached,
            "p2g_guidance": self.p2g_guidance,
            "p2g_non_binding_threshold": self.p2g_non_binding_threshold,
            "p2g_headroom_bps": self.p2g_headroom_bps,
        }


@dataclass(frozen=True)
class CapitalLadderResult:
    """Entity-reconciled capital ladder connecting an AT1 contract to an IssuerState."""

    instrument: AT1Instrument
    issuer_state: IssuerState
    reconciliation_status: ReconciliationStatus
    reconciliation_notes: tuple[str, ...]
    date_skew_days: int
    date_warning: str | None
    mda_stack: MdaStackResult | None
    contractual_cet1_trigger: float
    trigger_distance: float | None
    trigger_distance_bps: float | None
    trigger_breached: bool | None
    coupon_discretion: bool
    coupon_discretion_notice: str
    model_version: str = __version__

    @property
    def is_reconciled(self) -> bool:
        """True only when entity identity and consolidation scope reconciled."""
        return self.reconciliation_status is ReconciliationStatus.RECONCILED

    def to_envelope(self) -> ResultEnvelope:
        """Package the capital ladder into a versioned :class:`ResultEnvelope`."""
        return ResultEnvelope(
            kind="capital_ladder",
            as_of_date=self.issuer_state.as_of_date,
            source={
                "instrument_id": self.instrument.instrument_id,
                "instrument_is_synthetic": self.instrument.is_synthetic,
                "issuer_id": self.issuer_state.identity.issuer_id,
                "issuer_lei": self.issuer_state.identity.issuer_lei,
                "prudential_scope": self.issuer_state.identity.prudential_scope.value,
                "capital_provenance": self.issuer_state.provenance.model_dump(mode="json"),
            },
            units={
                "capital_ratios": "decimal_ratio_of_rwa",
                "headroom_and_distances": "decimal_and_bps",
            },
            assumptions={
                "p2r_cet1_share": self.issuer_state.requirements.p2r_cet1_share,
                "p2r_at1_share": self.issuer_state.requirements.p2r_at1_share,
                "p2r_t2_share": self.issuer_state.requirements.p2r_t2_share,
                "p2g_kept_non_binding": True,
                "at1_t2_shortfall_spillover_modelled": True,
            },
            payload={
                "reconciliation_status": self.reconciliation_status.value,
                "reconciliation_notes": list(self.reconciliation_notes),
                "date_skew_days": self.date_skew_days,
                "date_warning": self.date_warning,
                "contractual_cet1_trigger": self.contractual_cet1_trigger,
                "trigger_distance": self.trigger_distance,
                "trigger_distance_bps": self.trigger_distance_bps,
                "trigger_breached": self.trigger_breached,
                "coupon_discretion": self.coupon_discretion,
                "coupon_discretion_notice": self.coupon_discretion_notice,
                "mda_stack": self.mda_stack.to_dict() if self.mda_stack is not None else None,
            },
            model_version=self.model_version,
        )


def compute_mda_stack(issuer_state: IssuerState) -> MdaStackResult:
    """Compute the CRD V binding CET1 MDA stack including AT1/T2 shortfall spillover.

    Under CRD V Art. 104a / Art. 141, if an issuer holds less AT1 than its
    Pillar 1 (1.5%) + P2R AT1 bucket, CET1 must cover the shortfall. Similarly,
    any Tier 2 shortfall not covered by excess AT1 spills over into CET1,
    raising the effective CET1 MDA trigger and reducing distribution headroom.
    """
    req = issuer_state.requirements
    missing: list[str] = []
    if req.p2r_total is None:
        missing.append("requirements.p2r_total")
    if req.capital_conservation_buffer is None:
        missing.append("requirements.capital_conservation_buffer")
    if req.countercyclical_buffer is None:
        missing.append("requirements.countercyclical_buffer")
    if req.systemic_buffer is None:
        missing.append("requirements.systemic_buffer")
    if issuer_state.reported_at1_ratio is None:
        missing.append("reported_at1_ratio")
    if issuer_state.reported_t2_ratio is None:
        missing.append("reported_t2_ratio")

    if missing:
        return MdaStackResult(
            status=MdaStatus.BLOCKED_MISSING_INPUTS,
            missing_inputs=tuple(missing),
            reported_cet1_ratio=issuer_state.reported_cet1_ratio,
            pillar1_cet1=req.pillar1_cet1,
            p2r_cet1=None,
            at1_bucket_requirement=None,
            t2_bucket_requirement=None,
            at1_shortfall_to_cet1=None,
            t2_shortfall_to_cet1=None,
            total_shortfall_to_cet1=None,
            combined_buffer_requirement=None,
            mda_trigger_cet1=None,
            mda_headroom=None,
            mda_headroom_bps=None,
            mda_breached=None,
            p2g_guidance=req.p2g_guidance,
            p2g_non_binding_threshold=None,
            p2g_headroom_bps=None,
        )

    assert req.p2r_total is not None
    assert req.capital_conservation_buffer is not None
    assert req.countercyclical_buffer is not None
    assert req.systemic_buffer is not None
    assert issuer_state.reported_at1_ratio is not None
    assert issuer_state.reported_t2_ratio is not None

    p2r_cet1 = req.p2r_total * req.p2r_cet1_share
    at1_bucket_req = req.pillar1_at1_bucket + req.p2r_total * req.p2r_at1_share
    t2_bucket_req = req.pillar1_t2_bucket + req.p2r_total * req.p2r_t2_share

    at1_shortfall = max(0.0, at1_bucket_req - issuer_state.reported_at1_ratio)
    at1_excess = max(0.0, issuer_state.reported_at1_ratio - at1_bucket_req)
    t2_shortfall_gross = max(0.0, t2_bucket_req - issuer_state.reported_t2_ratio)
    t2_shortfall_to_cet1 = max(0.0, t2_shortfall_gross - at1_excess)
    total_shortfall = at1_shortfall + t2_shortfall_to_cet1

    cbr = req.capital_conservation_buffer + req.countercyclical_buffer + req.systemic_buffer
    mda_trigger = req.pillar1_cet1 + p2r_cet1 + total_shortfall + cbr
    headroom = issuer_state.reported_cet1_ratio - mda_trigger

    p2g_threshold: float | None = None
    p2g_headroom_bps: float | None = None
    if req.p2g_guidance is not None:
        p2g_threshold = mda_trigger + req.p2g_guidance
        p2g_headroom_bps = (issuer_state.reported_cet1_ratio - p2g_threshold) * BPS_PER_UNIT

    return MdaStackResult(
        status=MdaStatus.AVAILABLE,
        missing_inputs=(),
        reported_cet1_ratio=issuer_state.reported_cet1_ratio,
        pillar1_cet1=req.pillar1_cet1,
        p2r_cet1=p2r_cet1,
        at1_bucket_requirement=at1_bucket_req,
        t2_bucket_requirement=t2_bucket_req,
        at1_shortfall_to_cet1=at1_shortfall,
        t2_shortfall_to_cet1=t2_shortfall_to_cet1,
        total_shortfall_to_cet1=total_shortfall,
        combined_buffer_requirement=cbr,
        mda_trigger_cet1=mda_trigger,
        mda_headroom=headroom,
        mda_headroom_bps=headroom * BPS_PER_UNIT,
        mda_breached=issuer_state.reported_cet1_ratio < mda_trigger,
        p2g_guidance=req.p2g_guidance,
        p2g_non_binding_threshold=p2g_threshold,
        p2g_headroom_bps=p2g_headroom_bps,
    )


def evaluate_capital_ladder(
    instrument: AT1Instrument,
    issuer_state: IssuerState,
    *,
    max_date_skew_days: int | None = None,
) -> CapitalLadderResult:
    """Reconcile an AT1 instrument to an IssuerState and compute threshold distances.

    Any entity, LEI, or prudential-scope mismatch blocks the comparison and
    returns ``None`` for headroom and trigger distance instead of emitting an
    unreconciled figure.
    """
    notes: list[str] = []
    discretion_notice = (
        COUPON_DISCRETION_NOTICE if instrument.coupon_discretion else NO_COUPON_DISCRETION_NOTICE
    )
    date_skew = abs((instrument.terms_verified_date - issuer_state.as_of_date).days)
    date_warning: str | None = None
    if max_date_skew_days is not None and date_skew > max_date_skew_days:
        date_warning = (
            f"Terms verification date ({instrument.terms_verified_date}) and issuer capital "
            f"as-of date ({issuer_state.as_of_date}) differ by {date_skew} days "
            f"(limit {max_date_skew_days})."
        )

    status = ReconciliationStatus.RECONCILED
    if instrument.issuer_id != issuer_state.identity.issuer_id:
        status = ReconciliationStatus.BLOCKED_ISSUER_MISMATCH
        notes.append(
            f"Issuer ID mismatch: instrument '{instrument.issuer_id}' vs "
            f"issuer state '{issuer_state.identity.issuer_id}'."
        )
    elif (
        instrument.issuer_lei is not None
        and instrument.issuer_lei != issuer_state.identity.issuer_lei
    ):
        status = ReconciliationStatus.BLOCKED_LEI_MISMATCH
        notes.append(
            f"LEI mismatch: instrument '{instrument.issuer_lei}' vs "
            f"issuer state '{issuer_state.identity.issuer_lei}'."
        )
    elif instrument.trigger_basis is None:
        status = ReconciliationStatus.BLOCKED_MISSING_TRIGGER_BASIS
        notes.append(
            "Instrument is missing explicit trigger_basis; cannot compare against "
            f"issuer prudential_scope '{issuer_state.identity.prudential_scope.value}'."
        )
    elif instrument.trigger_basis.value != issuer_state.identity.prudential_scope.value:
        status = ReconciliationStatus.BLOCKED_SCOPE_MISMATCH
        notes.append(
            f"Consolidation scope mismatch: instrument trigger_basis is "
            f"'{instrument.trigger_basis.value}' while issuer state reports "
            f"'{issuer_state.identity.prudential_scope.value}'."
        )

    if status is not ReconciliationStatus.RECONCILED:
        return CapitalLadderResult(
            instrument=instrument,
            issuer_state=issuer_state,
            reconciliation_status=status,
            reconciliation_notes=tuple(notes),
            date_skew_days=date_skew,
            date_warning=date_warning,
            mda_stack=None,
            contractual_cet1_trigger=instrument.contractual_cet1_trigger,
            trigger_distance=None,
            trigger_distance_bps=None,
            trigger_breached=None,
            coupon_discretion=instrument.coupon_discretion,
            coupon_discretion_notice=discretion_notice,
        )

    notes.append(
        f"Entity and scope reconciled: issuer_id='{instrument.issuer_id}', "
        f"lei='{issuer_state.identity.issuer_lei}', "
        f"scope='{issuer_state.identity.prudential_scope.value}'."
    )
    mda_stack = compute_mda_stack(issuer_state)
    trigger_dist = issuer_state.reported_cet1_ratio - instrument.contractual_cet1_trigger
    return CapitalLadderResult(
        instrument=instrument,
        issuer_state=issuer_state,
        reconciliation_status=ReconciliationStatus.RECONCILED,
        reconciliation_notes=tuple(notes),
        date_skew_days=date_skew,
        date_warning=date_warning,
        mda_stack=mda_stack,
        contractual_cet1_trigger=instrument.contractual_cet1_trigger,
        trigger_distance=trigger_dist,
        trigger_distance_bps=trigger_dist * BPS_PER_UNIT,
        trigger_breached=issuer_state.reported_cet1_ratio < instrument.contractual_cet1_trigger,
        coupon_discretion=instrument.coupon_discretion,
        coupon_discretion_notice=discretion_notice,
    )
