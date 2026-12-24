"""Exercise the relay end to end against `wrangler dev` and fake transcribers
(Soniox live, Deepgram batch): turn assembly, the device socket, notes,
reconnects, visibility, archive and batch, pairing, and the watch long-poll
Claude lives on.

    python worker/test_session.py            # starts wrangler dev itself
    python worker/test_session.py http://127.0.0.1:8799   # or use a running one

A running one must have been started with WRANGLER_VARS below.
"""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import http_ece
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "dev"))
import fake_routine  # noqa: E402
import fake_stt  # noqa: E402
import fake_telnyx  # noqa: E402

PORT = 8799
BASE = sys.argv[1] if len(sys.argv) > 1 else f"http://127.0.0.1:{PORT}"
CLI, DEV, DGKEY, SXKEY, SFUKEY = "clitok", "devtok", "dgkey", "sxkey", "sfukey"


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def p256_point(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


# The relay's VAPID key pair, as web-push tools print them.
VAPID = ec.generate_private_key(ec.SECP256R1())
VAPID_PUBLIC = b64u(p256_point(VAPID))
VAPID_PRIVATE = b64u(VAPID.private_numbers().private_value.to_bytes(32, "big"))
PLAYOUT_MS = 200
WRANGLER_VARS = (f"--var CLI_TOKEN:{CLI} --var DEVICE_TOKEN:{DEV} --var DEEPGRAM_API_KEY:{DGKEY} "
                 f"--var SONIOX_API_KEY:{SXKEY} "
                 "--var SONIOX_URL:http://127.0.0.1:8798/transcribe-websocket "
                 "--var SONIOX_TTS_URL:http://127.0.0.1:8798/tts-websocket "
                 f"--var REALTIME_APP_ID:app1 --var REALTIME_APP_TOKEN:{SFUKEY} "
                 f"--var SFU_URL:http://127.0.0.1:8798/v1/apps --var VOICE_PLAYOUT_MS:{PLAYOUT_MS} "
                 "--var VOICE_READY_WAIT_MS:2000 --var LISTEN_BATCH_MS:1500 --var TALK_HOLD_MS:1000 "
                 "--var RESUME_GRACE_MS:2000 --var VOICE_RESUME_WAIT_MS:3000 --var SPEAK_GEN_TIMEOUT_MS:15000 "
                 "--var LINE_GRACE_MS:1500 "
                 "--var DEEPGRAM_URL:http://127.0.0.1:8798/v1/listen --var SONIOX_API_URL:http://127.0.0.1:8798 "
                 "--var FINALS_WAIT_MS:1500 "
                 f"--var TELNYX_API_URL:http://127.0.0.1:8797 --var TELNYX_API_KEY:txkey "
                 f"--var TELNYX_PUBLIC_KEY:{fake_telnyx.PUBLIC_KEY} --var TELNYX_CONNECTION_ID:conn1 "
                 "--var TELNYX_FROM:+15550100 --var KRISP_API_KEY:krkey "
                 "--var KRISP_API_URL:http://127.0.0.1:8798 --var KRISP_URL:http://127.0.0.1:8798/voice-isolation "
                 "--var ROUTINE_ID:trig_test --var ROUTINE_TOKEN:rttok "
                 "--var ANTHROPIC_API_URL:http://127.0.0.1:8796 --var KEYTERMS_URL:http://127.0.0.1:8796/keyterms.txt "
                 "--var QUICK_CALL_TO:+14155550123 --var QUICK_PER_HOUR:40 "
                 f"--var VAPID_PUBLIC_KEY:{VAPID_PUBLIC} --var VAPID_PRIVATE_KEY:{VAPID_PRIVATE} "
                 "--var VAPID_SUBJECT:mailto:test@invalid --var PUSH_ALLOW_HTTP:1")
# Chrome's MediaRecorder as the page runs it (opus, 64 kbps, 250 ms chunks): 3.96 s once decoded.
WEBM = (HERE / "chrome-opus.webm").read_bytes()
WEBM_PCM_BYTES = 63360 * 2
# The same speech, then 3 s of silence (ffmpeg, opus 64 kbps).
SPEECH_PAUSE = (HERE / "speech-pause.webm").read_bytes()
# 32.8 s at a constant 24 kbps, so 831-byte chunks are 250 ms like the page's:
# speech 0-4 s, silence to 7, speech to 11, silence to 14, speech with no
# pause over 0.42 s to 29.9, silence to the end.
CATCHUP = (HERE / "catchup.webm").read_bytes()
CATCHUP_CHUNKS = [CATCHUP[i:i + 831] for i in range(0, len(CATCHUP), 831)]
FAKE = None
TELNYX = None
ROUTINE = None
WRANGLER = None


def http(path, method="GET", body=None, token=CLI, timeout=60, **params):
    q = {**params}
    if token is not None:
        q["token"] = token
    url = f"{BASE}{path}?{urllib.parse.urlencode(q)}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"null")
        except ValueError:
            return e.code, {"error": raw.decode(errors="replace")[:500]}


def create(**body):
    status, out = http("/session", "POST", {"label": "test", **body})
    assert status == 200, out
    return out["id"]


def screen(sid, ui="watch", k=DEV, **hello):
    """A page in the room, with no audio."""
    ws = connect(f"{BASE.replace('http', 'ws')}/device?k={k}&id={sid}", open_timeout=10)
    ws.send(json.dumps({"type": "hello", "ui": ui, **hello}))
    return ws


def device(sid, k=DEV):
    """A page in the room holding its audio, as one does after a tap on This device or a reconnect."""
    return screen(sid, k=k, holding=True)


def script(ws, **s):
    ws.send(json.dumps(s).encode())


def recv_until(ws, pred, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        try:
            m = json.loads(ws.recv(timeout=max(0.1, end - time.time())))
        except TimeoutError:
            break
        if pred(m):
            return m
    raise AssertionError("device never received the expected message")


def entries(sid):
    return http("/transcript", id=sid)[1]["entries"]


def wait_entries(sid, pred, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        es = entries(sid)
        if pred(es):
            return es
        time.sleep(0.2)
    raise AssertionError(f"entries never matched: {entries(sid)}")


def texts(es, kind):
    return [e["text"] for e in es if e["kind"] == kind]


def stream_count():
    return len(FAKE.streams)


def wait_streams(n, timeout=8):
    end = time.time() + timeout
    while time.time() < end and len(FAKE.streams) < n:
        time.sleep(0.1)
    assert len(FAKE.streams) >= n, f"only {len(FAKE.streams)} transcriber streams"
    return FAKE.streams[n - 1]


def setUpModule():
    global FAKE, TELNYX, ROUTINE, WRANGLER
    FAKE = fake_stt.start(8798)
    TELNYX = fake_telnyx.start(8797)
    ROUTINE = fake_routine.start(8796)
    if len(sys.argv) > 1:
        return
    subprocess.run(["node", str(HERE.parent / "vad" / "fetch.mjs")], check=True)
    persist = tempfile.mkdtemp(prefix="intercom-test-")
    cmd = f"npx wrangler dev --port {PORT} --persist-to {persist} {WRANGLER_VARS}"
    # Its own process group: terminating the shell alone leaves wrangler serving the port.
    WRANGLER = subprocess.Popen(cmd, cwd=HERE, shell=True, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=os.name != "nt")
    end = time.time() + 90
    while time.time() < end:
        try:
            if http("/health", token=None, timeout=2)[0] == 200:
                return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError("wrangler dev never came up")


def tearDownModule():
    if WRANGLER:
        if os.name == "nt":
            subprocess.run(f"taskkill /F /T /PID {WRANGLER.pid}", shell=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(WRANGLER.pid, 15)


class Gates(unittest.TestCase):
    def test_health_names_secrets_without_values(self):
        status, out = http("/health", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(out["secrets"], {"CLI_TOKEN": True, "DEVICE_TOKEN": True,
                                          "SONIOX_API_KEY": True, "DEEPGRAM_API_KEY": True,
                                          "REALTIME_APP_ID": True, "REALTIME_APP_TOKEN": True})
        self.assertTrue(all(out["phone_line"].values()), out["phone_line"])
        self.assertNotIn("txkey", json.dumps(out))

    def test_wrong_tokens_are_refused(self):
        self.assertEqual(http("/watch", token="nope", id="AAAA")[0], 401)
        self.assertEqual(http("/armed", token=None, k="nope")[0], 401)
        # The device token does not open Claude's routes, nor the reverse.
        self.assertEqual(http("/session", "POST", {}, token=DEV)[0], 401)
        self.assertEqual(http("/armed", token=None, k=CLI)[0], 401)

    def test_page_is_served_without_a_token(self):
        with urllib.request.urlopen(BASE + "/", timeout=10) as r:
            self.assertIn(b"Waiting for Claude", r.read())


class Pairing(unittest.TestCase):
    def claim(self, code):
        return http("/pair/claim", "POST", {"code": code}, token=None)

    def test_only_claude_can_issue_a_code(self):
        self.assertEqual(http("/pair", "POST", {}, token=DEV)[0], 401)
        self.assertEqual(http("/pair", "POST", {}, token=None)[0], 401)

    def test_code_trades_once_for_the_device_token(self):
        code = http("/pair", "POST", {})[1]["code"]
        self.assertRegex(code, r"^\d{6}$")
        wrong = "000000" if code != "000000" else "111111"
        self.assertEqual(self.claim(wrong), (401, {"ok": False, "error": "wrong code"}))
        self.assertEqual(self.claim(code), (200, {"ok": True, "k": DEV}))
        status, out = self.claim(code)
        self.assertEqual(status, 401)
        self.assertIn("no code waiting", out["error"])

    def test_code_dies_after_five_wrong_tries(self):
        code = http("/pair", "POST", {})[1]["code"]
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.claim(wrong)
        self.assertEqual(self.claim(code)[0], 401)


class Lifecycle(unittest.TestCase):
    def test_armed_session_shows_on_the_bookmark_then_goes_live(self):
        sid = create(label="estate lawyer")
        listed = http("/armed", token=None, k=DEV)[1]["sessions"]
        self.assertIn({"id": sid, "label": "estate lawyer", "state": "armed"},
                      [{k: s[k] for k in ("id", "label", "state")} for s in listed])
        ws = device(sid)
        es = wait_entries(sid, lambda es: "recording started on the watch" in texts(es, "event"))
        self.assertEqual(es[0]["n"], 1)
        listed = http("/armed", token=None, k=DEV)[1]["sessions"]
        self.assertEqual([s["state"] for s in listed if s["id"] == sid], ["live"])
        ws.close()

    def test_stop_on_device_ends_session_and_drops_it_from_the_bookmark(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "stop"}))
        recv_until(ws, lambda m: m.get("type") == "ended")
        out = http("/watch", id=sid, since=0, wait=5)[1]
        self.assertEqual(out["event"], "ended")
        self.assertEqual(out["end_reason"], "stopped on the device")
        listed = http("/armed", token=None, k=DEV)[1]["sessions"]
        self.assertNotIn(sid, [s["id"] for s in listed])
        with self.assertRaises(Exception):
            device(sid).recv(timeout=3)

    def test_closing_right_after_stop_is_not_a_drop(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(len(FAKE.streams) or 1)
        ws.send(json.dumps({"type": "stop"}))
        ws.close()
        es = wait_entries(sid, lambda es: any("session ended" in t for t in texts(es, "event")))
        self.assertFalse(any("disconnected" in t for t in texts(es, "event")), es)

    def test_last_words_land_before_the_end(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(len(FAKE.streams) or 1)
        script(ws, on_close=[FAKE.tokens([("Bye", 1), ("now.", 1)])])
        time.sleep(0.5)
        ws.send(json.dumps({"type": "stop"}))
        recv_until(ws, lambda m: m.get("type") == "ended")
        es = entries(sid)
        kinds = [(e["kind"], e["text"]) for e in es]
        self.assertIn(("turn", "Bye now."), kinds)
        self.assertEqual(kinds[-1][1], "session ended: stopped on the device", kinds)

    def test_stop_from_claude_tells_the_device(self):
        sid = create()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        self.assertEqual(http("/stop", "POST", {}, id=sid)[0], 200)
        recv_until(ws, lambda m: m.get("type") == "ended")


class Room(unittest.TestCase):
    def room(self, ws):
        """The next room message, without its clock fields."""
        m = recv_until(ws, lambda m: m.get("type") == "room")
        return {k: m[k] for k in ("type", "audio", "mine", "call")}

    def test_joining_brings_no_audio_until_a_screen_takes_it(self):
        n = stream_count()
        sid = create()
        ws = screen(sid, "phone")
        self.assertEqual(self.room(ws), {"type": "room", "audio": None, "mine": False, "call": None})
        dev = http("/status", id=sid)[1]["device"]
        self.assertEqual((dev["screens"], dev["audio"], dev["no_audio_why"]), (["phone"], None, "unpicked"))
        ws.send(json.dumps({"type": "seg"}))          # not the holder: ignored
        time.sleep(0.5)
        self.assertEqual(stream_count(), n)
        ws.send(json.dumps({"type": "take"}))
        self.assertEqual(self.room(ws), {"type": "room", "audio": "phone", "mine": True, "call": None})
        wait_entries(sid, lambda es: "recording started on the phone" in texts(es, "event"))
        ws.close()

    def test_a_second_screen_joins_and_can_take_the_audio(self):
        sid = create()
        a = device(sid)
        wait_entries(sid, lambda es: es)
        b = screen(sid, "phone")
        self.assertEqual(self.room(b), {"type": "room", "audio": "watch", "mine": False, "call": None})
        http("/note", "POST", {"text": "both see this"}, id=sid)
        for ws in (a, b):
            recv_until(ws, lambda m: m.get("type") == "note")
        b.send(json.dumps({"type": "take"}))
        recv_until(a, lambda m: m.get("type") == "release")
        self.assertEqual(self.room(b)["mine"], True)
        es = wait_entries(sid, lambda es: any("moved from the watch to the phone" in t for t in texts(es, "event")))
        self.assertEqual(http("/status", id=sid)[1]["device"]["screens"].count("watch"), 1, es)
        a.close(), b.close()

    def test_audio_comes_only_from_the_holder(self):
        n = stream_count()
        sid = create()
        a = device(sid)
        b = screen(sid, "phone")
        a.send(json.dumps({"type": "seg"}))
        s = wait_streams(n + 1)
        b.send(b"from-the-phone")
        a.send(b"from-the-watch")
        end = time.time() + 5
        while time.time() < end and not s["audio"]:
            time.sleep(0.1)
        self.assertEqual(s["audio"], [b"from-the-watch"])
        a.close(), b.close()

    def test_words_still_being_recognised_when_the_audio_moves_are_kept(self):
        n = stream_count()
        sid = create()
        a = device(sid)
        a.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
        # Soniox sends these finals only once the stream is closed, as it does.
        script(a, emit=[FAKE.tokens([("And", 1), ("the", 1)], final=False)],
               on_close=[FAKE.tokens([("And", 1), ("the", 1), ("fee.", 1)], end=True)])
        b = screen(sid, "phone")
        time.sleep(0.3)
        b.send(json.dumps({"type": "take"}))
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=6)
        self.assertEqual(texts(es, "turn"), ["And the fee."])
        a.close(), b.close()

    def test_a_dropped_holder_takes_the_audio_back_unless_another_has_it(self):
        sid = create()
        a = device(sid)
        b = screen(sid, "phone")
        wait_entries(sid, lambda es: es)
        a.close()
        wait_entries(sid, lambda es: any("holding the audio disconnected" in t for t in texts(es, "event")))
        b.send(json.dumps({"type": "take"}))
        wait_entries(sid, lambda es: any("audio back on the phone" in t for t in texts(es, "event")))
        a = device(sid)                    # comes back still thinking it holds the mic
        recv_until(a, lambda m: m.get("type") == "release")
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "phone")
        a.close(), b.close()

    def test_a_screen_that_joins_late_gets_the_latest_note_quietly(self):
        sid = create()
        a = screen(sid, "phone")
        http("/note", "POST", {"text": "ask about the fee"}, id=sid)
        recv_until(a, lambda m: m.get("type") == "note")
        b = screen(sid, "watch")
        m = recv_until(b, lambda m: m.get("type") == "note")
        self.assertEqual(m["text"], "ask about the fee")
        self.assertGreaterEqual(m["age_ms"], 0)
        a.close(), b.close()

    def test_a_devices_newest_page_replaces_its_old_socket(self):
        sid = create()
        old = screen(sid, "watch", dev="w1", holding=True)
        wait_entries(sid, lambda es: es)
        other = screen(sid, "phone", dev="p1")
        new = screen(sid, "watch", dev="w1", holding=True)        # a reload; the old socket never closed
        with self.assertRaises(ConnectionClosed) as cm:
            while True:
                old.recv(timeout=5)
        self.assertEqual(cm.exception.rcvd.code, 4001)
        wait_entries(sid, lambda es: any("watch reconnected" in t for t in texts(es, "event")))
        dev = http("/status", id=sid)[1]["device"]
        self.assertEqual((sorted(dev["screens"]), dev["audio"]), (["phone", "watch"], "watch"))
        other.close(), new.close()

    def test_any_screen_can_stop_the_room(self):
        sid = create()
        a = device(sid)
        b = screen(sid, "phone")
        wait_entries(sid, lambda es: es)
        b.send(json.dumps({"type": "stop"}))
        for ws in (a, b):
            recv_until(ws, lambda m: m.get("type") == "ended")


class Turns(unittest.TestCase):
    def test_claude_is_always_a_keyterm_and_never_twice(self):
        self.assertEqual(http("/status", id=create())[1]["keyterms"], ["Claude"])
        sid = create(keyterms=["Wooga", "claude"])
        self.assertEqual(http("/status", id=sid)[1]["keyterms"], ["Wooga", "claude"])

    def test_header_chunk_and_config_reach_the_transcriber(self):
        n = stream_count()
        sid = create(keyterms=["Wooga", "trustee fee"])
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        ws.send(b"WEBM-HEADER")          # right behind seg, before the transcriber is open
        ws.send(b"audio-1")
        s = wait_streams(n + 1)
        end = time.time() + 5
        while time.time() < end and len(s["audio"]) < 2:
            time.sleep(0.1)
        self.assertEqual(s["audio"][:2], [b"WEBM-HEADER", b"audio-1"])
        c = s["config"]
        # The key rides on the connection; api_key in the config is deprecated.
        self.assertEqual(s["auth"], f"Bearer {SXKEY}")
        self.assertNotIn("api_key", c)
        self.assertEqual(c["model"], "stt-rt-v5")
        self.assertTrue(c["enable_speaker_diarization"])
        self.assertNotIn("max_endpoint_delay_ms", c)
        self.assertEqual(c["context"]["terms"], ["Claude", "Wooga", "trustee fee"])
        ws.close()

    def test_speaker_change_and_end_marker_split_turns(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        t = FAKE.tokens
        script(ws, emit=[
            t([("So", 1), ("the", 1), ("trust", 1)]),
            t([("pays", 1), ("rent?", 1), ("Only", 2), ("medical.", 2)], lead=True, end=True),
            t([("Okay.", 1)], end=True),
        ])
        es = wait_entries(sid, lambda es: len(texts(es, "turn")) >= 3)
        turns = [(e["spk"], e["text"]) for e in es if e["kind"] == "turn"]
        self.assertEqual(turns, [(1, "So the trust pays rent?"), (2, "Only medical."), (1, "Okay.")])
        ws.close()

    def wait_tail(self, sid, want, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            out = http("/watch", id=sid, since=0, interval=0, wait=1)[1]
            tail = dict(out["tail"] or {})
            if isinstance(tail.pop("part", None), int) and tail == want:     # every tail names its part
                return out
            time.sleep(0.2)
        self.fail(f"tail never became {want}: {out['tail']}")

    def test_interim_tokens_are_a_tail_not_an_entry(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        script(ws, emit=[FAKE.tokens([("what", 1), ("I'm", 1), ("saying", 1)], final=False)])
        out = self.wait_tail(sid, {"spk": 1, "text": "what I'm saying"})
        self.assertEqual(texts(out["entries"], "turn"), [])
        ws.close()

    def test_finished_words_of_an_open_turn_show_in_the_tail(self):
        # Final but not yet a turn (no <end>, no speaker change): Claude must
        # still see them, or a monologue is invisible until it stops.
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        script(ws, emit=[FAKE.tokens([("So", 2), ("the", 2), ("core", 2)]),
                         FAKE.tokens([("idea", 2)], final=False, lead=True)])
        self.wait_tail(sid, {"spk": 2, "text": "So the core idea"})
        ws.close()

    def test_monologue_is_split_at_a_sentence_end_after_five_seconds(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        tok = lambda text, ms: {"text": text, "start_ms": ms, "is_final": True, "speaker": "2"}
        script(ws, emit=[{"tokens": [tok("First.", 0), tok(" Still", 6000),
                                     tok(" going.", 6500), tok(" More", 7000)]}])
        es = wait_entries(sid, lambda es: texts(es, "turn"))
        self.assertEqual(texts(es, "turn"), ["First. Still going."])
        self.wait_tail(sid, {"spk": 2, "text": "More"})
        ws.close()

    def test_transcriber_that_keeps_failing_stops_restarting(self):
        sid = create()
        ws = device(sid)
        restarts = 0
        for _ in range(3):
            ws.send(json.dumps({"type": "seg"}))
            script(ws, emit=[{"error_code": 401, "error_message": "Incorrect API key provided."}], close=1008)
            try:
                recv_until(ws, lambda m: m.get("type") == "restart", timeout=4)
                restarts += 1
            except AssertionError:
                break
        self.assertEqual(restarts, 2, "should give up on the third quick failure")
        es = wait_entries(sid, lambda es: any("keeps failing" in t for t in texts(es, "event")))
        self.assertTrue(any("Incorrect API key" in t for t in texts(es, "event")))
        ws.close()


class Watch(unittest.TestCase):
    def test_quiet_room_returns_idle_with_device_status(self):
        sid = create()
        ws = device(sid)
        last = wait_entries(sid, lambda es: es)[-1]["n"]
        t0 = time.time()
        out = http("/watch", id=sid, since=last, wait=2)[1]
        self.assertGreaterEqual(time.time() - t0, 1.8)
        self.assertEqual(out["event"], "idle")
        self.assertEqual(out["entries"], [])
        self.assertEqual(out["last"], last)
        self.assertEqual(out["device"]["audio"], "watch")
        ws.close()

    def test_backlog_returns_at_once_and_news_waits_for_the_interval(self):
        sid = create()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        t0 = time.time()
        out = http("/watch", id=sid, since=0, interval=5, wait=20)[1]
        self.assertLess(time.time() - t0, 2, "a backlog should not wait out the interval")
        self.assertEqual(out["event"], "transcript")
        since = out["last"]
        ws.send(json.dumps({"type": "seg"}))
        got = {}
        t0 = time.time()
        th = threading.Thread(target=lambda: got.update(
            out=http("/watch", id=sid, since=since, interval=3, wait=20)[1], at=time.time()))
        th.start()
        time.sleep(0.5)                  # news lands after the watch is waiting
        script(ws, emit=[FAKE.tokens([("Hi.", 1)], end=True)])
        th.join(30)
        self.assertGreaterEqual(got["at"] - t0, 2.8)
        self.assertEqual(texts(got["out"]["entries"], "turn"), ["Hi."])
        ws.close()


class Device(unittest.TestCase):
    def test_note_reaches_the_device_and_is_logged(self):
        sid = create()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        status, out = http("/note", "POST", {"text": "x" * 121}, id=sid)
        self.assertEqual(status, 400)
        self.assertIn("120", out["error"])
        status, out = http("/note", "POST", {"text": "ask about the trustee fee"}, id=sid)
        self.assertEqual((status, out["delivered"]), (200, True))
        recv_until(ws, lambda m: m.get("type") == "note" and m["text"] == "ask about the trustee fee")
        self.assertIn("ask about the trustee fee", texts(entries(sid), "note"))
        ws.close()

    def test_own_note_does_not_wake_claudes_watch(self):
        sid = create()
        ws = device(sid)
        last = wait_entries(sid, lambda es: es)[-1]["n"]
        http("/note", "POST", {"text": "check the fee"}, id=sid)
        t0 = time.time()
        out = http("/watch", id=sid, since=last, interval=0, wait=2)[1]
        self.assertGreaterEqual(time.time() - t0, 1.8, "a note alone returned the watch early")
        self.assertEqual(out["event"], "idle")
        self.assertEqual(texts(out["entries"], "note"), ["check the fee"])   # still shown
        ws.close()

    def test_deepgram_drop_restarts_the_recorder(self):
        n = stream_count()
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
        script(ws, close=1011)
        recv_until(ws, lambda m: m.get("type") == "restart")
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 2)
        self.assertTrue(any("transcriber dropped" in t for t in texts(entries(sid), "event")))
        ws.close()

    def test_page_hidden_is_reported_as_mic_off(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "vis", "state": "hidden"}))
        out = http("/watch", id=sid, since=0, interval=0, wait=3)[1]
        self.assertTrue(any("mic is OFF" in t for t in texts(out["entries"], "event")))
        self.assertIsNotNone(out["device"]["hidden_s"])
        ws.send(json.dumps({"type": "vis", "state": "visible"}))
        wait_entries(sid, lambda es: any("back on screen" in t for t in texts(es, "event")))
        ws.close()

    def test_a_page_that_stops_sending_audio_is_reported(self):
        n = stream_count()
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
        script(ws)
        wait_entries(sid, lambda es: any("stopped sending audio" in t for t in texts(es, "event")), timeout=25)
        script(ws)
        wait_entries(sid, lambda es: any("audio is back after" in t for t in texts(es, "event")))
        ws.close()

    def test_a_mic_that_still_hears_off_screen_is_not_news(self):
        sid = create()
        ws = device(sid)
        ws.send(json.dumps({"type": "mic", "state": "live"}))
        ws.send(json.dumps({"type": "vis", "state": "hidden"}))
        out = http("/watch", id=sid, since=0, interval=0, wait=3)[1]
        events = texts(out["entries"], "event")
        self.assertFalse(any("left the screen" in t for t in events), events)
        self.assertEqual(out["device"]["mic"], "live")
        self.assertIsNotNone(out["device"]["hidden_s"])
        ws.send(json.dumps({"type": "mic", "state": "silent"}))
        es = wait_entries(sid, lambda es: any("went silent" in t for t in texts(es, "event")))
        self.assertTrue(any("page off screen" in t for t in texts(es, "event")))
        self.assertIsNotNone(http("/status", id=sid)[1]["device"]["mic_silent_s"])
        ws.send(json.dumps({"type": "mic", "state": "live"}))
        wait_entries(sid, lambda es: any("mic is back after" in t for t in texts(es, "event")))
        ws.send(json.dumps({"type": "vis", "state": "visible"}))
        time.sleep(1)
        out = http("/watch", id=sid, since=0, interval=0, wait=1)[1]
        self.assertFalse(any("back on screen" in t for t in texts(out["entries"], "event")))
        self.assertIsNone(out["device"]["hidden_s"])
        ws.close()

    def test_disconnect_and_reconnect_are_reported(self):
        sid = create()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        ws.close()
        wait_entries(sid, lambda es: any("holding the audio disconnected" in t for t in texts(es, "event")))
        ws = device(sid)
        es = wait_entries(sid, lambda es: any("reconnected after" in t for t in texts(es, "event")))
        # A clean close is not an object restart, so nothing may claim one.
        self.assertFalse(any("relay restarted" in t for t in texts(es, "event")), es)
        ws.close()


def recording(sid, rec="r1", dev="p1", **hello):
    """A page holding the audio with its recorder run `rec` started: the transcriber stream it feeds."""
    n = stream_count()
    ws = screen(sid, "phone", dev=dev, holding=True, **hello)
    wait_entries(sid, lambda es: es)
    ws.send(json.dumps({"type": "seg", "rec": rec}))
    return ws, wait_streams(n + 1)


def wait_audio(stream, n, timeout=8):
    end = time.time() + timeout
    while time.time() < end and len(stream["audio"]) < n:
        time.sleep(0.05)
    return stream["audio"]


class Resume(unittest.TestCase):
    def test_a_dropped_page_resends_what_was_missed_on_the_same_stream_quietly(self):
        sid = create()
        ws, stream = recording(sid)
        for i in range(3):
            ws.send(f"chunk-{i}".encode())
        wait_audio(stream, 3)
        last = entries(sid)[-1]["n"]
        n = stream_count()
        ws.close()
        time.sleep(0.5)
        self.assertIsNotNone(http("/status", id=sid)[1]["device"]["reconnecting_s"])
        ws = screen(sid, "phone", dev="p1", holding=True, rec="r1", n=11, why="no ping for 6s")
        self.assertEqual(recv_until(ws, lambda m: m.get("type") == "resume")["have"], 3)
        ws.send(json.dumps({"type": "resumed"}))
        for i in range(3, 11):
            ws.send(f"chunk-{i}".encode())
        self.assertEqual(wait_audio(stream, 11), [f"chunk-{i}".encode() for i in range(11)])
        self.assertEqual(stream_count(), n, "a resumed page must not start a new transcriber stream")
        es = entries(sid)
        self.assertTrue(any(re.search(r"reconnected \(no ping for 6s\) after \d+s and resent what it recorded "
                                      r"meanwhile \(~2s of it\)", t) for t in texts(es, "net")), es)
        self.assertFalse(any("disconnected" in t for t in texts(es, "event")), es)
        self.assertEqual(http("/watch", id=sid, since=last, interval=0, wait=1)[1]["event"], "idle")
        ws.close()

    def test_a_grace_that_runs_out_is_news_and_a_late_page_starts_afresh(self):
        sid = create()
        ws, _ = recording(sid)
        ws.send(b"chunk-0")
        ws.close()
        wait_entries(sid, lambda es: any(re.search(r"holding the audio disconnected \d+s ago", t)
                                         for t in texts(es, "event")))
        ws = screen(sid, "phone", dev="p1", holding=True, rec="r1")
        self.assertEqual(recv_until(ws, lambda m: m.get("type") == "resume")["have"], -1)
        wait_entries(sid, lambda es: any("phone reconnected after" in t for t in texts(es, "event")))
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "phone")
        ws.close()

    def test_a_newer_socket_takes_over_without_a_drop(self):
        sid = create()
        old, stream = recording(sid)
        old.send(b"chunk-0")
        wait_audio(stream, 1)
        new = screen(sid, "phone", dev="p1", holding=True, rec="r1")    # the network changed; old never closed
        self.assertEqual(recv_until(new, lambda m: m.get("type") == "resume")["have"], 1)
        with self.assertRaises(ConnectionClosed):
            while True:
                old.recv(timeout=5)
        new.send(b"chunk-1")
        self.assertEqual(wait_audio(stream, 2), [b"chunk-0", b"chunk-1"])
        new.close()

    def test_a_page_that_no_longer_has_the_chunks_says_so_and_the_gap_is_news(self):
        sid = create()
        ws, _ = recording(sid)
        ws.close()
        time.sleep(0.3)
        n = stream_count()
        ws = screen(sid, "phone", dev="p1", holding=True, rec="r1")
        recv_until(ws, lambda m: m.get("type") == "resume")
        ws.send(json.dumps({"type": "seg", "rec": "r2"}))            # its kept chunks don't reach back far enough
        wait_streams(n + 1)
        wait_entries(sid, lambda es: any("too late to resend" in t for t in texts(es, "event")))
        ws.close()

    def test_another_recorder_run_or_device_cannot_resume(self):
        sid = create()
        ws, _ = recording(sid)
        ws.close()
        time.sleep(0.3)
        ws = screen(sid, "phone", dev="p1", holding=True, rec="other")
        self.assertEqual(recv_until(ws, lambda m: m.get("type") == "resume")["have"], -1)
        ws.close()

    def test_a_pages_gap_report_is_logged_quietly_with_its_network(self):
        sid = create()
        ws = screen(sid, "phone")
        last = entries(sid)[-1]["n"] if entries(sid) else 0
        ws.send(json.dumps({"type": "gap", "ms": 7400, "net": "wifi", "rtt": 50, "down": 10,
                            "vis": "hidden", "unsent": 24576}))
        es = wait_entries(sid, lambda es: texts(es, "net"))
        self.assertEqual(texts(es, "net"),
                         ["phone heard nothing from the relay for 7.4s, wifi rtt 50ms 10Mb/s hidden 24 KB unsent"])
        self.assertEqual(http("/watch", id=sid, since=last, interval=0, wait=1)[1]["event"], "idle")
        ws.close()

    def test_screens_are_pinged_so_a_dead_socket_shows(self):
        sid = create()
        ws = screen(sid, "phone")
        recv_until(ws, lambda m: m.get("type") == "ping", timeout=4)
        ws.close()


def create_talk(**body):
    status, out = http("/session", "POST", {"label": "test", "mode": "talk", **body})
    assert status == 200, out
    return out["id"], out["event_key"]


def speak_in_background(sid, text, **body):
    """speak blocks until the device reports playback, so the test plays the device meanwhile."""
    got = {}
    th = threading.Thread(target=lambda: got.update(zip(("status", "out"), http(
        "/speak", "POST", {"text": text, **body}, id=sid, timeout=60))))
    th.start()
    return th, got


SEG_T0 = 0.0


def connect_voice(ws, ready=True):
    """What the page does on connect: subscribe to Claude's track, answer, and say when it plays."""
    ws.send(json.dumps({"type": "voice_request"}))
    recv_until(ws, lambda m: m.get("type") == "voice_offer")
    ws.send(json.dumps({"type": "voice_answer", "sdp": {"type": "answer", "sdp": "v=0 fake-answer"}}))
    if ready:
        ws.send(json.dumps({"type": "voice_ready"}))


def report_playback(ws, frozen_at=None, counted=0.0, timeout=15):
    """The page's part while Claude speaks: from its next tts_start, report how
    much it has played (its count goes on from `counted`, by the clock less the
    playout delay, stuck at `frozen_at` if given). Returns the message that ends
    it (tts_done or tts_stop) and everything seen on the way."""
    seen, t0, tts = [], None, None
    end = time.time() + timeout
    while time.time() < end:
        try:
            m = json.loads(ws.recv(timeout=0.25))
            seen.append(m)
            if m.get("type") == "tts_start":
                t0, tts = time.time(), m["sid"]
            if m.get("type") in ("tts_done", "tts_stop"):
                return m, seen
        except TimeoutError:
            pass
        if t0 is not None:
            s = counted + max(0.0, time.time() - t0 - PLAYOUT_MS / 1000)
            ws.send(json.dumps({"type": "voice_heard", "sid": tts, "s": min(s, frozen_at or s)}))
    raise AssertionError(f"speech never ended: {seen}")


def live_talk(with_transcriber=False):
    global SEG_T0
    sid, key = create_talk()
    ws = device(sid)
    wait_entries(sid, lambda es: es)
    connect_voice(ws)
    if with_transcriber:
        n = stream_count()
        SEG_T0 = time.time()
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
    return sid, key, ws


def tokens_now(words, final=True, end=False):
    """Words said right now, by the segment's audio clock: the echo check matches on it."""
    base = int((time.time() - SEG_T0) * 1000)
    toks = [{"text": (" " if i else "") + w, "start_ms": base + 100 * i, "end_ms": base + 100 * i + 80,
             "is_final": final, "speaker": "0"} for i, w in enumerate(words)]
    if end:
        toks.append({"text": "<end>", "is_final": True})
    return {"tokens": toks}


def is_type(kind):
    return lambda m: m.get("type") == kind


class ScreenLog(unittest.TestCase):
    """The transcript on a screen: only for one that asks, and only what changed."""

    def test_the_open_turn_grows_then_the_turn_claude_gets_replaces_it(self):
        sid, _, ws = live_talk(with_transcriber=True)
        reader = screen(sid, "phone", dev="p2", log=True)
        self.assertEqual({k: v for k, v in recv_until(reader, is_type("log")).items() if k != "type"},
                         {"entries": [], "line": None, "tail": None})
        script(ws, emit=[tokens_now(["I", "red"], final=False)])
        first = recv_until(reader, is_type("tail"))
        self.assertEqual((first["keep"], first["text"]), (0, "I red"))
        script(ws, emit=[tokens_now(["I", "read", "it."], end=True)])
        second = recv_until(reader, is_type("tail"))
        self.assertEqual((second["keep"], second["text"]), (4, "ad it."), second)
        entry = recv_until(reader, is_type("entry"))["entry"]
        self.assertEqual((entry["kind"], entry["text"]), ("turn", "I read it."))
        self.assertEqual(entry, next(e for e in entries(sid) if e["kind"] == "turn"))
        reader.close()
        ws.close()

    def test_listening_in_names_the_speakers(self):
        sid = create()
        n = stream_count()
        ws = screen(sid, "phone", dev="p1", holding=True, log=True)
        wait_entries(sid, lambda es: es)
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
        script(ws, emit=[{"tokens": [
            {"text": "Two bedrooms.", "start_ms": 0, "end_ms": 900, "is_final": True, "speaker": "1"},
            {"text": "How much?", "start_ms": 1000, "end_ms": 1500, "is_final": True, "speaker": "2"}]}])
        entry = recv_until(ws, is_type("entry"))["entry"]
        self.assertEqual((entry["spk"], entry["text"]), (1, "Two bedrooms."))
        tail = recv_until(ws, is_type("tail"))
        self.assertEqual((tail["spk"], tail["part"], tail["keep"], tail["text"]), (2, entry["part"], 0, "How much?"))
        ws.close()

    def test_claudes_line_lights_up_and_stops_where_he_cut_in(self):
        sid, _, ws = live_talk(with_transcriber=True)
        reader = screen(sid, "phone", dev="p2", log=True)
        recv_until(reader, is_type("log"))
        th, got = speak_in_background(sid, "one two three\nfour " + " ".join(["word"] * 12))
        self.assertTrue(recv_until(reader, is_type("line"))["text"].startswith("one two three"))
        recv_until(reader, lambda m: m.get("type") == "begun" and m["words"] >= 6)
        late = screen(sid, "phone", dev="p3", log=True)
        line = recv_until(late, is_type("log"))["line"]
        self.assertGreater(line["begun"], 0)
        script(ws, emit=[tokens_now(["Hang", "on", "a", "moment."])])
        said = recv_until(reader, lambda m: m.get("type") == "entry" and m["entry"]["kind"] == "said")["entry"]
        th.join(20)
        self.assertEqual((said["text"], said["unspoken"]), (got["out"]["spoken"], got["out"]["unspoken"]))
        self.assertTrue(said["interrupted"] and said["unspoken"])
        self.assertTrue(said["text"].startswith("one two three\nfour"), said)        # paragraphs survive the cut
        for s in (reader, late, ws):
            s.close()

    def test_skipping_a_line_he_has_read_is_done_not_cut_off(self):
        sid, _, ws = live_talk()
        reader = screen(sid, "phone", dev="p2", log=True)           # any screen: the audio is on another
        text = " ".join(["word"] * 20)                              # 10 s of voice
        th, got = speak_in_background(sid, text)
        recv_until(reader, lambda m: m.get("type") == "begun" and m["words"] >= 2)
        t0 = time.time()
        reader.send(json.dumps({"type": "skip"}))
        recv_until(ws, is_type("tts_stop"))
        said = recv_until(reader, lambda m: m.get("type") == "entry")["entry"]
        th.join(20)
        self.assertLess(time.time() - t0, 3)
        self.assertEqual((said["kind"], said["text"], said["interrupted"]), ("said", text, False))
        self.assertEqual((got["out"]["status"], got["out"]["unspoken"], got["out"]["skipped"]), ("done", "", True))
        reader.send(json.dumps({"type": "skip"}))                   # nothing being said: nothing happens
        th, got = speak_in_background(sid, "one two")
        th.join(20)
        self.assertEqual(got["out"]["status"], "done")
        self.assertNotIn("skipped", got["out"])
        reader.close()
        ws.close()

    def test_a_line_that_ends_unheard_is_over_on_the_screens_too(self):
        sid, _, ws = live_talk(with_transcriber=True)
        reader = screen(sid, "phone", dev="p2", log=True)
        th, got = speak_in_background(sid, " ".join(["word"] * 12))
        recv_until(reader, is_type("line"))
        ws.send(json.dumps({"type": "leave"}))
        recv_until(reader, is_type("unsaid"))
        th.join(20)
        self.assertEqual((got["out"]["status"], got["out"]["spoken"]), ("interrupted", ""), got)
        reader.close()
        ws.close()

    def test_a_screen_that_does_not_ask_gets_none_until_it_turns_it_on(self):
        sid, _, ws = live_talk(with_transcriber=True)
        script(ws, emit=[tokens_now(["Hello", "there."], end=True)])
        wait_entries(sid, lambda es: texts(es, "turn"))
        ws.send(json.dumps({"type": "log", "on": True}))
        seen = []
        log = recv_until(ws, lambda m: seen.append(m.get("type")) or m.get("type") == "log")
        self.assertFalse({"entry", "tail", "line"} & set(seen), seen)
        self.assertEqual([e["text"] for e in log["entries"]], ["Hello there."])
        ws.send(json.dumps({"type": "log", "on": False}))
        script(ws, emit=[tokens_now(["Bye", "now."], end=True)])
        wait_entries(sid, lambda es: len(texts(es, "turn")) == 2)
        with self.assertRaises(AssertionError):
            recv_until(ws, lambda m: m.get("type") in ("entry", "tail"), timeout=1)
        ws.close()



def wants(sid):
    return next(s["wants"] for s in http("/armed", token=None, k=DEV)[1]["sessions"] if s["id"] == sid)


def outcome(e):
    """What a waiting message came to, from its event."""
    return json.loads(e["text"].partition("your waiting message: ")[2] or "null")


def outcomes(sid):
    return [o for e in entries(sid) if e["kind"] == "event" and (o := outcome(e))]


class WaitingMessage(unittest.TestCase):
    """What Claude says while nothing has the audio waits for it, one line at a time."""

    def away(self, **kw):
        sid, _, ws = live_talk(**kw)
        ws.send(json.dumps({"type": "leave"}))
        wait_entries(sid, lambda es: any("waits for him as a message" in t for t in texts(es, "event")))
        return sid, ws

    def test_the_last_one_plays_when_he_is_back_and_marks_the_room_until_then(self):
        sid, ws = self.away()
        self.assertFalse(wants(sid))
        for text in ("the tests passed", "one failed"):
            self.assertEqual(http("/speak", "POST", {"text": text}, id=sid)[1]["status"], "queued")
        self.assertTrue(wants(sid))
        before = len(FAKE.speeches)
        ws.send(json.dumps({"type": "take"}))
        connect_voice(ws)
        wait_for(lambda: outcomes(sid))
        self.assertEqual([(o["status"], "unspoken" in o) for o in outcomes(sid)], [("done", False)])
        self.assertEqual([s["text"] for s in FAKE.speeches[before:]], ["one failed"])
        self.assertEqual(texts(entries(sid), "said"), ["one failed"])
        self.assertTrue(any("your waiting message plays now" in t for t in texts(entries(sid), "event")))
        self.assertFalse(wants(sid))
        ws.close()

    def test_it_is_not_played_over_what_he_says_first(self):
        sid, ws = self.away(with_transcriber=True)
        http("/speak", "POST", {"text": "are you there"}, id=sid)
        n = stream_count()
        ws.send(json.dumps({"type": "take"}))
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
        script(ws, emit=[FAKE.tokens([("I'm", 0), ("back.", 0)])])          # before Claude's voice is up
        connect_voice(ws)
        wait_for(lambda: outcomes(sid))
        self.assertEqual([(o["status"], o["unspoken"]) for o in outcomes(sid)], [("not_spoken", "are you there")])
        ws.close()

    def test_leaving_again_before_it_plays_keeps_it_waiting(self):
        sid, _ = create_talk()
        ws = screen(sid, "phone", dev="p1")
        wait_for(lambda: http("/status", id=sid)[1]["state"] == "live")
        self.assertEqual(http("/speak", "POST", {"text": "hello"}, id=sid)[1]["status"], "queued")
        ws.send(json.dumps({"type": "take"}))            # its voice isn't up yet
        wait_for(lambda: not wants(sid))
        ws.send(json.dumps({"type": "leave"}))
        wait_for(lambda: wants(sid))
        self.assertEqual(outcomes(sid), [])
        http("/stop", "POST", {}, id=sid)
        self.assertEqual([(o["status"], o["unspoken"]) for o in outcomes(sid)], [("not_delivered", "hello")])
        ws.close()

    def test_a_turn_claude_has_not_read_comes_first(self):
        sid, _, ws = live_talk(with_transcriber=True)
        script(ws, emit=[FAKE.tokens([("Stop", 0), ("that.", 0)], end=True)])
        wait_entries(sid, lambda es: texts(es, "turn"))
        ws.send(json.dumps({"type": "leave"}))
        wait_entries(sid, lambda es: any("Louie left audio" in t for t in texts(es, "event")))
        out = http("/speak", "POST", {"text": "hello", "since": 0}, id=sid)[1]
        self.assertEqual((out["status"], out["turns"][0]["text"]), ("not_spoken", "Stop that."))
        self.assertFalse(wants(sid))
        ws.close()


class Modes(unittest.TestCase):
    def test_listen_session_has_no_voice(self):
        sid = create()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        status, out = http("/speak", "POST", {"text": "hello"}, id=sid)
        self.assertEqual(status, 409)
        self.assertIn("listen session", out["error"])
        ws.close()

    def test_unknown_mode_is_refused(self):
        self.assertEqual(http("/session", "POST", {"mode": "shout"})[0], 400)

    def test_bookmark_shows_the_mode(self):
        sid, _ = create_talk()
        listed = http("/armed", token=None, k=DEV)[1]["sessions"]
        self.assertEqual([s["mode"] for s in listed if s["id"] == sid], ["talk"])

    def test_talk_transcriber_waits_patiently_and_labels_speakers(self):
        _, _, ws = live_talk(with_transcriber=True)
        c = FAKE.streams[-1]["config"]
        self.assertTrue(c["enable_speaker_diarization"])      # someone may join Louie mid-session
        self.assertEqual((c["max_endpoint_delay_ms"], c["endpoint_sensitivity"]), (3000, -1.0))
        ws.close()


class Speak(unittest.TestCase):
    def test_no_device_is_refused_without_speaking(self):
        sid, _ = create_talk()
        before = len(FAKE.speeches)
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        ws.close()
        wait_entries(sid, lambda es: any("holding the audio disconnected" in t for t in texts(es, "event")))
        status, out = http("/speak", "POST", {"text": "hello there"}, id=sid)
        self.assertEqual((status, out["status"]), (200, "queued"))
        self.assertEqual(len(FAKE.speeches), before)

    def test_speech_waits_until_the_device_can_play_it(self):
        sid, _ = create_talk()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        connect_voice(ws, ready=False)
        before = len(FAKE.speeches)
        th, got = speak_in_background(sid, "Can you hear me?")
        time.sleep(1.0)
        self.assertEqual(len(FAKE.speeches), before, "speech started before the page could play it")
        ws.send(json.dumps({"type": "voice_ready"}))
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", got)
        ws.close()

    def test_a_voice_that_never_connects_is_not_delivered(self):
        sid, _ = create_talk()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        connect_voice(ws, ready=False)
        out = http("/speak", "POST", {"text": "hello"}, id=sid, timeout=20)[1]
        self.assertEqual((out["status"], out["reason"]), ("not_delivered", "Claude's voice is not connected on the device"))
        ws.close()

    def packets_since(self, i):
        return FAKE.sfu["packets"][i:]

    def test_speech_is_paced_into_the_voice_track_and_logged_but_not_news(self):
        sid, _, ws = live_talk()
        last = entries(sid)[-1]["n"]
        before = len(FAKE.sfu["packets"])
        t0 = time.time()
        th, got = speak_in_background(sid, "The tests are back.")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        recv_until(ws, lambda m: m.get("type") == "tts_done", timeout=15)
        th.join(20)
        self.assertEqual((got["out"]["status"], got["out"]["spoken"]), ("done", "The tests are back."), got)
        # Four 0.5 s words of 48 kHz mono, doubled to stereo, fed at real time.
        pk = self.packets_since(before)
        self.assertEqual(sum(p["len"] for p in pk), 4 * 48000 * 2)
        self.assertTrue(all(p["size"] <= 32 * 1024 for p in pk))
        self.assertGreater(pk[-1]["t"] - pk[0]["t"], 1.5, "audio was not paced at real time")
        self.assertGreater(time.time() - t0, 2.0)
        adapter = FAKE.sfu["adapters"][-1]
        self.assertEqual(adapter["auth"], f"Bearer {SFUKEY}")
        self.assertEqual({k: adapter["track"][k] for k in ("location", "trackName", "inputCodec")},
                         {"location": "local", "trackName": "claude", "inputCodec": "pcm"})
        rec = FAKE.speeches[-1]
        self.assertEqual(rec["auth"], f"Bearer {SXKEY}")
        self.assertEqual({k: rec["config"][k] for k in ("model", "voice", "speed", "sample_rate")},
                         {"model": "tts-rt-v2", "voice": "Hazel", "speed": 1.3, "sample_rate": 48000})
        self.assertIn("The tests are back.", texts(entries(sid), "said"))
        out = http("/watch", id=sid, since=last, interval=0, wait=2)[1]
        self.assertEqual(out["event"], "idle", "Claude's own speech must not wake its watch")
        ws.close()

    def test_asking_again_under_the_same_id_waits_for_the_same_speech(self):
        sid, _, ws = live_talk()
        before = len(FAKE.speeches)
        first, got1 = speak_in_background(sid, "The tests are back.", rid="call-1")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        again, got2 = speak_in_background(sid, "The tests are back.", rid="call-1")   # the first reply was lost
        first.join(20), again.join(20)
        self.assertEqual((got1["out"]["status"], got2["out"]["status"]), ("done", "done"), (got1, got2))
        self.assertEqual(len(FAKE.speeches), before + 1, "the same call must never be spoken twice")
        # Finished: the answer is kept.
        t0 = time.time()
        self.assertEqual(http("/speak", "POST", {"text": "The tests are back.", "rid": "call-1"}, id=sid)[1]["status"],
                         "done")
        self.assertLess(time.time() - t0, 1)
        self.assertEqual(texts(entries(sid), "said").count("The tests are back."), 1)
        ws.close()

    def test_long_speech_trickles_keepalives_ahead_of_its_answer(self):
        sid, _, ws = live_talk()
        url = f"{BASE}/speak?{urllib.parse.urlencode({'token': CLI, 'id': sid})}"
        body = json.dumps({"text": " ".join(["word"] * 14), "rid": "call-2"}).encode()
        raw = urllib.request.urlopen(urllib.request.Request(url, data=body, method="POST"), timeout=30).read()
        self.assertTrue(raw.startswith(b" "), raw[:40])
        self.assertEqual(json.loads(raw)["status"], "done")
        ws.close()

    def test_speech_waits_for_a_page_that_is_reconnecting(self):
        sid, _ = create_talk()
        ws, _ = recording(sid)
        connect_voice(ws)
        ws.close()
        th, got = speak_in_background(sid, "Still there?", rid="call-3")
        time.sleep(0.5)
        ws = screen(sid, "phone", dev="p1", holding=True, rec="r1")
        recv_until(ws, lambda m: m.get("type") == "resume")
        ws.send(json.dumps({"type": "voice_ready"}))                 # its voice track survived
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", got)
        ws.close()

    def test_louie_cutting_in_mutes_the_page_and_stops_feeding_the_track(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, "one two three four five six seven eight")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        time.sleep(1.6)
        script(ws, emit=[tokens_now(["hold", "on"], final=False)])
        recv_until(ws, lambda m: m.get("type") == "tts_stop")
        th.join(20)
        out = got["out"]
        self.assertEqual(out["status"], "interrupted", out)
        words = "one two three four five six seven eight".split()
        heard = out["spoken"].split()
        # About 1.6 s played less the playout delay: two or three 0.5 s words.
        self.assertIn(len(heard), (2, 3), out)
        self.assertEqual(heard + out["unspoken"].split(), words)
        self.assertEqual(out["heard_so_far"], "hold on")
        # Generation finished long before; what matters is that the queued audio never reaches the track.
        n = len(FAKE.sfu["packets"])
        time.sleep(0.6)
        self.assertEqual(len(FAKE.sfu["packets"]), n, "audio kept flowing after the barge-in")
        ws.close()

    def test_barge_in_can_be_switched_off_for_one_call(self):
        sid, _, ws = live_talk(with_transcriber=True)
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(("status", "out"), http(
            "/speak", "POST", {"text": "one two three", "barge_in": False}, id=sid, timeout=60))))
        th.start()
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        script(ws, emit=[tokens_now(["hold", "on"], final=False)])
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", got)
        ws.close()

    def test_claudes_own_words_heard_back_are_echo(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, "one two three four five six seven eight")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        time.sleep(1.6)                    # "one" and "two" have played
        script(ws, emit=[tokens_now(["One", "two."], end=True)])
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", "echo interrupted Claude")
        es = wait_entries(sid, lambda es: any("own echo" in t for t in texts(es, "net")))
        self.assertIn('dropped as Claude\'s own echo: "One two."', texts(es, "net"))
        self.assertEqual(texts(es, "turn"), [], "echo became a turn")
        ws.close()

    def test_louie_reusing_claudes_words_is_not_echo(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, "I can hear you on the phone today")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        time.sleep(2.0)                    # "I can hear" have played
        script(ws, emit=[tokens_now(["Hello,", "can", "you", "hear", "me?"], end=True)])
        th.join(20)
        self.assertEqual((got["out"]["status"], got["out"]["heard_so_far"]),
                         ("interrupted", "Hello, can you hear me?"), got)
        ws.close()

    def test_one_finalized_word_of_louies_stops_claude(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, "one two three four five six seven eight")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        time.sleep(1.0)
        script(ws, emit=[tokens_now(["Stop."])])
        recv_until(ws, lambda m: m.get("type") == "tts_stop")
        th.join(20)
        self.assertEqual((got["out"]["status"], got["out"]["heard_so_far"]), ("interrupted", "Stop."), got)
        ws.close()

    def test_one_provisional_word_is_not_enough(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, "one two three")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        script(ws, emit=[tokens_now(["stop"], final=False)])
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", got)
        ws.close()

    def test_louies_voice_pauses_claude_and_silence_without_words_resumes_it(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, " ".join(["word"] * 12))
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        for chunk in CATCHUP_CHUNKS[:16]:       # 4 s of speech
            ws.send(chunk)
        recv_until(ws, lambda m: m.get("type") == "tts_stop")
        for chunk in CATCHUP_CHUNKS[16:28]:     # then 3 s of silence, and no words
            ws.send(chunk)
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        th.join(30)
        out = got["out"]
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["spoken"], " ".join(["word"] * 12))
        self.assertIn("paused_s", out)
        es = wait_entries(sid, lambda es: any("no words came: resumed" in t for t in texts(es, "net")))
        self.assertEqual(texts(es, "turn"), [])
        ws.close()

    def test_a_pause_with_a_word_still_being_heard_does_not_resume(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, " ".join(["word"] * 12))
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        for chunk in CATCHUP_CHUNKS[:16]:
            ws.send(chunk)
        recv_until(ws, lambda m: m.get("type") == "tts_stop")
        script(ws, emit=[tokens_now(["Hang"], final=False)])
        for chunk in CATCHUP_CHUNKS[16:28]:
            ws.send(chunk)
        with self.assertRaises(AssertionError):
            recv_until(ws, lambda m: m.get("type") == "tts_start", timeout=3)
        script(ws, emit=[tokens_now(["Hang."])])
        th.join(20)
        self.assertEqual((got["out"]["status"], got["out"]["heard_so_far"]), ("interrupted", "Hang."), got)
        ws.close()

    def test_after_claude_stops_every_word_counts_again(self):
        sid, _, ws = live_talk(with_transcriber=True)
        th, got = speak_in_background(sid, "one two")
        th.join(20)
        self.assertEqual(got["out"]["status"], "done")
        time.sleep(2.0)                    # past the echo tail
        script(ws, emit=[tokens_now(["Okay."], end=True)])
        es = wait_entries(sid, lambda es: texts(es, "turn"))
        self.assertEqual(texts(es, "turn"), ["Okay."])
        ws.close()

    def test_leaving_audio_stops_speech_and_keeps_the_screen(self):
        sid, _, ws = live_talk()
        th, got = speak_in_background(sid, "one two three four")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        ws.send(json.dumps({"type": "leave"}))
        recv_until(ws, lambda m: m.get("type") == "release")
        th.join(20)
        self.assertEqual((got["out"]["status"], got["out"]["reason"]), ("interrupted", "Louie left audio"))
        dev = http("/status", id=sid)[1]["device"]
        self.assertEqual((dev["audio"], dev["screens"], dev["no_audio_why"]), (None, ["watch"], "left"))
        self.assertEqual(http("/speak", "POST", {"text": "hello there"}, id=sid)[1]["status"], "queued")
        ws.send(json.dumps({"type": "take"}))
        es = wait_entries(sid, lambda es: any("turned audio back on" in t for t in texts(es, "event")))
        self.assertTrue(any("Louie left audio" in t for t in texts(es, "event")), es)
        self.assertFalse(any("disconnected" in t for t in texts(es, "event")), es)
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "watch")
        ws.close()

    def test_page_subscribes_to_the_voice_track_through_the_relay(self):
        sid, _, ws = live_talk()
        ws.send(json.dumps({"type": "voice_request"}))
        offer = recv_until(ws, lambda m: m.get("type") == "voice_offer")
        self.assertEqual(offer["sdp"], {"type": "offer", "sdp": "v=0 fake-offer"})
        sub = FAKE.sfu["subscribes"][-1]
        pub = FAKE.sfu["adapters"][-1]["sessionId"]
        self.assertEqual(sub["tracks"], [{"location": "remote", "sessionId": pub, "trackName": "claude"}])
        ws.send(json.dumps({"type": "voice_answer", "sdp": {"type": "answer", "sdp": "v=0 fake-answer"}}))
        end = time.time() + 5
        while time.time() < end and not any(a["session"] == sub["session"] for a in FAKE.sfu["answers"]):
            time.sleep(0.1)
        answer = [a for a in FAKE.sfu["answers"] if a["session"] == sub["session"]][-1]
        self.assertEqual(answer["sessionDescription"], {"type": "answer", "sdp": "v=0 fake-answer"})
        ws.close()

    def test_ending_the_session_closes_the_voice_adapter(self):
        sid, _, ws = live_talk()
        ws.send(json.dumps({"type": "voice_request"}))
        recv_until(ws, lambda m: m.get("type") == "voice_offer")
        adapter = FAKE.sfu["adapters"][-1]["adapterId"]
        http("/stop", "POST", {}, id=sid)
        end = time.time() + 5
        while time.time() < end and adapter not in FAKE.sfu["closed"]:
            time.sleep(0.1)
        self.assertIn(adapter, FAKE.sfu["closed"])
        ws.close()

    def test_raced_voice_attempts_each_get_an_offer_and_the_one_that_plays_closes_the_rest(self):
        sid, _ = create_talk()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        closed = len(FAKE.sfu["subs_closed"])
        offers = {}
        for vid in (1, 2):
            ws.send(json.dumps({"type": "voice_request", "vid": vid}))
            offers[vid] = recv_until(ws, lambda m: m.get("type") == "voice_offer" and m.get("vid") == vid)
        subs = {s["session"] for s in FAKE.sfu["subscribes"][-2:]}
        self.assertEqual(len(subs), 2)
        ws.send(json.dumps({"type": "voice_answer", "vid": 2, "sdp": {"type": "answer", "sdp": "v=0 two"}}))
        ws.send(json.dumps({"type": "voice_ready", "vid": 2, "ms": 1400}))
        wait_entries(sid, lambda es: any("voice connected in 1.4s" in t for t in texts(es, "net")))
        end = time.time() + 5
        while time.time() < end and not any(a["sessionDescription"]["sdp"] == "v=0 two" for a in FAKE.sfu["answers"]):
            time.sleep(0.1)
        winner = [a["session"] for a in FAKE.sfu["answers"] if a["sessionDescription"]["sdp"] == "v=0 two"][-1]
        while time.time() < end and len(FAKE.sfu["subs_closed"]) == closed:
            time.sleep(0.1)
        self.assertEqual([c["session"] for c in FAKE.sfu["subs_closed"][closed:]], list(subs - {winner}))
        self.assertTrue(FAKE.sfu["subs_closed"][-1]["force"])
        self.assertEqual(http("/speak", "POST", {"text": "one"}, id=sid, timeout=20)[1]["status"], "done")
        ws.close()

    def test_attempts_arriving_together_share_the_voice_track_being_made(self):
        sid, _ = create_talk()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        # The second lands while the SFU has dialled the relay but not yet answered (fake: 0.3 s).
        ws.send(json.dumps({"type": "voice_request", "vid": 1}))
        time.sleep(0.15)
        ws.send(json.dumps({"type": "voice_request", "vid": 2}))
        got = {}
        while len(got) < 2:
            m = recv_until(ws, lambda m: m.get("type") in ("voice_offer", "voice_failed"))
            got[m.get("vid")] = m["type"]
        self.assertEqual(got, {1: "voice_offer", 2: "voice_offer"})
        ws.close()

    def test_a_raced_attempt_the_sfu_refuses_is_dropped_quietly(self):
        sid, _ = create_talk()
        ws = device(sid)
        last = entries(sid)[-1]["n"] if entries(sid) else 0
        ws.send(json.dumps({"type": "voice_request", "vid": 3}))
        recv_until(ws, lambda m: m.get("type") == "voice_offer" and m.get("vid") == 3)
        ws.send(json.dumps({"type": "voice_answer", "vid": 3, "sdp": {"type": "answer", "sdp": "v=0 too-late"}}))
        self.assertEqual(recv_until(ws, lambda m: m.get("type") == "voice_failed")["vid"], 3)
        es = wait_entries(sid, lambda es: any("voice attempt 3 failed" in t for t in texts(es, "net")))
        self.assertFalse(any("could not be connected" in t for t in texts(es, "event")), es)
        self.assertEqual(http("/watch", id=sid, since=last, interval=0, wait=1)[1]["event"], "idle")
        ws.close()

    def test_a_line_paused_past_the_generation_guard_still_finishes(self):
        sid, _, ws = live_talk()
        t0 = time.time()
        th, got = speak_in_background(sid, " ".join(["word"] * 24))    # 12 s of audio
        stop, _ = report_playback(ws, frozen_at=0.6)
        self.assertEqual(stop["type"], "tts_stop")
        time.sleep(2.5)
        ws.send(json.dumps({"type": "voice_ready"}))
        report_playback(ws, counted=0.6, timeout=30)
        th.join(30)
        self.assertGreater(time.time() - t0, 15, "the test must outlast the guard (15 s here)")
        self.assertEqual(got["out"]["status"], "done", got)
        ws.close()

    def test_speak_asks_a_page_whose_voice_is_down_to_reconnect_it(self):
        sid, _ = create_talk()
        ws = device(sid)
        wait_entries(sid, lambda es: es)
        th, got = speak_in_background(sid, "hello")
        recv_until(ws, lambda m: m.get("type") == "voice_restart")
        connect_voice(ws)
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", got)
        ws.close()

    def test_speech_pauses_when_playback_stalls_and_resumes_from_that_word(self):
        sid, _, ws = live_talk()
        words = "one two three four five six seven eight"
        th, got = speak_in_background(sid, words)
        # The page plays 1.2 s (into "three"), then nothing more reaches it.
        stop, seen = report_playback(ws, frozen_at=1.2)
        self.assertEqual(stop["type"], "tts_stop", seen)
        self.assertIn("voice_restart", [m.get("type") for m in seen])
        time.sleep(0.5)
        n = len(FAKE.sfu["packets"])
        ws.send(json.dumps({"type": "voice_ready"}))
        done, _ = report_playback(ws, counted=1.2)
        self.assertEqual(done["type"], "tts_done")
        th.join(20)
        out = got["out"]
        self.assertEqual((out["status"], out["spoken"]), ("done", words), out)
        self.assertGreaterEqual(out["paused_s"], 0.4)
        # Resumed from where "three" begins (1.0 s): 3.0 s of 48 kHz mono, as stereo.
        self.assertEqual(sum(p["len"] for p in FAKE.sfu["packets"][n:]), 3 * 48000 * 2 * 2)
        self.assertEqual(texts(entries(sid), "said").count(words), 1)
        ws.close()

    def test_speech_that_never_finished_playing_is_not_done(self):
        sid, _, ws = live_talk()
        th, got = speak_in_background(sid, "one two three four")
        # The voice dies 0.8 s from the end: the relay's clock alone would call it done.
        stop, seen = report_playback(ws, frozen_at=1.2)
        self.assertEqual(stop["type"], "tts_stop", seen)
        ws.send(json.dumps({"type": "voice_ready"}))
        report_playback(ws, counted=1.2)
        th.join(20)
        self.assertEqual(got["out"]["status"], "done", got)
        self.assertIn("paused_s", got["out"])
        ws.close()

    def test_a_voice_that_stays_down_ends_the_speech_with_what_was_heard(self):
        sid, _, ws = live_talk()
        th, got = speak_in_background(sid, "one two three four five six")
        stop, _ = report_playback(ws, frozen_at=0.7)
        self.assertEqual(stop["type"], "tts_stop")
        th.join(20)
        out = got["out"]
        self.assertEqual((out["status"], out["spoken"], out["unspoken"]),
                         ("interrupted", "one", "two three four five six"), out)
        self.assertIn("wasn't back within 3s", out["reason"])
        ws.close()

    def test_a_dropped_socket_pauses_speech_and_the_rejoined_page_resumes_it(self):
        sid, _ = create_talk()
        ws, _ = recording(sid)
        connect_voice(ws)
        th, got = speak_in_background(sid, "one two three four five six")
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        time.sleep(1.0)
        ws.close()
        time.sleep(0.5)
        ws = screen(sid, "phone", dev="p1", holding=True, rec="r1")
        recv_until(ws, lambda m: m.get("type") == "resume")
        ws.send(json.dumps({"type": "voice_ready"}))                 # its voice track survived
        recv_until(ws, lambda m: m.get("type") == "tts_start")
        th.join(20)
        out = got["out"]
        self.assertEqual((out["status"], out["spoken"]), ("done", "one two three four five six"), out)
        self.assertGreaterEqual(out["paused_s"], 0.4)
        ws.close()


