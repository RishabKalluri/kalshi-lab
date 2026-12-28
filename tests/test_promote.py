import json

import pytest

from kalshi_lab import strategy_dir
from kalshi_lab.core.risk import RiskLimits
from kalshi_lab.core.types import TIF, BookSnapshot, MarketInfo, Timer
from kalshi_lab.engine import Engine
from kalshi_lab.live import exchange, run
from kalshi_lab.promote import (
    ROOT,
    canary_config,
    evaluate_paper_to_live,
    evaluate_research_to_paper,
    load_paper_metrics,
    main,
)
from kalshi_lab.sim.exchange import SimExchange
from kalshi_lab.strategy import Strategy
from kalshi_lab.strategy_dir import CODE_V, code_hash

SLUG = "candidate"
SPEC = f"strategies/{SLUG}/strategy.py"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def research(root, *, ci=(1, 8), verdict="strong pass", replay=5, standalone=False, fallback=False):
    folder = root / "strategies" / SLUG
    cards = {"lockbox-2026-09" if standalone else "POOLED": {"ci95_c": ci, "pnl": 5, "contracts": 100}}
    runs = []
    if replay is not None:
        card = {"pnl": replay, "contracts": 100}
        if fallback:
            runs.append({"stage": "full", "cards": {"recorded": card}})
        else:
            cards["lockbox-recorded"] = card
    runs.append({"stage": "lockbox", "verdict": verdict, "cards": cards})
    write_json(folder / "results.json", {"runs": runs})
    write_json(folder / "config.json", {"series": ["KXTEST"], "params": ["a=0"], "paper_params": ["a=1"]})


def paper(root, *, fills=50, contracts=100, pnl=4, fees=10, max_drawdown=3, slug=SLUG, start="010101"):
    write_json(root / f"paper-{slug}-20261101-{start}" / "summary.json",
               dict(mode="paper", fills=fills, contracts=contracts, pnl=pnl, fees=fees, max_drawdown=max_drawdown))


def write_official_research(root, monkeypatch):
    path = root / "strategies" / SLUG / "results.json"
    monkeypatch.setattr(strategy_dir, "LEDGER", root / "results" / "_ledger")
    runs = [strategy_dir.ledger_append(SLUG, r) for r in json.loads(path.read_text())["runs"]]
    write_json(path, {"runs": runs})
    return path, runs


@pytest.mark.parametrize("standalone,fallback", [(False, False), (True, True)])
def test_research_passes_with_positive_ci_and_replay(tmp_path, standalone, fallback):
    research(tmp_path, standalone=standalone, fallback=fallback)
    gate = evaluate_research_to_paper(SLUG, tmp_path)
    assert gate.passed
    assert gate.metrics["replay_pnl_per_contract_c"] == 5
    assert gate.metrics["replay_card"] == ("full/recorded" if fallback else "lockbox-recorded")


@pytest.mark.parametrize("ci,verdict,replay,reason", [
    ((-1, 4), "pass", 5, "positive 95% CI"),
    ((0, 4), "strong pass", 5, "positive 95% CI"),
    ((1, 4), "strong pass", None, "no recorded-book replay"),
    ((1, 4), "strong pass", -5, "recorded-book replay must have positive net PnL"),
])
def test_research_gate_blocks_insufficient_evidence(tmp_path, ci, verdict, replay, reason):
    research(tmp_path, ci=ci, verdict=verdict, replay=replay)
    gate = evaluate_research_to_paper(SLUG, tmp_path)
    assert not gate.passed
    assert any(reason in r for r in gate.reasons)


def test_uses_latest_records_and_does_not_substitute_for_negative_lockbox_replay(tmp_path):
    research(tmp_path, replay=-1)
    path = tmp_path / "strategies" / SLUG / "results.json"
    last = json.loads(path.read_text())["runs"][0]
    older = {**last, "cards": {**last["cards"], "lockbox-recorded": {"pnl": 5, "contracts": 100}}}
    write_json(path, {"runs": [{"stage": "full", "cards": {"recorded": {"pnl": 9, "contracts": 100}}}, older, last]})
    assert not evaluate_research_to_paper(SLUG, tmp_path).passed


