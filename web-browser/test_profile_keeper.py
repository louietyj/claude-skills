"""Exercise profile-keeper.mjs with a real browser, a local site and the store
under `wrangler dev`. Two keepers with separate directories stand in for two
sandboxes. Needs setup.sh to have run here first.

    python test_profile_keeper.py [Test.name ...]
"""
import base64
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "profile-worker"))
import test_worker as store  # noqa: E402

store.LEASE_S = 8
KEY = base64.b64encode(os.urandom(32)).decode()
TMP = Path(tempfile.mkdtemp(prefix="keeper-test-"))

# Stands in for `pinchtab _proxy`: every proxy is direct, except "tor", which is down.
LAUNCHER = TMP / "pinchtab"
LAUNCHER.write_text("""#!/bin/sh
[ -z "$PROFILE_CONFIG" ] || { echo "the key leaked" >&2; exit 1; }
[ "$2" != tor ] || { echo "no tor here" >&2; exit 1; }
p=windows; [ "$2" != home ] || p=linux
echo "{\\"url\\": \\"\\", \\"platform\\": \\"$p\\", \\"timezone\\": \\"Asia/Tokyo\\", \\"about\\": \\"through $2\\"}"
""")
LAUNCHER.chmod(0o755)


class Site(BaseHTTPRequestHandler):
    """Changes the cookie `rot` on every answer, as a rotating login would."""
    seen = []       # (time, path, cookies)
    n = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        cookies = dict(re.findall(r"(\w+)=([^;]*)", self.headers.get("cookie", "")))
        Site.seen.append((time.time(), self.path, cookies))
        Site.n += 1
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.send_header("set-cookie", f"rot={Site.n}; Path=/; HttpOnly; Max-Age=99999")
        if self.path == "/login":
            self.send_header("set-cookie", "sess=abc; Path=/; HttpOnly")
        body = b"<title>t</title>ok"
        if self.path == "/busy":
            body += b"<script>setInterval(()=>fetch('/tick'),100)</script>"
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def paths(since=0):
        return [p for t, p, _ in Site.seen if t >= since and p != "/favicon.ico"]


class BadLine(BaseHTTPRequestHandler):
    """Passes requests to the store, then loses or delays the next few answers."""
    lose = 0
    delay = 0

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        status, out = store.http(self.path, "POST", body)
        time.sleep(BadLine.delay)
        if BadLine.lose:
            BadLine.lose -= 1
            self.close_connection = True
            return
        raw = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def pids_with(text):
    out = []
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                if text in (p / "cmdline").read_text():
                    out.append(int(p.name))
            except OSError:
                pass
    return out


