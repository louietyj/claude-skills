"use strict";
// The local server's part of the page (../page/page.html), loaded after its script and before it
// starts. The functions here replace the relay's of the same name: the mic goes up as raw PCM, not a
// recording, and Claude's voice comes down the same socket, not WebRTC. The rest of the page is shared.
//
// Mic: 16 kHz int16, in 512-sample chunks. Voice: binary frames of [sid u32][offset u32][int16 PCM],
// played in order; the page reports how far each take has played, which is how the server knows what
// Louie heard.

Object.assign(OFFERS, { phone: false, media: false, pip: false, log: "on", joinTakes: true });
$("usehere").textContent = "Talk";
$("callme").remove();
$("launch").remove();

// Where the page kept its key before it was shared with the relay's.
if (!K) { K = localStorage.getItem("intercom-local-k") || ""; store(K); }

function needPairing() {
  mode = "pair";
  $("msg").textContent = "This page needs its key. To open it with that, run: bash intercom/local/start.sh";
  $("msg").classList.remove("hide");
  show("idle");
}

// The browser's echo canceller, always: there is no phone here to work round.
function ownAec() { return false; }
function startChirps() {}

// Nothing between the page and this computer drops packets, so no socket needs racing, and there is
// no voice connection to watch.
function checkSocket() {}
function checkVoice() {}
function voiceToRelay() {}
function reportVis() {}

// --- the mic ----------------------------------------------------------------

const TAP = `class Tap extends AudioWorkletProcessor {
  process(inputs) { const ch = inputs[0][0]; if (ch) this.port.postMessage(ch.slice(0)); return true; }
}
registerProcessor("tap", Tap);`;
const PROBE_CHUNKS = 8;         // 512-sample chunks between looks at whether the mic is dead: 256 ms

// What the browser does to the mic, each on until he turns it off (README, "Browser processing").
const CLEANUP = { echoCancellation: "Echo cancelling", noiseSuppression: "Noise removal", autoGainControl: "Auto gain" };
const cleanupKey = (name) => `intercom-local-${name}`;
const cleanupOn = (name) => localStorage.getItem(cleanupKey(name)) !== "off";

function micConstraints() {
  return { ...Object.fromEntries(Object.keys(CLEANUP).map((name) => [name, cleanupOn(name)])),
           ...(micId !== "default" ? { deviceId: { exact: micId } } : {}) };
}

$("mic").closest(".srow").insertAdjacentHTML("afterend", Object.entries(CLEANUP).map(([name, label]) =>
  `<div class="srow"><span>${label}</span><div class="seg" id="${name}"><button>On</button><button>Off</button></div></div>`).join(""));

for (const name of Object.keys(CLEANUP)) {
  const [on, off] = $(name).children;
  const show = () => { on.classList.toggle("on", cleanupOn(name)); off.classList.toggle("on", !cleanupOn(name)); };
  const set = (value) => {
    if (cleanupOn(name) === (value === "on")) return;
    localStorage.setItem(cleanupKey(name), value);
    show();
    restartAudio();
  };
  on.onclick = () => set("on");
  off.onclick = () => set("off");
  show();
}

async function segment() {
  stopRecorder();
  const run = rec = { ctx: new AudioContext({ sampleRate: 16000 }), pending: new Int16Array(0), sent: 0 };
  await run.ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([TAP], { type: "text/javascript" })));
  if (rec !== run) return;      // he left audio meanwhile
  const tap = new AudioWorkletNode(run.ctx, "tap");
  tap.port.onmessage = (e) => onMic(run, e.data);
  run.ctx.createMediaStreamSource(sendStream).connect(tap);
}

function onMic(run, f32) {
  if (rec !== run) return;
  const all = new Int16Array(run.pending.length + f32.length);
  all.set(run.pending);
  f32.forEach((v, i) => { all[run.pending.length + i] = Math.max(-32768, Math.min(32767, Math.round(v * 32767))); });
  const n = all.length - (all.length % 512);
  run.pending = all.slice(n);
  if (!n) return;
  if (ws && ws.readyState === 1) ws.send(all.slice(0, n).buffer);
  if (++run.sent % PROBE_CHUNKS === 0) probeTick();
}

function stopRecorder() {
  if (!rec) return;
  rec.ctx.close();
  rec = null;
}

// Before the server hears he left: what Claude had said until now counts as heard.
async function flushRecorder() {
  stopAllTakes();
  stopRecorder();
}

// No outputs to wait for, unlike a phone's.
async function restartAudio() {
  if (!holding) return;
  stopRecorder();
  closeMic();
  if (!await openMic()) {
    micId = "default";
    if (!await openMic()) return status("Microphone blocked", "red");
    status("Couldn't open that mic", "red");
  }
  segment();
  renderSheet();
}

// --- Claude's voice ----------------------------------------------------------

let outCtx = null;
const takes = new Map();        // sid -> { rate, chunks: [{ start, offset, len, src }], end, gotEnd }

async function applySink() {
  outCtx ??= new AudioContext();
  outCtx.resume();
  try { await outCtx.setSinkId(sinkId === "default" ? "" : sinkId); } catch { status("Couldn't use that speaker", "red"); }
}

