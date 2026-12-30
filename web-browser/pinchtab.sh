# Every pinchtab command: `pinchtab`, `pinchtab-home`, `pinchtab-cloud`, ...
# setup.sh installs one copy, with its paths on top, and links each command to
# it; the name it was called by says which browser is meant.
#
# A name always means the same browser with the same way out to the internet.
# /tmp/.pinchtab/<name>/ keeps what it was made with, so it comes back the same
# after the sandbox was recycled, and nothing here can change it.
NAME=${0##*/}
N=${NAME#pinchtab} N=${N#-}
if [ -z "$N" ]; then
  case "${1:-}" in new|list|stop|restart|_proxy) ;; *) exec "$REAL" "$@" ;; esac
fi
A=${PINCHTAB_AGENT:-}
mkdir -p "$ROOT" && chmod 700 "$ROOT"

json() { python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get(sys.argv[1]) or '')" "$1" 2>/dev/null; }
die() { echo "$NAME: $1" >&2; exit "${2:-1}"; }

# What $1 stands for: WHERE it runs (local or cloud), its EGRESS, and its LOGIN,
# a Browser Use profile.
settings() {
  LOGIN=
  case "$1" in
    home) WHERE=local EGRESS=home ;;
    tor) WHERE=local EGRESS=tor ;;
    cloud) WHERE=cloud EGRESS=none ;;
    cloud-us) WHERE=cloud EGRESS=us ;;
    *) [ -s "$ROOT/$1/settings" ] || return 1
       { read -r WHERE; read -r EGRESS; read -r LOGIN || :; } < "$ROOT/$1/settings" ;;
  esac
}
about() {  # the settings above, in words
  case "$WHERE:$EGRESS" in
    local:none) w="in this sandbox, on its own IP" ;;
    local:home) w="in this sandbox, through Louie's home IP" ;;
    local:tor) w="in this sandbox, through Tor" ;;
    local:*) w="in this sandbox, through $(printf '%s' "$EGRESS" | sed 's|//.*@|//|')" ;;
    cloud:none) w="Browser Use, on its datacenter IP" ;;
    cloud:home) w="Browser Use, through Louie's home IP" ;;
    cloud:*) w="Browser Use, on a $(echo "$EGRESS" | tr a-z A-Z) residential IP (\$5/GB)" ;;
  esac
  printf '%s' "$w${LOGIN:+, logged in with the profile \"$LOGIN\"}"
}

port_for() {  # $1's own 20 ports; its server or bridge has the first
  (
    flock 9 2>/dev/null
    i=$(grep -nxF -- "$1" "$ROOT/ports" 2>/dev/null | cut -d: -f1)
    [ -n "$i" ] || { echo "$1" >> "$ROOT/ports"; i=$(wc -l < "$ROOT/ports"); }
    echo $((10080 + 20 * i))
  ) 9> "$ROOT/lock"
}

cloud_on() {  # whether $1's cloud browser is within its hour
  [ -s "$ROOT/$1/browser.json" ] && [ "$(date +%s)" -lt "$(cat "$ROOT/$1/ends-at" 2>/dev/null || echo 0)" ]
}

# Commands that act on this sandbox's files or processes, so on a browser that
# isn't run from here they would quietly act on plain pinchtab's.
not_here() {  # $1 command, $2 why
  case "$1" in
    config|security|server|bridge|bridges|daemon|dashboard|mcp|doctor) die "\`$1\` doesn't work here: $2" 2 ;;
  esac
}

# A skill uploaded again during a session syncs to a new folder (<name>~g2) and
# the old one goes. $1's folder now: flat, or nested where skills sync as plugins.
skill_dir() {
  plugins=${SKILL_DIR%/*/skills/web-browser}
  for d in "${SKILL_DIR%/*}/$1" $(ls -1dt "$plugins/$1"/skills/"$1" "$plugins/$1"~*/skills/"$1" 2>/dev/null); do
    [ -f "$d/setup.sh" ] && { echo "$d"; return; }
  done
  return 1
}
[ -d "$SKILL_DIR" ] || SKILL_DIR=$(skill_dir web-browser) || die "the web-browser skill is gone from this sandbox"

