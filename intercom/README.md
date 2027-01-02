# intercom

Claude listens through Louie's phone or Pixel Watch, in one of two modes fixed
when the session starts. **Listen**: Claude follows a live conversation and
steers him in chat. **Talk**: Louie and Claude talk hands-free while Claude
keeps working; Claude speaks through the device with Soniox TTS (`tts-rt-v2`,
voice Hazel). The relay refuses speech in a listen session, and the device
shows the mode on the room's button, so Louie's tap on Web or Phone is the
consent.

The device's browser streams mic audio to a Cloudflare Durable Object, which
relays it to Soniox (`stt-rt-v5`, speaker diarization, context terms; in talk
mode, through Krisp's voice isolation first) and
stores numbered entries: speaker turns, device events, notes sent. Claude
long-polls them with `intercom watch` from a sandbox that can be recycled at any
moment, or streams them into `Monitor` with `intercom follow`, the same
long-poll in a loop. Everything that matters lives in the object, so a recycle only pauses
Claude. An optional full-file pass afterwards goes to Deepgram Nova-3.

Nothing is retained by either provider: Soniox real-time stores no audio or
text, and every Deepgram request carries `mip_opt_out=true`. Audio is kept on
the relay only for an `--archive` session, and deleted when its batch pass runs.

Replaces `meeting-listen` (an AgentCall meeting bot), which returned minutes of
speech per poll as one blob, credited every word to one speaker, and needed a
video call to join.

## Layout

| | |
|---|---|
| `SKILL.md` | thin skill body: just runs `setup.sh` |
| `GUIDE.md` | how to run a session; printed in full by `setup.sh` |
| `GUIDE-quick-talk.md`, `GUIDE-quick-listen.md` | for a session a button woke (`setup.sh --quick talk\|listen`): what differs, then GUIDE.md's sections for that mode |
| `ROUTINE.md` | the quick-start routine's prompt, pasted into claude.ai as is |
| `GATE.md` | the gate agent's prompt; `intercom gate start` fills in GUIDE.md's "Steering or collaborating" and the brief |
| `bin/intercom.py` | the CLI: health, start, join, watch, follow, gate, brief, monitor-url, speak, set, call, hangup, note, stop, transcript, audio, status, pair, bookmark |
| `test_intercom.py` | offline CLI tests: `python test_intercom.py` |
| `worker/` | the relay (`worker.js`), Web Push (`push.js`), the page's service worker (`sw.js`), `wrangler.toml` |
| `page/` | the device page, for the relay as it stands and for local mode with `local/engine.js` on top |
| `local/` | local mode: talk mode served from one computer with open speech models instead of the relay; see [local/README.md](local/README.md) |
| `GUIDE-quick-local.md` | what differs in local mode (`setup.sh --local`), then GUIDE.md's talk sections |
| `aec/` | the page's own echo canceller: `aec3.wasm` (WebRTC's AEC3), its wrapper `aec3.js`, `worklet.js`; rebuilt by `build.sh` from `wap.cc` |
| `opus/` | the relay's webm/opus decoder for voice isolation: `opus.wasm` (libopus's decoder), its wrapper and webm demuxer `opus.js`; rebuilt by `build.sh` |
| `vad/` | TEN VAD for talk mode's pauses: `fetch.mjs` gets the pinned `ten_vad.wasm` at build time, `tenvad.js` wraps it |
| `worker/test_session.py` | relay tests against `wrangler dev` and the fakes; `chrome-opus.webm` is Chrome's recorder output for them, `speech-pause.webm` the same speech then 3 s of silence |
| `dev/fake_stt.py` | Soniox-shaped live STT and TTS, Deepgram-shaped batch and Krisp-shaped voice isolation stand-ins, scripted by the test's audio frames |
| `dev/telnyx_api.py` | Telnyx's API with the key in `dev/telnyx.key` (gitignored), for setting up the phone line |
| `dev/fake_telnyx.py` | Telnyx-shaped call API and signed webhooks, driven by tests or by `dev/phone.html`, the fake handset it serves at `/phone` |
| `dev/fake_routine.py` | Anthropic's routine fire endpoint, the standing keyterm list and a push service, for the quick-start and notification tests |
| `dev/page_launch.py` | headless Chromium opens a quick room from the real page (`/launch`, the landing button) and checks it records |
| `dev/page_notify.py` | headless Chromium turns on notifications from the real page, and a notification's link opens the room |
| `dev/feed.py` | stands in for the phone: streams a file to the deployed relay |
| `dev/soniox_compare.py` | streams a file straight to Soniox, for comparing providers on identical bytes |
| `dev/make_sample.ps1` | two Windows voices act out a consultation -> `dev/sample.webm` |
| `dev/watch_shot.py` | adb screenshot of the watch with its round face drawn on, or of the phone |
| `dev/page_shot.py` | headless-Chrome screenshots of the page at watch and phone sizes, live and with settings open |
| `dev/page_resume.py` | drops the real page's socket in headless Chromium (closed, silent, too long) and checks no audio is lost |
| `dev/page_settings.py` | flips the talk page's isolation and separate-channels switches in headless Chromium and checks each takes effect |

## Setup

The relay is deployed as the `claude-intercom` Worker (skill names can't
contain "claude", Worker names can), and that name is in its URL.

```bash
node vad/fetch.mjs                         # once per checkout: TEN VAD's wasm (README, "Pauses")
cd worker
npx wrangler deploy
npx wrangler secret put CLI_TOKEN          # long alphanumeric
npx wrangler secret put DEVICE_TOKEN       # long alphanumeric, different
npx wrangler secret put SONIOX_API_KEY
npx wrangler secret put DEEPGRAM_API_KEY   # only for `transcript --batch`
npx wrangler secret put KRISP_API_KEY      # talk mode's voice isolation (developers.krisp.ai)
```

The phone line (optional) needs a Telnyx account: a Call Control application
whose webhook is `<worker>/telnyx`, a number assigned to it, and an outbound
voice profile with tight limits. Then:

