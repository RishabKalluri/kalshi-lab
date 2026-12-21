

class SpotHistoryEntry(ResearchEntry):
    def on_start(self, ctx):
        super().on_start(ctx)
        self.spot_history = {}

    def on_timer(self, ctx):
        for series in ctx.spot_map:
            rows = self.spot_history.setdefault(series, deque())
            while rows and rows[0][0] < ctx.now - self.p.lookback * NS:
                rows.popleft()
            if (spot := ctx.spot(series=series)) is not None:
                rows.append((ctx.now, spot))
        for market in ctx.active_markets():
            if market.ticker in self.entered or not self.p.min_left <= ctx.seconds_left(market.ticker) <= self.p.max_left:
                continue
            book = ctx.book(market.ticker)
            if not book or book.mid is None:
                continue
            rows = self.spot_history.get(market.series)
            if rows and rows[-1][0] == ctx.now and rows[-1][0] - rows[0][0] >= (self.p.lookback - 5) * NS:
                if (side := self.signal(market, rows, book)) is not None:
                    self.enter(ctx, market.ticker, book, side)


class AltSpotWhipsaw(SpotHistoryEntry):
    params = {"lookback": 180, "min_left": 120, "max_left": 480, "shock_bps": 25, "return_bps": 10,
              "max_spread": 20}

    def signal(self, market, rows, book):
        base, now = rows[0][1], rows[-1][1]
        moves = [(px / base - 1) * 10_000 for _, px in rows]
        trough, peak = min(moves), max(moves)
        current = (now / base - 1) * 10_000
        if trough <= -self.p.shock_bps and trough + self.p.return_bps <= current < 0 and book.mid < 500:
            return Side.BUY
        if peak >= self.p.shock_bps and 0 < current <= peak - self.p.return_bps and book.mid > 500:
            return Side.SELL
        return None


class AltStrikeChurn(SpotHistoryEntry):
    params = {"lookback": 180, "min_left": 90, "max_left": 240, "crossings": 6, "near_bps": 6, "skew": 220,
              "max_spread": 20}

    def signal(self, market, rows, book):
        if not market.strike or abs(rows[-1][1] / market.strike - 1) * 10_000 > self.p.near_bps:
            return None
        if abs(book.mid - 500) < self.p.skew:
            return None
        signs = [px > market.strike for _, px in rows if px != market.strike]
        if sum(a != b for a, b in zip(signs, signs[1:])) >= self.p.crossings:
            return Side.SELL if book.mid > 500 else Side.BUY
        return None


class BenchmarkDispersion(SpotHistoryEntry):
    params = {"lookback": 120, "min_left": 120, "max_left": 480, "dispersion_bps": 20, "max_spread": 20}

    def signal(self, market, rows, book):
        peer = {"KXBTC15M": "KXETH15M", "KXETH15M": "KXBTC15M"}.get(market.series)
        other = self.spot_history.get(peer)
        if not other or abs(rows[0][0] - other[0][0]) > 5 * NS or rows[-1][0] != other[-1][0]:
            return None
        gap = (rows[-1][1] / rows[0][1] - other[-1][1] / other[0][1]) * 10_000
        if gap >= self.p.dispersion_bps and book.mid > 500:
            return Side.SELL
        if gap <= -self.p.dispersion_bps and book.mid < 500:
            return Side.BUY
        return None


class GoldFixCross(SpotHistoryEntry):
    params = {"lookback": 120, "min_left": 15, "max_left": 90, "basis_buffer": 1.0, "max_spread": 20}

    def signal(self, market, rows, book):
        if market.strike is None:
            return None
        before, after = rows[0][1] - market.strike, rows[-1][1] - market.strike
        if before < 0 and after >= self.p.basis_buffer and book.mid <= 500:
            return Side.BUY
        if before > 0 and after <= -self.p.basis_buffer and book.mid >= 500:
            return Side.SELL
        return None


class AltEvenMoneyShelf(ResearchEntry):
    params = {"shelf_band": 20, "shelf_time": 45, "max_gap": 15, "breakout": 50, "max_spread": 20}

    def on_trade(self, ctx, trade):
        ticker = trade.ticker
        book = ctx.book(ticker)
        if not book or book.mid is None or ticker in self.entered:
            return
        offset = book.mid - 500
        since, last = self.history.get(ticker, (ctx.now, ctx.now))
        if ctx.now - last > self.p.max_gap * NS:
            since = ctx.now
        if abs(offset) <= self.p.shelf_band:
            self.history[ticker] = (since, ctx.now)
        else:
            self.history.pop(ticker, None)
            if (ctx.now - since >= self.p.shelf_time * NS and abs(offset) >= self.p.breakout
                    and 90 <= ctx.seconds_left(ticker) <= 600):
                self.enter(ctx, ticker, book, Side.BUY if offset > 0 else Side.SELL)


