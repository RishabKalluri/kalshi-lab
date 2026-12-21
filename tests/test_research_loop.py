import io
import json
import time
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from kalshi_lab import jobs, research_loop as loop, research_screen as screen, strategy_dir as sd, validate
from kalshi_lab.backtest import load_strategy
from kalshi_lab.core.book import Book
from kalshi_lab.core.types import BookSnapshot, MarketInfo, Side, Trade
from kalshi_lab.data import backfill
from kalshi_lab.engine import Engine
from kalshi_lab.sim.exchange import SimExchange
from kalshi_lab.strategy import NS


@pytest.fixture
def repo(tmp_path, monkeypatch):
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    monkeypatch.setattr(sd, "STRATEGIES", strategies)
    monkeypatch.setattr(sd, "LEDGER", tmp_path / "ledger")
    monkeypatch.setattr(sd, "GRANTS", strategies / "_budgets.json")
    monkeypatch.setattr(jobs, "ROOT", tmp_path)
    monkeypatch.setattr(jobs, "Q", tmp_path / "results" / "_jobs")
    monkeypatch.setattr(validate, "BACKFILL", tmp_path / "backfill")
    return tmp_path


def market_file(root, source, series, day, ticker="market"):
    folder = root / "backfill" / source / series / str(day)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{ticker}.jsonl.zst").touch()


def test_development_screen_excludes_lockbox_and_matches_books(repo):
    cutoff = date(2026, 11, 1)
    for age in range(-2, 5):
        day = cutoff - timedelta(days=age)
        for series in ("X", "Y"):
            market_file(repo, "kalshi", series, day)
            market_file(repo, "books", series, day, "unmatched" if age == 1 else "market")
    start, end = screen.screen_window(["X", "Y"], "books", cutoff)
    assert (start.date(), end.date()) == (cutoff - timedelta(days=4), cutoff - timedelta(days=1))
    assert screen.screen_window(["X", "Y"], "backfill", cutoff)[1].date() == cutoff


def test_proxy_uses_rounded_fees_for_yes_and_no(repo):
    (repo / "markets.csv").write_text("ticker,result\nKXSOL15M-X,yes\nKXSOL15M-Y,no\n")
    (repo / "orders.csv").write_text(
        "ticker,tif,side,price,qty\nKXSOL15M-X,ioc,buy,500,1\nKXSOL15M-Y,ioc,sell,600,1\n"
        "KXSOL15M-X,post,buy,500,10\n"
    )
    assert screen.quote_proxy(repo) == {"contracts": 2.0, "fees": 0.04, "pnl": 1.06}


def test_development_screen_refuses_to_launch_on_research_server(repo, monkeypatch):
    cutoff = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(validate, "LOCKBOX_START", cutoff)
    monkeypatch.setenv("KALSHI_SITE", "research")
    for i in range(1, 4):
        market_file(repo, "kalshi", "KXSOL15M", cutoff.date() - timedelta(days=i))

    def replay(*args, **kwargs):
        pytest.fail("research server must not launch an unsandboxed replay")

    monkeypatch.setattr(screen.subprocess, "run", replay)
    result = screen.screen(loop.TEMPLATE, {"series": ["KXSOL15M"], "class": "CryptoFlowExhaustion"}, repo,
                           time.monotonic() + 30)
    assert result == {"status": "blocked", "reason": "unsandboxed development screens cannot run on the research server"}


