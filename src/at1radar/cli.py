"""Command-line interface for AT1 Stress Radar.

Commands
--------
- ``at1radar validate``: validate all instrument and scenario YAML files.
- ``at1radar list-instruments``: list the instrument universe.
- ``at1radar list-scenarios``: list available stress scenarios.
- ``at1radar price``: value one instrument under both call states (flat or
  split risk-free + credit-spread mode).
- ``at1radar stress``: run a named stress scenario, report factor attribution
  with explicit nonlinear interaction, and optionally export JSON/CSV evidence.
- ``at1radar ladder``: build a multi-call extension ladder (including seasoned
  instruments and settlement/accrued conventions), call economics, and Greeks.
- ``at1radar capital``: reconcile an AT1 against an issuer capital state and
  report the CRD V MDA stack, trigger distance, and coupon discretion notice.
- ``at1radar replay``: replay a counterfactual bank capital stress path into
  deterministic MDA coupon-cancellation or loss-absorption valuation states.

Paths default to ``data/instruments``, ``data/scenarios/basic_scenarios.yaml``,
and ``data/capital/synthetic_*.yaml`` relative to the current working directory.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from at1radar.capital.mda import MdaStatus, evaluate_capital_ladder
from at1radar.capital.path_replay import replay_capital_stress_path
from at1radar.data.capital_loader import (
    DEFAULT_ISSUERS_FILE,
    DEFAULT_STRESS_PATHS_FILE,
    CapitalLoadError,
    load_capital_stress_paths,
    load_issuer_states,
)
from at1radar.data.instrument_loader import (
    DEFAULT_INSTRUMENTS_DIR,
    InstrumentLoadError,
    load_instruments,
)
from at1radar.data.scenario_loader import (
    DEFAULT_SCENARIOS_FILE,
    ScenarioLoadError,
    load_scenarios,
)
from at1radar.domain.scenarios import CallState
from at1radar.pricing.extension_cliff import build_extension_ladder
from at1radar.pricing.state_pricing import (
    MarketAssumptions,
    value_both_states,
    value_both_states_from_market,
)
from at1radar.stress.engine import run_stress_scenario
from at1radar.stress.export import (
    write_attribution_csv,
    write_cashflows_csv,
    write_evidence_json,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ``at1radar`` CLI."""
    parser = argparse.ArgumentParser(
        prog="at1radar",
        description="Research workbench for AT1 call, extension, and stress analysis.",
    )
    parser.add_argument(
        "--instruments-dir",
        type=Path,
        default=DEFAULT_INSTRUMENTS_DIR,
        help="Directory containing instrument YAML files.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser(
        "validate", help="Validate all instrument and scenario YAML files."
    )
    validate.add_argument(
        "--scenarios-file",
        type=Path,
        default=DEFAULT_SCENARIOS_FILE,
        help="Scenario YAML file to validate.",
    )

    subparsers.add_parser("list-instruments", help="List the instrument universe.")

    list_scenarios = subparsers.add_parser(
        "list-scenarios", help="List available stress scenarios."
    )
    list_scenarios.add_argument(
        "--scenarios-file",
        type=Path,
        default=DEFAULT_SCENARIOS_FILE,
        help="Scenario YAML file to list.",
    )

    price = subparsers.add_parser(
        "price", help="Value one instrument under the called and extended states."
    )
    price.add_argument("--instrument", required=True, help="instrument_id to price.")
    price.add_argument(
        "--valuation-date",
        required=True,
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Valuation date (from issue date up to, but not including, first call).",
    )
    price.add_argument(
        "--discount-rate",
        type=float,
        default=None,
        help="Flat annual discount rate as a decimal, e.g. 0.08 for 8%%.",
    )
    price.add_argument(
        "--risk-free-rate",
        type=float,
        default=None,
        help="Risk-free annual rate as a decimal (use with --credit-spread).",
    )
    price.add_argument(
        "--credit-spread",
        type=float,
        default=None,
        help="Credit spread as a decimal (use with --risk-free-rate).",
    )
    price.add_argument(
        "--reset-rate",
        required=True,
        type=float,
        help="Assumed reset benchmark rate as a decimal, e.g. 0.03 for 3%%.",
    )

    stress = subparsers.add_parser(
        "stress",
        help="Run a named stress scenario with factor attribution and optional export.",
    )
    stress.add_argument("--instrument", required=True, help="instrument_id to stress-test.")
    stress.add_argument("--scenario", required=True, help="Scenario name to run.")
    stress.add_argument(
        "--scenarios-file",
        type=Path,
        default=DEFAULT_SCENARIOS_FILE,
        help="Scenario YAML file containing the named scenario.",
    )
    stress.add_argument(
        "--valuation-date",
        required=True,
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Valuation date (from issue date up to, but not including, first call).",
    )
    stress.add_argument(
        "--risk-free-rate",
        required=True,
        type=float,
        help="Base annual risk-free rate as a decimal, e.g. 0.03 for 3%%.",
    )
    stress.add_argument(
        "--credit-spread",
        required=True,
        type=float,
        help="Base annual credit spread as a decimal, e.g. 0.05 for 5%%.",
    )
    stress.add_argument(
        "--reset-rate",
        required=True,
        type=float,
        help="Base assumed reset benchmark rate as a decimal, e.g. 0.03 for 3%%.",
    )
    stress.add_argument(
        "--base-call-state",
        choices=[state.value for state in CallState],
        default=CallState.CALLED_AT_FIRST_CALL.value,
        help="Base deterministic call state before applying the scenario.",
    )
    stress.add_argument(
        "--export-json",
        type=Path,
        default=None,
        help="Write a complete reproducible JSON evidence pack to this path.",
    )
    stress.add_argument(
        "--export-csv",
        type=Path,
        default=None,
        help="Write factor attribution rows to this CSV path.",
    )
    stress.add_argument(
        "--export-cashflows-csv",
        type=Path,
        default=None,
        help="Write combined base and stressed cash flows to this CSV path.",
    )

    ladder = subparsers.add_parser(
        "ladder",
        help="Build a multi-call extension ladder with call economics and Greeks.",
    )
    ladder.add_argument("--instrument", required=True, help="instrument_id to analyse.")
    ladder.add_argument(
        "--valuation-date",
        required=True,
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Valuation date (on or after issue date, including seasoned post-first-call dates).",
    )
    ladder.add_argument(
        "--risk-free-rate",
        required=True,
        type=float,
        help="Annual risk-free rate as a decimal, e.g. 0.03 for 3%%.",
    )
    ladder.add_argument(
        "--credit-spread",
        required=True,
        type=float,
        help="Annual credit spread as a decimal, e.g. 0.05 for 5%%.",
    )
    ladder.add_argument(
        "--reset-rate",
        required=True,
        type=float,
        help="Assumed reset benchmark rate as a decimal, e.g. 0.03 for 3%%.",
    )
    ladder.add_argument(
        "--horizons",
        type=int,
        default=5,
        help="Number of call horizons to evaluate (0..N-1). Defaults to 5.",
    )
    ladder.add_argument(
        "--settlement-days",
        type=int,
        default=0,
        help="Calendar-day settlement offset added to valuation date. Defaults to 0.",
    )
    ladder.add_argument(
        "--export-json",
        type=Path,
        default=None,
        help="Write the versioned ResultEnvelope JSON to this path.",
    )

    capital = subparsers.add_parser(
        "capital",
        help="Reconcile an AT1 contract against issuer capital disclosures and MDA stack.",
    )
    capital.add_argument("--instrument", required=True, help="instrument_id to inspect.")
    capital.add_argument(
        "--issuers-file",
        type=Path,
        default=DEFAULT_ISSUERS_FILE,
        help="YAML file containing IssuerState disclosures.",
    )
    capital.add_argument(
        "--scope",
        default=None,
        help="Optional prudential scope override when selecting among issuer states.",
    )
    capital.add_argument(
        "--export-json",
        type=Path,
        default=None,
        help="Write the versioned ResultEnvelope JSON to this path.",
    )

    replay = subparsers.add_parser(
        "replay",
        help="Replay a counterfactual bank capital stress path onto an AT1 contract.",
    )
    replay.add_argument("--instrument", required=True, help="instrument_id to evaluate.")
    replay.add_argument("--path", required=True, help="scenario_name of the capital stress path.")
    replay.add_argument(
        "--issuers-file",
        type=Path,
        default=DEFAULT_ISSUERS_FILE,
        help="YAML file containing IssuerState disclosures.",
    )
    replay.add_argument(
        "--stress-paths-file",
        type=Path,
        default=DEFAULT_STRESS_PATHS_FILE,
        help="YAML file containing counterfactual CapitalStressPath definitions.",
    )
    replay.add_argument(
        "--valuation-date",
        required=True,
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Valuation date (on or after issue date).",
    )
    replay.add_argument("--risk-free-rate", required=True, type=float)
    replay.add_argument("--credit-spread", required=True, type=float)
    replay.add_argument("--reset-rate", required=True, type=float)
    replay.add_argument("--horizon", type=int, default=1)
    replay.add_argument("--settlement-days", type=int, default=0)
    replay.add_argument("--write-down-fraction", type=float, default=1.0)
    replay.add_argument("--conversion-recovery", type=float, default=0.25)
    replay.add_argument(
        "--export-json",
        type=Path,
        default=None,
        help="Write the versioned ResultEnvelope JSON to this path.",
    )
    return parser