async function pickSpeaker(id) {
  sinkId = id;
  renderSheet();
  await applySink();
}

function closeVoice() { stopAllTakes(); }

function onEngineMessage(m) {
  if (m.type === "tts_start") takes.set(m.sid, { rate: m.rate, chunks: [], end: 0, gotEnd: false });
  else if (m.type === "tts_end") { const t = takes.get(m.sid); if (t) t.gotEnd = true; }
  else if (m.type === "tts_stop") stopTake(m.sid);
  else if (m.type === "voice") showVoices(m);
}

function onBinary(data) {
  const [sid, offset] = new Uint32Array(data, 0, 2), take = takes.get(sid);
  if (!take || !outCtx) return;
  if (outCtx.state !== "running") needTap(() => outCtx.resume());
  const pcm = new Int16Array(data, 8);
  const audio = outCtx.createBuffer(1, pcm.length, take.rate), ch = audio.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
  const src = outCtx.createBufferSource();
  src.buffer = audio;
  src.connect(outCtx.destination);
  const start = Math.max(outCtx.currentTime + 0.05, take.end);
  src.start(start);
  take.end = start + pcm.length / take.rate;
  take.chunks.push({ start, offset, len: pcm.length, src });
}

function played(take) {
  let pos = 0;
  for (const c of take.chunks) {
    const n = Math.max(0, Math.min(c.len, Math.floor((outCtx.currentTime - c.start) * take.rate)));
    if (n > 0) pos = Math.max(pos, c.offset + n);
  }
  return pos;
}

function stopTake(sid) {
  const take = takes.get(sid);
  if (!take) return;
  send({ type: "played", sid, pos: played(take) });
  take.chunks.forEach((c) => { try { c.src.stop(); } catch {} });
  takes.delete(sid);
}

function stopAllTakes() { [...takes.keys()].forEach(stopTake); }

setInterval(() => {
  if (!outCtx) return;
  for (const [sid, take] of takes) {
    const ended = take.gotEnd && outCtx.currentTime >= take.end;
    send({ type: "played", sid, pos: played(take), ended });
    if (ended) takes.delete(sid);
  }
  if (claudeTalking && !takes.size) { claudeTalking = false; renderState(); }
}, 100);

// --- which voice -------------------------------------------------------------

const voices = document.createElement("section");
voices.innerHTML = `<h2>Claude's voice</h2>
  <div class="srow"><span>Voice</span><select id="ttsvoice" aria-label="voice"></select></div>
  <div class="srow"><span>Model</span><select id="ttssize" aria-label="model"></select></div>
  <div class="srow"><span>Speed</span><div class="stepper"><button id="slower" aria-label="slower">−</button>
    <span id="speedval"></span><button id="faster" aria-label="faster">+</button></div></div>
  <div id="voicenote" class="hint"></div>`;
document.querySelector(".rows").append(voices);

const SPEED_STEP = 0.05, SPEED_MIN = 1, SPEED_MAX = 1.4;
let speed = 1;

function showVoices(v) {
  const named = (ids) => ids.map((id) => ({ id, name: id[0].toUpperCase() + id.slice(1) }));
  fillSelect($("ttsvoice"), named(v.voices), v.voice);
  fillSelect($("ttssize"), named(v.sizes), v.size);
  if (v.note.startsWith("loading")) $("ttsvoice").disabled = $("ttssize").disabled = true;
  speed = v.speed;
  $("speedval").textContent = `${speed}×`;
  $("slower").disabled = speed <= SPEED_MIN;
  $("faster").disabled = speed >= SPEED_MAX;
  $("voicenote").textContent = v.note;
}
$("ttsvoice").onchange = (e) => send({ type: "voice", voice: e.target.value });
$("ttssize").onchange = (e) => send({ type: "voice", size: e.target.value });
const stepSpeed = (by) => send({ type: "voice", speed: Math.min(SPEED_MAX, Math.max(SPEED_MIN, speed + by)) });
$("slower").onclick = () => stepSpeed(-SPEED_STEP);
$("faster").onclick = () => stepSpeed(SPEED_STEP);

// --- notifications -------------------------------------------------------------
// The browser's own, from this page while it is open: no push service is asked.

async function subscribePush(ask) {
  if (!("Notification" in window)) return;
  if (ask) await Notification.requestPermission();
  $("notifybtn").classList.toggle("hide", Notification.permission !== "default");
}

function roomsChanged(was, now) {
  if (!document.hidden || Notification.permission !== "granted") return;
  for (const s of now) {
    const before = was.find((r) => r.id === s.id);
    if (s.id === sid && mode === "live") continue;
    if (before && !(s.wants && !before.wants)) continue;
    const n = new Notification(`${s.label || s.id}: Claude ${s.wants ? "left you a message" : "opened a room"}`, { tag: s.id });
    n.onclick = () => {
      window.focus();
      n.close();
      if (mode === "live") switchTo(s); else if (mode === "idle") enterRoom(s);
    };
  }
}

// Without this, the server would take the page for open a while longer.
addEventListener("pagehide", () => navigator.sendBeacon(`/gone?k=${encodeURIComponent(K)}`));
