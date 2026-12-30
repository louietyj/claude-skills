---
name: web-browser
description: "Fetches a page when web_fetch didn't -- through a browser that ordinary bot detection does not turn away. One script, ~10s, no second step. Use it whenever web_fetch returned nothing, a consent/paywall/'enable JavaScript' stub, or less than the page should hold: a thin result is the trigger, not just an error, and a fetch that silently drops JS-rendered content looks exactly like a successful one, so check what came back against the search snippet that led you there. Go straight here, skipping web_fetch, for SPAs, dashboards, JS-rendered tables, infinite scroll, and anything interactive -- 'show more', flows, forms, pagination. If you are about to call a page inaccessible, or answer from snippets instead of the page, stop and run this: you wanted to read that page for a reason and the reason has not gone away. It is cheap; do not talk yourself out of it. Also logs in to the user's accounts, or drives Louie's own logged-in Chrome (pinchtab-windows) once he approves, for a tab he hands over."
---

# Web Browser (pinchtab)

Setup is one script, and there are no other files to read. Run it first; the
rest of this file is how to use the browser it leaves you:

```bash
bash "${CLAUDE_SKILL_DIR}/setup.sh"
```

**DO NOT head/tail/grep this command's output.** It prints instructions into
your context; truncating it silently costs you them.

Run it, then use the browser. It installs pinchtab, sets up the browser, opens
the capability gates, starts the server, proves the chain works with a test
nav -- and prints pinchtab's own instructions in full, written for this setup.
Nothing to `cat` afterwards and no other skill to load. Idempotent -- re-run it
rather than debugging whether it ran.

Its output is a transcript of work already done. Do not re-run the commands it
shows, do not re-read what it prints, and never create or export
`PINCHTAB_SESSION`: pinchtab keeps one session per agent across bash calls.

## Then

```bash
pinchtab execute-batch <<'EOF'
nav <url>
EOF
```

and view `latest-small.jpg` in the same message. Every browser step is a line
of a batch, as pinchtab's instructions describe.

## Which browser

Every browser has a name, and the name is the command. A name always means the
same browser, reaching the internet the same way, for the life of the sandbox.
The last two, which act as Louie, also take the profile or PC as part of the name:

| Command | Browser | First |
|---|---|---|
| `pinchtab` | this sandbox's own | |
| `pinchtab-home` | in this sandbox, through Louie's home IP | |
| `pinchtab-tor` | in this sandbox, through Tor | |
| `pinchtab-cloud` | a Browser Use cloud browser, on its datacenter IP | |
| `pinchtab-cloud-us` | the same on a US residential IP | |
| `pinchtab-profile <profile>` | in this sandbox, logged in to some of Louie's accounts | `hold` |
| `pinchtab-windows --box <pc>` | Louie's real Chrome on one of his PCs | `grant` |

```bash
pinchtab-home execute-batch <<'EOF'
nav <url>
EOF
```

- They all take the same commands, except that `config` is only for browsers in
  this sandbox without a saved login. Any command starts its browser if it isn't
  running; only the last two need a step first (below).
