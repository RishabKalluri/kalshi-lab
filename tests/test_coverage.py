import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from kalshi_lab.data.coverage import (
    check_series,
    coverage_manifest,
    filter_ready_series,
    series_coverage,
    write_manifest,
)

UTC = timezone.utc


def _populate_series(
    root: Path,
    series: str,
    start: date,
    end: date,
    *,
    markets_per_day: int = 30,
    spot_stream: str | None = None,
    spot_end: date | None = None,
    flow_streams: dict[str, date] | None = None,
    books_start: date | None = None,
    books_end: date | None = None,
    books_per_day: int = 5,
):
    bf = root / "backfill"
    d = start
    while d <= end:
        dd = bf / "kalshi" / series / d.isoformat()
        dd.mkdir(parents=True, exist_ok=True)
        for i in range(markets_per_day):
            (dd / f"{series}-{i:03d}.jsonl.zst").write_bytes(b"x")
        d += timedelta(days=1)

    if spot_stream:
        s_end = spot_end or (end - timedelta(days=1))
        sd = bf / "spot" / spot_stream
        sd.mkdir(parents=True, exist_ok=True)
        d = start
        while d <= s_end:
            (sd / f"{d.isoformat()}.jsonl.zst").write_bytes(b"x")
            d += timedelta(days=1)

    for src, f_end in (flow_streams or {}).items():
        fd = bf / "flow" / src
        fd.mkdir(parents=True, exist_ok=True)
        d = start
        while d <= f_end:
            (fd / f"{d.isoformat()}.parquet").write_bytes(b"x")
            d += timedelta(days=1)

    if books_start and books_end:
        d = books_start
        while d <= books_end:
            bd = bf / "books" / series / d.isoformat()
            bd.mkdir(parents=True, exist_ok=True)
            for i in range(books_per_day):
                (bd / f"{series}-{i:03d}.jsonl.zst").write_bytes(b"x")
            d += timedelta(days=1)


