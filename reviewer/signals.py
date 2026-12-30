"""What changed on a pull request since we last reviewed it.

A cycle used to re-review every candidate whether or not anything had happened
to it, which costs (PRs x personas) provider sessions per cycle to conclude
that nothing had. This module holds the decision: a per-PR fingerprint, the
test that tells claudebox's own comments from everybody else's, and the settle
arithmetic that batches a burst of pushes into one review.

Everything here is pure. The GitHub calls live in gh.py, and the state that
outlives a cycle lives on Supervisor.
"""

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, Mapping, Optional, Tuple

# Comments claudebox posts carry this, because personas/*/_shared.md tells every
# persona to sign its findings with it. Author login is deliberately NOT
# consulted: claudebox is commonly run under the operator's own PAT, where
# matching on login would classify the operator's own comments as ours and the
# comment trigger would never fire for the person most likely to want it.
MARKER = "-claudebox"

_OFF = ("0", "false", "no", "off")

# How the supervisor signs the one comment it posts itself. It carries MARKER,
# so the change gate reads it as claudebox's own like any persona's finding.
SUPERVISOR_SIGNATURE = "-claudebox (Supervisor)"

_NO_FINDINGS_RE = re.compile(r"No (?:new )?findings at ([0-9a-f]{7,40})(?: \(plan\))?\.")


@dataclass(frozen=True)
class Signal:
    """One PR's fingerprint. Two of these differ when a re-review is owed.

    `updatedAt` is deliberately absent. It moves for edits this design decided
    to ignore (a typo fix in the PR body, a title change), and including it
    would turn each of those into a full persona fan-out. Its job is to gate
    the second GitHub lookup, which is Tracker's business, not this record's.
    """

    head_oid: str
    mode: str
    # Timestamp of the newest comment that does not carry MARKER, or "".
    # ISO-8601 Z strings compare correctly as strings, so nothing here parses.
    newest_human: str
    # What claudebox's own comments say, for the restart hold. Outside equality
    # on purpose: the gate compares Signals, and a fingerprint that moved on
    # claudebox's own comment would re-review the PR after every pass.
    # The commit recorded by the newest MARKER comment that records one, or "".
    own_head: str = field(default="", compare=False)
    # When claudebox's last word on own_head began (see covered_head). A human
    # comment after it may have had no answer.
    own_head_since: str = field(default="", compare=False)
    # The newest commit a whole code round is known to have covered (see
    # finished_head), or "".
    own_finished: str = field(default="", compare=False)
    # The branch the PR merged into when this was taken. Outside equality because
    # editing the base branch alone does not buy a review.
    base_ref: str = field(default="", compare=False)


def is_own(body: Optional[str]) -> bool:
    """True when this comment body is one claudebox posted.

    Quoted lines are dropped before the test. GitHub's Quote reply button
    copies the comment being replied to verbatim into the new body behind
    "> ", so a human disputing a finding carries the marker and would be read
    as claudebox's own -- and that reply is precisely the input the followup
    prompt exists to consume. Stripping quotes fails in the direction this
    design prefers everywhere else: at worst one extra review round.
    """
    text = "\n".join(
        line for line in (body or "").splitlines()
        if not line.lstrip().startswith(">")
    )
    return MARKER in text.lower()


def newest_unsigned(entries: Iterable[Tuple[Optional[str], Optional[str]]]) -> str:
    """The latest timestamp among entries whose body lacks the marker.

    Entries are (timestamp, body). One missing a timestamp is skipped rather
    than raising: a gh payload we cannot read must not take the cycle with it.
    """
    best = ""
    for stamp, body in entries:
        if not isinstance(stamp, str) or not stamp:
            continue
        if is_own(body):
            continue
        if stamp > best:
            best = stamp
    return best