class Events(unittest.TestCase):
    def events(self, sid, key, since=0):
        return connect(f"{BASE.replace('http', 'ws')}/events?id={sid}&k={key}&since={since}", open_timeout=10)

    def recv_json(self, ev, timeout=8):
        return json.loads(ev.recv(timeout=timeout))

    def test_wrong_key_is_refused(self):
        sid, _ = create_talk()
        with self.assertRaises(Exception) as cm:
            self.events(sid, "nope")
        self.assertIn("401", str(cm.exception))

    def test_replays_past_since_then_pushes_news_but_not_claudes_own_lines(self):
        sid, key, ws = live_talk(with_transcriber=True)
        script(ws, emit=[FAKE.tokens([("First", 0), ("thought.", 0)], end=True)])
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=10)
        ev = self.events(sid, key, since=0)
        replay = [self.recv_json(ev) for _ in range(len(es))]
        self.assertEqual([e["n"] for e in replay], [e["n"] for e in es])
        http("/note", "POST", {"text": "a note"}, id=sid)
        script(ws, emit=[FAKE.tokens([("Second", 0), ("thought.", 0)], end=True)])
        pushed = self.recv_json(ev, timeout=10)
        self.assertEqual((pushed["kind"], pushed["text"]), ("turn", "Second thought."))
        # Resuming past what was seen skips it.
        ev2 = self.events(sid, key, since=pushed["n"])
        with self.assertRaises(TimeoutError):
            ev2.recv(timeout=1.5)
        ev.close(); ev2.close(); ws.close()

    def test_listen_turns_are_held_then_sent_together_and_device_news_flushes_them(self):
        out = http("/session", "POST", {"label": "test"})[1]
        sid, key = out["id"], out["event_key"]
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(len(FAKE.streams) or 1)
        ev = self.events(sid, key, since=10_000)
        script(ws, emit=[FAKE.tokens([("Hello", 1), ("there.", 1)], end=True),
                         FAKE.tokens([("Hi.", 2)], end=True)])
        with self.assertRaises(TimeoutError):
            ev.recv(timeout=0.8)
        got = [self.recv_json(ev, timeout=5)["text"] for _ in range(2)]
        self.assertEqual(got, ["Hello there.", "Hi."])
        script(ws, emit=[FAKE.tokens([("Wait.", 1)], end=True)])
        wait_entries(sid, lambda es: "Wait." in texts(es, "turn"))
        ws.send(json.dumps({"type": "vis", "state": "hidden"}))
        got = [self.recv_json(ev, timeout=1)["text"] for _ in range(2)]
        self.assertEqual(got[0], "Wait.", "device news must not wait behind held turns")
        self.assertIn("mic is OFF", got[1])
        ev.close(); ws.close()

    def test_session_end_closes_the_stream(self):
        sid, key, ws = live_talk()
        ev = self.events(sid, key, since=10_000)
        http("/stop", "POST", {}, id=sid)
        self.assertIn("session ended", self.recv_json(ev)["text"])
        with self.assertRaises(ConnectionClosed):
            ev.recv(timeout=5)
        ws.close()


