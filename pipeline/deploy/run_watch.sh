#!/bin/bash
# One polling pass of the result pipeline — what launchd / cron run every 30 minutes.
#
#   deploy/run_watch.sh                    # all colleges
#   deploy/run_watch.sh --college dtu      # extra args are passed to `python -m resultpipe watch`
#
# Output is appended to data/logs/watch-YYYY-MM.log (the pipeline's own detailed log is
# data/logs/pipeline.log). Overlapping runs are harmless: the runner takes a lock and a second
# pass exits with "locked". Exit code = the watch command's exit code.
set -uo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PIPELINE_DIR" || exit 1

# launchd/cron start with a minimal environment: make Homebrew tools (ocrmypdf, if installed)
# visible and make sure HOME is set so Modal finds ~/.modal.toml.
export PATH="$PIPELINE_DIR/.venv/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export HOME="${HOME:-$(/usr/bin/dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}')}"
export PYTHONUNBUFFERED=1

mkdir -p data/logs
LOG="data/logs/watch-$(date +%Y-%m).log"

{
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') watch start $*"
  "$PIPELINE_DIR/.venv/bin/python" -m resultpipe watch "$@"
  rc=$?
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') watch exit $rc"
} >>"$LOG" 2>&1

exit "${rc:-1}"
