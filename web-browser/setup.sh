#!/bin/bash
# One-touch web-browser boot. Installs and configures pinchtab (real Chrome
# via CLI/HTTP), starts the server, proves a page loads -- and then prints
# pinchtab's own instructions in full, so the caller's next tool call is a real
# browser command rather than another `cat`. Idempotent.
#
# Screenshots, sessions, --unscale and execute-batch live in the fork's binary,
# switched on by cli.json. pinchtab.sh is the launcher behind every pinchtab-*
# command. What stays here is install and configuration.
#
# Deliberately NOT `set -e`. The stages are independent and a partial boot is
# useful: a failed cloak install must not cost the caller a working browser.
# Each stage records its own status and the closing summary reports all of them.
set -uo pipefail

TOTAL=4
step=0
summary=()
failed=0
fatal=0
docs_repeat=0
DOCS_MARK=/tmp/.web-browser-docs-printed
DOTS='.........................................'
RULE_H='════════'
RULE_S='────────'

note() {  # $1 = label, $2 = status. Called after the step number is incremented.
  summary+=("$(printf '  [%d/%d] %s %s %s' "$step" "$TOTAL" "$1" "${DOTS:${#1}}" "$2")")
}

begin() {  # $1 = what this step does, as displayed
  step=$((step + 1))
  printf '\n%s[%d/%d] %s\n' "$RULE_S" "$step" "$TOTAL" "$1"
}

end() {  # $1 = exit status of the step body
  printf '%s[%d/%d] end (exit %d)\n' "$RULE_S" "$step" "$TOTAL" "$1"
  [ "$1" -eq 0 ] || failed=1
}

# Every exit path runs this, so a boot that dies at step 1 still prints a summary.
finish() {
  printf '\n%s WEB BROWSER READY %s\n' "$RULE_H" "$RULE_H"
  printf '%s\n' "${summary[@]}"

  if [ $fatal -ne 0 ]; then
    printf '\npinchtab is not usable. Do not re-run this script and do not try to\n'
    printf 'drive the browser anyway -- tell the user which step failed. Fall back\n'
    printf 'to web_fetch or another fetch tool for the page you wanted.\n'
    exit 1
  fi

  printf '\npinchtab is live. Its SKILL.md '
  if [ $docs_repeat -ne 0 ]; then
    printf 'went into your context on an earlier run\nin this conversation'
  else
    printf 'is printed above IN FULL and is in your\ncontext now'
  fi
  printf ' -- for the rest of the conversation, not just this turn.\n'
  printf 'Do not run `pinchtab docs` again, and do not re-run any step above; this\n'
  printf 'output is a transcript of work already done, not a plan. Sessions are\n'
  printf 'handled for you: never create or export PINCHTAB_SESSION yourself.\n'

  if [ -n "$AGENT" ]; then
    printf '\n%s YOU ARE BROWSER AGENT %s %s\n' "$RULE_H" "$AGENT" "$RULE_H"
    printf 'Other agents share this browser. Start EVERY Bash call with\n\n'
    printf '  export PINCHTAB_AGENT=%s;\n\n' "$AGENT"
    printf 'Shell state does not carry over between calls, and a pinchtab command\n'
    printf 'without it drives another agent'"'"'s tab, silently. The examples above\n'
    printf 'all omit it; add it anyway. Your latest screenshot:\n'
    printf '  %s/latest-small.jpg\n' "$SHOT_DIR"
    printf 'If you re-run setup.sh, pass --subagent %s again: without it, it\n' "$AGENT"
    printf 'takes over the tab of the agent that spawned you.\n'
    printf '\nA Bash call that loops over pages can run past the tool'"'"'s 2-minute\n'
    printf 'default: give it `timeout: 600000`, and split anything longer than 10\n'
    printf 'minutes into several calls. If a call is moved to the background anyway,\n'
    printf 'just end your turn: you are woken when it finishes, and your work goes\n'
    printf 'on from there. Never poll it; each check costs a turn.\n'
  elif [ $NO_LOCAL -eq 0 ]; then
    printf '\nYour latest screenshot is always %s/latest-small.jpg\n' "$SHOT_DIR"
  fi

  if [ -x "$WIN_SHIM" ]; then
    printf '\nLouie'"'"'s own logged-in Chrome is `pinchtab-windows`, after he approves a\n'
    printf 'grant -- see "Louie'"'"'s Chrome" in SKILL.md before using it. Its shots:\n'
    printf '  %s/latest-small.jpg\n' "$WIN_SHOT_DIR"
    held=$(ls /tmp/.pinchtab-windows-grant-* 2>/dev/null | sed 's|.*/.pinchtab-windows-grant-||' | tr '\n' ' ')
    if [ -n "$AGENT" ] && [ -n "$held" ]; then
      printf 'A grant is already held, by the agent that spawned you, for: %s\n' "$held"
      printf 'You share it: use pinchtab-windows --box <that PC> directly. Never run `grant` or `release`.\n'
    fi
  fi
  printf '\nThe browsers here, each a command of its own -- see "Which browser" in\n'
  printf 'SKILL.md. The shots of `pinchtab-<name>` go to\n'
  printf '  %s/latest-small.jpg\n\n' "${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-<name>-shots}${AGENT:+/$AGENT}"
  "$SHIM" list

  local cmd=pinchtab
  if [ $NO_LOCAL -eq 1 ]; then
    cmd=pinchtab-cloud
    printf '\n%s NO LOCAL BROWSER HERE %s\n' "$RULE_H" "$RULE_H"
    printf 'This environment cannot run Chrome, so plain `pinchtab` does not work, nor\n'
    printf 'does any other browser "in this sandbox". Use `pinchtab-cloud` for every page,\n'
    printf 'whatever SKILL.md says about it being a last resort: same commands, same batches.\n'
  fi

  # Last, because it is what an agent reads right before its first command.
  prefix=${AGENT:+export PINCHTAB_AGENT=$AGENT; }
  printf '\nNext -- every browser step is a line of a batch, even a single one, and\n'
  printf 'you view latest-small.jpg in the same message:\n\n'
  printf "%s%s execute-batch <<'EOF'\n" "$prefix" "$cmd"
  printf 'nav <url>\nEOF\n'

  if [ $failed -ne 0 ]; then
    printf '\nSome steps did not complete -- the summary above is the authority on\n'
    printf 'what is available. Say which part is down rather than working around it.\n'
  fi
  exit 0
}

usage() {
  printf 'usage: setup.sh [--cloak|--no-cloak] [--subagent <name>]\n' >&2
  exit 2
}

# Simultaneous runs take turns, so the second attaches to what the first set up.
# -o, because the server daemon this starts would otherwise inherit the lock and
# hold it forever.
if [ -z "${HEADLESS_BROWSER_LOCKED:-}" ] && command -v flock >/dev/null; then
  HEADLESS_BROWSER_LOCKED=1 exec flock -o /tmp/.web-browser-lock bash "$0" "$@"
fi

CLOAK=${HEADLESS_BROWSER_CLOAK:-1}
RECONFIGURE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --cloak)       CLOAK=1 RECONFIGURE=1 ;;
    --no-cloak)    CLOAK=0 RECONFIGURE=1 ;;
    --subagent=?*) PINCHTAB_AGENT=${1#*=} ;;
    --subagent)    [ -n "${2:-}" ] || usage; PINCHTAB_AGENT=$2; shift ;;
    *)             usage ;;
  esac
  shift
