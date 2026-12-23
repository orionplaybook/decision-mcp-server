#!/bin/bash
# Check what git would commit from this project (tracked files plus new files not ignored):
# no tokens, keys or token stores, no third-party libraries, no model weights, no large binaries.
# Third-party code and models are downloaded at install time, never stored in the repository;
# the lock files (uv.lock, runtime.lock) are machine-local and never committed either.
#
#   scripts/check-repo.sh            check this project folder (run before every commit)
#   scripts/check-repo.sh DIR        check another folder (the public export uses this)
# Exit 0 = clean. Prints one line per check.
set -uo pipefail

DIR="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
cd "$DIR" || exit 2
# Every name stays NUL-delimited from git (or find) to each check, so a name holding any
# character, a newline included, is checked as the file it is.
# Without these files nothing could be checked or recorded and the check would pass: stop instead.
LIST="$(mktemp "${TMPDIR:-/tmp}/check-repo.XXXXXX")" || { echo "cannot create a temporary file" >&2; exit 1; }
FAILED="$(mktemp "${TMPDIR:-/tmp}/check-repo.XXXXXX")" || { echo "cannot create a temporary file" >&2; exit 1; }
rm -f "$FAILED"; trap 'rm -f "$FAILED" "$LIST"' EXIT
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git ls-files -z --cached --others --exclude-standard -- . > "$LIST"
else
  find . -type f -not -path './.git/*' -print0 | while IFS= read -r -d '' f; do printf '%s\0' "${f#./}"; done > "$LIST"
fi
# report() runs at the end of pipelines (a subshell): record failures in a file, not a variable.
report() {  # title, findings on stdin
  local out; out="$(cat)"
  if [ -n "$out" ]; then echo "! $1:"; printf '%s\n' "$out" | sed 's/^/    /' | cut -c1-200; : > "$FAILED"
  else echo "  ok  $1"; fi
}
shown() { local f="${1//$'\n'/\\n}"; printf '%s' "${f//$'\r'/\\r}"; }  # a name on one line
names_matching() {  # ERE, [i for case-insensitive]: the names that match, one per line
  local re="$1" f
  [ "${2:-}" = i ] && shopt -s nocasematch
  while IFS= read -r -d '' f; do
    [[ "$f" =~ $re ]] && { shown "$f"; echo; }
  done < "$LIST"
  shopt -u nocasematch
}

names_matching '(^|/)(\.venv|venv|\.tools|\.python|\.uv-cache|\.previous(\.new)?|site-packages|node_modules|__pycache__|[^/]+\.dist-info|[^/]+\.egg-info)(/|$)' \
  | report "no virtualenvs or installed third-party packages"
names_matching '\.(whl|so|dylib|dll|a|o|tar\.gz|tgz|zip|jar)$' | report "no wheels, archives or compiled libraries"
names_matching '\.(safetensors|gguf|ggml|bin|pt|pth|ckpt|onnx|npz|npy|mlmodel|mlpackage|h5|tflite)$' \
  | report "no model weights"
while IFS= read -r -d '' f; do
  [ -f "$f" ] && [ "$(stat -f %z "$f")" -gt 5242880 ] && printf '%s (%s MB)\n' "$(shown "$f")" "$(( $(stat -f %z "$f") / 1048576 ))"
done < "$LIST" | report "no file larger than 5 MB"
names_matching '(^|/)(tokens\.json|[^/]*\.token|\.env|[^/]*\.env|[^/]*secret[^/]*|[^/]*\.pem|[^/]*\.key|id_rsa[^/]*|\.netrc)$' i \
  | report "no token stores, env files or keys"
names_matching '(^|/)(uv\.lock|runtime\.lock)$' | report "no machine-local lock files (uv.lock, runtime.lock)"
names_matching '(^|/)config\.local\.toml$' | report "no settings of one machine (config.local.toml)"
# Built from pieces so that this file does not match its own patterns.
SECRETS="(vs-[A-Za-z0-9_-]{40,}|dm-[A-Za-z0-9_-]{40,}|hf_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|gh""p_[A-Za-z0-9]{20,}"
SECRETS="$SECRETS|github""_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIV""ATE KEY|\"sha256\": *\"[0-9a-f]{64}\")"
while IFS= read -r -d '' f; do
  [ -f "$f" ] || continue
  name="$(shown "$f")"
  grep -I -n -E "$SECRETS" -- "$f" 2>/dev/null | while IFS= read -r line; do printf '%s:%s\n' "$name" "$line"; done
done < "$LIST" | report "no tokens, API keys, private keys or token hashes in file contents"

[ -s "$LIST" ] || { echo "no files found to check" >&2; exit 1; }
if [ -e "$FAILED" ]; then echo "repository check FAILED"; exit 1; fi
echo "repository check passed: $(tr -cd '\0' < "$LIST" | wc -c | tr -d ' ') files"
