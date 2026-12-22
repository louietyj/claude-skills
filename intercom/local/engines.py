"""The local server's speech models, each behind a small interface so tests can swap in fakes.

Silero VAD and Smart Turn (both through Pipecat, which ships their models) and
Parakeet (speech to text, through sherpa-onnx) run on the CPU; Chatterbox (text
to speech) on the GPU if there is one. `fetch_models.py` puts the last two where
`MODELS` points.
"""

import contextlib
import functools
import os
import re

import numpy as np

MODELS = os.environ.get("INTERCOM_MODELS") or os.path.expanduser("~/.intercom/models")
VOICES = os.environ.get("INTERCOM_VOICES") or os.path.expanduser("~/.intercom/voices")
RATE = 16000          # everything heard is 16 kHz mono float32
VAD_CHUNK = 512       # Silero's window: 32 ms


class Vad:
    """Pipecat's voice detector (Silero) at Pipecat's defaults: 0.2 s of clear voice starts a run, 0.2 s without ends it.

    But for the minimum volume, off: it loses whispers, and the rest keeps coughs and sips out without it.
    """

    def __init__(self):
        from loguru import logger
        logger.disable("pipecat")
        self.reset()

    def reset(self):
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.audio.vad.vad_analyzer import VADParams
        self.analyzer = SileroVADAnalyzer(params=VADParams(min_volume=0))
        self.analyzer.set_sample_rate(RATE)

    def speaking(self, chunk):
        """Whether a voice run is on after this chunk."""
        # What analyze_audio() runs, less its hop to another thread and back 31 times a second.
        state = self.analyzer._run_analyzer((np.clip(chunk, -1, 1) * 32767).astype("<i2").tobytes())
        return state.name in ("SPEAKING", "STOPPING")


class TurnEnd:
    """Pipecat's Smart Turn v3: the probability that the speaker has finished, from the audio alone."""

    def __init__(self):
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
        self.analyzer = LocalSmartTurnAnalyzerV3()

    def prob(self, audio):
        return self.analyzer._predict_endpoint(np.asarray(audio, np.float32))["probability"]