def test_quote_proxy_is_calibrated_with_both_engine_latencies(repo, monkeypatch):
    monkeypatch.delenv("KALSHI_SITE", raising=False)
    cutoff = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(validate, "LOCKBOX_START", cutoff)
    for i in range(1, 4):
        market_file(repo, "kalshi", "KXSOL15M", cutoff.date() - timedelta(days=i))
    latencies = []

    def replay(cmd, **kwargs):
        out = repo / cmd[cmd.index("--out") + 1]
        ms = cmd[cmd.index("--latency-ms") + 1]
        latencies.append(ms)
        out.mkdir()
        (out / "summary.json").write_text(json.dumps(dict(markets_traded=10, pnl=0.2 if ms == "150" else -0.1,
                                                         contracts=1, fees=0.02, orders=2, orders_filled=1)))
        (out / "markets.csv").write_text("ticker,result\nKXSOL15M-X,yes\n")
        (out / "orders.csv").write_text("ticker,tif,side,price,qty\nKXSOL15M-X,ioc,buy,500,1\n")
        (out / "fills.csv").write_text("side,price,qty\nbuy,500,1\n")
        return type("Process", (), {"returncode": 0})()

    monkeypatch.setattr(screen.subprocess, "run", replay)
    result = screen.screen(loop.TEMPLATE, {"series": ["KXSOL15M"], "class": "CryptoFlowExhaustion"}, repo,
                           time.monotonic() + 30)
    assert latencies == ["150", "300"]
    assert result["status"] == "rejected"
    assert result["150"]["fill_rate"] == 0.5
    assert result["150"]["mean_entry_mills"] == 500
    assert result["proxy_pnl_error"] == 0.28


def test_dry_run_and_registry_drop_duplicate_generated_family(repo, monkeypatch, capsys):
    first = loop.ideas()[0]
    monkeypatch.setattr(loop, "ideas", lambda: [first, dict(first, slug="clone")])
    monkeypatch.setattr(loop, "STATE", repo / "state")
    loop.main(["--dry-run", "--lockbox"])
    output = capsys.readouterr().out
    assert "crypto-flow-exhaustion" in output and "clone" not in output
    assert "New lockbox passes: 0 strategies in 0 families." in output
    assert not loop.STATE.exists() and not jobs.Q.exists()


def test_expanded_families_prepare_without_changing_original_strategy_bytes(repo, monkeypatch):
    monkeypatch.setattr(sd, "ROOT", repo)
    monkeypatch.chdir(repo)
    path = repo / "registry.json"
    existing = dict(loop.ideas()[0], kind="generated", status="screen_passed")
    previous = loop.prepare(existing)
    loop._write_json(path, {"version": 1, "candidates": {existing["slug"]: existing}, "dispatches": []})
    state = loop.load_state(path)
    generated = [c for c in state["candidates"].values() if c["kind"] == "generated"]
    assert len(generated) == len({c["family"] for c in generated}) == 10
    assert len({c["class"] for c in generated}) == 10
    for candidate in generated:
        cfg = loop.prepare(candidate)
        assert candidate["hypothesis"] == sd.load_config(sd.STRATEGIES / candidate["slug"])["hypothesis"]
        assert bool(cfg.get("needs_spot")) == bool(candidate.get("needs_spot"))
        assert load_strategy(candidate["slug"]).__name__ == candidate["class"]
    assert loop.settings(sd.STRATEGIES / existing["slug"]) == previous
    assert (sd.STRATEGIES / existing["slug"] / "strategy.py").read_bytes() == loop.TEMPLATE.read_bytes()
    assert not jobs.Q.exists()


def test_spot_screen_uses_latest_window_with_required_streams(repo):
    cutoff = date(2026, 11, 1)
    series = "KXSOL15M"
    for i in range(1, 5):
        day = cutoff - timedelta(days=i)
        market_file(repo, "kalshi", series, day)
        if i != 1:
            folder = repo / "backfill" / "spot" / "binance_solusdt"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{day}.jsonl.zst").touch()
    assert screen.screen_window([series], "backfill", cutoff)[1].date() == cutoff
    assert screen.screen_window([series], "backfill", cutoff, needs_spot=True)[1].date() == cutoff - timedelta(days=1)