# Starts the proxy of a sibling skill (home-proxy or tor-proxy). 8>&-, here and
# below: a daemon that inherited this browser's lock would hold it for good.
sibling() {
  if command -v "$1" >/dev/null 2>&1; then
    "$1" start >/dev/null 8>&-
    case $? in
      126|127) ;;            # the command points into a folder that is gone: set it up again
      *) return $? ;;
    esac
  fi
  d=$(skill_dir "$1") && { bash "$d/setup.sh" >/dev/null 8>&-; return; }
  echo "$NAME: this needs the $1 skill, which isn't installed" >&2
  return 1
}

# How to go out by $1 (none, home, tor or a proxy URL): the proxy's URL, and the
# platform and timezone to claim there. An empty TZONE is the sandbox's own.
egress() {
  URL=$1 PLATFORM=windows TZONE=
  case "$1" in
    none) URL= ;;
    # The home proxy is an Android phone: sites read its TCP/IP fingerprint as
    # Linux-like, and DataDome hard-blocks a "Windows" browser arriving that way.
    home) sibling home-proxy || return 1
          URL=socks5://127.0.0.1:${HOME_PROXY_SOCKS_PORT:-1080} PLATFORM=linux TZONE=$(home-proxy tz) ;;
    tor) sibling tor-proxy || return 1
         URL=socks5://127.0.0.1:9050 ;;
  esac
  if [ -n "$URL" ] && [ -z "$TZONE" ]; then
    # Looked up through the proxy itself (socks5h: the proxy resolves).
    TZONE=$(curl -sf -m 15 --proxy "$(printf '%s' "$URL" | sed 's|^socks5://|socks5h://|')" https://ipinfo.io/timezone 2>/dev/null)
    TZONE=${TZONE:-America/New_York}
  fi
  PLATFORM=${CLOAK_PLATFORM:-$PLATFORM} TZONE=${CLOAK_TIMEZONE:-$TZONE}
}