class TalkTurns(unittest.TestCase):
    def test_turn_closes_on_the_end_marker_and_a_monologue_is_not_split(self):
        sid, _, ws = live_talk(with_transcriber=True)
        tok = lambda text, ms: {"text": text, "start_ms": ms, "is_final": True, "speaker": "0"}
        script(ws, emit=[{"tokens": [tok("First.", 0), tok(" Still", 13000), tok(" going.", 13500)]}])
        time.sleep(1.0)
        self.assertEqual(texts(entries(sid), "turn"), [], "talk mode split a monologue")
        script(ws, emit=[{"tokens": [{"text": "<end>", "is_final": True}]}])
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=3)
        self.assertEqual(texts(es, "turn"), ["First. Still going."])
        ws.close()

    def test_a_turn_cut_off_by_another_speaker_waits_for_the_utterance_to_end(self):
        sid, _, ws = live_talk(with_transcriber=True)
        seen = entries(sid)[-1]["n"]
        t = FAKE.tokens
        script(ws, emit=[t([("Sunday's", 0), ("out", 0), ("so", 0), ("Monday", 1), ("works?", 1)])])
        es = wait_entries(sid, lambda es: texts(es, "turn"))
        cut = [e for e in es if e["kind"] == "turn"][-1]
        self.assertEqual((cut["text"], cut["spk"], cut["end"]), ("Sunday's out so", 0, "speaker"))
        self.assertIsNotNone(cut["part"])
        out = http("/watch", id=sid, since=seen, interval=0, wait=1)[1]
        self.assertEqual(texts(out["entries"], "turn"), [], "delivered before the utterance ended")
        self.assertEqual(out["last"], seen, "the cursor passed a held turn")
        script(ws, emit=[t([("Yeah.", 1)], lead=True, end=True)])
        out = http("/watch", id=sid, since=seen, interval=0, wait=5)[1]
        turns = [e for e in out["entries"] if e["kind"] == "turn"]
        self.assertEqual([(e["text"], e["spk"], e.get("end")) for e in turns],
                         [("Sunday's out so", 0, "speaker"), ("Monday works? Yeah.", 1, None)])
        self.assertEqual(turns[0]["part"], turns[1]["part"])
        ws.close()

    def test_a_pause_after_the_end_marker_keeps_the_turn_open(self):
        sid, _, ws = live_talk(with_transcriber=True)
        script(ws, emit=[tokens_now(["First", "thought."], end=True)])
        time.sleep(0.5)
        self.assertEqual(texts(entries(sid), "turn"), [], "delivered before the hold ran out")
        script(ws, emit=[tokens_now(["And", "another."], end=True)])
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=5)
        self.assertEqual(texts(es, "turn"), ["First thought. And another."])
        ws.close()

    def test_speech_is_refused_while_louie_has_unread_or_unfinished_turns(self):
        sid, _, ws = live_talk(with_transcriber=True)
        seen = entries(sid)[-1]["n"]
        script(ws, emit=[FAKE.tokens([("Use", 0), ("the", 0), ("blue", 0), ("one.", 0)], end=True)])
        turn = [e for e in wait_entries(sid, lambda es: texts(es, "turn")) if e["kind"] == "turn"][-1]
        before = len(FAKE.speeches)
        status, out = http("/speak", "POST", {"text": "The red one is better.", "since": seen}, id=sid)
        self.assertEqual((status, out["status"]), (200, "not_spoken"), out)
        self.assertEqual(out["turns"], [{"n": turn["n"], "text": "Use the blue one."}])
        # Mid-sentence is refused too, whatever Claude has read.
        script(ws, emit=[FAKE.tokens([("wait", 0), ("actually", 0)], final=False)])
        end = time.time() + 5
        while time.time() < end and not http("/watch", id=sid, since=0, interval=0, wait=1)[1]["tail"]:
            time.sleep(0.1)
        status, out = http("/speak", "POST", {"text": "Okay.", "since": turn["n"]}, id=sid)
        self.assertEqual((out["status"], out["reason"], out["heard_so_far"]),
                         ("not_spoken", "Louie is talking", "wait actually"))
        self.assertEqual(len(FAKE.speeches), before, "a refused line must not reach TTS")
        ws.close()