@pytest.mark.parametrize(("name", "series", "pxs", "mid", "side"), [
    ("AltSpotWhipsaw", "KXSOL15M", [100, 99.65, 99.88], 400, Side.BUY),
    ("AltStrikeChurn", "KXSOL15M", [100.03, 99.97] * 4, 780, Side.SELL),
    ("BenchmarkDispersion", "KXBTC15M", [100, 101], 650, Side.SELL),
    ("GoldFixCross", "KXGOLD15M", [98, 101.5], 450, Side.BUY),
])
def test_expanded_spot_hypotheses_use_distinct_signals(repo, monkeypatch, name, series, pxs, mid, side):
    monkeypatch.setattr(sd, "ROOT", repo)
    monkeypatch.chdir(repo)
    candidate = next(c for c in loop.ideas() if c["class"] == name)
    loop.prepare(candidate)
    strategy = load_strategy(candidate["slug"])()
    rows = list(enumerate(pxs))
    strategy.spot_history = {"KXETH15M": [(0, 100), (1, 100)]}
    book = Book("M")
    book.apply_snapshot(BookSnapshot(0, "M", {mid - 10: 10}, {990 - mid: 10}))
    market = MarketInfo(0, "M", series, 0, 900 * NS, 100)
    assert strategy.signal(market, rows, book) == side
    assert strategy.signal(market, [(t, 100) for t, _ in rows], book) is None


@pytest.mark.parametrize(("name", "books", "side"), [
    ("WeatherDepthPressure", [(2, 500, 10, 50, 5), (4, 500, 10, 50, 5), (64, 500, 10, 50, 5)], Side.BUY),
    ("WeatherSpreadDiscovery", [(2, 500, 30, 50, 50), (4, 570, 10, 50, 50)], Side.BUY),
])
def test_expanded_weather_single_market_signals(repo, monkeypatch, name, books, side):
    monkeypatch.setattr(sd, "ROOT", repo)
    monkeypatch.chdir(repo)
    candidate = next(c for c in loop.ideas() if c["class"] == name)
    loop.prepare(candidate)
    events = [MarketInfo(1, "W", "KXHIGHNY", 0, 5000 * NS, None)]
    events.extend(BookSnapshot(t * NS, "W", {mid - h: bid}, {1000 - mid - h: ask})
                  for t, mid, h, bid, ask in books)
    events.extend([BookSnapshot(68 * NS, "W", events[-1].yes_bids, events[-1].no_bids),
                   MarketInfo(5000 * NS, "W", "KXHIGHNY", 0, 5000 * NS, None, "yes")])
    result = Engine(load_strategy(candidate["slug"])(), events, SimExchange(), cash=1000).run()
    assert [f.side for f in result.fills] == [side]


def test_weather_depth_pressure_restarts_after_one_sided_book(repo, monkeypatch):
    monkeypatch.setattr(sd, "ROOT", repo)
    monkeypatch.chdir(repo)
    candidate = next(c for c in loop.ideas() if c["class"] == "WeatherDepthPressure")
    loop.prepare(candidate)
    events = [MarketInfo(1, "W", "KXHIGHNY", 0, 5000 * NS, None)]
    events.extend(BookSnapshot(t * NS, "W", {490: 50}, {490: 5} if t != 30 else {})
                  for t in (2, 4, 30, 65, 68, 120, 128))
    result = Engine(load_strategy(candidate["slug"])(), events, SimExchange(), cash=1000).run()
    assert [f.side for f in result.fills] == [Side.BUY]
    assert result.fills[0].ts >= 126 * NS


