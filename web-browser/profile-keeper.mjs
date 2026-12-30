// The keeper behind `pinchtab-profile <name> hold`: the only thing that can open
// a shared browser profile. It takes the profile from the store
// (profile-worker/worker.js), starts a browser with its cookies and
// localStorage, sends every change back within moments, and gives the profile
// up when it ends. Claude runs it as a background command, which is also what
// keeps the sandbox awake.
//
//   PROFILE_CONFIG=<json> node profile-keeper.mjs <profile>
//
// It only ever watches the browser: nothing is injected into a page or held up
// on its way out, so a site sees an ordinary browser.
//
// The browser runs in a PID namespace that dies with this process, however it
// dies. Chrome's own files are never reused: they lag the live cookies by up to
// 30 s, and the store doesn't.

import { execFile, spawn } from "node:child_process";
import { createCipheriv, createDecipheriv, createHmac, randomBytes, randomInt } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import { promisify } from "node:util";
import { gunzipSync, gzipSync } from "node:zlib";

const cfg = JSON.parse(process.env.PROFILE_CONFIG);
const profile = process.argv[2];
const dir = `${cfg.dir}/${profile}`;
const sock = `${dir}/sock`;

const TICK_MS = 200;
const STORAGE_MS = 2000;       // a reread of localStorage, in case an event was missed
const HEARTBEAT_MS = cfg.heartbeat_ms ?? 15_000;
const LOST_MS = cfg.lost_ms ?? 120_000;      // well inside the store's 5-minute lease
const PAUSE_MS = cfg.pause_ms ?? 15_000;     // a longer gap between ticks means the VM was paused
const IDLE_MS = cfg.idle_ms ?? 10 * 60_000;
const IDLE_WANTED_MS = cfg.idle_wanted_ms ?? 60_000;
const COMMAND_MS = 10 * 60_000;              // a command that never reports back stops counting
const LIFE_MS = cfg.life_ms ?? 115 * 60_000; // a background command is killed at 2 h

const started = Date.now();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const say = (line) => console.log(`${new Date().toISOString().slice(11, 19)}Z ${line}`);

// --- the store ---------------------------------------------------------------

const key = Buffer.from(cfg.key, "base64");
const partId = (name) => createHmac("sha256", key).update(`${profile}\n${name}`).digest("hex").slice(0, 32);

function seal(name, value) {
  const iv = randomBytes(12);
  const c = createCipheriv("aes-256-gcm", key, iv).setAAD(Buffer.from(`${profile}\n${partId(name)}`));
  const body = Buffer.concat([c.update(gzipSync(JSON.stringify([name, value]))), c.final()]);
  return Buffer.concat([iv, c.getAuthTag(), body]).toString("base64");
}

function open(id, data) {
  const raw = Buffer.from(data, "base64");
  const d = createDecipheriv("aes-256-gcm", key, raw.subarray(0, 12))
    .setAAD(Buffer.from(`${profile}\n${id}`)).setAuthTag(raw.subarray(12, 28));
  return JSON.parse(gunzipSync(Buffer.concat([d.update(raw.subarray(28)), d.final()])));
}

async function store(verb, body) {
  const res = await fetch(`${cfg.url}/p/${profile}/${verb}`, {
    method: "POST", body: JSON.stringify(body), signal: AbortSignal.timeout(10_000),
    headers: { authorization: `Bearer ${cfg.token}`, "content-type": "application/json" },
  });
  const out = await res.json();
  if (!res.ok && res.status !== 409) throw new Error(`store: HTTP ${res.status} ${out.error ?? ""}`);
  return { ...out, conflict: res.status === 409 };
}

let gen, seq = 0, waiting = 0;
let lastOk = 0;                 // when the last answered save was sent
let lost = false;
const saved = new Map();        // part name -> JSON the store has confirmed
const current = new Map();      // part name -> value, as the browser has it now

let saving = null;              // the save in flight, if any

