#!/bin/bash
# Puts `transcribe` on PATH. Idempotent -- re-run it rather than working out
# whether it already ran.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CLI="$HERE/bin/transcribe.py"

fail() {
  printf 'transcribe is NOT ready: %s\n' "$1" >&2
  exit 1
}

[ -f "$CLI" ] || fail "bin/transcribe.py not found -- the skill files are missing."
[ -s "$HERE/soniox.key" ] || [ -n "${SONIOX_API_KEY:-}" ] \
  || fail "no soniox.key in the skill -- it was packaged without the key."
PY=$(command -v python3) || fail "no python3."
FFMPEG="yes"
if ! command -v ffmpeg >/dev/null; then
  { apt-get install -y -q ffmpeg || { apt-get update -q && apt-get install -y -q ffmpeg; }; } >/dev/null 2>&1
  command -v ffmpeg >/dev/null || FFMPEG="no -- videos and big files upload as is"
fi

BIN_DIR=""
for dir in /usr/local/bin /usr/bin "$HOME/.local/bin"; do
  mkdir -p "$dir" 2>/dev/null || true
  if [ -w "$dir" ]; then BIN_DIR="$dir"; break; fi
done
[ -n "$BIN_DIR" ] || fail "no writable directory on PATH for the shim."

cat > "$BIN_DIR/transcribe" <<SHIM_EOF
#!/bin/sh
# transcribe shim -- installed by transcribe/setup.sh, rewritten on every run.
exec "$PY" "$CLI" "\$@"
SHIM_EOF
chmod +x "$BIN_DIR/transcribe"
"$BIN_DIR/transcribe" --help >/dev/null 2>&1 || fail "the shim does not run (python $PY, cli $CLI)."

echo "ready -- \`transcribe\` is on PATH. ffmpeg: $FFMPEG"
