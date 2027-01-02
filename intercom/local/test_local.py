#!/usr/bin/env python3
"""Tests for the local server, driven through the real `intercom` CLI.

    python test_local.py            # fake engines: the CLI contract, fast
    python test_local.py --real     # also the real models on recorded speech (needs fetch_models.py)

A fake page stands in for the browser: it streams audio over the page socket and
"plays" Claude's voice by the clock, reporting progress as the page does.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import numpy as np
from aiohttp import ClientSession, WSMsgType, web

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import server as srv  # noqa: E402

CLI = os.path.join(os.path.dirname(HERE), "bin", "intercom.py")
RATE = 16000
REAL = "--real" in sys.argv
if REAL:
    sys.argv.remove("--real")


# --- fakes -------------------------------------------------------------------

def tone(seconds, freq=220.0):
    t = np.arange(int(seconds * RATE)) / RATE
    return (0.3 * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def silence(seconds):
    return np.zeros(int(seconds * RATE), np.float32)


class FakeVad:
    """Any sound is voice; 6 chunks (0.2 s) of it start a run, 6 without end it, as with the real one."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.on, self.against = False, 0

    def speaking(self, chunk):
        self.against = self.against + 1 if (np.abs(chunk).mean() > 0.01) != self.on else 0
        if self.against == 6:
            self.on, self.against = not self.on, 0
        return self.on


class FakeTurnEnd:
    def prob(self, audio):
        return 1.0


