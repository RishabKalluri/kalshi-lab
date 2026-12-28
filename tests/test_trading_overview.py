import json
import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from kalshi_lab import strategy_dir
from kalshi_lab.dashboard import trading, trading_data

NOW = 1_800_000_000
SLUG = "candidate"
SPEC = f"strategies/{SLUG}/strategy.py"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    os.utime(path, (NOW, NOW))
    return path


@pytest.fixture
def snapshots(tmp_path):
    write_json(tmp_path / f"deploy/paper/{SLUG}.json", {"strategy": SPEC, "series": ["KXTEST"]})
    write_json(tmp_path / "deploy/paper/missing.json", {"strategy": "missing", "series": ["KXTEST"]})
    summary = dict(mode="paper", end="(running)", bankroll=100, equity_change=-4.50, pnl=5, fills=50,
                   contracts=100, fees=2, max_drawdown=5, open_positions={"MARKET": -2}, strategy=SPEC)
    write_json(tmp_path / f"results/paper-{SLUG}-20261201-010101/summary.json",
               {**summary, "end": "ended", "equity_change": 30, "fills": 20})
    write_json(tmp_path / f"results/paper-{SLUG}-20261201-010102/summary.json", summary)
    write_json(tmp_path / "results/live-old-20261201-010105/summary.json", {**summary, "mode": "live", "end": "ended"})
    write_json(tmp_path / "results/live-stale-20261201-010103/summary.json", {**summary, "mode": "live"})
    return tmp_path


def test_latest_runs_and_snapshot_status(snapshots):
    runs = trading_data.latest_runs(snapshots / "results")
    assert ("paper", "missing") not in runs
    paper = runs["paper", SLUG]
    assert paper.status(NOW) == "Reporting"
    assert paper.summary["pnl"] == 5
    assert paper.equity == 95.50
    assert paper.summary["fills"] == 50
    assert paper.summary["open_positions"] == {"MARKET": -2}
    assert runs["live", "old"].status(NOW) == "Ended"
    assert runs["live", "stale"].status(NOW + 900) == "Stale"
    path = snapshots / f"results/paper-{SLUG}-20261201-010104/summary.json"
    write_json(path, {})
    path.write_text("{")
    unreadable = trading_data.latest_runs(snapshots / "results")["paper", SLUG]
    assert unreadable.status(NOW) == "Unreadable"
    assert unreadable.equity is None


def test_detail_reads_only_latest_fills_and_accumulates_settled_pnl(snapshots):
    latest = trading_data.latest_runs(snapshots / "results")["paper", SLUG].path
    (latest / "fills.csv").write_text("time,ticker,side,price,qty,fee\n" +
                                      "".join(f"{i},MARKET,buy,0.65,2,0.1\n" for i in range(20)))
    (latest / "markets.csv").write_text(
        "settle_time,pnl,fills\n2026-12-01T02:00:00Z,2,1\n2026-12-01T03:00:00Z,100,0\n2026-12-01T04:00:00Z,-1,2\n"
    )
    fills, pnl = trading_data.fills_and_pnl(latest)
    assert [int(row["time"]) for row in fills] == list(range(19, 4, -1))
    assert [row["Settled P&L ($)"] for row in pnl] == [2, 1]
    assert trading_data.fills_and_pnl(latest / "missing") == (None, None)


def test_readiness_does_not_treat_unverified_pass_as_ready(snapshots, monkeypatch):
    folder = snapshots / "strategies" / SLUG
    record = {"stage": "lockbox", "verdict": "strong pass", "cards": {
        "POOLED": {"ci95_c": [1, 8]}, "lockbox-recorded": {"pnl": 5, "contracts": 100}}}
    write_json(folder / "results.json", {"runs": [record]})
    gate = trading_data.readiness(snapshots, SLUG)
    assert gate["Research → paper"] == gate["Paper → live"] == "Unverified"
    assert gate["Gate fills"] == 70
    assert gate["Gate blockers"] == "No verified ledger"
    monkeypatch.setattr(strategy_dir, "LEDGER", snapshots / "results" / "_ledger")
    verified = strategy_dir.ledger_append(SLUG, record)
    write_json(folder / "results.json", {"runs": [verified]})
    gate = trading_data.readiness(snapshots, SLUG)
    assert gate["Research → paper"] == gate["Paper → live"] == "Pass"
    assert gate["Gate blockers"] == "—"


def test_overview_displays_roster_missing_evidence_and_read_only_label(snapshots, monkeypatch):
    write_json(snapshots / "data/health.json", {"checked": NOW, "ok": True})

    def unit_fixtures():
        return {f"kalshi-paper@{SLUG}.service": "active", **dict.fromkeys(trading_data.RECORDERS.values(), "active")}

    monkeypatch.setattr(trading, "units", unit_fixtures)
    run = snapshots / "results/live-stale-20261201-010103/summary.json"
    os.utime(run, (NOW - 901, NOW - 901))
    monkeypatch.setattr(trading.time, "time", lambda: NOW)
    app = AppTest.from_string(
        "from pathlib import Path\nfrom kalshi_lab.dashboard.trading import page\n"
        f"page(Path({str(snapshots)!r}), Path({str(snapshots / 'data/raw')!r}))"
    ).run()
    assert not app.exception
    assert app.title[0].value == "Trading overview"
    assert "No live-mode strategy" in app.info[0].value
    paper_rows = app.dataframe[1].value.set_index("Strategy")
    assert paper_rows.loc[SLUG, "Service"] == "Active"
    assert paper_rows.loc["missing", "Snapshot"] == "Missing"
    assert "not authorization to trade" in " ".join(caption.value for caption in app.caption)
    app.selectbox[0].select(f"Paper · {SLUG}").run()
    assert not app.exception
    assert app.dataframe[2].value.to_dict("records") == [{"Market": "MARKET", "Net YES contracts": -2}]
    app.selectbox[1].select(SLUG).run()
    assert any("no lockbox run" in item.value for item in app.markdown)


@pytest.mark.parametrize(("weather_state", "expected"), [
    ("active", "OK"),
    ("failed", "Problems reported"),
    ("inactive", "Problems reported"),
])
def test_service_health_requires_listed_units_to_be_active(tmp_path, monkeypatch, weather_state, expected):
    write_json(tmp_path / "data/health.json", {"checked": NOW, "ok": True})
    states = dict.fromkeys([*trading_data.RECORDERS.values(), "kalshi-dashboard.service",
                            "kalshi-health.timer", "kalshi-s3.timer", "kalshi-nflpaper.timer"], "active")
    states["kalshi-recorder-weather.service"] = weather_state
    monkeypatch.setattr(trading, "units", lambda: states)
    monkeypatch.setattr(trading.time, "time", lambda: NOW)
    app = AppTest.from_string(
        "from pathlib import Path\nfrom kalshi_lab.dashboard.trading import page\n"
        f"page(Path({str(tmp_path)!r}), Path({str(tmp_path / 'data/raw')!r}))"
    ).run()
    assert not app.exception
    assert app.expander[0].label == f"Service health · {expected}"


def test_trading_overview_is_default_page():
    path = Path(trading.__file__).with_name("app.py")
    app = AppTest.from_file(path).run()
    assert not app.exception
    assert app.title[0].value == "Trading overview"
