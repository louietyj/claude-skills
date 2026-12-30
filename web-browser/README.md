# web-browser

Fetches a page when `web_fetch` didn't — a thin JS-rendering fallback for claude.ai's code-execution sandbox, backed by [pinchtab](https://www.npmjs.com/package/pinchtab) driving a real headless Chrome.

```
SKILL.md    the skill Claude reads; when to reach for this over web_fetch
cloak/      pinned package.json + package-lock.json for the cloakbrowser install,
            and refresh.sh to re-pin it
setup.sh    the whole boot: installs pinchtab, finds/downloads Chrome, opens capability
            gates, starts the server, mints a session, smoke-tests it, and prints
            pinchtab's own instructions in full
pinchtab.sh the launcher behind every pinchtab command; setup.sh installs it
profile-keeper.mjs, profile-worker/
            behind pinchtab-profile: what holds a saved login, and the store it is kept in
```

## Browsers by name

Every browser has a name, and the name is the command: `pinchtab-home`,
`pinchtab-cloud-us`, or one made with `pinchtab new`. All are links to one launcher,
`pinchtab.sh`, which goes by the name it was called with.

**A name's egress never changes.** Until 2026-12-28 there was one `pinchtab-proxy` and one
`pinchtab-cloud`, each going wherever it was last pointed, so the same line could mean
Tor or Louie's home IP, or $0.20 or $5 a GB, depending on what another agent had run.
Flags on every call were considered too, but they decided *which* browser you got while
looking like options on one. So settings are chosen once, when a browser is named; there
is no command to change them, and `stop` doesn't free the name. Taking the same cookies
through another egress is what a saved login is for.

- **In this sandbox** (`-home`, `-tor`, and `new` without `--cloud`): a pinchtab server of
  its own, picked by config file (`PINCHTAB_CONFIG`). It used to be picked by address
  (`PINCHTAB_SERVER`), which the binary takes for someone else's server: `config set` and
  `server restart` then acted on plain `pinchtab`, closing everyone's tabs. Its directory,
  `/tmp/.pinchtab/<name>/`, holds its settings, config and state, and its config is built
  from plain pinchtab's at every start. Each has a fingerprint seed of its own, so a site
  can't tie two of them together by it.
- **Elsewhere** (`-cloud`, `-windows`, and a held `-profile`): picked by address, and the
  commands that act on local files are refused.
- **`PINCHTAB_NAME`** keeps shots apart, `PINCHTAB_COMMAND` is what hints tell the agent to
  type, and `PINCHTAB_ABOUT` is what a batch's last line adds for a name that doesn't say
  what it is.
- It needs fork build edge-51 or later. Before that, stopping any pinchtab server killed
  every pinchtab Chrome in the sandbox, and any process with `pinchtab-profile` in its
  command line.

`python test_launcher.py` checks all of this with a fake binary, in about 15 s.

`pinchtab-windows` drives Louie's real Chrome on one of his PCs, through the relay
of his gate ([louietyj/windows-gate](https://github.com/louietyj/windows-gate),
`relay/` and `pinchtab_windows.py`), where he approves each grant on the PC. Every
command names the PC (`--box <name>`), and the launcher keeps one grant per PC. It is
installed only when the zip carries `windows.json`: the
relay's host with its `/browser` prefix, and the relay's browser key. The gate's
README has the design, and why only pinchtab's HTTP API crosses the network.

`pinchtab-cloud` and `pinchtab-cloud-us` are [Browser Use](https://browser-use.com)
cloud browsers, for sites that ban the sandbox's datacenter IP whatever the
fingerprint: Yelp's DataDome answers it with `'t':'bv'` (banned visitor, no
captcha offered). Any command starts a browser when none is running
(`POST /api/v4/browsers`, 1440x900, its own captcha solver off so pinchtab's
HINTs stay the only ones) and runs a `pinchtab bridge --cdp-attach` to it, with a
config of its own: its own state dir,
`*.cdp.browser-use.com` allowed, and Browser Use's in-cluster proxy (`10.0.x.x`,
which every page comes back from) trusted by the SSRF guard.

`pinchtab new <name> --cloud --profile <profile>` starts the browser with that Browser
Use profile (`profileId`, looked up by name under `/api/v4/profiles`); a missing one is
an error, and only `pinchtab-cloud profile create <profile>` makes one, since a
profile is a login any later session can use.
Browser Use loads the profile's cookies and localStorage into the default context
and saves them back when the browser ends, by stop or timeout; the bridge drives
that context, so a login made through pinchtab persists. Two browsers can't
have one profile open at once, since each would overwrite the other's saves. `live` prints its `liveUrl`.

Its timeout is the one Browser Use enforces, 60 minutes from start
(`PINCHTAB_CLOUD_MINUTES`). Their API can't extend a browser, and an idle timer
in the sandbox would not survive it being suspended between turns, so agents
leave the browser running across turns rather than closing it after each one;
idling costs $0.02/hour. When the sandbox resumes with the bridge dead but the
browser within its hour, the next command re-attaches to it, tabs intact. `stop`
ends it early, which closing the CDP connection does not.

It needs fork build edge-1 or later (the fork now publishes an edge release on
every push to its `main`): earlier builds pinned a `wss://` host to its IP (failing TLS), ignored `HTTPS_PROXY` on
the websocket, and never blocked images, which at $5/GB is the cost. Installed
only when the zip carries `browser-use.key` (or `BROWSER_USE_API_KEY` is set).
Measured 2026-10-27: Yelp loads where the sandbox gets the ban; ~6 page loads with
images cost ~$0.10, `--block-images` cut a session to ~$0.03. Browser Use's own
agent CLI was compared too and came out level on open-ended tasks, so pinchtab
stays the interface and Browser Use only supplies the browser.

`setup.sh` is deliberately one call that leaves nothing to read afterwards — same shape as `session-init/`. Claude runs it and its next tool call is a real browser command; it never has to `cat` pinchtab's bundled SKILL.md itself or be told separately which of that file's instructions to disregard. The script prints the file and the corrections to it in the same output.

## Saved logins

`pinchtab-profile <name>` is a browser on Louie's home IP whose cookies and localStorage live in a Cloudflare Durable Object (`profile-worker/`), so any sandbox can pick up his logins with his PC off. The design answers one danger: a site that sees cookie 1 again after cookie 2 may decide the login was stolen. Louie wanted this on our own CloakBrowser rather than a Browser Use profile (2026-12-26), so the state is ours to look after.

- **`hold` is the only way in.** `profile-keeper.mjs` claims the profile, decrypts it, and starts the browser as its child; the other commands reach that browser through the keeper's socket. So there is nothing to forget, and with no keeper there are no cookies on the sandbox to misuse. It runs as Claude's tracked background command, which also keeps the VM awake; those are killed at 2 h, hence its own limit of 1 h 55.
- **Changes are saved as they happen.** The keeper reads the cookie jar over CDP every 200 ms and gets localStorage changes as events. Measured on a local store, a cookie is safe 20–150 ms after the site sends it, 210 ms at worst. That gap, when a VM dies inside it, is the one way an old cookie can still be sent. Holding each request until its cookies were saved would close it, but a site can time that, so the keeper only watches.
- **One holder.** The store gives a silent holder up after 5 minutes; a keeper that can't reach the store closes its browser after 2. Every claim has a new generation number, and older ones can't write. After a VM pause (seen as a gap between ticks) the keeper freezes the browser with SIGSTOP until the store confirms it still holds the profile.
- **The browser can't outlive the keeper**: it runs in a PID namespace with a parent-death signal, so `kill -9` on the keeper takes Chrome with it.
- **Chrome's own files are never reused.** They trail its memory by up to 30 s, so every hold starts from an empty directory and the store's copy. localStorage is put back through a stand-in page answered inside the browser, so restoring never touches the site.
- **Not kept:** IndexedDB, service workers, cache, open tabs.
- **The egress is saved with it** (`home` or `none`; a proxy URL means nothing in the next sandbox) and `hold --proxy` can change it for one hold. The keeper only learns it after decrypting the profile, so it asks the launcher (`pinchtab _proxy`) to start the proxy. If that fails the profile stays closed; it never falls back to another exit. The platform and seed stay the profile's own, so to a site it is the same computer on another network.

`profiles.json` (gitignored; cfs `/_devfiles/claude-skills/web-browser/`) holds the store's address, its token and the AES key. The Worker sees only ciphertext, part names included, except each profile's name, description and usual proxy, which `list-profiles.py` prints for `pinchtab-profile list` and for session-init. It needs no browser, so a session learns that a login may exist without the 150 MB download. Whoever holds the skill zip holds the logins.

```bash
python profile-worker/test_worker.py     # the store, under wrangler dev
python test_profile_keeper.py            # real browsers; run setup.sh in the sandbox first
cd profile-worker && npx wrangler deploy # with dot-claude's secrets/cloudflare.env loaded
```

## Setup

Nothing to configure ahead of time — `setup.sh` is self-contained and idempotent. Claude runs it once per conversation:

```bash
bash setup.sh
```

It installs pinchtab globally if missing, locates a system Chrome or pulls puppeteer's bundled build, relaxes pinchtab's security gates (clipboard, state export, file scheme, all domains — safe defaults for a disposable sandbox but not for a personal machine), starts the pinchtab server, and navigates to `example.com` once as an end-to-end check. Output is a numbered transcript with a status summary; stages are independent, so a failure in one is reported rather than aborting the rest.

## Cloak mode (default)

The browser runtime is [CloakBrowser](https://pinchtab.com/blog/pinchtab-0-14-0-cloakbrowser), the patched Chromium pinchtab 0.14.0 added support for: sites that reject a plain headless Chrome on fingerprint alone accept it. A cold boot took 40s on 2026-11-16 in a cloud Claude Code sandbox, and 24s of that was single-threaded bzip2 unpacking the 580MB tree. The tarball is now a `.tar.xz` made with `xz -T0`, so its 25 blocks unpack on every core. Streamed through tar as it downloads, a cold boot is **10–14s**, depending mostly on Backblaze's download speed (4–8s for the 150MB). A re-run that attaches to the running browser takes 1.2s.

It was briefly opt-in, when the same run cost 161s. That turned out to be npm, not the download; with the solve pinned, ~11s is a fair price for not being turned away, so it is the default again. `bash setup.sh --no-cloak` (or `HEADLESS_BROWSER_CLOAK=0`) forces plain Chrome.

The install runs `npm ci` against the lockfile in `cloak/`, not `npm install` off a bare `npm init`. That distinction was worth 215s: with no lockfile npm re-solves the 8-package tree from the registry on every run, and spent that long concluding "up to date, audited 9 packages" on a tree that was already complete — `npm ping` answers in 134ms, so it was resolution, not bandwidth. The single biggest term in that solve was `playwright-core`: an optional peer this skill never calls, whose packument is 18.4 MB across 5,653 versions. It is deliberately absent from the pin — `ensureBinary()` and `binaryInfo()` work without it, and dropping it takes the metadata npm must fetch from 19.7 MB to ~1.3 MB, which speeds up the unpinned fallback too.

Re-pin with `bash cloak/refresh.sh` (a few seconds; resolves without installing or downloading a browser). Monthly is plenty — a stale pin installs an older cloakbrowser and an older patched Chromium, which still works, and setup falls back to an unpinned install if the pin ever stops resolving. Drift costs time, never the feature.

Both downloads are timed (`SETUP_TIMEOUT`, default 300s) and leave npm's progress in the transcript; a silent multi-minute step is indistinguishable from a wedged one, and falling back beats waiting forever. `CLOAK_PLATFORM`, `CLOAK_TIMEZONE`, `CLOAK_LOCALE`, `CLOAK_SEED` and `CLOAK_WINDOW` override the presented fingerprint. The seed defaults to a random one per sandbox, kept across re-runs in it: the old fixed `42069` — the example value in pinchtab's docs — made every sandbox the same device on a different IP.

`browsers.default` is flipped to `cloak` only after the binary is confirmed on disk, so a failed install falls back to plain Chrome — reported in the summary — rather than leaving the config pointing at a runtime that isn't there. `--no-cloak` resets it for the same reason: a sandbox where cloak already succeeded must not silently keep using it.

## Window size and screenshots

Cloak draws a random window size per launch by default, up to 1920x1080. `setup.sh` pins it to 1440x900 instead (`browser.cloak.windowSize`, a fork-only key; `CLOAK_WINDOW` overrides), because the random pick broke coordinate clicks. claude.ai shrinks an image past ~1.15 megapixels before the model sees it, and the model then reads coordinates off the shrunken copy. In blind click trials on a 1920x1080 viewport, 7 of 13 clicks fell short, most at ~0.75x the target's true position on one or both axes: the shrink ratio for a 1.15MP cap. At 1366x768 all 7 trials were within 1.4px. 1440x900 gives a 1440x779 viewport (1.12MP) and is a common laptop size. Pinchtab itself is exact at every size: the screenshot matched the page to 0.5px.

pinchtab screenshots after every page-changing command (`nav`, `click`, `fill`, ...), saving the agent a separate screenshot call. Each shot also gets a small copy, `NNNN-<cmd>-small.jpg`, from the fork's `screenshot --max-pixels 1150000 --also-max-pixels 281000`: the full shot fitted under claude.ai's shrink threshold (the sandbox's 1440x779 fits whole) and a copy of ~0.28MP (exactly half size here). Viewing it costs ~370 image tokens against ~1,500 for the full frame, and it is still readable. That was the whole image-token gap to claude-in-chrome, which passes `scale: 0.5` to its own screenshots. SKILL.md steers agents to it by default and to the full one for fine print or exact clicks. The fork prints each file's scale to CSS pixels, from an `X-PinchTab-Viewport` header on the raw screenshot, and the binary keeps the last shot's two scales in `latest.scale`; agents click with `--x --y --unscale last-small` (or `last-full`, or a number) and it divides. That matters in Louie's Chrome, whose window size is his (1370x1214 came out at 0.81 and 0.42): working out 271/0.4249 in the head is how clicks land wrong. Shots go to `~/pinchtab-shots/NNNN-<cmd>.jpg` (`~/pinchtab-windows-shots`, `~/pinchtab-cloud-shots` for the other tiers; `PINCHTAB_SHOT_DIR` overrides). They used to be mirrored into claude.ai's `/mnt/user-data/outputs` as well, but since the chat/Cowork merge no surface shows that directory without a present_files, so the mirror is gone. Each shot is also copied to `latest.jpg` and `latest-small.jpg` in the shot directory. Knowing the path in advance, the agent can view the image in the same message as the command: Claude Code and Cowork run parallel tool calls in order, so the Bash call finishes before the image is read, and the round trip a view costs is gone. Both are deleted before each shot, so a failed shot reads as a missing file rather than the previous page. Before the shot it runs the fork's `pinchtab wait --dom-quiet`: 300ms with no DOM mutation, no scroll event and no visible spinner (a CSS spinner awaiting a fetch mutates nothing), and no finite CSS animation running, capped at 2s. Shots taken the moment a command returned caught spinners three times in one run. Scrolling counts because a wheel scroll eases for ~1s, in Chrome and in JS scrollers like Lenis, without a single mutation. Before it counted, an agent read `getBoundingClientRect()` mid-scroll and got wrong positions. Since pinchtab holds a command's output until its shot is taken, `scroll` now returns only once the page has stopped moving. Network idleness is no alternative, since analytics keep most sites busy. The wait and the shot add ~450ms per command on a quiet page; a bare pinchtab call is ~70ms. `PINCHTAB_AUTOSHOT=0` turns both off.

A single command prints nothing about its shot: the agent views `latest-small.jpg`. Each shot is logged to `/tmp/pinchtab-shots-unseen`, and `pinchtab shots` prints the last 10 and clears the log, for looking back at an earlier step of a batch; a batch prints the range of shots its steps took.

Every example in both SKILL.md files is an `execute-batch`, a single step included. Agents used to chain `cmd; cmd`, `&&` and `| tail -1 | cut -c1-90` because the docs taught one command per shell line about 60 times for every batch; with one grammar there is nothing else to imitate.

## Downloads

`download <url>` is a GET of a URL. Most real downloads aren't one: a PrimeFaces "Download Zip File" button POSTs a form and gets the zip back as an attachment (SERFF), a link is `href="#"` with an onclick, a page builds a blob and clicks an `<a download>`. Those went to Chrome's download manager, which under CDP silently drops them unless told otherwise, so the click came back `UNCONFIRMED` and nothing landed anywhere.

The fork now catches every download, however it started, with `Browser.setDownloadBehavior` (events on), sent again on every launch or attach since it can change on a live connection. A click that starts one prints `download started: <name>`; `wait --download [-o file]` waits for it to finish and saves it to `~/pinchtab-downloads/`. Getting the file back works on every tier:

- **`pinchtab`**: Chrome saves under a guid name in the instance's state dir, and the bridge reads it off the shared disk.
- **`pinchtab-cloud`**: the file lands on Browser Use's machine, always in `/downloads/` under its real name: Browser Use ignores the directory in `setDownloadBehavior`, and a second download with the same name replaces the first. The bridge reads it back over CDP: `DOM.setFileInputFiles` on a file input that never joins the page, made in an isolated world, then `File.slice()` 8 MB at a time. Browser Use lets `setFileInputFiles` read only from `/downloads`, which is what makes this work; the bridge checks the size still matches before copying, in case a same-named download replaced the file. Locally that moved 50 MB byte-exact in 1.8 s. `Network.loadNetworkResource` refuses `file://`, and a `file://` page can't `fetch` another one without a launch flag we don't control on attached browsers. Browser Use doesn't bill that traffic: pulling 10 MB back as 13.3 MB of base64 left `proxyUsedMb` where the in-page fetch had put it. Only the browser's own download bills.
- **`pinchtab-windows`**: the bridge runs on Louie's laptop, so it reads the file off his disk. Attached browsers default to `downloadBehavior: default`: Chrome keeps saving where and how it always does, and pinchtab only follows the events, which still carry the saved path. An earlier build used CDP's `allow` into `~/Downloads`, and `allow` takes over naming: while the bridge was attached, a download whose name existed silently overwrote the old file instead of becoming `name (1)`, and "ask where to save" was skipped. A headless browser pinchtab launches still needs `allowAndName` and a directory, since its default is to cancel downloads.

  Left at Chrome's default, a download pinchtab triggered opened Louie's "ask where to save" dialog, so nothing could finish unattended. While pinchtab is at work (each action or download wait, plus 20 s), the bridge switches to `allowAndName` into a staging folder of its own: no prompt, and guid names can't collide. When a staged download finishes, the bridge moves it into `~/Downloads` under its real name, taking `name (1).ext`, `name (2).ext` the way Chrome does when the name is taken (a hard link, so a name taken meanwhile is never overwritten). Then it switches back. A download Louie starts himself inside that window skips the prompt too, but still lands in `~/Downloads` and is renamed rather than overwritten.

`download <url>` goes the same way (2026-11-05). It used to pull the response body over CDP into the server's memory and hand it back as base64, so it refused anything over 20 MiB: a 30 MB election-results zip failed. Now it opens a throwaway tab, adds `Content-Disposition: attachment` to a response Chrome would otherwise display (`Fetch.continueResponse`; PDF, JSON and HTML all download), and the file is collected like any other download, by its guid. The download outlives the tab, so the tab closes once it begins. A URL download is never moved into Louie's `~/Downloads`, and its file is deleted once copied back. The old Go HTTP fallback is gone with it, so a `.gz` arrives as it came.

`download` and `wait --download` wait 30 s by default (`--timeout-ms`, at most 2 min), then leave the download running, print `wait --download <handle>` and exit 6, the way a Bash call moves to the background: a longer wait belongs in a monitor. `download --background` returns the handle at once, and `downloads` lists every download with its progress. 30 s rather than 10: most files finish in a few seconds either way, and an extra round trip to collect one that would have finished in 15 s costs more than the wait.

There is no size cap: `instanceDefaults.downloadFileMaxBytes` (default 0, none) cancels a bigger download and says so. Not done: handing back a presigned blob-store URL instead of downloading it, to save the cloud bill. It only works for URLs that carry their own authorisation (S3, GCS, Azure SAS) and must be decided before the request is sent, so it waits for a real need.

Finding this also turned up a double click: pinchtab followed every trusted click on a link with a JS `.click()`, on the theory that CDP mouse events don't follow links. They do (a coordinate click navigated by itself), so every link fired twice: two downloads, or two form POSTs from an `href="#"` link. The JS click is gone.

Pinchtab's overrides last only while it is connected: with the connection closed, Chrome went back to its own download handling, and file-picker interception is per page session and ends with it too. The bridge on Louie's laptop stays connected while the gate runs, grant or not, which is why the overwriting above showed up in his everyday downloads.

## Uploads

A page asks for a file through an `<input type="file">` (often hidden behind a button that calls `input.click()` to open the picker), `showOpenFilePicker()`, a drop zone reading `dataTransfer.files`, or a paste. `upload <file> -s <input>` stages the file on the bridge's disk and calls `DOM.setFileInputFiles`, so the page sees a real file the user picked.

- **File pickers**: each action intercepts file pickers (`Page.setInterceptFileChooserDialog`) while it runs, and only then, so no native dialog opens in Louie's Chrome and none of his own pickers are swallowed. A click that opens one prints `file picker opened (selectSingle)`, and `upload <file>` with no `-s` fills that input. `showOpenFilePicker` has no input behind it; the step says so, and pinchtab can't answer it yet.
- **`pinchtab-cloud`**: Browser Use refuses `setFileInputFiles` for any path outside its `/downloads` ("Files must exist in the downloads directory"). So the bridge builds the file in the page (bytes over CDP into an isolated world), has the page download it, which puts it in `/downloads` under the file's name, and hands the input that copy. The page still sees a real file, not a synthetic one, and a form submit carries it: httpbin received the bytes. Browser Use overwrites a same-named file, so the name survives, but an earlier upload of that name not yet submitted would send the new bytes.
- **Drop zones**: `upload <file> -s <zone> --drop` dispatches dragenter, dragover and drop carrying a `DataTransfer` of the files. These events are synthetic (`isTrusted` false); drop zones rarely check.

## Captcha solving

`setup.sh` installs pinchtab from [louietyj/pinchtab](https://github.com/louietyj/pinchtab) rather than upstream npm, replacing the managed binary the npm package fetched and leaving its bundled docs alone. Upstream ships the CapSolver solver as an unimplemented stub (`internal/autosolver/external/capsolver.go` returns `"not yet implemented"`), so a captcha page is detected, abandoned, and reported as an unexplained `solved:false`. The fork implements it and fixes three bugs found around it: detection matching vendor names as bare substrings anywhere in the document, sitekeys being unreachable on explicitly-rendered widgets, and `/solve` reporting `solved:true` on a challenge it never detected. `PINCHTAB_USE_FORK=0` stays on the npm build.

Most sites never need it. Cloudflare, DataDome and friends score each visitor and mostly challenge only a bad one; cloak's fingerprint scores fine, and SteamDB, g2.com and scrapingcourse's own "Cloudflare challenge" page all load with no challenge at all. What needs solving is a site that gates *every* visitor behind a real captcha regardless of reputation — archive.today and its mirrors are the ones worth caring about. Most public "captcha demo" pages are useless for testing: they use dummy sitekeys (`1x0000…`, `3x0000…`) that no solving service will process.

### Two providers

CapSolver dropped hCaptcha and FunCaptcha: `createTask` answers both with "We don't support this service". 2Captcha still solves both (hCaptcha is undocumented but works), so `setup.sh` loads `2captcha.key` beside `capsolver.key`. Each provider handles only the types it can solve, and CapSolver is tried first:

| Captcha | CapSolver | 2Captcha |
|---|---|---|
| reCAPTCHA v2/v3, Enterprise, invisible; Turnstile; MTCaptcha; GeeTest v4 | yes | fallback |
| AWS WAF | yes | no (its Amazon task returns a voucher that needs one more exchange) |
| hCaptcha, FunCaptcha | no | yes |
| Tencent, NetEase Yidun, Yandex SmartCaptcha, Prosopo, Lemin | no | yes |

2Captcha's solves are done by people: hCaptcha took 26–150s live. The fork gives 2Captcha 300s whatever `solverTimeoutSec` says, because 2Captcha settles every task by itself in about four minutes: an hCaptcha task still processing at 180s came back `ERROR_CAPTCHA_UNSOLVABLE` (refunded) at 202s, and a [write-up](https://dev.to/bshahin/captcha-solving-api-in-python-the-submit-and-poll-loop-and-what-capchanotready-and-the-key-4151) saw the same for reCAPTCHA. 2Captcha dropped hCaptcha from its docs in 2025 and it still works, so expect it to stop one day. Any solve that fails after it was paid for, including a poll that runs out of time (the task is still billed when it finishes), ends the run instead of buying another. The fork also stops re-solving a challenge that is already solved: the widget stays in the DOM, and with `triggerOnAction` every `fill` on the solved page used to buy and wait for a new token.

Not solvable, and refused before anything is spent:
- **GeeTest v3.** Its `challenge` is single-use, and the widget's own `get.php` has spent it before the page shows the puzzle.
- **DataDome and Cloudflare Challenge (`AntiCloudflareTask`).** Both need a proxy that shares the browser's IP.
- **AliExpress punish (baxia/NoCaptcha).** No provider has a task for it. From a residential IP with cloak it never appeared. If it does, `pinchtab drag <handle> --drag-x <width> --humanize` is the tool to try.

### Vision

Puzzles without a sitekey go through `pinchtab vision` (CapSolver Vision Engine): slider, rotate, image select, GIF text. Vision Engine validates nothing (three bytes of garbage came back as "angle 0" and were billed), so the fork checks every image first. It reads the images from Chrome's cache and never takes a slider from a screenshot. Live, it cleared nopecha.com's GeeTest v4 slide first time ("1.7 s, you beat 97% of users"). Its `rotate_2` model refused 2Captcha's rotate demo image, a plain rotated photo rather than the concentric type it expects, without charging.

The Vision models are each trained on a particular vendor's puzzle, and elsewhere they are unreliable:
- **Every module answers CapSolver's own reference images** in the expected shape: `ocr_gif` text, a `rotate_2` angle, and `shein` rects as `{x1,y1,x2,y2}`. `rotate_1` said 0° for a piece that visibly needs turning.
- **DingXiang's rotate and jigsaw demos** (`dingxiang-inc.com/business/captcha`) failed every Vision attempt. The jigsaw's `slider_1` distance pointed at nothing near the real gap: the puzzle has a decoy gap, and the answer left the piece almost where it started. Dragging the piece onto the gap by eye (mouse down, move, screenshot, up) passed, with "验证成功", so DingXiang's behaviour check accepts pinchtab's pointer. The wrong answers came from the engine.

### The 2Captcha-only vendors

Tencent and Yidun give their answer to a callback the site registers, so the fork hooks `new TencentCaptcha` and `initNECaptcha` at document start. The hook must be a Proxy: Yidun's loader reads static properties off `initNECaptcha`, and a plain wrapper function silently stopped its widget from rendering. Both vendors load their scripts on pages that never show a captcha, so only the rendered widget triggers a solve.

| Vendor | Page | Result |
|---|---|---|
| Yandex SmartCaptcha | `smartcaptcha.yandexcloud.net/demo` | token accepted server-side ("Hello, user!"; a bogus token gets "Captcha validation failed") |
| Tencent | `cloud.tencent.com/product/captcha`, then "立即体验" | ticket in 17s, delivered to the site's callback; no server check available |
| NetEase Yidun | `dun.163.com/trial/jigsaw`, scrolled to the widget | token in 44s, in `NECaptchaValidate`; no server check available |
| Prosopo | `demo.prosopo.io` | token in `procaptcha-response`; the demo posts to `localhost:9228`, so it verifies nothing |
| Lemin | `2captcha.com/demo/lemin` | 2Captcha's workers returned unsolvable; the demo passes even with no solve, so it proves nothing |

None of this is shared anywhere. `puppeteer-extra-plugin-recaptcha` covers only reCAPTCHA and hCaptcha, and CapSolver's SDK covers reCAPTCHA and Turnstile. 2Captcha's own extension (`rucaptcha/2captcha-solver`, MIT) is the broadest reference for where each vendor keeps its parameters and how it takes its answer: start there when adding a vendor.

### AliExpress's slider

From claude.ai's sandbox, AliExpress item pages redirect to `/_____tmd_____/punish`: Alibaba's slide-to-end NoCaptcha. Its config names a cloud-IP blocklist (`cloud_ip_bl`), so the IP is what triggers it; search pages never do. No solving service covers it. 2Captcha's `AlibabaTask` is for Aliyun Captcha 2.0, a different product.

The server scores the drag itself, and a drag can pass from the flagged IP. The old drag, which appeared on the handle and pressed at once, passed 1 of 4. After porting ghost-cursor's path, so the pointer travels onto the handle first, it passed 3 of 5. The fork's `nocaptcha` solver does this on `nav`: it waits for the slider to mount, drags past the end of the track, and judges by whether the URL leaves `_____tmd_____`. It drags once. Every pass so far came on the first drag, and about a dozen drags retried within seconds of a refusal all failed, while the next item a minute later passed. So a refused drag asks for a pause (`autosolver.RetryLater`), and pinchtab retries once by itself a minute later. Until then the HINT says the challenge is still pinchtab's, and the agent waits. Only after that retry fails does the HINT hand the slider to the agent. A spent slider with no handle ("Oops... Please refresh") is reloaded from the item URL. Retrying had another cost: in a real session, two `nav`s spent about 12 refused drags in under a minute.

A pass sets an `x5sec` cookie, but the slider returns after 15-20 item pages anyway, sometimes after an in-page reCAPTCHA modal. The no-slider "Sorry, there was a problem accessing the page" is a hard block, and the solver reports it without dragging. No solver passes it, but in a real session `pinchtab server restart`, a setup.sh re-run and a new `nav` loaded the item page again, so the HINT suggests that once before giving up. It isn't known yet which part cleared it: the restart (a new browser process drops session-only cookies and in-memory state), the time it took, or a new egress IP between claude.ai turns. To find out, note `curl -s https://api.ipify.org` and the time before and after the restart. AliExpress also punishes a page's data API (item data, recommendations) instead of the page. The same punish page then appears in an iframe over the item, and on its reCAPTCHA step the widget is two frames down: reCAPTCHA Enterprise, with an action computed at runtime, that takes its token only through the frame's own `__recaptchaValidateCB__`. The fork reads the sitekey and action off Google's anchor frame inside it, solves it as a v2 Enterprise task, calls that callback, and counts the solve only once the iframe leaves. That path is proven against a local copy of the captured frames, not yet on AliExpress itself. The run notes are in the user's Dropbox, under `Apps/louietyj-claude-ai/files/browser-automation/aliexpress-punish/`.

### reCAPTCHA v3

v3 is not solved on `nav`. It shows no challenge: Google scores the browser when the page calls `grecaptcha.execute`, and the site's server compares that score with a threshold of its own. A bought token only replaces the browser's, and Google [adapts scores to each site's traffic](https://developers.google.com/recaptcha/docs/v3), so a solver's advertised score does not carry over. On aeroflowsleep.com's login, cloak's own token passed every time, from a home IP and from claude.ai's. CapSolver's standard token and 2Captcha's `minScore` 0.9 were refused every time, and M1 (CapSolver's high-score tier) passed 1 time in 5. The site checks the token in a request of its own before the password is sent, which is how each token was tried without spending a login attempt.

So `nav` names a v3 page in its HINT and leaves it alone, once per page. `pinchtab solve` (`POST /solve`) buys a token (CapSolver M1, then 2Captcha at 0.9) and makes `execute` return it. That is for after a site has refused the browser's own. The semantic stage is skipped on v3 pages: there is nothing to click.

### Captchas in child frames

A widget whose page is an iframe (a payment or signup form embedded from another site) is invisible to the top document. The fork lists the tab's frames, and a vendor frame (reCAPTCHA anchor, hCaptcha checkbox, Turnstile) whose parent is not the top document marks that parent as the widget's page. The providers then read, solve and deliver inside it.

A frame from another site runs in its own process, as a separate CDP target that the page's frame tree does not list. Chrome also leaves its `parentId` empty; `parentFrameId` is what ties it to the tab. Pinchtab reaches it by attaching, with one trap: chromedp closes the target it attached to on cancel, and closing an iframe target closes the whole tab, so the target ID is cleared before cancelling. Verified with a reCAPTCHA in a `127.0.0.1` form framed by a `localhost` page: solved on `nav`, and the form's own callback fired.

### Vision on its own

GeeTest v3's slide has no token route: the widget spends its one-time challenge before a task could use it. The fork keeps a table of puzzles it hands to CapSolver Vision by itself (marker, opener, piece, background, handle, passed check); a matching page skips the token solvers, whose semantic stage otherwise clicked around the page (on 2Captcha's demo it opened the site's "Captcha solver" menu over the widget). GeeTest v3 draws its piece into a transparent canvas the size of the whole puzzle, which Vision answered with no distance until the piece was cropped to its opaque pixels. On 2captcha.com/demo/geetest: solved after an ordinary click in 8 s, and the demo's server check passed. Adding a puzzle is one row, found by solving it once with `pinchtab vision`.

### What counts as a challenge

Detection used to take words for widgets. Wikipedia's CAPTCHA articles read as challenges. Any page with a `<noscript>` "Please enable JavaScript", or a script that reads `navigator.webdriver`, read as a JavaScript block, and the `jschallenge` solver then clicked its submit buttons: that cost ~50 s on Roblox's login page. Now a vendor counts only when its widget is in real markup (a `class`, or a script or frame `src`); the generic phrases need a block-page title; and a bare "captcha" needs a page with little visible text. Visible text, not HTML size: AliExpress's punish page is 114 KB of script.

A vendor's script on the page isn't a challenge either. Cloudflare's bot management puts `/cdn-cgi/challenge-platform/scripts/jsd/main.js` on every page of a zone (only the `/h/` subtree runs an interstitial), and Epic Games Store loads hCaptcha's `api.js` everywhere without rendering a widget. Both read as challenges, the first since the upstream merge in capsolver.34, so the fork tests detection against real pages too: `internal/autosolver/testdata/ordinary/` holds 14 unchallenged pages behind Cloudflare, DataDome, Akamai, PerimeterX and hCaptcha, as cloak rendered them.

When no solver can handle a captcha page, pinchtab's semantic fallback clicks the element that best matches "captcha checkbox verify button", scored against every button and link on the page. On 2Captcha's demo that was the site's "Captcha solver" menu. Its clicks are now confined to elements inside something marked as a challenge, or to pages that are only the challenge, and never land in navigation, headers, footers or menus.

Pinchtab's worker stealth attaches to page workers the way that closes a tab for frames, but Chrome refuses to close a worker target ("doesn't support closing"), so workers survive it: checked with a worker still answering 10 s later.

### More verified targets

| Captcha | Page | Result |
|---|---|---|
| Turnstile, managed, real sitekey | `solvegate.io/demo/managed` | CapSolver solved it in 3.4s; the page's "Verify this token" returned Cloudflare siteverify "Token accepted" |
| Slider / rotate (DingXiang) | `dingxiang-inc.com/business/captcha` | see above |

FunCaptcha is still unproven. 2Captcha returns unsolvable for `demo.arkoselabs.com` with or without `userAgent` and `funcaptchaApiJSSubdomain`. capzy.ai's "live widget" demos render nothing. The real Arkose pages (GitHub, Roblox and Microsoft signup) sit behind account creation.

### Test targets with real sitekeys

Each page below runs a real, server-checked challenge. Submit the page's own form after the solve to see the verdict:

| Captcha | Page |
|---|---|
| reCAPTCHA v2, invisible, v2 Enterprise, v3, v3 Enterprise | `2captcha.com/demo/recaptcha-*` (CapSolver refuses 2Captcha's own sitekeys, so these exercise the fallback) |
| reCAPTCHA via CapSolver | `www.google.com/recaptcha/api2/demo` |
| hCaptcha | `accounts.hcaptcha.com/demo` |
| MTCaptcha, GeeTest v4 | `2captcha.com/demo/mtcaptcha`, `2captcha.com/demo/geetest-v4` |
| GeeTest v4 slide (Vision) | `nopecha.com/captcha/geetest?nocache#slide`, after switching auto-solve triggers off |
| AWS WAF | `hiring.amazon.ca/application/api/candidate-application/update-application` |
| FunCaptcha | `demo.arkoselabs.com/?key=DF9C4D87-CB7B-4062-9FEB-BADB6ADA61E6` (2Captcha's workers returned unsolvable twice) |

Cloudflare's current *managed* challenge ("Just a moment…", `cType: 'managed'`) is different, and egov.uscis.gov shows it to every visitor. Cloak passes it unaided in a few seconds, which pinchtab logs as solver `cleared`. CapSolver cannot clear it: the widget sits in a closed shadow root with no readable sitekey, and Cloudflare issues `cf_clearance` to the browser that ran the check — CapSolver only offers that as a proxied `AntiCloudflareTask`.

## Debugging

Reproduce in the local sandbox ([`../dev/sandbox.sh`](../dev/sandbox.sh), see the repo README) rather than on Windows. To test a fork change, build it for linux into the work directory and point setup at it:

```bash
(cd ~/pinchtab && GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -o ~/claude-skills/dev/work/pinchtab-linux-amd64 ./cmd/pinchtab)
dev/sandbox.sh sh 'PINCHTAB_FORK_BIN_URL=file:///work/pinchtab-linux-amd64 bash /mnt/skills/user/web-browser/setup.sh'
```

The solver's log lines (`autosolver_start`, `autosolver_attempt`, `autosolver_failure`, …) are not in `/root/.pinchtab/server.log`; they belong to the browser instance. `pinchtab config get server.token` prints a redacted value, so read the token from the file:

```bash
T=$(node -p 'require("/root/.pinchtab/config.json").server.token')
for id in $(curl -s -H "Authorization: Bearer $T" localhost:9867/instances | grep -oE 'inst_[a-z0-9]+' | sort -u); do
  curl -s -H "Authorization: Bearer $T" localhost:9867/instances/$id/logs
done | grep autosolver
```

`pinchtab cookies clear` drops a `cf_clearance` from an earlier pass, which otherwise makes a rerun load the page without a challenge.

### Fixtures

[`../dev/fixtures/`](../dev/fixtures/) holds mocks for the solver paths that no public demo exercises. Copy them into `dev/work/` (the sandbox's `/work`) and serve them from there:

| File | What it stands for |
|---|---|
| `punishsrv.py` | AliExpress's punish overlay, on :8766 (`python3 punishsrv.py`). `/item/<n>.html` puts the punish iframe over an item page, with a reCAPTCHA Enterprise anchor and the `__recaptchaValidateCB__` callback inside. `/item/4.html` chains to a second challenge on `/item/5.html`, and `/item/late.html` adds the iframe 1 s after load. `/item/9.html` redirects to a punish page whose slider refuses every drag, which exercises the scheduled retry and the "given up" state. That takes ~2 minutes, and no provider is involved. One CapSolver solve (~$0.001) per challenge; the token is real, and only the mock checks it. |
| `xsite.html`, `xsite-inner.html` | A reCAPTCHA in a form framed from another site (`localhost` framing `127.0.0.1`), on :8765 (`python3 -m http.server 8765`). Uses Google's test sitekey, which CapSolver has solved without charging. The form's callback posts `ok:<token length>` to the top page's `window.__ok`. |
| `worker.html` | A page worker that answers pings, to check a worker survives. |
| `interstitial.html` | A bare "Continue" challenge page, where the semantic fallback may click. |
| `mouselog.html` | Logs every mouse event with its time and `isTrusted`, to inspect humanized paths. |
| `settle.html` | "load" shows a CSS spinner for 1 s before its content; "churn" changes the DOM every 100 ms. `click '#load' --text` must print `Loaded 42`, and `wait --dom-quiet` after churn must give up at ~2 s. |
| `smoothscroll.html` | A Lenis-style JS scroller that eases `scrollTo` over 1 s; `?native` leaves the wheel to Chrome, which eases too, and `?css` slides `#target` over a 1 s transition on the first scroll. After `scroll 800`, `scrollY` must read 800 and, with `?css`, `#target`'s left must be 500. |
| `slowclick.html` | A toggle whose `mousedown` blocks for 600 ms, like a heavy page on one vCPU. `window.clicks` counts the clicks that landed: each `pinchtab click` must add exactly one. |
| `bal.sh`, `logs.sh` | Both providers' balances, and the autosolver's log lines. |
| `inner_eval.py` | Runs JS inside a cross-site frame over raw CDP (port 9869), independent of pinchtab. |

Restart a mock server by PID, never with `pkill -f <pattern>`: the pattern matches your own shell's command line, which then kills that shell.

### Testing on AliExpress

AliExpress only challenges claude.ai's egress IPs. The local sandbox gets no slider, just a plain block page. So the real test is a claude.ai run: a prompt that runs `setup.sh` on a wiped profile, browses ~100 item pages at one per ~15 s, and logs `nav --json` per page. The runs so far, each with the prompt's findings, are in the user's Dropbox, at `Apps/louietyj-claude-ai/files/browser-automation/aliexpress-punish/results-capsolverNN.md`. The latest one's closing section says what the fork should change next.

### CDP traps

- Closing an `iframe` target closes the whole tab. chromedp closes a target it attached to when its context is cancelled, so the fork clears `Target.TargetID` before cancelling a context attached to a frame.
- Chrome leaves `parentId` empty on `iframe` targets; `parentFrameId` is what ties a cross-site frame to its tab.
- A page's `Page.getFrameTree` lists only the frames in its own process. Cross-site frames appear only in the target list.
- Closing a worker target is refused ("doesn't support closing"), so the same cancel is harmless there.

`autoSolver.solverTimeoutSec` is set to 150, not the 30s default. A reCAPTCHA image challenge routinely runs past 60s, and the default kills the poll *after* CapSolver has already been paid for the solve.

## Package for claude.ai

`python package.py` writes `web-browser.zip`; upload it under Settings → Capabilities → Skills. It ships an explicit member list rather than globbing the directory, so scratch files and the README never reach the sandbox, and it refuses to build against a `capsolver.key` still holding the placeholder — that combination installs cleanly and then fails every captcha. `--no-key` builds a keyless zip deliberately.

There is now a credentials file:

- **`capsolver.key` ships in the zip in plaintext**, exactly as `durable-filesystem/credentials.json` does. The uploaded skill is a credential — anyone holding it can spend the CapSolver balance. Don't commit it, don't share the zip.
- The solver keys live in the repo's `keys/`, shared with `archive-today/`, and each zip carries its own copy. Copy `keys/capsolver.key.example` to `keys/capsolver.key` and put the real key in it, or set `CAPSOLVER_API_KEY` in the environment instead. Without either, the solver is simply absent and everything else works unchanged.
- `keys/2captcha.key` (or `TWOCAPTCHA_API_KEY`) is optional and handled the same way. `package.py` ships it when it is present and checks that it looks like a key (32 hex characters). Without it, hCaptcha and FunCaptcha go unsolved. `keys/nonecap.key` (or `NONECAP_API_KEY`) is optional too.

## Sessions, screenshots and batches: in the fork

These used to be a shell shim that setup.sh wrote over the `pinchtab` binary. They now live in the fork's Go binary (`cmd/pinchtab/supervise.go`), switched on by `cli.json` beside the config (`{"autoshot": true, "stickySession": true}`), which setup.sh writes. `pinchtab docs` prints the fork's own SKILL.md, which is what setup.sh shows, so docs and binary can't drift apart.

- **Sessions survive across bash calls**, since a multi-step flow runs as separate tool calls with no shared shell state. On first use the binary creates an agent session (unscoped: a session-scoped `session create` gets `403`) and keeps it in the CLI state dir (`~/.local/state/pinchtab/session[-<agent>]`); a `bad_session` reply recreates it and retries once. A session a caller exports by hand is adopted, so the next call, with no export, lands on the same tab.
- **A browser command runs as a child of the binary**, so it can screenshot after the command however it exits (most failures `os.Exit`). Paths go by the browser's name (`PINCHTAB_NAME`).
- **`execute-batch`** runs each line the same way, stops at the first failure, and prints one status line per step. `--unscale last-*` inside a batch means the shot that was newest when the batch began.
- **`pinchtab` runs the Go binary, not npm's `bin/pinchtab`.** That Node launcher exits 0 whatever the binary returned. The link to our launcher is made last, unconditionally, because `npm install -g` recreates the launcher's symlink.

### Parallel agents

Subagents browsing at the same time share the sandbox. `PINCHTAB_AGENT=<name>` gives an agent its own session, shot directory (`pinchtab-shots/<name>/`, with its own `latest` files), shot counter and `shots` ledger. Bash state doesn't persist between tool calls, so the agent sets it at the start of every one.

No script can set a variable in another agent's later shells, which start fresh from the same profile, so the name has to come with every call; pinchtab can't tell callers apart otherwise. Once a setup has passed its test nav (`/tmp/.web-browser-ready`), any later run attaches rather than setting up: it only mints that agent's session and test-navs in its tab. A full run would restart the server and close every other agent's tab. So agents can be spawned in any order, before or after the main agent first browses. Runs are serialized by `flock -o` (the script re-execs itself under it), so simultaneous first runs take turns and the second attaches. `-o` matters: with a plain `flock`, the server daemon inherits the lock fd and holds the lock forever. A run whose attach test nav fails falls through to the full setup, and `--cloak`/`--no-cloak` always do the full one.

`setup.sh --subagent <name>` runs as that agent, and prints the whole briefing, so the spawning agent's prompt is a fixed paragraph (in SKILL.md) instead of a paraphrase: pinchtab's docs, this skill's SKILL.md from "Then" on (minus the section for spawners), and a closing block with the prefix and the agent's `latest` path.

## Notes

- SKILL.md says to leave the server running. In a disposable sandbox, stopping it saves nothing, costs a tool call, and makes any follow-up re-run setup.