def _cmd_validate(args: argparse.Namespace) -> int:
    instruments = load_instruments(args.instruments_dir)
    print(f"OK: {len(instruments)} instrument(s) validated in {args.instruments_dir}")
    scenarios = load_scenarios(args.scenarios_file)
    print(f"OK: {len(scenarios)} scenario(s) validated in {args.scenarios_file}")
    return 0


def _cmd_list_instruments(args: argparse.Namespace) -> int:
    instruments = load_instruments(args.instruments_dir)
    for instrument in instruments:
        print(
            f"{instrument.instrument_id:<18} {instrument.issuer_name:<24} "
            f"{instrument.current_coupon_rate:.4%} {instrument.coupon_frequency.value:<10} "
            f"first call {instrument.first_call_date}"
        )
    return 0


def _cmd_list_scenarios(args: argparse.Namespace) -> int:
    scenarios = load_scenarios(args.scenarios_file)
    for scenario in scenarios:
        print(
            f"{scenario.name:<22} rf {scenario.risk_free_rate_shock_bps:+6.0f} bps  "
            f"cs {scenario.credit_spread_shock_bps:+6.0f} bps  "
            f"reset {scenario.reset_rate_shock_bps:+6.0f} bps  "
            f"call {scenario.call_assumption.value}"
        )
    return 0


