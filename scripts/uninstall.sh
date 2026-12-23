#!/bin/bash
# Remove the launchd agents (service and weekly update).
#   scripts/uninstall.sh                 stop and remove the agents; keep tokens, keys, logs, venv
#   scripts/uninstall.sh --purge         also delete the venv/uv/Python in this folder, the logs and
#                                        the token store (the backend key and client config stay)
set -euo pipefail
source "$(dirname "$0")/common.sh"

PURGE=0
for a in "$@"; do
  case "$a" in
    --purge) PURGE=1 ;;
    *) die "unknown option: $a (only --purge)" ;;
  esac
done

# Resolved while the service's plist (and the config it names) is still in place.
TOKENS=""
if [ "$PURGE" -eq 1 ] && [ -x "$PROJECT/.venv/bin/python" ]; then
  TOKENS="$("$PROJECT/.venv/bin/python" -P - "$PROJECT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from decisionserver.config import load_config
print(load_config().server.tokens_file)
PY
)" || die "cannot read the service config; nothing was removed"
fi

for l in "$LABEL" "$LABEL.update"; do
  launchctl bootout "gui/$(id -u)/$l" 2>/dev/null && say "stopped $l" || true
  rm -f "$HOME/Library/LaunchAgents/$l.plist"
done
say "removed the launchd agents"

if [ "$PURGE" -eq 1 ]; then
  if [ -n "$TOKENS" ] && [ -f "$TOKENS" ]; then
    rm -f "$TOKENS" "$(dirname "$TOKENS")/.tokens.json.lock"
    say "deleted $TOKENS"
  fi
  rm -rf "$PROJECT/.venv" "$PROJECT/.tools" "$PROJECT/.python" "$PROJECT/.uv-cache" "$PROJECT/.previous" "$PROJECT/.previous.new"
  if [ -d "$LOG_DIR" ]; then
    if [ "$(basename "$LOG_DIR")" = "decision-mcp-server" ]; then
      rm -rf "$LOG_DIR"  # this service's own folder (the default)
    else
      # A shared folder: only files that are unmistakably ours; the generic names are left.
      (cd "$LOG_DIR" && rm -f decision-mcp-server.log decision-mcp-server.log.*)
      say "kept $LOG_DIR and its launchd.log, update.log, update-status.json and update-backup/:"
      say "  they may belong to other programs in that shared folder; delete them yourself if they are ours"
    fi
  fi
  say "purged environment and logs"
fi
say "If you registered it with Claude Code (decidectl connect), remove that too:  claude mcp remove --scope user decision"
