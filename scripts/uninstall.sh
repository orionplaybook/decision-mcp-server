#!/bin/bash
# Remove the launchd agents (service and weekly update).
#   scripts/uninstall.sh                 stop and remove the agents; keep tokens, keys, logs, venv
#   scripts/uninstall.sh --purge         also delete the venv/uv/Python in this folder, the logs and
#                                        the token store (the backend key and client config stay)
set -euo pipefail
source "$(dirname "$0")/common.sh"

NAME="Decisions"  # every server says the same things here: a change goes into all of them
case "$#${1:-}" in 0|1--purge) ;; *) die "unknown option: $* (only --purge)" ;; esac
PURGE=0; if [ "${1:-}" = --purge ]; then PURGE=1; fi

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

HAD=0; if [ -f "$PLIST" ]; then HAD=1; fi
if launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null; then say "$NAME: stopped, and removed from the background services."
elif [ "$HAD" -eq 1 ]; then say "$NAME: removed from the background services (it was stopped)."
else say "$NAME: was not in the background services."; fi
rm -f "$PLIST"
UPDATE_PLIST="$HOME/Library/LaunchAgents/$LABEL.update.plist"
launchctl bootout "gui/$(id -u)/$LABEL.update" 2>/dev/null || true
if [ -f "$UPDATE_PLIST" ]; then
  rm -f "$UPDATE_PLIST"
  say "$NAME: removed its weekly update."
fi

if [ "$PURGE" -eq 0 ]; then
  say "$NAME: kept its settings, tokens, logs and programs (.venv). --purge deletes all but the settings."
  exit 0
fi

if [ -n "$TOKENS" ] && [ -f "$TOKENS" ]; then
  rm -f "$TOKENS" "$(dirname "$TOKENS")/.tokens.json.lock"
  say "deleted $TOKENS"
fi
rm -rf "$PROJECT/.venv" "$PROJECT/.tools" "$PROJECT/.python" "$PROJECT/.uv-cache" "$PROJECT/.previous" "$PROJECT/.previous.new"
[ -n "$TOKENS" ] || warn "$NAME: its programs are gone already, so its tokens were not looked for and stay"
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
say "$NAME: deleted its programs and logs; its settings and the backend's key stay."
say "$NAME: if Claude Code used it, remove it there too: claude mcp remove --scope user decision"
