#!/bin/bash
# Install decision-mcp-server as a launchd user agent (starts at login, restarted if it dies).
#
#   scripts/install.sh                   set up the environment and start
#   scripts/install.sh --no-start        set everything up but leave the agent unloaded
#   scripts/install.sh --cooldown-days N cooling-off for a uv.lock created here (default 7)
#
# uv.lock is local to this machine (never committed). An existing one is used as is; a missing
# one is created here from releases at least N days old (uv lock --exclude-newer), the same
# cooling-off that `decidectl update` applies.
#
# Needs: a Mac (launchd) and a decision backend (LM Studio 0.4.26+ with a decision model, or any
# Jev-compatible /v1/systemone server). Installs nothing system-wide: uv, Python and the
# virtualenv stay in this folder; the agent plist goes to ~/Library/LaunchAgents. Safe to re-run.
set -euo pipefail
source "$(dirname "$0")/common.sh"

START=1
COOLDOWN_DAYS=7
while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) START=0; shift ;;
    --cooldown-days) [ $# -ge 2 ] || die "--cooldown-days needs a number of days"; COOLDOWN_DAYS="$2"; shift 2 ;;
    *) die "unknown option: $1" ;;
  esac
done
[[ "$COOLDOWN_DAYS" =~ ^[0-9]+$ ]] || die "--cooldown-days takes a whole number of days, got: $COOLDOWN_DAYS"
[ "$(uname -s)" = "Darwin" ] || die "macOS required (the service runs as a launchd agent)"

for v in DECISION_BACKEND_URL DECISION_MODEL DECISION_BACKEND_API_KEY; do
  if [ -n "${!v:-}" ]; then
    warn "$v is set here but is not given to the service; put that setting in config.local.toml"
    warn "  (for the key: [backend] api_key_file and \`decidectl backend-key\`)"
  fi
done
UV="$(uv_bin)" || die "could not set up uv (see above)"
lock_project
ensure_locks "$COOLDOWN_DAYS"
say "Installing the pinned environment (uv.lock)"
sync_env "$COOLDOWN_DAYS"
"$PROJECT/.venv/bin/decision-mcp-server" --check-config
LOG_DIR="$(config_log_dir)"  # the environment exists now: read it from the config
# The base config the service will run with: $DECISION_MCP_CONFIG, else the one the installed
# service already uses (a re-run keeps it), else none (the project's config.toml).
CONFIG="$("$PROJECT/.venv/bin/python" -P - "$PROJECT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from decisionserver.config import PROJECT_DIR, config_path
p = config_path()
print("" if p == PROJECT_DIR / "config.toml" else p)
PY
)"
[ -n "$CONFIG" ] && say "Service config: $CONFIG"

mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"
"$PROJECT/.venv/bin/python" -P - "$PROJECT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from decisionserver.config import load_config
from decisionserver.files import ensure_private_dir
c = load_config()
for d in {c.server.tokens_file.parent, c.backend.api_key_file.parent, c.client.config_file.parent}:
    ensure_private_dir(d)  # mode 700 for a folder created here; an existing one is left as is
PY

# The token of this Mac's own command line, so that `decide` and the self-test work right away.
"$PROJECT/.venv/bin/python" -P - "$PROJECT" <<'PY'
import argparse, sys
sys.path.insert(0, sys.argv[1] + "/src")
from decisionserver.ctl import CtlError, ensure_client_token
from decisionserver.mcpclient import ClientError
try:
    ensure_client_token(argparse.Namespace(config=None))
except (CtlError, ClientError) as e:
    sys.exit(f"error: {e}")
PY

# plistlib escapes the paths (a folder name with & or < would break hand-written XML).
# The base config (above) is carried into the job as an absolute path, so the service runs
# with the configuration checked above.
"$PROJECT/.venv/bin/python" -P - "$PLIST" "$LABEL" "$PROJECT" "$LOG_DIR" "$CONFIG" <<'PY'
import os, plistlib, sys
plist, label, project, log_dir, config = sys.argv[1:6]
env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
if config:
    env["DECISION_MCP_CONFIG"] = os.path.realpath(os.path.expanduser(config))
with open(plist, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [f"{project}/.venv/bin/decision-mcp-server"],
        "WorkingDirectory": project,
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
        "StandardOutPath": f"{log_dir}/launchd.log",
        "StandardErrorPath": f"{log_dir}/launchd.log",
    }, f)
PY
plutil -lint "$PLIST" >/dev/null
say "Wrote $PLIST"

if [ "$START" -eq 1 ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  say "Started $LABEL"
  wait_healthy 60 || die "not healthy after 60 s; see $LOG_DIR/decision-mcp-server.log and $LOG_DIR/launchd.log"
fi
if [ "$START" -eq 1 ] && [ -t 0 ] && [ -t 1 ]; then  # from a terminal: ask for the backend's key now
  say
  "$PROJECT/decidectl" setup || warn "the server is installed; finish later with: $PROJECT/decidectl setup"
fi
say
say "Next:"
say "  1. If the backend needs an API key:  $PROJECT/decidectl setup"
say "  2. Check it end to end:  $PROJECT/decidectl selftest"
say "  3. Create a token for each program that will use it:  $PROJECT/decidectl tokens add NAME"
