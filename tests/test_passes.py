import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

import _path  # noqa: F401

import passes
from common import Pair


class UsageLimitTest(unittest.TestCase):
    def test_hand_written_429(self):
        self.assertTrue(passes.is_usage_limit("API Error: 429 rate limit exceeded"))

    def test_captured_claude_code_wording(self):
        # CAPTURED, NOT COMPOSED. Claude Code's own message when the account
        # allowance is exhausted, epoch and all. Do not paraphrase it: an
        # upstream rewording is precisely what this fixture exists to turn red.
        self.assertTrue(passes.is_usage_limit("Claude AI usage limit reached|1755772800"))

    def test_near_miss_wording_without_429_or_rate_limit(self):
        self.assertTrue(passes.is_usage_limit("5-hour limit reached, resets at 3pm"))

    def test_reached_your_limit(self):
        self.assertTrue(passes.is_usage_limit("you have reached your limit"))

    def test_529_overloaded(self):
        self.assertTrue(passes.is_usage_limit("API Error: 529"))

    def test_quota(self):
        self.assertTrue(passes.is_usage_limit("quota exhausted"))

    def test_429_on_its_own_line_in_a_long_stderr(self):
        # A status code alone on a line, buried in a multi-line stderr, is what
        # a real limit looks like coming back from a provider. Two things in the
        # arm can catch it here and either one suffices: [^0-9] matches the
        # newline on each side, and the anchors match the line boundary under
        # re.MULTILINE. So this case pins that the arm classifies the shape,
        # and it survives narrowing [^0-9] on its own or dropping the flag on
        # its own. Removing the arm is what turns it red.
        stderr = "connecting\nnegotiating\n429\nretrying\n"
        self.assertTrue(passes.is_usage_limit(stderr))

    def test_the_matched_line_is_the_one_reported_out_of_a_long_stderr(self):
        # The classifier reads the whole stderr while the WARN tails only its
        # last few lines, so the reported line has to be the one that matched
        # and not the last one seen.
        stderr = "connecting\nnegotiating\n429\nretrying\nretrying\nretrying\nretrying\n"
        self.assertEqual(passes.usage_limit_line(stderr), "429")

    def test_a_multi_line_stderr_with_no_limit_in_it_is_not_a_limit(self):
        # The multi-line direction that could go wrong the other way: line
        # boundaries must not manufacture a match out of digits that are not a
        # status code on their own.
        stderr = "connecting\nnegotiating\n4290\nHTTP/1.1 400\ninvalid request\n"
        self.assertFalse(passes.is_usage_limit(stderr))

    def test_a_spend_cap_is_not_a_rate_cap(self):
        # Limit-SHAPED but outside the pattern on purpose. This is the
        # classifier's negative direction and must stay a miss.
        self.assertFalse(
            passes.is_usage_limit(
                "API Error: 403 Your credit balance is too low to continue"
            )
        )

    def test_ordinary_failure_is_not_a_limit(self):
        self.assertFalse(passes.is_usage_limit("API Error: 400 invalid request"))

    def test_a_bare_4290_is_not_a_429(self):
        self.assertFalse(passes.is_usage_limit("code 4290 something"))

    def test_empty_stderr_is_not_a_limit(self):
        self.assertFalse(passes.is_usage_limit(""))


class UsageLimitLineTest(unittest.TestCase):
    def test_returns_only_the_matching_line(self):
        stderr = "connecting\nAPI Error: 429 rate limit exceeded\nretrying\n"
        self.assertEqual(
            passes.usage_limit_line(stderr), "API Error: 429 rate limit exceeded"
        )

    def test_returns_the_first_match_only(self):
        stderr = "429 first\n429 second\n"
        self.assertEqual(passes.usage_limit_line(stderr), "429 first")

    def test_truncates_to_400_characters(self):
        # claude's stderr is not a stream that can be assumed credential-free,
        # so the log gets the smallest slice that explains the stall.
        stderr = "429 " + ("x" * 1000)
        self.assertEqual(len(passes.usage_limit_line(stderr)), 400)

    def test_no_match_is_empty(self):
        self.assertEqual(passes.usage_limit_line("all fine"), "")


