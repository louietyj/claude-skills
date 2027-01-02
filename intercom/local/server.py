#!/usr/bin/env python3
"""intercom's local server: talk mode on one computer, with open speech models.

A browser page on this computer holds the mic and plays Claude's voice. Its
audio comes here over a websocket, where FireRedVAD, Smart Turn and Parakeet
turn it into the relay's numbered entries, and Chatterbox speaks Claude's lines.
The `intercom` CLI talks to this server exactly as it talks to the relay
(the routes it uses, with the same shapes), so Claude's side doesn't change.

    python server.py [--host 127.0.0.1] [--port 8765]

It prints the page's address and the CLI's token on start.
"""

import argparse
import asyncio
import functools
import json
import math
import os
import re
import secrets
import sys
import threading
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
BARGE_PAUSE_S = 0.5           # this much of Louie's voice pauses Claude
BARGE_RESUME_S = 2            # ...and this much quiet with no words resumes it
# Not the relay's 2 live words or 1 finished: Parakeet writes "Okay." for a noise.
BARGE_IN_WORDS = 3            # words that stop Claude (Pipecat's example); fewer are taken for noise
BARGE_IN_ALWAYS = {"stop", "wait", "hold", "pause", "enough", "quiet", "shut", "no", "nope", "nevermind",
                   "actually"}    # ...but one of these is enough (from Vapi's default interruptionPhrases)
VOICE_RESUME_WAIT_S = 30      # a pause this long ends the line as interrupted
HOLD_MAX_S = 10
TALK_HOLD_S = 0
WATCH_MAX_S = 590
MAX_ENTRIES = 400
SPEAK_KEEPALIVE_S = 5
SPEAK_KEPT = 20
ARMED_TTL_S = 15 * 60
DEVICE_GONE_S = 5 * 60
PAGE_SEEN_S = 90              # the room list polls every 3 s, but once a minute in a background tab
PAGE_BACK_S = 5               # a page that left a room counts as open this long, until it does
NOTE_MAX = 120
NOT_NEWS = {"note", "said", "setting", "net"}
ID_ALPHABET = "ACDEFGHJKLMNPQRTUVWXY34679"
ID_RE = re.compile(r"^[ACDEFGHJKLMNPQRTUVWXY34679]{4}$")

# Local choices with no tuned precedent: tune them live.
TURN_END_P = 0.5              # Smart Turn's own threshold
TURN_END_FALLBACK_S = 3       # silence that ends a turn whatever Smart Turn says (Soniox's max_endpoint_delay)
TURN_GRACE_S = 0.6            # the least a turn waits, whatever the turn wait: Smart Turn takes short pauses for the end
NOISE_WAIT_S = 1.5            # after the turn wait, what sounds without words may add to it
VAD_START_S = 0.1             # how late the VAD says that voice started
VAD_STOP_S = 0.2              # ...and that it stopped
PRE_SPEECH_S = 0.5            # audio before the voice starts, for Smart Turn and Parakeet (Pipecat's)
STRETCH_MAX_S = 300           # a longer turn is transcribed in pieces: memory grows with the square of the length
PIECE_SLACK_S = 0.2           # how far a word's time may move between two transcriptions of it
FINAL_TAIL_S = 0.5            # how much of the quiet after a turn its final transcription gets: 3 s of it gave made-up words
FINAL_SHORT = 2 / 3           # a final text with under this share of the live one's words is flagged to Claude
PARTIAL_EVERY_S = 0.5         # how often Parakeet re-transcribes the open utterance
PARTIAL_WINDOW_S = 10         # ...over at most its last this-many seconds
DRAFT_EVERY_S = 0.5           # the least time between two of the final transcriber's passes over the open turn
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
        heard = sum(end <= self.heard + int(0.05 * self.rate) for _, _, end in self.words)
        starts = [w.start() for w in re.finditer(r"\S+", self.text)] + [len(self.text)]
        return self.text[:starts[heard]].rstrip(), self.text[starts[heard]:]

    def word_start(self, pos):
        """The start of the word playing at `pos`: a resume repeats it whole, as a buffering player does."""
        for _, s, e in self.words:
            if s <= pos < e:
                return s
        return min(pos, len(self.audio))


