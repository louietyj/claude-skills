"""Exercise pinchtab.sh with a fake pinchtab binary: which browser a name reaches,
what a name may and may not do, and what the old commands say. No browser, no
network.

    python test_launcher.py [Test.name ...]
"""
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Prints how it was called. Its "server" answers /health on the port it was given.
FAKE = """\
#!/usr/bin/env python3
import http.server, json, os, signal, subprocess, sys
args, conf = sys.argv[1:], os.environ.get("PINCHTAB_CONFIG", "main")
pidfile = os.path.join(os.environ["FAKE_DIR"], conf.replace("/", "_") + ".pid")
if args[:1] == ["serve"]:
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(200); self.end_headers()
        def log_message(self, *a): pass
    http.server.HTTPServer(("127.0.0.1", int(args[1])), H).serve_forever()
if args[:2] == ["server", "--background"]:
    p = subprocess.Popen([sys.argv[0], "serve", args[3]], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(pidfile, "w").write(str(p.pid))
    open(os.path.join(os.environ["FAKE_DIR"], "starts"), "a").write(conf + "\\n")
elif args == ["server", "stop"]:
    if os.path.exists(pidfile):
        os.kill(int(open(pidfile).read()), signal.SIGKILL)
        os.remove(pidfile)
else:
    print(json.dumps({"args": args, "env": {k: v for k, v in os.environ.items() if k.startswith(("PINCHTAB_", "XDG_"))}}))
"""


