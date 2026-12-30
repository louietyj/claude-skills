#!/usr/bin/env python3
"""Lists pinchtab-profile's profiles straight from their store: no browser, no
setup.sh. `pinchtab-profile list` runs it, and so does session-init (--boot), so
that a session knows a login may exist before it would think to look.
"""
import json
import os
import sys
import urllib.request

boot = "--boot" in sys.argv[1:]
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "profiles.json")) as fh:
    conf = json.load(fh)
# Cloudflare turns away urllib's default User-Agent.
req = urllib.request.Request(f"{conf['url']}/p", headers={"Authorization": f"Bearer {conf['token']}",
                                                          "User-Agent": "pinchtab-profile"})
try:
    with urllib.request.urlopen(req, timeout=6 if boot else 15) as res:
        profiles = json.load(res)["profiles"]
except OSError as e:
    sys.exit(f"could not reach the profile store: {e}")

if boot:
    print("Persistent browser profiles (usually logged in to the account described). Look here\n"
          "before saying a site needs Louie's login:\n")
    for p in profiles:
        print("  %-22s %s" % (p["name"], p.get("about") or "(no description)"))
    print('\nTo use one, load the web-browser skill and read "Saved logins". It needs a tracked\n'
          "background command, which Claude Code cloud sessions have.")
else:
    for p in profiles:
        held = "held by " + p["holder"]["who"] if p["held"] else "free"
        print("%-22s proxy: %-6s %-8s %s" % (p["name"], p.get("proxy") or "home", held, p.get("about") or "(no description)"))
