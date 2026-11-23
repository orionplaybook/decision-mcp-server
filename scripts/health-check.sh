#!/bin/bash
# Health and auth check, suitable for a nightly job. Exit 0 = all good.
#   scripts/health-check.sh [base-url]        default: from the config, e.g. http://127.0.0.1:8110
# Prints one "ok|fail <check> <detail>" line per check.
set -uo pipefail
source "$(dirname "$0")/common.sh"

BASE="${1:-$(server_url)}"
rc=0
check() { printf '%s\t%s\t%s\n' "$1" "$2" "$3"; [ "$1" = ok ] || rc=1; }

body="$(curl -sS --max-time 10 -w '\n%{http_code}' "$BASE/health" 2>&1)"
code="${body##*$'\n'}"; body="${body%$'\n'*}"
if [ "$code" = 200 ] && printf '%s' "$body" | grep -q '"status":"ok"'; then
  check ok decision.health "HTTP 200"
else
  check fail decision.health "HTTP ${code:-none} (${body:0:200})"
fi
if printf '%s' "$body" | grep -q '"authorized":true'; then
  check ok decision.backend "reachable, API key accepted"
else
  check fail decision.backend "$(printf '%s' "$body" | sed -E 's/.*"backend":(\{[^}]*\}).*/\1/')"
fi
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' "$BASE/mcp")"
[ "$code" = 401 ] && check ok decision.token-required "HTTP 401 without a token on /mcp" \
                  || check fail decision.token-required "HTTP $code without a token on /mcp (expected 401)"
exit $rc
