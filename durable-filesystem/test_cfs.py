#!/usr/bin/env python3
"""Offline tests for the logic that does not need Dropbox."""

import contextlib
import io
import itertools
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
import urllib.error
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin"))

import cfs  # noqa: E402


class TestNormalise(unittest.TestCase):
    def test_adds_leading_slash(self):
        self.assertEqual(cfs.normalise("memory/INDEX.md"), "/memory/INDEX.md")

    def test_collapses_redundant_separators(self):
        self.assertEqual(cfs.normalise("//memory///a.md"), "/memory/a.md")
        self.assertEqual(cfs.normalise("/memory/./a.md"), "/memory/a.md")

    def test_rejects_traversal(self):
        for bad in ("/memory/../../secrets", "/memory/..", "../x"):
            with self.assertRaises(cfs.CfsError):
                cfs.normalise(bad)

    def test_rejects_url_encoded_traversal(self):
        with self.assertRaises(cfs.CfsError):
            cfs.normalise("/memory/%2e%2e/secrets")

    def test_root_maps_to_empty_api_path(self):
        self.assertEqual(cfs.api_path("/"), "")
        self.assertEqual(cfs.api_path("/memory"), "/memory")


class TestApplyReplacement(unittest.TestCase):
    def test_unique_match_replaced(self):
        self.assertEqual(
            cfs.apply_replacement("alpha beta gamma", "beta", "delta", "/f"),
            "alpha delta gamma",
        )

    def test_no_match_raises(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.apply_replacement("alpha", "zeta", "x", "/f")
        self.assertIn("did not appear verbatim", str(ctx.exception))

    def test_ambiguous_match_raises_with_line_numbers(self):
        text = "todo\nkeep\ntodo\n"
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.apply_replacement(text, "todo", "done", "/f")
        message = str(ctx.exception)
        self.assertIn("appears 2 times", message)
        self.assertIn("lines 1, 3", message)

    def test_multiline_old_str(self):
        text = "a\nb\nc\n"
        self.assertEqual(cfs.apply_replacement(text, "a\nb", "z", "/f"), "z\nc\n")

    def test_ambiguity_error_mentions_the_all_escape(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.apply_replacement("x\nx\n", "x", "y", "/f")
        self.assertIn("--all", str(ctx.exception))

    def test_replace_all_replaces_every_occurrence(self):
        self.assertEqual(
            cfs.apply_replacement("x\nkeep\nx\n", "x", "y", "/f", replace_all=True),
            "y\nkeep\ny\n",
        )

    def test_replace_all_still_requires_a_match(self):
        with self.assertRaises(cfs.CfsError):
            cfs.apply_replacement("abc", "zzz", "y", "/f", replace_all=True)


class TestRetryPolicy(unittest.TestCase):
    def _exc(self, code, headers=None):
        return urllib.error.HTTPError(
            "https://x", code, "err", headers or {}, None
        )

    def test_write_contention_is_retried(self):
        body = '{"error": {".tag": "too_many_write_operations"}}'
        self.assertIsNotNone(cfs._retry_after(self._exc(429), body, 0))

    def test_rate_limit_is_retried(self):
        self.assertIsNotNone(cfs._retry_after(self._exc(429), "rate_limit", 0))

    def test_503_is_retried(self):
        self.assertIsNotNone(cfs._retry_after(self._exc(503), "", 0))

    def test_conflict_is_not_retried(self):
        body = '{"error": {".tag": "path", "reason": {".tag": "conflict"}}}'
        self.assertIsNone(cfs._retry_after(self._exc(409), body, 0))

    def test_auth_failure_is_not_retried(self):
        self.assertIsNone(cfs._retry_after(self._exc(401), "missing_scope", 0))

    def test_gives_up_after_max_retries(self):
        self.assertIsNone(
            cfs._retry_after(self._exc(429), "too_many_write_operations", cfs.MAX_RETRIES)
        )

    def test_honours_retry_after_header(self):
        exc = self._exc(429, {"Retry-After": "3"})
        self.assertEqual(cfs._retry_after(exc, "too_many_", 0), 3.0)

    def test_honours_retry_after_in_body(self):
        body = '{"error": {".tag": "too_many_write_operations"}, "retry_after": 7}'
        self.assertEqual(cfs._retry_after(self._exc(429), body, 0), 7.0)

    def test_caps_absurd_retry_after(self):
        exc = self._exc(429, {"Retry-After": "9999"})
        self.assertEqual(cfs._retry_after(exc, "too_many_", 0), 30.0)

    def test_backoff_grows_and_is_jittered(self):
        delays = [
            cfs._retry_after(self._exc(429), "too_many_", n) for n in range(4)
        ]
        self.assertTrue(all(d is not None for d in delays))
        # Jitter must make identical attempts diverge, or parallel callers
        # resynchronise and collide again on the same instant.
        repeats = {cfs._retry_after(self._exc(429), "too_many_", 2) for _ in range(20)}
        self.assertGreater(len(repeats), 1)


class TestProtectedRoots(unittest.TestCase):
    def test_memory_root_cannot_be_deleted(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.guard_protected("/memory", "delete")
        self.assertIn("Refusing to delete", str(ctx.exception))

    def test_trailing_slash_still_protected(self):
        with self.assertRaises(cfs.CfsError):
            cfs.guard_protected("/memory/", "delete")

    def test_entries_inside_memory_are_not_protected(self):
        cfs.guard_protected("/memory/hawaii.md", "delete")
        cfs.guard_protected("/memory/tack/INDEX.md", "delete")

    def test_similarly_named_paths_are_not_protected(self):
        cfs.guard_protected("/memory-old", "rename")
        cfs.guard_protected("/memories", "delete")


class TestFormatting(unittest.TestCase):
    def test_numbered_is_one_indexed_and_tab_separated(self):
        self.assertEqual(cfs.numbered("x\ny"), "     1\tx\n     2\ty")

    def test_numbered_respects_start_offset(self):
        self.assertEqual(cfs.numbered("x", start=10), "    10\tx")

    def test_human_size(self):
        self.assertEqual(cfs.human_size(512), "512B")
        self.assertEqual(cfs.human_size(2048), "2.0K")
        self.assertEqual(cfs.human_size(5 * 1024 * 1024), "5.0M")


class TestReadPayload(unittest.TestCase):
    """stdin is replaced with a StringIO; isatty() is False on those, as in a pipe."""

    def _stdin(self, text):
        sys.stdin = io.StringIO(text)
        self.addCleanup(setattr, sys, "stdin", sys.__stdin__)

    def test_parses_object(self):
        self._stdin('{"old_str": "a", "new_str": "b"}')
        payload = cfs.read_payload(("old_str", "new_str"), "example")
        self.assertEqual(payload["old_str"], "a")

    def test_escaped_newlines_become_real_newlines(self):
        self._stdin('{"content": "one\\ntwo\\n"}')
        self.assertEqual(cfs.read_payload(("content",), "ex")["content"], "one\ntwo\n")

    def test_embedded_quotes_and_backslashes_survive(self):
        self._stdin(r'{"content": "say \"hi\" and \\ done"}')
        self.assertEqual(
            cfs.read_payload(("content",), "ex")["content"], 'say "hi" and \\ done'
        )

    def test_malformed_json_raises_clean_error(self):
        self._stdin('{"old_str": "unterminated}')
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.read_payload(("old_str",), "example")
        self.assertIn("Could not parse stdin as JSON", str(ctx.exception))

    def test_missing_key_raises(self):
        self._stdin('{"old_str": "a"}')
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.read_payload(("old_str", "new_str"), "example")
        self.assertIn("new_str", str(ctx.exception))

    def test_non_string_value_raises(self):
        self._stdin('{"content": 42}')
        with self.assertRaises(cfs.CfsError):
            cfs.read_payload(("content",), "example")

    def test_empty_stdin_raises(self):
        self._stdin("   ")
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.read_payload(("content",), "example")
        self.assertIn("Empty stdin", str(ctx.exception))

    def test_array_rejected(self):
        self._stdin("[1, 2]")
        with self.assertRaises(cfs.CfsError):
            cfs.read_payload(("content",), "example")


def pairs(blocks):
    return [(b.old, b.new) for b in blocks]


def block(old, new):
    return f"<<<<<<< SEARCH\n{old}\n=======\n{new}\n>>>>>>> REPLACE\n"


class TestSearchReplace(unittest.TestCase):
    def parse(self, text, tag=None):
        return cfs.parse_search_replace(text, tag)

    def only_error(self, raw):
        (parsed,) = self.parse(raw)
        self.assertIsNotNone(parsed.error)
        return parsed.error

    def test_single_block(self):
        self.assertEqual(pairs(self.parse(block("old", "new"))), [("old", "new")])

    def test_multiline_sides(self):
        raw = "<<<<<<< SEARCH\na\nb\n=======\nA\nB\n>>>>>>> REPLACE\n"
        self.assertEqual(pairs(self.parse(raw)), [("a\nb", "A\nB")])

    def test_several_blocks_parse_in_order(self):
        raw = block("a", "A") + block("b", "B")
        self.assertEqual(pairs(self.parse(raw)), [("a", "A"), ("b", "B")])

    def test_empty_replace_is_a_deletion(self):
        raw = "<<<<<<< SEARCH\ngone\n=======\n>>>>>>> REPLACE\n"
        self.assertEqual(pairs(self.parse(raw)), [("gone", "")])

    def test_content_with_shell_and_json_hostile_chars(self):
        raw = block('say "hi" $HOME `x` \\ done', "new")
        self.assertEqual(self.parse(raw)[0].old, 'say "hi" $HOME `x` \\ done')

    def test_setext_heading_underline_is_not_a_divider(self):
        # Markdown H1 underlines are '=' runs; only exactly seven counts.
        raw = "<<<<<<< SEARCH\nTitle\n=====\n=========\n=======\nnew\n>>>>>>> REPLACE\n"
        self.assertEqual(pairs(self.parse(raw)), [("Title\n=====\n=========", "new")])

    def test_repeated_divider_as_a_closer_is_rejected(self):
        # The exact mistake seen in the wild: closing the block by repeating
        # the separator instead of using the REPLACE marker.
        raw = "<<<<<<< SEARCH\nold\n=======\nnew\n=======\n>>>>>>> REPLACE\n"
        error = self.only_error(raw)
        self.assertIn("second", error)
        self.assertIn("do not repeat the divider", error)

    def test_missing_divider_is_rejected(self):
        self.assertIn("without a", self.only_error("<<<<<<< SEARCH\nold\n>>>>>>> REPLACE\n"))

    def test_unclosed_block_is_rejected(self):
        self.assertIn("never closed", self.only_error("<<<<<<< SEARCH\nold\n=======\nnew\n"))

    def test_nested_start_is_rejected(self):
        raw = "<<<<<<< SEARCH\na\n=======\nA\n<<<<<<< SEARCH\n"
        first = self.parse(raw)[0]
        self.assertIn("never closed", first.error)

    def test_a_bad_block_does_not_hide_the_ones_after_it(self):
        # Resynchronising on the next opening marker is what lets one report
        # cover every block, so the retry fixes them all at once.
        raw = (
            block("a", "A")
            + "<<<<<<< SEARCH\nb\n=======\nB\n=======\n"
            + block("c", "C")
        )
        parsed = self.parse(raw)
        self.assertEqual(len(parsed), 3)
        self.assertIsNone(parsed[0].error)
        self.assertIn("line 10", parsed[1].error)
        self.assertEqual((parsed[2].old, parsed[2].new, parsed[2].error), ("c", "C", None))

    def test_divider_closers_on_every_block_are_each_reported(self):
        raw = (
            "<<<<<<< SEARCH\na\n=======\nA\n=======\n"
            "<<<<<<< SEARCH\nb\n=======\nB\n=======\n"
        )
        parsed = self.parse(raw)
        self.assertEqual(len(parsed), 2)
        self.assertTrue(all("do not repeat the divider" in b.error for b in parsed))

    def test_a_missing_divider_does_not_swallow_the_next_block(self):
        raw = "<<<<<<< SEARCH\na\n" + block("b", "B")
        parsed = self.parse(raw)
        self.assertIn("opens another block", parsed[0].error)
        self.assertEqual(pairs(parsed[1:]), [("b", "B")])

    def test_no_block_at_all_is_rejected(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            self.parse("just some text\n")
        self.assertIn("No SEARCH/REPLACE block", str(ctx.exception))


class TestSearchReplaceTag(unittest.TestCase):
    TAG = "@@X@@"

    def test_tagged_markers_parse(self):
        raw = (
            f"<<<<<<< SEARCH {self.TAG}\nold\n======= {self.TAG}\nnew\n"
            f">>>>>>> REPLACE {self.TAG}\n"
        )
        self.assertEqual(pairs(cfs.parse_search_replace(raw, self.TAG)), [("old", "new")])

    def test_untagged_markers_inside_content_are_literal(self):
        # The whole point: a file containing real conflict markers can still be
        # edited, because only the tagged lines are structural.
        raw = (
            f"<<<<<<< SEARCH {self.TAG}\n"
            "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> branch\n"
            f"======= {self.TAG}\nresolved\n>>>>>>> REPLACE {self.TAG}\n"
        )
        (parsed,) = cfs.parse_search_replace(raw, self.TAG)
        old, new = parsed.old, parsed.new
        self.assertEqual(old, "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> branch")
        self.assertEqual(new, "resolved")

    def test_tagged_mode_ignores_untagged_blocks_entirely(self):
        raw = "<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n"
        with self.assertRaises(cfs.CfsError):
            cfs.parse_search_replace(raw, self.TAG)


class TestApplyEdits(unittest.TestCase):
    TEXT = "alpha\nbeta\ngamma\n"

    def apply(self, edits, text=TEXT, **kwargs):
        return cfs.apply_edits(text, [cfs.EditBlock(o, n) for o, n in edits], "/f", **kwargs)

    def refusal(self, edits, **kwargs):
        with self.assertRaises(cfs.CfsError) as ctx:
            self.apply(edits, **kwargs)
        return str(ctx.exception)

    def test_every_block_applies(self):
        self.assertEqual(
            self.apply([("alpha", "ONE"), ("gamma", "THREE")]), "ONE\nbeta\nTHREE\n"
        )

    def test_a_later_block_matches_what_an_earlier_one_wrote(self):
        self.assertEqual(self.apply([("beta", "BETA"), ("BETA", "B2")]), "alpha\nB2\ngamma\n")

    def test_one_miss_refuses_the_whole_batch_and_reports_every_block(self):
        message = self.refusal([("alpha", "ONE"), ("zeta", "Z"), ("gamma", "THREE")])
        self.assertIn("1 of 3 blocks failed", message)
        self.assertIn("block 1: OK, matched line 1", message)
        self.assertIn("block 2: FAILED. No replacement performed", message)
        self.assertIn("block 3: OK, matched line 3", message)
        self.assertIn("resend all 3", message)

    def test_text_removed_by_an_earlier_block_says_so(self):
        message = self.refusal([("alpha\nbeta", "AB"), ("beta", "B")])
        self.assertIn("an earlier block in this call changed or removed it", message)

    def test_diagnostics_are_indented_under_their_block_without_trailing_spaces(self):
        message = self.refusal([("alpha", "ONE"), ("beta ", "B")])
        self.assertIn("block 2: FAILED.", message)
        self.assertIn("\n      The text matches once trailing whitespace", message)
        self.assertFalse(any(line != line.rstrip() for line in message.split("\n")))

    def test_ambiguity_is_judged_against_the_text_at_that_point(self):
        message = self.refusal([("alpha", "gamma"), ("gamma", "G")])
        self.assertIn("appears 2 times", message)

    def test_replace_all_applies_to_every_block(self):
        text = "x\ny\nx\ny\n"
        self.assertEqual(
            self.apply([("x", "X"), ("y", "Y")], text=text, replace_all=True), "X\nY\nX\nY\n"
        )

    def test_a_single_edit_keeps_the_plain_error(self):
        message = self.refusal([("zeta", "Z")])
        self.assertTrue(message.startswith("No replacement performed"))
        self.assertNotIn("block 1", message)

    def test_identical_old_and_new_is_a_failed_block(self):
        self.assertIn("identical", self.refusal([("alpha", "ONE"), ("beta", "beta")]))

    def test_blocks_that_cancel_out_write_nothing(self):
        self.assertIn("no change", self.refusal([("alpha", "A"), ("A", "alpha")]))

    def test_syntax_errors_join_the_report_and_bring_the_example_once(self):
        raw = block("alpha", "ONE") + "<<<<<<< SEARCH\nbeta\n=======\nB\n=======\n"
        edits = cfs.parse_search_replace(raw)
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.apply_edits(self.TEXT, edits, "/f", syntax_help=cfs.SR_EXAMPLE)
        message = str(ctx.exception)
        self.assertIn("block 1: OK", message)
        self.assertIn("block 2: FAILED. The block starting on line 6", message)
        self.assertEqual(message.count(cfs.SR_EXAMPLE), 1)


class TestMarkerDetection(unittest.TestCase):
    def test_detects_conflict_markers_in_a_file(self):
        self.assertTrue(cfs.file_has_marker_lines("a\n<<<<<<< HEAD\nb\n"))
        self.assertTrue(cfs.file_has_marker_lines("a\n=======\nb\n"))
        self.assertTrue(cfs.file_has_marker_lines("a\n>>>>>>> branch\n"))

    def test_ordinary_markdown_is_not_flagged(self):
        self.assertFalse(cfs.file_has_marker_lines("# Title\n\n- a\n- b\n"))

    def test_setext_headings_are_not_flagged(self):
        # Only exactly seven '=' is structural, so real headings pass.
        self.assertFalse(cfs.file_has_marker_lines("Title\n=====\n\nBody\n"))
        self.assertFalse(cfs.file_has_marker_lines("Title\n==========\n"))

    def test_exactly_seven_equals_is_flagged(self):
        self.assertTrue(cfs.file_has_marker_lines("Title\n=======\n"))


class TestReadDelimited(unittest.TestCase):
    def _stdin(self, text):
        sys.stdin = io.StringIO(text)
        self.addCleanup(setattr, sys, "stdin", sys.__stdin__)

    def test_splits_on_the_marker_line(self):
        self._stdin("old line\n@@\nnew line\n")
        self.assertEqual(cfs.read_delimited("@@"), ("old line", "new line"))

    def test_multiline_both_sides(self):
        self._stdin("a\nb\n@@\nc\nd\n")
        self.assertEqual(cfs.read_delimited("@@"), ("a\nb", "c\nd"))

    def test_empty_new_side_is_a_deletion(self):
        self._stdin("gone\n@@\n")
        self.assertEqual(cfs.read_delimited("@@"), ("gone", ""))

    def test_content_needing_json_escapes_passes_through_untouched(self):
        raw = 'say "hi" $HOME `now` \\ done\n@@\nreplaced\n'
        self._stdin(raw)
        old, new = cfs.read_delimited("@@")
        self.assertEqual(old, 'say "hi" $HOME `now` \\ done')
        self.assertEqual(new, "replaced")

    def test_marker_must_be_a_whole_line(self):
        # "@@" inside a line is content, not a delimiter.
        self._stdin("prefix @@ suffix\n@@\nnew\n")
        self.assertEqual(cfs.read_delimited("@@"), ("prefix @@ suffix", "new"))

    def test_missing_delimiter_raises(self):
        self._stdin("no marker here\n")
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.read_delimited("@@")
        self.assertIn("not found", str(ctx.exception))

    def test_duplicate_delimiter_raises_with_line_numbers(self):
        self._stdin("a\n@@\nb\n@@\nc\n")
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.read_delimited("@@")
        message = str(ctx.exception)
        self.assertIn("appears 2 times", message)
        self.assertIn("lines 2, 4", message)

    def test_empty_delimiter_is_rejected(self):
        # A blank marker would match the empty final element every heredoc
        # produces, so it can never be unique. Reject it by name rather than
        # letting it fail as a confusing duplicate.
        self._stdin("old\n\nnew\n")
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.read_delimited("")
        self.assertIn("must not be empty", str(ctx.exception))


class TestNoFileIndirection(unittest.TestCase):
    """old_str must be generated inline; reading it from a file would defeat
    the proof-of-knowledge that matching on old_str exists to provide."""

    def test_edit_parser_has_no_old_or_new_flags(self):
        parser = cfs.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["edit", "/f", "--rev", "r", "--old", "a", "--new", "b"])

    def test_write_content_flag_does_not_read_files(self):
        args = cfs.build_parser().parse_args(
            ["write", "/f", "--new", "--content", "@/etc/passwd"]
        )
        self.assertEqual(args.content, "@/etc/passwd")  # literal, not a file read


class TestRetiredFlags(unittest.TestCase):
    """Old spellings parse, then are refused by name. They collided with the same
    flag meaning something else elsewhere, and a working alias would teach that."""

    def _args(self, argv):
        return cfs.build_parser().parse_args(argv)

    def test_new_spellings_carry_the_values(self):
        args = self._args(["diff", "/f", "--since", "r1", "--until", "r2", "--full"])
        self.assertEqual(args.from_rev, "r1")
        self.assertEqual(args.to_rev, "r2")
        self.assertTrue(args.full)
        cfs.reject_retired_flags(args)  # nothing retired was passed

    def test_each_retired_spelling_names_its_replacement(self):
        for argv, expected in (
            (["diff", "/f", "--from", "r1"], "--since"),
            (["diff", "/f", "--since", "r1", "--to", "r2"], "--until"),
            (["diff", "/f", "--since", "r1", "--force"], "--full"),
            (["search", "q", "--max", "5"], "--limit"),
        ):
            with self.assertRaises(cfs.CfsError) as ctx:
                cfs.reject_retired_flags(self._args(argv))
            self.assertIn(expected, str(ctx.exception), argv)

    def test_missing_since_is_a_cfserror_not_a_parser_exit(self):
        # argparse `required` would fire before cmd_diff runs, which would stop
        # the retired --from from ever being named.
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.cmd_diff(self._args(["diff", "/f"]))
        self.assertIn("--since", str(ctx.exception))

    def test_abbreviations_are_off_so_retired_flags_stay_hidden(self):
        with self.assertRaises(SystemExit):
            self._args(["diff", "/f", "--f", "r1"])


class TestStaleRevError(unittest.TestCase):
    """The diff rides on .stdout, never in the message: it ends in a rev, and a
    rev must not reach the caller without the content backing it."""

    def _with_report(self, report):
        original = cfs.diff_report
        cfs.diff_report = lambda *a, **k: report
        self.addCleanup(setattr, cfs, "diff_report", original)

    def _raising(self, exc):
        original = cfs.diff_report
        def boom(*a, **k):
            raise exc
        cfs.diff_report = boom
        self.addCleanup(setattr, cfs, "diff_report", original)

    def test_report_goes_to_stdout_not_the_message(self):
        self._with_report("CHANGED: ...\nrev: r9")
        err = cfs.stale_rev_error("/memory/a.md", "r1", "write")
        self.assertEqual(err.stdout, "CHANGED: ...\nrev: r9")
        self.assertNotIn("r9", str(err))
        self.assertIn("stdout", str(err))

    def test_delete_asks_to_reconfirm_not_to_reapply(self):
        self._with_report("CHANGED: ...")
        self.assertIn("still mean to delete", str(cfs.stale_rev_error("/a.md", "r1", "delete")))

    def test_binary_paths_point_at_download_and_carry_no_payload(self):
        err = cfs.stale_rev_error("/memory/chart.png", "r1", "upload")
        self.assertIsNone(err.stdout)
        self.assertIn("cfs download", str(err))

    def test_a_failing_diff_never_replaces_the_error(self):
        self._raising(cfs.CfsError("Path does not exist."))
        err = cfs.stale_rev_error("/memory/a.md", "r1", "write")
        self.assertIsNone(err.stdout)
        self.assertIn("Stale rev", str(err))
        self.assertIn("Re-read", str(err))

    def test_non_utf8_content_degrades_too(self):
        # The suffix list cannot catch a latin-1 .log; diff_report reports it.
        self._with_report("/memory/a.log is not text at one of these revisions; cannot diff.")
        err = cfs.stale_rev_error("/memory/a.log", "r1", "write")
        self.assertIsNone(err.stdout)
        self.assertIn("Re-read", str(err))

    def test_plain_errors_carry_no_payload(self):
        self.assertIsNone(cfs.CfsError("boom").stdout)


class TestCheckRevBelongs(unittest.TestCase):
    """`rev:<id>` resolves globally, so a rev from another file downloads fine."""

    def test_matching_path_passes(self):
        cfs.check_rev_belongs({"path_display": "/memory/a.md"}, "/memory/a.md", "r1")

    def test_case_differences_pass(self):
        # Dropbox paths are case-insensitive, so path_display may differ in case
        # from what the caller typed without naming a different file.
        cfs.check_rev_belongs({"path_display": "/Memory/A.md"}, "/memory/a.md", "r1")

    def test_foreign_rev_is_refused_by_name(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.check_rev_belongs({"path_display": "/memory/b.md"}, "/memory/a.md", "r1")
        message = str(ctx.exception)
        self.assertIn("/memory/b.md", message)
        self.assertIn("r1", message)

    def test_absent_path_display_is_not_second_guessed(self):
        cfs.check_rev_belongs({}, "/memory/a.md", "r1")


class TestRevIfContentUnchanged(unittest.TestCase):
    def _patch_download(self, held_data, current_data, current_rev="r2"):
        def fake(payload):
            if payload["path"].startswith("rev:"):
                return held_data, {"path_display": "/f", "rev": "r1"}
            return current_data, {"path_display": "/f", "rev": current_rev}

        original = cfs.content_download
        cfs.content_download = fake
        self.addCleanup(setattr, cfs, "content_download", original)

    def test_returns_current_rev_when_content_matches(self):
        self._patch_download(b"same", b"same")
        self.assertEqual(cfs._rev_if_content_unchanged("/f", "r1"), "r2")

    def test_returns_none_when_content_differs(self):
        self._patch_download(b"old", b"new")
        self.assertIsNone(cfs._rev_if_content_unchanged("/f", "r1"))

    def test_an_unfetchable_held_rev_is_not_tolerated(self):
        # An invented or expired rev can't even be downloaded; that must
        # degrade to None (a real stale-rev rejection), not propagate as a
        # raw error from inside the tolerance check.
        def fake(payload):
            raise cfs.CfsError("Path does not exist.")

        original = cfs.content_download
        cfs.content_download = fake
        self.addCleanup(setattr, cfs, "content_download", original)
        self.assertIsNone(cfs._rev_if_content_unchanged("/f", "invented"))

    def test_a_held_rev_belonging_to_another_file_is_not_tolerated(self):
        # Same degrade-gracefully path as an invented or expired rev: this
        # isn't proof of anything for /f, so it's None, not a raised error --
        # the caller's own stale_rev_error still explains what's wrong.
        def fake(payload):
            return b"x", {"path_display": "/other.md", "rev": "r1"}

        original = cfs.content_download
        cfs.content_download = fake
        self.addCleanup(setattr, cfs, "content_download", original)
        self.assertIsNone(cfs._rev_if_content_unchanged("/f", "r1"))


class TestUploadBytesTolerance(unittest.TestCase):
    """upload_bytes backs both write and upload."""

    def _args(self, argv):
        return cfs.build_parser().parse_args(argv)

    def _patch(self, download, upload):
        original_d, original_u = cfs.content_download, cfs.content_upload
        cfs.content_download, cfs.content_upload = download, upload
        self.addCleanup(setattr, cfs, "content_download", original_d)
        self.addCleanup(setattr, cfs, "content_upload", original_u)

    def test_stale_rev_with_identical_content_retries_and_succeeds(self):
        modes_tried = []

        def fake_download(payload):
            return b"same", {"path_display": "/f", "rev": "r2"}

        def fake_upload(payload, data):
            modes_tried.append(payload["mode"])
            if payload["mode"]["update"] == "r1":
                raise cfs.CfsError("conflict")
            return {"rev": "r3"}

        self._patch(fake_download, fake_upload)
        args = self._args(["write", "/f", "--rev", "r1"])
        self.assertEqual(cfs.upload_bytes("/f", b"same", args), {"rev": "r3"})
        self.assertEqual(modes_tried[-1], {".tag": "update", "update": "r2"})

    def test_stale_rev_with_different_content_still_raises(self):
        def fake_download(payload):
            if payload["path"].startswith("rev:"):
                return b"old", {"path_display": "/f", "rev": "r1"}
            return b"new", {"path_display": "/f", "rev": "r2"}

        def fake_upload(payload, data):
            raise cfs.CfsError("conflict")

        self._patch(fake_download, fake_upload)
        original_diff = cfs.diff_report
        cfs.diff_report = lambda *a, **k: "CHANGED: ...\nrev: r2"
        self.addCleanup(setattr, cfs, "diff_report", original_diff)

        args = self._args(["write", "/f", "--rev", "r1"])
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.upload_bytes("/f", b"old", args)
        self.assertIn("Stale rev", str(ctx.exception))

    def test_sustained_contention_gives_up_rather_than_looping_forever(self):
        counter = {"n": 1}

        def fake_download(payload):
            counter["n"] += 1
            return b"same", {"path_display": "/f", "rev": f"r{counter['n']}"}

        def fake_upload(payload, data):
            raise cfs.CfsError("conflict")

        self._patch(fake_download, fake_upload)
        args = self._args(["write", "/f", "--rev", "r1"])
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.upload_bytes("/f", b"same", args)
        self.assertIn("Gave up", str(ctx.exception))


class TestEditTolerance(unittest.TestCase):
    def _args(self, argv):
        return cfs.build_parser().parse_args(argv)

    def _stdin(self, text):
        sys.stdin = io.StringIO(text)
        self.addCleanup(setattr, sys, "stdin", sys.__stdin__)

    def _patch(self, download, upload):
        original_d, original_u = cfs.content_download, cfs.content_upload
        cfs.content_download, cfs.content_upload = download, upload
        self.addCleanup(setattr, cfs, "content_download", original_d)
        self.addCleanup(setattr, cfs, "content_upload", original_u)

    def test_round_tripped_content_edits_against_the_current_rev(self):
        text = "hello\n"
        modes_tried = []

        def fake_download(payload):
            return text.encode(), {"path_display": "/f", "rev": "r2"}

        def fake_upload(payload, data):
            modes_tried.append(payload["mode"])
            return {"rev": "r3"}

        self._patch(fake_download, fake_upload)
        self._stdin("hello\n@@\ngoodbye\n")
        result = cfs.cmd_edit(self._args(["edit", "/f", "--rev", "r1", "--delim", "@@"]))
        self.assertEqual(result, "Edited /f.\nnew rev: r3")
        self.assertEqual(modes_tried, [{".tag": "update", "update": "r2"}])

    def _fake_file(self, text, uploads):
        def fake_download(payload):
            return text.encode(), {"path_display": "/f", "rev": "r1"}

        def fake_upload(payload, data):
            uploads.append(data.decode())
            return {"rev": "r2"}

        self._patch(fake_download, fake_upload)

    def test_several_blocks_land_in_one_upload(self):
        uploads = []
        self._fake_file("alpha\nbeta\ngamma\n", uploads)
        self._stdin(block("alpha", "ONE") + block("gamma", "THREE"))
        result = cfs.cmd_edit(self._args(["edit", "/f", "--rev", "r1"]))
        self.assertEqual(result, "Edited /f (2 blocks).\nnew rev: r2")
        self.assertEqual(uploads, ["ONE\nbeta\nTHREE\n"])

    def test_a_failed_block_uploads_nothing(self):
        uploads = []
        self._fake_file("alpha\nbeta\n", uploads)
        self._stdin(block("alpha", "ONE") + block("zeta", "Z"))
        with self.assertRaises(cfs.CfsError):
            cfs.cmd_edit(self._args(["edit", "/f", "--rev", "r1"]))
        self.assertEqual(uploads, [])

    def test_a_json_array_is_a_batch(self):
        uploads = []
        self._fake_file("alpha\nbeta\n", uploads)
        self._stdin('[{"old_str": "alpha", "new_str": "A"}, {"old_str": "beta", "new_str": "B"}]')
        cfs.cmd_edit(self._args(["edit", "/f", "--rev", "r1"]))
        self.assertEqual(uploads, ["A\nB\n"])

    def test_a_malformed_json_array_item_is_named(self):
        self._fake_file("alpha\n", [])
        self._stdin('[{"old_str": "alpha", "new_str": "A"}, {"old_str": "beta"}]')
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.cmd_edit(self._args(["edit", "/f", "--rev", "r1"]))
        self.assertIn("Edit 2 of the JSON array", str(ctx.exception))

    def test_genuinely_changed_content_still_raises_before_touching_the_edit(self):
        def fake_download(payload):
            if payload["path"].startswith("rev:"):
                return b"old\n", {"path_display": "/f", "rev": "r1"}
            return b"new\n", {"path_display": "/f", "rev": "r2"}

        self._patch(fake_download, lambda payload, data: self.fail("should not upload"))
        original_diff = cfs.diff_report
        cfs.diff_report = lambda *a, **k: "CHANGED: ...\nrev: r2"
        self.addCleanup(setattr, cfs, "diff_report", original_diff)

        self._stdin("old\n@@\nchanged\n")
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.cmd_edit(self._args(["edit", "/f", "--rev", "r1", "--delim", "@@"]))
        self.assertIn("Stale rev", str(ctx.exception))


class TestMoveLines(unittest.TestCase):
    def setUp(self):
        self.files = {"/src": ("one\ntwo\nthree\nfour\n", "s1"), "/log": ("# Log\n", "l1")}
        self.counter = itertools.count(2)
        self.fail_cut = False

        def fake_download(payload):
            text, rev = self.files[payload["path"]]
            return text.encode(), {"path_display": payload["path"], "rev": rev}

        def fake_upload(payload, data):
            path, mode = payload["path"], payload["mode"]
            if mode == "add":
                if path in self.files:
                    raise cfs.CfsError("conflict")
            elif mode["update"] != self.files[path][1] or (path == "/src" and self.fail_cut):
                raise cfs.CfsError("conflict")
            rev = f"r{next(self.counter)}"
            self.files[path] = (data.decode(), rev)
            return {"rev": rev}

        originals = cfs.content_download, cfs.content_upload
        cfs.content_download, cfs.content_upload = fake_download, fake_upload
        self.addCleanup(setattr, cfs, "content_download", originals[0])
        self.addCleanup(setattr, cfs, "content_upload", originals[1])

    def _run(self, *extra, cmd="move-lines", dst="/log"):
        argv = [cmd, "/src", dst, "--rev", "s1", *extra]
        return cfs.cmd_move_lines(cfs.build_parser().parse_args(argv))

    def _within(self, *extra, cmd="move-lines"):
        return self._run(*extra, cmd=cmd, dst="/src")

    def test_block_goes_to_the_end_by_default_then_is_cut(self):
        out = self._run("--lines", "2-3", "--dest-rev", "l1")
        self.assertEqual(self.files["/log"][0], "# Log\ntwo\nthree\n")
        self.assertEqual(self.files["/src"][0], "one\nfour\n")
        self.assertIn("Moved lines 2-3", out)

    def test_after_places_the_block_inside_the_destination(self):
        self.files["/log"] = ("a\nb\nc\n", "l1")
        self._run("--lines", "2", "--dest-rev", "l1", "--after", "1")
        self.assertEqual(self.files["/log"][0], "a\ntwo\nb\nc\n")

    def test_after_zero_is_the_top(self):
        self._run("--lines", "4", "--dest-rev", "l1", "--after", "0")
        self.assertEqual(self.files["/log"][0], "four\n# Log\n")

    def test_copy_leaves_the_source_alone(self):
        out = self._run("--lines", "1", "--dest-rev", "l1", cmd="copy-lines")
        self.assertEqual(self.files["/log"][0], "# Log\none\n")
        self.assertEqual(self.files["/src"], ("one\ntwo\nthree\nfour\n", "s1"))
        self.assertIn("Copied", out)

    def test_move_down_within_one_file(self):
        self._within("--lines", "1-2", "--after", "3")
        self.assertEqual(self.files["/src"][0], "three\none\ntwo\nfour\n")

    def test_move_up_within_one_file(self):
        self._within("--lines", "4", "--after", "0")
        self.assertEqual(self.files["/src"][0], "four\none\ntwo\nthree\n")

    def test_copy_within_one_file(self):
        self._within("--lines", "1", cmd="copy-lines")
        self.assertEqual(self.files["/src"][0], "one\ntwo\nthree\nfour\none\n")

    def test_a_move_prints_both_seams_before_the_revs(self):
        self.files["/log"] = ("a\nb\nc\n", "l1")
        out = self._run("--lines", "2-3", "--dest-rev", "l1", "--after", "1")
        block_view, cut_view, revs = out.split("\n\n")[1:]
        self.assertIn("/log: the block is lines 2-3", block_view)
        for line in ("     1\ta", "     2\ttwo", "     3\tthree", "     4\tb"):
            self.assertIn(line, block_view)
        self.assertIn("/src: where it was cut, between lines 1 and 2", cut_view)
        self.assertIn("     1\tone\n     2\tfour", cut_view)
        self.assertTrue(revs.startswith("new rev of /src"))

    def test_a_long_block_shows_its_edges_and_elides_the_middle(self):
        self.files["/src"] = ("".join(f"L{i}\n" for i in range(1, 21)), "s1")
        out = self._run("--lines", "1-20", "--dest-rev", "l1")
        self.assertIn("\tL1\n", out)
        self.assertIn("\tL20", out)
        self.assertIn("14 more line(s)", out)
        self.assertNotIn("\tL10\n", out)
        self.assertIn("(the file is now empty)", out)

    def test_moving_a_block_onto_itself_is_refused(self):
        with self.assertRaises(cfs.CfsError):
            self._within("--lines", "2-3", "--after", "2")
        self.assertEqual(self.files["/src"][1], "s1")

    def test_after_outside_the_destination_is_refused(self):
        with self.assertRaises(cfs.CfsError):
            self._run("--lines", "2", "--dest-rev", "l1", "--after", "9")

    def test_dry_run_prints_the_block_and_changes_nothing(self):
        before = dict(self.files)
        out = self._run("--lines", "2-3", "--dry-run")
        self.assertIn("two", out)
        self.assertEqual(self.files, before)

    def test_new_destination(self):
        del self.files["/log"]
        self._run("--lines", "4", "--dest-new")
        self.assertEqual(self.files["/log"][0], "four\n")
        self.assertEqual(self.files["/src"][0], "one\ntwo\nthree\n")

    def test_last_line_without_a_newline_gains_one_in_the_destination(self):
        self.files["/src"] = ("one\ntwo", "s1")
        self._run("--lines", "2", "--dest-rev", "l1")
        self.assertEqual(self.files["/log"][0], "# Log\ntwo\n")
        self.assertEqual(self.files["/src"][0], "one\n")

    def test_destination_without_a_final_newline_gains_one_before_the_block(self):
        self.files["/log"] = ("# Log", "l1")
        self._run("--lines", "1", "--dest-rev", "l1")
        self.assertEqual(self.files["/log"][0], "# Log\none\n")

    def test_stale_destination_rev_touches_nothing(self):
        before = dict(self.files)
        original = cfs.stale_rev_error
        cfs.stale_rev_error = lambda path, rev, verb: cfs.CfsError(f"Stale rev {path}")
        self.addCleanup(setattr, cfs, "stale_rev_error", original)
        with self.assertRaises(cfs.CfsError):
            self._run("--lines", "2", "--dest-rev", "old")
        self.assertEqual(self.files, before)

    def test_a_failed_cut_leaves_the_block_in_both_files_and_says_so(self):
        self.fail_cut = True
        with self.assertRaises(cfs.CfsError) as ctx:
            self._run("--lines", "2", "--dest-rev", "l1")
        self.assertIn("BOTH files", str(ctx.exception))
        self.assertIn("two\n", self.files["/log"][0])
        self.assertIn("two\n", self.files["/src"][0])

    def test_range_outside_the_file_is_refused(self):
        with self.assertRaises(cfs.CfsError):
            self._run("--lines", "3-9", "--dest-rev", "l1")

    def test_needs_exactly_one_destination_flag(self):
        with self.assertRaises(cfs.CfsError):
            self._run("--lines", "2")


class TestDiffChoice(unittest.TestCase):
    """diff vs the whole file: git's rewrite test, then whichever is shorter."""

    PARA = (
        "The quick brown fox jumps over the lazy dog while the committee "
        "deliberates on the budget for next year. "
    ) * 6

    def _doc(self, width, word="committee"):
        paras = [self.PARA.replace("committee", word, 1).strip()] * 8
        return "\n\n".join(textwrap.fill(p, width) for p in paras) + "\n"

    def report(self, old, new, full=False):
        files = {"rev:r1": old.encode(), "/f": new.encode()}

        def download(payload):
            return files[payload["path"]], {"path_display": "/f", "rev": "r2"}

        original = cfs.content_download
        cfs.content_download = download
        self.addCleanup(setattr, cfs, "content_download", original)
        return cfs.diff_report("/f", "r1", full=full)

    def test_rewrite_follows_git_at_60_percent_of_bytes_removed(self):
        old = "".join(f"line {i:03d} of the original text\n" for i in range(40))
        keep = old.splitlines(keepends=True)
        new_lines = lambda n: "".join(f"new {i:03d} entirely different words\n" for i in range(n))
        self.assertTrue(cfs.is_rewrite(old.encode(), ("".join(keep[:15]) + new_lines(25)).encode()))
        self.assertFalse(cfs.is_rewrite(old.encode(), ("".join(keep[:17]) + new_lines(23)).encode()))

    def test_small_files_are_never_rewrites(self):
        self.assertFalse(cfs.is_rewrite(b"alpha\nbeta\n", b"gamma\ndelta\n"))

    def test_moved_lines_count_as_kept(self):
        lines = [f"item {i:03d} on a long list of things\n" for i in range(40)]
        shuffled = lines[::2] + lines[1::2]
        self.assertFalse(cfs.is_rewrite("".join(lines).encode(), "".join(shuffled).encode()))

    def test_reflowed_document_comes_back_whole(self):
        out = self.report(self._doc(80), self._doc(100, "board"))
        self.assertIn("a rewrite", out)

    def test_replaced_paragraph_comes_back_as_a_diff(self):
        old = "".join(f"line {i:03d} stays exactly as it was\n" for i in range(200))
        lines = old.splitlines(keepends=True)
        new = "".join(lines[:90] + [f"replacement {i}\n" for i in range(20)] + lines[110:])
        self.assertTrue(self.report(old, new).startswith("CHANGED: 40 line(s) differ"))

    def test_jumbled_list_that_is_the_whole_file_comes_back_whole(self):
        lines = [f"item {i:03d} on a long list of things\n" for i in range(40)]
        out = self.report("".join(lines), "".join(lines[::2] + lines[1::2]))
        self.assertIn("shorter to read whole", out)

    def test_full_forces_the_diff(self):
        out = self.report(self._doc(80), self._doc(100, "board"), full=True)
        self.assertNotIn("a rewrite", out)
        self.assertIn("@@", out)


class TestListRecursion(unittest.TestCase):
    """Recursion follows depth. The old --recursive flag was store_true with
    default=True, so it was always on and depth 1 fetched the whole tree."""

    def _payload_recursive(self, argv):
        captured = {}
        args = cfs.build_parser().parse_args(argv)
        def fake_rpc(endpoint, payload):
            captured.update(payload)
            return {"entries": []}
        original, cfs.rpc = cfs.rpc, fake_rpc
        try:
            cfs.cmd_list(args)
        finally:
            cfs.rpc = original
        return captured["recursive"]

    def test_depth_one_is_a_shallow_call(self):
        self.assertFalse(self._payload_recursive(["list", "/", "--depth", "1"]))

    def test_the_default_depth_recurses(self):
        self.assertTrue(self._payload_recursive(["list", "/"]))

    def test_deeper_still_recurses(self):
        self.assertTrue(self._payload_recursive(["list", "/", "--depth", "5"]))

    def test_the_inert_flag_is_gone(self):
        with self.assertRaises(SystemExit):
            cfs.build_parser().parse_args(["list", "/", "--recursive"])


class TestJsonEnvelopeWarning(unittest.TestCase):
    """write's stdin is raw, so the old JSON envelope stores verbatim. Unwrapping
    it by sniffing would corrupt real JSON files, so it warns instead."""

    def _warn(self, content):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfs.warn_if_json_envelope(content)
        return err.getvalue()

    def test_lone_content_envelope_warns(self):
        out = self._warn('{"content": "hello\\n"}')
        self.assertIn("verbatim", out)
        self.assertIn("--json", out)

    def test_a_real_json_file_is_silent(self):
        self.assertEqual(self._warn('{\n  "port": 8080\n}\n'), "")

    def test_an_object_with_other_keys_is_silent(self):
        # Only the exact envelope shape is confusable; anything else is a
        # document that happens to be JSON.
        self.assertEqual(self._warn('{"content": "x", "rev": "abc"}'), "")

    def test_ordinary_prose_is_silent(self):
        self.assertEqual(self._warn("# Notes\n\nnothing json here\n"), "")

    def test_malformed_json_is_silent(self):
        self.assertEqual(self._warn('{"content": "oops'), "")


class TestWriteDefaultsToRaw(unittest.TestCase):
    """The asymmetry that tripped callers: edit took raw stdin while write
    required --stdin to get the same thing."""

    def test_bare_write_is_raw_not_json(self):
        args = cfs.build_parser().parse_args(["write", "/f", "--new"])
        self.assertFalse(args.json)

    def test_stdin_flag_still_parses(self):
        args = cfs.build_parser().parse_args(["write", "/f", "--new", "--stdin"])
        self.assertTrue(args.stdin)
        self.assertFalse(args.json)

    def test_json_is_opt_in(self):
        args = cfs.build_parser().parse_args(["write", "/f", "--new", "--json"])
        self.assertTrue(args.json)


class TestWriteMode(unittest.TestCase):
    def _args(self, argv):
        return cfs.build_parser().parse_args(argv)

    def test_new_uses_add(self):
        self.assertEqual(cfs.write_mode(self._args(["write", "/f", "--new"]), "/f"), "add")

    def test_rev_uses_update_cas(self):
        mode = cfs.write_mode(self._args(["write", "/f", "--rev", "abc"]), "/f")
        self.assertEqual(mode, {".tag": "update", "update": "abc"})

    def test_neither_raises(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            cfs.write_mode(self._args(["write", "/f"]), "/f")
        self.assertIn("without --rev", str(ctx.exception))

    def test_both_raises(self):
        with self.assertRaises(cfs.CfsError):
            cfs.write_mode(self._args(["write", "/f", "--new", "--rev", "abc"]), "/f")

    def test_upload_shares_the_same_rule(self):
        args = self._args(["upload", "/f", "--from", "x.png"])
        with self.assertRaises(cfs.CfsError):
            cfs.write_mode(args, "/f")


class _ByteStream:
    """Stands in for sys.stdout, which cmd_grep writes to via .buffer."""

    def __init__(self):
        self.buffer = io.BytesIO()

    def text(self):
        return self.buffer.getvalue().decode("utf-8", "replace")


class TestGrepArgvSplit(unittest.TestCase):
    """Telling a path operand from an option value is the whole job; if this
    is wrong, grep searches the wrong thing or rewrites a pattern."""

    def split(self, argv):
        return cfs.GrepArgv(argv)

    def test_first_operand_is_the_pattern(self):
        parsed = self.split(["alpha", "/memory"])
        self.assertEqual(parsed.operands, [0, 1])
        self.assertEqual(parsed.path_indices(), [1])

    def test_dash_e_makes_every_operand_a_path(self):
        # The case the option table exists for: identical tokens, one a
        # pattern and one a path.
        parsed = self.split(["-e", "/memory", "-r", "/memory"])
        self.assertTrue(parsed.pattern_is_an_option)
        self.assertEqual(parsed.path_indices(), [3])

    def test_long_pattern_option_with_equals(self):
        parsed = self.split(["--regexp=alpha", "/memory"])
        self.assertEqual(parsed.path_indices(), [1])

    def test_separated_option_value_is_not_an_operand(self):
        parsed = self.split(["-i", "-C", "2", "alpha", "/memory"])
        self.assertEqual(parsed.path_indices(), [4])

    def test_attached_option_value(self):
        self.assertEqual(self.split(["-C2", "alpha", "/m"]).path_indices(), [2])

    def test_cluster_ending_in_an_arg_taking_option(self):
        self.assertEqual(self.split(["-inC", "2", "alpha", "/m"]).path_indices(), [3])

    def test_cluster_with_attached_value(self):
        self.assertEqual(self.split(["-inC2", "alpha", "/m"]).path_indices(), [2])

    def test_long_option_value_separated_and_attached(self):
        self.assertEqual(self.split(["--include", "*.md", "a", "/m"]).path_indices(), [3])
        self.assertEqual(self.split(["--include=*.md", "a", "/m"]).path_indices(), [2])

    def test_numeric_context_shorthand_is_not_an_operand(self):
        self.assertEqual(self.split(["-5", "alpha", "/m"]).path_indices(), [2])

    def test_double_dash_ends_options(self):
        parsed = self.split(["--", "-alpha", "/m"])
        self.assertEqual(parsed.operands, [1, 2])
        self.assertEqual(parsed.path_indices(), [2])

    def test_option_value_beginning_with_a_dash(self):
        # -foo is -e's value, not a cluster of f, o, o.
        parsed = self.split(["-e", "-foo", "/m"])
        self.assertEqual(parsed.path_indices(), [2])
        self.assertEqual(parsed.unknown, [])

    def test_recursion_is_read_from_the_options_not_the_pattern(self):
        for argv in (["-r", "a"], ["-Rn", "a"], ["--recursive", "a"], ["-inr", "a"]):
            self.assertTrue(self.split(argv).recursive, argv)
        for argv in (["a"], ["-in", "a"], ["-e", "-r", "/m"]):
            self.assertFalse(self.split(argv).recursive, argv)

    def test_unknown_options_are_recorded_not_guessed_at(self):
        self.assertEqual(self.split(["--frobnicate", "a"]).unknown, ["--frobnicate"])
        self.assertEqual(self.split(["-Q", "a"]).unknown, ["-Q"])

    def test_known_options_are_not_reported_unknown(self):
        for argv in (["-rniI", "a"], ["--color=auto", "a"], ["--null-data", "a"]):
            self.assertEqual(self.split(argv).unknown, [], argv)

    def test_directories_recurse_is_recursion(self):
        for argv in (["-d", "recurse", "a"], ["-drecurse", "a"], ["--directories=recurse", "a"]):
            self.assertTrue(self.split(argv).recursive, argv)
        self.assertFalse(self.split(["-d", "skip", "a"]).recursive)

    def test_quiet(self):
        for argv in (["-q", "a"], ["-rq", "a"], ["--silent", "a"], ["--quiet", "a"]):
            self.assertTrue(self.split(argv).quiet, argv)

    def test_stdin_dash_is_an_operand(self):
        # Also as the pattern: `grep - file` searches file for "-".
        self.assertEqual(self.split(["-", "/m"]).path_indices(), [1])
        self.assertEqual(self.split(["a", "-"]).path_indices(), [1])

    def test_only_glob_values_are_lowercased(self):
        parsed = self.split(
            ["--include=*.MD", "--exclude-dir", "Old", "-e", "PAT", "--label=X", "/M"]
        )
        parsed.lowercase_globs()
        self.assertEqual(
            parsed.argv, ["--include=*.md", "--exclude-dir", "old", "-e", "PAT", "--label=X", "/M"]
        )


NOT_FOUND = 'Path does not exist.\nDropbox said: {".tag": "path", "path": {".tag": "not_found"}}'


class FakeStore:
    """Just enough Dropbox for the mirror -- get_metadata, recursive
    list_folder, download -- over an in-memory tree. Every call is recorded, so
    a test can assert on what was fetched as well as on what grep found."""

    def __init__(self):
        self.files = {}  # path_lower -> (bytes, rev)
        self.calls = []  # (endpoint, path_lower)
        self.broken = set()  # paths whose download fails
        self.zip_broken = set()  # folders whose zip fails
        self.zip_stale = {}  # path_lower -> older bytes a zip serves instead
        self._revs = itertools.count(1)

    def put(self, path, content):
        data = content.encode() if isinstance(content, str) else content
        self.files[path.lower()] = (data, f"r{next(self._revs)}")

    def delete(self, path):
        del self.files[path.lower()]

    def _dirs(self):
        dirs = set()
        for path in self.files:
            parts = path.split("/")[1:-1]
            for n in range(1, len(parts) + 1):
                dirs.add("/" + "/".join(parts[:n]))
        return dirs

    def rpc(self, endpoint, payload):
        path = payload["path"].lower()
        self.calls.append((endpoint, path))
        if endpoint == "/2/files/get_metadata":
            if path in self.files:
                return {".tag": "file", "path_lower": path, "rev": self.files[path][1]}
            if path in self._dirs():
                return {".tag": "folder", "path_lower": path}
            raise cfs.CfsError(NOT_FOUND)
        if endpoint == "/2/files/list_folder":
            prefix = path + "/"
            entries = [{".tag": "folder", "path_lower": d} for d in self._dirs() if d.startswith(prefix)]
            entries += [
                {".tag": "file", "path_lower": p, "rev": rev, "size": len(data),
                 "content_hash": cfs.content_hash(data)}
                for p, (data, rev) in self.files.items() if p.startswith(prefix)
            ]
            return {"entries": entries, "has_more": False}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    def download(self, payload):
        path = payload["path"]
        self.calls.append(("download", path))
        if path in self.broken:
            raise urllib.error.URLError("connection reset")
        if path not in self.files:
            raise cfs.CfsError(NOT_FOUND)
        data, rev = self.files[path]
        return data, {"rev": rev}

    def download_zip(self, payload):
        """Named from the folder's last component down, as Dropbox does."""
        path = payload["path"].lower()
        self.calls.append(("download_zip", path))
        if path in self.zip_broken:
            raise cfs.CfsError("too_large")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            parent = path.rsplit("/", 1)[0]
            for p, (data, _) in self.files.items():
                if p.startswith(path + "/"):
                    archive.writestr(p[len(parent) + 1 :].upper(), self.zip_stale.get(p, data))
        return buf.getvalue()

    def zips(self):
        return sorted(p for e, p in self.calls if e == "download_zip")

    def downloads(self):
        return sorted(p for e, p in self.calls if e == "download")

    def listings(self):
        return [p for e, p in self.calls if e == "/2/files/list_folder"]


class TestGrep(unittest.TestCase):
    """End to end against real GNU grep and a fake Dropbox: argv in, the
    mirror synced for real, grep's output back."""

    def setUp(self):
        if not shutil.which("grep"):
            self.skipTest("GNU grep not installed")
        self.tmp = tempfile.mkdtemp(prefix="cfs-grep-test")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = os.path.join(self.tmp, "cfs-mirror")
        self.store = FakeStore()
        self.store.put("/memory/a.md", "alpha BETA\ngamma\n")
        self.store.put("/memory/b.md", "delta\nalpha again\n")
        self.store.put("/memory/notes.txt", "alpha in a txt file\n")
        self.store.put("/records/big.md", "alpha record\n")
        self.store.put("/records/scan.pdf", b"%PDF alpha \x00\x01")
        self._patch("mirror_root", lambda: self.root)
        self._patch("rpc", self.store.rpc)
        self._patch("content_download", self.store.download)
        self._patch("content_download_zip", self.store.download_zip)
        self._patch("access_token", lambda: "token")

    def _patch(self, name, replacement):
        original = getattr(cfs, name)
        setattr(cfs, name, replacement)
        self.addCleanup(setattr, cfs, name, original)

    def run_grep(self, argv):
        """cmd_grep writes bytes to the underlying buffers, as grep does."""
        self.store.calls.clear()
        out, err = _ByteStream(), _ByteStream()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cfs.cmd_grep(argv)
        return code, out.text(), err.text()

    # grep's own behaviour, carried through

    def test_single_file_prints_content_without_a_path(self):
        # Real grep omits the filename here, so output rewriting must not
        # blindly prefix every line.
        self.assertEqual(self.run_grep(["alpha", "/memory/a.md"])[:2], (0, "alpha BETA\n"))

    def test_recursive_search_reports_store_paths(self):
        code, out, _ = self.run_grep(["-rn", "alpha", "/memory"])
        self.assertEqual(code, 0)
        self.assertIn("/memory/a.md:1:alpha BETA", out)
        self.assertNotIn(self.root, out)

    def test_no_match_exits_one_and_prints_nothing(self):
        self.assertEqual(self.run_grep(["nothingmatchesthis", "/memory/a.md"]), (1, "", ""))

    def test_gnu_flags_reach_the_real_binary(self):
        self.assertIn("BETA", self.run_grep(["-i", "beta", "/memory/a.md"])[1])
        self.assertEqual(self.run_grep(["-c", "alpha", "/memory/a.md"])[1], "1\n")
        self.assertIn("alpha", self.run_grep(["-w", "alpha", "/memory/a.md"])[1])

    def test_include_filter_applies(self):
        _, out, _ = self.run_grep(["-rl", "--include=*.md", "alpha", "/memory"])
        self.assertIn("/memory/a.md", out)
        self.assertNotIn("notes.txt", out)

    def test_alternation_needs_dash_e_exactly_as_in_real_grep(self):
        # The point of the rewrite: grep's own dialect rules, not a lookalike.
        self.assertEqual(self.run_grep(["-r", "delta|gamma", "/memory"])[0], 1)
        self.assertEqual(self.run_grep(["-rE", "delta|gamma", "/memory"])[0], 0)

    def test_directory_without_dash_r_errors_as_grep_would(self):
        code, _, err = self.run_grep(["alpha", "/memory"])
        self.assertEqual(code, 2)
        self.assertIn("/memory: Is a directory", err)
        self.assertNotIn(self.root, err)

    def test_missing_path_is_named(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            self.run_grep(["-r", "alpha", "/memory/nope.md", "/memory"])
        self.assertIn("/memory/nope.md", str(ctx.exception))
        self.assertEqual(self.store.listings(), [])  # failed before fetching anything

    def test_misclassified_unknown_option_names_itself_as_the_suspect(self):
        # -Q is not a grep option; if it took a value, "alpha" would be it.
        with self.assertRaises(cfs.CfsError) as ctx:
            self.run_grep(["-Q", "pattern", "alpha"])
        self.assertIn("-Q", str(ctx.exception))

    def test_pattern_is_required(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            self.run_grep([])
        self.assertIn("needs a pattern", str(ctx.exception))

    # fetching only what grep will read

    def test_named_files_fetch_only_themselves(self):
        # The original bug: operands in two areas widened the scope to the
        # whole store, and a named file pulled its whole directory.
        code, out, _ = self.run_grep(["-iE", "beta|record", "/records/big.md", "/memory/a.md"])
        self.assertEqual(code, 0)
        self.assertEqual(self.store.downloads(), ["/memory/a.md", "/records/big.md"])
        self.assertEqual(self.store.listings(), [])

    def test_directory_without_dash_r_fetches_nothing(self):
        self.run_grep(["alpha", "/memory"])
        self.assertEqual((self.store.downloads(), self.store.listings()), ([], []))

    def test_recursion_fetches_only_its_subtree(self):
        self.per_file_always()
        self.run_grep(["-r", "alpha", "/memory"])
        self.assertEqual(self.store.listings(), ["/memory"])
        self.assertEqual(
            self.store.downloads(), ["/memory/a.md", "/memory/b.md", "/memory/notes.txt"]
        )

    def test_directories_recurse_is_recursion(self):
        code, out, _ = self.run_grep(["-d", "recurse", "-l", "gamma", "/memory"])
        self.assertEqual((code, out), (0, "/memory/a.md\n"))

    def test_no_path_searches_the_whole_store(self):
        code, out, _ = self.run_grep(["-n", "record"])
        self.assertEqual((code, out), (0, "/records/big.md:1:alpha record\n"))

    def test_root_operand(self):
        self.assertEqual(self.run_grep(["-rl", "record", "/"])[1], "/records/big.md\n")

    # the rev cache

    def test_a_second_run_downloads_nothing(self):
        self.run_grep(["-r", "alpha", "/memory"])
        self.run_grep(["-r", "alpha", "/memory"])
        self.assertEqual(self.store.downloads(), [])

    def test_a_changed_file_is_refetched_alone(self):
        self.run_grep(["-r", "alpha", "/memory"])
        self.store.put("/memory/b.md", "epsilon\n")
        code, out, _ = self.run_grep(["-r", "epsilon", "/memory"])
        self.assertEqual((code, out), (0, "/memory/b.md:epsilon\n"))
        self.assertEqual(self.store.downloads(), ["/memory/b.md"])

    def test_a_corrupt_manifest_costs_only_a_refetch(self):
        self.run_grep(["-r", "alpha", "/memory"])
        with open(cfs.manifest_file(), "w") as fh:
            fh.write("{not json")
        self.store.put("/memory/a.md", "changed\n")
        self.assertEqual(self.run_grep(["-r", "changed", "/memory"])[1], "/memory/a.md:changed\n")

    # nothing stale is ever searched

    def test_a_deleted_file_leaves_recursive_results(self):
        self.run_grep(["-r", "alpha", "/memory"])
        self.store.delete("/memory/b.md")
        _, out, _ = self.run_grep(["-rl", "alpha", "/memory"])
        self.assertNotIn("b.md", out)

    def test_a_file_the_manifest_never_recorded_is_pruned(self):
        # What a run killed between download and manifest save leaves behind.
        os.makedirs(os.path.join(self.root, "memory"))
        with open(os.path.join(self.root, "memory", "ghost.md"), "w") as fh:
            fh.write("boo\n")
        self.assertEqual(self.run_grep(["-r", "boo", "/memory"])[0], 1)

    def test_a_failed_download_is_reported_and_its_stale_copy_not_searched(self):
        self.run_grep(["-r", "alpha", "/memory"])
        self.store.put("/memory/b.md", "rewritten\n")
        self.store.broken.add("/memory/b.md")
        code, out, err = self.run_grep(["-r", "alpha", "/memory"])
        self.assertEqual(code, 2)  # grep's code for an unreadable file, match or not
        self.assertNotIn("b.md", out)
        self.assertIn("/memory/b.md: not searched", err)

    def test_quiet_match_survives_a_failed_download(self):
        self.store.broken.add("/memory/b.md")
        self.assertEqual(self.run_grep(["-rq", "alpha", "/memory"])[0], 0)

    def test_a_file_replaced_by_a_directory_and_back(self):
        self.store.put("/x", "flat\n")
        self.assertEqual(self.run_grep(["flat", "/x"])[0], 0)
        self.store.delete("/x")
        self.store.put("/x/y.md", "nested\n")
        self.assertEqual(self.run_grep(["nested", "/x/y.md"])[0], 0)
        self.store.delete("/x/y.md")
        self.store.put("/x", "flat again\n")
        self.assertEqual(self.run_grep(["again", "/x"])[0], 0)

    # case and binaries

    def test_operand_case_does_not_matter(self):
        self.assertEqual(self.run_grep(["alpha", "/Memory/A.md"])[:2], (0, "alpha BETA\n"))
        self.assertEqual(self.run_grep(["-rl", "gamma", "/MEMORY"])[1], "/memory/a.md\n")

    def test_name_globs_match_case_insensitively(self):
        _, out, _ = self.run_grep(["-rl", "--include=*.MD", "gamma", "/memory"])
        self.assertEqual(out, "/memory/a.md\n")

    def test_binaries_are_skipped_when_recursing_but_fetched_when_named(self):
        self.run_grep(["-r", "alpha", "/records"])
        self.assertNotIn("/records/scan.pdf", self.store.downloads())
        code, out, _ = self.run_grep(["-c", "alpha", "/records/scan.pdf"])
        self.assertEqual((code, out), (0, "1\n"))

    # zipping a cold tree

    def zip_always(self):
        self._patch("ZIP_REQUEST_SECONDS", 0)
        self._patch("ZIP_SECONDS_PER_FILE", 0)

    def per_file_always(self):
        self._patch("FILE_SECONDS", 0)

    def test_a_cold_tree_comes_in_one_zip(self):
        # At the measured costs: one request beats three.
        code, out, _ = self.run_grep(["-rl", "alpha", "/memory"])
        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.split()), ["/memory/a.md", "/memory/b.md", "/memory/notes.txt"])
        self.assertEqual((self.store.zips(), self.store.downloads()), (["/memory"], []))

    def test_only_the_named_subtree_is_zipped(self):
        self.zip_always()
        self.store.put("/memory/x/y/deep.md", "alpha deep\n")
        _, out, _ = self.run_grep(["-r", "alpha", "/memory/x/y"])
        self.assertEqual(out, "/memory/x/y/deep.md:alpha deep\n")
        self.assertEqual(self.store.zips(), ["/memory/x/y"])

    def test_a_tree_inside_another_is_not_zipped_twice(self):
        self.zip_always()
        self.store.put("/memory/x/deep.md", "alpha deep\n")
        self.run_grep(["-r", "alpha", "/memory/x", "/memory"])
        self.assertEqual((self.store.zips(), self.store.downloads()), (["/memory"], []))

    def test_the_root_is_zipped_folder_by_folder(self):
        self.zip_always()
        self.store.put("/top.md", "alpha top\n")
        _, out, _ = self.run_grep(["-rl", "alpha", "/"])
        self.assertIn("/top.md", out)
        self.assertEqual(self.store.zips(), ["/memory", "/records"])
        self.assertEqual(self.store.downloads(), ["/top.md"])

    def test_a_zipped_copy_that_fails_its_hash_is_fetched_alone(self):
        self.zip_always()
        self.store.zip_stale["/memory/b.md"] = b"delta\nalpha OLD\n"
        _, out, _ = self.run_grep(["-r", "alpha", "/memory/b.md", "/memory"])
        self.assertIn("alpha again", out)
        self.assertNotIn("OLD", out)
        self.assertEqual(self.store.downloads(), ["/memory/b.md"])

    def test_a_failed_zip_falls_back_to_per_file(self):
        self.zip_always()
        self.store.zip_broken.add("/memory")
        self.assertEqual(self.run_grep(["-rl", "gamma", "/memory"])[:2], (0, "/memory/a.md\n"))
        self.assertEqual(len(self.store.downloads()), 3)

    def test_a_warm_mirror_refetches_a_change_without_zipping(self):
        self.run_grep(["-r", "alpha", "/memory"])
        self.store.put("/memory/b.md", "epsilon\n")
        self.assertEqual(self.run_grep(["-r", "epsilon", "/memory"])[1], "/memory/b.md:epsilon\n")
        self.assertEqual((self.store.zips(), self.store.downloads()), ([], ["/memory/b.md"]))

    def test_binaries_keep_their_folder_out_of_a_zip(self):
        # 2 MB of PDF in /memory/scans costs 2 s at this link speed; fetching
        # its one text file alone costs a fraction of that.
        self._patch("LINK_BYTES_PER_SECOND", 1e6)
        self.store.put("/memory/scans/scan.pdf", b"\x00" * 2_000_000)
        self.store.put("/memory/scans/notes.md", "alpha scan notes\n")
        self.store.put("/memory/x/one.md", "alpha one\n")
        self.store.put("/memory/x/two.md", "alpha two\n")
        _, out, _ = self.run_grep(["-rl", "alpha", "/memory"])
        self.assertIn("/memory/scans/notes.md", out)
        self.assertEqual(self.store.zips(), ["/memory/x"])
        self.assertEqual(
            self.store.downloads(),
            ["/memory/a.md", "/memory/b.md", "/memory/notes.txt", "/memory/scans/notes.md"],
        )

    def test_a_folder_too_slow_to_zip_is_split_into_subfolders(self):
        # As one zip /memory's 7 files take 0.57 s, over the target; each
        # 2-file subfolder takes 0.52 s.
        self._patch("MIN_TARGET_SECONDS", 0.55)
        for name in ("x/1.md", "x/2.md", "y/1.md", "y/2.md"):
            self.store.put(f"/memory/{name}", "alpha\n")
        _, out, _ = self.run_grep(["-rl", "alpha", "/memory"])
        self.assertEqual(len(out.split()), 7)
        self.assertEqual(self.store.zips(), ["/memory/x", "/memory/y"])
        self.assertEqual(self.store.downloads(), ["/memory/a.md", "/memory/b.md", "/memory/notes.txt"])


class TestChangesParsing(unittest.TestCase):
    NOW = cfs.datetime.datetime(2026, 12, 11, 12, 0, tzinfo=cfs.datetime.timezone.utc)

    def test_time_forms(self):
        self.assertEqual(cfs.fmt_stamp(cfs.parse_when("90m", self.NOW)), "2026-12-11T10:30:00Z")
        self.assertEqual(cfs.fmt_stamp(cfs.parse_when("3d", self.NOW)), "2026-12-08T12:00:00Z")
        self.assertEqual(cfs.fmt_stamp(cfs.parse_when("2026-12-10", self.NOW)), "2026-12-10T00:00:00Z")
        self.assertEqual(
            cfs.fmt_stamp(cfs.parse_when("2026-12-10T01:00:00-08:00", self.NOW)),
            "2026-12-10T09:00:00Z",
        )
        with self.assertRaises(cfs.CfsError):
            cfs.parse_when("yesterday", self.NOW)

    def test_globs(self):
        def hit(pattern, path):
            return bool(cfs.glob_regex(pattern).match(path))
        self.assertTrue(hit("*.jsonl", "/memory/duet-always-on/x.jsonl"))
        self.assertTrue(hit("*/run-log.md", "/memory/duet-checkin/run-log.md"))
        self.assertTrue(hit("telegram-watch/**", "/drafts/telegram-watch/a/b.md"))
        self.assertTrue(hit("**/raw/**", "/drafts/x/raw/y.tsv"))
        self.assertTrue(hit("*.PNG", "/a/shot.png"))  # case-insensitive
        self.assertFalse(hit("*.md", "/a/b.md.bak"))
        self.assertFalse(hit("/memory/*.md", "/memory/sub/a.md"))  # * stays in one directory
        self.assertFalse(hit("/memory/*.md", "/drafts/memory/a.md"))  # leading / anchors
        self.assertFalse(hit("raw/**", "/drafts/rawdata/a"))


def rev_entry(rev, stamp, size=10, content="x"):
    return {"rev": rev, "server_modified": stamp, "size": size, "content_hash": f"h-{content}"}


class RevisionStore:
    """Dropbox as `changes` sees it: a recursive listing with deleted entries,
    and list_revisions per path (newest first)."""

    def __init__(self):
        self.revisions = {}  # path_lower -> [rev_entry, ...] newest first
        self.deleted_at = {}  # path_lower -> server_deleted
        self.calls = []

    def add(self, path, *entries, deleted_at=None):
        self.revisions[path.lower()] = list(entries)
        if deleted_at:
            self.deleted_at[path.lower()] = deleted_at

    def rpc(self, endpoint, payload):
        path = payload["path"].lower()
        self.calls.append((endpoint, path))
        if endpoint == "/2/files/list_folder":
            entries = []
            for p, revs in self.revisions.items():
                if not p.startswith(path + "/"):
                    continue
                if p in self.deleted_at:
                    entries.append({".tag": "deleted", "path_lower": p, "path_display": p})
                else:
                    top = revs[0]
                    entries.append({
                        ".tag": "file", "path_lower": p, "path_display": p, "rev": top["rev"],
                        "size": top["size"], "server_modified": top["server_modified"],
                    })
            return {"entries": entries, "has_more": False}
        if endpoint == "/2/files/list_revisions":
            result = {"entries": [dict(e) for e in self.revisions[path][:100]]}
            if path in self.deleted_at:
                result.update(is_deleted=True, server_deleted=self.deleted_at[path])
            return result
        raise AssertionError(f"unexpected endpoint {endpoint}")

    def revision_lookups(self):
        return sorted(p for e, p in self.calls if e == "/2/files/list_revisions")


class TestChanges(unittest.TestCase):
    SINCE = "2026-12-10T00:00:00Z"
    UNTIL = "2026-12-11T00:00:00Z"

    def setUp(self):
        self.store = RevisionStore()
        original = cfs.rpc
        cfs.rpc = self.store.rpc
        self.addCleanup(setattr, cfs, "rpc", original)
        now = cfs.datetime.datetime(2026, 12, 11, 12, 0, tzinfo=cfs.datetime.timezone.utc)
        real = cfs.datetime.datetime

        class FrozenDatetime(real):
            @classmethod
            def now(cls, tz=None):
                return now

        cfs.datetime.datetime = FrozenDatetime
        self.addCleanup(setattr, cfs.datetime, "datetime", real)

    def run_changes(self, *argv):
        args = cfs.build_parser().parse_args(["changes", *argv])
        return cfs.cmd_changes(args)

    def records(self, *argv):
        out = cfs.json.loads(self.run_changes(*argv, "--json"))
        return {f["path"]: f for f in out["files"]}, out

    def test_changed_file_reports_before_rev_and_hides_the_live_one(self):
        self.store.add(
            "/memory/a.md",
            rev_entry("LIVE", "2026-12-10T09:00:00Z", 30, "c"),
            rev_entry("mid", "2026-12-10T08:00:00Z", 20, "b"),
            rev_entry("old", "2026-12-01T00:00:00Z", 10, "a"),
        )
        text = self.run_changes("/memory", "--since", self.SINCE)
        self.assertNotIn("LIVE", text)
        self.assertIn("old", text)
        recs, _ = self.records("/memory", "--since", self.SINCE)
        r = recs["/memory/a.md"]
        self.assertEqual(
            (r["status"], r["before_rev"], r["after_rev"], r["edits"], r["size_before"], r["size_after"]),
            ("changed", "old", "current", 2, 10, 30),
        )

    def test_untouched_files_are_not_looked_up(self):
        self.store.add("/memory/quiet.md", rev_entry("q", "2026-12-01T00:00:00Z"))
        recs, _ = self.records("/memory", "--since", self.SINCE)
        self.assertEqual((recs, self.store.revision_lookups()), ({}, []))

    def test_new_file(self):
        self.store.add("/memory/n.md", rev_entry("n1", "2026-12-10T05:00:00Z"))
        recs, _ = self.records("/memory", "--since", self.SINCE)
        self.assertEqual((recs["/memory/n.md"]["status"], recs["/memory/n.md"]["before_rev"]), ("new", None))

    def test_past_until_names_the_rev_then_and_skips_later_only_changes(self):
        self.store.add(
            "/memory/a.md",
            rev_entry("LIVE", "2026-12-11T06:00:00Z", content="c"),
            rev_entry("then", "2026-12-10T06:00:00Z", content="b"),
            rev_entry("old", "2026-12-01T00:00:00Z", content="a"),
        )
        self.store.add(
            "/memory/later.md",
            rev_entry("L2", "2026-12-11T06:00:00Z", content="y"),
            rev_entry("L1", "2026-12-01T00:00:00Z", content="x"),
        )
        recs, _ = self.records("/memory", "--since", self.SINCE, "--until", self.UNTIL)
        self.assertEqual(list(recs), ["/memory/a.md"])
        self.assertEqual(recs["/memory/a.md"]["after_rev"], "then")

    def test_net_unchanged(self):
        self.store.add(
            "/memory/a.md",
            rev_entry("LIVE", "2026-12-10T09:00:00Z", content="a"),
            rev_entry("mid", "2026-12-10T08:00:00Z", content="b"),
            rev_entry("old", "2026-12-01T00:00:00Z", content="a"),
        )
        recs, _ = self.records("/memory", "--since", self.SINCE)
        self.assertEqual(recs["/memory/a.md"]["status"], "net_unchanged")
        self.assertIn("(net unchanged)", self.run_changes("/memory", "--since", self.SINCE))

    def test_more_than_100_edits_is_not_mistaken_for_new(self):
        entries = [
            rev_entry(f"r{i}", f"2026-12-10T{i // 60:02d}:{i % 60:02d}:00Z") for i in range(150)
        ][::-1]
        self.store.add("/memory/log.md", *entries)
        recs, _ = self.records("/memory", "--since", self.SINCE)
        r = recs["/memory/log.md"]
        self.assertEqual(
            (r["status"], r["history_truncated"], r["edits"]),
            ("changed", True, 100),
        )
        text = self.run_changes("/memory", "--since", self.SINCE)
        self.assertIn("(>100 edits back)", text)
        self.assertIn("100+", text)

    def test_deletion_in_window_and_move_pairing(self):
        self.store.add(
            "/memory/gone.md", rev_entry("g1", "2026-12-01T00:00:00Z", 5, "gone"),
            deleted_at="2026-12-10T03:00:00Z",
        )
        self.store.add(
            "/memory/moved.md", rev_entry("m1", "2026-12-01T00:00:00Z", 7, "same"),
            deleted_at="2026-12-10T04:00:00Z",
        )
        self.store.add("/memory/area/moved.md", rev_entry("m2", "2026-12-10T04:00:00Z", 7, "same"))
        self.store.add(
            "/memory/long-gone.md", rev_entry("z", "2026-11-20T00:00:00Z"),
            deleted_at="2026-11-21T00:00:00Z",
        )
        recs, _ = self.records("/memory", "--since", self.SINCE)
        self.assertEqual(
            sorted(recs), ["/memory/area/moved.md", "/memory/gone.md", "/memory/moved.md"]
        )
        self.assertEqual(
            (recs["/memory/gone.md"]["status"], recs["/memory/gone.md"]["before_rev"]),
            ("deleted", "g1"),
        )
        self.assertNotIn("moved_to", recs["/memory/gone.md"])
        self.assertEqual(recs["/memory/moved.md"]["moved_to"], "/memory/area/moved.md")
        self.assertEqual(recs["/memory/area/moved.md"]["moved_from"], "/memory/moved.md")
        text = self.run_changes("/memory", "--since", self.SINCE)
        self.assertIn("/memory/moved.md -> /memory/area/moved.md", text)

    def test_whole_store_skips_deletions_unless_asked(self):
        self.store.add(
            "/memory/gone.md", rev_entry("g1", "2026-12-01T00:00:00Z"),
            deleted_at="2026-12-10T03:00:00Z",
        )
        recs, out = self.records("--since", self.SINCE)
        self.assertEqual((recs, out["deleted_checked"]), ({}, False))
        self.assertIn("--deleted", out["notes"][0])
        recs, _ = self.records("--since", self.SINCE, "--deleted")
        self.assertEqual(list(recs), ["/memory/gone.md"])
        recs, _ = self.records("/memory", "--since", self.SINCE, "--no-deleted")
        self.assertEqual(recs, {})

    def test_exclude_filters_before_any_lookup(self):
        self.store.add("/memory/duet-checkin/run-log.md", rev_entry("x", "2026-12-10T05:00:00Z"))
        self.store.add("/drafts/s/raw/a.tsv", rev_entry("y", "2026-12-10T05:00:00Z"))
        self.store.add("/memory/keep.md", rev_entry("k", "2026-12-10T05:00:00Z"))
        recs, _ = self.records(
            "--since", self.SINCE, "--exclude", "*/run-log.md", "--exclude", "**/raw/**",
        )
        self.assertEqual(list(recs), ["/memory/keep.md"])
        self.assertEqual(self.store.revision_lookups(), ["/memory/keep.md"])

    def test_paths_only_uses_the_listing_alone_and_prints_no_rev(self):
        self.store.add(
            "/memory/a.md", rev_entry("LIVE", "2026-12-10T09:00:00Z", 30),
            rev_entry("old", "2026-12-01T00:00:00Z"),
        )
        text = self.run_changes("/memory", "--since", self.SINCE, "--paths-only", "--by-dir")
        self.assertIn("/memory/a.md", text)
        self.assertIn("/memory/  1 file(s)", text)
        self.assertNotIn("LIVE", text)
        self.assertNotIn("old", text)
        self.assertEqual(self.store.revision_lookups(), [])
        with self.assertRaises(cfs.CfsError):
            self.run_changes("--since", self.SINCE, "--paths-only", "--deleted")

    def test_by_dir_summarises_areas(self):
        self.store.add(
            "/memory/estate/a.md", rev_entry("a2", "2026-12-10T05:00:00Z"),
            rev_entry("a1", "2026-12-10T04:00:00Z"), rev_entry("a0", "2026-12-01T00:00:00Z"),
        )
        self.store.add("/memory/estate/b.md", rev_entry("b1", "2026-12-10T05:00:00Z"))
        text = self.run_changes("/memory", "--since", self.SINCE, "--by-dir")
        self.assertIn("/memory/estate/  2 file(s), 3 edit(s)", text)

    def test_window_checks(self):
        with self.assertRaises(cfs.CfsError) as ctx:
            self.run_changes("--since", "40d")
        self.assertIn("30 days", str(ctx.exception))
        with self.assertRaises(cfs.CfsError):
            self.run_changes("--since", self.UNTIL, "--until", self.SINCE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
