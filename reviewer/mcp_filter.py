"""The stdio MCP proxy every agent reaches kindex through.

  mcp_filter.py KIN_MCP [ARGS...]

It starts KIN_MCP and relays newline-delimited JSON-RPC both ways, with three
changes. A `tools/list` response loses every tool not in
kindex_tools.READ_TOOLS, so the model is never offered one. A `tools/call` for
any other name is answered here with an error and never reaches kin-mcp, so a
model that guesses a write tool's name still cannot call it. And the
`initialize` response loses its `instructions`: kindex's are a guide to
recording knowledge, which a reviewer cannot do, and the agents put them in
the prompt of every request.

This is the only filter. Claude Code used to get a deny list and Codex an
`enabled_tools`, and DeepSeek Harness's client has no setting of either kind;
one mechanism in front of all three is one thing to get right.

It fails closed: a line that is not JSON is dropped in either direction rather
than relayed unexamined. It runs on every pass as the reviewer user, so like
the rest of reviewer/ it must stay root-owned.

It never outlives its client or its server. Either one going away ends the
other half, since anything left behind holds a slot under --pids-limit.

Standard library only.
"""

import json
import os
import signal
import subprocess
import sys
import threading
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import kindex_tools

# JSON-RPC's "invalid params": the request named something this server does
# not offer.
_INVALID_PARAMS = -32602

# How long kin-mcp gets to exit once its stdin closes, and again after SIGTERM.
_GRACE_SECONDS = 5.0


class Filter:
    """The two decisions, kept apart from the pipes so tests can drive them."""

    def __init__(self, allowed: FrozenSet[str]):
        self.allowed = allowed
        # The requests whose answers get edited, by id, that the server has not
        # answered yet. Added before the request is relayed, so the response
        # can never arrive first.
        self._pending: Dict[Any, str] = {}
        self._lock = threading.Lock()

    def from_client(self, msg: Any) -> Tuple[Optional[Any], List[Any]]:
        """What to relay to the server, and the replies to send back at once."""
        if isinstance(msg, list):
            relay: List[Any] = []
            replies: List[Any] = []
            for item in msg:
                fwd, rep = self.from_client(item)
                if fwd is not None:
                    relay.append(fwd)
                replies += rep
            return (relay or None), replies
        if not isinstance(msg, dict):
            return None, []
        method = msg.get("method")
        if method in ("initialize", "tools/list") and "id" in msg:
            with self._lock:
                self._pending[_key(msg["id"])] = method
        elif method == "tools/call":
            params = msg.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            if name not in self.allowed:
                if "id" not in msg:
                    return None, []
                return None, [{
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": _INVALID_PARAMS,
                              "message": f"tool not available to the reviewer: {name}"},
                }]
        return msg, []

    def from_server(self, msg: Any) -> Any:
        """The server's message, minus denied tools or the server's guide."""
        if isinstance(msg, list):
            return [self.from_server(item) for item in msg]
        if not isinstance(msg, dict) or "method" in msg or "id" not in msg:
            return msg
        with self._lock:
            method = self._pending.pop(_key(msg["id"]), None)
        result = msg.get("result")
        if method is None or not isinstance(result, dict):
            return msg
        result = dict(result)
        if method == "initialize":
            result.pop("instructions", None)
        elif isinstance(result.get("tools"), list):
            result["tools"] = [t for t in result["tools"]
                               if isinstance(t, dict) and t.get("name") in self.allowed]
        return dict(msg, result=result)


def _key(request_id: Any) -> Any:
    # A JSON-RPC id is a string or a number; 1 and "1" are different ids.
    return (type(request_id).__name__, request_id)


def _parse(line: str) -> Optional[Any]:
    line = line.strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except ValueError:
        sys.stderr.write("mcp_filter: dropped a line that is not JSON\n")
        return None


def run(argv: List[str], allowed: FrozenSet[str] = kindex_tools.READ_TOOLS) -> int:
    if not argv:
        sys.stderr.write("usage: mcp_filter.py KIN_MCP [ARGS...]\n")
        return 2
    filt = Filter(allowed)
    out_lock = threading.Lock()
    stdin = open(sys.stdin.fileno(), encoding="utf-8", errors="replace", closefd=False)
    stdout = open(sys.stdout.fileno(), "w", encoding="utf-8", closefd=False)

    def emit(obj: Any) -> None:
        with out_lock:
            stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
            stdout.flush()

    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    assert proc.stdin is not None and proc.stdout is not None

    # An agent may signal its MCP servers instead of closing their stdin. The
    # default action would kill this process and leave kin-mcp to notice. The
    # agent's pipe may stay open, so nothing else would get to the kill.
    def on_signal(*_: Any) -> None:
        proc.terminate()
        threading.Timer(_GRACE_SECONDS, proc.kill).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, on_signal)

    def pump_client() -> None:
        try:
            for line in stdin:
                msg = _parse(line)
                if msg is None:
                    continue
                relay, replies = filt.from_client(msg)
                if relay is not None:
                    proc.stdin.write(json.dumps(relay, separators=(",", ":")) + "\n")
                    proc.stdin.flush()
                for reply in replies:
                    emit(reply)
        except OSError:
            pass  # one side is gone; _stop ends the other
        _stop(proc)

    # The client is read on the side and the server here, so the server going
    # away ends the proxy even while the client keeps its pipe open. Otherwise
    # a client waiting on an answer from a dead kin-mcp would wait forever.
    threading.Thread(target=pump_client, daemon=True).start()
    try:
        for line in proc.stdout:
            msg = _parse(line)
            if msg is not None:
                emit(filt.from_server(msg))
    except OSError:
        pass  # the client stopped reading
    _stop(proc)
    return proc.returncode if proc.returncode >= 0 else 128 - proc.returncode


def _stop(proc: "subprocess.Popen[str]") -> None:
    """Close kin-mcp's stdin, which ends it, and insist if it does not."""
    assert proc.stdin is not None
    try:
        proc.stdin.close()
    except OSError:
        pass
    for insist in (proc.terminate, proc.kill):
        try:
            proc.wait(_GRACE_SECONDS)
            return
        except subprocess.TimeoutExpired:
            insist()
    proc.wait()


if __name__ == "__main__":
    # Not sys.exit: when the server ends first, a thread is still blocked
    # reading stdin, and the interpreter's own shutdown can trip over it. emit
    # flushes every line, so nothing is left to write.
    os._exit(run(sys.argv[1:]))
