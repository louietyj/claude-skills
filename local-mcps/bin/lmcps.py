#!/usr/bin/env python3
"""Call MCP servers that claude.ai's remote connectors cannot reach: stdio
servers, which have no URL to point a connector at, and HTTP servers whose auth
header name is not on Anthropic's allowlist. Both are reachable from the
code-execution sandbox.

    lmcps servers                          # names + transport + one-liner
    lmcps tools <server> [--schema T1,T2]  # live tools/list
    lmcps call <server> <tool> '{"a": 1}'  # the thing that matters
    lmcps describe <server>                # material for a server's `description`
    lmcps rotate <server> [LABEL]          # next key in the server's `keys` pool
    lmcps index                            # build the tool index; see routine/
    lmcps refresh                          # re-fetch the config, drop caches

Config is Claude Code's `mcpServers` schema, so a block copied out of any
server's README works unchanged. See SKILL.md for where it comes from.
"""
import argparse
import base64
import fnmatch
import gzip
import hashlib
import json
import mimetypes
import os
import queue
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no flock, so starts there go unserialized
    fcntl = None

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
LMCPS_HOME = Path(os.environ.get("LMCPS_HOME", Path.home() / ".lmcps"))

# The running server's stderr, for the watchdog to quote on the way out.
ACTIVE_STDERR = None

# ${VAR} and ${VAR:-default}, as supported in Claude Code's .mcp.json.
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}")

# How long an unanswered `initialize` waits before being repeated.
RESEND_EVERY = 5

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "lmcps", "version": "1"}

# The tool index. Names and descriptions only -- never schemas, so a stale index
# can mislead about what exists but never about how to call it. Descriptions are
# stored whole for `lmcps tools`; `servers` prints names only, as Claude Code's
# deferred-tool list does. BLURB_WIDTH is a display budget, not a storage one.
CATALOG_VERSION = 1
BLURB_WIDTH = 80
STALE_AFTER = timedelta(hours=24)

# The last handshake's result, carrying `serverInfo` and the server's own
# `instructions`. Stashed rather than returned because only `tools` wants it.
# One process spawns at most one server, so there is nothing to collide with.
LAST_INIT = {}


def die(msg):
    print(f"lmcps: {msg}", file=sys.stderr)
    sys.exit(1)


def expand(val, env):
    if not isinstance(val, str):
        return val

    def repl(m):
        name, has_default, default = m.group(1), m.group(2) is not None, m.group(3)
        v = env.get(name)
        if v not in (None, ""):
            return v
        if has_default:
            return default
        die(f"required env var ${{{name}}} is unset and has no default")

    return VAR_RE.sub(repl, val)


# --- config -----------------------------------------------------------------
#
# Resolution order, first hit wins:
#   1. $LMCPS_CONFIG           an explicit path (tests, local development)
#   2. $LMCPS_HOME/config.json the copy fetched earlier this conversation
#   3. config-url.txt          a Dropbox shared link, fetched and then cached
#                              (a second line prefetches the catalog alongside)
#   4. config.json             sitting beside the skill, used as-is
#
# Deliberately no fall back to ~/.claude.json: it exists on a Claude Code
# development machine and never on claude.ai, so it would hide a broken config
# exactly where nobody is testing.

CONFIG_CACHE = LMCPS_HOME / "config.json"


def config_links():
    """The config link, then optionally the catalog link -- also named inside
    the config, but listing it here lets the two downloads overlap."""
    f = SKILL_DIR / "config-url.txt"
    if not f.is_file():
        return []
    lines = (l.strip() for l in f.read_text(encoding="utf-8").splitlines())
    return [l for l in lines if l and not l.startswith("#")]


def bust(url):
    """Dropbox serves share links through a CDN that will happily hand back a
    file you edited ten minutes ago, so force a miss."""
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    q = [(k, v) for k, v in q if k not in ("dl", "_")]
    q += [("dl", "1"), ("_", str(int(time.time())))]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def fetch_config(url):
    try:
        with urllib.request.urlopen(bust(url), timeout=30) as r:
            text = r.read().decode("utf-8")
        # A link whose file was deleted, moved out, or unshared still answers 200
        # -- with Dropbox's own HTML, which otherwise surfaces as "not valid
        # JSON" and reads like the config is malformed when it is untouched.
        if text.lstrip()[:1] == "<":
            die(f"the share link in config-url.txt no longer resolves to a file "
                f"(deleted, moved, or unshared) -- it returned a web page. "
                f"Re-share mcp.json and rebuild the skill. Link: {url}")
        return text
    except urllib.error.HTTPError as e:
        die(f"config link returned HTTP {e.code}. Re-share the file and rebuild the skill.")
    except OSError as e:
        die(f"cannot reach the config link ({e}). Check sandbox network egress for dropbox.com.")


