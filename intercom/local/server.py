#!/usr/bin/env python3
"""intercom's local server: talk mode on one computer, with open speech models.

A browser page on this computer holds the mic and plays Claude's voice. Its
audio comes here over a websocket, where Silero VAD, Smart Turn and Parakeet
turn it into the relay's numbered entries, and Chatterbox speaks Claude's lines.
The `intercom` CLI talks to this server exactly as it talks to the relay
(the routes it uses, with the same shapes), so Claude's side doesn't change.

    python server.py [--host 127.0.0.1] [--port 8765]

It prints the page's address and the CLI's token on start.
"""

import argparse
import asyncio
import json
import math
import os
import re
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from aiohttp import WSMsgType, web

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import engines  # noqa: E402

STATE = os.environ.get("INTERCOM_STATE") or os.path.expanduser("~/.intercom")
RATE = engines.RATE
CHUNK = engines.VAD_CHUNK
CHUNK_S = CHUNK / RATE

# The relay's tuned numbers (worker.js), copied as they are.
VAD_SPEECH_P = 0.5
VAD_STOP_S = 0.2              # a gap shorter than this is still the same speech run
BARGE_PAUSE_S = 0.5           # this much of Louie's voice pauses Claude
BARGE_RESUME_S = 2            # ...and this much quiet with no words resumes it
BARGE_IN_WORDS = 2            # words of the live transcript that stop Claude
BARGE_IN_FINAL_WORDS = 1      # ...or finished words
VOICE_RESUME_WAIT_S = 30      # a pause this long ends the line as interrupted
HOLD_MAX_S = 10
TALK_HOLD_S = 0
WATCH_MAX_S = 590
MAX_ENTRIES = 400
SPEAK_KEEPALIVE_S = 5
SPEAK_KEPT = 20
ARMED_TTL_S = 15 * 60
DEVICE_GONE_S = 5 * 60
NOT_NEWS = {"note", "said", "setting", "net"}
ID_ALPHABET = "ACDEFGHJKLMNPQRTUVWXY34679"
ID_RE = re.compile(r"^[ACDEFGHJKLMNPQRTUVWXY34679]{4}$")

# Local choices with no tuned precedent: tune them live.
TURN_END_P = 0.5              # Smart Turn's own threshold
TURN_END_FALLBACK_S = 3       # silence that ends a turn whatever Smart Turn says (Soniox's max_endpoint_delay)
NOISE_WAIT_S = 1.5            # after the turn wait, what sounds without words may add to it
PRE_SPEECH_S = 0.5            # audio before the voice starts, for Smart Turn and Parakeet (Pipecat's)
PARTIAL_EVERY_S = 0.5         # how often the open utterance is re-transcribed for the live tail
PARTIAL_WINDOW_S = 10         # ...over at most its last this-many seconds
START_HOPS = 2                # speech hops in a row that start a run (one alone is a click)
SPEED_MIN, SPEED_MAX = 0.8, 1.6
VOICE_FILE = "local-voice.json"
LETTERS_PER_S = 16            # Chatterbox's pace at speed 1, to place words in a sentence still being made
PLAY_STUCK_S = 10             # a finished line whose playback hasn't moved for this long is given up


def words(text):
    return re.findall(r"[\w'’]+", text or "")


def norm_text(text):
    return re.sub(r"\s+", " ", text or "").strip()


class Speech:
    """One `speak`: generated in pieces, played by the page, tracked by what it reports."""

    def __init__(self, room, sid, text, barge_in, rate, speed):
        self.room = room
        self.sid = sid
        self.text = text
        self.barge_in = barge_in
        self.rate = rate
        self.audio = np.zeros(0, np.float32)
        self.words = [(w, math.inf, math.inf) for w in text.split()]    # start and end in samples into self.audio
        self.per_letter = rate / (LETTERS_PER_S * speed)
        self.sentence_at = 0, 0     # where the sentence being made starts, in self.words and in self.audio
        self.gen_done = False
        self.heard = 0              # samples the page has played, of self.audio
        self.moved_at = 0.0         # when that last grew
        self.paused = None          # "voice" | "drop" | None
        self.paused_at = 0.0
        self.cap = None             # the timer that gives up on a pause
        self.paused_total = 0.0
        self.resume_from = 0
        self.sent = 0               # samples sent to the page since the last (re)start
        self.end_sent = False
        self.outcome = asyncio.get_running_loop().create_future()

    def add_audio(self, sentence, audio, last=False):
        """Word timings by character count: the TTS gives none, and a word start is all a resume needs.

        They are a guess at the speaker's pace until the sentence's `last` piece gives its length.
        """
        self.audio = np.concatenate([self.audio, audio])
        word, start = self.sentence_at
        ws = sentence.split()
        letters = sum(map(len, ws))
        n = len(self.audio) - start
        per_letter = n / letters if last else max(n / letters, self.per_letter)
        pos = start
        for i, w in enumerate(ws, word):
            self.words[i] = w, int(pos), int(pos + per_letter * len(w))
            pos += per_letter * len(w)
        if last:
            self.sentence_at = word + len(ws), len(self.audio)

    def begun(self):
        """How many words the page has started to play."""
        return sum(s < self.heard for _, s, _ in self.words)

    def split(self):
        cut = self.heard + int(0.05 * self.rate)
        spoken = [w for w, _, end in self.words if end <= cut]
        rest = [w for w, _, end in self.words if end > cut]
        return " ".join(spoken), " ".join(rest)

    def word_start(self, pos):
        """The start of the word playing at `pos`: a resume repeats it whole, as a buffering player does."""
        for _, s, e in self.words:
            if s <= pos < e:
                return s
        return min(pos, len(self.audio))


