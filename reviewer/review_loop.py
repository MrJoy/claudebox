#!/usr/bin/env python3
"""The review supervisor.

One Claude session per (PR, mode, persona) triple. Each cycle: fetch refs,
enumerate candidate PRs with their review mode, review each pair in its own
session (new, or --resume of that triple's session so a persona will not
re-raise findings it already raised), then sleep.

Claude Code's /loop cannot be used here because it needs a live interactive
session, which headless -p is not. This loop plus --resume gives the same
continuous, context-retaining behavior while staying headless and crash-safe.

Reached by `exec` from entrypoint.sh, which owns everything upstream of this:
hardening checks, gh/git auth, the provider environment, the working clone, and
the LiteLLM translator when one is running.
"""

import os
import stat
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

import codex_mcp
import codex_pass
import diffs
import dsh_pass
import gh
import graph_snapshot
import kindex_tools
import passes
import personas as personas_mod
import prompts as prompts_mod
import providers
import repo_config
import signals as signals_mod
from common import EFFORTS, ConfigError, Pair, die, log
from decisions import Decider, Group
from state import MemoryStateStore, StateStore
from state_file import SESSIONS_NAME, FileStateStore, SessionFiles

# What a cycle stopped for, and whether the next poll waits the backoff.
# CYCLE_OK is falsy and the other two are truthy, so "should we back off" is
# the value's own truth.
CYCLE_OK = ""
CYCLE_LIMITED = "limit"
CYCLE_UNHEALTHY = "unhealthy"

# Not operator-configurable: this is a guard against a dead provider, not a
# tuning knob. Connection refused, a dead LiteLLM translator, a gateway 502:
# none classify as a limit, and each failure drops its pair's session, so
# walking a whole list into a dead endpoint costs a duplicate-comment burst per
# pair.
MAX_CONSECUTIVE_FAILURES = 3


# Which CLI runs a review pass. Claude Code by default; Codex runs on a ChatGPT
# subscription login (docs/superpowers/specs/2026-10-16-codex-agent-design.md);
# DeepSeek Harness runs on Ollama Cloud
# (docs/superpowers/specs/2026-12-14-dsh-agent-design.md).
AGENTS = ("claude", "codex", "dsh")


def parse_agent(env: Mapping[str, str]) -> str:
    """AGENT, validated. Unset or empty is claude.

    Matched exactly, not stripped: entrypoint.sh compares it exactly, and a
    trailing space or CR that --env-file keeps would otherwise pass here and
    match neither of its branches.
    """
    agent = env.get("AGENT", "") or "claude"
    if agent not in AGENTS:
        raise ConfigError(f"unknown AGENT='{agent}'; use one of: " + ", ".join(AGENTS) + ".")
    return agent


def parse_effort(env: Mapping[str, str]) -> str:
    """EFFORT, validated. "" leaves the agent its own default.

    Checked here because the agents disagree about a bad one: Claude Code warns
    and ignores it, Codex sends it to the API, dsh fails the pass.
    """
    effort = env.get("EFFORT", "")
    if effort and effort not in EFFORTS:
        raise ConfigError(f"unknown EFFORT='{effort}'; use one of: " + ", ".join(EFFORTS) + ".")
    return effort


def parse_max_concurrent(env: Mapping[str, str]) -> int:
    """How many passes may run at once inside a group. 0 means unlimited.

    Unlimited is the default: the group's persona count. An operator who hits
    rate-limit or memory pressure dials it down without a rebuild.

    A cap of 1 is a one-worker pool rather than a separate sequential path, so
    there is no second code path to drift from the concurrent one.
    """
    raw = env.get("MAX_CONCURRENT_PASSES", "").strip()
    if not raw:
        return 0
    # int() in a try rather than a str.isdigit() gate, for the reason
    # parse_max_cycles spells out: isdigit() is True for characters int()
    # refuses, so the gate turns a typo into a traceback.
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError("MAX_CONCURRENT_PASSES must be a non-negative integer")
    if value < 0:
        raise ConfigError("MAX_CONCURRENT_PASSES must be a non-negative integer")
    return value


def shared_worktree_modes(personas: Dict[str, List[str]], max_concurrent: int) -> FrozenSet[str]:
    """Modes whose personas actually run together this run.

    Per mode rather than globally, because effective concurrency is
    min(cap, that mode's persona count): a mode dialed down to one persona has
    nothing running beside it and gets byte-identical prompts to the sequential
    loop. Persona sets are fixed for the life of the container, so a resumed
    session cannot gain or lose the stanza between passes.

    This has to agree with Supervisor.workers_for, which is what makes the
    claim true.
    """
    return frozenset(
        mode
        for mode, ids in personas.items()
        if (len(ids) if max_concurrent <= 0 else min(max_concurrent, len(ids))) > 1
    )


# What lock_git_dir cleared, so unlock_git_dir can put it back exactly. Keyed by
# path; entries are popped on unlock, so a lock/unlock/lock round trip re-reads
# the restored mode. Only ever touched from the main thread -- the startup lock
# and the cycle's fetch both run before any worker exists.
_ORIGINAL_MODES: Dict[str, int] = {}


def _git_dir(work_repo: str) -> str:
    return os.path.join(work_repo, ".git")


def _locked_dirs(work_repo: str) -> List[str]:
    """The .git inode, plus .git/refs and every directory under it.

    .git/refs and NOT .git/objects, because that is where the cost lives: refs
    is O(ref count) -- a handful of directories on any repo -- where objects is
    the O(object count) walk the file-count guard in commit fdd0ac1 exists to
    avoid. Every ref write takes its lock beside the ref it is writing, so the
    refs subtree is what closes them and the object store buys nothing.
    """
    path = _git_dir(work_repo)
    if not os.path.isdir(path):
        return []
    out = [path]
    for root, _dirs, _files in os.walk(os.path.join(path, "refs")):
        out.append(root)
    return out


