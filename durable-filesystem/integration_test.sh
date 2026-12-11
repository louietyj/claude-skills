#!/usr/bin/env bash
# Live integration test against the Dropbox app folder.
# Exercises every command plus the guardrails only the server can enforce.
# Cleans up after itself; leaves the folder as it found it.

export MSYS_NO_PATHCONV=1
CFS="python bin/cfs.py"
ROOT="/_cfs_test"
pass=0; fail=0

ok()  { echo "  PASS  $1"; pass=$((pass+1)); }
bad() { echo "  FAIL  $1"; fail=$((fail+1)); }

expect_ok()  { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }
expect_err() {
  local d="$1" want="$2"; shift 2
  local out; out=$("$@" 2>&1)
  if [ $? -eq 0 ]; then bad "$d (succeeded, expected failure)"
  elif echo "$out" | grep -qi "$want"; then ok "$d"
  else bad "$d (wrong error: $out)"; fi
}
# expect_ok_json <desc> <json> <command...>
expect_ok_json() {
  local d="$1" js="$2"; shift 2
  if echo "$js" | "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi
}
expect_err_json() {
  local d="$1" want="$2" js="$3"; shift 3
  local out; out=$(echo "$js" | "$@" 2>&1)
  if [ $? -eq 0 ]; then bad "$d (succeeded, expected failure)"
  elif echo "$out" | grep -qi "$want"; then ok "$d"
  else bad "$d (wrong error: $out)"; fi
}
revof() { $CFS read "$1" 2>/dev/null | sed -n 's/^rev: \([a-z0-9]*\).*/\1/p'; }
# Second-newest rev, i.e. the newest one history is still willing to print.
prev_rev() { $CFS history "$1" 2>/dev/null | sed -n 's/.*rev:\([a-z0-9]*\).*/\1/p' | head -1; }
# Strip the one-line header and everything from the "[end of file content]"
# marker onward (the rev footer), so comparisons test content only -- the rev
# necessarily changes across a restore, and the header's line count would too.
body() {
  $CFS read "$1" 2>/dev/null \
    | tail -n +2 \
    | sed '/^\[end of file content\]$/,$d' \
    | sed 's/^ *[0-9]*\t//'
}

echo "=== auth ==="
TOKEN_CACHE=$(python -c 'import os, tempfile; print(os.path.join(tempfile.gettempdir(), ".cfs-token.json"))')
rm -f "$TOKEN_CACHE"
expect_ok "auth mints a token" $CFS auth
[ -s "$TOKEN_CACHE" ] && ok "auth caches the token for later calls" \
  || bad "auth caches the token for later calls"

echo "=== create / write via --json stdin ==="
expect_ok_json "write --new with JSON stdin" '{"content": "line one\nline two\n"}' \
  $CFS write $ROOT/a.md --new --json
body $ROOT/a.md | grep -q "line two" && ok "multi-line content round-trips" \
  || bad "multi-line content round-trips"
expect_err_json "write --new on existing path" "already exists" '{"content":"x"}' \
  $CFS write $ROOT/a.md --new --json
expect_err_json "overwrite without --rev" "without --rev" '{"content":"x"}' \
  $CFS write $ROOT/a.md --json
expect_ok "write --content inline for short values" \
  $CFS write $ROOT/short.md --content "brief" --new

echo "=== raw stdin: no escaping, through a real shell ==="
# The reported failure: a multi-paragraph markdown page written via JSON-in-a-
# heredoc, where literal newlines are what the heredoc invites and what the
# JSON rejects. Raw stdin removes the inner layer entirely.
$CFS write $ROOT/raw.md --new --stdin <<'RAWEOF'
# Heading

A paragraph with "quotes", $HOME, `backticks`, \backslashes and a lone \n
that must survive as four characters, not a newline.

- bullet one
- bullet two
RAWEOF
if [ $? -eq 0 ]; then ok "write --stdin accepts a multi-paragraph heredoc"
else bad "write --stdin accepts a multi-paragraph heredoc"; fi
body $ROOT/raw.md | grep -q '"quotes", \$HOME, `backticks`, \\backslashes' \
  && ok "shell metacharacters survive raw stdin verbatim" \
  || bad "shell metacharacters survive raw stdin verbatim"
body $ROOT/raw.md | grep -q 'lone \\n' \
  && ok "a literal backslash-n stays two characters" \
  || bad "a literal backslash-n stays two characters"
[ "$(body $ROOT/raw.md | sed -n '6p')" = "- bullet one" ] \
  && ok "line structure is preserved exactly" || bad "line structure is preserved exactly"
expect_err "write --content and --stdin conflict" "mutually exclusive" \
  $CFS write $ROOT/raw.md --new --content "x" --stdin

# Raw is the DEFAULT, matching edit: an agent that has just made several edits
# reaches for write with the same heredoc habit, and did not get the same thing.
printf '# bare\n\nno --stdin flag\n' | $CFS write $ROOT/bare.md --new >/dev/null 2>&1 \
  && ok "write defaults to raw stdin with no flag" \
  || bad "write defaults to raw stdin with no flag"
body $ROOT/bare.md | grep -q "no --stdin flag" \
  && ok "the default-raw content round-trips" || bad "the default-raw content round-trips"

# The one confusable case. Sniffing to unwrap would corrupt real JSON files, so
# the write stands and a warning explains it.
ENV_OUT=$(echo '{"content":"x"}' | $CFS write $ROOT/envelope.md --new 2>&1)
echo "$ENV_OUT" | grep -qi "written verbatim" \
  && ok "a JSON envelope on raw stdin warns" || bad "a JSON envelope on raw stdin warns"
echo "$ENV_OUT" | grep -q -- "--json" \
  && ok "the warning names --json as the fix" || bad "the warning names --json as the fix"
[ "$(body $ROOT/envelope.md)" = '{"content":"x"}' ] \
  && ok "the envelope was stored verbatim, not unwrapped" \
  || bad "the envelope was stored verbatim, not unwrapped"
# A file whose content legitimately starts with '{' must pass through silently.
QUIET=$(printf '{\n  "port": 8080\n}\n' | $CFS write $ROOT/config.json --new 2>&1)
echo "$QUIET" | grep -qi "written verbatim" \
  && bad "a real JSON file writes without warning" \
  || ok "a real JSON file writes without warning"

echo "=== edit via SEARCH/REPLACE (the default) ==="
expect_ok_json "seed a file to edit" '{"content":"alpha\nbeta\ngamma\n"}' \
  $CFS write $ROOT/sr.md --new --json
