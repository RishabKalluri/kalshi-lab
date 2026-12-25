# ETH late passive maker

## Hypothesis

The bid for a clear ETH favorite can lag a persistent spot move. A post-only
quote inside a wide spread may capture the gap without crossing. No fills or
nonpositive development P&L would not support the hypothesis.

## Method

Ports SOL's tightened favorite price band (80–94¢) to KXETH15M. The variance
estimate works in this asset's own price units; a 300-second decay smooths
brief spikes before they move the fair-value estimate. Require at least a 2¢
spread and 3.5¢ of edge at the quote. Backfill uses trade-implied books, not
recorded queues.

## Iteration log

- Smoke `eth-late-maker-1225-072437`: passed, +$10.22 across 10 markets
  (same result as the Dec 24 run, whose full test died on a full disk).
- Quick `eth-late-maker-1225-072437`: passed, +$33.53 (t = 1.24).
- Full `eth-late-maker-1225-072437`: promising, +$887.82 across 6,525 markets
  (95% CI +0.567¢ to +2.387¢ per contract), 9 of 11 months positive. The
  double-latency runs pooled to +$411.44 across 2,346 markets.
- Lockbox `eth-late-maker-1225-080619`: crashed, not a verdict. A Coinbase
  ticker in the recorded spot data had a blank price; the parser now skips it.
- Lockbox `eth-late-maker-1225-095440` (code unchanged): pass, pooled +$44.32
  across 988 markets (95% CI −1.992¢ to +3.060¢ per contract). November
  +$65.17, December −$20.85, recorded books +$28.23 on 77 markets. The
  interval includes zero and the family shares one idea, so this is weak
  evidence. Not promoted to paper or live.