- Each has its own tabs, cookies and screenshots, in `~/<command>-shots/` (a
  profile's in `~/pinchtab-profile-<profile>-shots/`). Several can run at once.
  Every batch ends by naming the browser it ran in.
- Anything else you name yourself, once:
  `pinchtab new uk --cloud --proxy gb`, then `pinchtab-uk execute-batch`. `new`
  takes `--proxy` (a proxy URL; with `--cloud`, a country or `home`), `--cloud`
  and, with it, `--profile`. Each batch then prints what the name stands for.
- A name can't be changed, even after `stop`: making it again with other settings
  is an error, so pick another. With the same settings, `new` says it already
  exists and is shared.
- If a browser has ended, the next command brings it back with the same settings
  and says so, with no page loaded.
- `pinchtab list` shows every name, what it stands for and whether it is running.
- `restart` and `stop` act only on the browser you name. The last two have
  `release` instead.

**A page that needs Louie's login**: `pinchtab-windows`, or `pinchtab-profile`.
These have their own sections below; neither is a fallback for blocked sites.

**Everything else, cheapest first.** Move down only when the step above came
back blocked:

1. **`pinchtab`**: free. The default.
2. **`pinchtab-home`**: free. Louie's home IP, for a site that bans this
   sandbox's datacenter IP. Skip it when the site shouldn't see his home IP.
3. **`pinchtab-cloud`**: cheap ($0.20/GB). A Browser Use cloud browser on its
   own datacenter IP, for a site blocked only from this sandbox, or a browser
   that must outlive it.
4. **`pinchtab-cloud-us`**: EXPENSIVE ($5/GB). The same on a US residential IP.
   Last resort, when 1-3 failed.

**Images: your call.** `nav --block-images` skips them; `nav --block-media`
also skips audio and video, streamed video included, which is where most of a
heavy page's bytes go (a streaming player pulls tens of MB in seconds). Images
make screenshots readable and image captchas (sliders, tile pickers) need them;
skipping them saves traffic and load time. Under `--block-media` video players
show an error instead. A rule of thumb, by what traffic costs where:

- `pinchtab`, `pinchtab-windows`: leave images on. Traffic is free.
- `pinchtab-home`: leave images on unless the page is heavy. It runs at Louie's
  home upload, about 30 Mbps.
- `pinchtab-cloud`, `pinchtab-cloud-us`: `--block-media` unless you need images or video. Traffic
  is billed, and a page with images runs to several MB.

The tab outlives the bash call: its page, DOM state and typed form values
persist, so you never replay earlier steps. If the session goes stale pinchtab
makes a new one, but that is a fresh tab with no page loaded, so `nav` again
after `no_current_tab`.

## Subagents for involved navigation

If you have a subagent tool, hand the navigation to a subagent. This is the
default, not an option -- above all when you are Opus. A single page fetch you
can run yourself; clicking through a site -- shop search results, filters,
product listings, booking or checkout flows -- is where an agent burns 30 tool
calls and fills its context with screenshots and snaps. Delegated, only the
findings come back, and you keep the last mile.

Pick the model by whether a failure would be loud or silent:

- **Haiku at xhigh effort** (`model: "haiku"`, `effort: "xhigh"`) when you can
  check "done" from what it returns: a page state it reached, saved page text
  or screenshots, or the browser handed back. If it falls short, you can see.
- **Sonnet** (`model: "sonnet"`) when the result is a judgment or a claim to
  have covered everything -- cheapest, all of them, the official one -- or
  the flow is long and full of form state, or it submits or buys anything.
  There, an agent that gave up early returns a partial answer that looks
  complete.

Where you can, rewrite the brief so the task fits Haiku: "find the cheapest
SFO-ANC flight in November" invites a silently partial answer; "load the
results for these four dates and save each page's text" is checkable, and the
comparison stays with you. Name the stopping point as a page state, not a goal.

Never spawn Haiku without `effort`: at its default, medium, it gives up at the
first failed click and drops rules from long instructions. If it comes back
blocked or partial, give the task to Sonnet along with what Haiku tried
rather than retrying Haiku.

The most common case: "Find xyz's official booking site, go through its
booking flow, and stop at the pricing page." Picking the official site is a
judgment and the flow is full of form state, so it goes to Sonnet. The pricing
page is the part you care about, so it comes back to you for the last mile.

Spawn them whenever the need shows up, before or after you have browsed
yourself. Give each a name no other subagent in this conversation has had
(letters, digits, `-`, `_`), and start its prompt with this, verbatim apart
from the name:

```
Before anything else, run this and read ALL of its output -- do not head,
tail or grep it. It sets up your own tab in a shared browser and teaches
you how to drive it, including a prefix you must put on every Bash call:

bash "${CLAUDE_SKILL_DIR}/setup.sh" --subagent <name>

Report what you saw on the page, not only what `text` said.
If the result is more than a few lines of data, don't copy it into your
reply: write it to a file (on the page with the answer, the batch step
`text > /tmp/<name>-result.txt`; screenshots are fine too) and return the
paths with a short summary.
```

If it should use another browser, say so in the prompt, since setup's examples all
say `pinchtab`: "use `pinchtab-home` for every command".

Then one clear navigation task, and which of these to come back with:

1. **The answer**, when it's simple (a price, a yes/no, whether it's in stock).
2. **Files**: `text`, `snap` or screenshots of the right page(s), as paths
   plus a short summary.
3. **The browser**: navigate to the right page and stop. You drive its tab
   for the last bit by starting your own Bash calls with
   `export PINCHTAB_AGENT=<its name>;`.

The script attaches it to the running browser with a tab, screenshot
directory and `latest` paths of its own, and prints both pinchtab's
instructions and this file. Don't restate any of it in the prompt.

Read the files it returns. Navigating to the answer is most of the cost and
stays in the subagent; a large result re-emitted in its reply only adds to it.

Need more afterwards? Send the same subagent a continuation task (SendMessage
in Claude Code) rather than browsing yourself or spawning a fresh one: it
still has its tab, its page state and what it learned about the site. Take
over directly only for short, precise finishing work (option 3).

## The browser