class Turn:
    """What Louie says until the turn wait is over. Its text can come later, once he has begun the next."""

    def __init__(self):
        self.t = None               # when its first word was said
        self.words_until = 0.0      # and its last
        self.parts = {}             # its text by stretch of audio, each transcribed whole: one, unless it
        self.confs = {}             # ...outgrew STRETCH_MAX_S or he left in between
        self.pieces = {}            # when each piece of a stretch that had words did, in seconds into it
        self.finals = {}            # the final transcriber's text of each stretch, if there is one
        self.finalizing = {}        # ...the task that makes it, and the event that stops it
        self.drafts = {}            # ...and its text of the stretch so far, for the page
        self.live = {}              # Parakeet's text of each utterance not transcribed yet
        self.decoding = 0
        self.stretch = 0
        self.before = []            # the stretch's chunks up to the open utterance (or to `pre`)

    def new_stretch(self):
        self.stretch += 1
        self.before = []

    def text(self):
        done = [self.finals.get(s) or self.parts.get(s, "") for s in sorted({*self.parts, *self.finals})]
        return norm_text(" ".join([*done, *self.live.values()]))

    def draft(self):
        texts = [self.finals.get(s) or self.drafts.get(s) for s in sorted({*self.drafts, *self.finals})]
        return " ".join(filter(None, texts))

    def finalized(self):
        return all(task.done() for task, _ in self.finalizing.values())

    def ready(self):
        return not self.decoding and self.finalized()


