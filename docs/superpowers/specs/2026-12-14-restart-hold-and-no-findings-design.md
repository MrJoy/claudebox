# Restart hold and the "No findings" comment

Date: 2026-12-14. Status: approved in conversation, building on
`feat/restart-hold` (off `feat/inline-findings`).

## Intent

A container restart forgets everything the change gate knows, so every
persona reviews every open PR again, even one nobody has touched since
claudebox last spoke on it. That spends a full fan-out per PR and re-posts
findings. Two changes stop it.

1. **Restart hold.** The first time this container sees a PR, if nothing has
   happened on it since claudebox's last comment there, its personas wait.
   "Something happened" means a commit pushed after that comment, or a human
   comment newer than it. The hold lifts on the first such change, and the
   PR is then reviewed as usual.
2. **"No findings".** When a PR's personas all finish a round and none of
   them posted anything, the supervisor posts one comment, `No findings at
   <sha>.`, signed `-claudebox (Supervisor)`. Without it a clean PR carries
   no claudebox comment, and change 1 would review it again on every restart.

## Approaches

- **Compare commit dates with the comment's time.** Rejected: a commit's
  date is when it was made, not when it was pushed. A commit made before
  claudebox's last comment and pushed while the container was down would
  look old and be skipped.
- **Persist the gate's state to disk.** Rejected: `CLAUDE.md` explains why
  the fingerprint must not outlive the session map, and the volume would be
  writable by the reviewer.
- **Read the reviewed commit off GitHub (chosen).** An inline comment records
  the commit it was posted on (`original_commit_id`), a submitted review
  records its commit, and the supervisor's own comment names the head it
  covered. The hold compares the PR's head with the commit on claudebox's
  newest comment that records one.

## Decisions

- **Restart hold, when it holds.** Only with the change gate on, and only on
  a PR's first sighting by this process, which for every PR open at launch is
  launch. It holds when all of these are true:
  - claudebox has commented on the PR;
  - no unsigned comment is as new as claudebox's newest (a reply at the
    same second counts as newer);
  - the newest claudebox comment that records a commit names the PR's
    current head.
  "As new as claudebox's newest" became "as new as the first comment of its
  round" on PR #29, since a reply can land mid-round. A supervisor "No
  findings" or "No new findings" on the head is the exception and is the bound
  itself: its round began with every earlier reply already posted.
  Anything else reviews the PR, which is today's behavior. So a missing or
  ambiguous record costs one review. A failed lookup (degraded fingerprint)
  never holds. Since 2026-12-29 a failed one doesn't decide anything either:
  the PR is left for the next poll up to three times, and only a lookup that
  still fails after that reviews it. The record is whatever carries the `-claudebox` marker, which
  anyone can write: a forged or prose mention can hold a PR until its next
  push or unsigned comment. Accepted on PR #29, since claudebox is not run
  against untrusted commenters.
- **Restart hold, how it lifts.** The hold remembers the fingerprint it was
  taken at. The first poll whose fingerprint differs (new head, new human
  comment, mode change) drops it, and the PR's personas run as on first
  sight, with fresh sessions. Since 2026-12-29 that is round 1 only when
  the supervisor hasn't posted on an earlier commit. When it has, they start at
  round 2 from the commit it covered (`signals.finished_head`), and so do the
  personas of a PR that moved while the container was down. A held PR is never owed by a cut.
- **The hold is per PR,** following "claudebox's last comment". A persona a
  usage limit cut before the restart is not run until the PR moves.
- **"No findings", when it posts.** All of:
  - every persona in the group that is not at `PLAN_MAX_ROUNDS` ran this
    cycle (a group narrowed to what a cut owed does not post);
  - every one of them succeeded (a limit, a failure or a pool refusal means
    no comment);
  - a GitHub lookup just before the group and another just after it both
    succeeded, and the second shows no claudebox-signed comment, review or
    inline comment that the first did not. Thread replies count as posting
    (changed 2026-12-29, next item).
- **"No new findings", when it posts (added 2026-12-29).** The same
  conditions, with two changes. Signed replies inside threads no longer stop
  the comment, and once the supervisor has spoken for the head it speaks again
  only if an unsigned comment is as new as its last one. Either way the text is
  `No new findings at <first 7 of the head>.`, which doesn't claim the PR is
  clean. Still silent: a new finding, a signed conversation comment, an
  unsigned comment that arrived mid-round, and a repeat round nobody prompted.
  The restart hold reads both texts the same way. Before this, a round that
  only replied left nothing naming the head, and a reply answered by a second
  clean round left nothing newer than itself, so a restart reviewed both again.
- **"No findings", what it says.** `No findings at <first 7 of the head>.`
  (with ` (plan)` before the period in plan mode, since 2026-12-30),
  a blank line, `-claudebox (Supervisor)`. The head is the one the lookup
  before the group saw. The marker makes the change gate treat it as
  claudebox's own, so it does not trigger another review. A failed post is a
  WARN.
- **"No findings", scope.** Both modes, every cycle in which a round comes up
  clean, and with the gate on or off. It reverses the documented "the
  supervisor posts nothing", and `CLAUDE.md` changes to say so.

## Left to the builder

Where the new state lives (the decision core's `StateStore`, since the
hosted plane shares the gate), how the extra lookups are shared with
`gh.pr_signal`, and test coverage across `test_signals`, `test_gh`,
`test_review_loop` and the bash suites' `gh` stubs.