class Room:
    """One session: the relay's Durable Object, for talk mode alone. Several can be open; the page is in one."""

    def __init__(self, server, label, keyterms, hold_s):
        self.server = server
        self.id = "".join(secrets.choice(ID_ALPHABET) for _ in range(4))
        self.label = label
        self.keyterms = keyterms
        self.hold_s = TALK_HOLD_S if hold_s is None else hold_s
        self.state = "armed"
        self.created_at = time.monotonic()
        self.started = None
        self.end_reason = None
        self.entries = []
        self.seq = 0
        self.news_seq = 0
        self.speaking = None
        self.speak_calls = {}       # rid -> future of the outcome, the last SPEAK_KEPT
        self.audio_on = False       # the page has taken the audio (tapped Talk)
        self.left_at = None         # when audio was left or dropped, for the device line
        self.left_why = None
        self.wants_louie = False    # Claude tried to speak while he was in another room
        self.last_audio = None
        self.turn_t = None          # when the open turn's first word was said
        self.words_until = 0.0      # and its last
        self.parts = []             # its finished utterances
        self.part_confs = []
        self.partial = ""           # the live text of the one being spoken
        self.partial_at = 0.0
        self.partial_busy = False
        self.decoding = 0
        self.hold_task = None
        self.reset_listening()

    # --- entries -------------------------------------------------------------

    def elapsed(self):
        return time.monotonic() - self.started if self.started else 0

    def add(self, kind, t=None, **fields):
        self.seq += 1
        e = {"n": self.seq, "kind": kind, "t": round(self.elapsed() if t is None else t), **fields}
        self.entries.append(e)
        if kind not in NOT_NEWS:
            self.news_seq = self.seq
        self.server.log_entry(self, e)
        self.to_page({"type": "entry", "entry": e})
        return e

    def to_page(self, msg):
        if self.server.room is self:
            self.server.to_page(msg)

    def tail(self):
        if self.state != "live" or not self.turn_open():
            return None
        text = " ".join(p for p in self.parts + [self.partial] if p)
        return {"spk": 1, "text": text} if text else None

    def device(self):
        d = {"screens": ["local"] if self.server.page else [], "audio": None, "transcriber": "open"}
        if self.server.page and self.server.room is not self:
            d["in_room"] = self.server.room.id
        elif self.audio_on and self.server.page:
            d["audio"] = "local"
            d["last_audio_s"] = round(time.monotonic() - self.last_audio) if self.last_audio else None
        elif self.left_at:
            d["no_audio_s"] = round(time.monotonic() - self.left_at)
            d["no_audio_why"] = self.left_why
        return d

    def meta(self):
        return {"id": self.id, "label": self.label, "mode": "talk", "state": self.state,
                "hold_s": self.hold_s, "isolate": False, "archive": False, "keyterms": self.keyterms,
                "seq": self.seq, "news_seq": self.news_seq, "elapsed_s": round(self.elapsed()),
                "device": self.device(), "end_reason": self.end_reason}

    # --- lifecycle -----------------------------------------------------------

    def take_audio(self):
        if self.state == "armed":
            self.state = "live"
            self.started = time.monotonic()
        if self.state != "live":
            return
        text = "recording started on the local page"
        if self.left_at:
            text = f"Louie's audio is back after {time.monotonic() - self.left_at:.0f}s; nothing was heard in between"
        self.audio_on = True
        self.left_at = self.left_why = None
        self.last_audio = None
        self.add("event", text=text)
        if self.speaking and self.speaking.paused == "drop":
            self.server.resume(self.speaking)

    def lose_audio(self, why):
        """`left`: he paused or switched rooms; `dropped`: the page went away. A line in progress waits for it."""
        if not self.audio_on:
            return
        self.audio_on = False
        self.left_at, self.left_why = time.monotonic(), why
        if self.utt:
            self.end_utterance()
        self.reset_listening()
        if self.speaking:
            if why == "left":
                self.server.finish(self.speaking, "interrupted", reason="Louie left audio")
            else:
                self.server.pause(self.speaking, "drop")
        if why == "left":
            self.add("event", text="Louie left audio: nothing is heard until he turns it back on")

    def end(self, reason):
        if self.state in ("ended", "expired"):
            return
        if self.speaking:
            self.server.finish(self.speaking, "interrupted", reason=f"session ended: {reason}")
        if self.partial:            # no time for a last decode: the live text will do
            self.parts.append(self.partial)
        self.flush_turn()
        self.reset_listening()
        self.state = "ended"
        self.end_reason = reason
        self.audio_on = False
        self.add("event", text=f"session ended: {reason}")
        self.server.show()

    # --- listening -----------------------------------------------------------

    def reset_listening(self):
        """The mic's state only: a turn still being decoded or held closes by itself."""
        self.in_speech = False
        self.speech_hops = 0
        self.silence_s = 0.0
        self.utt = []               # chunks of the open utterance, pre-speech included
        self.checked = False        # Smart Turn has judged this silence
        self.turn_end_task = None
        self.pre = []               # rolling pre-speech audio
        self.run_from = None        # this voice run's start, for barge-in
        self.run_quiet = 0.0

    def turn_open(self):
        return self.in_speech or self.decoding > 0 or bool(self.parts) or bool(self.utt)

    def flush_turn(self):
        if self.hold_task:
            self.hold_task.cancel()
            self.hold_task = None
        text = norm_text(" ".join(self.parts))
        conf = [c for c in self.part_confs if c is not None]
        t = self.turn_t
        self.parts, self.part_confs, self.partial, self.turn_t = [], [], "", None
        if not re.search(r"[A-Za-z0-9]", text):
            return
        fields = {"spk": 1, "text": text}
        if conf:
            fields["conf"] = round(sum(conf) / len(conf), 2)
        self.add("turn", t=t, **fields)

    def noise_wait_s(self):
        """How much longer sounds without words may keep the open turn from closing."""
        return self.words_until + self.hold_s + NOISE_WAIT_S - self.elapsed()

    def maybe_flush(self, after_noise=False):
        """A turn closes once nothing is being said or decoded, after the turn wait."""
        if self.in_speech or self.utt or self.decoding:
            return
        if not self.parts:
            return
        if self.hold_task:
            self.hold_task.cancel()
        wait_s = min(self.hold_s, self.noise_wait_s()) if after_noise else self.hold_s
        if wait_s <= 0:
            self.hold_task = None
            self.flush_turn()
            return

        async def wait():
            await asyncio.sleep(wait_s)
            self.hold_task = None
            if not (self.in_speech or self.utt or self.decoding):
                self.flush_turn()
        self.hold_task = asyncio.ensure_future(wait())

    def on_audio(self, pcm):
        """16 kHz float32 from the page, any length; processed in Silero's 32 ms chunks."""
        self.last_audio = time.monotonic()
        buf = np.concatenate([self.server.carry, pcm]) if len(self.server.carry) else pcm
        n = len(buf) // CHUNK * CHUNK
        self.server.carry = buf[n:]
        for i in range(0, n, CHUNK):
            self.on_chunk(buf[i:i + CHUNK])

    def on_chunk(self, chunk):
        speech = self.server.vad.prob(chunk) >= VAD_SPEECH_P
        self.speech_hops = self.speech_hops + 1 if speech else 0
        self.barge_hop(speech)
        if not self.in_speech:
            self.pre.append(chunk)
            self.pre = self.pre[-int(PRE_SPEECH_S / CHUNK_S):]
            if self.utt:                       # silence after an utterance, awaiting its end
                self.utt.append(chunk)
                self.silence_s += CHUNK_S
                if self.speech_hops >= START_HOPS:
                    self.in_speech, self.silence_s, self.checked = True, 0.0, False
                    if self.turn_end_task:
                        self.turn_end_task.cancel()
                elif self.silence_s >= VAD_STOP_S and not self.checked:
                    self.checked = True
                    self.turn_end_task = asyncio.ensure_future(self.judge_turn_end())
                elif self.silence_s >= TURN_END_FALLBACK_S:
                    self.end_utterance()
            elif self.speech_hops >= START_HOPS:
                self.in_speech, self.silence_s, self.checked = True, 0.0, False
                self.utt = list(self.pre)
                if self.hold_task:
                    self.hold_task.cancel()
                    self.hold_task = None
            return
        self.utt.append(chunk)
        if not speech:
            self.in_speech = False
            self.silence_s = CHUNK_S
        self.maybe_partial()

    async def judge_turn_end(self):
        audio = np.concatenate(self.utt)
        try:
            p = await self.server.run("turn", self.server.turn_end.prob, audio)
        except asyncio.CancelledError:
            return
        if self.utt and not self.in_speech and p >= TURN_END_P:
            self.end_utterance()

    def end_utterance(self):
        audio = np.concatenate(self.utt)
        if self.turn_end_task:
            self.turn_end_task.cancel()
        self.utt, self.silence_s, self.checked, self.turn_end_task = [], 0.0, False, None
        self.decoding += 1
        asyncio.ensure_future(self.decode(audio, self.elapsed() - len(audio) / RATE))

    async def decode(self, audio, t):
        """`t`: when the audio starts. The words can start much later, after a minute of rustling."""
        try:
            text, conf, span = await self.server.run("stt", self.server.stt.transcribe, audio, self.keyterms)
        except Exception as e:  # noqa: BLE001 -- a failed decode loses one utterance, not the session
            text = ""
            self.add("event", text=f"speech recognition failed: {e}")
        self.decoding -= 1
        if self.state != "live":
            return
        if text:
            if not self.parts:
                self.turn_t = max(0, t + span[0])
            self.words_until = t + span[1]
            self.parts.append(text)
            self.part_confs.append(conf)
        self.partial = ""
        self.barge_words()
        self.maybe_flush(after_noise=not text)

    def maybe_partial(self):
        now = time.monotonic()
        if self.partial_busy or now - self.partial_at < PARTIAL_EVERY_S:
            return
        self.partial_at, self.partial_busy = now, True
        window = int(PARTIAL_WINDOW_S / CHUNK_S)
        audio = np.concatenate(self.utt[-window:])
        t = self.elapsed() - len(audio) / RATE

        async def go():
            try:
                text, _, span = await self.server.run("stt", self.server.stt.transcribe, audio, self.keyterms)
                if not self.utt:
                    return
                self.partial = text
                if text and not self.parts:
                    self.turn_t = max(0, t + span[0])
                self.to_page({"type": "tail", "text": (self.tail() or {}).get("text", "")})
                self.barge_words()
                # Rustling and breath keep the VAD going, so what he said must not wait for them to stop.
                if text and self.elapsed() - (t + span[1]) >= TURN_END_FALLBACK_S:
                    self.end_utterance()
                elif not text:
                    self.utt = self.utt[-window:]
                    if self.parts and not self.decoding and self.noise_wait_s() <= 0:
                        self.flush_turn()
            finally:
                self.partial_busy = False
        asyncio.ensure_future(go())

    # --- barge-in ------------------------------------------------------------

    def barge_hop(self, speech):
        sp = self.speaking
        if not sp or not sp.barge_in:
            self.run_from = None
            return
        if speech:
            self.run_quiet = 0.0
            if self.run_from is None:
                self.run_from = time.monotonic()
            elif not sp.paused and time.monotonic() - self.run_from >= BARGE_PAUSE_S:
                self.server.pause(sp, "voice")
        else:
            self.run_quiet += CHUNK_S
            if self.run_quiet >= VAD_STOP_S:
                self.run_from = None
            if (sp.paused == "voice" and self.run_quiet >= BARGE_RESUME_S and not self.tail()
                    and not self.decoding):
                paused = time.monotonic() - sp.paused_at
                self.server.resume(sp)
                self.add("net", text=f"Louie's voice paused Claude for {paused:.1f}s, then no words came: resumed")

    def barge_words(self):
        sp = self.speaking
        if not sp or not sp.barge_in:
            return
        if len(words(self.partial)) >= BARGE_IN_WORDS or len(words(" ".join(self.parts))) >= BARGE_IN_FINAL_WORDS:
            self.server.finish(sp, "interrupted", reason="Louie spoke")


