"""Reproducible JSON and CSV evidence-pack export for stress runs."""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from at1radar.domain.instruments import AT1Instrument
from at1radar.domain.scenarios import CallState, Scenario
from at1radar.pricing.state_pricing import MarketAssumptions, StateValuationResult
from at1radar.stress.engine import StressTestResult, run_stress_scenario

EVIDENCE_SCHEMA_VERSION = "0.2.0"


def _serialize_cashflows(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Convert a valuation cash-flow DataFrame into JSON-safe records."""
    records: list[dict[str, Any]] = []
    for raw_row in df.to_dict(orient="records"):
        row: dict[str, Any] = {}
        for key, value in raw_row.items():
            if isinstance(value, date):
                row[str(key)] = value.isoformat()
            elif isinstance(value, bool):
                row[str(key)] = value
            elif isinstance(value, (int, float)):
                row[str(key)] = float(value)
            else:
                row[str(key)] = value
        records.append(row)
    return records


def _serialize_valuation(result: StateValuationResult) -> dict[str, Any]:
    return {
        "state": result.state.value,
        "terminal_date": result.terminal_date.isoformat(),
        "present_value": result.present_value,
        "model_price_pct_of_notional": result.model_price_pct_of_notional,
        "num_cashflows": result.num_cashflows,
        "assumptions": dict(result.assumptions),
        "cashflows": _serialize_cashflows(result.cashflows),
    }


def _serialize_market(market: MarketAssumptions) -> dict[str, Any]:
    return {
        "valuation_date": market.valuation_date.isoformat(),
        "risk_free_rate": market.risk_free_rate,
        "credit_spread": market.credit_spread,
        "total_discount_rate": market.discount_rate,
        "assumed_reset_benchmark_rate": market.assumed_reset_benchmark_rate,
    }


def build_evidence_pack(result: StressTestResult) -> dict[str, Any]:
    """Build a self-contained, reproducible evidence dictionary for a stress run."""
    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "model_version": result.model_version,
        "attribution_method": result.attribution_method,
        "instrument": result.instrument.model_dump(mode="json"),
        "scenario": result.scenario.model_dump(mode="json"),
        "base_call_state": result.base_call_state.value,
        "base_market": _serialize_market(result.base_market),
        "stressed_market": _serialize_market(result.stressed_market),
        "summary": {
            "currency": result.instrument.currency.value,
            "notional": result.instrument.notional,
            "base_present_value": result.base_valuation.present_value,
            "stressed_present_value": result.stressed_valuation.present_value,
            "pv_change": result.pv_change,
            "base_price_pct_of_notional": result.base_valuation.model_price_pct_of_notional,
            "stressed_price_pct_of_notional": result.stressed_valuation.model_price_pct_of_notional,
            "price_change_pts": result.price_change_pts,
            "reconciliation_diff_pv": result.reconciliation_diff_pv,
            "reconciliation_diff_bps": result.reconciliation_diff_bps,
        },
        "attribution": [
            {
                "factor": entry.factor.value,
                "label": entry.label,
                "pv_impact": entry.pv_impact,
                "price_impact_pts": entry.price_impact_pts,
                "is_interaction": entry.is_interaction,
            }
            for entry in result.attribution
        ],
        "informational_shocks": [
            {
                "name": shock.name,
                "value": shock.value,
                "note": shock.note,
            }
            for shock in result.informational_shocks
        ],
        "base_valuation": _serialize_valuation(result.base_valuation),
        "stressed_valuation": _serialize_valuation(result.stressed_valuation),
    }


def evidence_pack_to_json(result: StressTestResult) -> str:
    """Serialize a stress-test evidence pack to formatted JSON."""
    return json.dumps(build_evidence_pack(result), indent=2) + "\n"


def write_evidence_json(result: StressTestResult, path: Path) -> Path:
    """Write a reproducible JSON evidence pack to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(evidence_pack_to_json(result), encoding="utf-8")
    return path


def attribution_to_csv(result: StressTestResult) -> str:
    """Serialize factor attribution and run metadata to a flat CSV string."""
    buffer = io.StringIO()
    fieldnames = [
        "schema_version",
        "model_version",
        "instrument_id",
        "scenario_name",
        "valuation_date",
        "base_call_state",
        "stressed_call_state",
        "factor",
        "label",
        "is_interaction",
        "pv_impact",
        "price_impact_pts",
        "currency",
    ]
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for entry in result.attribution:
        writer.writerow(
            {
                "schema_version": EVIDENCE_SCHEMA_VERSION,
                "model_version": result.model_version,
                "instrument_id": result.instrument.instrument_id,
                "scenario_name": result.scenario.name,
                "valuation_date": result.base_market.valuation_date.isoformat(),
                "base_call_state": result.base_call_state.value,
                "stressed_call_state": result.scenario.call_assumption.value,
                "factor": entry.factor.value,
                "label": entry.label,
                "is_interaction": entry.is_interaction,
                "pv_impact": f"{entry.pv_impact:.10f}",
                "price_impact_pts": f"{entry.price_impact_pts:.10f}",
                "currency": result.instrument.currency.value,
            }
        )
    return buffer.getvalue()


def write_attribution_csv(result: StressTestResult, path: Path) -> Path:
    """Write factor attribution rows to a CSV file at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attribution_to_csv(result), encoding="utf-8")
    return path


def cashflows_to_csv(result: StressTestResult) -> str:
    """Serialize base and stressed cash-flow schedules to a single CSV string."""
    base_df = result.base_valuation.cashflows.copy()
    base_df.insert(0, "valuation_leg", "base")
    stressed_df = result.stressed_valuation.cashflows.copy()
    stressed_df.insert(0, "valuation_leg", "stressed")
    combined = pd.concat([base_df, stressed_df], ignore_index=True)
    return str(combined.to_csv(index=False))


def write_cashflows_csv(result: StressTestResult, path: Path) -> Path:
    """Write combined base and stressed cash flows to a CSV file at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cashflows_to_csv(result), encoding="utf-8")
    return path


def reproduce_from_evidence_pack(pack: dict[str, Any]) -> StressTestResult:
    """Re-run a stress test directly from a deserialized JSON evidence pack.

    Raises :class:`ValueError` if the schema version is unsupported or required
    input fields are invalid.
    """
    schema_version = pack.get("schema_version")
    if schema_version != EVIDENCE_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported evidence pack schema_version '{schema_version}'; "
            f"expected '{EVIDENCE_SCHEMA_VERSION}'"
        )

    instrument = AT1Instrument.model_validate(pack["instrument"])
    scenario = Scenario.model_validate(pack["scenario"])
    base_call_state = CallState(pack["base_call_state"])
    raw_market = pack["base_market"]
    market = MarketAssumptions(
        valuation_date=date.fromisoformat(raw_market["valuation_date"]),
        risk_free_rate=float(raw_market["risk_free_rate"]),
        credit_spread=float(raw_market["credit_spread"]),
        assumed_reset_benchmark_rate=float(raw_market["assumed_reset_benchmark_rate"]),
    )
    return run_stress_scenario(
        instrument=instrument,
        scenario=scenario,
        market=market,
        base_call_state=base_call_state,
    )