def test_lockbox_is_stale_after_strategy_code_changes(tmp_path):
    research(tmp_path)
    folder = tmp_path / "strategies" / SLUG
    spec = folder / "strategy.py"
    spec.write_text("SIZE = 1\n")
    path = folder / "results.json"
    runs = json.loads(path.read_text())["runs"]
    runs[-1].update(code=code_hash(folder), code_v=CODE_V)
    write_json(path, {"runs": runs})
    assert evaluate_research_to_paper(SLUG, tmp_path).passed
    spec.write_text("SIZE = 2\n")
    gate = evaluate_research_to_paper(SLUG, tmp_path)
    assert not gate.passed
    assert "lockbox run is stale (code changed)" in gate.reasons


def test_full_replay_fallback_only_uses_code_compatible_runs(tmp_path):
    research(tmp_path, fallback=True)
    folder = tmp_path / "strategies" / SLUG
    path = folder / "results.json"
    full, lockbox = json.loads(path.read_text())["runs"]
    code = code_hash(folder)
    lockbox.update(code=code, code_v=CODE_V)
    full.update(code=code, code_v=CODE_V)
    different = {**full, "code": "different", "cards": {"recorded": {"pnl": 6, "contracts": 100}}}
    write_json(path, {"runs": [different, lockbox]})
    assert not evaluate_research_to_paper(SLUG, tmp_path).passed
    write_json(path, {"runs": [full, different, lockbox]})
    gate = evaluate_research_to_paper(SLUG, tmp_path)
    assert gate.passed and gate.metrics["replay_pnl_per_contract_c"] == 5


def test_paper_gate_passes_at_parity_boundary_and_aggregates_net_pnl(tmp_path):
    research(tmp_path)
    results = tmp_path / "snapshot"
    paper(results, fills=20, contracts=50, pnl=4, fees=5)
    paper(results, fills=30, contracts=50, pnl=4, fees=9, max_drawdown=1, start="020202")
    paper(results, fills=900, pnl=-300, slug=f"{SLUG}-variant")
    metrics = load_paper_metrics(SLUG, results)
    assert (metrics.fills, metrics.contracts, metrics.pnl, metrics.fees, metrics.max_drawdown) == (50, 100, 8, 14, 3)
    gate = evaluate_paper_to_live(SLUG, tmp_path, results)
    assert gate.passed
    assert gate.metrics["parity_diff_c"] == 3


@pytest.mark.parametrize("deployed", [False, True])
def test_paper_gate_ignores_fills_from_old_params_or_series(tmp_path, deployed):
    research(tmp_path)
    params, series = {"a": 1}, ["KXTEST"]
    if deployed:
        params, series = {"a": 2}, ["KXDEPLOYED"]
        write_json(tmp_path / "deploy" / "paper" / f"{SLUG}.json",
                   dict(strategy=SPEC, series=series, params=["a=2"]))
    results = tmp_path / "results"
    for start, fills, settings in [
        ("010101", 49, dict(series=series, params=params)),
        ("020202", 80, dict(series=series, params={"a": 0})),
        ("030303", 80, dict(series=["KXOLD"], params=params)),
    ]:
        paper(results, fills=fills, start=start)
        path = results / f"paper-{SLUG}-20261101-{start}" / "summary.json"
        write_json(path, {**json.loads(path.read_text()), **settings})

    gate = evaluate_paper_to_live(SLUG, tmp_path)
    assert not gate.passed
    assert gate.metrics["paper_fills"] == 49
    assert gate.metrics["paper_runs"] == 1


@pytest.mark.parametrize("fills,pnl,reason", [
    (49, 5, "at least 50 live-paper fills"),
    (50, -1, "live-paper net PnL must be positive"),
    (50, 8.01, "parity difference exceeds 3"),
])
def test_paper_gate_blocks_insufficient_or_divergent_paper(tmp_path, fills, pnl, reason):
    research(tmp_path)
    paper(tmp_path / "results", fills=fills, pnl=pnl)
    gate = evaluate_paper_to_live(SLUG, tmp_path)
    assert not gate.passed
    assert any(reason in r for r in gate.reasons)


