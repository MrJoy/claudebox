# Restart Hold and "No findings" Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A restarted container leaves alone a PR nothing has happened on since claudebox's last comment, and the supervisor posts "No findings" when a PR's personas all come up clean.

**Architecture:** The fingerprint `signals.Signal` gains three fields excluded from equality that describe claudebox's own comments; `gh` fills them from the lookup it already makes. The decision core holds a PR at first sight when those fields say claudebox already covered the current head, and lifts the hold when the fingerprint moves. `Supervisor.run_cycle` brackets each fully run group with two own-comment lookups and posts when nothing new appeared.

**Tech Stack:** Python 3.11 standard library, `gh` CLI, unittest, bash stub suites.

**Spec:** `docs/superpowers/specs/2026-12-14-restart-hold-and-no-findings-design.md`

## Global Constraints

- Standard library only; nothing under `reviewer/` adds a pip dependency.
- Supervisor comment body, exactly: `No findings at {head_oid[:7]}.\n\n-claudebox (Supervisor)`
- The hold applies only with the change gate on (`signals.enabled(env)`), and only on a PR's first sighting by the process.
- A failed or ambiguous lookup never holds and never posts. A wrong guess costs a review and never skips one.
- `Signal` equality (and so the change gate) must not change: the new fields are `compare=False`.
- Run `./test-python.sh`, `./test-personas.sh`, `./test-providers.sh` before each commit that touches `reviewer/` or a stub.

## Review Focus

1. A human reply stamped the same second as claudebox's newest comment: treated as newer, so the PR is reviewed (Task 1).
2. claudebox's own comment arriving between polls: `Signal`s that differ only in own-comment fields compare equal, so the gate is not re-triggered (Task 1).
3. claudebox's newest commit-bearing comment is a thread reply anchored on an older commit: head differs, so the PR is reviewed (Task 2).
4. A group cut by a limit, a failure, a pool refusal, or narrowed to owed pairs: no "No findings" comment (Task 4).
5. The before- or after-lookup fails, or the post fails: no comment, one WARN, the cycle carries on (Task 4).

---

### Task 1: Own-comment fields on the fingerprint, and the hold predicate

**Files:**
- Modify: `reviewer/signals.py`
- Test: `tests/test_signals.py`

**Interfaces:**
- Produces:
  - `Signal` gains `newest_own: str = field(default="", compare=False)` (timestamp of the newest marked comment, or ""), `own_head: str = field(default="", compare=False)` (commit recorded by the newest marked comment that records one, or ""), `own_ids: FrozenSet[str] = field(default=frozenset(), compare=False)`.
  - `SUPERVISOR_SIGNATURE = "-claudebox (Supervisor)"`
  - `no_findings_body(head_oid: str) -> str`
  - `no_findings_head(body: Optional[str]) -> str`: the SHA in a supervisor "No findings" body, or "". Regex on `No findings at ([0-9a-f]{7,40})\.`, only when `is_own(body)`.
  - `newest_own(entries: Iterable[Tuple[Optional[str], Optional[str], Optional[str]]]) -> Tuple[str, str]`: entries are `(stamp, body, commit)`; returns `(newest marked stamp, commit of the newest marked entry with a non-empty commit)`.
  - `held_at_launch(sig: Optional[Signal]) -> bool`
  - `Tracker.signal_for` keeps the three fields when it rebuilds from cache.