# --- plain pinchtab: its own browser, and the commands about names -------------
if [ -z "$N" ]; then
  case "$1" in
    _proxy)  # for profile-keeper.mjs, which learns its egress only once it holds the profile
      egress "${2:?}" || exit 1
      WHERE=local EGRESS=$2 LOGIN=
      python3 -c 'import json,sys; print(json.dumps(dict(zip(("url", "platform", "timezone", "about"), sys.argv[1:]))))' \
        "$URL" "$PLATFORM" "$TZONE" "$(about)"
      exit 0 ;;
    stop)
      "$REAL" server stop >/dev/null 2>&1
      echo "$NAME: stopped."
      exit 0 ;;
    restart)
      "$REAL" server restart >/dev/null 2>&1
      i=0
      until "$REAL" health >/dev/null 2>&1; do
        i=$((i + 1))
        [ $i -lt 30 ] || die "it did not come back; its log is ${BASE_CONFIG%/*}/server.log"
        sleep 1
      done
      echo "$NAME: restarted, with no page loaded."
      exit 0 ;;
    list)
      row() { printf '%-24s %-8s %s\n' "$1" "$2" "$3"; }
      row pinchtab "$(curl -s -m 3 -o /dev/null "http://127.0.0.1:$("$REAL" config get server.port 2>/dev/null)/health" && echo running)" "in this sandbox, on its own IP"
      for n in home tor cloud cloud-us $(cd "$ROOT" && ls */settings 2>/dev/null | cut -d/ -f1); do
        [ -e "$BIN_DIR/pinchtab-$n" ] && settings "$n" || continue
        on=
        if [ "$WHERE" = cloud ]; then
          cloud_on "$n" && on=running
        elif [ -d "$ROOT/$n" ]; then
          curl -s -m 3 -o /dev/null "http://127.0.0.1:$(port_for "$n")/health" && on=running
        fi
        row "pinchtab-$n" "$on" "$(about)"
      done
      [ ! -e "$BIN_DIR/pinchtab-profile" ] || echo "Saved logins: pinchtab-profile list"
      [ ! -e "$BIN_DIR/pinchtab-windows" ] || echo "Louie's own Chrome: pinchtab-windows boxes"
      exit 0 ;;
  esac
  # new <name> [--proxy <url or country>] [--cloud [--profile <profile>]]
  usage="usage: $NAME new <name> [--proxy home|tor|<url>] | $NAME new <name> --cloud [--proxy home|<country>] [--profile <Browser Use profile>]"
  shift
  n=${1:-} WHERE=local EGRESS= LOGIN=
  printf '%s' "$n" | grep -Eq '^[a-z0-9][a-z0-9-]{0,29}$' || die "a name is lower-case letters, digits and dashes. $usage" 2
  case "$n" in
    home|tor|cloud|cloud-us|local|proxy|profile|windows|profile-*|windows-*) die "\"$n\" is taken by a built-in one; pick another name" 2 ;;
  esac
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --cloud) WHERE=cloud ;;
      --proxy) EGRESS=${2:?$usage}; shift ;;
      --profile) LOGIN=${2:?$usage}; shift ;;
      *) die "$usage" 2 ;;
    esac
    shift
  done
  [ -z "$LOGIN" ] || [ $WHERE = cloud ] || die "--profile is for Browser Use's own profiles, with --cloud. A saved login in this sandbox is \`pinchtab-profile $LOGIN\`" 2
  # A login should look like Louie at home, unless told otherwise.
  [ -n "$EGRESS" ] || { [ -n "$LOGIN" ] && EGRESS=home || EGRESS=none; }
  # Chrome's socks5 already leaves name lookups to the proxy; it has no socks5h.
  case "$EGRESS" in socks5h://*) EGRESS=socks5://${EGRESS#socks5h://} ;; esac
  case "$WHERE:$EGRESS" in
    *:none|*:home|local:tor|local:http://*|local:https://*|local:socks4://*|local:socks5://*|cloud:[a-z][a-z]) ;;
    local:*) die "--proxy is home, tor, or a socks5://, socks4://, http:// or https:// URL$(printf '%s' "$EGRESS" | grep -Eq '^[a-z][a-z]$' && echo '; a country needs --cloud')" 2 ;;
    *) die "with --cloud, --proxy is home or a two-letter country; Browser Use can't reach a proxy in this sandbox" 2 ;;
  esac
  [ $WHERE = local ] || [ -s "$ROOT/cloud-key" ] || die "no cloud browser: the skill has no browser-use.key"
  [ $WHERE = cloud ] || [ -e "$BIN_DIR/pinchtab-home" ] || die "this environment can't run a browser itself; add --cloud"
  want=$(printf '%s\n%s\n%s' "$WHERE" "$EGRESS" "$LOGIN")
  exec 9> "$ROOT/lock"
  flock 9 2>/dev/null
  what="$(about)"
  if [ -s "$ROOT/$n/settings" ]; then
    [ "$want" = "$(cat "$ROOT/$n/settings")" ] || {
      settings "$n"
      die "pinchtab-$n already stands for something else ($(about)), and a name can't be changed; pick another"
    }
    echo "pinchtab-$n already exists, and is shared with whoever made it: $what."
    exit 0
  fi
  [ ! -e "$BIN_DIR/pinchtab-$n" ] || die "pinchtab-$n is already a command here; pick another name"
  mkdir -p "$ROOT/$n" && printf '%s\n' "$want" > "$ROOT/$n/settings" && ln -s "$LAUNCHER" "$BIN_DIR/pinchtab-$n" || die "could not create pinchtab-$n"
  echo "pinchtab-$n: $what. It starts with its first command; its shots go to ${PINCHTAB_SHOT_DIR:-$HOME/pinchtab-$n-shots}${A:+/$A}/."
  exit 0
fi