def test_missing_and_malformed_evidence_fail_closed(tmp_path):
    gate = evaluate_paper_to_live(SLUG, tmp_path)
    assert not gate.passed
    assert "no live-paper summaries" in gate.reasons
    assert "research-to-paper gate did not pass" in gate.reasons
    write_json(tmp_path / "strategies" / SLUG / "results.json", {"runs": None})
    assert "cannot read research results" in evaluate_research_to_paper(SLUG, tmp_path).reasons[0]
    research(tmp_path)
    write_json(tmp_path / "results" / f"paper-{SLUG}-1" / "summary.json", {"fills": 70})
    gate = evaluate_paper_to_live(SLUG, tmp_path)
    assert not gate.passed
    assert "cannot read paper evidence" in gate.reasons[0]


def test_to_paper_stages_config_but_dry_run_does_not_write(tmp_path, capsys, monkeypatch):
    path = tmp_path / "deploy" / "paper" / f"{SLUG}.json"
    with pytest.raises(SystemExit, match="1"):
        main(["to-paper", SLUG], root=tmp_path)
    assert not path.exists()
    research(tmp_path)
    write_official_research(tmp_path, monkeypatch)
    main(["to-paper", SLUG, "--dry-run"], root=tmp_path)
    assert json.loads(capsys.readouterr().out)["params"] == ["a=1"]
    assert not path.exists()
    main(["to-paper", SLUG], root=tmp_path)
    assert json.loads(path.read_text())["strategy"] == SPEC
    assert "No trader started" in capsys.readouterr().out


def test_to_live_writes_only_disabled_canary_and_never_overwrites_review(tmp_path, capsys, monkeypatch):
    research(tmp_path)
    write_official_research(tmp_path, monkeypatch)
    path = tmp_path / "review" / "canary.json"
    argv = ["to-live", SLUG, "--out", str(path)]
    with pytest.raises(SystemExit, match="1"):
        main(argv, root=tmp_path)
    assert not path.exists()
    paper(tmp_path / "results")
    main(argv, root=tmp_path)
    config = json.loads(path.read_text())
    assert config == canary_config(SLUG, tmp_path)
    assert config["enabled"] is False and config["requires_confirm"] is True
    assert config["bankroll"] == 25 and config["sizing"] == "fixed:1"
    assert config["risk"]["max_order_qty"] == config["risk"]["max_position"] == 1
    assert config["risk"]["max_loss"] == config["risk"]["max_drawdown"] == 10
    out = capsys.readouterr().out
    assert f"kalshi-lab audit {SLUG}" in out and "kalshi-lab live --canary --dry-run" in out
    write_json(path, {"enabled": True})
    with pytest.raises(SystemExit, match="1"):
        main(argv, root=tmp_path)
    assert json.loads(path.read_text()) == {"enabled": True}


@pytest.mark.parametrize("extra_run", [False, True])
def test_research_rejects_unverified_replay_changes_or_extra_results(tmp_path, monkeypatch, extra_run):
    research(tmp_path)
    path, runs = write_official_research(tmp_path, monkeypatch)
    assert evaluate_research_to_paper(SLUG, tmp_path).passed
    unverified = {**runs[0], "cards": {**runs[0]["cards"], "lockbox-recorded": {"pnl": 10, "contracts": 100}}}
    write_json(path, {"runs": [*runs, unverified] if extra_run else [unverified]})
    gate = evaluate_research_to_paper(SLUG, tmp_path)
    assert not gate.passed
    assert "results.json does not match the official ledger" in gate.reasons
    assert gate.metrics["replay_pnl"] == 5


def test_research_rejects_broken_ledger_chain(tmp_path, monkeypatch):
    research(tmp_path)
    _, runs = write_official_research(tmp_path, monkeypatch)
    path = strategy_dir.LEDGER / f"{SLUG}.jsonl"
    path.write_text(json.dumps({**runs[0], "verdict": "pass"}) + "\n")
    gate = evaluate_research_to_paper(SLUG, tmp_path)
    assert not gate.passed
    assert "invalid ledger hash chain" in gate.reasons[0]


def test_missing_ledger_permits_unverified_status_but_not_promotion(tmp_path, capsys):
    research(tmp_path)
    paper(tmp_path / "results")
    main(["check", SLUG, "--json"], root=tmp_path)
    result = json.loads(capsys.readouterr().out)
    assert result["research_to_paper"]["passed"]
    assert "no local ledger" in result["research_to_paper"]["metrics"]["research_source"]
    for command in ("to-paper", "to-live"):
        with pytest.raises(SystemExit, match="1"):
            main([command, SLUG], root=tmp_path)
        assert "promotion requires verified research evidence" in capsys.readouterr().err
    assert not (tmp_path / "deploy").exists()