@pytest.mark.parametrize("complete", [True, False])
def test_weather_ladder_requires_exhaustive_nonoverlapping_brackets(repo, monkeypatch, complete):
    monkeypatch.setattr(sd, "ROOT", repo)
    monkeypatch.chdir(repo)
    candidate = next(c for c in loop.ideas() if c["class"] == "WeatherLadderMass")
    loop.prepare(candidate)
    brackets = [("L", "less", None, 60, 300), ("M", "between", 60, 61, 500), ("H", "greater", 61, None, 350)]
    events = []
    for ticker, kind, lo, hi, mid in brackets[:3 if complete else 2]:
        raw = {"event_ticker": "DAY", "strike_type": kind, "floor_strike": lo, "cap_strike": hi}
        events += [MarketInfo(1, ticker, "KXHIGHNY", 0, 5000 * NS, None, raw=raw),
                   BookSnapshot(2 * NS, ticker, {mid - 10: 50}, {990 - mid: 50})]
    events += [BookSnapshot(4 * NS, "M", {490: 50}, {490: 50}),
               BookSnapshot(6 * NS, "M", {490: 50}, {490: 50})]
    result = Engine(load_strategy(candidate["slug"])(), sorted(events, key=lambda e: e.ts), SimExchange(), cash=1000).run()
    assert [(f.ticker, f.side) for f in result.fills] == ([("M", Side.SELL)] if complete else [])


def test_even_money_breakout_requires_sustained_shelf(repo, monkeypatch):
    monkeypatch.setattr(sd, "ROOT", repo)
    monkeypatch.chdir(repo)
    candidate = next(c for c in loop.ideas() if c["class"] == "AltEvenMoneyShelf")
    loop.prepare(candidate)
    events = [MarketInfo(1, "C", "KXSOL15M", 0, 900 * NS, 100),
              BookSnapshot(300 * NS, "C", {490: 50}, {490: 50})]
    events += [Trade(t * NS, "C", 500, 10, Side.BUY) for t in (301, 312, 323, 334, 345)]
    events += [BookSnapshot(346 * NS, "C", {550: 50}, {430: 50}), Trade(347 * NS, "C", 570, 10, Side.BUY),
               BookSnapshot(349 * NS, "C", {550: 50}, {430: 50})]
    result = Engine(load_strategy(candidate["slug"])(), events, SimExchange(), cash=1000).run()
    assert [f.side for f in result.fills] == [Side.BUY]


def done(job, status="ok"):
    (jobs.Q / "queue" / f"{job}.json").rename(jobs.Q / "done" / f"{job}.json")
    (jobs.Q / "done" / f"{job}.json").write_text(json.dumps({"status": status}))


@pytest.mark.parametrize("status", ["registered", "screen_blocked", "screen_rejected"])
def test_research_controller_dispatches_without_screening(repo, monkeypatch, status):
    monkeypatch.setenv("KALSHI_SITE", "research")
    generated = dict(loop.ideas()[0], kind="generated", status=status)
    slug = generated["slug"]
    path = repo / "registry.json"
    state = {"version": 1, "candidates": {slug: generated}, "dispatches": []}

    def unexpected_screen(*args, **kwargs):
        pytest.fail("research controller must not call the off-host screen")

    monkeypatch.setattr(screen, "screen", unexpected_screen)
    assert loop.step(state, path, False, 12, datetime.now(timezone.utc), time.monotonic() + 30)
    assert generated["status"] == "queued"
    queued, = (jobs.Q / "queue").glob("*.json")
    job = json.loads(queued.read_text())
    assert job["strategy"] == slug
    assert job["stages"] == ["smoke", "quick", "full"]
    assert job["expected_strategy"] == loop.settings(sd.STRATEGIES / slug)