# --- a browser by name --------------------------------------------------------
unset PINCHTAB_SESSION PINCHTAB_SERVER PINCHTAB_TOKEN PINCHTAB_CONFIG PINCHTAB_COMMAND PINCHTAB_ABOUT
PINCHTAB_NAME=$NAME
# Advisories only, such as "no agent session", which a bridge can never have;
# occurrence hints (captchas, stale refs) still print.
PINCHTAB_HINTS=off
export PINCHTAB_NAME PINCHTAB_HINTS

case "$N" in
  proxy)  # what it was until 2026-12
    case "${3:-}" in
      home) use="Use pinchtab-home, which needs no start" ;;
      socks5*://127.0.0.1:9050|socks5*://localhost:9050) use="Use pinchtab-tor, which needs no start" ;;
      *://*) use="Run \`pinchtab new <name> --proxy $3\`, then use pinchtab-<name>" ;;
      *) use="Use pinchtab-home for Louie's home IP, pinchtab-tor for Tor, or \`pinchtab new <name> --proxy <url>\`" ;;
    esac
    die "this command is gone: each way out has its own browser now. $use" 2 ;;
  profile|windows) WHERE=$N ;;
  *)
    settings "$N" || die "nothing is known about this name; make it with \`pinchtab new $N\`"
    case "$N" in home|tor|cloud|cloud-us) ;; *) PINCHTAB_ABOUT=$(about); export PINCHTAB_ABOUT ;; esac
    D=$ROOT/$N
    mkdir -p "$D" && PORT=$(port_for "$N")
    case "${1:-}" in
      docs|shots|completion|version|help|-h|--help|-v|--version) exec "$REAL" "$@" ;;
      start) [ "$N" = cloud ] || die "there is nothing to start: any command starts it" 2 ;;
    esac
    # Two agents' first commands would otherwise start it twice.
    exec 8> "$D/lock"
    flock 8 2>/dev/null ;;
esac

# --- a browser in this sandbox, with a server and config of its own -----------
if [ "$WHERE" = local ]; then
  PINCHTAB_CONFIG=$D/config.json XDG_STATE_HOME=$D/cli
  export PINCHTAB_CONFIG XDG_STATE_HOME
  up() { curl -sf -m 5 -H "Authorization: Bearer $(cat "$D/token" 2>/dev/null)" "http://127.0.0.1:$PORT/health" >/dev/null; }
  # Built from plain pinchtab's config every time it starts, so a setting changed
  # there reaches it.
  configure() {
    egress "$EGRESS" || die "its proxy is down, so it stays closed"
    python3 - "$BASE_CONFIG" "$D" "$PORT" "$URL" "$PLATFORM" "$TZONE" "${CLOAK_SEED:-}" <<'PY'
import json, os, random, shutil, sys
base, d, port, url, platform, tz, seed = sys.argv[1:]
c = json.load(open(base))
c.setdefault("server", {}).update({"port": port, "stateDir": d + "/state"})
c.setdefault("multiInstance", {}).update({"instancePortStart": int(port) + 1, "instancePortEnd": int(port) + 19})
b = c.setdefault("browser", {})
b.pop("proxy", None)
if url:
    b["proxy"] = {"server": url}
    if "://127." in url or "://localhost" in url:
        c.setdefault("security", {})["trustLoopbackProxy"] = True
# A device of its own: with plain pinchtab's seed, a site could tell the two are one.
f = d + "/seed"
if not seed:
    seed = open(f).read() if os.path.exists(f) else str(random.randint(10000, 99999))
open(f, "w").write(seed)
b["cloak"] = {**b.get("cloak", {}), "fingerprintSeed": seed, "platform": platform}
if tz:
    b["cloak"]["timezone"] = tz
os.umask(0o077)
json.dump(c, open(d + "/config.json", "w"), indent=2)
open(d + "/token", "w").write(c["server"]["token"])
shutil.copy(os.path.dirname(base) + "/cli.json", d + "/cli.json")
PY
  }
  launch() {
    "$REAL" server stop >/dev/null 2>&1
    "$REAL" server --background --port "$PORT" > "$D/server.log" 2>&1 < /dev/null 8>&-
    i=0
    until up; do
      i=$((i + 1))
      if [ $i -ge 30 ]; then
        echo "$NAME: its server never came up. Log:" >&2
        tail -5 "$D/server.log" >&2
        exit 1
      fi
      sleep 1
    done
  }
  case "${1:-} ${2:-}" in
    "server stop"|"server restart") shift ;;
    "server "*) die "its server starts by itself; \`$NAME restart\` or \`$NAME stop\`" 2 ;;
  esac
  case "${1:-}" in
    stop)
      [ ! -s "$PINCHTAB_CONFIG" ] || "$REAL" server stop >/dev/null 2>&1
      echo "$NAME: stopped. The next command starts it again."
      exit 0 ;;
    restart)
      # On the config it has, so what `config set` changed takes effect.
      [ -s "$PINCHTAB_CONFIG" ] || configure || exit 1
      case "$EGRESS" in home|tor) sibling "$EGRESS-proxy" || die "its proxy is down" ;; esac
      launch
      echo "$NAME: restarted, with no page loaded."
      exit 0 ;;
  esac
  if ! up; then
    again=; [ ! -s "$PINCHTAB_CONFIG" ] || again=1
    configure || exit 1
    launch
    if [ -n "$again" ]; then
      echo "$NAME: its browser had ended; this is a fresh one with the same settings and no page loaded." >&2
    else
      echo "$NAME: started, $(about). It has no page loaded: nav first." >&2
    fi
  fi
  exec 8>&-
  exec "$REAL" "$@"
