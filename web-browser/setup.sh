#!/bin/bash
# One-touch web-browser boot. Installs and configures pinchtab (real Chrome
# via CLI/HTTP), starts the server, proves a page loads -- and then prints
# pinchtab's own instructions in full, so the caller's next tool call is a real
# browser command rather than another `cat`. Idempotent.
#
# Screenshots, sessions, --unscale and execute-batch live in the fork's binary,
# switched on by cli.json. What stays here is install and configuration, and
# thin wrappers for the two remote tiers (Louie's Chrome, the cloud browser).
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
  if [ -x "$CLOUD_SHIM" ]; then
    printf '\nA Browser Use cloud browser is `pinchtab-cloud`, for a site that bans\n'
    printf 'this sandbox outright -- see "Cloud browser" in SKILL.md; it bills.\n'
    printf 'Its shots: %s/latest-small.jpg\n' "$CLOUD_SHOT_DIR"
  fi
  if [ -x "$PROXY_SHIM" ]; then
    printf '\nA second local browser behind a proxy you name (e.g. tor-proxy) is\n'
    printf '`pinchtab-proxy` -- see "Through a proxy" in SKILL.md. Its shots:\n'
    printf '  %s/latest-small.jpg\n' "$PROXY_SHOT_DIR"
  fi
  if [ -x "$PROFILE_SHIM" ]; then
    printf '\nA saved browser logged in to Louie'"'"'s accounts, on his home IP, is\n'
    printf '`pinchtab-profile <profile>` -- see "Saved logins" in SKILL.md first.\n'
    printf 'Its shots: %s/latest-small.jpg\n' "$PROFILE_SHOT_DIR"
  fi

  local cmd=pinchtab
  if [ $NO_LOCAL -eq 1 ]; then
    cmd=pinchtab-cloud
    printf '\n%s NO LOCAL BROWSER HERE %s\n' "$RULE_H" "$RULE_H"
    printf 'This environment cannot run Chrome, so `pinchtab`, `pinchtab-local` and\n'
    printf '`pinchtab-proxy` do not work. Use `pinchtab-cloud` for every page, whatever\n'
    printf 'SKILL.md says about it being a last resort: same commands, same batches.\n'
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
# launch). It gets pinchtab for the remote tiers, and pinchtab-cloud as its browser.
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
# <name>-shots/<agent>/ and /tmp/<name>-shots-unseen-<agent> for each tier.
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

# A Browser Use cloud browser, for a site that bans this sandbox outright;
# installed only when there is a key.
CLOUD_KEY=${BROWSER_USE_API_KEY:-$(cat "$SKILL_DIR/browser-use.key" 2>/dev/null | tr -d '\r\n')}
CLOUD_SHIM=$BIN_DIR/pinchtab-cloud
CLOUD_DIR=/tmp/.pinchtab-cloud
CLOUD_PORT=9870
CLOUD_SHOT_DIR=${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-cloud-shots}${AGENT:+/$AGENT}

# A second local browser behind a proxy the caller names, so the main one never
# changes route under the other agents sharing it.
PROXY_SHIM=$BIN_DIR/pinchtab-proxy
PROXY_DIR=/tmp/.pinchtab-proxy
PROXY_PORT=9871
PROXY_SHOT_DIR=${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-proxy-shots}${AGENT:+/$AGENT}

# Saved, logged-in browsers shared by every sandbox; installed only when the
# skill ships profiles.json (the store's address, token and encryption key).
PROFILE_SHIM=$BIN_DIR/pinchtab-profile
PROFILE_DIR=/tmp/.pinchtab-profile
PROFILE_PORT=9991   # and up to 9 more for its browser, clear of the other tiers
PROFILE_SHOT_DIR=${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-profile-shots}${AGENT:+/$AGENT}

setup_cloud() {
  if [ -z "$CLOUD_KEY" ]; then
    note 'cloud browser' 'not configured -- no browser-use.key in the skill'
    return
  fi
  mkdir -p "$CLOUD_DIR" && chmod 700 "$CLOUD_DIR"
  printf '%s' "$CLOUD_KEY" > "$CLOUD_DIR/key"
  # The bridge gets its own config: its own state dir, so it never touches the
  # local server's profile, and trust in Browser Use's in-cluster proxy, which
  # every page of that browser comes back from (10.0.x.x).
  if ! python3 - "$("$REAL" config path)" "$CLOUD_DIR" <<'PY'
import json, sys
src, d = sys.argv[1:]
c = json.load(open(src))
c.setdefault("server", {})["stateDir"] = d + "/state"
sec = c.setdefault("security", {})
sec["trustedProxyCIDRs"] = ["10.0.0.0/8"]
sec["attach"] = {**sec.get("attach", {}), "enabled": True,
                 "allowHosts": ["*.cdp.browser-use.com"], "allowSchemes": ["https", "wss"]}
json.dump(c, open(d + "/config.json", "w"), indent=2)
open(d + "/token", "w").write(c["server"]["token"])
PY
  then
    note 'cloud browser' 'FAILED -- could not write its bridge config'
    return
  fi
  local when='use it only when pinchtab is blocked'
  [ $NO_LOCAL -eq 1 ] && when='the only browser here'
  note 'cloud browser' "OK -- pinchtab-cloud, Browser Use key ...${CLOUD_KEY: -4}; $when"
}

