"""Tests for the v0.2 scenario stress engine, attribution, and evidence export."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from at1radar.data.scenario_loader import load_scenarios
from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState, Scenario
from at1radar.pricing.state_pricing import MarketAssumptions, value_both_states_from_market
from at1radar.stress.engine import (
    AttributionFactor,
    run_stress_scenario,
    run_stress_scenarios,
)
from at1radar.stress.export import (
    EVIDENCE_SCHEMA_VERSION,
    attribution_to_csv,
    build_evidence_pack,
    cashflows_to_csv,
    reproduce_from_evidence_pack,
    write_attribution_csv,
    write_cashflows_csv,
    write_evidence_json,
)
from tests.conftest import VALUATION_DATE

BASE_MARKET = MarketAssumptions(
    valuation_date=VALUATION_DATE,
    risk_free_rate=0.03,
    credit_spread=0.05,
    assumed_reset_benchmark_rate=0.03,
)


def _make_scenario(**overrides: object) -> Scenario:
    base: dict[str, object] = {
        "name": "custom",
        "description": "Custom test scenario.",
        "risk_free_rate_shock_bps": 0.0,
        "credit_spread_shock_bps": 0.0,
        "reset_rate_shock_bps": 0.0,
        "call_assumption": CallState.CALLED_AT_FIRST_CALL,
    }
    base.update(overrides)
    return Scenario.model_validate(base)


def test_base_case_reproduces_unshocked_state(
    alpha_instrument: AT1Instrument, repo_scenarios_file: Path
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    result = run_stress_scenario(alpha_instrument, scenarios["base_case"], BASE_MARKET)

    assert result.stressed_valuation.present_value == pytest.approx(
        result.base_valuation.present_value
    )
    assert result.pv_change == pytest.approx(0.0, abs=1e-12)
    assert result.price_change_pts == pytest.approx(0.0, abs=1e-12)
    for entry in result.attribution:
        assert entry.pv_impact == pytest.approx(0.0, abs=1e-12)
    assert abs(result.reconciliation_diff_bps) < 1e-9
    assert result.informational_shocks == ()


def test_single_credit_spread_shock_has_zero_interaction(
    alpha_instrument: AT1Instrument, repo_scenarios_file: Path
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    result = run_stress_scenario(alpha_instrument, scenarios["credit_repricing_150"], BASE_MARKET)
    by_factor = result.attribution_by_factor

    assert result.pv_change < 0.0
    assert by_factor[AttributionFactor.CREDIT_SPREAD].pv_impact == pytest.approx(result.pv_change)
    assert by_factor[AttributionFactor.RISK_FREE_RATE].pv_impact == pytest.approx(0.0, abs=1e-12)
    assert by_factor[AttributionFactor.RESET_RATE].pv_impact == pytest.approx(0.0, abs=1e-12)
    assert by_factor[AttributionFactor.CALL_STATE].pv_impact == pytest.approx(0.0, abs=1e-12)
    assert by_factor[AttributionFactor.INTERACTION].pv_impact == pytest.approx(0.0, abs=1e-12)
    assert abs(result.reconciliation_diff_bps) < 1e-9


def test_equal_rf_and_credit_spread_shocks_produce_identical_standalone_pv_impact(
    alpha_instrument: AT1Instrument,
) -> None:
    rf_scenario = _make_scenario(name="rf_up", risk_free_rate_shock_bps=125.0)
    cs_scenario = _make_scenario(name="cs_up", credit_spread_shock_bps=125.0)

    rf_result = run_stress_scenario(alpha_instrument, rf_scenario, BASE_MARKET)
    cs_result = run_stress_scenario(alpha_instrument, cs_scenario, BASE_MARKET)

    assert rf_result.pv_change == pytest.approx(cs_result.pv_change)
    assert rf_result.attribution_by_factor[
        AttributionFactor.RISK_FREE_RATE
    ].pv_impact == pytest.approx(
        cs_result.attribution_by_factor[AttributionFactor.CREDIT_SPREAD].pv_impact
    )


def test_reset_rate_shock_only_affects_extended_state(alpha_instrument: AT1Instrument) -> None:
    scenario_called = _make_scenario(
        name="reset_called",
        reset_rate_shock_bps=150.0,
        call_assumption=CallState.CALLED_AT_FIRST_CALL,
    )
    res_called = run_stress_scenario(
        alpha_instrument,
        scenario_called,
        BASE_MARKET,
        base_call_state=CallState.CALLED_AT_FIRST_CALL,
    )
    assert res_called.pv_change == pytest.approx(0.0, abs=1e-12)

    scenario_ext = _make_scenario(
        name="reset_ext",
        reset_rate_shock_bps=150.0,
        call_assumption=CallState.EXTENDED_TO_NEXT_CALL,
    )
    res_ext = run_stress_scenario(
        alpha_instrument,
        scenario_ext,
        BASE_MARKET,
        base_call_state=CallState.EXTENDED_TO_NEXT_CALL,
    )
    assert res_ext.pv_change > 0.0
    assert res_ext.attribution_by_factor[AttributionFactor.RESET_RATE].pv_impact == pytest.approx(
        res_ext.pv_change
    )


def test_pure_call_extension_matches_state_pricing_difference(
    alpha_instrument: AT1Instrument,
) -> None:
    states = value_both_states_from_market(alpha_instrument, BASE_MARKET)
    expected_diff = (
        states[CallState.EXTENDED_TO_NEXT_CALL].present_value
        - states[CallState.CALLED_AT_FIRST_CALL].present_value
    )
    scenario = _make_scenario(
        name="extend_only",
        call_assumption=CallState.EXTENDED_TO_NEXT_CALL,
    )
    result = run_stress_scenario(alpha_instrument, scenario, BASE_MARKET)
    assert result.pv_change == pytest.approx(expected_diff)
    assert result.attribution_by_factor[AttributionFactor.CALL_STATE].pv_impact == pytest.approx(
        expected_diff
    )
    assert result.attribution_by_factor[AttributionFactor.INTERACTION].pv_impact == pytest.approx(
        0.0, abs=1e-12
    )


def test_forced_extension_exposes_negative_wrong_way_interaction_and_reconciles(
    alpha_instrument: AT1Instrument, repo_scenarios_file: Path
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    result = run_stress_scenario(alpha_instrument, scenarios["forced_extension"], BASE_MARKET)
    by_factor = result.attribution_by_factor

    # Spread widening + longer duration produces a strictly negative interaction term.
    assert by_factor[AttributionFactor.CREDIT_SPREAD].pv_impact < 0.0
    assert by_factor[AttributionFactor.CALL_STATE].pv_impact < 0.0
    assert by_factor[AttributionFactor.INTERACTION].pv_impact < 0.0
    assert by_factor[AttributionFactor.INTERACTION].is_interaction is True

    # Direct stressed revaluation and reported attribution reconcile well inside 1 bp.
    assert abs(result.reconciliation_diff_bps) < 1.0
    assert sum(e.pv_impact for e in result.attribution) == pytest.approx(result.pv_change)
    assert sum(e.price_impact_pts for e in result.attribution) == pytest.approx(
        result.price_change_pts
    )


def test_informational_shocks_are_recorded_and_do_not_change_valuation(
    alpha_instrument: AT1Instrument, repo_scenarios_file: Path
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    forced = scenarios["forced_extension"]
    forced_no_info = forced.model_copy(
        update={"issuer_equity_shock": None, "cet1_ratio_shock": None}
    )

    res_with_info = run_stress_scenario(alpha_instrument, forced, BASE_MARKET)
    res_without_info = run_stress_scenario(alpha_instrument, forced_no_info, BASE_MARKET)

    assert res_with_info.pv_change == pytest.approx(res_without_info.pv_change)
    names = [shock.name for shock in res_with_info.informational_shocks]
    assert names == ["issuer_equity_shock", "cet1_ratio_shock"]
    assert res_without_info.informational_shocks == ()


def test_all_repo_scenarios_reconcile_on_both_instruments(
    alpha_instrument: AT1Instrument,
    beta_instrument: AT1Instrument,
    repo_scenarios_file: Path,
) -> None:
    scenarios = load_scenarios(repo_scenarios_file)
    for instrument in (alpha_instrument, beta_instrument):
        results = run_stress_scenarios(instrument, scenarios, BASE_MARKET)
        assert len(results) == len(scenarios)
        for result in results:
            assert abs(result.reconciliation_diff_bps) < 1.0
            assert sum(e.pv_impact for e in result.attribution) == pytest.approx(result.pv_change)


def test_evidence_pack_json_roundtrip_reproduces_identical_run(
    alpha_instrument: AT1Instrument,
    repo_scenarios_file: Path,
    tmp_path: Path,
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    original = run_stress_scenario(alpha_instrument, scenarios["forced_extension"], BASE_MARKET)

    out_path = tmp_path / "packs" / "forced_extension.json"
    written = write_evidence_json(original, out_path)
    assert written == out_path

    loaded_pack = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded_pack["schema_version"] == EVIDENCE_SCHEMA_VERSION
    assert loaded_pack["model_version"] == original.model_version
    assert len(loaded_pack["base_valuation"]["cashflows"]) == original.base_valuation.num_cashflows
    assert (
        len(loaded_pack["stressed_valuation"]["cashflows"])
        == original.stressed_valuation.num_cashflows
    )

    replayed = reproduce_from_evidence_pack(loaded_pack)
    assert replayed.base_valuation.present_value == pytest.approx(
        original.base_valuation.present_value, abs=1e-9
    )
    assert replayed.stressed_valuation.present_value == pytest.approx(
        original.stressed_valuation.present_value, abs=1e-9
    )
    assert replayed.pv_change == pytest.approx(original.pv_change, abs=1e-9)
    for orig_entry, replay_entry in zip(original.attribution, replayed.attribution, strict=True):
        assert replay_entry.factor is orig_entry.factor
        assert replay_entry.pv_impact == pytest.approx(orig_entry.pv_impact, abs=1e-9)


def test_reproduce_rejects_unsupported_schema_version(
    alpha_instrument: AT1Instrument, repo_scenarios_file: Path
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    result = run_stress_scenario(alpha_instrument, scenarios["base_case"], BASE_MARKET)
    pack = build_evidence_pack(result)
    pack["schema_version"] = "9.9.9"

    with pytest.raises(ValueError, match="unsupported evidence pack schema_version"):
        reproduce_from_evidence_pack(pack)


def test_csv_exports_contain_attribution_and_both_cashflow_legs(
    alpha_instrument: AT1Instrument,
    repo_scenarios_file: Path,
    tmp_path: Path,
) -> None:
    scenarios = {s.name: s for s in load_scenarios(repo_scenarios_file)}
    result = run_stress_scenario(alpha_instrument, scenarios["forced_extension"], BASE_MARKET)

    attr_path = write_attribution_csv(result, tmp_path / "attribution.csv")
    cf_path = write_cashflows_csv(result, tmp_path / "cashflows.csv")

    attr_rows = list(csv.DictReader(io.StringIO(attr_path.read_text(encoding="utf-8"))))
    assert len(attr_rows) == len(result.attribution)
    assert [r["factor"] for r in attr_rows] == [e.factor.value for e in result.attribution]
    assert attribution_to_csv(result) == attr_path.read_text(encoding="utf-8")

    cf_rows = list(csv.DictReader(io.StringIO(cf_path.read_text(encoding="utf-8"))))
    assert len(cf_rows) == (
        result.base_valuation.num_cashflows + result.stressed_valuation.num_cashflows
    )
    assert {r["valuation_leg"] for r in cf_rows} == {"base", "stressed"}
    assert cashflows_to_csv(result) == cf_path.read_text(encoding="utf-8")