def lock_git_dir(work_repo: str) -> None:
    """Drop write permission on .git and on the .git/refs subtree.

    Creating a file in a directory needs write permission on that directory, so
    this stops every git operation that has to make a lock file in one of them.
    In .git: index.lock covers add, commit, checkout, stash, reset and the merge
    half of a pull; config.lock covers config and remote; gc.pid.lock covers gc;
    packed-refs.lock covers pack-refs. Under .git/refs: branch, tag, update-ref,
    notes add, checkout -b and worktree add all fail on <ref>.lock, and a fetch
    fails on the remote-tracking ref it would move -- including under
    --no-write-fetch-head, which skips the .git half of the lock and still
    cannot move a ref. Reading creates nothing, so log, show, diff, status,
    blame, cat-file and for-each-ref keep working.

    The refs subtree is here because the ref namespace is reachable from a
    review and reads out of one. `git update-ref refs/remotes/origin/main HEAD`
    empties `git log origin/main..HEAD`, so a sibling sees a PR containing
    nothing; `git notes add` puts attacker-chosen text into `git log` and
    `git show`, where it renders as commit metadata. Both exit 0 against a lock
    that covers .git alone.

    What stays open: object writes into .git/objects/**, so a fetch can still
    download, and writes to files that already sit directly in .git, since
    dropping a directory's write bit stops entries being CREATED in it rather
    than writes to what is already inside. Neither moves a ref or touches the
    index, and file permissions cannot narrow them further without the walk this
    design exists to avoid. prompts.WORKTREE_STANZA is the other half of the
    defense rather than a redundant restatement of this one.

    The working tree itself is left writable, so a persona that drops a scratch
    file does not hit a confusing error. A scratch file cannot corrupt another
    persona's review, because reviews read the diff through `gh pr diff`.

    Raises ConfigError when there is no .git to lock, which main turns into the
    same ERROR-on-stderr and exit 1 every other startup failure produces.

    Measured against git 2.54 on 2026-08-30, as an unprivileged user.
    """
    paths = _locked_dirs(work_repo)
    if not paths:
        # Refused rather than warned past. Reaching here means concurrency is
        # on, since that is the only thing that calls this, and prompts.build
        # has already put WORKTREE_STANZA in front of every persona telling it
        # the working copy is shared and protected. Six personas against an
        # unenforced tree after saying that is the failure the stanza exists to
        # prevent. Unreachable through entrypoint.sh, which makes the clone
        # before it execs us, so a container that gets here is broken in a way
        # that should be loud.
        raise ConfigError(
            f"no .git at {_git_dir(work_repo)}; refusing to run personas "
            "concurrently against an unenforced working copy"
        )
    for path in paths:
        mode = os.stat(path).st_mode
        _ORIGINAL_MODES.setdefault(path, mode)
        os.chmod(path, mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def unlock_git_dir(work_repo: str) -> None:
    """Put back exactly what the lock cleared.

    The recorded mode rather than a bare u+w: the lock drops group and other as
    well, so adding only the owner bit back would quietly walk a 775 .git down
    to 755 within a single run and leave it there.

    A path with nothing recorded falls back to adding the owner bit to what it
    finds. That is the case main leans on at startup to repair a clone a
    previous container left locked, since the modes that lock recorded died
    with that process. Note what that fallback is: it ADDS the owner write bit
    to whatever it finds, so a .git this process never locked comes back
    writable whether or not somebody meant it to be read-only. That is the
    point -- an inherited lock is exactly such a directory, and repairing it is
    the whole reason main calls this at startup -- but it is a loosening, not a
    restoration, and it cannot put back what it never saw: a 775 .git comes
    back 755 after a restart and stays there. Harmless in the container, which is single-user
    under umask 022, and 755 is what that umask would have produced anyway.
    """
    for path in _locked_dirs(work_repo):
        recorded = _ORIGINAL_MODES.pop(path, None)
        if recorded is None:
            recorded = os.stat(path).st_mode | stat.S_IWUSR
        os.chmod(path, recorded)


@contextmanager
def unlocked_git_dir(work_repo: str, enabled: bool):
    """Writable for the duration, locked again on the way out, raise or not.

    The finally is the point: `git fetch` is already allowed to fail, and an
    exception on the way out would otherwise leave the clone writable for every
    pass of every remaining cycle with nothing in the log to say so.

    The relock walks the refs subtree again, so a directory the fetch created
    under refs/remotes is locked along with the rest.

    Groups are strictly serialized after the fetch, so no pass ever observes
    the window this opens.
    """
    if not enabled:
        yield
        return
    unlock_git_dir(work_repo)
    try:
        yield
    finally:
        lock_git_dir(work_repo)


def parse_max_cycles(env: Mapping[str, str]) -> Optional[int]:
    """How many cycles to run before exiting. Unset or 0 means forever.

    Exists so the acceptance suites can stop the loop deterministically instead
    of relying on a stubbed `sleep` exiting non-zero. The launcher passes it to
    nothing, so making `claudebox.sh test` a one-shot means setting it in the
    env file.
    """
    raw = env.get("MAX_CYCLES", "").strip()
    if not raw:
        return None
    # int(), not str.isdigit(): isdigit() is True for characters int() refuses
    # ('\u00b2' among them), so gating on it turned a typo into an uncaught
    # ValueError traceback instead of the startup error the docs promise.
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError("MAX_CYCLES must be a non-negative integer")
    if value < 0:
        raise ConfigError("MAX_CYCLES must be a non-negative integer")
    return value or None


def prompt_token_warnings(review: Mapping[str, str], followup: Mapping[str, str]) -> List[str]:
    """One warning per prompt that will not name the PR it is reviewing.

    Reachable only through an operator override, and worth a line because the
    resulting reviews look like a model ignoring instructions rather than like
    a configuration mistake.
    """
    out = []
    for label, table in (("review", review), ("followup", followup)):
        for mode in sorted(table):
            if "{{PR}}" not in table[mode]:
                out.append(
                    f"WARN: the {mode} {label} prompt has no {{{{PR}}}} token; "
                    "reviews won't name the specific PR."
                )
    return out


def _required(env: Mapping[str, str], name: str) -> str:
    """A var entrypoint.sh must export before it execs us.

    A bare KeyError here would surface as a traceback, and under
    `--restart unless-stopped` that is a silent crash loop rather than a
    startup error somebody can read.
    """
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"{name} is not set; entrypoint.sh must export it")
    return value


# Four rounds: the whole plan, the first revision, then two blocking-only
# passes. With the ladder in place the last two should mostly post nothing,
# so the cap is a backstop rather than the thing that ends a review.
DEFAULT_PLAN_MAX_ROUNDS = 4

# How long a session may sit before its pair starts a fresh one. Measured on
# Ollama Cloud: the prompt cache was gone for 3% of resumes inside half an hour,
# about half between one and one and a half, and 95% past two hours.
#
# Never under dsh. A fresh session costs fewer tokens than such a resume and far
# more model time, 2.5 minutes a pass against 0.9, and Ollama's session and
# weekly limits count time (docs/research/token-efficiency.md).
DEFAULT_SESSION_MAX_IDLE_SECONDS = 7200
DEFAULT_SESSION_MAX_IDLE_SECONDS_DSH = 0


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    # int() in a try rather than a str.isdigit() gate, for the reason
    # parse_max_cycles spells out: isdigit() is True for characters int()
    # refuses, so the gate turns a typo into a traceback.
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a non-negative integer")
    if value < 0:
        raise ConfigError(f"{name} must be a non-negative integer")
    return value