setup_proxy() {
  mkdir -p "$PROXY_DIR" && chmod 700 "$PROXY_DIR"
  # Its own config, port and profile; a re-run keeps the proxy `start` last set.
  if ! python3 - "$("$REAL" config path)" "$PROXY_DIR" "$PROXY_PORT" <<'PY'
import json, os, sys
src, d, port = sys.argv[1:]
c = json.load(open(src))
srv = c.setdefault("server", {})
srv["port"], srv["stateDir"] = port, d + "/state"
# Its Chrome's own range: the shared default (9868-9968) holds pinchtab-cloud's bridge port.
c.setdefault("multiInstance", {}).update({"instancePortStart": 9972, "instancePortEnd": 9990})
dst = d + "/config.json"
old = json.load(open(dst)).get("browser", {}) if os.path.exists(dst) else {}
c.setdefault("browser", {}).pop("proxy", None)
if old.get("proxy"):
    # `start` matched the fingerprint to the proxy; keep both together.
    c["browser"]["proxy"] = old["proxy"]
    if old.get("cloak"):
        c["browser"]["cloak"] = old["cloak"]
json.dump(c, open(dst, "w"), indent=2)
open(d + "/token", "w").write(srv["token"])
PY
  then
    note 'proxied browser' 'FAILED -- could not write its config'
    return
  fi
  note 'proxied browser' 'OK -- pinchtab-proxy, a second browser behind a proxy you name'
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
# `docs` exists only in a fork build this script linked in, so an older install
# (a shell shim, or npm's launcher) gets the full setup.
if [ $NO_LOCAL -eq 0 ] && [ $RECONFIGURE -eq 0 ] && [ -f "$READY_MARK" ] && [ -L "$SHIM" ] && "$SHIM" docs >/dev/null 2>&1; then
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
# refuses them, e.g. his home network behind `pinchtab-proxy --proxy home`.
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

# --- 3. server, the pinchtab link and the remote-tier wrappers --------------
begin 'start server and mint a session'

"$REAL" server stop >/dev/null 2>&1 || true
# Without a browser to launch, the local server would only restart it in a loop.
[ $NO_LOCAL -eq 1 ] || "$REAL" server restart >/dev/null

# npm's bin/pinchtab is a Node launcher that exits 0 whatever the binary
# returned, so `pinchtab` is linked straight to the binary and callers get real
# exit codes.
GO_BIN=$(find "$NPM_ROOT/pinchtab/.managed-bin" -type f -name "pinchtab-linux-$PT_ARCH" 2>/dev/null | head -1)
[ -x "$GO_BIN" ] || GO_BIN=$REAL

# Screenshots after every page-changing command, and one agent session per
# PINCHTAB_AGENT kept across bash calls (recreated if it goes stale).
python3 - "$(dirname "$("$REAL" config path)")/cli.json" <<'PY'
import json, sys
json.dump({"autoshot": True, "stickySession": True}, open(sys.argv[1], "w"))
PY

# Linked LAST and unconditionally, because `npm install -g` recreates the bin
# symlink and would otherwise wipe it. The `rm -f` is load-bearing: that entry is
# a SYMLINK into the package, so writing through it would overwrite pinchtab's
# own entry point and brick the install with no backup.
rm -f "$SHIM"
ln -s "$GO_BIN" "$SHIM"
ln -sf "$GO_BIN" "$BIN_DIR/pinchtab-local"

# The other tiers, `pinchtab-windows`, `pinchtab-cloud` and `pinchtab-proxy`: one
# body, a header each. Each reaches its browser through its own server and token,
# then runs the same binary, which keeps its shots apart by PINCHTAB_NAME.
wrapper_header() {  # $1 tier, $2 command name
  cat <<SHIM_EOF
#!/bin/sh
# $2 -- installed by web-browser/setup.sh. Do not edit in place;
# setup.sh rewrites it on every run.
REAL=$GO_BIN
TIER=$1
NAME=$2
WIN_CONF=$WIN_CONF
WIN_HEADERS=$WIN_HEADERS
CLOUD_DIR=$CLOUD_DIR
CLOUD_PORT=$CLOUD_PORT
PROXY_DIR=$PROXY_DIR
PROXY_PORT=$PROXY_PORT
PROFILE_DIR=$PROFILE_DIR
PROFILE_PORT=$PROFILE_PORT
BASE_CONFIG=$("$REAL" config path)
SKILL_DIR=$SKILL_DIR
SHIM_EOF
}
SHIM_BODY=$(mktemp)
cat > "$SHIM_BODY" <<'SHIM_EOF'
A=${PINCHTAB_AGENT:-}
PINCHTAB_NAME=$NAME; export PINCHTAB_NAME

json() { python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get(sys.argv[1]) or '')" "$1" 2>/dev/null; }

# A Browser Use cloud browser, through a bridge in this
# sandbox. Any command starts one when none is running. It ends itself
# CLOUD_MINUTES after it started: Browser Use can't extend a browser, and a
# timer here would not survive the sandbox being suspended between turns.
# Idle time costs $0.02/hour; traffic is the real cost.
if [ "$TIER" = cloud ]; then
  [ -s "$CLOUD_DIR/key" ] || { echo "$NAME: not set up -- the skill has no browser-use.key" >&2; exit 1; }
  export PINCHTAB_HINTS=off
  B=$CLOUD_DIR/browser.json
  END=$CLOUD_DIR/ends-at
  MINUTES=${PINCHTAB_CLOUD_MINUTES:-60}
  # A Browser Use profile, by name: cookies that outlive the browser.
  PROFILE=${PINCHTAB_CLOUD_PROFILE:-}
  API=https://api.browser-use.com/api/v4/browsers
  PROFILES=https://api.browser-use.com/api/v4/profiles
  TOKEN=$(cat "$CLOUD_DIR/token")
  api() { curl -sS -m 60 -H "X-Browser-Use-API-Key: $(cat "$CLOUD_DIR/key")" -H 'Content-Type: application/json' "$@"; }
  bridge_up() { curl -sf -m 5 -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:$CLOUD_PORT/health" >/dev/null; }
  attach() {  # the bridge, to the browser in $B
    for p in $(pgrep -f "^$REAL bridge --cdp-attach"); do kill "$p" 2>/dev/null; done
    PINCHTAB_CONFIG=$CLOUD_DIR/config.json setsid nohup "$REAL" bridge --cdp-attach "$(json cdpUrl < "$B")" \
      --port "$CLOUD_PORT" > "$CLOUD_DIR/bridge.log" 2>&1 < /dev/null &
    i=0
    until bridge_up; do
      i=$((i + 1))
      [ $i -ge 30 ] && return 1
      sleep 1
    done
  }
  stop_cloud() {
    for p in $(pgrep -f "^$REAL bridge --cdp-attach"); do kill "$p" 2>/dev/null; done
    rm -f "$END"
    [ -s "$B" ] || return 0
    api -X PATCH "$API/$(json id < "$B")" --data '{"action":"stop"}' | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    cost = float(d.get("proxyCost") or 0) + float(d.get("browserCost") or 0)
    print("Stopped. Billed so far: %.1f MB of traffic, $%.3f in all (the meter lags; the dashboard has the final figure)." % (float(d.get("proxyUsedMb") or 0), cost))
except Exception:
    print("Stop sent; Browser Use did not report the usage.")'
    rm -f "$B"
  }
  profile_id() {  # $1's id; empty if there is no such profile, failing if the list does
    api "$PROFILES?pageSize=100" | python3 -c '
import json, sys
print(next((p["id"] for p in json.load(sys.stdin)["items"] if p.get("name") == sys.argv[1]), ""))' "$1"
  }
  # Louie's home IP: the home relay's HTTPS proxy (github.com/louietyj/home-relay), its login from the cfs store.
  home_proxy() {
    f=$CLOUD_DIR/webproxy-auth.env
    [ -s "$f" ] || { command -v cfs >/dev/null 2>&1 &&
      cfs download /_devfiles/home-relay/secrets/webproxy-auth.env --to "$f" >/dev/null 2>&1 && chmod 600 "$f"; } ||
      { echo "$NAME: no login for the home proxy: the cfs store (durable-filesystem skill) has it at /_devfiles/home-relay/secrets/webproxy-auth.env" >&2; return 1; }
    python3 - "$f" <<'PY'
import json, sys
env = dict(l.strip().split("=", 1) for l in open(sys.argv[1]) if "=" in l)
print(",\"customProxy\":" + json.dumps({"host": "webproxy.home.louietyj.me", "port": 443, "protocol": "https",
                                        "username": env["WEBPROXY_USER"], "password": env["WEBPROXY_PASS"]}))
PY
  }
  start_cloud() {  # $1 country, none for Browser Use's own datacenter egress, or home
    stop_cloud > /dev/null
    proxy="\"$1\"" where="a $1 residential IP" extra=
    [ "$1" = none ] && proxy=null where="Browser Use's datacenter egress (no residential proxy)"
    if [ "$1" = home ]; then
      extra=$(home_proxy) || return 1
      proxy=null where="Louie's home IP"
    fi
    if [ -n "$PROFILE" ]; then
      pid=$(profile_id "$PROFILE") || { echo "$NAME: could not list Browser Use profiles" >&2; return 1; }
      [ -n "$pid" ] || { echo "$NAME: no profile named \"$PROFILE\". Creating one is a separate step that needs Louie's explicit yes: $NAME profile create <name>" >&2; return 1; }
      extra="$extra,\"profileId\":\"$pid\""
    fi
    # 1440x900 like the local browser, so its shots stay under claude.ai's
    # shrink limit. Its own captcha solver is off: pinchtab's runs as usual.
    api -X POST "$API" --data "{\"proxyCountryCode\":$proxy,\"timeout\":$MINUTES,\"browserScreenWidth\":1440,\"browserScreenHeight\":900,\"solveCaptchas\":false$extra}" > "$B"
    if [ -z "$(json cdpUrl < "$B")" ]; then
      echo "$NAME: Browser Use refused: $(cat "$B")" >&2
      rm -f "$B"
      return 1
    fi
    # A minute early, so a command never lands on a browser about to end.
    echo $(( $(date +%s) + MINUTES * 60 - 60 )) > "$END"
    printf '%s' "$1" > "$CLOUD_DIR/country"
    printf '%s' "$PROFILE" > "$CLOUD_DIR/profile"
    if ! attach; then
      echo "$NAME: the bridge never attached. Its log:" >&2
      tail -5 "$CLOUD_DIR/bridge.log" >&2
      stop_cloud >&2
      return 1
    fi
    echo "$NAME: started a cloud browser on $where${PROFILE:+ with the profile \"$PROFILE\"}, ending by itself in $MINUTES minutes. A new browser has no page loaded: nav first." >&2
  }
  # A live browser whose bridge died with a suspended sandbox is re-attached,
  # tabs and all; an ended or lost one is replaced, and so is one on another
  # profile, so a logged-in profile never serves a command that didn't ask for it.
  ensure() {
    if [ -s "$B" ] && [ "$(date +%s)" -lt "$(cat "$END" 2>/dev/null || echo 0)" ] &&
       [ "$PROFILE" = "$(cat "$CLOUD_DIR/profile" 2>/dev/null)" ]; then
      bridge_up || attach || start_cloud "$(cat "$CLOUD_DIR/country" 2>/dev/null || echo none)"
    else
      start_cloud "$(cat "$CLOUD_DIR/country" 2>/dev/null || echo none)"
    fi
  }
  case "${1:-}" in
    start)
      country=none
      case "${2:-}" in
        --country) country=${3:?usage: $NAME start [--country none|us|gb|... | --proxy home]} ;;
        --proxy) [ "${3:-}" = home ] || { echo "usage: $NAME start --proxy home" >&2; exit 2; }; country=home ;;
      esac
      if [ "$country" = "$(cat "$CLOUD_DIR/country" 2>/dev/null)" ]; then ensure; else start_cloud "$country"; fi
      exit $? ;;
    stop)
      stop_cloud
      exit 0 ;;
    profile)
      [ "${2:-}" = create ] && [ -n "${3:-}" ] || { echo "usage: $NAME profile create <name>" >&2; exit 2; }
      pid=$(profile_id "$3") || { echo "$NAME: could not list Browser Use profiles" >&2; exit 1; }
      [ -z "$pid" ] || { echo "$NAME: a profile named \"$3\" already exists" >&2; exit 1; }
      pid=$(api -X POST "$PROFILES" --data "$(python3 -c 'import json,sys; print(json.dumps({"name": sys.argv[1]}))' "$3")" | json id)
      [ -n "$pid" ] || { echo "$NAME: Browser Use did not create the profile" >&2; exit 1; }
      echo "$NAME: created the profile \"$3\"; use it with PINCHTAB_CLOUD_PROFILE=$3"
      exit 0 ;;
    live)  # a link a person opens to see and drive this browser, e.g. to log in
      ensure || exit 1
      json liveUrl < "$B"
      exit 0 ;;
  esac
  ensure || exit 1
  unset PINCHTAB_SESSION
  PINCHTAB_SERVER=http://127.0.0.1:$CLOUD_PORT PINCHTAB_TOKEN=$TOKEN
  XDG_STATE_HOME=/tmp/pinchtab-cloud-state${A:+-$A}
  export PINCHTAB_SERVER PINCHTAB_TOKEN XDG_STATE_HOME
