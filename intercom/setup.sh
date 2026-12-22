#!/bin/bash
# Puts `intercom` on PATH and proves the relay is reachable, printing each
# step as it runs so the caller reads the output as work already done rather
# than a list of things to go and do.
#
# The sandbox reboots between assistant turns but keeps its disk for the length
# of a conversation, so one run covers every later turn. A new conversation gets
# a fresh disk and needs this again.
set -euo pipefail

# --quick [talk|listen]: a session a button woke prints only that mode's guide. Every
# Monitor wake re-reads the whole context, so this shortens every turn, not just the first.
QUICK=0
QUICK_MODE=talk
LOCAL_CONFIG=""
if [ "${1:-}" = "--quick" ]; then
  QUICK=1
  QUICK_MODE="${2:-talk}"
  case "$QUICK_MODE" in talk|listen) ;; *) echo "setup.sh: --quick takes talk or listen, not $QUICK_MODE" >&2; exit 2;; esac
fi

# --local [--endpoint URL] [--token TOKEN]: talk to a local server (local/README.md)
# instead of the relay. Both values are saved to the local config, so later runs
# need neither.
if [ "${1:-}" = "--local" ]; then
  shift
  QUICK=1
  QUICK_MODE=local
  LOCAL_CONFIG="${INTERCOM_CONFIG:-$HOME/.intercom/config.local.json}"
  ENDPOINT="" TOKEN=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --endpoint) ENDPOINT="${2:?--endpoint needs a URL}"; shift 2;;
      --token) TOKEN="${2:?--token needs a value}"; shift 2;;
      *) echo "setup.sh: unknown option $1" >&2; exit 2;;
    esac
  done
fi

find_intercom_py() {
  local candidate
  for candidate in "$(cd "$(dirname "$0")" && pwd)/bin/intercom.py"
  do
    [ -n "$candidate" ] && [ -f "$candidate" ] && \
      { printf '%s' "$candidate"; return 0; }
  done
  candidate=$(find /mnt /opt /home "$HOME" -name intercom.py -path '*intercom*' \
    2>/dev/null | head -1)
  [ -n "$candidate" ] && { printf '%s' "$candidate"; return 0; }
  return 1
}

INTERCOM_PY=$(find_intercom_py) || {
  echo "intercom.py not found -- the skill files are missing." >&2
  echo "Tell the user the skill is not installed." >&2
  exit 1
}

RULE_H='════════'
RULE_S='────────'
TOTAL=3

begin() {  # $1 = step number, $2 = what runs, as displayed
  printf '\n%s[%d/%d] %s\n' "$RULE_S" "$1" "$TOTAL" "$2"
}

end() {  # $1 = step number, $2 = exit status
  printf '%s[%d/%d] end (exit %d)\n' "$RULE_S" "$1" "$TOTAL" "$2"
}

printf '%s INTERCOM SETUP %s\n' "$RULE_H" "$RULE_H"
printf 'What follows is a transcript of %d steps as they ran.\n' "$TOTAL"

begin 1 'install the `intercom` shim'
BIN_DIR=""
# A shim already on PATH is rewritten where it is: one earlier on PATH would hide a new one.
OLD_SHIM=$(command -v intercom 2>/dev/null) || OLD_SHIM=""
if [ -w "$OLD_SHIM" ] && grep -q '^# intercom shim' "$OLD_SHIM"; then
  BIN_DIR=$(dirname "$OLD_SHIM")
fi
for dir in /usr/local/bin /usr/bin "$HOME/.local/bin"; do
  [ -z "$BIN_DIR" ] || break
  mkdir -p "$dir" 2>/dev/null || true
  if [ -w "$dir" ]; then BIN_DIR="$dir"; fi
done
[ -n "$BIN_DIR" ] || { echo "No writable directory on PATH for the shim." >&2; exit 1; }

# Bake in an absolute interpreter path, so a later PATH change cannot break the
# shim. Each candidate is run, not just resolved: a name on PATH can be a stub
# that resolves fine and fails the moment it is called.
PY=""
for name in python3 python; do
  candidate=$(command -v "$name" 2>/dev/null) || continue
  if "$candidate" -c 'import sys' >/dev/null 2>&1; then PY="$candidate"; break; fi
done
[ -n "$PY" ] || { echo "No working python interpreter found." >&2; exit 1; }

if [ -n "$LOCAL_CONFIG" ]; then
  mkdir -p "$(dirname "$LOCAL_CONFIG")"
  "$PY" - "$LOCAL_CONFIG" "$ENDPOINT" "$TOKEN" <<'PY_EOF'
import json, os, sys
path, endpoint, token = sys.argv[1:4]
cfg = {}
if os.path.exists(path):
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
cfg["worker_url"] = endpoint or cfg.get("worker_url") or "http://127.0.0.1:8765"
if not token:       # a server that has run on this computer left its token here
    try:
        with open(os.path.join(os.path.dirname(path), "local-server.json"), encoding="utf-8") as fh:
            token = "" if cfg.get("cli_token") else json.load(fh)["cli_token"]
    except (OSError, ValueError, KeyError):
        pass