def partition_settling(snapshots, settle_seconds: int, now: float):
    """Split candidates into (ready, settling).

    A PR whose newest change is younger than the setting is left for the next
    poll, so a burst of pushes costs one review instead of one per push.
    Nothing about it is recorded, which is what makes the next poll reconsider
    it from scratch.
    """
    ready, settling = [], []
    for snap in snapshots:
        if signals_mod.is_settling(snap.updated_at, settle_seconds, now):
            settling.append(snap)
        else:
            ready.append(snap)
    return ready, settling


def check_litellm(env: Mapping[str, str]) -> None:
    """Are the LiteLLM translator and the Workers AI normalizer still up?

    Called each cycle so a dead one is a loud, fatal error rather than every
    review pass failing on connection refused. No-op for every other provider.

    Both are our own children after the exec, so a dead one is a zombie that
    os.kill would still find, with or without an init above us. Reap first,
    non-blockingly, or the check never fires.

    Reaping only these two pids, never waitpid(-1): a wildcard reap would also
    collect a review pass's own claude, stealing the exit status its Popen is
    waiting for. Phase A runs one pass at a time so the window is narrow; Phase B
    runs them concurrently and the window is always open.
    """
    for var in ("SHIM_PID", "LITELLM_PID"):
        raw = env.get(var, "")
        if not raw:
            continue
        try:
            os.waitpid(int(raw), os.WNOHANG)
        except (OSError, ValueError):
            pass

    for var, label, short, logfile, lines in (
        ("SHIM_PID", "Workers AI normalizer", "normalizer", "shim.log", 20),
        ("LITELLM_PID", "LiteLLM translator", "translator", "litellm.log", 40),
    ):
        raw = env.get(var, "")
        if not raw:
            continue
        try:
            os.kill(int(raw), 0)
        except (OSError, ValueError):
            # ValueError is junk in the var. The shell's `kill -0 "$SHIM_PID"`
            # rejects that too and dies, so a garbled pid is a dead translator
            # here as well rather than a silently skipped check.
            path = os.path.join(env.get("HOME", ""), logfile)
            log(f"--- last {lines} lines of the {short} log ---")
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    for line in fh.read().splitlines()[-lines:]:
                        log(line)
            except OSError:
                pass
            die(f"the {label} died (log above). Restarting the container will bring it back.")


