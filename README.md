# claude-skills

Skills for Claude, one subdirectory each.

- [`session-init/`](session-init/) — one-touch conversation boot: sets up the two skills below, prints the memory index, prints their instructions, lists the persistent browser profiles (`web-browser/`), and denies Claude Code's native `WebSearch`/`WebFetch` so web work goes through mcp-parallel. One tool call in place of five. It also installs a hook that reminds Claude to run it again after a compaction.
- [`durable-filesystem/`](durable-filesystem/) — persistent filesystem for Claude on claude.ai, backed by a scoped Dropbox app folder.
- [`web-browser/`](web-browser/) — fetches a page when `web_fetch` didn't, via a headless browser in the sandbox (pinchtab), or drives Louie's own Chrome once he approves (`pinchtab-windows`).
- [`local-mcps/`](local-mcps/) — runs MCP servers claude.ai's connectors can't reach: `npx`/`uvx` stdio servers, and HTTP servers whose auth header name isn't allowlisted.
- [`bash-mcp/`](bash-mcp/) — calls any MCP server or claude.ai connector from bash, result on stdout, so it can be piped, filtered or looped instead of landing in context; on claude.ai the connectors go through the session's relay. `monitor_mcp.sh` feeds a polled tool to the Monitor tool.
- [`research-bar/`](research-bar/) — the minimum bar for research done for Louie (recommendations, shopping, service providers, discourse): research the way he would, draw a ladder of how far to go and confirm it, then report findings with ranked picks. Calibrations for specific areas live in his memory store, not here.
- [`polish-message/`](polish-message/) — drafts emails and messages in Louie's voice: a throwaway first draft in a discarded tool call, a forced rethink, then the final. `voice.md` is his style, distilled from his sent mail.
- [`request-text/`](request-text/) — asks the user for text through a one-shot link (a form, fine on a phone). The submission lands in the sandbox as JSON, end-to-end encrypted, so secrets stay out of the transcript and long pastes are never re-emitted.
- [`request-credential/`](request-credential/) — gets a site's login from Louie's phone: a push notification, his password manager autofills it in the [cred-bridge](https://github.com/louietyj/cred-bridge) app, one tap sends it back over request-text. Claude uses it in a single redacted `run` that deletes it afterwards.
- [`transcript-export/`](transcript-export/) — zips this session's JSONL transcript, tool results and sub-agent transcripts, with one HTML page that shows them in [claude-jsonl-viewer](https://github.com/louietyj/claude-jsonl-viewer), the way claude.ai would.
- [`retell-dialer/`](retell-dialer/) — places a real phone call and supervises it live: a voice agent runs the conversation and consults Claude mid-call, which answers within seconds and can steer unprompted.
- [`usps-ops/`](usps-ops/) — turns letters, postcards and stamps.com postage into print-ready Word files carrying Louie's own Intelligent Mail barcode, so USPS tracks each piece under his mailer ID, and logs it to QuickLetterTracker.
- [`voice-mode-guide/`](voice-mode-guide/) — run in chat before switching the mobile app to voice: voice is answered by a separate Claude with no preferences or skills, so this prints into the transcript how the two agents hand off and a catalog of what the text side can do.
- [`phomymo-link/`](phomymo-link/) — fills a label template with text and packs the whole design into a phomymo.louietyj.me link that opens ready to print on the M110.
- [`cafe-food-label/`](cafe-food-label/) — labels for cafe lunch brought home: reads today's menu off snowflake.cafebonappetit.com, fills the Food Label (Menu) template at the largest font that fits, and hands every label over on one phomymo-link page.
- [`calendar-commute/`](calendar-commute/) — adds a drive event before one calendar event, matching what Google Calendar's Maps panel writes: pessimistic traffic for the arrival, rounded up onto Maps' 1/2/5/10-minute grid, with the panel's title and description. Reverse-engineered from the panel's own RPC and client code.
- [`risk-parity-rebalance/`](risk-parity-rebalance/) — `/risk-parity-rebalance`: plans a rebalance of the IBKR risk-parity portfolio from live positions, IBKR's published futures close-out table and 60-month vols via `local-mcps`, then stages the trades as IBKR instructions for approval.
- [`gmail-unsub/`](gmail-unsub/) — weekly Gmail unsubscribe sweep: acts on the Unsubscribe/Keep choices Louie makes on a triage artifact with RFC 8058 one-click POSTs, sweeps Promotions and Social for new senders for Claude to sort into tiers, and keeps a dated state snapshot per run in the cfs store. Never sends mailto unsubscribes.
- [`archive-today/`](archive-today/) — reads hard-paywalled articles through archive.today with no browser: solves its "One more step" reCAPTCHA over plain HTTP, takes the newest snapshot or submits the page and waits for the capture, and prints the article as text. Where the sandbox blocks it, `--home` goes through the home proxy; `--tor` reads over archive.today's onion address as a last resort.
- [`tor-proxy/`](tor-proxy/) — a local Tor client as a generic proxy (SOCKS5 on 9050, HTTP CONNECT on 9080) for hosts the sandbox's egress proxy blocks and for `.onion` addresses; behind the egress proxy it connects through Tor Browser's meek bridge.
- [`home-proxy/`](home-proxy/) — Louie's home internet as a local SOCKS5/HTTP proxy: a gost client tunnelling WebSocket-over-TLS on 443 to the phone running [home-relay](https://github.com/louietyj/home-relay). Residential IP, any port, his home LAN, about 30 Mbps.
- [`home-tailscale/`](home-tailscale/) — joins Louie's tailnet: kernel TUN where the sandbox allows it (native TCP/UDP to tailnet devices and his LAN), userspace SOCKS5/HTTP otherwise, optionally through his home exit node. Over DERP only, so about 5 Mbps.
- [`musescore/`](musescore/) — searches musescore.com and downloads a score's page SVGs, MIDI and measure layout: two page scripts the agent evaluates in a logged-in browser (signing `/api/jmuse` requests the way the site does), and a browser-free CLI that unpacks them and optionally aligns the vocal line and lyrics into ABC. SKILL.md documents how the site serves scores, for repairs.
- [`navia-claim/`](navia-claim/) — files Navia Health Care FSA claims from receipts: Louie agrees every field up front, the agent fills Navia's own form in a browser on his home IP and must verify three checkpoint screenshots against those fields before Send. `js/navia.js` holds read-only page helpers (duplicate check, portal-unchanged check, a form-state check for each checkpoint, receipt-and-statement read-back) for any browser that can evaluate JavaScript.
- [`transcribe/`](transcribe/) — `transcribe <file-or-url>`: a speaker-labelled, timestamped transcript of a recording from Soniox's async API, with videos and big files shrunk to mono Opus by ffmpeg first, and the upload deleted from Soniox afterwards. Bundles the Soniox key.
- [`youtube-download/`](youtube-download/) — downloads a YouTube video into the sandbox, then grabs frames at given timestamps: a page script gets a download link from yt1s's dlsrv backend in pinchtab and curl fetches the file; clicking through yt1s.com.co and yt-dlp over the home proxy are the fallbacks.

Each subdirectory is self-contained: its own `SKILL.md`, setup script, and README/docs where applicable. `session-init/` is the exception — it orchestrates the other two and expects them installed alongside it, reporting them as missing rather than failing if they aren't. [`keys/`](keys/) is not a skill: it holds the gitignored captcha-solver keys, which web-browser and archive-today each bundle into their own zip.

## Local sandbox

Everything here runs in a Linux sandbox — claude.ai's code-execution sandbox, or the Cowork / cloud Claude Code box — so debug it there rather than on Windows. [`dev/sandbox.sh`](dev/sandbox.sh) is a Docker stand-in:

```bash
dev/sandbox.sh up                  # once; idempotent
dev/sandbox.sh sh '<command>'      # SKILL.md commands run verbatim
dev/sandbox.sh sh                  # interactive shell
dev/sandbox.sh down
```

Each skill is mounted read-only at `/mnt/skills/user/<name>` straight from the working tree, so there is no zip to rebuild between edits; untracked secrets beside a skill come along as they would in the zip. `dev/work/` (gitignored) is `/work` inside, for handing in a locally built binary or pulling out logs.

Skills live in different places per surface: Cowork under `~/.claude/skills/synced/<bucket>/<name>/`, cloud Claude Code (since 2026-12, where uploaded skills sync as plugins) under `~/.claude/plugins/synced/<bucket>/<name>/skills/<name>/`, agent-box under `/mnt/skills/user/<name>/`. So a SKILL.md never names a path: it runs `bash "${CLAUDE_SKILL_DIR}/setup.sh"`, which Claude Code's Skill tool (and agent-box's `skill`) fill in with the skill's folder. A script finds a sibling skill relative to its own folder, at `../<name>` or `../../../<name>/skills/<name>`. Only what runs before any skill is loaded (the boot in `userPreferences.md`, `intercom/ROUTINE.md`) searches all three. `SANDBOX_LAYOUT=cowork SANDBOX_NAME=cw-sandbox dev/sandbox.sh up` builds a second container with the synced layout (and no `/home/claude`); pass the same `SANDBOX_NAME` to `sh`.

It is a stand-in, not a copy: `node:24-bookworm` plus Chromium's libraries, running as root. It does not reproduce the real sandbox's datacenter IP, which sites that score visitors treat differently, or claude.ai's egress policy.

[`userPreferences.md`](userPreferences.md) holds the always-loaded claude.ai preferences that steer these skills — what each is for, when to reach for it, what to boot at the start of a conversation. It covers the whole repo; individual skills no longer carry their own copies.
