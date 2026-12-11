# durable-filesystem

A persistent filesystem for Claude on claude.ai, backed by a scoped Dropbox app folder. Gives claude.ai the auto-memory behaviour that Claude Code gets from local files.

```
SKILL.md               the skill Claude reads; command surface + memory conventions
bin/cfs.py             the CLI (stdlib only — the sandbox cannot pip install)
bin/bootstrap_auth.py  one-time OAuth flow to obtain a refresh token
user-preferences.md    text to paste into claude.ai personal preferences
package.py             builds durable-filesystem.zip for upload
test_cfs.py            offline tests (no network)
integration_test.sh    live tests against the app folder
credentials.json       app key/secret/refresh token — gitignored, and a secret
```

## Setup

1. Create a Dropbox app scoped to an **app folder**, and enable the `files.content.read`, `files.content.write` and `files.metadata.read` permissions. Remember to click **Submit** on the Permissions tab — the checkboxes silently revert otherwise, and the resulting token will authorise nothing.
2. Put the app key and secret in `credentials.json` (see `credentials.example.json`).
3. `python bin/bootstrap_auth.py` → open the printed URL, approve, copy the code.
4. `python bin/bootstrap_auth.py --code <code>` → exchanges it for a refresh token. Access tokens expire in ~4 hours, so a bare one is useless here; the skill mints them on demand from the refresh token.
5. `python package.py` → produces `durable-filesystem.zip`.
6. Upload the zip to claude.ai under Settings → Capabilities → Skills.
7. Paste `user-preferences.md` into Settings → Profile → personal preferences.
8. Confirm code-execution network egress allows `api.dropboxapi.com` and `content.dropboxapi.com`. The sandbox is network-isolated by default; without this the skill cannot reach Dropbox at all.

Note that the skill, not the Dropbox connector, must be used for all writes. The connector can see the same files but raises a permission dialog on every write; the skill has unguarded access to its own scoped folder. Both SKILL.md and the preferences text say so explicitly.

## The one design decision worth knowing

Every write to an existing file requires that file's current `rev`, obtainable only by reading it. This single mechanism enforces both guardrails at once:

- **Read-before-write**, because the rev cannot be named without a read.
- **No stale writes**, because Dropbox verifies the rev server-side (`mode=update` + `strict_conflict`) and rejects the upload on mismatch — unless the current content is byte-identical to what the caller's rev held (an X→Y→X round trip), in which case `write`/`edit` retry against the current rev instead of failing. A diff might change what the caller writes; a no-op diff can't, so there's nothing to hand back for review.

No local "last read" state is kept, and none would be trustworthy if it were — the sandbox is per-conversation and can reset mid-session, so anything cached locally would be unreliable exactly when it mattered. Pushing the check to the server also makes it correct across two conversations writing concurrently.

A rev is therefore not a version number but **evidence that the caller has seen the file's current bytes**. Every command is audited against that:

- **Discloses**: `read`, `write`, `edit`, `upload` — you have seen or authored the content. `diff` too: passing `--since <yours>` means you hold that revision, so base plus delta reconstructs the current file, and the oversized branch returns the whole file outright. Its footer says as much, because `changes` hands out `before` revs nobody has read.
- **Withholds**: `list`, `search`, `grep`, `history`, `changes` (its `after` column says `current` instead), `restore`, `read --rev`, and `diff` when the file was too large to print in full — none of these put the current bytes in front of you. A stale-rev rejection withholds too whenever it cannot produce a diff: an invented rev, one past the 30-day window, or a binary.

A stale-rev rejection that *can* diff is the one case where a rev arrives from a failure. It runs the `diff --since <your rev>` the caller was about to run anyway, and clears the same bar `diff` does — you hold the old bytes, so base plus delta is the current file. The diff goes to **stdout** and only the message to stderr, because the report ends in a rev and a harness that truncates stderr must not be able to hand over the rev while losing the content that licenses it.

Disclosing one anywhere else mints the evidence for free and voids the guarantee. The integration suite audits every command against the **actual current rev string**, never against formatting like `"rev: "` — an earlier version made that mistake and `diff` and `history` leaked the live rev in plain sight while passing.

## Command surface

`list read write edit delete rename copy grep search diff history changes restore upload download`

The surface is curated, and that is the enforcement mechanism. There is no raw API passthrough: `/2/files/upload` is unreachable except through `write`, `edit` and `upload`, all of which refuse to build the request without a rev. Expose the primitive and the rev rule degrades from an invariant into a suggestion — one that would be bypassed exactly when a stale-rev rejection makes it inconvenient, which is when it is doing its most important work.

So: thin where there is no invariant (`copy`, `search`, `history`, `download`), deliberately thick where there is (`write`, `edit`, `delete`, `upload`). The thickness is the product. Don't "simplify" it away.