class Supervisor:
    """Local mode's runner: the shape of a cycle, over the decision core.

    What to review, at which round, and what a cut owes are decisions.Decider's,
    over a state.StateStore. This class runs a group's passes in a worker pool,
    walks a cycle's groups in order, and hands every outcome to the Decider. The
    attributes and methods that used to hold that logic here delegate to it, so
    the state reads the same from outside as it always has.

    The state is in memory unless `state` is a store that writes it out, which
    main passes when the operator mounted a directory for it. The hosted control plane builds its
    own Decider over its own store; it does not build a Supervisor.
    """

    def __init__(
        self,
        personas: Dict[str, List[str]],
        persona_prompts: Dict[Tuple[str, str], str],
        review_prompts: Dict[str, str],
        followup_prompts: Dict[str, str],
        model: str,
        mcp_args: List[str],
        cwd: str,
        max_passes_per_session: int,
        max_concurrent: int = 0,
        persona_phases: Optional[Dict[Tuple[str, str], int]] = None,
        plan_max_rounds: int = 0,
        agent: str = "claude",
        own_comments: Optional[Callable[[int, str], Optional["gh.OwnComments"]]] = None,
        post_no_findings: Optional[Callable[[int, str, bool, str], bool]] = None,
        session_max_idle: int = 0,
        clock: Callable[[], float] = time.time,
        state: Optional[StateStore] = None,
        effort: str = "",
    ):
        self.agent = agent
        self.effort = effort
        # The supervisor's one comment. Both or neither: with either missing,
        # a clean round posts nothing, which is how the unit tests that do not
        # concern it stay off GitHub.
        self.own_comments = own_comments
        self.post_no_findings = post_no_findings
        self.review_prompts = review_prompts
        self.followup_prompts = followup_prompts
        self.model = model
        self.mcp_args = mcp_args
        self.cwd = cwd
        self.max_concurrent = max_concurrent
        self.state = MemoryStateStore() if state is None else state
        self.decider = Decider(
            state=self.state,
            personas=personas,
            persona_prompts=persona_prompts,
            persona_phases=dict(persona_phases or {}),
            max_passes_per_session=max_passes_per_session,
            plan_max_rounds=plan_max_rounds,
            session_max_idle=session_max_idle,
            clock=clock,
        )

    # Configuration the Decider holds.

    @property
    def personas(self) -> Dict[str, List[str]]:
        return self.decider.personas

    @property
    def persona_prompts(self) -> Dict[Tuple[str, str], str]:
        return self.decider.persona_prompts

    # State the store holds.

    @property
    def sessions(self):
        return self.state.sessions

    @property
    def passes_done(self):
        return self.state.passes_done

    @property
    def rounds(self):
        return self.state.rounds

    @property
    def reviewed(self):
        return self.state.reviewed

    @property
    def held(self):
        return self.state.held

    def note_signal(
        self,
        pr: int,
        signal: Optional["signals_mod.Signal"],
        same_diff: Optional[Callable[[str, str], bool]] = None,
    ) -> Optional[str]:
        return self.decider.note_signal(pr, signal, same_diff)

    def defer_failed_lookup(self, pr: int) -> Tuple[bool, Optional[str]]:
        return self.decider.defer_failed_lookup(pr)

    def lookup_worked(self, pr: int) -> None:
        self.decider.lookup_worked(pr)

    def carry_unchanged_diff(
        self,
        pr: int,
        signal: Optional["signals_mod.Signal"],
        same_diff: Callable[[str, str], bool],
    ) -> Optional[str]:
        return self.decider.carry_unchanged_diff(pr, signal, same_diff)

    @property
    def owed(self) -> Set[Pair]:
        return self.state.owed

    @owed.setter
    def owed(self, value: Set[Pair]) -> None:
        self.state.owed = value

    @property
    def cut_group(self) -> Optional[Tuple[int, str]]:
        return self.state.cut_group

    def build_groups(self, candidates: Sequence[Tuple[int, str]]) -> List[Group]:
        return self.decider.build_groups(candidates)

    def workers_for(self, group: Group, to_run: Sequence[Pair]) -> int:
        """Effective concurrency for this group: the cap, or how many pairs run."""
        if self.max_concurrent > 0:
            return max(1, min(self.max_concurrent, len(to_run)))
        return max(1, len(to_run))

    def run_group(
        self, group: Group, to_run: Sequence[Pair],
        on_done: Optional[Callable[[Pair, "passes.PassResult"], None]] = None,
    ) -> Dict[Pair, "passes.PassResult"]:
        """Run to_run in phases, each phase concurrent, and wait for all of them.

        Still one group: one result dict, one cut, one debt, and the limit and
        failure evaluation happens once in run_cycle after every phase. A
        phase is a barrier the whole PR waits on, so phase 2 sees what phase 1
        posted. Nothing is killed. A limit reported by one persona leaves its
        in-flight siblings running, because a killed pass may have posted some
        findings and not others, and its session-id recovery is unreliable.

        A limit in phase 1 keeps phase 2 from starting: the provider has just
        refused this PR's siblings, and the rebuttal pass exists to read
        findings that were never posted. The unstarted pairs have no result,
        which is the state a pool refusal leaves a pair in, and run_cycle owes
        them the same way.

        `on_done` is called on this thread as each pass ends, ahead of its
        slower siblings.
        """
        results: Dict[Pair, passes.PassResult] = {}
        if not to_run:
            return results

        for phase in sorted({self.phase_of(p) for p in to_run}):
            batch = [p for p in to_run if self.phase_of(p) == phase]
            if results and any(r.limited for r in results.values()):
                log(f"phase {phase} of PR #{group.pr} [{group.mode}] not started: an "
                    "earlier phase hit a limit; leaving it for the next cycle.")
                break
            if not self._run_phase(group, batch, results, on_done):
                break
        return results

    def _run_phase(
        self, group: Group, batch: Sequence[Pair], results: Dict[Pair, "passes.PassResult"],
        on_done: Optional[Callable[[Pair, "passes.PassResult"], None]] = None,
    ) -> bool:
        """One phase under its own pool. False when the pool refused a pass.

        A refusal stops every later phase too: the next submit would hit the
        same wall, and a pass that did not run is owed, not failed.
        """
        submitted_all = True
        with ThreadPoolExecutor(max_workers=self.workers_for(group, batch)) as pool:
            futures: Dict[Future, Pair] = {}
            for pair in batch:
                try:
                    futures[pool.submit(self._dispatch, pair)] = pair
                except RuntimeError as exc:
                    # A container out of threads raises this on the submitting
                    # thread, so neither _run_one's OSError guard nor
                    # _dispatch's catch-all is anywhere near it. Letting it out
                    # would discard the results the pool already holds, and
                    # those passes have posted their comments. Stop submitting
                    # instead: the caller sees a pair with no result and owes it
                    # to the next cycle. The rest of the batch goes unsubmitted
                    # because the next submit would hit the same wall.
                    log(f"WARN: could not start a worker for {pair} ({exc}); "
                        "leaving it and the rest of its group for the next cycle.")
                    submitted_all = False
                    break
            for future in as_completed(futures):
                pair = futures[future]
                results[pair] = future.result()
                if on_done is not None:
                    on_done(pair, results[pair])
        return submitted_all

    def _dispatch(self, pair: Pair) -> "passes.PassResult":
        """One pass, chosen prompt and all, on a worker thread.

        Every log line from here goes through common.log's lock, so the
        interleaving is between lines and never inside one. Ordering across
        personas is not deterministic; ordering within a persona is.
        """
        session_id = self.sessions.get(pair)
        if session_id:
            log(f"Reviewing PR #{pair.pr} [{pair.mode}/{pair.persona}] "
                f"(resuming session {session_id})...")
            template = self.followup_prompts[pair.mode]
        else:
            log(f"Reviewing PR #{pair.pr} [{pair.mode}/{pair.persona}] (new session)...")
            template = self.review_prompts[pair.mode]

        try:
            return self._run_one(pair, prompts_mod.render(template, pair.pr), session_id)
        except Exception as exc:  # noqa: BLE001
            # A raise here is this supervisor's bug, not the provider's, so it
            # must not be classified as a limit and must not take the group with
            # it. Reported as an ordinary non-limit failure.
            log(f"WARN: pass raised {exc!r}", pair=pair)
            return passes.PassResult(rc=1, session_id=session_id, limited=False, limit_line="")

    def _run_one(self, pair: Pair, prompt: str, session_id: Optional[str]):
        try:
            if self.agent == "dsh":
                return dsh_pass.run_pass(
                    pair=pair,
                    prompt=prompt,
                    session_id=session_id,
                    persona_prompt=self.system_prompt_for(pair),
                    model=self.model,
                    effort=self.effort,
                    mcp_args=self.mcp_args,
                    cwd=self.cwd,
                )
            # Claude Code and Codex both keep the system text a session began
            # with, so a round line sent with the persona would say round 1 for
            # good. It goes last in the prompt, an operator's included. That
            # also leaves the start of every request the same from round to
            # round, which is what the provider's prompt cache matches on.
            run_pass = codex_pass.run_pass if self.agent == "codex" else passes.run_pass
            return run_pass(
                pair=pair,
                prompt=f"{prompt} {self.decider.round_line_for(pair)}",
                session_id=session_id,
                persona_prompt=self.decider.persona_prompt_for(pair),
                model=self.model,
                effort=self.effort,
                mcp_args=self.mcp_args,
                cwd=self.cwd,
            )
        except OSError as exc:
            # A pass that never gets off the ground is an ordinary failed pass.
            # EAGAIN against --pids-limit, ENOMEM against --memory, a claude
            # that is not on PATH: the shell read PIPESTATUS[0] and saw a
            # non-zero rc for all three. Letting the exception out instead exits
            # PID 1, and since the session map lives only in memory the restart
            # makes every pair re-post findings it already posted.
            log(f"WARN: could not run {self.agent}: {exc}", pair=pair)
            return passes.PassResult(rc=1, session_id=session_id, limited=False, limit_line="")

    # Decisions, delegated to the Decider.

    def phase_of(self, pair: Pair) -> int:
        return self.decider.phase_of(pair)

    def round_for(self, pair: Pair) -> int:
        return self.decider.round_for(pair)

    def system_prompt_for(self, pair: Pair) -> str:
        return self.decider.system_prompt_for(pair)

    def pairs_to_run(
        self, group: Group, signal: Optional["signals_mod.Signal"] = None
    ) -> List[Pair]:
        return self.decider.pairs_to_run(group, signal)

    def _gate_holds(self, pair: Pair, signal: Optional["signals_mod.Signal"]) -> bool:
        return self.decider.gate_holds(pair, signal)

    def _capped(self, pair: Pair) -> bool:
        return self.decider.capped(pair)

    def finished(self, group: Group) -> bool:
        return self.decider.finished(group)

    def debt_for(
        self, group: Group, signal: Optional["signals_mod.Signal"] = None
    ) -> List[Pair]:
        return self.decider.debt_for(group, signal)

    def order_groups(self, groups: List[Group]) -> List[Group]:
        return self.decider.order_groups(groups)

    def run_cycle(
        self,
        groups: List[Group],
        signals_by_pr: Optional[Dict[int, "signals_mod.Signal"]] = None,
    ) -> str:
        """Walk the groups. Returns why the cycle stopped early, or CYCLE_OK.

        Truthy exactly when the next poll should wait the backoff rather than
        the ordinary interval.

        `signals_by_pr` is this cycle's fingerprints, keyed by PR number. A PR
        missing from it -- and an empty map, which is what the gate switched off
        looks like -- is reviewed unconditionally.
        """
        signals_by_pr = signals_by_pr or {}
        if not groups:
            # An empty list keeps what is owed rather than clearing it:
            # enumeration failures degrade to an empty candidate list, and that
            # must not silently cancel the debt.
            return False

        ordered = self.order_groups(groups)
        owed_now = [p for g in ordered for p in self.pairs_to_run(g) if p in self.owed]
        if owed_now:
            log("Resuming with " + " ".join(str(p) for p in owed_now) + ".")

        consecutive_failures = 0
        cut_index: Optional[int] = None
        cut_owes: Set[Pair] = set()
        outcome = CYCLE_OK

        for index, group in enumerate(ordered):
            signal = signals_by_pr.get(group.pr)
            to_run = self.pairs_to_run(group, signal)
            if not to_run:
                # Nothing to review here. This is a cost and noise guard, not a
                # correctness one: run_group already short-circuits an empty
                # pair list, and the cut accounting below is rebuilt per group.
                # Skipping keeps a per-cycle log line out of the log for a PR
                # nobody touched and does not build a pool for no work.
                continue
            if signal is not None:
                # From the pairs actually running, not from the whole group:
                # a mixed group (one persona rotated by MAX_PASSES_PER_SESSION,
                # another gated) would otherwise log a head change against a
                # fingerprint belonging to a pair that is not running, sending
                # an operator after a push that never happened.
                prior = next(
                    (self.reviewed[p] for p in to_run if p in self.reviewed), None
                )
                reason = signals_mod.change_reason(prior, signal) or "no session"
                if prior is None and any(p in self.state.recalled for p in to_run):
                    reason = "first review since the restart"
                log(f"PR #{group.pr} [{group.mode}]: {reason}.")
            for pair in to_run:
                self.decider.rotate_if_idle(pair)
            before = self._before_round(group, to_run)

            def record(pair: Pair, result, signal=signal) -> None:
                # Now rather than at the barrier, so a container killed while
                # the slowest persona runs has kept what the others finished.
                # Nothing in the group reads another pair's records.
                if result.rc == 0:
                    self._record_success(pair, result, signal)

            results = self.run_group(group, to_run, on_done=record)

            any_success = False
            group_failures = 0
            limited_here = set()
            # Pairs that succeeded on a model Codex substituted. Their comments
            # are posted, so they are successes, but nothing more should run on
            # that model this cycle.
            switched_here = set()
            # A pair the pool could not accept. It did not run, so it is neither
            # a success nor a failure, and its session stands.
            unstarted = [p for p in to_run if p not in results]

            for pair in to_run:
                result = results.get(pair)
                if result is None:
                    continue
                if result.rc == 0:
                    any_success = True
                    if result.switched:
                        switched_here.add(pair)
                elif result.limited:
                    limited_here.add(pair)
                    self._record_limit(pair, result)
                else:
                    group_failures += 1
                    self._record_failure(pair)

            if before is not None and all(
                results.get(p) is not None and results[p].rc == 0 for p in to_run
            ):
                self._report_clean(group, before)

            # Evaluated at the barrier rather than per pass. A success anywhere
            # in the group resets it: the provider is alive.
            if any_success:
                consecutive_failures = 0
            else:
                consecutive_failures += group_failures

            # Everything in the group that did not run and is still owed one:
            # the pairs the pool refused, and the siblings a narrowed group left
            # out that the gate has something for. A pair that ran and failed is
            # not here -- it had its turn, and its session was dropped, so the
            # next cycle to reach the group starts it fresh. A pair the gate
            # excused is not here either: it had nothing to review, and owing it
            # spends a resumed session on an unchanged PR at exactly the moment
            # the budget has run out.
            still_owed = {
                p for p in self.debt_for(group, signal) if p not in results
            }

            if limited_here or unstarted or switched_here:
                # limited_here is unioned in rather than filtered: a pair that
                # reported a limit ran, so it has a result and debt_for
                # cannot see it. The pool's refusals need no such treatment --
                # they were selected to run, so the gate does not hold them.
                if unstarted and not (limited_here or switched_here):
                    log("WARN: the worker pool refused a pass; abandoning this cycle.")
                outcome = CYCLE_LIMITED if (limited_here or switched_here) else CYCLE_OK
                cut_index, cut_owes = index, limited_here | still_owed
                break

            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                log(f"WARN: {consecutive_failures} passes in a row failed for reasons "
                    "other than a limit; the provider looks unhealthy. Abandoning this cycle.")
                outcome = CYCLE_UNHEALTHY
                cut_index, cut_owes = index, still_owed
                break

        skipped = self.decider.settle_cycle(ordered, cut_index, cut_owes, signals_by_pr)
        self.state.checkpoint()
        if cut_index is None:
            return outcome
        if skipped:
            log("Not reviewed this cycle: " + " ".join(str(p) for p in skipped) + ".")
        if self.owed:
            log("Owed next cycle: " + " ".join(str(p) for p in sorted(self.owed)) + ".")
        return outcome

    def _before_round(self, group: Group, to_run: Sequence[Pair]):
        """claudebox's own comments on the PR before a full round, or None.

        None also when the round is not full: a group narrowed to what a cut
        owed, or to the pairs the gate let through, is part of a round whose
        other personas ran on an earlier cycle and may have posted then. A
        persona at PLAN_MAX_ROUNDS has stopped for good and does not count.
        """
        if self.own_comments is None or self.post_no_findings is None:
            return None
        if set(to_run) != {p for p in group.pairs if not self._capped(p)}:
            return None
        before = self.own_comments(group.pr, group.mode)
        if before is None:
            log(f"WARN: could not read PR #{group.pr}'s comments before its "
                "review; it gets no \"No findings\" comment this round.")
        return before

    def _report_clean(self, group: Group, before) -> None:
        """Post "No findings", or "No new findings", when the round had none.

        Compared on GitHub rather than read off the passes: a persona that ran
        `gh` to post is what counts, whatever its output says. Any new comment
        stops the post except a signed reply in a thread, so a persona that
        forgot its signature or a human who spoke mid-round both stop it. The
        head is the one seen before the round, which is what the personas were
        handed.

        Once the supervisor has spoken for that head it speaks again only when
        a human has commented since, so somebody who asked gets an answer and a
        repeat round nobody prompted adds nothing. "No new findings" is the
        wording whenever something was said before: a reply may stand by its
        finding, and the comment must not call that clean.
        """
        pr = group.pr
        after = self.own_comments(pr, group.mode)
        if after is None:
            log(f"WARN: could not read PR #{pr}'s comments after its review; "
                "not posting \"No findings\".")
            return
        posted = after.comment_ids - before.comment_ids
        if posted - after.reply_ids:
            return
        if before.posted_for_head and not before.human_since:
            return
        new = bool(posted) or before.posted_for_head
        if self.post_no_findings(pr, before.head_oid, new, group.mode):
            log(f"PR #{pr}: no {'new ' if new else ''}findings; "
                "posted the supervisor's comment.")
        else:
            log(f"WARN: could not post the supervisor's \"No findings\" "
                f"comment on PR #{pr}.")

    def _record_success(
        self, pair: Pair, result, signal: Optional["signals_mod.Signal"] = None
    ) -> None:
        self.decider.record_success(pair, result, signal)
        self.state.checkpoint([pair])

    def _record_limit(self, pair: Pair, result) -> None:
        self.decider.record_limit(pair, result)
        self.state.checkpoint([pair])

    def _record_failure(self, pair: Pair) -> None:
        self.decider.record_failure(pair)
        self.state.checkpoint()