```bash
npx wrangler secret put TELNYX_API_KEY
npx wrangler secret put TELNYX_PUBLIC_KEY       # the account's webhook-signing key
npx wrangler secret put TELNYX_CONNECTION_ID    # the Call Control application's id
npx wrangler secret put TELNYX_FROM             # the Telnyx number, E.164
```

No number to call is in the repo: `intercom call --to` and the page pass one
each time (the repo is public). A SIP URI works too (`sip:user@host`): it's
how retell-dialer's `dev/e2e` reaches a Retell agent without the PSTN.
`intercom health` says whether the phone line is set up.

Quick start (a button opens the room and wakes Claude; see "Quick start"
below) needs a claude.ai routine with an API trigger, whose prompt is
[ROUTINE.md](ROUTINE.md), and:

```bash
npx wrangler secret put ROUTINE_ID       # trig_..., from the routine's API trigger
npx wrangler secret put ROUTINE_TOKEN    # its bearer token, shown once
npx wrangler secret put QUICK_CALL_TO    # Louie's number, E.164: the only one a phone press rings
npx wrangler secret put KEYTERMS_URL     # the standing keyterm list (config.json's keyterms_url)
```

Notifications (see "Notifications" below) need a VAPID key pair: the
uncompressed P-256 public point and the private scalar, both base64url
(`npx web-push generate-vapid-keys` prints exactly these). Keep the pair: new
keys strand every subscribed browser.

```bash
npx wrangler secret put VAPID_PUBLIC_KEY
npx wrangler secret put VAPID_PRIVATE_KEY
npx wrangler secret put VAPID_SUBJECT     # optional: a mailto: or https: contact for push services
```

`config.json` (gitignored; see `config.example.json`) holds `worker_url`,
`cli_token`, `device_token` and optionally `keyterms_url`, the standing list
`intercom start --default-terms` fetches. Then `python bin/intercom.py health`.

**Devices:** bookmark the plain worker URL. The first visit asks for a pairing
code: `intercom pair` issues one (6 digits, single use, 5 minutes, 5 tries, and 20
wrong guesses an hour across all codes). The page then keeps the device token
in localStorage and finds whatever Claude armed by itself. The layout sizes
itself to the screen; anything bigger than a watch can also show the running
transcript (⋯, off at first on a phone), which the relay sends only to a screen
showing it. There, Skip ends a line of Claude's that Louie has already read:
Claude is told it was heard in full, and that he skipped. What Claude
says while nothing in the room has audio waits as a message, one at a time: the
list marks the room, and it plays when the audio is back.

**Never deploy while a session is live.** A deploy restarts every Durable
Object and drops its sockets. The page reconnects and the transcript
survives, but the seconds in between are lost.

## Local mode

`local/` serves talk mode from one computer instead of the relay: a Python
server with open models (FireRedVAD, Smart Turn, Parakeet, Chatterbox, and
Cohere Transcribe 2 on Apple silicon) and a browser page for the mic and
Claude's voice. The CLI is unchanged: `setup.sh --local --endpoint URL --token T`
points it at the server through `INTERCOM_CONFIG`. Setup, models, licenses and
what differs are in [local/README.md](local/README.md).

## Packaging

```bash
python package.py     # -> intercom.zip, upload to claude.ai
```

The zip bundles `config.json`, so **the artefact is a credential**: the CLI
token reads any live conversation's transcript.

## Tests

```bash
python test_intercom.py                 # offline, instant
python worker/test_session.py         # starts wrangler dev + fakes, ~2 min
python dev/page_resume.py             # the page itself, headless; CHROME=<path> for a preinstalled one
python dev/page_launch.py             # the page opening a quick room, headless
python dev/page_notify.py             # the page subscribing to notifications, and a notification's link, headless
python dev/page_settings.py           # the isolation and separate-channels switches, headless
python dev/page_rooms.py              # switching rooms with the audio, and going back, headless
python local/page_test.py             # the same page on the local server (local/README.md)
```

The relay tests need `websockets`, `aiohttp` and `http_ece` (which decrypts
what the relay pushes); the page tests also need Playwright.

End to end against the real providers, no phone:

```bash
python bin/intercom.py start --label sample --term "Wooga Family Trust" --term trustee --archive
python dev/feed.py dev/sample.webm --stop      # in one shell
python bin/intercom.py watch                     # in another, repeatedly
python bin/intercom.py audio --out .             # before --batch, which deletes it
python bin/intercom.py transcript --batch
```

## Design notes

**Soniox for live, because of the watch.** On a recording made through the
Pixel Watch 3's mic, Deepgram Nova-3's streaming diarization put every word on
one speaker, every time: unfiltered, low-passed at 7 kHz, and resampled to
16 kHz alike. Soniox split the same bytes correctly, as did Deepgram's own
full-file pass. On the phone's mic both providers did fine. The watch audio is
clear to a human ear; its spectrum is thin above 2 kHz with image energy at
8–12 kHz, which seems to be what Deepgram's streaming model cannot cluster.
Soniox is also about a quarter of the price.

**The page must stay on screen: on the watch always, on the phone unless
Chrome has the flag below.** Measured with a throwaway probe on a Pixel Watch 3
(Samsung Internet 5.2) and a Pixel 11 Pro (stock Chrome 154):
- Watch: a crown press releases Wake Lock, and ~5s later the socket dies. The
  page reconnects by itself when reopened.
- Phone: a screen lock or app switch keeps the socket and the recorder alive
  but turns the mic off, so **silence keeps arriving**, indistinguishable from
  a quiet room.

The page therefore reports `visibilitychange` and reads its own mic, the relay
logs both, and `watch` names the device state on every return.

**A silenced mic delivers exact zeros.** Measured on the Pixel 11 Pro behind the
lock screen: without the flag below every sample was 0.0, with it a quiet room
read ~1e-5 even through noise suppression. So the page samples an analyser
on recorder chunks, at most every 500 ms (a hidden page's timers are throttled,
its recorder isn't), and reports `live`, `silent` (zeros for 3s) or `unknown` (the
context stopped or its buffer froze), repeating it every 5s. Only a hidden page
with no fresh `live` reading is logged as "mic is OFF", which covers the watch,
whose socket dies anyway, and pages cached from before the probe.

