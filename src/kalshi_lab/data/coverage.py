"""Per-series data freshness and coverage checks for research and validation.

Catches stalled backfills (e.g. Kalshi trades or spot stopping weeks behind today) and thin
coverage (too few days, too few settled markets, or missing trade/spot/book overlap) so
research scripts, agents, and validation stages skip stale or thin series instead of running
on partial history or thin lockbox windows.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

import zstandard

from ..recorder.config import MARKETS, settlement, spot_map
from .flow import flow_sources

UTC = timezone.utc
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Default freshness and coverage thresholds.
MAX_STALE_DAYS = 3
MAX_SPOT_LAG_DAYS = 2
MAX_FLOW_STALE_DAYS = 4
MIN_DEV_DAYS = 14
MIN_DEV_MARKETS = 50
MIN_LOCKBOX_DAYS = 14
MIN_LOCKBOX_MARKETS = 20
MIN_BOOKS_DAYS = 7
MIN_BOOKS_MARKETS = 20
MIN_15M_MARKETS_PER_DAY = 24  # 15-minute crypto/gold series settle ~60-96 markets/day


def default_data_root() -> Path:
    return Path(os.environ.get("KALSHI_DATA_ROOT", "~/kalshi-data/raw")).expanduser().parent


def _resolve_lockbox_start(as_of: datetime, lockbox_start: datetime | None) -> datetime:
    if lockbox_start is not None:
        return lockbox_start.astimezone(UTC)
    if os.environ.get("KALSHI_LOCKBOX_START"):
        return datetime.fromisoformat(os.environ["KALSHI_LOCKBOX_START"]).replace(tzinfo=UTC)
    first = as_of.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first - timedelta(days=1)).replace(day=1)


_EMPTY_PROBE_MAX_BYTES = 512


def _is_empty_archive(entry: os.DirEntry, suffix: str) -> bool:
    """Return True for zero-byte files, empty zstd archives, or books-download `_empty` markers."""
    try:
        size = entry.stat().st_size
    except OSError:
        return True
    if size == 0:
        return True
    if suffix == ".jsonl.zst" and size <= _EMPTY_PROBE_MAX_BYTES:
        try:
            with open(entry.path, "rb") as fh:
                data = zstandard.ZstdDecompressor().stream_reader(fh).read(4096)
        except (zstandard.ZstdError, PermissionError):
            return False
        except OSError:
            return True
        first = next((ln for ln in data.splitlines() if ln.strip()), None)
        if first is None:
            return True
        try:
            rec = json.loads(first)
            if isinstance(rec, dict) and isinstance(rec.get("m"), dict) and rec["m"].get("type") == "_empty":
                return True
        except ValueError:
            pass
    return False


def _scan_day_file_names(root: Path, suffix: str = ".jsonl.zst") -> dict[str, set[str]]:
    """Return {YYYY-MM-DD: set(filenames)} for non-empty date subdirectories under `root`."""
    if not root.is_dir():
        return {}
    out: dict[str, set[str]] = {}
    with os.scandir(root) as it:
        for entry in it:
            if not entry.is_dir() or not DATE_RE.match(entry.name):
                continue
            names: set[str] = set()
            with os.scandir(entry.path) as files:
                for f in files:
                    if f.is_file() and f.name.endswith(suffix) and not _is_empty_archive(f, suffix):
                        names.add(f.name)
            if names:
                out[entry.name] = names
    return dict(sorted(out.items()))


def _scan_day_dirs(root: Path, suffix: str = ".jsonl.zst") -> dict[str, int]:
    """Return {YYYY-MM-DD: file_count} for non-empty date subdirectories under `root`."""
    return {day: len(names) for day, names in _scan_day_file_names(root, suffix).items()}


def _scan_day_files(root: Path, suffix: str) -> list[str]:
    """Return sorted YYYY-MM-DD dates for daily files `<YYYY-MM-DD><suffix>` under `root`."""
    if not root.is_dir():
        return []
    days: list[str] = []
    with os.scandir(root) as it:
        for entry in it:
            if entry.is_file() and entry.name.endswith(suffix):
                stem = entry.name[: -len(suffix)]
                if DATE_RE.match(stem) and not _is_empty_archive(entry, suffix):
                    days.append(stem)
    return sorted(days)


def _days_between(older: str | None, newer: date) -> int | None:
    if not older:
        return None
    return (newer - date.fromisoformat(older)).days


def series_coverage(
    series: str,
    *,
    data_root: Path | None = None,
    as_of: datetime | None = None,
    lockbox_start: datetime | None = None,
    source: str = "backfill",
    max_stale_days: int = MAX_STALE_DAYS,
    max_spot_lag_days: int = MAX_SPOT_LAG_DAYS,
    max_flow_stale_days: int = MAX_FLOW_STALE_DAYS,
    min_dev_days: int = MIN_DEV_DAYS,
    min_dev_markets: int = MIN_DEV_MARKETS,
    min_lockbox_days: int = MIN_LOCKBOX_DAYS,
    min_lockbox_markets: int = MIN_LOCKBOX_MARKETS,
    min_books_days: int = MIN_BOOKS_DAYS,
    min_books_markets: int = MIN_BOOKS_MARKETS,
    require_flow: bool = False,
) -> dict:
    """Compute freshness and coverage metrics + pass/fail issues for one series."""
    root = Path(data_root) if data_root is not None else default_data_root()
    bf = root / "backfill"
    raw = root / "raw"
    now = (as_of or datetime.now(UTC)).astimezone(UTC)
    today = now.date()
    lb = _resolve_lockbox_start(now, lockbox_start)
    lb_cut = lb.strftime("%Y-%m-%d")

    # 1. Kalshi settled market trade history
    k_files = _scan_day_file_names(bf / "kalshi" / series)
    k_counts = {d: len(names) for d, names in k_files.items()}
    k_days = list(k_counts)
    k_first = k_days[0] if k_days else None
    k_last = k_days[-1] if k_days else None
    k_stale = _days_between(k_last, today)
    dev_days = [d for d in k_days if d < lb_cut]
    lb_days = [d for d in k_days if d >= lb_cut]
    dev_markets = sum(k_counts[d] for d in dev_days)
    lb_markets = sum(k_counts[d] for d in lb_days)
    total_markets = dev_markets + lb_markets
    if k_last and k_first:
        last_d = date.fromisoformat(k_last)
        first_d = date.fromisoformat(k_first)
        win_start = max(first_d, last_d - timedelta(days=6))
        recent_counts = [
            k_counts.get((win_start + timedelta(days=i)).isoformat(), 0)
            for i in range((last_d - win_start).days + 1)
        ]
    else:
        recent_counts = []
    recent_median = float(median(recent_counts)) if recent_counts else 0.0

    kalshi_info = {
        "first_day": k_first,
        "last_day": k_last,
        "days": len(k_days),
        "markets": total_markets,
        "dev_days": len(dev_days),
        "dev_markets": dev_markets,
        "lockbox_days": len(lb_days),
        "lockbox_markets": lb_markets,
        "stale_days": k_stale,
        "recent_median_markets_per_day": round(recent_median, 1),
    }

    # 2. Backfill spot
    expected_spot = spot_map([series], backfill=True).get(series, [])
    spot_stream = expected_spot[0] if expected_spot else None
    spot_info: dict | None = None
    if spot_stream:
        s_days = _scan_day_files(bf / "spot" / spot_stream, ".jsonl.zst")
        s_first = s_days[0] if s_days else None
        s_last = s_days[-1] if s_days else None
        s_stale = _days_between(s_last, today)
        s_lag = (date.fromisoformat(k_last) - date.fromisoformat(s_last)).days if (k_last and s_last) else None
        k_set, s_set = set(k_days), set(s_days)
        spot_info = {
            "stream": spot_stream,
            "first_day": s_first,
            "last_day": s_last,
            "days": len(s_days),
            "stale_days": s_stale,
            "lag_days": s_lag,
            "overlap_days": len(k_set & s_set),
            "dev_overlap_days": len(set(dev_days) & s_set),
            "lockbox_overlap_days": len(set(lb_days) & s_set),
        }

    # 3. Order flow (optional, research-only)
    flow_info: dict[str, dict] = {}
    for src in flow_sources(series).values():
        f_days = _scan_day_files(bf / "flow" / src, ".parquet")
        f_last = f_days[-1] if f_days else None
        flow_info[src] = {
            "first_day": f_days[0] if f_days else None,
            "last_day": f_last,
            "days": len(f_days),
            "stale_days": _days_between(f_last, today),
        }

    # 4. Historical books + recorded books (BooksSource only opens books with a matching trade file)
    b_raw_files = _scan_day_file_names(bf / "books" / series)
    b_counts = {
        d: len(names & k_files.get(d, set()))
        for d, names in b_raw_files.items()
        if names & k_files.get(d, set())
    }
    b_days = list(b_counts)
    b_dev_days = [d for d in b_days if d < lb_cut]
    b_lb_days = [d for d in b_days if d >= lb_cut]
    books_info = {
        "first_day": b_days[0] if b_days else None,
        "last_day": b_days[-1] if b_days else None,
        "days": len(b_days),
        "markets": sum(b_counts.values()),
        "dev_days": len(b_dev_days),
        "dev_markets": sum(b_counts[d] for d in b_dev_days),
        "lockbox_days": len(b_lb_days),
        "lockbox_markets": sum(b_counts[d] for d in b_lb_days),
        "trade_overlap_days": len(set(k_days) & set(b_days)),
    }

    r_counts = _scan_day_dirs(raw / "kalshi_ws" / series)
    r_days = list(r_counts)
    r_last = r_days[-1] if r_days else None
    recorded_info = {
        "first_day": r_days[0] if r_days else None,
        "last_day": r_last,
        "days": len(r_days),
        "stale_days": _days_between(r_last, today),
    }

    # --- Evaluate issues ---
    freshness_issues: list[str] = []
    dev_issues: list[str] = []
    lockbox_issues: list[str] = []

    if not k_days:
        freshness_issues.append(f"{series}: no Kalshi trade backfill found")
    elif k_stale is not None and k_stale > max_stale_days:
        freshness_issues.append(
            f"{series}: Kalshi backfill is stale (last day {k_last}, {k_stale}d old > {max_stale_days}d max)"
        )

    if spot_info is not None:
        if spot_info["days"] == 0:
            freshness_issues.append(f"{series}: spot backfill {spot_stream} is missing")
        else:
            # Spot files are written only for completed UTC days, so allow +1d relative to today.
            if spot_info["stale_days"] is not None and spot_info["stale_days"] > max_stale_days + 1:
                freshness_issues.append(
                    f"{series}: spot backfill {spot_stream} is stale "
                    f"(last day {spot_info['last_day']}, {spot_info['stale_days']}d old > {max_stale_days + 1}d max)"
                )
            if spot_info["lag_days"] is not None and spot_info["lag_days"] > max_spot_lag_days:
                freshness_issues.append(
                    f"{series}: spot {spot_stream} lags Kalshi trades by {spot_info['lag_days']}d "
                    f"(spot {spot_info['last_day']} vs trades {k_last})"
                )

    if require_flow and flow_info:
        for src, fi in flow_info.items():
            if fi["days"] == 0:
                freshness_issues.append(f"{series}: flow backfill {src} is missing")
            elif fi["stale_days"] is not None and fi["stale_days"] > max_flow_stale_days:
                freshness_issues.append(
                    f"{series}: flow backfill {src} is stale "
                    f"(last day {fi['last_day']}, {fi['stale_days']}d old > {max_flow_stale_days}d max)"
                )

    # Coverage / thinness checks (dev)
    if k_days:
        if len(dev_days) < min_dev_days:
            dev_issues.append(f"{series}: thin dev coverage ({len(dev_days)} days < {min_dev_days} min)")
        if dev_markets < min_dev_markets:
            dev_issues.append(f"{series}: thin dev sample ({dev_markets} markets < {min_dev_markets} min)")
        if series in MARKETS and settlement(series) in ("avg60", "point"):
            if recent_median < MIN_15M_MARKETS_PER_DAY:
                dev_issues.append(
                    f"{series}: thin recent daily density ({recent_median:.1f} markets/day < {MIN_15M_MARKETS_PER_DAY} min)"
                )
        if spot_info is not None and spot_info["days"] > 0 and spot_info["dev_overlap_days"] < min_dev_days:
            dev_issues.append(
                f"{series}: thin trade/spot dev overlap ({spot_info['dev_overlap_days']} days < {min_dev_days} min)"
            )

    if source == "books":
        if books_info["dev_days"] < min_books_days or books_info["dev_markets"] < min_books_markets:
            dev_issues.append(
                f"{series}: thin historical book dev coverage "
                f"({books_info['dev_days']}d / {books_info['dev_markets']} markets)"
            )
        elif books_info["trade_overlap_days"] < min_books_days:
            dev_issues.append(
                f"{series}: thin trade/book overlap ({books_info['trade_overlap_days']} days < {min_books_days} min)"
            )

    # Coverage / thinness checks (lockbox)
    if k_days:
        if len(lb_days) < min_lockbox_days:
            lockbox_issues.append(
                f"{series}: thin lockbox coverage ({len(lb_days)} days since {lb_cut} < {min_lockbox_days} min)"
            )
        if lb_markets < min_lockbox_markets:
            lockbox_issues.append(
                f"{series}: thin lockbox sample ({lb_markets} markets < {min_lockbox_markets} min)"
            )
        if spot_info is not None and spot_info["days"] > 0 and spot_info["lockbox_overlap_days"] < min_lockbox_days:
            lockbox_issues.append(
                f"{series}: thin trade/spot lockbox overlap "
                f"({spot_info['lockbox_overlap_days']} days < {min_lockbox_days} min)"
            )
    if source == "books":
        if books_info["lockbox_days"] < min_books_days or books_info["lockbox_markets"] < min_books_markets:
            lockbox_issues.append(
                f"{series}: thin historical book lockbox coverage "
                f"({books_info['lockbox_days']}d / {books_info['lockbox_markets']} markets)"
            )

    dev_ok = not freshness_issues and not dev_issues
    lockbox_ok = not freshness_issues and not lockbox_issues
    if not k_days:
        status = "missing"
    elif freshness_issues:
        status = "stale"
    elif dev_issues:
        status = "thin"
    else:
        status = "ok"

    return {
        "series": series,
        "configured": series in MARKETS,
        "status": status,
        "ok": dev_ok,
        "dev_ok": dev_ok,
        "lockbox_ok": lockbox_ok,
        "kalshi": kalshi_info,
        "spot": spot_info,
        "flow": flow_info,
        "books": books_info,
        "recorded": recorded_info,
        "freshness_issues": freshness_issues,
        "dev_issues": dev_issues,
        "lockbox_issues": lockbox_issues,
        "issues": freshness_issues + dev_issues,
    }


def check_series(
    series: list[str],
    *,
    stage: str = "research",
    source: str = "backfill",
    data_root: Path | None = None,
    as_of: datetime | None = None,
    lockbox_start: datetime | None = None,
    **policy,
) -> list[str]:
    """Return blocking freshness/coverage problems for `series` at `stage`.

    stage:
      - 'smoke': requires fresh backfill + spot (if configured) and >=1 dev day
      - 'quick': requires fresh backfill + spot (if configured) and >=3 dev days
      - 'full' / 'research': requires fresh backfill + full dev coverage thresholds
      - 'lockbox': requires fresh backfill + lockbox coverage thresholds
    """
    problems: list[str] = []
    for s in series:
        kw = dict(policy)
        if stage == "smoke":
            kw.setdefault("min_dev_days", 1)
            kw.setdefault("min_dev_markets", 1)
            kw.setdefault("min_books_days", 1)
            kw.setdefault("min_books_markets", 1)
        elif stage == "quick":
            kw.setdefault("min_dev_days", 3)
            kw.setdefault("min_dev_markets", 3)
            kw.setdefault("min_books_days", 1)
            kw.setdefault("min_books_markets", 1)
        cov = series_coverage(
            s,
            data_root=data_root,
            as_of=as_of,
            lockbox_start=lockbox_start,
            source=source,
            **kw,
        )
        if stage == "lockbox":
            problems.extend(cov["freshness_issues"])
            problems.extend(cov["lockbox_issues"])
        else:
            problems.extend(cov["freshness_issues"])
            problems.extend(cov["dev_issues"])
    return problems


def filter_ready_series(
    series: list[str],
    *,
    stage: str = "research",
    source: str = "backfill",
    data_root: Path | None = None,
    as_of: datetime | None = None,
    lockbox_start: datetime | None = None,
    **policy,
) -> tuple[list[str], dict[str, list[str]]]:
    """Split `series` into (ready, skipped_reasons) so research skips stale or thin data."""
    ready: list[str] = []
    skipped: dict[str, list[str]] = {}
    for s in series:
        probs = check_series(
            [s],
            stage=stage,
            source=source,
            data_root=data_root,
            as_of=as_of,
            lockbox_start=lockbox_start,
            **policy,
        )
        if probs:
            skipped[s] = probs
        else:
            ready.append(s)
    return ready, skipped


def coverage_manifest(
    series: list[str] | None = None,
    *,
    data_root: Path | None = None,
    as_of: datetime | None = None,
    lockbox_start: datetime | None = None,
    **policy,
) -> dict:
    """Build a JSON-serializable freshness and coverage manifest across series."""
    root = Path(data_root) if data_root is not None else default_data_root()
    now = (as_of or datetime.now(UTC)).astimezone(UTC)
    lb = _resolve_lockbox_start(now, lockbox_start)
    if series is None:
        k_root = root / "backfill" / "kalshi"
        on_disk = {p.name for p in k_root.iterdir() if p.is_dir()} if k_root.is_dir() else set()
        series = sorted(on_disk | set(MARKETS))
    entries = {
        s: series_coverage(s, data_root=root, as_of=now, lockbox_start=lb, **policy)
        for s in series
    }
    return {
        "generated_at": now.isoformat(),
        "lockbox_start": lb.isoformat(),
        "series": entries,
    }


def write_manifest(
    path: Path | None = None,
    series: list[str] | None = None,
    *,
    data_root: Path | None = None,
    as_of: datetime | None = None,
    lockbox_start: datetime | None = None,
    **policy,
) -> Path:
    """Atomically write the per-series freshness/coverage manifest (default: backfill/coverage.json)."""
    root = Path(data_root) if data_root is not None else default_data_root()
    out = path or (root / "backfill" / "coverage.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    manifest = coverage_manifest(
        series=series,
        data_root=root,
        as_of=as_of,
        lockbox_start=lockbox_start,
        **policy,
    )
    tmp = out.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(manifest, indent=2) + "\n")
    tmp.replace(out)
    return out