SREV=$(revof $ROOT/sr.md)
$CFS edit $ROOT/sr.md --rev "$SREV" <<'RAWEOF'
<<<<<<< SEARCH
beta
=======
BETA CHANGED
>>>>>>> REPLACE
RAWEOF
if [ $? -eq 0 ]; then ok "SEARCH/REPLACE edit applies"; else bad "SEARCH/REPLACE edit applies"; fi
body $ROOT/sr.md | grep -q "BETA CHANGED" && ok "the replacement landed" \
  || bad "the replacement landed"

# The exact mistake seen repeatedly in the wild: closing the block by repeating
# the divider. A single symmetric delimiter invited this; three distinct
# markers mean the closing instinct lands on REPLACE instead.
SREV=$(revof $ROOT/sr.md)
OUT=$($CFS edit $ROOT/sr.md --rev "$SREV" 2>&1 <<'RAWEOF'
<<<<<<< SEARCH
alpha
=======
ALPHA
=======
>>>>>>> REPLACE
RAWEOF
)
echo "$OUT" | grep -qi "second" && ok "a repeated divider is caught" \
  || bad "a repeated divider is caught"
echo "$OUT" | grep -qi "do not repeat the divider" \
  && ok "the error names the actual mistake" || bad "the error names the actual mistake"
body $ROOT/sr.md | grep -q "^alpha$" && ok "the failed edit wrote nothing" \
  || bad "the failed edit wrote nothing"

echo "=== several blocks per call, all or nothing ==="
# One bad block refuses the whole batch, and the report names every block, so
# the retry is one corrected call rather than a round trip per mistake.
SREV=$(revof $ROOT/sr.md)
OUT=$($CFS edit $ROOT/sr.md --rev "$SREV" 2>&1 <<'RAWEOF'
<<<<<<< SEARCH
alpha
=======
ONE
>>>>>>> REPLACE
<<<<<<< SEARCH
no such line
=======
X
>>>>>>> REPLACE
<<<<<<< SEARCH
gamma
=======
THREE
=======
RAWEOF
)
echo "$OUT" | grep -q "2 of 3 blocks failed" && ok "a batch with bad blocks is refused" \
  || bad "a batch with bad blocks is refused"
echo "$OUT" | grep -q "block 1: OK" && echo "$OUT" | grep -q "block 2: FAILED" \
  && echo "$OUT" | grep -q "block 3: FAILED" \
  && ok "the refusal reports every block" || bad "the refusal reports every block"
body $ROOT/sr.md | grep -q "^alpha$" && ok "the refused batch wrote nothing" \
  || bad "the refused batch wrote nothing"

# The same rev still works after a refusal, and a later block can match what an
# earlier one wrote.
OUT=$($CFS edit $ROOT/sr.md --rev "$SREV" 2>&1 <<'RAWEOF'
<<<<<<< SEARCH
alpha
=======
ONE
>>>>>>> REPLACE
<<<<<<< SEARCH
gamma
=======
THREE
>>>>>>> REPLACE
<<<<<<< SEARCH
THREE
=======
THREE (after ONE)
>>>>>>> REPLACE
RAWEOF
)
echo "$OUT" | grep -q "(3 blocks)" && ok "a corrected batch applies with the same rev" \
  || bad "a corrected batch applies with the same rev ($OUT)"
body $ROOT/sr.md | grep -q "^ONE$" && body $ROOT/sr.md | grep -q "^THREE (after ONE)$" \
  && ok "every block landed, in order" || bad "every block landed, in order"
NEXT=$(echo "$OUT" | sed -n 's/^new rev: \([a-z0-9]*\).*/\1/p')
[ -n "$NEXT" ] && [ "$NEXT" = "$(revof $ROOT/sr.md)" ] \
  && ok "the batch returns the file's current rev" \
  || bad "the batch returns the file's current rev"

echo "=== files containing real conflict markers ==="
$CFS write $ROOT/conflict.md --new --stdin <<'RAWEOF'
# Merge notes
<<<<<<< HEAD
ours
=======
theirs
>>>>>>> feature-branch
done
RAWEOF
CREV=$(revof $ROOT/conflict.md)
OUT=$($CFS edit $ROOT/conflict.md --rev "$CREV" 2>&1 <<'RAWEOF'
<<<<<<< SEARCH
done
=======
finished
>>>>>>> REPLACE
RAWEOF
)
echo "$OUT" | grep -qi "contains conflict-marker lines" \
  && ok "an untagged edit on such a file is refused" \
  || bad "an untagged edit on such a file is refused"
echo "$OUT" | grep -q -- "--tag" && ok "the refusal names --tag as the fix" \
  || bad "the refusal names --tag as the fix"
body $ROOT/conflict.md | grep -q "^done$" && ok "the refused edit wrote nothing" \
  || bad "the refused edit wrote nothing"

$CFS edit $ROOT/conflict.md --rev "$CREV" --tag @@X@@ <<'RAWEOF'
<<<<<<< SEARCH @@X@@
done
======= @@X@@
finished
>>>>>>> REPLACE @@X@@
RAWEOF
if [ $? -eq 0 ]; then ok "--tag makes the edit work"; else bad "--tag makes the edit work"; fi
body $ROOT/conflict.md | grep -q "finished" && ok "the tagged edit landed" \
  || bad "the tagged edit landed"
body $ROOT/conflict.md | grep -q "^ours$" \
  && ok "the file's own conflict markers survived untouched" \
  || bad "the file's own conflict markers survived untouched"

# And the real prize: editing across the file's own markers.
CREV=$(revof $ROOT/conflict.md)
$CFS edit $ROOT/conflict.md --rev "$CREV" --tag @@X@@ <<'RAWEOF'
<<<<<<< SEARCH @@X@@
<<<<<<< HEAD
ours
=======
theirs
>>>>>>> feature-branch
======= @@X@@
resolved
>>>>>>> REPLACE @@X@@
RAWEOF
if [ $? -eq 0 ]; then ok "a tagged block can contain conflict markers"
else bad "a tagged block can contain conflict markers"; fi
body $ROOT/conflict.md | grep -q "^resolved$" && ok "the conflict block was replaced" \
  || bad "the conflict block was replaced"

echo "=== edit --delim: two raw strings, no escaping ==="
RAWREV=$(revof $ROOT/raw.md)
$CFS edit $ROOT/raw.md --rev "$RAWREV" --delim @@ <<'RAWEOF'
- bullet one
- bullet two
@@
- bullet one
- bullet two
- bullet three
RAWEOF
if [ $? -eq 0 ]; then ok "edit --delim applies a multi-line replacement"
else bad "edit --delim applies a multi-line replacement"; fi
body $ROOT/raw.md | grep -q "bullet three" && ok "delimited edit landed" \
  || bad "delimited edit landed"
body $ROOT/raw.md | grep -q '"quotes"' && ok "delimited edit left the rest intact" \
  || bad "delimited edit left the rest intact"

