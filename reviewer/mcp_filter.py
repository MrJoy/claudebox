"""A stdio MCP proxy that lets only kindex's read tools through, for AGENT=dsh.

Claude gets the kindex allowlist from --disallowedTools and Codex from
`enabled_tools`. DeepSeek Harness's MCP client has no setting of either kind
(measured against dsh 0.3.0-rc.2, docs/superpowers/specs/2026-12-14-dsh-agent-
design.md), so dsh runs this in place of kin-mcp:

  mcp_filter.py KIN_MCP [ARGS...]

It starts KIN_MCP and relays newline-delimited JSON-RPC both ways, with two
changes. A `tools/list` response loses every tool not in
kindex_tools.READ_TOOLS, so the model is never offered one. A `tools/call` for
any other name is answered here with an error and never reaches kin-mcp, so a
model that guesses a write tool's name still cannot call it.

It fails closed: a line that is not JSON is dropped in either direction rather
than relayed unexamined. It runs on every pass as the reviewer user, so like
the rest of reviewer/ it must stay root-owned.

Standard library only.
"""

import json
import subprocess
import sys
import threading
from typing import Any, FrozenSet, List, Optional, Set, Tuple

import kindex_tools

# JSON-RPC's "invalid params": the request named something this server does
# not offer.
_INVALID_PARAMS = -32602


class Filter:
    """The two decisions, kept apart from the pipes so tests can drive them."""

    def __init__(self, allowed: FrozenSet[str]):
        self.allowed = allowed
        # Ids of tools/list requests the client has sent and the server has not
        # answered yet. Added before the request is relayed, so the response
        # can never arrive first.
        self._pending: Set[Any] = set()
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
        if method == "tools/list" and "id" in msg:
            with self._lock:
                self._pending.add(_key(msg["id"]))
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
        """The server's message with denied tools taken out of a tools/list."""
        if isinstance(msg, list):
            return [self.from_server(item) for item in msg]
        if not isinstance(msg, dict) or "method" in msg or "id" not in msg:
            return msg
        with self._lock:
            key = _key(msg["id"])
            if key not in self._pending:
                return msg
            self._pending.discard(key)
        result = msg.get("result")
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            result = dict(result)
            result["tools"] = [t for t in result["tools"]
                               if isinstance(t, dict) and t.get("name") in self.allowed]
            msg = dict(msg)
            msg["result"] = result
        return msg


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

    def pump_server() -> None:
        for line in proc.stdout:
            msg = _parse(line)
            if msg is not None:
                emit(filt.from_server(msg))

    pump = threading.Thread(target=pump_server, daemon=True)
    pump.start()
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
    except BrokenPipeError:
        pass
    try:
        proc.stdin.close()
    except BrokenPipeError:
        pass
    rc = proc.wait()
    pump.join()
    return rc


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