def covered_head(
    entries: Iterable[Tuple[Optional[str], Optional[str], Optional[str]]],
    mode: str = "code",
) -> Tuple[str, str]:
    """The commit claudebox last recorded, and when its last word on it began.

    Everything said before that moment has had its answer. A human comment
    after it may not have.

    Entries are (timestamp, body, commit). The commit is the one the newest
    MARKER entry recording a commit names. Spellings that are prefixes of each
    other are one commit, since a "No findings" names 7 characters where an
    inline comment carries the full oid.

    The supervisor's comment on that commit is that moment, "No findings" or
    "No new findings". It goes up only after a full round during which nobody
    but claudebox commented, so the round started with every earlier reply
    already there to read. After a round that only answered in old threads it
    is also the one comment that names the commit.

    Without one it is the round's first comment, since a reply may have landed
    mid-round: the oldest MARKER entry on that commit, or an
    older one recording no commit -- a top-level finding, which a round can
    post before its first inline one -- that came after claudebox's last
    comment on the commit before. A reply in an old thread records the old
    commit, so only a comment older than the first one on this commit bounds
    the search.
    """
    entries = list(entries)
    own = [
        (stamp, sha if isinstance(sha, str) else "") for stamp, body, sha in entries
        if isinstance(stamp, str) and stamp and is_own(body)
    ]
    with_commit = [(stamp, sha) for stamp, sha in own if sha]
    if not with_commit:
        return "", ""
    commit = max(with_commit)[1]

    def same(sha: str) -> bool:
        return sha.startswith(commit) or commit.startswith(sha)

    said = [(stamp, body) for stamp, body, _sha in entries]
    spoke = supervisor_spoke(said, commit)
    if spoke and mode == "code" and not supervisor_spoke(said, commit, "code"):
        # Only a plan round covered it, and the PR has lost its label since. The
        # empty time keeps the restart hold off, so the code round happens.
        return commit, ""
    if spoke:
        return commit, spoke

    first = min(stamp for stamp, sha in with_commit if same(sha))
    before = max((stamp for stamp, sha in with_commit if not same(sha) and stamp < first),
                 default="")
    loose = [stamp for stamp, sha in own if not sha and before < stamp < first]
    return commit, min([first] + loose)


def finished_head(entries: Iterable[Tuple[Optional[str], Optional[str]]]) -> str:
    """The newest commit a whole code round is known to have covered, or "".

    Entries are (timestamp, body). Only the supervisor's own comment shows that:
    it goes up after a round in which every persona finished. A persona's
    comment does not, because a restart or a usage limit can cut a round short
    after some of them have posted, and one that never got its turn must still
    read the whole change. A round that ended in findings leaves no proof, so
    the answer can be an older commit than the last one reviewed.
    """
    best = ("", "")
    for stamp, body in entries:
        head = no_findings_head(body)
        if (isinstance(stamp, str) and stamp and head
                and _text(body) in _supervisor_texts(head, "code")):
            best = max(best, (stamp, head))
    return best[1]


def _at(head_oid: str, mode: str) -> str:
    # A plan round says so. A label can turn the PR into a code review later,
    # and the plan personas have not reviewed it as one (finished_head).
    return head_oid[:7] + (" (plan)" if mode == "plan" else "")


def no_findings_body(head_oid: str, mode: str = "code") -> str:
    """The comment the supervisor posts when a round comes up clean."""
    return f"No findings at {_at(head_oid, mode)}.\n\n{SUPERVISOR_SIGNATURE}"


def no_new_findings_body(head_oid: str, mode: str = "code") -> str:
    """The comment for a round that answered somebody and found nothing more.

    It doesn't say the PR is clean: a reply may stand by its finding.
    """
    return f"No new findings at {_at(head_oid, mode)}.\n\n{SUPERVISOR_SIGNATURE}"


def _supervisor_texts(head_oid: str, *modes: str) -> Tuple[str, ...]:
    return tuple(body(head_oid, mode) for mode in modes
                 for body in (no_findings_body, no_new_findings_body))