RAWREV=$(revof $ROOT/raw.md)
OUT=$(printf 'no marker at all\n' | $CFS edit $ROOT/raw.md --rev "$RAWREV" --delim @@ 2>&1)
echo "$OUT" | grep -qi "not found" && ok "missing delimiter fails clearly" \
  || bad "missing delimiter fails clearly"
OUT=$(printf 'a\n@@\nb\n@@\nc\n' | $CFS edit $ROOT/raw.md --rev "$RAWREV" --delim @@ 2>&1)
echo "$OUT" | grep -qi "appears 2 times" && ok "duplicate delimiter fails clearly" \
  || bad "duplicate delimiter fails clearly"
echo "$OUT" | grep -qi "does not occur in your content" \
  && ok "duplicate delimiter says how to fix it" \
  || bad "duplicate delimiter says how to fix it"

echo "=== JSON payload validation ==="
expect_err_json "malformed JSON rejected" "parse stdin as JSON" '{"content": "oops' \
  $CFS write $ROOT/b.md --new --json
expect_err_json "missing key rejected" "new_str" '{"old_str":"a"}' \
  $CFS edit $ROOT/a.md --rev deadbeef
expect_err "no --old/--new flags on edit" "unrecognized arguments" \
  $CFS edit $ROOT/a.md --rev deadbeef --old a --new b

echo "=== read ==="
REV=$(revof $ROOT/a.md)
[ -n "$REV" ] && ok "read reports a rev ($REV)" || bad "read reports a rev"

echo "=== edit ==="
expect_err_json "edit with wrong rev" "stale" '{"old_str":"line one","new_str":"z"}' \
  $CFS edit $ROOT/a.md --rev 0123456789
expect_err_json "edit with absent old_str" "verbatim" '{"old_str":"nope","new_str":"z"}' \
  $CFS edit $ROOT/a.md --rev "$REV"
expect_ok_json "edit with correct rev" '{"old_str":"line one","new_str":"LINE ONE"}' \
  $CFS edit $ROOT/a.md --rev "$REV"
body $ROOT/a.md | grep -q "LINE ONE" && ok "edit applied" || bad "edit applied"

echo "=== escaping through the shell ==="
REV=$(revof $ROOT/a.md)
expect_ok_json "content with quotes, \$vars and backticks" \
  '{"content": "cost is $5 \"today\" `now` \\ done\n"}' $CFS write $ROOT/a.md --rev "$REV" --json
body $ROOT/a.md | grep -q 'cost is \$5 "today" `now` \\ done' \
  && ok "shell metacharacters survive verbatim" || bad "shell metacharacters survive verbatim"

echo "=== stale rev rejected server-side ==="
expect_err_json "write with stale rev" "stale\|changed" '{"content":"clobber"}' \
  $CFS write $ROOT/a.md --rev "$REV" --json
body $ROOT/a.md | grep -q "clobber" && bad "stale write did not clobber" \
  || ok "stale write did not clobber"

echo "=== edit tolerates a stale-but-content-identical rev (X->Y->X) ==="
# The write side of this is covered later, alongside the existing abba.md
# round-trip test.
expect_ok_json "seed round-trip file" '{"content": "start\n"}' \
  $CFS write $ROOT/roundtrip.md --new --json
RREV=$(revof $ROOT/roundtrip.md)
expect_ok_json "detour" '{"content": "detour\n"}' \
  $CFS write $ROOT/roundtrip.md --rev "$RREV" --json
DREV=$(revof $ROOT/roundtrip.md)
expect_ok_json "back to the original bytes, under a new rev" '{"content": "start\n"}' \
  $CFS write $ROOT/roundtrip.md --rev "$DREV" --json
OUT=$(echo '{"old_str":"start","new_str":"changed"}' | $CFS edit $ROOT/roundtrip.md --rev "$RREV" 2>&1)
echo "$OUT" | grep -qi "stale" && bad "edit against a content-identical stale rev succeeds" \
  || ok "edit against a content-identical stale rev succeeds"
body $ROOT/roundtrip.md | grep -q "^changed$" \
  && ok "the tolerated edit actually landed" || bad "the tolerated edit actually landed"

echo "=== ambiguous edit ==="
REV=$(revof $ROOT/a.md)
expect_ok_json "write repeated content" '{"content": "todo\nkeep\ntodo\n"}' \
  $CFS write $ROOT/a.md --rev "$REV" --json
REV=$(revof $ROOT/a.md)
expect_err_json "ambiguous edit refused" "2 times" '{"old_str":"todo","new_str":"done"}' \
  $CFS edit $ROOT/a.md --rev "$REV"
expect_ok_json "disambiguated by context" '{"old_str":"todo\nkeep","new_str":"done\nkeep"}' \
  $CFS edit $ROOT/a.md --rev "$REV"

echo "=== edit --all ==="
REV=$(revof $ROOT/a.md)
expect_ok_json "seed repeated term" '{"content": "cat\ndog\ncat\ncat\n"}' \
  $CFS write $ROOT/a.md --rev "$REV" --json
REV=$(revof $ROOT/a.md)
expect_err_json "still ambiguous without --all" "2 times\|3 times" \
  '{"old_str":"cat","new_str":"lion"}' $CFS edit $ROOT/a.md --rev "$REV"
expect_ok_json "edit --all replaces every occurrence" \
  '{"old_str":"cat","new_str":"lion"}' $CFS edit $ROOT/a.md --rev "$REV" --all
[ "$(body $ROOT/a.md | grep -c lion)" = "3" ] && ok "all three replaced" \
  || bad "all three replaced"
body $ROOT/a.md | grep -q "dog" && ok "non-matching lines untouched" \
  || bad "non-matching lines untouched"
REV=$(revof $ROOT/a.md)
expect_err_json "--all still requires a match" "verbatim" \
  '{"old_str":"zebra","new_str":"x"}' $CFS edit $ROOT/a.md --rev "$REV" --all

echo "=== grep ==="
expect_ok_json "seed grep corpus" '{"content": "alpha BETA\ngamma\n"}' \
  $CFS write $ROOT/g1.md --new --json
expect_ok_json "seed second file" '{"content": "delta\nbeta two\n"}' \
  $CFS write $ROOT/g2.md --new --json
$CFS grep -r "beta" $ROOT | grep -q "g2.md" && ok "grep finds a match" \
  || bad "grep finds a match"
$CFS grep -r "beta" $ROOT | grep -q "g1.md" && bad "grep is case-sensitive by default" \
  || ok "grep is case-sensitive by default"
$CFS grep -ri "beta" $ROOT | grep -q "g1.md" && ok "grep -i matches case-insensitively" \
  || bad "grep -i matches case-insensitively"
# Real grep's dialect, not a lookalike's: alternation needs -E.
$CFS grep -rE "al.ha|delta" $ROOT | grep -q "g1.md" && ok "grep -E alternation" \
  || bad "grep -E alternation"