def open_state(
    env: Mapping[str, str], agent: str, model: str, work_repo: str,
    prompts: Dict[Tuple[str, str], str],
) -> StateStore:
    """The store STATE_DIR asks for, or the in-memory one."""
    directory = env.get("STATE_DIR", "").strip()
    if not directory:
        if env.get("PERSIST", "").strip().lower() not in ("", "0", "false", "no"):
            # The launcher turns PERSIST into the mount and refuses a value it
            # doesn't know. A plain docker run passes the env file along and does
            # neither, so anything but off is worth the warning.
            log("WARN: PERSIST is set but no state directory is mounted; nothing will "
                "survive this container. Start it with claudebox.sh, or mount a directory "
                "and set STATE_DIR.")
        return MemoryStateStore()
    if not os.path.isdir(directory):
        raise ConfigError(
            f"STATE_DIR is {directory}, which is not a directory in the container. "
            "With PERSIST=1 in the env file, claudebox.sh mounts one and sets it.")
    try:
        # A CLI that can't read an older release's sessions would fail every
        # pass, so its version is part of what has to match.
        version = subprocess.run([agent, "--version"], capture_output=True, text=True,
                                 check=False, timeout=60).stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"could not ask {agent} for its version: {exc}")
    store = FileStateStore(
        directory,
        identity={
            "repository": env.get("GITHUB_REPOSITORY", ""), "agent": agent,
            "agent_version": version, "model": model, "working_directory": work_repo,
        },
        prompts=prompts,
        files=SessionFiles(agent, SessionFiles.root_for(agent, env),
                           os.path.join(directory, SESSIONS_NAME)),
        # Both send a session's first system text on every resume.
        keeps_prompt=agent in ("claude", "codex"),
    )
    return store if store.open() else MemoryStateStore()