The runtime is
[CloakBrowser](https://pinchtab.com/blog/pinchtab-0-14-0-cloakbrowser), a
patched Chromium that sites do not reject on fingerprint the way they reject a
plain headless Chrome, and it is why a nav that would have hit a block page
does not. Its download, once per sandbox, is most of setup's ~10s. Do not go
looking for a faster mode.

If the download fails, setup falls back to the sandbox's own Chrome, says so
in the summary, and everything else still works -- so a nav that comes back
blocked is worth checking against that summary line before you conclude the
site is unreadable.

Its timezone is the exit IP's, looked up at setup, or when a browser with another
way out starts. `CLOAK_PLATFORM`, `CLOAK_TIMEZONE`, `CLOAK_LOCALE` and
`CLOAK_SEED` on `setup.sh` override the fingerprint; `--no-cloak` forces plain
Chrome.

The window is a fixed 1440x900: a 1440x779 viewport, or 1440x813 through
Louie's home IP, whose shots are shrunk by 1% (`--unscale` allows for it). Do not
enlarge it with `pinchtab set viewport`: past ~1.15 megapixels screenshots are
shrunk before you see them, and coordinates read off them land short of the
target. (Louie's Chrome is whatever size he left it; its shots are shrunk to fit
instead, and never resize or set the viewport of his browser.)

## Louie's Chrome (pinchtab-windows)

`pinchtab-windows` drives Louie's real Chrome on one of his PCs (usually his
laptop, `louietyj-pc`): his logins, his tabs, a browser he is watching. Use it when a page
needs his login, when `pinchtab` lands on a login wall for a site he uses, or
when he asks you to work in his browser or in a tab he has open. Everything
else stays off it.

**There is no default PC.** Every command takes `--box <name>`, first; with one
grant held, the shim uses that PC. `pinchtab-windows boxes` lists the PCs that
offer Chrome. If it isn't clear which PC he means, ask him.

**1. Ask for a grant.** Every use needs one, approved by Louie on that PC.
Every agent in this sandbox shares it: a subagent whose setup says a grant is
held never asks or releases, and `grant` with a live one already held just
says so.

```bash
pinchtab-windows --box louietyj-pc grant "read my Chase statements for September"   # prints a 4-character code
```

Write the code in chat, as the command says, BEFORE the next call -- he checks
it against the dialog: "Approve code K7QX on louietyj-pc (OK, then Allow in
Chrome if it asks)". Then:

```bash
pinchtab-windows --box louietyj-pc grant --wait    # up to 4 minutes
```

Denied, or left unanswered: stop and say so; don't ask again unless he tells
you to. "Could not attach to Chrome" or "offline": tell him what it said, and
go on without his browser.

**2. Work in your own tab.** Your first step is `nav <url> --new-tab`; later
steps follow that tab. A bare `nav` without `--new-tab` drives the tab HE is
looking at. When he points you at one of his ("this tab", "the tab I'm on"),
take it:

```bash
pinchtab-windows --box louietyj-pc active-tab            # his tabs, the one he's focused first
pinchtab-windows --box louietyj-pc execute-batch <<'EOF'
snap --tab <id>
EOF
```

and pass `--tab <id>` on every step for his tab.

He may be watching. Your tab works in the background and never takes his
active tab, so several agents can share his window at once. Never
close or navigate a tab of his he didn't hand you, and close your own when
done (`pinchtab-windows tab close <id>`). Confirm before anything that acts as
him: paying, sending, deleting, changing settings. Go at a person's pace, as
under "Logged-in accounts". A file a page downloads lands in his own Downloads
folder; `wait --download` also copies it to you.

**3. Keep it for the whole conversation.** Finishing your task is not the end:
run `pinchtab-windows release` only once he has clearly wrapped up, and keep it
if there's any chance he wants more. Releasing early costs him another
approval; holding it costs nothing, since it lapses after 30 idle minutes and
he can revoke it in one click. Once it lapses, a command says so and you ask
again with a new `grant`.

Screenshots work as for `pinchtab`, in their own directory (setup.sh names the
`latest` paths). His window can be any size, so take every coordinate through
`--unscale`. Subagents share the grant; give each a `PINCHTAB_AGENT` as usual
and it gets its own tab here too.

## Cloud browser (pinchtab-cloud, pinchtab-cloud-us)

This sandbox browses from a datacenter IP, and some sites ban those outright
whatever the fingerprint: Yelp (DataDome) and anything behind Akamai's "Access
Denied". `pinchtab-cloud` is a Browser Use cloud browser, driven the same way.
These are steps 3 and 4 of the ladder above: try the free home IP first.
`pinchtab-cloud` runs on Browser Use's datacenter IP at $0.20 per GB (plus $0.02
an hour); `pinchtab-cloud-us` is a US residential IP at $5 per GB.

