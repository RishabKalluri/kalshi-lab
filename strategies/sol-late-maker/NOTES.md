# SOL late passive maker

## Hypothesis

When both spot and its smoothed level have moved away from the opening reference,
the favored side's bid can lag fair value. Resting a quote in a wide spread can
buy that side without paying taker fees. No fills or nonpositive P&L after fees
would fail to support the hypothesis.

## Method

Use the smaller of the instantaneous and smoothed displacements, with a
gap-aware volatility estimate. In the eight-minute to 110-second window, quote
only with a spread of at least 2¢ and 3.5¢ of fair-value edge at the posted
price. Cancel when the signal disappears, the quote should move, or 40 seconds
elapse. Cancel any remainder after a fill and do not re-enter a market with a
position. Backfill quotes are inferred from trades; simulated fills do not
establish that the edge is executable on a real book.

## Iteration log

- Smoke `sol-late-maker-1224-211953`: failed, three orders and no fills,
  $0.00. Widened the opportunity set to 2¢ spreads (from 3¢) and allowed
  quotes to rest up to 40s (from 25s) while retaining the fair-value margin.
- Smoke `sol-late-maker-1224-212053`: passed, +$0.38 across one market
  and two maker fills for 5.53 contracts. No fees.
- Quick `sol-late-maker-1224-212120`: passed the gate despite −$7.73 across
  16 markets; the 95% CI (−33.376¢ to +18.371¢ per contract) included zero.
- Full `sol-late-maker-1224-212120`: inconclusive, +$355.11 across 1,073
  markets (95% CI +1.171¢ to +6.574¢ per contract), with 5 of 10 months
  positive. The double-latency runs pooled to +$48.39 across 401 markets.
  Did not advance to lockbox.
- Second full-run hypothesis: require a posted cost of at least 80¢ on
  either side, favoring markets where the book also prices in a clear favorite.
  In the first full run, the 70–79.9¢ band accounted for −$41.44 in July
  and −$31.54 in October, versus whole-month losses of $32.10 and $32.90.
  January's unusual 10–19.9¢ fills contributed +$93.23; a passive
  favorite should not depend on synthetic quotes that far below even money.
  These are development diagnostics, not a rerun or a holdout result.