def parse_config(text, source):
    """The whole config document, not just `mcpServers` -- `catalogUrl` sits
    beside it at the top level and would otherwise need a second parse."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as e:
        die(f"config at {source} is not valid JSON: {e}")
    if not isinstance(doc.get("mcpServers"), dict):
        # A share link follows a rename, so a link made for mcp.json keeps
        # working -- and keeps saying `mcp.json` -- once that file has become the
        # catalog. The generic error sends you to inspect a config that is fine.
        if isinstance(doc.get("servers"), dict) and "builtAt" in doc:
            die(f"the link in config-url.txt serves the TOOL INDEX, not the config "
                f"({source}). The two share links are swapped: config-url.txt must "
                f"point at mcp.json, and the catalog link belongs in mcp.json's "
                f"`catalogUrl`.")
        die(f"config at {source} has no `mcpServers` object")
    return doc


def load_config(force_refresh=False):
    explicit = os.environ.get("LMCPS_CONFIG")
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            die(f"$LMCPS_CONFIG points at {p}, which does not exist")
        return parse_config(p.read_text(encoding="utf-8"), p)

    if CONFIG_CACHE.is_file() and not force_refresh:
        return parse_config(CONFIG_CACHE.read_text(encoding="utf-8"), CONFIG_CACHE)

    links = config_links()
    if links:
        url = links[0]
        hint = links[1] if len(links) > 1 else None
        prefetched = {}
        if hint:
            prefetch = threading.Thread(
                target=lambda: prefetched.update(text=fetch_catalog(hint)), daemon=True)
            prefetch.start()
        text = fetch_config(url)
        doc = parse_config(text, url)  # validate before caching
        LMCPS_HOME.mkdir(parents=True, exist_ok=True)
        CONFIG_CACHE.write_text(text, encoding="utf-8")
        # The config stays the authority on where the catalog lives.
        if hint and doc.get("catalogUrl") == hint:
            prefetch.join()
            cache_catalog(prefetched.get("text"))
        return doc

    local = SKILL_DIR / "config.json"
    if local.is_file():
        return parse_config(local.read_text(encoding="utf-8"), local)

    die("no config. Expected config-url.txt or config.json beside the skill, "
        "or $LMCPS_CONFIG. See SKILL.md.")


def load_servers(force_refresh=False):
    return load_config(force_refresh)["mcpServers"]


# --- the tool index ---------------------------------------------------------
#
# Tool names and descriptions, built off-box by routine/refresh.py and read here
# over a share link exactly as the config is. Display-only: `tools` still
# enumerates live, so nothing the model calls is served from here.
#
# Every function below returns None rather than dying. `servers` runs at the top
# of every conversation, so a missing or corrupt index must cost the index and
# nothing else.

CATALOG_CACHE = LMCPS_HOME / "catalog.json"


def parse_catalog(text):
    try:
        cat = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(cat, dict) or not isinstance(cat.get("servers"), dict):
        return None
    return cat


def read_catalog(path):
    try:
        return parse_catalog(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return None


def load_catalog(doc):
    explicit = os.environ.get("LMCPS_CATALOG")
    if explicit:
        return read_catalog(explicit)

    if CATALOG_CACHE.is_file():
        cached = read_catalog(CATALOG_CACHE)
        if cached is not None:
            return cached

    url = doc.get("catalogUrl")
    if not url:
        return None
    return cache_catalog(fetch_catalog(url))


def fetch_catalog(url):
    try:
        with urllib.request.urlopen(bust(url), timeout=30) as r:
            return r.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def cache_catalog(text):
    cat = parse_catalog(text)
    if cat is None:
        return None
    try:
        LMCPS_HOME.mkdir(parents=True, exist_ok=True)
        CATALOG_CACHE.write_text(text, encoding="utf-8")
    except OSError:
        pass  # a cache that cannot be written is slow, not broken
    return cat


def catalog_age(catalog):
    """How long ago the index was built, or None if it does not say."""
    built = catalog.get("builtAt")
    if not isinstance(built, str):
        return None
    try:
        when = datetime.fromisoformat(built.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when


def stale_note(catalog):
    """The only alarm a dead refresh routine gets. Nothing watches that job, so
    it has to report itself where someone is looking."""
    age = catalog_age(catalog)
    if age is None or age < STALE_AFTER:
        return None
    days, hours = age.days, int(age.total_seconds() // 3600)
    ago = f"{days}d" if days else f"{hours}h"
    return f"(index last built {ago} ago -- the refresh routine may be broken)"


def pick(servers, name):
    if name not in servers:
        known = ", ".join(sorted(servers)) or "(none)"
        die(f"unknown server '{name}'. Configured: {known}")
    return servers[name]


# --- key rotation -----------------------------------------------------------
#
# One key per conversation, chosen at random and kept: an Apify run or Firecrawl
# crawl is only visible to the account that started it. Rotation is manual
# because quota errors are too varied to detect -- Alpha Vantage's is a 200.
# A stateless server can set `key_mode: "per_call"` to spread calls across the
# pool instead: each call draws a key at random and nothing is recorded.

KEY_CHOICES = LMCPS_HOME / "keys.json"
KEY_MODES = ("sticky", "per_call")
_per_call_draws = {}  # one process is one call, so its note and env must agree


def key_mode(name, cfg):
    mode = cfg.get("key_mode", "sticky")
    if mode not in KEY_MODES:
        raise ValueError(f"'{name}': `key_mode` must be one of {', '.join(KEY_MODES)}")
    return mode


def key_pool(name, cfg):
    """[(label, vars)]. Raises rather than dying, so `servers` can degrade."""
    pool = cfg.get("keys") or []
    if not isinstance(pool, list):
        raise ValueError(f"'{name}': `keys` must be a list")
    out = []
    for i, k in enumerate(pool, 1):
        if isinstance(k, str):
            out.append((f"#{i}", {"LMCPS_KEY": k}))
        elif isinstance(k, dict):
            out.append((str(k.get("label") or f"#{i}"),
                        {v: str(s) for v, s in k.items() if v != "label"}))
        else:
            raise ValueError(f"'{name}': key #{i} must be a string or an object")
    return out


def load_key_choices():
    try:
        return json.loads(KEY_CHOICES.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_key_choice(name, index):
    choices = load_key_choices()
    choices[name] = index
    LMCPS_HOME.mkdir(parents=True, exist_ok=True)
    KEY_CHOICES.write_text(json.dumps(choices), encoding="utf-8")


def chosen_key(name, cfg):
    """(index, pool), choosing and recording one on first use; None without keys."""
    pool = key_pool(name, cfg)
    if not pool:
        return None
    if key_mode(name, cfg) == "per_call":
        i = _per_call_draws.setdefault(name, random.randrange(len(pool)))
        return i, pool
    i = load_key_choices().get(name)
    if not isinstance(i, int) or not 0 <= i < len(pool):
        i = random.randrange(len(pool))
        save_key_choice(name, i)
    return i, pool


def key_note(name, cfg, this_call=False):
    """Names the key in use by label; its value is never printed."""
    try:
        choice = chosen_key(name, cfg)
        per_call = key_mode(name, cfg) == "per_call"
    except ValueError as e:
        return f"[keys misconfigured: {e}]"
    if choice is None:
        return None
    i, pool = choice
    if per_call:
        if not this_call:
            return f"[keys: {len(pool)}, a random one per call]"
        return f"[key this call: {pool[i][0]} ({i + 1} of {len(pool)}, random per call)]"
    note = f"[key: {pool[i][0]} ({i + 1} of {len(pool)})"
    if len(pool) > 1:
        note += f" -- `lmcps rotate {name}` if it reports its quota spent"
    return note + "]"


def server_env(name, cfg):
    """What the server's `${VAR}`s expand against."""
    try:
        choice = chosen_key(name, cfg)
    except ValueError as e:
        die(str(e))
    if choice is None:
        return os.environ
    i, pool = choice
    return {**os.environ, **pool[i][1]}