class FormatEventTest(unittest.TestCase):
    def test_init_event(self):
        got = passes.format_event(
            {"type": "system", "subtype": "init", "session_id": "abc"}
        )
        self.assertEqual(got, ["  ▸ session abc started"])

    def test_assistant_text(self):
        got = passes.format_event(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}}
        )
        self.assertEqual(got, ["hello"])

    def test_multiline_assistant_text_becomes_multiple_lines(self):
        # Each gets its own pair prefix at emit time, so a wrapped paragraph
        # stays attributable when passes overlap.
        got = passes.format_event(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "a\nb"}]}}
        )
        self.assertEqual(got, ["a", "b"])

    def test_empty_assistant_text_is_dropped(self):
        got = passes.format_event(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": ""}]}}
        )
        self.assertEqual(got, [])

    def test_tool_use(self):
        got = passes.format_event(
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"cmd": "ls"}}]
                },
            }
        )
        # Compact, like jq's tojson: the separators cost characters out of the
        # 200-character budget the next case pins.
        self.assertEqual(got, ['  → Bash: {"cmd":"ls"}'])

    def test_tool_use_input_is_truncated_to_200(self):
        big = {"cmd": "x" * 500}
        got = passes.format_event(
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Bash", "input": big}]},
            }
        )
        self.assertEqual(len(got[0]), len("  → Bash: ") + 200)

    def test_tool_result_whitespace_is_squashed(self):
        got = passes.format_event(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "content": [{"text": "a\n\n  b\tc"}]}
                    ]
                },
            }
        )
        self.assertEqual(got, ["  ← a b c"])

    def test_result_event(self):
        got = passes.format_event(
            {"type": "result", "subtype": "success", "result": "done"}
        )
        self.assertEqual(got, ["  ✓ result (success): done"])

    def test_unknown_event_is_silent(self):
        self.assertEqual(passes.format_event({"type": "ping"}), [])

    def test_a_zero_result_is_not_swallowed(self):
        # jq's `//` falls back on null or false only. Python's `or` would also
        # swallow 0, logging an empty string where the shell logged "0".
        got = passes.format_event(
            {"type": "result", "subtype": "success", "result": 0}
        )
        self.assertEqual(got, ["  \u2713 result (success): 0"])

    def test_a_dict_tool_result_is_json_encoded(self):
        # jq's tostring emits JSON. Python's str() would emit single quotes.
        got = passes.format_event(
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "content": {"a": 1}}]},
            }
        )
        self.assertEqual(got, ['  \u2190 {"a": 1}'])