class TurnWait(unittest.TestCase):
    def talk_device(self, sid, hold_ms=None):
        ws = connect(f"{BASE.replace('http', 'ws')}/device?k={DEV}&id={sid}", open_timeout=10)
        ws.send(json.dumps({"type": "hello", "ui": "phone", **({"hold_ms": hold_ms} if hold_ms is not None else {})}))
        return ws

    def settings(self, ws):
        return recv_until(ws, lambda m: m.get("type") == "settings")["hold_ms"]

    def test_the_device_learns_the_wait_and_claude_can_change_it(self):
        sid, _ = create_talk()
        ws = self.talk_device(sid)
        self.assertEqual(self.settings(ws), 1000)          # the relay's default (TALK_HOLD_MS here)
        self.assertEqual(http("/set", "POST", {"hold_s": 4}, id=sid), (200, {"ok": True, "hold_s": 4}))
        self.assertEqual(self.settings(ws), 4000)
        self.assertEqual(http("/status", id=sid)[1]["hold_s"], 4)
        # Claude's own change is not news to Claude.
        self.assertFalse(any("turn wait" in t for t in texts(entries(sid), "event")))
        ws.close()

    def test_louies_change_is_logged_but_does_not_wake_claude(self):
        sid, _ = create_talk()
        ws = self.talk_device(sid)
        self.settings(ws)
        last = wait_entries(sid, lambda es: True)
        last = last[-1]["n"] if last else 0
        ws.send(json.dumps({"type": "set", "hold_ms": 5000}))
        self.assertEqual(self.settings(ws), 5000)
        es = wait_entries(sid, lambda es: texts(es, "setting"))
        self.assertIn("Louie set the turn wait to 5s", texts(es, "setting")[0])
        out = http("/watch", id=sid, since=last, interval=0, wait=2)[1]
        self.assertEqual(out["event"], "idle", "a setting woke Claude's watch")
        ws.close()

    def test_the_devices_remembered_wait_seeds_only_an_unset_session(self):
        sid, _ = create_talk()
        ws = self.talk_device(sid, hold_ms=2500)
        self.assertEqual(self.settings(ws), 2500)
        http("/set", "POST", {"hold_s": 6}, id=sid)
        ws.close()
        # A rejoin with the old preference must not undo what was set since.
        ws = self.talk_device(sid, hold_ms=2500)
        self.assertEqual(self.settings(ws), 6000)
        ws.close()

    def test_start_can_set_it_and_bad_values_are_refused(self):
        status, out = http("/session", "POST", {"label": "test", "mode": "talk", "hold_s": 2})
        self.assertEqual(http("/status", id=out["id"])[1]["hold_s"], 2)
        self.assertEqual(http("/session", "POST", {"mode": "listen", "hold_s": 2})[0], 400)
        self.assertEqual(http("/session", "POST", {"mode": "talk", "hold_s": 30})[0], 400)
        self.assertEqual(http("/set", "POST", {"hold_s": -1}, id=out["id"])[0], 400)
        sid = create()
        self.assertEqual(http("/set", "POST", {"hold_s": 4}, id=sid)[0], 400)

    def test_no_wait_delivers_on_the_end_marker_and_a_zero_preference_counts(self):
        sid, _ = create_talk()
        ws = self.talk_device(sid, hold_ms=0)
        self.assertEqual(self.settings(ws), 0)
        ws.send(json.dumps({"type": "take"}))
        n = stream_count()
        global SEG_T0
        SEG_T0 = time.time()
        ws.send(json.dumps({"type": "seg"}))
        wait_streams(n + 1)
        script(ws, emit=[tokens_now(["Quick", "one."], end=True)])
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=0.8)
        self.assertEqual(texts(es, "turn"), ["Quick one."])
        ws.close()

    def test_a_longer_wait_holds_the_turn_longer(self):
        sid, _, ws = live_talk(with_transcriber=True)
        http("/set", "POST", {"hold_s": 3}, id=sid)
        script(ws, emit=[tokens_now(["One", "thought."], end=True)])
        time.sleep(2)
        self.assertEqual(texts(entries(sid), "turn"), [], "delivered before the longer wait ran out")
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=4)
        self.assertEqual(texts(es, "turn"), ["One thought."])
        ws.close()