def test_fresh_well_covered_crypto_series_passes(tmp_path):
    now = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path,
        "KXETH15M",
        date(2026, 10, 1),
        date(2026, 12, 21),
        markets_per_day=96,
        spot_stream="binance_ethusdt",
        spot_end=date(2026, 12, 20),
        flow_streams={"binance_ethusdt": date(2026, 12, 19), "okx_ethusdtswap": date(2026, 12, 19)},
    )

    cov = series_coverage("KXETH15M", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert cov["status"] == "ok"
    assert cov["dev_ok"] is True
    assert cov["lockbox_ok"] is True
    assert cov["kalshi"]["stale_days"] == 0
    assert cov["spot"]["lag_days"] == 1
    assert check_series(["KXETH15M"], stage="full", data_root=tmp_path, as_of=now, lockbox_start=lb) == []
    assert check_series(["KXETH15M"], stage="lockbox", data_root=tmp_path, as_of=now, lockbox_start=lb) == []


def test_stale_backfill_and_thin_lockbox_caught(tmp_path):
    now = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    # Mirrors the Nov 13 stall: 38 days stale, only 13 lockbox days.
    _populate_series(
        tmp_path,
        "KXSOL15M",
        date(2026, 10, 1),
        date(2026, 11, 13),
        markets_per_day=96,
        spot_stream="binance_solusdt",
        spot_end=date(2026, 11, 12),
    )

    cov = series_coverage("KXSOL15M", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert cov["status"] == "stale"
    assert cov["dev_ok"] is False
    assert cov["lockbox_ok"] is False
    assert cov["kalshi"]["stale_days"] == 38
    assert cov["kalshi"]["lockbox_days"] == 13
    assert any("stale" in i for i in cov["freshness_issues"])
    assert any("thin lockbox coverage" in i for i in cov["lockbox_issues"])

    lb_probs = check_series(["KXSOL15M"], stage="lockbox", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert any("stale" in p for p in lb_probs)
    assert any("thin lockbox" in p for p in lb_probs)


def test_spot_lag_and_thin_density_flagged(tmp_path):
    now = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path,
        "KXXRP15M",
        date(2026, 10, 1),
        date(2026, 12, 21),
        markets_per_day=5,  # thin for a 15-minute series (< 24/day)
        spot_stream="binance_xrpusdt",
        spot_end=date(2026, 12, 10),  # 11-day spot lag
    )

    cov = series_coverage("KXXRP15M", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert cov["status"] == "stale"
    assert any("lags Kalshi trades" in i for i in cov["freshness_issues"])
    assert any("thin recent daily density" in i for i in cov["dev_issues"])


def test_filter_ready_series_skips_stale_and_thin(tmp_path):
    now = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path, "KXBTC15M", date(2026, 10, 1), date(2026, 12, 21),
        markets_per_day=96, spot_stream="binance_btcusdt", spot_end=date(2026, 12, 20),
    )
    _populate_series(
        tmp_path, "KXDOGE15M", date(2026, 10, 25), date(2026, 12, 21),
        markets_per_day=96, spot_stream="binance_dogeusdt", spot_end=date(2026, 12, 20),
    )  # only 7 dev days (< 14)

    ready, skipped = filter_ready_series(
        ["KXBTC15M", "KXDOGE15M", "KXETH15M"],
        stage="research",
        data_root=tmp_path,
        as_of=now,
        lockbox_start=lb,
    )
    assert ready == ["KXBTC15M"]
    assert set(skipped) == {"KXDOGE15M", "KXETH15M"}


def test_books_source_requires_historical_book_coverage(tmp_path):
    now = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(tmp_path, "KXHIGHNY", date(2026, 10, 1), date(2026, 12, 21), markets_per_day=6)

    probs = check_series(["KXHIGHNY"], stage="full", source="books", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert any("historical book dev coverage" in p for p in probs)

    _populate_series(
        tmp_path, "KXHIGHNY", date(2026, 10, 1), date(2026, 12, 21),
        markets_per_day=6, books_start=date(2026, 10, 1), books_end=date(2026, 12, 20), books_per_day=6,
    )
    assert check_series(["KXHIGHNY"], stage="full", source="books", data_root=tmp_path, as_of=now, lockbox_start=lb) == []
    assert check_series(["KXHIGHNY"], stage="lockbox", source="books", data_root=tmp_path, as_of=now, lockbox_start=lb) == []


def test_write_manifest_and_validate_preflight_blocks_stale(tmp_path, monkeypatch):
    import kalshi_lab.validate as v

    now = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path, "KXBTC15M", date(2026, 10, 1), date(2026, 11, 13),
        markets_per_day=96, spot_stream="binance_btcusdt", spot_end=date(2026, 11, 12),
    )

    out = write_manifest(series=["KXBTC15M"], data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert out == tmp_path / "backfill" / "coverage.json"
    saved = json.loads(out.read_text())
    assert saved["series"]["KXBTC15M"]["status"] == "stale"

    # validate --preflight refuses stale data unless --force is passed
    strat = tmp_path / "dummy_strat.py"
    strat.write_text("from kalshi_lab.strategy import Strategy\nclass S(Strategy): pass\n")
    monkeypatch.setattr(v, "DATA", tmp_path / "raw")
    monkeypatch.setattr(v, "BACKFILL", tmp_path / "backfill")
    monkeypatch.setattr(v, "LOCKBOX_START", lb)

    with pytest.raises(SystemExit) as exc:
        v.main(["full", str(strat), "--series", "KXBTC15M", "--preflight"])
    assert exc.value.code == 2

    # --force bypasses coverage gate
    v.main(["full", str(strat), "--series", "KXBTC15M", "--preflight", "--force"])


def test_data_status_cli_json_and_check(tmp_path, monkeypatch, capsys):
    import kalshi_lab.validate as v

    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path, "KXBTC15M", date(2026, 10, 1), date(2026, 11, 13),
        markets_per_day=96, spot_stream="binance_btcusdt", spot_end=date(2026, 11, 12),
    )
    monkeypatch.setattr(v, "DATA", tmp_path / "raw")
    monkeypatch.setattr(v, "BACKFILL", tmp_path / "backfill")
    monkeypatch.setattr(v, "LOCKBOX_START", lb)

    v.data_status(["KXBTC15M", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["series"]["KXBTC15M"]["status"] == "stale"

    with pytest.raises(SystemExit) as exc:
        v.data_status(["KXBTC15M", "--check"])
    assert exc.value.code == 1


def test_unmatched_books_are_not_counted(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path, "KXHIGHNY", date(2026, 10, 1), date(2026, 12, 20),
        markets_per_day=5,
    )
    # Create book files for tickers that have NO matching trade file
    d = date(2026, 10, 1)
    while d <= date(2026, 12, 20):
        bdir = tmp_path / "backfill" / "books" / "KXHIGHNY" / d.isoformat()
        bdir.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            (bdir / f"KXHIGHNY-UNMATCHED-{d.isoformat()}-{i}.jsonl.zst").write_bytes(b"x")
        d += timedelta(days=1)

    cov = series_coverage("KXHIGHNY", data_root=tmp_path, as_of=now, lockbox_start=lb, source="books")
    assert cov["books"]["days"] == 0
    assert cov["books"]["markets"] == 0
    assert cov["ok"] is False
    assert check_series(["KXHIGHNY"], stage="full", source="books", data_root=tmp_path, as_of=now, lockbox_start=lb)


def test_empty_downloads_and_book_markers_ignored(tmp_path):
    import zstandard

    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    cctx = zstandard.ZstdCompressor()
    empty_zst = cctx.compress(b"")
    marker_zst = cctx.compress(b'{"t": 1, "m": {"type": "_empty", "msg": {"market_ticker": "KXHIGHNY-0"}}}\n')

    # Populate valid trades for KXHIGHNY, but only _empty book markers
    _populate_series(tmp_path, "KXHIGHNY", date(2026, 10, 1), date(2026, 12, 20), markets_per_day=3)
    d = date(2026, 10, 1)
    while d <= date(2026, 12, 20):
        bdir = tmp_path / "backfill" / "books" / "KXHIGHNY" / d.isoformat()
        bdir.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            (bdir / f"KXHIGHNY-{d.isoformat()}-{i}.jsonl.zst").write_bytes(marker_zst)
        d += timedelta(days=1)

    cov_b = series_coverage("KXHIGHNY", data_root=tmp_path, as_of=now, lockbox_start=lb, source="books")
    assert cov_b["books"]["days"] == 0
    assert cov_b["books"]["markets"] == 0
    assert cov_b["ok"] is False

    # Populate valid trades for KXBTC15M, but only empty zstd / zero-byte spot archives
    _populate_series(tmp_path, "KXBTC15M", date(2026, 10, 1), date(2026, 12, 20), markets_per_day=96)
    sdir = tmp_path / "backfill" / "spot" / "binance_btcusdt"
    sdir.mkdir(parents=True, exist_ok=True)
    d = date(2026, 10, 1)
    while d <= date(2026, 12, 20):
        (sdir / f"{d.isoformat()}.jsonl.zst").write_bytes(empty_zst if d.day % 2 == 0 else b"")
        d += timedelta(days=1)

    cov_s = series_coverage("KXBTC15M", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert cov_s["spot"]["days"] == 0
    assert cov_s["ok"] is False


def test_missing_recent_days_count_as_zero_in_density(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    # Populated through Dec 14, then a 5-day gap (Dec 15..19), then Dec 20 resumes
    _populate_series(
        tmp_path, "KXBTC15M", date(2026, 10, 1), date(2026, 12, 14),
        markets_per_day=96, spot_stream="binance_btcusdt", spot_end=date(2026, 12, 20),
    )
    _populate_series(
        tmp_path, "KXBTC15M", date(2026, 12, 20), date(2026, 12, 20),
        markets_per_day=96,
    )
    cov = series_coverage("KXBTC15M", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert cov["kalshi"]["recent_median_markets_per_day"] == 0.0
    assert cov["status"] == "thin"
    assert cov["ok"] is False


def test_unreadable_lockbox_archive_not_dropped_as_empty(tmp_path, monkeypatch):
    from kalshi_lab.data import coverage as cov_mod

    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    lb = datetime(2026, 11, 1, tzinfo=UTC)
    _populate_series(
        tmp_path, "KXBTC15M", date(2026, 10, 1), date(2026, 12, 20),
        markets_per_day=96, spot_stream="binance_btcusdt", spot_end=date(2026, 12, 20),
    )
    real_open = open

    def deny_lockbox(path, *args, **kwargs):
        if "2026-12-" in str(path):
            raise PermissionError("lockbox protected")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", deny_lockbox)
    cov = cov_mod.series_coverage("KXBTC15M", data_root=tmp_path, as_of=now, lockbox_start=lb)
    assert cov["status"] == "ok"
    assert cov["kalshi"]["last_day"] == "2026-12-20"