class RunPassTest(unittest.TestCase):
    """Drives run_pass against a real subprocess: a tiny python script standing
    in for `claude`. Real pipes, because the streaming and exit-code handling is
    what this function is for and a mock would prove nothing about either."""

    def _fake_claude(self, body):
        fd, path = tempfile.mkstemp(suffix=".py")
        os.write(fd, textwrap.dedent(body).encode())
        os.close(fd)
        self.addCleanup(os.unlink, path)
        return path

    def _run(self, script, **kwargs):
        def popen(argv, **pk):
            return subprocess.Popen([sys.executable, script], **pk)

        return passes.run_pass(
            pair=Pair(12, "code", "sage"),
            prompt="review it",
            session_id=kwargs.pop("session_id", None),
            persona_prompt="you are red team",
            model="glm-5.2:cloud",
            mcp_args=["--strict-mcp-config"],
            cwd=".",
            popen=popen,
            **kwargs,
        )

    def test_successful_pass_recovers_the_session_id(self):
        script = self._fake_claude(
            """
            import json, sys
            print(json.dumps({"type": "system", "subtype": "init", "session_id": "S1"}))
            print(json.dumps({"type": "result", "subtype": "success",
                              "session_id": "S1", "result": "ok"}))
            """
        )
        got = self._run(script)
        self.assertEqual(got.rc, 0)
        self.assertEqual(got.session_id, "S1")
        self.assertFalse(got.limited)

    def test_stdin_is_closed(self):
        # The Codex runner needs this (codex exec blocks on an open stdin), and
        # both runners share it so neither inherits PID 1's stdin.
        script = self._fake_claude(
            """
            import json, sys
            if sys.stdin.read() != "":
                sys.exit(3)
            print(json.dumps({"type": "result", "subtype": "success", "result": "ok"}))
            """
        )
        seen = {}

        def popen(argv, **pk):
            seen.update(pk)
            return subprocess.Popen([sys.executable, script], **pk)

        got = passes.run_pass(
            pair=Pair(12, "code", "sage"), prompt="review it", session_id=None,
            persona_prompt="p", model="m", mcp_args=[], cwd=".", popen=popen,
        )
        self.assertIs(seen.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(got.rc, 0)

    def test_last_session_id_wins(self):
        script = self._fake_claude(
            """
            import json
            print(json.dumps({"type": "system", "subtype": "init", "session_id": "S1"}))
            print(json.dumps({"type": "result", "subtype": "success", "session_id": "S2"}))
            """
        )
        self.assertEqual(self._run(script).session_id, "S2")

    def test_session_id_is_recovered_before_the_exit_code_is_judged(self):
        # A pass that started a session and THEN hit a limit still has a
        # resumable session. Recovering the id after checking rc would throw it
        # away, and the usage-limit path depends on knowing it.
        script = self._fake_claude(
            """
            import json, sys
            print(json.dumps({"type": "system", "subtype": "init", "session_id": "S1"}))
            sys.stderr.write("API Error: 429 rate limit exceeded\\n")
            sys.exit(1)
            """
        )
        got = self._run(script)
        self.assertEqual(got.rc, 1)
        self.assertEqual(got.session_id, "S1")
        self.assertTrue(got.limited)
        self.assertIn("429", got.limit_line)

    def test_failure_before_a_session_exists(self):
        script = self._fake_claude(
            """
            import sys
            sys.stderr.write("API Error: 429 rate limit exceeded\\n")
            sys.exit(1)
            """
        )
        got = self._run(script)
        self.assertIsNone(got.session_id)
        self.assertTrue(got.limited)

    def test_a_failed_passs_stderr_tail_is_truncated(self):
        # The neighbouring stderr paths -- usage_limit_line here and
        # gh._stderr_tail -- both cut at 400 characters, because claude's
        # stderr is not a stream that can be assumed credential-free and one
        # very long line is the shape that carries a token past a reader. This
        # path logs the last few lines of the same stream and has to match.
        script = self._fake_claude(
            """
            import sys
            sys.stderr.write("E " + "x" * 5000 + "\\n")
            sys.exit(1)
            """
        )
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self._run(script)
        logged = max(out.getvalue().splitlines(), key=len)
        self.assertLess(len(logged), 500, logged[:120])
        self.assertIn("xxxx", logged)

    def test_blank_stderr_lines_do_not_crowd_out_the_real_ones(self):
        # Tailing the raw split means a stderr padded with blank lines logs
        # nothing readable at all.
        script = self._fake_claude(
            """
            import sys
            sys.stderr.write("the actual error\\n" + "\\n" * 20)
            sys.exit(1)
            """
        )
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self._run(script)
        self.assertIn("the actual error", out.getvalue())

    def test_non_limit_failure_is_not_classified_as_one(self):
        script = self._fake_claude(
            """
            import sys
            sys.stderr.write("API Error: 400 invalid request\\n")
            sys.exit(1)
            """
        )
        got = self._run(script)
        self.assertEqual(got.rc, 1)
        self.assertFalse(got.limited)
        self.assertEqual(got.limit_line, "")

    def test_a_limit_reported_only_in_the_result_event_is_a_limit(self):
        # Ollama Cloud's 429, as claude 2.1 reported it on 2026-10-11: the
        # limit is the result event's text on stdout, subtype "success", rc 1,
        # and stderr carries an unrelated line. Classifying stderr alone
        # dropped every session and abandoned the cycle as unhealthy.
        script = self._fake_claude(
            """
            import json, sys
            msg = ("API Error: Request rejected (429) \u00b7 you have reached "
                   "your session usage limit, add usage credits")
            print(json.dumps({"type": "system", "subtype": "init", "session_id": "S1"}))
            print(json.dumps({"type": "result", "subtype": "success",
                              "session_id": "S1", "result": msg}))
            sys.stderr.write("[claude-code:unrecognized_model] {}\\n")
            sys.exit(1)
            """
        )
        got = self._run(script)
        self.assertEqual(got.rc, 1)
        self.assertEqual(got.session_id, "S1")
        self.assertTrue(got.limited)
        self.assertIn("usage limit", got.limit_line)

    def test_a_failed_passs_own_prose_about_limits_is_not_a_limit(self):
        # Only Claude Code's "API Error:" result is evidence. A review whose
        # final text discusses rate limiting, from a pass that then failed for
        # some other reason, must keep the ordinary failure path.
        script = self._fake_claude(
            """
            import json, sys
            print(json.dumps({"type": "result", "subtype": "success",
                              "result": "The retry loop ignores 429 and the rate limit."}))
            sys.stderr.write("connection reset\\n")
            sys.exit(1)
            """
        )
        got = self._run(script)
        self.assertFalse(got.limited)
        self.assertEqual(got.limit_line, "")

    def test_a_resumed_pass_keeps_the_session_id_when_none_is_reported(self):
        script = self._fake_claude("import sys; sys.exit(0)")
        got = self._run(script, session_id="S-prior")
        self.assertEqual(got.session_id, "S-prior")

    def test_unparseable_stream_lines_are_ignored(self):
        script = self._fake_claude(
            """
            import json
            print("not json at all")
            print(json.dumps({"type": "result", "subtype": "success", "session_id": "S1"}))
            """
        )
        self.assertEqual(self._run(script).session_id, "S1")


class ArgvTest(unittest.TestCase):
    def test_new_session_argv(self):
        argv = passes.build_argv(
            session_id=None,
            model="glm-5.2:cloud",
            persona_prompt="you are red team",
            mcp_args=["--strict-mcp-config"],
            prompt="review it",
        )
        self.assertNotIn("--resume", argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIn("--append-system-prompt", argv)
        self.assertEqual(argv[-1], "review it")
        self.assertEqual(argv[-2], "--")

    def test_resumed_session_argv_still_carries_the_persona(self):
        # With the snapshot off, a resume has only the system text it is given,
        # so it is re-passed on every invocation. This is the single most
        # important property of the persona design.
        argv = passes.build_argv(
            session_id="S1",
            model="glm-5.2:cloud",
            persona_prompt="you are red team",
            mcp_args=["--strict-mcp-config"],
            prompt="re-check it",
        )
        self.assertIn("--resume", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], "S1")
        self.assertIn("--append-system-prompt", argv)
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "you are red team")

    def test_every_pass_turns_off_the_system_prompt_snapshot(self):
        # On by default, it records the system prompt on a session's first
        # request and sends that record on every resume, whatever the resume
        # passes. Every later round would read round 1's line (measured on
        # 2.1.358). Off on the first pass too, so nothing is recorded.
        for sid in (None, "S1"):
            argv = passes.build_argv(sid, "m", "p", ["--strict-mcp-config"], "x")
            i = argv.index("--system-prompt-snapshot")
            self.assertEqual(argv[i + 1], "off")
            self.assertLess(i, argv.index("--"))

    def test_double_dash_precedes_the_prompt(self):
        # --mcp-config is variadic, so without the -- the CLI parses the prompt
        # as another config path.
        argv = passes.build_argv(
            session_id=None,
            model="m",
            persona_prompt="p",
            mcp_args=["--strict-mcp-config", "--mcp-config", "/home/r/mcp.json"],
            prompt="the prompt",
        )
        self.assertEqual(argv[-2:], ["--", "the prompt"])

    def test_double_dash_precedes_the_prompt_with_both_variadic_flags(self):
        # --disallowedTools is variadic too, and a denied-tool list left
        # unterminated would swallow the prompt as another tool name.
        argv = passes.build_argv(
            session_id=None,
            model="m",
            persona_prompt="p",
            mcp_args=["--strict-mcp-config", "--mcp-config", "/home/r/mcp.json",
                      "--disallowedTools", "mcp__kindex__add"],
            prompt="the prompt",
        )
        self.assertEqual(argv[-2:], ["--", "the prompt"])
        self.assertLess(argv.index("--disallowedTools"), argv.index("--"))


