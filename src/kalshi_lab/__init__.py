import importlib
import sys

COMMANDS = {
    "record": ("kalshi_lab.recorder.main", "main"),
    "backfill": ("kalshi_lab.data.backfill", "main"),
    "backtest": ("kalshi_lab.backtest", "main"),
    "paper": ("kalshi_lab.live.run", "paper"),           # server: run deploy/paper/<id>.json (systemd template)
    "live": ("kalshi_lab.live.run", "live"),
    "promote": ("kalshi_lab.promote", "main"),
    "dashboard": ("kalshi_lab.dashboard.launch", "main"),
    "test": ("kalshi_lab.remote", "test"),          # laptop: sync + smoke on server + queue quick/full
    "jobs": ("kalshi_lab.remote", "jobs"),          # list background jobs (runs on the server)
    "wait": ("kalshi_lab.remote", "wait_cmd"),      # research server: wait up to 9 min for a queued test job
    "agents-run": ("kalshi_lab.agents", "main"),    # research server: today's batch of autonomous strategy agents
    "research-loop": ("kalshi_lab.research_loop", "main"),  # research server: bounded, persistent candidate pipeline
    "validate": ("kalshi_lab.validate", "main"),    # server: run one stage
    "enqueue": ("kalshi_lab.jobs", "enqueue"),      # server: queue stages
    "jobs-local": ("kalshi_lab.jobs", "list_jobs"),
    "worker": ("kalshi_lab.jobs", "worker"),        # server: background job loop (systemd)
    "cancel": ("kalshi_lab.jobs", "cancel"),        # server: cancel a queued/running job
    "new": ("kalshi_lab.strategy_dir", "new"),          # create strategies/<slug>/ from the template
    "data": ("kalshi_lab.validate", "data_status"),     # what history exists; dev vs lockbox split
    "audit": ("kalshi_lab.validate", "audit"),          # independent re-run vs the ledger (before live)
    "pull": ("kalshi_lab.remote", "pull"),              # download a series' data from S3 to this machine
    "s3-push": ("kalshi_lab.storage", "push"),          # trading server, hourly: upload to S3, trim old recordings
    "s3-pull": ("kalshi_lab.storage", "pull_all"),      # research server: sync all data from S3, set permissions
    "models-pull": ("kalshi_lab.storage", "models_pull"),  # trading server, hourly: monthly model refits from S3
    "books-download": ("kalshi_lab.data.books", "main"),  # research server: historical order books (Predexon)
    "research-merge": ("kalshi_lab.research_sync", "merge"),  # trading server: take in the research server's results
    "paper-start": ("kalshi_lab.paper_ctl", "start"),  # laptop: paper trade a registry strategy on the server
    "paper-stop": ("kalshi_lab.paper_ctl", "stop"),
    "paper-list": ("kalshi_lab.paper_ctl", "list_"),
    "paper-conf": ("kalshi_lab.paper_ctl", "conf"),
    "health": ("kalshi_lab.health", "main"),            # server: are the recorder, feeds and paper traders alive?
    "health-watch": ("kalshi_lab.health", "watch"),     # laptop: notify when the server's health changes
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(f"usage: kalshi-lab {{{','.join(COMMANDS)}}} [args]   (-h on any command for help)")
        sys.exit(1)
    mod, fn = COMMANDS[sys.argv[1]]
    getattr(importlib.import_module(mod), fn)(sys.argv[2:])