LOUIE = "+14155550123"


def call_events(sid):
    return [t for t in texts(entries(sid), "event") if "phone" in t or "call" in t]


class PhoneLine(unittest.TestCase):
    def dial(self, sid, to=LOUIE):
        status, out = http("/call", "POST", {"to": to}, id=sid)
        self.assertEqual((status, out), (200, {"ok": True, "state": "dialing"}))
        return TELNYX.last()

    def room_call(self, ws, state):
        return recv_until(ws, lambda m: m.get("type") == "room" and (m.get("call") or {}).get("state") == state)

    def test_dialing_asks_telnyx_for_a_short_ring_and_a_stream_back_to_this_room(self):
        sid = create(mode="talk")
        ws = screen(sid, "phone")
        ccid = self.dial(sid)
        call = TELNYX.calls[ccid]
        b = call["body"]
        self.assertEqual(call["auth"], "Bearer txkey")
        self.assertEqual((b["to"], b["from"], b["connection_id"], b["timeout_secs"]),
                         (LOUIE, "+15550100", "conn1", 20))
        self.assertEqual(json.loads(base64.b64decode(b["client_state"])), {"id": sid})
        self.assertTrue(b["webhook_url"].endswith("/telnyx"), b["webhook_url"])
        self.assertRegex(b["stream_url"], rf"^ws://.*/phone\?id={sid}&k=\w+$")
        self.assertEqual((b["stream_track"], b["stream_bidirectional_mode"], b["stream_bidirectional_codec"],
                          b["stream_bidirectional_sampling_rate"]), ("inbound_track", "rtp", "L16", 16000))
        self.room_call(ws, "ringing")
        self.assertIn("calling his phone (…0123)", call_events(sid))
        # Only the last digits are kept.
        self.assertNotIn("4155550123", json.dumps(http("/status", id=sid)[1]))
        ws.close()

    def test_answer_then_hang_up_is_news_and_reaches_every_screen(self):
        sid = create()
        ws = screen(sid, "phone")
        ccid = self.dial(sid)
        TELNYX.answer(ccid)
        self.room_call(ws, "up")
        self.assertEqual(http("/status", id=sid)[1]["device"]["call"]["state"], "up")
        TELNYX.hang_up(ccid)
        recv_until(ws, lambda m: m.get("type") == "room" and m.get("call") is None)
        es = wait_entries(sid, lambda es: any("phone line ended" in t for t in texts(es, "event")))
        self.assertIn("phone line connected", texts(es, "event"))
        self.assertRegex(texts(es, "event")[-1], r"phone line ended after \d+s \(normal_clearing, by the callee\)")
        self.assertIsNone(http("/status", id=sid)[1]["device"]["call"])
        ws.close()

    def test_claude_can_call_before_any_screen_opens_the_room(self):
        sid = create()
        self.dial(sid)
        self.assertEqual(http("/status", id=sid)[1]["state"], "live")
        self.assertIn(sid, [s["id"] for s in http("/armed", token=None, k=DEV)[1]["sessions"] if s["state"] == "live"])

    def test_an_unanswered_call_says_so(self):
        sid = create()
        ccid = self.dial(sid)
        TELNYX.hang_up(ccid, cause="timeout", source="callee")
        wait_entries(sid, lambda es: any("was not answered (timeout" in t for t in texts(es, "event")))

    def test_a_screen_can_ask_for_the_call_and_hang_it_up(self):
        sid = create()
        ws = screen(sid, "watch")
        ws.send(json.dumps({"type": "call", "to": LOUIE}))
        self.room_call(ws, "ringing")
        ccid = TELNYX.last()
        self.assertIn("Louie asked for a call: calling his phone (…0123)", call_events(sid))
        TELNYX.answer(ccid)
        self.room_call(ws, "up")
        ws.send(json.dumps({"type": "hangup"}))
        wait_entries(sid, lambda es: any("by the caller" in t for t in texts(es, "event")))
        self.assertEqual(TELNYX.hangups[-1], ccid)
        ws.close()

    def test_a_sip_uri_is_dialed_as_is_and_only_its_host_is_kept(self):
        sid = create()
        uri = "sip:+16692152039@sip.retellai.com;transport=tcp"
        ccid = self.dial(sid, uri)
        self.assertEqual(TELNYX.calls[ccid]["body"]["to"], uri)
        self.assertIn("calling sip:…@sip.retellai.com", call_events(sid))
        self.assertEqual(http("/status", id=sid)[1]["device"]["call"]["to"], "sip:…@sip.retellai.com")
        self.assertEqual(http("/call", "POST", {"to": "sip:nohost"}, id=create())[0], 400)

    def test_bad_numbers_and_a_second_call_are_refused(self):
        sid = create()
        ws = screen(sid, "phone")
        self.assertEqual(http("/call", "POST", {"to": "4155550123"}, id=sid)[0], 400)
        ws.send(json.dumps({"type": "call", "to": "call me"}))
        self.assertIn("E.164", recv_until(ws, lambda m: m.get("type") == "call_failed")["error"])
        self.dial(sid)
        status, out = http("/call", "POST", {"to": LOUIE}, id=sid)
        self.assertEqual(status, 400)
        self.assertIn("already", out["error"])
        self.assertEqual(http("/hangup", "POST", {}, id=create())[0], 400)
        ws.close()

    def test_only_webhooks_signed_with_the_accounts_key_count(self):
        sid = create()
        ccid = self.dial(sid)
        body = json.dumps({"data": {"event_type": "call.answered", "payload": {
            "call_control_id": ccid, "client_state": TELNYX.calls[ccid]["body"]["client_state"]}}})
        url = f"{BASE}/telnyx"
        forger = fake_telnyx.Ed25519PrivateKey.generate()
        self.assertEqual(TELNYX.post_signed(url, body, key=forger), 401)
        self.assertEqual(TELNYX.post_signed(url, body, ts=int(time.time()) - 3600), 401)
        self.assertEqual(TELNYX.post_signed(url, body, sign_ts=int(time.time()) - 1), 401)
        self.assertNotIn("phone line connected", call_events(sid))
        self.assertEqual(TELNYX.post_signed(url, body), 200)
        wait_entries(sid, lambda es: "phone line connected" in texts(es, "event"))