# --- permissions ------------------------------------------------------------
#
# Each server's `permissions` decides per tool: deny > ask > allow > default,
# Claude Code's precedence. The default, "annotations", gates any tool not
# marked read-only, so a write tool a server adds later is gated without a
# config change. An "ask" tool runs only on an approval the user gave in the
# lmcps-authorize connector's card. The gate sits in `call`, which every
# tools/call passes through.

EXIT_NEEDS_APPROVAL = 4
EXIT_DENIED = 5

CONVERSATION_FILE = LMCPS_HOME / "conversation.txt"
CONVERSATION_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
CONVERSATION_RE = re.compile(r"[a-z2-9]{8}")

DEFAULTS = ("annotations", "allow", "ask")

# A read-only hint the caller has no way to know, as opposed to one the server omitted.
UNKNOWN = object()


def refuse(code, msg):
    print(f"lmcps: {msg}", file=sys.stderr)
    sys.exit(code)


def conversation_id():
    """Binds approvals to this conversation. Not a secret: it only makes an
    approval useless anywhere else. The sandbox disk lives as long as the
    conversation, so a file is exactly the right lifetime."""
    try:
        cid = CONVERSATION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        cid = ""
    if not CONVERSATION_RE.fullmatch(cid):
        cid = "".join(secrets.choice(CONVERSATION_ALPHABET) for _ in range(8))
        LMCPS_HOME.mkdir(parents=True, exist_ok=True)
        CONVERSATION_FILE.write_text(cid, encoding="utf-8")
    return cid


def permissions(name, cfg):
    """The server's rules, validated. Raises rather than dying, so `servers` can degrade."""
    p = cfg.get("permissions", {})
    if not isinstance(p, dict):
        raise ValueError(f"'{name}': `permissions` must be an object")
    for key in ("deny", "ask", "allow"):
        rules = p.get(key, [])
        if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
            raise ValueError(f"'{name}': `permissions.{key}` must be a list of tool-name globs")
    if p.get("default", "annotations") not in DEFAULTS:
        raise ValueError(f"'{name}': `permissions.default` must be one of {', '.join(DEFAULTS)}")
    return p


def decide(name, cfg, tool, read_only):
    """Returns "deny", "ask" or "allow", or None when that hangs on a hint we
    don't have. `read_only` is a callable, so the tool list is consulted only
    when no rule settles it."""
    p = permissions(name, cfg)
    for verdict in ("deny", "ask", "allow"):
        if any(fnmatch.fnmatchcase(tool, g) for g in p.get(verdict, [])):
            return verdict
    default = p.get("default", "annotations")
    if default != "annotations":
        return default
    hint = read_only()
    if hint is UNKNOWN:
        return None
    return "allow" if hint is True else "ask"


def declared_read_only(name, cfg, tool):
    entry = list_tools(name, cfg)
    found = [t for t in entry["tools"] if t.get("name") == tool]
    if not found and cfg.get("type", "stdio") == "stdio":
        # A cached list can predate a tool the server has since added.
        entry = list_tools(name, cfg, refresh=True)
        found = [t for t in entry["tools"] if t.get("name") == tool]
    return ((found[0].get("annotations") if found else None) or {}).get("readOnlyHint")


def marker(name, cfg, tool, read_only):
    try:
        verdict = decide(name, cfg, tool, lambda: read_only)
    except ValueError:
        return " [permissions misconfigured]"
    return f" [{verdict}]" if verdict in ("ask", "deny") else ""


def gate(name, cfg, tool, arguments):
    """What must happen before tools/call is sent: None, or a redeem to run."""
    try:
        verdict = decide(name, cfg, tool, lambda: declared_read_only(name, cfg, tool))
    except ValueError as e:
        refuse(EXIT_DENIED, f"{e}. Nothing runs until the user fixes mcp.json.")
    if verdict == "allow":
        return None
    if verdict == "deny":
        refuse(EXIT_DENIED, f"'{name}' tool '{tool}' is denied by its `permissions` in "
                            f"mcp.json. Only the user can change that; do not look for "
                            f"another way to run it.")
    return lambda: redeem(name, tool, arguments)


