# Shared settings for the scripts in this folder. Sourced, not run.
# Everything the service needs lives in this project folder: uv (.tools), Python (.python),
# the virtualenv (.venv) and uv's cache (.uv-cache).

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="${DECISION_MCP_LABEL:-local.decision-mcp-server}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
# The log folder is [server] log_dir of the effective config ($DECISION_MCP_CONFIG, config.toml,
# config.local.toml). Before the environment exists (a first install) the default is used;
# install.sh reads it again once the environment is set up.
config_log_dir() {
  if [ -x "$PROJECT/.venv/bin/python" ] && "$PROJECT/.venv/bin/python" -P -c '
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from decisionserver.config import load_config
print(load_config().server.log_dir)' "$PROJECT" 2>/dev/null; then
    return
  fi
  printf '%s\n' "$HOME/Library/Logs/decision-mcp-server"
}
LOG_DIR="$(config_log_dir)"
# uv and Python: the versions here, or the newer ones `decidectl update` has moved this machine to
# (runtime.lock, machine-local). A uv there counts only with its file hashes next to it, and a Python
# only if it is of the minor version in pyproject.toml.
UV_BUILTIN="0.14.0"  # its hashes: scripts/uv-requirements.txt
runtime_pin() { sed -n "s/^$1=\([0-9.]*\)\$/\1/p" "$PROJECT/runtime.lock" 2>/dev/null | head -1 || true; }
uv_hashes() { sed -n 's/^uv-hash=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$PROJECT/runtime.lock" 2>/dev/null || true; }
UV_VERSION="$UV_BUILTIN"
if [ -n "$(uv_hashes)" ]; then UV_VERSION="$(printf '%s\n' "$UV_BUILTIN" "$(runtime_pin uv)" | sort -V | tail -1)"; fi
PYTHON_MINOR="$(sed -n 's/^requires-python = "==\([0-9]*\.[0-9]*\)\.\*".*/\1/p' "$PROJECT/pyproject.toml" 2>/dev/null || true)"
PYTHON_PIN="$(runtime_pin python)"
if [ -n "$PYTHON_PIN" ] && [ "${PYTHON_PIN%.*}" = "$PYTHON_MINOR" ]; then export UV_PYTHON="$PYTHON_PIN"; fi
export UV_PYTHON_INSTALL_DIR="$PROJECT/.python"
export UV_CACHE_DIR="$PROJECT/.uv-cache"
export UV_PYTHON_PREFERENCE="only-managed"
export UV_PYTHON_INSTALL_BIN=0  # no python3.x links in ~/.local/bin: the Python stays in .python
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# The pinned uv as pip requirements, with its hashes.
uv_requirements() {
  if [ "$UV_VERSION" = "$UV_BUILTIN" ]; then cat "$PROJECT/scripts/uv-requirements.txt"; return; fi
  printf 'uv==%s' "$UV_VERSION"
  uv_hashes | while read -r h; do printf ' --hash=%s' "$h"; done
  printf '\n'
}

# Install uv into a folder with pip, from the system Python. Only a file with one of the hashes in
# the requirements is accepted: one added to that release later is refused.
install_uv() {  # folder, requirements file
  /usr/bin/python3 -m venv "$1" >&2 || { warn "could not create $1"; return 1; }
  "$1/bin/pip" install -q --disable-pip-version-check --require-hashes --only-binary :all: \
    --no-deps --force-reinstall -r "$2" >&2
}

uv_bin() {
  # DECISION_MCP_UV names a uv to use as is (the tests use it for a stand-in).
  if [ -n "${DECISION_MCP_UV:-}" ]; then printf '%s\n' "$DECISION_MCP_UV"; return; fi
  # Always the project-local copy, installed with pip into .tools from the system Python and
  # pinned by hash: a uv found on PATH is not used (nothing would check what it is).
  local uv="$PROJECT/.tools/bin/uv"
  if [ ! -x "$uv" ] || [ "$("$uv" --version 2>/dev/null | awk '{print $2}')" != "$UV_VERSION" ]; then
    say "Setting up uv $UV_VERSION in $PROJECT/.tools" >&2
    mkdir -p "$PROJECT/.tools"
    uv_requirements > "$PROJECT/.tools/uv-requirements.txt"
    install_uv "$PROJECT/.tools" "$PROJECT/.tools/uv-requirements.txt" \
      || { warn "could not install uv $UV_VERSION"; return 1; }
    [ "$("$uv" --version 2>/dev/null | awk '{print $2}')" = "$UV_VERSION" ] \
      || { warn "$uv is not uv $UV_VERSION after installing it"; return 1; }
  fi
  printf '%s\n' "$uv"
}

# uv.lock is local to this machine (never committed). A missing one is resolved here, counting
# only releases at least $1 days old: the same cooling-off that `decidectl update` applies.
# To reproduce another machine's exact versions, copy its uv.lock here first.
cutoff_date() {  # days -> the UTC time that many days ago, as uv's --exclude-newer takes it
  date -u -v-"${1:-7}"d +%Y-%m-%dT%H:%M:%SZ
}

# Install uv.lock exactly. --exclude-newer holds the build tools uv fetches (to build this
# project, or a package without a wheel) to the same cooling-off as the packages.
sync_env() {  # cooldown days
  local UV="${UV:-}"
  [ -n "$UV" ] || UV="$(uv_bin)" || return 1
  (cd "$PROJECT" && "$UV" sync --frozen --all-groups --quiet --exclude-newer "$(cutoff_date "${1:-7}")")
}

# One install or update at a time: the same lock file as `decidectl update` (an flock on the
# open file, held until this script exits).
lock_project() {
  exec 9>>"$PROJECT/.update.lock"
  # -I: an isolated interpreter (no current folder on sys.path); /usr/bin/python3 is 3.9.
  /usr/bin/python3 -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null \
    || die "an update or install is already running"
}

ensure_locks() {  # cooldown days (whole number)
  local days="${1:-7}" cutoff UV="${UV:-}"
  [ -n "$UV" ] || UV="$(uv_bin)" || return 1
  if [ -f "$PROJECT/uv.lock" ] && ! (cd "$PROJECT" && "$UV" lock --check --exclude-newer "$(cutoff_date "$days")" --quiet >/dev/null 2>&1); then
    # pyproject.toml changed (a git pull) since uv.lock was made: add what it needs, keeping every
    # other pin, from releases before the cutoff. Otherwise `uv sync --frozen` would install the
    # old set silently.
    say "uv.lock does not match pyproject.toml: updating it (pins kept; new packages from before $(cutoff_date "$days"))"
    (cd "$PROJECT" && "$UV" lock --exclude-newer "$(cutoff_date "$days")" --quiet)
  fi
  if [ ! -f "$PROJECT/uv.lock" ]; then
    cutoff="$(cutoff_date "$days")"
    say "No uv.lock on this machine: resolving packages released before $cutoff ($days-day cooling-off)"
    (cd "$PROJECT" && "$UV" lock --quiet --exclude-newer "$cutoff")
  fi
}

# Base URL from the config (config.local.toml overrides config.toml).
server_url() {
  "$PROJECT/.venv/bin/python" -P - "$PROJECT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/src")
from decisionserver.config import base_url, load_config
print(base_url(load_config().server))
PY
}

wait_healthy() {  # seconds
  local url; url="$(server_url)"
  for _ in $(seq 1 "${1:-60}"); do
    if curl -fsS --max-time 2 "$url/health" >/dev/null 2>&1; then
      curl -fsS "$url/health"; echo; return 0
    fi
    sleep 1
  done
  return 1
}
