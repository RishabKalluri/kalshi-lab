# BTC late passive maker

## Hypothesis

The bid for a clear BTC favorite can lag a persistent spot move. A post-only
quote inside a wide spread may capture the gap without crossing. No fills or
nonpositive development P&L would not support the hypothesis.

## Method

Ports SOL's tightened favorite price band (80–94¢) to KXBTC15M. The variance
estimate works in this asset's own price units; a 360-second decay smooths
brief spikes before they move the fair-value estimate. Require at least a 2¢
spread and 3.5¢ of edge at the quote. Backfill uses trade-implied books, not
recorded queues.
