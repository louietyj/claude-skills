#!/usr/bin/env python3
"""Offline tests for lmcps. No network, no npx -- the stdio server under test is
fake_mcp_server.py and the HTTP server is a stub in this process.

    python test_lmcps.py
"""
import gzip
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
LMCPS = HERE / "bin" / "lmcps.py"
FAKE = HERE / "fake_mcp_server.py"
LF, CRLF = b"\n", b"\r\n"


def fake_server(mode="plain", **extra):
    cfg = {"command": sys.executable, "args": [str(FAKE), mode]}
    cfg.update(extra)
    return cfg


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lmcps-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.config_path = self.tmp / "config.json"

    def write_config(self, servers, **top):
        # The fake tools declare no annotations, so the default would gate them
        # all. Only TestPermissions is about the gate; everything else opts out.
        for cfg in servers.values():
            cfg.setdefault("permissions", {"default": "allow"})
        self.config_path.write_text(json.dumps({"mcpServers": servers, **top}),
                                    encoding="utf-8")

    def run_lmcps(self, *args, env=None, timeout=30, stdin=None):
        e = dict(os.environ)
        e["LMCPS_HOME"] = str(self.tmp / "home")
        e["LMCPS_CONFIG"] = str(self.config_path)
        e.update(env or {})
        return subprocess.run([sys.executable, str(LMCPS), *args], capture_output=True,
                              text=True, timeout=timeout, env=e, input=stdin)