$CFS grep -r "al.ha|delta" $ROOT >/dev/null 2>&1 \
  && bad "BRE leaves | literal, as in real grep" \
  || ok "BRE leaves | literal, as in real grep"
$CFS grep -r -C 1 "gamma" $ROOT | grep -q "alpha BETA" && ok "grep -C shows context" \
  || bad "grep -C shows context"
# -l must list paths without any matched content lines.
OUT=$($CFS grep -ril "beta" $ROOT)
if echo "$OUT" | grep -q "g1.md" && ! echo "$OUT" | grep -q "alpha"; then
  ok "grep -l prints paths without content"
else bad "grep -l prints paths without content"; fi
# Paths that come back must be store paths, usable as the next command's input.
$CFS grep -rn "gamma" $ROOT | grep -q "^$ROOT/g1.md:2:" \
  && ok "matches are reported at store paths" || bad "matches are reported at store paths"
# A lone file prints no filename, exactly as grep does.
$CFS grep "gamma" $ROOT/g1.md | grep -qx "gamma" \
  && ok "single-file search omits the filename" || bad "single-file search omits the filename"
# Dropbox names are case-insensitive, and so are operands; output is lowercased.
$CFS grep "gamma" /_CFS_TEST/G1.md | grep -qx "gamma" \
  && ok "a mixed-case operand finds the file" || bad "a mixed-case operand finds the file"
$CFS grep -rl "gamma" /_CFS_Test | grep -qx "$ROOT/g1.md" \
  && ok "a mixed-case directory reports lowercase store paths" \
  || bad "a mixed-case directory reports lowercase store paths"

# Exit codes are grep's own: 0 matched, 1 did not, 2 could not run.
$CFS grep -r "nothingmatchesthis" $ROOT >/dev/null 2>&1
[ $? -eq 1 ] && ok "no match exits 1" || bad "no match exits 1"
$CFS grep -r "alpha" $ROOT >/dev/null 2>&1
[ $? -eq 0 ] && ok "a match exits 0" || bad "a match exits 0"
OUT=$($CFS grep "unclosed[" $ROOT/g1.md 2>&1); [ $? -eq 2 ] \
  && ok "invalid regex exits 2" || bad "invalid regex exits 2"
echo "$OUT" | grep -qi "Invalid regular expression" \
  && ok "invalid regex reports grep's own message" \
  || bad "invalid regex reports grep's own message"

# A directory without -r is grep's error, not a papered-over convenience.
OUT=$($CFS grep "alpha" $ROOT 2>&1)
echo "$OUT" | grep -qi "Is a directory" && ok "directory without -r errors as grep does" \
  || bad "directory without -r errors as grep does"
# The mirror is an implementation detail and must never surface in output.
echo "$OUT" | grep -qi "cfs-mirror" && bad "mirror path never leaks" || ok "mirror path never leaks"

expect_err "a path outside the store is named" "No such path in the store" \
  $CFS grep -r "alpha" $ROOT/nosuchdir
# An unclassifiable option is grep's own business to reject...
$CFS grep -Q "alpha" $ROOT 2>&1 | grep -qi "unknown option" \
  && ok "unknown option is left for grep to reject" \
  || bad "unknown option is left for grep to reject"
# ...unless cfs mistook its value for a path, which it must own up to by name.
$CFS grep -Q "pattern" alpha 2>&1 | grep -q -- "-Q" \
  && ok "a misread option value names the option" \
  || bad "a misread option value names the option"

# grep must see a file written moments ago -- the async-index failure it exists to avoid
expect_ok_json "write a file then immediately grep it" '{"content": "freshlywritten\n"}' \
  $CFS write $ROOT/g3.md --new --json
$CFS grep -r "freshlywritten" $ROOT | grep -q "g3.md" \
  && ok "grep finds a just-written file" || bad "grep finds a just-written file"
# ... and must stop seeing one that has since been deleted, or the rev-keyed
# mirror is serving matches for content that no longer exists.
$CFS delete $ROOT/g3.md --rev "$(revof $ROOT/g3.md)" >/dev/null 2>&1
$CFS grep -r "freshlywritten" $ROOT >/dev/null 2>&1 \
  && bad "a deleted file leaves the mirror" || ok "a deleted file leaves the mirror"

python -c "open('bin0.tmp','wb').write(bytes(range(256)))"
$CFS upload $ROOT/blob0.bin --from bin0.tmp --new >/dev/null 2>&1
$CFS grep -r "." $ROOT >/dev/null 2>&1 && ok "grep skips binaries without erroring" \
  || bad "grep skips binaries without erroring"

echo "=== diff ==="
# A real diff requires a change small in both absolute and relative terms:
# 100 lines with one edited is 2 changed lines at 2%, comfortably eyeballable.
python -c "print('\n'.join('line %d'%i for i in range(100)))" > d1.tmp
$CFS upload $ROOT/d.md --from d1.tmp --new >/dev/null
D1=$(revof $ROOT/d.md)
python -c "
ls=['line %d'%i for i in range(100)]; ls[50]='EDITED LINE'
print('\n'.join(ls))" > d2.tmp
$CFS upload $ROOT/d.md --from d2.tmp --rev "$D1" >/dev/null
OUT=$($CFS diff $ROOT/d.md --since "$D1")
echo "$OUT" | grep -q -- "-line 50" && ok "diff shows the removed line" \
  || bad "diff shows the removed line"
echo "$OUT" | grep -q -- "+EDITED LINE" && ok "diff shows the added line" \
  || bad "diff shows the added line"
echo "$OUT" | grep -q "2 line(s) differ" && ok "diff reports the change count" \
  || bad "diff reports the change count"
echo "$OUT" | grep -q "^rev: " && ok "diff hands back a usable rev" \
  || bad "diff hands back a usable rev"
rm -f d1.tmp d2.tmp
D1B=$(revof $ROOT/d.md)
$CFS diff $ROOT/d.md --since "$D1B" --until "$D1B" | grep -q "^UNCHANGED" \
  && ok "diff of a rev against itself reports UNCHANGED" \
  || bad "diff of a rev against itself reports UNCHANGED"
$CFS diff $ROOT/d.md --since "$D1B" --until "$D1B" | grep -q "^CHANGED" \
  && bad "unchanged output does not say CHANGED" || ok "unchanged output does not say CHANGED"

# A three-line file is above the fraction cap for any change at all -- by design it
# returns the file rather than a diff, since reading it whole is just as easy.
expect_ok_json "seed a small file" '{"content":"alpha\nbeta\ngamma\n"}' \
  $CFS write $ROOT/small.md --new --json