fi

# --- a Browser Use cloud browser, through a bridge in this sandbox -------------
# It ends itself CLOUD_MINUTES after it started: Browser Use can't extend a
# browser, and a timer here would not survive the sandbox being suspended between
# turns. Idle time costs $0.02/hour; traffic is the real cost.
if [ "$WHERE" = cloud ]; then
  KEY=$ROOT/cloud-key
  [ -s "$KEY" ] || die "not set up -- the skill has no browser-use.key"
  [ -z "${PINCHTAB_CLOUD_PROFILE:-}" ] || die "PINCHTAB_CLOUD_PROFILE is gone. Run \`pinchtab new <name> --cloud --profile $PINCHTAB_CLOUD_PROFILE\` (on Louie's home IP unless you add --proxy), then use pinchtab-<name>" 2
  not_here "${1:-}" "this browser runs at Browser Use"
  B=$D/browser.json
  END=$D/ends-at
  MINUTES=${PINCHTAB_CLOUD_MINUTES:-60}
  API=https://api.browser-use.com/api/v4/browsers
  PROFILES=https://api.browser-use.com/api/v4/profiles
  api() { curl -sS -m 60 -H "X-Browser-Use-API-Key: $(cat "$KEY")" -H 'Content-Type: application/json' "$@"; }
  bridge_up() { curl -sf -m 5 -H "Authorization: Bearer $(cat "$D/token" 2>/dev/null)" "http://127.0.0.1:$PORT/health" >/dev/null; }
  kill_bridge() { for p in $(pgrep -f "^$REAL bridge --cdp-attach .* --port $PORT\$"); do kill "$p" 2>/dev/null; done; }
  # The bridge has a state dir of its own, and trusts Browser Use's in-cluster
  # proxy, which every page of that browser comes back from (10.0.x.x).
  configure() {
    python3 - "$BASE_CONFIG" "$D" <<'PY'
import json, os, sys
base, d = sys.argv[1:]
c = json.load(open(base))
c.setdefault("server", {})["stateDir"] = d + "/state"
sec = c.setdefault("security", {})
sec["trustedProxyCIDRs"] = ["10.0.0.0/8"]
sec["attach"] = {**sec.get("attach", {}), "enabled": True,
                 "allowHosts": ["*.cdp.browser-use.com"], "allowSchemes": ["https", "wss"]}
os.umask(0o077)
json.dump(c, open(d + "/config.json", "w"), indent=2)
open(d + "/token", "w").write(c["server"]["token"])
PY
  }
  attach() {  # the bridge, to the browser in $B
    kill_bridge
    configure || return 1
    PINCHTAB_CONFIG=$D/config.json setsid nohup "$REAL" bridge --cdp-attach "$(json cdpUrl < "$B")" \
      --port "$PORT" > "$D/bridge.log" 2>&1 < /dev/null 7>&- 8>&- &
    i=0
    until bridge_up; do
      i=$((i + 1))
      [ $i -ge 30 ] && return 1
      sleep 1
    done
  }
  stop_cloud() {
    kill_bridge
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
    f=$ROOT/webproxy-auth.env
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
  start_cloud() {
    stop_cloud > /dev/null
    proxy="\"$EGRESS\"" where="a $EGRESS residential IP" extra=
    [ "$EGRESS" = none ] && proxy=null where="Browser Use's datacenter IP"
    if [ "$EGRESS" = home ]; then
      extra=$(home_proxy) || return 1
      proxy=null where="Louie's home IP"
    fi
    if [ -n "$LOGIN" ]; then
      # Two browsers on one profile would overwrite each other's saves.
      exec 7> "$ROOT/profiles.lock"
      flock 7 2>/dev/null
      for f in "$ROOT"/*/settings; do
        o=${f%/settings} o=${o##*/}
        [ "$o" != "$N" ] && [ "$(sed -n 3p "$f")" = "$LOGIN" ] && cloud_on "$o" || continue
        echo "$NAME: pinchtab-$o has the profile \"$LOGIN\" open, and two browsers would overwrite each other's logins. Use that one, or \`pinchtab-$o stop\` first" >&2
        return 1
      done
      pid=$(profile_id "$LOGIN") || { echo "$NAME: could not list Browser Use profiles" >&2; return 1; }
      [ -n "$pid" ] || { echo "$NAME: Browser Use has no profile named \"$LOGIN\". Creating one is a separate step that needs Louie's explicit yes: pinchtab-cloud profile create <name>" >&2; return 1; }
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
    if ! attach; then
      echo "$NAME: the bridge never attached. Its log:" >&2
      tail -5 "$D/bridge.log" >&2
      stop_cloud >&2
      return 1
    fi
    echo "$NAME: started a cloud browser on $where${LOGIN:+ with the profile \"$LOGIN\"}, ending by itself in $MINUTES minutes. A new browser has no page loaded: nav first." >&2
  }
  # A live browser whose bridge died with a suspended sandbox is re-attached,
  # tabs and all; an ended or lost one is replaced.
  ensure() {
    if cloud_on "$N"; then
      bridge_up || attach || start_cloud
    else
      start_cloud
    fi
  }
  case "${1:-}" in
    start)
      case "${2:-}:${3:-}" in
        --country:us) die "\`start\` is gone. Use pinchtab-cloud-us, a browser of its own" 2 ;;
        --country:[a-z][a-z]|--proxy:home) die "\`start\` is gone. Run \`pinchtab new <name> --cloud --proxy $3\`, then use pinchtab-<name>" 2 ;;
        *) die "there is nothing to start: any command starts it" 2 ;;
      esac ;;
    stop)
      stop_cloud
      exit 0 ;;
    restart)
      start_cloud
      exit $? ;;
    profile)
      [ "${2:-}" = create ] && [ -n "${3:-}" ] || { echo "usage: $NAME profile create <name>" >&2; exit 2; }
      pid=$(profile_id "$3") || { echo "$NAME: could not list Browser Use profiles" >&2; exit 1; }
      [ -z "$pid" ] || { echo "$NAME: a profile named \"$3\" already exists" >&2; exit 1; }
      pid=$(api -X POST "$PROFILES" --data "$(python3 -c 'import json,sys; print(json.dumps({"name": sys.argv[1]}))' "$3")" | json id)
      [ -n "$pid" ] || { echo "$NAME: Browser Use did not create the profile" >&2; exit 1; }
      echo "$NAME: created the profile \"$3\"; use it with \`pinchtab new <name> --cloud --profile $3\`"
      exit 0 ;;
    live)  # a link a person opens to see and drive this browser, e.g. to log in
      ensure || exit 1
      json liveUrl < "$B"
      exit 0 ;;
  esac
  ensure || exit 1
  exec 8>&-
  PINCHTAB_SERVER=http://127.0.0.1:$PORT PINCHTAB_TOKEN=$(cat "$D/token")
  XDG_STATE_HOME=$D/cli${A:+-$A}
  export PINCHTAB_SERVER PINCHTAB_TOKEN XDG_STATE_HOME
  exec "$REAL" "$@"
