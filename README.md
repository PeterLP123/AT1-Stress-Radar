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

Version `0.2.0` adds a deterministic **scenario stress and factor-attribution engine**
on top of the `v0.1` state pricer:

| Capability | Status |
|---|---|
| Typed instrument terms and defensive YAML validation | Working |
| Issue-anchored fixed-to-reset coupon schedules | Working |
| Called and one-period-extended state values (flat or risk-free + spread) | Working |
| Named stress scenarios with order-independent factor attribution & interaction | Working |
| Reproducible JSON/CSV evidence-pack export and replay | Working |
| CLI (`validate`, `list-instruments`, `list-scenarios`, `price`, `stress`) and Streamlit waterfall UI | Working |
| Multi-call extension ladders, issuer capital data, loss absorption, portfolios, and live data | Not implemented |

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

Price the sample Alpha instrument under both supported call states (either with
a single `--discount-rate` or split `--risk-free-rate` and `--credit-spread`):

```bash
uv run at1radar price \
  --instrument synthetic-alpha \
  --valuation-date 2025-06-30 \
  --risk-free-rate 0.03 \
  --credit-spread 0.05 \
  --reset-rate 0.03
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

The app lets you inspect terms, switch between decomposed (risk-free + spread)
and flat discounting, run named scenarios with an attribution waterfall chart,
download JSON/CSV evidence packs, and audit every generated cash flow.

## Use as a Python package

```python
from datetime import date
from pathlib import Path

from at1radar.data.instrument_loader import load_instrument
from at1radar.data.scenario_loader import load_scenarios
from at1radar.pricing.state_pricing import MarketAssumptions
from at1radar.stress.engine import run_stress_scenario

instrument = load_instrument(
    Path("data/instruments/synthetic_bank_alpha_at1.yaml")
)
scenarios = {s.name: s for s in load_scenarios()}
market = MarketAssumptions(
    valuation_date=date(2025, 6, 30),
    risk_free_rate=0.03,
    credit_spread=0.05,
    assumed_reset_benchmark_rate=0.03,
)
result = run_stress_scenario(
    instrument=instrument,
    scenario=scenarios["forced_extension"],
    market=market,
)

print(f"Base: {result.base_valuation.model_price_pct_of_notional:.3f}%")
print(f"Stressed: {result.stressed_valuation.model_price_pct_of_notional:.3f}%")
for entry in result.attribution:
    print(f"  {entry.label}: {entry.price_impact_pts:+.3f} pts")
```

## Model boundary

The engine generates contractual cash flows and discounts them using either a
single flat annual rate (`r`) or split risk-free rate plus credit spread
(`r_f + s`). Post-reset coupons use a constant assumed benchmark plus the
contractual reset margin. It supports `ACT_365`, an approximate `ACT_ACT`, and
US `THIRTY_360` accrual.

Scenario attribution evaluates each modelled factor (`risk_free_rate`,
`credit_spread`, `reset_rate`, `call_state`) standalone from the base state and
reports cross-factor convexity/duration amplification as an explicit
`interaction` term. Scenario equity and CET1 shocks are preserved as
informational context only until an as-of-dated issuer capital state exists.

It does **not** currently model:

- term structures of risk-free rates or forward reset curves;
- call probabilities or more than one extension horizon;
- coupon cancellation, maximum distributable amount (MDA) restrictions, CET1
  trigger events, write-down, or equity conversion;
- settlement, accrued interest, business-day adjustment, or post-first-call
  valuation;
- real instrument terms, issuer fundamentals, market prices, persistence, or
  authentication.

The outputs are simplified state values for relative sensitivity analysis,
not fair values. The [methodology](docs/methodology.md) records the equations,
conventions, and consequences of each simplification.

## Data conventions

- Rates are decimals: `0.08` means 8%.
- Basis-point fields use quoted bps: `450` means 450 bps, converted with
  `bps / 10_000`.
- Dates use ISO `YYYY-MM-DD`.
- Every bundled instrument sets `is_synthetic: true` and records its source
  and verification date.

See the [data dictionary](docs/data_dictionary.md) before adding an instrument
or scenario. Validate changes with `uv run at1radar validate`.

## Repository map

```text
app/streamlit_app.py        local user interface (stress waterfall + state comparison)
data/instruments/           synthetic instrument YAML
data/scenarios/             named stress scenario definitions
docs/                       architecture, methodology, data reference, roadmap
src/at1radar/domain/        validated instruments and scenario types
src/at1radar/data/          defensive YAML loaders
src/at1radar/cashflows/     coupon schedule generation
src/at1radar/pricing/       deterministic state valuation (flat & decomposed)
src/at1radar/stress/        scenario stress engine, attribution, and evidence export
src/at1radar/cli.py         validate, list-instruments, list-scenarios, price, stress
tests/                      unit, boundary, loader, stress, CLI, and AppTest suites
```

## Documentation

- [Architecture](docs/architecture.md): current package boundaries and data flow.
- [Methodology](docs/methodology.md): pricing and attribution equations, assumptions, and limits.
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

`pytest` enforces at least 80% coverage of the installable `at1radar` package
and includes Streamlit `AppTest` smoke coverage for `app/streamlit_app.py`.
