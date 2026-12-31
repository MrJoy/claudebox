"""claude/check_cli.py, the build's test of the Claude Code it installed.

The real CLI is only there at build time. Here a stub `claude` on PATH plays a
suitable release and several unsuitable ones.
"""

import contextlib
import io
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "claude"))

import check_cli  # noqa: E402

STUB = textwrap.dedent('''\
    #!{python}
    import json, os, sys, urllib.request
    HOW = {how!r}
    a = sys.argv[1:]
    if a == ["--version"]:
        print("9.9.9 (Claude Code)"); sys.exit(0)
    if HOW == "rejects-a-flag":
        sys.exit("error: unknown option '--tools'")
    resumed = "--resume" in a
    prompt = a[a.index("--") + 1]
    persona = a[a.index("--append-system-prompt") + 1]
    # "new: x" and "resumed: x" misbehave on that pass alone.
    here = HOW.split(": ")[-1] if HOW.startswith("resumed: " if resumed else "new: ") else ""
    if here == "forgets-the-persona":
        persona = ""
    if here == "drops-the-prompt":
        prompt = ""
    record = os.path.join(os.environ["HOME"], "history.json")
    history = []
    if resumed and HOW != "forgets-the-session":
        history = json.load(open(record))
    messages = history + [{{"role": "user", "content": prompt}},
                          {{"role": "user", "content": "a reminder of its own"}}]
    tools = a[a.index("--tools") + 1].split(",") + ["DeferredToolPlaceholder"]
    effort = a[a.index("--effort") + 1]
    if here == "ignores-the-effort":
        effort = "high"
    if here == "offers-more-tools":
        tools.append("Write")
    if here in ("Bash", "Read"):
        tools.remove(here)
    def ask(body):
        urllib.request.urlopen(urllib.request.Request(
            os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", json.dumps(body).encode(),
            {{"content-type": "application/json"}})).read()
    ask({{"messages": [{{"role": "user", "content": "a title, please"}}]}})
    if HOW != "asks-for-nothing":
      ask({{"system": [{{"type": "text", "text": "base " + persona}}], "messages": messages,
          "output_config": {{"effort": effort}},
          "tools": [{{"name": t}} for t in tools]}})
    json.dump(messages + [{{"role": "assistant", "content": "ok"}}], open(record, "w"))
    if HOW != "names-no-session":
        print(json.dumps({{"type": "system", "session_id": "S1"}}))
''')


class CheckCliTest(unittest.TestCase):
    def run_against(self, how):
        """(exit code, everything printed) with a stub claude that behaves as `how`."""
        with tempfile.TemporaryDirectory() as tmp:
            stub = os.path.join(tmp, "claude")
            with open(stub, "w", encoding="utf-8") as fh:
                fh.write(STUB.format(python=sys.executable, how=how))
            os.chmod(stub, os.stat(stub).st_mode | stat.S_IXUSR)
            said = io.StringIO()
            with mock.patch.dict(os.environ, {"PATH": tmp}), \
                    contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                return check_cli.main(), said.getvalue()

    def test_a_suitable_release_passes(self):
        self.assertEqual(self.run_against("suitable"),
                         (0, "9.9.9 (Claude Code): suitable for review passes\n"))

    def test_an_unsuitable_release_fails_and_says_why(self):
        cases = [
            ("rejects-a-flag", "a pass exited 1: error: unknown option '--tools'"),
            ("names-no-session", "a pass reported no session id to resume"),
            ("asks-for-nothing", "a pass sent no request that offers tools"),
            ("forgets-the-session", "a resumed pass does not carry the session's history"),
        ]
        for name in ("new", "resumed"):
            cases += [
                (f"{name}: forgets-the-persona", f"a {name} pass does not carry the persona"),
                (f"{name}: drops-the-prompt", f"a {name} pass does not carry the prompt"),
                (f"{name}: offers-more-tools",
                 f"a {name} pass is offered tools --tools left out: Write"),
                (f"{name}: ignores-the-effort",
                 f"a {name} pass does not ask for the effort it was given"),
                (f"{name}: Bash", f"a {name} pass is not offered Bash and Read"),
                (f"{name}: Read", f"a {name} pass is not offered Bash and Read"),
            ]
        for how, why in cases:
            with self.subTest(how=how):
                rc, said = self.run_against(how)
                self.assertEqual(rc, 1)
                self.assertIn(why, said)
                self.assertIn("9.9.9 (Claude Code) is not suitable", said)
                self.assertIn("build -- --no-cache", said)

    def test_a_missing_cli_fails(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"PATH": tmp}), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(check_cli.main(), 1)
        self.assertIn("could not finish a pass", said.getvalue())


if __name__ == "__main__":
    unittest.main()
