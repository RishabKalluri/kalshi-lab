"""Generate, screen and queue research-only strategies on the research server."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pandas as pd

from . import jobs, research_screen, strategy_dir as sd, validate
from .data.backfill import SPARSE_SETTLEMENT_SERIES
from .recorder.config import spot_map

UTC = timezone.utc
SEEDS = sd.ROOT / "research" / "loop_seeds.json"
TEMPLATE = sd.ROOT / "research" / "loop_strategy.py"
BATCH_TEMPLATE = sd.ROOT / "research" / "loop_batch.py"
STATE = sd.ROOT / "results" / "research-loop"
PASS = {"pass", "strong pass"}
CRYPTO = ["KXSOL15M", "KXXRP15M", "KXDOGE15M"]
WEATHER = ["KXHIGHNY", "KXHIGHCHI", "KXHIGHLAX"]
DATASET_FITS = {"eth-volfav2", "gbm-recent"}
LOCKBOX_MIN_DAYS = 14


def ideas() -> list[dict]:
    first = [
        {"slug": "crypto-flow-exhaustion", "family": "kalshi-flow-exhaustion", "series": CRYPTO,
         "name": "Crypto Kalshi flow exhaustion", "class": "CryptoFlowExhaustion", "source": "backfill",
         "hypothesis": "A reversal after one-sided Kalshi taker flow predicts settlement in the opposite direction."},
        {"slug": "weather-quote-reversal", "family": "weather-quote-reversal",
         "series": WEATHER,
         "name": "Weather bracket quote reversal", "class": "WeatherQuoteReversal", "source": "books",
         "hypothesis": "Rapid weather bracket repricings overreact; a confirmed retracement predicts settlement edge."},
    ]
    batch = [
        ("alt-spot-whipsaw", "spot-shock-reversal", CRYPTO, "Alt spot shock reversal", "AltSpotWhipsaw", "backfill", True,
         "Transient exchange shocks can reverse before Kalshi odds shed their initial directional bias."),
        ("alt-strike-churn", "strike-crossing-churn", CRYPTO, "Alt strike crossing churn", "AltStrikeChurn", "backfill", True,
         "Repeated strike crossings indicate unsettled direction when traders price in an apparent favorite."),
        ("alt-even-money-shelf", "even-money-focal-point", CRYPTO, "Alt even-money shelf", "AltEvenMoneyShelf", "backfill", False,
         "An even-money focal point delays repricing; a break after sustained trading can reveal information."),
        ("benchmark-dispersion", "relative-benchmark-convergence", ["KXBTC15M", "KXETH15M"],
         "BTC/ETH dispersion fade", "BenchmarkDispersion", "backfill", True,
         "Temporary BTC/ETH relative dislocations mean-revert when a shared crypto factor dominates."),
        ("gold-fix-cross", "gold-oracle-crossing-lag", ["KXGOLD15M"], "Gold fix crossing lag", "GoldFixCross", "backfill", True,
         "Near the point settlement, a buffered exchange gold move across strike may precede contract repricing."),
        ("weather-depth-pressure", "weather-queue-pressure", WEATHER, "Weather depth pressure", "WeatherDepthPressure", "books", False,
         "Persistent one-sided displayed depth in weather brackets may reflect informed forecast demand."),
        ("weather-spread-discovery", "weather-spread-discovery", WEATHER,
         "Weather spread discovery", "WeatherSpreadDiscovery", "books", False,
         "After a wide uncertainty spread, a narrow quote at a shifted level can signal durable information."),
        ("weather-ladder-mass", "weather-bracket-normalization", WEATHER,
         "Weather ladder mass", "WeatherLadderMass", "books", False,
         "A complete ladder should allocate one unit of probability; isolated retail pricing can distort its mass."),
    ]
    return first + [dict(slug=slug, family=family, series=series, name=name, source=source,
                         hypothesis=hypothesis, batch=2, needs_spot=needs_spot, **{"class": cls})
                    for slug, family, series, name, cls, source, needs_spot, hypothesis in batch]


def family_key(slug: str) -> str:
    return min(sd.family(slug))


def seed_candidates() -> list[dict]:
    seed = json.loads(SEEDS.read_text())
    if seed["version"] != 1:
        raise ValueError("unsupported research seed manifest")
    legacy = [dict(entry, kind="legacy", family=family_key(entry["slug"])) for entry in seed["legacy"]]
    return legacy + [dict(idea, kind="generated") for idea in ideas()]


def _write_json(path: Path, obj: dict):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    temp.replace(path)


def load_state(path: Path) -> dict:
    state = json.loads(path.read_text()) if path.exists() else {"version": 1, "candidates": {}, "dispatches": []}
    if state["version"] != 1:
        raise ValueError("unsupported research registry")
    seen = {c["family"] for c in state["candidates"].values()}
    for candidate in seed_candidates():
        slug, family = candidate["slug"], candidate["family"]
        if slug in state["candidates"]:
            continue
        if candidate["kind"] == "generated":
            if family in seen or any(
                sd.load_config(folder).get("family") == family for folder in sd.all_folders() if folder.name != slug
            ):
                continue
        seen.add(family)
        state["candidates"][slug] = dict(candidate, status="registered")
    return state


def settings(folder: Path) -> dict:
    cfg = sd.load_config(folder)
    return {"series": cfg["series"], "params": cfg.get("params", []), "source": cfg.get("source", "backfill"),
            "class": cfg.get("class", ""), "code": sd.code_hash(folder),
            **({"needs_spot": True} if cfg.get("needs_spot") else {})}


def prepare(candidate: dict) -> dict:
    slug = candidate["slug"]
    folder = sd.STRATEGIES / slug
    if not folder.exists():
        folder.mkdir()
        folder.chmod(0o2775)
    strategy, config = folder / "strategy.py", folder / "config.json"
    code = TEMPLATE.read_bytes()
    if candidate.get("batch") == 2:
        code += BATCH_TEMPLATE.read_bytes()
    cfg = {k: candidate[k] for k in ("slug", "name", "class", "series", "source", "hypothesis", "family")}
    if candidate.get("needs_spot"):
        cfg["needs_spot"] = True
    cfg.update(status="developing", params=[], research_loop_version=1)
    if config.exists() or strategy.exists():
        if not config.exists() or not strategy.exists() or json.loads(config.read_text()) != cfg \
                or strategy.read_bytes() != code:
            raise ValueError(f"{slug}: existing strategy folder does not match the generated candidate")
    else:
        strategy.write_bytes(code)
        _write_json(config, cfg)
    return settings(folder)


def coverage(config: dict, now: datetime, needs_spot: bool = False) -> str | None:
    if validate.LOCKBOX_START != validate.lockbox_start_for(now):
        return "lockbox period changed; restart the controller"
    first = validate.LOCKBOX_START.date()
    last = now.date() - timedelta(days=2)
    required = {first + timedelta(days=i) for i in range((last - first).days + 1)}
    if len(required) < LOCKBOX_MIN_DAYS:
        return f"fewer than {LOCKBOX_MIN_DAYS} elapsed lockbox days"
    for series in config["series"]:
        available = research_screen.source_days(series, config["source"], first, last)
        if config["source"] == "backfill" and series in SPARSE_SETTLEMENT_SERIES:
            covered = validate.BACKFILL / "coverage" / "kalshi" / series
            confirmed = available | {d for d in required if (covered / d.isoformat()).is_file()}
            if missing := required - confirmed:
                return f"{series}: strict backfill coverage missing for sparse settlement date {min(missing)}"
            windows = validate.plan("lockbox", [series])
            if not any(r["source"] == "backfill" and r["start"].date() <= day < r["end"].date()
                       for day in available for r in windows):
                return f"{series}: no settled markets in a replayable lockbox window"
            continue
        if required - available:
            return (f"{series} {config['source']}: {len(available)}/{len(required)} date folders "
                    f"through {last} (first missing {min(required - available)})")
        for spot in spot_map([series], backfill=True)[series] if needs_spot else ():
            folder = validate.BACKFILL / "spot" / spot
            if missing := {d for d in required if not (folder / f"{d}.jsonl.zst").is_file()}:
                return f"{spot}: missing spot dates, first {min(missing)}"
    return None


def latest_full(runs: list[dict]) -> dict | None:
    return next((r for r in reversed(runs) if r["stage"] == "full"), None)


def eligibility(candidate: dict, runs: list[dict], now: datetime) -> str | None:
    slug = candidate["slug"]
    folder = sd.STRATEGIES / slug
    if not folder.is_dir():
        return "strategy folder missing"
    if any(r["stage"] == "lockbox" for r in runs):
        return "already lockboxed (this loop never retests a slug)"
    full = latest_full(runs)
    if not full or full.get("verdict") != "promising":
        return "latest full test is not promising"
    config = settings(folder)
    if full.get("code") != sd.code_hash(folder, legacy=full.get("code_v") != sd.CODE_V):
        return "code changed after the promising full test"
    if full.get("series") != config["series"]:
        return "series changed after the promising full test"
    if full.get("params") and full["params"] != config["params"]:
        return "full-test parameters differ from the folder defaults"
    if candidate["kind"] == "legacy" and (config["params"] != candidate["params"] or config["source"] != "backfill"):
        return "legacy parameters or source changed since registration"
    if candidate.get("settings", config) != config:
        return "strategy configuration changed after it was frozen"
    return coverage(config, now, needs_spot=config.get("needs_spot")
                    or (candidate["kind"] == "legacy" and slug != "mention-sell"))


def prepare_fit_datasets(slug: str, series: list[str], deadline: float) -> str | None:
    if slug not in DATASET_FITS:
        return None
    research = sd.ROOT / "research"
    cutoff = pd.Timestamp(validate.LOCKBOX_START)

    def fresh(path: Path) -> bool:
        try:
            if not path.stat().st_mode & 0o004:
                return False
            close = pd.read_parquet(path, columns=["close"])["close"]
            return close.min() < cutoff and cutoff - pd.Timedelta(days=2) <= close.max() < cutoff
        except (OSError, ValueError, TypeError, KeyError):
            return False

    env = {k: v for k, v in os.environ.items() if k not in {"TAG", "HORIZONS"}}
    for ticker in series:
        dataset = research / "data" / f"{ticker}.parquet"
        if fresh(dataset):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return f"{ticker}: development dataset preparation exceeded the controller time limit"
        try:
            proc = subprocess.run([sys.executable, str(research / "build_dataset.py"), ticker], cwd=sd.ROOT,
                                  env=env, umask=0o002, capture_output=True, text=True, timeout=remaining)
        except subprocess.TimeoutExpired:
            return f"{ticker}: development dataset preparation timed out"
        if proc.returncode or not fresh(dataset):
            return f"{ticker}: development dataset missing, stale or not strictly pre-lockbox after rebuild"
    return None


def lockbox_blocker(candidate: dict, now: datetime, deadline: float) -> str | None:
    slug = candidate["slug"]
    reason = eligibility(candidate, sd.ledger_runs(slug), now)
    if reason:
        return reason
    return prepare_fit_datasets(slug, settings(sd.STRATEGIES / slug)["series"], deadline)


def job_location(job_id: str) -> Path | None:
    return next((p for stage in ("queue", "running", "done") if (p := jobs.Q / stage / f"{job_id}.json").exists()), None)


def reconcile(candidate: dict) -> bool:
    pending = candidate.get("pending")
    if not pending:
        return False
    location = job_location(pending["id"])
    if location is None or location.parent.name != "done":
        return True
    try:
        job = json.loads(location.read_text())
    except json.JSONDecodeError:
        return True
    records = [r for r in sd.ledger_runs(candidate["slug"]) if r.get("job") == pending["id"]]
    lockbox = pending["stages"] == ["lockbox"]
    candidate["last_job"] = {"id": pending["id"], "status": job["status"],
                             "verdicts": {r["stage"]: r["verdict"] for r in records}}
    del candidate["pending"]
    if lockbox:
        result = next((r for r in records if r["stage"] == "lockbox"), {})
        candidate["lockbox"] = {"job": pending["id"], "verdict": result.get("verdict"),
                                "period": result.get("lockbox_start"), "pooled": (result.get("cards") or {}).get("POOLED")}
        candidate["status"] = "lockbox_done" if result else "job_failed"
    else:
        full = latest_full(records)
        candidate["status"] = ("full_promising" if full and full["verdict"] == "promising" else
                               "not_promising" if full or job["status"] == "rejected at quick" else "job_failed")
    return False


def reserve(candidate: dict, state: dict, path: Path, stages: list[str], config: dict, now: datetime):
    slug = candidate["slug"]
    spec = {"id": f"{slug}-loop-{uuid4().hex[:12]}", "strategy": slug, "series": config["series"], "params": [],
            "stages": stages, "note": "autonomous research loop", "created": now.isoformat(), "status": "queued",
            "agent_run": "", "expected_strategy": config}
    if stages == ["lockbox"]:
        spec["expected_lockbox_start"] = validate.LOCKBOX_START.isoformat()
    candidate["settings"] = config
    candidate["pending"] = spec
    candidate["status"] = "queued"
    state["dispatches"].append({"id": spec["id"], "at": now.isoformat()})
    _write_json(path, state)
    jobs.publish_job(spec)


def smoke_spot_blocker(config: dict) -> str | None:
    if not config.get("needs_spot"):
        return None
    series = config["series"]
    runs = validate.plan("smoke", series, source=config["source"])
    if not runs:
        return "no development smoke window for checking spot coverage"
    for run in runs:
        first = run["start"].date()
        last = (run["end"] - timedelta(microseconds=1)).date()
        days = {first + timedelta(days=i) for i in range((last - first).days + 1)}
        if missing := days - research_screen.spot_covered_days(series, days):
            return f"missing spot coverage for development smoke date {min(missing)}"
    return None


def step(state: dict, path: Path, allow_lockbox: bool, monthly_jobs: int, now: datetime, deadline: float) -> bool:
    """Advance one job; return whether a worker job needs to be observed."""
    candidates = list(state["candidates"].values())
    for candidate in candidates:
        slug = candidate["slug"]
        if not sd.ledger_ok(slug):
            raise ValueError(f"{slug}: ledger hash check failed")
        if reconcile(candidate):
            spec = candidate["pending"]
            if job_location(spec["id"]) is None:
                if spec["stages"] == ["lockbox"]:
                    if not allow_lockbox:
                        return False
                    reason = lockbox_blocker(candidate, now, deadline)
                    if reason or spec["expected_lockbox_start"] != validate.LOCKBOX_START.isoformat():
                        candidate.update(status="registered" if candidate["kind"] == "legacy" else "full_promising",
                                         blocked=reason or "lockbox period changed")
                        del candidate["pending"]
                        _write_json(path, state)
                        return False
                elif settings(sd.STRATEGIES / slug) != candidate["settings"]:
                    candidate.update(status="job_failed", blocked="configuration changed before submission")
                    del candidate["pending"]
                    continue
                jobs.publish_job(spec)
            return True
    _write_json(path, state)
    reserved = sum(d["at"][:7] == now.isoformat()[:7] for d in state["dispatches"])
    if reserved >= monthly_jobs:
        return False
    candidates.sort(key=lambda c: (c["kind"] != "legacy", c["slug"]))
    for c in candidates:
        slug = c["slug"]
        if time.monotonic() >= deadline:
            break
        if (c["kind"] == "legacy" and c["status"] == "registered") or c["status"] == "full_promising":
            if allow_lockbox:
                reason = lockbox_blocker(c, now, deadline)
                if reason:
                    c["blocked"] = reason
                else:
                    c.pop("blocked", None)
                    reserve(c, state, path, ["lockbox"], settings(sd.STRATEGIES / slug), now)
                    return True
        elif c["kind"] == "generated" and c["status"] in {
            "registered", "screen_blocked", "screen_passed", "screen_rejected", "dev_blocked",
        }:
            config = prepare(c)
            if c.get("settings", config) != config:
                c.update(status="job_failed", blocked="configuration changed after screening")
                continue
            if reason := smoke_spot_blocker(config):
                c.update(status="dev_blocked", blocked=reason)
                continue
            c.pop("blocked", None)
            reserve(c, state, path, ["smoke", "quick", "full"], config, now)
            return True
    _write_json(path, state)
    return False


def print_report(state: dict):
    candidates = list(state["candidates"].values())
    for c in sorted(candidates, key=lambda c: c["slug"]):
        box = c.get("lockbox") or {}
        reason = c.get("blocked") or (c.get("screen") or {}).get("reason")
        print(f"{c['slug']} [{c['family']}]: {box.get('verdict') or c['status']}"
              + (f" — {reason}" if reason else ""))
    passed = [c for c in candidates if (c.get("lockbox") or {}).get("verdict") in PASS]
    print(f"New lockbox passes: {len(passed)} strategies in {len({c['family'] for c in passed})} families.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kalshi-lab research-loop", description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show the registry without writing or submitting anything")
    parser.add_argument("--lockbox", action="store_true", help="enable lockbox dispatch when coverage and gates pass")
    parser.add_argument("--hours", type=float, default=1, help="controller time limit (does not cancel queued jobs)")
    parser.add_argument("--monthly-jobs", type=int, default=12, help="maximum pipeline jobs reserved per UTC month")
    args = parser.parse_args(argv)
    if not 0 < args.hours <= 24 or not 1 <= args.monthly_jobs <= 12:
        parser.error("hours must be in (0, 24]; monthly jobs must be in [1, 12]")
    registry = STATE / "registry.json"
    if args.dry_run:
        print_report(load_state(registry))
        return
    if os.environ.get("KALSHI_SITE") != "research":
        parser.error("execution requires the research server")
    if os.environ.get("KALSHI_LOCKBOX_START") or os.environ.get("KALSHI_LOCKBOX_UNSEAL"):
        parser.error("lockbox overrides are not supported by the research loop")
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "registry.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("a research loop already holds this registry")
        state = load_state(registry)
        deadline = time.monotonic() + args.hours * 3600
        while time.monotonic() < deadline and step(state, registry, args.lockbox, args.monthly_jobs,
                                                  datetime.now(UTC), deadline):
            time.sleep(max(0, min(15, deadline - time.monotonic())))
        print_report(state)
