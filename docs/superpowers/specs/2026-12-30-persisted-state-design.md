# Persisted state: design

Date: 2026-12-30
Status: approved in outline by the owner ("an opt-in mechanism involving a
scratch dir mounted into the container")
Branch: `feat/persist-state`, stacked on `fix/restart-and-idle-cost`

## Problem

Everything the supervisor remembers dies with the container: which session each
persona resumes, how many rounds it has done, what it last reviewed. The restart
hold and the recall read part of that back from GitHub, and a PR that moved still
gets five new sessions. In the logs of 2026-12-29 a new session cost 2.5 to 6.6
minutes of model time a pass where a resumed one cost 0.6.

## Goal

With `PERSIST=1` in the env file, a recreated container carries on as if it had not
stopped. Without it, nothing changes.

The env file is the only switch, by the owner's ruling (2026-12-30). An earlier
draft had launcher flags. A flag forgotten once would start a container with no
memory beside a directory that looks current. `PERSIST_DIR` alone turns nothing on
and is a WARN, and a value that is neither on nor off is an error.

`claudebox.sh test` never gets the directory. It is a throwaway container that
people start beside the running reviewer, often with another model. With the
directory it would be refused, or it would reset the reviewer's state.

## What is kept

One directory per container name and agent, mounted read-write at
`/claudebox-state`, with `STATE_DIR` naming it:

    claudebox-state.json           the StateStore's records
    claudebox-sessions/...         a copy of each referenced session's own file
    claudebox-state.json.rejected  the last file that was refused, for a look

The names are claudebox's own because the store deletes what it doesn't know
under `claudebox-sessions`, and `~/.codex` has a `sessions` too. A directory that
holds anything else is a startup error, on every start and before a pass can touch
it. One that can't be listed counts as unusable, not as empty.

The records are kept together: sessions, session_used, passes_done, rounds,
reviewed, reviewed_at, recalled, held, seen, owed, cut_group, plus the moment `PR_NEW` counts from.
`Tracker` and `failed_lookups` stay in memory. The first cycle looks every PR up
again.

**Session files are copied, not mounted.** The agent writes where it always has,
inside the container. When a pass ends, the supervisor copies that session's file
into the directory, and at startup it copies back the ones a pair refers to.
Mounting the agent's own folder instead would let a pass leave anything in it
for the next container, put a killed pass's half-written turn in the way, and
carry dsh's `session.lock` along. With copies a killed container falls back to
the last finished pass.

The agent can already have a file for the session. dsh's and Codex's folders are
wiped at startup and Claude Code's is not, so a `docker restart` finds the killed
pass's half turn there, and so does a folder mounted by `--export-sessions` or
`--mount-claude`. The kept copy replaces it. The other is renamed to
`<file>.interrupted`, since on a mounted folder it may hold something of the
operator's.

Measured with the image's CLIs against a local fake API: a new container resumes
from this one file alone.

| Agent | Under | File |
|---|---|---|
| dsh 0.3.0-rc.2 | `$DSH_HOME/sessions` | `<cwd, encoded>/<id>/session.v4.jsonl.zstd` |
| Claude Code 2.1.358 | `~/.claude/projects` | `<cwd, encoded>/<id>.jsonl` |
| codex-cli 0.162.1 | `$CODEX_HOME/sessions` | `YYYY/MM/DD/rollout-<time>-<id>.jsonl` |

Two of them name a folder after the working directory, so the working directory
is part of what has to match.

## When it is written

After every pass that ends and after every cycle. `docker stop` kills the supervisor at once, so nothing waits for a
shutdown. A success is recorded when its pass ends and no longer at the group's
barrier, or a kill would lose the finished passes of a group whose slowest
persona was still running. Session files go first and `claudebox-state.json` last, each
through a temporary file and a rename.

A write that fails is a WARN and the run carries on in memory. The directory then
holds the last good state, which is older and still consistent.

## When it is refused

`claudebox-state.json` must have this version, repository, agent, agent version, model and
working directory, and every field must validate. Otherwise the supervisor moves
it to `claudebox-state.json.rejected`, says why, and starts clean, which means the restart
hold and the recall. The agent's version counts because a CLI that can't read an
older release's sessions would fail every pass, and three failures abandon a
cycle.

**A session and its fingerprint survive together or not at all.** A pair whose
session file is gone loses all its records, and its PR is treated as first seen,
so the hold and the recall decide.

**A session on its own is not a review.** A pass a limit cut leaves a session and
no finished review. It is owed from the moment the limit is recorded, not from
when the cycle settles, so a kill in between can't lose the debt. And when a PR
goes back to first sight, the hold it gets goes by claudebox's comments, which a
finished sibling may have left on the new head. So every persona whose last
review is behind the sibling that finished last is owed too, whether a limit cut
it, a kill did, or it never had its turn.

**Personas.** A removed persona's records go. An added one makes every PR first
seen again, so it waits for a push like today and doesn't buy a review of every
open PR. When a persona's text changed, Claude Code and Codex sessions still
carry the old text and can't take a new one, so those pairs lose their session
the same way. dsh takes the current text on a resume and keeps it.

**PLAN_MAX_ROUNDS.** The rounds are kept, so a restart no longer lifts the cap
(owner's ruling, 2026-12-30).
Raise it, or delete the directory.

**Two containers.** The launcher refuses when a running container carries the
same directory's label. Inside, the supervisor takes an `flock` on the directory
itself, which a pass can't replace the way it could a file in it, and refuses to
start without it. The kernel drops the lock with the process, so a killed
container leaves nothing stuck.

**Size.** A session no pair refers to is deleted. A PR that has not been a
candidate for three days is forgotten, measured while a container runs. One
session file over 100 MB is not kept.

**Clock.** An idle time in the future counts as not idle. `PR_NEW`'s moment is
never later than now.

## Security

A pass runs with permissions bypassed as the same user as the supervisor. Assume
it can write anything here.

- Only `claudebox-state.json` and session files are read back. Both startup wipes stay:
  `DSH_HOME`, and `CODEX_HOME` down to `auth.json`. Config, patches,
  instruction files and credentials are never copied either way.
- Session files are found by name pattern, and paths are never taken from
  `claudebox-state.json`. No symlink is followed, on either side of a copy.
- Nothing here is run or sourced, and the host never reads it. The launcher only
  creates the directory. It refuses a `.claudebox` that is a symlink, which a
  reviewed repository could contain.

**What remains.** A prompt-injected pass can rewrite a session's history, or mark
PRs as reviewed or a persona as further along than it is, and that now outlives
the container. It could already do so for the life of one container. It can also
fill the host's disk through the mount. That is why this is off by default, and
deleting the directory undoes all of it.

## Not done

- A pass killed midway runs again from the round before, and may repeat a comment
  it had posted, as after a failed pass today.
- The large tool results Claude Code stores beside a session are not carried. The
  history keeps their preview.
- Sharing one directory between containers.