- [ ] **Step 1: Write the failing tests** in `tests/test_signals.py`, class `LaunchHoldTest`:
  - `test_own_fields_do_not_affect_equality`: `Signal("a","code","", newest_own="t", own_head="a", own_ids=frozenset({"x"})) == Signal("a","code","")`.
  - `test_no_findings_body_round_trips`: `no_findings_head(no_findings_body("abcdef1234")) == "abcdef1"`, and `is_own(no_findings_body("abcdef1234"))`, and the body equals `"No findings at abcdef1.\n\n-claudebox (Supervisor)"`.
  - `test_no_findings_head_ignores_unsigned_text`: `no_findings_head("No findings at abcdef1.") == ""`.
  - `test_newest_own_takes_commit_from_newest_entry_that_has_one`: entries `[("t1", "x -claudebox (sage)", "c1"), ("t2", "y -claudebox (sage)", None), ("t3", "human", "c9")]` give `("t2", "c1")`.
  - `test_held_when_own_head_matches_and_no_newer_human`: `Signal(head_oid="abcdef1234", mode="code", newest_human="t1", newest_own="t2", own_head="abcdef1")` holds; the same with `own_head` the full SHA holds.
  - `test_not_held_when_human_is_same_second_or_newer`: `newest_human == newest_own` does not hold.
  - `test_not_held_without_own_comment_or_commit`: `newest_own=""` does not hold; `own_head=""` does not hold; `held_at_launch(None)` is False; a `degraded(...)` Signal does not hold.
  - `test_not_held_when_head_moved`: `own_head="1111111"`, head `"abcdef1234"` does not hold.
  - `test_tracker_cache_keeps_own_fields`: in `TrackerTest`, a second `signal_for` with the same `updatedAt` returns `newest_own`/`own_head`/`own_ids` from the first fetch.
- [ ] **Step 2: Run** `./test-python.sh tests test_signals.py` and see them fail.
- [ ] **Step 3: Implement** the interfaces above in `reviewer/signals.py`. `held_at_launch`: not None, not degraded, `newest_own` and `own_head` non-empty, `len(own_head) >= 7`, `newest_human < newest_own`, and `head_oid.startswith(own_head)`.
- [ ] **Step 4: Run** `./test-python.sh` and see everything pass.
- [ ] **Step 5: Commit** `signals: fingerprint carries claudebox's own comments, outside equality`.

### Task 2: `gh` reads own comments and posts the supervisor's

**Files:**
- Modify: `reviewer/gh.py`
- Test: `tests/test_gh.py`

**Interfaces:**
- Consumes: Task 1's `Signal` fields, `newest_own`, `no_findings_head`, `no_findings_body`.
- Produces:
  - `pr_signal(...)` fills `newest_own`, `own_head`, `own_ids`. Commits: inline comment `original_commit_id` (falling back to `commit_id`); review `commit.oid`; conversation comment `no_findings_head(body)`. Ids: `"c:" + id` for a conversation comment, `"r:" + id` for a review, `"i:" + str(id)` for an inline comment, marked ones only.
  - `OwnComments` frozen dataclass: `head_oid: str`, `ids: FrozenSet[str]`.
  - `own_comments(number: int, env, run=subprocess.run) -> Optional[OwnComments]`: the same two calls as `pr_signal` with `headRefOid` added to the `--json` list. None on any failure or a missing head. Shares a private fetch helper with `pr_signal` rather than duplicating it.
  - `post_no_findings(number: int, head_oid: str, env, run=subprocess.run) -> bool`: `gh pr comment N -R repo --body BODY`; True on rc 0, False on a non-zero rc or an `OSError`.

- [ ] **Step 1: Write the failing tests** in `PRSignalTest` and a new `OwnCommentsTest`:
  - `test_own_head_from_inline_original_commit`: one marked inline comment with `original_commit_id: "c1"`, `commit_id: "c2"` gives `own_head == "c1"` and `newest_own` its `created_at`.
  - `test_own_head_from_supervisor_comment`: a conversation comment `no_findings_body("abcdef1234")` gives `own_head == "abcdef1"`.
  - `test_thread_reply_on_old_commit_is_the_own_head`: two marked inline comments, the newer with `original_commit_id: "old"`, give `own_head == "old"`.
  - `test_own_ids_cover_marked_comments_only`: one marked and one unmarked of each kind give three ids with the `c:`/`r:`/`i:` prefixes.
  - `test_own_comments_reads_head_and_ids`: argv of the first call ends in `comments,reviews,headRefOid`; the result's `head_oid` and `ids` match.
  - `test_own_comments_none_on_failure_or_missing_head`.
  - `test_post_no_findings_argv`: argv is `["gh","pr","comment","12","-R","o/r","--body", signals.no_findings_body("abcdef1234")]`, True on rc 0, False on rc 1 and on a raised `OSError`.
