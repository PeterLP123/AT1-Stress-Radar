# AT1 Stress Radar

[![CI](https://github.com/PeterLP123/AT1-Stress-Radar/actions/workflows/ci.yml/badge.svg)](https://github.com/PeterLP123/AT1-Stress-Radar/actions/workflows/ci.yml)

An explainable research workbench for Additional Tier 1 (AT1) call, extension,
and capital-stress analysis.

AT1 instruments combine perpetual maturity, issuer call options, coupon resets,
discretionary distributions, and contractual loss absorption. The project aims
to make each assumption and cash flow inspectable instead of hiding them behind
a single model price.

> **Research prototype.** The current model does not provide investment advice,
> executable prices, regulatory opinions, or definitive AT1 valuations. All
> instrument data shipped with the repository is synthetic.

## Current status

Version `0.4.0` adds the **Contract-to-Capital Radar** on top of the `v0.3`
Extension-Cliff Workbench and `v0.2` Stress Engine:

| Capability | Status |
|---|---|
| Typed instrument terms, defensive YAML validation, and real-instrument provenance gate | Working |
| Entity identity model (LEI, parent LEI, prudential scope, trigger & resolution entity) | Working |
| Immutable SHA-256 `SnapshotStore` and official-format EBA Pillar 3 / ECB P2R / EBA stress-path CSV adapters | Working |
| CRD V CET1 MDA stack (including AT1/T2 P1+P2R shortfall spillover, non-binding P2G, missing-input & scope-mismatch blocking) | Working |
| Deterministic coupon-cancellation, temporary/permanent write-down, and equity-conversion states | Working |
| Counterfactual capital stress-path replay with management-action non-double-counting guard | Working |
| Multi-call extension ladders (`0..N`), seasoned valuation, clean/dirty accrued interest, call economics, Greeks, & 2D surfaces | Working |
| Named stress scenarios with order-independent factor attribution, interaction, and JSON/CSV replay | Working |
| CLI (`validate`, `list-instruments`, `list-scenarios`, `price`, `stress`, `ladder`, `capital`, `replay`) & 5-tab Streamlit UI | Working |
| Portfolio aggregation, lifecycle revision alerts, hand-verified real EU pilot corpus, and live feeds | Not implemented |

The intended destination is an evidence-linked **extension and capital-action
risk radar**, not another opaque bond-price calculator. See the
[roadmap](docs/roadmap.md) for the product thesis and milestone gates.

## Quick start

You need Python 3.12 and [uv](https://docs.astral.sh/uv/). Run commands from
the repository root because the CLI's sample-data paths are working-directory
relative.

```bash
uv sync --locked
uv run at1radar validate
uv run at1radar list-instruments
uv run at1radar list-scenarios
```

Inspect an instrument's entity-reconciled CRD V MDA stack (including AT1/T2
shortfall spillover) and contractual trigger distance:

```bash
uv run at1radar capital \
  --instrument synthetic-beta \
  --export-json /tmp/beta_capital_ladder.json
```

Replay a counterfactual bank capital stress path into deterministic MDA
coupon-cancellation or contractual loss-absorption states:

```bash
uv run at1radar replay \
  --instrument synthetic-alpha \
  --path synthetic_adverse_mda \
  --valuation-date 2025-06-30 \
  --risk-free-rate 0.03 \
  --credit-spread 0.05 \
  --reset-rate 0.03 \
  --export-json /tmp/alpha_replay.json
```

Build a multi-call extension ladder (including clean/dirty prices, call
economics, Greeks, and optional seasoned dates or `T+n` settlement):

```bash
uv run at1radar ladder \
  --instrument synthetic-alpha \
  --valuation-date 2025-06-30 \
  --risk-free-rate 0.03 \
  --credit-spread 0.05 \
  --reset-rate 0.03 \
  --horizons 5 \
  --settlement-days 2
```

Launch the local interface:

```bash
uv run streamlit run app/streamlit_app.py
```

The app provides five tabs: **Contract-to-Capital Radar** (entity reconciliation,
CRD V MDA stack chart, AT1/T2 shortfall spillover, always-visible coupon
discretion notice, and counterfactual stress-path replay), **Extension Cliff &
Surfaces**, **Stress & Attribution**, **Called vs Extended**, and **Contractual
Terms**.

## Use as a Python package

```python
from datetime import date
from pathlib import Path

from at1radar.capital.path_replay import replay_capital_stress_path
from at1radar.data.capital_loader import load_capital_stress_paths, load_issuer_states
from at1radar.data.instrument_loader import load_instrument
from at1radar.pricing.state_pricing import MarketAssumptions

instrument = load_instrument(Path("data/instruments/synthetic_bank_alpha_at1.yaml"))
issuer_state = {s.identity.issuer_id: s for s in load_issuer_states()}[instrument.issuer_id]
stress_path = {p.scenario_name: p for p in load_capital_stress_paths()}["synthetic_adverse_mda"]
market = MarketAssumptions(
    valuation_date=date(2025, 6, 30),
    risk_free_rate=0.03,
    credit_spread=0.05,
    assumed_reset_benchmark_rate=0.03,
)
replay = replay_capital_stress_path(instrument, issuer_state, stress_path, market)
print("Triggered event:", replay.triggered_event)
if replay.loss_absorption_valuation is not None:
    print(f"Price loss: {replay.loss_absorption_valuation.price_loss_pts:+.3f} pts")
```

## Model boundary

The engine generates contractual cash flows, computes accrued interest for
clean vs. dirty valuation at `valuation_date + settlement_days`, discounts with
flat (`r`) or split (`r_f + s`) rates, evaluates call horizons `0..N-1`
(including seasoned dates), computes entity-reconciled EU CRD V MDA stacks
(blocking on missing inputs or scope mismatches), and replays counterfactual
capital paths into deterministic coupon-cancellation, temporary/permanent
write-down, or equity-conversion states.

It does **not** currently model:

- term structures of risk-free rates or forward reset curves;
- call, coupon-cancellation, or trigger probabilities;
- legal recovery estimates or non-public resolution plans;
- business-day adjustment or holiday calendars;
- portfolio aggregation, live data feeds, persistence, or authentication.

The outputs are simplified deterministic illustrations, not fair values,
legal opinions, or supervisory forecasts. See [methodology](docs/methodology.md).

## Data conventions

- Rates and capital ratios are decimals: `0.08` means 8%, `0.142` means 14.2% CET1.
- Basis-point fields use quoted bps: `450` means 450 bps (`bps / 10_000`).
- Dates use ISO `YYYY-MM-DD`.
- Every bundled instrument and capital fixture sets `is_synthetic: true`. Any
  non-synthetic (`is_synthetic: false`) instrument must provide an `isin`,
  `terms_source_url`, `terms_source_sha256`, and `trigger_basis`.

See the [data dictionary](docs/data_dictionary.md) before adding fixtures.
Validate changes with `uv run at1radar validate`.

## Repository map

```text
app/streamlit_app.py        local UI (capital radar, extension cliff, heatmaps, stress waterfall)
data/capital/               synthetic issuer capital states & counterfactual stress paths
data/instruments/           synthetic instrument YAML
data/scenarios/             named stress scenario definitions
docs/                       architecture, methodology, data reference, roadmap
src/at1radar/domain/        validated instruments, scenarios, entity identity, and capital models
src/at1radar/data/          YAML loaders, immutable SnapshotStore, and EBA/ECB CSV adapters
src/at1radar/cashflows/     coupon schedule generation and accrued interest
src/at1radar/pricing/       state pricing, extension cliff, Greeks, surfaces, and loss absorption
src/at1radar/capital/       CRD V MDA stack, entity reconciliation, and stress-path replay
src/at1radar/stress/        scenario stress engine, attribution, and evidence export
src/at1radar/envelope.py    versioned ResultEnvelope for auditable exports
src/at1radar/cli.py         validate, list-*, price, stress, ladder, capital, replay
tests/                      unit, golden reference, capital radar, stress, CLI, and AppTest suites
```

## Documentation

- [Architecture](docs/architecture.md): current package boundaries and data flow.
- [Methodology](docs/methodology.md): pricing, MDA stack, loss absorption, and attribution equations.
- [Data dictionary](docs/data_dictionary.md): input fields and output records.
- [Roadmap](docs/roadmap.md): differentiated product direction and delivery gates.

## Development checks

```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
uv build
```

`pytest` enforces at least 80% coverage of the installable `at1radar` package,
includes independent golden valuation fixtures for all day-count conventions,
and runs Streamlit `AppTest` smoke coverage for `app/streamlit_app.py`.