class Stt:
    """Parakeet TDT 0.6B v2: offline recognition of one utterance at a time."""

    def __init__(self, model_dir=None, threads=4):
        import sherpa_onnx
        d = model_dir or os.path.join(MODELS, "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8")
        self.rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=f"{d}/encoder.int8.onnx", decoder=f"{d}/decoder.int8.onnx",
            joiner=f"{d}/joiner.int8.onnx", tokens=f"{d}/tokens.txt",
            model_type="nemo_transducer", num_threads=threads,
            decoding_method="modified_beam_search", hotwords_score=2.0)     # greedy search ignores hotwords
        with open(f"{d}/tokens.txt", encoding="utf-8") as fh:
            self.tokens = {line.rsplit(" ", 1)[0] for line in fh}

    def _tokenize(self, term):
        """The term in Parakeet's own subwords, longest first; "" if it can't be spelled with them."""
        rest, out = "▁" + "▁".join(term.split()), []
        while rest:
            n = next((n for n in range(len(rest), 0, -1) if rest[:n] in self.tokens), 0)
            if not n:
                return ""
            out.append(rest[:n])
            rest = rest[n:]
        return " ".join(out)

    def transcribe(self, audio, keyterms=()):
        """(text, confidence, span): the mean token probability, as the relay's turns carry, and when
        the first and last tokens were said, in seconds into the audio (None without text).

        Recognition leans towards the keyterms: a nudge, so "Krisp" can still come out "crisp".
        """
        hotwords = "/".join(filter(None, map(self._tokenize, keyterms)))
        stream = self.rec.create_stream(hotwords=hotwords) if hotwords else self.rec.create_stream()
        # Half a second of silence, as Pipecat adds: the last word gets lost or garbled if the audio ends with it.
        stream.accept_waveform(RATE, np.concatenate([audio, np.zeros(RATE // 2)]).astype(np.float32))
        self.rec.decode_stream(stream)
        r = stream.result
        probs = np.exp(np.asarray(r.ys_log_probs, np.float64)) if len(r.ys_log_probs) else None
        return (r.text.strip(), round(float(probs.mean()), 2) if probs is not None else None,
                (r.timestamps[0], r.timestamps[-1]) if len(r.timestamps) else None)


SENTENCE = re.compile(r"(?<=[.!?;:])\s+")


def sentences(text, max_words=0):
    """The text's sentences, joined into parts of up to `max_words` where they fit."""
    parts = []
    for s in filter(None, SENTENCE.split(text.strip())):
        if parts and len(parts[-1].split()) + len(s.split()) <= max_words:
            parts[-1] += " " + s
        else:
            parts.append(s)
    return parts


class Tts:
    """Resemble AI's Chatterbox, in the voice of a clip from `VOICES`.

    Nothing carries over from one call to the next, so a call gets several sentences, to say
    them as one, where the audio streams. Where it can't, one: it plays while the next is made.

    `turbo` sounds better, `nano` is faster; on a CPU both make speech slower than it
    plays. Each loads when first chosen and stays loaded. On Apple silicon it is the
    MLX port: Resemble's own package is slower than real time there, even on the GPU.
    """

    SIZES = ("nano", "turbo")
    BUILT_IN = "built-in"
    PAUSE_S = 0.15      # between sentences
    FIRST_TOKENS = 40   # 1.6 s of speech in the first piece, so the next is ready before it has played
    UNSETTLED_S = 0.1   # the end of a sped-up piece, which changes once more audio follows it

    def __init__(self, size=None, voice=None, speed=None):
        import torch
        try:
            from chatterbox.tts_turbo_mlx import ChatterboxTurboMLX, chunk_speech_cap
            self.device, self.load = "mlx", ChatterboxTurboMLX.from_local
            self.max_words = 35     # Chatterbox loses its way in long text
            # `split` has split the text. Splitting it itself, the port installs a spaCy model when first needed.
            self.pieces = lambda model, s: model.generate_stream(
                s, split_sentences=False, max_gen_len=chunk_speech_cap(s), first_chunk_tokens=self.FIRST_TOKENS)
        except ImportError:
            from chatterbox.tts_turbo import ChatterboxTurboTTS
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
            self.max_words = 0
            self.load = functools.partial(ChatterboxTurboTTS.from_local, device=self.device)
            self.pieces = lambda model, s: (model.generate(x) for x in [s])
        if self.device == "cpu":
            torch.set_num_threads(4)        # more threads than fast cores is slower
        self.rate = 24000
        self.speed = speed or 1.25
        self.loaded = {}        # size -> [model, the voice it has]
        self.use(size if size in self.sizes() else self.sizes()[0],
                 voice if voice in self.voices() else self.voices()[0])

    def sizes(self):
        """The ones `fetch_models.py` has downloaded."""
        return [s for s in self.SIZES if os.path.isdir(os.path.join(MODELS, f"chatterbox-{s}"))]

    def voices(self):
        """The clips' names, or Chatterbox's own voice if there are none."""
        try:
            names = sorted(f[:-4] for f in os.listdir(VOICES) if f.endswith(".wav"))
        except OSError:
            names = []
        return names or [self.BUILT_IN]

    def use(self, size, voice):
        fresh = size not in self.loaded
        if fresh:
            path = os.path.join(MODELS, f"chatterbox-{size}")
            self.loaded[size] = [self.load(path, nano=size == "nano"), self.BUILT_IN]
        model, has = self.loaded[size]
        if voice != has:
            model.prepare_conditionals(os.path.join(VOICES, f"{voice}.wav"))
            self.loaded[size][1] = voice
        self.size, self.voice = size, voice
        if fresh:
            self.synth("Okay, the voice is loaded and ready to talk.")      # the first run is slow

    def split(self, text):
        """The parts to `stream` one after another."""
        return sentences(text, self.max_words)

    def stream(self, sentence):
        """The part's audio in pieces, as they are made (whole, where the package can't stream).

        Chatterbox has no speed of its own, so each new piece speeds up all the audio so far and
        yields what that adds: the same samples as speeding up the whole part at once.
        Exhaust or close() it before using the voice again.
        """
        import pedalboard
        speed, made, fast, out = self.speed, np.zeros(0, np.float32), np.zeros(0, np.float32), 0
        with contextlib.closing(self.pieces(self.loaded[self.size][0], sentence)) as pieces:
            for piece in pieces:
                made = np.concatenate([made, np.asarray(piece, np.float32).reshape(-1)])
                fast = (made if speed == 1 else
                        pedalboard.time_stretch(made, self.rate, stretch_factor=speed).reshape(-1))
                settled = len(fast) - int(self.UNSETTLED_S * self.rate)
                if settled > out:
                    yield fast[out:settled]
                    out = settled
        yield np.concatenate([fast[out:], np.zeros(int(self.PAUSE_S * self.rate), np.float32)])

    def synth(self, sentence):
        return np.concatenate(list(self.stream(sentence)))