def press(via="web", k=DEV, **extra):
    return http("/quick", "POST", {"via": via, **extra}, token=None, k=k)


def wait_for(pred, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.1)
    raise AssertionError("never happened")


class QuickStart(unittest.TestCase):
    def pressed(self, via="web", **extra):
        status, out = press(via, **extra)
        self.assertEqual(status, 200, out)
        # A quick room outlives its test (5 min with no screen): end it, or the next press rejoins it.
        self.addCleanup(http, "/stop", "POST", {}, id=out["id"])
        return out

    def fires_for(self, sid, mode="talk"):
        return [f for f in ROUTINE.fires if f["body"] == {"text": f"intercom {mode} room {sid}"}]

    def test_a_press_opens_a_talk_room_with_the_standing_terms_and_wakes_claude_with_its_id(self):
        out = self.pressed()
        sid = out["id"]
        self.assertEqual((out["mode"], out["state"], out["fresh"]), ("talk", "armed", True))
        meta = http("/status", id=sid)[1]
        self.assertEqual((meta["mode"], meta["isolate"], meta["quick"]), ("talk", True, True))
        self.assertEqual(meta["keyterms"], ["Claude", "Fragomen", "Shizuku", "Telnyx"])
        wait_for(lambda: self.fires_for(sid))
        fire = self.fires_for(sid)[0]
        self.assertEqual((fire["routine"], fire["auth"], fire["beta"], fire["version"]),
                         ("trig_test", "Bearer rttok", "experimental-cc-routine-2026-04-01", "2023-06-01"))
        wait_entries(sid, lambda es: any(t.startswith("Claude woken by the button (https://claude.ai/code/session_fake")
                                         for t in texts(es, "event")))
        self.assertNotIn("rttok", json.dumps(http("/status", id=sid)[1]))

    def test_a_listen_press_opens_a_listen_room_apart_from_the_talk_one(self):
        talk = self.pressed()
        out = self.pressed(mode="listen")
        sid = out["id"]
        self.assertNotEqual(sid, talk["id"])
        self.assertEqual((out["mode"], out["fresh"]), ("listen", True))
        meta = http("/status", id=sid)[1]
        self.assertEqual((meta["mode"], meta["isolate"], meta["quick"], meta["label"]),
                         ("listen", False, True, "Claude listening"))
        wait_for(lambda: self.fires_for(sid, "listen"))
        # Each press rejoins only its own mode's room.
        self.assertEqual(self.pressed(mode="listen")["id"], sid)
        self.assertEqual(self.pressed()["id"], talk["id"])

    def test_the_page_takes_the_audio_so_louie_is_heard_before_claude_joins(self):
        sid = self.pressed()["id"]
        ws = device(sid)
        es = wait_entries(sid, lambda es: "recording started on the watch" in texts(es, "event"))
        self.assertEqual(http("/status", id=sid)[1]["state"], "live")
        # Claude joins later and reads from the start.
        self.assertEqual(es[0]["n"], 1)
        ws.close()

    def test_a_second_press_rejoins_the_open_room_and_wakes_no_second_claude(self):
        first = self.pressed()
        wait_for(lambda: self.fires_for(first["id"]))
        second = self.pressed()
        self.assertEqual((second["id"], second["fresh"]), (first["id"], False))
        time.sleep(0.5)
        self.assertEqual(len(self.fires_for(first["id"])), 1)

    def test_the_phone_press_rings_louie_at_once_and_only_his_number(self):
        before = len(TELNYX.calls)
        out = self.pressed("phone", to="+19995550100")
        self.assertEqual((out["state"], out["call"]), ("live", {"ok": True, "state": "dialing"}))
        self.assertEqual(len(TELNYX.calls), before + 1)
        self.assertEqual(TELNYX.calls[TELNYX.last()]["body"]["to"], LOUIE)
        self.assertIn("calling his phone (…0123)", call_events(out["id"]))
        wait_for(lambda: self.fires_for(out["id"]))
        # Pressed again while it rings: same room, no second call.
        again = self.pressed("phone")
        self.assertEqual(again["id"], out["id"])
        self.assertFalse(again["call"]["ok"])
        self.assertEqual(len(TELNYX.calls), before + 1)

    def test_a_failed_fire_is_news_on_the_screen_and_the_next_press_tries_again(self):
        ROUTINE.fail = 401
        self.addCleanup(setattr, ROUTINE, "fail", None)
        sid = self.pressed()["id"]
        ws = screen(sid)
        self.assertEqual(recv_until(ws, lambda m: m.get("type") == "note")["text"], "Couldn't wake Claude")
        wait_entries(sid, lambda es: any(t.startswith("could not wake Claude: the routine returned 401")
                                         for t in texts(es, "event")))
        ROUTINE.fail = None
        self.assertEqual(self.pressed()["id"], sid)
        wait_entries(sid, lambda es: any(t.startswith("Claude woken") for t in texts(es, "event")))
        ws.close()

    def test_presses_need_the_device_token_and_a_known_via(self):
        self.assertEqual(press(k=CLI)[0], 401)
        self.assertEqual(press("fax")[0], 400)
        self.assertEqual(press(mode="sing")[0], 400)
        with urllib.request.urlopen(BASE + "/launch", timeout=10) as r:
            self.assertIn(b"Talk to Claude", r.read())


class Browser:
    """A browser subscribed to the relay's notifications, its endpoint on the fake push service."""
    def __init__(self, name):
        self.name, self.key, self.auth = name, ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
        self.sub = {"endpoint": f"http://127.0.0.1:8796/push/{name}",
                    "keys": {"p256dh": b64u(p256_point(self.key)), "auth": b64u(self.auth)}}

    def pushes(self):
        return [p for p in ROUTINE.pushes if p["name"] == self.name]

    def read(self, push):
        """The message, once the VAPID signature and headers are checked as a push service would."""
        h = push["headers"]
        self.check_vapid(h["Authorization"])
        assert (h["Content-Encoding"], h["Urgency"]) == ("aes128gcm", "high"), h
        plain = http_ece.decrypt(push["body"], private_key=self.key, auth_secret=self.auth, version="aes128gcm")
        return json.loads(plain), int(h["TTL"])

    @staticmethod
    def check_vapid(header):
        m = re.fullmatch(r"vapid t=([^,]+), k=(\S+)", header)
        assert m and m[2] == VAPID_PUBLIC, header
        head, claims, sig = m[1].split(".")
        raw = unb64u(sig)
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        try:
            VAPID.public_key().verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            raise AssertionError("VAPID signature doesn't verify")
        c = json.loads(unb64u(claims))
        assert c["aud"] == "http://127.0.0.1:8796" and c["sub"] == "mailto:test@invalid", c
        assert time.time() < c["exp"] <= time.time() + 24 * 3600, c


class Notifications(unittest.TestCase):
    def subscribed(self, name):
        b = Browser(f"{name}-{time.time_ns()}")
        status, out = http("/push", "POST", {**b.sub, "ui": "phone"}, token=None, k=DEV)
        self.assertEqual(status, 200, out)
        # Gone once its test is over: the relay's next push forgets it.
        self.addCleanup(ROUTINE.push_status.__setitem__, b.name, 410)
        return b

    def test_subscribing_needs_the_device_token_and_a_real_subscription(self):
        b = Browser("never")
        self.assertEqual(http("/push", token=None, k=DEV)[1], {"key": VAPID_PUBLIC})
        self.assertEqual(http("/push", "POST", b.sub, token=None, k=CLI)[0], 401)
        self.assertEqual(http("/push", "POST", {**b.sub, "endpoint": "ftp://x/y"}, token=None, k=DEV)[0], 400)
        self.assertEqual(http("/push", "POST", {"endpoint": b.sub["endpoint"]}, token=None, k=DEV)[0], 400)
        with urllib.request.urlopen(BASE + "/sw.js", timeout=10) as r:
            self.assertIn(b"notificationclick", r.read())

    def test_a_room_claude_opens_is_a_notification_that_opens_it(self):
        b = self.subscribed("room")
        sid = create(label="estate lawyer")
        wait_for(b.pushes)
        message, ttl = b.read(b.pushes()[0])
        self.assertEqual(message, {"title": f"Join {sid}", "body": "Listen room: estate lawyer. Tap to open it.",
                                   "url": f"{BASE}/?join={sid}", "tag": f"room-{sid}"})
        self.assertEqual(ttl, 900)
        wait_entries(sid, lambda es: any(t.startswith(f'notification "Join {sid}" sent to') for t in texts(es, "net")))

    def test_a_press_is_told_where_the_woken_claude_is(self):
        b = self.subscribed("quick")
        status, out = press()
        self.assertEqual(status, 200, out)
        sid = out["id"]
        self.addCleanup(http, "/stop", "POST", {}, id=sid)
        wait_for(b.pushes)
        message, ttl = b.read(b.pushes()[0])
        self.assertEqual(message["title"], "Intercom launched")
        self.assertRegex(message["url"], r"^https://claude\.ai/code/session_fake\d+$")
        self.assertEqual((message["tag"], ttl), (f"quick-{sid}", 600))
        self.assertEqual(len(b.pushes()), 1)     # the room itself isn't announced: his screen is in it

    def test_an_unsubscribed_browser_is_forgotten(self):
        gone, kept = self.subscribed("gone"), self.subscribed("kept")
        ROUTINE.push_status[gone.name] = 410
        sid = create()
        wait_for(lambda: gone.pushes() and kept.pushes())
        wait_entries(sid, lambda es: any("unsubscribed, forgotten" in t for t in texts(es, "net")))
        create()
        wait_for(lambda: len(kept.pushes()) == 2)
        time.sleep(0.5)
        self.assertEqual(len(gone.pushes()), 1)


# Named to run after QuickStart: once it hits the cap, every press this hour is refused.
class QuickStartZCap(unittest.TestCase):
    def test_presses_are_capped_per_hour(self):
        for _ in range(41):
            status, out = press()
            if status == 429:
                break
            http("/stop", "POST", {}, id=out["id"])
        self.assertEqual(status, 429)
        self.assertIn("presses this hour", out["error"])