def test_spot_candidate_retries_when_planned_smoke_spot_coverage_arrives(repo, monkeypatch):
    monkeypatch.setenv("KALSHI_SITE", "research")
    cutoff = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(validate, "LOCKBOX_START", cutoff)
    monkeypatch.setattr(validate, "recorded_range", lambda series: None)
    idea = next(c for c in loop.ideas() if c["slug"] == "benchmark-dispersion")
    slug = idea["slug"]
    monkeypatch.setattr(loop, "seed_candidates", lambda: [dict(idea, kind="generated")])
    path = repo / "registry.json"
    state = loop.load_state(path)
    day = cutoff.date() - timedelta(days=1)
    for series in idea["series"]:
        market_file(repo, "kalshi", series, day)
    for stream in ("binance_btcusdt", "binance_ethusdt"):
        root = validate.BACKFILL / "spot" / stream
        root.mkdir(parents=True)
        (root / f"{day - timedelta(days=1)}.jsonl.zst").touch()
    (validate.BACKFILL / "spot" / "binance_btcusdt" / f"{day}.jsonl.zst").touch()

    assert not loop.step(state, path, False, 1, cutoff, time.monotonic() + 30)
    assert state["dispatches"] == [] and not jobs.Q.exists()
    state = loop.load_state(path)
    assert state["candidates"][slug]["status"] == "dev_blocked"
    assert state["candidates"][slug]["blocked"] == f"missing spot coverage for development smoke date {day}"

    (validate.BACKFILL / "spot" / "binance_ethusdt" / f"{day}.jsonl.zst").touch()
    assert loop.step(state, path, False, 1, cutoff, time.monotonic() + 30)
    candidate = state["candidates"][slug]
    assert candidate["status"] == "queued" and "blocked" not in candidate
    queued, = (jobs.Q / "queue").glob("*.json")
    assert json.loads(queued.read_text())["stages"] == ["smoke", "quick", "full"]


