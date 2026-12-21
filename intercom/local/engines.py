"""The local server's speech models, each behind a small interface so tests can swap in fakes.

All run on the CPU through onnxruntime: Silero VAD and Smart Turn directly,
Parakeet (speech to text) through sherpa-onnx, Kokoro (text to speech) through kokoro-onnx.
`fetch_models.py` puts the files where `MODELS` points.
"""

import os
import re

import numpy as np

MODELS = os.environ.get("INTERCOM_MODELS") or os.path.expanduser("~/.intercom/models")
RATE = 16000          # everything heard is 16 kHz mono float32
VAD_CHUNK = 512       # Silero's window: 32 ms
TURN_WINDOW_S = 8     # Smart Turn reads at most the last 8 s of a turn
KOKORO, KOKORO_VOICES = "kokoro-v1.0.onnx", "kokoro-voices-v1.0.bin"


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
            model_type="nemo_transducer", num_threads=threads)

    def transcribe(self, audio):
        """(text, confidence): the mean token probability, as the relay's turns carry."""
        stream = self.rec.create_stream()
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
    """Kokoro v1.0 (82M): one sentence at a time, 24 kHz.

    Not through sherpa-onnx, whose Kokoro takes pronunciations from a word list and
    silently skips the rest: "config", "webhook", even "makes". kokoro-onnx has
    espeak-ng pronounce everything.
    """

    PAUSE_S = 0.2       # after each sentence: kokoro-onnx trims its silence

    def __init__(self, voice="af_heart", speed=1.2, threads=4):
        from kokoro_onnx import Kokoro
        # Full precision: the int8 export is 3x slower on a CPU.
        self.kokoro = Kokoro.from_session(_session(os.path.join(MODELS, KOKORO), threads),
                                          os.path.join(MODELS, KOKORO_VOICES))
        if voice not in self.kokoro.get_voices():
            raise ValueError(f"no voice {voice!r}; there are {', '.join(self.kokoro.get_voices())}")
        self.voice, self.speed = voice, speed
        self.lang = "en-gb" if voice.startswith("b") else "en-us"
        self.rate = 24000
        self.synth("Ready.")     # loads espeak-ng, which the first reply would otherwise wait for

    def synth(self, sentence):
        audio, _ = self.kokoro.create(sentence, voice=self.voice, speed=self.speed, lang=self.lang)
        return np.concatenate([audio.astype(np.float32), np.zeros(int(self.PAUSE_S * self.rate), np.float32)])