class ReviewToolsTest(unittest.TestCase):
    def _tools(self, sid):
        argv = passes.build_argv(sid, "m", "p", ["--strict-mcp-config"], "x")
        # One value, then another flag: --tools is variadic.
        i = argv.index("--tools")
        self.assertTrue(argv[i + 2].startswith("--"))
        return argv[i + 1].split(",")

    def test_every_pass_gets_the_allowlist(self):
        for sid in (None, "S1"):
            # Spelled out: without Bash a pass cannot run gh or post anything.
            self.assertEqual(self._tools(sid),
                             ["Bash", "Read", "WebFetch", "WebSearch", "ToolSearch"])

    def test_tool_search_stays_in(self):
        # Without it Claude Code loads every MCP schema into the first request
        # (measured: 85 tools rather than 4).
        self.assertIn("ToolSearch", self._tools(None))


class UsageLineTest(unittest.TestCase):
    def test_result_event_reports_usage(self):
        lines = passes.format_event({
            "type": "result", "subtype": "success", "result": "ok",
            "usage": {"input_tokens": 10, "cache_creation_input_tokens": 1990,
                      "cache_read_input_tokens": 30000, "output_tokens": 45}})
        self.assertEqual(lines[1], "  tokens: 2,000 uncached in, 30,000 cached in, 45 out")

    def test_missing_or_odd_counts_read_as_zero(self):
        self.assertEqual(passes.usage_line(None, "x", 3),
                         "  tokens: 0 uncached in, 0 cached in, 3 out")


if __name__ == "__main__":
    unittest.main()
