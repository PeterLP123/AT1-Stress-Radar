# Methodology

This document describes the model implemented in version `0.3.0`. The
[roadmap](roadmap.md) separates planned methods from the calculations that
exist today.

## Implemented scope

The two-state pricer (`value_state`, `value_state_from_market`) and two-state
stress engine accept a valuation date on or after issue and strictly before the
first call date. The generalized extension-cliff engine (`extension_cliff`)
accepts any valuation date on or after issue—including seasoned post-first-call
dates—computes settlement-date accrued interest (clean vs. dirty prices),
evaluates call horizons `0..N-1`, solves deterministic call-vs-extend economic
thresholds, computes central-difference Greeks, and evaluates 2D sensitivity
surfaces.

## Called versus extended states and multi-call horizons

AT1 instruments are perpetual but callable by the issuer, typically first at
around five years after issue and periodically thereafter. Whether the issuer
calls is an economic decision (refinancing cost versus the reset coupon) and
a supervisory one. Rather than model that decision probabilistically, the model
values transparent deterministic call horizons:

- **Two-state mode:** `called_at_first_call` and `extended_to_next_call`.
- **Call-horizon ladder (`0..N-1`):** horizon `0` is the earliest contractual
  call date strictly after `settlement_date` (`first_call_date` before first
  call, or the next upcoming call date for seasoned instruments). Horizon `k`
  steps `k * subsequent_call_frequency_months` from horizon `0`, anchored at
  `issue_date` so month-end dates always remain on the contractual schedule.

## Settlement and accrued interest (clean vs. dirty price)

For a calendar-day settlement offset `settlement_days >= 0`, the settlement date
is `settlement_date = valuation_date + settlement_days`. Remaining cash flows
strictly after `settlement_date` are discounted to `settlement_date` to yield
the **dirty present value**. Accrued interest is computed over
`[period_start, settlement_date]` in the active coupon period using the
instrument's day-count convention and active coupon rate (fixed pre-reset or
`benchmark + margin` post-reset):

```
accrued_interest = notional * active_coupon_rate * year_fraction(period_start, settlement_date)
clean_present_value = dirty_present_value - accrued_interest
```

On the issue date or any exact coupon payment date (`settlement_date == period_start`),
accrued interest is `0.0` and clean equals dirty.

## Call economics and risk sensitivities

Comparing horizon `k` (default `1`) against horizon `0`:

- **Break-even reset benchmark ($b^*$):** closed-form reset benchmark rate at
  which $V(k, b^*) = V(0, b^*)$, exploiting linearity of post-reset coupons in
  the benchmark rate.
- **Refinancing spread threshold ($s^*$):** credit spread (in bps) solved via
  safeguarded bisection where $V(k, s^*) = V(0, s^*)$. When the prevailing
  credit spread exceeds $s^*$, extending lowers model PV (refinancing would cost
  the issuer more than leaving the bond outstanding at its reset coupon).
- **Risk sensitivities:** central finite differences ($\pm 1\text{ bp}$) give
  `DV01` (risk-free rate), `CS01` (credit spread), `Reset-DV01` (assumed reset
  benchmark, which partially offsets `DV01` on extended/seasoned horizons), and
  `Net Rate DV01` (joint parallel shift of risk-free and reset rates).
- **Yield-to-Call:** annualized IRR $y$ solving
  $\sum_i \text{CF}_i (1 + y)^{-t_i} = \text{dirty PV}$.

## Coupon reset assumption

Fixed-to-reset AT1s pay a fixed coupon until the first call date, then reset
to a benchmark rate (e.g. 5-year mid-swap) plus a contractual margin fixed at
issue. The prototype assumes:

- The reset happens exactly on the first call date; coupon periods starting
  on or after that date pay the reset rate.
- The benchmark rate is a **single user-supplied constant**
  (`assumed_reset_benchmark_rate`), so every post-reset coupon pays
  `assumed benchmark + reset_margin_bps / 10_000`.

