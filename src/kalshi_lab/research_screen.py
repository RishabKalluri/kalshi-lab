"""Development-only screens for the research loop's fixed IOC candidates."""

import csv
import json
import os
import subprocess
import sys
import time as clock
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from . import strategy_dir, validate
from .core.fees import SeriesFees
from .recorder.config import spot_map


def source_days(series: str, source: str, first: date, last: date) -> set[date]:
    """Inspect file names, not contents; book replay also needs trades and settlement."""
    days = set()
    for path in (validate.BACKFILL / "kalshi" / series).glob("????-??-??"):
        try:
            day = date.fromisoformat(path.name)
        except ValueError:
            continue
        if not first <= day <= last:
            continue
        books = validate.BACKFILL / "books" / series / path.name
        if any(source != "books" or (books / f.name).is_file() for f in path.glob("*.jsonl.zst")):
            days.add(day)
    return days


def spot_covered_days(series: list[str], days: set[date]) -> set[date]:
    streams = spot_map(series, backfill=True)
    if not all(streams.values()):
        return set()
    root = validate.BACKFILL / "spot"
    return {day for day in days if all((root / stream / f"{day}.jsonl.zst").is_file()
                                       for names in streams.values() for stream in names)}


def screen_window(series: list[str], source: str, cutoff: date, needs_spot: bool = False):
    last = cutoff - timedelta(days=1)
    shared = set.intersection(*(source_days(s, source, last - timedelta(days=89), last) for s in series))
    if needs_spot:
        shared = spot_covered_days(series, shared)
    for day in sorted(shared, reverse=True):
        start = day - timedelta(days=2)
        if {start, start + timedelta(days=1)} <= shared:
            return (datetime.combine(start, time.min, timezone.utc),
                    datetime.combine(day + timedelta(days=1), time.min, timezone.utc))
    return None


def quote_proxy(out: Path) -> dict:
    """Assume IOC attempts in settled markets fill at their submitted limit, then charge real taker fees."""
    with (out / "markets.csv").open() as fh:
        results = {r["ticker"]: r["result"] for r in csv.DictReader(fh) if r["result"] in ("yes", "no")}
    fee_for = SeriesFees()
    gross = fees = contracts = 0.0
    with (out / "orders.csv").open() as fh:
        for order in csv.DictReader(fh):
            ticker = order["ticker"]
            if order["tif"] != "ioc" or ticker not in results:
                continue
            qty, price = float(order["qty"]), int(order["price"])
            buy = order["side"] == "buy"
            risk_price = price if buy else 1000 - price
            gross += qty * ((buy == (results[ticker] == "yes")) - risk_price / 1000)
            fees += fee_for(risk_price, qty, False, ticker)
            contracts += qty
    return {"contracts": round(contracts, 2), "fees": round(fees, 2), "pnl": round(gross - fees, 2)}


def summarize_replay(out: Path) -> dict:
    summary = json.loads((out / "summary.json").read_text())
    prices = qty = 0.0
    with (out / "fills.csv").open() as fh:
        for fill in csv.DictReader(fh):
            size, price = float(fill["qty"]), int(fill["price"])
            prices += size * (price if fill["side"] == "buy" else 1000 - price)
            qty += size
    return {**{k: summary[k] for k in ("markets_traded", "pnl", "contracts", "fees")},
            "fill_rate": round(summary["orders_filled"] / summary["orders"], 4) if summary["orders"] else 0,
            "mean_entry_mills": round(prices / qty, 2) if qty else None}


def screen(template: Path, config: dict, scratch: Path, deadline: float) -> dict:
    """Compare the instant-touch estimate with actual engine execution on the same development window."""
    if os.environ.get("KALSHI_SITE") == "research":
        return {"status": "blocked", "reason": "unsandboxed development screens cannot run on the research server"}
    series, source = config["series"], config.get("source", "backfill")
    window = screen_window(series, source, validate.LOCKBOX_START.date(), needs_spot=config.get("needs_spot", False))
    if not window:
        reason = "no shared three-day development window"
        return {"status": "blocked", "reason": reason + (" with required spot data" if config.get("needs_spot") else "")}
    start, end = window
    report = {"window": [start.isoformat(), end.isoformat()], "source": source,
              "provisional_depth": sorted(set(series) & {"KXXRP15M", "KXDOGE15M"}) if source == "backfill" else []}
    with TemporaryDirectory(prefix="screen-", dir=scratch) as tmp:
        for ms in (150, 300):
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                return {"status": "blocked", "reason": "screen time budget exhausted"}
            out = Path(tmp) / str(ms)
            cmd = [sys.executable, "-m", "kalshi_lab", "backtest", f"{template}:{config['class']}",
                   "--series", *series, "--source", source,
                   "--start", start.isoformat(), "--end", end.isoformat(), "--out", str(out),
                   "--workers", "1", "--timeline-s", "0", "--latency-ms", str(ms)]
            for param in config.get("params", []):
                cmd.extend(("-p", param))
            try:
                proc = subprocess.run(cmd, cwd=strategy_dir.ROOT, capture_output=True, text=True,
                                      timeout=min(remaining, 600))
            except subprocess.TimeoutExpired:
                return {"status": "blocked", "reason": f"{ms} ms engine screen timed out"}
            if proc.returncode:
                return {"status": "blocked", "reason": f"{ms} ms engine screen failed: {proc.stderr[-1500:]}"}
            report[str(ms)] = summarize_replay(out)
            if ms == 150:
                report["quote_proxy"] = quote_proxy(out)
    normal, stressed = report["150"], report["300"]
    report["proxy_pnl_error"] = round(report["quote_proxy"]["pnl"] - normal["pnl"], 2)
    report["status"] = ("passed" if normal["markets_traded"] >= 10 and stressed["markets_traded"] >= 10
                        and normal["pnl"] > 0 and stressed["pnl"] > 0 else "rejected")
    return report