**Picture-in-picture keeps the phone's mic across app switches.** Chrome on
Android silences a background page's mic after ~5s (crbug 445356777) unless
the page has a picture-in-picture window, here a square canvas tile opened by
a button: Chrome needs a tap for it, and opening it as the mic started collapsed the
page at once. The page reports itself visible while the tile is open, and
hidden if it is closed while away, which silences the mic again
(crbug 491996749). Screen lock still stops it. With Wake Lock
held, the watch stayed awake in ambient mode, wrist down.

**A Chrome feature flag keeps the phone's mic through screen lock.** Android
14+ lets a backgrounded app record only under a `microphone` foreground
service. Chrome's manifest declares one, but Chrome starts it only behind
`AndroidEnableBackgroundMediaCapturing`, which is off by default and not in
`chrome://flags` (see `MediaCaptureNotificationServiceImpl.java`). With it on, a
tab that opens the mic starts the service while still on screen, and the mic
survives screen lock and app switches without the PiP tile. Tested on the Pixel
11 Pro (Chrome 155), locked in a pocket, talking through earbuds. Louie's phone
has it, set up once over adb:

1. `chrome://flags/#enable-command-line-on-non-rooted-devices` → Enabled, relaunch.
2. Write the flag to Chrome's command-line file and restart Chrome:
   ```bash
   adb shell 'echo "_ --enable-features=AndroidEnableBackgroundMediaCapturing --enable-test-intents" > /data/local/tmp/chrome-command-line'
   adb shell am force-stop com.android.chrome
   ```
3. `chrome://version` should list the flag under "Command Line".

`--enable-test-intents` does nothing here but silence Chrome's "loading flags
from a command-line file" warning at start (`bad_flags_prompt.cc` skips it for
that switch; elsewhere it only lets `am` pass a voice-search result as one
string). A second warning, naming the step-1 flag, has no such exemption. It
goes away only if Chrome reads the file as Android's debug app
(`am set-debug-app --persistent com.android.chrome`, step 1 off), which needs
USB debugging left on: kept as is so adb can be turned off.

It survives reboots and Chrome updates. Clearing Chrome's data or resetting its
flags undoes step 1, a factory reset undoes both, and `adb shell rm
/data/local/tmp/chrome-command-line` undoes it on purpose (in Git Bash, set
`MSYS_NO_PATHCONV=1` or the path gets rewritten). The feature is experimental:
if the relay logs the mic going silent on lock again, check `chrome://version`
first.

**A near-silent chirp keeps Chrome from freezing the page.** With the mic
kept, Chrome still froze a hidden page 90s after it last made a sound (Blink's
`StopInBackground`: 30s "recently audible", then a minute): JavaScript, the
recorder and the AudioContext clock all stopped, while the socket stayed open
and the mic stayed held. Sound is the only exemption, so the page plays a
19 kHz tone at -49 dBFS (Chrome counts above -72 as audible) for a second every
20s, scheduled an hour ahead on the audio clock rather than by timers. Locked
and silent for 6.5 minutes, the page kept streaming. The relay also logs a
connected page that stops sending audio for 10s (60s for a page that can resend, below), which is what a frozen page
looks like from outside.

**No browser audio processing in listen mode.** `noiseSuppression` and
`autoGainControl` are off and the recorder runs at 64 kbps: both flatten the
differences between voices that diarization relies on. Talk mode turns echo
cancellation and noise suppression on, echo cancellation above all: without it
Claude transcribes its own voice from the speaker. Auto gain stays off there
too, since it raises echo residue along with Louie. Local mode does its own
([local/README.md](local/README.md)).

**Talk mode hears only Louie: Krisp's voice isolation.** Music, chatter and
other voices around him went into the transcript as his. Noise suppression
(the browser's, or a phone's) keeps any speech, sung lyrics included, so the
relay runs Krisp's hosted Voice Isolation API (`VIVA-tel`, $0.003/min) on
every source: a page's webm is decoded in the object (libopus's decoder,
built to wasm by `opus/build.sh`, ~0.5 ms per 250 ms chunk), the phone line's
L16 is already PCM. 30 ms frames go to Krisp and come back one for one, in
order, so Soniox's clock is unchanged; Soniox then gets PCM. Anything Krisp
can't take (a refused token, a dropped socket, a 3 s stall) goes to Soniox
unfiltered, and an event says so. Telnyx sells the same Krisp model on the
phone leg alone, at $0.005/min. Listen mode never isolates: it would keep only
the nearest voice of a conversation. Session tokens last 5 hours; whether an
open stream outlives its token is untested.

**Isolation can be switched off mid-session**, from the page's settings or
`intercom set --isolate`, and a fresh recorder segment applies it. On Tozo T6
earbuds in the shower (2026-11-06) Krisp took Louie's own voice down 11-56 dB
and dropped whole sentences, water running or not; unfiltered, every line came
through at confidence .83-.96. The page doesn't remember the choice: left off
after the shower, it would let the commute's chatter in.

**Pauses: TEN VAD in the relay.** Talk mode decodes a page's audio whether or
not it isolates, runs [TEN VAD](https://github.com/TEN-framework/ten-vad) over
it in 16 ms hops (~2 ms of CPU per 250 ms chunk), and keeps the run's last 3
minutes of PCM, for catching up a backlog after a drop. It reads the
audio before Krisp, so it works whatever Krisp is doing. Benched on a car vlog
on 2026-12-16: as good as Silero v5 (which needs a 15 MB runtime) and far ahead
of WebRTC's VAD, which heard road noise as speech. Its license is Apache 2.0
with Agora's added conditions on redistribution, so the wasm isn't committed:
`vad/fetch.mjs` downloads it at a pinned commit and checks its sha256: run it
once per checkout, before deploying (the tests run it themselves). It isn't
wrangler's build command because that stops `wrangler dev` reloading on edits.
`/status` shows the current pause as `quiet_s`.

**A turn carries clues, not a verdict.** Isolation leaves leaks: a loud PA
announcement while Louie is silent is the only voice there, so it comes
through turned down but audible, and gets transcribed. Each turn therefore
stores Soniox's mean token confidence and, on isolated audio, how far Krisp
turned its words down: each frame's power before and after Krisp is logged,
and the words' timestamps index it. On the first real test (a commute centre's
PA), leaked announcement words dropped 17-70 dB while Louie's moved under
±8 dB; a garbled leak dropped only 3-7 dB but came back at confidence
0.16-0.46. Confidence alone misses a clear announcement (0.95+). Claude
weighs both, with the content; the relay drops nothing.

