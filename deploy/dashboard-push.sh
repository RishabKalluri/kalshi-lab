#!/usr/bin/env bash
# Deploy the committed dashboard release to the trading host without syncing the trading tree.
set -euo pipefail
host=${1:?usage: bash deploy/dashboard-push.sh ubuntu@host}
cd "$(dirname "$0")/.."
revision=$(git rev-parse HEAD)

git archive "$revision" README.md pyproject.toml uv.lock src/kalshi_lab deploy/dashboard-only.conf |
    ssh -o BatchMode=yes "$host" "set -eu
        test \"\$HOME\" = /home/ubuntu
        test -x ~/kalshi/.venv/bin/python
        for dir in strategies results deploy/paper; do test -d ~/kalshi/\$dir; done
        mkdir -p ~/kalshi-dashboard
        release=\$HOME/kalshi-dashboard/$revision
        staged=\$(mktemp -d ~/kalshi-dashboard/.release.XXXXXXXX)
        trap 'rm -rf \"\$staged\"' EXIT
        tar -xf - -C \"\$staged\"
        mkdir -p \"\$staged\"/{strategies,results,deploy/paper}
        PYTHONPATH=\"\$staged/src\" ~/kalshi/.venv/bin/python -c '
from kalshi_lab.dashboard.trading import page
from kalshi_lab.promote import evaluate_paper_to_live
'
        if [ ! -d \"\$release\" ]; then mv -T \"\$staged\" \"\$release\"; fi
        ln -sfnT \"\$release\" ~/kalshi-dashboard/current
        sudo -n install -D -m 644 \"\$release/deploy/dashboard-only.conf\" /etc/systemd/system/kalshi-dashboard.service.d/dashboard-only.conf
        sudo -n systemctl daemon-reload
        sudo -n systemctl restart kalshi-dashboard.service
        curl --fail --silent --show-error --retry 5 --retry-delay 1 --retry-connrefused http://127.0.0.1:8501/_stcore/health
        printf '\\nDashboard release: %s\\n' '$revision'"
