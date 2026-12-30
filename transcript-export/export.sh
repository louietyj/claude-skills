#!/usr/bin/env bash
# Zip this session's transcript, tool results and sub-agent transcripts, with an
# HTML page that shows them all in https://claude-jsonl.louietyj.me's viewer.
# Usage: export.sh [session.jsonl]   (default: the most recently written session)
set -uo pipefail

out=/mnt/user-data/outputs/transcript-export.zip
if [ $# -ge 1 ]; then
  p=$(realpath "$1")
else
  cd ~/.claude/projects || { echo "no ~/.claude/projects" >&2; exit 1; }
  # ./ prefix: project dir names start with '-'
  p=$(realpath "$(ls -1t ./*/*.jsonl | head -1)")
fi
id=$(basename "$p" .jsonl)
cd "$(dirname "$p")" || exit 1

mkdir -p "$(dirname "$out")" && rm -f "$out"
items=("$id.jsonl")
[ -d "$id" ] && items+=("$id")
zip -qr "$out" "${items[@]}" || exit 1

# Best effort: a failure leaves the zip without its page.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if curl -fsS -m 30 --retry 3 -o "$tmp/jsonl2html.mjs" https://claude-jsonl.louietyj.me/jsonl2html.mjs \
   && node "$tmp/jsonl2html.mjs" "$p" -o "$tmp/$id.html" >/dev/null; then
  zip -qj "$out" "$tmp/$id.html"
else
  echo "no HTML page (error above); the zip itself opens at https://claude-jsonl.louietyj.me" >&2
fi
unzip -l "$out"
