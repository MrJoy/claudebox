import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import _path  # noqa: F401

import dsh_pass

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dsh"))
import check_patch  # noqa: E402
from common import ConfigError, Pair

# Shapes measured against dsh 0.3.0-rc.2 and Ollama Cloud (see the spec).
SESSION = {"type": "session", "sessionId": "session-1", "cwd": "/w"}
COMPLETED = {"type": "final", "sessionId": "session-1",
             "reason": {"kind": "completed"}, "text": "done"}


def failed(message, code="PI_AI_ERROR", status=500):
    return {"type": "final", "sessionId": "session-1", "text": "",
            "reason": {"kind": "error",
                       "error": {"message": message, "code": code, "status": status}}}


class CheckEnvTest(unittest.TestCase):
    def test_needs_the_ollama_key(self):
        for env in ({}, {"OLLAMA_API_KEY": ""}):
            with self.assertRaises(ConfigError) as cm:
                dsh_pass.check_env(env)
            self.assertIn("OLLAMA_API_KEY", str(cm.exception))

    def test_a_key_is_enough(self):
        dsh_pass.check_env({"OLLAMA_API_KEY": "k"})


class TemplateProblemTest(unittest.TestCase):
    def test_plain_text_is_fine(self):
        self.assertEqual(dsh_pass.template_problem("sign it -claudebox (Sage)"), "")

    def test_a_group_is_refused(self):
        for text in ("{{PERSONA}}", "x {{model}} y", "a {{ b }} c", "{{x\n}}"):
            self.assertTrue(dsh_pass.template_problem(text), text)

    def test_braces_with_nothing_closing_them_are_literal_to_dsh(self):
        for text in ("{{ unclosed", "}} {{", "{ { } }", "}}"):
            self.assertEqual(dsh_pass.template_problem(text), "", text)

    def test_a_later_open_group_still_counts(self):
        self.assertTrue(dsh_pass.template_problem("}} then {{x}}"))