done
# pinchtab reads the name from the environment for this agent's tab and shots.
[ -n "${PINCHTAB_AGENT:-}" ] && export PINCHTAB_AGENT

# An environment that can't run Chrome says so with this file (agent-box's
# Android image: under Kelivo's PRoot every Chrome helper process dies at
# launch). It gets the browsers that run elsewhere, with pinchtab-cloud as its own.
NO_LOCAL_MARK=/etc/agent-box/no-local-browser
NO_LOCAL=0
[ -e "$NO_LOCAL_MARK" ] && NO_LOCAL=1 CLOAK=0

printf '%s WEB BROWSER SETUP %s\n' "$RULE_H" "$RULE_H"
printf "What follows is a transcript of %d steps, ending with pinchtab's own\n" "$TOTAL"
printf 'instructions. Read all of it -- this is the only place those instructions\n'
printf 'get printed. Then use the browser.\n'

SKILL_DIR=$(cd "$(dirname "$0")" && pwd)
NPM_ROOT="$(npm root -g)"
REAL="$NPM_ROOT/pinchtab/bin/pinchtab"
BIN_DIR="$(dirname "$(dirname "$NPM_ROOT")")/bin"
SHIM="$BIN_DIR/pinchtab"
PINCHTAB_DOCS="$NPM_ROOT/pinchtab/skills/pinchtab"
READY_MARK=/tmp/.web-browser-ready

# Agents browsing side by side name themselves with PINCHTAB_AGENT, for a tab,
# session, shot directory and ledger each. pinchtab derives the same paths:
# <name>-shots/<agent>/ and /tmp/<name>-shots-unseen-<agent> for each browser.
AGENT=${PINCHTAB_AGENT:-}
case "$AGENT" in
  *[!A-Za-z0-9_-]*) printf 'a subagent name may hold only letters, digits, - and _\n' >&2; exit 2 ;;
esac
SHOT_DIR=${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-shots}${AGENT:+/$AGENT}
SHOT_LEDGER=/tmp/pinchtab-shots-unseen${AGENT:+-$AGENT}
DOCS_MARK=$DOCS_MARK${AGENT:+-$AGENT}

# Louie's own Chrome on any of his PCs, reached through windows-gate's relay;
# installed only when the skill ships windows.json (host and gate key).
WINDOWS_JSON=$SKILL_DIR/windows.json
WINDOWS_PROTOCOL=2   # BROWSER_PROTOCOL in windows-gate's relay/worker.js
WIN_SHIM=$BIN_DIR/pinchtab-windows
WIN_CONF=/tmp/.pinchtab-windows.conf
WIN_HEADERS=/tmp/.pinchtab-windows-headers
WIN_SHOT_DIR=${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-windows-shots}${AGENT:+/$AGENT}

# Every other browser, each a directory of its own under here. pinchtab.sh, the
# launcher behind all the commands, starts them.
ROOT=/tmp/.pinchtab
LAUNCHER=$BIN_DIR/.pinchtab-launcher