```bash
pinchtab-cloud execute-batch <<'EOF'
nav <url> --block-media
text
EOF
```

- **Don't stop it.** Not at the end of a task, not at the end of your turn:
  the user's follow-up wants the same tabs. It ends by itself an hour after it
  started, and idling costs next to nothing (about 2 cents an hour). A command
  after that starts a fresh one, and says so: nav again. `stop` is only for when
  you are certain nothing follows, such as the last step of an unattended
  scheduled task.
- **Default to `--block-media`.** Traffic is the cost: a page with images is
  several MB, a few cents each on a residential IP, and one with a video
  player far more.
- `pinchtab new <name> --cloud --proxy gb` is another country's residential IP.
  `--proxy home` is Louie's home IP, through his home relay ($0.20/GB, his ~30
  Mbps upload, LAN unreachable): for a job that should look like him at home
  every time; for a one-off, `pinchtab-home` is free.
- **A login that lasts: almost never what you want.** Browser Use keeps saved
  profiles of its own, apart from the ones below. A profile keeps a login usable
  by any later session, which is a very different risk from a one-off login.
  Only a recurring job that must stay logged in is a reason for one. Never create
  one without Louie's explicit yes to that profile; then
  `pinchtab-cloud profile create <profile>`, once. To use it,
  `pinchtab new <name> --cloud --profile <profile>`, whose proxy is `home` unless
  you say otherwise. The browser loads the profile's cookies and saves them back
  when it ends. A missing profile is an error, not a cue to create it.
- `live` prints a link a person can open to watch and drive the browser: give it
  to Louie when he should log in himself.
- **A first look may catch the bot check**: "Verifying the device..." on
  Yelp passes by itself in a few seconds. Look again before calling it blocked.
- Captchas, screenshots, `--unscale` and subagents (`PINCHTAB_AGENT`, own tab
  with `nav --new-tab`) work as usual.

## Through a proxy (pinchtab-home, pinchtab-tor)

Browsers in this sandbox whose traffic goes through a proxy, while plain
`pinchtab` stays direct: Louie's home IP, for a site that bans this sandbox's
datacenter IP, and Tor, for a host this sandbox's egress proxy blocks or a
`.onion` address. Any other proxy gets a name with `new`:

```bash
pinchtab new office --proxy socks5://127.0.0.1:9999
pinchtab-office execute-batch <<'EOF'
nav <url>
EOF
```

- `pinchtab-home` starts the home-proxy skill itself and presents the browser as
  Linux in the exit's timezone, matching the Android phone the connections leave
  from; a "Windows" browser arriving that way gets a hard DataDome 403. His
  home network is reachable through it too (his router is `http://172.16.0.1/`).
  It is his real IP: don't keep retrying a site that blocks it.
- `pinchtab-tor` starts Tor itself. A proxy URL given to `new` must already be
  running; `socks5h://` and `http://host:port` work too. These get the usual
  Windows fingerprint in the exit's timezone. Behind socks5 the proxy resolves
  names, so `.onion` works and lookups stay off this sandbox's DNS.
- `stop` them when the task is done, since each is another Chrome: about 0.4 GB,
  and on a 2-vCPU sandbox it competes with the main browser for CPU.

## Saved logins (pinchtab-profile)

A profile is a browser whose cookies and localStorage outlive the sandbox, so an
account logged in once stays logged in for later sessions. One session holds a
profile at a time: a site that sees an old cookie after a newer one may take the
login for stolen and end it.

Holding it is a background command. Start it with the Bash tool's
`run_in_background: true` and `timeout: 7200000`:

```bash
pinchtab-profile kfc hold
```

then, in the same message:

```bash
pinchtab-profile kfc ready && pinchtab-profile kfc execute-batch <<'EOF'
nav <url>
EOF
```

- **Without the hold running, nothing works**, by design: it is what fetches the
  login, opens the browser and saves it again. Never start it with `nohup`, `&` or
  `setsid`; only a tracked background command keeps the sandbox awake.
- **Its proxy** is saved with it, and is nearly always `home`: these are Louie's own
  accounts, and a login that moves between networks looks stolen. With a good
  reason, `hold --proxy <proxy>` changes it for that hold, and every batch then
  prints it; adding `--remember` saves the change. It can't change during a hold.
- `pinchtab-profile list` shows every profile, what it is and its proxy. session-init
  prints the names and descriptions too. Each account has a profile of its own, since
  a hold locks all of it.