class Server:
    def __init__(self, models, tokens):
        self.vad, self.turn_end, self.stt, self.tts = models
        self.cli_token = tokens["cli_token"]
        self.device_token = tokens["device_token"]
        self.rooms = {}
        self.room = None            # the one the page is in: its mic and speaker are that room's alone
        self.page = None
        self.page_gone_at = time.monotonic()
        self.carry = np.zeros(0, np.float32)
        self.pools = {k: ThreadPoolExecutor(1, thread_name_prefix=k) for k in ("stt", "turn", "tts")}
        self.tts_lock = asyncio.Lock()
        self.next_sid = 0

    async def run(self, pool, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.pools[pool], fn, *args)

    def log_entry(self, r, e):
        who = {"turn": "S1", "said": "<<"}.get(e["kind"], "--")
        print(f"{r.id} {e['n']:>4} [{e['t'] // 60:02d}:{e['t'] % 60:02d} {who}] {e['text']}", flush=True)

    # --- the page ------------------------------------------------------------

    def to_page(self, msg):
        if self.page is not None and not self.page.closed:
            asyncio.ensure_future(self._send(self.page, msg))

    async def _send(self, ws, msg):
        try:
            if isinstance(msg, (bytes, bytearray)):
                await ws.send_bytes(msg)
            else:
                await ws.send_str(json.dumps(msg))
        except (ConnectionError, RuntimeError):
            pass

    def room_view(self):
        r = self.room
        if not r:
            return None
        line = r.speaking and {"text": r.speaking.text, "begun": r.speaking.begun(), "t": round(r.elapsed())}
        return {"id": r.id, "label": r.label, "state": r.state, "hold_s": r.hold_s,
                "audio_on": r.audio_on, "end_reason": r.end_reason, "line": line,
                "entries": [e for e in r.entries if e["kind"] in ("turn", "said", "event")][-50:]}

    def show(self):
        """Redraw the page: the room it is in, and the open rooms it can switch to."""
        self.to_page({"type": "room", "room": self.room_view(), "rooms": [
            {"id": r.id, "label": r.label, "wants_louie": r.wants_louie}
            for r in self.rooms.values() if r.state in ("armed", "live")]})

    def enter(self, r):
        """Puts the page in this room, with no audio: it left that behind, and takes it afresh here."""
        if self.room:
            self.room.lose_audio("left")
        self.room = r
        self.carry = np.zeros(0, np.float32)
        self.vad.reset()
        r.wants_louie = False
        self.show()

    async def page_socket(self, req):
        if req.query.get("k") != self.device_token:
            return web.json_response({"error": "unauthorized"}, status=401)
        ws = web.WebSocketResponse(heartbeat=5, compress=False)     # compressed messages can overtake each other
        await ws.prepare(req)
        old, self.page = self.page, ws
        if old is not None and self.room:
            self.room.lose_audio("dropped")     # the mic was the old page's
        if old is not None and not old.closed:
            await old.close(code=4000, message=b"replaced by a newer page")
        self.carry = np.zeros(0, np.float32)
        self.show()
        self.to_page(self.voice_view())
        try:
            async for msg in ws:
                r = self.room
                if msg.type == WSMsgType.BINARY:
                    if r and r.state == "live" and r.audio_on:
                        r.on_audio(np.frombuffer(msg.data, np.int16).astype(np.float32) / 32768)
                elif msg.type == WSMsgType.TEXT:
                    self.page_message(json.loads(msg.data))
        finally:
            if self.page is ws:
                self.page = None
                self.page_gone_at = time.monotonic()
                if self.room:
                    self.room.lose_audio("dropped")
        return ws

    def voice_view(self, note=""):
        tts = self.tts
        return {"type": "voice", "size": tts.size, "sizes": tts.sizes(), "voice": tts.voice,
                "voices": tts.voices(), "speed": tts.speed, "note": note}

    async def set_voice(self, m):
        """From the next sentence on: the TTS thread takes it in turn. The choice is kept for the next run."""
        tts = self.tts
        if "speed" in m:
            tts.speed = min(SPEED_MAX, max(SPEED_MIN, round(float(m["speed"]), 2)))
        size = m["size"] if m.get("size") in tts.sizes() else tts.size
        voice = m["voice"] if m.get("voice") in tts.voices() else tts.voice
        note = ""
        if (size, voice) != (tts.size, tts.voice):
            self.to_page(self.voice_view("loading…"))
            try:
                async with self.tts_lock:
                    await self.run("tts", tts.use, size, voice)
            except Exception as e:  # noqa: BLE001 -- reported on the page
                note = f"couldn't load {voice} on {size}: {e}"
        with open(os.path.join(STATE, VOICE_FILE), "w", encoding="utf-8") as fh:
            json.dump({"size": tts.size, "voice": tts.voice, "speed": tts.speed}, fh)
        self.to_page(self.voice_view(note))

    def page_message(self, m):
        r = self.room
        kind = m.get("type")
        if kind == "voice":
            asyncio.ensure_future(self.set_voice(m))
            return
        if kind == "enter":
            to = self.rooms.get(m.get("id"))
            if to and to is not r and to.state in ("armed", "live"):
                self.enter(to)
            return
        if not r or r.state in ("ended", "expired"):
            return
        if kind == "talk":
            r.take_audio()
        elif kind == "leave":
            r.lose_audio("left")
        elif kind == "stop":
            r.end("stopped on the device")
        elif kind == "hold":
            s = float(m.get("s", 0))
            if 0 <= s <= HOLD_MAX_S:
                r.hold_s = s
                r.add("setting", text=f"Louie set the turn wait to {s:g}s")
        elif kind == "played":
            sp = r.speaking
            if sp and m.get("sid") == sp.sid:
                heard = sp.resume_from + int(m.get("pos", 0))
                if heard > sp.heard:
                    sp.heard, sp.moved_at = heard, time.monotonic()
                    self.to_page({"type": "begun", "words": sp.begun()})
                if m.get("ended") and sp.gen_done and not sp.paused and sp.heard >= len(sp.audio) - sp.rate // 20:
                    self.finish(sp, "done")
            return
        self.show()

    # --- speaking ------------------------------------------------------------

    def push_audio(self, sp):
        """Send the page what it hasn't got of this take: a header (sid, offset) then int16 PCM."""
        if sp.paused or self.page is None:
            return
        new = sp.audio[sp.resume_from + sp.sent:]
        if len(new):
            pcm = (np.clip(new, -1, 1) * 32767).astype("<i2").tobytes()
            self.to_page(np.array([sp.sid, sp.sent], "<u4").tobytes() + pcm)
            sp.sent += len(new)
        if sp.gen_done and not sp.end_sent:
            sp.end_sent = True
            self.to_page({"type": "tts_end", "sid": sp.sid})

    def pause(self, sp, why):
        if sp.paused or sp.outcome.done():
            return
        sp.paused, sp.paused_at = why, time.monotonic()
        self.to_page({"type": "tts_stop", "sid": sp.sid})

        reason = ("Louie kept talking over Claude for 30s without words the transcriber could make out"
                  if why == "voice" else "Claude's voice dropped and wasn't back within 30s")
        sp.cap = asyncio.get_running_loop().call_later(
            VOICE_RESUME_WAIT_S, self.finish, sp, "interrupted", reason)

    def resume(self, sp):
        if not sp.paused or sp.outcome.done():
            return
        sp.cap.cancel()
        sp.moved_at = time.monotonic()
        sp.paused_total += sp.moved_at - sp.paused_at
        sp.paused = None
        self.next_sid += 1
        sp.sid = self.next_sid
        sp.resume_from, sp.sent, sp.end_sent = sp.word_start(sp.heard), 0, False
        sp.heard = sp.resume_from
        self.to_page({"type": "tts_start", "sid": sp.sid, "rate": sp.rate})
        self.push_audio(sp)

    def finish(self, sp, status, reason=None):
        if sp.outcome.done():
            return
        r = sp.room
        if status == "done":
            sp.heard = len(sp.audio)
        spoken, unspoken = (sp.text, "") if status == "done" else sp.split()
        out = {"status": status, "spoken": spoken, "unspoken": unspoken}
        if reason:
            out["reason"] = reason
        if status == "interrupted":
            out["heard_so_far"] = (r.tail() or {}).get("text", "")
            self.to_page({"type": "tts_stop", "sid": sp.sid})
        out["audio_s"] = round(len(sp.audio) / sp.rate, 1)
        if sp.paused:
            sp.cap.cancel()
            sp.paused_total += time.monotonic() - sp.paused_at
        if sp.paused_total > 0:
            out["paused_s"] = round(sp.paused_total, 1)
        sp.outcome.set_result(out)
        if r.speaking is sp:
            r.speaking = None
            if spoken:
                r.add("said", text=spoken, interrupted=status != "done", unspoken=unspoken)

    async def generate(self, sp, sentences):
        try:
            for s in sentences:
                async with self.tts_lock:       # nothing else may use the voice while a sentence is streaming
                    pieces = self.tts.stream(s)
                    try:
                        while (audio := await self.run("tts", next, pieces, None)) is not None:
                            if sp.outcome.done():
                                return
                            sp.add_audio(s, audio)
                            self.push_audio(sp)
                    finally:
                        await self.run("tts", pieces.close)
                sp.add_audio(s, np.zeros(0, np.float32), last=True)
            sp.gen_done, sp.moved_at = True, time.monotonic()
            self.push_audio(sp)
            if not sp.audio.size:
                self.finish(sp, "done")
        except Exception as e:  # noqa: BLE001
            if not sp.outcome.done():
                sp.outcome.set_result({"status": "error", "error": f"TTS failed: {e}"})
                if sp.room.speaking is sp:
                    sp.room.speaking = None

    async def speak_outcome(self, r, body):
        text = norm_text(body.get("text"))
        if not text:
            return {"ok": False, "error": "nothing to say"}, 400
        if r.state != "live":
            return {"ok": False, "error": f"session is {r.state}"}, 409
        if r.speaking:
            return {"ok": False, "error": "already speaking"}, 409
        if not (r.audio_on and self.page):
            reason = {"left": "Louie left audio", "dropped": "the local page disconnected"}.get(
                r.left_why, "nothing in the room has audio")
            if self.page and self.room is not r:
                reason = f"Louie is in another room ({self.room.id}); his page now marks this one as wanting him"
                r.wants_louie = True
                self.show()
            return {"status": "not_delivered", "reason": reason, "spoken": "", "unspoken": text}, 200
        since = body.get("since")
        if isinstance(since, int):
            newer = [{"n": e["n"], "text": e["text"]} for e in r.entries if e["n"] > since and e["kind"] == "turn"]
            if newer:
                return {"status": "not_spoken", "reason": "Louie said something you haven't read",
                        "spoken": "", "unspoken": text, "turns": newer}, 200
        tail = r.tail()
        if tail:
            return {"status": "not_spoken", "reason": "Louie is talking", "spoken": "", "unspoken": text,
                    "heard_so_far": tail["text"]}, 200
        self.next_sid += 1
        sp = Speech(r, self.next_sid, text, body.get("barge_in", True) is not False, self.tts.rate, self.tts.speed)
        r.speaking = sp
        self.to_page({"type": "line", "text": text, "t": round(r.elapsed())})
        self.to_page({"type": "tts_start", "sid": sp.sid, "rate": sp.rate})
        asyncio.ensure_future(self.generate(sp, self.tts.split(text)))
        return await sp.outcome, 200

    async def speak(self, req, r):
        body = await req.json()
        rid = str(body.get("rid") or "")[:64]
        if rid and rid in r.speak_calls:
            fut = r.speak_calls[rid]
        else:
            fut = asyncio.ensure_future(self.speak_outcome(r, body))
            if rid:
                r.speak_calls[rid] = fut
                while len(r.speak_calls) > SPEAK_KEPT:
                    r.speak_calls.pop(next(iter(r.speak_calls)))
        try:
            out, code = await asyncio.wait_for(asyncio.shield(fut), 1)
            return web.json_response(out, status=code)
        except asyncio.TimeoutError:
            pass
        # A long line: answer now and send spaces until it's over, so no proxy reads quiet as dead.
        resp = web.StreamResponse(status=200, headers={"content-type": "application/json"})
        await resp.prepare(req)
        while True:
            try:
                out, _ = await asyncio.wait_for(asyncio.shield(fut), SPEAK_KEEPALIVE_S)
                break
            except asyncio.TimeoutError:
                await resp.write(b" ")
        await resp.write(json.dumps(out).encode())
        await resp.write_eof()
        return resp

    # --- the CLI's routes ----------------------------------------------------

    async def watch(self, req, r):
        q = req.query
        since = int(q.get("since") or 0)
        interval = float(q.get("interval") or 10)
        wait = min(WATCH_MAX_S, max(1, float(q.get("wait") or 90)))
        t0 = time.monotonic()
        backlog = r.news_seq > since
        while True:
            over = r.state in ("ended", "expired")
            news = r.news_seq > since
            el = time.monotonic() - t0
            event = None
            if over and not news:
                event = "ended"
            elif news and (backlog or over or el >= interval):
                event = "ended" if over else "transcript"
            elif el >= wait:
                event = "idle"
            if event:
                break
            await asyncio.sleep(0.25)
        entries = [e for e in r.entries if e["n"] > since][:MAX_ENTRIES]
        out = {"event": event, "id": r.id, "state": r.state, "label": r.label, "mode": "talk",
               "elapsed_s": round(r.elapsed()), "entries": entries,
               "last": entries[-1]["n"] if entries else since,
               "more": bool(entries) and entries[-1]["n"] < r.seq,
               "tail": r.tail(), "device": r.device()}
        if over:
            out["end_reason"] = r.end_reason
        return web.json_response(out)

    async def cli(self, req):
        if req.query.get("token") != self.cli_token:
            return web.json_response({"error": "unauthorized"}, status=401)
        path = req.path
        if path == "/session" and req.method == "POST":
            return await self.create(await req.json())
        sid = (req.query.get("id") or "").upper()
        if not ID_RE.match(sid):
            return web.json_response({"error": "need ?id= (4 characters)"}, status=400)
        r = self.rooms.get(sid)
        if not r:
            return web.json_response({"error": "no such session"}, status=404)
        if path == "/status":
            return web.json_response(r.meta())
        if path == "/watch":
            return await self.watch(req, r)
        if path == "/speak" and req.method == "POST":
            return await self.speak(req, r)
        if path == "/set" and req.method == "POST":
            return self.set(r, await req.json())
        if path == "/stop" and req.method == "POST":
            r.end("stopped by Claude")
            return web.json_response({"ok": True, "state": r.state})
        if path == "/transcript":
            if req.query.get("batch"):
                return web.json_response({"error": "local mode keeps no audio for a batch pass"}, status=400)
            return web.json_response({"id": r.id, "label": r.label, "state": r.state, "entries": r.entries})
        return web.json_response({"error": f"{path} isn't available in local mode"}, status=404)

    async def create(self, body):
        if body.get("mode", "listen") != "talk":
            return web.json_response({"error": "local mode has talk sessions only: start --mode talk"}, status=400)
        if body.get("archive"):
            return web.json_response({"error": "local mode keeps no audio: drop --archive"}, status=400)
        hold = body.get("hold_s")
        if hold is not None and not 0 <= float(hold) <= HOLD_MAX_S:
            return web.json_response({"error": "the turn wait must be 0-10s"}, status=400)
        keyterms = [str(k).strip() for k in body.get("keyterms") or [] if str(k).strip()][:100]
        r = Room(self, str(body.get("label") or ""), keyterms, None if hold is None else float(hold))
        while r.id in self.rooms:
            r.id = "".join(secrets.choice(ID_ALPHABET) for _ in range(4))
        self.rooms[r.id] = r
        print(f"---- session {r.id} {r.label}: tap Talk on the page", flush=True)
        if self.room and self.room.audio_on:
            self.show()         # he is talking in there: the new room waits in the list
        else:
            self.enter(r)
        return web.json_response({"id": r.id, "state": "armed", "mode": "talk"})

    def set(self, r, body):
        if "hold_s" not in body and "isolate" not in body:
            return web.json_response({"ok": False, "error": "nothing to set: give hold_s or isolate"}, status=400)
        if body.get("isolate"):
            return web.json_response({"ok": False, "error": "local mode has no voice isolation"}, status=400)
        out = {"ok": True}
        if "isolate" in body:
            out["isolate"] = False
        if "hold_s" in body:
            s = float(body["hold_s"])
            if not 0 <= s <= HOLD_MAX_S:
                return web.json_response({"ok": False, "error": "the turn wait must be 0-10s"}, status=400)
            r.hold_s = out["hold_s"] = s
            r.add("setting", text=f"Claude set the turn wait to {s:g}s")
            self.show()
        return web.json_response(out)

    async def housekeeping(self):
        while True:
            await asyncio.sleep(5)
            self.expire()

    def expire(self):
        """No room times out while the page is open, whichever one it is in: Louie or Claude ends them."""
        now = time.monotonic()
        for r in list(self.rooms.values()):
            gone_s = 0 if self.page else now - max(self.page_gone_at, r.created_at)
            if r.state == "armed" and gone_s > ARMED_TTL_S:
                r.state = "expired"
                r.end_reason = "nobody opened the room"
            elif r.state == "live" and gone_s > DEVICE_GONE_S:
                r.end("the page was closed for 5 minutes")
            sp = r.speaking
            if sp and sp.gen_done and not sp.paused and now - sp.moved_at > PLAY_STUCK_S:
                self.finish(sp, "interrupted", "the page stopped playing: its speaker may need a reload")

    # --- app -----------------------------------------------------------------

    def app(self):
        app = web.Application()

        async def health(_):
            return web.json_response({"ok": True, "local": True, "page_open": self.page is not None,
                                      "secrets": {"CLI_TOKEN": True}})

        async def page(_):
            return web.FileResponse(os.path.join(HERE, "page.html"))

        app.router.add_get("/health", health)
        app.router.add_get("/", page)
        app.router.add_get("/favicon.ico", lambda _: web.Response(status=204))
        app.router.add_get("/ws", self.page_socket)
        for path in ("/session", "/status", "/watch", "/speak", "/set", "/stop", "/transcript",
                     "/note", "/call", "/hangup", "/pair", "/audio"):
            app.router.add_route("*", path, self.cli)

        async def start(_):
            asyncio.ensure_future(self.housekeeping())
        app.on_startup.append(start)
        return app