class Room:
    """One session: the relay's Durable Object, for talk mode alone. Several can be open; the page is in one at most."""

    def __init__(self, server, label, keyterms, hold_s):
        self.server = server
        self.id = "".join(secrets.choice(ID_ALPHABET) for _ in range(4))
        self.label = label
        self.keyterms = keyterms
        self.hold_s = TALK_HOLD_S if hold_s is None else hold_s
        self.hold_chosen = hold_s is not None       # until then, the page's remembered wait may seed it
        self.state = "armed"
        self.created_at = time.monotonic()
        self.started = None
        self.end_reason = None
        self.entries = []
        self.seq = 0
        self.news_seq = 0
        self.speaking = None
        self.speak_calls = {}       # rid -> future of the outcome, the last SPEAK_KEPT
        self.audio_on = False       # the page has taken the audio
        self.audio_since = None     # by the wall clock, in ms
        self.mic_silent_at = None   # since when the page's mic has given pure zeros
        self.last_note = None
        self.left_at = None         # when audio was left or dropped, for the device line
        self.left_why = None
        self.waiting = None         # what Claude said while he was in another room, or in none, for his return
        self.last_audio = None
        self.turns = [Turn()]       # the closed ones still waiting for their text, then the open one
        self.close_timer = None     # closes the open one at `close_at`, by elapsed()
        self.close_at = 0.0
        self.partial_at = 0.0
        self.partial_busy = False
        self.draft_at = 0.0
        self.draft_due = False      # he has said more since the last draft began
        self.draft_stop = None      # stops the one being made
        self.utterance = 0          # counts them
        self.reset_listening()

    @property
    def turn(self):
        return self.turns[-1]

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
        text = self.unfinished()
        return {"spk": 1, "text": self.drafted() or text} if text else None

    def unfinished(self):
        return " ".join(filter(None, (turn.text() for turn in self.turns)))

    def drafted(self):
        return " ".join(filter(None, (turn.draft() for turn in self.turns)))

    def show_tail(self):
        """The page shows only the transcriber that writes the final text, so he sees what is going wrong."""
        text = self.drafted() if self.server.final else (self.tail() or {}).get("text", "")
        self.to_page({"type": "tail", "text": text})

    def device(self):
        srv = self.server
        here = srv.page and srv.room is self
        d = {"screens": ["local"] if here else [], "audio": None, "transcriber": "open"}
        if srv.page and not here:
            d["in_room"] = srv.room.id
        elif not srv.page and srv.page_open():
            d["on_list"] = True
        elif self.audio_on and here:
            d["audio"] = "local"
            d["last_audio_s"] = round(time.monotonic() - self.last_audio) if self.last_audio else None
            if self.mic_silent_at:
                d["mic_silent_s"] = round(time.monotonic() - self.mic_silent_at)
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
        self.audio_since = round(time.time() * 1000)
        self.mic_silent_at = None
        self.left_at = self.left_why = None
        self.last_audio = None
        self.add("event", text=text + ("; your waiting message plays now" if self.waiting else ""))
        if self.speaking and self.speaking.paused == "drop":
            self.server.resume(self.speaking)
        if self.waiting:
            asyncio.ensure_future(self.server.play_message(self))

    def message_outcome(self, out):
        drop = ("turns", "spoken", "unspoken") if out.get("status") == "done" else ("turns",)
        self.add("event", text="your waiting message: " + json.dumps(
            {k: v for k, v in out.items() if k not in drop}, ensure_ascii=False))

    def lose_audio(self, why):
        """`left`: he paused or switched rooms; `dropped`: the page went away. A line in progress waits for it."""
        if not self.audio_on:
            return
        self.audio_on, self.audio_since = False, None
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
            self.add("event", text="Louie left audio: nothing is heard until he turns it back on. What you `speak` "
                                   "now waits for him as a message, and his page marks the room")

    def end(self, reason):
        if self.state in ("ended", "expired"):
            return
        if self.speaking:
            self.server.finish(self.speaking, "interrupted", reason=f"session ended: {reason}")
        self.stop_close_timer()
        for turn in self.turns:     # no time for a last decode: the live text will do
            self.add_turn(turn)
        self.turns = [Turn()]
        self.reset_listening()
        if self.waiting:
            self.message_outcome({"status": "not_delivered", "reason": f"session ended: {reason}",
                                  "spoken": "", "unspoken": self.waiting["text"]})
            self.waiting = None
        self.state = "ended"
        self.end_reason = reason
        self.audio_on, self.audio_since = False, None
        self.add("event", text=f"session ended: {reason}")
        self.to_page({"type": "ended"})
        self.server.show_rooms()

    def set_hold(self, s, who):
        self.hold_s, self.hold_chosen = s, True
        self.add("setting", text=f"{who} set the turn wait to {s:g}s")
        self.to_page(self.settings_view())

    # --- what the page is told -------------------------------------------------

    def settings_view(self):
        return {"type": "settings", "hold_ms": round(self.hold_s * 1000)}

    def audio_view(self):
        return {"type": "room", "audio": "local" if self.audio_on else None, "mine": self.audio_on, "call": None,
                "since": self.audio_since, "now": round(time.time() * 1000)}

    def log_view(self):
        sp = self.speaking
        return {"type": "log", "entries": [e for e in self.entries if e["kind"] in ("turn", "said")][-50:],
                "line": sp and {"text": sp.text, "begun": sp.begun(), "t": round(self.elapsed())}}

    # --- listening -----------------------------------------------------------

    def reset_listening(self):
        """The mic's state only: a turn still being decoded or held closes by itself."""
        self.in_speech = False
        self.silence_s = 0.0
        self.utt = []               # chunks of the open utterance, pre-speech included
        self.turn_end_task = None
        self.pre = []               # rolling pre-speech audio
        self.turn.new_stretch()
        self.stop_draft()
        self.run_from = None        # this voice run's start, for barge-in
        self.run_quiet = 0.0

    def decoding(self):
        return not all(turn.ready() for turn in self.turns)

    def turn_open(self):
        return bool(self.in_speech or self.utt or self.decoding() or any(turn.parts for turn in self.turns))

    def add_turn(self, turn):
        text = turn.text()
        conf = [c for s, c in turn.confs.items() if c is not None and not turn.finals.get(s)]
        if not re.search(r"[A-Za-z0-9]", text):
            return
        if self.too_short_to_stop(text):
            self.add("net", text=f'taken for noise while Claude was speaking: "{text}"')
            return
        self.barge_in(text)
        fields = {"spk": 1, "text": text}
        if conf:
            fields["conf"] = round(sum(conf) / len(conf), 2)
        self.add("turn", t=turn.t, **fields)
        fast = norm_text(" ".join(turn.parts.values()))
        if len(words(text)) < FINAL_SHORT * len(words(fast)):
            self.add("net", text=f'that may be missing words: a second transcriber heard "{fast}"')

    def stop_close_timer(self):
        if self.close_timer:
            self.close_timer.cancel()
            self.close_timer = None

    def close_turn_at(self, at):
        """The open turn closes then, unless he speaks first. It doesn't wait for its text: with a slow
        model he would be talking again before that came, and one turn would swallow all he says."""
        self.stop_close_timer()
        self.close_at = at
        if at <= self.elapsed():
            self.close_turn()
        else:
            self.close_timer = asyncio.get_running_loop().call_later(at - self.elapsed(), self.close_turn)

    def close_turn(self):
        self.stop_close_timer()
        self.turns.append(Turn())
        self.add_ready_turns()

    def add_ready_turns(self):
        """In the order he said them, so a turn also waits for the text of those before it."""
        while len(self.turns) > 1 and self.turns[0].ready():
            self.add_turn(self.turns.pop(0))
        self.show_tail()

    def noise_over_at(self):
        """Until when sounds without words may keep the open turn from closing."""
        return self.turn.words_until + self.hold_s + NOISE_WAIT_S

    def heard_noise(self):
        """The last utterance had no words, so the open turn doesn't wait for more after it."""
        if self.utt or self.turn.decoding:
            return
        if self.turn.parts:
            self.close_turn_at(min(self.close_at, self.noise_over_at()))
        elif not self.server.final:     # which may yet hear words in it
            self.stop_close_timer()
            self.turns[-1] = Turn()

    def on_audio(self, pcm):
        """16 kHz float32 from the page, any length; processed in 32 ms chunks."""
        self.last_audio = time.monotonic()
        buf = np.concatenate([self.server.carry, pcm]) if len(self.server.carry) else pcm
        n = len(buf) // CHUNK * CHUNK
        self.server.carry = buf[n:]
        for i in range(0, n, CHUNK):
            self.on_chunk(buf[i:i + CHUNK])

    def on_chunk(self, chunk):
        was, self.in_speech = self.in_speech, self.server.vad.speaking(chunk)
        self.barge_hop(self.in_speech)
        if self.utt:
            self.utt.append(chunk)
        else:
            self.pre.append(chunk)
            if len(self.pre) > int((PRE_SPEECH_S + VAD_START_S) / CHUNK_S):
                oldest = self.pre.pop(0)
                if self.turn.before:
                    self.turn.before.append(oldest)
            if not self.in_speech:
                return
            self.utt, self.pre = self.pre, []
            self.utterance += 1
            self.stop_close_timer()
        if self.in_speech:
            if self.turn_end_task:
                self.turn_end_task.cancel()
                self.turn_end_task = None
            self.draft_due = True
            self.maybe_partial()
        elif was:
            self.silence_s = VAD_STOP_S
            self.turn_end_task = asyncio.ensure_future(self.judge_turn_end())
        else:
            self.silence_s += CHUNK_S
            if self.silence_s >= TURN_END_FALLBACK_S:
                self.end_utterance()
        self.maybe_draft()

    async def judge_turn_end(self):
        audio = np.concatenate(self.turn.before + self.utt)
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
        turn = self.turn
        turn.decoding += 1
        asyncio.ensure_future(self.decode(audio, self.elapsed() - len(audio) / RATE, turn, turn.stretch, turn.before,
                                          self.utterance))
        if self.server.final:
            quiet_s = 0 if self.in_speech else max(0, self.silence_s - FINAL_TAIL_S)
            whole = np.concatenate(turn.before + self.utt)
            self.finalize(turn, whole[:len(whole) - int(quiet_s * RATE)])
        turn.before, self.utt, self.silence_s, self.turn_end_task = turn.before + self.utt, [], 0.0, None
        if len(turn.before) * CHUNK_S > STRETCH_MAX_S:
            turn.new_stretch()
        self.close_turn_at(self.elapsed() + max(self.hold_s, TURN_GRACE_S))

    def finalize(self, turn, audio):
        """Transcribes the stretch so far for good, at once: a draft of it is stopped. If he goes on, the
        next call replaces this one."""
        stretch, t = turn.stretch, self.elapsed() - len(audio) / RATE + PRE_SPEECH_S
        turn.finals.pop(stretch, None)
        self.stop_draft()
        if stretch in turn.finalizing:
            replaced, stop_replaced = turn.finalizing[stretch]
            replaced.cancel()
            stop_replaced.set()
        stop = threading.Event()

        async def go():
            try:
                text = await self.server.run("tts", self.server.final.transcribe, audio, stop.is_set)
            except Exception as e:  # noqa: BLE001 -- Parakeet's text stands
                self.add("event", text=f"the final transcription failed: {e}")
                return
            turn.finals[stretch] = text
            if turn.t is None:
                turn.t = max(0, t)
        task = asyncio.ensure_future(go())
        turn.finalizing[stretch] = task, stop
        task.add_done_callback(lambda _: self.add_ready_turns())

    def stop_draft(self):
        self.draft_due = False
        if self.draft_stop:
            self.draft_stop.set()

    def maybe_draft(self):
        """Shows the page the turn so far, as the final transcriber hears it. One pass at a time, each over
        all there is by then, and none while Claude speaks: they would take turns with its voice."""
        now, turn, stretch = time.monotonic(), self.turn, self.turn.stretch
        if (not self.server.final or not self.utt or not self.draft_due or self.draft_stop or self.speaking
                or now - self.draft_at < DRAFT_EVERY_S or not all(t.finalized() for t in self.turns)):
            return
        self.draft_at, self.draft_due, self.draft_stop = now, False, threading.Event()
        audio = np.concatenate(turn.before + self.utt)

        async def go():
            try:
                text = await self.server.run("tts", self.server.final.transcribe, audio, self.draft_stop.is_set)
                if text is not None:
                    turn.drafts[stretch] = text
                    self.show_tail()
            except Exception as e:  # noqa: BLE001 -- the final pass reports it, if it fails too
                print(f"draft failed: {e}", flush=True)
            finally:
                self.draft_stop = None
        asyncio.ensure_future(go())

    async def decode(self, audio, t, turn, stretch, before, utterance):
        """`t`: when the audio starts. The words can start much later, after a minute of rustling.

        A turn is transcribed as one clip. If he had paused and went on, `before` is what came first:
        this audio alone only tells whether there were words, as a fragment of a sentence is misheard.
        But Parakeet can skip a lone word after a pause, so the whole counts only if it has something
        wherever a piece had words. If the live text had some, the piece itself is transcribed only
        if the whole falls short.
        """
        at, pieces = len(before) * CHUNK_S, turn.pieces.setdefault(stretch, [])
        surely_words = len(turn.live.get(utterance, "").split()) > 2
        stt = functools.partial(self.server.run, "stt", self.server.stt.transcribe)

        def covers(times):
            return all(any(a <= w <= b for w in times or ()) for a, b in pieces)
        text, whole = "", ("", None, None)
        try:
            if before and surely_words:
                whole = await stt(np.concatenate([*before, audio]), self.keyterms)
                times = [w - at for w in whole[2] or () if w >= at]
                if times and covers(whole[2]):
                    text, conf = whole[:2]
            if not text:
                text, conf, times = await stt(audio, self.keyterms)
                if text and before and not surely_words:
                    whole = await stt(np.concatenate([*before, audio]), self.keyterms)
        except Exception as e:  # noqa: BLE001 -- a failed decode loses one utterance, not the session
            self.add("event", text=f"speech recognition failed: {e}")
        turn.decoding -= 1
        if self.state != "live":
            return
        if text:
            if not turn.parts:
                turn.t = max(0, t + times[0])
            turn.words_until = t + times[-1]
            pieces.append((at + times[0] - PIECE_SLACK_S, at + times[-1] + PIECE_SLACK_S))
            if whole[0] and covers(whole[2]):
                turn.parts[stretch], turn.confs[stretch] = whole[:2]
            else:
                turn.parts[stretch] = f"{turn.parts.get(stretch, '')} {text}".strip()
                turn.confs[stretch] = conf
        turn.live.pop(utterance, None)
        self.barge_in(self.unfinished())
        if turn is self.turn and not text:
            self.heard_noise()
        self.add_ready_turns()

    def maybe_partial(self):
        now = time.monotonic()
        if self.partial_busy or now - self.partial_at < PARTIAL_EVERY_S:
            return
        self.partial_at, self.partial_busy = now, True
        extra = max(0, len(self.utt) - int(PARTIAL_WINDOW_S / CHUNK_S))
        audio = np.concatenate(self.utt[extra:])
        heard_s, until, utterance = len(audio) / RATE, self.elapsed(), self.utterance
        t = until - heard_s

        async def go():
            """The answer can come seconds late, behind a long decode: it is about `until`, not now."""
            try:
                text, _, times = await self.server.run("stt", self.server.stt.transcribe, audio, self.keyterms)
                if not self.utt or self.utterance != utterance:
                    return
                turn = self.turn
                turn.live[utterance] = text
                if text and not turn.parts:
                    turn.t = max(0, t + times[0])
                self.show_tail()
                self.barge_in(self.unfinished())
                # Rustling and breath keep the VAD going, so what he said must not wait for them to stop.
                if text and heard_s - times[-1] >= TURN_END_FALLBACK_S:
                    self.end_utterance()
                elif not text:
                    self.utt = self.utt[extra:]
                    if (turn.parts and not turn.decoding and heard_s >= PRE_SPEECH_S + NOISE_WAIT_S
                            and self.noise_over_at() <= until):
                        self.close_turn()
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
                self.run_from = time.monotonic() - VAD_START_S
            elif not sp.paused and time.monotonic() - self.run_from >= BARGE_PAUSE_S:
                self.server.pause(sp, "voice")
        else:
            self.run_from = None
            self.run_quiet += CHUNK_S
            if (sp.paused == "voice" and self.run_quiet >= BARGE_RESUME_S and not self.tail()
                    and not self.decoding()):
                paused = time.monotonic() - sp.paused_at
                self.server.resume(sp)
                self.add("net", text=f"Louie's voice paused Claude for {paused:.1f}s, then no words came: resumed")

    def too_short_to_stop(self, text):
        """Claude is speaking, and these words are too few to stop it."""
        sp = self.speaking
        return bool(sp and sp.barge_in and len(text.split()) < BARGE_IN_WORDS      # "Mm-mm-mm." is one word
                    and not BARGE_IN_ALWAYS & set(words(text.lower())))

    def barge_in(self, text):
        sp = self.speaking
        if sp and sp.barge_in and not self.too_short_to_stop(text):
            self.server.finish(sp, "interrupted", reason="Louie spoke")