// Sends whatever changed; never call it while another is in flight. Each attempt
// takes a new number: the store may have applied one whose answer was lost, and
// it ignores a number it has already seen.
async function save(release = false) {
  const batch = [...current].map(([name, value]) => [name, value, JSON.stringify(value)])
    .filter(([name, , text]) => saved.get(name) !== text);
  if (!batch.length && !release && Date.now() - lastOk < HEARTBEAT_MS) return;
  const sent = Date.now();
  const out = await store("save", {
    gen, seq: ++seq, release, active_ms: sent - lastActive(),
    put: Object.fromEntries(batch.map(([name, value]) => [partId(name), seal(name, value)])),
    proxy: current.get("meta")?.proxy,   // in the clear, for `pinchtab-profile list`
  });
  if (out.conflict) { lost = true; return; }
  lastOk = sent;
  detail = "";
  waiting = out.waiting;
  for (const [name, , text] of batch) saved.set(name, text);
}

// --- the browser -------------------------------------------------------------

let box;       // the namespace holding pinchtab and Chrome
let boxGone = false;

// The way out: the proxy saved with the profile, or the one this hold asked for.
// The profile keeps the platform it was made with either way, so to a site it is
// the same computer on another network.
let exit = {};        // url, timezone and about, as the launcher resolved it
let awayFrom = "";    // the saved proxy, while this hold is on another one

async function chooseExit(isNew) {
  const meta = { proxy: "home",
    ...(isNew ? { seed: String(randomInt(10_000, 99_999)), created: new Date().toISOString() } : current.get("meta")) };
  const use = cfg.use_proxy || meta.proxy;
  if (isNew || cfg.remember) meta.proxy = use;
  detail = `starting its proxy (${use})`;
  try {
    const { PROFILE_CONFIG, ...env } = process.env;   // it holds the key, and a proxy outlives this
    exit = JSON.parse((await promisify(execFile)(cfg.launcher, ["_proxy", use], { env, timeout: 120_000 })).stdout);
  } catch (e) {
    throw new Error(`its proxy (${use}) is down, so the profile stays closed: ${(e.stderr || e.message).trim()}`);
  }
  meta.platform ??= isNew ? exit.platform : "linux";
  current.set("meta", meta);
  if (use !== meta.proxy) awayFrom = meta.proxy;
}

function launch() {
  const conf = JSON.parse(fs.readFileSync(cfg.base_config, "utf8"));
  conf.server = { ...conf.server, port: String(cfg.port), stateDir: `${dir}/state`, token: cfg.browser_token };
  conf.multiInstance = { ...conf.multiInstance, instancePortStart: cfg.port + 1, instancePortEnd: cfg.port + 9,
    restart: { ...conf.multiInstance?.restart, maxRestarts: 0 } };
  const { seed, platform } = current.get("meta");
  conf.browser.cloak = { ...conf.browser.cloak, fingerprintSeed: seed, platform };
  if (exit.timezone) conf.browser.cloak.timezone = exit.timezone;
  delete conf.browser.proxy;
  if (exit.url) {
    conf.browser.proxy = { server: exit.url };
    if (/:\/\/(127\.|localhost)/.test(exit.url)) conf.security = { ...conf.security, trustLoopbackProxy: true };
  }
  fs.writeFileSync(`${dir}/config.json`, JSON.stringify(conf), { mode: 0o600 });
  const log = fs.openSync(`${dir}/server.log`, "w", 0o600);
  box = spawn("setpriv", ["--pdeathsig", "KILL", "unshare", "--pid", "--fork", "--kill-child", "--mount-proc",
    cfg.pinchtab, "server", "--port", String(cfg.port)],
  { env: { ...process.env, PROFILE_CONFIG: "", PINCHTAB_CONFIG: `${dir}/config.json` }, stdio: ["ignore", log, log] });
  box.on("exit", () => { boxGone = true; });
}

