"""Trading overview page."""

import time
from pathlib import Path

import pandas as pd
import streamlit as st

from kalshi_lab.dashboard.trading_data import (
    RECORDERS,
    Snapshot,
    fills_and_pnl,
    latest_runs,
    number,
    read_object,
    readiness,
    unit_status,
    units,
)


@st.cache_data(ttl=30, show_spinner=False)
def _read(root: Path):
    papers = sorted(p.stem for p in (root / "deploy" / "paper").glob("*.json"))
    return papers, latest_runs(root / "results"), units(), [dict(Strategy=p, **readiness(root, p)) for p in papers]


def _row(slug: str, run: Snapshot | None, now: float, **extra) -> dict:
    s = run.summary if run and run.summary else {}
    positions = s.get("open_positions")
    return {"Strategy": slug, **extra, "Snapshot": run.status(now) if run else "Missing",
            "Saved": f"{max(0, (now - run.saved_at) / 60):.0f} min ago" if run else None,
            "Settled P&L": number(s.get("pnl")), "Marked equity": run.equity if run else None,
            "Fills": number(s.get("fills")), "Open markets": len(positions) if isinstance(positions, dict) else None,
            "Fees": number(s.get("fees"))}


def _table(rows: list[dict]):
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
        key: st.column_config.NumberColumn(format="dollar") for key in ("Settled P&L", "Marked equity", "Fees")
    })


def _detail(runs, papers, live):
    choices = {f"Paper · {slug}": runs["paper", slug] for slug in papers if ("paper", slug) in runs}
    choices.update({f"Live mode · {slug}": run for slug, run in live})
    if not choices:
        return
    with st.expander("Snapshot detail · open positions, recent fills & settled P&L"):
        pick = st.selectbox("Strategy", choices, index=None, placeholder="Select a strategy")
        if pick is None:
            return
        run = choices[pick]
        st.caption(run.path.name)
        positions = (run.summary or {}).get("open_positions")
        st.markdown("**Open positions in this snapshot**")
        if not isinstance(positions, dict):
            st.caption("Open positions unavailable.")
        elif not positions:
            st.caption("No open positions in this snapshot.")
        else:
            st.dataframe([{"Market": ticker, "Net YES contracts": qty} for ticker, qty in positions.items()],
                         hide_index=True, width="stretch")
        fills, pnl = fills_and_pnl(run.path)
        st.markdown("**Latest 15 fills**")
        if fills:
            st.dataframe(fills, hide_index=True, width="stretch")
        else:
            st.caption("Fills unavailable." if fills is None else "No fills in this run.")
        st.markdown("**Cumulative settled P&L**")
        if pnl:
            history = pd.DataFrame(pnl)
            history["Settled (UTC)"] = pd.to_datetime(history["Settled (UTC)"], utc=True, format="mixed")
            st.line_chart(history, x="Settled (UTC)", y="Settled P&L ($)", height=220)
        else:
            st.caption("Settlement history unavailable." if pnl is None else "No traded markets have settled.")


def page(root: Path, data: Path):
    st.title("Trading overview")
    st.caption("Read-only · latest run per strategy · refreshes every 30 seconds")

    @st.fragment(run_every=30)
    def overview():
        now = time.time()
        papers, runs, states, gates = _read(root)
        live = sorted(((slug, run) for (mode, slug), run in runs.items() if mode == "live"),
                      key=lambda item: item[1].path.name.rsplit("-", 2)[-2:], reverse=True)
        reporting = [(slug, run) for slug, run in live if run.status(now) == "Reporting"]

        st.subheader("Live strategies")
        if reporting:
            _table([_row(slug, run, now) for slug, run in reporting])
        else:
            st.info("No live-mode strategy is reporting a fresh snapshot.")
        if not reporting and live:
            slug, run = live[0]
            st.caption("Last live-mode run · historical snapshot")
            _table([_row(slug, run, now)])
        if live:
            st.caption("Live-mode reports do not distinguish real-money runs from dry runs.")

        st.subheader("Paper strategies")
        if papers:
            _table([_row(slug, runs.get(("paper", slug)), now,
                         Service=unit_status(states, f"kalshi-paper@{slug}.service")) for slug in papers])
        else:
            st.info("No paper strategy units are configured.")
        st.caption("Settled P&L is net of fees. Marked equity is strategy bankroll plus marked P&L, not account equity. "
                   "Snapshot fees include unsettled fills.")
        _detail(runs, papers, live)

        if gates:
            with st.expander("Promotion-gate readiness"):
                st.caption("Evidence checks only — not authorization to trade. Live trading also requires an independent "
                           "audit and explicit approval.")
                st.dataframe(pd.DataFrame(gates).drop(columns="Gate blockers"), hide_index=True, width="stretch")
                blockers = {row["Strategy"]: row["Gate blockers"] for row in gates}
                selected = st.selectbox("Why a gate is blocked or unverified", blockers, index=None,
                                        placeholder="Select a strategy")
                if selected is not None:
                    st.write(blockers[selected] if blockers[selected] != "—" else "Both evidence checks passed.")

        health = read_object(data.parent / "health.json") or {}
        checked = number(health.get("checked"))
        current = checked is not None and now - checked <= 600
        names = {**RECORDERS, "Dashboard": "kalshi-dashboard.service", "Health check": "kalshi-health.timer",
                 "S3 upload": "kalshi-s3.timer", "NFL paper": "kalshi-nflpaper.timer"}
        names.update({unit: unit for unit in states or {} if unit.startswith("kalshi-live")})
        services = [{"Service": label, "State": unit_status(states, unit)} for label, unit in names.items()]
        if not current:
            status = "Unavailable or stale"
        elif health.get("ok") is True and all(service["State"] == "Active" for service in services):
            status = "OK"
        else:
            status = "Problems reported"
        with st.expander(f"Service health · {status}"):
            st.dataframe(services, hide_index=True, width="stretch")
            for problem in health.get("problems") or []:
                st.warning(problem)

    overview()
