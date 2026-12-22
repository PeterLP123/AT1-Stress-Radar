"""Interactive Streamlit workbench for AT1 Stress Radar.

All domain, pricing, and stress calculations live in the ``at1radar`` package;
this module wires user inputs to package functions and renders the results.

Run from the repository root with::

    uv run streamlit run app/streamlit_app.py
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from at1radar.data.instrument_loader import InstrumentLoadError, load_instruments
from at1radar.data.scenario_loader import ScenarioLoadError, load_scenarios
from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState
from at1radar.pricing.state_pricing import (
    MarketAssumptions,
    StateValuationResult,
    value_both_states,
    value_both_states_from_market,
)
from at1radar.stress.engine import StressTestResult, run_stress_scenario
from at1radar.stress.export import (
    attribution_to_csv,
    cashflows_to_csv,
    evidence_pack_to_json,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTRUMENTS_DIR = REPO_ROOT / "data" / "instruments"
SCENARIOS_FILE = REPO_ROOT / "data" / "scenarios" / "basic_scenarios.yaml"
DEFAULT_VALUATION_DATE = date(2026, 6, 30)

_TERMS_ROWS: list[tuple[str, str]] = [
    ("Instrument ID", "instrument_id"),
    ("Issuer", "issuer_name"),
    ("Currency", "currency"),
    ("Issue date", "issue_date"),
    ("Notional", "notional"),
    ("Current coupon", "current_coupon_rate"),
    ("Coupon frequency", "coupon_frequency"),
    ("Day count", "day_count"),
    ("First call date", "first_call_date"),
    ("Subsequent call frequency (months)", "subsequent_call_frequency_months"),
    ("Reset benchmark", "reset_benchmark"),
    ("Reset margin (bps)", "reset_margin_bps"),
    ("CET1 trigger", "contractual_cet1_trigger"),
    ("Loss absorption", "loss_absorption_type"),
    ("Coupon discretion", "coupon_discretion"),
    ("Governing law", "governing_law"),
]


def _terms_table(instrument: AT1Instrument) -> dict[str, str]:
    """Key contractual terms as a display-friendly mapping."""
    formatted: dict[str, str] = {}
    for label, field in _TERMS_ROWS:
        value = getattr(instrument, field)
        if field in ("current_coupon_rate", "contractual_cet1_trigger"):
            formatted[label] = f"{value:.4%}"
        elif field == "notional":
            formatted[label] = f"{value:,.0f}"
        else:
            formatted[label] = str(getattr(value, "value", value))
    return formatted


def _waterfall_records(result: StressTestResult) -> list[dict[str, Any]]:
    """Build ordered floating-bar records (% of notional) for a waterfall chart."""
    base_price = result.base_valuation.model_price_pct_of_notional
    stressed_price = result.stressed_valuation.model_price_pct_of_notional

    records: list[dict[str, Any]] = [
        {
            "step": "Base",
            "order": 0,
            "start": 0.0,
            "end": base_price,
            "delta_pts": base_price,
            "pv_impact": result.base_valuation.present_value,
            "category": "Total",
        }
    ]
    running = base_price
    for idx, entry in enumerate(result.attribution, start=1):
        next_val = running + entry.price_impact_pts
        category = (
            "Interaction"
            if entry.is_interaction
            else ("Positive" if entry.price_impact_pts >= 0 else "Negative")
        )
        records.append(
            {
                "step": entry.label,
                "order": idx,
                "start": running,
                "end": next_val,
                "delta_pts": entry.price_impact_pts,
                "pv_impact": entry.pv_impact,
                "category": category,
            }
        )
        running = next_val

    records.append(
        {
            "step": "Stressed",
            "order": len(result.attribution) + 1,
            "start": 0.0,
            "end": stressed_price,
            "delta_pts": stressed_price,
            "pv_impact": result.stressed_valuation.present_value,
            "category": "Total",
        }
    )
    return records


def _waterfall_vega_spec(records: list[dict[str, Any]], currency: str) -> dict[str, Any]:
    """Build a Vega-Lite specification for the scenario attribution waterfall."""
    all_values = [float(r["start"]) for r in records] + [float(r["end"]) for r in records]
    # Zoom the y-axis cleanly around the price path while showing total bars meaningfully.
    non_zero_ends = [float(r["end"]) for r in records]
    y_min = max(0.0, min(non_zero_ends) - 5.0)
    y_max = max(all_values) + 3.0
    if y_max <= y_min:
        y_min, y_max = 0.0, max(100.0, y_max + 5.0)

    return {
        "data": {"values": records},
        "mark": {"type": "bar", "cornerRadius": 3, "width": {"band": 0.62}},
        "encoding": {
            "x": {
                "field": "step",
                "type": "nominal",
                "sort": {"field": "order", "op": "min"},
                "axis": {"title": None, "labelAngle": -20, "labelLimit": 180},
            },
            "y": {
                "field": "start",
                "type": "quantitative",
                "scale": {"domain": [round(y_min, 2), round(y_max, 2)], "clamp": True},
                "axis": {"title": "Model price (% of notional)"},
            },
            "y2": {"field": "end"},
            "color": {
                "field": "category",
                "type": "nominal",
                "scale": {
                    "domain": ["Total", "Positive", "Negative", "Interaction"],
                    "range": ["#334155", "#15803d", "#b91c1c", "#b45309"],
                },
                "legend": {"title": "Component"},
            },
            "tooltip": [
                {"field": "step", "type": "nominal", "title": "Component"},
                {
                    "field": "delta_pts",
                    "type": "quantitative",
                    "title": "Price / impact (pts)",
                    "format": "+.3f",
                },
                {
                    "field": "pv_impact",
                    "type": "quantitative",
                    "title": f"PV ({currency})",
                    "format": ",.2f",
                },
            ],
        },
        "height": 340,
    }


def _render_state_comparison(
    instrument: AT1Instrument,
    results: dict[CallState, StateValuationResult],
) -> None:
    called = results[CallState.CALLED_AT_FIRST_CALL]
    extended = results[CallState.EXTENDED_TO_NEXT_CALL]

    st.subheader("Simplified state values")
    col_called, col_extended, col_diff = st.columns(3)
    col_called.metric(
        f"Called at first call ({called.terminal_date})",
        f"{called.model_price_pct_of_notional:.3f}% of notional",
        help=f"PV {called.present_value:,.2f} {instrument.currency.value}",
    )
    col_extended.metric(
        f"Extended to next call ({extended.terminal_date})",
        f"{extended.model_price_pct_of_notional:.3f}% of notional",
        help=f"PV {extended.present_value:,.2f} {instrument.currency.value}",
    )
    col_diff.metric(
        "Extension impact (extended - called)",
        f"{extended.model_price_pct_of_notional - called.model_price_pct_of_notional:+.3f} pts",
        help=(
            f"PV difference {extended.present_value - called.present_value:+,.2f} "
            f"{instrument.currency.value}"
        ),
    )

    st.subheader("State cash flows")
    state_label = st.radio(
        "State",
        [state.value for state in CallState],
        horizontal=True,
    )
    selected = results[CallState(state_label)]
    st.dataframe(selected.cashflows, hide_index=True, width="stretch")
    st.caption(
        f"Assumptions: {selected.assumptions}. Post-reset coupons pay the assumed "
        "benchmark plus the contractual reset margin (bps / 10,000)."
    )


def _render_stress_tab(
    instrument: AT1Instrument,
    stress_result: StressTestResult,
) -> None:
    ccy = instrument.currency.value
    scenario = stress_result.scenario

    st.subheader(f"Scenario: {scenario.name}")
    st.caption(scenario.description.strip())

    col_base, col_stressed, col_delta = st.columns(3)
    col_base.metric(
        f"Base ({stress_result.base_call_state.value})",
        f"{stress_result.base_valuation.model_price_pct_of_notional:.3f}% of notional",
        help=f"PV {stress_result.base_valuation.present_value:,.2f} {ccy}",
    )
    col_stressed.metric(
        f"Stressed ({scenario.call_assumption.value})",
        f"{stress_result.stressed_valuation.model_price_pct_of_notional:.3f}% of notional",
        help=f"PV {stress_result.stressed_valuation.present_value:,.2f} {ccy}",
    )
    col_delta.metric(
        "Total stress change",
        f"{stress_result.price_change_pts:+.3f} pts",
        help=f"PV change {stress_result.pv_change:+,.2f} {ccy}",
    )

    st.subheader("Factor attribution waterfall")
    records = _waterfall_records(stress_result)
    st.vega_lite_chart(
        _waterfall_vega_spec(records, ccy),
        width="stretch",
    )

    attribution_df = pd.DataFrame(
        [
            {
                "Factor": entry.label,
                f"PV impact ({ccy})": round(entry.pv_impact, 2),
                "Price impact (pts)": round(entry.price_impact_pts, 4),
                "Interaction": entry.is_interaction,
            }
            for entry in stress_result.attribution
        ]
    )
    st.dataframe(attribution_df, hide_index=True, width="stretch")
    st.caption(
        f"Method: `{stress_result.attribution_method}` | "
        f"Reconciliation diff: {stress_result.reconciliation_diff_bps:+.6f} bps of notional | "
        f"Model version: {stress_result.model_version}"
    )

    if stress_result.informational_shocks:
        lines = [
            f"- **{shock.name}** (`{shock.value:+.4f}`): {shock.note}"
            for shock in stress_result.informational_shocks
        ]
        st.info("Informational scenario shocks (not applied in v0.2):\n" + "\n".join(lines))

    st.subheader("Evidence-pack export")
    dl_json, dl_attr, dl_cf = st.columns(3)
    prefix = f"{instrument.instrument_id}_{scenario.name}"
    dl_json.download_button(
        "Download JSON evidence pack",
        data=evidence_pack_to_json(stress_result),
        file_name=f"{prefix}_evidence.json",
        mime="application/json",
    )
    dl_attr.download_button(
        "Download attribution CSV",
        data=attribution_to_csv(stress_result),
        file_name=f"{prefix}_attribution.csv",
        mime="text/csv",
    )
    dl_cf.download_button(
        "Download cash flows CSV",
        data=cashflows_to_csv(stress_result),
        file_name=f"{prefix}_cashflows.csv",
        mime="text/csv",
    )

    with st.expander("Inspect base and stressed cash flows"):
        leg = st.radio(
            "Cash-flow leg",
            ["base", "stressed"],
            horizontal=True,
            key="stress_cashflow_leg",
        )
        chosen = stress_result.base_valuation if leg == "base" else stress_result.stressed_valuation
        st.dataframe(chosen.cashflows, hide_index=True, width="stretch")


def main() -> None:
    """Render the app."""
    st.set_page_config(page_title="AT1 Stress Radar", layout="wide")
    st.title("AT1 Stress Radar")
    st.warning(
        "**Research prototype (v0.2).** All instrument data is synthetic and the valuation "
        "model is deliberately simplified (flat risk-free + credit spread, constant reset "
        "benchmark, deterministic call states). Outputs are research illustrations, "
        "not investment recommendations, fair values, or executable prices."
    )

    try:
        instruments = load_instruments(INSTRUMENTS_DIR)
    except InstrumentLoadError as exc:
        st.error(f"Failed to load instruments: {exc}")
        return

    try:
        scenarios = load_scenarios(SCENARIOS_FILE)
    except ScenarioLoadError as exc:
        st.error(f"Failed to load scenarios: {exc}")
        return

    with st.sidebar:
        st.header("Inputs")
        instrument = st.selectbox(
            "Instrument",
            instruments,
            format_func=lambda i: f"{i.instrument_name} ({i.instrument_id})",
        )
        valuation_date = st.date_input(
            "Valuation date",
            value=DEFAULT_VALUATION_DATE,
            min_value=instrument.issue_date,
            help="Must be before the instrument's first call date.",
        )

        discount_mode = st.radio(
            "Discounting mode",
            ["Decomposed (risk-free + spread)", "Flat rate (v0.1 comparison)"],
        )
        if discount_mode.startswith("Decomposed"):
            risk_free_rate = st.number_input(
                "Risk-free rate (decimal)",
                min_value=-0.05,
                max_value=0.30,
                value=0.03,
                step=0.0025,
                format="%.4f",
                help="Base annual risk-free rate. 0.03 = 3%.",
            )
            credit_spread = st.number_input(
                "Credit spread (decimal)",
                min_value=0.0,
                max_value=0.40,
                value=0.05,
                step=0.0025,
                format="%.4f",
                help="Base annual AT1 credit spread. 0.05 = 5%.",
            )
            flat_discount_rate = risk_free_rate + credit_spread
            st.caption(f"Effective total discount rate: {flat_discount_rate:.4%}")
        else:
            flat_discount_rate = st.number_input(
                "Flat discount rate (decimal)",
                min_value=0.0,
                max_value=0.50,
                value=0.08,
                step=0.005,
                format="%.4f",
                help="Single flat annual rate used to discount all cash flows. 0.08 = 8%.",
            )
            risk_free_rate = 0.03
            credit_spread = flat_discount_rate - risk_free_rate

        assumed_reset_rate = st.number_input(
            "Assumed reset benchmark rate (decimal)",
            min_value=-0.05,
            max_value=0.25,
            value=0.03,
            step=0.0025,
            format="%.4f",
            help="Benchmark rate assumed constant after the first reset. 0.03 = 3%.",
        )

        st.divider()
        st.header("Stress scenario")
        scenario = st.selectbox(
            "Scenario",
            scenarios,
            format_func=lambda s: s.name,
        )
        base_call_label = st.selectbox(
            "Base call state",
            [state.value for state in CallState],
            index=0,
        )
        base_call_state = CallState(base_call_label)

    try:
        market = MarketAssumptions(
            valuation_date=valuation_date,
            risk_free_rate=risk_free_rate,
            credit_spread=credit_spread,
            assumed_reset_benchmark_rate=assumed_reset_rate,
        )
        if discount_mode.startswith("Decomposed"):
            state_results = value_both_states_from_market(instrument=instrument, market=market)
        else:
            state_results = value_both_states(
                instrument=instrument,
                valuation_date=valuation_date,
                flat_discount_rate=flat_discount_rate,
                assumed_reset_benchmark_rate=assumed_reset_rate,
            )
        stress_result = run_stress_scenario(
            instrument=instrument,
            scenario=scenario,
            market=market,
            base_call_state=base_call_state,
        )
    except ValueError as exc:
        st.error(f"Cannot value instrument with these inputs: {exc}")
        return

    tab_stress, tab_states, tab_terms = st.tabs(
        ["Stress & Attribution", "Called vs Extended", "Contractual Terms"]
    )
    with tab_stress:
        if not discount_mode.startswith("Decomposed"):
            st.caption(
                f"Stress engine uses decomposed base rates: risk-free {risk_free_rate:.4%} + "
                f"implied spread {credit_spread:.4%} = {flat_discount_rate:.4%}."
            )
        _render_stress_tab(instrument, stress_result)
    with tab_states:
        _render_state_comparison(instrument, state_results)
    with tab_terms:
        st.subheader("Contractual terms")
        st.table(_terms_table(instrument))


if __name__ == "__main__":
    main()
