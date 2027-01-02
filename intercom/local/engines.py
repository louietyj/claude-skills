"""The local server's speech models, each behind a small interface so tests can swap in fakes.

FireRedVAD, Smart Turn (through Pipecat, which ships its model) and Parakeet
(speech to text, through sherpa-onnx) run on the CPU; Chatterbox (text to
speech) on the GPU if there is one; Cohere Transcribe 2 (speech to text again,
for finished turns) on Apple's GPUs only. `fetch_models.py` puts the rest of the
models where `MODELS` points.
"""

import collections
import contextlib
import functools
import os
import re

import numpy as np

MODELS = os.environ.get("INTERCOM_MODELS") or os.path.expanduser("~/.intercom/models")
VOICES = os.environ.get("INTERCOM_VOICES") or os.path.expanduser("~/.intercom/voices")
RATE = 16000          # everything heard is 16 kHz mono float32
VAD_CHUNK = 512       # 32 ms
NOISE_CONF = 0.7      # one or two words less sure than this are noise: Parakeet writes "Yeah." for a cough


class Vad:
    """FireRedVAD's streaming model at its defaults: 0.08 s of voice starts a run, 0.2 s without ends it.

    Not Silero, which hears most whispers as no voice at all. And not the `fireredvad` package, which
    installs `kaldiio`, licensed for evaluation only: this is the same steps around the authors' ONNX export.
    """

    SMOOTH, SPEECH_P, START, STOP = 5, 0.5, 8, 20       # frames of 10 ms, but for the probability

    def __init__(self):
        import kaldi_native_fbank as knf
        import onnxruntime as ort
        d = os.path.join(MODELS, "fireredvad")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        self.model = ort.InferenceSession(f"{d}/fireredvad_stream_vad_with_cache.onnx", opts,
                                          providers=["CPUExecutionProvider"])
        with open(f"{d}/cmvn.ark", "rb") as fh:         # a Kaldi matrix: each feature's sum, then of squares
            sums, squares = np.frombuffer(fh.read()[-2 * 81 * 8:], "<f8").reshape(2, 81)
        self.mean = sums[:80] / sums[80]
        self.std = np.sqrt(squares[:80] / sums[80] - self.mean ** 2)
        fbank = knf.FbankOptions()
        fbank.frame_opts.dither = 0
        fbank.mel_opts.num_bins = 80
        self.new_fbank = functools.partial(knf.OnlineFbank, fbank)
        self.reset()

    def reset(self):
        self.fbank, self.frame = self.new_fbank(), 0
        self.cache = np.zeros((8, 1, 128, 19), np.float32)
        self.probs = collections.deque(maxlen=self.SMOOTH)
        self.on, self.against = False, 0                # frames in a row that say otherwise

    def speaking(self, chunk):
        """Whether a voice run is on after this chunk."""
        self.fbank.accept_waveform(RATE, np.trunc(np.clip(chunk, -1, 1) * 32767).tolist())
        ready = self.fbank.num_frames_ready
        if ready > self.frame:
            feats = np.stack([self.fbank.get_frame(i) for i in range(self.frame, ready)])
            self.fbank.pop(ready - self.frame)
            self.frame = ready
            probs, self.cache = self.model.run(None, {
                "feat": ((feats - self.mean) / self.std)[None].astype(np.float32), "caches_in": self.cache})
            for p in probs.flat:
                self.probs.append(p)
                voice = sum(self.probs) / len(self.probs) >= self.SPEECH_P
                self.against = self.against + 1 if voice != self.on else 0
                if self.against == (self.STOP if self.on else self.START):
                    self.on, self.against = not self.on, 0
        return self.on


class TurnEnd:
    """Pipecat's Smart Turn v3: the probability that the speaker has finished, from the audio alone."""

    def __init__(self):
        from loguru import logger
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
        logger.disable("pipecat")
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
        """(text, confidence, times): the mean token probability, as the relay's turns carry, and when
        each piece of a word was said, in seconds into the audio (None without text).

        Recognition leans towards the keyterms: a nudge, so "Krisp" can still come out "crisp".
        """
        hotwords = "/".join(filter(None, map(self._tokenize, keyterms)))
        stream = self.rec.create_stream(hotwords=hotwords) if hotwords else self.rec.create_stream()
        # Half a second of silence, as Pipecat adds: the last word gets lost or garbled if the audio ends with it.
        stream.accept_waveform(RATE, np.concatenate([audio, np.zeros(RATE // 2)]).astype(np.float32))
        self.rec.decode_stream(stream)
        r = stream.result
        text = r.text.strip()
        conf = round(float(np.exp(r.ys_log_probs).mean()), 2) if len(r.ys_log_probs) else None
        # A full stop can be timed well after its sentence, where a later word is.
        times = [t for token, t in zip(r.tokens, r.timestamps) if any(map(str.isalnum, token))]
        if not times or (conf < NOISE_CONF and len(text.split()) <= 2):
            return "", None, None
        return text, conf, times


class FinalStt:
    """Cohere Transcribe 2: the text Louie and Claude get, from passes over all of a turn's audio.

    It makes far fewer mistakes than Parakeet and writes nothing for most noises, but it needs a GPU.
    It gives no word times, which the server needs, takes no keyterms and gives no confidence.
    """

    class Stopped(Exception):
        pass

    DIR = os.path.join(MODELS, "cohere-transcribe-2.0-8bit")

    @classmethod
    def installed(cls):
        """`fetch_models.py` downloads it on Apple silicon only."""
        return os.path.exists(os.path.join(cls.DIR, "model.safetensors"))

    def __init__(self):
        import mlx.core as mx
        from mlx_audio.stt import load
        self.clear_cache = mx.clear_cache
        self.model = load(self.DIR)
        # `generate` can't be interrupted, so its steps are: the encoder's 48 layers, then each token.
        encoder = self.model.model["encoder"]
        encoder.layers = [self.stoppable(layer) for layer in encoder.layers]
        self.model.decode = self.stoppable(self.model.decode)
        self.transcribe(np.zeros(RATE, np.float32))     # the first run is slow

    def stoppable(self, step):
        def run(*args):
            if self.stopped():
                raise self.Stopped
            return step(*args)
        return run

    def transcribe(self, audio, stopped=lambda: False):
        """None if `stopped()` turned true before it was done."""
        self.stopped = stopped
        try:
            return self.model.generate(audio, language="en").text.strip()
        except self.Stopped:
            return None
        finally:
            self.clear_cache()      # every clip has another length, and MLX would keep buffers for each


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