SREV=$(revof $ROOT/small.md)
expect_ok_json "change one line of it" '{"content":"alpha\nBETA\ngamma\n"}' \
  $CFS write $ROOT/small.md --rev "$SREV" --json
OUT=$($CFS diff $ROOT/small.md --since "$SREV")
echo "$OUT" | grep -q "BETA" && ok "small file returns whole content, not a diff" \
  || bad "small file returns whole content, not a diff"
echo "$OUT" | grep -qi "too much to read as a diff" \
  && ok "small file explains why it is not a diff" \
  || bad "small file explains why it is not a diff"
# A file rewritten wholesale should refuse rather than emit pages of noise.
D2=$(revof $ROOT/d.md)
python -c "print('\n'.join('old line %d'%i for i in range(120)))" > big.tmp
$CFS upload $ROOT/d.md --from big.tmp --rev "$D2" >/dev/null
D3=$(revof $ROOT/d.md)
python -c "print('\n'.join('new line %d'%i for i in range(120)))" > big2.tmp
$CFS upload $ROOT/d.md --from big2.tmp --rev "$D3" >/dev/null
OUT=$($CFS diff $ROOT/d.md --since "$D3")
echo "$OUT" | grep -qi "too much to read as a diff" \
  && ok "wholesale rewrite declines the diff" || bad "wholesale rewrite declines the diff"
echo "$OUT" | grep -q "new line 5" \
  && ok "declined diff returns the current file instead" \
  || bad "declined diff returns the current file instead"
echo "$OUT" | grep -q "^rev: " && ok "declined diff still hands back a usable rev" \
  || bad "declined diff still hands back a usable rev"
$CFS diff $ROOT/d.md --since "$D3" --full | grep -q -- "+new line 5" \
  && ok "--force overrides the cap" || bad "--force overrides the cap"
rm -f big.tmp big2.tmp

echo "=== content restored to an earlier state (x -> y -> x) ==="
# Identical content does not imply an identical rev, but it does mean the
# caller has already seen what's live: write/edit tolerate the stale rev and
# retry against the current one instead of rejecting.
expect_ok_json "seed the round-trip file" '{"content":"hello x world\n"}' \
  $CFS write $ROOT/abba.md --new --json
RA=$(revof $ROOT/abba.md)
printf 'x\n@@\ny\n' | $CFS edit $ROOT/abba.md --rev "$RA" --delim @@ >/dev/null
RB=$(revof $ROOT/abba.md)
printf 'y\n@@\nx\n' | $CFS edit $ROOT/abba.md --rev "$RB" --delim @@ >/dev/null
RC=$(revof $ROOT/abba.md)

[ "$RA" != "$RC" ] && ok "the round trip advanced the rev" || bad "the round trip advanced the rev"
[ "$(body $ROOT/abba.md)" = "hello x world" ] && ok "the round trip restored the content" \
  || bad "the round trip restored the content"

OUT=$($CFS diff $ROOT/abba.md --since "$RA")
echo "$OUT" | grep -q "NEW REV" \
  && ok "diff flags identical content with an advanced rev" \
  || bad "diff flags identical content with an advanced rev"
echo "$OUT" | grep -qi "stale" \
  && ok "diff says the old rev is stale" || bad "diff says the old rev is stale"
echo "$OUT" | grep -q "$RC" \
  && ok "diff hands over the usable current rev" \
  || bad "diff hands over the usable current rev"
# The old rev is content-identical to current, so the write is tolerated
# rather than rejected -- no need to go via diff's handed-over rev at all.
printf 'accepted\n' | $CFS write $ROOT/abba.md --rev "$RA" --stdin >/dev/null 2>&1 \
  && ok "a content-identical stale rev is tolerated, not rejected" \
  || bad "a content-identical stale rev is tolerated, not rejected"
body $ROOT/abba.md | grep -q "^accepted$" \
  && ok "the tolerated write actually landed" || bad "the tolerated write actually landed"

# And when the caller's rev IS current, say so without a spurious rev handover.
RD=$(revof $ROOT/abba.md)
OUT=$($CFS diff $ROOT/abba.md --since "$RD")
echo "$OUT" | grep -q "still the current rev" \
  && ok "an already-current rev is confirmed as such" \
  || bad "an already-current rev is confirmed as such"
echo "$OUT" | grep -q "NEW REV" && bad "no spurious new-rev warning" \
  || ok "no spurious new-rev warning"

echo "=== a rev from another file is refused ==="
# `rev:<id>` resolves globally, so a rev from another file downloads happily and
# would otherwise be rendered under the path the caller asked for.
FOREIGN=$(revof $ROOT/g2.md)
$CFS diff $ROOT/g1.md --since "$FOREIGN" 2>&1 | grep -qi "belongs to" \
  && ok "diff refuses a rev from another file" || bad "diff refuses a rev from another file"
$CFS diff $ROOT/g1.md --since "$FOREIGN" 2>&1 | grep -q "g2.md" \
  && ok "the refusal names the file the rev belongs to" \
  || bad "the refusal names the file the rev belongs to"
$CFS read $ROOT/g1.md --rev "$FOREIGN" 2>&1 | grep -qi "belongs to" \
  && ok "read --rev refuses a rev from another file" \
  || bad "read --rev refuses a rev from another file"
$CFS read $ROOT/g1.md --rev "$FOREIGN" 2>&1 | grep -q "delta" \
  && bad "the foreign file's content is never shown" \
  || ok "the foreign file's content is never shown"

echo "=== read --rev ==="
$CFS read $ROOT/d.md --rev "$D3" | grep -q "old line 5" \
  && ok "read --rev returns the historical content" \
  || bad "read --rev returns the historical content"
CURD=$(revof $ROOT/d.md)
$CFS read $ROOT/d.md --rev "$D3" | grep -q "$CURD" \
  && bad "read --rev withholds the current rev" || ok "read --rev withholds the current rev"
$CFS read $ROOT/d.md --rev "$D3" | grep -qi "cannot be used to write" \
  && ok "read --rev says it cannot license a write" \
  || bad "read --rev says it cannot license a write"

echo "=== head no longer harvests a rev (the case-status.md incident) ==="
# The failure this defends against: piping read through head to grab a rev
# while discarding the content the rev is supposed to certify. Content now
# comes before the rev, so head -3 on a multi-line file sees no rev at all.
expect_ok_json "seed a multi-line file" '{"content":"one\ntwo\nthree\nfour\nfive\n"}' \
  $CFS write $ROOT/head.md --new --json
HEADOUT=$($CFS read $ROOT/head.md | head -3)
echo "$HEADOUT" | grep -q "rev:" && bad "head -3 yields no rev" || ok "head -3 yields no rev"
FULLOUT=$($CFS read $ROOT/head.md)
echo "$FULLOUT" | grep -q "^rev: " && ok "the full read still discloses a rev" \
  || bad "the full read still discloses a rev"