def test_status_reads_real_repo_configs(capsys):
    main(["status", "--json"])
    rows = {r["slug"]: r for r in json.loads(capsys.readouterr().out)}
    assert {p.stem for p in (ROOT / "deploy" / "paper").glob("*.json")} <= rows.keys()
    assert rows["wkend-rev"]["research_to_paper"]["metrics"]["lockbox_verdict"]
    assert rows["rain-maker"]["stage"] in {"research", "paper", "canary-ready"}


def test_drawdown_halts_at_threshold_on_book_event_and_cancels_orders():
    class HoldPosition(Strategy):
        def on_book(self, ctx, ticker, book):
            if not ctx.orders:
                ctx.buy(ticker, 500, 10, tif=TIF.IOC)
                self.resting = ctx.buy(ticker, 100, 1, tif=TIF.POST)
            elif book.best_bid == 510:
                assert ctx.halted
                assert ctx.buy(ticker, 100, 1) is None

    strat = HoldPosition()
    events = [
        MarketInfo(1, "M", "X", 0, 1000, None),
        BookSnapshot(2, "M", {480: 20}, {500: 20}),
        BookSnapshot(3, "M", {710: 20}, {270: 20}),
        BookSnapshot(4, "M", {510: 20}, {470: 20}),
        Timer(5),
    ]
    eng = Engine(strat, events, SimExchange(latency_ms=0), RiskLimits(max_drawdown=2), cash=25).run()
    assert eng.equity() > 25  # the drop from the peak, not a loss from starting cash
    assert eng.ctx.halted
    assert strat.resting.status == "cancelled"


def test_drawdown_ignores_book_update_when_a_held_position_loses_its_mid():
    class BuyOnce(Strategy):
        def on_book(self, ctx, ticker, book):
            if ticker == "M" and not ctx.orders:
                ctx.buy(ticker, 500, 10, tif=TIF.IOC)

    events = [
        MarketInfo(1, "M", "X", 0, 1000, None),
        BookSnapshot(2, "M", {480: 20}, {500: 20}),
        BookSnapshot(3, "M", {710: 20}, {270: 20}),
        BookSnapshot(4, "M", {710: 20}, {}),
        BookSnapshot(5, "OTHER", {710: 20}, {270: 20}),
    ]
    eng = Engine(BuyOnce(), events, SimExchange(latency_ms=0), RiskLimits(max_drawdown=2), cash=25).run()
    assert eng.ctx.position("M") == 10
    assert eng.ctx.books["M"].mid is None
    assert not eng.ctx.halted


def test_canary_live_requires_opt_in_and_caps_even_explicit_large_settings(monkeypatch):
    class DryRunOnly:
        def __init__(self, *, dry_run):
            assert dry_run is True

    class CaptureEngine:
        def __init__(self, *args, **kwargs):
            assert kwargs["cash"] == 25
            risk = kwargs["risk"]
            assert risk.max_position == risk.max_order_qty == 1
            assert risk.max_loss == risk.max_drawdown == 10
            assert risk.max_total_contracts == 25
            assert kwargs["sizer"].contracts == 1
            raise StopIteration

    monkeypatch.setattr(exchange, "KalshiExchange", DryRunOnly)
    monkeypatch.setattr(run, "LiveSource", lambda series: None)
    monkeypatch.setattr(run, "load_strategy", lambda name: Strategy)
    monkeypatch.setattr(run, "LiveEngine", CaptureEngine)
    with pytest.raises(SystemExit, match="pass --confirm"):
        run.live([SPEC, "--canary"])
    with pytest.raises(StopIteration):
        run.live([SPEC, "--canary", "--dry-run", "--bankroll", "1000", "--sizing", "fixed:99",
                  "--max-position", "25", "--max-order-qty", "10", "--max-loss", "100", "--max-drawdown", "50"])


def test_canary_gross_exposure_includes_other_markets_and_working_orders():
    eng = Engine(Strategy(), [], SimExchange(), RiskLimits(max_total_contracts=2))
    eng.portfolio.pos["held"] = -1
    assert eng.ctx.buy("working", 500, 1)
    assert eng.ctx.sell("new-market", 500, 1) is None