- [ ] **Step 2: Run** `./test-python.sh tests test_gh.py` and see them fail.
- [ ] **Step 3: Implement** in `reviewer/gh.py`.
- [ ] **Step 4: Run** `./test-python.sh` and see everything pass.
- [ ] **Step 5: Commit** `gh: read claudebox's own comments and post the supervisor's`.

### Task 3: The restart hold in the decision core

**Files:**
- Modify: `reviewer/state.py`, `reviewer/decisions.py`, `reviewer/review_loop.py` (delegating property, `main`'s signal loop)
- Test: `tests/test_review_loop.py`

**Interfaces:**
- Consumes: `signals.held_at_launch`.
- Produces:
  - `StateStore.held -> MutableMapping[int, Signal]` and `StateStore.seen -> Set[int]`, abstract, with `MemoryStateStore` dicts and sets.
  - `Decider.note_signal(pr: int, signal: Optional[Signal]) -> Optional[str]`: on first sight, add `pr` to `seen` and set `held[pr] = signal` when `held_at_launch(signal)`, returning the log line `f"PR #{pr}: nothing new since claudebox's last comment on {signal.own_head[:7]}; holding it until a push or a reply."`. On later sights, drop `held[pr]` when `signal != held[pr]` and return `f"PR #{pr}: activity since the restart hold; reviewing it."`. Otherwise None.
  - `Decider.gate_holds`: after the cap check and the None check, `if self.state.held.get(pair.pr) == signal: return True`.
  - `Supervisor.held` property and `Supervisor.note_signal` delegating to the Decider.
  - `main`: inside `if gate_on:`, after `signals_by_pr[snap.number] = sig`, call `supervisor.note_signal` and log a non-None return.

- [ ] **Step 1: Write the failing tests** in a new `LaunchHoldTest` (signals built as in `ChangeGateTest`, `HELD = Signal("abcdef1234","code","", newest_own="t2", own_head="abcdef1")`):
  - `test_first_sight_holds_and_runs_nothing`: `note_signal(12, HELD)` returns a line containing `abcdef1`; `pairs_to_run(GROUP, HELD) == []`.
  - `test_only_first_sight_can_hold`: `note_signal(12, Signal("x","code",""))`, then `note_signal(12, HELD)` gives None and `pairs_to_run` runs both pairs.
  - `test_moved_head_lifts_the_hold`: hold at HELD, then `note_signal(12, HELD_B)` (head `"bbbbbbb"`) returns the lift line, `held` is empty, `pairs_to_run(GROUP, HELD_B)` runs both pairs.
  - `test_new_human_comment_lifts_the_hold`: same, with only `newest_human` changed.
  - `test_held_pairs_are_not_owed`: `debt_for(GROUP, HELD) == []` while held.
  - `test_main_logs_the_hold`: drive `main` one cycle (`MAX_CYCLES=1`, the pattern `CycleGateTest` uses) with `gh.pr_signal` patched to return `HELD`; no pass is attempted and the log contains `holding it until`.
  - `test_gate_off_never_holds`: the same with `REVIEW_ON_CHANGE=0`; both passes run.
- [ ] **Step 2: Run** `./test-python.sh` and see them fail.
- [ ] **Step 3: Implement** the interfaces above.
- [ ] **Step 4: Run** `./test-python.sh` and see everything pass.
- [ ] **Step 5: Commit** `decisions: hold a PR at first sight when claudebox already covered its head`.

### Task 4: "No findings" after a clean group

**Files:**
- Modify: `reviewer/review_loop.py`
- Test: `tests/test_review_loop.py`

**Interfaces:**
- Consumes: Task 2's `own_comments` and `post_no_findings`.
- Produces:
  - `Supervisor.__init__` takes `own_comments: Optional[Callable[[int], Optional[gh.OwnComments]]] = None` and `post_no_findings: Optional[Callable[[int, str], bool]] = None`. When either is None, nothing is posted (the existing tests stay as they are).
  - In `run_cycle`, for each group: when `set(to_run)` equals the group's pairs that are not `_capped`, call `own_comments(pr)` before `run_group`. After the group's results, post when the before-lookup succeeded, every pair in `to_run` has a result with rc 0, and a second `own_comments(pr)` succeeded with `after.ids <= before.ids`. Post with `before.head_oid`. Log `PR #N: no findings; posted the supervisor's comment.` or a WARN naming which step failed.
  - `main` passes `own_comments=lambda n: gh.own_comments(n, env)` and `post_no_findings=lambda n, h: gh.post_no_findings(n, h, env)`.

- [ ] **Step 1: Write the failing tests** in a new `NoFindingsTest`, with stub callables recording calls:
  - `test_posts_when_all_succeed_and_nothing_new`: results `[ok(), ok("S2")]`, lookups return the same ids; one post with the before-lookup's head.
  - `test_no_post_when_a_persona_posted`: the after-lookup has one more id; no post.
  - `test_no_post_on_limit_failure_or_refusal`: `[ok(), limited()]` and `[ok(), failed()]`; no post. The refusal case reuses `SubmitFailureTest`'s pool stub.
  - `test_no_post_when_narrowed_to_owed`: `owed = {SG}`; `own_comments` is never called.
  - `test_failed_lookup_or_post_warns_and_continues`: the before-lookup None, then the after-lookup None, then the post False; each logs a WARN and `run_cycle` returns `CYCLE_OK`.
  - `test_capped_pairs_do_not_block_the_post`: a plan group whose one other persona is at `PLAN_MAX_ROUNDS` still posts.
- [ ] **Step 2: Run** `./test-python.sh` and see them fail.
- [ ] **Step 3: Implement** in `reviewer/review_loop.py`.
- [ ] **Step 4: Run** `./test-python.sh` and see everything pass.
- [ ] **Step 5: Commit** `supervisor: post "No findings" when a round comes up clean`.

### Task 5: Bash stubs, an end-to-end case, and the docs

**Files:**
- Modify: `test-personas.sh` (gh stub, one case), `test-providers.sh` (gh stub, if its runs now post), `CLAUDE.md`, `README.md`, `HISTORY.md`

- [ ] **Step 1:** In `test-personas.sh`'s gh stub, answer a `--json` list containing `headRefOid` and `comments` with `{"comments":[],"reviews":[],"headRefOid":"<the cycle's oid>"}`, and record `pr comment` bodies to `$HOME/gh-comments`. Do the same in `test-providers.sh` if its gh stub sees those calls.
- [ ] **Step 2:** Add a case to `test-personas.sh`: one PR, `PERSONAS=red_team`, one cycle; `$HOME/gh-comments` holds `No findings at aaaaaaa.` and `-claudebox (Supervisor)`. Add another: the stub's comments include a marked inline comment with `original_commit_id` equal to the frozen head (`STUB_FREEZE_HEAD=1`); no claude invocation happens.
- [ ] **Step 3: Run** all five suites and see them pass.
- [ ] **Step 4:** Update `CLAUDE.md`: "Where a finding is posted" no longer says the supervisor posts nothing; "Change-driven re-review" gains the restart hold, why it reads commits rather than dates, and that it is per PR; a gotcha that `Signal`'s own-comment fields must stay `compare=False`. Add a README paragraph and a `HISTORY.md` Unreleased entry.
- [ ] **Step 5: Commit** `docs and stubs: restart hold and the supervisor's No findings comment`.
