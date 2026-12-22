#!/bin/bash
# For a Claude on the computer with the mic: starts the local server and opens its page, unless
# they're up already, then runs setup.sh --local, which prints the guide. Prints no key or token.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
STATE="$HOME/.intercom"
LOG="$STATE/local-server.log"
URL=http://127.0.0.1:8765
PY="$STATE/local-venv/bin/python"
[ -x "$PY" ] || PY="$STATE/local-venv/Scripts/python"
[ -x "$PY" ] || { echo "no $STATE/local-venv: install first (local/README.md)" >&2; exit 1; }

up() { curl -fs -m 2 --noproxy '*' "$URL/health" >/dev/null 2>&1; }

if ! up; then
  echo "starting the server: the models take up to a minute to load"
  nohup "$PY" -u "$HERE/server.py" >"$LOG" 2>&1 </dev/null &
  pid=$!
  until up; do
    kill -0 "$pid" 2>/dev/null || { echo "the server stopped:" >&2; tail -20 "$LOG" >&2; exit 1; }
    sleep 1
  done
fi

page="$URL/#k=$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["device_token"])' "$STATE/local-server.json")"
echo "server up at $URL"
# One page serves every room, and a second would take the mic from it.
if curl -fs -m 2 --noproxy '*' "$URL/health" | grep -q '"page_open": true'; then echo "its page is already open"
elif [ "$(uname)" = Darwin ] && open -a "Google Chrome" "$page"; then echo "its page is open in Chrome"
elif command -v xdg-open >/dev/null && xdg-open "$page" >/dev/null 2>&1; then echo "its page is open in the browser"
else echo "couldn't open its page: the user opens the address in $LOG in Chrome"; fi

exec bash "$HERE/../setup.sh" --local --endpoint "$URL"