In reality the benchmark would be fixed at the reset observation date and
future resets would follow the forward curve. A constant assumption keeps the
model transparent and testable.

## Discounting modes (flat and decomposed)

All cash flows are discounted with an annual rate:

```
DF(t) = (1 + r) ^ (-t),   t = actual days from settlement/valuation to payment / 365.25
```

Two equivalent input modes are supported:

- **Flat mode (`v0.1` compatibility):** a single annual rate `r`.
- **Decomposed mode (`v0.2`+):** explicit `risk_free_rate` ($r_f$) and
  `credit_spread` ($s$), with effective annual discount rate $r = r_f + s$.

When $r_f + s = r$, both modes produce identical present values. Splitting
$r_f$ and $s$ allows scenarios to shock rates and credit spreads independently,
while keeping term structure flat (no yield curve shape yet).

## Scenario application and factor attribution

Given base assumptions $(r_{f,0}, s_0, b_0, c_0)$ and a scenario with shocks
$(\Delta r_f, \Delta s, \Delta b)$ (converted from basis points via
$\text{bps} / 10\,000$) and target call state $c_1$:

1. Direct revaluation yields $V_{\text{base}} = V(r_{f,0}, s_0, b_0, c_0)$ and
   $V_{\text{stressed}} = V(r_{f,1}, s_1, b_1, c_1)$, with total change
   $\Delta V = V_{\text{stressed}} - V_{\text{base}}$.
2. Each modelled channel is evaluated **standalone** from the base state,
   eliminating shock-ordering ambiguity:
   - `risk_free_rate`: $\Delta_{rf} = V(r_{f,1}, s_0, b_0, c_0) - V_{\text{base}}$
   - `credit_spread`: $\Delta_{cs} = V(r_{f,0}, s_1, b_0, c_0) - V_{\text{base}}$
   - `reset_rate`: $\Delta_{reset} = V(r_{f,0}, s_0, b_1, c_0) - V_{\text{base}}$
   - `call_state`: $\Delta_{call} = V(r_{f,0}, s_0, b_0, c_1) - V_{\text{base}}$
3. Cross-factor convexity and duration-extension amplification are reported
   explicitly:
   - `interaction`: $\Delta_{\text{int}} = \Delta V - (\Delta_{rf} + \Delta_{cs} + \Delta_{reset} + \Delta_{call})$

By construction, the standalone effects plus the interaction term reconcile to
the direct stressed revaluation within floating-point precision.

Scenario `issuer_equity_shock` and `cet1_ratio_shock` fields are preserved as
informational context only and do **not** alter cash flows or discounting until
an as-of-dated issuer capital state is modelled.

## Day-count and schedule simplifications

- Coupon dates are generated by adding whole calendar months to the issue
  date, with month-end days clamped. There is no business-day adjustment or
  holiday calendar.
- `ACT_365` is actual days / 365; `THIRTY_360` follows the US 30/360 rule;
  `ACT_ACT` is approximated as actual days / 365.25 rather than the full
  ISDA rule.
- The terminal call date must lie exactly on the coupon schedule; the sample
  instruments are constructed so that it does, and instrument validation
  rejects call terms that are incompatible with that schedule.

## Why the result is not a definitive fair value

The output is called a **simplified state value** (or model value) because it
omits, at minimum:

1. Call-probability weighting across many possible extension horizons.
2. Coupon cancellation risk — AT1 coupons are fully discretionary and can be
   switched off (e.g. under maximum distributable amount (MDA) restrictions)
   without default.
3. Trigger and loss-absorption risk — write-down or conversion at the CET1
   trigger is recorded as a term but never enters the cash flows.
4. A term structure of rates and a market-implied credit spread.
5. Market conventions (settlement, accrued-interest quoting, business days).

Each omission can move the number materially. The outputs are research
illustrations of *relative* sensitivity (e.g. called versus extended, low
versus high discount rate), not statements of worth.

## Related documentation

- [README](../README.md)
- [Architecture](architecture.md)
- [Data dictionary](data_dictionary.md)
- [Roadmap](roadmap.md)
