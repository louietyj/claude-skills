// intercom relay: a phone or watch streams mic audio here, a Durable Object
// relays it to Soniox and assembles speaker turns, and Claude long-polls the
// turns from a sandbox that can be recycled without losing any, or streams
// them over /events. In a talk session Claude can also speak through the
// device (Soniox TTS). Deepgram does the optional full-file pass afterwards.
//
// Soniox for live because on watch-mic audio Deepgram's streaming diarization
// put every word on one speaker, while Soniox split the same bytes correctly.
// Neither retains anything: Soniox real-time stores nothing; Deepgram gets
// mip_opt_out.
//
// Device (DEVICE_TOKEN as ?k=, kept by the page in localStorage):
//   GET  /            the page
//   POST /pair/claim  {code} -> the device token; the code is the only gate
//   GET  /armed       sessions waiting to start, and live ones to rejoin
//   GET  /push        the key to subscribe to notifications with; POST: a subscription
//   POST /quick       {via: web|phone, mode: talk|listen} -> {id}: a button press opens a room
//                     (or the open one in that mode), phone rings Louie, and the routine is
//                     fired so Claude joins it
//   GET  /device?id   websocket, one per screen in the room: controls, and audio from
//                     the one holding it, in; room state, notes and the end out
// Claude (CLI_TOKEN as ?token=):
//   POST /pair        a one-time 6-digit code for pairing a device
//   POST /session     create and arm a session, {mode: listen|talk, isolate} -> {id, event_key}
//   GET  /watch?id    long-poll for entries past ?since
//   POST /note?id     a short note for the device (vibrates the watch)
//   POST /speak?id    talk mode: say {text} through the device; blocks until played or interrupted
//   POST /set?id      talk mode: {hold_s}, the silence that closes Louie's turn; {isolate}, voice isolation on or off
//   POST /call?id     {to}: Telnyx rings that number for the room's phone line
//   POST /hangup?id   end the phone line
// Monitor (the session's event_key as ?k=):
//   GET  /events?id   websocket: news entries past ?since, then each new one
//   POST /stop?id     end the session
//   GET  /transcript?id[&batch=1]
//   GET  /audio?id&seg  an archived segment's webm, until the batch pass deletes it
//   GET  /status?id
// Anyone:
//   GET  /health      which secrets are set, never their values
//   GET  /sw.js       the page's service worker: shows notifications, opens what a tap names
// Telnyx (its Ed25519 signature):
//   POST /telnyx      call webhooks; client_state names the session
//   GET  /aec/*       the page's own echo canceller (../aec): wasm, wrapper, worklet
import PAGE from "../page/page.html";
import SW from "./sw.js";
import AEC3_WASM from "../aec/aec3.wasm";
import AEC3_JS from "../aec/aec3.js";
import AEC3_WORKLET from "../aec/worklet.js";
import OPUS_WASM from "../opus/opus.wasm";
import { WebmOpusDecoder } from "../opus/opus.js";
import TEN_VAD_WASM from "../vad/ten_vad.wasm";
import { TenVad } from "../vad/tenvad.js";
import { sendPush } from "./push.js";

const AEC_FILES = {
  "/aec/aec3.wasm": [AEC3_WASM, "application/wasm"],
  "/aec/aec3.js": [AEC3_JS, "text/javascript"],
  "/aec/worklet.js": [AEC3_WORKLET, "text/javascript"],
};

const ID_ALPHABET = "ACDEFGHJKLMNPQRTUVWXY34679";  // no 0/O, 1/I, 2/Z, 5/S, 8/B
const ID_RE = /^[ACDEFGHJKLMNPQRTUVWXY34679]{4}$/;
const ARMED_TTL_MS = 15 * 60_000;
const DEVICE_GONE_MS = 5 * 60_000;
const RESUME_GRACE_MS = 60_000;          // the page buffers this much of its recording
const SCREEN_PING_MS = 2000;             // a page that hears nothing for 6s assumes its socket is dead
const LISTEN_BATCH_MS = 10_000;          // like watch's --interval
const NO_AUDIO_MAX_MS = 60 * 60_000;
// Why speech stopped, as `speak` reports it, when the audio left its holder.
const SPEAK_CUT_BY = { left: "Louie left audio", dropped: "the screen holding the audio disconnected",
                       "call ended": "the phone line ended", "line dropped": "the phone line's audio stream dropped" };
const TELNYX_API_URL = "https://api.telnyx.com";
const E164_RE = /^\+[1-9]\d{6,14}$/;
const SIP_RE = /^sips?:[^\s@]+@[^\s@;]+(;\S*)?$/i;
const RING_S = 20;                       // rings out before a voicemail would answer
// Telnyx's media_format encodings, as Soniox's raw-audio settings. Its L16 is
// little-endian (see toCall).
const PHONE_FORMATS = {
  PCMU: { audio_format: "mulaw", sample_rate: 8000, num_channels: 1 },
  PCMA: { audio_format: "alaw", sample_rate: 8000, num_channels: 1 },
  L16: { audio_format: "pcm_s16le", sample_rate: 16000, num_channels: 1 },
};
const WEBHOOK_SKEW_S = 300;              // older signed webhooks are refused as replays
const KEEP_MS = 24 * 3600_000;
const KEEPALIVE_MS = 5000;
const MIC_STALE_MS = 12_000;      // the page repeats its mic reading every ~5s
const AUDIO_STALL_MS = 10_000;    // the recorder sends a chunk every 250 ms
const ARCHIVE_ROW_BYTES = 120_000;   // ~30s of opus per row: rows written are capped per day
const NOTE_MAX = 120;
const TURN_SPLIT_S = 5;
const PAIR_TTL_MS = 5 * 60_000;
const PAIR_TRIES = 5;
const PAIR_FAILS_PER_HOUR = 20;
const WATCH_MAX_S = 590;
const MAX_ENTRIES = 400;
const PENDING_AUDIO_MAX = 4000;     // chunks held while the transcriber opens: 2 min of 30 ms frames

// Quick start: a press opens the room and Claude is woken to join it. The
// device token can now start a billed room and wake Claude, so presses are capped.
const QUICK_PER_HOUR = 20;
const QUICK_LABEL = { talk: "talk with Claude", listen: "Claude listening" };
const ANTHROPIC_API_URL = "https://api.anthropic.com";
const ROUTINE_BETA = "experimental-cc-routine-2026-04-01";

// Notifications (Web Push): a room Claude opens and a woken Claude's session
// link reach Louie's phone as a notification he taps (README, "Notifications").
const PUSH_SUBS_MAX = 10;
const PUSH_ENDPOINT_MAX = 1000;
const QUICK_PUSH_TTL_S = 600;

// Talk mode's voice isolation (Krisp): 16-bit PCM in 30 ms frames, at 8 or 16 kHz.
const KRISP_API_URL = "https://api.developers.krisp.ai";
const KRISP_URL = "https://streaming.krisp.ai/voice-isolation";
const KRISP_TOKEN_MIN = 300;        // the longest session token Krisp issues
const ISO_RATE = 16000;             // a page's audio is decoded to this
const ISO_FRAME_MS = 30;
// A frame Krisp hasn't returned by then means it has stalled or never connected.
const ISO_STALL_MS = 3000;
const ISO_POWER_FRAMES = 4000;      // 2 minutes of power log: words are final within seconds
// Talk mode decodes a page's audio whether or not it isolates: TEN VAD finds
// Louie's pauses in it, and the last few minutes are kept to catch up a backlog.
const VAD_HOP = 256;                // 16 ms at ISO_RATE
const VAD_SPEECH_P = 0.5;
const RUN_KEEP_S = 180;
// Catching up a resent backlog (README, "Catching up"); the env can override
// each for tests. A stream drains a backlog at ~1.1x real time, but takes its
// first ~2.5 s for free: batch beyond that if Louie is already quiet, and only
// when it is worth waiting for a pause otherwise.
const CATCHUP_MIN_S = 3;
const CATCHUP_WAIT_MIN_S = 7;
const NOMINAL_CHUNK_S = 0.25;
const BURST_WAIT_MS = 5000;         // a resend not all in by then is judged on what is
const PAUSE_S = 1;
const PAUSE_LATE_AFTER_S = 5;       // ...then a shorter pause will do
const PAUSE_LATE_S = 0.5;
const PAUSE_CAP_S = 10;             // ...then cut mid-speech: the overlap carries it
// The fresh stream starts this far back in the batch's audio: it is unsure for
// ~2 s, the batch's last ~1 s is, so the transcripts are split between.
const PREROLL_S = 3;
const SPLIT_AFTER_S = 2;
const AGREE_MS = 200;               // the same word in both, starting this close
const FINALS_WAIT_MS = 6000;        // for the fresh stream to finalize the overlap
const BATCH_TURN_GAP_S = 1.5;       // the batch has no <end>s: a silence this long ends a turn
const RECENT_TURNS = 6;             // the batch's context
const SONIOX_API_URL = "https://api.soniox.com";
const SONIOX_ASYNC_MODEL = "stt-async-v5";
const BATCH_POLL_MS = 250;
const BATCH_DEADLINE_MS = 20_000;
const PCM_FORMAT = { audio_format: "pcm_s16le", sample_rate: ISO_RATE, num_channels: 1 };

const SONIOX_MODEL = "stt-rt-v5";
// Talk mode: Soniox's semantic endpointing at its most patient decides when a turn is over.
const TALK_ENDPOINT = { max_endpoint_delay_ms: 3000, endpoint_sensitivity: -1.0,
                        endpoint_latency_adjustment_level: 0 };
// It can still end a turn while Louie gathers his thoughts, so a turn can be
// held open until this much silence follows. Louie prefers quick replies by
// default and raises it (the page's settings, or `intercom set`) for slow thinking.
const TALK_HOLD_MS = 0;
const HOLD_MIN_MS = 0;         // Soniox's end of utterance alone
const HOLD_MAX_MS = 10_000;
// 48 kHz mono from Soniox; the SFU adapter takes 48 kHz stereo.
const TTS_CONFIG = { model: "tts-rt-v2", language: "en", voice: "Hazel", audio_format: "pcm_s16le",
                     sample_rate: 48000, speed: 1.3, reduce_silence: true, return_timestamps: true };
// On a call, Soniox renders at the rate the stream's `start` names: Telnyx plays
// L16 at that rate (8 kHz unless asked; 16 kHz audio sent to an 8 kHz stream
// came out at half speed). The relay asks for 16 kHz, and the dial prefers
// wideband codecs, for HD voice where the carrier takes it. If no mark comes
// back, the line is taken to have played its audio this much later.
const PHONE_RATE = 16000;
const MARK_GRACE_MS = 2000;
// Telnyx reconnects a call's stream by itself when its socket dies, usually
// without a close reaching the relay (README: the line's stream reconnects).
// A gap shorter than this is a blip Claude isn't told about.
const LINE_BLIP_MS = 2000;
// A stream socket that does close mid-call gets this long for Telnyx to reconnect.
const LINE_GRACE_MS = 10_000;
const VOICE_TRACK = "claude";
const PUMP_MS = 50;
const VOICE_LEAD_S = 0.2;
// SFU forwarding plus the page's ~500 ms jitter buffer: how far the ear trails the relay.
const VOICE_PLAYOUT_MS = 700;
// The page's WebRTC connection takes a few seconds after START; audio fed before it is up is lost.
const VOICE_READY_WAIT_MS = 10_000;
// Speech pauses when the page's playback falls this far behind the relay's
// clock, and resumes where it stopped if the voice is back within the wait.
const VOICE_STALL_S = 2;
const VOICE_RESUME_WAIT_MS = 30_000;
const VOICE_SUBS_MAX = 10;               // the page races about 8 at most, plus the one being replaced
// Barge-in as the voice-agent frameworks do it (README, "Barge-in"), with their
// published defaults: Louie's voice pauses Claude, his words stop it, and
// silence with no words resumes it.
const VAD_STOP_S = 0.2;                  // Pipecat's VADParams.stop_secs: a shorter gap is still speech
const BARGE_PAUSE_S = 0.5;               // LiveKit's min_interruption_duration
const BARGE_RESUME_S = 2;                // LiveKit's false_interruption_timeout
// Deepgram's rule for words from a streaming transcriber: two words, or one it has finalized.
const BARGE_IN_WORDS = 2;
const BARGE_IN_FINAL_WORDS = 1;
const SPEAK_GEN_TIMEOUT_MS = 90_000;
const SPEAK_KEEPALIVE_MS = 5000;
const SPEAK_KEPT = 20;                   // results kept for a CLI whose reply was lost
const MODES = new Set(["listen", "talk"]);
// A word heard while Claude's voice plays is its echo if Claude played the same
// word this close to when it was heard (Deepgram's transcript-matching guard).
const ECHO_WINDOW_S = 2;
const ECHO_KEEP_S = 30;
// Echo of the last words still in flight after the relay stops feeding.
const ECHO_TAIL_S = 1.5;
const SPANS_MAX = 50;
// Claude's own notes and speech, and Louie's settings, are logged but are not news.
const NOT_NEWS = new Set(["note", "said", "setting", "net"]);
const LOGGED = new Set(["turn", "said"]);        // what a screen's transcript shows
const LOG_ENTRIES = 50, LOG_SCAN = 200;          // how many it starts with, and how far back they are looked for
const BATCH_PARAMS = {
  model: "nova-3", diarize: "true", smart_format: "true", punctuate: "true",
  mip_opt_out: "true",
};

const json = (o, c = 200) =>
  new Response(JSON.stringify(o), { status: c, headers: { "content-type": "application/json" } });
const pad = (n) => String(n).padStart(6, "0");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const secsSince = (t) => Math.round((Date.now() - t) / 1000);

// What a page saw when its socket went quiet: ", wifi rtt 50ms 10Mb/s hidden 12 KB unsent".
function netNote(m) {
  const parts = [m.net, m.rtt != null && `rtt ${m.rtt}ms`, m.down != null && `${m.down}Mb/s`,
                 m.vis === "hidden" && "hidden", m.unsent && `${Math.round(m.unsent / 1024)} KB unsent`].filter(Boolean);
  return parts.length ? `, ${parts.join(" ")}`.slice(0, 120) : "";
}

// A speak holds its request open for the whole utterance, and a proxy may drop
// one that stays silent that long: spaces go out ahead of the JSON.
function heldJson(promise) {
  const { readable, writable } = new TransformStream();
  const w = writable.getWriter(), enc = new TextEncoder();
  const tick = setInterval(() => w.write(enc.encode(" ")).catch(() => {}), SPEAK_KEEPALIVE_MS);
  promise.catch((e) => ({ status: "error", error: String(e?.message ?? e) }))
    .then((out) => w.write(enc.encode(JSON.stringify(out))))
    .finally(() => { clearInterval(tick); w.close().catch(() => {}); });
  return new Response(readable, { headers: { "content-type": "application/json" } });
}

function deepgramUrl(base, params, keyterms) {
  const u = new URL(base);
  for (const [k, v] of Object.entries(params)) u.searchParams.set(k, v);
  for (const t of keyterms ?? []) u.searchParams.append("keyterm", t);
  return u.toString();
}

function randomKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(18)), (b) => b.toString(16).padStart(2, "0")).join("");
}

// A page's voice connection attempt; a page from before attempts were numbered has one at a time.
function voiceKey(vid) {
  return Number.isInteger(vid) ? String(vid) : "_";
}

// The adapter's protobuf Packet with only `bytes payload = 5` set, carrying
// interleaved stereo s16le made by doubling each mono sample.
function voicePacket(mono) {
  const n = mono.length * 2;
  const len = [];
  for (let v = n; ; v >>>= 7) {
    if (v < 0x80) { len.push(v); break; }
    len.push((v & 0x7f) | 0x80);
  }
  const out = new Uint8Array(1 + len.length + n);
  out[0] = (5 << 3) | 2;
  out.set(len, 1);
  let o = 1 + len.length;
  for (let i = 0; i < mono.length; i += 2) {
    out[o] = out[o + 2] = mono[i];
    out[o + 1] = out[o + 3] = mono[i + 1];
    o += 4;
  }
  return out;
}

function concat(parts) {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.byteLength, 0));
  let off = 0;
  for (const p of parts) { out.set(p, off); off += p.byteLength; }
  return out;
}

const msSamples = (ms) => Math.round(ms * ISO_RATE / 1000);
const pcmBytes = (pcm) => new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);

// Soniox tokens (with `sample`) as words: a token led by a space starts one.
function words(toks) {
  const out = [];
  for (const t of toks) {
    if (!out.length || /^\s/.test(t.text)) out.push({ sample: t.sample, text: "" });
    out.at(-1).text += t.text;
  }
  for (const w of out) w.norm = norm(w.text);
  return out;
}