def _cmd_price(args: argparse.Namespace) -> int:
    using_flat = args.discount_rate is not None
    using_split = args.risk_free_rate is not None or args.credit_spread is not None
    if using_flat and using_split:
        raise ValueError(
            "provide either --discount-rate or both --risk-free-rate and --credit-spread, not both"
        )
    if not using_flat and not (args.risk_free_rate is not None and args.credit_spread is not None):
        raise ValueError(
            "provide either --discount-rate or both --risk-free-rate and --credit-spread"
        )

    instruments = {i.instrument_id: i for i in load_instruments(args.instruments_dir)}
    if args.instrument not in instruments:
        raise InstrumentLoadError(
            f"unknown instrument '{args.instrument}'; available: {sorted(instruments)}"
        )
    instrument = instruments[args.instrument]

    if using_flat:
        results = value_both_states(
            instrument=instrument,
            valuation_date=args.valuation_date,
            flat_discount_rate=args.discount_rate,
            assumed_reset_benchmark_rate=args.reset_rate,
        )
        rate_summary = f"discount rate {args.discount_rate:.4%}"
    else:
        market = MarketAssumptions(
            valuation_date=args.valuation_date,
            risk_free_rate=args.risk_free_rate,
            credit_spread=args.credit_spread,
            assumed_reset_benchmark_rate=args.reset_rate,
        )
        results = value_both_states_from_market(instrument=instrument, market=market)
        rate_summary = (
            f"risk-free {market.risk_free_rate:.4%} + credit spread {market.credit_spread:.4%} "
            f"= {market.discount_rate:.4%}"
        )

    print(f"{instrument.instrument_name} ({instrument.instrument_id})")
    print(
        f"valuation date {args.valuation_date} | {rate_summary} "
        f"| assumed reset benchmark {args.reset_rate:.4%}"
    )
    print("Simplified model values (research illustration, not fair value):")
    for state, result in results.items():
        print(
            f"  {state.value:<24} terminal {result.terminal_date}  "
            f"PV {result.present_value:>14,.2f} {instrument.currency.value}  "
            f"price {result.model_price_pct_of_notional:>8.3f}% of notional  "
            f"({result.num_cashflows} cash flows)"
        )
    return 0