def redeem(name, tool, arguments):
    url = load_config().get("authorizeUrl")
    if not url:
        refuse(EXIT_NEEDS_APPROVAL, f"'{name}' tool '{tool}' needs the user's approval, "
                                    f"but mcp.json has no `authorizeUrl` to get one from.")
    conv = conversation_id()
    body = {"conversation": conv, "server": name, "tool": tool, "args": arguments}
    req = urllib.request.Request(url.rstrip("/") + "/redeem", json.dumps(body).encode(),
                                 {"Content-Type": "application/json",
                                  "User-Agent": f"{CLIENT_INFO['name']}/{CLIENT_INFO['version']}"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            verdict = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        die(f"the approval ledger refused the lookup (HTTP {e.code}): "
            f"{e.read().decode(errors='replace')[:300]}")
    except (OSError, json.JSONDecodeError) as e:
        die(f"cannot reach the approval ledger at {url}: {e}")
    if verdict.get("ok"):
        return
    one = json.dumps(body, ensure_ascii=False)
    every = json.dumps({k: body[k] for k in ("conversation", "server", "tool")})
    refuse(EXIT_NEEDS_APPROVAL, textwrap.dedent(
        f"""\
        '{name}' tool '{tool}' needs the user's approval, and none is on record for this conversation.
        Ask for it with the lmcps-authorize connector, as a native tool call listed BEFORE this command in the same batch:
          authorize_call {one}
        then run this same command again, unchanged. When you expect several calls to this tool, say so in chat and use instead:
          authorize_tool_for_conversation {every}
        If the user declined, stop and ask them. Do not retry, and do not look for another way to run it."""))


# --- transports -------------------------------------------------------------


def rpc(method, _id=None, **params):
    m = {"jsonrpc": "2.0", "method": method, "params": params}
    if _id is not None:
        m["id"] = _id
    return m


# HTTP sessions, kept for the conversation: Apify refuses requests without one
# and hangs per-session state off it. Keyed by the URL and headers that opened
# it, so a changed key never presents a session to the wrong account.
SESSIONS = LMCPS_HOME / "sessions.json"


class SessionExpired(Exception):
    pass


def load_sessions():
    try:
        return json.loads(SESSIONS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_session(slot, record):
    sessions = load_sessions()
    sessions[slot] = record
    LMCPS_HOME.mkdir(parents=True, exist_ok=True)
    # Concurrent calls can race; a lost write costs a handshake, not a corrupt file.
    tmp = SESSIONS.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(sessions), encoding="utf-8")
    os.replace(tmp, SESSIONS)


def read_body(resp):
    """urllib never decompresses, and servers may gzip unasked (the claude.ai relay does)."""
    b = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc or b[:2] == b"\x1f\x8b":
        b = gzip.decompress(b)
    elif "deflate" in enc:
        try:
            b = zlib.decompress(b)
        except zlib.error:  # raw deflate, no zlib header
            b = zlib.decompress(b, -zlib.MAX_WBITS)
    return b.decode(errors="replace")


def http_post(name, url, headers, message):
    """Returns (response headers, body); body is None for a 202 to a notification."""
    req = urllib.request.Request(url, data=json.dumps(message).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw, got = read_body(r), r.headers
    except urllib.error.HTTPError as e:
        detail = read_body(e)[:300]
        # The spec's signal that a session is gone -- the one failure we retry.
        if e.code == 404 and "Mcp-Session-Id" in headers:
            raise SessionExpired()
        if e.code in (401, 403):
            die(f"{e.code} from '{name}': the server rejected the configured "
                f"headers. {detail}")
        die(f"HTTP {e.code} from '{name}': {detail}")
    except OSError as e:
        die(f"cannot reach '{name}' at {url}: {e}")
    if not raw.strip():
        return got, None
    # Plain JSON, or SSE-framed as one or more `data:` lines.
    if raw.lstrip().startswith("data:") or "\ndata:" in raw:
        raw = "".join(l[len("data:"):].strip() for l in raw.splitlines()
                      if l.startswith("data:"))
    try:
        return got, json.loads(raw)
    except json.JSONDecodeError:
        die(f"'{name}' returned a non-JSON body: {raw[:300]}")


def open_session(name, url, headers):
    """A record with no id marks a stateless server, so later calls skip the
    handshake. Refusing initialize counts too: such a server may still serve calls."""
    got, init = http_post(name, url, headers, rpc(
        "initialize", "lmcps-init", protocolVersion=PROTOCOL_VERSION,
        capabilities={}, clientInfo=CLIENT_INFO))
    result = (init or {}).get("result")
    if result is None:
        return {"id": None, "init": {}}
    record = {"id": got.get("Mcp-Session-Id"), "init": result,
              "version": result.get("protocolVersion") or PROTOCOL_VERSION}
    http_post(name, url, session_headers(headers, record),
              rpc("notifications/initialized"))
    return record


def session_headers(headers, record):
    if not record.get("id"):
        return headers
    return {**headers, "Mcp-Session-Id": record["id"],
            "MCP-Protocol-Version": record["version"]}


def call_http(name, cfg, method, params, before_send=None):
    keyenv = server_env(name, cfg)
    url = expand(cfg["url"], keyenv)
    # Cloudflare 403s urllib's default `Python-urllib/3.x` (Alpha Vantage does).
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream",
               "Accept-Encoding": "identity",
               "User-Agent": f"{CLIENT_INFO['name']}/{CLIENT_INFO['version']}"}
    # Whatever the config asks for, verbatim. The header name is the whole point
    # of this path: a connector could not have sent `tomtom-api-key` at all.
    for k, v in (cfg.get("headers") or {}).items():
        headers[k] = expand(v, keyenv)

    fingerprint = hashlib.sha256(json.dumps([url, headers], sort_keys=True)
                                 .encode()).hexdigest()[:16]
    slot = f"{name}:{fingerprint}"
    record = load_sessions().get(slot)
    if record is None:
        record = open_session(name, url, headers)
        save_session(slot, record)
    message = rpc(method, "lmcps-1", **params)
    if before_send:
        before_send()
    try:
        _, resp = http_post(name, url, session_headers(headers, record), message)
    except SessionExpired:
        record = open_session(name, url, headers)
        save_session(slot, record)
        _, resp = http_post(name, url, session_headers(headers, record), message)
    LAST_INIT.update(record.get("init") or {})
    if resp is None:
        die(f"'{name}' sent an empty response to {method}")
    return resp


def start_lock(name, cmd):
    """Serialize starts of one command. Two cold `npx -y <pkg>` installs into
    the same directory corrupt each other (ENOTEMPTY, MODULE_NOT_FOUND, or a
    tree left broken). The fd is also handed to the server, so an install
    orphaned by a killed lmcps keeps holding the lock until it finishes."""
    if fcntl is None:
        return None
    locks = LMCPS_HOME / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(cmd).encode()).hexdigest()[:16]
    fd = os.open(locks / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"lmcps: waiting for another start of '{name}' to finish "
              f"(a first start installs its package)", file=sys.stderr)
        fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def call_stdio(name, cfg, method, params, before_send=None):
    keyenv = server_env(name, cfg)
    env = dict(os.environ)
    for k, v in (cfg.get("env") or {}).items():
        env[k] = expand(str(v), keyenv)
    command = expand(cfg["command"], keyenv)
    # Resolving ourselves only sharpens the error on Linux, but it is what finds
    # `npx.cmd` on Windows, so one config exercises both.
    resolved = shutil.which(command, path=env.get("PATH"))
    if resolved is None:
        die(f"'{name}': command not found: {command}")
    cmd = [resolved] + [expand(a, keyenv) for a in cfg.get("args", [])]

    # A server that fails to start says why on stderr. Discard it and every such
    # failure becomes the same unhelpful "exited before responding to initialize".
    errf = tempfile.TemporaryFile()
    # Published for the watchdog, which os._exit()s and so unwinds nothing:
    # without this a timeout is the one failure that quotes no stderr at all.
    global ACTIVE_STDERR
    ACTIVE_STDERR = errf
    work = LMCPS_HOME / "work"
    work.mkdir(parents=True, exist_ok=True)
    lock = start_lock(name, cmd)
    try:
        # MCP stdio is UTF-8 by specification. `text=True` alone would decode
        # with the locale encoding, silently mangling non-ASCII rather than failing.
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=errf, env=env, cwd=str(work),
                             text=True, encoding="utf-8", errors="replace",
                             bufsize=1, pass_fds=() if lock is None else (lock,))
    except OSError as e:
        # `which` already proved it exists, so this is unrunnable, not absent.
        die(f"'{name}': cannot execute {cmd[0]}: {e}")

    def stderr_tail():
        try:
            errf.seek(0)
            tail = errf.read().decode(errors="replace").strip().splitlines()[-8:]
            return "\n  " + "\n  ".join(tail) if tail else ""
        except Exception:
            return ""

    def send(obj):
        try:
            p.stdin.write(json.dumps(obj) + "\n")
            p.stdin.flush()
        except (BrokenPipeError, ValueError):
            die(f"'{name}' closed its input before the exchange finished."
                + stderr_tail())

    # Read on a thread so the wait below can be interrupted. select() is not an
    # option: this runs on Windows too, where it does not work on pipes.
    inbox = queue.Queue()
    threading.Thread(target=lambda: ([inbox.put(l) for l in p.stdout],
                                     inbox.put(None)), daemon=True).start()

    def await_id(want, resend=None):
        """Read until our response arrives, answering the server's own requests
        on the way. Skipping one is a real hang: a server blocked on `roots/list`
        waits for a reply that never comes, and we sit there until the timeout.

        `resend` repeats a request that has gone unanswered. `npx -y <pkg>` on a
        cold cache drains stdin while installing and only then execs the server,
        so the first write is swallowed and the server starts to an empty pipe:
        both sides then wait forever, and the call dies at whatever the deadline
        happens to be. Repeating is safe -- reusing the id means a server that
        did hear us just answers twice, and we take the first."""
        while True:
            try:
                line = inbox.get(timeout=RESEND_EVERY)
            except queue.Empty:
                if resend is not None:
                    send(resend)
                continue
            if line is None:  # stdout closed: the server is gone
                return None
            line = line.strip()
            if not line.startswith("{"):  # log noise, as the SDK's ReadBuffer does
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == want:
                return msg
            if "method" in msg and "id" in msg:
                send(respond_to(msg))

    hello = rpc("initialize", "lmcps-init", protocolVersion=PROTOCOL_VERSION,
                capabilities={}, clientInfo=CLIENT_INFO)
    send(hello)
    init = await_id("lmcps-init", resend=hello)
    # Any answer means the install is done. Unlocking here also unlocks the
    # server's inherited copy: a flock belongs to the open file, not the fd.
    if lock is not None:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
    if init is None:
        die(f"'{name}' exited before responding to initialize." + stderr_tail())
    LAST_INIT.update(init.get("result") or {})
    send(rpc("notifications/initialized"))
    # Only now, so a server that never starts does not spend an approval.
    if before_send:
        before_send()
    send(rpc(method, "lmcps-call", **params))
    resp = await_id("lmcps-call")
    try:
        p.stdin.close()
        p.wait(timeout=5)
    except Exception:
        p.kill()
    if resp is None:
        die(f"'{name}' gave no response to {method}." + stderr_tail())
    return resp


