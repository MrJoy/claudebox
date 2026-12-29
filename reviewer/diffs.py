"""Did a push change anything of the pull request's own?

Merging the base branch into a PR, or rebasing it, moves the head without the
author changing anything. The change gate reads any new head as something to
review, so each of those used to buy a full round of personas
(docs/research/token-efficiency.md has the numbers).

The test is a merge. Take the head that was reviewed and the point the new head
forks from the base, and let git merge the two by itself. If that gives exactly
the new head's tree, the push holds the reviewed work, the base's work, and
nothing else. Anything the author did on the way, a conflict fix, a stray edit
in a merge commit or a change moved to another place, makes the trees differ.

Comparing the text of the two diffs was tried first and is wrong in both
directions. Hunk line numbers have to be ignored, since the base moves them, and
then a change moved between two identical blocks looks like no change. And the
base only has to touch a line near the PR's for the text to differ.

Every doubt answers "changed", which reviews the PR. That covers a head the
clone does not have (a fork's PR, or a push newer than the last fetch), a head
the base already contains, and a git that fails.
"""

import os
import re
import subprocess
import tempfile
from typing import Any, Callable, Dict, Optional

_OID = re.compile(r"^[0-9a-f]{7,40}$")
_TIMEOUT_SECONDS = 60


def _git(cwd: str, args, run: Callable[..., Any],
         env: Optional[Dict[str, str]] = None) -> str:
    """What git printed, or "" when it failed."""
    try:
        result = run(["git", *args], cwd=cwd, capture_output=True, check=False,
                     stdin=subprocess.DEVNULL, timeout=_TIMEOUT_SECONDS, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or b"").decode("utf-8", "replace").strip()


def same_change(cwd: str, base_ref: str, old: str, new: str,
                run: Callable[..., Any] = subprocess.run) -> bool:
    """True when moving from `old` to `new` added nothing of the author's."""
    if not base_ref or not (_OID.match(old or "") and _OID.match(new or "")):
        return False
    base = f"refs/remotes/origin/{base_ref}"
    forks = []
    for head in (old, new):
        commit = _git(cwd, ["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], run)
        fork = _git(cwd, ["merge-base", base, commit], run) if commit else ""
        # A head the base contains has no work of its own left to compare.
        if not fork or fork == commit:
            return False
        forks.append(fork)
    objects = _git(cwd, ["rev-parse", "--git-path", "objects"], run)
    tree = _git(cwd, ["rev-parse", "--verify", "--quiet", f"{new}^{{tree}}"], run)
    if not objects or not tree:
        return False
    # merge-tree writes the trees it makes. They go to a scratch store, so a
    # check on every push leaves nothing behind in the working clone.
    with tempfile.TemporaryDirectory(prefix="same-change-") as scratch:
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=scratch,
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=os.path.join(os.path.abspath(cwd), objects))
        # Exits 1 on a conflict, which reads as "" here.
        return _git(cwd, ["merge-tree", "--write-tree", forks[1], old], run, env) == tree
