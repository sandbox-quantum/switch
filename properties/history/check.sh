#!/usr/bin/env bash
# Runs both delivery.py and session_activity.py in the server's Python
# environment, merging their JSON reports when `--json` is passed so the fast
# lane's `HistoryCheck` validates both delivery and session-activity tables.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec uv run --project "$HERE/../../core" python "$HERE/run.py" "$@"
