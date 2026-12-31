"""Fail the image build unless its Claude Code does what a review pass relies on.

claude-code is installed unpinned, and Docker reuses the layer that installed it
until something above it changes, so a build can hold a version older or newer
than anyone tried. A version number would not settle whether it is suitable: the
system prompt snapshot arrived in an ordinary release and quietly changed what a
resumed pass sends. So this runs a new pass and a resumed one with the argv a
review uses, against a local fake API, and reads the requests that arrive.

  python3 check_cli.py

Run by the Dockerfile as the reviewer user, because Claude Code refuses
--dangerously-skip-permissions as root. No key and no network. Standard library
only.
"""

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reviewer"))
import passes  # noqa: E402

PERSONA = "CHECK-PERSONA"
FIRST, SECOND = "CHECK-ROUND-1", "CHECK-ROUND-2"
EFFORT = "low"  # Not what a pass gets without asking, which is high.
TIMEOUT_SECONDS = 60


def problems(first: Dict[str, Any], second: Dict[str, Any]) -> List[str]:
    """What is wrong with the requests of a new pass and the one that resumed it."""
    out = []
    for name, body, prompt in (("new", first, FIRST), ("resumed", second, SECOND)):
        if PERSONA not in json.dumps(body.get("system")):
            out.append(f"a {name} pass does not carry the persona in its system prompt")
        if prompt not in json.dumps(body.get("messages")):
            out.append(f"a {name} pass does not carry the prompt it was given")
        if (body.get("output_config") or {}).get("effort") != EFFORT:
            out.append(f"a {name} pass does not ask for the effort it was given")
        tools = {t.get("name") for t in body.get("tools") or []}
        if not {"Bash", "Read"} <= tools:
            out.append(f"a {name} pass is not offered Bash and Read")
        # Claude Code's own stand-in for the tools it has deferred to ToolSearch.
        extra = sorted(tools - set(passes.REVIEW_TOOLS) - {"DeferredToolPlaceholder"})
        if extra:
            out.append(f"a {name} pass is offered tools --tools left out: {', '.join(extra)}")
    if FIRST not in json.dumps(second.get("messages")):
        out.append("a resumed pass does not carry the session's history")
    return out


def _reply(n: int) -> bytes:
    """One streamed assistant message saying "ok"."""
    events = [
        {"type": "message_start", "message": {
            "id": f"msg_{n}", "type": "message", "role": "assistant", "model": "m",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _serve(seen: List[Dict[str, Any]]) -> http.server.ThreadingHTTPServer:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
            if "count_tokens" in self.path:
                kind, data = "application/json", b'{"input_tokens": 1}'
            else:
                seen.append(body)
                kind, data = "text/event-stream", _reply(len(seen))
            self.send_response(200)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self.send_error(404)

        def log_message(self, *_args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run(session_id: Optional[str], prompt: str, mcp_config: str,
         env: Dict[str, str], cwd: str) -> Tuple[Optional[str], str]:
    """(session id, what went wrong) for one pass."""
    argv = passes.build_argv(
        session_id, "claude-check", PERSONA,
        ["--strict-mcp-config", "--mcp-config", mcp_config], prompt, EFFORT)
    try:
        done = subprocess.run(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"could not finish a pass: {exc}"
    if done.returncode:
        said = (done.stderr.strip() or done.stdout.strip())[-400:]
        return None, f"a pass exited {done.returncode}: {said}"
    for line in done.stdout.splitlines():
        try:
            session_id = json.loads(line).get("session_id") or session_id
        except (ValueError, AttributeError):
            pass
    return session_id, "" if session_id else "a pass reported no session id to resume"


def check() -> List[str]:
    seen: List[Dict[str, Any]] = []
    server = _serve(seen)
    home = tempfile.mkdtemp(prefix="check-claude-")
    try:
        with open(os.path.join(home, ".claude.json"), "w", encoding="utf-8") as fh:
            json.dump({"hasCompletedOnboarding": True, "bypassPermissionsModeAccepted": True}, fh)
        mcp_config = os.path.join(home, "mcp.json")
        with open(mcp_config, "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": {}}, fh)
        env = {
            "PATH": os.environ.get("PATH", ""), "HOME": home,
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
            "ANTHROPIC_API_KEY": "none", "ANTHROPIC_SMALL_FAST_MODEL": "claude-check",
            "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        session, requests = None, []
        for prompt in (FIRST, SECOND):
            before = len(seen)
            session, wrong = _run(session, prompt, mcp_config, env, home)
            if wrong:
                return [wrong]
            # A side request, such as a session title, offers no tools.
            asked = [b for b in seen[before:] if b.get("tools")]
            if not asked:
                return ["a pass sent no request that offers tools"]
            requests.append(asked[0])
        return problems(*requests)
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(home, ignore_errors=True)


def main() -> int:
    try:
        version = subprocess.run(["claude", "--version"], capture_output=True, text=True,
                                 timeout=TIMEOUT_SECONDS).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        version = ""
    version = version or "claude (no version reported)"
    found = check()
    if not found:
        print(f"{version}: suitable for review passes")
        return 0
    print(f"ERROR: this image's {version} is not suitable for review passes:", file=sys.stderr)
    for line in found:
        print(f"  - {line}", file=sys.stderr)
    print("If Docker reused an old install, `./claudebox.sh build -- --no-cache` fetches the "
          "current release. If that one fails too, reviewer/passes.py needs updating for it.",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
