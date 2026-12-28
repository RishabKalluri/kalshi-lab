from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kalshi_lab.backtest import load_strategy
from kalshi_lab.core.types import TIF, MarketInfo, Order, Side
from kalshi_lab.strategy import NS


@pytest.fixture(params=[("sol-late-maker", "KXSOL15M"), ("btc-late-maker", "KXBTC15M"),
                        ("eth-late-maker", "KXETH15M")])
def maker(request):
    slug, series = request.param
    cls = load_strategy(slug)
    assert cls.series == series
    market = MarketInfo(0, f"{series}-TEST", series, 0, 900 * NS, 100.0)
    ctx = Mock(spot_history=None, now=600 * NS)
    ctx.active_markets.return_value = [market]
    ctx.position.return_value = 0
    ctx.spot.return_value = 101.0
    ctx.book.return_value = SimpleNamespace(best_bid=800, best_ask=860)
    ctx.size.return_value = 5
    strategy = cls()
    strategy.on_start(ctx)
    strategy.anchor[market.ticker] = 100.0
    strategy.mean, strategy.variance = 101.0, 0.001
    strategy.last = (599, 101.0)
    return strategy, market, ctx


def test_posts_once_and_cancels_on_spread_loss(maker):
    strategy, market, ctx = maker
    order = Order(1, market.ticker, Side.BUY, 810, 5, TIF.POST, ctx.now)
    ctx.buy.return_value = order
    strategy.on_timer(ctx)
    ctx.buy.assert_called_once_with(market.ticker, 810, 5, tif=TIF.POST, tag="late-passive")
    ctx.now += NS
    ctx.book.return_value.best_ask = 820
    strategy.on_timer(ctx)
    ctx.cancel.assert_called_once_with(order)
    assert ctx.buy.call_count == 1


def test_no_quote_if_stale_or_spot_does_not_agree(maker):
    strategy, market, ctx = maker
    assert strategy._signal(ctx, market, 600, None) is None
    assert strategy._signal(ctx, market, 600, 99.0) is None
    ctx.book.return_value = SimpleNamespace(best_bid=140, best_ask=200)
    strategy.mean = 99.0
    side, price, prob = strategy._signal(ctx, market, 600, 99.0)
    assert (side, price) == (Side.SELL, 190)
    assert prob < 0.5


@pytest.mark.parametrize("spot", [99.0, 101.0])
def test_no_quote_below_cost_floor(maker, spot):
    strategy, market, ctx = maker
    strategy.mean = spot
    if spot < 100:
        ctx.book.return_value = SimpleNamespace(best_bid=240, best_ask=300)
    else:
        ctx.book.return_value = SimpleNamespace(best_bid=700, best_ask=760)
    assert strategy._signal(ctx, market, 600, spot) is None
