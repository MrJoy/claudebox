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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Tuple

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

_NO_FINDINGS_RE = re.compile(r"No findings at ([0-9a-f]{7,40})\.")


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
    # claudebox's own comments, for the restart hold and the supervisor's "No
    # findings" check. Outside equality on purpose: the gate compares Signals,
    # and a fingerprint that moved on claudebox's own comment would re-review
    # the PR after every pass.
    # The newest MARKER comment's timestamp, or "".
    newest_own: str = field(default="", compare=False)
    # The commit recorded by the newest MARKER comment that records one, or "".
    own_head: str = field(default="", compare=False)
    # The oldest MARKER comment recording own_head: when claudebox started on
    # that commit. A human comment after it may have landed mid-round.
    own_head_since: str = field(default="", compare=False)
    # Ids of every MARKER comment the lookup saw.
    own_ids: FrozenSet[str] = field(default=frozenset(), compare=False)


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


def newest_own(
    entries: Iterable[Tuple[Optional[str], Optional[str], Optional[str]]],
) -> Tuple[str, str, str]:
    """claudebox's newest comment, the commit it last recorded, and since when.

    Entries are (timestamp, body, commit). Returns the newest MARKER
    timestamp, the commit of the newest MARKER entry that records one, and
    the oldest MARKER timestamp recording that same commit. The first two can
    come from different comments: a top-level finding records no commit, so
    the commit comes from the newest one that does.
    """
    own = [
        (stamp, sha) for stamp, body, sha in entries
        if isinstance(stamp, str) and stamp and is_own(body)
    ]
    newest = max((stamp for stamp, _sha in own), default="")
    with_commit = [(stamp, sha) for stamp, sha in own if isinstance(sha, str) and sha]
    if not with_commit:
        return newest, "", ""
    commit = max(with_commit)[1]
    since = min(stamp for stamp, sha in with_commit if sha == commit)
    return newest, commit, since


def no_findings_body(head_oid: str) -> str:
    """The comment the supervisor posts when a round comes up clean."""
    return f"No findings at {head_oid[:7]}.\n\n{SUPERVISOR_SIGNATURE}"


def no_findings_head(body: Optional[str]) -> str:
    """The commit a supervisor "No findings" comment names, or ""."""
    if not is_own(body):
        return ""
    match = _NO_FINDINGS_RE.search(body or "")
    return match.group(1) if match else ""


def held_at_launch(sig: Optional[Signal]) -> bool:
    """True when claudebox already covered this PR's head and nobody spoke since.

    Asked once per PR, the first time a process sees it. The commit comes off
    GitHub, never from a date: a commit's date is when it was made, so one made
    before claudebox's last comment and pushed while the container was down
    would look covered. Every doubt answers False, which reviews the PR, so a
    wrong answer costs one review and never skips one. A human comment in the
    same second as claudebox's newest counts as newer for that reason.
    """
    if sig is None or is_degraded(sig):
        return False
    if not sig.newest_own or not sig.own_head_since or len(sig.own_head) < 7:
        return False
    # Against claudebox's FIRST comment on the head, not its newest: a human
    # who replied while a round was still posting has had no answer, however
    # many personas posted after the reply.
    if sig.newest_human and sig.newest_human >= sig.own_head_since:
        return False
    return sig.head_oid.startswith(sig.own_head)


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
            return Signal(
                head_oid=snapshot.head_oid,
                mode=snapshot.mode,
                newest_human=cached.newest_human,
                newest_own=cached.newest_own,
                own_head=cached.own_head,
                own_head_since=cached.own_head_since,
                own_ids=cached.own_ids,
            )
        result = fetch(snapshot)
        if stamp:
            self.polled[number] = stamp
        self._cache[number] = result
        return result
