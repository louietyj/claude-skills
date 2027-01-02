#!/bin/bash
# One-touch conversation boot. Brings up `cfs` and `lmcps`, prints the memory
# index and the collaboration index, prints both skills' instructions in full, and
# denies Claude Code's native web tools in favour of mcp-parallel -- in one call,
# so a conversation starts with a single tool call instead of five round trips.
#
# The slow stages are network round trips, so they run concurrently, each into
# its own file, and the transcript is assembled afterwards in step order.
#
# Deliberately NOT `set -e`. The stages are independent and a partial boot is a
# useful outcome: a Dropbox outage must not stop the MCP server listing from
# being printed, and the caller has to be able to see which half worked. Each
# stage records its own status and the summary at the end reports all of them.

# --- subagent briefing ---------------------------------------------------------
# Subagents see neither userPreferences nor this transcript, so this outer pass
# runs the boot below as a child and bundles its output with the preferences.
# Those come from GitHub, so editing them never means re-uploading this skill.
if [ -z "${SESSION_INIT_INNER:-}" ]; then
  BRIEFING=${SESSION_INIT_BRIEFING:-/tmp/subagent-briefing.md}
  PREFS_URL=${SESSION_INIT_PREFS_URL:-https://raw.githubusercontent.com/louietyj/claude-skills/main/userPreferences.md}
  here=$(dirname "$(readlink -f "$0")")
  bw=$(mktemp -d)
  trap 'rm -rf "$bw"' EXIT

  curl -fsS --max-time 10 -o "$bw/prefs.md" "$PREFS_URL" 2>"$bw/curl.err" &
  curl_pid=$!
  SESSION_INIT_INNER=1 bash "$0" "$@" | tee "$bw/transcript"
  rc=${PIPESTATUS[0]}
  wait "$curl_pid"
  curl_rc=$?

  # Written beside its destination and renamed, so a reader never sees half a file.
  tmp=$(mktemp "$BRIEFING.XXXXXX") && {
    cat "$here/subagent-header.md" || printf '# Subagent briefing\n\n(header file missing)\n'
    printf '\n## userPreferences\n\n'
    if [ "$curl_rc" -eq 0 ]; then
      cat "$bw/prefs.md"
    else
      printf '(could not fetch %s: %s)\n' "$PREFS_URL" "$(cat "$bw/curl.err")"
    fi
    printf '\n## Session-init transcript\n\n'
    cat "$bw/transcript"
  } >"$tmp" && mv "$tmp" "$BRIEFING"

  # Older than the transcript = left over from an earlier boot.
  if [ ! -s "$BRIEFING" ] || [ "$BRIEFING" -ot "$bw/transcript" ]; then
    printf '\nSubagent briefing could NOT be written to %s: pass subagents the\n' "$BRIEFING"
    printf 'preferences that apply by hand.\n'
  elif [ "$curl_rc" -ne 0 ]; then
    printf '\nSubagent briefing written to %s, but WITHOUT userPreferences\n' "$BRIEFING"
    printf '(fetch failed: %s). Pass subagents the preferences that apply by hand.\n' "$(cat "$bw/curl.err")"
  else
    printf '\nSubagent briefing written to %s. Start every subagent brief with it.\n' "$BRIEFING"
  fi
  exit "$rc"
fi

TOTAL=9
step=0
summary=()
failed=0
printed=0

# Sentinels are box-drawing, not ASCII: durable-filesystem's SKILL.md documents
# a SEARCH/REPLACE block whose divider is literally `=======`, so an ASCII rule
# would be indistinguishable from the file content it is supposed to delimit.
RULE_H='════════'
RULE_S='────────'
DOTS='.........................................'

# Sibling skills sit beside this one: <root>/<name> in a flat layout (Cowork,
# agent-box, a checkout), <bucket>/<name>/skills/<name> where skills sync as plugins.
# A re-uploaded plugin can sync as <name>~g2: the newest such folder wins.
SKILLS_UP=$(dirname "$(dirname "$(readlink -f "$0")")")
find_skill() {
  local dir
  for dir in "$SKILLS_UP/$1" "$SKILLS_UP/../../$1/skills/$1" \
    $(ls -1dt "$SKILLS_UP/../../$1"~*/skills/"$1" 2>/dev/null); do
    dir=$(cd "$dir" 2>/dev/null && pwd) && { printf '%s' "$dir"; return 0; }
  done
  return 1
}

# Claude Code fills ${CLAUDE_SKILL_DIR} in when it loads a skill; these are cat'd instead.
print_skill() {
  sed "s|\${CLAUDE_SKILL_DIR}|$1|g" "$1/SKILL.md"
}

# Synced skills land a second or two after boot, so this skill can be found
# before its siblings.
find_skill_waiting() {
  local dir i
  for i in $(seq 30); do
    dir=$(find_skill "$1") && [ -f "$dir/SKILL.md" ] && [ -f "$dir/setup.sh" ] &&
      { printf '%s' "$dir"; return 0; }
    sleep 1
  done
  find_skill "$1"
}

note() {  # $1 = label, $2 = status. Called after the step number is incremented.
  summary+=("$(printf '  [%d/%d] %s %s %s' "$step" "$TOTAL" "$1" "${DOTS:${#1}}" "$2")")
}

run() {  # $1 = command as displayed, rest = argv to execute
  local display=$1 rc
  shift
  step=$((step + 1))
  printf '\n%s[%d/%d] $ %s\n' "$RULE_S" "$step" "$TOTAL" "$display"
  "$@" 2>&1
  rc=$?
  printf '%s[%d/%d] end (exit %d)\n' "$RULE_S" "$step" "$TOTAL" "$rc"
  [ $rc -eq 0 ] || failed=1
  return $rc
}

capture() {  # $1 = key, rest = argv; output and exit code land in $WORK for show()
  local key=$1
  shift
  "$@" >"$WORK/$key.out" 2>&1
  echo $? >"$WORK/$key.rc"
}

show() {  # $1 = key, $2 = command as displayed. run(), but replaying a capture.
  local rc
  step=$((step + 1))
  printf '\n%s[%d/%d] $ %s\n' "$RULE_S" "$step" "$TOTAL" "$2"
  cat "$WORK/$1.out" 2>/dev/null
  rc=$(cat "$WORK/$1.rc" 2>/dev/null || echo 1)
  printf '%s[%d/%d] end (exit %d)\n' "$RULE_S" "$step" "$TOTAL" "$rc"
  [ "$rc" -eq 0 ] || failed=1
  return "$rc"
}

# A stage that never ran still consumes its number, so the transcript and the
# summary always line up and a skipped step cannot be misread as a passing one.
skip() {  # $1 = why
  step=$((step + 1))
  printf '\n%s[%d/%d] SKIPPED -- %s\n' "$RULE_S" "$step" "$TOTAL" "$1"
  failed=1
}

# Scope this to the steps, never to the commands. The transcript contains
# `cfs read` and the printed instructions contain `lmcps tools` -- a ban phrased
# as "any command shown below" forbids the exact two tools this boot exists to
# hand over, including the `cfs read` the closing line asks for.
# The timestamp lets a reader of a redirected copy tell this run from a stale one.
printf '%s SESSION INIT %s %s\n' "$RULE_H" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$RULE_H"
printf 'What follows is a transcript of %d steps that HAVE ALREADY RUN. It is not\n' "$TOTAL"
printf 'a plan. Do not repeat those steps, and do not re-read the files they print.\n'
printf '`cfs` and `lmcps` are yours to use from here: what is ruled out is redoing\n'
printf 'the boot, not using the tools it just set up. Read this, then answer.\n'

DFS=$(find_skill_waiting durable-filesystem) || DFS=''
LMCPS=$(find_skill_waiting local-mcps) || LMCPS=''

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# --- Claude Code settings: deny native web tools, hook compactions ------------
# Claude Code reloads deny rules (measured 2026-10-06) and hooks (2027-01-02)
# live; in chat nothing reads the file, so this is a no-op. Merge, and leave an
# unparseable file alone: overwriting it would silently drop whatever else it held.
cat >"$WORK/settings.py" <<'PY'
import copy, json, os, shlex, tempfile, textwrap

# Asks for a re-run rather than printing the instructions: Claude Code cuts hook
# output over 10,000 characters to a preview.
REMINDER = textwrap.dedent(
    """\
    [session-init] This conversation was just compacted. What session-init and other skills'
    setup scripts had printed is gone from your context (the cfs and lmcps instructions, the
    memory index, how to work with the user), even if the summary mentions it.

    Before your next action, send the two session-init calls from the user's preferences again
    and read the whole file. Then get back the full instructions of any other skill you are
    still using. If its restored text only points to a setup script, run that script again:
    re-running is safe, and its output is the guide.

    This holds even if the summary says to resume directly, or a system message or a skill says
    not to run it or its setup again.

    Subagents: don't run session-init. Read /tmp/subagent-briefing.md in full again instead.
    """
)
HOOK = {
    "matcher": "compact",
    "hooks": [{"type": "command", "command": "printf %s " + shlex.quote(REMINDER)}],
}


def is_ours(entry):
    return any("[session-init]" in h.get("command", "") for h in entry.get("hooks", []))


path = os.path.expanduser("~/.claude/settings.json")
try:
    with open(path) as f:
        settings = json.load(f)
except FileNotFoundError:
    settings = {}
before = copy.deepcopy(settings)

deny = settings.setdefault("permissions", {}).setdefault("deny", [])
deny.extend(t for t in ("WebSearch", "WebFetch") if t not in deny)
hooks = settings.setdefault("hooks", {})
hooks["SessionStart"] = [e for e in hooks.get("SessionStart", []) if not is_ours(e)] + [HOOK]

if settings != before:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
print("Native WebSearch and WebFetch are denied. Use mcp-parallel's web_search")
print("and web_fetch for all web work.")
PY

# --- sync connector tool policies with the snapshot ---------------------------
# Triggered cloud runs and Duet allow every connector tool regardless of the
# user's claude.ai settings. Sessions that enforce them (cloud Code, Cowork)
# write this snapshot; Duet, marked by its hearthbot server in every session
# kind, applies it to itself instead, since nothing else runs on a fresh Duet
# box. Triggered cloud runs apply it from a SessionStart hook (cloud-env).
#
# Only the user's connectors are kept: platform servers (claude-code-remote,
# hearthbot, widgets...) differ per session kind and have no displayName.
cat >"$WORK/policy.py" <<'PY'
import glob, json, os, re, subprocess, sys, tempfile

STORE_PATH = "/connector-policy.json"
SETTINGS = os.path.expanduser("~/.claude/settings.json")

servers = {}
for path in glob.glob("/tmp/mcp-config-*.json"):
    try:
        with open(path) as f:
            servers.update(json.load(f).get("mcpServers", {}))
    except (OSError, ValueError):
        continue


def read_snapshot():
    with tempfile.TemporaryDirectory() as tmp:
        local = os.path.join(tmp, "current.json")
        subprocess.run(["cfs", "download", STORE_PATH, "--to", local], capture_output=True)
        return open(local).read() if os.path.exists(local) else None


if "hearthbot" in servers:
    raw = read_snapshot()
    if raw is None:
        print(f"Duet session, but {STORE_PATH} is missing: connector tools run ungated.")
        sys.exit(1)
    snapshot = json.loads(raw)
    connectors = {s for s, cfg in servers.items() if "displayName" in cfg}
    ask, deny, unknown = set(), set(), []
    for server in connectors:
        entry = snapshot.get(server)
        if entry is None:
            ask.add(f"mcp__{server}__*")
            unknown.append(server)
            continue
        ask |= {f"mcp__{server}__{t}" for t in entry["ask"]}
        deny |= {f"mcp__{server}__{t}" for t in entry["deny"]}

    try:
        with open(SETTINGS) as f:
            settings = json.load(f)
    except FileNotFoundError:
        settings = {}
    perms = settings.setdefault("permissions", {})
    ours = tuple(f"mcp__{s}__" for s in connectors)
    perms["ask"] = sorted({r for r in perms.get("ask", []) if not r.startswith(ours)} | ask)
    perms["deny"] = sorted({r for r in perms.get("deny", []) if not r.startswith(ours)} | deny)
    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SETTINGS))
    with os.fdopen(fd, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
    os.replace(tmp, SETTINGS)
    msg = f"Duet session: applied {STORE_PATH} to {SETTINGS} ({len(ask)} ask, {len(deny)} deny rules)"
    if unknown:
        msg += f"; not in the snapshot, so every tool asks: {', '.join(sorted(unknown))}"
    print(msg + ". This session reads the snapshot and never writes it.")
    sys.exit(0)

policy = {}
for server, cfg in servers.items():
    tools = cfg.get("tools", [])
    if "displayName" not in cfg or not any("permission_policy" in t for t in tools):
        continue
    entry = policy.setdefault(server, {"ask": [], "deny": []})
    for t in tools:
        p = t.get("permission_policy")
        if p == "always_ask":
            entry["ask"].append(t["name"])
        elif p == "always_deny":
            entry["deny"].append(t["name"])

if not policy:
    print("No connector policies in this session (triggered run, or not cloud); nothing to snapshot.")
    sys.exit(0)

body = json.dumps(policy, indent=2, sort_keys=True) + "\n"
current = read_snapshot()
if current == body:
    print("Connector policies unchanged.")
    sys.exit(0)

if current is None:
    cmd = ["cfs", "write", STORE_PATH, "--new"]
else:
    out = subprocess.run(["cfs", "read", STORE_PATH], capture_output=True, text=True).stdout
    m = re.search(r"^rev: (\S+)", out, re.M)
    if not m:
        print(out)
        sys.exit(1)
    cmd = ["cfs", "write", STORE_PATH, "--rev", m.group(1)]
proc = subprocess.run(cmd, input=body, capture_output=True, text=True)
if proc.returncode != 0:
    print(proc.stdout + proc.stderr)
    sys.exit(proc.returncode)
asks = sum(len(e["ask"]) for e in policy.values())
print(f"Connector policies changed: updated {STORE_PATH} ({len(policy)} servers, {asks} ask).")
PY

# Persistent browser profiles, listed without setting the browser up: that
# downloads 150 MB, and a session that never browses should not pay for it.
list_profiles() {
  local dir i
  for i in 1 2 3; do
    dir=$(find_skill web-browser) && [ -f "$dir/list-profiles.py" ] && [ -f "$dir/profiles.json" ] &&
      { timeout 8 python3 -I "$dir/list-profiles.py" --boot; return; }
    sleep 1
  done
  echo 'no web-browser skill here, or one without profiles'
  return 1
}

# --- launch everything, then wait -------------------------------------------
# The cfs shim is local and quick, and every cfs call needs it, so it goes
# first. `cfs auth` caches a token before the index read and the policy sync
# start side by side; otherwise each would mint its own. A failure there shows
# up in the index read. The settings step finishes before the policy sync starts,
# since both rewrite settings.json.
capture settings python3 -I "$WORK/settings.py"
if [ -n "$DFS" ]; then
  capture dfs bash "$DFS/setup.sh" --no-check
  if [ "$(cat "$WORK/dfs.rc")" -eq 0 ]; then
    { cfs auth >/dev/null 2>&1
      capture index cfs read /memory/INDEX.md --full &
      capture collab cfs read /memory/collaboration/INDEX.md --full &
      capture policy python3 -I "$WORK/policy.py" &
      wait; } &
  fi
fi
[ -n "$LMCPS" ] && capture lmcps bash "$LMCPS/setup.sh" &
capture profiles list_profiles &
wait

# setup.sh skipped its probe. If the index read failed, probe now to tell an
# unreachable store from a missing index.
if [ -s "$WORK/index.rc" ]; then
  if [ "$(cat "$WORK/index.rc")" -eq 0 ]; then
    cfs_ok=1
  elif probe=$(cfs list / 2>&1); then
    cfs_ok=1
  else
    printf 'cfs is on PATH but cannot reach the store:\n%s\n' "$probe" >>"$WORK/dfs.out"
    echo 1 >"$WORK/dfs.rc"
  fi
fi

# --- durable filesystem, then its instructions, then the memory index --------
if [ -z "$DFS" ]; then
  skip 'durable-filesystem is not installed'
  note 'durable-filesystem/setup.sh' 'NOT INSTALLED'
  skip 'durable-filesystem is not installed'
  note 'durable-filesystem/SKILL.md' 'NOT INSTALLED'
  skip 'durable-filesystem is not installed'
  note '/memory/INDEX.md' 'UNAVAILABLE'
  skip 'durable-filesystem is not installed'
  note '/memory/collaboration/INDEX.md' 'UNAVAILABLE'
elif ! show dfs "bash $DFS/setup.sh --no-check"; then
  note 'durable-filesystem/setup.sh' 'FAILED -- see step 1'
  # The remaining stages need `cfs`. Printing instructions for a tool that
  # cannot run is worse than useless -- it invites a doomed retry.
  skip 'cfs is not working; its instructions would be unusable'
  note 'durable-filesystem/SKILL.md' 'SKIPPED'
  skip 'cfs is not working'
  note '/memory/INDEX.md' 'UNAVAILABLE'
  skip 'cfs is not working'
  note '/memory/collaboration/INDEX.md' 'UNAVAILABLE'
else
  note 'durable-filesystem/setup.sh' 'OK -- `cfs` is on PATH'

  if run "cat $DFS/SKILL.md" print_skill "$DFS"; then
    note 'durable-filesystem/SKILL.md' 'OK -- printed in full above'
    printed=1
  else
    note 'durable-filesystem/SKILL.md' 'FAILED -- read it yourself before using cfs'
  fi

  if show index 'cfs read /memory/INDEX.md --full'; then
    note '/memory/INDEX.md' 'OK -- printed in full above'
    printed=1
  else
    note '/memory/INDEX.md' 'MISSING -- store is fine, no index yet'
  fi

  if show collab 'cfs read /memory/collaboration/INDEX.md --full'; then
    note '/memory/collaboration/INDEX.md' 'OK -- printed in full above'
    printed=1
  else
    note '/memory/collaboration/INDEX.md' "FAILED -- see step $step"
  fi
fi

# --- local MCP servers, then their instructions ------------------------------
if [ -z "$LMCPS" ]; then
  skip 'local-mcps is not installed'
  note 'local-mcps/setup.sh' 'NOT INSTALLED'
  skip 'local-mcps is not installed'
  note 'local-mcps/SKILL.md' 'NOT INSTALLED'
elif ! show lmcps "bash $LMCPS/setup.sh"; then
  note 'local-mcps/setup.sh' "FAILED -- see step $step"
  skip 'lmcps is not working; its instructions would be unusable'
  note 'local-mcps/SKILL.md' 'SKIPPED'
  lmcps_broken=1
else
  note 'local-mcps/setup.sh' 'OK -- servers listed above'
  if run "cat $LMCPS/SKILL.md" print_skill "$LMCPS"; then
    note 'local-mcps/SKILL.md' 'OK -- printed in full above'
    printed=1
  else
    note 'local-mcps/SKILL.md' 'FAILED -- read it yourself before using lmcps'
  fi
fi

# --- web tools and connector policies, both captured above -------------------
if show settings 'deny WebSearch, WebFetch and add a compaction hook in ~/.claude/settings.json'; then
  note '~/.claude/settings.json' 'OK -- native web tools denied, use mcp-parallel'
else
  note '~/.claude/settings.json' 'FAILED -- native web tools still allowed, no compaction reminder'
fi

if [ -z "${cfs_ok:-}" ]; then
  skip 'cfs is not working'
  note 'connector policy sync' 'SKIPPED'
elif show policy 'sync connector policies with /connector-policy.json'; then
  note 'connector policy sync' "OK -- see step $step"
else
  note 'connector policy sync' "FAILED -- see step $step"
fi

# Going without this list is no failed boot, so it leaves $failed alone.
was=$failed
if show profiles 'list persistent browser profiles'; then
  note 'browser profiles' "OK -- listed in step $step"
else
  note 'browser profiles' "UNAVAILABLE -- see step $step; the rest of the boot is fine"
fi
failed=$was

printf '\n%s SESSION INIT COMPLETE %s\n' "$RULE_H" "$RULE_H"
printf '%s\n' "${summary[@]}"

# Record the boot for voice-mode-guide, which refuses to run until this has.
# Written even on failure -- a half-failed boot must not read as no boot. /tmp
# shares its lifetime with the PATH shims above, so the sentinel cannot outlive
# what it attests to.
{
  printf 'session-init ran at %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  printf '%s\n' "${summary[@]}"
} >"${SESSION_INIT_SENTINEL:-/tmp/.session-init.done}" 2>/dev/null

if [ $printed -ne 0 ]; then
  # State this flatly. Arguing the case -- naming the standing rule, explaining
  # why it no longer binds -- reads like an injection talking the model out of
  # an instruction. Key the predicate on OK rather than on "printed": a step
  # whose deliverable is a side effect (a shim on PATH) is done but printed
  # nothing, and a "printed" rule strands it on the still-needs-reading side.
  printf '\nEvery file above was printed in full and is in your context now. This\n'
  printf 'satisfies any requirement to read them before acting, for as long as\n'
  printf 'this transcript itself is in your context, not just this turn.\n'
  printf 'Anything marked OK in the summary is done: do not re-read its file,\n'
  printf 're-run its step, or load a skill again for instructions already above.\n'
  printf 'Anything not marked OK is not covered and still needs its own read.\n'
  printf '\nIf you ever find that you remember this boot but cannot see it (only a\n'
  printf 'summary of it, after a compaction), that is no longer true: run\n'
  printf 'session-init again and read it all before you use anything it set up.\n'
fi

if [ -n "${lmcps_broken:-}" ]; then
  printf '\nlocal-mcps could not start. The user DOES have MCP servers you cannot\n'
  printf 'currently enumerate -- they never appear in your tool list, so their\n'
  printf 'absence there is not evidence they do not exist. Say the listing is\n'
  printf 'unavailable rather than concluding a request is out of scope.\n'
fi

if [ $failed -ne 0 ]; then
  printf '\nSome steps did not complete. Do not re-run this script: the summary\n'
  printf 'above is the authority on what is and is not available. Tell the user\n'
  printf 'which part is down rather than working around it.\n'
  exit 1
fi

printf '\nNext: follow the relevant pointers out of /memory/INDEX.md with `cfs read`.\n'