def preflight(env: Mapping[str, str]) -> Tuple[str, Dict[str, List[personas_mod.Persona]]]:
    """The PR selector and both modes' persona sets.

    Personas are resolved for EVERY mode, even one no PR currently uses, so a
    broken definition fails at boot rather than the first time somebody adds a
    label to a PR.

    entrypoint.sh runs this on its own through --check, ahead of gh/git auth,
    the working clone and the translator's blocking startup. A typo'd PERSONAS
    would otherwise cost a network clone and 120s of LiteLLM on every restart
    under `--restart unless-stopped` before the operator got to read the error.
    Which means it may read only what the environment already holds at that
    point: nothing entrypoint.sh exports on its way to the exec.
    """
    parse_agent(env)
    parse_effort(env)
    selector = gh.resolve_pr_selection(env)
    persona_dir = env.get("PERSONA_DIR") or "/opt/claudebox/personas"
    resolved = {
        mode: personas_mod.resolve(mode, persona_dir, env)
        for mode in personas_mod.REVIEW_MODES
    }
    if parse_agent(env) == "dsh":
        # dsh renders the persona as a template, so text it would refuse costs
        # a startup error here rather than a failed pass per pair per cycle.
        for mode, ps in resolved.items():
            for p in ps:
                problem = dsh_pass.template_problem(p.prompt)
                if problem:
                    raise ConfigError(
                        f"{mode} persona {p.id} cannot run under AGENT=dsh: {problem}.")
    # Validated here as well as in main, because --check returns before main's
    # config block and a typo should cost a startup error rather than a clone
    # and a translator. Reads only the environment, which is what --check is
    # allowed to touch.
    _positive_int(env, "SETTLE_SECONDS", 30)
    _positive_int(env, "PLAN_MAX_ROUNDS", DEFAULT_PLAN_MAX_ROUNDS)
    _positive_int(env, "SESSION_MAX_IDLE_SECONDS", DEFAULT_SESSION_MAX_IDLE_SECONDS)
    return selector, resolved


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Line buffering keeps `docker logs -f` live. Guarded because a redirected
    # stdout (a test capturing the log) is not a real stream and has no
    # reconfigure.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    args = list(sys.argv[1:] if argv is None else argv)
    check_only = "--check" in args
    check_provider = "--provider" in args
    unknown = [a for a in args if a not in ("--check", "--provider")]
    if unknown:
        die(f"unknown argument: {unknown[0]} (the flags are --check and --provider)")
    if check_provider and not check_only:
        die("--provider only means something alongside --check")
    env = os.environ

    try:
        selector, resolved = preflight(env)
        if check_provider and parse_agent(env) == "claude":
            # Opt-in rather than part of --check itself: entrypoint.sh asks for
            # it, ahead of the provider case block that used to do this, and a
            # caller with no provider in its environment (the hosted control
            # plane, a unit test) can still check the selector and personas.
            providers.validate(env)
        elif check_provider and parse_agent(env) == "dsh":
            dsh_pass.check_env(env)
        if check_only:
            return 0
        agent = parse_agent(env)
        log(f"Review agent: {agent}")
        for mode in personas_mod.REVIEW_MODES:
            log(f"{mode} personas: " + " ".join(p.id for p in resolved[mode]))

        max_concurrent = parse_max_concurrent(env)
        persona_ids = {m: [p.id for p in ps] for m, ps in resolved.items()}
        worktree_modes = shared_worktree_modes(persona_ids, max_concurrent)
        if worktree_modes:
            log("Shared-worktree constraint active for: " + " ".join(sorted(worktree_modes)))

        built = prompts_mod.build(env, shared_worktree_modes=worktree_modes)
        for warning in prompt_token_warnings(built.review, built.followup):
            log(warning)
        max_cycles = parse_max_cycles(env)
        interval = _positive_int(env, "REVIEW_INTERVAL_SECONDS", 60)
        settle = _positive_int(env, "SETTLE_SECONDS", 30)
        gate_on = signals_mod.enabled(env)
        backoff = _positive_int(env, "LIMIT_BACKOFF_SECONDS", 1800)
        max_passes = _positive_int(env, "MAX_PASSES_PER_SESSION", 0)
        plan_max_rounds = _positive_int(env, "PLAN_MAX_ROUNDS", DEFAULT_PLAN_MAX_ROUNDS)
        session_max_idle = _positive_int(
            env, "SESSION_MAX_IDLE_SECONDS",
            DEFAULT_SESSION_MAX_IDLE_SECONDS_DSH if agent == "dsh"
            else DEFAULT_SESSION_MAX_IDLE_SECONDS)
        review_model = _required(env, "REVIEW_MODEL")
        work_repo = _required(env, "WORK_REPO")
        notice = repo_config.local_mode_notice(work_repo)
        if notice:
            log(notice)
        prompts = {(m, p.id): p.prompt for m, ps in resolved.items() for p in ps}
        state = open_state(env, agent, review_model, work_repo, prompts)

        # A clone this container has run before comes back LOCKED: the process
        # that locked it recorded the modes in memory and took them with it,
        # and entrypoint.sh restores $WORK_REPO/.git alone. Without this, the
        # lock below records the still-read-only .git/refs modes as the
        # originals and every unlock restores them faithfully, so the fetch
        # window opens with refs unwritable for the life of the container and
        # the working clone silently stops advancing.
        #
        # Unconditional, not gated on enforce_lock: a run with concurrency off
        # inherits the same locked clone and its fetch fails the same way, and
        # it has no lock of its own to repair it. A no-op on a clone nobody
        # locked, and on a WORK_REPO with no .git at all -- the refusal for
        # that case belongs to lock_git_dir, below.
        try:
            unlock_git_dir(work_repo)
        except OSError as exc:
            # chmod can fail on its own -- a clone owned by another uid, a
            # read-only mount. Without this the traceback exits PID 1 in place
            # of the ERROR: line every other startup failure produces, and
            # under --restart unless-stopped that reads as a silent crash loop.
            raise ConfigError(
                f"cannot repair the working clone's .git permissions: {exc}"
            )

        # The enforcement half of the shared-worktree constraint the stanza
        # states. Tied to the same set, so a run whose personas do not overlap
        # gets neither the instruction nor the read-only clone. Inside the try
        # because a clone it cannot lock is a startup failure like any other.
        enforce_lock = bool(worktree_modes)
        if enforce_lock:
            lock_git_dir(work_repo)
            log("The working clone's .git is read-only except during the "
                "cycle's own fetch (shared-worktree enforcement).")

        # The kindex snapshot, taken before the first pass so no persona ever
        # sees a server with nothing behind it. KINDEX_ENABLED is set only by
        # entrypoint.sh, and only once it has written the server into mcp.json.
        # A first snapshot that fails is a startup failure: the stanza already
        # promised the tools. The usual cause is a host kindex newer than the
        # image's, which a rebuild fixes.
        snapshotter = None
        if env.get("KINDEX_ENABLED") == "1":
            snapshotter = graph_snapshot.Snapshotter(
                src=_required(env, "KINDEX_SRC"),
                dst=_required(env, "KINDEX_DATA_DIR"),
                python=env.get("KINDEX_PYTHON") or "/opt/kindex/bin/python",
            )
            try:
                snapshotter.refresh()
            except graph_snapshot.SnapshotError as exc:
                raise ConfigError(
                    f"kindex snapshot failed: {exc}. If the host's kindex is newer "
                    "than the image's, rebuild with `claudebox.sh build`, which pins "
                    "the image to the host's version; or run with --no-kindex."
                )
            log("kindex: read-only snapshot of the host store ready; "
                f"{len(kindex_tools.READ_TOOLS)} read tools allowed.")

        mcp_args: List[str] = []
        if agent == "codex":
            use_kindex = env.get("KINDEX_ENABLED") == "1"
            use_linear = env.get("LINEAR_ENABLED") == "1"
            if use_kindex or use_linear:
                mcp_args = codex_mcp.build_args(
                    _required(env, "CODEX_MCP_DIR"), use_kindex, use_linear,
                    env.get("KINDEX_MCP_BIN") or "/opt/kindex/bin/kin-mcp")
    except ConfigError as exc:
        die(str(exc))

    if agent == "dsh":
        # The entrypoint writes this file only when Linear or kindex is on.
        dsh_mcp = env.get("DSH_MCP_PATCH", "")
        if dsh_mcp and os.path.isfile(dsh_mcp):
            mcp_args = ["--patch", dsh_mcp]
    elif agent == "claude":
        mcp_args = ["--strict-mcp-config"]
        mcp_config = env.get("MCP_CONFIG_FILE", "")
        if mcp_config and os.path.isfile(mcp_config):
            mcp_args += ["--mcp-config", mcp_config]

    supervisor = Supervisor(
        personas=persona_ids,
        persona_prompts=prompts,
        review_prompts=built.review,
        followup_prompts=built.followup,
        model=review_model,
        mcp_args=mcp_args,
        cwd=work_repo,
        max_passes_per_session=max_passes,
        max_concurrent=max_concurrent,
        persona_phases={(m, p.id): p.phase for m, ps in resolved.items() for p in ps},
        plan_max_rounds=plan_max_rounds,
        agent=agent,
        effort=parse_effort(env),
        # subprocess.run is looked up per call, not bound here, so a test
        # that stubs it reaches these too.
        own_comments=lambda n, mode: gh.own_comments(n, env, mode, run=subprocess.run),
        post_no_findings=lambda n, head, new, mode: gh.post_no_findings(
            n, head, env, new, mode, run=subprocess.run),
        session_max_idle=session_max_idle,
        state=state,
    )
    tracker = signals_mod.Tracker()

    # The "new" selector's cutoff: captured once here, at supervisor start, and
    # held fixed so the window does not slide forward each cycle. It resets to
    # now on a container restart, unless the store that survives one kept it
    # with the rest. Used by "new", and by "assignee" or "author"
    # when PR_NEW narrows it.
    started_at = state.started_at if isinstance(state, FileStateStore) else time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if gh.wants_new(selector, env):
        log(f"Selecting PRs created after {started_at}.")
    excluded = gh.excluded_prs(env)
    if excluded:
        log("Excluding PRs: " + " ".join(str(n) for n in sorted(excluded)))
    if gh.skips_drafts(env):
        log("Skipping draft PRs until they are marked ready for review.")

    cycles = 0
    while True:
        check_litellm(env)

        # Between cycles, before the fetch: groups are strictly serialized, so
        # no pass has the snapshot open. A refresh that fails keeps the last
        # good one, the same degrade-and-continue the fetch below gets.
        if snapshotter is not None:
            try:
                if snapshotter.refresh():
                    log("kindex: refreshed the snapshot from the host store.")
            except graph_snapshot.SnapshotError as exc:
                log(f"WARN: kindex snapshot refresh failed ({exc}); keeping the previous one.")

        log("Fetching latest refs...")
        try:
            # FETCH_HEAD lands directly in .git, so the lock stops our own fetch
            # as surely as it stops a persona's. Lifted only here, and only for
            # as long as the fetch runs.
            with unlocked_git_dir(supervisor.cwd, enforce_lock):
                fetched = subprocess.run(
                    ["git", "fetch", "--all", "--prune", "--quiet"],
                    cwd=supervisor.cwd, capture_output=True, text=True, check=False,
                )
            if fetched.returncode != 0:
                log("WARN: git fetch failed; continuing")
        except OSError as exc:
            # The shell wrote `git fetch ... || log WARN`, which covers a git
            # that cannot be spawned as well as one that exits non-zero. A stale
            # working clone still reviews; a dead supervisor reviews nothing.
            log(f"WARN: git fetch could not run ({exc}); continuing")

        try:
            snapshots = gh.enumerate_candidate_prs(selector, env, since=started_at)
        except ConfigError as exc:
            die(str(exc))

        if not snapshots:
            log(f"No candidate PRs for selector '{selector}'.")
        else:
            log(f"Candidate PRs ({selector}): "
                + " ".join(f"{s.number}:{s.mode}" for s in snapshots))

        state.note_candidates(s.number for s in snapshots)
        signals_by_pr = {}
        if gate_on:
            now = time.time()
            snapshots, settling = partition_settling(snapshots, settle, now)
            if settling:
                def _left(snap):
                    age = signals_mod.age_seconds(snap.updated_at, now)
                    return settle if age is None else max(0, round(settle - age))
                log("Settling, left for the next poll: "
                    + " ".join(f"#{s.number} ({_left(s)}s)" for s in settling) + ".")
            deferred = set()
            for snap in snapshots:
                sig = tracker.signal_for(
                    snap, lambda s: gh.pr_signal(s, env))
                if sig is None:
                    # Tracker only remembers a real lookup's outcome, so a
                    # repeated failure against the same updatedAt lands here
                    # every poll. Synthesizing the degraded fingerprint from
                    # the snapshot in hand gives the same answer each time
                    # without Tracker needing to know it exists -- that's what
                    # turns "fail open" into "fail open once per change"
                    # instead of "fail open forever".
                    sig = signals_mod.degraded(snap)
                    if sig is not None:
                        # A failed lookup is not a change to the PR, and it
                        # can't answer the restart hold, so look again first.
                        # A PR with no updatedAt still fails open on every poll.
                        leave, line = supervisor.defer_failed_lookup(snap.number)
                        if line:
                            log(line)
                        if leave:
                            tracker.forget(snap.number)
                            deferred.add(snap.number)
                            continue
                        log(f"WARN: could not read PR #{snap.number}'s "
                            "comment activity; gating it on updatedAt until "
                            "the lookup recovers.")
                    else:
                        # No updatedAt to key a degraded fingerprint on, so
                        # this really does fail open on every poll -- the
                        # wording below is true here and nowhere else.
                        log(f"WARN: could not read PR #{snap.number}'s "
                            "comment activity; reviewing it rather than "
                            "skipping it.")
                else:
                    supervisor.lookup_worked(snap.number)
                if sig is not None:
                    signals_by_pr[snap.number] = sig

                def _same_diff(old, new, base=snap.base_ref):
                    return diffs.same_change(work_repo, base, old, new,
                                               run=subprocess.run)
                for line in (
                    supervisor.carry_unchanged_diff(snap.number, sig, _same_diff),
                    supervisor.note_signal(snap.number, sig, _same_diff),
                ):
                    if line:
                        log(line)
            # Out of the cycle altogether, like a settling PR. Left in, a PR
            # with no session would run.
            snapshots = [s for s in snapshots if s.number not in deferred]

        groups = supervisor.build_groups([(s.number, s.mode) for s in snapshots])
        skipped = [
            g for g in groups
            if not supervisor.pairs_to_run(g, signals_by_pr.get(g.pr))
        ]
        # A finished plan is not "unchanged": a push will not wake it.
        finished = [g for g in skipped if supervisor.finished(g)]
        unchanged = [g for g in skipped if not supervisor.finished(g)]
        if finished:
            log("Finished reviewing (PLAN_MAX_ROUNDS reached): "
                + " ".join(f"#{g.pr}" for g in finished) + ".")
        if unchanged:
            log("Unchanged since their last review: "
                + " ".join(f"#{g.pr}" for g in unchanged) + ".")

        outcome = supervisor.run_cycle(groups, signals_by_pr)

        cycles += 1
        if max_cycles is not None and cycles >= max_cycles:
            log(f"Reached MAX_CYCLES={max_cycles}; exiting.")
            return 0

        if outcome:
            # Three strikes gets the same wait as a limit. The provider looks
            # dead, _record_failure dropped every session it touched, so each
            # retry is a fresh full review rather than a resume -- and the
            # change gate cannot reach a pair with no session. At the poll
            # interval that is the most expensive thing this loop can do while
            # achieving nothing.
            reason = ("a usage limit" if outcome == CYCLE_LIMITED
                      else "abandoning a cycle to repeated failures")
            log(f"Backing off {backoff}s after {reason}...")
            time.sleep(backoff)
        else:
            log(f"Polling again in {interval}s...")
            time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
