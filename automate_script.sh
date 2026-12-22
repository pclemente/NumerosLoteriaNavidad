#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "$0")" && pwd)"
draw="$(python3 "$repo_dir/lottery_pipeline.py" scheduled-draw)"
if [[ "$draw" == "navidad" ]]; then
    exec python3 "$repo_dir/lottery_pipeline.py" update navidad --confirm-year 2026
fi
exec python3 "$repo_dir/lottery_pipeline.py" update nino --confirm-year 2027
