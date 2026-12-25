import math

from kalshi_lab.core.fees import SeriesFees
from kalshi_lab.core.types import TIF, Side, price_ranges, snap_price
from kalshi_lab.strategy import NS, Strategy


class EthLateMaker(Strategy):
    series = "KXETH15M"
    params = {
        "start_tau": 480, "stop_tau": 110, "ttl": 25,
        "min_spread": 30, "min_edge": 0.035, "zmin": 0.85, "min_cost": 800, "max_cost": 940,
    }

    def on_start(self, ctx):
        self.last = None
        self.mean = None
        self.variance = 0.0
        self.since = 0
        self.anchor = {}
        self.quotes = {}
        self.fees = SeriesFees()
        if ctx.spot_history:
            for sec, price in ctx.spot_history(self.series, 1200):
                self._observe(sec, price)

    def _observe(self, sec, spot):
        if self.last is None or sec - self.last[0] > 10:
            self.since = sec
            self.mean, self.variance = spot, 0.0
        else:
            gap = sec - self.last[0]
            if gap <= 0:
                return
            self.mean += -math.expm1(-gap / 25) * (spot - self.mean)
            change = (spot - self.last[1]) ** 2 / gap
            self.variance += -math.expm1(-gap / 300) * (change - self.variance)
        self.last = (sec, spot)

    def on_timer(self, ctx):
        now = ctx.now // NS
        spot = ctx.spot(series=self.series)
        markets = ctx.active_markets(self.series)
        if spot is not None:
            for m in markets:
                age = (ctx.now - m.open_ts) / NS
                if m.ticker not in self.anchor and age <= 5 and m.strike is not None and self.last is not None:
                    if now - self.last[0] <= 5 and now - self.since >= 180:
                        self.anchor[m.ticker] = self.mean
            self._observe(now, spot)
        active = {m.ticker for m in markets}
        for ticker, order in list(self.quotes.items()):
            if not order.is_live:
                del self.quotes[ticker]
            elif ticker not in active:
                ctx.cancel(order)
        for m in markets:
            signal = self._signal(ctx, m, now, spot)
            order = self.quotes.get(m.ticker)
            if order is not None:
                if (signal is None or (order.side, order.price) != signal[:2]
                        or ctx.now - order.submit_ts >= self.p.ttl * NS):
                    ctx.cancel(order)
                continue
            if signal is None:
                continue
            side, price, prob_yes = signal
            qty = ctx.size(m.ticker, side, price, prob=prob_yes, tif=TIF.POST)
            if qty >= 1:
                submit = ctx.buy if side == Side.BUY else ctx.sell
                if order := submit(m.ticker, price, qty, tif=TIF.POST, tag="late-passive"):
                    self.quotes[m.ticker] = order

    def _signal(self, ctx, m, now, spot):
        tau = (m.close_ts - ctx.now) / NS
        anchor = self.anchor.get(m.ticker)
        if (not self.p.stop_tau <= tau <= self.p.start_tau or spot is None or anchor is None
                or not self.variance or now - self.since < 180 or ctx.position(m.ticker) != 0):
            return None
        instantaneous = spot - anchor
        accepted = self.mean - anchor
        if instantaneous * accepted <= 0:
            return None
        distance = min(abs(instantaneous), abs(accepted))
        z = distance / math.sqrt(self.variance * tau)
        if z < self.p.zmin:
            return None
        book = ctx.book(m.ticker)
        if book is None or book.best_bid is None or book.best_ask is None:
            return None
        bid, ask = book.best_bid, book.best_ask
        if ask - bid < self.p.min_spread:
            return None
        fair = 0.5 * (1 + math.erf(z / math.sqrt(2)))
        side = Side.BUY if instantaneous > 0 else Side.SELL
        target = bid + 10 if side == Side.BUY else ask - 10
        price = snap_price(target, side, price_ranges(m.raw))
        cost = price if side == Side.BUY else 1000 - price
        if (not bid <= price <= ask or (side == Side.BUY and price == ask)
                or (side == Side.SELL and price == bid) or not self.p.min_cost <= cost <= self.p.max_cost):
            return None
        if fair - cost / 1000 - self.fees(price, 1, True, m.ticker) < self.p.min_edge:
            return None
        return side, price, fair if side == Side.BUY else 1 - fair

    def on_fill(self, ctx, fill):
        order = self.quotes.get(fill.ticker)
        if order is not None and order.is_live:
            ctx.cancel(order)

    def on_settle(self, ctx, m, pnl):
        self.quotes.pop(m.ticker, None)
        self.anchor.pop(m.ticker, None)