def respond_to(req):
    """Answer a server->client request. We declare no capabilities, so a
    well-behaved server should not ask; some do anyway, and "method not found"
    unblocks them. roots/list gets an empty list, which is true and cheaper than
    making the server handle an error."""
    if req.get("method") == "roots/list":
        return {"jsonrpc": "2.0", "id": req["id"], "result": {"roots": []}}
    return {"jsonrpc": "2.0", "id": req["id"],
            "error": {"code": -32601,
                      "message": f"lmcps does not implement {req.get('method')}"}}


def call(name, cfg, method, params):
    ttype = cfg.get("type", "stdio")
    before_send = None
    if method == "tools/call":
        before_send = gate(name, cfg, params["name"], params.get("arguments", {}))
    if ttype in ("http", "streamable-http"):
        resp = call_http(name, cfg, method, params, before_send)
    elif ttype == "stdio":
        resp = call_stdio(name, cfg, method, params, before_send)
    else:
        die(f"'{name}': transport '{ttype}' is not supported (stdio and "
            f"http/streamable-http only)")
    if "error" in resp:
        e = resp["error"]
        die(f"'{name}' returned error {e.get('code')}: {e.get('message')}")
    return resp.get("result", {})


# --- verbs ------------------------------------------------------------------


def list_tools(name, cfg, refresh=False):
    """Live tools/list plus what the server said about itself at startup. Only
    stdio results are cached: HTTP listing is cheap, and a session's tools can
    change mid-conversation (Apify adds Actors as tools)."""
    http = cfg.get("type") in ("http", "streamable-http")
    cache = LMCPS_HOME / "tools" / f"{name}.json"
    if not http and cache.is_file() and not refresh:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass

    entry = {"tools": call(name, cfg, "tools/list", {}).get("tools", []),
             "instructions": LAST_INIT.get("instructions"),
             "serverInfo": LAST_INIT.get("serverInfo")}
    if not http:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(entry), encoding="utf-8")
    return entry