if token:
    cfg["cli_token"] = token
with open(path, "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, indent=2)
os.chmod(path, 0o600)
if not cfg.get("cli_token"):
    sys.exit(f"{path} has no cli_token: pass --token with the one the local server printed")
PY_EOF
fi

cat > "$BIN_DIR/intercom" <<SHIM_EOF
#!/bin/sh
# intercom shim -- installed by intercom/setup.sh, rewritten on every run.
${LOCAL_CONFIG:+INTERCOM_CONFIG="$LOCAL_CONFIG" }exec "$PY" "$INTERCOM_PY" "\$@"
SHIM_EOF
chmod +x "$BIN_DIR/intercom"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "warning: $BIN_DIR is not on PATH; run: export PATH=\"$BIN_DIR:\$PATH\"" >&2 ;;
esac

echo "$BIN_DIR/intercom -> $PY $INTERCOM_PY"
end 1 0

# Reach the relay now. A dead relay discovered after Louie has started talking
# is a conversation nobody heard; discovered here it is just a message to him.
begin 2 'intercom health'
rc=0
"$BIN_DIR/intercom" health || rc=$?
end 2 $rc

# The guide rides in this output rather than in SKILL.md: a long SKILL.md read
# with `view` can come back middle-truncated, silently dropping a rule.
GUIDE="$(dirname "$(dirname "$INTERCOM_PY")")/GUIDE.md"
QUICK_HEAD="$(dirname "$GUIDE")/GUIDE-quick-$QUICK_MODE.md"
# The mode's sections are taken from GUIDE.md by heading, so the two never drift.
if [ "$QUICK_MODE" = local ]; then
  QUICK_SECTIONS='The loop: Monitor whenever you have one|Talk mode|Reading the transcript|Ending'
elif [ "$QUICK_MODE" = talk ]; then
  QUICK_SECTIONS='The loop: Monitor whenever you have one|Talk mode|Reading the transcript|The device line|The phone line|Ending'
else
  QUICK_SECTIONS='The loop: Monitor whenever you have one|The gate: listen mode under Monitor|Listen mode: one turn for the whole conversation|Steering or collaborating|Reading the transcript|The device line|Watch notes|Interruptions|Ending'
fi
print_guide() {
  if [ $QUICK -eq 0 ]; then cat "$GUIDE"; return; fi
  cat "$QUICK_HEAD" &&
  awk -v want="^## (${QUICK_SECTIONS})\$" '/^## /{on = ($0 ~ want)} on' "$GUIDE"
}
if [ $QUICK -eq 1 ]; then begin 3 "the $QUICK_MODE-mode guide: $QUICK_HEAD, then GUIDE.md's $QUICK_MODE sections"
else begin 3 "cat $GUIDE"; fi
guide_rc=0
if [ $rc -ne 0 ]; then
  printf 'SKIPPED -- intercom health failed, so nothing can be heard.\n'
elif print_guide; then
  printf '%s END OF GUIDE %s\n' "$RULE_H" "$RULE_H"
else
  guide_rc=1
fi
end 3 $guide_rc

status=READY; [ $rc -eq 0 ] || status=DOWN
printf '\n%s INTERCOM %s %s\n' "$RULE_H" "$status" "$RULE_H"
printf '  [1/3] intercom shim ..... OK -- installed\n'
if [ $rc -ne 0 ]; then
  printf '  [2/3] intercom health ... FAILED\n'
  printf '\nDo NOT start a session. Tell Louie which check failed above.\n'
  exit 1
fi
printf '  [2/3] intercom health ... OK -- relay, secrets, token\n'
if [ $guide_rc -eq 0 ]; then
  printf '  [3/3] guide ........... OK -- printed in full above; do not view or cat it again\n'
else
  printf '  [3/3] guide ........... FAILED -- cat %s in full before starting\n' "$GUIDE"
fi
printf '\nAll three steps are done for the rest of this conversation. This output is a\n'
printf 'transcript of work already done, not a plan: do not re-run this script or\n'
printf '`intercom health`.\n'
if [ "$QUICK_MODE" = local ]; then
  printf '\nNext: build the keyterm list, `intercom start --mode talk`, tell Louie the id,\n'
  printf 'then follow the talk-mode loop in the guide.\n'
elif [ $QUICK -eq 1 ]; then
  printf '\nNext: `intercom join <id>` (the room your routine'"'"'s payload names), then do what\n'
  printf 'its `next` says in your very next response.\n'
else
  printf '\nNext: pick the mode, build the keyterm list, `intercom start --mode ...`,\n'
  printf 'tell Louie the id, then follow that mode'"'"'s loop in the guide.\n'
fi
