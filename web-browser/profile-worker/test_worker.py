"""Exercise the profile store against `wrangler dev`: the token gate, taking
turns, a holder that vanishes, one that wakes up late, and repeated saves.

    python profile-worker/test_worker.py
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("TEST_PORT", 8797))   # set it to run several at once
BASE = f"http://127.0.0.1:{PORT}"
LEASE_S = 3
WRANGLER = None


def http(path, method="GET", body=None, token="tok"):
    req = urllib.request.Request(
        f"{BASE}{path}", method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"content-type": "application/json", "authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def setUpModule():
    global WRANGLER
    tmp = Path(tempfile.mkdtemp(prefix="profile-worker-test-"))
    (tmp / "test.env").write_text(f"PROFILE_TOKEN=tok\nLEASE_MS={LEASE_S * 1000}\n")
    WRANGLER = subprocess.Popen(
        ["npx", "-y", "wrangler", "dev", "--port", str(PORT), "--inspector-port", str(PORT + 100), "--persist-to", str(tmp / "state"),
         "--env-file", str(tmp / "test.env")],
        cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    end = time.time() + 90
    while time.time() < end:
        try:
            if http("/health")[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("wrangler dev never came up")


def tearDownModule():
    os.killpg(WRANGLER.pid, signal.SIGTERM)


class Profile(unittest.TestCase):
    def setUp(self):
        self.p = f"/p/{uuid.uuid4().hex[:12]}"

    def claim(self, ticket, who="s"):
        return http(f"{self.p}/claim", "POST", {"ticket": ticket, "who": who})

    def save(self, gen, seq, **body):
        return http(f"{self.p}/save", "POST", {"gen": gen, "seq": seq, **body})

    def test_gate(self):
        self.assertEqual(http(self.p, token="wrong")[0], 401)
        self.assertEqual(http(f"{self.p}/claim", "POST", {"ticket": "a"}, token="")[0], 401)
        self.assertEqual(http("/p/Bad_Name")[0], 404)
        self.assertEqual(http(f"{self.p}/claim/x", "POST", {"ticket": "a"})[0], 404)

    def test_state_passes_from_one_holder_to_the_next(self):
        gen = self.claim("a")[1]["gen"]
        self.assertEqual(self.save(gen, 1, put={"x": "1", "y": "2"}), (200, {"ok": True, "waiting": 0}))
        self.assertEqual(self.save(gen, 2, put={"x": "3"}, **{"del": ["y"]}, release=True)[0], 200)
        status, out = self.claim("b")
        self.assertEqual((status, out["gen"], out["parts"]), (200, gen + 1, {"x": "3"}))
        self.assertFalse(out["abandoned"])

    def test_only_one_of_many_wins(self):
        with ThreadPoolExecutor(12) as pool:
            codes = [r[0] for r in pool.map(lambda i: self.claim(f"t{i}"), range(12))]
        self.assertEqual(sorted(codes), [200] + [409] * 11)

    def test_waiters_are_served_in_order_and_the_holder_is_told(self):
        gen = self.claim("a", "session A")[1]["gen"]
        status, out = self.claim("b")
        self.assertEqual((status, out["busy"], out["position"], out["holder"]["who"]), (409, True, 1, "session A"))
        self.assertEqual(self.claim("c")[1]["position"], 2)
        self.assertEqual(self.save(gen, 1)[1]["waiting"], 2)
        self.save(gen, 2, release=True)
        status, out = self.claim("c")
        self.assertEqual((status, out["busy"], out["position"]), (409, False, 2))
        self.assertEqual(self.claim("b")[0], 200)
        self.assertEqual(self.claim("c")[1]["position"], 1)

    def test_a_vanished_holder_is_replaced_and_cannot_write_when_it_wakes(self):
        a = self.claim("a")[1]["gen"]
        self.save(a, 1, put={"x": "from a"})
        self.assertEqual(self.claim("b")[0], 409)
        time.sleep(LEASE_S + 0.3)
        status, out = self.claim("b")
        self.assertEqual((status, out["parts"], out["abandoned"]), (200, {"x": "from a"}, True))
        self.save(out["gen"], 1, put={"x": "from b"})
        for late in ({"put": {"x": "stale"}}, {"release": True}, {}):
            self.assertEqual(self.save(a, 2, **late), (409, {"lost": True}))
        self.assertEqual(self.claim("a")[0], 409)
        self.save(out["gen"], 2, release=True)
        self.assertEqual(self.claim("a")[1]["parts"], {"x": "from b"})

    def test_a_quiet_holder_nobody_replaced_carries_on(self):
        gen = self.claim("a")[1]["gen"]
        time.sleep(LEASE_S + 0.3)
        self.assertEqual(self.save(gen, 1, put={"x": "1"})[0], 200)
        self.assertEqual(self.claim("b")[0], 409)

    def test_saving_keeps_the_profile(self):
        gen = self.claim("a")[1]["gen"]
        for seq in range(1, 5):
            time.sleep(LEASE_S / 3)
            self.assertEqual(self.save(gen, seq)[0], 200)
        self.assertEqual(self.claim("b")[0], 409)

    def test_repeats_after_a_lost_answer_are_harmless(self):
        gen = self.claim("a")[1]["gen"]
        self.save(gen, 1, put={"x": "1"})
        self.save(gen, 2, put={"x": "2"})
        self.assertEqual(self.save(gen, 1, put={"x": "1"})[0], 200)   # arrives late: ignored
        self.save(gen, 3, release=True)
        self.assertEqual(self.save(gen, 4, release=True)[0], 200)
        self.assertEqual(self.save(gen, 5, put={"x": "late"}), (409, {"lost": True}))
        self.assertEqual(self.claim("b")[1]["parts"], {"x": "2"})

    def test_the_holders_ticket_is_granted_again_and_shuts_out_its_old_self(self):
        old = self.claim("a")[1]["gen"]
        self.save(old, 7, put={"x": "1"})
        self.claim("b")
        status, out = self.claim("a")
        self.assertEqual((status, out["gen"], out["parts"]), (200, old + 1, {"x": "1"}))
        self.assertEqual(self.save(old, 8, put={"x": "from the dead keeper"}), (409, {"lost": True}))
        self.assertEqual(self.save(out["gen"], 1, put={"x": "2"}), (200, {"ok": True, "waiting": 1}))

    def test_big_parts_come_back_whole(self):
        gen = self.claim("a")[1]["gen"]
        big = "".join(chr(65 + i % 26) for i in range(3_500_001))
        self.assertEqual(self.save(gen, 1, put={"big": big, "x": "1"}, release=True)[0], 200)
        self.assertEqual(self.claim("b")[1]["parts"], {"big": big, "x": "1"})

    def test_status_never_shows_contents(self):
        gen = self.claim("a", "session A")[1]["gen"]
        self.save(gen, 1, put={"secretid": "secretdata"})
        status, out = http(self.p)
        self.assertEqual((status, out["held"], out["parts"], out["size"]), (200, True, 1, 10))
        self.assertNotIn("secret", json.dumps(out))

    def listed(self):
        return next((p for p in http("/p")[1]["profiles"] if p["name"] == self.p[3:]), None)

    def test_the_list_shows_saved_profiles_and_their_proxy(self):
        self.assertEqual(http("/p", token="wrong")[0], 401)
        gen = self.claim("a", "session A")[1]["gen"]
        self.assertIsNone(self.listed(), "nothing is saved yet")
        self.save(gen, 1, put={"secretid": "secretdata"}, proxy="home")
        self.save(gen, 2, proxy="socks5://user:pw@host")    # only the two shareable ones are kept
        shown = self.listed()
        self.assertEqual((shown["proxy"], shown["held"], shown["holder"]["who"]), ("home", True, "session A"))
        self.assertNotIn("secret", json.dumps(shown))
        self.save(gen, 3, proxy="none", release=True)
        self.assertEqual((self.listed()["proxy"], http(self.p)[1]["proxy"]), ("none", "none"))
        http(self.p, "DELETE")
        self.assertIsNone(self.listed())
        self.assertEqual(http("/p/_index")[0], 404)

    def test_about(self):
        about = lambda text: http(f"{self.p}/about", "POST", {"about": text})
        self.assertEqual(about("nobody made this")[0], 404)
        gen = self.claim("a")[1]["gen"]
        self.assertEqual(about(" KFC\n Rewards ")[0], 200)      # the holder, before its first save
        self.save(gen, 1, put={"x": "1"}, release=True)
        self.assertEqual(self.listed()["about"], "KFC Rewards")
        self.assertEqual((about("")[0], about("x" * 161)[0]), (400, 400))
        self.assertEqual((about("changed later")[0], http(self.p)[1]["about"]), (200, "changed later"))
        http(self.p, "DELETE")
        self.assertIsNone(http(self.p)[1]["about"])

    def test_forget(self):
        gen = self.claim("a")[1]["gen"]
        self.save(gen, 1, put={"x": "1"})
        self.assertEqual(http(self.p, "DELETE")[0], 409)
        time.sleep(LEASE_S + 0.3)
        self.assertEqual(http(self.p, "DELETE")[0], 200)
        self.assertEqual(self.save(gen, 2, put={"x": "back"})[0], 409)
        self.assertEqual(self.claim("b")[1]["parts"], {})


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