class FakeStt:
    """One word per 0.25 s of unbroken tone: enough to count words for barge-in. A shorter burst is noise."""

    def __init__(self):
        self.calls = []         # (seconds of tone, keyterms)

    def transcribe(self, audio, keyterms=()):
        self.calls.append(((np.abs(audio) > 0.01).sum() / RATE, list(keyterms)))
        frame = RATE // 100
        voiced = np.abs(audio[:len(audio) // frame * frame]).reshape(-1, frame).max(axis=1) > 0.01
        edges = np.flatnonzero(np.diff(np.concatenate([[0], voiced, [0]])))
        runs = [(a / 100, b / 100) for a, b in zip(edges[::2], edges[1::2]) if b - a > 25]     # 0.24 s can touch 25
        text = " ".join("hello" for a, b in runs for _ in range(int((b - a) / 0.25)))
        return text, 0.9, [t for run in runs for t in run] or None


class FakeTts:
    rate, size, voice, speed = 24000, "nano", "ann", 1.2

    def sizes(self):
        return ["nano", "turbo"]

    def voices(self):
        return ["ann", "bob", "broken"]

    def use(self, size, voice):
        if voice == "broken":
            raise ValueError("too short")
        self.size, self.voice = size, voice

    gate = None         # an Event a sentence's second half waits for

    def split(self, text):
        return srv.engines.sentences(text)

    def stream(self, sentence):
        half = np.full(int(0.1 * self.rate * len(sentence.split())), 0.1, np.float32)
        yield half
        if self.gate:
            self.gate.wait(10)
        yield half


class FakePage:
    """The browser page: takes the audio, streams mic audio, plays voice by the clock."""

    def __init__(self, url, key, speed=1.0):
        self.url, self.key, self.speed = url, key, speed
        self.takes = {}
        self.msgs = []
        self.early_ends = 0     # takes whose end came before any of their audio

    async def connect(self):
        """Opens the page: it shows the list of rooms."""
        self.http = ClientSession()
        self.ws = None
        self.reporter = asyncio.ensure_future(self.report())
        await self.rooms()

    async def rooms(self):
        async with self.http.get(f"{self.url}/armed?k={self.key}") as r:
            return {s["id"]: s for s in (await r.json())["sessions"]}

    async def join(self, sid, holding=False, **hello):
        old, self.ws = self.ws, await self.http.ws_connect(
            f"{self.url}/device?k={self.key}&id={sid}", compress=15)        # as Chrome asks
        if old:
            await old.close()
        self.reader = asyncio.ensure_future(self.read(self.ws))
        await self.send({"type": "hello", "ui": "phone", "dev": "fake", "holding": holding, **hello})

    async def read(self, ws):
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                sid, offset = np.frombuffer(msg.data[:8], "<u4")
                take = self.takes.get(int(sid))
                if take is not None:
                    if take["t0"] is None:
                        take["t0"] = time.monotonic()
                    take["got"] = max(take["got"], int(offset) + (len(msg.data) - 8) // 2)
            elif msg.type == WSMsgType.TEXT:
                m = json.loads(msg.data)
                self.msgs.append(m)
                if m["type"] == "tts_start":
                    self.takes[m["sid"]] = {"rate": m["rate"], "got": 0, "t0": None, "end": False}
                elif m["type"] == "tts_end" and m["sid"] in self.takes:
                    self.takes[m["sid"]]["end"] = True
                    self.early_ends += not self.takes[m["sid"]]["got"]
                elif m["type"] == "tts_stop":
                    self.takes.pop(m["sid"], None)

    def pos(self, take):
        if take["t0"] is None:
            return 0
        return min(take["got"], int((time.monotonic() - take["t0"]) * take["rate"] * self.speed))

    async def report(self):
        while True:
            await asyncio.sleep(0.1)
            for sid, take in list(self.takes.items()):
                pos = self.pos(take)
                ended = take["end"] and pos >= take["got"]
                await self.ws.send_str(json.dumps({"type": "played", "sid": sid, "pos": pos, "ended": ended}))
                if ended:
                    self.takes.pop(sid, None)

    async def send(self, m):
        await self.ws.send_str(json.dumps(m))

    async def enter(self, sid):
        """A tap on another room while talking."""
        await self.leave()
        await self.join(sid)
        await self.send({"type": "take"})

    async def leave(self):
        await self.send({"type": "leave"})

    async def to_list(self):
        await self.leave()
        await self.ws.close()
        await self.rooms()

    async def stream(self, audio, speed=1.0):
        """Mic audio at real time (or faster), 512 samples a frame, as the page sends it."""
        for i in range(0, len(audio), 512):
            pcm = (np.clip(audio[i:i + 512], -1, 1) * 32767).astype("<i2").tobytes()
            await self.ws.send_bytes(pcm)
            await asyncio.sleep(512 / RATE / speed)

    async def close(self):
        self.reporter.cancel()
        if self.ws:
            self.reader.cancel()
            await self.ws.close()
        await self.http.post(f"{self.url}/gone?k={self.key}")
        await self.http.close()


# --- harness -----------------------------------------------------------------

class Harness:
    """The server and the fake page on one event loop in a thread; the CLI as a subprocess."""

    def __init__(self, models):
        self.tmp = srv.STATE = tempfile.mkdtemp()
        self.tokens = {"cli_token": "cli-test", "device_token": "dev-test"}
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.server = srv.Server(models, self.tokens)
        self.port = self.call(self._start())
        self.url = f"http://127.0.0.1:{self.port}"
        self.config = os.path.join(self.tmp, "config.json")
        with open(self.config, "w") as fh:
            json.dump({"worker_url": self.url, "cli_token": self.tokens["cli_token"]}, fh)

    async def _start(self):
        self.runner = web.AppRunner(self.server.app())
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return site._server.sockets[0].getsockname()[1]

    def call(self, coro, timeout=120):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def spawn(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def cli(self, *args, stdin=None, timeout=120, claude="one"):
        env = {**os.environ, "INTERCOM_CONFIG": self.config, "INTERCOM_STATE": self.tmp,
               "CLAUDE_CODE_SESSION_ID": claude}
        p = subprocess.run([sys.executable, CLI, *args], input=stdin, capture_output=True, text=True,
                           env=env, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    def cli_json(self, *args, stdin=None, claude="one"):
        code, out, err = self.cli(*args, stdin=stdin, claude=claude)
        assert code == 0, f"intercom {' '.join(args)} failed: {err or out}"
        return json.loads(out)

    def page(self, speed=1.0):
        p = FakePage(self.url, self.tokens["device_token"], speed)
        self.call(p.connect())
        return p

    def wait_for(self, pred, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.call(asyncio.sleep(0, pred())):
                return True
            time.sleep(0.1)
        return False

    def entries(self, kind=None):
        r = self.server.room
        return [e for e in (r.entries if r else []) if kind is None or e["kind"] == kind]


class Contract(unittest.TestCase):
    """The CLI against the local server with fake engines: the relay's contract, talk mode."""

    @classmethod
    def setUpClass(cls):
        cls.h = Harness((FakeVad(), FakeTurnEnd(), FakeStt(), FakeTts(), None))

    def setUp(self):
        self.h.cli("stop") if self.h.server.room and self.h.server.room.state == "live" else None
        self.h.server.final = None

    def final(self, answer, takes=0.0):
        """A final transcriber that answers with `answer(seconds of tone)`, after `takes` seconds.

        Returns its passes: [seconds of audio, when it began, when it ended, whether it was stopped].
        """
        passes = []

        class Final:
            def transcribe(self, audio, stopped):
                p = [len(audio) / RATE, time.monotonic(), None, False]
                passes.append(p)
                while time.monotonic() < p[1] + takes and not p[3]:
                    time.sleep(.02)
                    p[3] = stopped()
                p[2] = time.monotonic()
                return None if p[3] else answer((np.abs(audio) > 0.01).sum() / RATE)
        self.h.server.final = Final()
        return passes

    def start_live(self, **kw):
        sid = self.h.cli_json("start", "--mode", "talk", "--force", *kw.get("args", []))["id"]
        page = self.h.page(kw.get("speed", 4.0))
        self.h.call(page.join(sid))
        self.h.call(page.send({"type": "take"}))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.rooms[sid].state == "live"))
        return sid, page

    def say(self, page, seconds=1.0, then=1.0):
        self.h.call(page.stream(np.concatenate([tone(seconds), silence(then)]), speed=4))

    def test_health_and_refusals(self):
        code, out, err = self.h.cli("health")
        self.assertEqual(code, 0, err)
        code, _, err = self.h.cli("start", "--mode", "listen", "--force")
        self.assertNotEqual(code, 0)
        self.assertIn("talk sessions only", err)

    def test_start_status_armed(self):
        sid = self.h.cli_json("start", "--mode", "talk", "--force", "--label", "test")["id"]
        st = self.h.cli_json("status")
        self.assertEqual((st["mode"], st["state"], st["id"]), ("talk", "armed", sid))

    def test_turn_reaches_watch_and_follow(self):
        sid, page = self.start_live()
        self.say(page, 1.0, 1.0)
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        w = self.h.cli_json("watch", "--interval", "0", "--budget", "5")
        self.assertTrue(any("S1 c.90] hello" in line for line in w["new"]), w)
        self.assertEqual(w["device"], "local streaming")
        self.h.cli("stop")
        code, out, _ = self.h.cli("follow", timeout=30)
        self.assertRegex(out, r"\d+ \[\d\d:\d\d S1 c\.90\] hello")
        self.assertIn("session ended: stopped by Claude", out)
        self.h.call(page.close())

    def test_speak_done_and_said(self):
        sid, page = self.start_live()
        last = self.h.server.room.seq
        out = self.h.cli_json("speak", "--since", str(last), stdin="One two three. Four five.")
        self.assertEqual(out["status"], "done", out)
        said = self.h.entries("said")
        self.assertEqual(said[-1]["text"], "One two three. Four five.")
        self.h.call(page.close())

    def test_speak_refused_on_newer_turn(self):
        sid, page = self.start_live()
        self.say(page)
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        out = self.h.cli_json("speak", "--since", "0", stdin="Hello there.")
        self.assertEqual(out["status"], "not_spoken")
        self.assertEqual(out["turns"][0]["text"].split()[0], "hello")
        self.h.call(page.close())

    def test_speak_refused_while_talking(self):
        sid, page = self.start_live()
        talking = self.h.spawn(page.stream(tone(3)))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.room.tail()))
        out = self.h.cli_json("speak", "--since", str(self.h.server.room.seq), stdin="Hello there.")
        self.assertEqual((out["status"], out["reason"]), ("not_spoken", "Louie is talking"))
        talking.result(10)
        self.h.call(page.close())

    def test_barge_in_stops_claude(self):
        sid, page = self.start_live(speed=1.0)
        last = self.h.server.room.seq
        text = " ".join(f"word{i}." for i in range(40))   # ~8 s of fake voice
        speaking = self.h.spawn(asyncio.to_thread(self.h.cli_json, "speak", "--since", str(last), stdin=text))
        self.assertTrue(self.h.wait_for(lambda: page.takes and any(t["got"] for t in page.takes.values())))
        time.sleep(1.0)
        self.h.call(page.stream(np.concatenate([tone(1.5), silence(1)])))
        out = speaking.result(60)
        self.assertEqual((out["status"], out["reason"]), ("interrupted", "Louie spoke"), out)
        self.assertTrue(out["spoken"] and out["unspoken"])
        self.h.call(page.close())

    def test_paragraphs_reach_the_page(self):
        """From the command's stdin, where a paragraph may be wrapped, to what the page draws."""
        _, page = self.start_live()
        text = "One two three.\n\nFour five."
        out = self.h.cli_json("speak", "--since", str(self.h.server.room.seq), stdin="One two\nthree.\n \nFour five.\n")
        self.assertEqual(out["status"], "done", out)
        self.assertEqual([m["text"] for m in page.msgs if m["type"] == "line"], [text])
        self.assertEqual(self.h.entries("said")[-1]["text"], text)
        self.assertIn("said: One two three. Four five.", self.h.cli("transcript")[1])
        self.h.call(page.close())

    def test_a_cut_line_keeps_its_paragraphs(self):
        async def speech():
            return srv.Speech(None, 1, "One two.\n\nThree four.", True, 1000, 1)

        sp = asyncio.run(speech())
        sp.words = [(w, i * 100, i * 100 + 100) for i, (w, _, _) in enumerate(sp.words)]
        sp.heard = 300
        self.assertEqual(sp.split(), ("One two.\n\nThree", "four."))
        sp.heard = 0
        self.assertEqual(sp.split(), ("", "One two.\n\nThree four."))
        sp.heard = 400
        self.assertEqual(sp.split(), ("One two.\n\nThree four.", ""))

    def test_skipping_a_line_he_has_read_is_done_not_cut_off(self):
        sid, page = self.start_live(speed=1.0)
        text = " ".join(f"word{i}." for i in range(40))   # ~8 s of fake voice
        speaking = self.h.spawn(asyncio.to_thread(self.h.cli_json, "speak", "--since",
                                                  str(self.h.server.room.seq), stdin=text))
        self.assertTrue(self.h.wait_for(lambda: page.takes and any(t["got"] for t in page.takes.values())))
        t0 = time.monotonic()
        self.h.call(page.send({"type": "skip"}))
        out = speaking.result(60)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(out["status"], "done", out)
        self.assertIn("read the rest", out["skipped"])
        said = self.h.entries("said")[-1]
        self.assertEqual((said["text"], said["interrupted"]), (text, False))
        self.h.call(page.close())

    def test_a_word_or_two_only_stops_claude_if_it_says_so(self):
        """A noise can come out as "Okay."; "Stop." is always meant."""
        old = self.h.server.stt.transcribe
        try:
            for said, status in (("Okay.", "done"), ("Mm-mm-mm.", "done"), ("Stop.", "interrupted")):
                _, page = self.start_live(speed=1.0)
                self.h.server.stt.transcribe = lambda *_: (said, 0.7, (0.0, 0.1))
                speaking = self.h.spawn(asyncio.to_thread(
                    self.h.cli_json, "speak", "--since", str(self.h.server.room.seq),
                    stdin=" ".join(f"word{i}." for i in range(12))))
                self.assertTrue(self.h.wait_for(lambda: any(t["got"] for t in page.takes.values())))
                self.h.call(page.stream(np.concatenate([tone(0.3), silence(1)])))
                self.assertEqual(speaking.result(30)["status"], status, said)
                self.assertEqual([e["text"] for e in self.h.entries("turn")],
                                 [said] if status == "interrupted" else [])
                self.assertEqual(any(said in e["text"] for e in self.h.entries("net")), status == "done")
                self.h.call(page.close())
        finally:
            self.h.server.stt.transcribe = old

    def test_voice_without_words_resumes(self):
        sid, page = self.start_live(speed=1.0)
        old = self.h.server.stt.transcribe
        self.h.server.stt.transcribe = lambda *_: ("", None, None)   # a cough: voice, no words
        try:
            text = " ".join(f"word{i}." for i in range(25))
            speaking = self.h.spawn(asyncio.to_thread(self.h.cli_json, "speak", "--since",
                                                      str(self.h.server.room.seq), stdin=text))
            self.assertTrue(self.h.wait_for(lambda: page.takes and any(t["got"] for t in page.takes.values())))
            time.sleep(1.0)
            self.h.call(page.stream(np.concatenate([tone(0.8), silence(3)])))
            out = speaking.result(60)
        finally:
            self.h.server.stt.transcribe = old
        self.assertEqual(out["status"], "done", out)
        self.assertTrue(any("then no words came: resumed" in e["text"] for e in self.h.entries("net")))
        self.h.call(page.close())

    def test_a_sentence_plays_while_it_is_being_made(self):
        """...and stopping there reports every word not said, of sentences not made yet too."""
        sid, page = self.start_live()
        tts = self.h.server.tts
        tts.gate = threading.Event()
        try:
            speaking = self.h.spawn(asyncio.to_thread(
                self.h.cli_json, "speak", "--since", str(self.h.server.room.seq),
                stdin="The quick brown fox jumps over the lazy dog. Then it sleeps."))
            self.assertTrue(self.h.wait_for(lambda: any(t["got"] for t in page.takes.values())))
            time.sleep(0.5)
            self.h.call(page.send({"type": "leave"}))
            out = speaking.result(20)
        finally:
            tts.gate.set()
            tts.gate = None
        self.assertEqual(out["status"], "interrupted", out)
        self.assertTrue(out["spoken"].startswith("The quick"), out)
        text = "The quick brown fox jumps over the lazy dog. Then it sleeps."
        self.assertEqual(f"{out['spoken']} {out['unspoken']}", text)
        # The page had all of it from the start, then how many words had been reached.
        shown = [m for m in page.msgs if m["type"] in ("line", "begun")]
        self.assertEqual(shown[0]["text"], text)
        begun = [m["words"] for m in shown[1:]]
        self.assertEqual(begun, sorted(begun))
        self.assertGreaterEqual(begun[-1], len(out["spoken"].split()))
        self.assertLess(begun[-1], len(text.split()))
        self.assertEqual(self.h.entries("said")[-1]["unspoken"], out["unspoken"])
        self.h.call(page.close())

    def test_the_end_marker_never_overtakes_the_audio(self):
        """aiohttp compresses big messages in a task of their own, and on Python 3.11 smaller ones got ahead."""
        sid, page = self.start_live()
        out = self.h.cli_json("speak", "--since", str(self.h.server.room.seq),
                              stdin="The quick brown fox jumps over the lazy dog.")
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(page.early_ends, 0)
        self.h.call(page.close())

    def test_a_page_that_stops_playing_ends_the_line(self):
        sid, page = self.start_live()
        page.pos = lambda take: 0           # its speaker's clock never moves
        old, srv.PLAY_STUCK_S = srv.PLAY_STUCK_S, 1
        try:
            out = self.h.cli_json("speak", "--since", str(self.h.server.room.seq), stdin="Hello there.")
        finally:
            srv.PLAY_STUCK_S = old
        self.assertEqual((out["status"], out["unspoken"]), ("interrupted", "Hello there."), out)
        self.assertIn("stopped playing", out["reason"])
        self.h.call(page.close())

    def test_a_message_nobody_came_back_for(self):
        sid, page = self.start_live()
        self.h.call(page.send({"type": "leave"}))
        self.assertTrue(self.h.wait_for(lambda: not self.h.server.room.audio_on))
        out = self.h.cli_json("speak", "--since", str(self.h.server.room.seq), stdin="Hello.")
        self.assertEqual(out["status"], "queued", out)
        self.assertIn("LEFT AUDIO", self.h.cli_json("watch", "--interval", "0", "--budget", "1")["device"])
        self.h.cli("stop")
        told = [e["text"] for e in self.h.entries("event") if "your waiting message: " in e["text"]]
        self.assertEqual(len(told), 1)
        self.assertIn('"status": "not_delivered"', told[0])
        self.assertIn('"unspoken": "Hello."', told[0])
        self.h.call(page.close())

    def test_hold_bounds_and_effect(self):
        sid, page = self.start_live()
        self.assertEqual(self.h.cli_json("set", "--hold", "2")["hold_s"], 2)
        code, _, err = self.h.cli("set", "--hold", "11")
        self.assertNotEqual(code, 0)
        self.assertIn("0-10s", err)
        # Two bursts 1 s apart: one turn while the wait is 2 s.
        self.say(page, 0.5, 1.0)
        self.say(page, 0.5, 3.0)
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        time.sleep(0.5)
        self.assertEqual(len(self.h.entries("turn")), 1)
        self.h.call(page.close())

    def test_rid_retry_speaks_once(self):
        sid, page = self.start_live()
        body = {"text": "Just once.", "rid": "abcdef0123456789", "since": self.h.server.room.seq}

        async def post():
            async with ClientSession() as s:
                async with s.post(f"{self.h.url}/speak", params={"token": "cli-test", "id": sid},
                                  json=body) as resp:
                    return json.loads(await resp.text())
        a, b = self.h.spawn(post()), self.h.spawn(post())
        self.assertEqual(a.result(30), b.result(30))
        self.assertEqual(len(self.h.entries("said")), 1)
        self.h.call(page.close())

    def test_page_drop_pauses_then_resumes(self):
        sid, page = self.start_live(speed=1.0)
        text = " ".join(f"word{i}." for i in range(20))
        speaking = self.h.spawn(asyncio.to_thread(self.h.cli_json, "speak", "--since",
                                                  str(self.h.server.room.seq), stdin=text))
        self.assertTrue(self.h.wait_for(lambda: page.takes and any(t["got"] for t in page.takes.values())))
        time.sleep(1.0)
        self.h.call(page.close())
        time.sleep(1.0)
        page2 = self.h.page(4.0)
        self.h.call(page2.join(sid, holding=True))      # as a reconnecting page says it had the audio
        out = speaking.result(60)
        self.assertEqual(out["status"], "done", out)
        self.assertGreater(out.get("paused_s", 0), 0.5)
        self.h.call(page2.close())

    def test_a_turn_with_pauses_is_transcribed_as_one_clip(self):
        """...though the end-of-turn model calls every pause the end, as the fake one does."""
        _, page = self.start_live(args=["--hold", "1"])
        calls = self.h.server.stt.calls
        calls.clear()
        self.h.call(page.stream(np.concatenate([tone(1), silence(.6), tone(1), silence(.6), tone(1), silence(3)]), speed=1))
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        self.assertAlmostEqual(calls[-1][0], 3, delta=.1)
        self.assertEqual([e["text"] for e in self.h.entries("turn")], [" ".join(["hello"] * 12)])
        self.say(page)                                          # the next turn has none of it
        self.assertTrue(self.h.wait_for(lambda: len(self.h.entries("turn")) == 2))
        self.assertAlmostEqual(calls[-1][0], 1, delta=.1)
        self.h.call(page.close())

    def test_a_slow_transcription_does_not_end_the_turn_while_he_talks(self):
        """The live text of his next words waits behind it, and is then seconds old."""
        _, page = self.start_live(args=["--hold", "1"])
        stt = self.h.server.stt
        old = stt.transcribe

        def slow_when_whole(audio, keyterms=()):
            text, conf, times = old(audio, keyterms)
            time.sleep(3 if len(times or ()) == 4 and len(audio) < 5 * RATE else 0)
            return text, conf, times
        stt.transcribe = slow_when_whole
        try:
            self.h.call(page.stream(np.concatenate([tone(1), silence(.6), tone(1), silence(.6), tone(6), silence(3)]),
                                    speed=1))
            self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        finally:
            stt.transcribe = old
        time.sleep(1)
        self.assertEqual(len(self.h.entries("turn")), 1)
        self.assertGreaterEqual(len(self.h.entries("turn")[0]["text"].split()), 31)
        self.h.call(page.close())

    def test_slow_transcription_delays_turns_but_never_joins_them(self):
        """He talks on before each one's text is ready; Claude may not speak until it has them all."""
        _, page = self.start_live()
        stt = self.h.server.stt
        old = stt.transcribe

        def slow(audio, keyterms=()):
            time.sleep(1.5)
            return old(audio, keyterms)
        stt.transcribe = slow
        try:
            self.h.call(page.stream(np.concatenate([tone(.5), silence(1.2), tone(.75), silence(1.2), tone(1),
                                                    silence(1.2)]), speed=1))
            self.assertLess(len(self.h.entries("turn")), 3)
            self.assertTrue(self.h.server.room.turn_open())
            self.assertTrue(self.h.wait_for(lambda: len(self.h.entries("turn")) == 3))
        finally:
            stt.transcribe = old
        self.assertEqual([len(e["text"].split()) for e in self.h.entries("turn")], [2, 3, 4])
        self.assertFalse(self.h.server.room.turn_open())
        self.h.call(page.close())

    def test_a_short_pause_taken_for_the_end_does_not_split_the_turn(self):
        _, page = self.start_live()
        self.h.call(page.stream(np.concatenate([tone(.5), silence(.5), tone(.5), silence(1.5)]), speed=1))
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        self.assertEqual([e["text"] for e in self.h.entries("turn")], [" ".join(["hello"] * 4)])
        self.h.call(page.close())

    def test_the_final_transcriber_writes_the_turn_from_all_of_it(self):
        self.final(lambda s: f"the final text of {s:.0f} seconds of tone")
        _, page = self.start_live()
        self.h.call(page.stream(np.concatenate([tone(1), silence(.5), tone(1), silence(1.5)]), speed=1))
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        turn, = self.h.entries("turn")
        self.assertEqual(turn["text"], "the final text of 2 seconds of tone")
        self.assertNotIn("conf", turn)
        self.assertEqual(self.h.entries("net"), [])
        self.h.call(page.close())

    def test_the_final_transcriber_never_gets_a_long_silence(self):
        passes = self.final(lambda s: "some final text here")
        turn_end = self.h.server.turn_end
        old, turn_end.prob = turn_end.prob, lambda audio: 0.0       # so that 3 s of silence ends the turn
        try:
            _, page = self.start_live()
            self.h.call(page.stream(np.concatenate([tone(1), silence(4)]), speed=1))
            self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        finally:
            turn_end.prob = old
        self.assertAlmostEqual(passes[-1][0], 1 + srv.FINAL_TAIL_S, delta=.1)
        self.assertLess(max(p[0] for p in passes), 2)
        self.h.call(page.close())

    def test_a_final_transcriber_that_fails_or_hears_nothing_leaves_the_live_text(self):
        def fails(_):
            raise ValueError("out of memory")
        for answer, failed in ((lambda s: "", False), (fails, True)):
            self.final(answer)
            _, page = self.start_live()
            self.say(page)
            self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
            turn, = self.h.entries("turn")
            self.assertEqual((turn["text"], turn["conf"]), ("hello hello hello hello", .9))
            self.assertEqual(any("out of memory" in e["text"] for e in self.h.entries("event")), failed)
            self.h.call(page.close())

    def test_a_final_text_that_is_much_shorter_is_flagged(self):
        self.final(lambda s: "hello")
        _, page = self.start_live()
        self.say(page)
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("net")))
        self.assertEqual(self.h.entries("turn")[0]["text"], "hello")
        self.assertIn('"hello hello hello hello"', self.h.entries("net")[0]["text"])
        self.h.call(page.close())

    def test_a_word_only_the_final_transcriber_hears(self):
        """Parakeet drops a lone word it is unsure of. This one even stops Claude."""
        stt = self.h.server.stt
        old, stt.transcribe = stt.transcribe, lambda *_: ("", None, None)
        try:
            self.final(lambda s: "Stop.")
            _, page = self.start_live(speed=1.0)
            speaking = self.h.spawn(asyncio.to_thread(
                self.h.cli_json, "speak", "--since", str(self.h.server.room.seq),
                stdin=" ".join(f"word{i}." for i in range(30))))
            self.assertTrue(self.h.wait_for(lambda: any(t["got"] for t in page.takes.values())))
            t0 = self.h.server.room.elapsed()
            self.h.call(page.stream(np.concatenate([tone(.4), silence(1)])))
            self.assertEqual(speaking.result(30)["status"], "interrupted")
        finally:
            stt.transcribe = old
        turn, = self.h.entries("turn")
        self.assertEqual(turn["text"], "Stop.")
        self.assertAlmostEqual(turn["t"], t0, delta=1.5)
        self.h.call(page.close())

    def test_the_page_shows_what_the_final_transcriber_hears_so_far(self):
        """...one pass at a time, and never Parakeet's text."""
        passes = self.final(lambda s: f"draft of {s:.1f} seconds in all now", takes=.7)
        _, page = self.start_live()
        self.h.call(page.stream(np.concatenate([tone(4), silence(1.5)]), speed=1))
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        shown = [m["text"] for m in page.msgs if m["type"] == "tail" and m["text"]]
        self.assertGreaterEqual(len(set(shown)), 3)
        self.assertEqual([t for t in shown if not t.startswith("draft of")], [])
        self.assertEqual(shown, sorted(shown))
        for a, b in zip(passes, passes[1:]):
            self.assertLessEqual(a[2], b[1])
        self.h.call(page.close())

    def test_the_final_pass_stops_a_draft_and_one_it_replaces(self):
        """He goes on after each pause, with a transcriber far too slow for it."""
        passes = self.final(lambda s: f"{s:.0f} seconds of it in the end, at twelve words or so", takes=4)
        _, page = self.start_live()
        self.h.call(page.stream(np.concatenate([x for _ in range(4) for x in (tone(1), silence(.5))] + [silence(1)]),
                                speed=1))
        spoken = time.monotonic()
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        self.assertEqual([e["text"] for e in self.h.entries("turn")],
                         ["4 seconds of it in the end, at twelve words or so"])
        self.assertEqual([p[3] for p in passes], [True] * (len(passes) - 1) + [False])
        self.assertLess(passes[-1][1], spoken)          # it didn't wait for the one before it
        self.assertLess(time.monotonic() - spoken, 4)
        self.h.call(page.close())

    def test_no_drafts_while_claude_speaks(self):
        """They would take turns with its voice. Parakeet still hears him cut in."""
        passes = self.final(lambda s: "hold on a second there")
        _, page = self.start_live(speed=1.0)
        speaking = self.h.spawn(asyncio.to_thread(
            self.h.cli_json, "speak", "--since", str(self.h.server.room.seq),
            stdin=" ".join(f"word{i}." for i in range(40))))
        self.assertTrue(self.h.wait_for(lambda: any(t["got"] for t in page.takes.values())))
        stopped = []
        finish = self.h.server.finish
        self.h.server.finish = lambda *a, **k: (stopped.append(time.monotonic()), finish(*a, **k))
        try:
            self.h.call(page.stream(np.concatenate([tone(2.5), silence(1.5)])))
            self.assertEqual(speaking.result(30)["status"], "interrupted")
        finally:
            self.h.server.finish = finish
        self.assertTrue(passes and all(p[1] >= stopped[0] for p in passes))
        self.h.call(page.close())

    def test_a_word_the_whole_clip_misses_is_kept(self):
        """Parakeet can skip a lone word after a pause, even one it hears well on its own."""
        _, page = self.start_live(args=["--hold", "1"])
        stt = self.h.server.stt
        old = stt.transcribe

        def skips_after_a_pause(audio, keyterms=()):
            text, conf, times = old(audio, keyterms)
            return ("hello hello hello hello", conf, times[:2]) if len(times or ()) > 2 else (text, conf, times)
        stt.transcribe = skips_after_a_pause
        try:
            self.h.call(page.stream(np.concatenate([tone(1), silence(.8), tone(.6), silence(3)]), speed=1))
            self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        finally:
            stt.transcribe = old
        self.assertEqual([e["text"] for e in self.h.entries("turn")], [" ".join(["hello"] * 6)])
        self.h.call(page.close())

    def test_pausing_the_audio_mid_turn_loses_none_of_it(self):
        _, page = self.start_live(args=["--hold", "4"])
        self.h.call(page.stream(np.concatenate([tone(1), silence(.6)]), speed=1))
        self.h.call(page.send({"type": "leave"}))
        self.h.call(page.send({"type": "take"}))
        self.h.call(page.stream(np.concatenate([tone(.5), silence(.6), tone(.5), silence(4.5)]), speed=1))
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        self.assertEqual([e["text"] for e in self.h.entries("turn")], [" ".join(["hello"] * 8)])
        self.h.call(page.close())

    def test_leaving_mid_decode_keeps_the_turn_and_later_ones(self):
        _, page = self.start_live()
        old = self.h.server.stt.transcribe

        def slow(*args):
            time.sleep(0.5)
            return old(*args)
        self.h.server.stt.transcribe = slow
        try:
            self.h.call(page.stream(np.concatenate([tone(1), silence(0.4)]), speed=4))
            self.assertTrue(self.h.wait_for(lambda: self.h.server.room.decoding()))
            self.h.call(page.send({"type": "leave"}))
            self.assertTrue(self.h.wait_for(lambda: len(self.h.entries("turn")) == 1, 5))
        finally:
            self.h.server.stt.transcribe = old
        self.h.call(page.send({"type": "take"}))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.room.audio_on))
        self.say(page)
        self.assertTrue(self.h.wait_for(lambda: len(self.h.entries("turn")) == 2, 5))
        self.h.call(page.close())

    def test_each_pause_gets_its_full_wait(self):
        _, page = self.start_live(speed=1.0)
        text = " ".join(f"word{i}." for i in range(30))
        speaking = self.h.spawn(asyncio.to_thread(self.h.cli_json, "speak", "--since",
                                                  str(self.h.server.room.seq), stdin=text))
        self.assertTrue(self.h.wait_for(lambda: page.takes and any(t["got"] for t in page.takes.values())))
        sp, old = self.h.server.room.speaking, srv.VOICE_RESUME_WAIT_S

        async def two_pauses():
            self.h.server.pause(sp, "drop")
            self.h.server.resume(sp)
            await asyncio.sleep(0.7)
            self.h.server.pause(sp, "drop")
            await asyncio.sleep(0.6)       # past the first pause's limit, not the second's
            return sp.outcome.done()
        srv.VOICE_RESUME_WAIT_S = 1
        try:
            self.assertFalse(self.h.call(two_pauses()))
            self.assertEqual(speaking.result(20)["status"], "interrupted")
        finally:
            srv.VOICE_RESUME_WAIT_S = old
        self.h.call(page.close())

    def test_a_newer_page_must_take_the_audio_itself(self):
        sid, page = self.start_live()
        page2 = self.h.page(4.0)
        self.h.call(page2.join(sid))
        self.assertTrue(self.h.wait_for(lambda: not self.h.server.room.audio_on, 3))
        self.assertTrue(self.h.wait_for(lambda: page.ws.close_code == 4001))     # what tells it to give up
        self.h.call(page2.send({"type": "take"}))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.room.audio_on))
        self.say(page2)
        self.assertTrue(self.h.wait_for(lambda: self.h.entries("turn")))
        self.h.call(page2.close())

    def noisy(self, *parts):
        """Rustling: a 0.24 s burst every second, which the VAD takes for voice and Smart Turn never for an end."""
        rustle = np.concatenate([tone(0.24), silence(0.76)])
        turn_end = self.h.server.turn_end
        old, turn_end.prob = turn_end.prob, lambda audio: 0.0
        _, page = self.start_live()
        t0 = self.h.server.room.elapsed()
        try:
            self.h.call(page.stream(np.concatenate([p if isinstance(p, np.ndarray) else np.tile(rustle, p)
                                                    for p in parts]), speed=1))
            return [(e["t"] - t0, e["text"]) for e in self.h.entries("turn")], page
        finally:
            turn_end.prob = old

    def test_words_dropped_as_noise_leave_the_page(self):
        _, page = self.start_live()
        room, stt = self.h.server.room, self.h.server.stt
        tails = lambda: [m["text"] for m in page.msgs if m["type"] == "tail"]       # noqa: E731
        old, stt.transcribe = stt.transcribe, lambda *_: ("", None, None) if room.decoding() else ("hmm", .4, (0, .1))
        try:
            self.h.call(page.stream(np.concatenate([tone(1.2), silence(1)]), speed=1))
            self.assertTrue(self.h.wait_for(lambda: "hmm" in tails() and tails()[-1] == ""), tails())
        finally:
            stt.transcribe = old
        self.assertEqual(self.h.entries("turn"), [])
        self.h.call(page.close())

    def test_a_line_is_stamped_when_its_words_were_said(self):
        """...not when the rustling before them started."""
        turns, page = self.noisy(6, tone(0.5), silence(4))
        self.assertEqual([text for _, text in turns], ["hello hello"])
        self.assertAlmostEqual(turns[0][0], 6, delta=1.2)
        self.h.call(page.close())

    def test_rustling_after_a_line_does_not_hold_it_back(self):
        turns, page = self.noisy(tone(0.5), 8)
        self.assertEqual([text for _, text in turns], ["hello hello"])
        self.assertAlmostEqual(turns[0][0], 0, delta=1.2)
        self.h.call(page.close())

    def test_words_cut_off_by_a_switch_stay_in_their_room(self):
        """...with its keyterms: he switches mid-sentence, before the recogniser has the last of it."""
        first, page = self.start_live(args=["--term", "kubectl"])
        h, calls = self.h, self.h.server.stt.calls
        second = h.cli_json("start", "--mode", "talk", "--term", "Parakeet", claude="two")["id"]
        h.call(page.stream(tone(1.0), speed=4))
        calls.clear()
        h.call(page.enter(second))
        turns = lambda sid: [e["text"] for e in h.server.rooms[sid].entries if e["kind"] == "turn"]   # noqa: E731
        self.assertTrue(h.wait_for(lambda: turns(first)))
        self.assertTrue(turns(first)[0].startswith("hello"))
        self.assertEqual({tuple(k) for _, k in calls}, {("kubectl",)})
        calls.clear()
        self.say(page)
        self.assertTrue(h.wait_for(lambda: turns(second)))
        self.assertEqual({tuple(k) for _, k in calls}, {("Parakeet",)})
        self.assertLess(max(s for s, _ in calls), 1.1)          # none of the first room's audio
        self.assertEqual(len(turns(first)), 1)
        h.cli("stop", claude="two")
        h.call(page.close())

    def test_rooms_last_as_long_as_the_page_is_open(self):
        first, page = self.start_live()
        h, rooms = self.h, self.h.server.rooms
        never_opened = h.cli_json("start", "--mode", "talk", claude="two")["id"]
        h.call(page.send({"type": "leave"}))
        self.assertTrue(h.wait_for(lambda: not rooms[first].audio_on))

        def hours_pass(n):
            for r in (rooms[first], rooms[never_opened]):
                r.created_at -= n * 3600
                r.left_at = r.left_at and r.left_at - n * 3600
            h.server.page_seen -= n * 3600
            h.loop.call_soon_threadsafe(h.server.expire)
            time.sleep(0.2)
            return rooms[first].state, rooms[never_opened].state

        self.assertEqual(hours_pass(10), ("live", "armed"))
        h.call(page.close())
        self.assertTrue(h.wait_for(lambda: not h.server.page))
        self.assertEqual(hours_pass(0), ("live", "armed"))      # a reload is not a close
        self.assertEqual(hours_pass(1), ("ended", "expired"))

    def test_back_to_the_list_leaves_the_room_open_and_shows_who_wants_him(self):
        sid, page = self.start_live()
        h = self.h
        h.call(page.to_list())
        self.assertTrue(h.wait_for(lambda: h.server.page is None))
        self.assertEqual(h.call(page.rooms())[sid]["state"], "live")
        self.assertIn("list of rooms", h.cli_json("watch", "--interval", "0", "--budget", "1")["device"])
        out = h.cli_json("speak", "--since", str(h.server.rooms[sid].seq), stdin="Are you there?")
        self.assertEqual(out["status"], "queued", out)
        self.assertIn("just speak again", out["hint"])
        h.cli_json("speak", "--since", str(h.server.rooms[sid].seq), stdin="Hello again.")      # replaces it
        self.assertTrue(h.call(page.rooms())[sid]["wants"])
        h.call(page.join(sid))
        h.call(page.send({"type": "take"}))
        events = lambda: [e["text"] for e in h.server.rooms[sid].entries if e["kind"] == "event"]     # noqa: E731
        self.assertTrue(h.wait_for(lambda: any("your waiting message: " in t for t in events())))
        self.assertIn('"status": "done"', events()[-1])
        self.assertEqual([e["text"] for e in h.entries("said")], ["Hello again."])
        self.assertFalse(h.call(page.rooms())[sid]["wants"])
        h.call(page.close())

    def test_note_shows_now_or_when_he_joins(self):
        sid, page = self.start_live()
        h, notes = self.h, lambda: [m for m in page.msgs if m["type"] == "note"]
        self.assertEqual(h.cli_json("note", stdin="Draft is on your screen"), {"ok": True, "delivered": True})
        self.assertTrue(h.wait_for(notes))
        self.assertNotIn("age_ms", notes()[0])
        h.call(page.to_list())
        self.assertTrue(h.wait_for(lambda: h.server.page is None))
        self.assertFalse(h.cli_json("note", stdin="Look at this")["delivered"])
        h.call(page.join(sid))
        self.assertTrue(h.wait_for(lambda: len(notes()) == 2))
        self.assertEqual(notes()[1]["text"], "Look at this")
        self.assertIn("age_ms", notes()[1])
        self.assertNotEqual(h.cli("note", stdin="x" * 121)[0], 0)
        h.call(page.close())

    def test_the_pages_turn_wait_seeds_only_a_room_nobody_has_set(self):
        h = self.h
        for args, hold in (([], 1.5), (["--hold", "3"], 3)):
            sid = h.cli_json("start", "--mode", "talk", "--force", *args)["id"]
            page = h.page()
            h.call(page.join(sid, hold_ms=1500))
            self.assertTrue(h.wait_for(lambda: h.server.page))
            self.assertEqual(h.cli_json("status")["hold_s"], hold)
            h.call(page.close())

    def test_a_dead_mic_is_reported(self):
        _, page = self.start_live()
        self.h.call(page.send({"type": "mic", "state": "silent"}))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.room.mic_silent_at))
        self.assertIn("mic SILENT", self.h.cli_json("watch", "--interval", "0", "--budget", "1")["device"])
        self.h.call(page.close())

    def test_two_claudes_each_keep_a_room_and_louie_switches(self):
        first, page = self.start_live()
        h, last = self.h, lambda kind: [m for m in page.msgs if m["type"] == kind][-1]
        second = h.cli_json("start", "--mode", "talk", "--label", "other", claude="two")["id"]
        listed = lambda: {r["id"]: r["wants"] for r in last("rooms")["sessions"]}   # noqa: E731
        self.assertTrue(h.wait_for(lambda: second in listed()))
        self.assertEqual(h.server.room.id, first)       # he is still talking in the first
        self.assertTrue(h.server.rooms[first].audio_on)

        h.call(page.enter(second))
        self.assertTrue(h.wait_for(lambda: h.server.rooms[second].audio_on))
        self.say(page)
        self.assertTrue(h.wait_for(lambda: h.entries("turn")))
        self.assertEqual([e for e in h.server.rooms[first].entries if e["kind"] == "turn"], [])
        w = h.cli_json("watch", "--interval", "0", "--budget", "2", claude="two")
        self.assertTrue(any("hello" in line for line in w["new"]), w)
        out = h.cli_json("speak", "--since", str(h.server.room.seq), stdin="Hello there.", claude="two")
        self.assertEqual(out["status"], "done", out)

        w = h.cli_json("watch", "--interval", "0", "--budget", "2")
        self.assertIn(f"in another room ({second})", w["device"])
        out = h.cli_json("speak", "--since", str(h.server.rooms[first].seq), stdin="Are you there?")
        self.assertEqual(out["status"], "queued", out)
        self.assertTrue(h.wait_for(lambda: listed()[first]))

        h.call(page.enter(first))
        self.assertTrue(h.wait_for(lambda: h.server.rooms[first].audio_on and not listed()[first]))
        self.assertTrue(h.wait_for(lambda: any(e["text"].startswith("your waiting message: ")
                                               for e in h.server.rooms[first].entries if e["kind"] == "event")))
        out = h.cli_json("speak", "--since", str(h.server.rooms[first].seq), stdin="Are you there?")
        self.assertEqual(out["status"], "done", out)
        h.cli("stop", claude="two")
        self.assertTrue(h.wait_for(lambda: second not in listed()))
        self.assertTrue(h.server.rooms[first].audio_on)
        h.call(page.close())

    def test_page_switches_the_voice(self):
        _, page = self.start_live()
        self.h.call(page.send({"type": "voice", "size": "turbo"}))
        self.h.call(page.send({"type": "voice", "speed": 9}))
        voice = lambda: [m for m in page.msgs if m["type"] == "voice"][-1]   # noqa: E731
        self.assertTrue(self.h.wait_for(lambda: voice()["size"] == "turbo" and voice()["speed"] == srv.SPEED_MAX))
        self.h.call(page.send({"type": "voice", "size": "nonsense", "voice": "../x", "speed": 1.2}))
        self.assertTrue(self.h.wait_for(lambda: voice()["speed"] == 1.2))
        self.assertEqual((voice()["size"], voice()["voice"]), ("turbo", "ann"))
        self.h.call(page.send({"type": "voice", "voice": "broken"}))
        self.assertTrue(self.h.wait_for(lambda: "too short" in voice()["note"]))
        self.assertEqual(voice()["voice"], "ann")
        self.h.call(page.send({"type": "voice", "voice": "bob", "size": "nano"}))
        self.assertTrue(self.h.wait_for(lambda: voice()["voice"] == "bob"))
        self.assertEqual(srv.load_voice(), {"size": "nano", "voice": "bob", "speed": 1.2})   # kept for the next run
        self.h.call(page.close())

    def test_stop_mid_sentence_keeps_what_was_heard(self):
        _, page = self.start_live()
        talking = self.h.spawn(page.stream(tone(3)))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.room.tail()))
        self.h.cli("stop")
        self.assertEqual(len(self.h.entries("turn")), 1)
        talking.result(10)
        self.h.call(page.close())

    def test_page_stop_ends_session(self):
        sid, page = self.start_live()
        self.h.call(page.send({"type": "stop"}))
        self.assertTrue(self.h.wait_for(lambda: self.h.server.room.state == "ended"))
        w = self.h.cli_json("watch", "--interval", "0", "--budget", "2")
        self.assertEqual(w["event"], "ended")
        self.h.call(page.close())