echo "$FULLOUT" | grep -q "(5 line(s))" && ok "header states the total line count" \
  || bad "header states the total line count"
echo "$FULLOUT" | grep -qi "only valid if you read all" \
  && ok "rev line warns it is void without a full read" \
  || bad "rev line warns it is void without a full read"
# Dropbox keeps revision history per path across delete-and-recreate, so a fixed
# name would inherit revisions from previous runs and stop being single-revision.
ONCE="$ROOT/once-$$-$(date +%s).md"
expect_ok_json "single-revision file" '{"content":"only\n"}' $CFS write "$ONCE" --new --json
# --since has no default: the penultimate rev is a fact about the file's history
# with no relationship to what the caller has in context, so guessing it could
# report one changed line to someone whose whole picture was stale.
OUT=$($CFS diff "$ONCE" 2>&1)
if [ $? -eq 0 ]; then bad "diff without --since is refused"
elif echo "$OUT" | grep -qi -- "--since"; then ok "diff without --since is refused"
else bad "diff without --since is refused (got: $OUT)"; fi

echo "=== old_str mismatch diagnostics ==="
# old_str must genuinely fail to match: a substring of a line still matches, so
# these seeds differ from the file only in whitespace that spans a line break.
expect_ok_json "seed trailing-space file" '{"content":"foo   \nbar\n"}' \
  $CFS write $ROOT/ws1.md --new --json
echo '{"old_str":"foo\nbar","new_str":"z"}' \
  | $CFS edit $ROOT/ws1.md --rev "$(revof $ROOT/ws1.md)" 2>&1 \
  | grep -qi "trailing whitespace" \
  && ok "trailing-whitespace mismatch explained" || bad "trailing-whitespace mismatch explained"

expect_ok_json "seed indented file" '{"content":"    hello\n    world\n"}' \
  $CFS write $ROOT/ws2.md --new --json
echo '{"old_str":"hello\nworld","new_str":"z"}' \
  | $CFS edit $ROOT/ws2.md --rev "$(revof $ROOT/ws2.md)" 2>&1 \
  | grep -qi "indentation" \
  && ok "indentation mismatch explained" || bad "indentation mismatch explained"

expect_ok_json "seed typo file" '{"content":"the quick brown fox jumps\nnext line\n"}' \
  $CFS write $ROOT/ws3.md --new --json
echo '{"old_str":"the quick brwon fox jumps","new_str":"z"}' \
  | $CFS edit $ROOT/ws3.md --rev "$(revof $ROOT/ws3.md)" 2>&1 \
  | grep -qi "closest line" \
  && ok "near-miss suggests the closest line" || bad "near-miss suggests the closest line"

echo "=== history and restore (corrupt, then recover) ==="
GOOD=$(revof $ROOT/a.md)
GOODBODY=$(body $ROOT/a.md)
expect_ok_json "corrupt the file" '{"content": "CORRUPTED BY A BAD WRITE\n"}' \
  $CFS write $ROOT/a.md --rev "$GOOD" --json
body $ROOT/a.md | grep -q "CORRUPTED" && ok "corruption landed" || bad "corruption landed"
$CFS history $ROOT/a.md | grep -q "$GOOD" && ok "history lists the pre-corruption rev" \
  || bad "history lists the pre-corruption rev"
expect_ok "restore to the good rev" $CFS restore $ROOT/a.md --rev "$GOOD"
if [ "$(body $ROOT/a.md)" = "$GOODBODY" ]; then ok "restore recovered exact content"
else bad "restore recovered exact content"; fi
body $ROOT/a.md | grep -q "CORRUPTED" && bad "corruption gone" || ok "corruption gone"

echo "=== rev disclosure audit: every command, against the real rev value ==="
# A rev is evidence that a file has been read. Any command that hands one out
# without a read mints that evidence for free and voids read-before-write.
#
# These assert on the ACTUAL current rev string, never on formatting like
# "rev: ". An earlier version of this audit grepped for the prefix, so `diff`
# and `history` printed the live rev bare and passed anyway.
CUR=$(revof $ROOT/g1.md)
[ -n "$CUR" ] && ok "audit has a real rev to test against ($CUR)" \
  || bad "audit has a real rev to test against"

# withholds <label> <command...>  -- fails if the current rev appears in output
withholds() {
  local d="$1"; shift
  if "$@" 2>&1 | grep -q "$CUR"; then bad "$d withholds the current rev"
  else ok "$d withholds the current rev"; fi
}

withholds "list"        $CFS list $ROOT --depth 5
withholds "search"      $CFS search "freshlywritten" --path $ROOT
withholds "grep"        $CFS grep -r "alpha" $ROOT
withholds "history"     $CFS history $ROOT/g1.md
withholds "read --rev"  $CFS read $ROOT/g1.md --rev "$(prev_rev $ROOT/g1.md)"
# changes lists g1.md (it is new this run), so a withhold here is meaningful.
$CFS changes $ROOT --since 3h | grep -q "g1.md" && ok "changes lists a file changed this run" \
  || bad "changes lists a file changed this run"
withholds "changes"              $CFS changes $ROOT --since 3h
withholds "changes --json"       $CFS changes $ROOT --since 3h --json
withholds "changes --paths-only" $CFS changes $ROOT --since 3h --paths-only --json

# diff is deliberately NOT in that list. Passing --since <mine> means you hold
# that revision's content, so base+delta (or the whole file, in the oversized
# branch) leaves you knowing the current bytes -- which is the bar for a rev.
# Needs a file with two revisions, so build one rather than assuming.
expect_ok_json "seed a two-revision file" '{"content":"one\ntwo\n"}' \
  $CFS write $ROOT/two.md --new --json
TWO_OLD=$(revof $ROOT/two.md)
expect_ok_json "give it a second revision" '{"old_str":"two","new_str":"TWO"}' \
  $CFS edit $ROOT/two.md --rev "$TWO_OLD"
TWO_CUR=$(revof $ROOT/two.md)
$CFS diff $ROOT/two.md --since "$TWO_OLD" | grep -q "$TWO_CUR" \
  && ok "diff DISCLOSES the current rev (it shows you the current content)" \
  || bad "diff DISCLOSES the current rev (it shows you the current content)"
$CFS diff $ROOT/two.md --since "$TWO_CUR" | grep -q "^UNCHANGED" \
  && ok "no-change diff confirms your rev is still good" \
  || bad "no-change diff confirms your rev is still good"
# The misread that prompted this: a large diff skimmed as "all fine". The
# verdict must be unmissable at the top AND next to the rev at the bottom.
OUT=$($CFS diff $ROOT/two.md --since "$TWO_OLD")
echo "$OUT" | grep -q "^CHANGED" && ok "changed output leads with CHANGED" \
  || bad "changed output leads with CHANGED"