fi

# --- a saved, logged-in browser shared by every sandbox, one at a time ---------
# `hold` (profile-keeper.mjs) is the only thing that can open it; every other
# command goes through the running keeper or fails. It normally leaves by Louie's
# home IP, which is saved with it.
if [ "$WHERE" = profile ]; then
  P=${1:-}
  if [ "$P" = list ] && [ $# -eq 1 ]; then
    exec python3 "$SKILL_DIR/list-profiles.py"
  fi
  if ! printf '%s' "$P" | grep -Eq '^[a-z0-9][a-z0-9-]{0,39}$' || [ $# -lt 2 ]; then
    echo "usage: $NAME <profile> hold [--new --about \"<whose account, for what>\"] [--proxy <proxy> [--remember]] | ready | status | release | about \"<...>\" | execute-batch, or $NAME list" >&2
    exit 2
  fi
  shift
  S=$PROFILE_DIR/$P/sock
  PINCHTAB_NAME=$NAME-$P PINCHTAB_COMMAND="$NAME $P"
  export PINCHTAB_NAME PINCHTAB_COMMAND
  HOLD="run \`$NAME $P hold\` with the Bash tool's run_in_background: true and timeout: 7200000, then \`$NAME $P ready\`"
  keeper() { curl -s -m 5 --unix-socket "$S" "http://keeper/$1" 2>/dev/null; }
  not_here "$1" "it would work around the hold; $HOLD"
  case "$1" in
    hold)
      shift
      new= use= remember= about=
      while [ $# -gt 0 ]; do
        case "$1" in
          --new) new=1 ;;
          --remember) remember=1 ;;
          --proxy) use=${2:-}; shift ;;
          --about) about=${2:-}; shift ;;
          *) die "hold takes --new, --about <text>, --proxy <proxy> and --remember, not $1" 2 ;;
        esac
        [ $# -eq 0 ] || shift
      done
      if [ -n "$new" ] && [ -z "$about" ]; then
        die "--new needs --about \"<whose account, and what it is good for>\": every session's boot shows it, so other agents know this login exists. No addresses or account numbers" 2
      fi
      [ -n "$new" ] || [ -z "$about" ] || die "--about goes with --new; to change it, \`$NAME $P about \"<text>\"\`" 2
      case "$use" in
        socks5h://*) use=socks5://${use#socks5h://} ;;
        ''|none|home|tor|http://*|https://*|socks4://*|socks5://*) ;;
        *) die "--proxy is home, none, tor, or a proxy URL, not $use" 2 ;;
      esac
      if [ -n "$new$remember" ]; then
        # A proxy URL means nothing in the next sandbox.
        case "$use" in ''|home|none) ;; *) die "only home or none can be saved with a profile" 2 ;; esac
      fi
      [ -z "$remember" ] || [ -n "$use" ] || die "--remember saves the --proxy given with it" 2
      PROFILE_CONFIG=$(python3 - "$SKILL_DIR/profiles.json" "$PROFILE_DIR" "$(port_for "profile-$P")" "$REAL" "$BASE_CONFIG" \
        "$BIN_DIR/pinchtab" "$new" "$use" "$remember" "$about" <<'PY'
import json, os, secrets, sys
conf, d, port, real, base, launcher, new, use, remember, about = sys.argv[1:]
session = os.environ.get("CLAUDE_CODE_REMOTE_SESSION_ID", "").replace("cse_", "session_")
print(json.dumps({**json.load(open(conf)), "dir": d, "port": int(port), "pinchtab": real, "base_config": base,
                  "launcher": launcher, "use_proxy": use, "remember": bool(remember), "about": about,
                  "who": session or os.uname().nodename, "create": bool(new),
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
if s["saved"]:
    print(f"proxy: {s.get('proxy') or 'home'}")
PY
      exit $? ;;
    about)
      [ -n "${2:-}" ] || die "usage: $NAME $P about \"<whose account, and what it is good for>\"" 2
      python3 - "$SKILL_DIR/profiles.json" "$P" "$2" <<'PY'
import json, sys, urllib.error, urllib.request
c = json.load(open(sys.argv[1]))
req = urllib.request.Request(f"{c['url']}/p/{sys.argv[2]}/about", data=json.dumps({"about": sys.argv[3]}).encode(),
                             headers={"Authorization": f"Bearer {c['token']}", "User-Agent": "pinchtab-profile"})
try:
    urllib.request.urlopen(req, timeout=15)
except urllib.error.HTTPError as e:
    sys.exit(f"pinchtab-profile: {json.load(e)['error']}")
print("saved; `pinchtab-profile list` and every session's boot show it")
PY
      exit $? ;;
    release)
      [ -n "$(keeper release)" ] || { echo "$NAME: this sandbox doesn't hold \"$P\"" >&2; exit 1; }
      i=0
      while [ -n "$(keeper status)" ] && [ $i -lt 60 ]; do i=$((i + 1)); sleep 1; done
      echo "released; \`hold\`'s output says what was saved"
      exit 0 ;;
    stop|restart)
      die "\`$1\` would skip saving the login. Use \`$NAME $P release\`$([ "$1" = stop ] || echo ', then hold it again')" 2 ;;
  esac
  door=$(keeper "begin/$$")
  if [ -z "$(printf '%s' "$door" | json port)" ]; then
    detail=$(printf '%s' "$door" | json detail)
    echo "$NAME: \"$P\" is not open here${detail:+: $detail}. $([ -n "$door" ] && echo "Wait with \`$NAME $P ready\`" || echo "To open it, $HOLD")." >&2
    exit 1
  fi
  PINCHTAB_SERVER=http://127.0.0.1:$(printf '%s' "$door" | json port) PINCHTAB_TOKEN=$(printf '%s' "$door" | json token)
  XDG_STATE_HOME=$(printf '%s' "$door" | json cli_state)${A:+-$A}
  # Set only while it is off its saved proxy.
  PINCHTAB_ABOUT=$(printf '%s' "$door" | json about)
  export PINCHTAB_SERVER PINCHTAB_TOKEN XDG_STATE_HOME PINCHTAB_ABOUT
  trap 'keeper "end/$$" >/dev/null' EXIT
  "$REAL" "$@"
  exit $?
fi

# --- Louie's Chrome ------------------------------------------------------------
# A bridge on one of his PCs behind a gate that wants a grant he approved. Bridges
# have no sessions; the CLI's current-tab file tracks the tab.
if [ "$WHERE" = windows ]; then
  # shellcheck source=/dev/null
  . "$WIN_CONF" 2>/dev/null || { echo "$NAME: not set up -- the skill has no windows.json" >&2; exit 1; }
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
  PINCHTAB_COMMAND="$NAME --box $BOX"
  export PINCHTAB_COMMAND
  not_here "${1:-}" "this browser runs on Louie's PC"
  case "${1:-}" in
    stop|restart) die "his Chrome is his to $1; \`$PINCHTAB_COMMAND release\` gives the grant back" 2 ;;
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
  PINCHTAB_SERVER=$WIN_BASE PINCHTAB_TOKEN=$(cat "$G")
  PINCHTAB_HEADERS=$(cat "$WIN_HEADERS")
  # The CLI's current-tab cache, one per agent and PC so subagents don't share a tab.
  XDG_STATE_HOME=/tmp/pinchtab-windows-state-$BOX${A:+-$A}
  export PINCHTAB_SERVER PINCHTAB_TOKEN PINCHTAB_HEADERS XDG_STATE_HOME
fi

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