def _text(body: Optional[str]) -> str:
    return (body or "").replace("\r\n", "\n").strip()


def supervisor_spoke(
    entries: Iterable[Tuple[Optional[str], Optional[str]]], head_oid: str,
    *modes: str
) -> str:
    """When the supervisor last commented on this commit, or "".

    After a round in one of `modes`, or in either when none is given.

    Entries are (timestamp, body). It takes the supervisor's exact text, not
    any signed comment that says the words: a persona writing them speaks for
    itself, not for the round.
    """
    texts = _supervisor_texts(head_oid, *(modes or ("code", "plan")))
    return max((stamp for stamp, body in entries
                if isinstance(stamp, str) and stamp and _text(body) in texts), default="")


def no_findings_head(body: Optional[str]) -> str:
    """The commit a "No findings" or "No new findings" comment names, or ""."""
    if not is_own(body):
        return ""
    match = _NO_FINDINGS_RE.search(body or "")
    return match.group(1) if match else ""


def held_at_launch(
    sig: Optional[Signal], same_diff: Optional[Callable[[str, str], bool]] = None
) -> bool:
    """True when claudebox already covered this PR's head and nobody spoke since.

    Asked once per PR, the first time a process sees it. The commit comes off
    GitHub, never from a date: a commit's date is when it was made, so one made
    before claudebox's last comment and pushed while the container was down
    would look covered. Every doubt answers False, which reviews the PR. A
    human comment in the same second as claudebox's counts as newer for that
    reason.

    It trusts the marker as the change gate does: a comment anyone signs
    -claudebox counts as claudebox's, and so does a human's that mentions it in
    prose. Either can hold a PR until its next push or unsigned comment.

    `same_diff` says whether two heads make the same change to the base. A
    base merge claudebox skipped leaves no comment naming the merged head, so
    without it a restart would review the whole PR over that merge.
    """
    if sig is None or is_degraded(sig):
        return False
    if not sig.own_head_since or len(sig.own_head) < 7:
        return False
    # Not against claudebox's newest comment: a human who replied while a round
    # was still posting has had no answer, however many personas posted after
    # the reply. covered_head has the rule.
    if sig.newest_human and sig.newest_human >= sig.own_head_since:
        return False
    if sig.head_oid.startswith(sig.own_head):
        return True
    return same_diff is not None and same_diff(sig.own_head, sig.head_oid)


def _epoch(stamp: str) -> float:
    """RFC 3339 UTC as GitHub writes it, e.g. 2026-08-31T12:00:00Z."""
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


def age_seconds(updated_at: str, now: float) -> Optional[float]:
    """Seconds since the timestamp, or None when it cannot be read."""
    try:
        return now - _epoch(updated_at)
    except (AttributeError, ValueError):
        return None


def is_settling(updated_at: str, settle_seconds: int, now: float) -> bool:
    """True when this change is too fresh to review yet.

    A negative age means the container clock is behind GitHub's. It runs rather
    than settling, so skew costs the batching and never the review. An
    unreadable timestamp runs for the same reason.
    """
    if settle_seconds <= 0:
        return False
    age = age_seconds(updated_at, now)
    if age is None:
        return False
    return 0 <= age < settle_seconds


def enabled(env: Mapping[str, str]) -> bool:
    """Whether the change gate is on. Default on; REVIEW_ON_CHANGE=0 turns it off."""
    return (env.get("REVIEW_ON_CHANGE", "") or "").strip().lower() not in _OFF


# Prefix that marks a degraded newest_human as fabricated rather than observed.
# A real value here is an RFC-3339 comment timestamp, which never starts with
# a letter, so no real Signal can collide with one this module synthesizes --
# recovery from an outage is guaranteed to look like a change.
_DEGRADED_PREFIX = "degraded:"


def is_degraded(sig: Signal) -> bool:
    """True when this fingerprint's comment field was fabricated, not observed."""
    return sig.newest_human.startswith(_DEGRADED_PREFIX)