def _cmd_stress(args: argparse.Namespace) -> int:
    instruments = {i.instrument_id: i for i in load_instruments(args.instruments_dir)}
    if args.instrument not in instruments:
        raise InstrumentLoadError(
            f"unknown instrument '{args.instrument}'; available: {sorted(instruments)}"
        )
    instrument = instruments[args.instrument]

    scenarios = {s.name: s for s in load_scenarios(args.scenarios_file)}
    if args.scenario not in scenarios:
        raise ScenarioLoadError(
            f"unknown scenario '{args.scenario}'; available: {sorted(scenarios)}"
        )
    scenario = scenarios[args.scenario]

    market = MarketAssumptions(
        valuation_date=args.valuation_date,
        risk_free_rate=args.risk_free_rate,
        credit_spread=args.credit_spread,
        assumed_reset_benchmark_rate=args.reset_rate,
    )
    result = run_stress_scenario(
        instrument=instrument,
        scenario=scenario,
        market=market,
        base_call_state=CallState(args.base_call_state),
    )

    ccy = instrument.currency.value
    print(f"{instrument.instrument_name} ({instrument.instrument_id}) — scenario '{scenario.name}'")
    print(f"description: {scenario.description.strip()}")
    print(
        f"valuation date {market.valuation_date} | "
        f"rf {market.risk_free_rate:.4%} -> {result.stressed_market.risk_free_rate:.4%} | "
        f"cs {market.credit_spread:.4%} -> {result.stressed_market.credit_spread:.4%} | "
        f"reset {market.assumed_reset_benchmark_rate:.4%} -> "
        f"{result.stressed_market.assumed_reset_benchmark_rate:.4%} | "
        f"call {result.base_call_state.value} -> {scenario.call_assumption.value}"
    )
    print("Simplified model stress results (research illustration, not fair value):")
    print(
        f"  {'Base value':<28} PV {result.base_valuation.present_value:>14,.2f} {ccy}  "
        f"price {result.base_valuation.model_price_pct_of_notional:>8.3f}% of notional"
    )
    print(
        f"  {'Stressed value':<28} PV {result.stressed_valuation.present_value:>14,.2f} {ccy}  "
        f"price {result.stressed_valuation.model_price_pct_of_notional:>8.3f}% of notional"
    )
    print(
        f"  {'Total change':<28} PV {result.pv_change:>+14,.2f} {ccy}  "
        f"price {result.price_change_pts:>+8.3f} pts"
    )
    print(f"Factor attribution ({result.attribution_method}):")
    for entry in result.attribution:
        print(
            f"  {entry.label:<36} {entry.pv_impact:>+12,.2f} {ccy}  "
            f"({entry.price_impact_pts:>+7.3f} pts)"
        )
    print(f"  Reconciliation diff: {result.reconciliation_diff_bps:+.6f} bps of notional")

    if result.informational_shocks:
        print("Informational shocks (not applied to valuation in v0.2):")
        for shock in result.informational_shocks:
            print(f"  {shock.name}: {shock.value:+.4f} — {shock.note}")

    if args.export_json is not None:
        written = write_evidence_json(result, args.export_json)
        print(f"Exported JSON evidence pack: {written}")
    if args.export_csv is not None:
        written = write_attribution_csv(result, args.export_csv)
        print(f"Exported attribution CSV: {written}")
    if args.export_cashflows_csv is not None:
        written = write_cashflows_csv(result, args.export_cashflows_csv)
        print(f"Exported cash-flow CSV: {written}")
    return 0


