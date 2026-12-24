#!/bin/bash
# Apply the current uv.lock (after `git pull` or an edited pin), restart, check health.
#   scripts/upgrade.sh --check            list installed packages that have newer releases
#   scripts/upgrade.sh                    apply uv.lock, restart (when it runs), health check
#   scripts/upgrade.sh --cooldown-days N  cooling-off for a uv.lock created here (default 7)
# Routine updates: `decidectl update` (cooling-off, tests, self-test, rollback).
set -euo pipefail
source "$(dirname "$0")/common.sh"

CHECK=0
COOLDOWN_DAYS=7
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --cooldown-days) [ $# -ge 2 ] || die "--cooldown-days needs a number of days"; COOLDOWN_DAYS="$2"; shift 2 ;;
    *) die "unknown option: $1" ;;
  esac
done
[[ "$COOLDOWN_DAYS" =~ ^[0-9]+$ ]] || die "--cooldown-days takes a whole number of days, got: $COOLDOWN_DAYS"
UV="$(uv_bin)" || die "could not set up uv (see above)"
lock_project
cd "$PROJECT"

if [ "$CHECK" -eq 1 ]; then
  "$UV" pip list --outdated --python "$PROJECT/.venv/bin/python" 2>/dev/null || true
  exit 0
fi
ensure_locks "$COOLDOWN_DAYS"
say "Applying uv.lock"
sync_env "$COOLDOWN_DAYS"
"$PROJECT/.venv/bin/decision-mcp-server" --check-config
if [ -f "$PLIST" ] && ! launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  say "The server was stopped, and stays stopped. To start it: ./decidectl start"
  exit 0
fi
"$PROJECT/scripts/decision-server.sh" restart
"$PROJECT/scripts/health-check.sh"