class Pieces(unittest.TestCase):
    """How the voice's text and audio are cut, without its model."""

    def test_short_sentences_are_said_together(self):
        text = "Sure. I had a look, and it was the config. Want me to fix it?"
        self.assertEqual(srv.engines.sentences(text), ["Sure.", "I had a look, and it was the config.",
                                                       "Want me to fix it?"])
        self.assertEqual(srv.engines.sentences(text, 10), ["Sure. I had a look, and it was the config.",
                                                           "Want me to fix it?"])
        self.assertEqual(srv.engines.sentences(text, 35), [text])

    def test_streamed_audio_is_the_whole_sentence_sped_up(self):
        import pedalboard
        t = np.arange(4 * 24000) / 24000
        voice = (0.3 * np.sin(2 * np.pi * (180 + 40 * np.sin(3 * t)) * t) * (np.sin(5 * t) > -0.5)).astype(np.float32)
        tts = srv.engines.Tts.__new__(srv.engines.Tts)
        tts.rate, tts.speed, tts.size, tts.loaded = 24000, 1.25, "x", {"x": [None, None]}
        tts.pieces = lambda model, s: (p for p in np.split(voice, [30000, 50000, 90000]))
        pieces = list(tts.stream("anything"))
        self.assertEqual(len(pieces), 5)
        whole = pedalboard.time_stretch(voice, 24000, stretch_factor=1.25).reshape(-1)
        np.testing.assert_allclose(np.concatenate(pieces)[:len(whole)], whole, atol=1e-4)