**Talk mode lets Soniox end turns, then can wait for silence.** Its semantic
endpointing runs at its most patient (`max_endpoint_delay_ms` 3000,
sensitivity -1), and a monologue is not split. Even so it closes turns while
Louie pauses to think, so the relay can hold a turn until a turn wait passes
with no new words. An earlier merge window keyed off Soniox's punctuation, a
guess stacked on a guess; this one keys off silence alone.

The wait is per session, 0-10 s, and 0 by default (`TALK_HOLD_MS`): Louie
prefers quick replies, and raises it when he needs time to think. He sets it
in half seconds in the page's settings (⋯), Claude with `intercom set --hold`
or `start --hold`. Soniox's endpointing stays fixed: it is set when its stream
opens. The page remembers Louie's last pick and offers it when a session
starts, but never over a value set since, so a rejoin keeps what was chosen.
His changes are logged as settings, not news: each tap of the stepper would
otherwise wake Claude.

**Claude's voice goes through Cloudflare's Realtime SFU.** Chrome on Android
only cancels echo of audio that arrives from a real peer connection: Web Audio
playback, and even an on-page WebRTC loopback, came back through the phone's
mic word for word. The relay creates a WebSocket adapter that dials `/tts-in`,
paces Soniox's 48 kHz PCM into it at real time (as stereo, in protobuf
packets), and the page subscribes to the published track over WebRTC and plays
it through `<audio>` with a ~500 ms jitter buffer. That connection takes a few
seconds after the page takes the audio, and audio sent before it is up is simply lost, so `speak`
waits (up to 10s) for the page to say it is connected and playing.

**The page's `AudioContext` must open after the mic.** On a Pixel, Chrome
leaves echo cancellation to the phone, which only cancels audio on a call
(voice-communication) stream. The echo-cancelled mic puts Android in call
mode; a context created before that opens a *media* stream, Chrome plays
Claude's voice through it, and the echo comes back at full level while the
track still reports `echoCancellation: true`. It depended on timing, so it
looked intermittent. `dumpsys audio` shows Chrome's playback `usage`.

**The relay decides barge-in and keeps the clock.** Playback position is time
since the first frame less the SFU-plus-jitter delay (`VOICE_PLAYOUT_MS`), or
the page's own count of what it played, and Soniox's character timestamps turn
that into the words he heard.

**`speak` has no length cap.** A 400-character cap was tried, to push
answers into short spoken paragraphs. Claude just split the same answer into
more calls, chained in one command, so the refusal only cost a tool call. The
Bash call's 120s timeout already bounds what one command can say.