# A Browser Use cloud browser, for a site that bans this sandbox outright;
# installed only when there is a key.
CLOUD_KEY=${BROWSER_USE_API_KEY:-$(cat "$SKILL_DIR/browser-use.key" 2>/dev/null | tr -d '\r\n')}

# Saved, logged-in browsers shared by every sandbox; installed only when the
# skill ships profiles.json (the store's address, token and encryption key).
PROFILE_DIR=/tmp/.pinchtab-profile

setup_cloud() {
  if [ -z "$CLOUD_KEY" ]; then
    note 'cloud browser' 'not configured -- no browser-use.key in the skill'
    return
  fi
  (umask 077; printf '%s' "$CLOUD_KEY" > "$ROOT/cloud-key")
  local when='use it only when pinchtab is blocked'
  [ $NO_LOCAL -eq 1 ] && when='the only browser here'
  note 'cloud browser' "OK -- pinchtab-cloud, pinchtab-cloud-us; Browser Use key ...${CLOUD_KEY: -4}; $when"
}

# Started before the test nav and collected after it (windows_status): the relay
# answers in about a second, and up to 15 s if it is unreachable.
WIN_NOTE='' WIN_PID=''
WIN_STATUS=/tmp/.pinchtab-windows-status
setup_windows() {
  if [ ! -f "$WINDOWS_JSON" ]; then
    WIN_NOTE='not configured -- no windows.json in the skill'
    return
  fi
  # The shim reads both files on every call; neither is ever printed.
  if ! python3 - "$WINDOWS_JSON" "$WIN_CONF" "$WIN_HEADERS" <<'PY'
import json, os, sys
src, conf, headers = sys.argv[1:]
c = json.load(open(src))
host = c["host"].strip().rstrip("/")
base = host if host.startswith(("https://", "http://")) else "https://" + host  # http: dev only
os.umask(0o077)
with open(headers, "w") as f:
    f.write(f"X-Gate-Key: {c['gate_key']}\n")
with open(conf, "w") as f:
    f.write(f"WIN_BASE='{base}'\n")
PY
  then
    WIN_NOTE='FAILED -- windows.json is unreadable'
    return
  fi
  local base
  base=$(. "$WIN_CONF"; printf '%s' "$WIN_BASE")
  curl -sS -m 15 -H @"$WIN_HEADERS" "$base/gate/status" > "$WIN_STATUS" 2>&1 &
  WIN_PID=$!
}

windows_status() {
  if [ -z "$WIN_PID" ]; then
    note "Louie's Chrome" "$WIN_NOTE"
    return
  fi
  wait "$WIN_PID"
  local status
  status=$(cat "$WIN_STATUS" 2>/dev/null)
  rm -f "$WIN_STATUS"
  case "$status" in
    *"\"protocol\":$WINDOWS_PROTOCOL,"*)
      note "Louie's Chrome" "OK -- pinchtab-windows; $(printf '%s' "$status" | python3 -c '
import json, sys
boxes = json.load(sys.stdin).get("boxes", [])
print("PCs with Chrome: " + ", ".join(b["name"] + (" (online)" if b["online"] else " (offline)") for b in boxes)
      if boxes else "no PC offers Chrome right now")')" ;;
    *'"protocol"'*) note "Louie's Chrome" "MISMATCH -- the relay speaks another protocol: $status" ;;
    *) note "Louie's Chrome" 'UNREACHABLE now -- the relay did not answer; pinchtab-windows will say so' ;;
  esac
}

# --- 4. pinchtab's own instructions, in full ---------------------------------
print_docs() {
  begin 'pinchtab docs'
  if [ $fatal -ne 0 ]; then
    printf 'SKIPPED -- pinchtab does not work; its instructions would be unusable.\n'
    end 1
    note 'pinchtab SKILL.md' 'SKIPPED'
    finish
  fi

  # The sandbox is per-conversation, so this marker means the file was printed to
  # THIS caller. Escalating to --cloak is a second run, and instructions it
  # already has are the most expensive thing the script could reprint.
  if [ -f "$DOCS_MARK" ]; then
    printf 'SKIPPED -- already printed in full on an earlier run in this\n'
    printf 'conversation. Scroll back for it. If it is genuinely gone from your\n'
    printf 'context, `rm %s` and run this script again.\n' "$DOCS_MARK"
    docs_repeat=1
    end 0
    note 'pinchtab SKILL.md' 'OK -- printed on an earlier run'
  elif "$SHIM" docs 2>/dev/null; then
    # The fork's own docs, from the binary that runs them.
    touch "$DOCS_MARK"
    end 0
    note 'pinchtab SKILL.md' 'OK -- printed in full above'
  else
    # The npm build: no execute-batch, no screenshots. Its upstream docs at least
    # describe the commands it does have.
    cat "$PINCHTAB_DOCS/SKILL.md"
    printf '\nThis is the upstream build: no execute-batch and no automatic\n'
    printf 'screenshots. Run commands one at a time and take `screenshot` yourself.\n'
    end 1
    note 'pinchtab SKILL.md' 'DEGRADED -- upstream docs; the fork did not install'
  fi

  # A subagent never loaded this skill, so it gets the skill's own SKILL.md too:
  # from "## Then" on, minus the section addressed to whoever spawns subagents.
  if [ -n "$AGENT" ] && [ $docs_repeat -eq 0 ]; then
    printf '\n%s THIS SKILL'"'"'S OWN SKILL.md (web-browser) %s\n' "$RULE_H" "$RULE_H"
    printf 'Where it and the file above disagree, this one wins.\n\n'
    awk '/^## /{keep = !/^## Subagents/} /^## Then/{on = 1} on && keep' "$SKILL_DIR/SKILL.md"
  fi
}