class Server:
    def __init__(self, models, tokens):
        self.vad, self.turn_end, self.stt, self.tts, self.final = models     # `final` can be None
        self.cli_token = tokens["cli_token"]
        self.device_token = tokens["device_token"]
        self.rooms = {}
        self.room = None            # the one the page is in: its mic and speaker are that room's alone
        self.page = None            # its socket while it is in a room
        self.page_seen = time.monotonic()       # when it last held a socket, or asked for the room list
        self.carry = np.zeros(0, np.float32)
        # The voice and the final transcriber take turns on "tts": on a Mac both run on MLX, on one GPU.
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

    def page_open(self):
        return self.page is not None or time.monotonic() - self.page_seen < PAGE_SEEN_S

    def list_rooms(self):
        now = time.monotonic()
        rooms = [{"id": r.id, "label": r.label, "mode": "talk", "state": r.state, "age_s": round(now - r.created_at),
                  "wants": r.waiting is not None} for r in self.rooms.values() if r.state in ("armed", "live")]
        return sorted(rooms, key=lambda r: r["age_s"])

    def show_rooms(self):
        self.to_page({"type": "rooms", "sessions": self.list_rooms()})

    async def join(self, ws, r, m):
        """The page is in this room from its hello, not from the socket's opening: it races several to reconnect."""
        old, self.page = self.page, ws
        if self.room is not r:
            if self.room:
                self.room.lose_audio("left")
            self.room = r
        elif old is not None:
            r.lose_audio("dropped")         # the mic was the old socket's
        self.vad.reset()
        self.carry = np.zeros(0, np.float32)
        hold = m.get("hold_ms")
        if not r.hold_chosen and hold is not None and 0 <= hold <= HOLD_MAX_S * 1000 and hold != r.hold_s * 1000:
            r.set_hold(hold / 1000, "Louie's page")
        self.to_page(r.settings_view())
        self.to_page(r.log_view())
        self.to_page(self.voice_view())
        self.show_rooms()
        if r.last_note:
            text, at = r.last_note
            self.to_page({"type": "note", "text": text, "age_ms": round((time.monotonic() - at) * 1000)})
        if m.get("holding"):
            r.take_audio()
        self.to_page(r.audio_view())
        if old is not None and not old.closed:      # last: a dead page is slow to answer
            await old.close(code=4001, message=b"replaced by a newer page")

    async def page_socket(self, req):
        if req.query.get("k") != self.device_token:
            return web.json_response({"error": "unauthorized"}, status=401)
        r = self.rooms.get((req.query.get("id") or "").upper())
        if not r or r.state not in ("armed", "live"):
            return web.json_response({"error": "no such session"}, status=410)
        ws = web.WebSocketResponse(heartbeat=5, compress=False)     # compressed messages can overtake each other
        await ws.prepare(req)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    m = json.loads(msg.data)
                    if m.get("type") == "hello":
                        await self.join(ws, r, m)
                    elif self.page is ws:
                        self.page_message(r, m)
                elif msg.type == WSMsgType.BINARY and self.page is ws and r.state == "live" and r.audio_on:
                    r.on_audio(np.frombuffer(msg.data, np.int16).astype(np.float32) / 32768)
        finally:
            if self.page is ws:
                # Closed, or back on the list, which asks for the rooms at once.
                self.page, self.page_seen = None, time.monotonic() - PAGE_SEEN_S + PAGE_BACK_S
                r.lose_audio("dropped")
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

    def page_message(self, r, m):
        kind = m.get("type")
        if kind == "voice":
            asyncio.ensure_future(self.set_voice(m))
        elif r.state in ("ended", "expired"):
            pass
        elif kind == "take":
            r.take_audio()
            self.to_page(r.audio_view())
        elif kind == "leave":
            r.lose_audio("left")
            self.to_page(r.audio_view())
        elif kind == "skip" and r.speaking:         # he read the rest: to Claude it is done, not cut off
            self.finish(r.speaking, "done", skipped=True)
        elif kind == "stop":
            r.end("stopped on the device")
        elif kind == "set" and 0 <= m.get("hold_ms", -1) <= HOLD_MAX_S * 1000:
            r.set_hold(m["hold_ms"] / 1000, "Louie")
        elif kind == "mic":
            silent = m.get("state") == "silent"
            r.mic_silent_at = (r.mic_silent_at or time.monotonic()) if silent else None
        elif kind == "played":
            sp = r.speaking
            if sp and m.get("sid") == sp.sid:
                heard = sp.resume_from + int(m.get("pos", 0))
                if heard > sp.heard:
                    sp.heard, sp.moved_at = heard, time.monotonic()
                    self.to_page({"type": "begun", "words": sp.begun()})
                if m.get("ended") and sp.gen_done and not sp.paused and sp.heard >= len(sp.audio) - sp.rate // 20:
                    self.finish(sp, "done")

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

    def finish(self, sp, status, reason=None, skipped=False):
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
        if skipped:
            out["skipped"] = True
        if status == "interrupted" or skipped:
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
            else:
                self.to_page({"type": "unsaid"})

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
        text = (body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "nothing to say"}, 400
        if r.state != "live":
            return {"ok": False, "error": f"session is {r.state}"}, 409
        if r.speaking:
            return {"ok": False, "error": "already speaking"}, 409
        since = body.get("since")
        if isinstance(since, int):
            newer = [{"n": e["n"], "text": e["text"]} for e in r.entries if e["n"] > since and e["kind"] == "turn"]
            if newer:
                return {"status": "not_spoken", "reason": "Louie said something you haven't read",
                        "spoken": "", "unspoken": text, "turns": newer}, 200
        if not (self.page and self.room is r and r.audio_on):
            # One line waits until he is back, and the list of rooms marks this one.
            r.waiting = {"text": text, "barge_in": body.get("barge_in", True), "since": r.seq}
            self.show_rooms()
            return {"status": "queued", "spoken": "", "unspoken": text}, 200
        tail = r.tail()
        if tail:
            return {"status": "not_spoken", "reason": "Louie is talking", "spoken": "", "unspoken": text,
                    "heard_so_far": tail["text"]}, 200
        self.next_sid += 1
        sp = Speech(r, self.next_sid, text, body.get("barge_in", True) is not False, self.tts.rate, self.tts.speed)
        r.speaking = sp
        r.stop_draft()
        self.to_page({"type": "line", "text": text, "t": round(r.elapsed())})
        self.to_page({"type": "tts_start", "sid": sp.sid, "rate": sp.rate})
        asyncio.ensure_future(self.generate(sp, self.tts.split(norm_text(text))))
        return await sp.outcome, 200

    async def play_message(self, r):
        """How it went comes back as an event, in `speak`'s own terms: that call is long over."""
        body, r.waiting = r.waiting, None
        self.show_rooms()
        out, _ = await self.speak_outcome(r, body)
        if out.get("status") != "queued":
            r.message_outcome(out)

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
        if path == "/note" and req.method == "POST":
            return self.note(r, norm_text((await req.json()).get("text")))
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
        print(f"---- session {r.id} {r.label}: join it on the page", flush=True)
        self.show_rooms()
        return web.json_response({"id": r.id, "state": "armed", "mode": "talk"})

    def note(self, r, text):
        if not text or len(text) > NOTE_MAX:
            return web.json_response({"ok": False, "error": f"a note is 1-{NOTE_MAX} characters"}, status=400)
        if r.state not in ("armed", "live"):
            return web.json_response({"ok": False, "error": f"session is {r.state}"}, status=409)
        delivered = self.page is not None and self.room is r
        r.last_note = text, time.monotonic()        # shown when he joins, if he isn't in the room
        r.to_page({"type": "note", "text": text})
        e = r.add("note", text=text, delivered=delivered)
        return web.json_response({"ok": True, "delivered": delivered, "n": e["n"]})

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
            out["hold_s"] = s
            r.set_hold(s, "Claude")
        return web.json_response(out)

    async def housekeeping(self):
        while True:
            await asyncio.sleep(5)
            self.expire()

    def expire(self):
        """No room times out while the page is open, whichever one it is in: Louie or Claude ends them."""
        now = time.monotonic()
        for r in list(self.rooms.values()):
            gone_s = 0 if self.page_open() else now - max(self.page_seen, r.created_at)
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
            return web.json_response({"ok": True, "local": True, "page_open": self.page_open(),
                                      "secrets": {"CLI_TOKEN": True}})

        fresh = {"cache-control": "no-store"}       # so a reload after a `git pull` gets the new one

        async def page(_):
            """The relay's page, with this server's engine.js on top."""
            with open(os.path.join(HERE, "..", "page", "page.html"), encoding="utf-8") as fh:
                html = fh.read().replace("<!-- engine -->", '<script src="/engine.js"></script>')
            return web.Response(text=html, content_type="text/html", headers=fresh)

        async def engine(_):
            return web.FileResponse(os.path.join(HERE, "engine.js"), headers=fresh)

        async def armed(req):
            if req.query.get("k") != self.device_token:
                return web.json_response({"error": "unauthorized"}, status=401)
            self.page_seen = time.monotonic()
            return web.json_response({"sessions": self.list_rooms()})

        async def gone(req):
            """The page is closing: without this, it would count as open until PAGE_SEEN_S."""
            if req.query.get("k") == self.device_token and not self.page:
                self.page_seen = time.monotonic() - PAGE_SEEN_S
            return web.Response(status=204)

        app.router.add_get("/health", health)
        app.router.add_get("/", page)
        app.router.add_get("/favicon.ico", lambda _: web.Response(status=204))
        app.router.add_get("/engine.js", engine)
        app.router.add_get("/armed", armed)
        app.router.add_post("/gone", gone)
        app.router.add_get("/device", self.page_socket)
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
    final = engines.FinalStt() if engines.FinalStt.installed() else None
    models = engines.Vad(), engines.TurnEnd(), engines.Stt(), engines.Tts(**voice), final
    print(f"models loaded in {time.time() - t:.1f}s; final text from "
          f"{'Cohere Transcribe 2' if final else 'Parakeet'}", flush=True)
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
