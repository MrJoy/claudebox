import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

import _path  # noqa: F401

import kindex_tools
import mcp_filter

ALLOWED = frozenset({"search", "show"})
REVIEWER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reviewer")


def listing(*names):
    return [{"name": n, "inputSchema": {"type": "object"}} for n in names]


class FromClientTest(unittest.TestCase):
    def setUp(self):
        self.f = mcp_filter.Filter(ALLOWED)

    def test_an_allowed_call_is_relayed_untouched(self):
        msg = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search"}}
        self.assertEqual(self.f.from_client(msg), (msg, []))

    def test_a_denied_call_never_reaches_the_server(self):
        msg = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "add"}}
        relay, replies = self.f.from_client(msg)
        self.assertIsNone(relay)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["id"], 4)
        self.assertEqual(replies[0]["error"]["code"], -32602)
        self.assertIn("add", replies[0]["error"]["message"])

    def test_a_call_with_no_name_is_denied(self):
        for params in (None, {}, "search", ["search"]):
            msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
            relay, replies = self.f.from_client(msg)
            self.assertIsNone(relay, params)
            self.assertEqual(len(replies), 1, params)

    def test_a_denied_call_sent_as_a_notification_is_dropped_without_a_reply(self):
        msg = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "add"}}
        self.assertEqual(self.f.from_client(msg), (None, []))

    def test_other_methods_pass(self):
        for method in ("initialize", "notifications/initialized", "resources/list", "ping"):
            msg = {"jsonrpc": "2.0", "id": 1, "method": method}
            self.assertEqual(self.f.from_client(msg), (msg, []), method)

    def test_a_batch_is_filtered_item_by_item(self):
        ok = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "show"}}
        bad = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "add"}}
        relay, replies = self.f.from_client([ok, bad])
        self.assertEqual(relay, [ok])
        self.assertEqual([r["id"] for r in replies], [2])

    def test_a_batch_of_nothing_but_denied_calls_relays_nothing(self):
        bad = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "add"}}
        relay, replies = self.f.from_client([bad])
        self.assertIsNone(relay)
        self.assertEqual(len(replies), 1)


class FromServerTest(unittest.TestCase):
    def setUp(self):
        self.f = mcp_filter.Filter(ALLOWED)

    def list_request(self, rid):
        self.f.from_client({"jsonrpc": "2.0", "id": rid, "method": "tools/list"})

    def test_a_listing_loses_every_denied_tool(self):
        self.list_request(7)
        out = self.f.from_server({"jsonrpc": "2.0", "id": 7,
                                  "result": {"tools": listing("search", "add", "show", "edit")}})
        self.assertEqual([t["name"] for t in out["result"]["tools"]], ["search", "show"])

    def test_the_rest_of_the_listing_survives(self):
        self.list_request(7)
        out = self.f.from_server({"jsonrpc": "2.0", "id": 7,
                                  "result": {"tools": listing("search"), "nextCursor": "c2"}})
        self.assertEqual(out["result"]["nextCursor"], "c2")

    def test_only_a_listing_response_is_filtered(self):
        # A tools/call result that happens to carry a "tools" key is the tool's
        # own output, and the filter has no business editing it.
        self.f.from_client({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                            "params": {"name": "search"}})
        msg = {"jsonrpc": "2.0", "id": 8, "result": {"tools": listing("add")}}
        self.assertEqual(self.f.from_server(msg), msg)

    def test_the_id_type_is_part_of_the_match(self):
        self.list_request("7")
        msg = {"jsonrpc": "2.0", "id": 7, "result": {"tools": listing("add")}}
        self.assertEqual(self.f.from_server(msg), msg)

    def test_each_listing_is_filtered_once(self):
        self.list_request(1)
        self.f.from_server({"jsonrpc": "2.0", "id": 1, "result": {"tools": []}})
        msg = {"jsonrpc": "2.0", "id": 1, "result": {"tools": listing("add")}}
        self.assertEqual(self.f.from_server(msg), msg)

    def test_a_malformed_tool_entry_is_dropped(self):
        self.list_request(3)
        out = self.f.from_server({"jsonrpc": "2.0", "id": 3,
                                  "result": {"tools": ["search", {"name": "show"}]}})
        self.assertEqual(out["result"]["tools"], [{"name": "show"}])

    def test_notifications_and_server_requests_pass(self):
        for msg in ({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
                    {"jsonrpc": "2.0", "id": 1, "method": "sampling/createMessage"}):
            self.assertEqual(self.f.from_server(msg), msg)


TOY_SERVER = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if msg["method"] == "tools/list":
            res = {"tools": [{"name": n} for n in ("search", "add", "show")]}
        elif msg["method"] == "tools/call":
            res = {"content": [{"type": "text", "text": "ran " + msg["params"]["name"]}]}
        else:
            res = {}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}), flush=True)
""")


class EndToEndTest(unittest.TestCase):
    """The real script between a client and a toy kin-mcp, over pipes."""

    def exchange(self, lines):
        with tempfile.TemporaryDirectory() as tmp:
            server = os.path.join(tmp, "toy.py")
            with open(server, "w") as fh:
                fh.write(TOY_SERVER)
            proc = subprocess.run(
                [sys.executable, os.path.join(REVIEWER, "mcp_filter.py"),
                 sys.executable, server],
                input="".join(line + "\n" for line in lines),
                capture_output=True, text=True, timeout=30,
            )
        out = [json.loads(line) for line in proc.stdout.splitlines()]
        return proc.returncode, {m["id"]: m for m in out}, proc.stderr

    def test_listing_and_calls_through_the_pipes(self):
        rc, by_id, _ = self.exchange([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "add"}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search"}}),
        ])
        self.assertEqual(rc, 0)
        names = {t["name"] for t in by_id[1]["result"]["tools"]}
        self.assertEqual(names, {"search", "show"} & kindex_tools.READ_TOOLS)
        self.assertIn("error", by_id[2])
        self.assertEqual(by_id[3]["result"]["content"][0]["text"], "ran search")

    def test_a_line_that_is_not_json_is_dropped(self):
        rc, by_id, err = self.exchange([
            "not json",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(list(by_id), [1])
        self.assertIn("not JSON", err)

    def test_no_command_is_a_usage_error(self):
        proc = subprocess.run([sys.executable, os.path.join(REVIEWER, "mcp_filter.py")],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