class Launcher(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="launcher-test-"))
        self.root, self.bin, skill, base = (self.dir / d for d in ("root", "bin", "skill", "base"))
        for d in (self.bin, skill, base):
            d.mkdir()
        real = self.dir / "real"
        real.write_text(FAKE)
        # The proxy skills, as commands already set up. Starting one leaves a daemon.
        for name in ("home-proxy", "tor-proxy"):
            (self.bin / name).write_text('#!/bin/sh\n[ "$1" != tz ] || echo America/Los_Angeles\n'
                                         '[ "$1" != start ] || setsid sleep 40 >/dev/null 2>&1 </dev/null &\n')
        # The timezone lookup must not leave the machine; health checks may pass.
        (self.bin / "curl").write_text(f'#!/bin/sh\ncase "$*" in *ipinfo.io*) echo Europe/Paris ;; *browser-use.com*) exit 7 ;; *) exec {shutil.which("curl")} --noproxy "*" "$@" ;; esac\n')
        (base / "config.json").write_text(json.dumps({"server": {"token": "tok", "port": "9867"}, "browser": {
            "cloak": {"fingerprintSeed": "1", "platform": "windows", "timezone": "America/Chicago"}}}))
        (base / "cli.json").write_text('{"autoshot": true}')
        launcher = self.bin / ".launcher"
        launcher.write_text("#!/bin/sh\n" + textwrap.dedent(f"""\
            REAL={real} ROOT={self.root} BIN_DIR={self.bin} LAUNCHER={launcher} SKILL_DIR={skill}
            BASE_CONFIG={base}/config.json PROFILE_DIR={self.dir}/profiles
            WIN_CONF={self.dir}/win.conf WIN_HEADERS={self.dir}/win.headers
            """) + (HERE / "pinchtab.sh").read_text())
        (self.dir / "win.conf").write_text("WIN_BASE=http://127.0.0.1:1\n")
        for f in (real, launcher, *self.bin.iterdir()):
            f.chmod(0o755)
        for c in ("", "-home", "-tor", "-cloud", "-cloud-us", "-proxy", "-profile", "-windows"):
            (self.bin / f"pinchtab{c}").symlink_to(launcher)
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("PINCHTAB_", "CLOAK_", "XDG_"))},
                    "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_DIR": str(self.dir)}
        # Test ports of their own: a browser of this sandbox may hold the usual ones.
        self.root.mkdir()
        (self.root / "ports").write_text("".join(f"x{i}\n" for i in range(500 + os.getpid() % 500)))

    def tearDown(self):
        for f in self.dir.glob("*.pid"):
            subprocess.run(["kill", "-9", f.read_text()])
        shutil.rmtree(self.dir)

    def run_(self, cmd, *args, **env):
        return subprocess.run([str(self.bin / cmd), *args], env={**self.env, **env}, text=True, capture_output=True, timeout=20)

    def call(self, cmd, *args, **env):
        out = self.run_(cmd, *args, **env)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout), out.stderr

    def refused(self, cmd, *args, says, **env):
        out = self.run_(cmd, *args, **env)
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn(says, out.stderr)

    def config(self, name):
        return json.loads((self.root / name / "config.json").read_text())

    def starts(self):
        f = self.dir / "starts"
        return f.read_text().splitlines() if f.exists() else []

    def test_plain_pinchtab_is_the_binary(self):
        got, _ = self.call("pinchtab", "nav", "a b", PINCHTAB_AGENT="x")
        self.assertEqual((got["args"], got["env"]), (["nav", "a b"], {"PINCHTAB_AGENT": "x"}))

    def test_home_is_its_own_browser_on_the_home_proxy(self):
        got, err = self.call("pinchtab-home", "nav", "u", PINCHTAB_SESSION="ses_of_plain_pinchtab", PINCHTAB_SERVER="http://x")
        self.assertIn("started, in this sandbox, through Louie's home IP", err)
        self.assertEqual(got["env"]["PINCHTAB_CONFIG"], str(self.root / "home/config.json"))
        self.assertEqual(got["env"]["PINCHTAB_NAME"], "pinchtab-home")
        for leaked in ("PINCHTAB_SESSION", "PINCHTAB_SERVER", "PINCHTAB_ABOUT"):
            self.assertNotIn(leaked, got["env"])
        c = self.config("home")
        self.assertEqual(c["browser"]["proxy"], {"server": "socks5://127.0.0.1:1080"})
        self.assertEqual((c["browser"]["cloak"]["platform"], c["browser"]["cloak"]["timezone"]), ("linux", "America/Los_Angeles"))
        self.assertTrue(c["security"]["trustLoopbackProxy"])
        self.assertTrue((self.root / "home/cli.json").exists())
        self.assertEqual(self.call("pinchtab-home", "url")[1], "", "running already")

    def test_browsers_share_no_port_state_or_device(self):
        self.call("pinchtab-home", "url")
        self.call("pinchtab-tor", "url")
        home, tor = self.config("home"), self.config("tor")
        self.assertEqual((tor["browser"]["cloak"]["platform"], tor["browser"]["cloak"]["timezone"]), ("windows", "Europe/Paris"))
        for path in (("server", "port"), ("server", "stateDir"), ("multiInstance", "instancePortStart")):
            self.assertNotEqual(home[path[0]][path[1]], tor[path[0]][path[1]])
        self.assertGreater(abs(int(home["server"]["port"]) - int(tor["server"]["port"])), 19)
        seeds = {c["browser"]["cloak"]["fingerprintSeed"] for c in (home, tor)} | {"1"}
        self.assertEqual(len(seeds), 3)

    def test_many_first_commands_start_one_browser(self):
        with ThreadPoolExecutor(6) as pool:
            codes = [r.returncode for r in pool.map(lambda i: self.run_("pinchtab-home", "url", PINCHTAB_AGENT=f"a{i}"), range(6))]
        self.assertEqual((codes, len(self.starts())), ([0] * 6, 1))

    def test_many_browsers_at_once_get_their_own_ports(self):
        names = [f"n{i}" for i in range(6)]
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda n: self.run_("pinchtab", "new", n), names))
            list(pool.map(lambda n: self.run_(f"pinchtab-{n}", "url"), names))
        self.assertEqual(len({self.config(n)["server"]["port"] for n in names}), 6)

    def test_it_comes_back_the_same_and_says_so(self):
        self.call("pinchtab-home", "url")
        before = self.config("home")
        self.assertIn("stopped", self.run_("pinchtab-home", "stop").stdout)
        _, err = self.call("pinchtab-home", "url")
        self.assertIn("this is a fresh one with the same settings and no page loaded", err)
        self.assertEqual(self.config("home"), before)

    def test_restart_keeps_what_config_set_changed_and_stop_does_not(self):
        self.call("pinchtab-home", "url")
        c = self.config("home")
        (self.root / "home/config.json").write_text(json.dumps({**c, "changed": True}))
        for restart in (["restart"], ["server", "restart"]):
            self.assertIn("restarted", self.run_("pinchtab-home", *restart).stdout)
            self.assertTrue(self.config("home")["changed"])
        self.run_("pinchtab-home", "stop")
        self.call("pinchtab-home", "url")
        self.assertNotIn("changed", self.config("home"))

    def test_new_names_a_browser_for_good(self):
        url = "socks5h://user:pw@127.0.0.1:9999"
        out = self.run_("pinchtab", "new", "office", "--proxy", url).stdout
        self.assertIn("pinchtab-office: in this sandbox, through socks5://127.0.0.1:9999.", out)
        self.assertNotIn("pw", out)
        got, _ = self.call("pinchtab-office", "url")
        self.assertEqual(got["env"]["PINCHTAB_ABOUT"], "in this sandbox, through socks5://127.0.0.1:9999")
        self.assertIn("already exists, and is shared", self.run_("pinchtab", "new", "office", "--proxy", url).stdout)
        self.refused("pinchtab", "new", "office", says="can't be changed")
        self.run_("pinchtab-office", "stop")
        self.refused("pinchtab", "new", "office", "--proxy", "home", says="can't be changed")
        self.assertNotIn("pw", self.run_("pinchtab", "list").stdout)

    def test_new_refuses_what_it_cannot_do(self):
        for taken in ("home", "cloud-us", "profile", "profile-x", "windows-pc", "proxy"):
            self.refused("pinchtab", "new", taken, says="taken")
        self.refused("pinchtab", "new", "https://example.com", says="usage")
        self.refused("pinchtab", "new", "a", "--proxy", "gb", says="needs --cloud")
        self.refused("pinchtab", "new", "a", "--proxy", "127.0.0.1:1", says="URL")
        self.refused("pinchtab", "new", "a", "--profile", "shop", says="pinchtab-profile shop")
        self.refused("pinchtab", "new", "a", "--cloud", says="browser-use.key")
        (self.root / "cloud-key").write_text("k")
        self.refused("pinchtab", "new", "a", "--cloud", "--proxy", "tor", says="can't reach")
        self.assertIn("GB residential", self.run_("pinchtab", "new", "uk", "--cloud", "--proxy", "gb").stdout)
        out = self.run_("pinchtab", "new", "games", "--cloud", "--profile", "gaming").stdout
        self.assertIn("through Louie's home IP, logged in with the profile \"gaming\"", out)

    def test_one_browser_at_a_time_on_a_cloud_profile(self):
        (self.root / "cloud-key").write_text("k")
        self.run_("pinchtab", "new", "games", "--cloud", "--profile", "gaming", "--proxy", "gb")
        self.run_("pinchtab", "new", "games-us", "--cloud", "--profile", "gaming", "--proxy", "us")
        (self.root / "games/browser.json").write_text("{}")
        ends = self.root / "games/ends-at"
        ends.write_text("9999999999")
        self.refused("pinchtab-games-us", "url", says='pinchtab-games has the profile "gaming" open')
        # Past its hour it no longer counts; the start then gets as far as Browser Use.
        ends.write_text("1")
        self.refused("pinchtab-games-us", "url", says="could not list Browser Use profiles")

    def test_local_commands_never_reach_plain_pinchtab_from_elsewhere(self):
        (self.root / "cloud-key").write_text("k")
        for cmd in (["pinchtab-cloud"], ["pinchtab-profile", "shop"], ["pinchtab-windows", "--box", "pc"]):
            for local in ("config", "security", "server", "doctor"):
                self.refused(*cmd, local, "x", says="doesn't work here")
        self.refused("pinchtab-profile", "shop", "restart", says="release")
        self.refused("pinchtab-windows", "--box", "pc", "stop", says="release")
        self.assertEqual(self.starts(), [])

    def test_the_old_commands_name_their_replacement(self):
        (self.root / "cloud-key").write_text("k")
        self.refused("pinchtab-proxy", "start", "--proxy", "home", says="Use pinchtab-home")
        self.refused("pinchtab-proxy", "start", "--proxy", "socks5h://127.0.0.1:9050", says="Use pinchtab-tor")
        self.refused("pinchtab-proxy", "start", "--proxy", "http://h:1", says="new <name> --proxy http://h:1")
        self.refused("pinchtab-proxy", "execute-batch", says="pinchtab-home for")
        self.refused("pinchtab-cloud", "start", "--country", "us", says="Use pinchtab-cloud-us")
        self.refused("pinchtab-cloud", "start", "--proxy", "home", says="new <name> --cloud --proxy home")
        self.refused("pinchtab-cloud", "url", PINCHTAB_CLOUD_PROFILE="gaming", says="--cloud --profile gaming")

    def test_hold_takes_only_a_proxy_it_can_keep(self):
        self.refused("pinchtab-profile", "shop", "hold", "--proxy", "gb", says="proxy URL")
        self.refused("pinchtab-profile", "shop", "hold", "--remember", says="--proxy given with it")
        self.refused("pinchtab-profile", "shop", "hold", "--proxy", "tor", "--remember", says="only home or none")
        self.refused("pinchtab-profile", "shop", "url", says="not open here")

    def test_a_new_login_has_to_say_what_it_is(self):
        self.refused("pinchtab-profile", "shop", "hold", "--new", says="--new needs --about")
        self.refused("pinchtab-profile", "shop", "hold", "--about", "x", says='shop about "<text>"')

    def test_a_skill_uploaded_again_is_found_in_its_new_folder(self):
        plugins = self.dir / "plugins"
        for skill in ("web-browser", "home-proxy"):
            d = plugins / f"{skill}~g2/skills/{skill}"
            d.mkdir(parents=True)
            (d / "setup.sh").write_text(f"ln -sf {self.dir}/new-home-proxy {self.bin}/home-proxy\n" if skill == "home-proxy" else "")
        (self.bin / "home-proxy").rename(self.dir / "new-home-proxy")
        (self.bin / "home-proxy").write_text("#!/bin/sh\nexec /gone/home-proxy \"$@\"\n")
        (self.bin / "home-proxy").chmod(0o755)
        launcher = self.bin / ".launcher"
        launcher.write_text(launcher.read_text().replace(f"SKILL_DIR={self.dir}/skill\n",
                                                         f"SKILL_DIR={plugins}/web-browser/skills/web-browser\n"))
        self.call("pinchtab-home", "url")
        self.assertEqual(self.config("home")["browser"]["cloak"]["timezone"], "America/Los_Angeles")

    def test_proxy_for_the_keeper(self):
        got = json.loads(self.run_("pinchtab", "_proxy", "home").stdout)
        self.assertEqual(got, {"url": "socks5://127.0.0.1:1080", "platform": "linux", "timezone": "America/Los_Angeles",
                               "about": "in this sandbox, through Louie's home IP"})
        self.assertEqual(json.loads(self.run_("pinchtab", "_proxy", "none").stdout)["url"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
