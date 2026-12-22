"""The local server's speech models, each behind a small interface so tests can swap in fakes.

Silero VAD, Smart Turn and Parakeet (speech to text, through sherpa-onnx) run on
the CPU; Chatterbox (text to speech) on the GPU if there is one.
`fetch_models.py` puts the files where `MODELS` points.
"""

import functools
import os
import re

import numpy as np

MODELS = os.environ.get("INTERCOM_MODELS") or os.path.expanduser("~/.intercom/models")
VOICES = os.environ.get("INTERCOM_VOICES") or os.path.expanduser("~/.intercom/voices")
RATE = 16000          # everything heard is 16 kHz mono float32
VAD_CHUNK = 512       # Silero's window: 32 ms
TURN_WINDOW_S = 8     # Smart Turn reads at most the last 8 s of a turn


def _session(path, threads=1):
    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(path, sess_options=opts, providers=["CPUExecutionProvider"])


class Vad:
    """Silero VAD v4: the probability that one 32 ms chunk is speech. Stateful, one per stream."""

    def __init__(self, path=None):
        self.sess = _session(path or os.path.join(MODELS, "silero_vad.onnx"))
        self.reset()

    def reset(self):
        self.h = np.zeros((2, 1, 64), np.float32)
        self.c = np.zeros((2, 1, 64), np.float32)

    def prob(self, chunk):
        p, self.h, self.c = self.sess.run(None, {"x": chunk.reshape(1, VAD_CHUNK).astype(np.float32),
                                                  "h": self.h, "c": self.c})
        return float(p[0][0])


def _mel_filters(n_fft=400, n_mels=80):
    """Whisper's mel filterbank (librosa's Slaney scale and norm), as Smart Turn was trained on."""
    f_sp, min_log_hz, min_log_mel, logstep = 200 / 3, 1000.0, 15.0, np.log(6.4) / 27

    def to_mel(f):
        f = np.asarray(f, np.float64)
        return np.where(f >= min_log_hz, min_log_mel + np.log(np.maximum(f, 1e-10) / min_log_hz) / logstep, f / f_sp)

    def to_hz(m):
        return np.where(m >= min_log_mel, min_log_hz * np.exp(logstep * (m - min_log_mel)), f_sp * m)

    freqs = np.linspace(0, RATE / 2, 1 + n_fft // 2)
    hz = to_hz(np.linspace(to_mel(0), to_mel(RATE / 2), n_mels + 2))
    fdiff = np.diff(hz)
    ramps = hz[:, None] - freqs[None, :]
    lower = -ramps[:-2] / fdiff[:-1, None]
    upper = ramps[2:] / fdiff[1:, None]
    weights = np.maximum(0, np.minimum(lower, upper))
    return (weights * (2.0 / (hz[2:] - hz[:-2]))[:, None]).astype(np.float32)


class TurnEnd:
    """Pipecat's Smart Turn v3: the probability that the speaker has finished, from the audio alone."""

    def __init__(self, path=None):
        self.sess = _session(path or os.path.join(MODELS, "smart-turn-v3.2-cpu.onnx"))
        self.filters = _mel_filters()
        self.window = np.hanning(401)[:-1]   # periodic, as torch.hann_window

    def features(self, audio):
        """As Pipecat's reference: the last 8 s, zero-padded at the start, normalised as a whole, log-mel."""
        n = TURN_WINDOW_S * RATE
        x = np.asarray(audio[-n:], np.float32)
        x = np.pad(x, (n - len(x), 0))
        x = (x - x.mean()) / np.sqrt(x.var() + 1e-7)
        padded = np.pad(x.astype(np.float64), 200, mode="reflect")
        frames = np.lib.stride_tricks.sliding_window_view(padded, 400)[::160]
        power = np.abs(np.fft.rfft(frames * self.window, axis=1)) ** 2
        mel = np.log10(np.maximum(self.filters @ power.T, 1e-10))[:, :-1]
        mel = np.maximum(mel, mel.max() - 8.0)
        return ((mel + 4.0) / 4.0)[None].astype(np.float32)

    def prob(self, audio):
        out = self.sess.run(None, {"input_features": self.features(audio)})[0]
        return float(np.asarray(out).reshape(-1)[0])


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
        self.hotwords = ""

    def set_keyterms(self, terms):
        """Leans recognition towards these words: a nudge, so "Krisp" can still come out "crisp"."""
        self.hotwords = "/".join(filter(None, map(self._tokenize, terms)))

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

    def transcribe(self, audio):
        """(text, confidence): the mean token probability, as the relay's turns carry."""
        stream = self.rec.create_stream(hotwords=self.hotwords) if self.hotwords else self.rec.create_stream()
        stream.accept_waveform(RATE, np.asarray(audio, np.float32))
        self.rec.decode_stream(stream)
        r = stream.result
        probs = np.exp(np.asarray(r.ys_log_probs, np.float64)) if len(r.ys_log_probs) else None
        return r.text.strip(), (round(float(probs.mean()), 2) if probs is not None else None)


SENTENCE = re.compile(r"(?<=[.!?;:])\s+")


def sentences(text):
    """Speech goes out a sentence at a time, so the first plays while the rest are generated."""
    return [s for s in SENTENCE.split(text.strip()) if s]


class Tts:
    """Resemble AI's Chatterbox, one sentence at a time, in the voice of a clip from `VOICES`.

    `turbo` sounds better, `nano` is faster; on a CPU both make speech slower than it
    plays. Each loads when first chosen and stays loaded. On Apple silicon it is the
    MLX port: Resemble's own package is slower than real time there, even on the GPU.
    """

    SIZES = ("nano", "turbo")
    BUILT_IN = "built-in"
    PAUSE_S = 0.15      # between sentences

    def __init__(self, size=None, voice=None, speed=None):
        import torch
        try:
            from chatterbox.tts_turbo_mlx import ChatterboxTurboMLX, chunk_speech_cap
            self.device, self.load = "mlx", ChatterboxTurboMLX.from_local
            # `sentences` has split the text. Splitting it itself, the port installs a spaCy model when first needed.
            self.options = lambda s: {"split_sentences": False, "max_gen_len": chunk_speech_cap(s)}
        except ImportError:
            from chatterbox.tts_turbo import ChatterboxTurboTTS
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
            self.load = functools.partial(ChatterboxTurboTTS.from_local, device=self.device)
            self.options = lambda s: {}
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
        if fresh:
            model.generate("Ready.")        # the first run is slow
        self.size, self.voice = size, voice

    def synth(self, sentence):
        import pedalboard
        model = self.loaded[self.size][0]
        audio = np.asarray(model.generate(sentence, **self.options(sentence)), np.float32).squeeze()
        if self.speed != 1:                 # Chatterbox has no speed of its own; this keeps the pitch
            audio = pedalboard.time_stretch(audio, self.rate, stretch_factor=self.speed).squeeze()
        return np.concatenate([audio, np.zeros(int(self.PAUSE_S * self.rate), np.float32)])