fi

# The home-proxy skill: Louie's home IP over a WebSocket tunnel to his home relay phone.
if [ "$TIER" = proxy ] || [ "$TIER" = profile ]; then
  HOME_URL=socks5://127.0.0.1:${HOME_PROXY_SOCKS_PORT:-1080}
  home_proxy() {
    if ! command -v home-proxy >/dev/null 2>&1; then
      # A sibling skill: flat layout, or nested where skills sync as plugins.
      s=
      for d in "$SKILL_DIR/../home-proxy" "$SKILL_DIR/../../../home-proxy/skills/home-proxy"; do
        [ -f "$d/setup.sh" ] && { s=$d; break; }
      done
      [ -n "$s" ] || { echo "$NAME: Louie's home IP needs the home-proxy skill, which isn't installed" >&2; return 1; }
      bash "$s/setup.sh" >/dev/null || return 1
    fi
    home-proxy start >/dev/null || return 1
  }
fi

# A saved, logged-in browser shared by every sandbox, one at a time, always on
# Louie's home IP. `hold` (profile-keeper.mjs) is the only thing that can open
# it; every other command goes through the running keeper or fails.
if [ "$TIER" = profile ]; then
  export PINCHTAB_HINTS=off
  P=${1:-}
  if ! printf '%s' "$P" | grep -Eq '^[a-z0-9][a-z0-9-]{0,39}$' || [ $# -lt 2 ]; then
    echo "usage: $NAME <profile> hold [--new] | ready | status | release | execute-batch" >&2
    exit 2
  fi
  shift
  S=$PROFILE_DIR/$P/sock
  HOLD="run \`$NAME $P hold\` with the Bash tool's run_in_background: true and timeout: 7200000, then \`$NAME $P ready\`"
  keeper() { curl -s -m 5 --unix-socket "$S" "http://keeper/$1" 2>/dev/null; }
  case "$1" in
    hold)
      # No home IP, no browser: a login must never show up from anywhere else.
      home_proxy || { echo "$NAME: the home proxy is down, so the profile stays closed" >&2; exit 1; }
      PROFILE_CONFIG=$(python3 - "$SKILL_DIR/profiles.json" "$PROFILE_DIR" "$PROFILE_PORT" "$REAL" "$BASE_CONFIG" \
        "$HOME_URL" "$(home-proxy tz)" "${2:-}" <<'PY'
import json, os, secrets, sys
conf, d, port, real, base, proxy, tz, new = sys.argv[1:]
session = os.environ.get("CLAUDE_CODE_REMOTE_SESSION_ID", "").replace("cse_", "session_")
print(json.dumps({**json.load(open(conf)), "dir": d, "port": int(port), "pinchtab": real, "base_config": base,
                  "proxy": proxy, "cloak": {"platform": "linux", "timezone": tz or "America/Los_Angeles"},
                  "who": session or os.uname().nodename, "create": new == "--new",
                  "browser_token": secrets.token_hex(24)}))
PY
      ) || exit 1
      export PROFILE_CONFIG
      NODE_USE_ENV_PROXY=1 NODE_NO_WARNINGS=1 exec node "$SKILL_DIR/profile-keeper.mjs" "$P" ;;
    ready)
      # `hold` may still be starting its proxy, so no keeper yet is not an answer at first.
      end=$(( $(date +%s) + ${2:-100} )) grace=$(( $(date +%s) + 20 ))
      while :; do
        now=$(date +%s) st=$(keeper status)
        case "$(printf '%s' "$st" | json state)" in
          ready) echo "\"$P\" is open."; exit 0 ;;
          '') [ "$now" -lt "$grace" ] || { echo "$NAME: nothing holds \"$P\" in this sandbox: read what \`hold\` printed, or $HOLD" >&2; exit 1; } ;;
        esac
        [ "$now" -lt "$end" ] || { echo "$NAME: not open yet: $(printf '%s' "$st" | json detail). Keep waiting with \`$NAME $P ready 7000\` in the background, which ends when it opens." >&2; exit 1; }
        sleep 1
      done ;;
    status)
      echo "this sandbox: $(keeper status | grep . || echo 'not holding it')"
      python3 - "$SKILL_DIR/profiles.json" "$P" <<'PY'