def test_resume_lockbox_requires_coverage_and_one_job_per_attempt(repo, monkeypatch, capsys):
    monkeypatch.setattr(loop, "seed_candidates", lambda: [dict(loop.ideas()[0], kind="generated")])
    monkeypatch.setattr(screen, "screen", lambda *a: {"status": "passed"})
    now = datetime(2026, 11, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(validate, "LOCKBOX_START", now.replace(day=1))
    monkeypatch.setattr(validate, "lockbox_start_for", lambda now: validate.LOCKBOX_START)
    path = repo / "registry.json"
    advance = lambda state, enabled, limit=3: loop.step(state, path, enabled, limit, now, time.monotonic() + 60)
    slug = loop.ideas()[0]["slug"]
    state = loop.load_state(path)
    assert advance(state, False)
    dev = state["candidates"][slug]["pending"]
    assert dev["stages"] == ["smoke", "quick", "full"]
    assert jobs._slug(jobs.Q / "queue" / f"{dev['id']}.json") == slug
    assert advance(loop.load_state(path), False)
    assert len(list((jobs.Q / "queue").glob("*.json"))) == 1
    cfg = loop.settings(sd.STRATEGIES / slug)
    sd.ledger_append(slug, {"stage": "full", "job": dev["id"], "verdict": "promising", "series": cfg["series"],
                            "code": cfg["code"], "code_v": sd.CODE_V, "params": cfg["params"]})
    done(dev["id"])
    assert not advance(state, True)
    assert "date folders" in state["candidates"][slug]["blocked"]
    for series in cfg["series"]:
        for d in range(1, 20):
            market_file(repo, "kalshi", series, now.replace(day=d).date())
    assert not advance(state, False)
    assert not advance(state, True, limit=1)
    assert advance(state, True)
    lockbox = state["candidates"][slug]["pending"]
    assert lockbox["stages"] == ["lockbox"]
    assert lockbox["expected_lockbox_start"] == validate.LOCKBOX_START.isoformat()
    sd.ledger_append(slug, {"stage": "lockbox", "job": lockbox["id"], "verdict": "strong pass",
                            "lockbox_start": lockbox["expected_lockbox_start"]})
    done(lockbox["id"])
    state = loop.load_state(path)
    assert not advance(state, True)
    assert len(state["dispatches"]) == 2
    loop.print_report(state)
    assert "New lockbox passes: 1 strategies in 1 families." in capsys.readouterr().out
    assert sd.load_config(sd.STRATEGIES / slug)["status"] == "developing"


def test_worker_rejects_frozen_job_after_period_roll(repo, monkeypatch):
    now = datetime(2026, 11, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(validate, "lockbox_start_for", lambda _: now.replace(day=1))
    log = io.StringIO()
    cmd, finish = jobs._sandboxed({"expected_lockbox_start": "2026-10-01T00:00:00+00:00"}, "lockbox", log)
    assert cmd is None and finish(0) == 5
    assert "period changed" in log.getvalue()


def test_read_verdict_after_worker_completes_job(repo, monkeypatch):
    slug = "late-finish"
    now = datetime(2026, 11, 21, tzinfo=timezone.utc)
    path = repo / "registry.json"
    candidate = dict(slug=slug, kind="generated", family=slug, status="queued")
    state = {"version": 1, "candidates": {slug: candidate}, "dispatches": []}
    loop.reserve(candidate, state, path, ["smoke", "quick", "full"], {"series": ["X"]}, now)
    original_location = loop.job_location

    def complete_as_checked(job):
        sd.ledger_append(slug, {"stage": "full", "job": job, "verdict": "promising"})
        done(job)
        return original_location(job)

    monkeypatch.setattr(loop, "job_location", complete_as_checked)
    assert not loop.step(state, path, False, 12, now, time.monotonic() + 30)
    assert candidate["status"] == "full_promising"
    assert candidate["last_job"]["verdicts"] == {"full": "promising"}


def test_lockbox_fit_datasets_rebuild_stale_and_missing_prelockbox_cache(repo, monkeypatch):
    cutoff = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(validate, "LOCKBOX_START", cutoff)
    monkeypatch.setattr(sd, "ROOT", repo)
    data = repo / "research" / "data"
    data.mkdir(parents=True)
    pd.DataFrame({"close": [cutoff - timedelta(days=8)]}).to_parquet(data / "SOL.parquet")
    rebuilt = []

    def build(cmd, **kwargs):
        ticker = cmd[-1]
        rebuilt.append(ticker)
        assert "--include-lockbox" not in cmd
        pd.DataFrame({"close": [cutoff - timedelta(days=1)]}).to_parquet(data / f"{ticker}.parquet")
        return type("Process", (), {"returncode": 0})()

    monkeypatch.setattr(loop.subprocess, "run", build)
    for _ in range(2):
        assert loop.prepare_fit_datasets("gbm-recent", ["SOL", "XRP"], time.monotonic() + 30) is None
    assert rebuilt == ["SOL", "XRP"]


def test_sparse_coverage_distinguishes_no_settlement_from_missing_backfill(repo, monkeypatch):
    cutoff = datetime(2026, 11, 1, tzinfo=timezone.utc)
    now = cutoff + timedelta(days=20)
    monkeypatch.setattr(validate, "LOCKBOX_START", cutoff)
    monkeypatch.setattr(validate, "lockbox_start_for", lambda now: cutoff)
    monkeypatch.setattr(validate, "recorded_range", lambda series: None)
    monkeypatch.setattr(backfill, "settled_markets", lambda *args: [])
    rest = type("Rest", (), {"get": lambda *args: {"trades_created_ts": "2026-10-01T00:00:00Z"}})()
    series = "KXTRUMPMENTION"
    config = {"series": [series], "source": "backfill"}
    market_file(repo, "kalshi", series, (cutoff + timedelta(days=9)).date())
    backfill.backfill_kalshi(rest, validate.BACKFILL, series, cutoff + timedelta(hours=2), now, strict=True)
    assert "2026-11-01" in loop.coverage(config, now)  # partial days are not certified
    backfill.backfill_kalshi(rest, validate.BACKFILL, series, cutoff, now, strict=True)
    assert loop.coverage(config, now) is None
    next((validate.BACKFILL / "kalshi" / series).glob("*/*.jsonl.zst")).unlink()
    assert "no settled markets" in loop.coverage(config, now)


def test_research_job_cannot_run_without_worker_sandbox(repo, monkeypatch):
    monkeypatch.setattr(jobs, "SANDBOX", False)
    spec = {"id": "test", "expected_strategy": {"code": "frozen"}, "stages": ["lockbox"]}
    jobs.publish_job(spec)
    running = jobs.Q / "running" / "test.json"
    (jobs.Q / "queue" / running.name).rename(running)
    jobs.run_job(running, None)
    result = json.loads((jobs.Q / "done" / running.name).read_text())
    assert result["status"] == "failed"
    assert "require the sandboxed research worker" in result["log_tail"]


def test_hypotheses_trade_only_after_a_reversal_in_engine():
    crypto = [
        MarketInfo(1, "C", "KXSOL15M", 0, 900 * NS, 100),
        BookSnapshot(2, "C", {480: 50}, {500: 50}),
        *(Trade(t * NS, "C", 480, 10, Side.SELL) for t in range(200, 205)),
        Trade(205 * NS, "C", 500, 10, Side.BUY),
        MarketInfo(900 * NS, "C", "KXSOL15M", 0, 900 * NS, 100, "yes"),
    ]
    weather = [
        MarketInfo(1, "W", "KXHIGHNY", 0, 5000 * NS, None),
        BookSnapshot(2, "W", {490: 50}, {490: 50}),
        BookSnapshot(2 * NS, "W", {490: 50}, {490: 50}),
        BookSnapshot(850 * NS, "W", {590: 50}, {390: 50}),
        BookSnapshot(950 * NS, "W", {580: 50}, {400: 50}),
        BookSnapshot(951 * NS, "W", {570: 50}, {410: 50}),
        BookSnapshot(954 * NS, "W", {570: 50}, {410: 50}),
        MarketInfo(5000 * NS, "W", "KXHIGHNY", 0, 5000 * NS, None, "no"),
    ]
    for name, events, side, earliest in (("CryptoFlowExhaustion", crypto, Side.BUY, 205),
                                         ("WeatherQuoteReversal", weather, Side.SELL, 951)):
        strategy = load_strategy(f"{loop.TEMPLATE}:{name}")()
        result = Engine(strategy, events, SimExchange(), cash=1000).run()
        assert [f.side for f in result.fills] == [side]
        assert result.fills[0].ts > earliest * NS


@pytest.mark.parametrize(("direction", "side"), [(1, Side.SELL), (-1, Side.BUY)])
def test_weather_reversal_does_not_reuse_extreme_after_crossing_baseline(direction, side):
    ticker = "W"

    def book(t, offset):
        mid = 500 + direction * offset
        return BookSnapshot(t * NS, ticker, {mid - 10: 50}, {990 - mid: 50})

    events = [
        MarketInfo(1, ticker, "KXHIGHNY", 0, 5000 * NS, None),
        book(2, 0), book(3, 0), book(850, 100), book(940, -10), book(950, 40), book(960, 15),
        book(970, 90), book(980, 60), book(983, 60),
        MarketInfo(5000 * NS, ticker, "KXHIGHNY", 0, 5000 * NS, None, "no"),
    ]
    strategy = load_strategy(f"{loop.TEMPLATE}:WeatherQuoteReversal")()
    result = Engine(strategy, events, SimExchange(), cash=1000).run()
    assert [f.side for f in result.fills] == [side]
    assert 980 * NS < result.fills[0].ts < 984 * NS


@pytest.mark.parametrize("recovered_mid", [560, 570])
def test_weather_reversal_retries_when_spread_recovers(recovered_mid):
    ticker = "W"

    def book(t, mid, half_spread=10):
        return BookSnapshot(t * NS, ticker, {mid - half_spread: 50}, {1000 - mid - half_spread: 50})

    events = [
        MarketInfo(1, ticker, "KXHIGHNY", 0, 5000 * NS, None),
        book(2, 500), book(3, 500), book(850, 600), book(950, 560, 20),
        book(960, recovered_mid), book(963, recovered_mid),
        MarketInfo(5000 * NS, ticker, "KXHIGHNY", 0, 5000 * NS, None, "no"),
    ]
    strategy = load_strategy(f"{loop.TEMPLATE}:WeatherQuoteReversal")()
    result = Engine(strategy, events, SimExchange(), cash=1000).run()
    assert [f.side for f in result.fills] == [Side.SELL]
    assert 960 * NS < result.fills[0].ts < 964 * NS
