#!/usr/bin/env bash
# Local auto-sync script for cron or Unraid User Scripts.
# NOT enabled automatically. Example crontab (weekly, Wednesdays 06:30):
#   30 6 * * 3 /path/to/ValorantArchive/deploy/cron-sync.sh
set -euo pipefail

LOG_DIR="${VALARCHIVE_LOG_DIR:-$HOME/.local/state/valarchive}"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/sync-$(date +%Y-%m-%d).log"

# With Docker, swap the line below for:
#   docker compose -f /path/to/ValorantArchive/docker-compose.yml run --rm valarchive sync
exec valarchive sync >> "$LOG_FILE" 2>&1