class TestServers(Base):
    def test_lists_name_transport_and_description(self):
        self.write_config({
            "tomtom": {"type": "http", "url": "https://example.invalid",
                       "description": "geocoding, routing, live traffic"},
            "adder": fake_server(description="adds numbers"),
        })
        r = self.run_lmcps("servers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"adder\s+stdio\s+adds numbers")
        self.assertRegex(r.stdout, r"tomtom\s+http\s+geocoding, routing, live traffic")

    def test_missing_description_points_at_tools(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("servers")
        self.assertIn("lmcps tools adder", r.stdout)

    def test_servers_never_spawns(self):
        """The preferences line runs this at the top of every conversation, so a
        server that cannot start must not make it fail or hang."""
        self.write_config({"broken": {"command": "definitely-not-a-real-binary"}})
        r = self.run_lmcps("servers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("broken", r.stdout)

    def test_unknown_server_names_the_configured_ones(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("tools", "nope")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unknown server 'nope'", r.stderr)
        self.assertIn("adder", r.stderr)


class TestConfigLoading(Base):
    def test_invalid_json_is_reported_with_the_source(self):
        self.config_path.write_text("{not json", encoding="utf-8")
        r = self.run_lmcps("servers")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not valid JSON", r.stderr)

    def test_missing_mcpservers_key(self):
        self.config_path.write_text('{"servers": {}}', encoding="utf-8")
        r = self.run_lmcps("servers")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no `mcpServers` object", r.stderr)

    def test_the_catalog_served_as_the_config_names_the_mix_up(self):
        """A share link follows a rename, so a link made for mcp.json keeps
        working -- and keeps saying mcp.json -- once that file has become the
        catalog. Observed in the wild."""
        self.config_path.write_text(json.dumps(
            {"version": 1, "builtAt": "2026-09-03T07:00:00Z", "servers": {}}),
            encoding="utf-8")
        r = self.run_lmcps("servers")
        self.assertEqual(r.returncode, 1)
        self.assertIn("TOOL INDEX", r.stderr)
        self.assertIn("swapped", r.stderr)

    def test_explicit_config_path_must_exist(self):
        r = self.run_lmcps("servers", env={"LMCPS_CONFIG": str(self.tmp / "gone.json")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("does not exist", r.stderr)

    def test_no_config_anywhere_does_not_fall_back_to_claude_json(self):
        """A fall back to ~/.claude.json would work on a Claude Code machine and
        fail on claude.ai -- the one place it is never tested.

        Runs from a copy of the script with no config beside it. Running it in
        place would pick up the developer's own config-url.txt and pass or fail
        depending on whose checkout it is.
        """
        bare = self.tmp / "skill" / "bin"
        bare.mkdir(parents=True)
        shutil.copy(LMCPS, bare / "lmcps.py")
        e = dict(os.environ)
        e.pop("LMCPS_CONFIG", None)
        e["LMCPS_HOME"] = str(self.tmp / "home")
        r = subprocess.run([sys.executable, str(bare / "lmcps.py"), "servers"],
                           capture_output=True, text=True, timeout=30, env=e)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no config", r.stderr)


class TestTools(Base):
    def test_lists_tools_with_first_description_line_only(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("tools", "adder")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Add two numbers.", r.stdout)
        self.assertNotIn("Second line", r.stdout)
        self.assertIn("boom", r.stdout)

    def test_schema_matches_the_native_tool_definition_shape(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("tools", "adder", "--schema", "add")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        self.assertTrue(r.stdout.startswith('{"description": '))
        schema = json.loads(r.stdout)
        self.assertEqual(list(schema), ["description", "name", "parameters"])
        self.assertEqual(list(schema["parameters"]), sorted(schema["parameters"]))
        # Objects are sorted, arrays are not -- as natively.
        self.assertEqual(schema["parameters"]["required"], ["b", "a"])
        self.assertEqual(schema["name"], "add")
        self.assertIn("a", schema["parameters"]["properties"])

    def test_schema_takes_several_tools_one_line_each(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("tools", "adder", "--schema", "add, boom")
        self.assertEqual(r.returncode, 0, r.stderr)
        names = [json.loads(l)["name"] for l in r.stdout.strip().splitlines()]
        self.assertEqual(names, ["add", "boom"])

    def test_schema_for_unknown_tool_lists_the_real_ones(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("tools", "adder", "--schema", "subtract")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no tool 'subtract'", r.stderr)
        self.assertIn("add", r.stderr)

    def test_server_instructions_are_surfaced(self):
        """MCP servers describe themselves via `instructions` in the initialize
        result. It arrives during a handshake we already pay for, so `tools`
        prints it rather than relying only on the hand-written config line."""
        self.write_config({"adder": fake_server("instructions")})
        r = self.run_lmcps("tools", "adder")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Prefer `add` over doing arithmetic yourself", r.stdout)
        self.assertIn("Fake Adder", r.stdout)

    def test_absent_instructions_are_not_faked(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("tools", "adder")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("None", r.stdout)

    def test_cached_within_a_conversation_and_refresh_bypasses_it(self):
        self.write_config({"adder": fake_server()})
        self.assertEqual(self.run_lmcps("tools", "adder").returncode, 0)

        # Repoint the config at a server that cannot start. A cache hit is now
        # the only way the second call can succeed.
        self.write_config({"adder": fake_server("crash")})
        self.assertEqual(self.run_lmcps("tools", "adder").returncode, 0)
        self.assertEqual(self.run_lmcps("tools", "adder", "--refresh").returncode, 1)


@unittest.skipIf(os.name == "nt", "no flock on Windows")
class TestStartLock(Base):
    """The fake server's `install` mode crashes if two installs overlap."""

    def setUp(self):
        super().setUp()
        install_dir = self.tmp / "npx"
        install_dir.mkdir()
        self.install_env = {"FAKE_INSTALL_DIR": str(install_dir)}

    def start_call(self, secs, timeout=None):
        e = dict(os.environ)
        e.update(LMCPS_HOME=str(self.tmp / "home"), LMCPS_CONFIG=str(self.config_path),
                 FAKE_INSTALL_SECS=str(secs), **self.install_env)
        pre = ["--timeout", str(timeout)] if timeout else []
        return subprocess.Popen([sys.executable, str(LMCPS), *pre, "call", "adder", "add",
                                 '{"a": 1, "b": 2}'], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=e)

    def test_concurrent_first_calls_take_turns(self):
        self.write_config({"adder": fake_server("install")})
        procs = [self.start_call(1.5) for _ in range(2)]
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
            self.assertEqual(out.strip(), "3")

    def test_an_install_orphaned_by_a_timeout_still_holds_the_lock(self):
        """A call killed mid-install leaves npx running. The next call must wait
        for it rather than start a second install beside it."""
        self.write_config({"adder": fake_server("install")})
        killed = self.start_call(4, timeout=1)
        killed.communicate(timeout=30)
        self.assertNotEqual(killed.returncode, 0)
        retry = self.start_call(0)
        out, err = retry.communicate(timeout=30)
        self.assertEqual(retry.returncode, 0, err)
        self.assertIn("waiting for another start of 'adder'", err)


class TestDescribe(Base):
    """`describe` exists so the config's `description` is a cache of what the
    server says about itself, rather than something hand-invented."""

    def test_shows_everything_the_server_says_about_itself(self):
        self.write_config({"adder": fake_server("instructions")})
        r = self.run_lmcps("describe", "adder")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Fake Adder", r.stdout)
        self.assertIn("Add two numbers.", r.stdout)
        self.assertIn("Prefer `add` over doing arithmetic yourself", r.stdout)

    def test_offers_no_generated_description(self):
        """Every mechanical candidate read as a pasteable answer while being a
        bad one. The placeholder has to stay empty, or it gets pasted."""
        self.write_config({"adder": fake_server("instructions")})
        r = self.run_lmcps("describe", "adder")
        self.assertIn('"description": "..."', r.stdout)
        self.assertNotIn('"description": "add', r.stdout)
        self.assertNotIn('"description": "Fake Adder', r.stdout)

    def test_falls_back_to_tool_descriptions_without_instructions(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("describe", "adder")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("adder -- fake, 2 tools", r.stdout)
        self.assertIn("add: Add two numbers.", r.stdout)
        self.assertNotIn("own instructions", r.stdout)


class TestStdioProtocol(Base):
    def test_call_returns_the_text_content(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("call", "adder", "add", '{"a": 1, "b": 2}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "3")

    def test_call_reads_arguments_from_stdin_past_the_argv_limit(self):
        """One argv string is capped at 128 KiB on Linux, too small for a file sent as base64."""
        self.write_config({"adder": fake_server()})
        padding = "x" * 300_000
        r = self.run_lmcps("call", "adder", "add", "-",
                           stdin=json.dumps({"a": 1, "b": 2, "padding": padding}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "3")

    def test_an_image_is_saved_and_its_path_follows_the_caption(self):
        """Only text blocks used to be printed, so a static map came back as its
        caption alone."""
        self.write_config({"adder": fake_server()})
        out = self.tmp / "out"
        r = self.run_lmcps("call", "adder", "snapshot", "{}", "--out-dir", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        caption, placeholder = r.stdout.strip().splitlines()
        self.assertEqual(caption, "Map generated")
        [saved] = out.iterdir()
        self.assertEqual(saved.suffix, ".png")
        self.assertEqual(saved.read_bytes(), b"\x89PNG\r\n\x1a\nfake image body")
        self.assertEqual(placeholder, f"[image: {saved.resolve()} (image/png, 23 bytes)]")

    def test_every_non_text_block_is_accounted_for_and_no_base64_is_printed(self):
        """With no text block the old fallback dumped the raw result, base64 and
        all, onto stdout."""
        self.write_config({"adder": fake_server()})
        out = self.tmp / "out"
        r = self.run_lmcps("call", "adder", "mixed", "{}", "--out-dir", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertRegex(lines[0], r"^\[audio: .*-0\.wav \(audio/wav, 9 bytes\)\]$")
        self.assertRegex(lines[1], r"^\[resource: .*-1\.bin \(application/octet-stream, 3 bytes\)\]$")
        self.assertEqual(lines[2:], ["embedded text",
                                     "[resource_link: https://example.invalid/r]",
                                     "[hologram block, not rendered]"])
        self.assertEqual(sorted(p.read_bytes() for p in out.iterdir()),
                         [b"\x00\x01\x02", b"RIFF-fake"])
        self.assertNotIn("UklGRi1mYWtl", r.stdout)

    def test_log_lines_interleaved_with_responses_are_skipped(self):
        self.write_config({"adder": fake_server("noisy")})
        r = self.run_lmcps("call", "adder", "add", '{"a": 20, "b": 22}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "42")

    def test_a_server_request_is_answered_rather_than_skipped(self):
        """fake_mcp_server 'roots' blocks on roots/list, so skipping the request
        instead of answering it hangs until the timeout."""
        self.write_config({"adder": fake_server("roots")})
        r = self.run_lmcps("--timeout", "15", "call", "adder", "add", '{"a": 2, "b": 3}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "5")

    def test_an_unsupported_server_request_is_declined_not_ignored(self):
        self.write_config({"adder": fake_server("sampling")})
        r = self.run_lmcps("--timeout", "15", "call", "adder", "add", '{"a": 4, "b": 4}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "8")

    def test_json_rpc_ids_are_strings(self):
        """Integer 1 and 2 can collide with a server-initiated request's id."""
        log = self.tmp / "seen.jsonl"
        self.write_config({"adder": fake_server()})
        self.run_lmcps("call", "adder", "add", '{"a": 1, "b": 1}',
                       env={"FAKE_LOG": str(log)})
        ids = [json.loads(l).get("id") for l in log.read_text().splitlines()]
        ids = [i for i in ids if i is not None]
        self.assertTrue(ids)
        for i in ids:
            self.assertIsInstance(i, str, f"id {i!r} is not a string")

    def test_startup_failure_reports_the_servers_own_diagnostic(self):
        self.write_config({"adder": fake_server("crash")})
        r = self.run_lmcps("call", "adder", "add", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAKE_TOKEN is not set", r.stderr)

    def test_timeout_reports_the_servers_own_diagnostic(self):
        """The deadline used to be the one failure that said nothing about the
        server, which is the failure you are least able to reproduce later."""
        self.write_config({"adder": fake_server("hang")})
        r = self.run_lmcps("--timeout", "2", "call", "adder", "add", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("timed out after 2s", r.stderr)
        self.assertIn("waiting on a lock held by nobody", r.stderr)

    def test_a_swallowed_initialize_is_repeated(self):
        """A cold `npx -y <pkg>` drains stdin while installing, so the first
        request never reaches the server that eventually execs. Both sides then
        wait forever and the call dies at whatever the deadline is -- which is
        why it timed out at 120s and again at 300s, and why a warm retry, with
        nothing to install, answered instantly."""
        self.write_config({"adder": fake_server("eatstdin")})
        r = self.run_lmcps("tools", "adder", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Add two numbers.", r.stdout)

    def test_missing_command_is_named(self):
        self.write_config({"ghost": {"command": "definitely-not-a-real-binary"}})
        r = self.run_lmcps("call", "ghost", "x", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("command not found", r.stderr)

    def test_tool_reported_failure_exits_nonzero(self):
        """isError is an in-band failure inside a successful response; printed to
        stdout with exit 0 it would read as the tool having worked."""
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("call", "adder", "boom", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("it went boom", r.stderr)

    def test_protocol_error_is_surfaced(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("call", "adder", "nosuchtool", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unknown tool", r.stderr)

    def test_bad_argument_json_is_rejected_before_spawning(self):
        self.write_config({"adder": fake_server()})
        r = self.run_lmcps("call", "adder", "add", "{a: 1}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not valid JSON", r.stderr)

    def test_unsupported_transport(self):
        self.write_config({"old": {"type": "sse", "url": "https://example.invalid"}})
        r = self.run_lmcps("call", "old", "x", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("'sse' is not supported", r.stderr)


class TestVarExpansion(Base):
    def test_env_var_is_expanded_into_the_servers_environment(self):
        self.write_config({"e": fake_server("echoenv", env={"FAKE_TOKEN": "${TEST_KEY}"})})
        r = self.run_lmcps("call", "e", "whatever", "{}", env={"TEST_KEY": "s3cret"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "s3cret")

    def test_default_is_used_when_unset(self):
        self.write_config({"e": fake_server("echoenv", env={"FAKE_TOKEN": "${NOPE:-fallback}"})})
        r = self.run_lmcps("call", "e", "whatever", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "fallback")

    def test_unset_without_a_default_is_an_error(self):
        self.write_config({"e": fake_server("echoenv", env={"FAKE_TOKEN": "${NOPE}"})})
        r = self.run_lmcps("call", "e", "whatever", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("${NOPE}", r.stderr)


class TestKeyRotation(Base):
    KEYS = [{"label": "a@example.com", "LMCPS_KEY": "key-a"},
            {"label": "b@example.com", "LMCPS_KEY": "key-b"},
            {"label": "c@example.com", "LMCPS_KEY": "key-c"}]

    def echo(self, keys):
        self.write_config({"e": fake_server("echoenv", env={"FAKE_TOKEN": "${LMCPS_KEY}"},
                                            keys=keys)})

    def used(self):
        r = self.run_lmcps("call", "e", "whatever", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_the_chosen_key_is_kept_for_the_conversation(self):
        self.echo(self.KEYS)
        first = self.used()
        self.assertIn(first, ("key-a", "key-b", "key-c"))
        self.assertEqual([self.used() for _ in range(3)], [first] * 3)

    def test_each_conversation_chooses_afresh(self):
        self.echo(self.KEYS[:2])
        seen = set()
        for i in range(16):  # all 16 alike by chance: 1 in 32768
            r = self.run_lmcps("servers", env={"LMCPS_HOME": str(self.tmp / f"h{i}")})
            seen.add("a@example.com" in r.stdout)
        self.assertEqual(seen, {True, False})

    def test_rotate_advances_and_wraps(self):
        self.echo(self.KEYS)
        order = [self.used()]
        for _ in range(3):
            self.assertEqual(self.run_lmcps("rotate", "e").returncode, 0)
            order.append(self.used())
        self.assertEqual(len(set(order[:3])), 3)
        self.assertEqual(order[3], order[0])

    def test_rotate_to_a_label_or_a_number(self):
        self.echo(self.KEYS)
        r = self.run_lmcps("rotate", "e", "b@example.com")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("b@example.com (2 of 3)", r.stdout)
        self.assertEqual(self.used(), "key-b")
        self.run_lmcps("rotate", "e", "3")
        self.assertEqual(self.used(), "key-c")

    def test_rotate_to_an_unknown_key_lists_the_labels(self):
        self.echo(self.KEYS)
        r = self.run_lmcps("rotate", "e", "nobody")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a@example.com, b@example.com, c@example.com", r.stderr)

    def test_rotate_without_keys_is_an_error(self):
        self.write_config({"e": fake_server()})
        r = self.run_lmcps("rotate", "e")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no `keys`", r.stderr)

    def test_an_entry_carries_several_variables_anywhere_in_the_block(self):
        cfg = fake_server("echoenv", env={"FAKE_TOKEN": "${ID}:${SECRET}"},
                          keys=[{"label": "only", "ID": "id1", "SECRET": "s1"}])
        cfg["args"] = cfg["args"] + ["${ID}"]  # the fake ignores extra args
        self.write_config({"e": cfg})
        self.assertEqual(self.used(), "id1:s1")

    def test_a_bare_string_is_lmcps_key_labelled_by_position(self):
        self.echo(["only-key"])
        self.assertEqual(self.used(), "only-key")
        self.assertIn("[key: #1 (1 of 1)]", self.run_lmcps("servers").stdout)

    def test_servers_and_tools_name_the_key_but_never_print_it(self):
        self.echo(self.KEYS)
        self.run_lmcps("rotate", "e", "a@example.com")
        for verb in (("servers",), ("tools", "e")):
            out = self.run_lmcps(*verb).stdout
            self.assertIn("[key: a@example.com (1 of 3) -- `lmcps rotate e`", out)
            self.assertNotIn("key-a", out)

    def test_a_failed_call_says_which_key_it_used(self):
        self.write_config({"e": fake_server(keys=self.KEYS)})
        self.run_lmcps("rotate", "e", "c@example.com")
        r = self.run_lmcps("call", "e", "boom", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[key: c@example.com (3 of 3)", r.stderr)

    def per_call(self, mode="echoenv"):
        cfg = fake_server(mode, env={"FAKE_TOKEN": "${LMCPS_KEY}"}, keys=self.KEYS[:2])
        cfg["key_mode"] = "per_call"
        self.write_config({"e": cfg})

    def test_per_call_mode_draws_a_key_for_every_call(self):
        self.per_call()
        seen = {self.used() for _ in range(16)}  # all 16 alike by chance: 1 in 32768
        self.assertEqual(seen, {"key-a", "key-b"})

    def test_per_call_mode_has_nothing_to_rotate(self):
        self.per_call()
        r = self.run_lmcps("rotate", "e")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nothing to rotate", r.stderr)

    def test_per_call_mode_lists_the_pool_and_names_the_failed_calls_key(self):
        self.per_call("plain")
        self.assertIn("[keys: 2, a random one per call]", self.run_lmcps("servers").stdout)
        r = self.run_lmcps("call", "e", "boom", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, r"\[key this call: [ab]@example\.com \([12] of 2, random per call\)\]")
        self.assertNotIn("key-a", r.stderr + r.stdout)

    def test_an_unknown_key_mode_is_refused(self):
        cfg = fake_server(keys=self.KEYS, description="d")
        cfg["key_mode"] = "shuffle"
        self.write_config({"e": cfg})
        self.assertIn("`key_mode` must be one of", self.run_lmcps("servers").stdout)

    def test_a_malformed_pool_does_not_break_servers(self):
        self.write_config({"e": fake_server(keys="not-a-list", description="d"),
                           "f": fake_server(description="still listed")})
        r = self.run_lmcps("servers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("keys misconfigured", r.stdout)
        self.assertIn("still listed", r.stdout)


class StubHandler(BaseHTTPRequestHandler):
    """A JSON-RPC endpoint that records the headers it was sent."""
    seen_headers = {}
    mode = "json"
    methods = []
    live_sessions = set()

    def do_POST(self):
        # Lowercased: urllib title-cases outgoing header names, so `tomtom-api-key`
        # leaves as `Tomtom-api-key`. Header names are case-insensitive per RFC
        # 9110 and every server framework folds them, so this is not worth
        # fighting -- but asserting on the exact case sent would be a lie.
        StubHandler.seen_headers = {k.lower(): v for k, v in self.headers.items()}
        if StubHandler.mode == "401":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"no bearer token provided")
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        StubHandler.methods.append(body["method"])
        sid = self.headers.get("Mcp-Session-Id")
        if StubHandler.mode == "session" and body["method"] != "initialize":
            # Apify's behaviour, as measured: 400 without a session, 404 for one
            # it does not know.
            if sid is None:
                return self.reply(400, {"error": "No valid session ID provided"})
            if sid not in StubHandler.live_sessions:
                return self.reply(404, {"error": f"Session ID {sid} not found"})
        if "id" not in body:  # a notification
            return self.reply(202, None)
        payload = {"jsonrpc": "2.0", "id": body["id"]}
        extra = {}
        if body["method"] == "initialize":
            if StubHandler.mode == "no-initialize":
                payload["error"] = {"code": -32601, "message": "not supported"}
            else:
                payload["result"] = {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "serverInfo": {"name": "stub-maps",
                                                    "title": "Stub Maps Server"}}
                if StubHandler.mode == "session":
                    sid = f"sess-{len(StubHandler.live_sessions) + 1}"
                    StubHandler.live_sessions.add(sid)
                    extra["Mcp-Session-Id"] = sid
        elif body["method"] == "tools/list":
            payload["result"] = {"tools": [{"name": "geocode", "description": "Find a place.",
                                            "inputSchema": {"type": "object"}}]}
        else:
            payload["result"] = {"content": [{"type": "text", "text": "51.5,-0.1"}]}
        raw = json.dumps(payload)
        if StubHandler.mode in ("sse", "session"):
            raw = f"event: message\ndata: {raw}\n\n"
        self.reply(200, raw, extra)

    def reply(self, code, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        data = None
        if body is not None:
            data = (body if isinstance(body, str) else json.dumps(body)).encode()
            if StubHandler.mode == "gzip":
                data = gzip.compress(data)
                self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if data is not None:
            self.wfile.write(data)

    def do_GET(self):
        """Serves the config file, standing in for the Dropbox shared link."""
        # Lowercased: urllib title-cases outgoing header names, so `tomtom-api-key`
        # leaves as `Tomtom-api-key`. Header names are case-insensitive per RFC
        # 9110 and every server framework folds them, so this is not worth
        # fighting -- but asserting on the exact case sent would be a lie.
        StubHandler.seen_headers = {k.lower(): v for k, v in self.headers.items()}
        StubHandler.last_path = self.path
        if StubHandler.mode == "deadlink":
            # What Dropbox actually serves once the linked file is gone: 200, and
            # a web page.
            body = "<!DOCTYPE html><html><body>This link doesn't work</body></html>"
        else:
            body = json.dumps({"mcpServers": {"fetched": {
                "type": "http", "url": "http://x.invalid",
                "description": "came over the wire"}}})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


class TestHttp(Base):
    def setUp(self):
        super().setUp()
        StubHandler.mode = "json"
        StubHandler.seen_headers = {}
        StubHandler.methods = []
        StubHandler.live_sessions = set()
        self.httpd = HTTPServer(("127.0.0.1", 0), StubHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"

    def test_a_non_allowlisted_header_name_is_sent_verbatim(self):
        """The entire reason this path exists: claude.ai's connectors reject
        `tomtom-api-key` at save time, so it can only be sent from here."""
        self.write_config({"maps": {"type": "http", "url": self.url,
                                    "headers": {"tomtom-api-key": "${MAPS_KEY}"}}})
        r = self.run_lmcps("call", "maps", "geocode", '{"q": "London"}',
                           env={"MAPS_KEY": "abc123"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "51.5,-0.1")
        self.assertEqual(StubHandler.seen_headers.get("tomtom-api-key"), "abc123")

    def test_no_authorization_header_is_invented(self):
        """The ported code demanded an OAuth token whenever Authorization was
        absent, which killed exactly the header-auth servers this exists for."""
        self.write_config({"maps": {"type": "http", "url": self.url,
                                    "headers": {"tomtom-api-key": "k"}}})
        self.assertEqual(self.run_lmcps("call", "maps", "geocode", "{}").returncode, 0)
        self.assertNotIn("authorization", StubHandler.seen_headers)

    def test_urllibs_default_user_agent_is_not_sent(self):
        """Cloudflare blocks `Python-urllib/*` with a 403 (error 1010)."""
        self.write_config({"maps": {"type": "http", "url": self.url}})
        self.assertEqual(self.run_lmcps("call", "maps", "geocode", "{}").returncode, 0)
        self.assertNotIn("python-urllib", StubHandler.seen_headers["user-agent"].lower())

    def test_streamable_http_alias(self):
        self.write_config({"maps": {"type": "streamable-http", "url": self.url}})
        self.assertEqual(self.run_lmcps("tools", "maps").returncode, 0)

    def test_sse_framed_response_is_unwrapped(self):
        StubHandler.mode = "sse"
        self.write_config({"maps": {"type": "http", "url": self.url}})
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "51.5,-0.1")

    def test_gzipped_response_is_decompressed(self):
        """urllib never decompresses, and some servers gzip without being asked
        (the claude.ai relay did, 2026-11-09)."""
        StubHandler.mode = "gzip"
        self.write_config({"maps": {"type": "http", "url": self.url}})
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "51.5,-0.1")
        self.assertEqual(StubHandler.seen_headers.get("accept-encoding"), "identity")

    def test_401_says_the_headers_were_rejected(self):
        StubHandler.mode = "401"
        self.write_config({"maps": {"type": "http", "url": self.url,
                                    "headers": {"tomtom-api-key": "wrong"}}})
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("rejected the configured headers", r.stderr)

    def test_describe_over_http_asks_for_serverinfo(self):
        """`describe` must not report a server as saying nothing about itself
        when it was never asked. TomTom answers initialize with a serverInfo and
        no instructions."""
        self.write_config({"maps": {"type": "http", "url": self.url}})
        r = self.run_lmcps("describe", "maps")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Stub Maps Server", r.stdout)
        self.assertNotIn("no serverInfo", r.stdout)
        self.assertIn("geocode: Find a place.", r.stdout)

    def test_a_server_refusing_initialize_still_lists_tools(self):
        StubHandler.mode = "no-initialize"
        self.write_config({"maps": {"type": "http", "url": self.url}})
        r = self.run_lmcps("tools", "maps")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("geocode", r.stdout)

    def test_a_session_is_opened_and_reused_across_calls(self):
        StubHandler.mode = "session"
        self.write_config({"maps": {"type": "http", "url": self.url}})
        for _ in range(2):
            r = self.run_lmcps("call", "maps", "geocode", "{}")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "51.5,-0.1")
        self.assertEqual(StubHandler.methods, [
            "initialize", "notifications/initialized", "tools/call", "tools/call"])
        self.assertEqual(StubHandler.seen_headers.get("mcp-session-id"), "sess-1")
        self.assertEqual(StubHandler.seen_headers.get("mcp-protocol-version"), "2025-06-18")

    def test_an_expired_session_is_reopened_once(self):
        StubHandler.mode = "session"
        self.write_config({"maps": {"type": "http", "url": self.url}})
        self.assertEqual(self.run_lmcps("call", "maps", "geocode", "{}").returncode, 0)
        StubHandler.live_sessions.clear()  # the server forgot it
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(StubHandler.seen_headers.get("mcp-session-id"), "sess-1")
        self.assertEqual(StubHandler.methods.count("initialize"), 2)

    def test_changed_headers_open_a_new_session(self):
        """A session belongs to the credentials that opened it. Presenting it
        under a different key would at best 404 and at worst act as the wrong
        account."""
        StubHandler.mode = "session"
        self.write_config({"maps": {"type": "http", "url": self.url,
                                    "headers": {"Authorization": "Bearer ${K}"}}})
        self.run_lmcps("call", "maps", "geocode", "{}", env={"K": "a"})
        self.run_lmcps("call", "maps", "geocode", "{}", env={"K": "b"})
        self.assertEqual(StubHandler.methods.count("initialize"), 2)
        self.run_lmcps("call", "maps", "geocode", "{}", env={"K": "a"})
        self.assertEqual(StubHandler.methods.count("initialize"), 2)

    def test_rotating_the_key_opens_a_session_under_the_new_one(self):
        StubHandler.mode = "session"
        self.write_config({"maps": {"type": "http", "url": self.url,
                                    "headers": {"Authorization": "Bearer ${LMCPS_KEY}"},
                                    "keys": ["a", "b"]}})
        self.run_lmcps("rotate", "maps", "1")
        self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(StubHandler.seen_headers["authorization"], "Bearer a")
        self.run_lmcps("rotate", "maps")
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(StubHandler.seen_headers["authorization"], "Bearer b")
        self.assertEqual(StubHandler.seen_headers["mcp-session-id"], "sess-2")

    def test_a_stateless_server_is_initialized_once_per_conversation(self):
        self.write_config({"maps": {"type": "http", "url": self.url}})
        for _ in range(2):
            self.assertEqual(self.run_lmcps("call", "maps", "geocode", "{}").returncode, 0)
        self.assertEqual(StubHandler.methods, [
            "initialize", "notifications/initialized", "tools/call", "tools/call"])
        self.assertNotIn("mcp-session-id", StubHandler.seen_headers)

    def test_http_tool_lists_are_not_cached(self):
        """A session's tools can change mid-conversation."""
        self.write_config({"maps": {"type": "http", "url": self.url}})
        self.run_lmcps("tools", "maps")
        self.run_lmcps("tools", "maps")
        self.assertEqual(StubHandler.methods.count("tools/list"), 2)

    def test_unreachable_url(self):
        self.write_config({"maps": {"type": "http", "url": "http://127.0.0.1:1/mcp"}})
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot reach 'maps'", r.stderr)


class TestConfigOverHttp(Base):
    """The shared-link path: fetch once, cache, and re-fetch only on `refresh`."""

    def setUp(self):
        super().setUp()
        self.httpd = HTTPServer(("127.0.0.1", 0), StubHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.skill_dir = self.tmp / "skill"
        (self.skill_dir / "bin").mkdir(parents=True)
        shutil.copy(LMCPS, self.skill_dir / "bin" / "lmcps.py")
        port = self.httpd.server_address[1]
        (self.skill_dir / "config-url.txt").write_text(
            f"# a Dropbox shared link\nhttp://127.0.0.1:{port}/config.json?rlkey=abc\n",
            encoding="utf-8")

    def run_linked(self, *args):
        e = dict(os.environ)
        e.pop("LMCPS_CONFIG", None)
        e["LMCPS_HOME"] = str(self.tmp / "home")
        return subprocess.run([sys.executable, str(self.skill_dir / "bin" / "lmcps.py"), *args],
                              capture_output=True, text=True, timeout=30, env=e)

    def test_fetches_caches_and_busts_the_cdn(self):
        r = self.run_linked("servers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("came over the wire", r.stdout)
        self.assertIn("rlkey=abc", StubHandler.last_path)
        self.assertIn("dl=1", StubHandler.last_path)
        self.assertRegex(StubHandler.last_path, r"[?&]_=\d+")
        self.assertTrue((self.tmp / "home" / "config.json").is_file())

        # Second run must be served from the cache, so take the server away.
        self.httpd.shutdown()
        self.assertEqual(self.run_linked("servers").returncode, 0)

    def test_refresh_reports_what_it_found(self):
        r = self.run_linked("refresh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("fetched", r.stdout)

    def test_a_link_whose_file_is_gone_says_so(self):
        """Dropbox answers 200 with a web page once the linked file is deleted,
        moved out, or unshared -- reported as "not valid JSON" until now."""
        StubHandler.mode = "deadlink"
        self.addCleanup(setattr, StubHandler, "mode", "json")
        r = self.run_linked("servers")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no longer resolves to a file", r.stderr)
        self.assertNotIn("not valid JSON", r.stderr)


class LinkHandler(BaseHTTPRequestHandler):
    """Serves both share links: the config, which names the catalog, and the catalog."""
    paths = []

    def do_GET(self):
        LinkHandler.paths.append(self.path)
        port = self.server.server_address[1]
        if self.path.startswith("/catalog.json"):
            body = catalog({"fetched": indexed("lookup")})
        else:
            body = {"catalogUrl": f"http://127.0.0.1:{port}/catalog.json?rlkey=c",
                    "mcpServers": {"fetched": {"type": "http", "url": "http://x.invalid",
                                               "description": "came over the wire"}}}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *a):
        pass


class TestCatalogPrefetch(Base):
    """A catalog link on config-url.txt's second line downloads alongside the config."""

    run_linked = TestConfigOverHttp.run_linked

    def setUp(self):
        super().setUp()
        LinkHandler.paths = []
        self.httpd = HTTPServer(("127.0.0.1", 0), LinkHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.skill_dir = self.tmp / "skill"
        (self.skill_dir / "bin").mkdir(parents=True)
        shutil.copy(LMCPS, self.skill_dir / "bin" / "lmcps.py")
        self.port = self.httpd.server_address[1]

    def link(self, catalog_path):
        (self.skill_dir / "config-url.txt").write_text(
            f"http://127.0.0.1:{self.port}/config.json?rlkey=abc\n"
            f"http://127.0.0.1:{self.port}/{catalog_path}?rlkey=c\n", encoding="utf-8")

    def test_a_matching_link_is_prefetched_with_the_config(self):
        self.link("catalog.json")
        # `refresh` loads only the config, so a cached catalog means the prefetch ran.
        self.assertEqual(self.run_linked("refresh").returncode, 0)
        self.assertTrue((self.tmp / "home" / "catalog.json").is_file())

        self.httpd.shutdown()
        r = self.run_linked("servers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lookup", r.stdout)

    def test_a_link_the_config_does_not_name_is_ignored(self):
        self.link("stale.json")
        self.assertEqual(self.run_linked("refresh").returncode, 0)
        self.assertFalse((self.tmp / "home" / "catalog.json").exists())


def catalog(servers, built_at="2099-01-01T00:00:00Z"):
    return {"version": 1, "builtAt": built_at, "builtBy": "test", "servers": servers}


def indexed(*names):
    return {"builtAt": "2099-01-01T00:00:00Z", "error": None,
            "tools": [{"name": n, "description": f"does {n}"} for n in names]}


class TestCatalogDisplay(Base):
    """`servers` with an index. Every degradation case has to print something and
    none of them may fail: this runs at the top of every conversation."""

    def setUp(self):
        super().setUp()
        self.catalog_path = self.tmp / "catalog.json"
        self.write_config({"adder": fake_server(description="adds numbers")})

    def run_with(self, cat):
        self.catalog_path.write_text(json.dumps(cat) if isinstance(cat, dict) else cat,
                                     encoding="utf-8")
        return self.run_lmcps("servers", env={"LMCPS_CATALOG": str(self.catalog_path)})

    def test_tool_lines_are_printed_under_their_server(self):
        r = self.run_with(catalog({"adder": indexed("add", "boom")}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"adder\s+stdio\s+adds numbers")
        self.assertIn("  add, boom\n", r.stdout)

    def test_the_framing_says_parameters_are_not_known(self):
        r = self.run_with(catalog({"adder": indexed("add")}))
        self.assertIn("do not guess", r.stdout)
        self.assertIn("--schema", r.stdout)

    def test_a_missing_catalog_degrades_to_the_plain_listing(self):
        r = self.run_lmcps("servers", env={"LMCPS_CATALOG": str(self.tmp / "nope.json")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"adder\s+stdio\s+adds numbers")
        self.assertIn("No tool index available", r.stdout)

    def test_a_corrupt_catalog_degrades_rather_than_failing(self):
        r = self.run_with("{not json at all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"adder\s+stdio\s+adds numbers")
        self.assertIn("No tool index available", r.stdout)

    def test_a_server_the_config_dropped_is_not_printed(self):
        r = self.run_with(catalog({"adder": indexed("add"), "ghost": indexed("haunt")}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("ghost", r.stdout)
        self.assertNotIn("haunt", r.stdout)

    def test_a_server_the_index_has_not_seen_says_so(self):
        r = self.run_with(catalog({}))
        self.assertIn("(tools not indexed -- lmcps tools adder)", r.stdout)

    def test_a_per_server_error_is_surfaced(self):
        r = self.run_with(catalog({"adder": {"tools": [], "error": "npx: not found"}}))
        self.assertIn("(index failed: npx: not found)", r.stdout)

    def test_a_stale_index_reports_the_routine_may_be_broken(self):
        old = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = self.run_with(catalog({"adder": indexed("add")}, built_at=old))
        self.assertIn("3d ago", r.stdout)
        self.assertIn("may be broken", r.stdout)

    def test_a_fresh_index_says_nothing_about_staleness(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = self.run_with(catalog({"adder": indexed("add")}, built_at=now))
        self.assertNotIn("may be broken", r.stdout)

    def test_lists_every_name_and_no_descriptions(self):
        entry = {"builtAt": "2099-01-01T00:00:00Z", "error": None,
                 "tools": [{"name": f"t{i}", "description": "x " * 200} for i in range(45)]}
        r = self.run_with(catalog({"adder": entry}))
        listed = " ".join(l.strip() for l in r.stdout.splitlines() if l.startswith("  t"))
        self.assertEqual(listed.split(", "), [f"t{i}" for i in range(45)])
        self.assertNotIn("x x", r.stdout)
        self.assertTrue(all(len(l) <= 100 for l in r.stdout.splitlines() if l.startswith("  t")))

    def test_servers_still_spawns_nothing_with_an_index(self):
        self.write_config({"adder": {"command": "definitely-not-a-real-binary",
                                     "description": "adds numbers"}})
        r = self.run_with(catalog({"adder": indexed("add")}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("  add\n", r.stdout)


class TestIndexBuild(Base):
    """`lmcps index`: spawn, enumerate, merge, emit. No store, ever."""

    def build(self, *args, **kw):
        r = self.run_lmcps("index", *args, **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_builds_names_and_blurbs_from_a_live_server(self):
        self.write_config({"adder": fake_server(description="adds numbers")})
        out = json.loads(self.build().stdout)
        self.assertEqual(out["version"], 1)
        names = [t["name"] for t in out["servers"]["adder"]["tools"]]
        self.assertIn("add", names)
        add = next(t for t in out["servers"]["adder"]["tools"] if t["name"] == "add")
        # Stored whole, including the second line that listings drop.
        self.assertEqual(add["description"],
                         "Add two numbers.\nSecond line ignored by listings.")

    def test_carries_no_schemas(self):
        self.write_config({"adder": fake_server(description="adds numbers")})
        out = json.loads(self.build().stdout)
        self.assertNotIn("inputSchema", json.dumps(out))

    def test_built_by_is_stamped_through(self):
        self.write_config({"adder": fake_server(description="adds numbers")})
        out = json.loads(self.build("--built-by", "refresh.py@deadbeef").stdout)
        self.assertEqual(out["builtBy"], "refresh.py@deadbeef")

    def test_a_timed_out_server_reports_what_it_said(self):
        """The child hits its own watchdog and exits, so this arrives as a
        non-zero return, not a TimeoutExpired -- and `why` is one line by
        contract. The server's own diagnostic has to reach the log some other
        way or a cron timeout stays unreadable."""
        self.write_config({"adder": fake_server("hang")})
        r = self.build("--per-server-timeout", "2")
        out = json.loads(r.stdout)
        self.assertIn("timed out after 2s", out["servers"]["adder"]["error"])
        self.assertIn("waiting on a lock held by nobody", r.stderr)

    def test_a_broken_server_does_not_stop_the_build(self):
        self.write_config({"adder": fake_server(description="adds numbers"),
                           "broken": {"command": "definitely-not-a-real-binary",
                                      "description": "nope"}})
        out = json.loads(self.build().stdout)
        self.assertTrue(out["servers"]["adder"]["tools"])
        self.assertTrue(out["servers"]["broken"]["error"])

    def test_a_failed_server_keeps_its_last_good_entry(self):
        self.write_config({"broken": {"command": "definitely-not-a-real-binary",
                                      "description": "nope"}})
        prev = self.tmp / "prev.json"
        prev.write_text(json.dumps(catalog({"broken": indexed("worked-before")})),
                        encoding="utf-8")
        out = json.loads(self.build("--previous", str(prev)).stdout)
        self.assertEqual([t["name"] for t in out["servers"]["broken"]["tools"]],
                         ["worked-before"])

    def test_a_server_that_left_the_config_is_dropped_from_the_merge(self):
        self.write_config({"adder": fake_server(description="adds numbers")})
        prev = self.tmp / "prev.json"
        prev.write_text(json.dumps(catalog({"adder": indexed("add"),
                                            "ghost": indexed("haunt")})),
                        encoding="utf-8")
        out = json.loads(self.build("--previous", str(prev)).stdout)
        self.assertNotIn("ghost", out["servers"])

    def test_out_writes_a_file_and_keeps_stdout_clean(self):
        self.write_config({"adder": fake_server(description="adds numbers")})
        dest = self.tmp / "catalog.json"
        r = self.build("--out", str(dest))
        self.assertEqual(r.stdout.strip(), "")
        self.assertTrue(json.loads(dest.read_text(encoding="utf-8"))["servers"])

    def test_tools_json_is_the_raw_entry(self):
        self.write_config({"adder": fake_server(description="adds numbers")})
        r = self.run_lmcps("tools", "adder", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        entry = json.loads(r.stdout)
        self.assertIn("add", [t["name"] for t in entry["tools"]])
        self.assertIn("inputSchema", entry["tools"][0])


class TestRefreshBuild(Base):
    """refresh.py's one piece of local logic. Everything else it does is Dropbox
    HTTP, which needs the network; this is the part a fixture can reach."""

    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location(
            "refresh", HERE / "routine" / "refresh.py")
        self.refresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.refresh)

    def build(self, config, previous=None):
        return json.loads(self.refresh.build(
            str(LMCPS), json.dumps({"mcpServers": config}),
            json.dumps(previous) if previous else None, "refresh.py@test", self.tmp))

    def test_hands_the_config_to_index_and_takes_back_a_catalog(self):
        out = self.build({"adder": fake_server(description="adds numbers")})
        self.assertEqual(out["builtBy"], "refresh.py@test")
        self.assertIn("add", [t["name"] for t in out["servers"]["adder"]["tools"]])

    def test_previous_is_passed_through_for_the_merge(self):
        out = self.build({"broken": {"command": "definitely-not-a-real-binary"}},
                         previous=catalog({"broken": indexed("worked-before")}))
        self.assertEqual([t["name"] for t in out["servers"]["broken"]["tools"]],
                         ["worked-before"])

    def test_the_setup_script_reproduces_refresh_py_verbatim(self):
        """The heredoc must be quoted, or every $VAR in refresh.py is expanded at
        write time -- silent mangling that only shows up five hours later."""
        r = subprocess.run([sys.executable, str(HERE / "routine" / "make-setup-script.py")],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("<<'REFRESH_PY_EOF'", r.stdout)
        body = (HERE / "routine" / "refresh.py").read_text(encoding="utf-8")
        self.assertIn(body, r.stdout.replace("\r\n", "\n"))
        self.assertTrue(r.stdout.rstrip().endswith("exit 0"))


class LedgerHandler(BaseHTTPRequestHandler):
    """Stands in for the authorize worker's /redeem."""
    answer = {"ok": True, "kind": "call"}
    bodies = []

    def do_POST(self):
        LedgerHandler.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        raw = json.dumps(LedgerHandler.answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class TestPermissions(Base):
    def setUp(self):
        super().setUp()
        LedgerHandler.answer = {"ok": True, "kind": "call"}
        LedgerHandler.bodies = []
        self.httpd = HTTPServer(("127.0.0.1", 0), LedgerHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.ledger = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.log = self.tmp / "fake.log"

    def configure(self, permissions=None, mode="plain", ledger=True):
        cfg = fake_server(mode, env={"FAKE_LOG": str(self.log)})
        cfg["permissions"] = permissions if permissions is not None else {}
        self.write_config({"adder": cfg}, **({"authorizeUrl": self.ledger} if ledger else {}))

    def call_add(self, *extra):
        return self.run_lmcps("call", "adder", "add", '{"a": 2, "b": 3}', *extra)

    def sent_methods(self):
        if not self.log.is_file():
            return []
        return [json.loads(l).get("method") for l in self.log.read_text().splitlines()]

    def test_a_denied_tool_never_spawns_the_server(self):
        self.configure({"deny": ["add"]})
        r = self.call_add()
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertIn("denied", r.stderr)
        self.assertEqual(self.sent_methods(), [])
        self.assertEqual(LedgerHandler.bodies, [])

    def test_deny_beats_ask_beats_allow(self):
        self.configure({"deny": ["add"], "ask": ["add"], "allow": ["add"]})
        self.assertEqual(self.call_add().returncode, 5)
        self.configure({"ask": ["a*"], "allow": ["add"]})
        LedgerHandler.answer = {"ok": False}
        self.assertEqual(self.call_add().returncode, 4)

    def test_an_approved_call_runs_and_sends_this_conversations_id(self):
        self.configure({"ask": ["add"]})
        r = self.call_add()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "5")
        conv = (self.tmp / "home" / "conversation.txt").read_text()
        self.assertRegex(conv, r"^[a-z2-9]{8}$")
        self.assertEqual(LedgerHandler.bodies, [{"conversation": conv, "server": "adder",
                                                 "tool": "add", "args": {"a": 2, "b": 3}}])
        servers = self.run_lmcps("servers")
        self.assertIn(f"id for approvals: {conv}", servers.stdout)

    def test_no_approval_prints_the_authorize_call_and_sends_nothing(self):
        self.configure({"ask": ["add"]})
        LedgerHandler.answer = {"ok": False}
        r = self.call_add()
        self.assertEqual(r.returncode, 4, r.stderr)
        conv = (self.tmp / "home" / "conversation.txt").read_text()
        line = next(l for l in r.stderr.splitlines() if l.strip().startswith("authorize_call "))
        self.assertEqual(json.loads(line.split(" ", 3)[-1]),
                         {"conversation": conv, "server": "adder", "tool": "add",
                          "args": {"a": 2, "b": 3}})
        self.assertIn("authorize_tool_for_conversation", r.stderr)
        self.assertNotIn("tools/call", self.sent_methods())

    def test_a_server_that_never_starts_does_not_spend_the_approval(self):
        self.write_config({"adder": {**fake_server("crash"), "permissions": {"ask": ["add"]}}},
                          authorizeUrl=self.ledger)
        r = self.call_add()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(LedgerHandler.bodies, [])

    def test_read_only_tools_run_and_others_are_asked_by_default(self):
        self.configure(mode="annotated")
        LedgerHandler.answer = {"ok": False}
        self.assertEqual(self.call_add().returncode, 0)
        self.assertEqual(LedgerHandler.bodies, [])
        r = self.run_lmcps("call", "adder", "boom", "{}")
        self.assertEqual(r.returncode, 4, r.stderr)

    def test_a_tool_with_no_annotation_is_asked(self):
        self.configure()
        LedgerHandler.answer = {"ok": False}
        self.assertEqual(self.call_add().returncode, 4)

    def test_default_allow_and_default_ask(self):
        self.configure({"default": "allow"}, ledger=False)
        self.assertEqual(self.call_add().returncode, 0)
        self.configure({"default": "ask"}, mode="annotated")
        LedgerHandler.answer = {"ok": False}
        self.assertEqual(self.call_add().returncode, 4)

    def test_without_an_authorize_url_an_asked_tool_cannot_run(self):
        self.configure({"ask": ["add"]}, ledger=False)
        r = self.call_add()
        self.assertEqual(r.returncode, 4)
        self.assertIn("authorizeUrl", r.stderr)

    def test_an_unreachable_ledger_fails_closed(self):
        self.configure({"ask": ["add"]})
        self.httpd.shutdown()
        self.httpd.server_close()
        r = self.call_add()
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot reach the approval ledger", r.stderr)
        self.assertNotIn("tools/call", self.sent_methods())

    def test_malformed_permissions_fail_closed(self):
        self.configure({"default": "sometimes"})
        r = self.call_add()
        self.assertEqual(r.returncode, 5)
        self.assertIn("permissions.default", r.stderr)

    def test_the_conversation_id_is_kept(self):
        self.configure({"ask": ["add"]})
        self.call_add()
        self.call_add()
        self.assertEqual(LedgerHandler.bodies[0]["conversation"],
                         LedgerHandler.bodies[1]["conversation"])

    def test_a_refusal_does_not_blame_the_key(self):
        self.write_config({"adder": {**fake_server(), "keys": ["k1", "k2"],
                                     "permissions": {"deny": ["add"]}}})
        r = self.call_add()
        self.assertNotIn("[key:", r.stderr)

    def test_tools_marks_asked_and_denied_tools(self):
        self.configure({"deny": ["boom"]}, mode="annotated")
        r = self.run_lmcps("tools", "adder")
        self.assertRegex(r.stdout, r"(?m)^add\s+Add two")
        self.assertRegex(r.stdout, r"(?m)^boom \[deny\]\s+Always fails")
        self.configure(mode="annotated")
        r = self.run_lmcps("tools", "adder", "--refresh")
        self.assertRegex(r.stdout, r"(?m)^boom \[ask\]")

    def test_servers_marks_from_the_index_only_when_it_carries_hints(self):
        self.configure()
        path = self.tmp / "catalog.json"
        hinted = {"builtAt": "2099-01-01T00:00:00Z", "error": None, "tools": [
            {"name": "add", "description": "does add", "readOnly": True},
            {"name": "boom", "description": "does boom", "readOnly": None}]}
        path.write_text(json.dumps(catalog({"adder": hinted})))
        r = self.run_lmcps("servers", env={"LMCPS_CATALOG": str(path)})
        self.assertIn("  add, boom [ask]\n", r.stdout)
        path.write_text(json.dumps(catalog({"adder": indexed("add", "boom")})))
        r = self.run_lmcps("servers", env={"LMCPS_CATALOG": str(path)})
        self.assertIn("  add, boom\n", r.stdout)

    def test_the_index_records_read_only_hints(self):
        self.configure(mode="annotated")
        out = json.loads(self.run_lmcps("index").stdout)
        hints = {t["name"]: t["readOnly"] for t in out["servers"]["adder"]["tools"]}
        self.assertEqual(hints, {"add": True, "boom": False})

    def test_an_http_server_is_gated_before_the_call_is_sent(self):
        StubHandler.mode, StubHandler.methods = "json", []
        stub = HTTPServer(("127.0.0.1", 0), StubHandler)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        self.write_config({"maps": {"type": "http", "url": f"http://127.0.0.1:{stub.server_address[1]}/mcp",
                                    "permissions": {"ask": ["geocode"]}}}, authorizeUrl=self.ledger)
        LedgerHandler.answer = {"ok": False}
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertNotIn("tools/call", StubHandler.methods)
        LedgerHandler.answer = {"ok": True, "kind": "call"}
        r = self.run_lmcps("call", "maps", "geocode", "{}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tools/call", StubHandler.methods)


class TestPackaging(Base):
    """The zip is the artefact that actually runs, and it runs on Linux."""

    def setUp(self):
        super().setUp()
        self.skill = self.tmp / "skill"
        (self.skill / "bin").mkdir(parents=True)
        (self.skill / "references").mkdir(parents=True)
        for member in ("SKILL.md", "setup.sh", "bin/lmcps.py", "package.py",
                       "references/config.md"):
            shutil.copy(HERE / member, self.skill / member)
        # CRLF here too: config-url.txt is hand-pasted, so it routinely has it.
        (self.skill / "config-url.txt").write_bytes(
            CRLF.join([b"# a link", b"https://example.invalid/mcp.json?rlkey=abc", b""]))

    def test_crlf_is_normalised_on_the_way_into_the_zip(self):
        """A CRLF shebang makes bash reject the script outright. Windows text-mode
        writes reintroduce it silently, and .gitattributes only covers tracked
        files -- so the zip is the last place it can be caught."""
        sh = self.skill / "setup.sh"
        sh.write_bytes(sh.read_bytes().replace(LF, CRLF))
        r = subprocess.run([sys.executable, str(self.skill / "package.py")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with zipfile.ZipFile(self.skill / "local-mcps.zip") as zf:
            self.assertTrue(zf.namelist())
            for member in zf.namelist():
                self.assertNotIn(CRLF, zf.read(member), f"{member} has CRLF")

    def test_refuses_to_build_without_a_config_source(self):
        (self.skill / "config-url.txt").unlink()
        r = subprocess.run([sys.executable, str(self.skill / "package.py")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("No config source", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
