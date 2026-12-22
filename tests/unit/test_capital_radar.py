"""Tests for v0.4 Contract-to-Capital Radar: MDA stack, snapshots, loss absorption, and replay."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from at1radar.capital.mda import (
    COUPON_DISCRETION_NOTICE,
    MdaStatus,
    ReconciliationStatus,
    compute_mda_stack,
    evaluate_capital_ladder,
)
from at1radar.capital.path_replay import (
    COUNTERFACTUAL_DISCLAIMER,
    replay_capital_stress_path,
)
from at1radar.data.capital_loader import (
    CapitalLoadError,
    load_capital_stress_paths,
    load_issuer_states,
)
from at1radar.data.snapshots import (
    AdapterParseError,
    SnapshotIntegrityError,
    SnapshotStore,
    parse_eba_pillar3_km1_csv,
    parse_eba_stress_path_csv,
    parse_ecb_p2r_csv,
)
from at1radar.domain.capital import (
    CapitalRequirements,
    CapitalStressPath,
    CapitalStressPoint,
    DataProvenance,
    EntityIdentity,
    PrudentialScope,
)
from at1radar.domain.instruments import AT1Instrument, LossAbsorptionType, TriggerBasis
from at1radar.pricing.loss_absorption import (
    LossAbsorptionEvent,
    LossAbsorptionSpec,
    value_loss_absorption_state,
)
from at1radar.pricing.state_pricing import MarketAssumptions
from tests.conftest import REPO_ROOT, VALUATION_DATE, make_instrument

ISSUERS_FILE = REPO_ROOT / "data" / "capital" / "synthetic_issuers.yaml"
PATHS_FILE = REPO_ROOT / "data" / "capital" / "synthetic_stress_paths.yaml"

BASE_MARKET = MarketAssumptions(
    valuation_date=VALUATION_DATE,
    risk_free_rate=0.03,
    credit_spread=0.05,
    assumed_reset_benchmark_rate=0.03,
)


def _alpha_with_basis() -> AT1Instrument:
    return make_instrument(
        issuer_lei="549300SYNBANKALPHA01",
        trigger_entity="Synthetic Bank Alpha Group",
        trigger_basis=TriggerBasis.CONSOLIDATED,
    )


def _beta_with_basis(beta_instrument: AT1Instrument) -> AT1Instrument:
    return beta_instrument.model_copy(
        update={
            "issuer_lei": "549300SYNBANKBETA002",
            "trigger_entity": "Synthetic Bank Beta Group",
            "trigger_basis": TriggerBasis.CONSOLIDATED,
        }
    )


def test_mda_stack_exact_math_without_and_with_at1_shortfall() -> None:
    states = {s.identity.issuer_id: s for s in load_issuer_states(ISSUERS_FILE)}

    # Alpha: P1 4.5% + P2R_CET1 (2.0% * 0.5625 = 1.125%) + shortfall 0% + CBR 4.25% = 9.875%.
    alpha_mda = compute_mda_stack(states["SYNBANK-ALPHA"])
    assert alpha_mda.status is MdaStatus.AVAILABLE
    assert alpha_mda.total_shortfall_to_cet1 == pytest.approx(0.0)
    assert alpha_mda.mda_trigger_cet1 == pytest.approx(0.09875)
    assert alpha_mda.mda_headroom_bps == pytest.approx(432.5)
    assert alpha_mda.mda_breached is False
    # Non-binding P2G (1.25%) sits outside binding MDA: 9.875% + 1.25% = 11.125%.
    assert alpha_mda.p2g_non_binding_threshold == pytest.approx(0.11125)
    assert alpha_mda.p2g_headroom_bps == pytest.approx(307.5)

    # Beta: AT1 bucket = 1.5% + 2.4% * 0.1875 = 1.95%; reported AT1 = 1.40% -> 0.55% shortfall!
    # Binding MDA = 4.5% + 1.35% + 0.55% + 4.5% = 10.90%; headroom = 12.1% - 10.9% = +120 bps.
    beta_mda = compute_mda_stack(states["SYNBANK-BETA"])
    assert beta_mda.status is MdaStatus.AVAILABLE
    assert beta_mda.at1_shortfall_to_cet1 == pytest.approx(0.0055)
    assert beta_mda.t2_shortfall_to_cet1 == pytest.approx(0.0)
    assert beta_mda.total_shortfall_to_cet1 == pytest.approx(0.0055)
    assert beta_mda.mda_trigger_cet1 == pytest.approx(0.1090)
    assert beta_mda.mda_headroom_bps == pytest.approx(120.0)


def test_mda_t2_shortfall_partially_absorbed_by_excess_at1() -> None:
    alpha = load_issuer_states(ISSUERS_FILE)[0]
    # Alpha AT1 bucket = 1.5% + 2.0% * 0.1875 = 1.875%; reported AT1 = 2.1% -> 0.225% excess AT1.
    # T2 bucket = 2.0% + 2.0% * 0.25 = 2.5%; set reported T2 = 1.8% -> 0.70% gross T2 shortfall.
    # Excess AT1 covers 0.225%, leaving 0.475% spilling over into CET1!
    stressed_t2 = alpha.model_copy(update={"reported_t2_ratio": 0.018})
    mda = compute_mda_stack(stressed_t2)
    assert mda.at1_shortfall_to_cet1 == pytest.approx(0.0)
    assert mda.t2_shortfall_to_cet1 == pytest.approx(0.00475)
    assert mda.mda_trigger_cet1 == pytest.approx(0.09875 + 0.00475)


@pytest.mark.parametrize(
    ("patch_target", "field_name"),
    [
        ("req", "p2r_total"),
        ("req", "capital_conservation_buffer"),
        ("req", "countercyclical_buffer"),
        ("req", "systemic_buffer"),
        ("state", "reported_at1_ratio"),
        ("state", "reported_t2_ratio"),
    ],
)
def test_mda_blocked_when_any_required_input_missing(patch_target: str, field_name: str) -> None:
    alpha = load_issuer_states(ISSUERS_FILE)[0]
    if patch_target == "req":
        patched = alpha.model_copy(
            update={"requirements": alpha.requirements.model_copy(update={field_name: None})}
        )
    else:
        patched = alpha.model_copy(update={field_name: None})

    mda = compute_mda_stack(patched)
    assert mda.status is MdaStatus.BLOCKED_MISSING_INPUTS
    assert mda.mda_trigger_cet1 is None
    assert mda.mda_headroom_bps is None
    assert any(field_name in item for item in mda.missing_inputs)


def test_capital_ladder_reconciles_and_blocks_mismatches() -> None:
    states = {s.identity.issuer_id: s for s in load_issuer_states(ISSUERS_FILE)}
    alpha_state = states["SYNBANK-ALPHA"]
    alpha_bond = _alpha_with_basis()

    ok = evaluate_capital_ladder(alpha_bond, alpha_state, max_date_skew_days=10)
    assert ok.is_reconciled
    assert ok.trigger_distance_bps == pytest.approx((0.142 - 0.05125) * 10_000)
    assert ok.coupon_discretion_notice == COUPON_DISCRETION_NOTICE
    assert ok.date_warning is None
    env = ok.to_envelope().to_dict()
    assert env["kind"] == "capital_ladder"
    assert env["payload"]["reconciliation_status"] == "reconciled"

    # Scope mismatch (solo trigger vs consolidated capital ratio) BLOCKS comparison.
    solo_bond = alpha_bond.model_copy(update={"trigger_basis": TriggerBasis.SOLO})
    blocked_scope = evaluate_capital_ladder(solo_bond, alpha_state)
    assert blocked_scope.reconciliation_status is ReconciliationStatus.BLOCKED_SCOPE_MISMATCH
    assert blocked_scope.trigger_distance is None
    assert blocked_scope.mda_stack is None
    assert blocked_scope.coupon_discretion_notice == COUPON_DISCRETION_NOTICE

    # Missing trigger_basis BLOCKS comparison.
    no_basis_bond = alpha_bond.model_copy(update={"trigger_basis": None})
    blocked_basis = evaluate_capital_ladder(no_basis_bond, alpha_state)
    assert blocked_basis.reconciliation_status is ReconciliationStatus.BLOCKED_MISSING_TRIGGER_BASIS
    assert blocked_basis.trigger_distance is None

    # Issuer ID mismatch BLOCKS comparison.
    beta_state = states["SYNBANK-BETA"]
    blocked_issuer = evaluate_capital_ladder(alpha_bond, beta_state)
    assert blocked_issuer.reconciliation_status is ReconciliationStatus.BLOCKED_ISSUER_MISMATCH

    # LEI mismatch BLOCKS comparison.
    wrong_lei_bond = alpha_bond.model_copy(update={"issuer_lei": "549300DIFFERENTLEI99"})
    blocked_lei = evaluate_capital_ladder(wrong_lei_bond, alpha_state)
    assert blocked_lei.reconciliation_status is ReconciliationStatus.BLOCKED_LEI_MISMATCH


def test_snapshot_store_revisions_deduplication_and_tamper_detection(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path / "snapshots")
    raw_v1 = b"lei,cet1_ratio\n549300SYNBANKALPHA01,14.2\n"
    raw_v2 = b"lei,cet1_ratio\n549300SYNBANKALPHA01,14.5\n"

    rec1 = store.ingest_bytes(
        "eba-km1-2026q2",
        raw_v1,
        source_name="EBA Pillar 3 Data Hub",
        reference_date=date(2026, 6, 30),
        source_url="https://www.eba.europa.eu/risk-and-data-analysis/pillar-3-data-hub",
        retrieved_at_utc="2026-07-01T10:00:00Z",
    )
    assert rec1.revision == "1"
    assert store.read_verified_bytes(rec1) == raw_v1

    # Identical content re-ingested returns same revision without duplicating.
    rec1_dup = store.ingest_bytes(
        "eba-km1-2026q2",
        raw_v1,
        source_name="EBA Pillar 3 Data Hub",
        reference_date=date(2026, 6, 30),
    )
    assert rec1_dup.revision == "1"
    assert rec1_dup.sha256 == rec1.sha256

    # Revised bytes create rev-2 while keeping rev-1 intact.
    rec2 = store.ingest_bytes(
        "eba-km1-2026q2",
        raw_v2,
        source_name="EBA Pillar 3 Data Hub",
        reference_date=date(2026, 6, 30),
    )
    assert rec2.revision == "2"
    assert store.read_verified_bytes(rec1) == raw_v1
    assert store.read_verified_bytes(rec2) == raw_v2

    # Tampering with raw snapshot bytes triggers SnapshotIntegrityError.
    rec1.raw_path.write_bytes(b"tampered")
    with pytest.raises(SnapshotIntegrityError, match="SHA-256 mismatch"):
        store.read_verified_bytes(rec1)


def test_official_format_csv_adapters_eba_pillar3_ecb_p2r_and_stress_path() -> None:
    p2r_csv = (
        b"lei,p2r_total,p2r_cet1_share,p2r_at1_share,p2r_t2_share,p2g_guidance,consent_status\n"
        b"549300SYNBANKALPHA01,2.0,0.5625,0.1875,0.25,1.25,disclosed\n"
        b"549300SYNBANKBETA002,2.4,0.5625,0.1875,0.25,1.50,withdrawn\n"
    )
    p2r_map = parse_ecb_p2r_csv(p2r_csv)
    assert p2r_map["549300SYNBANKALPHA01"][0].p2r_total == pytest.approx(0.02)
    # Withdrawn consent explicitly leaves p2r_total=None.
    assert p2r_map["549300SYNBANKBETA002"][0].p2r_total is None

    km1_csv = (
        b"issuer_id,issuer_name,lei,prudential_scope,reference_date,cet1_ratio,at1_ratio,"
        b"t2_ratio,ccob,ccyb,systemic_buffer\n"
        b"SYNBANK-ALPHA,Synthetic Bank Alpha,549300SYNBANKALPHA01,consolidated,2026-06-30,"
        b"14.2,2.1,2.8,2.5,0.75,1.0\n"
        b"SYNBANK-BETA,Synthetic Bank Beta,549300SYNBANKBETA002,consolidated,2026-06-30,"
        b"12.1,1.4,2.6,2.5,0.75,1.25\n"
    )
    parsed_states = parse_eba_pillar3_km1_csv(
        km1_csv,
        source_url="https://www.eba.europa.eu/risk-and-data-analysis/pillar-3-data-hub",
        p2r_by_lei=p2r_map,
    )
    assert len(parsed_states) == 2
    assert compute_mda_stack(parsed_states[0]).status is MdaStatus.AVAILABLE
    # Withdrawn P2R blocks MDA downstream.
    assert compute_mda_stack(parsed_states[1]).status is MdaStatus.BLOCKED_MISSING_INPUTS

    path_csv = (
        b"scenario_name,scenario_label,issuer_id,lei,prudential_scope,year,reference_date,"
        b"cet1_ratio,at1_ratio,t2_ratio,includes_management_actions\n"
        b"eba_adv,EBA Adverse (Counterfactual),SYNBANK-ALPHA,549300SYNBANKALPHA01,consolidated,"
        b"0,2026-06-30,14.2,2.1,2.8,true\n"
        b"eba_adv,EBA Adverse (Counterfactual),SYNBANK-ALPHA,549300SYNBANKALPHA01,consolidated,"
        b"1,2027-06-30,9.1,2.0,2.7,true\n"
    )
    paths = parse_eba_stress_path_csv(
        path_csv,
        source_url="https://www.eba.europa.eu/eu-wide-stress-test-2025",
    )
    assert len(paths) == 1
    assert paths[0].is_counterfactual is True
    assert paths[0].includes_management_actions is True
    assert paths[0].points[1].cet1_ratio == pytest.approx(0.091)

    with pytest.raises(AdapterParseError, match="missing required columns"):
        parse_ecb_p2r_csv(b"bad_col\n1\n")


def test_deterministic_loss_absorption_states(beta_instrument: AT1Instrument) -> None:
    alpha = _alpha_with_basis()  # temporary_write_down
    perm_bond = alpha.model_copy(
        update={"loss_absorption_type": LossAbsorptionType.PERMANENT_WRITE_DOWN}
    )

    # 1. Coupon cancellation skips exact number of coupons non-cumulatively.
    cancel = value_loss_absorption_state(
        alpha,
        BASE_MARKET,
        LossAbsorptionSpec(
            event_type=LossAbsorptionEvent.COUPON_CANCELLATION,
            event_date=date(2026, 1, 1),
            cancelled_coupon_periods=3,
        ),
        horizon=1,
    )
    assert cancel.pv_loss < 0.0
    assert (cancel.stressed_cashflows["coupon_cashflow"] == 0.0).sum() == 3

    # 2. Temporary write-down with write-up recovers more PV than permanent write-down.
    twd = value_loss_absorption_state(
        alpha,
        BASE_MARKET,
        LossAbsorptionSpec(
            event_type=LossAbsorptionEvent.TEMPORARY_WRITE_DOWN,
            event_date=date(2027, 6, 1),
            write_down_fraction=0.5,
            write_up_date=date(2030, 1, 1),
            write_up_fraction=0.5,
        ),
        horizon=1,
    )
    pwd = value_loss_absorption_state(
        perm_bond,
        BASE_MARKET,
        LossAbsorptionSpec(
            event_type=LossAbsorptionEvent.PERMANENT_WRITE_DOWN,
            event_date=date(2027, 6, 1),
            write_down_fraction=0.5,
        ),
        horizon=1,
    )
    assert pwd.stressed_dirty_pv < twd.stressed_dirty_pv < twd.baseline.dirty_present_value

    # 3. Equity conversion delivers explicit conversion recovery at event_date.
    conv = value_loss_absorption_state(
        _beta_with_basis(beta_instrument),
        BASE_MARKET,
        LossAbsorptionSpec(
            event_type=LossAbsorptionEvent.EQUITY_CONVERSION,
            event_date=date(2027, 6, 30),
            conversion_recovery_pct_of_notional=0.25,
        ),
        horizon=1,
    )
    assert conv.pv_loss < 0.0
    assert conv.to_envelope().to_dict()["kind"] == "loss_absorption_valuation"

    # Contractual mismatch raises unless allow_counterfactual_mechanism=True.
    with pytest.raises(ValueError, match="does not match instrument contractual terms"):
        value_loss_absorption_state(
            alpha,
            BASE_MARKET,
            LossAbsorptionSpec(
                event_type=LossAbsorptionEvent.EQUITY_CONVERSION,
                event_date=date(2027, 6, 30),
                conversion_recovery_pct_of_notional=0.3,
            ),
        )


def test_counterfactual_capital_stress_path_replay_mda_and_trigger_breaches(
    beta_instrument: AT1Instrument,
    tmp_path: Path,
) -> None:
    states = {s.identity.issuer_id: s for s in load_issuer_states(ISSUERS_FILE)}
    paths = {p.scenario_name: p for p in load_capital_stress_paths(PATHS_FILE)}

    # Alpha: MDA breached in 2028-06-30 (9.4% < 9.875%), trigger 5.125% NOT breached.
    alpha_replay = replay_capital_stress_path(
        _alpha_with_basis(),
        states["SYNBANK-ALPHA"],
        paths["synthetic_adverse_mda"],
        BASE_MARKET,
        horizon=1,
    )
    assert alpha_replay.is_reconciled
    assert alpha_replay.counterfactual_disclaimer == COUNTERFACTUAL_DISCLAIMER
    assert "no secondary management-action add-back" in alpha_replay.management_action_guard
    assert alpha_replay.first_mda_breach_date == date(2028, 6, 30)
    assert alpha_replay.first_trigger_breach_date is None
    assert alpha_replay.triggered_event is LossAbsorptionEvent.COUPON_CANCELLATION
    assert alpha_replay.loss_absorption_valuation is not None
    assert alpha_replay.loss_absorption_valuation.pv_loss < 0.0
    assert len(alpha_replay.trajectory_dataframe()) == 4

    # Beta: 7.0% trigger breached in 2028-06-30 (6.4% < 7.0%) -> EQUITY_CONVERSION.
    beta_replay = replay_capital_stress_path(
        _beta_with_basis(beta_instrument),
        states["SYNBANK-BETA"],
        paths["synthetic_severe_trigger"],
        BASE_MARKET,
        horizon=1,
    )
    assert beta_replay.is_reconciled
    assert beta_replay.first_trigger_breach_date == date(2028, 6, 30)
    assert beta_replay.triggered_event is LossAbsorptionEvent.EQUITY_CONVERSION
    assert beta_replay.loss_absorption_valuation is not None
    assert beta_replay.loss_absorption_valuation.price_loss_pts < -40.0

    out = beta_replay.to_envelope().write_json(tmp_path / "replay.json")
    env = json.loads(out.read_text(encoding="utf-8"))
    assert env["kind"] == "capital_stress_path_replay"
    assert env["source"]["is_counterfactual"] is True

    # Scope mismatch on stress path blocks replay cleanly.
    solo_path = paths["synthetic_adverse_mda"].model_copy(
        update={"prudential_scope": PrudentialScope.SOLO}
    )
    blocked = replay_capital_stress_path(
        _alpha_with_basis(),
        states["SYNBANK-ALPHA"],
        solo_path,
        BASE_MARKET,
    )
    assert not blocked.is_reconciled
    assert blocked.reconciliation_status is ReconciliationStatus.BLOCKED_SCOPE_MISMATCH
    assert blocked.trajectory == ()
    assert blocked.loss_absorption_valuation is None


def test_capital_domain_and_loader_validation_guards(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="P2R shares"):
        CapitalRequirements(p2r_cet1_share=0.5, p2r_at1_share=0.2, p2r_t2_share=0.2)

    with pytest.raises(ValidationError, match="source_url"):
        DataProvenance(
            source_name="EBA",
            source_url=None,
            snapshot_sha256="a" * 64,
            retrieved_at_utc="2026-07-01T00:00:00Z",
            reference_date=date(2026, 6, 30),
            is_synthetic=False,
        )

    with pytest.raises(ValidationError, match="is_counterfactual"):
        CapitalStressPath(
            scenario_name="bad",
            scenario_label="Forecast",
            is_counterfactual=False,
            includes_management_actions=False,
            issuer_id="SYNBANK-ALPHA",
            issuer_lei="549300SYNBANKALPHA01",
            prudential_scope=PrudentialScope.CONSOLIDATED,
            points=(CapitalStressPoint(year=0, reference_date=date(2026, 6, 30), cet1_ratio=0.14),),
            provenance=DataProvenance(
                source_name="syn",
                snapshot_sha256="a" * 64,
                retrieved_at_utc="2026-07-01T00:00:00Z",
                reference_date=date(2026, 6, 30),
                is_synthetic=True,
            ),
        )

    with pytest.raises(ValidationError, match="issuer_lei"):
        EntityIdentity(
            issuer_id="X",
            issuer_name="Bank X",
            issuer_lei="NOT-A-LEI",
            prudential_scope=PrudentialScope.CONSOLIDATED,
            trigger_entity="Bank X",
            trigger_basis=TriggerBasis.CONSOLIDATED,
            resolution_entity="Bank X",
            reference_date=date(2026, 6, 30),
        )

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("wrong_key: []\n", encoding="utf-8")
    with pytest.raises(CapitalLoadError, match="top-level 'issuers' list"):
        load_issuer_states(bad_yaml)
    with pytest.raises(CapitalLoadError, match="top-level 'stress_paths' list"):
        load_capital_stress_paths(bad_yaml)