def degraded(snapshot) -> Optional[Signal]:
    """The fingerprint to use when stage two fails but updatedAt is known.

    head_oid and mode come from the snapshot, exactly as a real Signal's do --
    a push or a mode flip must still be noticed while the lookup that would
    have confirmed it is down. newest_human is updatedAt itself, marked so it
    can never be mistaken for a comment timestamp. Keying on updatedAt is what
    bounds a durable failure to one review per change: the PR reviews once and
    then goes quiet until updatedAt moves again, whether that's a human
    comment, a push, or the reviewer's own comment on the pass this produced.

    An empty updatedAt returns None, same as a real lookup would have nothing
    to report: there is nothing to key on, so the caller must fail open on
    every poll rather than caching a review it can never re-trigger.
    """
    if not snapshot.updated_at:
        return None
    return Signal(
        head_oid=snapshot.head_oid,
        mode=snapshot.mode,
        newest_human=_DEGRADED_PREFIX + snapshot.updated_at,
        base_ref=snapshot.base_ref,
    )


def change_reason(old: Optional[Signal], new: Signal) -> str:
    """Why this PR is being reviewed, for the log. Empty when nothing changed."""
    if old is None:
        return "first review"
    reasons = []
    if old.head_oid != new.head_oid:
        reasons.append(f"new head {new.head_oid[:7]}")
    if old.newest_human != new.newest_human:
        old_deg, new_deg = is_degraded(old), is_degraded(new)
        if old_deg and new_deg:
            # Both sides are fabricated: the lookup is still failing and only
            # updatedAt moved underneath it. No comment was seen either time.
            reasons.append("updatedAt changed during a failed lookup")
        elif new_deg:
            reasons.append("stage-two lookup failed")
        elif old_deg:
            reasons.append("stage-two lookup recovered")
        else:
            reasons.append("new comment activity")
    if old.mode != new.mode:
        reasons.append(f"mode changed to {new.mode}")
    return ", ".join(reasons)


class Tracker:
    """Decides when a second GitHub lookup is worth making.

    `updatedAt` moves on a push, a comment, a review and a label change, so a
    PR whose value has not moved cannot have changed in any way this design
    cares about. That is what keeps a cycle in which nothing happened at the
    cost it has today: one request.

    In memory, like the session map. It must NOT be persisted: `sessions` is in
    memory too, so a fingerprint that survived a restart would leave a fresh
    session that has never read the PR believing it had already reviewed it.
    """

    def __init__(self):
        # PR number -> the updatedAt its last lookup ran against.
        self.polled: Dict[int, str] = {}
        # PR number -> the fingerprint that lookup produced, or None when it
        # failed. Cached either way, so a persistent gh outage fails open once
        # per updatedAt change instead of once per cycle.
        self._cache: Dict[int, Optional[Signal]] = {}

    def signal_for(self, snapshot, fetch) -> Optional[Signal]:
        number = snapshot.number
        stamp = snapshot.updated_at
        # An empty stamp is not a value to cache against: gh did not tell us
        # when the PR last moved, so every poll has to look for itself.
        if stamp and self.polled.get(number) == stamp:
            cached = self._cache.get(number)
            if cached is None:
                return None
            # The mode can change without updatedAt reaching us as a new value
            # in the same cycle; keep the cached comment timestamp and take the
            # rest from the snapshot we were just handed.
            return replace(cached, head_oid=snapshot.head_oid, mode=snapshot.mode,
                           base_ref=snapshot.base_ref)
        result = fetch(snapshot)
        if stamp:
            self.polled[number] = stamp
        self._cache[number] = result
        return result

    def forget(self, number: int) -> None:
        """Make the next poll look this PR up again, though it hasn't moved.

        For a failed lookup. The caller bounds how often, since the cache
        is otherwise what keeps an outage at one lookup per updatedAt change.
        """
        self.polled.pop(number, None)
