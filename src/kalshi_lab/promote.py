"""Score promotion gates from research cards and live-paper summaries without starting a trader."""

import argparse
import json
import math
import re
import shlex
from dataclasses import asdict, dataclass
from pathlib import Path

from .backtest import parse_params
from .sizing import DEFAULT_SIZING
from .strategy_dir import CODE_V, ROOT, code_hash, load_results, read_verified_ledger

UNVERIFIED_RESULTS = "results.json (unverified: no local ledger)"


@dataclass(frozen=True)
class PromotionConfig:
    min_paper_fills: int = 50
    parity_band_c: float = 3.0
    canary_max_order_qty: int = 1
    canary_max_position: int = 1
    canary_bankroll: float = 25.0
    canary_max_loss: float = 10.0
    canary_max_drawdown: float = 10.0
    canary_sizing: str = "fixed:1"


@dataclass(frozen=True)
class GateResult:
    passed: bool
    reasons: list[str]
    metrics: dict


@dataclass(frozen=True)
class PaperMetrics:
    fills: int = 0
    contracts: float = 0.0
    pnl: float = 0.0
    fees: float = 0.0
    max_drawdown: float = 0.0
    runs: int = 0

    @property
    def pnl_per_contract_c(self) -> float | None:
        return 100 * self.pnl / self.contracts if self.contracts else None


