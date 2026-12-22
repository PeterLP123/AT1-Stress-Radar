"""Interactive Streamlit workbench for AT1 Stress Radar.

All domain, pricing, extension-cliff, and stress calculations live in the
``at1radar`` package; this module wires user inputs to package functions and
renders the results.

Run from the repository root with::

    uv run streamlit run app/streamlit_app.py
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from at1radar.capital.mda import (
    CapitalLadderResult,
    MdaStatus,
    evaluate_capital_ladder,
)
from at1radar.capital.path_replay import (
    CapitalPathReplayResult,
    replay_capital_stress_path,
)
from at1radar.data.capital_loader import (
    CapitalLoadError,
    load_capital_stress_paths,
    load_issuer_states,
)
from at1radar.data.instrument_loader import InstrumentLoadError, load_instruments
from at1radar.data.scenario_loader import ScenarioLoadError, load_scenarios
from at1radar.domain.capital import CapitalStressPath, IssuerState
from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState
from at1radar.pricing.extension_cliff import (
    ExtensionLadderResult,
    SensitivityAxis,
    SensitivitySurface,
    build_extension_ladder,
    compute_sensitivity_surface,
)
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
ISSUERS_FILE = REPO_ROOT / "data" / "capital" / "synthetic_issuers.yaml"
STRESS_PATHS_FILE = REPO_ROOT / "data" / "capital" / "synthetic_stress_paths.yaml"
DEFAULT_VALUATION_DATE = date(2026, 6, 30)

_TERMS_ROWS: list[tuple[str, str]] = [
    ("Instrument ID", "instrument_id"),
    ("ISIN", "isin"),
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
    ("Trigger basis", "trigger_basis"),
    ("Loss absorption", "loss_absorption_type"),
    ("Coupon discretion", "coupon_discretion"),
    ("Governing law", "governing_law"),
]


def _terms_table(instrument: AT1Instrument) -> dict[str, str]:
    """Key contractual terms as a display-friendly mapping."""
    formatted: dict[str, str] = {}
    for label, field in _TERMS_ROWS:
        value = getattr(instrument, field)
        if value is None:
            formatted[label] = "—"
        elif field in ("current_coupon_rate", "contractual_cet1_trigger"):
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


def _extension_cliff_vega_spec(ladder: ExtensionLadderResult) -> dict[str, Any]:
    """Build a Vega-Lite line+point chart showing dirty and clean price across call horizons."""
    rows: list[dict[str, Any]] = []
    for h in ladder.horizons:
        label = f"H{h.horizon} ({h.call_date.isoformat()})"
        rows.append(
            {
                "horizon_label": label,
                "order": h.horizon,
                "series": "Dirty price (%)",
                "price_pct": round(h.dirty_price_pct, 4),
                "cum_ext_pts": round(h.cumulative_extension_pts, 4),
            }
        )
        rows.append(
            {
                "horizon_label": label,
                "order": h.horizon,
                "series": "Clean price (%)",
                "price_pct": round(h.clean_price_pct, 4),
                "cum_ext_pts": round(h.cumulative_extension_pts, 4),
            }
        )

    prices = [float(r["price_pct"]) for r in rows]
    y_min = max(0.0, min(prices) - 2.0)
    y_max = max(prices) + 2.0

    return {
        "data": {"values": rows},
        "mark": {"type": "line", "point": {"size": 70}, "strokeWidth": 2.5},
        "encoding": {
            "x": {
                "field": "horizon_label",
                "type": "nominal",
                "sort": {"field": "order", "op": "min"},
                "axis": {"title": "Call horizon", "labelAngle": -15},
            },
            "y": {
                "field": "price_pct",
                "type": "quantitative",
                "scale": {"domain": [round(y_min, 2), round(y_max, 2)]},
                "axis": {"title": "Model price (% of notional)"},
            },
            "color": {
                "field": "series",
                "type": "nominal",
                "scale": {
                    "domain": ["Dirty price (%)", "Clean price (%)"],
                    "range": ["#1d4ed8", "#0f766e"],
                },
                "legend": {"title": "Price basis"},
            },
            "tooltip": [
                {"field": "horizon_label", "type": "nominal", "title": "Call horizon"},
                {"field": "series", "type": "nominal", "title": "Basis"},
                {
                    "field": "price_pct",
                    "type": "quantitative",
                    "title": "Price (%)",
                    "format": ".3f",
                },
                {
                    "field": "cum_ext_pts",
                    "type": "quantitative",
                    "title": "Cum. ext (pts)",
                    "format": "+.3f",
                },
            ],
        },
        "height": 320,
    }


def _heatmap_vega_spec(
    surface: SensitivitySurface,
    metric_field: str,
    metric_title: str,
) -> dict[str, Any]:
    """Build a Vega-Lite 2D heatmap for a SensitivitySurface."""
    records: list[dict[str, Any]] = []
    for row in surface.table.to_dict(orient="records"):
        records.append(
            {
                "x_label": f"{float(row['x_value']) * 100:.2f}%",
                "y_label": f"{float(row['y_value']) * 100:.2f}%",
                "x_order": float(row["x_value"]),
                "y_order": float(row["y_value"]),
                "value": round(float(row[metric_field]), 3),
            }
        )

    scheme = "redyellowgreen" if metric_field == "extension_impact_pts" else "blues"
    return {
        "data": {"values": records},
        "mark": {"type": "rect", "stroke": "#ffffff", "strokeWidth": 1},
        "encoding": {
            "x": {
                "field": "x_label",
                "type": "ordinal",
                "sort": {"field": "x_order", "op": "min"},
                "axis": {"title": surface.x_axis.value.replace("_", " ").title()},
            },
            "y": {
                "field": "y_label",
                "type": "ordinal",
                "sort": {"field": "y_order", "op": "max"},
                "axis": {"title": surface.y_axis.value.replace("_", " ").title()},
            },
            "color": {
                "field": "value",
                "type": "quantitative",
                "scale": {"scheme": scheme},
                "legend": {"title": metric_title},
            },
            "tooltip": [
                {"field": "x_label", "type": "nominal", "title": surface.x_axis.value},
                {"field": "y_label", "type": "nominal", "title": surface.y_axis.value},
                {"field": "value", "type": "quantitative", "title": metric_title, "format": ".3f"},
            ],
        },
        "height": 300,
    }


def _render_extension_cliff_tab(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    ladder: ExtensionLadderResult,
) -> None:
    ccy = instrument.currency.value
    h0 = ladder.horizons[0]

    st.subheader("Extension-cliff ladder & call economics")
    st.caption(
        f"Settlement: {ladder.settlement_date} (T+{ladder.settlement_days}) | "
        f"Next call (H0): {h0.call_date} | "
        f"Seasoned post-first-call: {ladder.settlement_date >= instrument.first_call_date}"
    )

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(
        f"H0 Clean price ({h0.call_date})",
        f"{h0.clean_price_pct:.3f}%",
        help=(
            f"Dirty {h0.dirty_price_pct:.3f}% | Accrued {h0.accrued_pct:.3f}% "
            f"({h0.accrued_interest:,.2f} {ccy})"
        ),
    )
    if ladder.call_economics is not None:
        econ = ladder.call_economics
        c2.metric(
            "H0 → H1 extension impact",
            f"{econ.extension_pts_impact:+.3f} pts",
            help=f"PV diff {econ.extension_pv_impact:+,.2f} {ccy}",
        )
        c3.metric(
            "Break-even reset benchmark",
            f"{econ.break_even_reset_benchmark_rate:.3%}",
            delta=f"{econ.reset_rate_gap_bps:+.1f} bps vs current",
            help="Reset benchmark rate at which extending to H1 equals calling at H0.",
        )
        c4.metric(
            "Refinancing spread threshold",
            f"{econ.refinancing_spread_threshold_bps:.1f} bps",
            delta=f"{econ.spread_vs_threshold_bps:+.1f} bps current vs threshold",
            help=(
                "Credit spread above which extension lowers model PV (contractual reset margin "
                f"{econ.contractual_reset_margin_bps:.1f} bps)."
            ),
        )
    else:
        c2.metric("Dirty price (H0)", f"{h0.dirty_price_pct:.3f}%")
        c3.metric("Accrued interest", f"{h0.accrued_pct:.3f}%")
        c4.metric("Cash flows (H0)", str(h0.num_cashflows))

    st.vega_lite_chart(_extension_cliff_vega_spec(ladder), width="stretch")

    summary_df = ladder.to_dataframe()
    st.dataframe(summary_df, hide_index=True, width="stretch")

    st.download_button(
        "Download versioned ResultEnvelope JSON",
        data=ladder.to_envelope().to_json(),
        file_name=f"{instrument.instrument_id}_extension_ladder.json",
        mime="application/json",
    )

    st.subheader("2D sensitivity surface")
    col_axes, col_metric = st.columns(2)
    surface_pair = col_axes.selectbox(
        "Surface axes",
        [
            "Credit spread vs Reset benchmark",
            "Credit spread vs Risk-free rate",
        ],
    )
    metric_choice = col_metric.selectbox(
        "Surface metric",
        [
            ("extension_impact_pts", "Extension impact H0→H1 (pts)"),
            ("clean_price_pct", "Clean price at H1 (%)"),
            ("dirty_price_pct", "Dirty price at H1 (%)"),
        ],
        format_func=lambda item: item[1],
    )

    cs_grid = [
        max(0.005, market.credit_spread + delta) for delta in (-0.02, -0.01, 0.0, 0.01, 0.02)
    ]
    if surface_pair.endswith("Reset benchmark"):
        y_axis = SensitivityAxis.RESET_BENCHMARK_RATE
        y_grid = [
            market.assumed_reset_benchmark_rate + delta
            for delta in (-0.015, -0.0075, 0.0, 0.0075, 0.015)
        ]
    else:
        y_axis = SensitivityAxis.RISK_FREE_RATE
        y_grid = [market.risk_free_rate + delta for delta in (-0.015, -0.0075, 0.0, 0.0075, 0.015)]

    surface = compute_sensitivity_surface(
        instrument=instrument,
        market=market,
        x_axis=SensitivityAxis.CREDIT_SPREAD,
        y_axis=y_axis,
        x_values=cs_grid,
        y_values=y_grid,
        horizon=min(1, len(ladder.horizons) - 1),
        settlement_days=ladder.settlement_days,
    )
    st.vega_lite_chart(
        _heatmap_vega_spec(surface, metric_choice[0], metric_choice[1]),
        width="stretch",
    )

    with st.expander("Inspect cash flows by call horizon"):
        selected_h = st.selectbox(
            "Horizon",
            [h.horizon for h in ladder.horizons],
            format_func=lambda idx: f"H{idx} — {ladder.horizons[idx].call_date}",
        )
        st.dataframe(ladder.horizons[selected_h].cashflows, hide_index=True, width="stretch")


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
        st.info("Informational scenario shocks (not applied in v0.2/v0.3):\n" + "\n".join(lines))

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


def _mda_stack_vega_spec(ladder: CapitalLadderResult) -> dict[str, Any]:
    """Vega-Lite horizontal comparison of reported CET1 vs binding MDA stack and trigger."""
    stack = ladder.mda_stack
    assert stack is not None
    rows: list[dict[str, Any]] = [
        {
            "bar": "Reported CET1",
            "component": "Reported CET1",
            "order": 0,
            "pct": round(stack.reported_cet1_ratio * 100.0, 3),
        },
        {
            "bar": "Contractual Trigger",
            "component": "CET1 Trigger",
            "order": 1,
            "pct": round(ladder.contractual_cet1_trigger * 100.0, 3),
        },
    ]
    if stack.status is MdaStatus.AVAILABLE:
        assert stack.p2r_cet1 is not None
        assert stack.total_shortfall_to_cet1 is not None
        assert stack.combined_buffer_requirement is not None
        rows.extend(
            [
                {
                    "bar": "Binding MDA Stack",
                    "component": "Pillar 1 CET1",
                    "order": 2,
                    "pct": round(stack.pillar1_cet1 * 100.0, 3),
                },
                {
                    "bar": "Binding MDA Stack",
                    "component": "P2R CET1",
                    "order": 3,
                    "pct": round(stack.p2r_cet1 * 100.0, 3),
                },
                {
                    "bar": "Binding MDA Stack",
                    "component": "AT1/T2 Shortfall",
                    "order": 4,
                    "pct": round(stack.total_shortfall_to_cet1 * 100.0, 3),
                },
                {
                    "bar": "Binding MDA Stack",
                    "component": "CBR Buffers",
                    "order": 5,
                    "pct": round(stack.combined_buffer_requirement * 100.0, 3),
                },
            ]
        )

    return {
        "data": {"values": rows},
        "mark": {"type": "bar", "cornerRadiusEnd": 3},
        "encoding": {
            "y": {
                "field": "bar",
                "type": "nominal",
                "sort": ["Reported CET1", "Binding MDA Stack", "Contractual Trigger"],
                "axis": {"title": None},
            },
            "x": {
                "field": "pct",
                "type": "quantitative",
                "axis": {"title": "Ratio (% of RWA)"},
            },
            "color": {
                "field": "component",
                "type": "nominal",
                "legend": {"title": "Layer"},
            },
            "order": {"field": "order", "type": "quantitative"},
            "tooltip": [
                {"field": "bar", "type": "nominal", "title": "Stack"},
                {"field": "component", "type": "nominal", "title": "Component"},
                {"field": "pct", "type": "quantitative", "title": "% RWA", "format": ".2f"},
            ],
        },
        "height": 220,
    }


def _capital_path_vega_spec(replay: CapitalPathReplayResult) -> dict[str, Any]:
    """Vega-Lite trajectory chart of counterfactual CET1 vs MDA and contractual trigger."""
    rows: list[dict[str, Any]] = []
    for pt in replay.trajectory:
        date_str = pt.reference_date.isoformat()
        rows.append(
            {
                "date": date_str,
                "series": "Counterfactual CET1 (%)",
                "pct": round(pt.cet1_ratio * 100.0, 3),
            }
        )
        if pt.mda_trigger_cet1 is not None:
            rows.append(
                {
                    "date": date_str,
                    "series": "Binding MDA Trigger (%)",
                    "pct": round(pt.mda_trigger_cet1 * 100.0, 3),
                }
            )
        rows.append(
            {
                "date": date_str,
                "series": "Contractual Trigger (%)",
                "pct": round(pt.contractual_cet1_trigger * 100.0, 3),
            }
        )
    return {
        "data": {"values": rows},
        "mark": {"type": "line", "point": {"size": 70}, "strokeWidth": 2.5},
        "encoding": {
            "x": {"field": "date", "type": "ordinal", "axis": {"title": "Reference date"}},
            "y": {"field": "pct", "type": "quantitative", "axis": {"title": "Ratio (% of RWA)"}},
            "color": {
                "field": "series",
                "type": "nominal",
                "scale": {
                    "domain": [
                        "Counterfactual CET1 (%)",
                        "Binding MDA Trigger (%)",
                        "Contractual Trigger (%)",
                    ],
                    "range": ["#1d4ed8", "#d97706", "#b91c1c"],
                },
                "legend": {"title": "Series"},
            },
            "tooltip": [
                {"field": "date", "type": "nominal", "title": "Date"},
                {"field": "series", "type": "nominal", "title": "Series"},
                {"field": "pct", "type": "quantitative", "title": "% RWA", "format": ".2f"},
            ],
        },
        "height": 280,
    }


def _render_capital_radar_tab(
    instrument: AT1Instrument,
    market: MarketAssumptions,
    issuer_states: list[IssuerState],
    stress_paths: list[CapitalStressPath],
    settlement_days: int,
) -> None:
    st.subheader("Contract-to-Capital Radar")
    matching_states = [s for s in issuer_states if s.identity.issuer_id == instrument.issuer_id]
    if not matching_states:
        st.warning(
            f"No issuer capital state loaded for issuer_id='{instrument.issuer_id}'. "
            "Missing capital data stays missing."
        )
        return

    issuer_state = matching_states[0]
    cap_ladder = evaluate_capital_ladder(instrument, issuer_state)

    st.caption(
        f"Issuer: {issuer_state.identity.issuer_name} | LEI: `{issuer_state.identity.issuer_lei}` "
        f"| Scope: `{issuer_state.identity.prudential_scope.value}` | "
        f"As-of: {issuer_state.as_of_date} | Synthetic: {issuer_state.provenance.is_synthetic}"
    )

    if not cap_ladder.is_reconciled:
        st.error(
            f"Comparison blocked ({cap_ladder.reconciliation_status.value}): "
            + " ".join(cap_ladder.reconciliation_notes)
        )
        st.info(cap_ladder.coupon_discretion_notice)
        return

    assert cap_ladder.mda_stack is not None
    stack = cap_ladder.mda_stack

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Reported CET1", f"{stack.reported_cet1_ratio:.2%}")
    if stack.status is MdaStatus.AVAILABLE and stack.mda_trigger_cet1 is not None:
        assert stack.mda_headroom_bps is not None
        assert stack.total_shortfall_to_cet1 is not None
        c2.metric(
            "Binding CET1 MDA",
            f"{stack.mda_trigger_cet1:.2%}",
            delta=f"{stack.mda_headroom_bps:+.0f} bps headroom",
        )
        c3.metric(
            "AT1/T2 Shortfall to CET1",
            f"{stack.total_shortfall_to_cet1 * 10_000:.0f} bps",
            help="CET1 absorbed to cover Pillar 1 + P2R AT1/T2 bucket deficits.",
        )
    else:
        c2.metric("Binding CET1 MDA", "Blocked")
        c3.metric("Missing MDA inputs", str(len(stack.missing_inputs)))
    assert cap_ladder.trigger_distance_bps is not None
    c4.metric(
        f"Contractual Trigger ({cap_ladder.contractual_cet1_trigger:.3%})",
        f"{cap_ladder.trigger_distance_bps:+.0f} bps",
        help="Distance from reported CET1 to contractual loss-absorption trigger.",
    )

    st.info(cap_ladder.coupon_discretion_notice)
    st.vega_lite_chart(_mda_stack_vega_spec(cap_ladder), width="stretch")

    st.download_button(
        "Download Capital Ladder Envelope JSON",
        data=cap_ladder.to_envelope().to_json(),
        file_name=f"{instrument.instrument_id}_capital_ladder.json",
        mime="application/json",
    )

    st.divider()
    st.subheader("Counterfactual Capital Stress-Path Replay")
    issuer_paths = [p for p in stress_paths if p.issuer_id == instrument.issuer_id]
    if not issuer_paths:
        st.info(f"No counterfactual stress paths loaded for issuer '{instrument.issuer_id}'.")
        return

    chosen_path = st.selectbox(
        "Counterfactual stress path",
        issuer_paths,
        format_func=lambda p: f"{p.scenario_label} ({p.scenario_name})",
        key="capital_stress_path_select",
    )
    replay = replay_capital_stress_path(
        instrument=instrument,
        issuer_state=issuer_state,
        stress_path=chosen_path,
        market=market,
        horizon=1,
        settlement_days=settlement_days,
    )
    st.caption(f"{replay.counterfactual_disclaimer} {replay.management_action_guard}")

    if not replay.is_reconciled:
        st.error(
            f"Replay blocked ({replay.reconciliation_status.value}): "
            + " ".join(replay.reconciliation_notes)
        )
        return

    st.vega_lite_chart(_capital_path_vega_spec(replay), width="stretch")
    st.dataframe(replay.trajectory_dataframe(), hide_index=True, width="stretch")

    if replay.loss_absorption_valuation is not None:
        lv = replay.loss_absorption_valuation
        r1, r2, r3 = st.columns(3)
        r1.metric("Triggered contractual state", lv.spec.event_type.value)
        r2.metric(
            "Stressed dirty price",
            f"{lv.stressed_dirty_price_pct:.3f}%",
            delta=f"{lv.price_loss_pts:+.3f} pts vs baseline",
        )
        r3.metric(
            "Baseline dirty price (H1)",
            f"{lv.baseline.dirty_price_pct:.3f}%",
            help=f"Event date: {lv.spec.event_date}",
        )
    else:
        st.success("No MDA or contractual CET1 trigger breach along this counterfactual path.")

    st.download_button(
        "Download Stress-Path Replay Envelope JSON",
        data=replay.to_envelope().to_json(),
        file_name=f"{instrument.instrument_id}_{chosen_path.scenario_name}_replay.json",
        mime="application/json",
    )


def main() -> None:
    """Render the app."""
    st.set_page_config(page_title="AT1 Stress Radar", layout="wide")
    st.title("AT1 Stress Radar")
    st.warning(
        "**Research prototype (v0.4).** All bundled instrument and capital data is synthetic "
        "and models are deterministic illustrations, not investment recommendations, fair "
        "values, executable prices, or supervisory forecasts."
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

    try:
        issuer_states = load_issuer_states(ISSUERS_FILE)
        stress_paths = load_capital_stress_paths(STRESS_PATHS_FILE)
    except CapitalLoadError as exc:
        st.error(f"Failed to load capital disclosures: {exc}")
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
            help="Extension Cliff supports seasoned dates on or after first call.",
        )
        settlement_days = int(
            st.number_input(
                "Settlement days (T+n)",
                min_value=0,
                max_value=5,
                value=0,
                step=1,
                help="Calendar-day settlement offset for clean/dirty accrued pricing.",
            )
        )
        num_horizons = int(
            st.number_input(
                "Call horizons (0..N-1)",
                min_value=2,
                max_value=10,
                value=5,
                step=1,
                help="Number of upcoming call horizons included in the extension ladder.",
            )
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
        ladder = build_extension_ladder(
            instrument=instrument,
            market=market,
            num_horizons=num_horizons,
            settlement_days=settlement_days,
        )
    except ValueError as exc:
        st.error(f"Cannot value instrument with these inputs: {exc}")
        return

    is_pre_first_call = valuation_date < instrument.first_call_date
    state_results: dict[CallState, StateValuationResult] | None = None
    stress_result: StressTestResult | None = None
    if is_pre_first_call:
        try:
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
            st.error(f"Cannot run two-state stress valuation with these inputs: {exc}")
            return

    tab_capital, tab_cliff, tab_stress, tab_states, tab_terms = st.tabs(
        [
            "Contract-to-Capital Radar",
            "Extension Cliff & Surfaces",
            "Stress & Attribution",
            "Called vs Extended",
            "Contractual Terms",
        ]
    )
    with tab_capital:
        _render_capital_radar_tab(instrument, market, issuer_states, stress_paths, settlement_days)
    with tab_cliff:
        _render_extension_cliff_tab(instrument, market, ladder)
    with tab_stress:
        if stress_result is None:
            st.info(
                "Two-state first-call stress scenarios apply only before the instrument's "
                f"first call date ({instrument.first_call_date}). Use the Extension Cliff tab "
                "for seasoned post-first-call analysis."
            )
        else:
            if not discount_mode.startswith("Decomposed"):
                st.caption(
                    f"Stress engine uses decomposed base rates: risk-free {risk_free_rate:.4%} + "
                    f"implied spread {credit_spread:.4%} = {flat_discount_rate:.4%}."
                )
            _render_stress_tab(instrument, stress_result)
    with tab_states:
        if state_results is None:
            st.info(
                "Called-at-first-call vs. one-extension comparison applies before the first call "
                f"date ({instrument.first_call_date}). Use the Extension Cliff tab for seasoned "
                "dates."
            )
        else:
            _render_state_comparison(instrument, state_results)
    with tab_terms:
        st.subheader("Contractual terms")
        st.table(_terms_table(instrument))


if __name__ == "__main__":
    main()