def _cmd_ladder(args: argparse.Namespace) -> int:
    instruments = {i.instrument_id: i for i in load_instruments(args.instruments_dir)}
    if args.instrument not in instruments:
        raise InstrumentLoadError(
            f"unknown instrument '{args.instrument}'; available: {sorted(instruments)}"
        )
    instrument = instruments[args.instrument]
    market = MarketAssumptions(
        valuation_date=args.valuation_date,
        risk_free_rate=args.risk_free_rate,
        credit_spread=args.credit_spread,
        assumed_reset_benchmark_rate=args.reset_rate,
    )
    ladder = build_extension_ladder(
        instrument=instrument,
        market=market,
        num_horizons=args.horizons,
        settlement_days=args.settlement_days,
    )

    print(f"{instrument.instrument_name} ({instrument.instrument_id}) — extension ladder")
    print(
        f"valuation {market.valuation_date} | settlement {ladder.settlement_date} "
        f"(T+{ladder.settlement_days}) | rf {market.risk_free_rate:.4%} + "
        f"cs {market.credit_spread:.4%} = {market.discount_rate:.4%} | "
        f"reset {market.assumed_reset_benchmark_rate:.4%}"
    )
    print("Simplified extension-cliff ladder (research illustration, not fair value):")
    print(
        f"  {'H':>2}  {'Call date':<10}  {'Dirty %':>8}  {'Clean %':>8}  {'Accr %':>7}  "
        f"{'Incr pts':>9}  {'Cum pts':>9}  {'CS01 pts':>9}  {'Rst01 pts':>9}  {'CFs':>4}"
    )
    metrics_by_h = {m.horizon: m for m in ladder.risk_metrics}
    for h in ladder.horizons:
        risk = metrics_by_h[h.horizon]
        print(
            f"  {h.horizon:>2}  {h.call_date!s:<10}  {h.dirty_price_pct:>8.3f}  "
            f"{h.clean_price_pct:>8.3f}  {h.accrued_pct:>7.3f}  "
            f"{h.incremental_extension_pts:>+9.3f}  {h.cumulative_extension_pts:>+9.3f}  "
            f"{risk.cs01_pts:>+9.4f}  {risk.reset_dv01_pts:>+9.4f}  {h.num_cashflows:>4}"
        )

    if ladder.call_economics is not None:
        econ = ladder.call_economics
        print(f"Call economics (horizon 0 -> horizon {econ.comparison_horizon}):")
        print(
            f"  Break-even reset benchmark:  {econ.break_even_reset_benchmark_rate:.4%} "
            f"(current {econ.current_reset_benchmark_rate:.4%}, "
            f"gap {econ.reset_rate_gap_bps:+.1f} bps)"
        )
        print(
            f"  Refinancing spread threshold: {econ.refinancing_spread_threshold_bps:.1f} bps "
            f"(current {econ.current_credit_spread_bps:.1f} bps, "
            f"margin {econ.contractual_reset_margin_bps:.1f} bps, "
            f"spread vs threshold {econ.spread_vs_threshold_bps:+.1f} bps)"
        )

    if args.export_json is not None:
        written = ladder.to_envelope().write_json(args.export_json)
        print(f"Exported versioned ResultEnvelope JSON: {written}")
    return 0