@unittest.skipUnless(REAL, "real models: pass --real")
class RealModels(unittest.TestCase):
    """The real engines on recorded speech: a sentence, a pause, then trailing off."""

    @classmethod
    def setUpClass(cls):
        cls.h = Harness(srv.load_models())
        wav = os.path.join(tempfile.mkdtemp(), "speech.f32")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i",
                        os.path.join(os.path.dirname(HERE), "worker", "speech-pause.webm"),
                        "-ac", "1", "-ar", "16000", "-f", "f32le", wav], check=True)
        cls.speech = np.fromfile(wav, np.float32)

    def test_turn_then_voice_round_trip(self):
        h = self.h
        sid = h.cli_json("start", "--mode", "talk", "--force")["id"]
        page = h.page(1.0)
        h.call(page.join(sid))
        h.call(page.send({"type": "take"}))
        h.wait_for(lambda: h.server.rooms[sid].state == "live")
        t0 = time.monotonic()
        h.call(page.stream(np.concatenate([self.speech, silence(1)])))
        self.assertTrue(h.wait_for(lambda: h.entries("turn"), 30))
        turns = h.entries("turn")
        text = " ".join(e["text"] for e in turns)
        print(f"\n  turns: {[e['text'] for e in turns]}  (all in {time.monotonic() - t0:.1f}s of a "
              f"{len(self.speech) / RATE:.1f}s clip)")
        self.assertIn("trust would pay", text.lower())

        t1 = time.monotonic()
        out = h.cli_json("speak", "--since", str(h.server.room.seq),
                         stdin="Sure. The trust pays medical bills, but not rent.")
        print(f"  speak: {out} in {time.monotonic() - t1:.1f}s")
        self.assertEqual(out["status"], "done")
        h.cli("stop")
        h.call(page.close())

    def test_voice_says_every_word(self):
        tts, stt = self.h.server.tts, self.h.server.stt
        line = "That's the webhook config, and it makes sense in five minutes."
        audio = tts.synth(line)
        t = np.arange(0, len(audio) * RATE // tts.rate)
        back = np.interp(t * tts.rate / RATE, np.arange(len(audio)), audio).astype(np.float32)
        text, _, times = stt.transcribe(back)
        self.assertTrue(0 <= times[0] < 1 < times[-1] <= len(back) / RATE)
        print(f"\n  Chatterbox -> Parakeet: {text!r}")
        for word in ("webhook", "config", "makes", "minutes"):    # an earlier voice skipped these
            self.assertIn(word, text.lower().replace("web hook", "webhook"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