**Barge-in: Louie's voice pauses Claude, his words stop it.** It used to be a
loudness gate on the page (-35 dB, -42 on the page's own echo canceller, over
most of two seconds) that ducked Claude and decided which words were echo. A
fixed level tuned on the watch failed elsewhere: car Bluetooth's cabin noise
ducked Claude throughout, and a laptop's quiet mic never opened it, so Louie
couldn't interrupt at all (2026-12-17). Every number now is a published
default, and none depends on the device (sources: cfs
`/files/intercom/industry-research-2026-12-17/`):
- **Voice.** TEN VAD runs on the audio the transcriber gets (Krisp's output when
  isolating, so a voice Krisp drops doesn't pause Claude). Speech for 0.5 s
  (LiveKit's `min_interruption_duration`; a gap under 0.2 s is still speech,
  Pipecat's `stop_secs`) pauses Claude with the same machinery as a voice drop:
  the page mutes and the line resumes from the start of the playing word. If
  2 s then pass without speech and no words have come (LiveKit's
  `false_interruption_timeout`), Claude resumes and a quiet `net` entry says
  so: those entries show whether echo trips the VAD on some device.
- **Words.** Two words of the live transcript, or one Soniox has finalized
  (Deepgram's rule for a streaming transcriber), stop Claude. A lone "stop"
  does it once final; Louie doesn't backchannel to Claude, so no acknowledgement
  list keeps "yeah" from interrupting. The phone line, with no page, has only
  this.
- **Echo.** An utterance that starts while Claude's voice plays (plus an echo
  tail) is held while its words match, in order, a run of what Claude played
  around then (Deepgram's guard: the relay logs each word as the page plays
  it). If it ends still matching, it was echo: dropped, with a quiet `net`
  entry. The first word that doesn't match makes all of it Louie's. Matching
  single words was tried first and dropped Louie's "can you hear me" because
  Claude had just said "I can hear you". A garbled echo slips through as
  Louie's, so the echo canceller is still the first line. When Claude is
  silent every word counts.

No ducking: no framework ducks its own voice by default, and the pause does
its job.

**Outside real Chrome, the page cancels Claude's echo itself.** The watch's
browser hands echo cancellation to Wear OS, which gates rather than subtracts:
silence, then bursts of Claude at Louie's own level, several a minute, which
interrupted Claude and got transcribed. The raw mic was fine: WebRTC's AEC3 on
it left echo at -55 to -80 dB and Louie untouched. So the page runs AEC3 in an
AudioWorklet on the raw mic, with Claude's track as the reference (silent while
muted: it must be what the speaker plays); the output is `sendStream`. The
processed mic stays open, unsent, to keep Android in call mode. Real Chrome
keeps its own (AEC3 on desktop, the phone's on Android); `?aec=on|off`
overrides.

**`aec/aec3.wasm` is built here, not taken from npm.** The published wasm
builds of AEC3 are scalar and cost the watch ~500 ms of CPU per audio second,
~90% in the delay estimator, whose fast paths are SSE2/NEON. `build.sh` lets
meson take the NEON paths on wasm32 (Emscripten maps `arm_neon.h` onto wasm
SIMD), and `wap.cc` runs the delay estimator at 8x downsampling without
pre-echo detection: ~120 ms per audio second, same output. Live that is ~20% of
a core and ~9 mA (~7% of a session's draw), so the worklet runs AEC3 only
while Claude has been audible in the last 2 s.

**A room has screens, and at most one audio holder.** Any number of pages
can be in a session (a "room"), each with its own socket: they all get notes
and room state, and any can take the audio, leave it, or stop the room. One
screen at most holds the audio: only its chunks reach the transcriber, and
only it gets Claude's voice and the transcriber's restarts. Taking the audio
tells the old holder to let go; a holder that drops takes the audio back when
it reconnects, unless another screen has it by then. Joining brings no audio:
the page offers Web and Phone when nothing holds it, and keeps the move behind
the ⋯ sheet otherwise, so a second screen never grabs the mic by accident.
Pause is leaving audio: the screen stays, everything audio stops, and the room
ends after an hour without audio, or five minutes with no screen at all.

**The phone line is just another audio holder.** Mobile data drops on some
of Louie's routes even at full bars, where a voice call (VoLTE has a reserved
bearer, then falls back to the old voice network) holds up. So the relay can
have Telnyx call him: `/v2/calls` with a 20 s ring (shorter than voicemail
takes to answer), a webhook back to `/telnyx`, and a media stream back to
`/phone`. Both are checked against Telnyx's Ed25519 signature; the stream also
carries a per-call key. Once the stream starts, the call holds the audio like
a screen would: with bidirectional L16 asked for, the call's audio arrives as
L16 too and goes to Soniox raw, and Claude's voice goes back as L16 at the
rate the stream's `start` names, paced at real time, each chunk followed by a
mark. Telnyx's L16 is little-endian: network order played as static on the
first real call. Its rate is 8 kHz unless the dial asks otherwise (16 kHz audio
on an 8 kHz stream played at half speed), so the dial asks for 16 kHz. That
alone isn't HD: without `preferred_codecs`, Telnyx offers the carrier only
G.711 (speech cut at 3.8 kHz); with AMR-WB first, a call to a mobile negotiates
AMR-WB (speech to 7 kHz). Telnyx's HD reaches only AT&T, T-Mobile and Verizon
phones directly; a number that forwards through another carrier stays G.711. Telnyx
returns marks as the audio plays, so the relay knows exactly what Louie heard,
and barge-in is `clear` (marks it flushes back don't count). The handset
cancels echo itself, so the relay's echo check and voice pause don't apply. A screen taking
the audio, or leaving it, hangs up; nothing redials, since a drop and a hang-up
can't reliably be told apart. A call counts as presence, so it can open a room
no screen has, and keep it. Only the number's last four digits are stored.

**The line's stream reconnects by itself.** Telnyx re-dials the stream URL
when its socket dies (`enable_reconnect`, on by default; the same `stream_id`,
a fresh `connected` + `start`, and no webhook). The old socket usually never
closes on our side: on the 2026-11-17 call GQHL (six reconnects in 25 minutes),
each replaced socket lingered for ~17 minutes, TCP's give-up time, and each new
one came in through a different Cloudflare data centre, so the path was
black-holed rather than closed (most likely an anycast reroute). The relay used
to read each new `start` as the audio moving ("audio moved from the device to
the line") and cut Claude off. Now a `start` while the call's old stream holds
the audio swaps sockets quietly: the transcriber keeps its stream, the old
socket is closed, and speech picks up on the new one from the start of the word
its marks had reached (Telnyx's queue died with the old socket). What Louie
said in the gap is lost; Claude is told only if the gap reached 2 s. Once a
call has returned marks, a line whose marks stop isn't `done` until they catch
up: a reconnect replays the rest, and with none for 30 s the line is
`interrupted`. A socket that does close mid-call keeps the audio for 10 s
awaiting Telnyx's reconnect. Every stream socket is logged quietly (`net`
entries and Workers Logs): data centre, Telnyx's IP, how it ended, the gap, and
how far Telnyx's media timestamps jumped.

**Quick start: the room opens before Claude does.** When Claude starts the
room, Louie waits for a container to boot and a first turn to run; the phone
used to ring only after that. Now a press goes to the relay (`POST /quick`,
with the device token): the watch's `/launch` bookmark, the landing page's
"Talk to Claude" button, or Tasker on the phone's long-press. The relay opens
a room with the standing keyterms and connects the audio at once (the
page takes it, or Telnyx rings `QUICK_CALL_TO`), then fires the routine with
`intercom <mode> room <id>`. Louie talks while Claude boots; the relay stores his
turns either way, and Claude's `intercom join` prints them (waiting up to
6s for a sentence still being spoken), so its next response can `speak` and
arm `follow` together. The first tests took ~20s from Louie's first sentence
to Claude's answer: ~7s of boot, the rest model turns spent loading Monitor,
arming it, saying it was armed, and only then being handed the turn. Both buttons share everything but who brings the audio, and
quick rooms end like any other. Choices:
- The routine token stays in the relay; devices hold only the device token.
  So a device token can now start a billed room and wake Claude: presses are
  capped at 20 an hour, and the number a phone press rings is a secret, never
  the request's, so a leaked token can't make Telnyx call anyone else.
- A press while a quick room is open rejoins it. A fire that worked isn't
  repeated (two Claudes in one room); one that failed is, and the screen gets
  a "Couldn't wake Claude" note meanwhile.
- The mode is a parameter (`{mode: talk|listen}`, default talk) and nothing
  else changes: `/launch?mode=listen` is the listen bookmark, and the landing
  page has a "Claude, listen" button beside "Talk to Claude". A listen room
  has isolation off (Krisp erased all speech from listen-mode audio), and a
  press only rejoins an open room in its own mode. One routine serves both:
  setup prints the mode's guide. Every session reads session-init, and a
  listen session digs through memory for the context, since a press with no
  briefing means it's already there.
- `/launch` takes the audio with no tap. Chromium lets a page that is
  capturing the mic play sound untapped (headless, even under the strictest
  autoplay policy); a browser that holds the AudioContext or Claude's voice
  back gets "Tap to start audio", and one tap resumes both. On the watch, a
  suspended context would mean no audio sent at all: AEC3's output is what the
  recorder records.
- The woken session gets `setup.sh --quick <mode>`: GUIDE-quick-<mode>.md, then
  GUIDE.md's sections for that mode by heading (about half the guide). Every Monitor wake re-reads
  the whole context, so this shortens every turn, not just the first.

**Notifications: a tap gets Louie in.** Two moments used to leave Louie
hunting: a room Claude started (he had to open the bookmark and find the id),
and a woken Claude (its session existed, but nothing took him to it). The relay
now sends a Web Push notification for each:
- A room Claude opens: "Join K7QM", whose tap opens `/?join=K7QM`, the page
  straight in that room with no audio, Web and Phone offered as usual (his tap
  on one is still the consent). It lives as long as an armed room (15 min).
  Not for a quick room, whose screen is already in it.
- A fire that worked: "Intercom launched", whose tap opens the woken session's
  `claude_code_session_url`. The relay has that link the moment the fire
  returns, so it needs no turn of Claude's and nothing in the routine.

How it works: the page registers `/sw.js` and subscribes with the relay's
VAPID public key; the browser hands back an endpoint on its push service (FCM
for Chrome) and keys, which the page posts to `/push` on every load. The relay
signs a JWT with its VAPID private key and encrypts the message to the
browser's keys (RFC 8291, aes128gcm, all WebCrypto in `worker/push.js`), so the
push service relays it unread. On Android, Play Services' one shared FCM
connection wakes Chrome, which runs the service worker just long enough to show
the notification: nothing of the page's runs in the background, and pushes
arrive with Chrome swiped away (not after Force stop). `Urgency: high` gets
through Doze. A subscription the push service calls gone (404/410) is
forgotten, and each push is logged quietly as a `net` entry in its room.
Choices:
- The button ("Turn on notifications", idle screen) shows only until they are
  allowed: Chrome needs a tap to ask, and a blocked site can't ask again.
- `/push` takes only an https endpoint, since the relay POSTs to it: a device
  token can't point the relay at anything but a push service.
- Keys are a secret pair; changing them strands every subscription until each
  browser's page loads again with the new key (it would need to unsubscribe
  first, which the page doesn't do: keep the keys).
- No button on the watch: Samsung Internet there offers the Push API, but its
  permission prompt never answers (Louie, 2026-12-19). The phone's
  notifications reach the watch anyway.

**Mic and speaker are what the browser reports.** The sheet lists
`enumerateDevices()` as is: a Mic dropdown, and in talk mode a Speaker one
applied with `setSinkId`. Default asks for no device, so the platform picks.
Chrome on Android is the odd one: it offers only "default" for output, and
lists its call devices ("Speakerphone", "Headset earpiece", "Bluetooth
headset", ...) as mics. A call's audio goes in and out through the device of
the mic opened last (`CommunicationDeviceSelector.java`), so picking "Headset
earpiece" as the mic is how Claude's voice reaches the earpiece. A mic change
reopens the mic and starts a new recorder run, so a new transcriber stream.
Picks last one room, since a remembered earpiece would beat Louie's earbuds the
next time. Web pages get no proximity sensor, so the screen stays on against
his cheek.

**Separate channels: the phone's mic, Claude in the earbuds.** Any mic Chrome
opens on Android starts call mode, and with Bluetooth earbuds as the mic their
audio drops to the call codec: 16 kHz, and in the shower so filtered (by the
earbuds or Android's headset path) that short syllables vanish. With
"Speakerphone" as the mic, media keeps going to the earbuds at full quality
(tested 2026-11-06 with music) as long as the mic opens raw: a processed one
starts full call mode, which pulled even Spotify onto the phone's speaker. So
the sheet's Audio "Media" opens only the raw mic, runs the page's own AEC3 on
it (the phone's echo canceller ignores media), and plays Claude through an
AudioContext opened before the mic, which Android treats as media. Tested on
his phone 2026-11-06 with the settings picked before tapping Web: Spotify and
Claude both in the earbuds, the counter-top phone mic at confidence .97 under
the shower.

**Any audio setting changed mid-room rebuilds all the audio.** Chrome on
Android fixes an output as call or media audio when it opens, and reuses an
idle one for a few seconds. Switching Media to Call straight through left
Claude's voice on the media output (dumpsys showed `USAGE_MEDIA` players under
a `VOICE_COMMUNICATION` mic, 2026-11-07), which the phone's echo canceller
ignores: Claude's own echo interrupted it and was transcribed as Louie. So a
change of Audio, Mic or Speaker stops the voice, mic, recorder and contexts,
waits 6 s for the idle outputs to close, and brings everything up as a fresh
take does. The room, socket and transcript carry on.

**Mute sends silence; it doesn't stop anything.** The recorder reads a clone
of the mic track, and mute disables only the clone, so the transcriber stream
runs on (billed alike: Soniox charges for stream time, not audio) and Claude
keeps talking: talking to someone else while muted doesn't pause it. The mic probe reads the original, so a muted
mic is never reported as silenced, and Claude isn't told about mute at all.

**Listen mode batches Monitor events.** Each event wakes Claude, and a
conversation has a turn every few seconds, so the relay holds listen-mode
turns for 10s and then sends them back to back as separate frames: Monitor
joins frames that arrive together into one notification, and its truncation
applies per line, which one big frame would hit far more often. Device news
flushes the batch at once; talk mode sends each turn as it closes.

**`follow` wraps long entries.** Monitor cuts each stdout line at ~400
characters (`...(truncated)`, not configurable), and every long talk-mode turn
then cost an `intercom transcript` call before Claude could answer. Lines
printed within 200 ms arrive whole in one notification, so `follow` wraps an
entry at word boundaries into lines of at most 380, continuations prefixed
`<n>+ `.

**Monitor runs `follow`, not the event socket.** Monitor's websocket went deaf
after a few quiet minutes: on a 7-minute idle socket it delivered nothing, not
even the close, while a plain client on the same socket got the end frame. A
pause in the conversation silently ended Claude's listening. `follow` loops
`/watch` instead, prints each news entry as one compact line, `51 [07:20 S1·2]
text` (JSON took ~1.8x the characters, every one of them re-read on each later
wake), and exits at the end. `/events` and `monitor-url` stay for other clients.

**Speaker labels in both modes, scoped by part.** Talk mode diarizes too
(2026-12-20): one-on-one talk can become a group at any time (the family at the
table), and Claude, not the relay, works out who is talking to it. Each
transcriber stream and each catch-up batch numbers its speakers on its own, so
every turn carries its `part` and shows as `S1·2`; a turn never spans two
parts. A turn closed by a speaker or part change, rather than by silence,
records `end` and renders with a trailing `—`. In talk mode such a turn is held
back (from `/watch`, `/events` and news_seq) until the next turn that ends in
silence, or any other news, so one utterance wakes Claude once and a label
flicker inside Louie's sentence can't hand Claude half an instruction.

**Listen mode under Monitor has a gate.** Every Monitor event wakes Claude, and
a wake re-reads the whole conversation from cache, so a quiet one costs about as
much as a busy one. On a 3-hour collaborating call (Opus, 10s batches), 302 of
595 calls were a bare `.`, and they were 55% of its 154M cache-read tokens. So
`follow` holds listen-mode turns, and a Haiku subagent running `intercom gate`
says which batches the main agent would act on. Deterministic rules don't wait
for it: a turn naming Claude, device news, a `...` reply, and a 30 s ceiling on
the oldest undelivered line. Replayed against that call (Haiku answering each of
its 523 batches, scored against what Opus actually did), Opus woke 226 times
instead of 480; 63% of its actions arrived on the spot, 80% within 15 s, all
within 30 s. Rules alone woke it 166 times but put only 22% on the spot. What
made the gate work:
- It sees the main agent's posts (read from its JSONL), so it can tell the room
  reading out an answer from a new question. Without them it woke Opus twice as
  often and drifted towards "no" as its context grew.
- Its question line sits after every batch. How the threshold is worded (40%,
  "think briefly") made no measurable difference.
- Half its "false" wakes were one batch early: Opus waited for the point. Hence
  the `...` reply, which only Opus can know to ask for. It was first a
  `wake-next` command, but that cost a tool call and then an extra step to end
  the turn with `.`. The gate already reads Opus's JSONL, so `follow` reads it
  too and sees `...` there.

The relay is unchanged. `follow` is its only reader, and the two agents meet in
files under `~/.intercom/gate-<id>/`, one writer each (spool and delivery cursor
from `follow`; answers, gate state and the `wake` flag from the gate; the
brief from the main agent, whose `...` replies `follow` reads from its JSONL).
A gate that ends its turn notifies the main agent, which is how a respawn is asked for: past 100K tokens
Haiku's input costs 5x, so each gate is told `RESPAWN` after reading up to
~35K, and the next starts from the whole conversation so far, compact. That
fits easily: the call above was ~40K tokens of transcript and posts, while most
of a long-running gate's context was its own per-call framing. Polling the
relay every 2 s instead of long-polling for 10 s costs ~1,800 requests a meeting
hour, well inside the free plan.

**`speak` is compare-and-swap.** Claude passes the last entry it read; a newer
turn from Louie, or one still in progress, means nothing is played and the
turn comes back instead, so Claude never answers a moment that has passed.

**`speak` survives a lost reply.** It blocks for the whole utterance, often
30s or more with nothing on the wire, and claude.ai's sandbox proxy
sometimes closed such a request: the speech played in full, Cloudflare logged
the client leaving after 31s, and the CLI said `not spoken`. Other calls as
long went through, so it is no fixed timeout. Now each call carries an id: a
CLI that loses the connection asks again under it, and the relay hands back
the same call's outcome, waiting on one still speaking or reading one that
finished (kept in storage, the last 20), so nothing is said twice. While it
speaks, the relay sends a space every 5s ahead of the JSON, in case quiet is
what the proxy objects to. It isn't only quiet: a reply was cut after its
first space too, so a stream cut short counts as a lost connection. A `done` comes back as just its status and length:
the text was Claude's own.

**A dropped page resumes.** A socket drop (home Wi-Fi blipped twice in an hour,
2s each; walking means switching networks) used to cost the audio in the gap,
a new transcriber stream, and Claude being told. Now the page keeps
recording through it and keeps its last 60s of chunks; the relay keeps the
transcriber's stream open for 60s and counts the chunks it got. When the
page's new socket names the same recorder run, the relay says how many
arrived, the page resends the rest (or says it can't, and the gap is news),
and the stream carries on, its clock intact, since the recorder never
stopped. Claude isn't told (a quiet `net` entry, with the page's reason for
switching), and a `speak` meanwhile waits for the page. Past the grace, or
after an object restart, it's a drop as before. Measured on the providers:
Krisp returned a 30s burst in about a second; Soniox takes a backlog but works
through it at about real time, so after a 6s gap turns ran up to ~5s late for
~30s. The grace was 15s until a live test lost 20s while the phone's data came
back after Wi-Fi went off: Louie would rather have late turns than lost ones.

**Catching up: a talk page's backlog goes to Soniox's batch API.** On a
2026-12-16 drive a 19 s cellular drop left turns up to 53 s late for 8 minutes:
a live stream drains resent audio at only 1.11x real time (measured; Deepgram
documents 1.25x), after taking its first ~2.5 s at once. Soniox's async API
transcribes a 30 s clip in ~1 s. So when a rejoining talk page says (`n` in its
hello) that more than 3 s is coming, the relay holds the resend instead of
forwarding it:

- **Where to cut.** If TEN VAD says Louie is already pausing (≥1 s) when the
  resend is in, the cut is there. Otherwise, under 7 s of backlog the stream
  gets it after all (a pause could cost more than the drain); over it, the
  relay waits for a pause in the live audio: 1 s, or 0.5 s after 5 s, or after
  10 s it cuts mid-speech.
- **The cut.** The old stream is dropped unflushed and its half-built turn
  discarded. The batch gets the decoded audio from the end of the last
  delivered turn to the cut, as WAV, with the last six turns as context. A
  fresh stream (fed PCM, since a stream can't start mid-webm) starts 3 s before
  the cut and takes the live audio from there; its turns wait for the batch's.
- **The join.** Both transcribe those 3 s: the fresh stream is unsure for its
  first ~2 s, the batch for its last ~1 s. The split is at a word both heard
  (same text, starting within 200 ms) nearest 2 s into the fresh stream, after
  waiting up to 6 s for that stream to finalize the overlap. The batch has no
  `<end>`s, so a 1.5 s silence before a word ends its turns.
- **Failure.** Two failed batches fall back to a stream of its own fed the
  clip (slow, but nothing lost); if that fails too, the gap is news. A new
  recorder run or the session's end mid-catch-up batches what was held.

Tested 2026-12-16 against the real APIs with an in-car vlog and a 30 s drop,
locally and on the deployed relay: caught up 2.3-3.8 s after the cut, joined
mid-sentence without a repeated word. One deployed run took 22.8 s, before the
`caught up` entry said where the time went (it now splits batch from waiting
for the new stream's words): watch for it on real drives.
Measurements behind every number (bench agents' reports): cfs
`/files/intercom/catchup-bench-2026-12-16/`.

To notice a socket that died without closing (a network switch), the relay
pings every screen every 2s. **Racing a quiet socket:** past one missed ping
(3s), or at once when the browser reports a different kind of network, the page
opens fresh sockets alongside the quiet one, on the reconnect schedule below,
until one opens or the old one is heard from again. A quiet socket is often TCP backing off its
retransmissions (the timeout doubles from a few hundred ms per miss, so a 3s
blackout stalled sockets for 7-10s on cellular); a fresh one has no backoff and
gets through as soon as the network does. Any gap over 3s is logged quietly
with the page's network, visibility and unsent bytes. Until
the new one resumes, chunks still go out on the old one: a cellular link that
lost 2-3s of pings stalled TCP for ~10s, and the first version, which went
quiet on the old socket at once, turned each such stall into a gap. A device's
newer socket replaces its older one without cutting Claude's speech; a socket
that died pauses it (below).

**Reconnecting: one schedule for the socket and the voice, never giving up.**
The voice used to be retried three times, back to back, and then left for dead:
on 2026-11-15 a Wi-Fi blip mid-talk used all three inside the outage, the
socket itself never dropped (so nothing restarted the voice), and Louie heard
nothing more while Claude still heard him. Now both channels use `race()`:
attempts start 250 ms, 500 ms, 1 s, then every 2 s apart (±20%), for as long
as the session lives. Attempts overlap rather than replace each other: each
runs until it connects or 10 s pass, and the first to connect wins. There is
no cap on attempts in flight: the timeout already bounds them (about 8 on this
schedule), and a cap of 3 held up new attempts for 10 s behind stuck ones on
the first Wi-Fi to cellular test. A connect is several sequential round trips (TCP+TLS+upgrade for
the socket; offer, answer, ICE and DTLS for the voice), so on a link with
round trips near a second, an attempt cut off at 2 s would never finish and the
channel would stay down on a network that could carry it. The voice counts as
down when it has no connection, its connection is `failed`, it has been
`disconnected` for 3 s, the relay says playback stalled (`voice_restart`), or
the browser reports a new network: a Wi-Fi to cellular switch left the old
connection saying `connected` for ~20 s with nothing getting through. A raced
attempt that fails (an answer that reached the SFU after it gave up: 410) is
logged quietly and dropped at once.
Its requests travel on the socket, so its race runs only while the socket is
open and starts again the moment it reopens. Each attempt has its own SFU
session (`vid`); once one plays, the relay closes the rest. The page answers
after at most 500 ms of ICE gathering (it was 2 s): the SFU is ICE-lite on a
public address and learns the page's from its checks. The page's status turns
amber while the voice reconnects, and red after 2 minutes, with the race still
running. Voice drops, connect times and how long the voice was down are
logged quietly (`net`).

**Speech survives a drop.** While Claude speaks, the page reports every 250 ms
how much it has played (`voice_heard`: real samples, not concealment, from the
receiver's stats, summed across connections). When playback falls 2 s behind
the relay's clock, the page reports its voice down, or the socket holding the
audio drops, the relay stops feeding the track, mutes the page and keeps the
line. When the voice plays again within 30 s, it resumes from the start of the
word that was playing, as a buffering media player does (a live call drops the
gap instead, but Claude's line is already generated); past 30 s, `speak`
returns `interrupted` with what was heard, since the conversation may have
moved on. A paused line reports `paused_s`. The 90 s guard on a line covers
only generation: it once cut off a line that 25 s of pauses had pushed past it. The same reports keep `done` honest:
a line whose page hasn't played it all is not done, where the relay's clock
alone used to call it done after a silent drop.

**One recorder run = one webm header = one transcriber stream** (a "segment").
A stream that resumes mid-container is not reliably decodable, so every
reconnect, on either side, starts a new segment unless the page resumes (above):
the relay tells the page to
`restart`, and the page answers with a fresh recorder. `startSegment` is
synchronous up to its first await, because the chunk carrying the header
arrives right behind the `seg` message. A transcriber that fails within 5s
three times running (a bad key) stops being restarted rather than looping.

**Device facts live in storage, not memory.** `ui`, `hidden_since` and
`disconnected_at` are in `meta`, and a fresh instance that finds a live session
logs "relay restarted": an object restart must not turn "gone three minutes"
into "fine". Locally, workerd restarted the object on every device disconnect,
which is how this surfaced.

**Bodies are buffered before forwarding to the object.** A streamed POST body
the object never reads is still being pumped after it responds, and workerd
then fails the *next* request.

**`watch` budget is 90s** because Cowork's bash tool kills at 120s by default
(configurable to 600s). The budget only caps silence; speech returns after the
`--interval` floor (10s), and a backlog returns at once. Claude's own notes are
logged but don't count as news. The cursor is written only after output is
printed, so a killed watch replays rather than skips.

**Free plan fits.** Per meeting hour: ~450 GB-s of 13,000/day, ~2,500 billed
requests of 100k/day (incoming WebSocket messages bill 20:1, and the gated
`follow` polls every 2 s), ~720 rows written. Archived audio is buffered to ~30s per row for the same reason.