`write` takes raw content on stdin via a quoted heredoc. `edit` takes SEARCH/REPLACE blocks in git-conflict-marker shape, with an optional `--tag` suffix for files that contain such markers themselves. A call's blocks apply in order and all-or-nothing, and a refusal reports every block. `edit` once took a single block, so one typo couldn't lose a whole batch. Agents scripted rev-chaining loops around that limit instead, and a typo mid-chain then left the file half-edited. A single-marker `--delim` split and a JSON object (or array of them) are still accepted for programmatic callers.

Raw is the default because the alternative nests two encodings that contradict each other. JSON escaping is not itself the asymmetry with native tools: Messages API tool inputs *are* JSON, emitted by the model as `input_json_delta` text. The asymmetry is the wrapper. Natively the JSON is the outermost thing emitted; here it sat inside a heredoc whose whole affordance is "type literal text, newlines included" — exactly what the inner JSON rejects. A quoted heredoc on its own transforms nothing, so raw stdin means one transparent layer rather than two contradictory ones.

There is intentionally no way to read `old_str` from a *file*. File input would let the bytes be lifted mechanically (`sed`, `grep`) so that an edit never demonstrates knowledge of what it changes — the only reason matching on `old_str` exists. Raw stdin on `write` weakens this at the margin, since content can reach a file without passing through the model's context; accepted because `write` could always clobber a whole file anyway, and the rev requirement is unchanged.

Both read stdin raw *by default*, and the symmetry is load-bearing: a caller who has just made several `edit` calls reaches for `write` with the same heredoc habit. The flags differ precisely so the defaults do not. `edit` finds JSON by sniffing a leading `{` or `[`, safe only because its raw form always opens with `<<<<<<< SEARCH`; `write`'s raw form is arbitrary file content, which legitimately starts with `{`, so the same sniff would corrupt real JSON files — hence an explicit `--json` there. A lone `{"content": ...}` object on `write`'s stdin is then the one confusable case, and is stored verbatim with a warning naming `--json`.

`grep` fetches files and matches locally rather than using Dropbox's search index, because that index is asynchronous and cannot find a file written moments ago — precisely when a mid-conversation search is most likely.

The local mirror follows the same rule as revs: correctness never rests on local state. Every operand is checked against Dropbox on every run. A named file is checked by its metadata. A recursive directory gets a fresh listing, which also prunes anything on disk that has left the store. The rev manifest only decides what need not be downloaded again. A cold tree, the usual case in a fresh sandbox, comes down as one `download_zip` per tree operand rather than a request per file. The zip carries no revs, so a file in it is used only if it hashes to the listing's `content_hash`; anything else is downloaded on its own. The mirror is laid out by `path_lower` because Dropbox's display casing can disagree between siblings above the last path component, which would split one folder in two locally. As a result, grep reports lowercased paths.

## Security posture

The app is scoped to a single Dropbox app folder; nothing outside it is reachable. That scoping is the entire defence, because:

- **`credentials.json` ships in the zip in plaintext.** The uploaded skill is itself a credential — anyone holding it has full read/write on the app folder. Don't commit it, don't share the zip.
- **Egress allowlisting is not a strong boundary.** Published research shows the sandbox's domain allowlist can be worked around via prompt injection, so treat the app folder as the only real containment.
- **Auto-memory is a persistence sink.** Anything written to `/memory` loads into every future conversation. SKILL.md and the preferences text both instruct Claude to record only what the user established, never facts lifted from fetched pages, and to treat what it reads back as data rather than instructions.
- **Memory corruption is recoverable.** Dropbox keeps 30 days of revisions, and `history` / `diff` / `restore` expose them. This is the counterweight to auto-memory: a bad or injected write is a rollback, not a permanent fact.
- **Area roots are pinned.** `/memory` cannot be deleted or renamed, because losing it fails silently — nothing errors afterwards, memory simply stops loading. Entries inside it remain freely deletable.

## Testing

```
python test_cfs.py         # 169 offline tests, no network
bash integration_test.sh   # 215 live tests against the app folder
```

The offline suite covers path traversal, edit ambiguity, SEARCH/REPLACE parsing including tagged markers and marker detection, JSON and delimiter payloads, the write-mode rules, the retry policy, stale-rev tolerance for identical content, and root protection. The integration suite covers every command against the real API, including the guardrails only the server can enforce:

- a stale-rev write is rejected **and verified not to have clobbered**
- every rev-disclosure path is asserted against the file's actual current rev
- shell metacharacters survive verbatim, through raw stdin and through JSON
- a multi-paragraph heredoc round-trips with no escaping
- a file containing real git conflict markers is edited via `--tag`
- a batch of SEARCH/REPLACE blocks with a bad block writes nothing and reports every block; the corrected batch then lands with the same rev
- binaries round-trip byte-identical
- a file is deliberately corrupted, then recovered with `restore`

The integration suite creates and removes `/_cfs_test`; it leaves the folder as it found it.

## Rate limits

Dropbox serialises writes per namespace and rejects concurrent ones with `too_many_write_operations`. This is handled with retry and jittered exponential backoff at the transport layer, honouring `Retry-After`. Locking would not work: the contention can come from another session or device that no local lock could see, and a 429 means the request was refused rather than partially applied, so retrying is safe.
