"""Read-only snapshots for the trading overview."""

import csv
import json
import math
import re
import subprocess
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kalshi_lab.promote import evaluate_paper_to_live, evaluate_research_to_paper

RUN_NAME = re.compile(r"(paper|live)-(.+)-(\d{8}-\d{6})")
STALE_S = 15 * 60
RECORDERS = {
    "Crypto": "kalshi-recorder.service",
    "Altcoins": "kalshi-recorder-alts.service",
    "Sports": "kalshi-recorder-sports.service",
    "Weather": "kalshi-recorder-weather.service",
}


def read_object(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def number(value) -> int | float | None:
    return value if type(value) in (int, float) and math.isfinite(value) else None


@dataclass(frozen=True)
class Snapshot:
    path: Path
    saved_at: float
    summary: dict | None

    def status(self, now: float) -> str:
        if self.summary is None:
            return "Unreadable"
        if self.summary.get("end") != "(running)":
            return "Ended" if self.summary.get("end") else "Unknown"
        return "Reporting" if now - self.saved_at < STALE_S else "Stale"

    @property
    def equity(self) -> float | None:
        summary = self.summary or {}
        bankroll, change = map(number, (summary.get("bankroll"), summary.get("equity_change")))
        return bankroll + change if bankroll is not None and change is not None else None


def latest_runs(results: Path) -> dict[tuple[str, str], Snapshot]:
    selected = {}
    for prefix in ("paper", "live"):
        for path in sorted(results.glob(f"{prefix}-*/summary.json"), reverse=True):
            name = RUN_NAME.fullmatch(path.parent.name)
            if name is None:
                continue
            mode, slug, _ = name.groups()
            if (mode, slug) in selected:
                continue
            try:
                saved_at = path.stat().st_mtime
            except OSError:
                continue
            summary = read_object(path)
            if summary is not None and summary.get("mode") != mode:
                continue
            selected[mode, slug] = Snapshot(path.parent, saved_at, summary)
    return selected


def units() -> dict[str, str] | None:
    try:
        result = subprocess.run(
            ["systemctl", "list-units", "--all", "--type=service,timer", "--no-legend", "--plain", "kalshi-*"],
            capture_output=True, text=True, check=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {fields[0]: fields[2] for fields in (line.split(None, 4) for line in result.stdout.splitlines())
            if len(fields) >= 4}


def unit_status(states: dict[str, str] | None, unit: str) -> str:
    return "Unknown" if states is None else states.get(unit, "not loaded").capitalize()


def readiness(root: Path, slug: str) -> dict:
    research = evaluate_research_to_paper(slug, root)
    live = evaluate_paper_to_live(slug, root)
    verified = research.metrics.get("research_source") == "verified ledger"

    def status(gate):
        if not gate.passed:
            return "Blocked"
        return "Pass" if verified else "Unverified"

    reasons = research.reasons + [r for r in live.reasons if r != "research-to-paper gate did not pass"]
    if not verified:
        reasons.append("No verified ledger")
    return {"Research → paper": status(research), "Paper → live": status(live),
            "Gate blockers": "; ".join(dict.fromkeys(reasons)) or "—",
            "Gate fills": live.metrics.get("paper_fills"), "Parity gap (¢)": live.metrics.get("parity_diff_c")}


def fills_and_pnl(run: Path) -> tuple[list[dict] | None, list[dict] | None]:
    try:
        with (run / "fills.csv").open(newline="") as f:
            rows = csv.DictReader(f)
            fields = ("time", "ticker", "side", "price", "qty", "fee")
            if not set(fields).issubset(rows.fieldnames or ()):
                raise ValueError("incomplete fills header")
            fills = [{k: row[k] for k in fields} for row in reversed(deque(rows, maxlen=15))
                     if all(row[k] is not None for k in fields)]
    except (OSError, csv.Error, ValueError):
        fills = None
    try:
        with (run / "markets.csv").open(newline="") as f:
            pnl = []
            total = 0.0
            for row in csv.DictReader(f):
                if not int(row["fills"]):
                    continue
                total += float(row["pnl"])
                pnl.append({"Settled (UTC)": datetime.fromisoformat(row["settle_time"]), "Settled P&L ($)": total})
    except (OSError, csv.Error, KeyError, TypeError, ValueError):
        pnl = None
    return fills, pnl
