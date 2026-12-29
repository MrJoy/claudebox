"""Which kin-mcp tools a reviewer may call.

The reviewer's kindex is a private snapshot (graph_snapshot), so a write can
never reach the host graph. Writes are still denied: a reviewer that "saved" a
note would believe in it after the next refresh erased it, and parallel
personas share the snapshot, so they would read each other's notes and lose the
blindness to one another they are built on.

mcp_filter.py enforces the list, in front of kin-mcp, for all three agents. It
is an allowlist, so a tool a kindex bump adds is neither offered nor callable
until its name is added here. The image build checks that every name still
exists, so a renamed tool fails the build rather than silently vanishing.

Five is what reviewers use: in 1,680 logged passes these made 10,208 of 10,256
kindex calls. Every tool's definition rides on every model request, so one that
only reads still has to be worth its place.

Read a tool's body in kindex's mcp_server.py before adding it, because the name
does not say. coord_read advances a read cursor, remind_check fires reminder
notifications, stale_check re-hashes files against the container's cwd and
writes demotion markers, and graph_heal works on the raw connection. search
records ranking pheromone in the copy, which is accepted.
"""

from typing import FrozenSet

READ_TOOLS: FrozenSet[str] = frozenset({
    "ask",
    "changelog",
    "list_nodes",
    "search",
    "show",
})