def first_line(text):
    return (text or "").strip().splitlines()[0] if (text or "").strip() else ""


def blurb(text, width=BLURB_WIDTH):
    """Display only; the index stores descriptions whole. Collapses whitespace
    rather than cutting at the first newline, because a tool's `description` is
    often a paragraph whose first line is a fragment. ASCII "..." rather than an
    ellipsis, to print through whatever encoding we are handed."""
    s = " ".join((text or "").split())
    return s if len(s) <= width else s[:width - 3] + "..."


def print_index(name, cfg, entry):
    """The tool lines under one server. Absent, failed and enormous all have to
    print something, because this runs at the top of every conversation."""
    if entry is None:
        print(f"  (tools not indexed -- lmcps tools {name})")
        return
    if entry.get("error"):
        print(f"  (index failed: {blurb(str(entry['error']))})")
        return
    tools = entry.get("tools") or []
    if not tools:
        print("  (no tools)")
        return
    # An index built before it recorded hints has no `readOnly`, which is not the
    # same as a server declaring none.
    def tag(t):
        return marker(name, cfg, t.get("name", ""), t.get("readOnly", UNKNOWN))

    # Every name, uncapped: a name costs a word, and hiding one hides what exists.
    names = ", ".join(t.get("name", "") + tag(t) for t in tools)
    print(textwrap.fill(names, width=100, initial_indent="  ",
                        subsequent_indent="  ", break_on_hyphens=False))


def cmd_servers(args):
    doc = load_config()
    servers = doc["mcpServers"]
    if not servers:
        print("No servers configured.")
        return
    # Never dies, and the config is authoritative: a server the index knows and
    # the config does not is dropped, because printing it invites a call that
    # fails on `unknown server`.
    catalog = load_catalog(doc)
    indexed = (catalog or {}).get("servers") or {}

    width = max(len(n) for n in servers)
    for name in sorted(servers):
        cfg = servers[name]
        ttype = cfg.get("type", "stdio")
        desc = first_line(cfg.get("description")) or \
            f"(no description -- run `lmcps tools {name}`)"
        print(f"{name.ljust(width)}  {ttype.ljust(6)}  {desc}")
        note = key_note(name, cfg)
        if note:
            print(f"  {note}")
        if catalog is not None:
            print_index(name, cfg, indexed.get(name))

    print()
    print(f"Tools marked [ask] need the user's approval through the lmcps-authorize "
          f"connector, and [deny] ones\nnever run. This conversation's id for "
          f"approvals: {conversation_id()}")
    if catalog is None:
        print("No tool index available -- `lmcps tools <server>` lists one server's "
              "tools live.")
    else:
        note = stale_note(catalog)
        if note:
            print(note)
        # The redundancy is deliberate. A catalog without it reads like enough to
        # call from, and a confabulated `lmcps call` costs a full spawn to find out.
        print("The index above is tool names ONLY. You do NOT know what any tool "
              "does beyond\nits name, nor its parameters. Run `lmcps tools <server>` "
              "for descriptions and\n`lmcps tools <server> --schema <tool>` before "
              "calling one, and do not guess.")
    print(f"`lmcps tools <server>` for a tool list, "
          f"`lmcps call <server> <tool> '{{...}}'` to invoke one.")


def cmd_tools(args):
    servers = load_servers()
    cfg = pick(servers, args.server)
    entry = list_tools(args.server, cfg, refresh=args.refresh)
    tools = entry["tools"]

    # The machine-readable form `index` consumes from its child processes.
    if args.json:
        print(json.dumps(entry))
        return

    if args.schema:
        by_name = {t.get("name"): t for t in tools}
        wanted = [n.strip() for n in args.schema.split(",") if n.strip()]
        missing = [n for n in wanted if n not in by_name]
        if missing:
            known = ", ".join(by_name) or "(none)"
            die(f"'{args.server}' has no tool '{', '.join(missing)}'. Tools: {known}")
        # The shape native tool definitions arrive in -- one line, keys sorted at
        # every level -- so these read like every other tool, not a new format.
        for n in wanted:
            t = by_name[n]
            print(json.dumps({"description": t.get("description", ""), "name": n,
                              "parameters": t.get("inputSchema", {})}, sort_keys=True))
        return

    note = key_note(args.server, cfg)
    if note:
        print(f"{note}\n")
    # Optional in the protocol; plenty of servers omit both.
    title = (entry.get("serverInfo") or {}).get("title")
    if title:
        print(f"{title}\n")
    if entry.get("instructions"):
        print(entry["instructions"].strip() + "\n")

    if not tools:
        print(f"'{args.server}' exposes no tools.")
        return
    names = [t.get("name", "") + marker(args.server, cfg, t.get("name", ""),
                                        (t.get("annotations") or {}).get("readOnlyHint"))
             for t in tools]
    width = max(len(n) for n in names)
    for n, t in zip(names, tools):
        print(f"{n.ljust(width)}  {first_line(t.get('description'))}")
    print(f"\n`lmcps tools {args.server} --schema <tool>[,<tool>...]` for full input schemas.")


def cmd_describe(args):
    """Gather what a server says about itself, for the caller to write the
    `description` from. It offers no generated line on purpose: every mechanical
    candidate looked pasteable while answering the wrong question, and so got
    pasted. Reducing this to one useful sentence is a judgement call."""
    servers = load_servers()
    cfg = pick(servers, args.server)
    entry = list_tools(args.server, cfg, refresh=args.refresh)
    info = entry.get("serverInfo") or {}
    instructions = entry.get("instructions")

    print(f"{args.server} -- {info.get('title') or info.get('name') or 'no serverInfo'}, "
          f"{len(entry['tools'])} tools\n")
    for t in entry["tools"]:
        print(f"  {t.get('name', '')}: {first_line(t.get('description'))}")
    if instructions:
        print("\nThe server's own instructions:\n")
        print(instructions.strip())

    print(f"\n{'-' * 70}\nNow write this server's `description` into its block in mcp.json:\n")
    print('  "description": "..."\n')
    print("One line, in the words someone would use when they need this server --\n"
          "the subjects it covers, not the tools it exposes. `lmcps servers` prints\n"
          "it at the top of every conversation and nothing else is read, so it is\n"
          "the whole of what decides whether this server ever gets picked.")


