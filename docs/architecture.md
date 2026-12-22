# Architecture

AT1 Stress Radar is a small `src`-layout Python package with thin CLI and
Streamlit entry points. Domain rules and calculations stay independent of the
presentation layer so the same result can be reproduced in tests, scripts, or
the app.

## Current data flow

```text
instrument YAML --> defensive loader --> AT1Instrument
                                             |
market assumptions + call state -------------+
                                             v
                                      state pricing
                                             |
                                             v
                                      coupon schedule
                                             |
                                             v
                                  StateValuationResult --> CLI / Streamlit

scenario YAML --> defensive loader --> Scenario ----+
                                                    v
AT1Instrument + MarketAssumptions -------------> stress engine --> StressTestResult
                                                                     |--> CLI / Streamlit
                                                                     |--> JSON / CSV export
```

## Package dependencies

Arrows point from a consumer to the package it depends on:

```text
data ------------------------> domain
cashflows -------------------> domain
pricing ---------------------> domain, cashflows, envelope
capital ---------------------> domain, pricing, envelope
stress ----------------------> domain, pricing
cli -------------------------> domain, data, pricing, stress, capital
app/streamlit_app.py --------> domain, data, pricing, stress, capital
```

Dependencies remain one-way. In particular, domain models never import file
loaders, pricing code, capital code, stress code, or the user interfaces.

### `at1radar.domain`

Frozen Pydantic models and controlled vocabularies only.

- `instruments.py` defines `AT1Instrument`, currency, coupon frequency,
  day-count, loss-absorption types, `TriggerBasis`, and the real-instrument
  provenance gate.
- `scenarios.py` defines `Scenario` and `CallState`.
- `capital.py` defines `EntityIdentity`, `DataProvenance`, `CapitalRequirements`,
  `IssuerState`, `CapitalStressPoint`, and `CapitalStressPath`.

### `at1radar.data`

YAML ingestion, immutable raw snapshot storage, and official-format adapters:

- `instrument_loader.py`, `scenario_loader.py`, and `capital_loader.py` turn
  missing files, malformed YAML, duplicate identifiers, and schema failures
  into path-aware domain errors without silently defaulting missing fields.
- `snapshots.py` provides `SnapshotStore` (immutable SHA-256 raw blob storage
  with revision directories and integrity checks) and CSV adapters for EBA
  Pillar 3 KM1 disclosures, ECB bank-specific SREP P2R tables, and EBA
  counterfactual stress-test trajectories.

### `at1radar.cashflows`

Pure schedule generation and accrued-interest calculation.

### `at1radar.pricing`

Deterministic valuation, extension-cliff analytics, and loss-absorption states:

- `state_pricing.py` values the two deterministic first-call states under flat
  (`r`) or decomposed (`MarketAssumptions`, `r_f + s`) discounting.
- `extension_cliff.py` generalizes valuation to call horizons `0..N-1` (including
  seasoned post-first-call valuation and `T+n` settlement/accrued conventions),
  solves break-even reset and refinancing-spread thresholds, computes central-difference
  Greeks (`DV01`, `CS01`, `Reset-DV01`, `Net Rate DV01`, `Yield-to-Call`), and
  evaluates 2D sensitivity surfaces.
- `loss_absorption.py` values deterministic `coupon_cancellation`,
  `temporary_write_down`, `permanent_write_down`, and `equity_conversion` states.

### `at1radar.capital`

Contract-to-capital reconciliation, CRD V MDA stacks, and counterfactual replay:

- `mda.py` calculates the binding CET1 MDA trigger (including Pillar 1 + P2R
  AT1/T2 shortfall spillover into CET1), blocks incomplete inputs or mismatched
  consolidation scopes, keeps Pillar 2 Guidance non-binding, and always exposes
  contractual coupon discretion.
- `path_replay.py` maps counterfactual bank capital trajectories into MDA or
  contractual loss-absorption states without double-counting embedded
  management actions.

### `at1radar.envelope`

Versioned `ResultEnvelope` dataclass carrying `schema_version`, `model_version`,
`kind`, `as_of_date`, `source` provenance, `units`, `assumptions`, and `payload`
for auditable JSON export.

### `at1radar.stress`

Deterministic scenario application, factor attribution, and evidence-pack export.

- `engine.py` applies scenario basis-point shocks to `MarketAssumptions`,
  computes base and stressed state valuations, decomposes total change into
  order-independent standalone factor effects plus an explicit nonlinear
  interaction term, and preserves equity/CET1 shocks as informational records.
- `export.py` builds versioned JSON evidence packs, attribution and cash-flow
  CSVs, and supports exact run replay via `reproduce_from_evidence_pack`.

### CLI and Streamlit

`at1radar.cli` and `app/streamlit_app.py` are presentation adapters. They load
inputs, call package functions, handle domain-friendly errors, and render or
export the same underlying result records. The Streamlit entry point remains
outside the installable package.

## Evolution rules

New roadmap work should preserve these boundaries:

1. Scenario application belongs in `at1radar.stress` above the domain models,
   not in `domain/scenarios.py`.
2. Market and regulatory data arrive through adapters that retain source,
   as-of date, retrieval time, units, and entity basis.
3. Cash-flow and loss-absorption mechanics remain deterministic before any
   probability or machine-learning layer is added.
4. CLI, UI, and future export/API surfaces consume shared result records rather
   than reimplementing calculations.
5. Licensed or user-supplied market observations stay separate from the
   synthetic, redistributable fixtures in this repository.

The [roadmap](roadmap.md) is the single source of truth for planned modules and
delivery order.

## Testing strategy

Unit tests in `tests/unit` use fixed dates and deterministic fixtures. They
cover domain validation (including the real-instrument provenance gate),
schedule boundary cases, day-count rules, independent analytical golden
valuation fixtures across `ACT_365`/`ACT_ACT`/`THIRTY_360`, extension-cliff
ladders, call economics, Greeks, 2D surfaces, stress attribution reconciliation,
evidence-pack replay, loader failures, CLI behavior, and Streamlit `AppTest`
smoke checks.

CI runs formatting, linting, mypy, pytest with an 80% package coverage floor,
and `uv build`.

## Related documentation

- [Methodology](methodology.md)
- [Data dictionary](data_dictionary.md)
- [Roadmap](roadmap.md)