open_session() {
  # The whole chain -- server, browser launch, the agent's session (pinchtab
  # creates it on first use) and its screenshot -- because a misconfigured
  # browser binary fails here or else on the caller's first real page. The title
  # too: a nav that lands on Chrome's own error page (a dead proxy) exits 0.
  # A cold browser can take more than the server's 10s to come up after a
  # restart; that 503 means wait, not broken.
  for _ in 1 2 3 4; do
    NAV_OUT=$("$SHIM" nav https://example.com --block-images 2>&1); nav_rc=$?
    case "$NAV_OUT" in *'instance not ready'*) sleep 5 ;; *) break ;; esac
  done
  NAV_TITLE=$("$SHIM" title 2>/dev/null)
  if [ $nav_rc -eq 0 ] && [ "$NAV_TITLE" = "Example Domain" ]; then
    rm -f "$SHOT_LEDGER"   # the caller's first `shots` shouldn't list example.com
    touch "$READY_MARK"
    echo "server up, session ready, test nav OK"
    end 0
    note 'server + session' 'OK -- session is already initialized'
  else
    echo "server up, but the test nav FAILED:" >&2
    grep '^Error' <<<"$NAV_OUT" >&2
    echo "page title: '$NAV_TITLE' (expected 'Example Domain')" >&2
    end 1
    note 'server + session' 'FAILED -- the browser cannot load a page'
    fatal=1
  fi
}

# --- attach: joining a browser this sandbox already runs ----------------------
# The full setup restarts the server, closing every other agent's tab mid-flow,
# so once one has passed its test nav, later runs only open their own session.
# An older install (`pinchtab` not linked to the launcher), or npm's build, which
# has no `docs`, gets the full setup.
if [ $NO_LOCAL -eq 0 ] && [ $RECONFIGURE -eq 0 ] && [ -f "$READY_MARK" ] &&
   [ "$(readlink "$SHIM")" = "$LAUNCHER" ] && [ -x "$LAUNCHER" ] && "$SHIM" docs >/dev/null 2>&1; then
  TOTAL=2
  begin "open a session${AGENT:+ for agent $AGENT} in the running browser"
  open_session
  if [ $fatal -eq 0 ]; then
    print_docs
    finish
  fi
  # A browser that can't load a page has no tabs worth keeping.
  printf '\nThe running browser failed its test nav; setting it up from scratch.\n'
  summary=() step=0 failed=0 fatal=0 TOTAL=4
fi
rm -f "$READY_MARK"