class Sandbox:
    """One keeper, as one sandbox would run it."""
    count = 0

    def __init__(self, profile, **cfg):
        Sandbox.count += 1
        self.profile, self.dir = profile, TMP / f"vm{Sandbox.count}"
        self.port = 21000 + 1000 * (store.PORT % 10) + 20 * Sandbox.count
        self.cfg = {
            "url": store.BASE, "token": "tok", "key": KEY, "dir": str(self.dir), "port": self.port,
            "who": f"vm{Sandbox.count}", "browser_token": "t" * 32,
            "pinchtab": os.path.realpath(subprocess.check_output(["which", "pinchtab-local"], text=True).strip()),
            "base_config": os.path.expanduser("~/.pinchtab/config.json"),
            "launcher": str(LAUNCHER), "use_proxy": "", "poll_ms": 300, "heartbeat_ms": 1500, "lost_ms": 4000,
            "pause_ms": 3000, "release_ms": 3000, "create": True, **cfg}
        self.log = open(TMP / f"vm{Sandbox.count}.log", "w+")
        self.proc = subprocess.Popen(["node", str(HERE / "profile-keeper.mjs"), profile],
                                     env={**os.environ, "PROFILE_CONFIG": json.dumps(self.cfg)},
                                     stdout=self.log, stderr=self.log)

    def ask(self, path):
        class Unix(http.client.HTTPConnection):
            def connect(c):
                c.sock = socket.socket(socket.AF_UNIX)
                c.sock.connect(str(self.dir / self.profile / "sock"))
        c = Unix("x", timeout=5)
        try:
            c.request("GET", path)
            return json.loads(c.getresponse().read())
        finally:
            c.close()

    def state(self):
        try:
            return self.ask("/status")["state"]
        except OSError:
            return None

    def ready(self, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if self.state() == "ready":
                return self
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        raise AssertionError(f"never ready: {self.output()}")

    def browse(self, *steps):
        door = self.ask("/begin/1")
        env = {**os.environ, "PINCHTAB_SERVER": f"http://127.0.0.1:{door['port']}", "PINCHTAB_TOKEN": door["token"],
               "XDG_STATE_HOME": door["cli_state"], "PINCHTAB_HINTS": "off", "PINCHTAB_AUTOSHOT": "0"}
        out = subprocess.run(["pinchtab", "execute-batch"], input="\n".join(steps), env=env, text=True,
                             capture_output=True, timeout=60)
        self.ask("/end/1")
        if out.returncode:
            raise AssertionError(out.stdout + out.stderr)
        return out.stdout

    def chrome(self):
        return pids_with(f"--user-data-dir={self.dir}")

    def seed(self):
        args = "\0".join(Path(f"/proc/{p}/cmdline").read_text() for p in self.chrome())
        return re.search(r"--fingerprint=(\d+)", args)[1]

    def release(self):
        self.ask("/release")
        self.proc.wait(30)
        return self.output()

    def output(self):
        self.log.flush()
        return Path(self.log.name).read_text()

    def everything(self):
        return [self.proc.pid, *pids_with(str(self.dir)), *self.chrome()]


def setUpModule():
    global SITE, BAD_LINE
    store.setUpModule()
    urls = []
    for handler in (Site, BadLine):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        Thread(target=srv.serve_forever, daemon=True).start()
        urls.append(f"http://127.0.0.1:{srv.server_port}")
    SITE, BAD_LINE = urls


def tearDownModule():
    store.tearDownModule()


class Keeper(unittest.TestCase):
    def setUp(self):
        self.profile = f"t{uuid.uuid4().hex[:8]}"
        self.boxes = []

    def tearDown(self):
        for b in self.boxes:
            if b.proc.poll() is None:
                b.proc.kill()

    def sandbox(self, **cfg):
        self.boxes.append(Sandbox(self.profile, **cfg))
        return self.boxes[-1]

    def test_a_login_moves_whole(self):
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/login",
                 "eval 'localStorage.tok=\"\\u00e9 {1}\"'", "eval 'document.cookie=\"js=1; path=/; max-age=9999\"'")
        rot = Site.n
        out = a.release()
        self.assertIn("Saved and released", out)
        self.assertEqual(a.chrome(), [])
        self.assertFalse((a.dir / self.profile).exists())

        moved = time.time()
        b = self.sandbox().ready()
        self.assertEqual(Site.paths(moved), [], "restoring must not touch the site")
        out = b.browse(f"nav {SITE}/", "eval 'localStorage.tok'")
        first = next(c for t, p, c in Site.seen if t >= moved)
        self.assertEqual(first, {"rot": str(rot), "sess": "abc", "js": "1"})
        self.assertIn("é {1}", out)
        seed = b.seed()
        b.release()
        self.assertEqual(self.sandbox().ready().seed(), seed)

    def test_a_killed_keeper_takes_the_browser_with_it_and_loses_nothing_settled(self):
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/login", "eval 'localStorage.x=\"last\"'")
        time.sleep(0.8)
        rot = Site.n
        self.assertTrue(a.chrome())
        a.proc.kill()
        time.sleep(0.5)
        self.assertEqual(a.chrome(), [])

        moved = time.time()
        b = self.sandbox().ready()
        self.assertGreater(time.time() - moved, 4, "the lease has to run out first")
        self.assertIn("vanished", b.output())
        self.assertIn("last", b.browse(f"nav {SITE}/", "eval 'localStorage.x'"))
        first = next(c for t, p, c in Site.seen if t >= moved)
        self.assertEqual(first["rot"], str(rot))

    def test_a_paused_sandbox_that_lost_the_profile_never_browses_again(self):
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/busy")
        frozen = a.everything()
        for pid in frozen:
            os.kill(pid, signal.SIGSTOP)
        time.sleep(0.3)
        b = self.sandbox().ready()
        b.browse(f"nav {SITE}/fromb")
        woke = time.time()
        for pid in frozen:
            os.kill(pid, signal.SIGCONT)
        a.proc.wait(20)
        self.assertIn("belongs to someone else", a.output())
        self.assertEqual(a.chrome(), [])
        late = [t - woke for t, p, _ in Site.seen if p == "/tick" and t > woke]
        print(f"\n    ticks sent after waking: {len(late)}, last at {max(late, default=0) * 1000:.0f} ms", file=sys.stderr)
        self.assertLess(max(late, default=0), 0.5)
        b.browse(f"nav {SITE}/still")
        b.release()

    def test_a_short_pause_is_survived(self):
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/busy")
        frozen = a.everything()
        for pid in frozen:
            os.kill(pid, signal.SIGSTOP)
        time.sleep(4)
        for pid in frozen:
            os.kill(pid, signal.SIGCONT)
        time.sleep(1.5)
        self.assertIn("paused for", a.output())
        self.assertIn("ok", a.browse(f"nav {SITE}/after", "text --full"))
        self.assertIn("Saved and released", a.release())

    def test_an_idle_holder_makes_way_for_a_waiting_one(self):
        a = self.sandbox(idle_wanted_ms=2500).ready()
        a.browse(f"nav {SITE}/login")
        time.sleep(3)
        self.assertEqual(a.state(), "ready", "idle alone is not a reason yet")
        b = self.sandbox().ready()
        a.proc.wait(20)
        self.assertIn("another session is waiting", a.output())
        self.assertIn(f"open tabs were: {SITE}/login", a.output())
        self.assertIn("in use by vm", b.output())
        b.release()

    def test_interrupt_and_time_limit_save_and_release(self):
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/login")
        a.proc.send_signal(signal.SIGTERM)
        self.assertEqual(a.proc.wait(20), 0)
        self.assertIn("Saved and released", a.output())
        b = self.sandbox(life_ms=9000).ready()
        self.assertEqual(b.proc.wait(30), 0)
        self.assertIn("time limit. Saved and released", b.output())

    def test_the_store_going_away_closes_the_browser(self):
        a = self.sandbox().ready()
        os.killpg(store.WRANGLER.pid, signal.SIGSTOP)
        try:
            a.proc.wait(40)
        finally:
            os.killpg(store.WRANGLER.pid, signal.SIGCONT)
        self.assertIn("lost contact", a.output())
        self.assertEqual(a.chrome(), [])

    def test_a_second_hold_in_the_same_sandbox_is_refused(self):
        a = self.sandbox().ready()
        again = subprocess.run(["node", str(HERE / "profile-keeper.mjs"), self.profile], text=True, capture_output=True,
                               env={**os.environ, "PROFILE_CONFIG": json.dumps(a.cfg)}, timeout=20)
        self.assertEqual(again.returncode, 3)
        self.assertEqual(a.state(), "ready")

    def next_session_sees(self, rot):
        since = time.time()
        b = self.sandbox().ready(6)      # sooner than the lease runs out, so it was released
        b.browse(f"nav {SITE}/")
        self.assertEqual(next(c for t, p, c in Site.seen if t >= since)["rot"], str(rot))
        b.release()

    def test_lost_answers_lose_no_cookies(self):
        a = self.sandbox(url=BAD_LINE).ready()
        BadLine.lose = 2
        a.browse(f"nav {SITE}/one", f"nav {SITE}/two", f"nav {SITE}/three")
        rot = Site.n
        time.sleep(1)
        self.assertEqual(BadLine.lose, 0)
        BadLine.lose = 1
        self.assertIn("Saved and released", a.release())
        self.next_session_sees(rot)

    def test_closing_during_a_slow_save_loses_nothing(self):
        a = self.sandbox(url=BAD_LINE).ready()
        BadLine.delay = 1
        try:
            a.browse(f"nav {SITE}/one", f"nav {SITE}/two")
            rot = Site.n
            self.assertIn("Saved and released", a.release())
        finally:
            BadLine.delay = 0
        self.next_session_sees(rot)

    def test_the_same_sandbox_resumes_at_once_after_a_kill(self):
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/login")
        time.sleep(0.8)
        a.proc.kill()
        a.proc.wait()
        rot, again = Site.n, time.time()
        b = self.sandbox(dir=str(a.dir))
        b.dir = a.dir
        b.ready()
        self.assertLess(time.time() - again, 6)
        b.browse(f"nav {SITE}/")
        self.assertEqual(next(c for t, p, c in Site.seen if t >= again)["rot"], str(rot))
        self.assertIn("Saved and released", b.release())

    def test_a_profile_is_only_created_on_request(self):
        a = self.sandbox(create=False)
        a.proc.wait(20)
        self.assertIn("there is no profile named", a.output())
        status = store.http(f"/p/{self.profile}")[1]
        self.assertEqual((status["held"], status["parts"]), (False, 0))

    def flags(self, box):
        args = "\0".join(Path(f"/proc/{p}/cmdline").read_text() for p in box.chrome())
        return {k: re.search(rf"--fingerprint-{k}=([^\0]+)", args)[1] for k in ("platform", "timezone")}

    def test_the_proxy_is_saved_and_can_be_changed_for_one_hold(self):
        a = self.sandbox().ready()
        self.assertEqual(self.flags(a), {"platform": "linux", "timezone": "Asia/Tokyo"})
        self.assertEqual(a.ask("/begin/1")["about"], "")
        a.release()
        self.assertEqual(store.http(f"/p/{self.profile}")[1]["proxy"], "home")

        b = self.sandbox(use_proxy="none").ready()
        self.assertIn('normally uses the proxy "home"; this hold uses "none"', b.output())
        self.assertEqual(b.ask("/begin/1")["about"], "through none, not its usual proxy (home)")
        self.assertEqual(self.flags(b)["platform"], "linux", "the same computer on another network")
        b.release()
        self.assertEqual(store.http(f"/p/{self.profile}")[1]["proxy"], "home")

        c = self.sandbox(use_proxy="none", remember=True).ready()
        self.assertEqual(c.ask("/begin/1")["about"], "")
        c.release()
        self.assertEqual(store.http(f"/p/{self.profile}")[1]["proxy"], "none")
        d = self.sandbox().ready()
        self.assertEqual(d.ask("/begin/1")["about"], "")
        d.release()

    def test_a_proxy_that_is_down_keeps_the_profile_closed(self):
        a = self.sandbox(use_proxy="tor")
        a.proc.wait(20)
        self.assertIn("its proxy (tor) is down, so the profile stays closed: no tor here", a.output())
        self.assertEqual(a.chrome(), [])
        status = store.http(f"/p/{self.profile}")[1]
        self.assertEqual((status["held"], status["parts"]), (False, 0), "nothing was created")

    def test_a_new_profile_is_described_from_the_start(self):
        a = self.sandbox(about="a test login").ready()
        self.assertEqual(store.http(f"/p/{self.profile}")[1]["about"], "a test login")
        a.release()
        self.sandbox(about="--new on a name in use").ready().release()
        self.assertEqual(store.http(f"/p/{self.profile}")[1]["about"], "a test login")

    def test_a_refused_description_does_not_cost_the_profile(self):
        self.sandbox(about="x" * 161).ready().release()
        status = store.http(f"/p/{self.profile}")[1]
        self.assertEqual((status["about"], bool(status["saved"])), (None, True))

    def test_how_soon_a_change_is_safe(self):
        """Not a pass/fail rule: prints the delay the plan asked to have measured."""
        a = self.sandbox().ready()
        a.browse(f"nav {SITE}/login")
        lags = []
        for _ in range(8):
            time.sleep(0.7)
            before = store.http(f"/p/{self.profile}")[1]["saved"]
            a.browse(f"eval 'fetch(\"/x\").then(r=>r.text())' --await-promise")
            sent = Site.seen[-1][0]
            while (now := store.http(f"/p/{self.profile}")[1]["saved"]) == before:
                time.sleep(0.01)
            lags.append(now - sent * 1000)
        print(f"\n    cookie sent -> stored: median {sorted(lags)[4]:.0f} ms, worst {max(lags):.0f} ms (local store)", file=sys.stderr)
        self.assertLess(max(lags), 1500)


if __name__ == "__main__":
    unittest.main(verbosity=2)