# Python knows only audio/x-wav on Linux; Windows' registry hides the gap.
EXTENSIONS = {"audio/wav": ".wav"}


def render_content(blocks, out_dir, stem):
    """Text verbatim; binary blocks go to disk and leave their path in place."""
    parts = []
    for i, c in enumerate(blocks):
        kind = c.get("type")
        if kind == "text":
            parts.append(c.get("text", ""))
            continue
        if kind == "resource_link":
            parts.append(f"[resource_link: {c.get('uri')}]")
            continue
        res = c.get("resource", {}) if kind == "resource" else c
        if "text" in res:
            parts.append(res["text"])
            continue
        data = res.get("blob") if kind == "resource" else res.get("data")
        if data is None:
            parts.append(f"[{kind} block, not rendered]")
            continue
        mime = res.get("mimeType", "")
        out_dir.mkdir(parents=True, exist_ok=True)
        ext = EXTENSIONS.get(mime) or mimetypes.guess_extension(mime) or ".bin"
        path = out_dir / f"{stem}-{i}{ext}"
        path.write_bytes(base64.b64decode(data))
        parts.append(f"[{kind}: {path.resolve()} ({mime}, {path.stat().st_size} bytes)]")
    return "\n".join(parts)


def cmd_call(args):
    servers = load_servers()
    cfg = pick(servers, args.server)
    # "-" reads stdin: one command-line argument is capped at 128 KiB on Linux.
    raw = sys.stdin.read() if args.arguments == "-" else args.arguments
    try:
        arguments = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as e:
        die(f"arguments are not valid JSON: {e}")
    # A failure may be a spent quota, so say which key was spent.
    note = key_note(args.server, cfg, this_call=True)
    try:
        result = call(args.server, cfg, "tools/call",
                      {"name": args.tool, "arguments": arguments})
    except SystemExit as e:
        # A refusal never reached the server, so no quota was spent.
        if note and e.code == 1:
            print(f"lmcps: {note}", file=sys.stderr)
        raise

    stem = f"{args.server}-{args.tool}-{time.time_ns()}"
    text = render_content(result.get("content", []), Path(args.out_dir), stem)
    if not text and "structuredContent" in result:
        text = json.dumps(result["structuredContent"], indent=2)
    if not text:
        text = json.dumps(result, indent=2)

    # An in-band failure arrives as a perfectly good result, so without this it
    # would print to stdout and exit 0 -- indistinguishable from success.
    if result.get("isError"):
        print(f"lmcps: '{args.server}' tool '{args.tool}' failed:\n{text}",
              file=sys.stderr)
        if note:
            print(f"lmcps: {note}", file=sys.stderr)
        sys.exit(1)
    print(text)