class WeatherDepthPressure(ResearchEntry):
    params = {"depth_ratio": 4, "persistence": 60, "max_spread": 20}

    def on_timer(self, ctx):
        for market in ctx.active_markets():
            ticker = market.ticker
            book = ctx.book(ticker)
            if not book or book.mid is None or ticker in self.entered or not 1800 <= ctx.seconds_left(ticker) <= 21600:
                self.history.pop(ticker, None)
                continue
            bid, ask = book.bid_qty(book.best_bid), book.ask_qty(book.best_ask)
            side = None
            if book.best_ask - book.best_bid <= self.p.max_spread:
                if bid >= self.p.depth_ratio * ask > 0:
                    side = Side.BUY
                elif ask >= self.p.depth_ratio * bid > 0:
                    side = Side.SELL
            if side is None:
                self.history.pop(ticker, None)
            elif ticker not in self.history or self.history[ticker][0] != side:
                self.history[ticker] = (side, ctx.now)
            elif ctx.now - self.history[ticker][1] >= self.p.persistence * NS:
                self.enter(ctx, ticker, book, side)


class WeatherSpreadDiscovery(ResearchEntry):
    params = {"uncertain_spread": 60, "max_spread": 20, "move": 60, "max_age": 120}

    def on_timer(self, ctx):
        for market in ctx.active_markets():
            ticker = market.ticker
            book = ctx.book(ticker)
            if not book or book.mid is None or ticker in self.entered or not 1800 <= ctx.seconds_left(ticker) <= 21600:
                continue
            spread = book.best_ask - book.best_bid
            if spread >= self.p.uncertain_spread:
                self.history[ticker] = (ctx.now, book.mid)
            elif spread <= self.p.max_spread and (anchor := self.history.pop(ticker, None)) is not None:
                moved = book.mid - anchor[1]
                if ctx.now - anchor[0] <= self.p.max_age * NS and abs(moved) >= self.p.move:
                    self.enter(ctx, ticker, book, Side.BUY if moved > 0 else Side.SELL)


class WeatherLadderMass(ResearchEntry):
    params = {"edge": 40, "max_spread": 20}

    def on_timer(self, ctx):
        events = {}
        for market in ctx.active_markets():
            if (event := market.raw.get("event_ticker")) and 1800 <= ctx.seconds_left(market.ticker) <= 21600:
                events.setdefault(event, []).append(market)
        for markets in events.values():
            self.evaluate(ctx, markets)

    def evaluate(self, ctx, markets):
        bounds = []
        books = {}
        for market in markets:
            raw = market.raw
            kind, lo, hi = raw.get("strike_type"), raw.get("floor_strike"), raw.get("cap_strike")
            if kind == "less" and hi is not None:
                bounds.append((float("-inf"), hi - 1))
            elif kind == "greater" and lo is not None:
                bounds.append((lo + 1, float("inf")))
            elif kind == "between" and lo is not None and hi is not None and lo <= hi:
                bounds.append((lo, hi))
            else:
                return
            book = ctx.book(market.ticker)
            if not book or book.mid is None or book.best_ask - book.best_bid > self.p.max_spread:
                return
            books[market.ticker] = book
        bounds.sort()
        if (bounds[0][0] != float("-inf") or bounds[-1][1] != float("inf")
                or any(hi + 1 != lo for (_, hi), (lo, _) in zip(bounds, bounds[1:]))):
            return
        if self.entered.intersection(books):
            return
        mass = sum(b.mid for b in books.values())
        if mass <= 0:
            return
        edges = []
        for ticker, book in books.items():
            fair = 1000 * book.mid / mass
            if 100 <= book.best_ask <= 900:
                edges.append((fair - book.best_ask, ticker, Side.BUY))
            if 100 <= book.best_bid <= 900:
                edges.append((book.best_bid - fair, ticker, Side.SELL))
        if edges:
            edge, ticker, side = max(edges, key=lambda x: (x[0], x[1]))
            if edge >= self.p.edge:
                self.enter(ctx, ticker, books[ticker], side)