def load_tokens():
    path = os.path.join(STATE, "local-server.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        tokens = {"cli_token": secrets.token_urlsafe(24), "device_token": secrets.token_urlsafe(24)}
        os.makedirs(STATE, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(tokens, fh)
        os.chmod(path, 0o600)
        return tokens


def load_voice():
    """What the page last chose, or {}."""
    try:
        with open(os.path.join(STATE, VOICE_FILE), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def refuse_power_throttling():
    """Windows runs a windowless process on its slow cores, which makes speech 3x slower than it need be."""
    import ctypes
    from ctypes import wintypes

    class PowerThrottling(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    state = PowerThrottling(1, 1, 0)       # control execution speed, and don't throttle it
    process_power_throttling = 4
    if not kernel32.SetProcessInformation(kernel32.GetCurrentProcess(), process_power_throttling,
                                          ctypes.byref(state), ctypes.sizeof(state)):
        print("couldn't turn off Windows power throttling: speech may be slow", flush=True)


def load_models(**voice):
    if sys.platform == "win32":
        refuse_power_throttling()
    t = time.time()
    models = engines.Vad(), engines.TurnEnd(), engines.Stt(), engines.Tts(**voice)
    print(f"models loaded in {time.time() - t:.1f}s", flush=True)
    return models


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    tokens = load_tokens()
    server = Server(load_models(**load_voice()), tokens)
    print(f"page:  http://127.0.0.1:{args.port}/#k={tokens['device_token']}")
    print(f"CLI:   setup.sh --local --endpoint <URL that reaches port {args.port}> --token {tokens['cli_token']}",
          flush=True)
    web.run_app(server.app(), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