echo "$OUT" | grep -q "CHANGED since $TWO_OLD" \
  && ok "the verdict is repeated beside the rev" \
  || bad "the verdict is repeated beside the rev"

# A stale rev used to withhold the current one. It now DISCLOSES it, but only
# via the diff on stdout that earns it -- base plus delta reconstructs the file,
# the same bar `diff` already clears. An invented rev cannot be diffed against,
# so it still degrades to the plain re-read message.
STALE_OUT=$(echo '{"old_str":"alpha","new_str":"x"}' \
  | $CFS edit $ROOT/g1.md --rev 0123456789 2>&1)
echo "$STALE_OUT" | grep -q "$CUR" \
  && bad "an undiffable stale edit withholds the current rev" \
  || ok "an undiffable stale edit withholds the current rev"
echo "$STALE_OUT" | grep -qi "re-read" \
  && ok "stale edit error says to re-read" || bad "stale edit error says to re-read"
STALE_W=$(echo '{"content":"x"}' | $CFS write $ROOT/g1.md --rev 0123456789 --json 2>&1)
echo "$STALE_W" | grep -q "$CUR" \
  && bad "an undiffable stale write withholds the current rev" \
  || ok "an undiffable stale write withholds the current rev"

# The positive case: read must still hand out a usable rev, or the whole
# scheme is unusable rather than merely safe.
$CFS read $ROOT/g1.md | grep -q "$CUR" && ok "read discloses the current rev" \
  || bad "read discloses the current rev"

# history must still expose OLDER revs -- restore depends on them.
$CFS history $ROOT/g1.md | grep -q "rev:" \
  && ok "history still exposes older revs for restore" \
  || bad "history still exposes older revs for restore"

echo "=== --new conflict is diagnosed correctly (not as a stale rev) ==="
OUT=$(echo '{"content":"x"}' | $CFS write $ROOT/g1.md --new --json 2>&1)
echo "$OUT" | grep -qi "already exists" && ok "--new conflict says 'already exists'" \
  || bad "--new conflict says 'already exists' (got: $OUT)"
echo "$OUT" | grep -qi "stale\|changed since you read" \
  && bad "--new conflict does not misdiagnose as stale" \
  || ok "--new conflict does not misdiagnose as stale"
body $ROOT/g1.md | grep -q "alpha" && ok "--new conflict wrote nothing" \
  || bad "--new conflict wrote nothing"
python -c "open('bin1.tmp','wb').write(b'zz')"
$CFS upload $ROOT/g1.md --from bin1.tmp --new 2>&1 | grep -qi "already exists" \
  && ok "upload --new conflict diagnosed the same way" \
  || bad "upload --new conflict diagnosed the same way"
rm -f bin1.tmp

echo "=== restore withholds the new rev ==="
R_OUT=$($CFS restore $ROOT/g1.md --rev "$(revof $ROOT/g1.md)" 2>&1)
echo "$R_OUT" | grep -q "new rev:" && bad "restore withholds the new rev" \
  || ok "restore withholds the new rev"
echo "$R_OUT" | grep -qi "read" && ok "restore tells you to read" || bad "restore tells you to read"

echo "=== a real stale rev carries the diff that resolves it ==="
# The diff goes to STDOUT and the message to STDERR: the report ends in a rev,
# and a harness truncating stderr must not be able to hand over that rev while
# losing the content backing it. Both streams are checked in isolation below.
printf 'alpha\nbeta\ngamma\n' | $CFS write $ROOT/race.md --new >/dev/null
RACE=$(revof $ROOT/race.md)
printf 'alpha\nBETA CHANGED\ngamma\n' | $CFS write $ROOT/race.md --rev "$RACE" >/dev/null
RACE_NEW=$(revof $ROOT/race.md)

for verb in write edit delete; do
  case $verb in
    write)  OUT_F=$(printf 'mine\n' | $CFS write $ROOT/race.md --rev "$RACE" 2>/dev/null) ;;
    edit)   OUT_F=$(printf '<<<<<<< SEARCH\nalpha\n=======\nA\n>>>>>>> REPLACE\n' \
              | $CFS edit $ROOT/race.md --rev "$RACE" 2>/dev/null) ;;
    delete) OUT_F=$($CFS delete $ROOT/race.md --rev "$RACE" 2>/dev/null) ;;
  esac
  echo "$OUT_F" | grep -q "BETA CHANGED" \
    && ok "stale $verb puts the diff on stdout" || bad "stale $verb puts the diff on stdout"
  echo "$OUT_F" | grep -q "$RACE_NEW" \
    && ok "stale $verb hands over the current rev" \
    || bad "stale $verb hands over the current rev"
done

# stderr alone must be safe: the message, and no rev.
ERR_ONLY=$(printf 'mine\n' | $CFS write $ROOT/race.md --rev "$RACE" 2>&1 >/dev/null)
echo "$ERR_ONLY" | grep -qi "stale rev" && ok "stderr carries the error" \
  || bad "stderr carries the error"
echo "$ERR_ONLY" | grep -q "$RACE_NEW" \
  && bad "stderr alone never carries a rev" || ok "stderr alone never carries a rev"
echo "$ERR_ONLY" | grep -q "stdout" && ok "the error says where the diff is" \
  || bad "the error says where the diff is"

# The rev handed over must actually work, or the whole exercise is theatre.
printf 'resolved\n' | $CFS write $ROOT/race.md --rev "$RACE_NEW" >/dev/null 2>&1 \
  && ok "the disclosed rev completes the retry" || bad "the disclosed rev completes the retry"

# delete says to re-confirm, not to re-apply a change it does not have.
DEL_ERR=$($CFS delete $ROOT/race.md --rev "$RACE" 2>&1 >/dev/null)
echo "$DEL_ERR" | grep -qi "still mean to delete" \
  && ok "stale delete asks you to re-confirm" || bad "stale delete asks you to re-confirm"

# Binaries have no diff to show, so they point at download, which reports a rev.
# The two payloads must differ: Dropbox dedupes a content-identical upload and
# returns the same rev, so re-uploading the same bytes never goes stale.
python -c "open('stale.tmp','wb').write(bytes(range(256)))"
python -c "open('stale2.tmp','wb').write(bytes(range(255,-1,-1)))"
$CFS upload $ROOT/blob2.bin --from stale.tmp --new >/dev/null 2>&1
BREV=$($CFS download $ROOT/blob2.bin --to out2.tmp 2>/dev/null | sed -n 's/^rev: \([a-z0-9]*\).*/\1/p')
$CFS upload $ROOT/blob2.bin --from stale2.tmp --rev "$BREV" >/dev/null 2>&1
BIN_ERR=$($CFS upload $ROOT/blob2.bin --from stale.tmp --rev "$BREV" 2>&1 >/dev/null)
echo "$BIN_ERR" | grep -qi "binary file" \
  && ok "stale binary upload says there is no diff" \
  || bad "stale binary upload says there is no diff"