def cmd_rotate(args):
    servers = load_servers()
    cfg = pick(servers, args.server)
    try:
        choice = chosen_key(args.server, cfg)
        per_call = key_mode(args.server, cfg) == "per_call"
    except ValueError as e:
        die(str(e))
    if choice is None:
        die(f"'{args.server}' has no `keys` to rotate through")
    if per_call:
        die(f"'{args.server}' draws a random key for every call (`key_mode: per_call`), "
            f"so there is nothing to rotate")
    i, pool = choice
    if args.to is None:
        i = (i + 1) % len(pool)
    else:
        labels = [label for label, _ in pool]
        if args.to in labels:
            i = labels.index(args.to)
        elif args.to.isdigit() and 1 <= int(args.to) <= len(pool):
            i = int(args.to) - 1
        else:
            die(f"'{args.server}' has no key '{args.to}'. Keys: {', '.join(labels)}")
    save_key_choice(args.server, i)
    print(f"{args.server}: now using key {pool[i][0]} ({i + 1} of {len(pool)}). "
          f"Runs or jobs started under another key stay with it; "
          f"`lmcps rotate {args.server} <label>` switches back.")


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def enumerate_server(name, timeout):
    """One server's tools, in a child process. `die` exits and the watchdog
    calls os._exit, so an in-process loop would let one sick server end the
    whole build; a process boundary buys per-server timeouts and containment for
    the price of an interpreter start."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--timeout", str(timeout),
           "tools", name, "--json", "--refresh"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout + 30)
    except subprocess.TimeoutExpired as e:
        # `run` attaches what it read before giving up, which includes the
        # child's own stderr tail.
        lines = (e.stderr or "").strip().splitlines()
        said = lines[-1].strip() if lines else ""
        return None, f"timed out after {timeout}s" + (f" -- last stderr: {said}" if said else "")
    except OSError as e:
        return None, f"could not run lmcps: {e}"
    if p.returncode != 0:
        # The child's `die` already prefixed itself; this string gets re-prefixed
        # on the way out, and reads badly stuttered otherwise.
        lines = [l for l in (p.stderr or "").strip().splitlines() if l.strip()]
        why = first_line("\n".join(lines)).removeprefix("lmcps: ")
        # `why` is one line by contract and lands in the catalog, but the
        # watchdog quotes the server *after* its verdict -- so the rest goes to
        # our stderr instead of being dropped.
        for extra in lines[1:][-8:]:
            print(extra, file=sys.stderr)
        return None, why or f"exited {p.returncode}"
    try:
        entry = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None, "did not return a tool list"
    # Stored whole, truncated at display time: the index is expensive to rebuild,
    # so the column budget stays a rendering decision rather than a stored one.
    return [{"name": t.get("name", ""), "description": t.get("description") or "",
             "readOnly": (t.get("annotations") or {}).get("readOnlyHint")}
            for t in entry.get("tools") or []], None


def cmd_index(args):
    """Build the tool index. Pure: it spawns servers and emits JSON, and knows
    nothing about where that JSON is kept -- routine/refresh.py does the I/O."""
    servers = load_servers()
    previous = {}
    if args.previous:
        previous = (read_catalog(args.previous) or {}).get("servers") or {}

    now = utcnow()
    out = {"version": CATALOG_VERSION, "builtAt": now,
           "builtBy": args.built_by, "servers": {}}
    failed = []
    for name in sorted(servers):
        t0 = time.monotonic()
        tools, err = enumerate_server(name, args.per_server_timeout)
        # Per-server duration, always: a server creeps up on a deadline rather
        # than crossing it from nowhere, and nothing was recording the creep.
        print(f"lmcps: '{name}' took {time.monotonic() - t0:.0f}s", file=sys.stderr)
        if err is None:
            out["servers"][name] = {"builtAt": now, "tools": tools, "error": None}
            continue
        failed.append(name)
        print(f"lmcps: '{name}' did not enumerate: {err}", file=sys.stderr)
        # Merge, don't replace. One npm-registry hiccup must not blank an entry
        # that was good an hour ago and will be good again next run.
        kept = previous.get(name)
        if isinstance(kept, dict) and kept.get("tools"):
            out["servers"][name] = kept
        else:
            out["servers"][name] = {"builtAt": now, "tools": [], "error": err}

    text = json.dumps(out, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    summary = (f"Indexed {len(servers) - len(failed)}/{len(servers)} server(s)"
               + (f"; kept or flagged: {', '.join(failed)}" if failed else ""))
    print(summary, file=sys.stderr)


def cmd_refresh(args):
    for stale in LMCPS_HOME.glob("tools/*.json"):
        stale.unlink()
    CATALOG_CACHE.unlink(missing_ok=True)
    servers = load_servers(force_refresh=True)
    print(f"Config refreshed: {len(servers)} server(s) -- "
          f"{', '.join(sorted(servers)) or '(none)'}")


def watchdog(seconds):
    """Portable deadline. signal.alarm is POSIX-only, and this runs on a Windows
    development machine as well as in the Linux sandbox."""
    def fire():
        print(f"lmcps: timed out after {seconds}s", file=sys.stderr)
        if ACTIVE_STDERR is not None:
            try:
                ACTIVE_STDERR.seek(0)
                tail = ACTIVE_STDERR.read().decode(errors="replace").strip()
                for line in tail.splitlines()[-8:]:
                    print(f"lmcps:   {line}", file=sys.stderr)
                if not tail:
                    print("lmcps:   (the server wrote nothing to stderr)",
                          file=sys.stderr)
            except Exception:
                pass
        os._exit(1)
    t = threading.Timer(seconds, fire)
    t.daemon = True
    t.start()


def main():
    ap = argparse.ArgumentParser(prog="lmcps", description=__doc__.splitlines()[0])
    ap.add_argument("--timeout", type=int, default=None,
                    help="seconds before giving up (default: 300, or 900 for `index`, "
                         "which spawns every server in turn)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("servers", help="configured servers; reads the config, spawns nothing"
                   ).set_defaults(fn=cmd_servers)

    p = sub.add_parser("tools", help="a server's tools")
    p.add_argument("server")
    p.add_argument("--schema", metavar="TOOLS",
                   help="input schemas for comma-separated tools, one line each")
    p.add_argument("--refresh", action="store_true", help="re-enumerate, ignoring the cache")
    p.add_argument("--json", action="store_true", help="the raw tools/list entry")
    p.set_defaults(fn=cmd_tools)

    p = sub.add_parser("call", help="invoke a tool")
    p.add_argument("server")
    p.add_argument("tool")
    p.add_argument("arguments", nargs="?", default="",
                   help="JSON object of arguments, or - to read it from stdin (for large arguments)")
    p.add_argument("--out-dir", default=str(LMCPS_HOME / "out"), metavar="DIR",
                   help="where image, audio and binary resource blocks are saved")
    p.set_defaults(fn=cmd_call)

    p = sub.add_parser("rotate", help="switch a server to its next key, or to a named one")
    p.add_argument("server")
    p.add_argument("to", nargs="?", metavar="LABEL", help="a key's label or 1-based number")
    p.set_defaults(fn=cmd_rotate)

    p = sub.add_parser("describe", help="a paste-ready `description` for a newly added server")
    p.add_argument("server")
    p.add_argument("--refresh", action="store_true", help="re-enumerate, ignoring the cache")
    p.set_defaults(fn=cmd_describe)

    p = sub.add_parser("index", help="build the tool index (see routine/refresh.py)")
    p.add_argument("--previous", metavar="FILE", help="last build, for the merge")
    p.add_argument("--out", metavar="FILE", help="write here instead of stdout")
    p.add_argument("--built-by", default="lmcps", metavar="ID",
                   help="stamped into the index, to spot a stale builder")
    p.add_argument("--per-server-timeout", type=int, default=120, metavar="SECS")
    p.set_defaults(fn=cmd_index)

    sub.add_parser("refresh", help="re-fetch the config and drop cached tool lists"
                   ).set_defaults(fn=cmd_refresh)

    # Servers write real prose in their tool descriptions -- TomTom's contain
    # arrows and dashes. Whatever locale the sandbox hands us, that must print
    # rather than crash the command that was about to do useful work.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")

    args = ap.parse_args()
    # One deadline covers one server, except for `index`, which is N of them.
    #
    # 300s, not 120s, because a cold `npx -y <pkg>` install is the cost here and
    # it is wildly variable: the same 60-package tree measured 15s, 46s, and
    # >120s across sandboxes, and ~300s on the cron box. A ceiling inside that
    # range fails a coin flip, and the retry only looks instant because the
    # killed attempt left most of the install cached.
    watchdog(args.timeout if args.timeout is not None
             else (900 if args.cmd == "index" else 300))
    args.fn(args)


if __name__ == "__main__":
    main()