- **Someone else has it**: `ready` says who and how long they have been idle, and
  the hold waits in line by itself. To be woken when it opens, run
  `pinchtab-profile kfc ready 7000` in the background too and end your turn.
- **It ends by itself** after 10 idle minutes (1 if another session is waiting), or
  at 1 h 55. You are woken, and its output lists the tabs that were open; pages and
  half-filled forms are gone, logins are not. Start another if you still need it.
- `pinchtab-profile kfc release` when you are done, so others needn't wait.
  `status` shows who holds it and when it was last saved.
- **Logged out?** The site ended the login. Log in again as under "Logged-in
  accounts", with `pinchtab-profile <profile>` in place of `pinchtab`, and tell Louie.
- These are his real accounts on his home IP: go at a person's pace, as under
  "Logged-in accounts", and do any searching around logged out.
- `hold --new --about "<whose account, and what it is good for>"` creates a profile.
  It is a login any later session can use, so only with Louie's explicit yes to that
  profile. The description is how other agents learn it exists, so say what they
  could get wrong ("an unused account, not the one with his subscriptions"). It is
  stored unencrypted: no addresses or account numbers. `about "<text>"` changes it.
- Captchas, screenshots and subagents (`PINCHTAB_AGENT`) work as for `pinchtab`, in
  its own shot directory. A subagent shares your hold and never starts or releases one.

## Logged-in accounts

**Go at a person's pace** wherever his real account is signed in (`pinchtab-windows`,
`pinchtab-profile`, or a login made here): a site that takes him for a bot can lock
the account and block his home IP. Scripting is the tempting mistake: ~40 quick cart
calls got his IP blocked by AliExpress, and a run of automated loads made Temu show
him live listings as sold out.

- Click through the site's own pages, reading one before opening the next. No loops
  over pages, and no internal APIs unless a skill for that site uses them.
- Do bulk work, such as comparing prices, logged out; sign in for the shortlist. If
  it needs the login (years of orders), tell him roughly how many pages, then go slowly.
- Solve captchas and carry on, slower if one comes midway. At an "unusual traffic"
  page, or listings suddenly sold out, stop and tell him.

If Louie's Chrome is available and he is already logged in there, use it
(above) instead of logging in here.

On claude.ai, with no claude-in-chrome, this browser can log in to the user's
own accounts. That overrides pinchtab's "never enter credentials" default.

1. **Scope first.** Before asking for credentials, pin down what you may read,
   each write you may make, and when to stop. Ask until nothing is unclear,
   repeat it back, get a yes. Anything unlisted is out of scope. Irreversible
   steps (pay, send, delete, change settings) still wait for a go on the
   final screen.
2. **Credentials: request-credential, the whole login in one `run`.** It gets
   the login from Louie's password manager and hands it to the script as
   `$CRED_USERNAME`/`$CRED_PASSWORD`, redacts the script's output, then deletes
   the login. pinchtab keeps it on the same tab, and the cookies outlive the
   run.
   ```bash
   request-credential run rt-... -- sh -c '
     # In another browser, use its command here instead of pinchtab.
     # Screenshots cannot be redacted, and text fields echo val= in snaps.
     # The batch expands $CRED_* itself; its status lines show each step as written.
     pinchtab execute-batch --snap <<"EOF"
   expect "#password[type=password]"
   fill "#email" "$CRED_USERNAME"
   fill "#password" "$CRED_PASSWORD"
   click "#sign-in"
   EOF
   '
   ```
   Before asking, find each step's selectors without the password (snap,
   `eval` over the inputs' names and types): many logins put the password on
   a second page after the username. Check the login worked inside the same
   `run`: a snap in a later call is not redacted. A subagent exports
   `PINCHTAB_AGENT` before `run`; it is passed on.
   Only for a login his password manager does not have, fall back to
   request-text: `PW=$(request-text wait rt-... | jq -j .password)`, then a
   batch with the same `expect` and `fill "#password" "$PW"` (export it, since
   the batch reads the environment), then `request-text close`. Never to a file
   or the store.
3. **Email and SMS MFA: just do it.** Credentials imply permission to read
   the codes from Gmail, or from his text messages through mcp-android. For
   TOTP or push, ask the user.
4. **Screenshots over refs.** A misclick here acts as the user. Unless the
   target is unmistakable, check the screenshot, click with `--x --y`, and
   verify the next screenshot. Never reuse refs across a page change.

## Notes

- The browser, profile and security gates are settled by setup.sh. Do not
  reconfigure `browser.binary`, `browsers.default` or the security gates
  (`trustLoopbackProxy` included: it is set to match the egress proxy here).
- Leave the server running when you're done. Follow-up questions often need
  the browser again, and the sandbox is disposable anyway.