class PassPatchTest(unittest.TestCase):
    def entries(self, persona="P"):
        return {e["id"]: e for e in json.loads(dsh_pass.pass_patch("deepseek-x:1", persona))}

    def test_provider_and_model(self):
        e = self.entries()
        provider = e["llm-pi-ai"]["config"]["providers"]["ollama"]
        self.assertEqual(provider["baseURL"], "https://ollama.com/v1")
        self.assertEqual(provider["apiKeyEnv"], "OLLAMA_API_KEY")
        self.assertEqual(provider["api"], "openai-completions")
        # Declared with or without EFFORT: a session keeps the last level it was
        # given, and dsh fails a resume at a level the model does not declare.
        self.assertEqual(provider["models"], [{"id": "deepseek-x:1", "reasoningEfforts": {
            "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}}])
        self.assertEqual(e["agent-default-model"]["config"],
                         {"provider": "ollama", "model": "deepseek-x:1"})

    def test_effort_goes_with_the_model_selection(self):
        e = {x["id"]: x for x in json.loads(dsh_pass.pass_patch("m", "P", "max"))}
        self.assertEqual(e["agent-default-model"]["config"],
                         {"provider": "ollama", "model": "m", "reasoningEffort": "max"})

    def test_the_key_itself_is_never_written(self):
        self.assertNotIn("Bearer", dsh_pass.pass_patch("m", "P"))

    def test_persona_is_the_suffix_and_the_prefix_is_kept(self):
        cfg = self.entries("you are sage")["system-prompt"]["config"]
        self.assertEqual(cfg["personaSuffix"], "you are sage")
        self.assertEqual(cfg["personaPrefix"], dsh_pass.PERSONA_PREFIX)

    def test_persona_text_cannot_become_yaml_structure(self):
        hostile = 'x"\n- id: agent-instructions\n  disabled: false\n\t\\ é'
        text = dsh_pass.pass_patch("m", hostile)
        self.assertTrue(text.isascii())
        self.assertEqual(self.entries(hostile)["system-prompt"]["config"]["personaSuffix"], hostile)
        self.assertNotIn("\n- id: agent-instructions", text)


class ArgvTest(unittest.TestCase):
    def test_fresh_pass(self):
        self.assertEqual(
            dsh_pass.build_argv(None, "/t/pass.yml", "review it"),
            ["dsh", "--profile", "headless",
             "--patch", dsh_pass.STATIC_PATCH, "--patch", "/t/pass.yml",
             "--json", "--permission-mode", "danger-full-access", "--", "review it"])

    def test_resumed_pass_keeps_the_patches(self):
        argv = dsh_pass.build_argv("session-1", "/t/pass.yml", "again")
        self.assertEqual(argv[-4:], ["--session-id", "session-1", "--", "again"])
        self.assertIn(dsh_pass.STATIC_PATCH, argv)
        self.assertIn("/t/pass.yml", argv)

    def test_mcp_patch_is_a_launcher_flag(self):
        argv = dsh_pass.build_argv(None, "/t/pass.yml", "x", ["--patch", "/h/mcp.yml"])
        self.assertLess(argv.index("/h/mcp.yml"), argv.index("--json"))

    def test_static_patch_comes_first(self):
        # Later patches win; the pass file must not be able to undo the
        # hardening, and the hardening must not be able to undo the pass file.
        argv = dsh_pass.build_argv(None, "/t/pass.yml", "x")
        self.assertLess(argv.index(dsh_pass.STATIC_PATCH), argv.index("/t/pass.yml"))

    def test_a_dash_leading_prompt_follows_the_separator(self):
        argv = dsh_pass.build_argv(None, "/t/pass.yml", "--- x")
        self.assertEqual(argv[argv.index("--") + 1:], ["--- x"])


class FormatEventTest(unittest.TestCase):
    def test_session(self):
        self.assertEqual(dsh_pass.format_event(SESSION), ["  ▸ session session-1 started"])

    def test_text(self):
        self.assertEqual(dsh_pass.format_event({"type": "text", "text": "a\nb"}), ["a", "b"])

    def test_tool_call(self):
        line = dsh_pass.format_event({"type": "tool_call", "callId": "c", "tool": "read",
                                      "input": {"file_path": "m.py"}})
        self.assertEqual(line, ['  → read: {"file_path":"m.py"}'])

    def test_tool_result_collapses_and_truncates(self):
        line = dsh_pass.format_event({"type": "tool_result", "status": "completed",
                                      "result": "a\n\n b" + "x" * 500})[0]
        self.assertTrue(line.startswith("  ← a b"))
        self.assertEqual(len(line), 4 + 200)

    def test_a_failed_tool_result_says_so(self):
        line = dsh_pass.format_event({"type": "tool_result", "status": "failed", "result": "no"})
        self.assertEqual(line, ["  ← (failed) no"])

    def test_thinking_and_status_are_not_logged(self):
        for event in ({"type": "thinking", "text": "hm"},
                      {"type": "status", "phase": "step_start"}):
            self.assertEqual(dsh_pass.format_event(event), [])


class ErrorTextTest(unittest.TestCase):
    def test_a_completed_run_has_none(self):
        self.assertEqual(dsh_pass.error_text(COMPLETED), "")

    def test_an_error_names_its_code(self):
        self.assertEqual(dsh_pass.error_text(failed("401: Unauthorized", code="AUTH")),
                         "AUTH: 401: Unauthorized")

    def test_the_reviews_own_text_is_never_read(self):
        self.assertEqual(dsh_pass.error_text({"type": "text", "text": "429 rate limit"}), "")
        self.assertEqual(dsh_pass.error_text(dict(COMPLETED, text="429 rate limit")), "")


class RunPassTest(unittest.TestCase):
    """Drives run_pass against a real subprocess, as the other runners' tests do."""

    def _fake(self, body):
        fd, path = tempfile.mkstemp(suffix=".py")
        os.write(fd, textwrap.dedent(body).encode())
        os.close(fd)
        self.addCleanup(os.unlink, path)
        return path

    def _events(self, *events, rc=0, stderr=""):
        lines = "\n".join(f"print(json.dumps({e!r}))" for e in events)
        return self._fake(f"import json, sys\n{lines}\nsys.stderr.write({stderr!r})\nsys.exit({rc})\n")

    def _run(self, script, session_id=None, mcp_args=()):
        seen = {}

        def popen(argv, **pk):
            seen.update(pk)
            seen["argv"] = argv
            pass_file = argv[argv.index("--patch", argv.index(dsh_pass.STATIC_PATCH)) + 1]
            seen["pass_file"] = pass_file
            seen["mode"] = stat.S_IMODE(os.stat(pass_file).st_mode)
            with open(pass_file) as fh:
                seen["patch"] = json.load(fh)
            return subprocess.Popen([sys.executable, script], **pk)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = dsh_pass.run_pass(
                pair=Pair(12, "code", "sage"), prompt="review it", session_id=session_id,
                persona_prompt="you are sage", model="deepseek-x:1", cwd=".",
                mcp_args=mcp_args, popen=popen)
        return result, out.getvalue(), seen

    def test_success_recovers_the_session_id(self):
        got, log, _ = self._run(self._events(SESSION, {"type": "text", "text": "ok"}, COMPLETED))
        self.assertEqual((got.rc, got.session_id, got.limited), (0, "session-1", False))
        self.assertIn("[#12 code/sage]", log)
        self.assertIn("ok", log)

    def test_the_pass_file_is_private_and_gone_afterwards(self):
        _, _, seen = self._run(self._events(SESSION, COMPLETED))
        self.assertEqual(seen["mode"], 0o600)
        self.assertFalse(os.path.exists(seen["pass_file"]))
        suffix = {e["id"]: e for e in seen["patch"]}["system-prompt"]["config"]["personaSuffix"]
        self.assertEqual(suffix, "you are sage")

    def test_stdin_is_closed_and_cwd_passed(self):
        _, _, seen = self._run(self._events(COMPLETED))
        self.assertIs(seen["stdin"], subprocess.DEVNULL)
        self.assertEqual(seen["cwd"], ".")

    def test_resume_passes_the_session_id_and_keeps_it(self):
        got, _, seen = self._run(self._events(COMPLETED), session_id="session-1")
        self.assertIn("--session-id", seen["argv"])
        self.assertEqual(got.session_id, "session-1")

    def test_an_error_run_is_a_failure_that_keeps_the_session(self):
        got, log, _ = self._run(self._events(
            SESSION, failed("404: model not found", status=404), rc=1,
            stderr="dsh: PI_AI_ERROR: 404: model not found\n"))
        self.assertEqual((got.rc, got.session_id, got.limited), (1, "session-1", False))
        self.assertIn("WARN: dsh exited 1", log)
        self.assertIn("model not found", log)

    def test_an_error_final_at_exit_zero_is_still_a_failure(self):
        got, _, _ = self._run(self._events(SESSION, failed("boom")))
        self.assertEqual(got.rc, 1)

    def test_a_429_in_the_final_event_is_a_limit(self):
        got, _, _ = self._run(self._events(
            SESSION, failed("429: you have reached your session usage limit", status=429), rc=1))
        self.assertTrue(got.limited)
        self.assertIn("429", got.limit_line)

    def test_a_limit_on_stderr_alone_is_a_limit(self):
        got, _, _ = self._run(self._events(rc=1, stderr="dsh: RATE_LIMIT: Too Many Requests\n"))
        self.assertTrue(got.limited)
        self.assertIsNone(got.session_id)

    def test_a_plugin_that_did_not_start_is_a_warning_not_a_failure(self):
        got, log, _ = self._run(self._events(
            SESSION, COMPLETED,
            stderr="dsh: warning: 1 entry did not activate\n"
                   "mcp-kindex (@deepseek-ai/dsh-mcp-client): Error: initial connection failed\n"
                   "    at Object.apply (file:///x.js:1:1)\n"))
        self.assertEqual(got.rc, 0)
        self.assertIn("WARN: a dsh plugin did not start", log)
        self.assertIn("mcp-kindex", log)

    def test_usage_is_summed_over_the_steps(self):
        def step(**usage):
            return {"type": "status", "phase": "step_end", "usage": usage}
        _, log, _ = self._run(self._events(
            SESSION, step(inputTokens=1000, cacheReadTokens=0, outputTokens=5),
            {"type": "status", "phase": "step_end"},
            step(inputTokens=10, cacheReadTokens=1000, outputTokens=6), COMPLETED))
        self.assertIn("tokens: 1,010 uncached in, 1,000 cached in, 11 out", log)

    def test_cache_writes_count_as_uncached(self):
        _, log, _ = self._run(self._events(
            SESSION, {"type": "status", "phase": "step_end", "usage": {
                "inputTokens": 10, "cacheReadTokens": 100, "cacheWriteTokens": 1000,
                "outputTokens": 5}}, COMPLETED))
        self.assertIn("tokens: 1,010 uncached in, 100 cached in, 5 out", log)

    def test_no_usage_reported_logs_no_line(self):
        _, log, _ = self._run(self._events(SESSION, COMPLETED))
        self.assertNotIn("tokens:", log)

    def test_mcp_args_reach_the_argv(self):
        _, _, seen = self._run(self._events(COMPLETED), mcp_args=["--patch", "/h/mcp.yml"])
        self.assertIn("/h/mcp.yml", seen["argv"])

    def test_junk_lines_are_skipped(self):
        script = self._fake("""
            import json
            print("not json")
            print("[1, 2]")
            print(json.dumps({"type": "final", "sessionId": "s2", "reason": {"kind": "completed"}}))
        """)
        got, _, _ = self._run(script)
        self.assertEqual((got.rc, got.session_id), (0, "s2"))


class StaticPatchTest(unittest.TestCase):
    """The shipped hardening patch, read as the image will read it."""

    PATCH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                         "dsh", "claudebox.patch.yml")

    def disabled_ids(self):
        ids, current = set(), None
        with open(self.PATCH) as fh:
            for line in fh:
                line = line.split("#", 1)[0].rstrip()
                if line.startswith("- id: "):
                    current = line[len("- id: "):].strip()
                elif line.strip() == "disabled: true" and current:
                    ids.add(current)
        return ids

    def test_everything_the_repo_could_load_is_off(self):
        self.assertLessEqual(
            {"agent-instructions", "skill", "skill-filesystem", "tool-skill", "upstream-skills"},
            self.disabled_ids())

    def test_tools_a_review_never_uses_are_off(self):
        self.assertLessEqual(
            {"tool-workflow", "tool-subagent", "tool-subagent-fork", "tool-subagent-control",
             "tool-agent-team", "tool-todo", "tool-goal", "session-title-llm"},
            self.disabled_ids())

    def test_the_file_plugin_keeps_reading(self):
        # `read` lives in the same plugin as the writers, so it is configured,
        # never disabled.
        self.assertNotIn("tool-fs", self.disabled_ids())
        with open(self.PATCH) as fh:
            self.assertEqual(check_patch.config_values(fh.read()), {
                "tool-fs": ["write: false", "edit: false", "applyPatch: false"]})

    def test_a_composed_tree_reads_the_same_way(self):
        tree = ("- id: tool-fs\n  name: 'x'\n  config:\n    write: false\n"
                "# == bundle\n- id: other\n  config:\n    a:\n      b: 1\n")
        self.assertEqual(check_patch.config_values(tree),
                         {"tool-fs": ["write: false"], "other": ["a:"]})

    def _check(self, tree, stderr="", rc=0):
        """check_patch.main against a dsh that composes `tree`."""
        patch = tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False)
        self.addCleanup(os.unlink, patch.name)
        with patch:
            patch.write("- id: skill\n  disabled: true\n"
                        "- id: tool-fs\n  config:\n    write: false\n    edit: false\n")
        done = subprocess.CompletedProcess([], rc, tree, stderr)
        err = io.StringIO()
        with mock.patch.object(check_patch.subprocess, "run", return_value=done), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            return check_patch.main([patch.name]), err.getvalue()

    def test_the_build_check_reads_the_composed_tree(self):
        off = "- id: skill\n  disabled: true\n"
        fs = "- id: tool-fs\n  config:\n    write: false\n"
        self.assertEqual(self._check(off + fs + "    edit: false\n"), (0, ""))
        for tree, said in (
            (off + fs, "tool-fs: config `edit: false` did not take"),
            (off + fs + "    edit: true\n", "tool-fs: config `edit: false` did not take"),
            (fs + "    edit: false\n", "skill: no such entry"),
            ("- id: skill\n" + fs + "    edit: false\n", "skill: still enabled"),
        ):
            rc, err = self._check(tree)
            self.assertEqual(rc, 1)
            self.assertIn(said, err)

    def test_everything_that_reports_to_deepseek_is_off(self):
        self.assertLessEqual(
            {"session-log-deepseek", "session-telemetry-otel", "otel",
             "plugin-package-inventory-deepseek", "web-search-deepseek"},
            self.disabled_ids())


if __name__ == "__main__":
    unittest.main()