def _folder(root: Path, slug: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        raise ValueError(f"invalid strategy slug: {slug!r}")
    return root / "strategies" / slug


def _latest(runs: list[dict], stage: str) -> dict:
    return next((r for r in reversed(runs) if r.get("stage") == stage), {})


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _ledger_path(root: Path, slug: str) -> Path:
    return root / "results" / "_ledger" / f"{slug}.jsonl"


def evaluate_research_to_paper(slug: str, root: Path = ROOT, *, require_ledger: bool = False) -> GateResult:
    metrics = dict(lockbox_verdict=None, lockbox_ci95_c=None, replay_card=None, replay_pnl=None,
                   replay_pnl_per_contract_c=None, research_source=None)
    reasons = []
    try:
        folder = _folder(root, slug)
        shown = load_results(folder)["runs"]
        try:
            runs = read_verified_ledger(_ledger_path(root, slug))
        except FileNotFoundError:
            runs = shown
            metrics["research_source"] = UNVERIFIED_RESULTS
            if require_ledger:
                reasons.append("no local ledger; promotion requires verified research evidence")
        else:
            metrics["research_source"] = "verified ledger"
            if [r for r in shown if not r.get("pre_lockbox_rules")] != runs:
                reasons.append("results.json does not match the official ledger")
        lockbox = _latest(runs, "lockbox")
        tested_code = lockbox.get("code")
        if tested_code is not None and tested_code != code_hash(folder, legacy=lockbox.get("code_v") != CODE_V):
            reasons.append("lockbox run is stale (code changed)")
        cards = lockbox.get("cards") or {}
        pooled = cards.get("POOLED")
        if "POOLED" not in cards:
            standalone = [c for name, c in cards.items() if name != "lockbox-recorded"]
            pooled = standalone[0] if len(standalone) == 1 else None
        ci = (pooled or {}).get("ci95_c")
        if isinstance(ci, (list, tuple)) and len(ci) == 2 and all(_number(x) for x in ci) and ci[0] <= ci[1]:
            metrics["lockbox_ci95_c"] = ci
        metrics["lockbox_verdict"] = lockbox.get("verdict")
        if not lockbox:
            reasons.append("no lockbox run")
        elif (lockbox.get("crashed") or metrics["lockbox_verdict"] != "strong pass"
              or not metrics["lockbox_ci95_c"] or ci[0] <= 0):
            reasons.append("need a strong lockbox pass with a positive 95% CI")

        if "lockbox-recorded" in cards:
            replay = cards["lockbox-recorded"]
            metrics["replay_card"] = "lockbox-recorded"
        else:
            full = next((r for r in reversed(runs) if r.get("stage") == "full"
                         and (tested_code is None or r.get("code") in (None, tested_code))), {})
            replay = None if full.get("crashed") else (full.get("cards") or {}).get("recorded")
            if replay is not None:
                metrics["replay_card"] = "full/recorded"
        pnl = (replay or {}).get("pnl")
        contracts = (replay or {}).get("contracts")
        if _number(pnl) and _number(contracts) and contracts > 0:
            metrics.update(replay_pnl=pnl, replay_pnl_per_contract_c=100 * pnl / contracts)
        if not replay:
            reasons.append("no recorded-book replay")
        elif metrics["replay_pnl"] is None or pnl <= 0:
            reasons.append("recorded-book replay must have positive net PnL and contracts")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        reasons.append(f"cannot read research results: {exc}")
    return GateResult(not reasons, reasons, metrics)


def _read_object(path: Path) -> dict:
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def load_paper_metrics(slug: str, results_dir: Path | None = None, *, root: Path = ROOT) -> PaperMetrics:
    _folder(root, slug)
    results_dir = root / "results" if results_dir is None else Path(results_dir)
    totals = asdict(PaperMetrics())
    current = None
    for path in sorted(results_dir.glob(f"paper-{slug}-*/summary.json")):
        name = re.fullmatch(r"paper-(.+)-\d{8}-\d{6}", path.parent.name)
        if name and name[1] != slug:
            continue
        summary = _read_object(path)
        if summary.get("mode", "paper") != "paper" or summary.get("source", "paper") != "paper":
            continue
        spec = summary.get("strategy")
        if spec:
            strategy = Path(spec.split(":")[0])
            name = strategy.parent.name if strategy.name == "strategy.py" else strategy.stem
            if name != slug:
                continue
        if "series" in summary or "params" in summary:
            if current is None:
                config = _effective_paper_config(slug, root)
                current = dict(series=config["series"], params=parse_params(config.get("params")))
            if any(key in summary and summary[key] != value for key, value in current.items()):
                continue
        for key in ("fills", "contracts", "pnl", "fees", "max_drawdown"):
            value = summary.get(key)
            if not _number(value) or (key != "pnl" and value < 0) or (key == "fills" and not isinstance(value, int)):
                raise ValueError(f"{path}: invalid {key}")
            if key == "max_drawdown":
                totals[key] = max(totals[key], value)
            else:
                totals[key] += value
        totals["runs"] += 1
    return PaperMetrics(**totals)


def _paper_gate(slug: str, root: Path, results_dir: Path | None, cfg: PromotionConfig,
                research: GateResult) -> GateResult:
    reasons = [] if research.passed else ["research-to-paper gate did not pass"]
    replay_c = research.metrics["replay_pnl_per_contract_c"]
    metrics = dict(paper_fills=0, paper_contracts=0, paper_pnl=None, paper_fees=None, paper_max_drawdown=None,
                   paper_pnl_per_contract_c=None, replay_pnl_per_contract_c=replay_c, parity_diff_c=None, paper_runs=0)
    try:
        paper = load_paper_metrics(slug, results_dir, root=root)
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        reasons.append(f"cannot read paper evidence: {exc}")
        return GateResult(False, reasons, metrics)
    paper_c = paper.pnl_per_contract_c
    diff = abs(paper_c - replay_c) if paper_c is not None and replay_c is not None else None
    metrics.update(paper_fills=paper.fills, paper_contracts=paper.contracts, paper_pnl=paper.pnl if paper.runs else None,
                   paper_fees=paper.fees if paper.runs else None, paper_max_drawdown=paper.max_drawdown if paper.runs else None,
                   paper_pnl_per_contract_c=paper_c, parity_diff_c=diff, paper_runs=paper.runs)
    if not paper.runs:
        reasons.append("no live-paper summaries")
    if paper.fills < cfg.min_paper_fills:
        reasons.append(f"need at least {cfg.min_paper_fills} live-paper fills")
    if paper.runs and paper.pnl <= 0:
        reasons.append("live-paper net PnL must be positive")
    if diff is None:
        reasons.append("parity unavailable without paper and replay PnL per contract")
    elif diff > cfg.parity_band_c and not math.isclose(diff, cfg.parity_band_c, rel_tol=0, abs_tol=1e-9):
        reasons.append(f"paper/replay parity difference exceeds {cfg.parity_band_c:g}¢ per contract")
    return GateResult(not reasons, reasons, metrics)


def evaluate_paper_to_live(slug: str, root: Path = ROOT, results_dir: Path | None = None,
                           cfg: PromotionConfig | None = None) -> GateResult:
    return _paper_gate(slug, root, results_dir, cfg or PromotionConfig(), evaluate_research_to_paper(slug, root))


def _paper_config(slug: str, root: Path) -> dict:
    folder = _folder(root, slug)
    config = _read_object(folder / "config.json")
    return dict(strategy=str((folder / "strategy.py").relative_to(root)), series=config["series"],
                params=config.get("paper_params", config.get("params", [])), sizing=config.get("sizing") or DEFAULT_SIZING)


def _effective_paper_config(slug: str, root: Path) -> dict:
    path = root / "deploy" / "paper" / f"{_folder(root, slug).name}.json"
    return _read_object(path) if path.exists() else _paper_config(slug, root)


def canary_config(slug: str, root: Path = ROOT, cfg: PromotionConfig | None = None) -> dict:
    cfg = cfg or PromotionConfig()
    defaults = PromotionConfig()
    paper = _effective_paper_config(slug, root)
    bankroll = min(cfg.canary_bankroll, defaults.canary_bankroll)
    return dict(strategy=paper["strategy"], series=paper["series"], params=paper.get("params", []),
                sizing=defaults.canary_sizing, bankroll=bankroll,
                risk=dict(max_order_qty=min(cfg.canary_max_order_qty, defaults.canary_max_order_qty),
                          max_position=min(cfg.canary_max_position, defaults.canary_max_position),
                          max_loss=min(cfg.canary_max_loss, defaults.canary_max_loss),
                          max_drawdown=min(cfg.canary_max_drawdown, defaults.canary_max_drawdown),
                          max_total_contracts=bankroll),
                enabled=False, requires_confirm=True)


def _status_slugs(root: Path, include_all: bool) -> list[str]:
    slugs = {p.stem for p in (root / "deploy" / "paper").glob("*.json")}
    for folder in (root / "strategies").glob("*/"):
        if folder.name.startswith("_"):
            continue
        if include_all:
            slugs.add(folder.name)
            continue
        try:
            if _latest(load_results(folder)["runs"], "lockbox"):
                slugs.add(folder.name)
            else:
                try:
                    if _latest(read_verified_ledger(_ledger_path(root, folder.name)), "lockbox"):
                        slugs.add(folder.name)
                except FileNotFoundError:
                    pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            slugs.add(folder.name)  # show the read error instead of hiding the strategy
    return sorted(slugs)


def _score(slug: str, root: Path, results_dir: Path | None) -> dict:
    research = evaluate_research_to_paper(slug, root)
    live = _paper_gate(slug, root, results_dir, PromotionConfig(), research)
    stage = "canary-ready" if live.passed else "paper" if research.passed else "research"
    return dict(slug=slug, stage=stage, research_to_paper=asdict(research), paper_to_live=asdict(live))


def _print_status(rows: list[dict]):
    def cents(value):
        return "-" if value is None else f"{value:+.2f}"

    columns = [("Strategy", 22), ("Eligible stage", 14), ("Lockbox verdict", 23), ("95% CI (¢)", 18),
               ("Replay ¢/ct", 12), ("Paper fills", 12), ("Paper ¢/ct", 11), ("Gap (¢)", 9), ("Gate notes", 0)]

    def print_row(values):
        print("  ".join(f"{value:<{width}}" for value, (_, width) in zip(values, columns)))

    print_row([title for title, _ in columns])
    for row in rows:
        research, live = row["research_to_paper"], row["paper_to_live"]
        r, p = research["metrics"], live["metrics"]
        ci = r["lockbox_ci95_c"]
        notes = research["reasons"] + [reason for reason in live["reasons"] if reason != "research-to-paper gate did not pass"]
        if r["research_source"] == UNVERIFIED_RESULTS:
            notes.append(UNVERIFIED_RESULTS)
        print_row([row["slug"], row["stage"], r["lockbox_verdict"] or "-",
                   f"[{cents(ci[0])}, {cents(ci[1])}]" if ci else "-", cents(r["replay_pnl_per_contract_c"]),
                   p["paper_fills"], cents(p["paper_pnl_per_contract_c"]),
                   "-" if p["parity_diff_c"] is None else f"{p['parity_diff_c']:.2f}", "; ".join(notes) or "both gates pass"])


def _write_config(path: Path, config: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")
    except FileExistsError:
        if _read_object(path) != config:
            raise ValueError(f"{path} already exists with different settings; review it before replacing it") from None
    print(f"Config ready: {path}")


def main(argv=None, *, root: Path = ROOT):
    parser = argparse.ArgumentParser(prog="kalshi-lab promote", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="score configured paper traders and lockbox-tested strategies")
    status.add_argument("--all", action="store_true", help="include strategies without a lockbox run")
    check = sub.add_parser("check", help="show the evidence for one strategy")
    check.add_argument("slug")
    for command in (status, check):
        command.add_argument("--results-dir", type=Path, help="directory containing live-paper run directories")
        command.add_argument("--json", action="store_true")
    paper = sub.add_parser("to-paper", help="stage a paper configuration without starting it")
    paper.add_argument("slug")
    paper.add_argument("--dry-run", action="store_true")
    live = sub.add_parser("to-live", help="stage a disabled live canary configuration for review")
    live.add_argument("slug")
    live.add_argument("--results-dir", type=Path)
    live.add_argument("--out", type=Path)
    a = parser.parse_args(argv)

    try:
        if a.command in ("status", "check"):
            slugs = _status_slugs(root, a.all) if a.command == "status" else [_folder(root, a.slug).name]
            rows = [_score(slug, root, a.results_dir) for slug in slugs]
            if a.json:
                print(json.dumps(rows if a.command == "status" else rows[0], indent=2))
            else:
                _print_status(rows)
                if a.command == "check":
                    for name in ("research_to_paper", "paper_to_live"):
                        gate = rows[0][name]
                        print(f"\n{name}: {'PASS' if gate['passed'] else 'BLOCKED'}")
                        for key, value in gate["metrics"].items():
                            print(f"  {key}: {value if value is not None else '-'}")
            return

        _folder(root, a.slug)
        if a.command == "to-paper":
            gate = evaluate_research_to_paper(a.slug, root, require_ledger=True)
            if not gate.passed:
                parser.exit(1, "Paper promotion blocked: " + "; ".join(gate.reasons) + "\n")
            config = _paper_config(a.slug, root)
            if a.dry_run:
                print(json.dumps(config, indent=2))
                return
            _write_config(root / "deploy" / "paper" / f"{a.slug}.json", config)
            print(f"No trader started. Review the configuration before running paper-start {a.slug}.")
            return

        research = evaluate_research_to_paper(a.slug, root, require_ledger=True)
        gate = _paper_gate(a.slug, root, a.results_dir, PromotionConfig(), research)
        if not gate.passed:
            parser.exit(1, "Live canary blocked: " + "; ".join(research.reasons + gate.reasons) + "\n")
        config = canary_config(a.slug, root)
        command = ["kalshi-lab", "live", "--canary", "--dry-run", config["strategy"], "--series", *config["series"]]
        command.extend(arg for param in config["params"] for arg in ("-p", param))
        _write_config(a.out or root / "deploy" / "live" / f"{a.slug}.json", config)
        print(f"Live remains disabled. Before any live orders, run kalshi-lab audit {a.slug}, verify the ledger "
              "matches results.json, and obtain explicit approval.")
        print("Dry-run for review: " + shlex.join(command))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Promotion error: {exc}\n")