def _cmd_capital(args: argparse.Namespace) -> int:
    instruments = {i.instrument_id: i for i in load_instruments(args.instruments_dir)}
    if args.instrument not in instruments:
        raise InstrumentLoadError(
            f"unknown instrument '{args.instrument}'; available: {sorted(instruments)}"
        )
    instrument = instruments[args.instrument]
    issuer_states = load_issuer_states(args.issuers_file)
    candidates = [s for s in issuer_states if s.identity.issuer_id == instrument.issuer_id]
    if args.scope is not None:
        candidates = [s for s in candidates if s.identity.prudential_scope.value == args.scope]
    if not candidates:
        raise CapitalLoadError(
            f"no issuer capital state found for issuer_id='{instrument.issuer_id}'"
            + (f" and scope='{args.scope}'" if args.scope is not None else "")
        )
    issuer_state = candidates[0]
    result = evaluate_capital_ladder(instrument, issuer_state)

    print(f"{instrument.instrument_name} ({instrument.instrument_id}) — capital ladder")
    print(
        f"issuer {issuer_state.identity.issuer_name} | LEI {issuer_state.identity.issuer_lei} | "
        f"scope {issuer_state.identity.prudential_scope.value} | as-of {issuer_state.as_of_date}"
    )
    print(f"Reconciliation: {result.reconciliation_status.value}")
    for note in result.reconciliation_notes:
        print(f"  {note}")
    if result.is_reconciled and result.mda_stack is not None:
        stack = result.mda_stack
        print(f"  Reported CET1 ratio:          {stack.reported_cet1_ratio:.2%}")
        print(
            f"  Contractual CET1 trigger:     {result.contractual_cet1_trigger:.3%} "
            f"(distance {result.trigger_distance_bps:+.1f} bps)"
        )
        if stack.status is MdaStatus.AVAILABLE and stack.mda_trigger_cet1 is not None:
            assert stack.p2r_cet1 is not None
            assert stack.total_shortfall_to_cet1 is not None
            assert stack.combined_buffer_requirement is not None
            assert stack.mda_headroom_bps is not None
            print(
                f"  Binding CET1 MDA trigger:     {stack.mda_trigger_cet1:.3%} "
                f"(headroom {stack.mda_headroom_bps:+.1f} bps, breached={stack.mda_breached})"
            )
            print(
                f"    P1 CET1 {stack.pillar1_cet1:.2%} + P2R CET1 {stack.p2r_cet1:.2%} + "
                f"AT1/T2 shortfall {stack.total_shortfall_to_cet1:.2%} + "
                f"CBR {stack.combined_buffer_requirement:.2%}"
            )
            if stack.p2g_non_binding_threshold is not None and stack.p2g_headroom_bps is not None:
                print(
                    f"  Non-binding P2G threshold:    {stack.p2g_non_binding_threshold:.3%} "
                    f"(headroom {stack.p2g_headroom_bps:+.1f} bps, non-binding)"
                )
        else:
            print(f"  MDA stack blocked (missing inputs): {', '.join(stack.missing_inputs)}")
    print(f"Coupon discretion: {result.coupon_discretion_notice}")
    if args.export_json is not None:
        written = result.to_envelope().write_json(args.export_json)
        print(f"Exported versioned ResultEnvelope JSON: {written}")
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    instruments = {i.instrument_id: i for i in load_instruments(args.instruments_dir)}
    if args.instrument not in instruments:
        raise InstrumentLoadError(
            f"unknown instrument '{args.instrument}'; available: {sorted(instruments)}"
        )
    instrument = instruments[args.instrument]
    issuer_states = load_issuer_states(args.issuers_file)
    matching_states = [s for s in issuer_states if s.identity.issuer_id == instrument.issuer_id]
    if not matching_states:
        raise CapitalLoadError(f"no issuer state found for issuer_id='{instrument.issuer_id}'")
    issuer_state = matching_states[0]

    paths = load_capital_stress_paths(args.stress_paths_file)
    matching_paths = [p for p in paths if p.scenario_name == args.path]
    if not matching_paths:
        avail = sorted({p.scenario_name for p in paths})
        raise CapitalLoadError(f"unknown stress path '{args.path}'; available: {avail}")
    stress_path = matching_paths[0]
    market = MarketAssumptions(
        valuation_date=args.valuation_date,
        risk_free_rate=args.risk_free_rate,
        credit_spread=args.credit_spread,
        assumed_reset_benchmark_rate=args.reset_rate,
    )
    result = replay_capital_stress_path(
        instrument=instrument,
        issuer_state=issuer_state,
        stress_path=stress_path,
        market=market,
        horizon=args.horizon,
        settlement_days=args.settlement_days,
        write_down_fraction_on_trigger=args.write_down_fraction,
        conversion_recovery_on_trigger=args.conversion_recovery,
    )

    print(
        f"{instrument.instrument_name} ({instrument.instrument_id}) — "
        f"replay '{stress_path.scenario_name}'"
    )
    print(f"Notice: {result.counterfactual_disclaimer}")
    print(f"Management actions: {result.management_action_guard}")
    print(f"Reconciliation: {result.reconciliation_status.value}")
    if result.is_reconciled:
        print(
            f"  {'Yr':>2}  {'Date':<10}  {'CET1':>7}  {'MDA':>7}  {'MDA bps':>9}  "
            f"{'Trig bps':>9}  {'Breach':<12}"
        )
        for pt in result.trajectory:
            mda_str = f"{pt.mda_trigger_cet1:.2%}" if pt.mda_trigger_cet1 is not None else "   n/a "
            mda_bps = (
                f"{pt.mda_headroom_bps:>+9.1f}" if pt.mda_headroom_bps is not None else "      n/a"
            )
            breach = "TRIGGER" if pt.trigger_breached else ("MDA" if pt.mda_breached else "none")
            print(
                f"  {pt.year:>2}  {pt.reference_date!s:<10}  {pt.cet1_ratio:>7.2%}  "
                f"{mda_str:>7}  {mda_bps}  {pt.trigger_distance_bps:>+9.1f}  {breach:<12}"
            )
        if result.loss_absorption_valuation is not None:
            lv = result.loss_absorption_valuation
            print(
                f"Triggered state: {lv.spec.event_type.value} on {lv.spec.event_date} | "
                f"baseline {lv.baseline.dirty_price_pct:.3f}% -> stressed "
                f"{lv.stressed_dirty_price_pct:.3f}% ({lv.price_loss_pts:+.3f} pts)"
            )
        else:
            print("Triggered state: none (no MDA or contractual CET1 trigger breach along path)")
    print(f"Coupon discretion: {result.coupon_discretion_notice}")
    if args.export_json is not None:
        written = result.to_envelope().write_json(args.export_json)
        print(f"Exported versioned ResultEnvelope JSON: {written}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns a process exit code."""
    args = build_parser().parse_args(argv)
    handlers = {
        "validate": _cmd_validate,
        "list-instruments": _cmd_list_instruments,
        "list-scenarios": _cmd_list_scenarios,
        "price": _cmd_price,
        "stress": _cmd_stress,
        "ladder": _cmd_ladder,
        "capital": _cmd_capital,
        "replay": _cmd_replay,
    }
    try:
        return handlers[args.command](args)
    except (
        InstrumentLoadError,
        ScenarioLoadError,
        CapitalLoadError,
        ValueError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
