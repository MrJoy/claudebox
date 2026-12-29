"""Did a push change anything of the pull request's own?

Merging the base branch into a PR, or rebasing it, moves the head without the
author changing anything. The change gate reads any new head as something to
review, so each of those used to buy a full round of personas
(docs/research/token-efficiency.md has the numbers).

Two ways to be sure, and either is enough:

  * Every commit since the old head is a merge of the base whose tree is
    exactly what git makes of the two sides by itself. A merge commit can also
    carry conflict fixes or a stray edit, and those are the author's work: the
    trees differ and the PR is reviewed.
  * The PR's diff against its base is the same before and after, which is what
    a rebase or an amended message looks like. On its own this misses most
    merges, since the base only has to touch a line near the PR's.

Every doubt answers "changed", which reviews the PR. That covers a head the
clone does not have (a fork's PR, or a push newer than the last fetch) and a
git that fails.
"""

import hashlib
import os
import re
import subprocess
import tempfile
from typing import Any, Callable, Dict, Optional

_OID = re.compile(r"^[0-9a-f]{7,40}$")
_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_TIMEOUT_SECONDS = 60
# More merges than this between two polls is not a base merge worth proving.
_MAX_MERGES = 20


def _git(cwd: str, args, run: Callable[..., Any],
         env: Optional[Dict[str, str]] = None) -> Optional[bytes]:
    try:
        result = run(["git", *args], cwd=cwd, capture_output=True, check=False,
                     stdin=subprocess.DEVNULL, timeout=_TIMEOUT_SECONDS, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _text(out: Optional[bytes]) -> str:
    return (out or b"").decode("ascii", "replace").strip()


def only_base_merges(cwd: str, base_ref: str, old: str, new: str,
                     run: Callable[..., Any] = subprocess.run) -> bool:
    """True when `new` is `old` plus clean merges of the base and nothing else."""
    if not base_ref or not (_OID.match(old or "") and _OID.match(new or "")):
        return False
    base = f"refs/remotes/origin/{base_ref}"
    target = _text(_git(cwd, ["rev-parse", "--verify", "--quiet", f"{old}^{{commit}}"], run))
    objects = _text(_git(cwd, ["rev-parse", "--git-path", "objects"], run))
    if not target or not objects:
        return False
    # merge-tree writes the trees it makes. They go to a scratch store, so a
    # check on every push leaves nothing behind in the working clone.
    with tempfile.TemporaryDirectory(prefix="base-merge-") as scratch:
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=scratch,
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=os.path.join(os.path.abspath(cwd), objects))
        at = new
        for step in range(_MAX_MERGES + 1):
            line = _text(_git(cwd, ["rev-list", "--parents", "-n", "1", at, "--"], run)).split()
            if not line:
                return False
            if line[0] == target:
                return step > 0
            if len(line) != 3:
                return False
            commit, mine, theirs = line
            if _git(cwd, ["merge-base", "--is-ancestor", theirs, base], run) is None:
                return False
            # Exits 1 on a conflict, which reads as None here.
            merged = _text(_git(cwd, ["merge-tree", "--write-tree", mine, theirs], run, env))
            tree = _text(_git(cwd, ["rev-parse", f"{commit}^{{tree}}"], run))
            if not tree or merged != tree:
                return False
            at = mine
    return False


def normalize(diff: bytes) -> bytes:
    """The diff minus what moves when only the base did.

    Hunk line numbers and the blob ids on `index` lines both change when the
    base edits another part of the same file. Nothing else is dropped:
    whitespace is kept, since it is meaning in some languages, and so is the
    text after the second @@. No content line can be mistaken for either,
    because a content line starts with a space, a sign or a backslash.
    """
    out = []
    for line in diff.split(b"\n"):
        if line.startswith(b"index "):
            continue
        out.append(_HUNK.sub(b"@@", line))
    return b"\n".join(out)


def own_diff_id(cwd: str, base_ref: str, head: str,
                run: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """A digest of what `head` changes relative to its base, or None."""
    if not base_ref or not _OID.match(head or ""):
        return None
    fork = _git(cwd, ["merge-base", f"refs/remotes/origin/{base_ref}", head], run)
    if not fork or not fork.strip():
        return None
    # --binary so a changed image differs by content. No external diff or
    # textconv program: the reviewed repo's attributes pick those.
    diff = _git(cwd, ["diff", "--binary", "--full-index", "--no-color", "--no-renames",
                      "--no-ext-diff", "--no-textconv", fork.decode("ascii", "replace").strip(),
                      head, "--"], run)
    # An empty diff is a head the base already contains, and any two of those
    # match, whatever the commits between them did.
    if not diff:
        return None
    return hashlib.sha256(normalize(diff)).hexdigest()


def same_change(cwd: str, base_ref: str, old: str, new: str,
                run: Callable[..., Any] = subprocess.run) -> bool:
    """True when moving from `old` to `new` added nothing of the author's."""
    if only_base_merges(cwd, base_ref, old, new, run):
        return True
    before = own_diff_id(cwd, base_ref, old, run)
    return before is not None and before == own_diff_id(cwd, base_ref, new, run)
