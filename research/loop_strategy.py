"""Fixed hypotheses for the autonomous research loop; copied into candidate folders."""

from collections import deque

from kalshi_lab.core.types import Side, TIF
from kalshi_lab.strategy import NS, Strategy


class ResearchEntry(Strategy):
    def on_start(self, ctx):
        self.history = {}
        self.entered = set()

    def on_settle(self, ctx, market, pnl):
        self.history.pop(market.ticker, None)
        self.entered.discard(market.ticker)

    def enter(self, ctx, ticker, book, side):
        if ticker in self.entered or book.best_ask - book.best_bid > self.p.max_spread:
            return
        price = book.best_ask if side == Side.BUY else book.best_bid
        if not 100 <= price <= 900:
            return
        qty = ctx.size(ticker, side, price, tif=TIF.IOC)
        if qty >= 1:
            submit = ctx.buy if side == Side.BUY else ctx.sell
            if submit(ticker, price, qty, tif=TIF.IOC) is not None:
                self.entered.add(ticker)


class CryptoFlowExhaustion(ResearchEntry):
    """Fade one-sided Kalshi order flow only once the opposite side starts trading."""

    params = {"lookback": 30, "min_trades": 5, "imbalance": 0.8, "max_spread": 20}

    def on_trade(self, ctx, trade):
        ticker = trade.ticker
        market = ctx.markets.get(ticker)
        if not market or not 120 * NS <= market.close_ts - ctx.now <= 720 * NS:
            return
        rows = self.history.setdefault(ticker, deque())
        while rows and rows[0].ts < trade.ts - self.p.lookback * NS:
            rows.popleft()
        if len(rows) >= self.p.min_trades:
            qty = sum(r.qty for r in rows)
            opposite = sum(r.qty for r in rows if r.taker != trade.taker)
            book = ctx.book(ticker)
            if qty > 0 and opposite >= self.p.imbalance * qty and book and book.mid is not None:
                self.enter(ctx, ticker, book, trade.taker)
        rows.append(trade)


class WeatherQuoteReversal(ResearchEntry):
    """Fade a sudden bracket repricing after the midpoint starts reverting."""

    params = {"lookback": 900, "jump": 80, "retracement": 20, "max_spread": 20}

    def on_timer(self, ctx):
        for market in ctx.active_markets():
            if not 1800 * NS <= market.close_ts - ctx.now <= 21600 * NS:
                continue
            ticker = market.ticker
            book = ctx.book(ticker)
            if not book or book.mid is None or ticker in self.entered:
                continue
            rows = self.history.setdefault(ticker, deque())
            while len(rows) > 1 and rows[1][0] <= ctx.now - self.p.lookback * NS:
                rows.popleft()
            if rows and rows[-1][1] == book.mid:
                continue
            if rows and rows[0][0] <= ctx.now - self.p.lookback * NS:
                base = rows[0][1]
                direction = 1 if book.mid > base else -1
                distance = direction * (book.mid - base)
                if 0 < distance < direction * (rows[-1][1] - base):
                    extreme = distance
                    for _, mid in reversed(rows):
                        offset = direction * (mid - base)
                        if offset <= 0:
                            break
                        extreme = max(extreme, offset)
                    if extreme >= self.p.jump and extreme - distance >= self.p.retracement:
                        self.enter(ctx, ticker, book, Side.SELL if direction == 1 else Side.BUY)
            rows.append((ctx.now, book.mid))