class PhoneAudio(unittest.TestCase):
    def answered(self, sid, ws=None):
        """Dial, answer, and wait until the call's stream holds the room's audio."""
        n = stream_count()
        http("/call", "POST", {"to": LOUIE}, id=sid)
        ccid = TELNYX.last()
        TELNYX.answer(ccid)
        if ws:
            recv_until(ws, lambda m: m.get("type") == "room" and m.get("audio") == "line")
        wait_entries(sid, lambda es: any(t.endswith("the line") and ("recording started" in t or "moved" in t)
                                         for t in texts(es, "event")))
        s = wait_streams(n + 1)
        end = time.time() + 5
        while time.time() < end and s["config"] is None:
            time.sleep(0.05)
        return ccid, s

    def test_the_call_takes_the_audio_and_its_frames_reach_the_transcriber_raw(self):
        sid = create()
        ws = device(sid)                       # the watch holds the audio first
        wait_entries(sid, lambda es: es)
        ccid, s = self.answered(sid)
        recv_until(ws, lambda m: m.get("type") == "release")
        self.assertEqual((s["config"]["audio_format"], s["config"]["sample_rate"], s["config"]["num_channels"]),
                         ("pcm_s16le", 16000, 1))
        self.assertIn("audio moved from the watch to the line", texts(entries(sid), "event"))
        TELNYX.send_audio(ccid, b"\x7f" * 160)
        ws.send(b"from-the-watch")             # no longer the holder: dropped
        end = time.time() + 5
        while time.time() < end and not s["audio"]:
            time.sleep(0.1)
        self.assertEqual(s["audio"], [b"\x7f" * 160])
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "line")
        ws.close()

    def test_turns_come_from_the_call(self):
        sid = create(mode="talk")
        ccid, s = self.answered(sid)
        TELNYX.send_audio(ccid, json.dumps({"emit": [FAKE.tokens([("Call", 0), ("me", 0), ("back.", 0)],
                                                                end=True)]}).encode())
        es = wait_entries(sid, lambda es: texts(es, "turn"), timeout=6)
        self.assertEqual(texts(es, "turn"), ["Call me back."])

    def test_claude_speaks_on_the_call_and_knows_from_marks_when_it_has_played(self):
        sid = create(mode="talk")
        ccid, _ = self.answered(sid)
        before = len(FAKE.speeches)
        t0 = time.time()
        status, out = http("/speak", "POST", {"text": "one two three"}, id=sid, timeout=60)
        self.assertEqual((status, out["status"], out["spoken"]), (200, "done", "one two three"), out)
        # Rendered at the rate the stream named in its start, not a fixed one.
        self.assertEqual(FAKE.speeches[before]["config"]["sample_rate"], 16000)
        sent = TELNYX.calls[ccid]["received"]
        media = [m for m in sent if m["event"] == "media"]
        marks = [m for m in sent if m["event"] == "mark"]
        self.assertTrue(media and len(marks) == len(media), [m["event"] for m in sent][:10])
        audio_s = sum(len(base64.b64decode(m["media"]["payload"])) for m in media) / 32000
        self.assertAlmostEqual(out["audio_s"], audio_s, places=1)
        # Done only once the call has played it all, not when the relay finished sending.
        self.assertGreaterEqual(time.time() - t0, audio_s - 0.3)

    def test_talking_over_claude_on_the_call_clears_what_was_queued(self):
        sid = create(mode="talk")
        ccid, _ = self.answered(sid)
        th, got = speak_in_background(sid, "one two three four five six")
        end = time.time() + 10
        while time.time() < end and not any(m["event"] == "media" for m in TELNYX.calls[ccid]["received"]):
            time.sleep(0.05)
        time.sleep(0.8)
        TELNYX.send_audio(ccid, json.dumps({"emit": [FAKE.tokens([("wait", 0), ("stop", 0)], final=False)]}).encode())
        th.join(20)
        self.assertEqual(got["out"]["status"], "interrupted", got)
        self.assertIn("clear", [m["event"] for m in TELNYX.calls[ccid]["received"]])
        self.assertTrue(got["out"]["unspoken"], got["out"])

    def test_a_screen_taking_the_audio_hangs_up_the_call(self):
        sid = create()
        ws = screen(sid, "phone")
        ccid, _ = self.answered(sid, ws)
        ws.send(json.dumps({"type": "take"}))
        wait_entries(sid, lambda es: "audio moved from the line to the phone" in texts(es, "event"))
        end = time.time() + 5
        while time.time() < end and ccid not in TELNYX.hangups:
            time.sleep(0.1)
        self.assertIn(ccid, TELNYX.hangups)
        wait_entries(sid, lambda es: any("phone line ended" in t for t in texts(es, "event")))
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "phone")
        ws.close()

    def test_leaving_audio_on_the_call_hangs_it_up(self):
        sid = create()
        ws = screen(sid, "watch")
        ccid, _ = self.answered(sid, ws)
        ws.send(json.dumps({"type": "leave"}))
        wait_entries(sid, lambda es: any("phone line ended" in t for t in texts(es, "event")))
        self.assertIn(ccid, TELNYX.hangups)
        dev = http("/status", id=sid)[1]["device"]
        self.assertEqual((dev["audio"], dev["no_audio_why"], dev["call"]), (None, "left", None))
        ws.close()

    def test_stopping_the_room_hangs_up_the_call(self):
        for stop in ("screen", "claude"):
            with self.subTest(stop=stop):
                sid = create()
                ws = screen(sid, "watch")
                ccid, _ = self.answered(sid, ws)
                if stop == "screen":
                    ws.send(json.dumps({"type": "stop"}))
                else:
                    self.assertEqual(http("/stop", "POST", {}, id=sid)[0], 200)
                recv_until(ws, lambda m: m.get("type") == "ended")
                self.assertIn(ccid, TELNYX.hangups)
                time.sleep(0.5)  # the hangup webhook lands after the end, and is ignored
                events = texts(entries(sid), "event")
                self.assertIn("hung up the phone line", events)
                self.assertTrue(events[-1].startswith("session ended"), events)
                self.assertIsNone(http("/status", id=sid)[1]["device"]["call"])
                ws.close()

    def test_louie_hanging_up_leaves_the_room_without_audio(self):
        sid = create()
        ws = screen(sid, "watch")
        ccid, _ = self.answered(sid, ws)
        TELNYX.hang_up(ccid)
        recv_until(ws, lambda m: m.get("type") == "room" and m.get("audio") is None and m.get("call") is None)
        dev = http("/status", id=sid)[1]["device"]
        self.assertEqual((dev["audio"], dev["no_audio_why"]), (None, "call ended"))
        ws.close()

    def test_an_archived_call_is_kept_as_wav_and_batched_as_wav(self):
        sid = create(archive=True)
        ccid, _ = self.answered(sid)
        TELNYX.send_audio(ccid, bytes(range(0x10, 0x10 + 160)))
        time.sleep(0.5)
        seg = http("/status", id=sid)[1]["segs"][-1]
        self.assertEqual(seg["raw"]["audio_format"], "pcm_s16le")
        url = f"{BASE}/audio?{urllib.parse.urlencode({'token': CLI, 'id': sid, 'seg': seg['n']})}"
        with urllib.request.urlopen(url, timeout=20) as r:
            self.assertEqual(r.headers["content-type"], "audio/wav")
            data = r.read()
        self.assertEqual((data[:4], data[8:12], int.from_bytes(data[20:22], "little"),
                          int.from_bytes(data[24:28], "little"), int.from_bytes(data[34:36], "little")),
                         (b"RIFF", b"WAVE", 1, 16000, 16))
        self.assertEqual(data[44:], bytes(range(0x10, 0x10 + 160)))
        before = len(FAKE.batches)
        self.assertEqual(http("/transcript", id=sid, batch=1)[0], 200)
        self.assertTrue(FAKE.batches[before]["body"].startswith(b"RIFF"))

    def test_the_stream_needs_the_calls_key_and_telnyxs_signature(self):
        sid = create()
        http("/call", "POST", {"to": LOUIE}, id=sid)
        k = re.search(r"k=(\w+)", TELNYX.calls[TELNYX.last()]["body"]["stream_url"]).group(1)
        url = f"{BASE.replace('http', 'ws')}/phone?id={sid}&k="
        for bad in (url + "wrong", url + k):            # a wrong key; the right key, unsigned
            with self.assertRaises(Exception):
                connect(bad, open_timeout=10).recv(timeout=2)

    FRAME = b"\x01\x00" * 320                            # 20 ms of L16 at 16 kHz

    def back(self, sid, n):
        """Waits for the n-th reconnected stream's first audio to be logged."""
        return wait_entries(sid, lambda es: len([t for t in texts(es, "net") if "line audio back" in t]) >= n)

    def test_telnyx_reconnecting_the_stream_mid_speech_moves_nothing_and_the_speech_carries_on(self):
        sid = create(mode="talk")
        ccid, _ = self.answered(sid)
        n = stream_count()
        th, got = speak_in_background(sid, "one two three four five six seven eight nine ten")
        call = TELNYX.calls[ccid]
        end = time.time() + 10
        while time.time() < end and not any(m["event"] == "mark" for m in call["received"]):
            time.sleep(0.05)
        time.sleep(0.6)
        TELNYX.reconnect(ccid)                           # the old socket goes silent, unclosed
        TELNYX.send_audio(ccid, self.FRAME)
        th.join(30)
        self.assertEqual((got["out"]["status"], got["out"]["unspoken"]), ("done", ""), got)
        self.assertGreater(got["out"].get("paused_s", 0), 0, got)
        old, new = call["streams"]
        secs = [sum(len(base64.b64decode(m["media"]["payload"])) for m in s["received"] if m["event"] == "media") / 32000
                for s in (old, new)]
        # The new stream picked up partway, from a word the old one hadn't finished: some is said twice.
        self.assertLess(secs[1], got["out"]["audio_s"] - 0.3, secs)
        self.assertGreater(sum(secs), got["out"]["audio_s"], secs)
        self.assertTrue(old["ws"].closed)                # the relay let go of it
        es = self.back(sid, 1)
        self.assertFalse([t for t in texts(es, "event") if "moved" in t or "dropped" in t], texts(es, "event"))
        self.assertTrue(any(t.startswith("line stream #2 started") and "#1" in t for t in texts(es, "net")))
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "line")
        self.assertEqual(stream_count(), n)              # the transcriber kept its stream

    def test_a_short_gap_on_the_line_stays_quiet_and_a_long_one_is_news(self):
        sid = create(mode="talk")
        ccid, _ = self.answered(sid)
        TELNYX.send_audio(ccid, self.FRAME)
        time.sleep(0.3)
        TELNYX.reconnect(ccid)
        TELNYX.send_audio(ccid, self.FRAME)
        es = self.back(sid, 1)
        self.assertFalse([t for t in texts(es, "event") if "dropped" in t])
        time.sleep(2.5)                                  # Telnyx sends audio all the time: this is a dead line
        TELNYX.reconnect(ccid)
        TELNYX.send_audio(ccid, self.FRAME)
        wait_entries(sid, lambda es: any("line's audio dropped for" in t and "was lost" in t
                                         for t in texts(es, "event")))

    def test_a_stream_that_closes_mid_call_keeps_the_audio_while_telnyx_reconnects(self):
        sid = create(mode="talk")
        ws = screen(sid, "watch")
        ccid, _ = self.answered(sid, ws)
        TELNYX.reconnect(ccid, close_old=True, delay=0.5)
        TELNYX.send_audio(ccid, self.FRAME)
        es = self.back(sid, 1)
        self.assertTrue(any("line stream #1 closed" in t for t in texts(es, "net")))
        self.assertFalse([t for t in texts(es, "event") if "moved" in t or "stream closed" in t])
        self.assertEqual(http("/status", id=sid)[1]["device"]["audio"], "line")
        ws.close()

    def test_speech_on_a_line_that_goes_silent_for_good_ends_interrupted_not_done(self):
        sid = create(mode="talk")
        ccid, _ = self.answered(sid)
        th, got = speak_in_background(sid, "one two three four five six")
        call = TELNYX.calls[ccid]
        end = time.time() + 10
        while time.time() < end and not any(m["event"] == "mark" for m in call["received"]):
            time.sleep(0.05)
        time.sleep(0.6)                                  # some marks have come back
        TELNYX.drop_stream(ccid, close=False)            # no marks, no close, no reconnect
        th.join(30)
        self.assertEqual(got["out"]["status"], "interrupted", got)
        self.assertIn("stopped playing Claude's voice", got["out"]["reason"])
        self.assertTrue(got["out"]["unspoken"], got)

    def test_a_stream_that_closes_and_never_comes_back_leaves_the_room_without_audio(self):
        sid = create(mode="talk")
        ccid, _ = self.answered(sid)
        TELNYX.drop_stream(ccid)
        wait_entries(sid, lambda es: any("hasn't reconnected it" in t for t in texts(es, "event")))
        dev = http("/status", id=sid)[1]["device"]
        self.assertEqual((dev["audio"], dev["no_audio_why"]), (None, "line dropped"))


class Isolation(unittest.TestCase):
    def setUp(self):
        FAKE.krisp.update(refuse_token=False, close_after=None, scale=None)

    def page_audio(self, sid):
        """A page holding the audio sends one recorder run, split anywhere; returns the transcriber stream."""
        n = stream_count()
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        for i in range(0, len(WEBM), 2400):
            ws.send(WEBM[i:i + 2400])
        return ws, wait_streams(n + 1)

    def heard(self, s, nbytes, timeout=8):
        end = time.time() + timeout
        while time.time() < end and sum(map(len, s["audio"])) < nbytes:
            time.sleep(0.1)
        return b"".join(s["audio"])

    def test_a_pages_audio_reaches_the_transcriber_through_krisp_as_pcm(self):
        k = len(FAKE.krisp["streams"])
        sid = create(mode="talk", isolate=True)
        ws, s = self.page_audio(sid)
        audio = self.heard(s, WEBM_PCM_BYTES)
        c = s["config"]
        self.assertEqual((c["audio_format"], c["sample_rate"], c["num_channels"]), ("pcm_s16le", 16000, 1))
        self.assertEqual(audio, bytes([fake_stt.CLEANED]) * WEBM_PCM_BYTES)
        krisp = FAKE.krisp["streams"][k]
        self.assertEqual(krisp["auth"], "api-key krisp-session")
        self.assertEqual((krisp["hello"]["model"], krisp["hello"]["sample_rate"]), ("VIVA-tel", 16000))
        self.assertEqual(set(krisp["frames"]), {960})          # 30 ms at 16 kHz
        self.assertEqual(FAKE.krisp["tokens"][-1], {"auth": "api-key krkey",
                                                    "body": {"usage_type": "viva", "expiration_ttl": 300}})
        ws.close()

    def test_when_krisp_drops_the_rest_is_transcribed_unfiltered(self):
        FAKE.krisp["close_after"] = 20
        sid = create(mode="talk", isolate=True)
        ws, s = self.page_audio(sid)
        audio = self.heard(s, WEBM_PCM_BYTES)
        self.assertEqual(len(audio), WEBM_PCM_BYTES)          # nothing lost at the switch
        self.assertEqual(audio[:20 * 960], bytes([fake_stt.CLEANED]) * 20 * 960)
        self.assertNotIn(bytes([fake_stt.CLEANED]) * 960, audio[20 * 960:])
        wait_entries(sid, lambda es: any("voice isolation off" in t and "1011" in t for t in texts(es, "event")))
        ws.close()

    def test_a_refused_token_leaves_the_audio_unfiltered_and_says_why(self):
        FAKE.krisp["refuse_token"] = True
        sid = create(mode="talk", isolate=True)
        ws, s = self.page_audio(sid)
        audio = self.heard(s, WEBM_PCM_BYTES)
        self.assertEqual(len(audio), WEBM_PCM_BYTES)
        self.assertNotIn(bytes([fake_stt.CLEANED]) * 960, audio)
        wait_entries(sid, lambda es: any("BALANCE_EXHAUSTED" in t for t in texts(es, "event")))
        ws.close()

    def test_the_phone_lines_audio_goes_through_krisp_too(self):
        sid = create(mode="talk", isolate=True)
        ccid, s = PhoneAudio.answered(self, sid)
        self.assertEqual((s["config"]["audio_format"], s["config"]["sample_rate"]), ("pcm_s16le", 16000))
        for _ in range(3):
            TELNYX.send_audio(ccid, b"\x01\x02" * 320)           # 20 ms frames, as Telnyx sends them
        self.assertEqual(self.heard(s, 1920), bytes([fake_stt.CLEANED]) * 1920)   # two of Krisp's 30 ms

    def test_a_turn_says_how_sure_soniox_was_and_how_far_isolation_turned_it_down(self):
        FAKE.krisp["scale"] = 0.01                                # Krisp takes it down 40 dB
        sid = create(mode="talk", isolate=True)
        ccid, s = PhoneAudio.answered(self, sid)
        loud = (1000).to_bytes(2, "little", signed=True) * 320   # 20 ms of a steady level
        for _ in range(15):
            TELNYX.send_audio(ccid, loud)
        self.heard(s, 9 * 960)
        s["inject"].append(FAKE.tokens([("Last", 0), ("call.", 0)], end=True))   # 0-180 ms
        for _ in range(3):                                         # enough for another 30 ms frame
            TELNYX.send_audio(ccid, loud)
        es = wait_entries(sid, lambda es: any(e["kind"] == "turn" for e in es))
        turn = next(e for e in es if e["kind"] == "turn")
        self.assertEqual((turn["text"], turn["conf"], turn["drop_db"]), ("Last call.", 0.9, 40))

    def test_louie_can_turn_isolation_off_mid_session_and_claude_hears_of_it(self):
        sid = create(mode="talk", isolate=True)
        ws, s = self.page_audio(sid)
        self.assertEqual(s["config"]["audio_format"], "pcm_s16le")
        self.assertTrue(recv_until(ws, lambda m: m.get("type") == "settings")["isolate"])
        ws.send(json.dumps({"type": "set", "isolate": False}))
        self.assertFalse(recv_until(ws, lambda m: m.get("type") == "settings")["isolate"])
        recv_until(ws, lambda m: m.get("type") == "restart")     # isolation is chosen per segment
        n = stream_count()
        ws.send(json.dumps({"type": "seg"}))
        ws.send(b"WEBM-HEADER")
        s2 = wait_streams(n + 1)
        self.assertEqual(s2["config"]["audio_format"], "auto")
        self.assertEqual(self.heard(s2, 11), b"WEBM-HEADER")
        wait_entries(sid, lambda es: any("Louie turned voice isolation off" in t for t in texts(es, "event")))
        self.assertFalse(http("/status", id=sid)[1]["isolate"])
        ws.close()

    def test_claude_can_switch_isolation_and_listen_sessions_cannot(self):
        sid = create(mode="talk")
        self.assertEqual(http("/set", "POST", {"isolate": True}, id=sid), (200, {"ok": True, "isolate": True}))
        self.assertTrue(http("/status", id=sid)[1]["isolate"])
        self.assertFalse(any("isolation" in t for t in texts(entries(sid), "event")))
        self.assertEqual(http("/set", "POST", {"isolate": False, "hold_s": 2}, id=sid),
                         (200, {"ok": True, "hold_s": 2, "isolate": False}))
        self.assertEqual(http("/set", "POST", {"isolate": True}, id=create())[0], 400)
        self.assertEqual(http("/set", "POST", {}, id=sid)[0], 400)

    def test_listen_sessions_cannot_isolate_and_talk_sessions_need_not(self):
        status, out = http("/session", "POST", {"label": "t", "mode": "listen", "isolate": True})
        self.assertEqual(status, 400, out)
        n = stream_count()
        sid = create(mode="talk")
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        ws.send(b"WEBM-HEADER")
        s = wait_streams(n + 1)
        self.assertEqual(self.heard(s, 11), b"WEBM-HEADER")
        self.assertEqual(s["config"]["audio_format"], "auto")
        ws.close()