// Every process in the box, seen from outside it.
function boxPids() {
  const ns = (path) => { try { return fs.readlinkSync(`/proc/${path}`); } catch { return null; } };
  const inside = ns(`${box.pid}/ns/pid_for_children`);
  if (!inside || inside === ns("self/ns/pid")) return [];
  return fs.readdirSync("/proc").filter((p) => /^\d+$/.test(p) && ns(`${p}/ns/pid`) === inside).map(Number);
}

const signalBox = (sig) => { for (const pid of boxPids()) try { process.kill(pid, sig); } catch { /* gone */ } };

async function killBox() {
  if (!box || boxGone) return;
  box.kill("SIGKILL");
  while (!boxGone) await sleep(20);
}

async function debugUrl() {
  for (const pid of boxPids()) {
    let args;
    try { args = fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").split("\0"); } catch { continue; }
    const port = args.find((a) => a.startsWith("--remote-debugging-port="))?.split("=")[1];
    if (!port || args.some((a) => a.startsWith("--type="))) continue;
    try { return (await (await fetch(`http://127.0.0.1:${port}/json/version`)).json()).webSocketDebuggerUrl; } catch { /* not up yet */ }
  }
  return null;
}

// --- Chrome's debugging connection -------------------------------------------

const calls = new Map();
const listeners = new Set();
let ws, callId = 0, cdpGone = false;

async function connect(url) {
  ws = new WebSocket(url);
  await new Promise((ok, no) => { ws.onopen = ok; ws.onerror = () => no(new Error("could not reach Chrome's debug port")); });
  ws.onmessage = ({ data }) => {
    const m = JSON.parse(data);
    if (!m.id) { for (const l of listeners) l(m); return; }
    const { ok, no } = calls.get(m.id);
    calls.delete(m.id);
    if (m.error) no(new Error(m.error.message)); else ok(m.result);
  };
  ws.onclose = () => {
    cdpGone = true;
    for (const { no } of calls.values()) no(new Error("Chrome closed"));
    calls.clear();
  };
}

function cdp(method, params = {}, sessionId) {
  if (cdpGone) return Promise.reject(new Error("Chrome closed"));
  return new Promise((ok, no) => {
    calls.set(++callId, { ok, no });
    ws.send(JSON.stringify({ id: callId, method, params, sessionId }));
  });
}

const COOKIE_FIELDS = ["name", "value", "domain", "path", "secure", "httpOnly", "sameSite", "expires",
  "priority", "sourceScheme", "sourcePort", "partitionKey"];

async function readCookies() {
  const { cookies } = await cdp("Storage.getCookies");
  const rows = cookies.map((c) => {
    const row = Object.fromEntries(COOKIE_FIELDS.filter((f) => c[f] !== undefined).map((f) => [f, c[f]]));
    if (c.session) delete row.expires;
    return row;
  });
  const id = (c) => JSON.stringify([c.domain, c.path, c.name, c.partitionKey ?? null, c.sourceScheme, c.sourcePort]);
  current.set("cookies", rows.sort((a, b) => (id(a) < id(b) ? -1 : 1)));
}

// First-party localStorage only: what a page of the site itself sees.
const pages = new Map();        // sessionId -> { targetId, origin }
const originOf = (url) => (/^https?:/.test(url) ? new URL(url).origin : null);

async function readStorage(origins = new Set([...pages.values()].map((p) => p.origin))) {
  for (const [sessionId, { origin }] of pages) {
    if (!origin || !origins.delete(origin)) continue;
    try {
      const { entries } = await cdp("DOMStorage.getDOMStorageItems",
        { storageId: { storageKey: `${origin}/`, isLocalStorage: true } }, sessionId);
      const name = `ls ${origin}`;
      if (entries.length || current.has(name)) current.set(name, entries.sort((a, b) => (a[0] < b[0] ? -1 : 1)));
    } catch { /* the page is navigating; the next pass gets it */ }
  }
}

const touched = new Set();      // origins whose localStorage just changed

async function watch() {
  listeners.add(({ method, params, sessionId }) => {
    if (method === "Target.attachedToTarget" && params.targetInfo.type === "page") {
      pages.set(params.sessionId, { targetId: params.targetInfo.targetId, origin: originOf(params.targetInfo.url) });
      cdp("DOMStorage.enable", {}, params.sessionId).catch(() => {});
    } else if (method === "Target.detachedFromTarget") {
      pages.delete(params.sessionId);
    } else if (method === "Target.targetInfoChanged") {
      for (const p of pages.values()) {
        if (p.targetId === params.targetInfo.targetId) p.origin = originOf(params.targetInfo.url);
      }
    } else if (method.startsWith("DOMStorage.") && params.storageId.isLocalStorage) {
      const { origin } = pages.get(sessionId) ?? {};
      if (origin && params.storageId.storageKey === `${origin}/`) touched.add(origin);
    }
  });
  await cdp("Target.setDiscoverTargets", { discover: true });
  await cdp("Target.setAutoAttach", { autoAttach: true, waitForDebuggerOnStart: false, flatten: true });
}

// localStorage can only be written from a page of its own site, so each site gets
// an empty stand-in page that never reaches the network.
async function restore() {
  const cookies = current.get("cookies") ?? [];
  if (cookies.length) await cdp("Storage.setCookies", { cookies });

  const sites = [...current].filter(([name, entries]) => name.startsWith("ls ") && entries.length);
  if (!sites.length) return;
  const { targetId } = await cdp("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await cdp("Target.attachToTarget", { targetId, flatten: true });
  const answer = ({ method, params, sessionId: from }) => {
    if (method !== "Fetch.requestPaused" || from !== sessionId) return;
    cdp("Fetch.fulfillRequest", { requestId: params.requestId, responseCode: 200, body: "",
      responseHeaders: [{ name: "content-type", value: "text/html" }] }, sessionId).catch(() => {});
  };
  listeners.add(answer);
  await cdp("Fetch.enable", { patterns: [{ urlPattern: "*" }] }, sessionId);
  await cdp("DOMStorage.enable", {}, sessionId);
  for (const [name, entries] of sites) {
    const origin = name.slice(3);
    const { errorText } = await cdp("Page.navigate", { url: `${origin}/` }, sessionId);
    if (errorText) throw new Error(`could not restore localStorage for ${origin}: ${errorText}`);
    const storageId = { storageKey: `${origin}/`, isLocalStorage: true };
    for (const [k, v] of entries) await cdp("DOMStorage.setDOMStorageItem", { storageId, key: k, value: v }, sessionId);
  }
  listeners.delete(answer);
  await cdp("Target.closeTarget", { targetId });
}

// --- the commands' side --------------------------------------------------------

let state = "waiting", detail = "asking the store for the profile";
let touchedAt = Date.now();
const running = new Map();      // command id -> when it began

function lastActive() {
  for (const [id, began] of running) if (Date.now() - began > COMMAND_MS) running.delete(id);
  return running.size ? Date.now() : touchedAt;
}

let ending = null;              // why the hold is over, once it is
const end = (why) => { ending ??= why; };

const server = http.createServer((req, res) => {
  const [, verb, id] = req.url.split("/");
  const reply = (code, o) => { res.writeHead(code); res.end(JSON.stringify(o)); };
  if (verb === "status") return reply(200, { state, detail, waiting, held_s: Math.round((Date.now() - started) / 1000) });
  if (verb === "release") { end("released"); return reply(200, { state }); }
  if (verb === "end") { running.delete(id); touchedAt = Date.now(); return reply(200, {}); }
  if (verb !== "begin") return reply(404, {});
  if (state !== "ready" || ending) return reply(503, { state: ending ? "closing" : state, detail: ending ?? detail });
  touchedAt = Date.now();
  running.set(id, touchedAt);
  reply(200, { port: cfg.port, token: cfg.browser_token, cli_state: `${dir}/state/cli`,
    about: awayFrom ? `${exit.about}, not its usual proxy (${awayFrom})` : "" });
});

async function onlyKeeper() {
  // Only a refused connection proves the last keeper dead; a stuck one still counts.
  const alive = await new Promise((r) => {
    http.get({ socketPath: sock, path: "/status", timeout: 5000 }, () => r(true))
      .on("timeout", () => r(true)).on("error", () => r(false));
  });
  if (alive) { console.error(`the profile "${profile}" is already held in this sandbox`); process.exit(3); }
  fs.rmSync(dir, { recursive: true, force: true });
  fs.mkdirSync(`${dir}/state`, { recursive: true, mode: 0o700 });
  fs.chmodSync(dir, 0o700);
  await new Promise((r) => server.listen(sock, r));
}

// --- one hold, start to end ----------------------------------------------------

// The ticket outlives a killed keeper, so this sandbox gets its profile straight
// back: that keeper's browser died with it, and nobody else has to be waited for.
const ticketFile = `${cfg.dir}/${profile}.ticket`;

async function claim() {
  const ticket = fs.existsSync(ticketFile) ? fs.readFileSync(ticketFile, "utf8") : randomBytes(16).toString("hex");
  fs.writeFileSync(ticketFile, ticket, { mode: 0o600 });
  let shown;
  while (!ending) {
    let out;
    try {
      out = await store("claim", { ticket, who: cfg.who });
    } catch (e) {
      out = { conflict: true, trouble: e.cause?.code ?? e.message };
    }
    if (!out.conflict) {
      for (const [id, data] of Object.entries(out.parts)) {
        const [name, value] = open(id, data);
        current.set(name, value);
        saved.set(name, JSON.stringify(value));
      }
      gen = out.gen;
      lastOk = Date.now();
      if (out.abandoned) say("the last holder vanished without closing; carrying on from the last state it sent");
      return true;
    }
    const h = out.holder;
    detail = out.trouble ? `can't reach the store: ${out.trouble}`
      : h ? `in use by ${h.who || "another session"}, last active ${Math.round((Date.now() - h.active) / 1000)} s ago; number ${out.position} in line`
        : `number ${out.position} in line`;
    const kind = out.trouble ?? `${h?.since} ${out.position}`;
    if (kind !== shown) say(detail);
    shown = kind;
    if (Date.now() - started > LIFE_MS) end("never got the profile in time");
    await sleep(cfg.poll_ms ?? 3000);
  }
  return false;
}

async function openBrowser() {
  const isNew = !current.has("meta");
  if (isNew && !cfg.create) {
    return end(`there is no profile named "${profile}". Creating one needs Louie's explicit yes: add --new`);
  }
  await chooseExit(isNew);
  if (awayFrom) say(`"${profile}" normally uses the proxy "${awayFrom}"; this hold uses "${cfg.use_proxy}" instead`);
  detail = "starting the browser";
  launch();
  let url;
  for (let i = 0; !(url = await debugUrl()); i++) {
    if (boxGone || i > 150) throw new Error(`the browser never came up; see ${dir}/server.log`);
    await sleep(200);
  }
  await connect(url);
  await restore();
  await watch();
}

// The gap since the last tick is the only sign a paused VM gives. Freeze the
// browser before it can say anything, then ask whether the profile is still ours.
async function afterPause(gap) {
  signalBox("SIGSTOP");
  say(`paused for ${Math.round(gap / 1000)} s; checking the profile is still ours`);
  await saving;
  lastOk = 0;                  // forces a heartbeat
  const until = Date.now() + 30_000;
  while (!lost && lastOk === 0 && Date.now() < until) await save().catch(() => sleep(1000));
  if (lastOk === 0) lost = true;
  if (!lost) signalBox("SIGCONT");
}

async function run() {
  let readAt = 0, tickAt = Date.now();
  while (!ending) {
    const gap = Date.now() - tickAt;
    tickAt = Date.now();
    if (gap > PAUSE_MS) {
      await afterPause(gap);
      tickAt = Date.now();
    }
    if (lost) return end("another session took the profile over");
    if (cdpGone || boxGone) return end("the browser closed or crashed");
    if (Date.now() - lastOk > LOST_MS) return end("lost contact with the store");
    if (Date.now() - started > LIFE_MS) return end("time limit");
    const idle = Date.now() - lastActive();
    if (idle > IDLE_MS) return end(`idle for ${Math.round(IDLE_MS / 60_000)} minutes`);
    if (waiting && idle > IDLE_WANTED_MS) return end("idle, and another session is waiting");

    try {
      await readCookies();
      const due = Date.now() - readAt > STORAGE_MS;
      if (due) readAt = Date.now();
      if (due || touched.size) {
        const origins = due ? undefined : new Set(touched);
        touched.clear();
        await readStorage(origins);
      }
    } catch (e) { detail = `can't read the browser: ${e.message}`; await sleep(TICK_MS); continue; }
    saving ??= save().catch((e) => { detail = `can't reach the store: ${e.cause?.code ?? e.message}`; })
      .finally(() => { saving = null; });
    await sleep(TICK_MS);
  }
}

async function close() {
  const wasOpen = state === "ready";
  state = "closing";
  let urls = [];
  if (!lost && !cdpGone && ws) {
    // Pages first, so what they write on the way out is in the last read.
    try {
      await readStorage();
      const { targetInfos } = await cdp("Target.getTargets");
      const tabs = targetInfos.filter((t) => t.type === "page");
      urls = tabs.map((t) => t.url).filter((u) => originOf(u));
      await cdp("Target.createTarget", { url: "about:blank" });
      for (const t of tabs) await cdp("Target.closeTarget", { targetId: t.targetId });
      await sleep(300);
      await readCookies();
    } catch { /* Chrome went away; the last read stands */ }
  }
  await killBox();
  fs.rmSync(`${dir}/state`, { recursive: true, force: true });

  await saving;
  let released = false;
  const until = Date.now() + (cfg.release_ms ?? 180_000);
  while (gen !== undefined && !lost && !released && Date.now() < until) {
    try { await save(true); released = !lost; } catch { await sleep(2000); }
  }
  say(gen === undefined ? `ended before getting the profile: ${ending}`
    : `closed "${profile}": ${ending}. ${released ? (saved.size ? "Saved and released." : "Released; nothing to save.")
      : lost ? "Nothing more was saved: the profile belongs to someone else now."
        : "The last changes could NOT be saved; the store frees the profile by itself within 5 minutes."}`);
  if (urls.length) say(`open tabs were: ${urls.join(" ")}`);
  fs.rmSync(dir, { recursive: true, force: true });
  fs.rmSync(ticketFile, { force: true });
  process.exit(wasOpen && released ? 0 : 1);
}

for (const sig of ["SIGTERM", "SIGINT", "SIGHUP"]) process.on(sig, () => end(`interrupted (${sig})`));

await onlyKeeper();
try {
  if (await claim()) {
    const isNew = !saved.size;
    await openBrowser();
    if (!ending) {
      await save();   // a cold start can be slow: make sure the profile is still ours
      if (isNew && cfg.about) {
        await store("about", { about: cfg.about }).catch((e) =>
          say(`its description was NOT saved (${e.message}). Set it with: pinchtab-profile ${profile} about "<text>"`));
      }
      touchedAt = Date.now();
      state = "ready";
      say(`"${profile}" is open${isNew ? " (new and empty)" : ""}. Browse with: pinchtab-profile ${profile} execute-batch`);
      await run();
    }
  }
} catch (e) {
  say(`error: ${e.message}`);
  end("error");
}
await close();
