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

Version `0.3.0` adds the **Extension-Cliff Workbench** on top of the `v0.2`
stress engine:

| Capability | Status |
|---|---|
| Typed instrument terms, defensive YAML validation, and real-instrument provenance gate | Working |
| Issue-anchored fixed-to-reset coupon schedules and accrued interest (clean vs. dirty) | Working |
| Multi-call extension ladders (`0..N`), seasoned post-first-call valuation, and settlement offsets | Working |
| Call economics (break-even reset benchmark, refinancing-spread threshold) & Greeks (`DV01`, `CS01`, `Reset-DV01`, `YTC`) | Working |
| 2D rate/spread/reset sensitivity surfaces and versioned `ResultEnvelope` JSON export | Working |
| Named stress scenarios with order-independent factor attribution, interaction, and JSON/CSV replay | Working |
| CLI (`validate`, `list-instruments`, `list-scenarios`, `price`, `stress`, `ladder`) and Streamlit workbench | Working |
| Hand-verified EU issuer pilot, issuer capital data (MDA/triggers), loss absorption, portfolios, and live data | Not implemented |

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
  --settlement-days 2 \
  --export-json /tmp/alpha_ladder_envelope.json
```

Run a named stress scenario with factor attribution and export a reproducible
JSON evidence pack:

```bash
uv run at1radar stress \
  --instrument synthetic-alpha \
  --scenario forced_extension \
  --valuation-date 2025-06-30 \
  --risk-free-rate 0.03 \
  --credit-spread 0.05 \
  --reset-rate 0.03 \
  --export-json /tmp/forced_extension_evidence.json
```

Launch the local interface:

```bash
uv run streamlit run app/streamlit_app.py
```

The app provides four tabs: **Extension Cliff & Surfaces** (call-horizon chart,
call economics, Greeks table, 2D sensitivity heatmap, seasoned-date support,
and `ResultEnvelope` JSON download), **Stress & Attribution** (waterfall chart
and JSON/CSV evidence packs), **Called vs Extended**, and **Contractual Terms**.

## Use as a Python package

```python
from datetime import date
from pathlib import Path

from at1radar.data.instrument_loader import load_instrument
from at1radar.pricing.extension_cliff import build_extension_ladder
from at1radar.pricing.state_pricing import MarketAssumptions

instrument = load_instrument(
    Path("data/instruments/synthetic_bank_alpha_at1.yaml")
)
market = MarketAssumptions(
    valuation_date=date(2025, 6, 30),
    risk_free_rate=0.03,
    credit_spread=0.05,
    assumed_reset_benchmark_rate=0.03,
)
ladder = build_extension_ladder(
    instrument=instrument,
    market=market,
    num_horizons=5,
    settlement_days=2,
)

for h in ladder.horizons:
    print(f"H{h.horizon} ({h.call_date}): clean {h.clean_price_pct:.3f}%, dirty {h.dirty_price_pct:.3f}%")
if ladder.call_economics is not None:
    print(f"Break-even reset benchmark: {ladder.call_economics.break_even_reset_benchmark_rate:.3%}")
    print(f"Refinancing spread threshold: {ladder.call_economics.refinancing_spread_threshold_bps:.1f} bps")
```

## Model boundary

The engine generates contractual cash flows, computes accrued interest for
clean vs. dirty valuation at `valuation_date + settlement_days`, and discounts
using either a single flat annual rate (`r`) or split risk-free rate plus
credit spread (`r_f + s`). Post-reset coupons use a constant assumed benchmark
plus the contractual reset margin. It supports `ACT_365`, an approximate
`ACT_ACT`, and US `THIRTY_360` accrual across both pre-first-call and seasoned
post-first-call valuation dates.

Scenario attribution evaluates each modelled factor (`risk_free_rate`,
`credit_spread`, `reset_rate`, `call_state`) standalone from the base state and
reports cross-factor convexity/duration amplification as an explicit
`interaction` term. Scenario equity and CET1 shocks are preserved as
informational context only until an as-of-dated issuer capital state exists.

It does **not** currently model:

- term structures of risk-free rates or forward reset curves;
- call probabilities;
- coupon cancellation, maximum distributable amount (MDA) restrictions, CET1
  trigger events, write-down, or equity conversion;
- business-day adjustment or holiday calendars;
- real issuer fundamentals, market prices, persistence, or authentication.

The outputs are simplified state values for relative sensitivity analysis,
not fair values. The [methodology](docs/methodology.md) records the equations,
conventions, and consequences of each simplification.

## Data conventions

- Rates are decimals: `0.08` means 8%.
- Basis-point fields use quoted bps: `450` means 450 bps, converted with
  `bps / 10_000`.
- Dates use ISO `YYYY-MM-DD`.
- Every bundled instrument sets `is_synthetic: true`. Any non-synthetic (`is_synthetic: false`)
  instrument must provide an `isin`, `terms_source_url`, `terms_source_sha256`,
  and `trigger_basis` to pass validation.

See the [data dictionary](docs/data_dictionary.md) before adding an instrument
or scenario. Validate changes with `uv run at1radar validate`.

## Repository map

```text
app/streamlit_app.py        local UI (extension cliff, heatmaps, stress waterfall, terms)
data/instruments/           synthetic instrument YAML
data/scenarios/             named stress scenario definitions
docs/                       architecture, methodology, data reference, roadmap
src/at1radar/domain/        validated instruments (with provenance gate) and scenarios
src/at1radar/data/          defensive YAML loaders
src/at1radar/cashflows/     coupon schedule generation and accrued interest
src/at1radar/pricing/       state pricing, extension-cliff ladders, call economics, Greeks, surfaces
src/at1radar/stress/        scenario stress engine, attribution, and evidence export
src/at1radar/envelope.py    versioned ResultEnvelope for auditable exports
src/at1radar/cli.py         validate, list-instruments, list-scenarios, price, stress, ladder
tests/                      unit, golden reference, stress, extension-cliff, CLI, and AppTest suites
```

## Documentation

- [Architecture](docs/architecture.md): current package boundaries and data flow.
- [Methodology](docs/methodology.md): pricing, extension-cliff, Greeks, and attribution equations.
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