const norm = (text) => text.toLowerCase().replace(/[^\p{L}\p{N}']/gu, "");

// A line's words so far, from its TTS timestamps: {norm, start} in seconds into the line.
function lineWords(sp) {
  if (sp.words?.chars === sp.chars.length) return sp.words.list;
  const list = [];
  for (let i = 0; i < sp.chars.length; i++) {
    if (/\s/.test(sp.chars[i])) continue;
    if (i && !/\s/.test(sp.chars[i - 1])) { list.at(-1).text += sp.chars[i]; continue; }
    list.push({ text: sp.chars[i], start: sp.starts[i] ?? (i ? sp.ends[i - 1] : 0) });
  }
  for (const w of list) w.norm = norm(w.text);
  sp.words = { chars: sp.chars.length, list };
  return list;
}

// A phone segment's raw audio as a WAV file.
const WAV_FORMATS = { mulaw: [7, 8], alaw: [6, 8], pcm_s16le: [1, 16] };
function wav(raw, data) {
  const [tag, bits] = WAV_FORMATS[raw.audio_format];
  const head = new DataView(new ArrayBuffer(44));
  const ascii = (at, s) => [...s].forEach((c, i) => head.setUint8(at + i, c.charCodeAt(0)));
  const ch = raw.num_channels ?? 1, rate = raw.sample_rate;
  ascii(0, "RIFF"); head.setUint32(4, 36 + data.length, true); ascii(8, "WAVE");
  ascii(12, "fmt "); head.setUint32(16, 16, true); head.setUint16(20, tag, true); head.setUint16(22, ch, true);
  head.setUint32(24, rate, true); head.setUint32(28, rate * ch * bits / 8, true);
  head.setUint16(32, ch * bits / 8, true); head.setUint16(34, bits, true);
  ascii(36, "data"); head.setUint32(40, data.length, true);
  return concat([new Uint8Array(head.buffer), data]);
}

function meanSquare(frame) {
  const s = new Int16Array(frame.buffer, frame.byteOffset, frame.byteLength >> 1);
  let sum = 0;
  for (let i = 0; i < s.length; i++) sum += s[i] * s[i];
  return s.length ? sum / s.length : 0;
}

// Krisp keeps the voice nearest the mic and drops music, chatter and noise.
// Frames come back one for one and in order, so the transcriber's clock is
// unchanged. Whatever Krisp can't take (no token, a dropped socket, a stall)
// goes to the transcriber unfiltered instead: the transcript never stops.
// Each frame's power before and after is logged, so a word's timestamps say
// how much Krisp turned it down: the voice it keeps passes nearly unchanged.
class Isolation {
  constructor({ url, token, rate, send, report }) {
    Object.assign(this, { rate, send, report });
    this.frameBytes = rate * ISO_FRAME_MS / 1000 * 2;
    this.carry = new Uint8Array(0);
    this.waiting = [];           // frames not yet returned, sent or not: {frame, at}
    this.ws = null;
    this.ready = false;
    this.off = false;
    this.rawPower = [];          // per frame, from `base` on
    this.isoPower = [];          // ...for the frames the transcriber has had
    this.base = 0;
    this.connect(url, token).catch((e) => this.fail(e.message ?? String(e)));
  }

  async connect(url, token) {
    const key = await token();
    const resp = await fetch(url, { headers: { Upgrade: "websocket", Authorization: `api-key ${key}` } });
    const ws = resp.webSocket;
    if (!ws) throw new Error(`Krisp refused the connection (HTTP ${resp.status})`);
    ws.accept();
    if (this.off) { try { ws.close(1000); } catch {} return; }   // closed while connecting
    this.ws = ws;
    ws.addEventListener("message", (m) => this.onMessage(m.data));
    ws.addEventListener("close", (c) => this.fail(`Krisp closed the stream: ${c.code}${c.reason ? ` ${c.reason}` : ""}`));
    ws.addEventListener("error", () => this.fail("Krisp's stream failed"));
    ws.send(JSON.stringify({ model: "VIVA-tel", sample_rate: this.rate, suppression_level: 100 }));
  }

  onMessage(data) {
    if (this.off) return;
    if (typeof data !== "string") {
      if (this.waiting.shift()) this.pass(new Uint8Array(data));
      return;
    }
    let m;
    try { m = JSON.parse(data); } catch { return; }
    if (m.type === "ready") {
      this.ready = true;
      for (const w of this.waiting) this.ws.send(w.frame);
    } else if (m.type === "error") {
      this.fail(`Krisp: ${m.error?.code ?? "error"}`);
    }
  }

  // Still cut into frames once Krisp is off, so the power log keeps the transcriber's clock.
  push(pcm) {
    const b = concat([this.carry, pcm]);
    let at = 0;
    for (; at + this.frameBytes <= b.length; at += this.frameBytes) {
      const frame = b.slice(at, at + this.frameBytes);
      this.rawPower.push(meanSquare(frame));
      if (this.off) { this.pass(frame); continue; }
      this.waiting.push({ frame, at: Date.now() });
      if (this.ready) this.ws.send(frame);
    }
    this.carry = b.slice(at);
    if (this.rawPower.length > ISO_POWER_FRAMES * 2) {
      this.rawPower.splice(0, ISO_POWER_FRAMES);
      this.isoPower.splice(0, ISO_POWER_FRAMES);
      this.base += ISO_POWER_FRAMES;
    }
    if (this.waiting.length && Date.now() - this.waiting[0].at > ISO_STALL_MS) {
      this.fail(`Krisp returned nothing for ${ISO_STALL_MS / 1000}s`);
    }
  }

  pass(frame) {
    this.isoPower.push(meanSquare(frame));
    this.send(frame);
  }

  // Summed power before and after Krisp over [startMs, endMs) of the transcriber's stream.
  power(startMs, endMs) {
    let raw = 0, iso = 0;
    const last = Math.min(Math.ceil(endMs / ISO_FRAME_MS), this.base + this.isoPower.length);
    for (let f = Math.max(Math.floor(startMs / ISO_FRAME_MS), this.base); f < last; f++) {
      raw += this.rawPower[f - this.base];
      iso += this.isoPower[f - this.base];
    }
    return { raw, iso };
  }

  fail(why) {
    if (this.off) return;
    this.stop();
    this.report(why);
  }

  // Off from here on: what Krisp still holds goes out as it was.
  stop() {
    if (this.off) return;
    this.off = true;
    for (const w of this.waiting) this.pass(w.frame);
    this.waiting = [];
    try { this.ws?.close(1000); } catch {}
  }

  close() {
    this.stop();
    if (this.carry.length) this.send(this.carry);
    this.carry = new Uint8Array(0);
  }
}

// One recorder run of a talk-mode page, decoded to ISO_RATE PCM. Its sample
// count is the run's clock, the same as Soniox's for a stream fed the run from
// its start. A single speech hop inside a pause is a click, not speech.
class RunAudio {
  constructor() {
    this.decoder = new WebmOpusDecoder(OPUS_WASM, ISO_RATE);
    this.vad = new TenVad(TEN_VAD_WASM, VAD_HOP, VAD_SPEECH_P);
    this.samples = 0;
    this.kept = [];              // {at, pcm}: the last RUN_KEEP_S
    this.carry = new Int16Array(0);
    this.heard = 0;              // samples the VAD has judged
    this.quietFrom = 0;          // where the current pause began, or null while speech goes on
    this.speechHops = 0;
    this.failed = false;
    this.voice = new VoiceActivity();
  }

  // Throws if the webm can't be followed.
  push(chunk) {
    const pcm = this.decoder.push(chunk);
    if (!pcm.length) return pcm;
    this.kept.push({ at: this.samples, pcm });
    this.samples += pcm.length;
    const keepFrom = this.samples - RUN_KEEP_S * ISO_RATE;
    while (this.kept.length && this.kept[0].at + this.kept[0].pcm.length <= keepFrom) this.kept.shift();
    const all = new Int16Array(this.carry.length + pcm.length);
    all.set(this.carry);
    all.set(pcm, this.carry.length);
    let i = 0;
    for (; i + VAD_HOP <= all.length; i += VAD_HOP) {
      const speech = this.vad.process(all.subarray(i, i + VAD_HOP)) >= VAD_SPEECH_P;
      if (!speech) {
        this.speechHops = 0;
        this.quietFrom ??= this.heard;
      } else if (++this.speechHops >= 2) this.quietFrom = null;
      this.heard += VAD_HOP;
    }
    this.carry = all.slice(i);
    return pcm;
  }

  quietS() { return this.quietFrom == null ? 0 : (this.heard - this.quietFrom) / ISO_RATE; }

  // A copy of samples [from, to) of what is still kept.
  pcm(from, to) {
    const out = new Int16Array(Math.max(0, to - from));
    for (const { at, pcm } of this.kept) {
      const a = Math.max(from, at), b = Math.min(to, at + pcm.length);
      if (a < b) out.set(pcm.subarray(a - at, b - at), a - from);
    }
    return out;
  }

  free() {
    this.decoder.free();
    this.vad.free();
    this.voice.free();
  }
}

// Whether Louie is talking now, for barge-in: the audio the transcriber gets
// (Krisp's output when isolating, so a voice Krisp drops doesn't pause Claude).
class VoiceActivity {
  constructor() {
    this.vad = new TenVad(TEN_VAD_WASM, VAD_HOP, VAD_SPEECH_P);
    this.carry = new Int16Array(0);
    this.n = 0;                  // samples judged
    this.from = null;            // where the current speech began
    this.last = null;            // where speech was last heard
  }

  push(pcm) {
    const all = new Int16Array(this.carry.length + pcm.length);
    all.set(this.carry);
    all.set(pcm, this.carry.length);
    let i = 0;
    for (; i + VAD_HOP <= all.length; i += VAD_HOP) {
      if (this.vad.process(all.subarray(i, i + VAD_HOP)) >= VAD_SPEECH_P) {
        this.from ??= this.n;
        this.last = this.n + VAD_HOP;
      } else if (this.from != null && this.n - this.last >= VAD_STOP_S * ISO_RATE) this.from = null;
      this.n += VAD_HOP;
    }
    this.carry = all.slice(i);
  }

  speechS() { return this.from == null ? 0 : (this.last - this.from) / ISO_RATE; }
  quietS() { return this.last == null ? Infinity : (this.n - this.last) / ISO_RATE; }
  free() { this.vad.free(); }
}

function mmss(sec) {
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  const two = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${two(m)}:${two(r)}` : `${two(m)}:${two(r)}`;
}

// ---------------------------------------------------------------------------
// One instance ("main") indexes every session, so a single bookmark on the
// watch can find whatever Claude armed without being sent a URL.

export class Registry {
  constructor(ctx) { this.ctx = ctx; }

  async fetch(req) {
    const { pathname } = new URL(req.url);
    const now = Date.now();

    if (pathname === "/claim") {
      const { label, mode, quick } = await req.json();
      for (let tries = 0; tries < 50; tries++) {
        const id = Array.from(crypto.getRandomValues(new Uint8Array(4)),
                              (b) => ID_ALPHABET[b % ID_ALPHABET.length]).join("");
        if (await this.ctx.storage.get(`s:${id}`)) continue;
        await this.ctx.storage.put(`s:${id}`, { id, label, mode, quick: !!quick, state: "armed", at: now });
        return json({ id });
      }
      return json({ error: "no free id" }, 500);
    }

    // A press counts against the hourly cap, then gets the newest quick room in
    // its mode still open, if any: a second press rejoins rather than starting another.
    if (pathname === "/quick") {
      const { limit, mode } = await req.json();
      const hour = Math.floor(now / 3600_000);
      const used = (await this.ctx.storage.get("quickuse")) ?? { hour, n: 0 };
      if (used.hour !== hour) { used.hour = hour; used.n = 0; }
      if (used.n >= limit) return json({ error: `more than ${limit} presses this hour; try again later` }, 429);
      used.n += 1;
      await this.ctx.storage.put("quickuse", used);
      let open = null;
      for (const s of (await this.ctx.storage.list({ prefix: "s:" })).values()) {
        const fresh = s.state === "live" || (s.state === "armed" && now - s.at < ARMED_TTL_MS);
        if (s.quick && s.mode === mode && fresh && (!open || s.at > open.at)) open = s;
      }
      return json(open ? { id: open.id, state: open.state } : {});
    }

    // One pairing code at a time: 6 digits, 5 minutes, 5 tries, and at most
    // PAIR_FAILS_PER_HOUR wrong guesses across all codes, so guessing is hopeless.
    if (pathname === "/pair/new") {
      const code = String(100000 + (crypto.getRandomValues(new Uint32Array(1))[0] % 900000));
      await this.ctx.storage.put("pair", { code, exp: now + PAIR_TTL_MS, tries: 0 });
      return json({ code, expires_s: PAIR_TTL_MS / 1000 });
    }

    if (pathname === "/pair/claim") {
      const { code } = await req.json().catch(() => ({}));
      const hour = Math.floor(now / 3600_000);
      const fails = (await this.ctx.storage.get("pairfails")) ?? { hour, n: 0 };
      if (fails.hour !== hour) { fails.hour = hour; fails.n = 0; }
      if (fails.n >= PAIR_FAILS_PER_HOUR) return json({ ok: false, error: "too many wrong codes; try again in an hour" }, 429);
      const p = await this.ctx.storage.get("pair");
      if (p && p.exp > now && String(code ?? "").trim() === p.code) {
        await this.ctx.storage.delete("pair");
        return json({ ok: true });
      }
      fails.n += 1;
      await this.ctx.storage.put("pairfails", fails);
      if (p) {
        p.tries += 1;
        if (p.tries >= PAIR_TRIES || p.exp <= now) await this.ctx.storage.delete("pair");
        else await this.ctx.storage.put("pair", p);
      }
      return json({ ok: false, error: p && p.exp > now ? "wrong code" : "no code waiting; ask Claude for a new one" }, 401);
    }

    // Browsers that asked for notifications, one per push endpoint. A page
    // re-sends its subscription on every load, so a stale one is simply replaced.
    if (pathname === "/push/add") {
      const sub = await req.json();
      const subs = (await this.ctx.storage.get("push")) ?? {};
      subs[sub.endpoint] = { ...sub, at: now };
      const newest = Object.values(subs).sort((a, b) => b.at - a.at).slice(0, PUSH_SUBS_MAX);
      await this.ctx.storage.put("push", Object.fromEntries(newest.map((s) => [s.endpoint, s])));
      return json({ ok: true, devices: newest.length });
    }
    if (pathname === "/push/list") return json({ subs: Object.values((await this.ctx.storage.get("push")) ?? {}) });
    if (pathname === "/push/drop") {
      const { endpoints } = await req.json();
      const subs = (await this.ctx.storage.get("push")) ?? {};
      for (const e of endpoints) delete subs[e];
      await this.ctx.storage.put("push", subs);
      return json({ ok: true });
    }

    if (pathname === "/put") {
      const s = await req.json();
      const prev = (await this.ctx.storage.get(`s:${s.id}`)) ?? {};
      await this.ctx.storage.put(`s:${s.id}`, { ...prev, ...s, at: now });
      return json({ ok: true });
    }

    if (pathname === "/list") {
      const out = [];
      for (const [key, s] of await this.ctx.storage.list({ prefix: "s:" })) {
        const age = now - s.at;
        if (s.state === "live" || (s.state === "armed" && age < ARMED_TTL_MS)) {
          out.push({ id: s.id, label: s.label, mode: s.mode ?? "listen", state: s.state, wants: !!s.wants,
                     age_s: Math.round(age / 1000) });
        } else if (age > KEEP_MS) {
          await this.ctx.storage.delete(key);
        }
      }
      out.sort((a, b) => a.age_s - b.age_s);
      return json({ sessions: out });
    }
    return json({ error: "not found" }, 404);
  }
}

// ---------------------------------------------------------------------------
// One instance per session. Everything Claude reads is in storage as numbered
// entries, so an eviction, a redeploy or a dropped device costs at most the
// turn being spoken, never the transcript.

export class Session {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.meta = null;
    // Room facts Claude reads (hidden_since, no_audio_since, absent_since) live in
    // meta: an object restart must not turn "gone 3 minutes" into "fine".
    this.screens = new Map();    // every page in the room: websocket -> {ui}
    this.holder = null;          // the screen whose mic is the room's audio, or the phone line
    this.phone = null;           // Telnyx's media socket for the room's call
    this.phoneFormat = null;     // Soniox's raw-audio settings for it
    this.lines = new Map();      // each stream socket of the call -> {n, at, ip, colo, lastAt, ts}
    this.lineN = 0;
    this.lineMarks = false;      // the call has returned a mark: from then on, played means marked
    this.lineGrace = null;       // the stream socket closed mid-call: Telnyx's reconnect is awaited
    this.lineResume = null;      // Telnyx reconnected: {quietSince, prev} until the new stream's first audio
    this.stt = null;             // current transcriber websocket
    this.sttOpening = false;
    this.quickFails = 0;
    this.pendingAudio = [];
    this.pendingDropped = 0;
    this.iso = null;             // talk mode: the segment's Isolation, if it has one
    this.run = null;             // talk mode: the holding page's recorder run, decoded (RunAudio)
    this.conn = null;            // the current transcriber stream's state
    this.feedPcm = false;        // it takes the run's PCM, not its webm
    this.boundary = 0;           // where in the run the last delivered turn ended
    this.catchup = null;         // a resent backlog being caught up
    this.recent = [];            // the last few turns' text
    this.krisp = null;           // Krisp session token: {key, until}
    this.isoUnset = false;       // said once that the relay has no Krisp key
    this.cur = null;             // turn being assembled: {spk, t, text, gap}
    this.holdTimer = null;       // talk mode: delivers cur after TALK_HOLD_MS of silence
    this.pending = null;         // words still being recognised, never stored
    this.logTail = null;         // the open turn as the screens' transcripts have it
    this.lastAudioAt = 0;
    this.audioStalledAt = null;  // the last chunk before the page stopped sending
    this.mic = null;            // the page's latest mic reading: {state, at}
    this.arch = null;            // {seg, part, chunks, bytes}
    this.keepalive = null;
    this.events = new Set();     // Monitor sockets
    this.speaking = null;        // the speak call in flight
    this.speakCalls = new Map(); // call id -> its outcome, for a CLI that lost the reply and asks again
    this.grace = null;           // a holding page that dropped and may resume: {ws, dev, ui, at, timer}
    this.segRec = null;          // the holding page's recorder run, and how many of its chunks arrived
    this.segChunks = 0;
    this.resuming = null;        // a rejoined page, until it says whether it could resend
    this.pinger = null;
    this.voiceOut = null;        // the SFU adapter's socket: PCM in, Claude's voice track out
    this.voicePending = null;
    this.voiceSubs = new Map();  // the page's SFU sessions, one per connection attempt: vid -> { sessionId, mid }
    this.voiceVid = null;        // the attempt that plays
    this.voiceReady = false;     // the page says it is connected and playing
    this.speechSpans = [];       // [start, end|null] in session seconds: when Claude's voice could echo
    this.echoLog = [];           // {norm, t}: each word of Claude's as a page played it, in session seconds
    this.echoHeld = [];          // final words of an utterance heard over Claude that may be its echo
    this.ownUtterance = false;   // the current utterance is Louie's: no more echo checks until <end>
  }

  talk() { return this.meta?.mode === "talk"; }

  async load() {
    if (this.meta) return this.meta;
    this.meta = (await this.ctx.storage.get("meta")) ?? null;
    // A page that dropped just before a restart can't resume: the stream died with the object.
    const g = this.meta?.state === "live" && this.meta.grace;
    if (g) {
      delete this.meta.grace;
      Object.assign(this.meta, { no_audio_since: g.at, no_audio_why: "dropped", no_audio_from: g.ui,
                                 audio_since: null });
      const s = Math.round((Date.now() - g.at) / 1000);
      await this.addEntry("event", { text: `${g.ui} holding the audio disconnected ${s}s ago; no audio until it reconnects` });
      await this.armTimer();
    }
    // A fresh instance with a live session means the object restarted (a
    // deploy, or Cloudflare moving it): the screens' sockets died with the old
    // one and no close handler ran to say so.
    if (this.meta?.state === "live" && !this.meta.absent_since) {
      const now = Date.now();
      this.meta.absent_since = now;
      if (!this.meta.no_audio_since) Object.assign(this.meta, { no_audio_since: now, no_audio_why: "dropped" });
      await this.addEntry("event", { text: "relay restarted; screens must reconnect (no audio until they do)" });
      await this.armTimer();
    }
    return this.meta;
  }

  async saveMeta() { await this.ctx.storage.put("meta", this.meta); }

  elapsed() {
    return this.meta?.started_at ? (Date.now() - this.meta.started_at) / 1000 : 0;
  }

  live() { return this.meta?.state === "live"; }

  registry(path, body) {
    const stub = this.env.REGISTRY.get(this.env.REGISTRY.idFromName("main"));
    return stub.fetch(`https://registry${path}`, { method: "POST", body: JSON.stringify(body) });
  }

  // "line" for the call, so it is never confused with Louie's phone's browser.
  ui(ws) { return ws && ws === this.phone ? "line" : this.screens.get(ws)?.ui ?? "device"; }

  // Audio plumbing (transcriber restarts, Claude's voice) concerns only a holding page.
  toHolder(msg) {
    if (this.holder === this.phone) return;
    try { this.holder?.send(JSON.stringify(msg)); } catch {}
  }

  toScreens(msg) {
    const frame = JSON.stringify(msg);
    for (const ws of this.screens.keys()) { try { ws.send(frame); } catch {} }
  }

  // Each screen learns where the audio is, and whether it is itself.
  // `since` is how long the audio has been where it is, in the relay's clock:
  // pages count from it with the offset `now` gives them.
  sendRoom() {
    const audio = this.holder ? this.ui(this.holder) : null;
    const call = this.meta.call ? { state: this.meta.call.state, up_at: this.meta.call.up_at ?? null } : null;
    const since = this.meta.audio_since ?? null, now = Date.now();
    for (const ws of this.screens.keys()) {
      try { ws.send(JSON.stringify({ type: "room", audio, mine: ws === this.holder, call, since, now })); } catch {}
    }
  }

  // The transcript, for screens showing one: each finished turn as Claude gets it, the open
  // turn's words so far, and Claude's line as it is spoken.
  toLogs(msg) {
    const frame = JSON.stringify(msg);
    for (const [ws, info] of this.screens) if (info.log) { try { ws.send(frame); } catch {} }
  }

  async showLog(ws, on) {
    const info = this.screens.get(ws);
    if (!info) return;
    info.log = on;
    if (!on) return;
    const rows = await this.ctx.storage.list({ prefix: "e:", reverse: true, limit: LOG_SCAN });
    const entries = [...rows.values()].filter((e) => LOGGED.has(e.kind)).slice(0, LOG_ENTRIES).reverse();
    const sp = this.speaking;
    try {
      ws.send(JSON.stringify({ type: "log", entries, line: sp && { text: sp.text, begun: sp.begun }, tail: this.logTail }));
    } catch {}
  }

  // Only what changed since the last one: `keep` characters stay, `text` follows them.
  sendTail() {
    const old = this.logTail, now = this.tail();
    if (now?.text === old?.text && now?.spk === old?.spk && now?.part === old?.part) return;
    this.logTail = now;
    let keep = 0;
    while (keep < (now?.text.length ?? 0) && now.text[keep] === old?.text[keep]) keep++;
    this.toLogs({ type: "tail", ...now, keep, text: now?.text.slice(keep) ?? "" });
  }

  async addEntry(kind, fields) {
    const e = { n: ++this.meta.seq, kind, t: Math.round(this.elapsed()), ...fields };
    if (kind === "turn") this.logTail = null;        // the page swaps the open turn for this one
    if (LOGGED.has(kind)) this.toLogs({ type: "entry", entry: e });
    if (!NOT_NEWS.has(kind)) {
      if (!this.heldBack(e)) this.meta.news_seq = e.n;      // /watch wakes on news_seq
      this.broadcast(e);
    }
    await this.ctx.storage.put(`e:${pad(e.n)}`, e);
    await this.saveMeta();
    return e;
  }

  // Each Monitor event wakes Claude, and a conversation has a turn every few
  // seconds, so listen-mode turns are held and then sent back to back: Monitor
  // delivers frames that close together as one notification, and each frame
  // keeps its own length budget. Device news and talk turns go at once, except
  // a talk turn cut off by another speaker or part: it waits for the utterance
  // to end, so Claude is woken once and never acts on half a sentence.
  heldBack(e) { return this.talk() && e.kind === "turn" && !!e.end; }
  heldFrom() { return this.held?.find((e) => this.heldBack(e))?.n; }

  broadcast(e) {
    if (this.heldBack(e)) {
      (this.held ??= []).push(e);
      return;
    }
    if (!this.talk() && e.kind === "turn") {
      (this.held ??= []).push(e);
      this.heldTimer ??= setTimeout(() => this.flushHeld(), Number(this.env.LISTEN_BATCH_MS ?? LISTEN_BATCH_MS));
      return;
    }
    this.flushHeld();
    this.sendEvent(e);
  }

  flushHeld() {
    clearTimeout(this.heldTimer);
    this.heldTimer = null;
    const held = this.held ?? [];
    this.held = [];
    if (held.length) this.meta.news_seq = Math.max(this.meta.news_seq ?? 0, held.at(-1).n);
    for (const e of held) this.sendEvent(e);
  }

  sendEvent(e) {
    const frame = JSON.stringify(e);
    for (const ws of this.events) {
      try { ws.send(frame); } catch { this.events.delete(ws); }
    }
  }

  // --- turns -------------------------------------------------------------

  // `end`: why the turn closed. "speaker" (another voice took over) and "part"
  // (a new transcription part, whose speaker numbers start afresh) mean it was
  // cut off, not finished.
  async flushTurn(end = "silence") {
    clearTimeout(this.holdTimer);
    this.holdTimer = null;
    const cur = this.cur;
    this.cur = null;
    if (cur?.endSample != null) this.boundary = cur.endSample;
    const text = cur?.text.trim();
    // A lone "." from noise would read to Claude as Louie saying something.
    if (!text || !/[\p{L}\p{N}]/u.test(text)) {
      if (this.talk() && end === "silence") this.flushHeld();     // the utterance ended all the same
      this.sendTail();
      return;
    }
    // Clues to whether this was Louie, for Claude to weigh: Soniox's mean confidence, and how
    // far isolation turned the words down (near 0 for the voice it keeps).
    const scores = {};
    if (cur.toks) scores.conf = Math.round(cur.conf / cur.toks * 100) / 100;
    if (cur.raw > 0) scores.drop_db = Math.min(99, Math.round(10 * Math.log10(cur.raw / Math.max(cur.iso, 1e-9))));
    this.recent = [...this.recent, text].slice(-RECENT_TURNS);      // context for a catch-up's batch
    await this.addEntry("turn", { spk: cur.spk, part: cur.part, t: Math.round(cur.t), text, ...scores,
                                  ...(end !== "silence" ? { end } : {}) });
  }

  // Soniox sends each final token once and every non-final token on every
  // message; tokens carry their own spacing, and "<end>" marks an utterance's
  // end. A turn also closes at the first sentence end past TURN_SPLIT_S, or a
  // monologue would only be delivered once it stops. Talk mode doesn't split:
  // a turn is something Claude acts on, so it should be a whole thought.
  async onTranscript(raw, conn) {
    if (conn.dead) return;
    // A stream opened during a catch-up waits for the backlog's turns.
    if (conn.held) return conn.held.push(raw);
    return this.handleTranscript(raw, conn);
  }

  async handleTranscript(raw, conn) {
    let m;
    try { m = JSON.parse(raw); } catch { return; }
    if (m.error_code) {
      conn.error = `${m.error_code} ${m.error_message ?? ""}`.trim();
      return;
    }
    const tokens = m.tokens ?? [];
    if (tokens.length) this.quickFails = 0;
    let pending = "", pendingSpk = null;
    let maybe = [];             // this message's provisional words of an utterance that may be echo
    for (const tok of tokens) {
      const at = conn.offset + (tok.start_ms ?? 0) / 1000;
      // What a catch-up's batch already transcribed, and the <end>s among it.
      if (conn.keepFrom != null) {
        if (tok.text === "<end>" || conn.sample + msSamples(tok.start_ms ?? 0) < conn.keepFrom) continue;
        if (tok.is_final) conn.keepFrom = null;      // words before it can still turn final later
      }
      if (tok.text === "<end>") {
        if (this.echoHeld.length) this.dropEcho(this.echoHeld);
        this.echoHeld = [];
        this.ownUtterance = false;
      } else if (!this.ownUtterance && (this.echoHeld.length || maybe.length || this.duringVoice(at))) {
        // Held until it stops matching what Claude just said; at its end it was echo.
        (tok.is_final ? this.echoHeld : maybe).push({ tok, at, conn });
        if (this.echoes([...this.echoHeld, ...maybe])) continue;
        if (this.holdTimer) this.holdTurn();
        const held = this.echoHeld;
        this.echoHeld = [];
        for (const h of held) await this.addFinal(h.tok, h.at, h.conn);
        for (const p of maybe) { pending += p.tok.text; pendingSpk ??= p.tok.speaker; }
        maybe = [];
        this.ownUtterance = true;
        continue;
      } else this.ownUtterance = true;
      // Any speech while a talk turn is held pushes its delivery back.
      if (this.holdTimer && tok.text !== "<end>") this.holdTurn();
      if (!tok.is_final) {
        if (tok.text !== "<end>") { pending += tok.text; pendingSpk ??= tok.speaker; }
        continue;
      }
      if (tok.text === "<end>") {
        if (this.talk() && this.cur && this.holdMs() > 0) { this.cur.gap = true; this.holdTurn(); }
        else await this.flushTurn();
        continue;
      }
      await this.addFinal(tok, at, conn);
      if (!this.talk() && at - this.cur.t >= TURN_SPLIT_S && /[.?!]$/.test(tok.text)) await this.flushTurn();
    }
    this.pending = pending ? { spk: Number(pendingSpk ?? 0) || 0, part: conn.part, text: pending } : null;
    this.sendTail();
    if (this.speaking?.bargeIn && !this.speaking.stopping) {
      const count = (text) => (text ?? "").split(/\s+/).filter(Boolean).length;
      if (count(this.tail()?.text) >= BARGE_IN_WORDS || count(this.cur?.text) >= BARGE_IN_FINAL_WORDS) {
        this.bargeIn("Louie spoke");
      }
    }
  }

  // A final word token into the open turn. `conn.sample`: where the stream
  // began in the recorder run, so the turn knows where it ends (the boundary a
  // catch-up starts from).
  async addFinal(tok, at, conn) {
    const spk = Number(tok.speaker ?? 0) || 0, part = conn.part;
    if (this.cur && this.cur.part !== part) await this.flushTurn("part");
    else if (this.cur && this.cur.spk !== spk) await this.flushTurn("speaker");
    if (!this.cur) this.cur = { spk, part, t: at, text: "", conf: 0, toks: 0, raw: 0, iso: 0 };
    // Soniox spaces words within an utterance, not across one.
    if (this.cur.gap && !/^\s/.test(tok.text)) this.cur.text += " ";
    this.cur.gap = false;
    this.cur.text += tok.text;
    if (tok.confidence != null) { this.cur.conf += tok.confidence; this.cur.toks++; }
    if (conn.iso && tok.end_ms != null) {
      const p = conn.iso.power(tok.start_ms ?? 0, tok.end_ms);
      this.cur.raw += p.raw;
      this.cur.iso += p.iso;
    }
    if (conn.sample != null && tok.end_ms != null) this.cur.endSample = conn.sample + msSamples(tok.end_ms);
  }

  holdTurn() {
    clearTimeout(this.holdTimer);
    this.holdTimer = setTimeout(() => this.flushTurn().catch(() => {}), this.holdMs());
  }

  holdMs() { return this.meta.hold_ms ?? Number(this.env.TALK_HOLD_MS ?? TALK_HOLD_MS); }

  // Louie's change is logged, not news: each tap of the stepper would wake Claude.
  async setHold(ms, byLouie) {
    if (!this.talk()) return { ok: false, error: "a listen session has no turn wait" };
    if (!Number.isFinite(ms) || ms < HOLD_MIN_MS || ms > HOLD_MAX_MS) {
      return { ok: false, error: `the turn wait must be ${HOLD_MIN_MS / 1000}-${HOLD_MAX_MS / 1000}s` };
    }
    this.meta.hold_ms = Math.round(ms);
    const s = this.meta.hold_ms / 1000;
    const when = s ? `after ${s}s of silence` : "as soon as the transcriber hears him finish";
    if (byLouie) await this.addEntry("setting", { text: `Louie set the turn wait to ${s}s: his turns reach you ${when}` });
    else await this.saveMeta();
    this.toScreens(this.settingsMsg());
    return { ok: true, hold_s: s };
  }

  settingsMsg() { return { type: "settings", hold_ms: this.holdMs(), isolate: !!this.meta.isolate }; }

  // Unlike the turn wait, Louie's change is news: it changes what Claude hears.
  // A fresh segment applies it, since isolation is chosen per segment.
  async setIsolate(on, byLouie) {
    if (!this.talk()) return { ok: false, error: "a listen session never isolates" };
    if (on && !this.env.KRISP_API_KEY) return { ok: false, error: "the relay has no KRISP_API_KEY" };
    if (on === !!this.meta.isolate) return { ok: true, isolate: on };
    this.meta.isolate = on;
    if (byLouie) {
      await this.addEntry("event", { text: on
        ? "Louie turned voice isolation on: only his voice is transcribed"
        : "Louie turned voice isolation off: the transcriber hears the room as it is" });
    } else await this.saveMeta();
    this.toScreens(this.settingsMsg());
    if (this.holder === this.phone && this.phone) await this.startSegment(this.phoneFormat);
    else if (this.holder) this.toHolder({ type: "restart" });
    return { ok: true, isolate: on };
  }

  // The open turn's finished words plus those still being recognised.
  tail() {
    const text = ((this.cur?.text ?? "") + (this.pending?.text ?? "")).trim();
    const by = this.cur ?? this.pending;
    return text ? { spk: by.spk, part: by.part, text } : null;
  }

  // Each transcriber stream and catch-up job numbers its speakers afresh: a
  // turn carries its part, so S1 of one part is never read as S1 of another.
  nextPart() {
    this.meta.parts = (this.meta.parts ?? 0) + 1;
    return this.meta.parts;
  }

  // --- transcriber -----------------------------------------------------------

  sonioxHeaders() {
    return { Upgrade: "websocket", Authorization: `Bearer ${this.env.SONIOX_API_KEY}` };
  }

  // A segment is one MediaRecorder run: one webm header, one transcriber
  // stream. A stream resumed mid-container is not reliably decodable, so every
  // reconnect on either side starts a new segment.
  // `format` is Soniox's for raw audio (the phone line); a page sends webm, which Soniox detects.
  // Isolated audio reaches Soniox as PCM either way.
  async startSegment(format = { audio_format: "auto" }) {
    // Synchronous up to the first await: the header chunk arrives right behind
    // the `seg` message and must land in pendingAudio.
    this.closeTranscriber();
    const seg = { n: this.meta.segs.length, start_s: this.elapsed(),
                  ...(format.audio_format !== "auto" ? { raw: format } : {}) };
    this.meta.segs.push(seg);
    const page = this.talk() && format.audio_format === "auto";
    if (page) {
      this.run = new RunAudio();
      this.boundary = 0;
    }
    const opened = this.openStream(format, page ? 0 : null);
    await this.saveMeta();
    await opened;
  }

  // One transcriber stream for the current segment. `sample`: where it starts
  // in a talk page's recorder run (null for other audio); `pcm`: fed the run's
  // decoded audio rather than its webm (a stream opened mid-run).
  // Synchronous up to its first await.
  async openStream(format, sample, pcm = false) {
    this.pendingAudio = [];
    this.pendingDropped = 0;
    this.sttOpening = true;
    const seg = this.meta.segs.at(-1);
    const rate = this.isolationRate(format);
    let iso = null;
    if (rate) {
      iso = this.iso = new Isolation({
        url: this.env.KRISP_URL ?? KRISP_URL, token: () => this.krispToken(), rate,
        send: (frame) => {
          this.hearVoice(new Int16Array(frame.buffer, frame.byteOffset, frame.byteLength >> 1));
          this.toTranscriber(frame);
        },
        report: (why) => this.addEntry("event", {
          text: `voice isolation off until the audio restarts (${why}); the transcriber hears unfiltered audio` }).catch(() => {}),
      });
      format = { audio_format: "pcm_s16le", sample_rate: rate, num_channels: 1 };
    }
    this.feedPcm = pcm && !iso;
    const conn = { ws: null, opened: Date.now(), error: null, iso, sample, part: this.nextPart(),
                   offset: seg.start_s + (sample ?? 0) / ISO_RATE, held: this.catchup?.batching ? [] : null };
    if (conn.held) this.catchup.waiting.push(conn);

    let ws;
    try {
      const resp = await fetch(this.env.SONIOX_URL, { headers: this.sonioxHeaders() });
      ws = resp.webSocket;
      if (!ws) {
        this.sttOpening = false;
        await this.addEntry("event", { text: `transcriber refused the connection (HTTP ${resp.status}); no transcript until the device reconnects` });
        return;
      }
    } catch (e) {
      this.sttOpening = false;
      await this.addEntry("event", { text: `transcriber unreachable (${e}); no transcript until the device reconnects` });
      return;
    }
    ws.accept();
    conn.ws = ws;
    ws.send(JSON.stringify({
      model: SONIOX_MODEL, ...format, language_hints: ["en"],
      enable_speaker_diarization: true, enable_endpoint_detection: true,
      ...(this.talk() ? TALK_ENDPOINT : {}),
      ...(this.meta.keyterms.length ? { context: { terms: this.meta.keyterms } } : {}),
    }));
    this.stt = ws;
    this.conn = conn;
    this.sttOpening = false;
    ws.addEventListener("message", (m) => this.onTranscript(m.data, conn));
    ws.addEventListener("close", (c) => this.onTranscriberClosed(conn, c.code));
    ws.addEventListener("error", () => this.onTranscriberClosed(conn, 1006));
    for (const chunk of this.pendingAudio) ws.send(chunk);
    this.pendingAudio = [];
    clearInterval(this.keepalive);
    this.keepalive = setInterval(() => {
      // A catch-up holds the audio back from the stream it may yet give it to.
      if (this.stt === ws && (Date.now() - this.lastAudioAt > 3000 || this.catchup)) {
        try { ws.send(JSON.stringify({ type: "keepalive" })); } catch {}
      }
      this.checkAudioStall();
    }, KEEPALIVE_MS);
  }

  // Talk mode's isolation runs on 16-bit PCM: a page's webm is decoded to it,
  // and the phone line's L16 already is. Other call codecs go as they are.
  isolationRate(format) {
    if (!this.talk() || !this.meta.isolate) return 0;
    if (!this.env.KRISP_API_KEY) {
      if (!this.isoUnset) {
        this.isoUnset = true;
        this.addEntry("event", { text: "voice isolation is unavailable (the relay has no KRISP_API_KEY); the transcriber hears unfiltered audio" }).catch(() => {});
      }
      return 0;
    }
    if (format.audio_format === "auto") return ISO_RATE;
    if (format.audio_format === "pcm_s16le" && [8000, 16000].includes(format.sample_rate)) return format.sample_rate;
    return 0;
  }

  // Session tokens are reused while they have a while left.
  async krispToken() {
    const now = Date.now();
    if (this.krisp && this.krisp.until - now > 10 * 60_000) return this.krisp.key;
    const resp = await fetch(`${this.env.KRISP_API_URL ?? KRISP_API_URL}/v2/sdk/tokens/session`, {
      method: "POST",
      headers: { Authorization: `api-key ${this.env.KRISP_API_KEY}`, "content-type": "application/json" },
      body: JSON.stringify({ usage_type: "viva", expiration_ttl: KRISP_TOKEN_MIN }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!body.data?.session_key) throw new Error(`Krisp refused a token: ${body.error_code ?? `HTTP ${resp.status}`}`);
    this.krisp = { key: body.data.session_key, until: now + KRISP_TOKEN_MIN * 60_000 };
    return this.krisp.key;
  }

  toTranscriber(chunk) {
    if (this.stt) {
      try { this.stt.send(chunk); } catch {}
    } else if (this.sttOpening) {
      if (this.pendingAudio.length < PENDING_AUDIO_MAX) return this.pendingAudio.push(chunk);
      if (this.pendingDropped++) return;
      this.addEntry("event", { text: "the transcriber is taking too long to open: audio is being lost until it does" }).catch(() => {});
    }
  }

  // An empty frame makes Soniox send its last finals and close; the old
  // listener still lands them. Resolves on close (or after 3s) and once a
  // catch-up's turns are in, for end().
  closeTranscriber() {
    const caught = this.endCatchUp();
    this.iso?.close();                  // the frames Krisp still holds, before the end of stream
    this.iso = null;
    this.run?.free();
    this.run = null;
    this.feedPcm = false;
    const ws = this.stt;
    this.stt = this.conn = null;
    clearInterval(this.keepalive);
    if (!ws) return caught;
    return Promise.all([caught, new Promise((resolve) => {
      const done = () => { clearTimeout(timer); resolve(); };
      const timer = setTimeout(() => { try { ws.close(1000); } catch {} resolve(); }, 3000);
      ws.addEventListener("close", done);
      try { ws.send(""); } catch { done(); }
    })]);
  }

  // The stream goes unheard from here: no empty frame, since its last finals
  // would repeat what a catch-up's batch transcribes.
  dropStream() {
    if (this.iso) {
      this.iso.send = () => {};
      this.iso.stop();
      this.iso = null;
    }
    if (this.conn) this.conn.dead = true;
    try { this.stt?.close(1000); } catch {}
    this.stt = this.conn = null;
    clearInterval(this.keepalive);
  }

  async onTranscriberClosed(conn, code) {
    if (this.stt !== conn.ws) return;        // one we closed on purpose
    this.stt = null;
    clearInterval(this.keepalive);
    await this.flushTurn();
    if (!this.live() || !this.holder) return;
    const why = conn.error ?? `ws ${code}`;
    // An immediate failure (bad key) would recur on every restart; stop looping.
    if (Date.now() - conn.opened < 5000 && ++this.quickFails >= 3) {
      await this.addEntry("event", { text: `transcriber keeps failing (${why}); no transcript until the device reconnects` });
      return;
    }
    await this.addEntry("event", { text: `transcriber dropped (${why}); restarting the recorder` });
    // Raw call audio can resume anywhere; a page answers with a fresh webm segment.
    if (this.holder === this.phone) await this.startSegment(this.phoneFormat);
    else this.toHolder({ type: "restart" });
  }

  // --- audio and archive -----------------------------------------------------

  // A connected page that stops sending is otherwise silent news: Chrome froze a
  // hidden page with its socket still open and its mic still held.
  checkAudioStall() {
    if (this.audioStalledAt || !this.holder || this.grace || !this.live() || !this.lastAudioAt) return;
    // A page that can resend what it recorded only matters once the grace is spent.
    const after = this.segRec != null ? this.graceMs() : AUDIO_STALL_MS;
    if (Date.now() - this.lastAudioAt < after) return;
    this.audioStalledAt = this.lastAudioAt;
    const who = this.ui(this.holder);
    this.addEntry("event", { text: `${who} stopped sending audio, with its socket still open: nothing is heard until it resumes` }).catch(() => {});
  }

  async onAudio(chunk) {
    this.lastAudioAt = Date.now();
    // Forward before any await, so chunks reach the transcriber in arrival order.
    const pcm = this.run ? this.decode(chunk) : null;
    if (pcm?.length && !this.iso) this.hearVoice(pcm);
    if (this.catchup && !this.catchup.batching) {
      this.catchup.chunks.push(chunk);
      this.catchUpHeard();
    } else this.forward(chunk, pcm);
    if (this.audioStalledAt) {
      const s = Math.round((this.lastAudioAt - this.audioStalledAt) / 1000);
      this.audioStalledAt = null;
      const who = this.ui(this.holder);
      this.addEntry("event", { text: `${who} audio is back after ${s}s; nothing was heard in between` }).catch(() => {});
    }
    if (this.meta.archive) await this.archive(chunk);
  }

  // A chunk, or the run's PCM for it, to the stream that takes that form.
  forward(chunk, pcm) {
    if (!this.run) return this.iso ? this.iso.push(new Uint8Array(chunk)) : this.toTranscriber(chunk);
    if (!this.iso && !this.feedPcm) return this.toTranscriber(chunk);
    if (!pcm?.length) return;
    if (this.iso) this.iso.push(pcmBytes(pcm));
    else this.toTranscriber(pcmBytes(pcm));
  }

  // Null once the run's webm can't be followed, until the next recorder run.
  decode(chunk) {
    if (this.run.failed) return null;
    try {
      return this.run.push(chunk);
    } catch (e) {
      this.run.failed = true;
      // A stream fed decoded audio (isolation, or opened by a catch-up) needs a
      // fresh recorder; one fed the webm still gets it, and only pauses go unseen.
      if (!this.iso && !this.feedPcm) {
        this.addEntry("net", { text: `couldn't decode the page's audio (${e.message}): no pause detection until the recorder restarts` }).catch(() => {});
        if (this.catchup && !this.catchup.batching) this.replayBacklog();
        return null;
      }
      this.addEntry("event", { text: `couldn't decode the page's audio (${e.message}); restarting the recorder` }).catch(() => {});
      this.toHolder({ type: "restart" });
      return null;
    }
  }

  // --- catching up a backlog (README, "Catching up") -----------------------------

  // At a talk page's rejoin, before its resend arrives: `behind` chunks are coming.
  beginCatchUp(behind) {
    if (!this.run || this.run.failed || this.holder === this.phone || this.catchup?.batching) return;
    const c = this.catchup;
    if (c) {                                   // dropped again before the first was cut: one backlog
      Object.assign(c, { phase: "burst", until: this.segChunks + behind });
    } else {
      if (behind * NOMINAL_CHUNK_S < this.cfg("CATCHUP_MIN_S", CATCHUP_MIN_S)) return;
      this.catchup = { phase: "burst", until: this.segChunks + behind, from: this.run.samples,
                       chunks: [], batching: false, waiting: [] };
    }
    clearTimeout(this.catchup.timer);
    this.catchup.timer = setTimeout(() => this.endBurst(), BURST_WAIT_MS);
  }

  cfg(name, dflt) { return Number(this.env[name] ?? dflt); }

  // Each chunk of the resend, then of live audio while a pause is awaited.
  catchUpHeard() {
    const c = this.catchup, run = this.run;
    if (c.phase === "burst") {
      if (this.segChunks >= c.until) this.endBurst();
      return;
    }
    const waited = (run.heard - c.waitFrom) / ISO_RATE;
    const late = waited >= this.cfg("PAUSE_LATE_AFTER_S", PAUSE_LATE_AFTER_S);
    const need = late ? this.cfg("PAUSE_LATE_S", PAUSE_LATE_S) : this.cfg("PAUSE_S", PAUSE_S);
    if (run.quietS() >= need) this.cut(this.midPause());
    else if (waited >= this.cfg("PAUSE_CAP_S", PAUSE_CAP_S)) this.cut(run.heard);
  }

  midPause() { return this.run.quietFrom + Math.floor((this.run.heard - this.run.quietFrom) / 2); }

  // The resend is in: cut now if Louie is already quiet, wait for a pause if
  // the backlog is big enough to be worth the wait, else let the stream have it.
  endBurst() {
    const c = this.catchup;
    if (c?.phase !== "burst") return;
    clearTimeout(c.timer);
    const backlog = (this.run.samples - c.from) / ISO_RATE;
    if (backlog >= this.cfg("CATCHUP_MIN_S", CATCHUP_MIN_S) && this.run.quietS() >= this.cfg("PAUSE_S", PAUSE_S)) {
      return this.cut(this.midPause());
    }
    if (backlog >= this.cfg("CATCHUP_WAIT_MIN_S", CATCHUP_WAIT_MIN_S)) {
      Object.assign(c, { phase: "wait", waitFrom: this.run.heard });
      return;
    }
    this.replayBacklog();
  }

  // Not worth a batch after all: the stream gets the backlog, ~1.1x real time.
  replayBacklog() {
    const c = this.catchup;
    clearTimeout(c.timer);
    this.catchup = null;
    if (this.iso || this.feedPcm) {
      if (!this.run.failed) this.forward(null, this.run.pcm(c.from, this.run.samples));
    } else for (const chunk of c.chunks) this.toTranscriber(chunk);
  }

  // [boundary, x] goes to the batch; a fresh stream takes the run from
  // PREROLL_S before x, the overlap the merge splits. `live` false: the run
  // is ending, and the next segment's stream takes over.
  cut(x, live = true) {
    const c = this.catchup, run = this.run;
    clearTimeout(c.timer);
    const keptFrom = run.kept[0]?.at ?? run.samples;
    const from = Math.min(x, Math.max(this.boundary ?? 0, keptFrom));
    Object.assign(c, { phase: "batch", batching: true, from, x, segStart: this.meta.segs.at(-1).start_s,
                       lost_s: Math.max(0, keptFrom - (this.boundary ?? 0)) / ISO_RATE, at: Date.now(),
                       part: this.nextPart() });        // before the fresh stream's, as its words come first
    // The old stream's open turn and late finals are the batch's to transcribe now.
    this.dropStream();
    clearTimeout(this.holdTimer);
    this.cur = this.pending = this.holdTimer = null;
    const clip = run.pcm(from, x);
    if (live) {
      c.liveFrom = Math.max(from, x - this.cfg("PREROLL_S", PREROLL_S) * ISO_RATE);
      this.openStream(PCM_FORMAT, c.liveFrom, true);
      this.forward(null, run.pcm(c.liveFrom, run.samples));
    }
    c.done = this.catchUp(clip).catch((e) => this.addEntry("event", { text: `catching up failed (${e.message})` }));
  }

  // At a run's end or the session's: a pending catch-up is cut where the audio stops.
  endCatchUp() {
    const c = this.catchup;
    if (!c) return Promise.resolve();
    if (!c.batching) {
      if (!this.run || this.run.failed) { this.replayBacklog(); return Promise.resolve(); }
      this.cut(this.run.samples, false);
    }
    return c.done;
  }

  async catchUp(clip) {
    const c = this.catchup;
    const context = { ...(this.meta.keyterms.length ? { terms: this.meta.keyterms } : {}),
                      ...(this.recent?.length ? { text: this.recent.join("\n") } : {}) };
    const audio = wav(PCM_FORMAT, pcmBytes(clip));
    let tokens = null, how = "batch", why = null;
    for (let i = 0; i < 2 && !tokens; i++) {
      tokens = await this.sonioxBatch(audio, context).catch((e) => { why = e.message; return null; });
    }
    c.batchS = (Date.now() - c.at) / 1000;
    if (!tokens) {
      how = "a slower stream";
      tokens = await this.replayClip(clip).catch((e) => { why += `; then ${e.message}`; return null; });
    }
    await this.mergeCatchUp(tokens ?? []);
    const s = ((c.x - c.from) / ISO_RATE).toFixed(1);
    if (!tokens) return this.addEntry("event", { text: `couldn't transcribe ${s}s of backlog (${why}): what was said then is lost` });
    const lost = c.lost_s > 0.5 ? `; its first ${Math.round(c.lost_s)}s were too old to keep, and are lost` : "";
    const took = `${((Date.now() - c.at) / 1000).toFixed(1)}s (batch ${c.batchS.toFixed(1)}s, then ${(c.finalsS ?? 0).toFixed(1)}s for the new stream's words)`;
    await this.addEntry(lost ? "event" : "net", { text:
      `caught up ${s}s of backlog by ${how} in ${took}${why ? ` (batch failed: ${why})` : ""}${lost}` });
  }

  // The batch's words before the split, then each held stream's from it. The
  // held streams are let go whatever happens: they are the live transcript.
  async mergeCatchUp(batch) {
    const c = this.catchup;
    try {
      await this.injectBatch(c, batch);
    } finally {
      this.catchup = null;
      for (const held of c.waiting) {
        while (held.held.length) await this.handleTranscript(held.held.shift(), held);
        held.held = null;
      }
    }
  }

  async injectBatch(c, batch) {
    const toks = batch.filter((t) => t.text && t.text !== "<end>")
                      .map((t) => ({ ...t, sample: c.from + msSamples(t.start_ms ?? 0) }));
    const own = c.waiting.find((conn) => conn.sample === c.liveFrom && c.liveFrom != null);
    let until = c.x, next = null;
    if (own) {
      const waited = Date.now();
      await this.finalsCover(own, c.x);
      c.finalsS = (Date.now() - waited) / 1000;
      const live = [];
      for (const raw of own.held) {
        let m;
        try { m = JSON.parse(raw); } catch { continue; }
        for (const t of m.tokens ?? []) {
          if (t.is_final && t.text !== "<end>") live.push({ ...t, sample: own.sample + msSamples(t.start_ms ?? 0) });
        }
      }
      const target = Math.min(c.liveFrom + SPLIT_AFTER_S * ISO_RATE, c.x - ISO_RATE);
      const bw = words(toks).filter((w) => w.sample >= c.liveFrom);
      const lw = words(live).filter((w) => w.sample < c.x);
      let best = null;
      for (const b of bw) {
        for (const l of lw) {
          if (b.norm !== l.norm || Math.abs(b.sample - l.sample) > msSamples(AGREE_MS)) continue;
          if (!best || Math.abs(b.sample - target) < Math.abs(best[0].sample - target)) best = [b, l];
        }
      }
      until = best ? best[0].sample : target;
      own.keepFrom = best ? best[1].sample : target;
      next = live.find((t) => t.sample >= own.keepFrom)?.sample ?? null;
    }
    const gap = Math.max(BATCH_TURN_GAP_S, this.holdMs() / 1000) * ISO_RATE;
    const conn = { sample: c.from, offset: c.segStart + c.from / ISO_RATE, iso: null, part: c.part };
    let end = null, run = [];
    // Words heard over Claude's voice, judged as one utterance once it ends.
    const settle = async () => {
      if (!run.length) return;
      if (this.echoes(run)) this.dropEcho(run);
      else for (const r of run) await this.addFinal(r.tok, r.at, conn);
      run = [];
    };
    for (const t of toks) {
      if (t.sample >= until) break;
      // Tokens are pieces of words, sometimes far apart: only a new word can start a turn.
      if (end != null && /^\s/.test(t.text) && t.sample - end >= gap) {
        await settle();
        await this.flushTurn();
      }
      const at = conn.offset + (t.start_ms ?? 0) / 1000;
      end = c.from + msSamples(t.end_ms ?? t.start_ms ?? 0);
      if (this.duringVoice(at)) { run.push({ tok: t, at }); continue; }
      await settle();
      await this.addFinal(t, at, conn);
    }
    await settle();
    if (end != null && (!own || next == null || next - end >= gap)) await this.flushTurn();
  }

  // The batch is usually back before the fresh stream has finalized the
  // overlap's words, and without them the split can't find a word both agree on.
  async finalsCover(conn, x) {
    const need = (x - conn.sample) / ISO_RATE * 1000;
    const deadline = Date.now() + this.cfg("FINALS_WAIT_MS", FINALS_WAIT_MS);
    let seen = 0;
    while (Date.now() < deadline) {
      for (; seen < conn.held.length; seen++) {
        try { if ((JSON.parse(conn.held[seen]).final_audio_proc_ms ?? 0) >= need) return; } catch {}
      }
      await sleep(100);
    }
  }

  // Soniox's async API on a clip held in memory: tokens timed from its start.
  async sonioxBatch(audio, context) {
    const base = this.env.SONIOX_API_URL ?? SONIOX_API_URL;
    const auth = { Authorization: `Bearer ${this.env.SONIOX_API_KEY}` };
    const call = async (method, path, body) => {
      const resp = await fetch(`${base}/v1${path}`, {
        method, body: body instanceof FormData || body == null ? body : JSON.stringify(body),
        headers: body == null || body instanceof FormData ? auth : { ...auth, "content-type": "application/json" },
      });
      if (!resp.ok) throw new Error(`${method} ${path.split("/")[1]}: HTTP ${resp.status}`);
      return resp.status === 204 ? null : resp.json();
    };
    const form = new FormData();
    form.append("file", new Blob([audio], { type: "audio/wav" }), "backlog.wav");
    const file = await call("POST", "/files", form);
    try {
      const job = await call("POST", "/transcriptions", { model: SONIOX_ASYNC_MODEL, file_id: file.id,
                                                          language_hints: ["en"], context,
                                                          enable_speaker_diarization: true });
      try {
        const deadline = Date.now() + this.cfg("BATCH_DEADLINE_MS", BATCH_DEADLINE_MS);
        for (;;) {
          await sleep(BATCH_POLL_MS);
          const st = await call("GET", `/transcriptions/${job.id}`).catch(() => ({}));   // a 429 or a blip: poll again
          if (st.status === "completed") return (await call("GET", `/transcriptions/${job.id}/transcript`)).tokens ?? [];
          if (st.status === "error") throw new Error(st.error_message ?? "transcription failed");
          if (Date.now() > deadline) throw new Error("timed out");
        }
      } finally {
        call("DELETE", `/transcriptions/${job.id}`).catch(() => {});
      }
    } finally {
      call("DELETE", `/files/${file.id}`).catch(() => {});
    }
  }

  // The fallback: a stream of its own, fed the clip at once (Soniox paces it).
  async replayClip(clip) {
    const resp = await fetch(this.env.SONIOX_URL, { headers: this.sonioxHeaders() });
    const ws = resp.webSocket;
    if (!ws) throw new Error(`transcriber refused the connection (HTTP ${resp.status})`);
    ws.accept();
    const tokens = [];
    const done = new Promise((resolve) => {
      const timer = setTimeout(resolve, clip.length / ISO_RATE * 1500 + 30_000);
      const finish = () => { clearTimeout(timer); resolve(); };
      ws.addEventListener("message", (m) => {
        let msg;
        try { msg = JSON.parse(m.data); } catch { return; }
        for (const t of msg.tokens ?? []) if (t.is_final) tokens.push(t);
        if (msg.finished || msg.error_code) finish();
      });
      ws.addEventListener("close", finish);
    });
    ws.send(JSON.stringify({ model: SONIOX_MODEL, ...PCM_FORMAT, language_hints: ["en"],
                             enable_speaker_diarization: true, enable_endpoint_detection: true, ...TALK_ENDPOINT,
                             ...(this.meta.keyterms.length ? { context: { terms: this.meta.keyterms } } : {}) }));
    const bytes = pcmBytes(clip);
    for (let i = 0; i < bytes.length; i += 32_000) ws.send(bytes.slice(i, i + 32_000));
    ws.send("");
    await done;
    try { ws.close(1000); } catch {}
    return tokens;
  }

  async archive(chunk) {
    const seg = this.meta.segs.length - 1;
    if (seg < 0) return;
    if (this.arch && this.arch.seg !== seg) await this.flushArchive();
    if (!this.arch) this.arch = { seg, part: 0, chunks: [], bytes: 0 };
    this.arch.chunks.push(new Uint8Array(chunk));
    this.arch.bytes += chunk.byteLength;
    if (this.arch.bytes >= ARCHIVE_ROW_BYTES) await this.flushArchive(true);
  }

  async flushArchive(sameSegment = false) {
    const a = this.arch;
    if (!a || !a.bytes) { if (!sameSegment) this.arch = null; return; }
    await this.ctx.storage.put(`a:${pad(a.seg)}:${pad(a.part)}`, concat(a.chunks));
    this.arch = sameSegment ? { seg: a.seg, part: a.part + 1, chunks: [], bytes: 0 } : null;
  }

  // --- lifecycle -------------------------------------------------------------

  async end(reason) {
    if (!this.meta || this.meta.state === "ended") return;
    if (this.grace) { clearTimeout(this.grace.timer); this.grace = null; }
    if (this.speaking) await this.finishSpeak(this.speaking, "interrupted", `session ended: ${reason}`);
    if (this.meta.call) {
      // Cleared so the late hangup webhook is ignored: it would re-arm over the alarm the end sets.
      const out = await this.hangUp();
      this.meta.call = null;
      await this.addEntry("event", { text: out.ok ? "hung up the phone line" : `could not hang up the phone line: ${out.error}` });
    }
    await this.closeVoice();
    await this.closeTranscriber();          // its last finals land before the end entry
    await this.flushTurn();
    await this.flushArchive();
    if (this.meta.waiting) {
      await this.messageOutcome({ status: "not_delivered", reason: `session ended: ${reason}`, spoken: "",
                                  unspoken: this.meta.waiting.text });
      delete this.meta.waiting;
    }
    this.meta.state = "ended";
    this.meta.ended_at = Date.now();
    this.meta.end_reason = reason;
    await this.addEntry("event", { text: `session ended: ${reason}` });
    this.toScreens({ type: "ended", reason });
    for (const ws of this.events) { try { ws.close(1000, "session ended"); } catch {} }
    this.events.clear();
    await this.registry("/put", { id: this.meta.id, state: "ended" });
    await this.ctx.storage.setAlarm(Date.now() + KEEP_MS);
  }

  async alarm() {
    if (!(await this.load())) return;
    const now = Date.now();
    if (this.grace && now >= this.grace.at + this.graceMs()) await this.expireGrace();
    if (this.meta.state === "armed" && now - this.meta.created_at >= ARMED_TTL_MS) {
      this.meta.state = "expired";
      await this.saveMeta();
      await this.registry("/put", { id: this.meta.id, state: "expired" });
      await this.ctx.storage.setAlarm(now + KEEP_MS);
    } else if (this.live() && this.meta.absent_since && !this.meta.call && now - this.meta.absent_since >= DEVICE_GONE_MS) {
      await this.end(`no screen was open for ${Math.round(DEVICE_GONE_MS / 60000)} minutes`);
    } else if (this.live() && this.meta.no_audio_since && now - this.meta.no_audio_since >= NO_AUDIO_MAX_MS) {
      await this.end(`no audio for ${Math.round(NO_AUDIO_MAX_MS / 60000)} minutes`);
    } else if ((this.meta.state === "ended" || this.meta.state === "expired") &&
               now - (this.meta.ended_at ?? this.meta.created_at) >= KEEP_MS) {
      await this.ctx.storage.deleteAll();
      this.meta = null;
    } else if (this.live()) {
      await this.armTimer();
    }
  }

  // A room with no screen open ends after minutes; one Louie is in without audio
  // (he left it, or the screen holding it dropped) gets an hour.
  async armTimer() {
    const due = [this.meta.absent_since && this.meta.absent_since + DEVICE_GONE_MS,
                 this.meta.no_audio_since && this.meta.no_audio_since + NO_AUDIO_MAX_MS,
                 this.meta.grace && this.meta.grace.at + this.graceMs()].filter(Boolean);
    if (due.length) await this.ctx.storage.setAlarm(Math.min(...due));
  }

  // --- screens and the audio holder ----------------------------------------------
  //
  // Any number of pages can be in the room: each sees it and controls it. At
  // most one holds the audio; its mic is what the transcriber hears and
  // Claude's voice plays on it. Moving the audio ends the old holder's stream.

  async setHolder(ws, why) {
    const old = this.holder;
    if (old === ws) return;
    if (this.grace) { clearTimeout(this.grace.timer); this.grace = null; }
    delete this.meta.grace;
    clearTimeout(this.lineGrace);
    this.lineGrace = this.lineResume = null;
    this.segRec = null;
    this.segChunks = 0;
    this.resuming = null;
    let closing = null;
    if (old) {
      this.holder = null;            // nothing more of its audio is taken
      this.voiceReady = false;
      if (this.speaking) await this.finishSpeak(this.speaking, "interrupted", SPEAK_CUT_BY[why] ?? why);
      // The old stream's last words are still being recognised: they land on the
      // open turn, which closes once they have (at the end), not before.
      closing = this.closeTranscriber();
      if (old !== this.phone) { try { old.send(JSON.stringify({ type: "release" })); } catch {} }
    }
    this.holder = ws;
    this.meta.audio_since = ws ? Date.now() : null;
    this.mic = null;
    this.audioStalledAt = null;
    this.lastAudioAt = 0;
    Object.assign(this.meta, { hidden_since: null, mic_silent_since: null,
                               no_audio_since: ws ? null : Date.now(), no_audio_why: ws ? null : why,
                               no_audio_from: old && !ws ? this.ui(old) : null });
    await this.saveMeta();
    await this.armTimer();
    this.sendRoom();
    // Not awaited: the new holder's audio must not wait on the old stream.
    if (closing) closing.then(() => this.flushTurn()).catch(() => {});
  }

  // A screen asks for the audio, by tapping "This device" or by reconnecting
  // with the mic it held. Claude is told how long nothing was heard.
  async takeAudio(ws) {
    const old = this.holder;
    const gap = this.meta.no_audio_since ? Math.round((Date.now() - this.meta.no_audio_since) / 1000) : 0;
    const { no_audio_why: why, no_audio_from: from } = this.meta;
    const who = this.ui(ws);
    await this.setHolder(ws, `the audio moved to the ${who}`);
    let text;
    if (old) text = `audio moved from the ${this.ui(old)} to the ${who}`;
    else if (why === "unpicked") text = `recording started on the ${who}`;
    else if (why === "left") text = `Louie turned audio back on, on the ${who}, after ${gap}s; nothing was heard in between`;
    else if (from === who) text = `${who} reconnected after ${gap}s; nothing was heard in between`;
    else text = `audio back on the ${who} after ${gap}s; nothing was heard in between`;
    if (this.meta.waiting) text += "; your waiting message plays now";
    await this.addEntry("event", { text });
    this.playMessage().catch(() => {});
    // The call's audio has moved to a screen: the call itself has no further use.
    if (old && old === this.phone) await this.hangUp();
  }

  async leaveAudio() {
    if (!this.holder) return;
    const wasPhone = this.holder === this.phone;
    await this.setHolder(null, "left");
    await this.addEntry("event", { text: `Louie left audio: nothing is heard until he turns it back on${
      this.talk() ? ". What you `speak` now waits for him as a message, and his page marks the room" : ""}` });
    if (wasPhone) await this.hangUp();
  }

  // --- the phone line ----------------------------------------------------------------
  //
  // Telnyx rings a number (Louie's, passed in each time: none is kept) and its
  // webhooks report the call's progress. The number's last digits are all that
  // is stored.

  async telnyx(path, body) {
    const resp = await fetch(`${this.env.TELNYX_API_URL ?? TELNYX_API_URL}${path}`, {
      method: "POST", headers: { Authorization: `Bearer ${this.env.TELNYX_API_KEY}`, "content-type": "application/json" },
      body: JSON.stringify(body ?? {}),
    });
    const out = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(`Telnyx ${path} returned ${resp.status}: ${JSON.stringify(out.errors ?? out).slice(0, 200)}`);
    return out.data ?? {};
  }

  // Data may be dead when the call is wanted, so it can open a room no screen has.
  async goLive() {
    if (this.meta.state !== "armed") return;
    Object.assign(this.meta, { state: "live", started_at: Date.now(), no_audio_since: Date.now(),
                               no_audio_why: "unpicked" });
    await this.registry("/put", { id: this.meta.id, state: "live" });
    await this.armTimer();
  }

  async dial(to, byLouie) {
    if (this.meta.state !== "armed" && !this.live()) return { ok: false, error: `session is ${this.meta.state}` };
    if (!this.env.TELNYX_API_KEY || !this.env.TELNYX_CONNECTION_ID || !this.env.TELNYX_FROM) {
      return { ok: false, error: "the relay has no phone line set up" };
    }
    to = String(to ?? "").trim();
    if (!E164_RE.test(to) && !SIP_RE.test(to)) {
      return { ok: false, error: "the number must be E.164, like +14155550123, or a SIP URI like sip:user@host" };
    }
    if (this.meta.call) return { ok: false, error: `a call is already ${this.meta.call.state}` };
    const key = randomKey();
    const origin = this.meta.origin;
    let data;
    try {
      data = await this.telnyx("/v2/calls", {
        connection_id: this.env.TELNYX_CONNECTION_ID, from: this.env.TELNYX_FROM, to,
        timeout_secs: RING_S, preferred_codecs: "AMR-WB,G722,PCMU",
        webhook_url: `${origin}/telnyx`, client_state: btoa(JSON.stringify({ id: this.meta.id })),
        stream_url: `${origin.replace(/^http/, "ws")}/phone?id=${this.meta.id}&k=${key}`,
        stream_track: "inbound_track", stream_bidirectional_mode: "rtp", stream_bidirectional_codec: "L16",
        stream_bidirectional_sampling_rate: PHONE_RATE,
      });
    } catch (e) {
      await this.addEntry("event", { text: `could not call Louie's phone: ${e.message}` });
      return { ok: false, error: e.message };
    }
    await this.goLive();
    // Only a number's last digits, or a SIP URI's host, are kept.
    const isNumber = E164_RE.test(to);
    const label = isNumber ? `…${to.slice(-4)}` : `sip:…@${to.split("@")[1].split(";")[0]}`;
    this.meta.call = { state: "dialing", ccid: data.call_control_id, key, label, at: Date.now() };
    this.lineN = 0;
    this.lineMarks = false;
    const what = isNumber ? `his phone (${label})` : label;
    await this.addEntry("event", { text: `${byLouie ? "Louie asked for a call: " : ""}calling ${what}` });
    this.sendRoom();
    return { ok: true, state: "dialing" };
  }

  async hangUp() {
    const call = this.meta.call;
    if (!call) return { ok: false, error: "no call" };
    try { await this.telnyx(`/v2/calls/${encodeURIComponent(call.ccid)}/actions/hangup`); }
    catch (e) { return { ok: false, error: e.message }; }
    return { ok: true };
  }

  // --- waking Claude (quick start) ----------------------------------------------------
  //
  // A fire that worked isn't repeated (two Claudes in one room); a failed one is.
  async fireRoutine() {
    if (this.meta.fire?.ok) return this.meta.fire;
    // Two quick presses mustn't both fire: the object takes requests while one awaits Anthropic.
    this.firing ??= this.fireOnce().finally(() => { this.firing = null; });
    return this.firing;
  }

  async fireOnce() {
    const { ROUTINE_ID: rid, ROUTINE_TOKEN: token } = this.env;
    let fire;
    try {
      if (!rid || !token) throw new Error("the relay has no routine set up (ROUTINE_ID, ROUTINE_TOKEN)");
      const resp = await fetch(`${this.env.ANTHROPIC_API_URL ?? ANTHROPIC_API_URL}/v1/claude_code/routines/${encodeURIComponent(rid)}/fire`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "anthropic-beta": ROUTINE_BETA,
                   "anthropic-version": "2023-06-01", "content-type": "application/json" },
        body: JSON.stringify({ text: `intercom ${this.meta.mode} room ${this.meta.id}` }),
      });
      const out = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(`the routine returned ${resp.status}: ${JSON.stringify(out.error ?? out).slice(0, 200)}`);
      fire = { ok: true, at: Date.now(), url: out.claude_code_session_url ?? null };
      await this.addEntry("event", { text: `Claude woken by the button (${fire.url ?? "no session link"})` });
    } catch (e) {
      fire = { ok: false, at: Date.now(), error: e.message };
      await this.addEntry("event", { text: `could not wake Claude: ${e.message}` });
      // As a note, so the screen says so; the room may not be live yet, which `note` requires.
      const text = "Couldn't wake Claude";
      this.meta.last_note = { text, at: Date.now() };
      this.toScreens({ type: "note", text });
    }
    this.meta.fire = fire;
    await this.saveMeta();
    // Louie is already in the room: the tap takes him to the woken Claude's session.
    if (fire.ok && fire.url) {
      await this.notify({ title: "Intercom launched", body: `Claude is joining ${this.meta.id}. Tap to open its session.`,
                          url: fire.url, tag: `quick-${this.meta.id}` }, QUICK_PUSH_TTL_S);
    }
    return fire;
  }

  async notify(message, ttl) {
    try {
      const line = await notifyLouie(this.env, message, ttl);
      if (line) await this.addEntry("net", { text: line });
    } catch (e) {
      await this.addEntry("net", { text: `notification "${message.title}" failed: ${e.message}` }).catch(() => {});
    }
  }

  // Webhooks for any other call (an old one, a retry) are ignored.
  async onTelnyx(event) {
    const type = event?.event_type, p = event?.payload ?? {};
    const call = this.meta.call;
    if (!call || p.call_control_id !== call.ccid) return;
    if (type === "call.initiated" && call.state === "dialing") {
      call.state = "ringing";
      await this.saveMeta();
    } else if (type === "call.answered") {
      call.state = "up";
      call.up_at = Date.now();
      await this.addEntry("event", { text: "phone line connected" });
    } else if (type === "call.hangup") {
      this.meta.call = null;
      if (!this.screens.size) this.meta.absent_since = Date.now();
      const how = [p.hangup_cause, p.hangup_source && `by the ${p.hangup_source}`].filter(Boolean).join(", ");
      const what = call.state === "up" ? `phone line ended after ${Math.round((Date.now() - call.up_at) / 1000)}s`
                                       : "the call to Louie's phone was not answered";
      await this.addEntry("event", { text: `${what}${how ? ` (${how})` : ""}` });
      await this.armTimer();
    } else if (type?.startsWith("streaming.")) {
      // Telnyx's own reconnects send none of these: a failure is the one worth keeping.
      return this.logLine(`Telnyx ${type}${p.failure_reason ? `: ${p.failure_reason}` : ""}`);
    } else {
      return;
    }
    this.sendRoom();
  }

  // Telnyx's media stream for the call. Once it starts, the line holds the
  // room's audio, and whatever held it lets go. Each socket is logged quietly
  // (where it came in, how it ended), so drops can be traced afterwards.
  acceptPhone(req) {
    const [client, server] = Object.values(new WebSocketPair());
    server.accept();
    const line = { n: ++this.lineN, at: Date.now(), ip: req.headers.get("cf-connecting-ip") ?? "?",
                   colo: req.headers.get("x-colo") || "?", lastAt: 0, ts: null, closed: false };
    this.lines.set(server, line);
    server.addEventListener("message", (m) => this.onPhoneFrame(server, m.data).catch(() => {}));
    const gone = async (c) => {
      if (line.closed) return;
      line.closed = true;
      try { server.close(1000); } catch {}             // completes Telnyx's close handshake
      this.lines.delete(server);
      const last = line.lastAt ? `${secsSince(line.lastAt)}s ago` : "never";
      await this.logLine(`line stream #${line.n} closed (${c?.code ?? "error"}${c?.reason ? ` ${c.reason}` : ""}) ` +
                         `after ${secsSince(line.at)}s; its audio last came ${last}`);
      if (this.phone !== server) return;
      if (this.holder === server && !line.stopped && this.meta.call?.state === "up") return this.lineDropped(server, line);
      if (this.holder === server) await this.setHolder(null, "call ended");
      this.phone = null;
    };
    server.addEventListener("close", gone);
    server.addEventListener("error", () => gone(null));
    return new Response(null, { status: 101, webSocket: client });
  }

  async onPhoneFrame(ws, raw) {
    let m;
    try { m = JSON.parse(raw); } catch { return; }
    const line = this.lines.get(ws);
    if (m.event === "start") {
      const f = m.start?.media_format ?? {};
      const format = { ...(PHONE_FORMATS[f.encoding] ?? PHONE_FORMATS.PCMU),
                       ...(f.sample_rate ? { sample_rate: Number(f.sample_rate) } : {}) };
      const old = this.phone;
      const prev = old && this.lines.get(old);
      const note = `line stream #${line?.n} started via ${line?.colo} from ${line?.ip} ` +
        `(stream ${String(m.stream_id ?? "?").slice(0, 8)}${prev ? `; #${prev.n} via ${prev.colo} still open, ` +
        `its audio last came ${prev.lastAt ? `${secsSince(prev.lastAt)}s ago` : "never"}` : ""})`;
      // Swapped before anything awaits: the stream's audio is right behind its start.
      if (old && old !== ws && this.holder === old) {
        await this.resumeLine(ws, old, format);
        return this.logLine(note);
      }
      this.phone = ws;
      this.phoneFormat = format;
      await this.takeAudio(ws);
      await this.startSegment(this.phoneFormat);
      await this.logLine(note);
    } else if (m.event === "media" && ws === this.holder && (m.media?.track ?? "inbound") === "inbound") {
      const now = Date.now();
      if (this.lineResume) this.lineBack(now, m.media);
      if (line) Object.assign(line, { lastAt: now, ts: Number(m.media.timestamp) });
      await this.onAudio(Uint8Array.from(atob(m.media.payload ?? ""), (c) => c.charCodeAt(0)));
    } else if (m.event === "mark" && ws === this.phone) {
      this.onMark(m.mark?.name);
    } else if (m.event === "error") {
      const e = m.payload ?? {};
      await this.logLine(`Telnyx stream error ${e.code ?? "?"} ${e.title ?? ""}: ${String(e.detail ?? "").slice(0, 120)}`);
    } else if (m.event === "stop") {
      if (line) line.stopped = true;
      if (ws === this.holder) await this.setHolder(null, "call ended");
      try { ws.close(1000); } catch {}
    }
  }

  // Telnyx reconnecting the call's stream: the same call, so the audio hasn't moved.
  async resumeLine(ws, old, format) {
    clearTimeout(this.lineGrace);
    this.lineGrace = null;
    this.lineResume ??= { quietSince: this.lastAudioAt || Date.now(), prev: this.lines.get(old) };
    this.phone = this.holder = ws;
    try { old.close(1000, "replaced"); } catch {}
    const sp = this.speaking;
    if (sp?.phone === old) this.rewindLine(sp, ws);
    if (format.sample_rate !== this.phoneFormat?.sample_rate || format.audio_format !== this.phoneFormat?.audio_format) {
      this.phoneFormat = format;
      await this.startSegment(format);
    }
  }

  // The reconnected stream's first audio says how long nothing was heard; Telnyx's
  // media timestamps, if they carry on across streams, how much call audio was skipped.
  lineBack(now, media) {
    const { quietSince, prev } = this.lineResume;
    this.lineResume = null;
    const gap = now - quietSince;
    const skipped = prev?.ts != null && Number.isFinite(Number(media.timestamp))
      ? `; Telnyx timestamps skip ${Number(media.timestamp) - prev.ts} ms` : "";
    const s = (gap / 1000).toFixed(1);
    // A gap long enough to be called a stall is reported when the audio returns (onAudio).
    if (!this.audioStalledAt && gap >= Number(this.env.LINE_BLIP_MS ?? LINE_BLIP_MS)) {
      this.addEntry("event", { text: `the phone line's audio dropped for ${s}s and came back: anything Louie said in between was lost` }).catch(() => {});
    }
    this.logLine(`line audio back after ${s}s${skipped}`).catch(() => {});
  }

  // Closed mid-call without a `stop`: until Telnyx reconnects, the line still holds the audio.
  lineDropped(server, line) {
    clearTimeout(this.lineGrace);
    this.lineResume ??= { quietSince: this.lastAudioAt || Date.now(), prev: line };
    const ms = Number(this.env.LINE_GRACE_MS ?? LINE_GRACE_MS);
    this.lineGrace = setTimeout(async () => {
      this.lineGrace = null;
      if (this.phone !== server) return;
      if (this.holder === server) await this.setHolder(null, "line dropped");
      this.phone = null;
      await this.addEntry("event", { text: `the phone line's audio stream closed ${Math.round(ms / 1000)}s ago and Telnyx ` +
        "hasn't reconnected it: no audio, though the call may still be up (hang up and call again)" });
    }, ms);
  }

  // Quiet, for tracing drops: a transcript entry nobody is woken by, and the worker's log.
  async logLine(text) {
    console.log(JSON.stringify({ room: this.meta?.id, line: text }));
    if (this.live()) await this.addEntry("net", { text });
  }

  async acceptDevice() {
    const [client, server] = Object.values(new WebSocketPair());
    server.accept();
    this.screens.set(server, { ui: null });
    await this.goLive();
    this.meta.absent_since = null;
    await this.saveMeta();
    await this.armTimer();

    // A socket that died without closing looks open to the page too: it reconnects when these stop.
    this.pinger ??= setInterval(() => {
      if (!this.screens.size) { clearInterval(this.pinger); this.pinger = null; return; }
      this.toScreens({ type: "ping" });
    }, SCREEN_PING_MS);

    server.addEventListener("message", (m) => {
      if (!this.screens.has(server)) return;
      if (typeof m.data !== "string") {
        if (server !== this.holder) return;
        this.segChunks++;
        return this.onAudio(m.data);
      }
      let msg;
      try { msg = JSON.parse(m.data); } catch { return; }
      return this.onDeviceMessage(server, msg);
    });
    const gone = () => { try { server.close(1000); } catch {} return this.dropScreen(server); };
    server.addEventListener("close", gone);
    server.addEventListener("error", gone);
    return new Response(null, { status: 101, webSocket: client });
  }

  async dropScreen(server, replaced = false) {
    if (!this.screens.has(server)) return;
    const who = this.ui(server);
    // The page closes soon after a stop, often before ending is done: not a drop.
    if (this.live() && !this.stopping && server === this.holder) {
      if (this.segRec != null && this.screens.get(server)?.dev) await this.beginGrace(server, replaced);
      else {
        await this.setHolder(null, "dropped");        // while it still has a name
        await this.addEntry("event", { text: `${who} holding the audio disconnected; no audio until it reconnects` });
      }
    }
    this.screens.delete(server);
    if (this.live() && !this.stopping && !this.screens.size && !this.meta.call) {
      this.meta.absent_since = Date.now();
      await this.saveMeta();
      await this.armTimer();
    }
  }

  // A page that drops while holding the audio keeps recording, and its next
  // socket can resume the transcriber's stream (rejoin). Claude hears of the
  // drop only if the grace runs out. Speech pauses when the socket died, until
  // the rejoined page's voice plays again; a newer socket replacing a live one
  // changes nothing. In meta too: after a restart, load() reports it.
  async beginGrace(server, replaced = false) {
    const g = { ws: server, dev: this.screens.get(server).dev, ui: this.ui(server), at: Date.now() };
    g.timer = setTimeout(() => this.expireGrace().catch(() => {}), this.graceMs());
    this.grace = g;
    this.meta.grace = { at: g.at, ui: g.ui };
    await this.saveMeta();
    await this.armTimer();
    if (replaced) return;
    this.voiceReady = false;
    if (this.speaking) this.pauseSpeech(this.speaking, "the connection dropped");
  }

  graceMs() { return Number(this.env.RESUME_GRACE_MS ?? RESUME_GRACE_MS); }

  async expireGrace(quiet = false) {
    const g = this.grace;
    if (!g) return;
    clearTimeout(g.timer);
    this.grace = null;
    delete this.meta.grace;
    if (this.holder !== g.ws) return this.saveMeta();
    await this.setHolder(null, "dropped");
    // The dead socket has left the room, so its name comes from the grace; takeAudio reports the whole gap.
    Object.assign(this.meta, { no_audio_since: g.at, no_audio_from: g.ui });
    await this.saveMeta();
    await this.armTimer();
    if (!quiet) {
      const s = Math.round((Date.now() - g.at) / 1000);
      await this.addEntry("event", { text: `${g.ui} holding the audio disconnected ${s}s ago; no audio until it reconnects` });
    }
  }

  // A holding page's new socket, naming the recorder run it kept going.
  async rejoin(ws, msg) {
    const g = this.grace;
    if (g && g.dev === msg.dev) {
      if (msg.rec === this.segRec && (this.stt || this.sttOpening)) {
        clearTimeout(g.timer);
        this.grace = null;
        delete this.meta.grace;
        this.holder = ws;
        // The page answers `resumed`, or a fresh `seg` if it no longer has the chunks.
        const behind = Number.isInteger(msg.n) && msg.n >= this.segChunks ? msg.n - this.segChunks : null;
        this.resuming = { ui: g.ui, at: g.at, told: this.audioStalledAt != null, behind,
                          why: msg.why ? `${String(msg.why).slice(0, 60)}${netNote(msg.at ?? {})}` : null };
        this.audioStalledAt = null;
        if (behind) this.beginCatchUp(behind);         // before the resend that follows
        try { ws.send(JSON.stringify({ type: "resume", have: this.segChunks })); } catch {}
        return this.sendRoom();
      }
      await this.expireGrace(true);
    }
    if (this.holder) {
      try { ws.send(JSON.stringify({ type: "release" })); } catch {}
      return this.sendRoom();
    }
    await this.takeAudio(ws);
    try { ws.send(JSON.stringify({ type: "resume", have: -1 })); } catch {}   // a fresh segment
  }

  // Room controls come from any screen; audio plumbing only from the holder.
  async onDeviceMessage(ws, msg) {
    if (msg.type === "hello") {
      Object.assign(this.screens.get(ws), { ui: msg.ui ?? null, dev: msg.dev ?? null });
      // A device that left its page (a back swipe, a reload) may never have
      // closed the old socket: its newest page replaces it.
      for (const [other, info] of this.screens) {
        if (other === ws || !msg.dev || info.dev !== msg.dev) continue;
        try { other.close(4001, "replaced by this device's newer page"); } catch {}
        await this.dropScreen(other, true);        // a holder's starts a grace this page can resume
      }
      if (this.talk()) {
        // The device's remembered wait seeds a session nobody has set yet, so a
        // rejoin never undoes what Claude or Louie chose since.
        const pref = msg.hold_ms == null ? NaN : Number(msg.hold_ms);
        const seeded = this.meta.hold_ms == null && Number.isFinite(pref) && pref !== this.holdMs() &&
                       (await this.setHold(pref, true)).ok;
        if (!seeded) { try { ws.send(JSON.stringify(this.settingsMsg())); } catch {} }
      }
      // The latest note, without the buzz: it was news when it was sent.
      const last = this.meta.last_note;
      if (last) { try { ws.send(JSON.stringify({ type: "note", text: last.text, age_ms: Date.now() - last.at })); } catch {} }
      if (msg.log) this.showLog(ws, true).catch(() => {});      // not awaited: a rejoin's audio is right behind
      if (msg.holding && msg.rec != null) return this.rejoin(ws, msg);
      // A screen that held the mic before a drop takes it back, unless another has it now.
      if (msg.holding && !this.holder) return this.takeAudio(ws);
      if (msg.holding) { try { ws.send(JSON.stringify({ type: "release" })); } catch {} }
      return this.sendRoom();
    }
    if (msg.type === "take") return this.takeAudio(ws);
    if (msg.type === "leave") return this.leaveAudio();
    if (msg.type === "log") return this.showLog(ws, !!msg.on);
    if (msg.type === "skip") return this.skipSpeech();
    if (msg.type === "call") {
      const out = await this.dial(msg.to, true);
      if (!out.ok) { try { ws.send(JSON.stringify({ type: "call_failed", error: out.error })); } catch {} }
      return;
    }
    if (msg.type === "hangup") return this.hangUp();
    if (msg.type === "gap") return this.addEntry("net", { text: `${this.ui(ws)} heard nothing from the relay for ${(Number(msg.ms) / 1000).toFixed(1)}s${netNote(msg)}` });
    if (msg.type === "set") {
      if ("isolate" in msg) return this.setIsolate(!!msg.isolate, true);
      return this.setHold(Number(msg.hold_ms), true);
    }
    if (msg.type === "stop") { this.stopping = true; return this.end("stopped on the device"); }
    if (ws !== this.holder) return;
    if (msg.type === "resumed" || msg.type === "seg") {
      const r = this.resuming;
      this.resuming = null;
      let started = null;
      if (msg.type === "seg") {
        this.segRec = msg.rec ?? null;
        this.segChunks = 0;
        started = this.startSegment();     // before any await: the header chunk is right behind
      }
      if (r) {
        const s = Math.round((Date.now() - r.at) / 1000);
        const why = r.why ? ` (${r.why})` : "";
        // Chunks are nominally 250 ms: enough to tell a blip's resend from a backlog.
        const resent = r.behind >= 4 ? ` (~${Math.round(r.behind / 4)}s of it)` : "";
        // A stall Claude was told about gets its answer as news; otherwise a blip stays quiet.
        await this.addEntry(started || r.told ? "event" : "net", { text: started
          ? `${r.ui} reconnected${why} after ${s}s, too late to resend: what was said in between is lost`
          : `${r.ui} reconnected${why} after ${s}s and resent what it recorded meanwhile${resent}: nothing was lost` });
      }
      return started;
    }
    if (msg.type === "loud") return;     // a page from before barge-in moved to the relay
    if (msg.type === "voice_request" && this.talk()) return this.subscribeVoice(voiceKey(msg.vid));
    if (msg.type === "voice_answer") return this.answerVoice(voiceKey(msg.vid), msg.sdp);
    if (msg.type === "voice_ready") return this.onVoiceReady(voiceKey(msg.vid), msg.ms, msg.down_ms, msg.tries);
    if (msg.type === "voice_down") return this.onVoiceDown(String(msg.why ?? "").slice(0, 40));
    if (msg.type === "voice_heard") return this.onVoiceHeard(msg.sid, Number(msg.s));
    if (msg.type === "mic") return this.onMic(msg.state);
    // Off screen with the mic still hearing (a locked phone, an app switch) is
    // not news: Claude hears of it only if the mic goes silent (onMic).
    if (msg.type === "vis") {
      const who = this.ui(ws);
      if (msg.state === "hidden" && this.meta.hidden_since == null) {
        this.meta.hidden_since = Date.now();
        this.meta.hidden_heard = this.micHears();
        if (this.meta.hidden_heard) return this.saveMeta();
        await this.addEntry("event", { text: `${who} page left the screen: the mic is OFF (a watch keeps ~5s) until it is back` });
      } else if (msg.state === "visible" && this.meta.hidden_since != null) {
        const s = Math.round((Date.now() - this.meta.hidden_since) / 1000);
        this.meta.hidden_since = null;
        if (this.meta.hidden_heard) return this.saveMeta();
        await this.addEntry("event", { text: `${who} page back on screen after ${s}s; nothing was heard in between` });
      }
    }
  }

  // The page's own reading of its input: off screen no longer settles it (README: the Chrome flag).
  async onMic(state) {
    this.mic = { state, at: Date.now() };
    const who = this.ui(this.holder);
    if (state === "silent" && this.meta.mic_silent_since == null) {
      this.meta.mic_silent_since = Date.now();
      const where = this.meta.hidden_since != null ? " with its page off screen" : "";
      await this.addEntry("event", { text: `${who} mic went silent${where}: nothing is heard until it is back` });
    } else if (state === "live" && this.meta.mic_silent_since != null) {
      const s = Math.round((Date.now() - this.meta.mic_silent_since) / 1000);
      this.meta.mic_silent_since = null;
      await this.addEntry("event", { text: `${who} mic is back after ${s}s silent; nothing was heard in between` });
    }
  }

  micHears() {
    return this.mic?.state === "live" && Date.now() - this.mic.at < MIC_STALE_MS;
  }

  // --- echo and barge-in (talk mode; README, "Barge-in") ------------------------------

  // Whether audio heard at `at` could hold Claude's echo. On a call the handset cancels it.
  duringVoice(at) {
    if (!this.talk() || this.holder === this.phone) return false;
    return this.speechSpans.some(([a, b]) => at >= a && (b == null || at <= b));
  }

  // Deepgram's guard: an utterance is echo if it matches what Claude just said,
  // as a run of its words in order (the last one perhaps still being heard).
  echoes(items) {
    const heard = items.map((i) => i.tok.text).join("").split(/\s+/).map(norm).filter(Boolean);
    if (!heard.length) return true;
    const from = items[0].at - ECHO_WINDOW_S, to = items.at(-1).at + ECHO_WINDOW_S;
    const said = this.echoLog.filter((e) => e.t >= from && e.t <= to).map((e) => e.norm);
    const last = heard.length - 1;
    for (let i = 0; i + heard.length <= said.length; i++) {
      if (heard.every((w, k) => (k === last ? said[i + k].startsWith(w) : said[i + k] === w))) return true;
    }
    return false;
  }

  // Logged quietly, so it can be checked that only echo goes.
  dropEcho(items) {
    const text = items.map((i) => i.tok.text).join("").trim();
    this.addEntry("net", { text: `dropped as Claude's own echo: "${text}"` }).catch(() => {});
  }

  // Logs each word of the line as the page plays it, on the session clock.
  logPlayed(sp) {
    const ws = lineWords(sp);
    const p = this.played(sp);
    const t = this.elapsed();
    while (sp.logged < ws.length && ws[sp.logged].start <= p) this.echoLog.push({ norm: ws[sp.logged++].norm, t });
    while (this.echoLog.length && this.echoLog[0].t < t - ECHO_KEEP_S) this.echoLog.shift();
  }

  // The page's audio, as the transcriber gets it: Louie's voice pauses Claude,
  // and silence with no words resumes it (his words stop it: handleTranscript).
  hearVoice(pcm) {
    const v = this.run?.voice;
    if (!v || this.run.failed) return;
    v.push(pcm);
    const sp = this.speaking;
    // A backlog being caught up is the past, not Louie talking now.
    if (!sp || !sp.bargeIn || sp.stopping || sp.phone || this.catchup) return;
    if (sp.paused?.louie) {
      // A false interruption is one the transcriber found no words in (LiveKit).
      if (v.quietS() < BARGE_RESUME_S || this.tail()) return;
      const s = ((Date.now() - sp.paused.at) / 1000).toFixed(1);
      this.addEntry("net", { text: `Louie's voice paused Claude for ${s}s, then no words came: resumed` }).catch(() => {});
      this.resumeSpeech(sp);
    } else if (!sp.paused && v.speechS() >= BARGE_PAUSE_S) {
      this.pauseSpeech(sp, "Louie's voice", true);
    }
  }

  // --- what Claude reads ---------------------------------------------------------

  deviceStatus() {
    const now = Date.now();
    const s = (t) => (t ? Math.round((now - t) / 1000) : null);
    return {
      screens: [...this.screens.values()].map((v) => v.ui ?? "device"),
      audio: this.holder ? this.ui(this.holder) : null,
      reconnecting_s: this.grace ? s(this.grace.at) : null,
      no_audio_s: s(this.meta.no_audio_since),
      no_audio_why: this.meta.no_audio_why ?? null,
      absent_s: s(this.meta.absent_since),
      hidden_s: s(this.meta.hidden_since),
      mic: this.micHears() ? "live" : this.meta.mic_silent_since ? "silent" : "unknown",
      mic_silent_s: s(this.meta.mic_silent_since),
      call: this.meta.call ? { state: this.meta.call.state, to: this.meta.call.label,
                               s: s(this.meta.call.up_at ?? this.meta.call.at) } : null,
      last_audio_s: s(this.lastAudioAt),
      quiet_s: this.run && !this.run.failed ? Math.round(this.run.quietS() * 10) / 10 : null,
      transcriber: this.stt ? "open" : this.sttOpening ? "opening" : "closed",
    };
  }

  // Monitor's view: every news entry after `since`, then each new one as it
  // happens. The input gate holds other events during the storage read, so
  // nothing lands between the replay and joining the live set.
  async acceptEvents(since) {
    const [client, server] = Object.values(new WebSocketPair());
    server.accept();
    const heldFrom = this.heldFrom();          // sent when it is let go
    for (const e of await this.entriesAfter(since, 100_000)) {
      if (heldFrom != null && e.n >= heldFrom) break;
      if (!NOT_NEWS.has(e.kind)) server.send(JSON.stringify(e));
    }
    if (this.meta.state === "ended" || this.meta.state === "expired") {
      server.close(1000, `session ${this.meta.state}`);
    } else {
      this.events.add(server);
      const drop = () => this.events.delete(server);
      server.addEventListener("close", drop);
      server.addEventListener("error", drop);
    }
    return new Response(null, { status: 101, webSocket: client });
  }

  async entriesAfter(since, limit = MAX_ENTRIES) {
    const rows = await this.ctx.storage.list({ prefix: "e:", start: `e:${pad(since + 1)}`, limit });
    return [...rows.values()];
  }

  async watch(q, signal) {
    const since = Math.max(0, Number(q.get("since")) || 0);
    const interval = Math.max(0, Number(q.get("interval") ?? 10)) * 1000;
    const wait = Math.min(WATCH_MAX_S, Math.max(1, Number(q.get("wait")) || 90)) * 1000;
    const t0 = Date.now();
    const newsSeq = () => this.meta.news_seq ?? this.meta.seq;
    const backlog = newsSeq() > since;

    while (true) {
      const over = this.meta.state === "ended" || this.meta.state === "expired";
      const news = newsSeq() > since;
      const elapsed = Date.now() - t0;
      let event = null;
      if (over && !news) event = "ended";
      else if (news && (backlog || over || elapsed >= interval)) event = over ? "ended" : "transcript";
      else if (elapsed >= wait || signal?.aborted) event = "idle";
      if (event) {
        let entries = await this.entriesAfter(since);
        // Stop short of a held turn: `last` must not pass it, or it would never be read.
        const heldFrom = this.heldFrom();
        if (heldFrom != null) entries = entries.filter((e) => e.n < heldFrom);
        return json({
          event, id: this.meta.id, state: this.meta.state, label: this.meta.label,
          mode: this.meta.mode ?? "listen",
          elapsed_s: Math.round(this.elapsed()),
          entries,
          last: entries.length ? entries.at(-1).n : since,
          more: entries.length ? entries.at(-1).n < this.meta.seq : false,
          tail: this.live() ? this.tail() : null,
          device: this.deviceStatus(),
          ...(over ? { end_reason: this.meta.end_reason ?? this.meta.state } : {}),
        });
      }
      await sleep(250);
    }
  }

  async note(body) {
    const text = String(body?.text ?? "").trim();
    if (!text) return json({ ok: false, error: "empty note" }, 400);
    if (text.length > NOTE_MAX) {
      return json({ ok: false, error: `note is ${text.length} chars; ${NOTE_MAX} at most` }, 400);
    }
    if (!this.live()) return json({ ok: false, error: `session is ${this.meta.state}` }, 409);
    const delivered = this.screens.size > 0;
    this.toScreens({ type: "note", text });
    this.meta.last_note = { text, at: Date.now() };     // for screens that join later
    const e = await this.addEntry("note", { text, delivered });
    return json({ ok: true, delivered, n: e.n });
  }

  // --- voice track (talk mode) -------------------------------------------------------
  //
  // Claude's voice reaches the page as a WebRTC track through Cloudflare's SFU:
  // Chrome on Android only cancels echo of audio that arrives from a real peer
  // connection. The SFU's WebSocket adapter dials /tts-in on this object, and
  // the page subscribes to the track it publishes.

  async sfu(path, method, body) {
    const resp = await fetch(`${this.env.SFU_URL}/${this.env.REALTIME_APP_ID}${path}`, {
      method, headers: { Authorization: `Bearer ${this.env.REALTIME_APP_TOKEN}`, "content-type": "application/json" },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    const out = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(`SFU ${path} returned ${resp.status}: ${JSON.stringify(out).slice(0, 200)}`);
    return out;
  }

  // One publication per session, made when first needed and remade if its socket dies.
  async ensureVoice(forPage = false) {
    // Pending first: the SFU dials /tts-in (setting voiceOut) before meta.voice is saved.
    if (this.voicePending) return this.voicePending;
    if (this.voiceOut) return this.meta.voice;
    this.voicePending = (async () => {
      this.meta.voice_key = randomKey();
      await this.saveMeta();
      const endpoint = `${this.meta.origin.replace(/^http/, "ws")}/tts-in?id=${this.meta.id}&k=${this.meta.voice_key}`;
      const out = await this.sfu("/adapters/websocket/new", "POST",
        { tracks: [{ location: "local", trackName: VOICE_TRACK, endpoint, inputCodec: "pcm" }] });
      const t = out.tracks?.[0];
      if (!t?.sessionId || t.errorCode) throw new Error(`voice adapter: ${t?.errorCode ?? "no session"} ${t?.errorDescription ?? ""}`.trim());
      this.meta.voice = { adapterId: t.adapterId, sessionId: t.sessionId };
      await this.saveMeta();
      // A page subscribed to the previous publication would hear nothing.
      if (!forPage) { this.voiceReady = false; this.toHolder({ type: "voice_restart" }); }
      return this.meta.voice;
    })();
    try { return await this.voicePending; } finally { this.voicePending = null; }
  }

  acceptVoiceIn() {
    const [client, server] = Object.values(new WebSocketPair());
    server.accept();
    this.voiceOut = server;
    const gone = () => { if (this.voiceOut === server) this.voiceOut = null; };
    server.addEventListener("close", gone);
    server.addEventListener("error", gone);
    return new Response(null, { status: 101, webSocket: client });
  }

  async closeVoice() {
    const v = this.meta?.voice;
    try { this.voiceOut?.close(1000); } catch {}
    this.voiceOut = null;
    if (v?.adapterId) {
      try { await this.sfu("/adapters/websocket/close", "POST", { tracks: [{ adapterId: v.adapterId }] }); } catch {}
    }
  }

  // The page asks for the track once per connection attempt (it races several);
  // the SFU offers it, and the page's answer goes back.
  async subscribeVoice(vid) {
    if (vid === "_") this.voiceReady = false;     // such a page has closed its previous connection
    try {
      const pub = await this.ensureVoice(true);
      const { sessionId } = await this.sfu("/sessions/new", "POST");
      const out = await this.sfu(`/sessions/${sessionId}/tracks/new`, "POST",
        { tracks: [{ location: "remote", sessionId: pub.sessionId, trackName: VOICE_TRACK }] });
      if (out.tracks?.[0]?.errorCode) throw new Error(`subscribe: ${out.tracks[0].errorCode}`);
      const old = this.voiceSubs.get(vid);
      if (old) this.closeSub(old);
      this.voiceSubs.delete(vid);
      this.voiceSubs.set(vid, { sessionId, mid: out.tracks?.[0]?.mid ?? null });
      // Attempts the page gave up on never say so; the oldest go once there are too many.
      for (const [k, s] of this.voiceSubs) {
        if (this.voiceSubs.size <= VOICE_SUBS_MAX) break;
        if (k !== this.voiceVid) { this.closeSub(s); this.voiceSubs.delete(k); }
      }
      this.toHolder({ type: "voice_offer", vid: vid === "_" ? undefined : Number(vid), sdp: out.sessionDescription });
    } catch (e) {
      await this.voiceAttemptFailed(vid, e);
    }
  }

  async answerVoice(vid, sdp) {
    const sub = this.voiceSubs.get(vid);
    if (!sub) return;
    try {
      await this.sfu(`/sessions/${sub.sessionId}/renegotiate`, "PUT", { sessionDescription: sdp });
    } catch (e) {
      this.voiceSubs.delete(vid);
      await this.voiceAttemptFailed(vid, e);
    }
  }

  // A raced attempt failing is routine (an answer too late for the SFU): quiet.
  // A page with one attempt at a time has nothing else coming, so Claude is told.
  async voiceAttemptFailed(vid, e) {
    const raced = vid !== "_";
    await this.addEntry(raced ? "net" : "event", { text: raced
      ? `voice attempt ${vid} failed: ${String(e.message).slice(0, 160)}`
      : `Claude's voice could not be connected (${e.message}); speak will fail` });
    this.toHolder({ type: "voice_failed", vid: raced ? Number(vid) : undefined, error: String(e.message).slice(0, 200) });
  }

  // Best effort: the SFU drops a session whose peer has gone anyway.
  closeSub(sub) {
    if (!sub?.mid) return;
    this.sfu(`/sessions/${sub.sessionId}/tracks/close`, "PUT", { tracks: [{ mid: sub.mid }], force: true }).catch(() => {});
  }

  // The page's voice plays: its other attempts are done with, and speech paused by a drop resumes.
  async onVoiceReady(vid, ms, downMs, tries) {
    const was = this.voiceReady;
    this.voiceReady = true;
    this.voiceVid = vid;
    for (const [k, s] of this.voiceSubs) if (k !== vid) { this.closeSub(s); this.voiceSubs.delete(k); }
    const sp = this.speaking;
    if (sp?.paused) this.resumeSpeech(sp);
    if (!was && Number.isFinite(Number(ms))) {
      const s = (v) => `${(Number(v) / 1000).toFixed(1)}s`;
      const down = Number.isFinite(Number(downMs)) ? `, back after ${s(downMs)} down and ${Number(tries)} attempts` : "";
      await this.addEntry("net", { text: `${this.ui(this.holder)} voice connected in ${s(ms)}${down}` });
    }
  }

  async onVoiceDown(why) {
    const was = this.voiceReady;
    this.voiceReady = false;
    if (this.speaking && !this.speaking.phone) this.pauseSpeech(this.speaking, `voice ${why || "down"}`);
    if (was) await this.addEntry("net", { text: `${this.ui(this.holder)} voice dropped (${why || "down"}); reconnecting` });
  }

  // --- speech (talk mode) ----------------------------------------------------------
  //
  // Soniox streams PCM with per-character timestamps. The relay paces it into
  // the voice track at real time, so its own clock says how far playback has
  // got: elapsed time since the first frame, less the delay through the SFU
  // and the page's jitter buffer. The timestamps turn that into words.

  // A CLI whose reply was lost asks again under the same call id and gets that
  // call's outcome, waiting if it is still speaking: never a second utterance.
  async speak(body) {
    const rid = typeof body?.rid === "string" && body.rid ? body.rid.slice(0, 64) : null;
    if (rid && this.speakCalls.has(rid)) return heldJson(this.speakCalls.get(rid));
    if (rid) {
      const kept = await this.ctx.storage.get(`speak:${rid}`);
      if (kept?.status === "started") {
        return json({ status: "interrupted", reason: "the relay restarted while speaking", spoken: "",
                      unspoken: String(body?.text ?? "").trim() });
      }
      if (kept) return json(kept);
    }
    const call = this.speakOutcome(body, rid);
    if (!rid) return call.then(([out, code]) => json(out, code));
    const outcome = call.then(([out]) => out);
    this.speakCalls.set(rid, outcome);
    call.finally(() => this.speakCalls.delete(rid)).catch(() => {});
    // A refusal answers at once with its own status; speech is held open with keepalives.
    const quick = await Promise.race([call, sleep(1000).then(() => null)]);
    return quick ? json(...quick) : heldJson(outcome);
  }

  async rememberSpeak(rid, out) {
    await this.ctx.storage.put(`speak:${rid}`, out);
    if (out.status !== "started") return;
    const kept = this.meta.speak_ids ??= [];
    kept.push(rid);
    if (kept.length > SPEAK_KEPT) await this.ctx.storage.delete(`speak:${kept.shift()}`);
    await this.saveMeta();
  }

  // Claude says which entry it last read; a turn after that means it would be
  // answering a moment that has passed, so hand the turn back instead.
  async unseenTurns(body, text) {
    if (!Number.isInteger(body?.since)) return null;
    const unseen = (await this.entriesAfter(body.since)).filter((e) => e.kind === "turn");
    return unseen.length ? { status: "not_spoken", reason: "Louie said something you haven't read", spoken: "",
                             unspoken: text, turns: unseen.map((e) => ({ n: e.n, text: e.text })) } : null;
  }

  // Louie isn't here to hear it: the line waits until something has the audio again. One
  // waits at a time, and the lists of rooms mark this one. Kept in meta, for a restart.
  async leaveMessage(body, text, rid) {
    const unseen = await this.unseenTurns(body, text);
    if (unseen) return [unseen, 200];
    this.meta.waiting = { text, barge_in: body.barge_in !== false, since: this.meta.seq };
    const out = { status: "queued", spoken: "", unspoken: text };
    if (rid) {
      await this.rememberSpeak(rid, { status: "started" });
      await this.rememberSpeak(rid, out);
    }
    await this.saveMeta();
    await this.registry("/put", { id: this.meta.id, wants: true });
    return [out, 200];
  }

  // How it went comes back as an event, in `speak`'s own terms: that call is long over.
  async playMessage() {
    const { waiting } = this.meta;
    if (!waiting) return;
    delete this.meta.waiting;
    await this.saveMeta();
    await this.registry("/put", { id: this.meta.id, wants: false });
    const body = this.replaying = { ...waiting, waited: true };
    const [{ turns, ...out }] = await this.speakOutcome(body, null);
    if (out.status !== "queued" && out.status !== "replaced") await this.messageOutcome(out);
  }

  async messageOutcome({ spoken, unspoken, ...out }) {
    await this.addEntry("event", { text: `your waiting message: ${JSON.stringify(
      out.status === "done" ? out : { ...out, spoken, unspoken })}` });
  }

  // [result, HTTP status]
  async speakOutcome(body, rid) {
    const text = String(body?.text ?? "").trim();
    if (!this.talk()) return [{ ok: false, error: "this is a listen session: Claude has no voice in it" }, 409];
    if (!text) return [{ ok: false, error: "nothing to say" }, 400];
    if (!this.live()) return [{ ok: false, error: `session is ${this.meta.state}` }, 409];
    if (this.speaking) return [{ ok: false, error: "already speaking" }, 409];
    if (!body.waited) this.replaying = null;         // a newer line replaces the waiting one
    if (!this.holder) return this.leaveMessage(body, text, rid);
    // A call plays whatever reaches it; a page needs its voice track up first.
    // A page reconnecting after a blip still holds the audio, so this waits for it too.
    const onPhone = this.holder === this.phone;
    if (!onPhone) {
      if (!this.voiceOut) {
        try { await this.ensureVoice(); } catch (e) { return [{ status: "error", error: e.message }, 502]; }
        if (!this.voiceOut) return [{ status: "error", error: "the voice track is not connected" }, 502];
      }
      // A page that thinks its voice is fine when the relay doesn't, or that gave up, reconnects it.
      if (!this.voiceReady) this.toHolder({ type: "voice_restart" });
      const waitUntil = Date.now() + Number(this.env.VOICE_READY_WAIT_MS ?? VOICE_READY_WAIT_MS);
      while (!this.voiceReady && this.holder && Date.now() < waitUntil) await new Promise((r) => setTimeout(r, 100));
      if (!this.holder) return this.leaveMessage(body, text, rid);
      if (!this.voiceReady) {
        return [{ status: "not_delivered", reason: "Claude's voice is not connected on the device",
                  spoken: "", unspoken: text }, 200];
      }
    }
    if (body.waited && this.replaying !== body) return [{ status: "replaced" }, 200];
    if (this.speaking) return [{ ok: false, error: "already speaking" }, 409];

    const unseen = await this.unseenTurns(body, text);
    if (unseen) return [unseen, 200];
    // Never talk over Louie: his turn arrives as an event, and Claude may want to say something else.
    const open = this.tail();
    if (open) return [{ status: "not_spoken", reason: "Louie is talking", spoken: "", unspoken: text,
                        heard_so_far: open.text }, 200];

    let ws;
    try {
      const resp = await fetch(this.env.SONIOX_TTS_URL, { headers: this.sonioxHeaders() });
      ws = resp.webSocket;
      if (!ws) return [{ status: "error", error: `TTS refused the connection (HTTP ${resp.status})` }, 502];
    } catch (e) {
      return [{ status: "error", error: `TTS unreachable (${e})` }, 502];
    }
    ws.accept();
    if (this.speaking) { try { ws.close(1000); } catch {} return [{ ok: false, error: "already speaking" }, 409]; }
    const sid = crypto.randomUUID().slice(0, 8);
    const rate = onPhone ? this.phoneFormat?.sample_rate ?? 8000 : TTS_CONFIG.sample_rate;
    const sp = this.speaking = {
      sid, rid, ws, text, chars: [], ends: [], starts: [], queue: [], sentBytes: 0, firstAt: null,
      genEnded: false, genDone: false, stopping: null, guard: null, pump: null, resolve: null,
      bargeIn: body?.barge_in !== false,
      // A call reports, by marks, how much of the audio has played. Chunks are
      // 100 ms: at 48 kHz, doubled to stereo, under the SFU's 32 KB packet cap.
      phone: onPhone ? this.phone : null, markedBytes: 0, markAt: null, bps: rate * 2, chunk: rate * 2 / 10,
      // A page's own count of what it played (`heard`) and what was sent, so a pause can resume.
      base: null, sent: [], heard: 0, heardBase: { page: 0, pos: 0 }, lastPage: 0, reports: false,
      paused: null, pausedMs: 0,
      logged: 0,               // words of the line in the echo log
      begun: 0,                // words the screens' transcripts have lit
    };
    this.toLogs({ type: "line", text });
    const done = new Promise((r) => { sp.resolve = r; });
    ws.addEventListener("message", (m) => this.onTts(sp, m.data));
    ws.addEventListener("close", () => { if (this.speaking === sp && !sp.genEnded) this.finishSpeak(sp, "error", "TTS closed early"); });
    ws.send(JSON.stringify({ ...TTS_CONFIG, sample_rate: rate, stream_id: sid }));
    ws.send(JSON.stringify({ stream_id: sid, text, text_end: true }));
    this.toHolder({ type: "tts_start", sid });
    sp.span = [this.elapsed(), null];
    this.speechSpans.push(sp.span);
    if (this.speechSpans.length > SPANS_MAX) this.speechSpans.shift();
    sp.pump = setInterval(() => this.pumpVoice(sp), PUMP_MS);
    sp.guard = setTimeout(() => this.finishSpeak(sp, "error", "TTS produced no end of audio"),
                          Number(this.env.SPEAK_GEN_TIMEOUT_MS ?? SPEAK_GEN_TIMEOUT_MS));
    if (rid) await this.rememberSpeak(rid, { status: "started" });
    return [await done, 200];
  }

  onTts(sp, raw) {
    if (this.speaking !== sp) return;
    let m;
    try { m = JSON.parse(raw); } catch { return; }
    if (m.error_code) return this.finishSpeak(sp, "error", `TTS ${m.error_type ?? m.error_code}: ${m.error_message ?? ""}`.trim());
    if (m.audio && !sp.stopping) sp.queue.push(Uint8Array.from(atob(m.audio), (c) => c.charCodeAt(0)));
    const ts = m.timestamps;
    if (ts) {
      sp.chars.push(...ts.characters);
      sp.ends.push(...ts.character_end_times_seconds);
      sp.starts.push(...(ts.character_start_times_seconds ?? []));
    }
    // The guard is on generation only: a line paused by a drop can outlast it.
    if (m.audio_end || m.terminated) clearTimeout(sp.guard);
    if (m.audio_end) sp.genEnded = true;
    if (m.terminated) {
      sp.genEnded = sp.genDone = true;
      try { sp.ws.close(1000); } catch {}
    }
  }

  // Keeps the voice VOICE_LEAD_S ahead of real time and no further, so a
  // barge-in has little queued in the SFU (or the call) to talk over.
  pumpVoice(sp) {
    if (this.speaking !== sp || sp.stopping) return;
    const now = Date.now();
    if (sp.paused) {
      const wait = Number(this.env.VOICE_RESUME_WAIT_MS ?? VOICE_RESUME_WAIT_MS);
      if (now - sp.paused.at >= wait) {
        const s = Math.round(wait / 1000);
        this.finishSpeak(sp, "interrupted", sp.paused.louie
          ? `Louie kept talking over Claude for ${s}s without words the transcriber could make out`
          : `Claude's voice dropped on the device (${sp.paused.why}) and wasn't back within ${s}s`);
      }
      return;
    }
    const sentS = () => (sp.sentBytes - sp.base.pos) / sp.bps;
    while (sp.queue.length && (sp.base == null || sentS() < (now - sp.base.at) / 1000 + VOICE_LEAD_S)) {
      let chunk = sp.queue[0];
      if (chunk.length > sp.chunk) {
        sp.queue[0] = chunk.subarray(sp.chunk);
        chunk = chunk.subarray(0, sp.chunk);
      } else {
        sp.queue.shift();
      }
      if (chunk.length % 2) chunk = chunk.subarray(0, chunk.length - 1);   // a split sample: not worth carrying
      sp.firstAt ??= now;
      sp.base ??= { at: now, pos: sp.sentBytes };
      sp.sent.push({ pos: sp.sentBytes, chunk });
      sp.sentBytes += chunk.length;
      if (sp.phone) this.toCall(sp, chunk);
      else { try { this.voiceOut?.send(voicePacket(chunk)); } catch {} }
    }
    if (!sp.phone) this.logPlayed(sp);
    const played = this.played(sp), begun = lineWords(sp).filter((w) => w.start < played).length;
    if (begun > sp.begun) this.toLogs({ type: "begun", words: sp.begun = begun });
    // Audio that should have played by now hasn't: the voice is down, whatever the page's connection says.
    if (sp.reports && sp.base && this.clockPlayed(sp, now, false) - sp.heard > VOICE_STALL_S) {
      this.toHolder({ type: "voice_restart" });
      return this.pauseSpeech(sp, "no playback");
    }
    if (sp.genEnded && !sp.queue.length && sp.base) {
      const endsAt = sp.base.at + sentS() * 1000 + this.playoutDelayMs() + (sp.phone ? MARK_GRACE_MS : 0);
      if (sp.phone) {
        // Marks that stop coming mean the stream died under the audio: Telnyx's
        // reconnect replays the rest (rewindLine), so it isn't done until then.
        const wait = Number(this.env.VOICE_RESUME_WAIT_MS ?? VOICE_RESUME_WAIT_MS);
        if (sp.markedBytes >= sp.sentBytes || (!this.lineMarks && now >= endsAt)) this.finishSpeak(sp, "done");
        else if (now >= endsAt + wait) {
          this.finishSpeak(sp, "interrupted", `the phone line stopped playing Claude's voice and wasn't back within ${Math.round(wait / 1000)}s`);
        }
        return;
      }
      // A page that reports must have played it, give or take a few lost packets.
      const heardAll = !sp.reports || sp.sentBytes / sp.bps - sp.heard < 0.5;
      if (now >= endsAt && heardAll) this.finishSpeak(sp, "done");
    }
  }

  // Stops feeding the track and mutes the page; what was in flight goes unheard,
  // and the line resumes from the start of the word being played. `louie`: his
  // voice paused it, not a voice that went down.
  pauseSpeech(sp, why, louie = false) {
    if (this.speaking !== sp || sp.paused || sp.stopping || sp.phone) return;
    if (!louie) this.voiceReady = false;
    const s = this.wordStart(sp, this.played(sp));
    this.rewind(sp, s);
    sp.heard = s;
    sp.paused = { at: Date.now(), why, s, louie };
    this.toHolder({ type: "tts_stop", sid: sp.sid });
  }

  // On a reconnected stream: Telnyx's queue on the old socket is gone, so the
  // line picks up from the start of the word its marks had reached.
  rewindLine(sp, ws) {
    const s = this.wordStart(sp, this.played(sp));
    sp.markedBytes = this.rewind(sp, s);
    sp.pausedMs += Date.now() - (sp.markAt ?? sp.firstAt ?? Date.now());
    sp.markAt = null;
    sp.phone = ws;
  }

  // Back to `s` seconds into the line: what was sent after it goes back on the
  // queue, and pacing restarts from there. Returns the byte position.
  rewind(sp, s) {
    const pos = Math.floor((s * sp.bps) / 2) * 2;
    const back = [];
    const kept = [];
    for (const c of sp.sent) {
      const end = c.pos + c.chunk.length;
      if (end <= pos) kept.push(c);
      else if (c.pos >= pos) back.push(c.chunk);
      else {
        kept.push({ pos: c.pos, chunk: c.chunk.subarray(0, pos - c.pos) });
        back.push(c.chunk.subarray(pos - c.pos));
      }
    }
    sp.sent = kept;
    sp.queue.unshift(...back);
    sp.sentBytes = pos;
    sp.base = null;
    sp.logged = lineWords(sp).filter((w) => w.start < s).length;    // replayed words echo again
    return pos;
  }

  resumeSpeech(sp) {
    if (this.speaking !== sp || !sp.paused) return;
    sp.pausedMs += Date.now() - sp.paused.at;
    sp.heardBase = { page: sp.lastPage, pos: sp.paused.s };
    sp.paused = null;
    this.toHolder({ type: "tts_start", sid: sp.sid });
  }

  // Seconds into the line where the word playing at `s` began.
  wordStart(sp, s) {
    let start = 0;
    for (const w of lineWords(sp)) {
      if (w.start > s) break;
      start = w.start;
    }
    return start;
  }

  // The page's count of what it has played, mapped onto the line: it counts
  // replayed audio again, so each resume rebases it.
  onVoiceHeard(sid, s) {
    const sp = this.speaking;
    if (!sp || sp.phone || sid !== sp.sid || !Number.isFinite(s)) return;
    sp.lastPage = s;
    if (sp.paused) return;
    sp.reports = true;
    const pos = sp.heardBase.pos + (s - sp.heardBase.page);
    sp.heard = Math.max(sp.heard, Math.min(pos, sp.sentBytes / sp.bps));
  }

  // Each chunk, as L16, is followed by a mark naming how far the audio reaches;
  // Telnyx returns the mark once that much has played. Telnyx's L16 is
  // little-endian, as Soniox renders it: network order played as static.
  toCall(sp, chunk) {
    let bin = "";
    for (let i = 0; i < chunk.length; i += 0x8000) bin += String.fromCharCode(...chunk.subarray(i, i + 0x8000));
    try {
      sp.phone.send(JSON.stringify({ event: "media", media: { payload: btoa(bin) } }));
      sp.phone.send(JSON.stringify({ event: "mark", mark: { name: `${sp.sid}:${sp.sentBytes}` } }));
    } catch {}
  }

  // Marks returned after a `clear` were never played, so they count only until then.
  onMark(name) {
    const sp = this.speaking;
    const [sid, bytes] = String(name ?? "").split(":");
    if (!sp?.phone || sp.stopping || sid !== sp.sid) return;
    sp.markedBytes = Math.max(sp.markedBytes, Number(bytes) || 0);
    sp.markAt = Date.now();
    this.lineMarks = true;
  }

  playoutDelayMs() { return Number(this.env.VOICE_PLAYOUT_MS ?? VOICE_PLAYOUT_MS); }

  played(sp) {
    if (sp.phone) return sp.markedBytes / sp.bps;
    if (sp.paused) return sp.paused.s;
    if (sp.reports) return sp.heard;
    return this.clockPlayed(sp);
  }

  // How far the page should have got, by the relay's clock since pacing (re)started.
  clockPlayed(sp, now = Date.now(), capped = true) {
    if (!sp.base) return sp.sentBytes / sp.bps;
    const from = sp.base.pos / sp.bps;
    const s = from + (now - sp.base.at - this.playoutDelayMs()) / 1000;
    return Math.max(from, capped ? Math.min(s, sp.sentBytes / sp.bps) : s);
  }

  // The page mutes at once, and a call drops its queue; what was still in
  // flight goes unheard.
  bargeIn(reason) {
    const sp = this.speaking;
    if (!sp || sp.stopping) return;
    sp.stopping = reason;
    this.stopVoice(sp);
    this.finishSpeak(sp, "interrupted", reason);
  }

  // He read the rest of the line in the transcript: to Claude it is done, not cut off.
  async skipSpeech() {
    const sp = this.speaking;
    if (!sp || sp.stopping) return;
    sp.stopping = sp.skipped = true;
    this.stopVoice(sp);
    await this.finishSpeak(sp, "done");
  }

  stopVoice(sp) {
    if (sp.phone) { try { sp.phone.send(JSON.stringify({ event: "clear" })); } catch {} }
    else this.toHolder({ type: "tts_stop", sid: sp.sid });
  }

  // Timestamps cover the original text, so the k-th timed word is the k-th
  // word Claude wrote. A word counts as heard once its audio has fully played;
  // words not timed yet were never played.
  splitSpoken(sp, played) {
    const wordEnds = [];
    let end = null;
    sp.chars.forEach((c, i) => {
      if (/\s/.test(c)) {
        if (end != null) wordEnds.push(end);
        end = null;
      } else {
        end = sp.ends[i];
      }
    });
    if (end != null) wordEnds.push(end);
    let heard = 0;
    while (heard < wordEnds.length && wordEnds[heard] <= played + 0.05) heard++;
    const words = [...sp.text.matchAll(/\S+/g)], next = words[heard];
    const cut = next ? next.index : sp.text.length;
    return { spoken: sp.text.slice(0, cut).trimEnd(), unspoken: sp.text.slice(cut) };
  }

  async finishSpeak(sp, status, reason) {
    if (this.speaking !== sp) return;
    this.speaking = null;
    const played = this.played(sp);
    if (sp.span) sp.span[1] = this.elapsed() + ECHO_TAIL_S;
    clearTimeout(sp.guard);
    clearInterval(sp.pump);
    if (!sp.genDone) { try { sp.ws.send(JSON.stringify({ stream_id: sp.sid, cancel: true })); } catch {} }
    try { sp.ws.close(1000); } catch {}
    if (status === "error") this.stopVoice(sp);
    else if (status === "done") this.toHolder({ type: "tts_done", sid: sp.sid });
    const { spoken, unspoken } = status === "done" ? { spoken: sp.text, unspoken: "" }
      : status === "error" ? { spoken: "", unspoken: sp.text } : this.splitSpoken(sp, played);
    if (spoken) {
      await this.addEntry("said", { text: spoken, interrupted: status !== "done", ...(unspoken ? { unspoken } : {}) });
    } else this.toLogs({ type: "unsaid" });
    const out = {
      status, spoken, unspoken,
      ...(reason ? { reason } : {}),
      ...(status === "interrupted" ? { heard_so_far: this.tail()?.text ?? "" } : {}),
      audio_s: Math.round((sp.sentBytes / sp.bps) * 10) / 10,
      ...(sp.pausedMs ? { paused_s: Math.round(sp.pausedMs / 100) / 10 } : {}),
      ...(sp.skipped ? { skipped: true } : {}),
    };
    if (sp.rid) await this.rememberSpeak(sp.rid, out).catch(() => {});
    sp.resolve(out);
  }

  async batch() {
    if (!this.meta.archive) return json({ error: "audio was not archived for this session (start --archive)" }, 400);
    const done = await this.ctx.storage.get("batch");
    if (done) return json(done);
    // Keep the part counter: resetting it mid-segment would overwrite part 0.
    if (this.live()) await this.flushArchive(true);

    const words = [];
    for (const seg of this.meta.segs) {
      const rows = await this.ctx.storage.list({ prefix: `a:${pad(seg.n)}:` });
      const parts = [...rows.values()];
      if (!parts.length) continue;
      const resp = await fetch(deepgramUrl(this.env.DEEPGRAM_URL, BATCH_PARAMS, this.meta.keyterms), {
        method: "POST",
        headers: { Authorization: `Token ${this.env.DEEPGRAM_API_KEY}`, "content-type": seg.raw ? "audio/wav" : "audio/webm" },
        body: seg.raw ? wav(seg.raw, concat(parts)) : concat(parts),
      });
      if (!resp.ok) {
        return json({ error: `Deepgram batch returned ${resp.status}: ${(await resp.text()).slice(0, 300)}`, segment: seg.n }, 502);
      }
      const data = await resp.json();
      for (const w of data?.results?.channels?.[0]?.alternatives?.[0]?.words ?? []) {
        words.push({ seg: seg.n, spk: w.speaker ?? 0, t: seg.start_s + w.start,
                     text: w.punctuated_word ?? w.word });
      }
    }

    // Speaker numbers are per segment, so each segment opens its own blocks.
    const out = [];
    let last = null;
    for (const w of words) {
      const key = `${w.seg}:${w.spk}`;
      if (key !== last) {
        if (last !== null) out.push("");
        const tag = this.meta.segs.length > 1 ? `SPEAKER_${w.spk} seg${w.seg}` : `SPEAKER_${w.spk}`;
        out.push(`[${tag}] ${mmss(w.t)}`, w.text);
        last = key;
      } else {
        out[out.length - 1] += " " + w.text;
      }
    }
    const result = { id: this.meta.id, label: this.meta.label, segments: this.meta.segs.length,
                     transcript: out.join("\n") };
    if (!this.live()) {                        // while live, more audio is coming
      await this.ctx.storage.put("batch", result);
      const audioKeys = [...(await this.ctx.storage.list({ prefix: "a:" })).keys()];
      for (let i = 0; i < audioKeys.length; i += 128) await this.ctx.storage.delete(audioKeys.slice(i, i + 128));
      result.audio_deleted = true;
    }
    return json(result);
  }

  async fetch(req) {
    const url = new URL(req.url);
    const q = url.searchParams;
    const path = url.pathname;

    if (path === "/create") {
      const b = await req.json();
      // The mode is set here and nowhere else: a listen session can never speak.
      this.meta = {
        id: b.id, label: b.label ?? "", keyterms: b.keyterms ?? [], archive: !!b.archive, quick: !!b.quick,
        mode: b.mode, isolate: !!b.isolate, event_key: randomKey(), origin: b.origin, hold_ms: b.hold_ms ?? null,
        state: "armed", created_at: Date.now(), started_at: null, ended_at: null,
        end_reason: null, seq: 0, news_seq: 0, segs: [],
      };
      await this.saveMeta();
      await this.ctx.storage.setAlarm(Date.now() + ARMED_TTL_MS);
      // A room Claude opened: the tap opens it on the phone. A quick room's
      // screen is already in it, so it is told only when Claude is woken.
      if (!b.quick) {
        const what = `${b.mode === "talk" ? "Talk" : "Listen"} room${b.label ? `: ${b.label}` : ""}`;
        this.ctx.waitUntil(this.notify({ title: `Join ${b.id}`, body: `${what}. Tap to open it.`,
                                         url: `${b.origin}/?join=${b.id}`, tag: `room-${b.id}` }, ARMED_TTL_MS / 1000));
      }
      return json({ id: b.id, state: "armed", mode: b.mode, event_key: this.meta.event_key });
    }

    if (!(await this.load())) return json({ error: "no such session" }, 404);

    if (path === "/device") {
      if (req.headers.get("Upgrade") !== "websocket") return json({ error: "expected a websocket" }, 426);
      if (this.meta.state !== "armed" && this.meta.state !== "live") {
        return json({ error: `session is ${this.meta.state}` }, 410);
      }
      return this.acceptDevice();
    }
    if (path === "/events") {
      if (req.headers.get("Upgrade") !== "websocket") return json({ error: "expected a websocket" }, 426);
      if (!this.meta.event_key || q.get("k") !== this.meta.event_key) return json({ error: "unauthorized" }, 401);
      return this.acceptEvents(Math.max(0, Number(q.get("since")) || 0));
    }
    if (path === "/phone") {
      if (req.headers.get("Upgrade") !== "websocket") return json({ error: "expected a websocket" }, 426);
      if (!this.meta.call?.key || q.get("k") !== this.meta.call.key) return json({ error: "unauthorized" }, 401);
      return this.acceptPhone(req);
    }
    if (path === "/tts-in") {
      if (req.headers.get("Upgrade") !== "websocket") return json({ error: "expected a websocket" }, 426);
      if (!this.meta.voice_key || q.get("k") !== this.meta.voice_key) return json({ error: "unauthorized" }, 401);
      return this.acceptVoiceIn();
    }
    if (path === "/speak") return this.speak(await req.json().catch(() => null));
    if (path === "/set") {
      const b = (await req.json().catch(() => null)) ?? {};
      let out = { ok: false, error: "nothing to set: give hold_s or isolate" };
      if (b.isolate != null) {
        out = await this.setIsolate(!!b.isolate, false);
        if (!out.ok) return json(out, 400);
      }
      if (b.hold_s != null) {
        const iso = out.isolate;
        out = await this.setHold(Number(b.hold_s) * 1000, false);
        if (out.ok && iso != null) out.isolate = iso;
      }
      return json(out, out.ok ? 200 : 400);
    }
    if (path === "/call") {
      const out = await this.dial((await req.json().catch(() => ({})))?.to, false);
      return json(out, out.ok ? 200 : 400);
    }
    if (path === "/hangup") {
      const out = await this.hangUp();
      return json(out, out.ok ? 200 : 400);
    }
    if (path === "/fire") return json(await this.fireRoutine());
    if (path === "/telnyx-event") {
      await this.onTelnyx(await req.json());
      return json({ ok: true });
    }
    if (path === "/watch") return this.watch(q, req.signal);
    if (path === "/note") return this.note(await req.json().catch(() => null));
    if (path === "/stop") {
      await this.end("stopped by Claude");
      return json({ ok: true, state: this.meta.state });
    }
    if (path === "/transcript") {
      if (q.get("batch")) return this.batch();
      const entries = await this.entriesAfter(0, 100_000);
      return json({ id: this.meta.id, label: this.meta.label, state: this.meta.state, entries });
    }
    if (path === "/audio") {
      if (!this.meta.archive) return json({ error: "audio was not archived for this session (start --archive)" }, 400);
      if (this.live()) await this.flushArchive(true);
      const seg = Math.max(0, Number(q.get("seg")) || 0);
      const parts = [...(await this.ctx.storage.list({ prefix: `a:${pad(seg)}:` })).values()];
      if (!parts.length) {
        const deleted = !!(await this.ctx.storage.get("batch"));
        return json({ error: deleted ? "audio already deleted by the batch pass" : `no audio for segment ${seg}` }, 404);
      }
      const raw = this.meta.segs.find((s) => s.n === seg)?.raw;
      return raw ? new Response(wav(raw, concat(parts)), { headers: { "content-type": "audio/wav" } })
                 : new Response(concat(parts), { headers: { "content-type": "audio/webm" } });
    }
    if (path === "/status") {
      return json({ ...this.meta, device: this.deviceStatus(), elapsed_s: Math.round(this.elapsed()),
                    ...(this.talk() ? { hold_s: this.holdMs() / 1000 } : {}) });
    }
    return json({ error: "not found" }, 404);
  }
}

// ---------------------------------------------------------------------------

const DEVICE_ROUTES = new Set(["/armed", "/device", "/quick", "/push"]);
const CLI_ROUTES = new Set(["/session", "/watch", "/note", "/speak", "/set", "/call", "/hangup", "/stop",
                            "/transcript", "/status", "/audio", "/pair"]);

// Telnyx signs `{timestamp}|{raw body}` (a webhook) or `{timestamp}|{stream_url}`
// (its media socket) with the account's Ed25519 key. An unset public key refuses
// everything, like the relay's other gates.
async function telnyxSigned(env, req, signed) {
  const sig = req.headers.get("telnyx-signature-ed25519"), ts = req.headers.get("telnyx-timestamp");
  if (!env.TELNYX_PUBLIC_KEY || !sig || !/^\d+$/.test(ts ?? "")) return false;
  if (Math.abs(Date.now() / 1000 - Number(ts)) > WEBHOOK_SKEW_S) return false;
  const bytes = (b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  try {
    const key = await crypto.subtle.importKey("raw", bytes(env.TELNYX_PUBLIC_KEY), { name: "Ed25519" }, false, ["verify"]);
    return await crypto.subtle.verify({ name: "Ed25519" }, key, bytes(sig), new TextEncoder().encode(`${ts}|${signed}`));
  } catch {
    return false;
  }
}
// Gated inside the session by its own keys: a Monitor URL never carries the CLI
// token, and the SFU adapter never sees it.
const EVENT_ROUTES = new Set(["/events", "/tts-in", "/phone"]);

// Claims an id and creates the session there; the body is already validated.
async function createRoom(env, registry, b) {
  const claim = await (await registry.fetch("https://registry/claim", {
    method: "POST", body: JSON.stringify({ label: b.label, mode: b.mode, quick: b.quick }) })).json();
  if (!claim.id) return json(claim, 500);
  // Misheard ("Hey, Clark"), Claude's name misses the rule that delivers it.
  const terms = b.keyterms ?? [];
  const keyterms = terms.some((t) => t.toLowerCase() === "claude") ? terms : ["Claude", ...terms].slice(0, 100);
  const stub = env.SESSION.get(env.SESSION.idFromName(claim.id));
  return stub.fetch("https://session/create", {
    method: "POST", body: JSON.stringify({ ...b, keyterms, id: claim.id }) });
}

// A notification to every browser that turned them on; one gone for good is
// forgotten. -> a line for the room's log, or null with nobody to tell.
async function notifyLouie(env, message, ttl) {
  if (!env.VAPID_PUBLIC_KEY || !env.VAPID_PRIVATE_KEY) return null;
  const registry = env.REGISTRY.get(env.REGISTRY.idFromName("main"));
  const { subs } = await (await registry.fetch("https://registry/push/list")).json();
  if (!subs.length) return null;
  const opts = { publicKey: env.VAPID_PUBLIC_KEY, privateKey: env.VAPID_PRIVATE_KEY,
                 subject: env.VAPID_SUBJECT ?? "mailto:intercom@invalid", ttl };
  const results = await Promise.all(subs.map((s) => sendPush(s, message, opts)
    .catch((e) => ({ status: 0, text: e.message }))));
  const gone = subs.filter((s, i) => results[i].status === 404 || results[i].status === 410).map((s) => s.endpoint);
  if (gone.length) await registry.fetch("https://registry/push/drop", { method: "POST", body: JSON.stringify({ endpoints: gone }) });
  const sent = results.filter((r) => r.status >= 200 && r.status < 300).length;
  const failed = results.filter((r) => !(r.status >= 200 && r.status < 300) && r.status !== 404 && r.status !== 410);
  return `notification "${message.title}" sent to ${sent} of ${subs.length} browser(s)` +
    (gone.length ? `; ${gone.length} unsubscribed, forgotten` : "") +
    (failed.length ? `; failed: ${failed.map((r) => `${r.status} ${r.text}`.trim()).join(", ")}` : "");
}

// The standing keyterm list (`intercom start --default-terms` reads the same
// file). A failed fetch starts the room without it: it must not hold up a press.
async function defaultTerms(env) {
  if (!env.KEYTERMS_URL) return [];
  try {
    const resp = await fetch(env.KEYTERMS_URL);
    if (!resp.ok) return [];
    const seen = new Set();
    return (await resp.text()).split(/[\n,]/).map((t) => t.trim())
      .filter((t) => t && !seen.has(t.toLowerCase()) && seen.add(t.toLowerCase())).slice(0, 100);
  } catch {
    return [];
  }
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    const path = url.pathname;
    const q = url.searchParams;

    // /launch is the same page: it opens a quick room by itself (the watch's shortcut).
    if ((path === "/" || path === "/launch") && req.method === "GET") {
      return new Response(PAGE, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" } });
    }
    if (AEC_FILES[path] && req.method === "GET") {
      const [body, type] = AEC_FILES[path];
      return new Response(body, { headers: { "content-type": type, "cache-control": "no-cache" } });
    }
    if (path === "/health") {
      return json({ ok: true, secrets: {
        CLI_TOKEN: !!env.CLI_TOKEN, DEVICE_TOKEN: !!env.DEVICE_TOKEN,
        SONIOX_API_KEY: !!env.SONIOX_API_KEY, DEEPGRAM_API_KEY: !!env.DEEPGRAM_API_KEY,
        REALTIME_APP_ID: !!env.REALTIME_APP_ID, REALTIME_APP_TOKEN: !!env.REALTIME_APP_TOKEN,
      }, phone_line: {
        TELNYX_API_KEY: !!env.TELNYX_API_KEY, TELNYX_PUBLIC_KEY: !!env.TELNYX_PUBLIC_KEY,
        TELNYX_CONNECTION_ID: !!env.TELNYX_CONNECTION_ID, TELNYX_FROM: !!env.TELNYX_FROM,
      }, voice_isolation: { KRISP_API_KEY: !!env.KRISP_API_KEY }, quick_start: {
        ROUTINE_ID: !!env.ROUTINE_ID, ROUTINE_TOKEN: !!env.ROUTINE_TOKEN,
        QUICK_CALL_TO: !!env.QUICK_CALL_TO, KEYTERMS_URL: !!env.KEYTERMS_URL,
      }, notifications: { VAPID_PUBLIC_KEY: !!env.VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY: !!env.VAPID_PRIVATE_KEY } });
    }
    // At the root, so it can show notifications for the whole page.
    if (path === "/sw.js" && req.method === "GET") {
      return new Response(SW, { headers: { "content-type": "text/javascript", "cache-control": "no-cache" } });
    }

    // Telnyx's webhooks: the signature is the gate, and client_state names the session.
    if (path === "/telnyx" && req.method === "POST") {
      const body = await req.text();
      if (!(await telnyxSigned(env, req, body))) return json({ error: "bad signature" }, 401);
      let event, sid;
      try {
        event = JSON.parse(body).data;
        sid = JSON.parse(atob(event.payload.client_state)).id;
      } catch {
        return json({ ok: true });                 // not one of ours
      }
      if (!ID_RE.test(sid ?? "")) return json({ ok: true });
      const stub = env.SESSION.get(env.SESSION.idFromName(sid));
      await stub.fetch("https://session/telnyx-event", { method: "POST", body: JSON.stringify(event) });
      return json({ ok: true });                   // Telnyx retries anything else
    }

    // The code is this route's only gate; the page keeps the token it returns.
    if (path === "/pair/claim" && req.method === "POST") {
      if (!env.DEVICE_TOKEN) return json({ ok: false, error: "relay has no DEVICE_TOKEN" }, 500);
      const registry = env.REGISTRY.get(env.REGISTRY.idFromName("main"));
      const body = await req.text();
      const out = await registry.fetch("https://registry/pair/claim", { method: "POST", body });
      const res = await out.json();
      return res.ok ? json({ ok: true, k: env.DEVICE_TOKEN }) : json(res, out.status);
    }

    // An unset secret closes its gate rather than opening it.
    if (DEVICE_ROUTES.has(path)) {
      if (!env.DEVICE_TOKEN || q.get("k") !== env.DEVICE_TOKEN) return json({ error: "unauthorized" }, 401);
    } else if (CLI_ROUTES.has(path)) {
      if (!env.CLI_TOKEN || q.get("token") !== env.CLI_TOKEN) return json({ error: "unauthorized" }, 401);
    } else if (!EVENT_ROUTES.has(path)) {
      return json({ error: "not found" }, 404);
    }

    const registry = env.REGISTRY.get(env.REGISTRY.idFromName("main"));
    if (path === "/armed") return registry.fetch("https://registry/list");

    // GET: the key a browser subscribes with. POST: its subscription. The relay
    // will POST to the endpoint, so only a push service's https URL is taken.
    if (path === "/push") {
      if (!env.VAPID_PUBLIC_KEY || !env.VAPID_PRIVATE_KEY) return json({ error: "the relay has no VAPID keys" }, 501);
      if (req.method === "GET") return json({ key: env.VAPID_PUBLIC_KEY });
      if (req.method !== "POST") return json({ error: "GET or POST" }, 405);
      const sub = await req.json().catch(() => null);
      const endpoint = String(sub?.endpoint ?? "");
      const scheme = env.PUSH_ALLOW_HTTP ? /^https?:\/\//.test(endpoint) : endpoint.startsWith("https://");
      if (!scheme || endpoint.length > PUSH_ENDPOINT_MAX || typeof sub.keys?.p256dh !== "string" ||
          typeof sub.keys?.auth !== "string") {
        return json({ error: "not a push subscription" }, 400);
      }
      return registry.fetch("https://registry/push/add", { method: "POST", body: JSON.stringify({
        endpoint, keys: { p256dh: sub.keys.p256dh, auth: sub.keys.auth }, ui: String(sub.ui ?? "").slice(0, 20) }) });
    }
    if (path === "/pair") {
      if (req.method !== "POST") return json({ error: "POST" }, 405);
      return registry.fetch("https://registry/pair/new", { method: "POST" });
    }

    if (path === "/session") {
      if (req.method !== "POST") return json({ error: "POST" }, 405);
      const b = await req.json().catch(() => ({}));
      const mode = b.mode ?? "listen";
      if (!MODES.has(mode)) return json({ error: `mode must be listen or talk, not ${mode}` }, 400);
      let hold_ms = null;
      if (b.hold_s != null) {
        hold_ms = Math.round(Number(b.hold_s) * 1000);
        if (mode !== "talk") return json({ error: "a listen session has no turn wait" }, 400);
        if (!(hold_ms >= HOLD_MIN_MS && hold_ms <= HOLD_MAX_MS)) {
          return json({ error: `the turn wait must be ${HOLD_MIN_MS / 1000}-${HOLD_MAX_MS / 1000}s` }, 400);
        }
      }
      // Isolation keeps one voice: listening needs everyone's.
      if (b.isolate && mode !== "talk") return json({ error: "voice isolation is for talk sessions only" }, 400);
      const keyterms = (b.keyterms ?? []).map((t) => String(t).trim()).filter(Boolean).slice(0, 100);
      return createRoom(env, registry, { label: b.label ?? "", keyterms, archive: !!b.archive, mode,
                                         isolate: !!b.isolate, hold_ms, origin: url.origin });
    }

    // Both buttons end here; they differ only in who brings the audio: the page
    // takes it itself (web), or the relay rings Louie (phone). His number is a
    // secret, never the request's: a leaked device token can't call anyone else.
    if (path === "/quick") {
      if (req.method !== "POST") return json({ error: "POST" }, 405);
      const { via = "web", mode = "talk" } = (await req.json().catch(() => null)) ?? {};
      if (via !== "web" && via !== "phone") return json({ error: `via must be web or phone, not ${via}` }, 400);
      if (mode !== "talk" && mode !== "listen") return json({ error: `mode must be talk or listen, not ${mode}` }, 400);
      if (via === "phone" && !E164_RE.test(env.QUICK_CALL_TO ?? "")) {
        return json({ error: "the relay has no QUICK_CALL_TO to ring" }, 500);
      }
      const found = await registry.fetch("https://registry/quick", { method: "POST",
        body: JSON.stringify({ limit: Number(env.QUICK_PER_HOUR ?? QUICK_PER_HOUR), mode }) });
      let { id, state, error } = await found.json();
      if (error) return json({ error }, found.status);
      const fresh = !id;
      if (fresh) {
        // Isolation keeps only Louie's voice, which listening can't use.
        const made = await (await createRoom(env, registry, {
          label: QUICK_LABEL[mode], keyterms: await defaultTerms(env), archive: false, mode,
          isolate: mode === "talk", hold_ms: null, origin: url.origin, quick: true })).json();
        if (!made.id) return json(made, 500);
        ({ id, state } = made);
      }
      const stub = env.SESSION.get(env.SESSION.idFromName(id));
      let call;
      if (via === "phone") {
        call = await (await stub.fetch("https://session/call", { method: "POST",
          body: JSON.stringify({ to: env.QUICK_CALL_TO }) })).json();
        if (call.ok) state = "live";
      }
      // Answered first, so neither the page nor the ring waits on Anthropic.
      ctx.waitUntil(stub.fetch("https://session/fire", { method: "POST" }));
      return json({ id, mode, state, fresh, ...(call ? { call } : {}) });
    }

    // The stream URL as Telnyx was given it, which a Worker sees with an http scheme.
    if (path === "/phone" && !(await telnyxSigned(env, req, req.url.replace(/^http/, "ws")))) {
      return json({ error: "bad signature" }, 401);
    }

    const id = (q.get("id") ?? "").toUpperCase();
    if (!ID_RE.test(id)) return json({ error: "need ?id= (4 characters)" }, 400);
    const stub = env.SESSION.get(env.SESSION.idFromName(id));
    if (path === "/phone") {
      // Which Cloudflare data centre Telnyx's stream came in through, for the line's log.
      const headers = new Headers(req.headers);
      headers.set("x-colo", req.cf?.colo ?? "");
      return stub.fetch(new Request(req, { headers }));
    }
    if (req.headers.get("Upgrade") === "websocket") return stub.fetch(req);
    // Buffered: a streamed body the object never reads is still being pumped
    // after it responds, and workerd then fails the next request.
    const body = req.method === "POST" ? await req.text() : undefined;
    return stub.fetch(new Request(req.url, { method: req.method, body }));
  },
};