class Pauses(unittest.TestCase):
    def test_talk_mode_hears_louies_pauses_without_isolation_and_the_webm_still_goes_through(self):
        n = stream_count()
        sid = create(mode="talk")
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        for i in range(0, len(SPEECH_PAUSE), 2400):
            ws.send(SPEECH_PAUSE[i:i + 2400])
        s = wait_streams(n + 1)
        self.assertEqual(b"".join(wait_audio(s, -(-len(SPEECH_PAUSE) // 2400))), SPEECH_PAUSE)
        self.assertEqual(s["config"]["audio_format"], "auto")
        self.assertGreaterEqual(http("/status", id=sid)[1]["device"]["quiet_s"], 2.5)   # its last 3 s are silence
        ws.close()

    def test_audio_that_wont_decode_only_costs_pause_detection(self):
        n = stream_count()
        sid = create(mode="talk")
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        ws.send(b"\x42\x86\xff")             # an element of unknown size: the demuxer gives up
        ws.send(b"chunk-1")
        s = wait_streams(n + 1)
        self.assertEqual(wait_audio(s, 2), [b"\x42\x86\xff", b"chunk-1"])
        es = wait_entries(sid, lambda es: texts(es, "net"))
        self.assertTrue(any("no pause detection" in t for t in texts(es, "net")), es)
        self.assertFalse(any("restarting the recorder" in t for t in texts(es, "event")), es)
        self.assertIsNone(http("/status", id=sid)[1]["device"]["quiet_s"])
        ws.close()


def word(text, s, dur=0.3):
    """A final Soniox token starting `s` seconds into its stream."""
    return {"text": text, "start_ms": round(s * 1000), "end_ms": round((s + dur) * 1000), "is_final": True,
            "confidence": 0.9}


class CatchUp(unittest.TestCase):
    def setUp(self):
        FAKE.asr.update(tokens=[], polls=2, fail=None)

    def tearDown(self):
        FAKE.on_close = []

    def drop_and_resend(self, sid, ws, sent, upto):
        """The page drops after `sent` chunks and resends through chunk `upto`; returns the new socket."""
        ws.close()
        time.sleep(0.5)
        ws = screen(sid, "phone", dev="p1", holding=True, rec="r1", n=upto, why="closed 1006")
        self.assertEqual(recv_until(ws, lambda m: m.get("type") == "resume")["have"], sent)
        ws.send(json.dumps({"type": "resumed"}))
        for c in CATCHUP_CHUNKS[sent:upto]:
            ws.send(c)
        return ws

    def turns(self, sid, n):
        es = wait_entries(sid, lambda es: len([e for e in es if e["kind"] == "turn"]) >= n, timeout=15)
        return [e["text"] for e in es if e["kind"] == "turn"]

    def test_a_backlog_ending_in_a_pause_is_batched_and_a_fresh_stream_takes_over(self):
        sid = create(mode="talk")
        ws, old = recording(sid)
        old["inject"].append({"tokens": [word("First", 0.5), word(" turn.", 1.0), word("<end>", 0)]})
        for c in CATCHUP_CHUNKS[:39]:                                  # 10 s
            ws.send(c)
        self.assertEqual(self.turns(sid, 1), ["First turn."])         # it ends 1.3 s in: the boundary
        old["inject"].append({"tokens": [word(" Second", 7.2)]})      # its turn is open at the drop
        ws.send(CATCHUP_CHUNKS[39])
        wait_audio(old, 40)
        n = stream_count()
        # The resend ends 1.35 s into the closing silence: the backlog is cut there.
        # Pieces of one word can be far apart ("Fo" ... "urth"): only a new word can start a turn.
        FAKE.asr["tokens"] = [word(" Second", 7.2 - 1.3), word(" turn.", 7.5 - 1.3), word(" Third", 15.7 - 1.3),
                              word(" turn.", 16.0 - 1.3), word(" Fo", 22.2 - 1.3), word("urth", 24.2 - 1.3),
                              word(" turn.", 24.5 - 1.3)]
        ws = self.drop_and_resend(sid, ws, 40, 125)
        new = wait_streams(n + 1)
        new["inject"].append({"tokens": [word(" Fifth.", 2.5), word("<end>", 0)]})   # past the overlap
        for c in CATCHUP_CHUNKS[125:]:
            ws.send(c)
        self.assertEqual(self.turns(sid, 5), ["First turn.", "Second turn.", "Third turn.", "Fourth turn.", "Fifth."])
        self.assertEqual(new["config"]["audio_format"], "pcm_s16le")
        job = list(FAKE.asr["jobs"].values())[-1]["request"]
        self.assertEqual((job["model"], job["context"]["text"]), ("stt-async-v5", "First turn."))
        clip_s = (len(list(FAKE.asr["files"].values())[-1]["bytes"]) - 44) / 32000
        self.assertTrue(29.5 < clip_s + 1.3 < 31.5, clip_s)              # from the boundary to mid-pause
        self.assertEqual(len(FAKE.asr["deleted"]), 2)
        es = entries(sid)
        self.assertTrue(any(re.match(r"caught up 2\d\.\ds of backlog by batch", t) for t in texts(es, "net")), es)
        self.assertEqual(old["closed"], None, "the old stream is dropped, not flushed")
        ws.close()

    def test_a_small_backlog_goes_to_the_same_stream(self):
        sid = create(mode="talk")
        ws, old = recording(sid)
        for c in CATCHUP_CHUNKS[:40]:
            ws.send(c)
        wait_audio(old, 40)
        n, jobs = stream_count(), len(FAKE.asr["jobs"])
        ws = self.drop_and_resend(sid, ws, 40, 46)                     # 1.5 s
        self.assertEqual(wait_audio(old, 46), CATCHUP_CHUNKS[:46])
        self.assertEqual((stream_count(), len(FAKE.asr["jobs"])), (n, jobs))
        ws.close()

    def test_no_pause_in_ten_seconds_cuts_mid_speech_and_the_overlap_is_merged_where_both_agree(self):
        sid = create(mode="talk")
        ws, old = recording(sid)
        for c in CATCHUP_CHUNKS[:24]:                                  # 6 s
            ws.send(c)
        wait_audio(old, 24)
        n = stream_count()
        # A 10 s backlog that ends mid-speech: the relay waits for a pause, none comes, and it cuts at 26 s.
        FAKE.asr["tokens"] = [word("One", 1.0), word(" two", 1.4), word(" six", 24.5), word(" seven", 25.1),
                              word(" ate", 25.6)]                      # its last word, cut short, is wrong
        ws = self.drop_and_resend(sid, ws, 24, 64)
        for c in CATCHUP_CHUNKS[64:100]:                               # live, to 25 s: no cut yet
            ws.send(c)
        time.sleep(1)
        self.assertEqual(stream_count(), n)
        for c in CATCHUP_CHUNKS[100:106]:
            ws.send(c)
        new = wait_streams(n + 1)                                      # fed from 23 s
        # Its words before the split are still being recognised when its later ones pass it.
        new["inject"].append({"tokens": [{**word(" six", 1.5), "is_final": False}, {**word(" seven", 2.1), "is_final": False}],
                              "final_audio_proc_ms": 1000})
        new["inject"].append({"tokens": [word(" six", 1.5), word(" seven", 2.1), word(" eight", 2.6), word("<end>", 0)],
                              "final_audio_proc_ms": 3100})
        for c in CATCHUP_CHUNKS[106:]:
            ws.send(c)
        # The batch and the fresh stream number speakers apart, so the sentence
        # splits where one hands over to the other, and the first piece shows it was cut.
        joined = self.turns(sid, 3)
        self.assertEqual(" ".join(joined[1:]), "six seven eight")
        es = [e for e in entries(sid) if e["kind"] == "turn"]
        self.assertEqual([e.get("end") for e in es], [None, "part", None])
        self.assertEqual(es[0]["part"], es[1]["part"])                   # both the batch's
        self.assertEqual(es[2]["part"], es[1]["part"] + 1)               # the fresh stream's
        job = list(FAKE.asr["jobs"].values())[-1]["request"]
        self.assertTrue(job["enable_speaker_diarization"])
        clip_s = (len(list(FAKE.asr["files"].values())[-1]["bytes"]) - 44) / 32000
        self.assertTrue(25.5 < clip_s < 26.5, clip_s)                  # the cap, 10 s after the resend
        ws.close()

    def test_when_the_batch_fails_twice_a_stream_of_its_own_transcribes_the_backlog(self):
        FAKE.asr["fail"] = "boom"
        sid = create(mode="talk")
        ws, old = recording(sid)
        for c in CATCHUP_CHUNKS[:40]:
            ws.send(c)
        wait_audio(old, 40)
        n = stream_count()
        FAKE.on_close = [{"tokens": [word(" Recovered.", 3.0)]}]       # the replay's, once it has the clip
        ws = self.drop_and_resend(sid, ws, 40, 125)
        live = wait_streams(n + 1)
        live["inject"].append({"tokens": [word(" Live.", 2.5), word("<end>", 0)]})
        wait_streams(n + 2)
        for c in CATCHUP_CHUNKS[125:]:
            ws.send(c)
        self.assertEqual(self.turns(sid, 2), ["Recovered.", "Live."])
        es = entries(sid)
        self.assertTrue(any("by a slower stream" in t and "boom" in t for t in texts(es, "net")), es)
        ws.close()

    def test_a_new_recorder_run_mid_catch_up_batches_what_was_resent_before_its_turns(self):
        sid = create(mode="talk")
        ws, old = recording(sid)
        for c in CATCHUP_CHUNKS[:24]:
            ws.send(c)
        wait_audio(old, 24)
        n = stream_count()
        FAKE.asr["tokens"] = [word("Before", 1.0)]
        ws = self.drop_and_resend(sid, ws, 24, 64)                     # waiting for a pause
        ws.send(json.dumps({"type": "seg", "rec": "r2"}))              # isolation toggled, say
        fresh = wait_streams(n + 1)
        fresh["inject"].append({"tokens": [word("After.", 0.5), word("<end>", 0)]})
        for c in CATCHUP_CHUNKS[:4]:
            ws.send(c)
        self.assertEqual(self.turns(sid, 2), ["Before", "After."])
        ws.close()


class Archive(unittest.TestCase):
    def test_batch_gets_each_segment_whole_then_deletes_audio(self):
        before = len(FAKE.batches)
        sid = create(archive=True, keyterms=["Wooga"])
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        chunks = [bytes([65 + i]) * 1000 for i in range(5)]
        for c in chunks:
            ws.send(c)
        time.sleep(1)
        http("/stop", "POST", {}, id=sid)
        status, out = http("/transcript", id=sid, batch=1, timeout=120)
        self.assertEqual(status, 200, out)
        self.assertEqual(len(FAKE.batches), before + 1)
        self.assertEqual(FAKE.batches[-1]["body"], b"".join(chunks))
        self.assertIn("keyterm=Wooga", FAKE.batches[-1]["query"])
        self.assertTrue(out["audio_deleted"])
        self.assertIn("[SPEAKER_0] 00:00\nHello there.", out["transcript"])
        self.assertIn("[SPEAKER_1] 00:02\nHi.", out["transcript"])
        # Cached: a second call must not spend another batch request.
        self.assertEqual(http("/transcript", id=sid, batch=1)[1]["transcript"], out["transcript"])
        self.assertEqual(len(FAKE.batches), before + 1)

    def test_saved_audio_downloads_whole_while_live_and_is_gone_after_batch(self):
        sid = create(archive=True)
        ws = device(sid)
        ws.send(json.dumps({"type": "seg"}))
        first = [b"H" * 70_000, b"I" * 70_000]   # crosses a row boundary
        for c in first:
            ws.send(c)
        time.sleep(1)
        got = urllib.request.urlopen(f"{BASE}/audio?token={CLI}&id={sid}&seg=0", timeout=30).read()
        self.assertEqual(got, b"".join(first))
        ws.send(b"J" * 1000)                      # keeps appending after a mid-session flush
        time.sleep(1)
        http("/stop", "POST", {}, id=sid)
        got = urllib.request.urlopen(f"{BASE}/audio?token={CLI}&id={sid}&seg=0", timeout=30).read()
        self.assertEqual(got, b"".join(first) + b"J" * 1000)
        self.assertEqual(http("/transcript", id=sid, batch=1, timeout=120)[0], 200)
        status, out = http("/audio", id=sid, seg=0)
        self.assertEqual(status, 404)
        self.assertIn("deleted by the batch pass", out["error"])

    def test_batch_without_archive_says_why(self):
        sid = create()
        status, out = http("/transcript", id=sid, batch=1)
        self.assertEqual(status, 400)
        self.assertIn("--archive", out["error"])


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