import datetime, json, sys, urllib.request
c = json.load(open(sys.argv[1]))
# Cloudflare turns away urllib's default User-Agent.
req = urllib.request.Request(f"{c['url']}/p/{sys.argv[2]}",
                             headers={"Authorization": f"Bearer {c['token']}", "User-Agent": "pinchtab-profile"})
s = json.load(urllib.request.urlopen(req, timeout=15))
when = lambda ms: datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
print(f"held by: {s['holder']['who']} since {when(s['holder']['since'])}, last active {when(s['holder']['active'])}" if s["held"] else "held by: nobody")
print(f"saved: {when(s['saved'])}, {s['size'] / 1000:.0f} KB; {s['waiting']} waiting" if s["saved"] else "saved: nothing; no such profile yet")
PY
      exit $? ;;
    release)
      [ -n "$(keeper release)" ] || { echo "$NAME: this sandbox doesn't hold \"$P\"" >&2; exit 1; }
      i=0
      while [ -n "$(keeper status)" ] && [ $i -lt 60 ]; do i=$((i + 1)); sleep 1; done
      echo "released; \`hold\`'s output says what was saved"
      exit 0 ;;
    server|bridge|daemon|dashboard|mcp|config)
      echo "$NAME: \`$1\` would work around the keeper; $HOLD" >&2
      exit 2 ;;
  esac
  door=$(keeper "begin/$$")
  if [ -z "$(printf '%s' "$door" | json port)" ]; then
    detail=$(printf '%s' "$door" | json detail)
    echo "$NAME: \"$P\" is not open here${detail:+: $detail}. $([ -n "$door" ] && echo "Wait with \`$NAME $P ready\`" || echo "To open it, $HOLD")." >&2
    exit 1
  fi
  unset PINCHTAB_SESSION
  PINCHTAB_SERVER=http://127.0.0.1:$(printf '%s' "$door" | json port) PINCHTAB_TOKEN=$(printf '%s' "$door" | json token)
  XDG_STATE_HOME=$(printf '%s' "$door" | json cli_state)${A:+-$A}
  export PINCHTAB_SERVER PINCHTAB_TOKEN XDG_STATE_HOME
  trap 'keeper "end/$$" >/dev/null' EXIT
  "$REAL" "$@"
  exit $?
fi

# `start --proxy` (re)starts the proxied browser; any other command relaunches it
# with the last proxy if the sandbox was recycled.
if [ "$TIER" = proxy ]; then
  export PINCHTAB_HINTS=off
  CONF=$PROXY_DIR/config.json
  [ -s "$CONF" ] || { echo "$NAME: not set up -- run web-browser's setup.sh" >&2; exit 1; }
  TOKEN=$(cat "$PROXY_DIR/token")
  up() { curl -sf -m 5 -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:$PROXY_PORT/health" >/dev/null; }
  current() { PINCHTAB_CONFIG=$CONF "$REAL" config get browser.proxy.server 2>/dev/null; }
  launch() {
    PINCHTAB_CONFIG=$CONF "$REAL" server stop >/dev/null 2>&1
    PINCHTAB_CONFIG=$CONF "$REAL" server --background --port "$PROXY_PORT" > "$PROXY_DIR/server.log" 2>&1 < /dev/null
    i=0
    until up; do
      i=$((i + 1))
      if [ $i -ge 30 ]; then
        echo "$NAME: its server never came up. Log:" >&2
        tail -5 "$PROXY_DIR/server.log" >&2
        return 1
      fi
      sleep 1
    done
  }
  case "${1:-}" in
    start)
      if [ "${2:-}" != --proxy ] || [ -z "${3:-}" ]; then
        echo "usage: $NAME start --proxy home | socks5://127.0.0.1:9050 | http://host:port" >&2
        exit 2
      fi
      # Chrome's socks5 already leaves name lookups to the proxy; it has no socks5h.
      url=$3
      case "$url" in socks5h://*) url=socks5://${url#socks5h://} ;; esac
      platform=${CLOAK_PLATFORM:-windows} tz=${CLOAK_TIMEZONE:-}
      if [ "$url" = home ]; then
        home_proxy || exit 1
        # The home proxy is an Android phone: sites read its TCP/IP fingerprint as
        # Linux-like, and DataDome hard-blocks a "Windows" browser arriving that way.
        url=$HOME_URL platform=${CLOAK_PLATFORM:-linux} tz=${CLOAK_TIMEZONE:-$(home-proxy tz)}
      fi
      case "$url" in
        http://*|https://*|socks4://*|socks5://*) ;;
        *) echo "$NAME: unsupported proxy $3: use home, socks5://, socks4://, http:// or https://" >&2; exit 2 ;;
      esac
      # The exit's timezone, looked up through the proxy itself (socks5h: the proxy resolves).
      [ -n "$tz" ] || tz=$(curl -sf -m 15 --proxy "$(echo "$url" | sed 's|^socks5://|socks5h://|')" https://ipinfo.io/timezone 2>/dev/null)
      [ -n "$tz" ] || tz=America/New_York
      PINCHTAB_CONFIG=$CONF "$REAL" config set browser.proxy.server "$url" >/dev/null 2>&1 || exit 1
      PINCHTAB_CONFIG=$CONF "$REAL" config set browser.cloak.platform "$platform" >/dev/null 2>&1 || exit 1
      PINCHTAB_CONFIG=$CONF "$REAL" config set browser.cloak.timezone "$tz" >/dev/null 2>&1 || exit 1
      launch || exit 1
      echo "$NAME: a second browser is up, its traffic going through $url; plain pinchtab is unaffected. A new browser has no page loaded: nav first."
      exit 0 ;;
    stop)
      PINCHTAB_CONFIG=$CONF "$REAL" server stop >/dev/null 2>&1
      echo "$NAME: stopped."
      exit 0 ;;
    status)
      if up; then echo "$NAME: running, through $(current)"; else echo "$NAME: not running (last proxy: $(current))"; fi
      exit 0 ;;
  esac
  if ! up; then
    [ -n "$(current)" ] || { echo "$NAME: not started. Run: $NAME start --proxy <url>" >&2; exit 1; }
    if [ "$(current)" = "$HOME_URL" ]; then home_proxy || exit 1; fi
    launch || exit 1
    echo "$NAME: restarted its browser (the sandbox was recycled), through $(current). It has no page loaded: nav first." >&2
  fi
  unset PINCHTAB_SESSION
  PINCHTAB_SERVER=http://127.0.0.1:$PROXY_PORT PINCHTAB_TOKEN=$TOKEN
  XDG_STATE_HOME=/tmp/pinchtab-proxy-state${A:+-$A}
  export PINCHTAB_SERVER PINCHTAB_TOKEN XDG_STATE_HOME
fi

# Louie's Chrome: a bridge on one of his PCs behind a gate that wants a grant he
# approved. Bridges have no sessions; the CLI's current-tab file tracks the tab.
if [ "$TIER" = windows ]; then
  # shellcheck source=/dev/null
  . "$WIN_CONF" 2>/dev/null || { echo "$NAME: not set up -- the skill has no windows.json" >&2; exit 1; }
  # Advisories only, such as "no agent session", which a bridge can never have;
  # occurrence hints (captchas, stale refs) still print.
  export PINCHTAB_HINTS=off
  gate() { curl -sS -m 75 -H @"$WIN_HEADERS" "$@"; }
  # Which PC: --box NAME first, else the one PC a grant is held for. There is no default PC.
  BOX=
  if [ "${1:-}" = --box ]; then BOX=${2:-}; shift; [ $# -gt 0 ] && shift; fi
  if [ "${1:-}" = boxes ]; then
    gate "$WIN_BASE/boxes" | python3 -c '
import json, sys
boxes = json.load(sys.stdin).get("boxes", [])
for b in boxes:
    print("%-20s %-8s %s" % (b["name"], "online" if b["online"] else "offline", b.get("hostname", "")))
if not boxes:
    print("No PC offers Chrome right now.")'
    exit $?
  fi
  if [ -z "$BOX" ]; then
    held=$(ls /tmp/.pinchtab-windows-grant-* 2>/dev/null)
    if [ -n "$held" ] && [ "$(printf '%s\n' "$held" | wc -l)" -eq 1 ]; then
      BOX=${held##*/.pinchtab-windows-grant-}
    else
      echo "$NAME: name the PC: $NAME --box <name> ...   ($NAME boxes lists them)" >&2
      exit 2
    fi
  fi
  printf '%s' "$BOX" | grep -Eq '^[a-z][a-z0-9-]{0,19}$' || { echo "$NAME: bad PC name: $BOX" >&2; exit 2; }
  G=/tmp/.pinchtab-windows-grant-$BOX
  RQ=/tmp/.pinchtab-windows-request-$BOX
  case "${1:-}" in
    grant)
      case "${2:-}" in
        --wait)
          rid=$(cat "$RQ" 2>/dev/null)
          [ -n "$rid" ] || { echo "$NAME: no request pending for $BOX; run: $NAME --box $BOX grant \"<purpose>\"" >&2; exit 1; }
          # Under claude.ai's 300 s cap on one bash call, in polls under
          # Cloudflare's 100 s limit on one request.
          end=$(( $(date +%s) + 240 ))
          while :; do
            resp=$(gate "$WIN_BASE/grant/$rid?wait=55")
            case "$(printf '%s' "$resp" | json state)" in
              pending)
                [ "$(date +%s)" -lt "$end" ] && continue
                echo "$NAME: still waiting for Louie after 4 minutes. Ask him, then run $NAME --box $BOX grant --wait again." >&2
                exit 1 ;;
              approved)
                printf '%s' "$resp" | json token > "$G"; chmod 600 "$G"; rm -f "$RQ"
                bridge=$(printf '%s' "$resp" | json bridge_version)
                mine=$("$REAL" --version 2>/dev/null | awk '{print $NF}')
                echo "Approved. $NAME --box $BOX now drives Louie's Chrome on $BOX until the grant goes idle for 30 minutes. Keep it for the rest of the conversation; release only once he's clearly done."
                [ "$bridge" = "$mine" ] || echo "WARNING: his bridge runs pinchtab $bridge, this sandbox $mine; commands may misbehave. Tell Louie."
                exit 0 ;;
              denied)
                rm -f "$RQ"
                echo "$NAME: Louie denied the request, or left it unanswered for 2 minutes. Don't ask again unless he says to." >&2
                exit 1 ;;
              error)
                rm -f "$RQ"
                echo "$NAME: approved, but $BOX could not attach to Chrome: $(printf '%s' "$resp" | json message)" >&2
                exit 1 ;;
              *)
                echo "$NAME: unexpected answer from the gate: $resp" >&2
                exit 1 ;;
            esac
          done ;;
        ''|-*)
          echo "usage: $NAME --box <pc> grant \"<what you need Louie's browser for>\" | $NAME --box <pc> grant --wait" >&2
          exit 2 ;;
        *)
          # Every agent in this sandbox shares one grant. A live one needs no
          # second approval from Louie; one the gate refuses is gone.
          if [ -s "$G" ]; then
            case "$(gate -H "Authorization: Bearer $(cat "$G")" "$WIN_BASE/health" 2>&1)" in
              *grant_required*|*grant_expired*) rm -f "$G" ;;
              *)
                echo "A grant for $BOX is already held and shared by every agent here: use $NAME --box $BOX directly."
                exit 0 ;;
            esac
          fi
          code=$(python3 -c 'import secrets; print("".join(secrets.choice("ACDEFHJKLMNPRTUVWXY34679") for _ in range(4)))')
          body=$(python3 -c 'import json,sys; print(json.dumps({"purpose": sys.argv[1], "code": sys.argv[2], "agent": sys.argv[3]}))' \
            "$2" "$code" "${PINCHTAB_AGENT:-claude}")
          resp=$(gate -H 'Content-Type: application/json' --data "$body" "$WIN_BASE/grant?box=$BOX")
          rid=$(printf '%s' "$resp" | json request_id)
          if [ -z "$rid" ]; then
            why=$(printf '%s' "$resp" | json message 2>/dev/null)
            echo "$NAME: the request was refused: ${why:-${resp:-no answer from the relay}}" >&2
            exit 1
          fi
          printf '%s' "$rid" > "$RQ"
          echo "Requested. Approval code: $code"
          echo "Tell Louie now, in chat: \"approve code $code on $BOX\"."
          echo "Then run: $NAME --box $BOX grant --wait"
          exit 0 ;;
      esac ;;
    release)
      [ -s "$G" ] && gate -X DELETE -H "Authorization: Bearer $(cat "$G")" "$WIN_BASE/grant" >/dev/null
      rm -f "$G"
      echo "Released; $NAME needs a new grant from here on."
      exit 0 ;;
    active-tab)
      [ -s "$G" ] || { echo "$NAME: no grant for $BOX; run: $NAME --box $BOX grant \"<purpose>\"" >&2; exit 1; }
      gate -H "Authorization: Bearer $(cat "$G")" "$WIN_BASE/active-tab" | python3 -c '
import json, sys
d = json.load(sys.stdin)
if "tabs" not in d:
    sys.exit(d.get("message") or str(d))
for t in d["tabs"]:
    mark = "FOCUSED" if t["focused"] else "visible" if t["visible"] else "-"
    print("%-8s %s  %s  %s" % (mark, t["id"], t["title"][:60], t["url"][:80]))'
      exit $? ;;
  esac
  [ -s "$G" ] || { echo "$NAME: no grant for $BOX. Run: $NAME --box $BOX grant \"<what you need Louie's browser for>\"" >&2; exit 1; }
  unset PINCHTAB_SESSION
  PINCHTAB_SERVER=$WIN_BASE PINCHTAB_TOKEN=$(cat "$G")
  PINCHTAB_HEADERS=$(cat "$WIN_HEADERS")
  # The CLI's current-tab cache, one per agent and PC so subagents don't share a tab.
  XDG_STATE_HOME=/tmp/pinchtab-windows-state-$BOX${A:+-$A}
  export PINCHTAB_SERVER PINCHTAB_TOKEN PINCHTAB_HEADERS XDG_STATE_HOME
fi

[ "$TIER" = windows ] || exec "$REAL" "$@"
# The grant ran out, was released, or Louie revoked it. A batch reports a step's
# error on stdout, so both streams are checked.
O=$(mktemp) E=$(mktemp)
trap 'rm -f "$O" "$E"' EXIT
"$REAL" "$@" >"$O" 2>"$E"; rc=$?
cat "$O"; cat "$E" >&2
if grep -qE 'grant_(required|expired)' "$O" "$E"; then
  rm -f "$G"
  echo "$NAME: the grant for $BOX is gone (idle 30 min, released, or Louie revoked it). Ask again: $NAME --box $BOX grant \"<purpose>\"" >&2
fi
exit $rc
SHIM_EOF
rm -f "$WIN_SHIM"
if [ -f "$WINDOWS_JSON" ]; then
  { wrapper_header windows pinchtab-windows; cat "$SHIM_BODY"; } > "$WIN_SHIM"
  chmod +x "$WIN_SHIM"
fi
rm -f "$CLOUD_SHIM"
if [ -n "$CLOUD_KEY" ]; then
  { wrapper_header cloud pinchtab-cloud; cat "$SHIM_BODY"; } > "$CLOUD_SHIM"
  chmod +x "$CLOUD_SHIM"
fi
rm -f "$PROXY_SHIM"
if [ $NO_LOCAL -eq 0 ]; then
  { wrapper_header proxy pinchtab-proxy; cat "$SHIM_BODY"; } > "$PROXY_SHIM"
  chmod +x "$PROXY_SHIM"
fi
rm -f "$PROFILE_SHIM"
if [ $NO_LOCAL -eq 0 ] && [ -f "$SKILL_DIR/profiles.json" ]; then
  { wrapper_header profile pinchtab-profile; cat "$SHIM_BODY"; } > "$PROFILE_SHIM"
  chmod +x "$PROFILE_SHIM"
fi
rm -f "$SHIM_BODY"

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
  [ $NO_LOCAL -eq 1 ] || setup_proxy
fi
print_docs
finish