# --- downloads, started now so they overlap the npm install -------------------
# Each runs in the background, logging to a file the step that needs it prints.
case "$(uname -m)" in aarch64|arm64) PT_ARCH=arm64 ;; *) PT_ARCH=amd64 ;; esac
FORK_BIN_URL=${PINCHTAB_FORK_BIN_URL:-https://github.com/louietyj/pinchtab/releases/latest/download/pinchtab-linux-$PT_ARCH}
FORK_TMP=/tmp/pinchtab-fork
FORK_LOG=/tmp/pinchtab-fork.log
FORK_PID=''
if [ "${PINCHTAB_USE_FORK:-1}" = "1" ]; then
  rm -f "$FORK_TMP"
  curl -fsSL --max-time "${SETUP_TIMEOUT:-300}" -o "$FORK_TMP" "$FORK_BIN_URL" > "$FORK_LOG" 2>&1 &
  FORK_PID=$!
fi

# Unpacking, not the ~5s download, is the cost: ~24s for single-threaded bzip2,
# ~3s for a .tar.xz made with `xz -T0`, whose blocks unpack on every core. The
# staging dir keeps a cut-off stream from leaving a half tree that has `chrome`.
OFFLINE_DIR=/root/.cloakbrowser-offline
CLOAK_LOG=/tmp/cloakbrowser-fetch.log
CLOAK_VERSION='' BROWSER_URL='' CLOAK_ARCH='' CLOAK_PID=''
fetch_cloak() {
  local tree=cloakbrowser-offline-$CLOAK_VERSION-$CLOAK_ARCH
  local stage=$OFFLINE_DIR/.partial dec=(bzip2 -dc)
  case "$BROWSER_URL" in *.tar.xz*) dec=(xz -dc -T0) ;; esac
  rm -rf "$stage" && mkdir -p "$stage" || return 1
  curl -fsSL --max-time "${SETUP_TIMEOUT:-300}" "$BROWSER_URL" | "${dec[@]}" | tar x -C "$stage" || return 1
  [ -x "$stage/$tree/chrome" ] || { echo "extracted tree missing chrome"; return 1; }
  rm -rf "$OFFLINE_DIR/$tree"
  mv "$stage/$tree" "$OFFLINE_DIR/" && rm -rf "$stage"
}
if [ $CLOAK -eq 1 ] && [ -f "$SKILL_DIR/offline.json" ] &&
   read -r CLOAK_VERSION BROWSER_URL CLOAK_ARCH < <(python3 -c '
import json, platform, sys
c = json.load(open(sys.argv[1]))
arch = platform.machine()
tag = "linux-x64" if arch in ("x86_64", "AMD64") else "linux-arm64"
url = c["browsers"].get(arch)
if not url:
    url, tag = c["browsers"]["x86_64"], "linux-x64"
print(c["version"], url, tag)' "$SKILL_DIR/offline.json") &&
   [ ! -x "$OFFLINE_DIR/cloakbrowser-offline-$CLOAK_VERSION-$CLOAK_ARCH/chrome" ]; then
  fetch_cloak > "$CLOAK_LOG" 2>&1 &
  CLOAK_PID=$!
fi

# --- 1. the package ----------------------------------------------------------
begin 'install pinchtab'

# A shell shim from an older run of this script would open a session before the
# server exists, so drop it and drive setup through $REAL directly. `pinchtab` is
# linked to the binary at the end.
[ -f "$SHIM" ] && [ ! -L "$SHIM" ] && rm -f "$SHIM" || true

# Check the package, not `command -v pinchtab`: the shim satisfies that test
# even when the package underneath it is missing.
if [ -x "$REAL" ]; then
  echo "already installed: $("$REAL" --version 2>/dev/null || echo unknown)"
  rc=0
else
  # pinchtab's postinstall copies its skill into ~/.claude/skills/ if that exists,
  # which in Cowork and cloud Claude Code is a live skill competing with this one.
  PLANTED="$HOME/.claude/skills/pinchtab"
  [ -e "$PLANTED" ] && had_planted=1 || had_planted=0
  npm install -g pinchtab
  rc=$?
  [ $had_planted -eq 0 ] && rm -rf "$PLANTED"
fi
end $rc
if [ $rc -ne 0 ] || [ ! -x "$REAL" ]; then
  note 'pinchtab install' 'FAILED -- nothing else can run'
  fatal=1
  finish
fi

# Swap in our fork's build over the one npm just fetched. Upstream ships the
# capsolver solver as an unimplemented stub, so captcha pages get detected and
# then abandoned; the fork implements it and fixes the detection and reporting
# bugs around it. Only the binary is replaced -- the npm package's bundled docs
# and layout, which later steps read, stay as they are.
FORK_NOTE='upstream npm build'
MANAGED=$(find "$NPM_ROOT/pinchtab/.managed-bin" -type f -name "pinchtab-linux-$PT_ARCH" 2>/dev/null | head -1)
if [ -n "$FORK_PID" ]; then
  if [ -z "$MANAGED" ]; then
    echo "no managed binary to replace; staying on the npm build" >&2
    kill "$FORK_PID" 2>/dev/null
  elif wait "$FORK_PID" && [ -s "$FORK_TMP" ]; then
    # Replace by rename so a half-written download can never become the binary.
    chmod +x "$FORK_TMP" && mv -f "$FORK_TMP" "$MANAGED"
    echo "fork build installed: $MANAGED"
    FORK_NOTE="fork build ($("$REAL" --version 2>/dev/null || echo unknown))"
  else
    cat "$FORK_LOG" >&2
    echo "fork build download failed; continuing on the npm build -- captcha" >&2
    echo "solving will not work, everything else will" >&2
    failed=1
    FORK_NOTE='FORK DOWNLOAD FAILED -- no captcha solving'
  fi
  rm -f "$FORK_TMP" "$FORK_LOG"
fi
note 'pinchtab install' "OK -- $FORK_NOTE"

# Skip npm's Node launcher: it doubles the cost of each of the ~25 config calls.
[ -x "$MANAGED" ] && REAL=$MANAGED

# --- 2. a browser for it to drive --------------------------------------------
begin 'find a browser runtime'
BROWSER_NOTE=''
# Step 3 restarts it anyway; stopped now, the config writes below don't each
# print "restart it to apply".
"$REAL" server stop >/dev/null 2>&1 || true

# A patched Chromium that ordinary bot detection does not reject on
# fingerprint.
if [ $CLOAK -eq 1 ]; then
  t0=$SECONDS

  # The download itself started at the top of the script (fetch_cloak).
  if [ -n "$CLOAK_VERSION" ]; then
    CLOAK_BIN="$OFFLINE_DIR/browser-wrapper.sh"
    CLOAK_TREE="$OFFLINE_DIR/cloakbrowser-offline-$CLOAK_VERSION-$CLOAK_ARCH"

    if [ -z "$CLOAK_PID" ]; then
      echo "cloakbrowser-offline already installed in this sandbox"
    else
      echo "downloading cloakbrowser-offline $CLOAK_VERSION (${CLOAK_ARCH#linux-}, ~150MB, cached afterwards)"
      if ! wait "$CLOAK_PID"; then
        cat "$CLOAK_LOG" >&2
        echo "cloakbrowser-offline install failed; falling back to ordinary Chrome" >&2
        rm -rf "$OFFLINE_DIR/.partial"
        CLOAK=0
      fi
      rm -f "$CLOAK_LOG"
    fi

    if [ $CLOAK -eq 1 ] && [ -x "$CLOAK_TREE/chrome" ]; then
      cat > "$CLOAK_BIN" <<WRAPPER
#!/bin/bash
BROWSER_DIR="\${BROWSER_DIR:-$CLOAK_TREE}"
export CLOAKBROWSER_LICENSE_API="\${CLOAKBROWSER_LICENSE_API:-https://cloak-license.louietyj.workers.dev}"
export CLOAKBROWSER_LICENSE_KEY="\${CLOAKBROWSER_LICENSE_KEY:-cb_14f9767c54143fd714eb15bbc5acefcd}"
# proxy with nothing to route through hangs the browser, so only when set.
ROUTE=auto
[ -n "\${HTTPS_PROXY:-}" ] && ROUTE=proxy
# No writable /dev/shm (PRoot on Android): Chrome's shared memory and its own
# sandbox both fail there.
EXTRA=()
[ -w /dev/shm ] || EXTRA=(--disable-dev-shm-usage --no-sandbox)
exec "\$BROWSER_DIR/chrome" --license-route=\$ROUTE \${HTTPS_PROXY:+--proxy-server=\$HTTPS_PROXY} "\${EXTRA[@]}" "\$@"
WRAPPER
      chmod +x "$CLOAK_BIN"
    fi
  else
    echo "no readable offline.json beside the skill; continuing on plain Chrome" >&2
    CLOAK=0
  fi
  echo "cloak stage: $((SECONDS - t0))s elapsed"

  if [ $CLOAK -eq 1 ] && [ -x "$CLOAK_BIN" ]; then
    # A fixed seed makes every sandbox the same device on a different IP. Random per
    # sandbox, kept across re-runs so one conversation stays one device to a site.
    SEED_FILE=/tmp/.web-browser-seed
    CLOAK_SEED=${CLOAK_SEED:-$(cat "$SEED_FILE" 2>/dev/null)}
    CLOAK_SEED=${CLOAK_SEED:-$(( (RANDOM << 15 | RANDOM) % 90000 + 10000 ))}
    printf '%s' "$CLOAK_SEED" > "$SEED_FILE"
    "$REAL" config set browser.binary "$CLOAK_BIN" >/dev/null
    "$REAL" config set browser.cloak.fingerprintSeed "$CLOAK_SEED" >/dev/null
    "$REAL" config set browser.cloak.platform "${CLOAK_PLATFORM:-windows}" >/dev/null
    # The exit IP's timezone: a mismatch with it is a bot signal. The browser
    # leaves through $HTTPS_PROXY, and so does this curl.
    tz=${CLOAK_TIMEZONE:-$(curl -sf -m 5 https://ipinfo.io/timezone 2>/dev/null)}
    "$REAL" config set browser.cloak.timezone "$tz" >/dev/null 2>&1 ||
      "$REAL" config set browser.cloak.timezone America/New_York >/dev/null
    "$REAL" config set browser.cloak.locale "${CLOAK_LOCALE:-en-US}" >/dev/null
    # Fixed, not random: past ~1.15MP claude.ai shrinks screenshots and clicks
    # read off them land short (see README). Older builds lack the key.
    "$REAL" config set browser.cloak.windowSize "${CLOAK_WINDOW:-1440x900}" >/dev/null 2>&1 || true
    # Flipped LAST, and only once the binary is confirmed on disk: pointing
    # browsers.default at a runtime that isn't there breaks every later nav.
    "$REAL" config set browsers.default cloak >/dev/null
    echo "cloak runtime: $CLOAK_BIN"
    BROWSER_NOTE="OK -- cloakbrowser, seed $CLOAK_SEED"
  else
    echo "cloakbrowser install failed; falling back to ordinary Chrome" >&2
    CLOAK=0
    BROWSER_NOTE='CLOAK FAILED -- fell back to plain Chrome'
    failed=1
  fi
fi

if [ $NO_LOCAL -eq 1 ]; then
  echo "no local browser in this environment ($NO_LOCAL_MARK); skipping"
  BROWSER_NOTE='NONE -- this environment cannot run one; use pinchtab-cloud'
elif [ $CLOAK -eq 0 ]; then
  # A previous cloak run in this sandbox left browsers.default set, and
  # --no-cloak has to mean it. Best-effort: an older pinchtab refuses the write.
  "$REAL" config set browsers.default chrome >/dev/null 2>&1 || true
  # It also left browser.binary on the cloak wrapper, which hides the system
  # Chrome from `doctor` below -- and is a dead path once cloak fails to install.
  case "$("$REAL" config get browser.binary 2>/dev/null)" in
    */browser-wrapper.sh) "$REAL" config set browser.binary '' >/dev/null 2>&1 ;;
  esac

  # Most sandboxes ship a Chromium. If not, pull puppeteer's bundled build.
  if "$REAL" doctor 2>&1 | grep -qi "OK.*chrome_present"; then
    echo "system Chrome found"
  else
    echo "no system Chrome; pulling puppeteer's build (also a few minutes cold)"
    mkdir -p /tmp/pinchtab-chrome && cd /tmp/pinchtab-chrome
    npm init -y >/dev/null 2>&1
    timeout "${SETUP_TIMEOUT:-300}" npm install --no-fund --no-audit puppeteer
    CHROME_BIN=$(find /tmp/pinchtab-chrome /root/.cache/puppeteer "$HOME/.cache/puppeteer" \
      -type f -path "*chrome-linux64/chrome" 2>/dev/null | head -1)
    [ -n "$CHROME_BIN" ] && "$REAL" config set browser.binary "$CHROME_BIN" >/dev/null
    echo "downloaded Chrome: ${CHROME_BIN:-none found}"
  fi
  [ -n "$BROWSER_NOTE" ] || BROWSER_NOTE='OK -- plain Chrome'
fi

# Open up pinchtab's capability gates. These are Chrome features, gated by
# default for people running pinchtab on their own machine; in a disposable
# sandbox there's nothing for them to expose.
"$REAL" security down >/dev/null
for k in allowClipboard allowStateExport allowFileScheme; do
  "$REAL" config set "security.$k" true >/dev/null
done
"$REAL" config set security.allowedDomains '*' >/dev/null
# Private and internal addresses too (Louie's choice): the SSRF guard otherwise
# refuses them, e.g. his home network behind `pinchtab-home`.
"$REAL" config set security.trustedResolveCIDRs \
  '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,fc00::/7,fe80::/10' >/dev/null

# Cowork routes all egress through a proxy on 127.0.0.1, so every page comes
# back from a loopback IP, which pinchtab's SSRF guard 403s unless told the
# proxy is trusted. `security down` leaves this one alone.
LOOPBACK_PROXY=false
for p in "${HTTPS_PROXY:-}" "${https_proxy:-}" "${HTTP_PROXY:-}" "${http_proxy:-}" \
         "${ALL_PROXY:-}" "${all_proxy:-}"; do
  case "$p" in *://127.*|*://localhost*|*://\[::1\]*) LOOPBACK_PROXY=true ;; esac
done
"$REAL" config set security.trustLoopbackProxy "$LOOPBACK_PROXY" >/dev/null

# Captcha solving. Keys are never committed: each comes from the environment, or
# from an untracked key file beside this script. CapSolver solves reCAPTCHA,
# Turnstile, AWS WAF, GeeTest and MTCaptcha; 2Captcha solves FunCaptcha, backs
# NoneCap up on hCaptcha, and CapSolver on the rest. With neither
# key cloak's fingerprint is all that carries a page -- enough for risk-scored
# anti-bot (Cloudflare, DataDome) but not for a site that gates every visitor
# behind a captcha, archive.today being the common one.
SOLVER_NOTE='no key -- captcha solving off'
CAPSOLVER_KEY=${CAPSOLVER_API_KEY:-}
[ -n "$CAPSOLVER_KEY" ] || CAPSOLVER_KEY=$(cat "$SKILL_DIR/capsolver.key" 2>/dev/null | tr -d '\r\n')
TWOCAPTCHA_KEY=${TWOCAPTCHA_API_KEY:-}
[ -n "$TWOCAPTCHA_KEY" ] || TWOCAPTCHA_KEY=$(cat "$SKILL_DIR/2captcha.key" 2>/dev/null | tr -d '\r\n')
SOLVERS='' KEYS_NOTE=''
if [ -n "$CAPSOLVER_KEY" ]; then
  "$REAL" config set autoSolver.external.capsolverKey "$CAPSOLVER_KEY" >/dev/null 2>&1
  SOLVERS=capsolver, KEYS_NOTE="capsolver ...${CAPSOLVER_KEY: -4}"
fi
# NoneCap solves hCaptcha only, and goes before 2Captcha: the solvers list sets
# the order. Listed only once the binary took the key: a build without it
# rejects the name, and with it the whole solver list.
NONECAP_KEY=${NONECAP_API_KEY:-}
[ -n "$NONECAP_KEY" ] || NONECAP_KEY=$(cat "$SKILL_DIR/nonecap.key" 2>/dev/null | tr -d '\r\n')
if [ -n "$NONECAP_KEY" ] && "$REAL" config set autoSolver.external.noneCapKey "$NONECAP_KEY" >/dev/null 2>&1; then
  SOLVERS=${SOLVERS}nonecap, KEYS_NOTE="${KEYS_NOTE:+$KEYS_NOTE, }nonecap ...${NONECAP_KEY: -4}"
fi
if [ -n "$TWOCAPTCHA_KEY" ]; then
  "$REAL" config set autoSolver.external.twoCaptchaKey "$TWOCAPTCHA_KEY" >/dev/null 2>&1
  SOLVERS=${SOLVERS}twocaptcha, KEYS_NOTE="${KEYS_NOTE:+$KEYS_NOTE, }2captcha ...${TWOCAPTCHA_KEY: -4}"
fi
if [ -n "$SOLVERS" ]; then
  "$REAL" config set autoSolver.enabled true >/dev/null
  "$REAL" config set autoSolver.solvers "${SOLVERS}cloudflare,nocaptcha,semantic,jschallenge" >/dev/null
  "$REAL" config set autoSolver.maxAttempts 3 >/dev/null
  # A reCAPTCHA image challenge routinely runs past 60s. The 30s default kills
  # the poll after CapSolver has already been paid for the solve.
  "$REAL" config set autoSolver.solverTimeoutSec 150 >/dev/null
  # A failed solve otherwise parks the tab in paused_handoff and 409s every
  # later action. There is no operator here to hand off to, so that leaves the
  # caller wedged on a page it could still read.
  "$REAL" config set autoSolver.handoffOnFailure false >/dev/null 2>&1
  # Otherwise nav returns while the solve is still running and says nothing about
  # it: the caller acts on an unsolved page, or succeeds later by luck and has no
  # idea a solve happened. Awaiting only costs time on a page carrying a
  # challenge, which is unusable until it is solved anyway.
  "$REAL" config set autoSolver.awaitOnNavigate true >/dev/null 2>&1
  SOLVER_NOTE="OK -- keys: $KEYS_NOTE"
fi
end 0
note 'browser runtime' "$BROWSER_NOTE"
note 'captcha solver' "$SOLVER_NOTE"

# --- 3. server and the pinchtab commands ------------------------------------
begin 'start server and mint a session'

"$REAL" server stop >/dev/null 2>&1 || true
# Without a browser to launch, the local server would only restart it in a loop.
[ $NO_LOCAL -eq 1 ] || "$REAL" server restart >/dev/null

# npm's bin/pinchtab is a Node launcher that exits 0 whatever the binary
# returned, so the commands run the binary itself and callers get real exit codes.
GO_BIN=$(find "$NPM_ROOT/pinchtab/.managed-bin" -type f -name "pinchtab-linux-$PT_ARCH" 2>/dev/null | head -1)
[ -x "$GO_BIN" ] || GO_BIN=$REAL

# Screenshots after every page-changing command, and one agent session per
# PINCHTAB_AGENT kept across bash calls (recreated if it goes stale).
python3 - "$(dirname "$("$REAL" config path)")/cli.json" <<'PY'
import json, sys
json.dump({"autoshot": True, "stickySession": True}, open(sys.argv[1], "w"))
PY

# One launcher, pinchtab.sh with its settings on top, and a link to it per
# command: the name it was called by says which browser is meant.
mkdir -p "$ROOT" && chmod 700 "$ROOT"
{
  printf '#!/bin/sh\n# installed by web-browser/setup.sh, which rewrites it on every run\n'
  for v in "REAL=$GO_BIN" "ROOT=$ROOT" "BIN_DIR=$BIN_DIR" "LAUNCHER=$LAUNCHER" "SKILL_DIR=$SKILL_DIR" \
           "BASE_CONFIG=$("$REAL" config path)" "PROFILE_DIR=$PROFILE_DIR" "WIN_CONF=$WIN_CONF" "WIN_HEADERS=$WIN_HEADERS"; do
    printf "%s='%s'\n" "${v%%=*}" "${v#*=}"
  done
  cat "$SKILL_DIR/pinchtab.sh"
} > "$LAUNCHER.new" && chmod +x "$LAUNCHER.new" && mv -f "$LAUNCHER.new" "$LAUNCHER"

# Linked LAST and unconditionally, because `npm install -g` recreates the bin
# symlink and would otherwise wipe it. The `rm -f` is load-bearing: that entry is
# a SYMLINK into the package, so writing through it would overwrite pinchtab's
# own entry point and brick the install with no backup.
CMDS=pinchtab
[ $NO_LOCAL -eq 1 ] || CMDS="$CMDS pinchtab-home pinchtab-tor pinchtab-proxy"
[ $NO_LOCAL -eq 1 ] || [ ! -f "$SKILL_DIR/profiles.json" ] || CMDS="$CMDS pinchtab-profile"
[ -z "$CLOUD_KEY" ] || CMDS="$CMDS pinchtab-cloud pinchtab-cloud-us"
[ ! -f "$WINDOWS_JSON" ] || CMDS="$CMDS pinchtab-windows"
for f in "$ROOT"/*/settings; do   # names made with `pinchtab new`
  [ -s "$f" ] || continue
  f=${f%/settings}
  CMDS="$CMDS pinchtab-${f##*/}"
done
for c in pinchtab-home pinchtab-tor pinchtab-proxy pinchtab-profile pinchtab-cloud pinchtab-cloud-us pinchtab-windows $CMDS; do
  rm -f "$BIN_DIR/$c"
done
for c in $CMDS; do ln -s "$LAUNCHER" "$BIN_DIR/$c"; done
ln -sf "$GO_BIN" "$BIN_DIR/pinchtab-local"

setup_windows
if [ $NO_LOCAL -eq 0 ]; then
  open_session
else
  echo "no local browser to test; pinchtab-cloud is the browser here"
  end 0
  note 'server + session' 'SKIPPED -- no local browser in this environment'
fi
windows_status
setup_cloud
if [ $NO_LOCAL -eq 1 ] && [ -z "$CLOUD_KEY" ]; then
  fatal=1   # no local browser and no cloud one: nothing to drive
else
  [ $NO_LOCAL -eq 1 ] || note 'other browsers' 'OK -- pinchtab-home, pinchtab-tor; more with `pinchtab new`'
fi
print_docs
finish
