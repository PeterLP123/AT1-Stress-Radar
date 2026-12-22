"""Deterministic scenario stress-testing and factor-attribution engine.

This package sits above ``at1radar.domain`` and ``at1radar.pricing``. It
applies named :class:`~at1radar.domain.scenarios.Scenario` shocks to decomposed
:class:`~at1radar.pricing.state_pricing.MarketAssumptions`, attributes value
changes across risk factors with an explicit nonlinear interaction term, and
builds reproducible evidence packs.
"""

from at1radar.stress.engine import (
    ATTRIBUTION_METHOD,
    AttributionFactor,
    FactorAttribution,
    InformationalShock,
    StressTestResult,
    apply_scenario_to_market,
    run_stress_scenario,
    run_stress_scenarios,
)
from at1radar.stress.export import (
    EVIDENCE_SCHEMA_VERSION,
    attribution_to_csv,
    build_evidence_pack,
    cashflows_to_csv,
    evidence_pack_to_json,
    reproduce_from_evidence_pack,
    write_attribution_csv,
    write_cashflows_csv,
    write_evidence_json,
)

__all__ = [
    "ATTRIBUTION_METHOD",
    "EVIDENCE_SCHEMA_VERSION",
    "AttributionFactor",
    "FactorAttribution",
    "InformationalShock",
    "StressTestResult",
    "apply_scenario_to_market",
    "attribution_to_csv",
    "build_evidence_pack",
    "cashflows_to_csv",
    "evidence_pack_to_json",
    "reproduce_from_evidence_pack",
    "run_stress_scenario",
    "run_stress_scenarios",
    "write_attribution_csv",
    "write_cashflows_csv",
    "write_evidence_json",
]