echo "$BIN_ERR" | grep -q "cfs download" \
  && ok "stale binary upload points at download" \
  || bad "stale binary upload points at download"
rm -f stale.tmp stale2.tmp out2.tmp

echo "=== retired flag spellings are refused by name ==="
# Each collided with the same flag meaning something else elsewhere. They stay
# registered only so the refusal can name the replacement -- a silently-working
# alias would teach the collision rather than retire it.
RD1=$(revof $ROOT/two.md)
expect_err "diff --from names --since" "renamed to --since" \
  $CFS diff $ROOT/two.md --from "$RD1"
expect_err "diff --to names --until" "renamed to --until" \
  $CFS diff $ROOT/two.md --since "$RD1" --to "$RD1"
expect_err "diff --force names --full" "renamed to --full" \
  $CFS diff $ROOT/two.md --since "$RD1" --force
expect_err "search --max names --limit" "renamed to --limit" \
  $CFS search alpha --path $ROOT --max 5
# The refusal must explain itself, not just redirect.
$CFS diff $ROOT/two.md --from "$RD1" 2>&1 | grep -qi "names a local file on upload" \
  && ok "the refusal says why the name was taken" \
  || bad "the refusal says why the name was taken"
# Nothing ran: a refused spelling must not half-execute the command.
$CFS diff $ROOT/two.md --from "$RD1" 2>&1 | grep -q "^CHANGED\|^UNCHANGED" \
  && bad "a refused spelling produces no diff" || ok "a refused spelling produces no diff"
# Abbreviations are off, so --f cannot resolve to a retired flag either.
$CFS diff $ROOT/two.md --f "$RD1" 2>&1 | grep -qi "ambiguous" \
  && bad "abbreviations do not surface retired flags" \
  || ok "abbreviations do not surface retired flags"
# And the new spellings work.
expect_ok "search --limit runs" $CFS search alpha --path $ROOT --limit 5

echo "=== protected roots ==="
expect_err "delete /memory refused" "Refusing to delete" $CFS delete /memory --force
expect_err "rename /memory refused" "Refusing to rename" $CFS rename /memory /memory-old
expect_err "delete / refused" "Refusing to delete" $CFS delete / --force
$CFS list / --depth 1 | grep -q "/memory" && ok "/memory still intact" \
  || bad "/memory still intact"
expect_ok_json "entries inside /memory are still deletable" '{"content":"tmp\n"}' \
  $CFS write /memory/_probe.md --new --json
expect_ok "delete an entry inside /memory" \
  $CFS delete /memory/_probe.md --rev "$(revof /memory/_probe.md)"

echo "=== nested paths and rename ==="
expect_ok_json "write into a nested path" '{"content":"nested\n"}' \
  $CFS write $ROOT/sub/b.md --new --json
$CFS list $ROOT --depth 5 | grep -q "b.md" && ok "parent dir created implicitly" \
  || bad "parent dir created implicitly"
expect_ok "rename" $CFS rename $ROOT/sub/b.md $ROOT/sub/c.md
$CFS list $ROOT --depth 5 | grep -q "c.md" && ok "rename took effect" \
  || bad "rename took effect"
$CFS list $ROOT --depth 5 | grep -q "b.md" && bad "old name gone" || ok "old name gone"

echo "=== copy ==="
expect_ok "copy" $CFS copy $ROOT/a.md $ROOT/a-copy.md
$CFS list $ROOT --depth 5 | grep -q "a-copy.md" && ok "copy took effect" || bad "copy took effect"
expect_err "copy onto existing path" "conflict" $CFS copy $ROOT/a.md $ROOT/a-copy.md

echo "=== upload / download (binary) ==="
python -c "open('bin.tmp','wb').write(bytes(range(256))*8)"
expect_ok "upload binary" $CFS upload $ROOT/blob.bin --from bin.tmp --new
expect_err "upload overwrite without rev" "without --rev" \
  $CFS upload $ROOT/blob.bin --from bin.tmp
expect_ok "download binary" $CFS download $ROOT/blob.bin --to out.tmp
if cmp -s bin.tmp out.tmp; then ok "binary round-trips byte-identical"
else bad "binary round-trips byte-identical"; fi
expect_err "upload from missing local file" "Could not read local file" \
  $CFS upload $ROOT/x.bin --from ./nope.tmp --new

echo "=== search ==="
$CFS search "CORRUPTED" --path $ROOT >/dev/null 2>&1 && ok "search runs" || bad "search runs"
$CFS search "a-copy" --path $ROOT --names-only 2>&1 | grep -qi "match\|No matches" \
  && ok "filename search runs" || bad "filename search runs"

echo "=== traversal ==="
expect_err "path traversal refused" "\.\." $CFS read "$ROOT/../../etc/passwd"

echo "=== delete ==="
expect_ok "delete nested file" $CFS delete $ROOT/sub/c.md --rev "$(revof $ROOT/sub/c.md)"
expect_err "delete without rev" "without --rev" $CFS delete $ROOT/a-copy.md
REV=$(revof $ROOT/a-copy.md)
expect_ok "delete with rev" $CFS delete $ROOT/a-copy.md --rev "$REV"
expect_err "read after delete" "not_found\|does not exist" $CFS read $ROOT/a-copy.md

echo "=== changes sees deletions, including a deleted folder's files ==="
expect_ok_json "seed a file in a folder" '{"content":"doomed\n"}' \
  $CFS write $ROOT/fold/x.md --new --json
expect_ok "delete the folder" $CFS delete $ROOT/fold --force
OUT=$($CFS changes $ROOT --since 3h --json)
echo "$OUT" | python -c 'import json,sys; f={r["path"].lower():r for r in json.load(sys.stdin)["files"]}; r=f.get("'"${ROOT,,}"'/a-copy.md"); sys.exit(0 if r and r["status"]=="deleted" else 1)' \
  && ok "changes reports a deleted file" || bad "changes reports a deleted file"
echo "$OUT" | python -c 'import json,sys; f={r["path"].lower():r for r in json.load(sys.stdin)["files"]}; r=f.get("'"${ROOT,,}"'/fold/x.md"); sys.exit(0 if r and r["status"]=="deleted" else 1)' \
  && ok "changes reports a file inside a deleted folder" \
  || bad "changes reports a file inside a deleted folder"

echo "=== cleanup ==="
expect_ok "delete tree with --force" $CFS delete $ROOT --force
rm -f bin.tmp out.tmp bin0.tmp

echo
echo "passed: $pass   failed: $fail"
[ "$fail" -eq 0 ]
