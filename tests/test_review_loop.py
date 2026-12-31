import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest import mock

import _path  # noqa: F401

import decisions
import gh
import prompts
import review_loop
import signals
from common import ConfigError, Pair
from passes import PassResult


def ok(sid="S1"):
    return PassResult(rc=0, session_id=sid, limited=False, limit_line="")


def limited(sid="S1"):
    return PassResult(rc=1, session_id=sid, limited=True, limit_line="429 rate limit")


def failed():
    return PassResult(rc=1, session_id=None, limited=False, limit_line="")


class FakeSupervisor(review_loop.Supervisor):
    """Supervisor with run_pass replaced by a scripted sequence, so the cycle's
    control flow can be tested without a subprocess."""

    def __init__(self, results, **kwargs):
        super().__init__(**kwargs)
        self._results = list(results)
        self.attempted = []

    def _run_one(self, pair, prompt, session_id):
        self.attempted.append(pair)
        return self._results.pop(0) if self._results else ok()


def supervisor(results, **kwargs):
    defaults = dict(
        personas={"code": ["red_team", "sage"], "plan": ["red_team"]},
        persona_prompts={
            ("code", "red_team"): "rt", ("code", "sage"): "sg", ("plan", "red_team"): "rt",
        },
        review_prompts={"code": "review #{{PR}}", "plan": "plan #{{PR}}"},
        followup_prompts={"code": "recheck #{{PR}}", "plan": "replan #{{PR}}"},
        model="m",
        mcp_args=[],
        cwd=".",
        max_passes_per_session=0,
        max_concurrent=1,
    )
    defaults.update(kwargs)
    return FakeSupervisor(results, **defaults)


def grouped(*pairs):
    """One group per PR over exactly these pairs.

    run_cycle takes groups now, and a case that wants to pin the pair list
    rather than the supervisor's persona set builds them here.
    """
    out = []
    for pair in pairs:
        if out and out[-1].pr == pair.pr and out[-1].mode == pair.mode:
            out[-1] = review_loop.Group(pair.pr, pair.mode, out[-1].pairs + (pair,))
        else:
            out.append(review_loop.Group(pair.pr, pair.mode, (pair,)))
    return out


class SessionTest(unittest.TestCase):
    def test_first_pass_starts_a_new_session_and_records_it(self):
        s = supervisor([ok("S9")])
        s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertEqual(s.sessions[Pair(12, "code", "red_team")], "S9")
        self.assertEqual(s.passes_done[Pair(12, "code", "red_team")], 1)

    def test_second_pass_resumes(self):
        s = supervisor([ok("S9"), ok("S9")])
        pair = Pair(12, "code", "red_team")
        s.run_cycle(grouped(pair))
        s.run_cycle(grouped(pair))
        self.assertEqual(s.passes_done[pair], 2)

    def test_the_same_pr_in_two_modes_holds_two_sessions(self):
        s = supervisor([ok("Sc"), ok("Sp")])
        s.run_cycle(grouped(Pair(12, "code", "red_team"), Pair(12, "plan", "red_team")))
        self.assertEqual(s.sessions[Pair(12, "code", "red_team")], "Sc")
        self.assertEqual(s.sessions[Pair(12, "plan", "red_team")], "Sp")

    def test_a_non_limit_failure_drops_the_session(self):
        pair = Pair(12, "code", "red_team")
        s = supervisor([ok("S9"), failed()])
        s.run_cycle(grouped(pair))
        s.run_cycle(grouped(pair))
        self.assertNotIn(pair, s.sessions)
        self.assertEqual(s.passes_done.get(pair, 0), 0)

    def test_a_limit_keeps_the_session(self):
        pair = Pair(12, "code", "red_team")
        s = supervisor([limited("S9")])
        s.run_cycle(grouped(pair))
        self.assertEqual(s.sessions[pair], "S9")

    def test_max_passes_rotates_the_session(self):
        pair = Pair(12, "code", "red_team")
        s = supervisor([ok("S9"), ok("S9")], max_passes_per_session=2)
        s.run_cycle(grouped(pair))
        self.assertIn(pair, s.sessions)
        s.run_cycle(grouped(pair))
        self.assertNotIn(pair, s.sessions)
        self.assertEqual(s.passes_done[pair], 0)

    def test_zero_max_passes_never_rotates(self):
        pair = Pair(12, "code", "red_team")
        s = supervisor([ok("S9")] * 5, max_passes_per_session=0)
        for _ in range(5):
            s.run_cycle(grouped(pair))
        self.assertIn(pair, s.sessions)


class OwedTest(unittest.TestCase):
    """Groups are 12 and 13, two personas each.

    A cycle cut by a limit owes: the limited personas of the cut group, plus
    everything in the groups that never started. The successful personas of the
    cut group are NOT owed -- they ran, and recently.
    """

    CANDIDATES = [(12, "code"), (13, "code")]
    RT12 = Pair(12, "code", "red_team")
    SG12 = Pair(12, "code", "sage")
    RT13 = Pair(13, "code", "red_team")
    SG13 = Pair(13, "code", "sage")

    def cycle(self, s, results_by_pair):
        class Scripted(FakeSupervisor):
            def _run_one(inner, pair, prompt, session_id):
                inner.attempted.append(pair)
                return results_by_pair.get(pair, ok("S1"))

        s.__class__ = Scripted
        with contextlib.redirect_stdout(io.StringIO()):
            return s.run_cycle(s.build_groups(self.CANDIDATES))

    def test_a_clean_cycle_owes_nothing(self):
        s = supervisor([], max_concurrent=0)
        self.assertFalse(self.cycle(s, {}))
        self.assertEqual(s.owed, set())

    def test_a_limit_owes_the_limited_persona_and_the_untouched_group(self):
        s = supervisor([], max_concurrent=0)
        limited_result = self.cycle(s, {self.SG12: limited("S9")})
        self.assertTrue(limited_result)
        self.assertEqual(s.owed, {self.SG12, self.RT13, self.SG13})

    def test_the_successful_sibling_of_a_limited_persona_is_not_owed(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        self.assertNotIn(self.RT12, s.owed)

    def test_the_whole_group_finishes_before_the_cycle_stops(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.RT12: limited("S9")})
        self.assertIn(self.SG12, s.attempted)

    def test_a_limited_pair_keeps_its_session(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        self.assertEqual(s.sessions[self.SG12], "S9")

    def test_the_next_cycle_runs_only_what_is_owed_in_the_cut_group(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        s.attempted.clear()
        self.cycle(s, {})
        self.assertEqual(
            set(p for p in s.attempted if p.pr == 12), {self.SG12}
        )

    def test_the_untouched_group_runs_in_full_on_the_next_cycle(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        s.attempted.clear()
        self.cycle(s, {})
        self.assertEqual(
            set(p for p in s.attempted if p.pr == 13), {self.RT13, self.SG13}
        )

    def test_the_next_cycle_starts_after_the_group_the_cut_stopped_in(self):
        # Phase A's wrap-around, at group granularity. Starting at the debt
        # instead is what StarvationTest below rules out.
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG13: limited("S9")})
        s.attempted.clear()
        self.cycle(s, {})
        self.assertEqual(s.attempted[0].pr, 12)

    def test_the_cut_group_goes_last_and_still_gets_its_debt_served(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        s.attempted.clear()
        self.cycle(s, {})
        self.assertEqual(s.attempted[0].pr, 13)
        self.assertEqual(s.attempted[-1], self.SG12)

    def test_a_group_that_completed_before_the_cut_still_runs_on_the_next_cycle(self):
        # This is what preserves the wrap-around, and it is what keeps a
        # persistent limit from starving the tail of the list forever.
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG13: limited("S9")})
        s.attempted.clear()
        self.cycle(s, {})
        self.assertEqual(set(p.pr for p in s.attempted), {12, 13})

    def test_a_cut_group_that_disappears_leaves_the_order_alone(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG13: limited("S9")})

        class Scripted(FakeSupervisor):
            def _run_one(inner, pair, prompt, session_id):
                inner.attempted.append(pair)
                return ok("S1")

        s.__class__ = Scripted
        s.attempted.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertEqual(set(p.pr for p in s.attempted), {12})

    def test_two_clean_cycles_after_a_cut_return_to_full_service(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        self.cycle(s, {})
        s.attempted.clear()
        self.cycle(s, {})
        self.assertEqual(len(s.attempted), 4)

    def test_the_skipped_pairs_are_named_in_the_log(self):
        # An operator has to be able to read a stall, not infer one from
        # comments that never arrive.
        s = supervisor([], max_concurrent=0)

        class Scripted(FakeSupervisor):
            def _run_one(inner, pair, prompt, session_id):
                inner.attempted.append(pair)
                return limited("S9") if pair == OwedTest.SG12 else ok("S1")

        s.__class__ = Scripted
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(s.build_groups(self.CANDIDATES))
        line = [l for l in buf.getvalue().splitlines() if "Not reviewed" in l]
        self.assertEqual(len(line), 1)
        for pair in (self.RT13, self.SG13):
            self.assertIn(str(pair), line[0])
        self.assertNotIn(str(self.RT12), line[0])

    def test_the_resume_log_names_what_the_next_cycle_owes(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})

        class Scripted(FakeSupervisor):
            def _run_one(inner, pair, prompt, session_id):
                inner.attempted.append(pair)
                return ok("S1")

        s.__class__ = Scripted
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(s.build_groups(self.CANDIDATES))
        line = [l for l in buf.getvalue().splitlines() if "Resuming with" in l]
        self.assertEqual(len(line), 1)
        self.assertIn(str(self.SG12), line[0])
        self.assertNotIn(str(self.RT12), line[0])

    def test_a_closed_pr_drops_out_of_owed(self):
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG13: limited("S9")})

        class Scripted(FakeSupervisor):
            def _run_one(inner, pair, prompt, session_id):
                inner.attempted.append(pair)
                return ok("S1")

        s.__class__ = Scripted
        s.attempted.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertEqual(s.owed, set())
        self.assertEqual(set(p.pr for p in s.attempted), {12})

    def test_an_unreached_group_owes_its_whole_persona_set(self):
        # Group 12 carries a one-persona debt from cycle 1 and is then not
        # reached at all by cycle 2's cut. None of it ran, so all of it is owed:
        # the narrowing was justified by a cut two cycles back, and red_team's
        # last pass is that old.
        candidates = [(12, "code"), (13, "code"), (14, "code")]

        def scripted(limited_pairs):
            class Scripted(FakeSupervisor):
                def _run_one(inner, pair, prompt, session_id):
                    inner.attempted.append(pair)
                    return limited("S9") if pair in limited_pairs else ok("S1")
            return Scripted

        s = supervisor([], max_concurrent=0)
        with contextlib.redirect_stdout(io.StringIO()):
            s.__class__ = scripted({self.SG12})
            s.run_cycle(s.build_groups(candidates))
            s.__class__ = scripted({Pair(13, "code", "sage")})
            s.run_cycle(s.build_groups(candidates))
            s.__class__ = scripted(set())
            s.attempted.clear()
            s.run_cycle(s.build_groups(candidates))
        self.assertEqual(
            [p for p in s.attempted if p.pr == 12], [self.RT12, self.SG12]
        )

    def test_an_empty_candidate_list_keeps_owed(self):
        # Enumeration failures degrade to an empty candidate list, so "no
        # candidate PRs" can mean gh had a bad minute. That must not silently
        # clear the debt.
        s = supervisor([], max_concurrent=0)
        self.cycle(s, {self.SG12: limited("S9")})
        before = set(s.owed)
        s.run_cycle([])
        self.assertEqual(s.owed, before)


class StarvationTest(unittest.TestCase):
    """One pair reports a limit on every attempt, forever.

    It is reachable without account-level exhaustion: the limit classifier
    matches 429, 529, quota and overloaded, so one PR with a diff big enough to
    trip a per-request ceiling does it. Serving the debt first would re-cut the
    cycle at the head of the list every time and no other PR would ever be
    reviewed again -- silently, one `Resuming with` line per cycle and no error.
    Phase A served every pair under exactly this condition, so the rotation is
    not an improvement, it is the property being kept.
    """

    CANDIDATES = [(12, "code"), (13, "code")]
    RT12 = Pair(12, "code", "red_team")
    SG12 = Pair(12, "code", "sage")

    def cycles(self, s, limited_pairs, count=6):
        class Scripted(FakeSupervisor):
            def _run_one(inner, pair, prompt, session_id):
                inner.attempted.append(pair)
                return limited("S9") if pair in limited_pairs else ok("S1")

        s.__class__ = Scripted
        seen = []
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(count):
                s.attempted.clear()
                s.run_cycle(s.build_groups(self.CANDIDATES))
                seen.append(list(s.attempted))
        return seen

    def test_the_other_pr_is_reviewed_on_every_cycle(self):
        s = supervisor([], max_concurrent=0)
        seen = self.cycles(s, {self.SG12})
        for index, attempted in enumerate(seen[1:], start=2):
            self.assertEqual(
                set(p.pr for p in attempted if p.pr == 13), {13},
                f"PR 13 was not reviewed on cycle {index}: {attempted}",
            )

    def test_the_pr_13_group_runs_in_full_once_its_debt_clears(self):
        s = supervisor([], max_concurrent=0)
        seen = self.cycles(s, {self.SG12})
        self.assertEqual(
            [p for p in seen[2] if p.pr == 13],
            [Pair(13, "code", "red_team"), Pair(13, "code", "sage")],
        )

    def test_the_limited_pairs_sibling_is_not_starved_either(self):
        # A narrowed group leaves its siblings unrun, and a cut owes what did
        # not run, so red_team comes back on the visit after.
        s = supervisor([], max_concurrent=0)
        seen = self.cycles(s, {self.SG12})
        served = [i for i, attempted in enumerate(seen) if self.RT12 in attempted]
        self.assertGreaterEqual(len(served), 3, f"red_team ran on cycles {served}")

    def test_the_limited_pair_is_retried_every_cycle(self):
        s = supervisor([], max_concurrent=0)
        seen = self.cycles(s, {self.SG12})
        for index, attempted in enumerate(seen, start=1):
            self.assertIn(self.SG12, attempted, f"cycle {index}: {attempted}")

    def test_an_exhausted_provider_still_makes_no_progress(self):
        # The other direction. When every pair is limited there is nothing to
        # rotate towards, and the loop must not manufacture progress: each cycle
        # runs one group, reports the limit, and backs off.
        every = {Pair(pr, "code", persona)
                 for pr in (12, 13) for persona in ("red_team", "sage")}
        s = supervisor([], max_concurrent=0)
        seen = self.cycles(s, every)
        self.assertTrue(all(len(attempted) == 2 for attempted in seen), seen)
        self.assertEqual(s.owed, every)

    def test_it_recovers_on_the_first_cycle_that_succeeds(self):
        every = {Pair(pr, "code", persona)
                 for pr in (12, 13) for persona in ("red_team", "sage")}
        s = supervisor([], max_concurrent=0)
        self.cycles(s, every)
        recovered = self.cycles(s, set(), count=1)
        self.assertEqual(len(recovered[0]), 4)
        self.assertEqual(s.owed, set())
        self.assertIsNone(s.cut_group)


class ConsecutiveFailureTest(unittest.TestCase):
    PAIRS = [Pair(n, "code", "red_team") for n in (12, 13, 14, 15, 16)]

    def test_three_non_limit_failures_abandon_the_cycle(self):
        s = supervisor([failed(), failed(), failed()])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            outcome = s.run_cycle(grouped(*self.PAIRS))
        # The provider looks dead and every session it touched was dropped, so
        # the next poll waits the backoff rather than the ordinary interval.
        self.assertEqual(outcome, review_loop.CYCLE_UNHEALTHY)
        self.assertEqual(len(s.attempted), 3)
        # The pairs that failed are not owed: they ran. The ones the cycle never
        # reached are.
        self.assertEqual(s.owed, {self.PAIRS[3], self.PAIRS[4]})

    def test_a_success_resets_the_counter(self):
        s = supervisor([failed(), failed(), ok(), failed(), failed()])
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(grouped(*self.PAIRS))
        self.assertEqual(len(s.attempted), 5)

    def test_limits_do_not_feed_the_non_limit_counter(self):
        s = supervisor([failed(), failed(), limited()])
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(grouped(*self.PAIRS))
        self.assertEqual(len(s.attempted), 3)
        self.assertEqual(s.owed, {self.PAIRS[2], self.PAIRS[3], self.PAIRS[4]})

    def test_the_count_is_taken_at_the_barrier_so_a_group_finishes(self):
        # Four personas on one PR, every one of them failing. Counting per pass
        # would abandon after the third and leave the fourth unrun; the group is
        # the unit, so all four run and the cycle stops at the barrier.
        personas = ["red_team", "sage", "sme", "adversarial"]
        s = supervisor(
            [failed()] * 4,
            personas={"code": personas},
            persona_prompts={("code", p): p for p in personas},
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertEqual(len(s.attempted), 4)
        self.assertIn("4 passes in a row failed", buf.getvalue())

    def test_a_success_anywhere_in_the_group_resets_the_count(self):
        # A group that reviewed something proves the provider is alive, whatever
        # its siblings did, so two groups of a failure-plus-a-success never
        # reach the three-strikes rule.
        s = supervisor([failed(), ok(), failed(), ok(), failed(), ok()])
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code"), (13, "code"), (14, "code")]))
        self.assertEqual(len(s.attempted), 6)


    def test_the_three_strikes_exit_owes_a_narrowed_groups_unrun_siblings(self):
        # The three-strikes branch computes its debt the same way the limit
        # branch does, and only a narrowed group tells the two spellings apart:
        # with the whole group running, `did_not_run` is empty and an exit that
        # owed nothing would look identical. PR 13 enters owing one persona of
        # two, so its sibling never runs, and the counter reaches three inside
        # it. That sibling has to come out owed or a provider outage silently
        # drops it until something else happens to re-owe the group.
        s = supervisor([failed(), failed(), failed()])
        s.owed = {Pair(13, "code", "sage")}
        groups = s.build_groups([(12, "code"), (13, "code")])
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(groups)
        self.assertEqual(
            [p.persona for p in s.attempted if p.pr == 13], ["sage"])
        self.assertIn(Pair(13, "code", "red_team"), s.owed)


class PromptChoiceTest(unittest.TestCase):
    def test_new_session_gets_the_review_prompt_rendered(self):
        seen = []

        class Recorder(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                seen.append((prompt, session_id))
                return ok("S1")

        s = supervisor([])
        s.__class__ = Recorder
        s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertEqual(seen[0], ("review #12", None))

    def test_resumed_session_gets_the_followup_prompt(self):
        seen = []

        class Recorder(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                seen.append((prompt, session_id))
                return ok("S1")

        s = supervisor([])
        s.__class__ = Recorder
        pair = Pair(12, "code", "red_team")
        s.run_cycle(grouped(pair))
        s.run_cycle(grouped(pair))
        self.assertEqual(seen[1], ("recheck #12", "S1"))

    def test_plan_mode_uses_the_plan_prompts(self):
        seen = []

        class Recorder(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                seen.append(prompt)
                return ok("S1")

        s = supervisor([])
        s.__class__ = Recorder
        s.run_cycle(grouped(Pair(13, "plan", "red_team")))
        self.assertEqual(seen[0], "plan #13")


class PromptTokenWarningTest(unittest.TestCase):
    """Ports entrypoint.sh:567-572. An override that drops {{PR}} makes every
    review ask about an unnamed PR, which reads in the log as the reviewer
    ignoring instructions rather than as a config mistake."""

    def test_warns_for_a_prompt_with_no_token(self):
        got = review_loop.prompt_token_warnings(
            review={"code": "review it", "plan": "plan #{{PR}}"},
            followup={"code": "recheck #{{PR}}", "plan": "replan #{{PR}}"},
        )
        self.assertEqual(len(got), 1)
        self.assertIn("code review prompt", got[0])

    def test_warns_separately_for_review_and_followup(self):
        got = review_loop.prompt_token_warnings(
            review={"code": "a", "plan": "b"}, followup={"code": "c", "plan": "d"}
        )
        self.assertEqual(len(got), 4)

    def test_silent_when_every_prompt_names_the_pr(self):
        got = review_loop.prompt_token_warnings(
            review={"code": "#{{PR}}", "plan": "#{{PR}}"},
            followup={"code": "#{{PR}}", "plan": "#{{PR}}"},
        )
        self.assertEqual(got, [])


class MaxCyclesTest(unittest.TestCase):
    def test_unset_means_forever(self):
        self.assertIsNone(review_loop.parse_max_cycles({}))

    def test_zero_means_forever(self):
        self.assertIsNone(review_loop.parse_max_cycles({"MAX_CYCLES": "0"}))

    def test_a_positive_value_is_taken(self):
        self.assertEqual(review_loop.parse_max_cycles({"MAX_CYCLES": "2"}), 2)

    def test_a_non_integer_is_refused(self):
        from common import ConfigError

        with self.assertRaises(ConfigError):
            review_loop.parse_max_cycles({"MAX_CYCLES": "soon"})

    def test_a_negative_value_is_refused(self):
        from common import ConfigError

        with self.assertRaises(ConfigError):
            review_loop.parse_max_cycles({"MAX_CYCLES": "-1"})

    def test_a_digit_int_refuses_is_a_config_error(self):
        """The gap str.isdigit() left open.

        '\u00b2'.isdigit() is True and int('\u00b2') raises, so the old gate let
        it through to an uncaught ValueError traceback rather than the
        ERROR: line every other bad value gets.
        """
        from common import ConfigError

        self.assertTrue("\u00b2".isdigit())
        with self.assertRaises(ConfigError):
            review_loop.parse_max_cycles({"MAX_CYCLES": "\u00b2"})

    def test_a_non_ascii_numeral_int_accepts_is_taken(self):
        """Documented so the behavior is chosen rather than stumbled into.

        int() accepts other decimal digit sets, so '\u0661\u0662' is 12. That is a
        non-negative integer by the rule the error message states, and
        rejecting it would need a stricter gate than int() for no gain.
        """
        self.assertEqual(review_loop.parse_max_cycles({"MAX_CYCLES": "\u0661\u0662"}), 12)


class CheckLitellmTest(unittest.TestCase):
    """The zombie hazard. The translator is the supervisor's own child after
    entrypoint.sh execs into it, so no init above reaps it: a dead translator
    stays a zombie and os.kill(pid, 0) still succeeds against it. Without the non-blocking reap the liveness check would pass
    against a dead translator forever, and every pass would fail on connection
    refused instead of one loud error."""

    def _exited_child(self):
        """A child that has exited but has not been waited on: a zombie.

        EOF on the pipe says the child closed its end. The kernel marks it a
        zombie a moment later, and under load this process can read the EOF
        inside that gap, where check_litellm's WNOHANG reap finds a live
        child and passes it. So after the EOF we poll until the child is a
        zombie, which reaches the state under test without a wait() that
        would reap it.
        """
        proc = subprocess.Popen([sys.executable, "-c", ""], stdout=subprocess.PIPE)
        self.assertEqual(proc.stdout.read(), b"")
        proc.stdout.close()
        self._wait_for_zombie(proc.pid)
        # check_litellm reaps this pid, so Popen never learns the child is gone
        # and __del__ warns that it is "still running". Record the status we
        # already know, or the suite's output stops being pristine.
        self.addCleanup(self._mark_reaped, proc)
        return proc

    @staticmethod
    def _is_zombie(pid):
        """Has `pid` exited? Answers without reaping it.

        os.waitid with WNOWAIT asks the kernel directly, and Linux has it,
        including the claudebox image, which ships no `ps`. Python has no
        os.waitid on Darwin, where `ps -o stat=` answers instead. With
        neither there is nothing to ask, so the test skips.
        """
        if hasattr(os, "waitid"):
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            return os.waitid(os.P_PID, pid, flags) is not None
        if shutil.which("ps") is None:
            raise unittest.SkipTest("no os.waitid and no ps to ask whether a child has exited")
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        return result.stdout.strip().startswith(b"Z")

    def _wait_for_zombie(self, pid, timeout=2.0):
        """Block until `pid` is a zombie, or fail."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._is_zombie(pid):
                return
            time.sleep(0.01)
        raise AssertionError(f"pid {pid} did not become a zombie within {timeout}s")

    @staticmethod
    def _mark_reaped(proc):
        if proc.returncode is None:
            proc.returncode = 0

    def _check_quietly(self, env):
        """The failure path logs a tail and dies; neither belongs in test output."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            review_loop.check_litellm(env)

    def test_a_dead_child_is_fatal_even_though_its_pid_still_answers(self):
        proc = self._exited_child()
        os.kill(proc.pid, 0)  # the premise: a zombie answers signal 0
        with self.assertRaises(SystemExit):
            self._check_quietly({"LITELLM_PID": str(proc.pid), "HOME": "/nonexistent"})

    def test_a_dead_normalizer_is_fatal_too(self):
        proc = self._exited_child()
        with self.assertRaises(SystemExit):
            self._check_quietly({"SHIM_PID": str(proc.pid), "HOME": "/nonexistent"})

    def test_a_live_child_passes(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            # The zombie wait must turn on the child's state. A live child
            # never gets there, so the wait has to run out.
            with self.assertRaises(AssertionError):
                self._wait_for_zombie(proc.pid, timeout=0.05)
            review_loop.check_litellm({"LITELLM_PID": str(proc.pid), "HOME": "/nonexistent"})
        finally:
            proc.kill()
            proc.wait()

    def test_an_unset_or_empty_pid_is_a_no_op(self):
        # Every provider but workersai and openai leaves these unset.
        review_loop.check_litellm({})
        review_loop.check_litellm({"LITELLM_PID": "", "SHIM_PID": ""})

    def test_a_garbled_pid_is_fatal_like_the_shell(self):
        # entrypoint.sh's `kill -0 "$SHIM_PID"` rejects junk and dies. Skipping
        # the check instead would leave a dead translator undetected.
        with self.assertRaises(SystemExit):
            self._check_quietly({"SHIM_PID": "not-a-pid", "HOME": "/nonexistent"})


class RequiredEnvTest(unittest.TestCase):
    """entrypoint.sh exports WORK_REPO and REVIEW_MODEL before it execs us.

    If it stops doing so, the loop must say which var is missing. A bare
    KeyError traceback under `--restart unless-stopped` is a silent crash loop.
    """

    def test_missing_var_is_a_config_error_naming_it(self):
        with self.assertRaises(ConfigError) as caught:
            review_loop._required({}, "WORK_REPO")
        self.assertIn("WORK_REPO", str(caught.exception))

    def test_empty_is_treated_as_missing(self):
        with self.assertRaises(ConfigError):
            review_loop._required({"REVIEW_MODEL": ""}, "REVIEW_MODEL")

    def test_a_set_var_comes_back(self):
        self.assertEqual(
            review_loop._required({"REVIEW_MODEL": "glm-5.2:cloud"}, "REVIEW_MODEL"),
            "glm-5.2:cloud",
        )


class TunableDefaultsTest(unittest.TestCase):
    """The three intervals, pinned where a silent regression would burn quota.

    All three match entrypoint.sh's own defaults. The poll interval is 60
    because the change gate landed: the loop wakes often and reviews only what
    moved, so entrypoint.sh:222 defaults it to 60 too and exports it. A
    disagreement between the two would only surface for someone running the
    supervisor without the entrypoint.
    """

    def test_review_interval(self):
        self.assertEqual(review_loop._positive_int({}, "REVIEW_INTERVAL_SECONDS", 60), 60)

    def test_limit_backoff(self):
        self.assertEqual(review_loop._positive_int({}, "LIMIT_BACKOFF_SECONDS", 1800), 1800)

    def test_max_passes_per_session_defaults_to_no_rotation(self):
        self.assertEqual(review_loop._positive_int({}, "MAX_PASSES_PER_SESSION", 0), 0)

    def test_an_explicit_value_wins(self):
        self.assertEqual(
            review_loop._positive_int({"REVIEW_INTERVAL_SECONDS": "90"}, "REVIEW_INTERVAL_SECONDS", 60),
            90,
        )

    def test_a_digit_int_refuses_is_a_config_error(self):
        # The same gap parse_max_cycles closed. main catches ConfigError and
        # turns it into an ERROR: line; a ValueError escaping it is a traceback
        # out of PID 1, which under --restart unless-stopped is a silent crash
        # loop.
        with self.assertRaises(ConfigError):
            review_loop._positive_int({"REVIEW_INTERVAL_SECONDS": "\u00b2"}, "REVIEW_INTERVAL_SECONDS", 60)

    def test_a_negative_value_is_refused(self):
        with self.assertRaises(ConfigError):
            review_loop._positive_int({"REVIEW_INTERVAL_SECONDS": "-1"}, "REVIEW_INTERVAL_SECONDS", 60)


class SettleFilterTest(unittest.TestCase):
    STAMP = "2026-08-31T00:00:00Z"

    def snaps(self):
        return [gh.PRSnapshot(12, "code", "abc", self.STAMP)]

    def test_a_young_change_is_held_back(self):
        base = signals._epoch(self.STAMP)
        ready, settling = review_loop.partition_settling(self.snaps(), 30, base + 5.0)
        self.assertEqual(ready, [])
        self.assertEqual([x.number for x in settling], [12])

    def test_an_old_change_is_ready(self):
        base = signals._epoch(self.STAMP)
        ready, settling = review_loop.partition_settling(self.snaps(), 30, base + 60.0)
        self.assertEqual([x.number for x in ready], [12])
        self.assertEqual(settling, [])

    def test_settle_zero_holds_nothing_back(self):
        base = signals._epoch(self.STAMP)
        ready, _ = review_loop.partition_settling(self.snaps(), 0, base)
        self.assertEqual([x.number for x in ready], [12])

    def test_an_unreadable_timestamp_is_ready(self):
        # A gh that did not tell us when the PR moved must not pin it forever.
        snaps = [gh.PRSnapshot(12, "code", "abc", "")]
        ready, settling = review_loop.partition_settling(snaps, 30, 1000.0)
        self.assertEqual([x.number for x in ready], [12])
        self.assertEqual(settling, [])


class IntervalDefaultTest(unittest.TestCase):
    def test_the_poll_interval_defaults_to_sixty(self):
        self.assertEqual(
            review_loop._positive_int({}, "REVIEW_INTERVAL_SECONDS", 60), 60)

    def test_settle_seconds_rejects_a_typo(self):
        with self.assertRaises(ConfigError):
            review_loop._positive_int({"SETTLE_SECONDS": "thirty"},
                                      "SETTLE_SECONDS", 30)


class SpawnFailureTest(unittest.TestCase):
    """A pass that never gets off the ground is an ordinary failed pass.

    subprocess.Popen raises OSError for EAGAIN against --pids-limit, ENOMEM
    against --memory, and a claude that is not on PATH. The shell read
    PIPESTATUS[0] and saw a non-zero rc for all three. Letting it out of the
    cycle exits PID 1, and the session map lives only in memory, so the restart
    makes every pair re-post findings it already posted.
    """

    def _raising_supervisor(self, exc):
        s = review_loop.Supervisor(
            personas={"code": ["red_team"], "plan": []},
            persona_prompts={("code", "red_team"): "rt"},
            review_prompts={"code": "review #{{PR}}"},
            followup_prompts={"code": "recheck #{{PR}}"},
            model="m",
            mcp_args=[],
            cwd=".",
            max_passes_per_session=0,
        )

        def boom(**kwargs):
            raise exc

        self._original = review_loop.passes.run_pass
        review_loop.passes.run_pass = boom
        self.addCleanup(setattr, review_loop.passes, "run_pass", self._original)
        return s

    def test_an_oserror_from_the_spawn_is_an_ordinary_failure(self):
        s = self._raising_supervisor(OSError(11, "Resource temporarily unavailable"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            limited_flag = s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertFalse(limited_flag)
        self.assertIn("could not run claude", buf.getvalue())
        self.assertIn("starting a fresh session for it next cycle", buf.getvalue())

    def test_a_missing_claude_binary_does_not_take_the_loop_down(self):
        s = self._raising_supervisor(FileNotFoundError(2, "No such file or directory"))
        pairs = [Pair(n, "code", "red_team") for n in (12, 13)]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(grouped(*pairs))
        # Both pairs were attempted rather than the first one killing the cycle,
        # and neither kept a session.
        self.assertEqual(s.sessions, {})
        self.assertIn("#13", buf.getvalue())

    def test_a_spawn_failure_inside_a_group_is_caught_per_pass(self):
        # The same guard has to sit inside each worker, not around the pool: one
        # thread's EAGAIN escaping would take the pool and PID 1 with it.
        s = self._raising_supervisor(OSError(11, "Resource temporarily unavailable"))
        s.personas["code"] = ["red_team", "sage"]
        s.persona_prompts[("code", "sage")] = "sg"
        s.max_concurrent = 0
        group = s.build_groups([(12, "code")])[0]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            results = s.run_group(group, list(group.pairs))
        self.assertEqual([r.rc for r in results.values()], [1, 1])
        self.assertFalse(any(r.limited for r in results.values()))
        self.assertIn("could not run claude", buf.getvalue())
        # _run_one caught it, so _dispatch's catch-all never saw it. That
        # distinction is what keeps a spawn failure classified as an ordinary
        # failed pass rather than as a supervisor bug.
        self.assertNotIn("pass raised", buf.getvalue())

    def test_repeated_spawn_failures_hit_the_three_strikes_rule(self):
        s = self._raising_supervisor(OSError(11, "Resource temporarily unavailable"))
        pairs = [Pair(n, "code", "red_team") for n in (12, 13, 14, 15)]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(grouped(*pairs))
        self.assertIn("3 passes in a row failed", buf.getvalue())
        self.assertEqual(s.owed, {Pair(15, "code", "red_team")})


class GroupTest(unittest.TestCase):
    def test_one_group_per_pr_holding_that_modes_personas(self):
        s = supervisor([])
        groups = s.build_groups([(12, "code"), (13, "plan")])
        self.assertEqual([g.pr for g in groups], [12, 13])
        self.assertEqual(
            groups[0].pairs,
            (Pair(12, "code", "red_team"), Pair(12, "code", "sage")),
        )
        self.assertEqual(groups[1].pairs, (Pair(13, "plan", "red_team"),))

    def test_no_candidates_yields_no_groups(self):
        self.assertEqual(supervisor([]).build_groups([]), [])


class ConcurrencyTest(unittest.TestCase):
    def test_cap_of_one_still_uses_the_pool(self):
        # The whole point: no separate sequential branch exists to drift from
        # the parallel one, so every inherited ordinal assertion still holds.
        s = supervisor([ok("A"), ok("B")], max_concurrent=1)
        group = s.build_groups([(12, "code")])[0]
        results = s.run_group(group, list(group.pairs))
        self.assertEqual(set(results), set(group.pairs))

    def test_cap_of_one_is_a_one_worker_pool(self):
        # Not just "the results came back in order": with one worker no two
        # passes are ever in flight together, which is what makes the inherited
        # ordinal assertions safe.
        s = supervisor([], max_concurrent=1)
        group = s.build_groups([(12, "code")])[0]
        self.assertEqual(s.workers_for(group, list(group.pairs)), 1)

    def test_cap_of_one_runs_personas_in_list_order(self):
        order = []

        class Recorder(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                order.append(pair.persona)
                return ok("S1")

        s = supervisor([], max_concurrent=1)
        s.__class__ = Recorder
        group = s.build_groups([(12, "code")])[0]
        s.run_group(group, list(group.pairs))
        self.assertEqual(order, ["red_team", "sage"])

    def test_unlimited_runs_the_group_concurrently(self):
        # A barrier inside the fake pass: it can only be crossed if both passes
        # are genuinely in flight at once. One worker breaks it on the timeout.
        barrier = threading.Barrier(2, timeout=2)

        class Concurrent(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                barrier.wait()
                return ok("S1")

        s = supervisor([], max_concurrent=0)
        s.__class__ = Concurrent
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, list(group.pairs))
        # rc, not len(results): a broken barrier raises inside the worker and
        # _dispatch turns that into a failed pass, so a count of two is what a
        # serialized pool returns too.
        self.assertEqual([r.rc for r in results.values()], [0, 0])

    def test_a_cap_above_one_overlaps_up_to_the_cap(self):
        # Four personas, cap of two: the barrier of two is crossed twice, so
        # the cap is a floor on concurrency as well as a ceiling.
        barrier = threading.Barrier(2, timeout=2)

        class Concurrent(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                barrier.wait()
                return ok("S1")

        s = supervisor(
            [], max_concurrent=2,
            personas={"code": ["red_team", "sage", "sme", "adversarial"]},
            persona_prompts={("code", p): p for p in
                             ("red_team", "sage", "sme", "adversarial")},
        )
        s.__class__ = Concurrent
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, list(group.pairs))
        self.assertEqual([r.rc for r in results.values()], [0, 0, 0, 0])

    def test_a_raising_pass_does_not_lose_its_siblings_results(self):
        class Exploding(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                if pair.persona == "red_team":
                    raise RuntimeError("boom")
                return ok("S1")

        s = supervisor([], max_concurrent=0)
        s.__class__ = Exploding
        group = s.build_groups([(12, "code")])[0]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            results = s.run_group(group, list(group.pairs))
        self.assertEqual(results[Pair(12, "code", "sage")].rc, 0)
        # An exception is a non-limit failure, so its pair's session is dropped
        # like any other. It must not take the group with it.
        self.assertNotEqual(results[Pair(12, "code", "red_team")].rc, 0)
        self.assertFalse(results[Pair(12, "code", "red_team")].limited)
        self.assertIn("pass raised RuntimeError", buf.getvalue())

    def test_to_run_narrows_which_personas_execute(self):
        s = supervisor([ok("A")], max_concurrent=0)
        group = s.build_groups([(12, "code")])[0]
        results = s.run_group(group, [Pair(12, "code", "sage")])
        self.assertEqual(list(results), [Pair(12, "code", "sage")])

    def test_an_empty_to_run_runs_nothing(self):
        # A pool with max_workers=0 is a ValueError, so the empty case has to be
        # answered before the pool is built.
        s = supervisor([], max_concurrent=0)
        group = s.build_groups([(12, "code")])[0]
        self.assertEqual(s.run_group(group, []), {})

    def test_a_resumed_pair_gets_the_followup_prompt(self):
        seen = {}

        class Recorder(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                seen[pair] = (prompt, session_id)
                return ok("S1")

        s = supervisor([], max_concurrent=0)
        s.__class__ = Recorder
        s.sessions[Pair(12, "code", "sage")] = "S9"
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_group(group, list(group.pairs))
        self.assertEqual(seen[Pair(12, "code", "sage")], ("recheck #12", "S9"))
        self.assertEqual(seen[Pair(12, "code", "red_team")], ("review #12", None))


class SubmitFailureTest(unittest.TestCase):
    """A container out of threads cannot accept the next pass.

    ThreadPoolExecutor.submit raises RuntimeError, which is not an OSError and
    is raised on the submitting thread, so neither _run_one's guard nor
    _dispatch's catch-all is anywhere near it. Letting it out would discard the
    results the pool already holds -- passes that have posted their comments and
    hold resumable sessions.
    """

    def _cap_submissions(self, allowed):
        """Patch the pool so only `allowed` submissions per group succeed.

        Returns the real class, so a case that needs a second, healthy cycle can
        put it back.
        """
        real = review_loop.ThreadPoolExecutor

        class Exhausted(real):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._accepted = 0

            def submit(self, *args, **kwargs):
                if self._accepted >= allowed:
                    raise RuntimeError("can't start new thread")
                self._accepted += 1
                return super().submit(*args, **kwargs)

        review_loop.ThreadPoolExecutor = Exhausted
        self.addCleanup(setattr, review_loop, "ThreadPoolExecutor", real)
        return real

    def test_the_pairs_the_pool_refused_have_no_result(self):
        self._cap_submissions(1)
        s = supervisor([ok("S1")], max_concurrent=1)
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, list(group.pairs))
        self.assertEqual(list(results), [Pair(12, "code", "red_team")])

    def test_the_results_already_collected_survive(self):
        self._cap_submissions(1)
        s = supervisor([ok("S9")], max_concurrent=1)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertEqual(s.sessions[Pair(12, "code", "red_team")], "S9")
        self.assertEqual(s.passes_done[Pair(12, "code", "red_team")], 1)

    def test_a_refused_pair_is_owed_rather_than_failed(self):
        self._cap_submissions(1)
        s = supervisor([ok("S9")], max_concurrent=1)
        s.sessions[Pair(12, "code", "sage")] = "S8"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertIn(Pair(12, "code", "sage"), s.owed)
        # It did not run, so it is not a failed pass: its session stands.
        self.assertEqual(s.sessions[Pair(12, "code", "sage")], "S8")
        self.assertNotIn("review failed", buf.getvalue())
        self.assertIn("could not start a worker", buf.getvalue())
        # An operator grepping for the cut finds it: the limit path says
        # "ending this cycle", three strikes says "Abandoning this cycle", and
        # this one used to say neither.
        self.assertIn("abandoning this cycle", buf.getvalue())

    def test_the_cycle_stops_and_owes_the_groups_it_never_reached(self):
        self._cap_submissions(1)
        s = supervisor([ok("S9")], max_concurrent=1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            was_limited = s.run_cycle(s.build_groups([(12, "code"), (13, "code")]))
        # Not a limit, so the next cycle comes at the ordinary interval.
        self.assertFalse(was_limited)
        self.assertEqual(set(p.pr for p in s.attempted), {12})
        self.assertEqual(
            s.owed,
            {Pair(12, "code", "sage"),
             Pair(13, "code", "red_team"), Pair(13, "code", "sage")},
        )

    def test_one_refusal_stops_the_group_being_submitted(self):
        # The next submit would hit the same wall, so it is not attempted: one
        # WARN names the pair the pool refused, and the rest of the group is
        # owed without a line each.
        self._cap_submissions(1)
        personas = ["red_team", "sage", "sme"]
        s = supervisor(
            [ok("S9")], max_concurrent=1,
            personas={"code": personas},
            persona_prompts={("code", p): p for p in personas},
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(s.build_groups([(12, "code")]))
        refusals = [l for l in buf.getvalue().splitlines() if "could not start a worker" in l]
        self.assertEqual(len(refusals), 1)
        self.assertIn(str(Pair(12, "code", "sage")), refusals[0])
        self.assertEqual(
            s.owed, {Pair(12, "code", "sage"), Pair(12, "code", "sme")}
        )

    def test_the_next_cycle_runs_what_the_pool_refused(self):
        real = self._cap_submissions(1)
        s = supervisor([ok("S9")], max_concurrent=1)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        review_loop.ThreadPoolExecutor = real
        s.attempted.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertEqual(s.attempted, [Pair(12, "code", "sage")])


class ParseMaxConcurrentTest(unittest.TestCase):
    def test_unset_is_unlimited(self):
        self.assertEqual(review_loop.parse_max_concurrent({}), 0)

    def test_zero_is_unlimited(self):
        self.assertEqual(review_loop.parse_max_concurrent({"MAX_CONCURRENT_PASSES": "0"}), 0)

    def test_a_positive_value_is_taken(self):
        self.assertEqual(review_loop.parse_max_concurrent({"MAX_CONCURRENT_PASSES": "3"}), 3)

    def test_a_non_integer_is_refused(self):
        from common import ConfigError

        with self.assertRaises(ConfigError):
            review_loop.parse_max_concurrent({"MAX_CONCURRENT_PASSES": "lots"})

    def test_a_negative_value_is_refused(self):
        with self.assertRaises(ConfigError):
            review_loop.parse_max_concurrent({"MAX_CONCURRENT_PASSES": "-1"})


REPO_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SHIPPED_PERSONAS = os.path.join(REPO_ROOT, "personas")


def scratch_repo(case):
    """A throwaway WORK_REPO, cleaned up with the case.

    main() chmods its WORK_REPO now, so a test that passes "." makes the
    checkout the suite is running from read-only and leaves it that way. The
    atexit guard in _path.py is the net under this; use the helper instead of
    landing in it.
    """
    repo = tempfile.mkdtemp()
    os.mkdir(os.path.join(repo, ".git"))
    case.addCleanup(shutil.rmtree, repo, ignore_errors=True)
    return repo


def preflight_env(**overrides):
    """Only what entrypoint.sh already has in hand before auth and the clone."""
    env = {
        "GITHUB_REPOSITORY": "owner/repo",
        "PR_IDS": "12",
        "PERSONA_DIR": SHIPPED_PERSONAS,
    }
    env.update(overrides)
    return env


class PreflightTest(unittest.TestCase):
    """entrypoint.sh runs this through --check before auth, the working clone
    and the translator's blocking startup, so it must read nothing the shell
    exports after that point."""

    def test_it_resolves_the_selector_and_both_modes(self):
        selector, resolved = review_loop.preflight(preflight_env())
        self.assertEqual(selector, "ids")
        self.assertEqual(sorted(resolved), ["code", "plan"])
        self.assertEqual(
            [p.id for p in resolved["code"]],
            ["red_team", "adversarial", "sme", "minimalist", "sage"],
        )

    def test_a_bad_persona_name_is_a_config_error(self):
        with self.assertRaises(ConfigError):
            review_loop.preflight(preflight_env(PERSONAS="saeg"))

    def test_a_broken_plan_set_is_caught_even_with_no_plan_pr(self):
        with self.assertRaises(ConfigError):
            review_loop.preflight(preflight_env(PLAN_PERSONAS="saeg"))

    def test_no_selector_is_a_config_error(self):
        with self.assertRaises(ConfigError):
            review_loop.preflight(preflight_env(PR_IDS=""))

    def test_an_unparsable_plan_max_rounds_is_a_config_error(self):
        # Same reasoning as SETTLE_SECONDS below: --check must catch it.
        with self.assertRaises(ConfigError):
            review_loop.preflight(preflight_env(PLAN_MAX_ROUNDS="four"))

    def test_an_unparsable_settle_seconds_is_a_config_error(self):
        # Validated here as well as in main because --check returns before
        # main's config block, and entrypoint.sh runs --check ahead of the
        # network clone and up to 120s of LiteLLM startup. Without this the
        # typo costs both on every restart under --restart unless-stopped.
        with self.assertRaises(ConfigError):
            review_loop.preflight(preflight_env(SETTLE_SECONDS="thirty"))


class CheckModeTest(unittest.TestCase):
    def _run(self, args, env):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            try:
                rc = review_loop.main(args)
            except SystemExit as exc:
                rc = exc.code
        return rc, buf.getvalue(), err.getvalue()

    def test_check_exits_zero_without_the_vars_exported_after_it(self):
        # WORK_REPO, REVIEW_MODEL and MCP_CONFIG_FILE are all exported below the
        # point --check runs at, so needing any of them would make the
        # pre-flight refuse a configuration that is in fact fine.
        rc, out, err = self._run(["--check"], preflight_env())
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")

    def test_check_refuses_a_bad_persona(self):
        rc, out, err = self._run(["--check"], preflight_env(PERSONAS="saeg"))
        self.assertEqual(rc, 1)
        self.assertIn("unknown persona 'saeg'", err)

    def test_check_refuses_a_missing_selector(self):
        rc, out, err = self._run(["--check"], preflight_env(PR_IDS=""))
        self.assertEqual(rc, 1)
        self.assertIn("no PR selector set", err)

    def test_an_unknown_flag_is_refused(self):
        rc, out, err = self._run(["--dry-run"], preflight_env())
        self.assertEqual(rc, 1)
        self.assertIn("--dry-run", err)


class ParseEffortTest(unittest.TestCase):
    def test_unset_and_empty_are_no_effort(self):
        self.assertEqual(review_loop.parse_effort({}), "")
        self.assertEqual(review_loop.parse_effort({"EFFORT": ""}), "")

    def test_each_level(self):
        for level in ("low", "medium", "high", "xhigh", "max"):
            self.assertEqual(review_loop.parse_effort({"EFFORT": level}), level)

    def test_anything_else_is_refused(self):
        # Codex sends an unknown level to the API as it is.
        for raw in ("hihg", "High", "high ", "none", "3"):
            with self.assertRaisesRegex(ConfigError, "EFFORT"):
                review_loop.parse_effort({"EFFORT": raw})

    def test_preflight_refuses_it(self):
        with self.assertRaisesRegex(ConfigError, "EFFORT"):
            review_loop.preflight(preflight_env(EFFORT="hihg"))

    def test_every_agent_is_handed_it(self):
        for agent, module in (("claude", review_loop.passes), ("codex", review_loop.codex_pass),
                              ("dsh", review_loop.dsh_pass)):
            s = review_loop.Supervisor(
                personas={"code": ["sage"], "plan": []}, persona_prompts={("code", "sage"): "P"},
                review_prompts={"code": "r"}, followup_prompts={"code": "f"}, model="m",
                mcp_args=[], cwd="/", max_passes_per_session=0, agent=agent, effort="low")
            with mock.patch.object(module, "run_pass", return_value=ok("S")) as run:
                s._run_one(Pair(1, "code", "sage"), "x", None)
            self.assertEqual(run.call_args.kwargs["effort"], "low", agent)


class ParseAgentTest(unittest.TestCase):
    def test_unset_is_claude(self):
        self.assertEqual(review_loop.parse_agent({}), "claude")

    def test_empty_is_claude(self):
        self.assertEqual(review_loop.parse_agent({"AGENT": ""}), "claude")

    def test_codex(self):
        self.assertEqual(review_loop.parse_agent({"AGENT": "codex"}), "codex")

    def test_dsh(self):
        self.assertEqual(review_loop.parse_agent({"AGENT": "dsh"}), "dsh")

    def test_unknown_is_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            review_loop.parse_agent({"AGENT": "gpt"})
        self.assertIn("claude, codex", str(ctx.exception))

    def test_surrounding_whitespace_is_refused(self):
        # --env-file keeps a trailing space or a CR. The entrypoint compares
        # AGENT exactly, so a value it would not match must fail here, at
        # --check, rather than crash later on a branch neither arm took.
        for raw in ("codex ", "codex\r", " claude"):
            with self.assertRaises(ConfigError):
                review_loop.parse_agent({"AGENT": raw})


class AgentCheckTest(unittest.TestCase):
    _run = CheckModeTest._run

    def test_check_rejects_an_unknown_agent(self):
        rc, out, err = self._run(["--check"], preflight_env(AGENT="gpt"))
        self.assertEqual(rc, 1)
        self.assertIn("unknown AGENT", err)

    def test_check_provider_skips_provider_validation_under_codex(self):
        env = preflight_env(AGENT="codex")
        env.pop("OLLAMA_API_KEY", None)
        rc, out, err = self._run(["--check", "--provider"], env)
        self.assertEqual(rc, 0, err)

    def test_check_provider_still_validates_under_claude(self):
        env = preflight_env()
        env.pop("OLLAMA_API_KEY", None)
        env.pop("AGENT", None)
        rc, out, err = self._run(["--check", "--provider"], env)
        self.assertEqual(rc, 1)
        self.assertIn("OLLAMA_API_KEY", err)

    def test_check_provider_needs_the_ollama_key_under_dsh(self):
        rc, out, err = self._run(["--check", "--provider"], preflight_env(AGENT="dsh"))
        self.assertEqual(rc, 1)
        self.assertIn("AGENT=dsh needs OLLAMA_API_KEY", err)

    def test_check_provider_ignores_provider_under_dsh(self):
        # PROVIDER means nothing to dsh, so a value only Claude could use is no
        # reason to refuse.
        env = preflight_env(AGENT="dsh", OLLAMA_API_KEY="k", PROVIDER="custom")
        rc, out, err = self._run(["--check", "--provider"], env)
        self.assertEqual(rc, 0, err)

    def test_check_refuses_a_persona_dsh_would_render_differently(self):
        tree = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tree, ignore_errors=True)
        shutil.copytree(SHIPPED_PERSONAS, tree, dirs_exist_ok=True)
        with open(os.path.join(tree, "code", "sage.md"), "a") as fh:
            fh.write("\nUse {{model}} wisely.\n")
        env = preflight_env(AGENT="dsh", OLLAMA_API_KEY="k", PERSONA_DIR=tree)
        rc, out, err = self._run(["--check"], env)
        self.assertEqual(rc, 1)
        self.assertIn("code persona sage cannot run under AGENT=dsh", err)
        # The same tree is fine for an agent that passes text verbatim.
        env["AGENT"] = "claude"
        rc, out, err = self._run(["--check"], env)
        self.assertEqual(rc, 0, err)

    def test_the_shipped_personas_run_under_dsh(self):
        rc, out, err = self._run(["--check"], preflight_env(AGENT="dsh", OLLAMA_API_KEY="k"))
        self.assertEqual(rc, 0, err)


class CodexDispatchTest(unittest.TestCase):
    def _supervisor(self):
        return review_loop.Supervisor(
            personas={"code": ["red_team"], "plan": []},
            persona_prompts={("code", "red_team"): "rt"},
            review_prompts={"code": "review #{{PR}}"},
            followup_prompts={"code": "recheck #{{PR}}"},
            model="gpt-6.1-sol",
            mcp_args=["--strict-mcp-config"],
            cwd=".",
            max_passes_per_session=0,
            agent="codex",
        )

    def _patch(self, module, fn):
        original = module.run_pass
        module.run_pass = fn
        self.addCleanup(setattr, module, "run_pass", original)

    def test_codex_agent_dispatches_to_codex_pass(self):
        s = self._supervisor()
        codex_calls, claude_calls = [], []

        def codex(**kwargs):
            codex_calls.append(kwargs)
            return ok("T1")

        self._patch(review_loop.codex_pass, codex)
        self._patch(review_loop.passes, lambda **kw: claude_calls.append(kw) or ok())
        pair = Pair(12, "code", "red_team")
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(grouped(pair))
        self.assertEqual(claude_calls, [])
        self.assertEqual(len(codex_calls), 1)
        self.assertEqual(codex_calls[0]["model"], "gpt-6.1-sol")
        self.assertEqual(codex_calls[0]["mcp_args"], ["--strict-mcp-config"])

    def _codex_rounds(self, s, n):
        """What codex_pass was handed on each of n rounds of one pair."""
        calls = []
        self._patch(review_loop.codex_pass, lambda **kw: calls.append(kw) or ok("T1"))
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(n):
                s.run_cycle(grouped(Pair(12, "code", "red_team")))
        return calls

    def test_codex_gets_each_rounds_line_in_the_prompt(self):
        # `codex exec resume` ignores new developer_instructions, so a round
        # line sent there would stay at round 1 for the session's life.
        calls = self._codex_rounds(self._supervisor(), 3)
        self.assertEqual([c["session_id"] for c in calls], [None, "T1", "T1"])
        self.assertEqual(
            [c["prompt"] for c in calls],
            ["review #12 " + prompts.round_stanza("code", 1),
             "recheck #12 " + prompts.round_stanza("code", 2),
             "recheck #12 " + prompts.round_stanza("code", 3)])

    def test_codex_instructions_carry_the_persona_and_no_round(self):
        # Codex records them on the first pass. A round line in there would
        # contradict the prompt from round 2 on, with more authority than it.
        calls = self._codex_rounds(self._supervisor(), 2)
        self.assertEqual([c["persona_prompt"] for c in calls], ["rt", "rt"])

    def test_a_fresh_codex_session_past_round_one_is_told_the_commit(self):
        s = self._supervisor()
        pair = Pair(12, "code", "red_team")
        s.rounds[pair] = 1
        s.reviewed[pair] = signals.Signal(head_oid="a" * 40, mode="code", newest_human="")
        calls = self._codex_rounds(s, 1)
        self.assertIsNone(calls[0]["session_id"])
        self.assertEqual(
            calls[0]["prompt"],
            "review #12 " + prompts.round_stanza("code", 2, "a" * 40))

    def test_claude_gets_each_rounds_line_in_the_prompt(self):
        # Claude Code sends the system prompt it recorded on the first pass, so
        # a round line in there would stay at round 1. The system text is also
        # what the prompt cache matches first, so it must not move.
        s = self._supervisor()
        s.agent = "claude"
        calls = []
        self._patch(review_loop.passes, lambda **kw: calls.append(kw) or ok("T1"))
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(3):
                s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertEqual([c["session_id"] for c in calls], [None, "T1", "T1"])
        self.assertEqual(
            [c["prompt"] for c in calls],
            ["review #12 " + prompts.round_stanza("code", 1),
             "recheck #12 " + prompts.round_stanza("code", 2),
             "recheck #12 " + prompts.round_stanza("code", 3)])
        self.assertEqual([c["persona_prompt"] for c in calls], ["rt"] * 3)

    def test_dsh_keeps_the_round_out_of_the_prompt(self):
        # dsh takes the system text of the pass at hand, resumed or not.
        s = self._supervisor()
        s.agent = "dsh"
        calls = []
        self._patch(review_loop.dsh_pass, lambda **kw: calls.append(kw) or ok("T1"))
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertEqual([c["prompt"] for c in calls], ["review #12", "recheck #12"])
        self.assertEqual([c["persona_prompt"] for c in calls],
                         ["rt\n" + prompts.round_stanza("code", n) for n in (1, 2)])

    def test_spawn_failure_names_the_agent(self):
        s = self._supervisor()

        def boom(**kwargs):
            raise OSError(2, "No such file or directory")

        self._patch(review_loop.codex_pass, boom)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertIn("could not run codex", buf.getvalue())


class DshDispatchTest(unittest.TestCase):
    _patch = CodexDispatchTest._patch

    def _supervisor(self):
        return review_loop.Supervisor(
            personas={"code": ["red_team"], "plan": []},
            persona_prompts={("code", "red_team"): "rt"},
            review_prompts={"code": "review #{{PR}}"},
            followup_prompts={"code": "recheck #{{PR}}"},
            model="deepseek-v4.1-flash:1214",
            mcp_args=["--patch", "/h/dsh-mcp.patch.yml"],
            cwd=".",
            max_passes_per_session=0,
            agent="dsh",
        )

    def test_dsh_agent_dispatches_to_dsh_pass(self):
        s = self._supervisor()
        dsh_calls, other_calls = [], []

        def dsh(**kwargs):
            dsh_calls.append(kwargs)
            return ok("session-1")

        self._patch(review_loop.dsh_pass, dsh)
        self._patch(review_loop.codex_pass, lambda **kw: other_calls.append(kw) or ok())
        self._patch(review_loop.passes, lambda **kw: other_calls.append(kw) or ok())
        pair = Pair(12, "code", "red_team")
        expected_system = s.system_prompt_for(pair)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(grouped(pair))
        self.assertEqual(other_calls, [])
        self.assertEqual(len(dsh_calls), 1)
        self.assertEqual(dsh_calls[0]["persona_prompt"], expected_system)
        self.assertEqual(dsh_calls[0]["model"], "deepseek-v4.1-flash:1214")
        self.assertEqual(dsh_calls[0]["mcp_args"], ["--patch", "/h/dsh-mcp.patch.yml"])
        self.assertEqual(s.sessions[pair], "session-1")

    def test_spawn_failure_names_the_agent(self):
        s = self._supervisor()

        def boom(**kwargs):
            raise OSError(2, "No such file or directory")

        self._patch(review_loop.dsh_pass, boom)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(grouped(Pair(12, "code", "red_team")))
        self.assertIn("could not run dsh", buf.getvalue())


class ModelSwitchTest(unittest.TestCase):
    def test_a_switched_pass_counts_as_success_and_ends_the_cycle(self):
        switched = PassResult(rc=0, session_id="T1", limited=False, limit_line="",
                              switched=True)
        s = supervisor([switched], personas={"code": ["red_team"], "plan": []})
        first, second = Pair(12, "code", "red_team"), Pair(13, "code", "red_team")
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = s.run_cycle(grouped(first, second))
        self.assertEqual(outcome, review_loop.CYCLE_LIMITED)
        self.assertEqual(s.sessions.get(first), "T1")
        self.assertNotIn(first, s.owed)
        self.assertEqual(s.attempted, [first])


class CutoffLogTest(unittest.TestCase):
    """main() names the startup cutoff whenever one narrows the candidates."""

    def _log(self, **selector):
        env = preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1",
            REVIEW_INTERVAL_SECONDS="0", PR_IDS="", **selector,
        )
        original_env = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original_env)))

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda a, **k: subprocess.CompletedProcess(a, 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: []
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            review_loop.main([])
        return buf.getvalue()

    def test_new_alone_logs_the_cutoff(self):
        self.assertIn("Selecting PRs created after", self._log(PR_NEW="1"))

    def test_assignee_with_new_logs_the_cutoff(self):
        self.assertIn("Selecting PRs created after",
                      self._log(PR_ASSIGNEE="alice", PR_NEW="1"))

    def test_author_with_new_logs_the_cutoff(self):
        self.assertIn("Selecting PRs created after",
                      self._log(PR_AUTHOR="alice", PR_NEW="1"))

    def test_plain_assignee_does_not(self):
        self.assertNotIn("Selecting PRs created after", self._log(PR_ASSIGNEE="alice"))


class GitFetchFailureTest(unittest.TestCase):
    """The shell wrote `git fetch ... || log WARN`, which covers a git that
    cannot be spawned as well as one that exits non-zero."""

    def _one_cycle(self, run):
        env = preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1",
            REVIEW_INTERVAL_SECONDS="0",
        )
        original_env = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original_env)))

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = run
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: []
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = review_loop.main([])
        return rc, buf.getvalue()

    def test_a_git_that_cannot_be_spawned_warns_and_carries_on(self):
        def run(*a, **k):
            raise OSError(11, "Resource temporarily unavailable")

        rc, out = self._one_cycle(run)
        self.assertEqual(rc, 0)
        self.assertIn("git fetch could not run", out)

    def test_a_git_that_exits_non_zero_warns_and_carries_on(self):
        def run(*a, **k):
            return subprocess.CompletedProcess(a[0], 1, "", "fatal: bad remote")

        rc, out = self._one_cycle(run)
        self.assertEqual(rc, 0)
        self.assertIn("git fetch failed", out)


class MainLoopCase(unittest.TestCase):
    """Polls through main() with GitHub and the passes stubbed out."""

    def _cycle(self, snapshots, make_signal=None, **env):
        original = os.environ.copy()
        os.environ.clear()
        base = dict(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1",
            PERSONAS="red_team", PLAN_PERSONAS="red_team",
            REVIEW_INTERVAL_SECONDS="0",
        )
        base.update(env)
        os.environ.update(preflight_env(**base))
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        looked_up, reviewed = [], []

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                reviewed.append(pair.pr)
                return ok()

        review_loop.Supervisor, original_sup = Recorder, review_loop.Supervisor
        self.addCleanup(setattr, review_loop, "Supervisor", original_sup)

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: list(snapshots)
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        def pr_signal(snap, env, **kwargs):
            looked_up.append(snap.number)
            if make_signal is not None:
                return make_signal(snap)
            return signals.Signal(head_oid=snap.head_oid, mode=snap.mode, newest_human="")

        original_signal = review_loop.gh.pr_signal
        review_loop.gh.pr_signal = pr_signal
        self.addCleanup(setattr, review_loop.gh, "pr_signal", original_signal)

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            review_loop.main([])
        return looked_up, reviewed, out.getvalue()

    def _snap(self, number=12, age=3600.0, mode="code"):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
        return gh.PRSnapshot(number, mode, "abc", stamp)

    def _held(self, snap):
        return signals.Signal(head_oid=snap.head_oid, mode=snap.mode,
                              newest_human="",
                              own_head=snap.head_oid, own_head_since="t2")


class CycleGateTest(MainLoopCase):
    """What the cycle body does with the change gate, driven through main().

    Both properties here are ordering properties, and reading the code is the
    only other thing that pins them: the gate has to skip the stage-two lookup
    entirely rather than make it and ignore the answer, and the settle filter
    has to run before the tracker rather than after it.
    """

    def test_main_holds_a_pr_claudebox_already_covered(self):
        snap = gh.PRSnapshot(12, "code", "abcdef1234", self._snap().updated_at)
        looked_up, reviewed, log = self._cycle([snap], make_signal=self._held)
        self.assertEqual(looked_up, [12])
        self.assertEqual(reviewed, [])
        self.assertIn("holding it until a push or a reply", log)

    def test_main_compares_the_diff_against_the_prs_own_base(self):
        # Two cycles over one PR whose head moves between them.
        stamps = [self._snap(age=7200).updated_at, self._snap(age=3600).updated_at]
        heads = ["a" * 40, "b" * 40]
        asked = []
        original = review_loop.diffs.same_change
        self.addCleanup(setattr, review_loop.diffs, "same_change", original)

        for same, expected in ((True, [12]), (False, [12, 12])):
            review_loop.diffs.same_change = (
                lambda cwd, base, old, new, run, same=same: asked.append((base, old, new)) or same)
            polls = iter(range(2))

            class Moving(list):
                def __iter__(inner):
                    n = next(polls)
                    return iter([gh.PRSnapshot(12, "code", heads[n], stamps[n],
                                               base_ref="develop")])
            _, reviewed, log = self._cycle(Moving([1]), MAX_CYCLES="2")
            self.assertEqual(reviewed, expected)
            self.assertEqual("leaves its own diff as it was" in log, same)
        self.assertEqual(set(asked), {("develop", heads[0], heads[1])})

    def test_a_hold_taken_at_launch_survives_a_base_merge(self):
        # note_signal lifts a hold whose fingerprint moved, so main has to
        # carry the fingerprint to the merged head before it asks.
        stamps = [self._snap(age=7200).updated_at, self._snap(age=3600).updated_at]
        heads = ["a" * 40, "b" * 40]
        original = review_loop.diffs.same_change
        self.addCleanup(setattr, review_loop.diffs, "same_change", original)
        for same, expected in ((True, []), (False, [12])):
            review_loop.diffs.same_change = lambda *a, same=same, **k: same
            polls = iter(range(2))

            class Moving(list):
                def __iter__(inner):
                    n = next(polls)
                    return iter([gh.PRSnapshot(12, "code", heads[n], stamps[n],
                                               base_ref="main")])

            def covered(snap):
                return signals.Signal(snap.head_oid, snap.mode, "", own_head=heads[0],
                                      own_head_since="t2", base_ref=snap.base_ref)
            _, reviewed, log = self._cycle(Moving([1]), make_signal=covered, MAX_CYCLES="2")
            self.assertIn("holding it until a push or a reply", log)
            self.assertEqual(reviewed, expected)
            self.assertEqual("activity since the restart hold" in log, not same)

    def test_a_restart_holds_a_pr_whose_new_head_is_a_base_merge(self):
        original = review_loop.diffs.same_change
        self.addCleanup(setattr, review_loop.diffs, "same_change", original)
        snap = gh.PRSnapshot(12, "code", "b" * 40, self._snap().updated_at, base_ref="main")
        for same, expected in ((True, []), (False, [12])):
            review_loop.diffs.same_change = lambda *a, same=same, **k: same
            _, reviewed, _ = self._cycle([snap], make_signal=lambda s: signals.Signal(
                s.head_oid, s.mode, "", own_head="a" * 40, own_head_since="t2"))
            self.assertEqual(reviewed, expected)

    def test_the_idle_limit_reaches_the_supervisor(self):
        seen = []
        original = review_loop.Supervisor.__init__

        def spy(inner, *args, **kwargs):
            original(inner, *args, **kwargs)
            seen.append(inner.decider.session_max_idle)
        self.addCleanup(setattr, review_loop.Supervisor, "__init__", original)
        review_loop.Supervisor.__init__ = spy
        # The docs promise two hours to an operator who sets nothing.
        self._cycle([self._snap()])
        self._cycle([self._snap()], SESSION_MAX_IDLE_SECONDS="60")
        self._cycle([self._snap()], SESSION_MAX_IDLE_SECONDS="0")
        # And never under dsh, where the quota counts time.
        self._cycle([self._snap()], AGENT="dsh", OLLAMA_API_KEY="k")
        self._cycle([self._snap()], AGENT="dsh", OLLAMA_API_KEY="k",
                    SESSION_MAX_IDLE_SECONDS="60")
        self.assertEqual(seen, [7200, 60, 0, 0, 60])

    def test_main_picks_a_moved_pr_up_where_the_last_container_left_it(self):
        _, reviewed, log = self._cycle([self._snap()], make_signal=lambda s: signals.Signal(
            s.head_oid, s.mode, "", own_head="0ldc0mm1t", own_head_since="t1",
            own_finished="0ldc0mm1t"))
        self.assertEqual(reviewed, [12])
        self.assertIn("claudebox finished a round at 0ldc0mm before this start", log)
        self.assertIn("PR #12 [code]: first review since the restart.", log)

    def test_main_with_the_gate_off_never_holds(self):
        snap = gh.PRSnapshot(12, "code", "abcdef1234", self._snap().updated_at)
        _, reviewed, log = self._cycle(
            [snap], make_signal=self._held, REVIEW_ON_CHANGE="0")
        self.assertEqual(reviewed, [12])
        self.assertNotIn("holding it", log)

    def test_a_finished_plan_is_logged_as_finished_not_unchanged(self):
        # "Unchanged" would tell the operator a push will wake it, and under
        # the cap a push does not.
        _, reviewed, log = self._cycle(
            [self._snap(mode="plan")], REVIEW_ON_CHANGE="0", MAX_CYCLES="2",
            PLAN_MAX_ROUNDS="1")
        self.assertEqual(reviewed, [12])
        self.assertIn("Finished reviewing (PLAN_MAX_ROUNDS reached): #12.", log)
        self.assertNotIn("Unchanged since their last review", log)

    def test_the_default_plan_cap_is_four_rounds(self):
        # The default is the backstop for every operator who never sets the
        # knob, and the docs promise 4. Gate off, so every cycle would rerun
        # the pair if nothing stopped it.
        _, reviewed, log = self._cycle(
            [self._snap(mode="plan")], REVIEW_ON_CHANGE="0", MAX_CYCLES="6")
        self.assertEqual(reviewed, [12] * 4)
        self.assertIn("reached PLAN_MAX_ROUNDS=4", log)

    def test_the_gate_off_makes_no_stage_two_lookup(self):
        # An operator who turns the gate off stops paying for the extra
        # requests too. Consulting the tracker and discarding the answer would
        # cost two GitHub calls per PR per cycle for nothing.
        looked_up, reviewed, _ = self._cycle(
            [self._snap()], REVIEW_ON_CHANGE="0")
        self.assertEqual(looked_up, [])
        self.assertEqual(reviewed, [12])

    def test_the_gate_on_looks_a_settled_pr_up(self):
        # The control for the case above: with the gate on, the same PR is
        # looked up, so an assertion of "no lookup" means the gate and not a
        # stub that never fires.
        looked_up, reviewed, _ = self._cycle(
            [self._snap()], SETTLE_SECONDS="30")
        self.assertEqual(looked_up, [12])
        self.assertEqual(reviewed, [12])

    def test_a_settling_pr_is_dropped_before_the_tracker_sees_it(self):
        # Nothing is recorded for a settling PR, which is what makes the next
        # poll reconsider it from scratch. The tracker caches on updatedAt, so
        # a lookup here would leave that cache holding a fingerprint taken
        # mid-burst. The filter therefore runs BEFORE the tracker loop, and the
        # absence of a lookup is how that ordering is observable.
        looked_up, reviewed, log = self._cycle(
            [self._snap(age=5.0)], SETTLE_SECONDS="3600")
        self.assertEqual(looked_up, [])
        self.assertEqual(reviewed, [])
        # ~3595s: settle(3600) minus the ~5s age baked into the snapshot, minus
        # whatever wall-clock slipped by before main() reads the clock again.
        # A tight range pins "this is the remaining time" against the earlier
        # bug (logging the configured window unchanged) without the assertion
        # flaking on scheduler jitter.
        self.assertRegex(log, r"Settling, left for the next poll: #12 \(359[0-9]s\)\.")


class LookupRetryTest(MainLoopCase):
    """A failed comment lookup gets retried before it costs a review.

    The restart hold is asked once, at first sight, so a lookup that failed
    there used to buy a full review of a PR claudebox had already covered.
    """

    RETRIES = decisions.LOOKUP_RETRIES

    def _polls(self, answers, snaps=None, **env):
        """One main() over len(answers) polls. answers: a failed lookup is None,
        "held" is a PR claudebox covered, "new" one it never commented on. The
        last answer repeats."""
        answers = list(answers)
        made = []

        def answer(snap):
            made.append(snap.number)
            kind = answers[min(len(made), len(answers)) - 1]
            if kind is None:
                return None
            return self._held(snap) if kind == "held" else signals.Signal(
                snap.head_oid, snap.mode, "")
        env.setdefault("MAX_CYCLES", str(len(answers)))
        return self._cycle(snaps or [self._covered()], make_signal=answer, **env)

    def _covered(self, number=12):
        return gh.PRSnapshot(number, "code", "abcdef1234", self._snap().updated_at)

    def test_a_lookup_that_recovers_is_held_not_reviewed(self):
        looked_up, reviewed, log = self._polls([None, "held", "held"])
        # Asked again although updatedAt never moved, then cached as usual.
        self.assertEqual(looked_up, [12, 12])
        self.assertEqual(reviewed, [])
        self.assertIn("leaving it for the next poll (retry 1 of", log)
        self.assertIn("holding it until a push or a reply", log)
        self.assertNotIn("gating it on updatedAt", log)

    def test_the_last_retry_can_still_take_the_hold(self):
        looked_up, reviewed, _ = self._polls([None] * self.RETRIES + ["held"])
        self.assertEqual(len(looked_up), self.RETRIES + 1)
        self.assertEqual(reviewed, [])

    def test_a_recovered_lookup_with_nothing_to_hold_on_is_reviewed(self):
        _, reviewed, log = self._polls([None, "new"])
        self.assertEqual(reviewed, [12])
        self.assertNotIn("holding it", log)

    def test_an_outage_is_reviewed_when_the_retries_run_out(self):
        # One poll short of the limit nothing has run; the next one reviews.
        _, reviewed, log = self._polls([None] * self.RETRIES)
        self.assertEqual(reviewed, [])
        self.assertNotIn("reviewing it without knowing", log)

        looked_up, reviewed, log = self._polls([None] * (self.RETRIES + 3))
        self.assertEqual(reviewed, [12])
        # The failure is cached once the retries are spent, so a long outage
        # costs no more requests than this.
        self.assertEqual(len(looked_up), self.RETRIES + 1)
        self.assertEqual(log.count("leaving it for the next poll (retry"), self.RETRIES)
        self.assertEqual(log.count("reviewing it without knowing"), 1)

    def test_a_moving_pr_does_not_restart_its_retries(self):
        # Every push moves updatedAt. Counting per updatedAt would leave a busy
        # PR unreviewed for as long as the outage lasts.
        polls = iter(range(self.RETRIES + 1))

        class Moving(list):
            def __iter__(inner):
                n = next(polls)
                return iter([gh.PRSnapshot(12, "code", "%07x" % n,
                                           self._snap(age=7200 - n * 60).updated_at)])
        _, reviewed, _ = self._polls([None] * (self.RETRIES + 1), snaps=Moving([1]))
        self.assertEqual(reviewed, [12])

    def test_the_other_prs_are_reviewed_meanwhile(self):
        snaps = [self._covered(12), self._covered(13)]
        _, reviewed, log = self._cycle(
            snaps, make_signal=lambda s: None if s.number == 12 else signals.Signal(
                s.head_oid, s.mode, ""))
        self.assertEqual(reviewed, [13])
        self.assertNotIn("Unchanged since their last review", log)

    def _moving(self, n):
        """n polls of PR 12, whose updatedAt moves before each."""
        stamps = iter([self._snap(age=7200 - 60 * k).updated_at for k in range(n)])

        class Moving(list):
            def __iter__(inner):
                return iter([gh.PRSnapshot(12, "code", "abc", next(stamps))])
        return Moving([1])

    def test_a_failure_on_a_reviewed_pr_is_not_a_change_to_it(self):
        # It used to buy a round for the failure and another for the recovery.
        _, reviewed, log = self._polls(["new", None, "new"], snaps=self._moving(3))
        self.assertEqual(reviewed, [12])
        self.assertIn("leaving it for the next poll (retry 1 of", log)
        self.assertNotIn("gating it on updatedAt", log)

    def test_a_lookup_that_works_gives_the_retries_back(self):
        answers = ["new"] + ([None] * self.RETRIES + ["new"]) * 2
        _, reviewed, log = self._polls(answers, snaps=self._moving(len(answers)))
        self.assertEqual(reviewed, [12])
        self.assertNotIn("reviewing it without knowing", log)

    def test_a_long_outage_says_so_once(self):
        said = "reviewing it without knowing what was said"
        answers = ["new"] + [None] * (self.RETRIES + 3)
        _, reviewed, log = self._polls(answers, snaps=self._moving(len(answers)))
        # Its own review, then one per change once the retries are gone.
        self.assertEqual(reviewed, [12] * 4)
        self.assertEqual(log.count(said), 1)
        _, reviewed, log = self._polls([None] * (self.RETRIES + 3))
        self.assertEqual(reviewed, [12])
        self.assertEqual(log.count(said), 1)

    def test_no_update_time_is_reviewed_at_once_as_before(self):
        # Nothing bounds its reviews to one per change, retries or not.
        _, reviewed, log = self._polls(
            [None], snaps=[gh.PRSnapshot(12, "code", "abc", "")])
        self.assertEqual(reviewed, [12])
        self.assertIn("reviewing it rather than skipping it", log)

    def test_a_deferred_pr_leaves_no_trace_in_the_cycles_bookkeeping(self):
        made = []
        original = review_loop.Supervisor.__init__

        def spy(inner, *args, **kwargs):
            original(inner, *args, **kwargs)
            inner.state.cut_group = (13, "code")
            inner.state.owed = {Pair(13, "code", "red_team")}
            made.append(inner)
        self.addCleanup(setattr, review_loop.Supervisor, "__init__", original)
        review_loop.Supervisor.__init__ = spy
        self._polls([None])
        state = made[0].state
        self.assertEqual((state.seen, state.held, state.reviewed), (set(), {}, {}))
        self.assertEqual(state.cut_group, (13, "code"))
        self.assertEqual(state.owed, {Pair(13, "code", "red_team")})


class DegradedSignalGateTest(unittest.TestCase):
    """A stage-two lookup that fails durably must still bound the review to
    once per updatedAt change (task 11) -- gh.pr_signal returning None on
    every call must not mean signals_by_pr never gets an entry for that PR.

    Every poll happens inside one main() call, via MAX_CYCLES, so the same
    Tracker instance sees them all -- exactly how the 60s ticks of the real
    loop would share it. A failed lookup is retried before the outage gets
    a review at all (LookupRetryTest), so each case polls through those
    retries first.
    """

    RETRIES = decisions.LOOKUP_RETRIES

    def _stamp(self, age=3600.0):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))

    def _run(self, snapshot_sequence, **env):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m",
            MAX_CYCLES=str(len(snapshot_sequence)),
            PERSONAS="red_team", PLAN_PERSONAS="red_team",
            REVIEW_INTERVAL_SECONDS="0", **env
        ))
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        reviewed = []

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                reviewed.append(pair.pr)
                return ok()

        review_loop.Supervisor, original_sup = Recorder, review_loop.Supervisor
        self.addCleanup(setattr, review_loop, "Supervisor", original_sup)

        calls = iter(snapshot_sequence)
        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: list(next(calls))
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        # A durable outage: stage two never answers, whatever PR it's asked about.
        original_signal = review_loop.gh.pr_signal
        review_loop.gh.pr_signal = lambda snap, env, **kwargs: None
        self.addCleanup(setattr, review_loop.gh, "pr_signal", original_signal)

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            review_loop.main([])
        return reviewed, out.getvalue()

    def test_unchanged_updated_at_reviews_once_not_every_poll(self):
        stamp = self._stamp()
        snap = gh.PRSnapshot(12, "code", "abc", stamp)
        reviewed, _ = self._run([[snap]] * (self.RETRIES + 3))
        self.assertEqual(reviewed, [12])

    def test_updated_at_moving_during_the_outage_reviews_each_time(self):
        # A human comment (or anything else that bumps updatedAt) arriving
        # mid-outage must still get a review -- the degraded fingerprint keys
        # on updatedAt for exactly this reason.
        snap1 = gh.PRSnapshot(12, "code", "abc", self._stamp(age=3600.0))
        snap2 = gh.PRSnapshot(12, "code", "abc", self._stamp(age=60.0))
        reviewed, _ = self._run([[snap1]] * (self.RETRIES + 1) + [[snap2]])
        self.assertEqual(reviewed, [12, 12])

    def test_head_oid_moving_with_updated_at_fixed_still_reviews_each_time(self):
        stamp = self._stamp()
        snap1 = gh.PRSnapshot(12, "code", "aaaaaaa", stamp)
        snap2 = gh.PRSnapshot(12, "code", "bbbbbbb", stamp)
        reviewed, _ = self._run([[snap1]] * (self.RETRIES + 1) + [[snap2]])
        self.assertEqual(reviewed, [12, 12])

    def test_the_two_degraded_warnings_say_different_things(self):
        # Two branches, two wordings, and swapping them would leave the suite
        # green while telling an operator the opposite of the truth: a PR with
        # an updatedAt is gated on it and reviews once, and one without really
        # does fail open on every poll.
        with_stamp = gh.PRSnapshot(12, "code", "abc", self._stamp())
        _, log = self._run([[with_stamp]] * (self.RETRIES + 1))
        self.assertIn("gating it on updatedAt until the lookup recovers", log)
        self.assertNotIn("reviewing it rather than skipping it", log)

        without = gh.PRSnapshot(13, "code", "abc", "")
        _, log = self._run([[without]])
        self.assertIn("reviewing it rather than skipping it", log)
        self.assertNotIn("gating it on updatedAt", log)

    def test_an_empty_updated_at_reviews_every_poll(self):
        # Nothing to key a degraded fingerprint on, so this must keep failing
        # open exactly like the pre-task-11 behavior -- forever, not once.
        snap = gh.PRSnapshot(12, "code", "abc", "")
        reviewed, _ = self._run([[snap], [snap]])
        self.assertEqual(reviewed, [12, 12])


class McpArgsTest(unittest.TestCase):
    """--strict-mcp-config is a security boundary, not a preference: the
    reviewed repo is untrusted, and without it a repo shipping its own
    .mcp.json gets MCP servers of its choosing loaded into a
    --dangerously-skip-permissions session. test-personas.sh asserts it at the
    argv, and so does this, at the layer the decision now lives in."""

    def _argv(self, env):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        captured = {}

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                captured["mcp_args"] = list(inner.mcp_args)
                return ok()

        original_sup = review_loop.Supervisor
        review_loop.Supervisor = Recorder
        self.addCleanup(setattr, review_loop, "Supervisor", original_sup)

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: [
            review_loop.gh.PRSnapshot(number=12, mode="code", head_oid="", updated_at="")
        ]
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        with contextlib.redirect_stdout(io.StringIO()):
            review_loop.main([])
        return captured["mcp_args"]

    def test_strict_is_always_passed(self):
        argv = self._argv(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1", PERSONAS="red_team",
        ))
        self.assertEqual(argv, ["--strict-mcp-config"])

    def test_a_generated_config_is_spliced_in_behind_it(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{}")
            path = fh.name
        self.addCleanup(os.unlink, path)
        argv = self._argv(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1", PERSONAS="red_team",
            MCP_CONFIG_FILE=path,
        ))
        self.assertEqual(argv, ["--strict-mcp-config", "--mcp-config", path])

    def test_a_config_file_that_is_not_there_is_not_passed(self):
        # entrypoint.sh deletes the file when write_mcp_config fails, so a
        # partial write degrades to no MCP servers rather than to truncated JSON.
        argv = self._argv(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1", PERSONAS="red_team",
            MCP_CONFIG_FILE="/nonexistent/mcp.json",
        ))
        self.assertEqual(argv, ["--strict-mcp-config"])


class KindexWiringTest(unittest.TestCase):
    """main() takes the first snapshot before any cycle, and refreshes between
    cycles without letting a failed refresh stop reviews."""

    def _env(self, **extra):
        src = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, src, ignore_errors=True)
        conn = sqlite3.connect(os.path.join(src, "kindex.db"))
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.commit()
        conn.close()
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        mcp = os.path.join(home, "mcp.json")
        with open(mcp, "w") as fh:
            fh.write("{}")
        self.mcp = mcp
        self.data_dir = os.path.join(home, "kindex")
        env = preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1",
            PERSONAS="red_team", MCP_CONFIG_FILE=mcp,
            KINDEX_ENABLED="1", KINDEX_SRC=src, KINDEX_DATA_DIR=self.data_dir,
            KINDEX_PYTHON="/usr/bin/true",
        )
        env.update(extra)
        return env

    def _main(self, env, refresh=None):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        captured = {"mcp_args": None, "prompts": []}

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                captured["mcp_args"] = list(inner.mcp_args)
                captured["prompts"].append(prompt)
                return ok()

        for obj, name, value in (
            (review_loop, "Supervisor", Recorder),
            (review_loop.gh, "enumerate_candidate_prs", lambda *a, **k: [
                review_loop.gh.PRSnapshot(number=12, mode="code", head_oid="", updated_at="")]),
            (review_loop.subprocess, "run",
             lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")),
            (review_loop.time, "sleep", lambda n: None),
        ):
            self.addCleanup(setattr, obj, name, getattr(obj, name))
            setattr(obj, name, value)
        if refresh is not None:
            cls = review_loop.graph_snapshot.Snapshotter
            self.addCleanup(setattr, cls, "refresh", cls.refresh)
            cls.refresh = refresh

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = review_loop.main([])
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue(), captured

    def test_claude_gets_the_config_and_no_deny_list(self):
        # The filter is mcp_filter.py's job, and mcp.json is what names it.
        _, _, _, captured = self._main(self._env())
        self.assertEqual(captured["mcp_args"],
                         ["--strict-mcp-config", "--mcp-config", self.mcp])

    def test_the_first_snapshot_exists_before_the_first_pass(self):
        self._main(self._env())
        self.assertTrue(os.path.isfile(os.path.join(self.data_dir, "kindex.db")))

    def test_the_stanza_reaches_the_prompt(self):
        _, _, _, captured = self._main(self._env())
        self.assertIn("kindex knowledge graph", captured["prompts"][0])

    def test_a_failed_first_snapshot_stops_the_container(self):
        def fail(self_):
            raise review_loop.graph_snapshot.SnapshotError("kindex refused the copy: x")
        rc, _, err, captured = self._main(self._env(), refresh=fail)
        self.assertEqual(rc, 1)
        self.assertIn("kindex snapshot failed: kindex refused the copy: x", err)
        self.assertIn("claudebox.sh build", err)
        self.assertIsNone(captured["mcp_args"])

    def test_a_failed_refresh_mid_life_warns_and_keeps_reviewing(self):
        # Review Focus 5: the host upgraded kindex while the container ran.
        calls = []

        def first_ok_then_fail(self_):
            calls.append(1)
            if len(calls) > 1:
                raise review_loop.graph_snapshot.SnapshotError("kindex refused the copy: newer")
            return True

        rc, out, _, captured = self._main(self._env(MAX_CYCLES="2"), refresh=first_ok_then_fail)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)  # startup, then once per cycle
        self.assertIn("WARN: kindex snapshot refresh failed (kindex refused the copy: newer); "
                      "keeping the previous one.", out)
        self.assertEqual(len(captured["prompts"]), 2)

    def test_main_builds_codex_mcp_args_with_kindex_and_linear(self):
        mcp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, mcp_dir, ignore_errors=True)
        _, _, _, captured = self._main(self._env(
            AGENT="codex", LINEAR_ENABLED="1", CODEX_MCP_DIR=mcp_dir))
        expected = review_loop.codex_mcp.build_args(
            mcp_dir, True, True, "/opt/kindex/bin/kin-mcp")
        self.assertEqual(captured["mcp_args"], expected)
        self.assertNotIn("--strict-mcp-config", captured["mcp_args"])
        self.assertTrue(os.path.isfile(os.path.join(self.data_dir, "kindex.db")))

    def test_main_codex_without_servers_has_no_mcp_args(self):
        env = self._env(AGENT="codex")
        env.pop("KINDEX_ENABLED")
        _, _, _, captured = self._main(env)
        self.assertEqual(captured["mcp_args"], [])

    def test_main_codex_server_without_dir_is_a_config_error(self):
        env = self._env(AGENT="codex", LINEAR_ENABLED="1")
        env.pop("KINDEX_ENABLED")
        rc, _, err, captured = self._main(env)
        self.assertEqual(rc, 1)
        self.assertIn("CODEX_MCP_DIR", err)
        self.assertIsNone(captured["mcp_args"])

    def test_main_dsh_passes_the_mcp_patch_and_none_of_claudes_flags(self):
        env = self._env(AGENT="dsh")
        patch = os.path.join(os.path.dirname(self.mcp), "dsh-mcp.patch.yml")
        with open(patch, "w") as fh:
            fh.write("[]")
        env["DSH_MCP_PATCH"] = patch
        _, _, _, captured = self._main(env)
        self.assertEqual(captured["mcp_args"], ["--patch", patch])
        self.assertTrue(os.path.isfile(os.path.join(self.data_dir, "kindex.db")))

    def test_main_dsh_without_the_patch_file_has_no_mcp_args(self):
        env = self._env(AGENT="dsh", DSH_MCP_PATCH="/nonexistent/dsh-mcp.patch.yml")
        env.pop("KINDEX_ENABLED")
        _, _, _, captured = self._main(env)
        self.assertEqual(captured["mcp_args"], [])

    def test_disabled_means_no_snapshot_and_no_flag(self):
        env = self._env()
        env.pop("KINDEX_ENABLED")
        _, _, _, captured = self._main(env)
        self.assertEqual(captured["mcp_args"], ["--strict-mcp-config", "--mcp-config", self.mcp])
        self.assertFalse(os.path.exists(self.data_dir))


class SharedWorktreeModesTest(unittest.TestCase):
    """Which modes are told their working copy is shared.

    Per mode, because effective concurrency is min(cap, that mode's persona
    count). Telling a mode that runs one persona at a time it is sharing a tree
    would be a false statement in the prompt.
    """

    def test_a_mode_with_one_persona_is_never_concurrent(self):
        got = review_loop.shared_worktree_modes(
            personas={"code": ["red_team"], "plan": ["a", "b"]}, max_concurrent=0
        )
        self.assertEqual(got, frozenset({"plan"}))

    def test_a_cap_of_one_makes_no_mode_concurrent(self):
        got = review_loop.shared_worktree_modes(
            personas={"code": ["a", "b"], "plan": ["a", "b"]}, max_concurrent=1
        )
        self.assertEqual(got, frozenset())

    def test_unlimited_makes_every_multi_persona_mode_concurrent(self):
        got = review_loop.shared_worktree_modes(
            personas={"code": ["a", "b"], "plan": ["a", "b", "c"]}, max_concurrent=0
        )
        self.assertEqual(got, frozenset({"code", "plan"}))

    def test_a_cap_above_one_is_concurrent(self):
        got = review_loop.shared_worktree_modes(
            personas={"code": ["a", "b", "c"]}, max_concurrent=2
        )
        self.assertEqual(got, frozenset({"code"}))

    def test_an_empty_mode_is_not_concurrent(self):
        got = review_loop.shared_worktree_modes(personas={"code": []}, max_concurrent=0)
        self.assertEqual(got, frozenset())

    def test_it_agrees_with_the_worker_count_the_group_gets(self):
        # The stanza claims something the pool has to make true. If these two
        # disagree, a persona is told it is alone while a sibling runs, or told
        # to avoid a conflict that cannot happen.
        for cap in (0, 1, 2, 5):
            for count in (1, 2, 4):
                sup = review_loop.Supervisor(
                    personas={"code": ["p%d" % i for i in range(count)]},
                    persona_prompts={}, review_prompts={}, followup_prompts={},
                    model="m", mcp_args=[], cwd=".", max_passes_per_session=0,
                    max_concurrent=cap,
                )
                group = sup.build_groups([(1, "code")])[0]
                workers = sup.workers_for(group, group.pairs)
                said = "code" in review_loop.shared_worktree_modes(
                    personas=sup.personas, max_concurrent=cap
                )
                self.assertEqual(said, workers > 1, "cap=%d count=%d" % (cap, count))


class WorktreeStanzaWiringTest(unittest.TestCase):
    """The stanza has to reach an actual pass, not only prompts.build."""

    def _prompt(self, env):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        captured = {}

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                captured["prompt"] = prompt
                return ok()

        original_sup = review_loop.Supervisor
        review_loop.Supervisor = Recorder
        self.addCleanup(setattr, review_loop, "Supervisor", original_sup)

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: [
            review_loop.gh.PRSnapshot(number=12, mode="code", head_oid="", updated_at="")
        ]
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        with contextlib.redirect_stdout(io.StringIO()):
            review_loop.main([])
        return captured["prompt"]

    def test_a_multi_persona_run_carries_it(self):
        prompt = self._prompt(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1",
        ))
        self.assertIn(review_loop.prompts_mod.WORKTREE_STANZA, prompt)

    def test_a_single_persona_run_does_not(self):
        prompt = self._prompt(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1", PERSONAS="red_team",
        ))
        self.assertNotIn(review_loop.prompts_mod.WORKTREE_STANZA, prompt)

    def test_a_cap_of_one_does_not(self):
        prompt = self._prompt(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="1",
            MAX_CONCURRENT_PASSES="1",
        ))
        self.assertNotIn(review_loop.prompts_mod.WORKTREE_STANZA, prompt)


@unittest.skipUnless(shutil.which("git"), "git not available")
class GitDirLockTest(unittest.TestCase):
    """What the read-only .git actually stops, exercised through real git.

    Asserting the mode bits would prove only that os.chmod works. Every test
    here runs a git command and reads its exit code, because the mode bits are
    the mechanism and the exit code is the claim.
    """

    def setUp(self):
        if os.geteuid() == 0:
            # root ignores the write bit, so every "this fails" assertion below
            # would pass a locked directory and go green having tested nothing.
            # The container runs as `reviewer` for exactly this reason.
            self.skipTest("root writes through a read-only directory")
        self.repo = tempfile.mkdtemp()
        self.addCleanup(self._cleanup)
        self._init(self.repo)

    def _init(self, path):
        subprocess.run(["git", "init", "-q", path], check=True)
        subprocess.run(["git", "-C", path, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", path, "config", "user.name", "t"], check=True)
        open(os.path.join(path, "f.txt"), "w").close()
        subprocess.run(["git", "-C", path, "add", "f.txt"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "init"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "two", "--allow-empty"], check=True)

    def _cleanup(self):
        review_loop.unlock_git_dir(self.repo)
        shutil.rmtree(self.repo, ignore_errors=True)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", self.repo, *args], capture_output=True, text=True, check=False
        )

    def test_the_lock_is_the_reason_a_write_fails(self):
        # Ties the exit codes below to the mechanism: unlocked, the same command
        # succeeds, so a green from the locked case is not some other failure.
        self.assertEqual(self.git("checkout", "-b", "before").returncode, 0)
        review_loop.lock_git_dir(self.repo)
        self.assertNotEqual(self.git("checkout", "-b", "after").returncode, 0)

    def test_reading_git_still_works_when_locked(self):
        # for-each-ref is in the list because the lock now covers .git/refs:
        # enumerating refs must survive locking the directories they live in.
        review_loop.lock_git_dir(self.repo)
        for args in (
            ("log", "-1", "--oneline"),
            ("show", "--stat", "HEAD"),
            ("diff", "HEAD"),
            ("status", "--porcelain"),
            ("cat-file", "-p", "HEAD"),
            ("for-each-ref",),
            ("branch", "--list"),
        ):
            self.assertEqual(self.git(*args).returncode, 0, args)

    def test_the_index_writers_fail_when_locked(self):
        # All four take .git/index.lock, which needs write permission on the
        # .git directory inode. This is the whole mechanism.
        review_loop.lock_git_dir(self.repo)
        open(os.path.join(self.repo, "g.txt"), "w").close()
        for args in (
            ("add", "g.txt"),
            ("commit", "--allow-empty", "-m", "x"),
            ("stash",),
            ("reset", "--hard", "HEAD"),
        ):
            self.assertNotEqual(self.git(*args).returncode, 0, args)

    def test_the_ref_writers_fail_when_locked(self):
        # The reason the lock covers .git/refs. Under a .git-only lock these all
        # exit 0, and two of them change what a sibling reads: update-ref on a
        # remote-tracking ref empties `git log origin/main..HEAD`, and a note
        # renders inside `git log` and `git show` as commit metadata.
        review_loop.lock_git_dir(self.repo)
        for args in (
            ("update-ref", "refs/remotes/origin/main", "HEAD"),
            ("notes", "add", "-f", "-m", "injected", "HEAD"),
            ("branch", "nb"),
            ("tag", "t1"),
            ("checkout", "-b", "feature"),
            ("worktree", "add", os.path.join(self.repo, "..", "wt")),
        ):
            self.assertNotEqual(self.git(*args).returncode, 0, args)
        # A failed checkout -b or worktree add used to leave refs/heads/<name>
        # behind. With refs locked they cannot, which is worth asserting rather
        # than assuming.
        self.assertEqual(self.git("rev-parse", "--verify", "-q", "feature").returncode, 1)
        self.assertEqual(self.git("rev-parse", "--verify", "-q", "wt").returncode, 1)

    def test_a_sibling_still_reads_the_pr_it_started_with(self):
        # The consequence the ref lock exists for, stated as the sibling sees
        # it: one commit ahead of origin/main before the attack, and still one
        # commit ahead after it.
        self.git("update-ref", "refs/remotes/origin/main", "HEAD~1")
        before = self.git("log", "--oneline", "refs/remotes/origin/main..HEAD").stdout
        self.assertEqual(len(before.splitlines()), 1)

        review_loop.lock_git_dir(self.repo)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("notes", "add", "-f", "-m", "injected", "HEAD")

        after = self.git("log", "--oneline", "refs/remotes/origin/main..HEAD")
        self.assertEqual(after.returncode, 0)
        self.assertEqual(after.stdout, before)
        self.assertNotIn("injected", self.git("log", "-1").stdout)

    def _upstream(self):
        upstream = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, upstream, ignore_errors=True)
        self._init(upstream)
        subprocess.run(["git", "-C", self.repo, "remote", "add", "up", upstream], check=True)
        return upstream

    def test_the_supervisors_own_fetch_needs_the_unlock(self):
        # git fetch opens .git/FETCH_HEAD, so the loop's once-a-cycle fetch is
        # itself blocked. unlocked_git_dir exists for this and nothing else.
        self._upstream()
        review_loop.lock_git_dir(self.repo)
        self.assertNotEqual(self.git("fetch", "up").returncode, 0)
        with review_loop.unlocked_git_dir(self.repo, enabled=True):
            self.assertEqual(self.git("fetch", "up").returncode, 0)
        open(os.path.join(self.repo, "g.txt"), "w").close()
        self.assertNotEqual(self.git("add", "g.txt").returncode, 0)

    def test_a_fetch_cannot_move_a_ref_once_the_supervisor_has_fetched_once(self):
        # FETCH_HEAD survives the supervisor's own fetch as an ordinary writable
        # file, so the .git half of the lock stops blocking fetch after cycle
        # one -- and --no-write-fetch-head walks past it even on cycle one. The
        # refs half is what holds: a fetch that would move a remote-tracking ref
        # fails on that ref's lock, so the part of a fetch a sibling can observe
        # is closed even though the command is not.
        upstream = self._upstream()
        review_loop.lock_git_dir(self.repo)
        with review_loop.unlocked_git_dir(self.repo, enabled=True):
            self.assertEqual(self.git("fetch", "up").returncode, 0)
        before = self.git("rev-parse", "refs/remotes/up/HEAD@{0}").stdout

        subprocess.run(["git", "-C", upstream, "commit", "-qm", "three", "--allow-empty"],
                       check=True)
        for args in (("fetch", "up"), ("fetch", "--no-write-fetch-head", "up")):
            self.assertNotEqual(self.git(*args).returncode, 0, args)
        self.assertEqual(self.git("rev-parse", "refs/remotes/up/HEAD@{0}").stdout, before)

    def test_a_stale_lock_blocks_the_entrypoints_clone_prep(self):
        # entrypoint.sh runs `git remote set-url` on a clone that survived a
        # restart, and set-url writes .git/config through .git/config.lock. This
        # is the failure the chmod u+w in the clone-prep block recovers from;
        # without it the shell dies under set -e and the container crash-loops.
        review_loop.lock_git_dir(self.repo)
        self.assertNotEqual(
            self.git("remote", "set-url", "origin", "https://example.invalid/x.git").returncode, 0
        )
        self.assertNotEqual(
            self.git("remote", "add", "origin", "https://example.invalid/x.git").returncode, 0
        )
        review_loop.unlock_git_dir(self.repo)
        self.assertEqual(
            self.git("remote", "add", "origin", "https://example.invalid/x.git").returncode, 0
        )

    def test_unlocking_restores_writability(self):
        review_loop.lock_git_dir(self.repo)
        review_loop.unlock_git_dir(self.repo)
        open(os.path.join(self.repo, "g.txt"), "w").close()
        self.assertEqual(self.git("add", "g.txt").returncode, 0)

    def test_the_context_manager_relocks_after_a_clean_exit(self):
        review_loop.lock_git_dir(self.repo)
        with review_loop.unlocked_git_dir(self.repo, enabled=True):
            pass
        open(os.path.join(self.repo, "g.txt"), "w").close()
        self.assertNotEqual(self.git("add", "g.txt").returncode, 0)

    def test_the_context_manager_relocks_after_a_raise(self):
        # git fetch is already allowed to fail. A raise on the way out must not
        # leave the clone writable for the whole cycle with nothing in the log.
        review_loop.lock_git_dir(self.repo)
        with self.assertRaises(RuntimeError):
            with review_loop.unlocked_git_dir(self.repo, enabled=True):
                raise RuntimeError("fetch blew up")
        open(os.path.join(self.repo, "g.txt"), "w").close()
        self.assertNotEqual(self.git("add", "g.txt").returncode, 0)

    def test_disabled_leaves_an_unlocked_clone_alone(self):
        with review_loop.unlocked_git_dir(self.repo, enabled=False):
            pass
        open(os.path.join(self.repo, "g.txt"), "w").close()
        self.assertEqual(self.git("add", "g.txt").returncode, 0)

    def test_disabled_does_not_unlock_a_locked_clone(self):
        # A sequential run never locks, so this cannot arise there. It is
        # asserted anyway because the flag reads like "unlock unless disabled",
        # and a disabled pass that unlocked would be an enforcement hole.
        review_loop.lock_git_dir(self.repo)
        with review_loop.unlocked_git_dir(self.repo, enabled=False):
            open(os.path.join(self.repo, "g.txt"), "w").close()
            self.assertNotEqual(self.git("add", "g.txt").returncode, 0)

    def test_the_object_store_is_never_walked(self):
        # The property commit fdd0ac1's file-count guard cares about: a chmod
        # over .git/objects is O(object count). Asserted on the deepest fanout
        # directory as well as the root, since a walk would reach both.
        objects = os.path.join(self.repo, ".git", "objects")
        subdirs = [
            os.path.join(objects, name) for name in os.listdir(objects)
            if os.path.isdir(os.path.join(objects, name))
        ]
        self.assertTrue(subdirs, "the fixture repo should have loose objects")
        watched = [objects] + subdirs
        before = [os.stat(path).st_mode for path in watched]
        review_loop.lock_git_dir(self.repo)
        self.assertEqual([os.stat(path).st_mode for path in watched], before)

    def test_locking_is_recursive_over_refs_and_nowhere_else(self):
        # Recursive over refs, because a ref write locks beside the ref rather
        # than in .git. Nowhere else, because everything else under .git is
        # either O(object count) or holds nothing a review can reach.
        refs = os.path.join(self.repo, ".git", "refs")
        os.makedirs(os.path.join(refs, "remotes", "origin"), exist_ok=True)
        logs = os.path.join(self.repo, ".git", "logs")
        os.makedirs(logs, exist_ok=True)
        review_loop.lock_git_dir(self.repo)
        for root, dirs, _files in os.walk(refs):
            for path in [root] + [os.path.join(root, d) for d in dirs]:
                self.assertFalse(os.access(path, os.W_OK), path)
        self.assertTrue(os.access(logs, os.W_OK))

    def test_unlocking_restores_the_mode_the_lock_found(self):
        # Not a bare u+w: the lock drops group and other too, so restoring only
        # the owner bit walks a 775 .git down to 755 and leaves it there.
        git_dir = os.path.join(self.repo, ".git")
        os.chmod(git_dir, 0o775)
        review_loop.lock_git_dir(self.repo)
        review_loop.unlock_git_dir(self.repo)
        self.assertEqual(stat.S_IMODE(os.stat(git_dir).st_mode), 0o775)

    def test_a_missing_git_dir_refuses_rather_than_warning(self):
        # Nothing but the concurrent path calls this, and by the time it runs
        # every persona has already been told the working copy is protected.
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        with self.assertRaises(ConfigError) as caught:
            review_loop.lock_git_dir(empty)
        self.assertIn("no .git at", str(caught.exception))


@unittest.skipUnless(shutil.which("git"), "git not available")
class GitDirLockWiringTest(unittest.TestCase):
    """Whether main() locks its own clone, which no test of lock_git_dir sees.

    Driven end to end and asserted on a real git command, so computing the
    concurrency correctly and then never calling the lock reads as a failure.
    """

    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("root writes through a read-only directory")
        self.repo = tempfile.mkdtemp()
        self.addCleanup(self._cleanup)
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def _cleanup(self):
        review_loop.unlock_git_dir(self.repo)
        shutil.rmtree(self.repo, ignore_errors=True)

    def _main(self, **env):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(preflight_env(
            WORK_REPO=self.repo, REVIEW_MODEL="m", MAX_CYCLES="1", **env
        ))
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: []
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            review_loop.main([])
        return out.getvalue()

    def _with_upstream(self):
        upstream = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, upstream, ignore_errors=True)
        for args in (
            ["git", "init", "-q", upstream],
            ["git", "-C", upstream, "config", "user.email", "t@t"],
            ["git", "-C", upstream, "config", "user.name", "t"],
            ["git", "-C", upstream, "commit", "-qm", "i", "--allow-empty"],
            ["git", "-C", self.repo, "remote", "add", "origin", upstream],
        ):
            subprocess.run(args, check=True)
        return upstream

    def _can_write(self):
        return subprocess.run(
            ["git", "-C", self.repo, "checkout", "-b", "probe"],
            capture_output=True, text=True, check=False,
        ).returncode == 0

    def test_a_concurrent_run_leaves_the_clone_locked(self):
        self._main()
        self.assertFalse(self._can_write())

    def test_a_chmod_that_fails_at_startup_dies_rather_than_tracebacks(self):
        # The startup repair calls chmod on a clone it did not lock, so the
        # failures are environmental: another uid's clone, a read-only mount.
        # An OSError there escapes main's `except ConfigError` and exits PID 1
        # with a traceback, which under --restart unless-stopped reads as a
        # silent crash loop rather than a configuration error.
        original = review_loop.unlock_git_dir

        def boom(_work_repo):
            raise PermissionError(13, "Permission denied")

        review_loop.unlock_git_dir = boom
        self.addCleanup(setattr, review_loop, "unlock_git_dir", original)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                self._main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("cannot repair the working clone", err.getvalue())
        self.assertTrue(err.getvalue().startswith("ERROR:"))

    def test_the_cycles_own_fetch_still_runs(self):
        # A real remote, so the fetch has something to succeed at. Locking the
        # clone and not lifting it around the fetch leaves the working copy
        # frozen at the revision it was cloned at, and the only symptom is one
        # WARN a cycle.
        self._with_upstream()
        log = self._main()
        self.assertNotIn("git fetch failed", log)
        self.assertFalse(self._can_write())

    def test_a_restart_into_a_locked_clone_can_still_fetch(self):
        # The whole restart sequence, because the bug lived between the runs.
        # entrypoint.sh restores $WORK_REPO/.git and nothing under it, so the
        # second run met a writable .git over a read-only .git/refs, recorded
        # THOSE as the originals, and restored them faithfully on every unlock.
        # The fetch window opened with refs unwritable for the life of the
        # container, and the working clone silently stopped advancing while
        # every review kept reading a frozen tree.
        self._with_upstream()

        review_loop.lock_git_dir(self.repo)
        # The process dies: the recorded modes go with it, the chmods do not.
        review_loop._ORIGINAL_MODES.clear()
        # entrypoint.sh, on its way to the exec.
        git_dir = os.path.join(self.repo, ".git")
        os.chmod(git_dir, os.stat(git_dir).st_mode | stat.S_IWUSR)

        log = self._main()
        self.assertNotIn("git fetch failed", log)
        # The repair must not have cost the enforcement.
        self.assertFalse(self._can_write())

    def test_a_restart_with_concurrency_off_can_still_fetch(self):
        # The same inherited lock, on a run that will not lock anything itself.
        # It has the same frozen clone and the same silent WARN, so the repair
        # cannot be conditional on this run's concurrency.
        self._with_upstream()
        review_loop.lock_git_dir(self.repo)
        review_loop._ORIGINAL_MODES.clear()

        log = self._main(PERSONAS="red_team", PLAN_PERSONAS="red_team")
        self.assertNotIn("git fetch failed", log)
        self.assertTrue(self._can_write())

    def test_a_restart_leaves_the_owner_able_to_write_every_locked_dir(self):
        # The mode half of the sequence, and the honest limit of the repair: a
        # 775 .git comes back 755 and stays there. Nothing carries 775 across a
        # process boundary, and the fallback adds the owner bit only, which
        # never loosens what it found.
        git_dir = os.path.join(self.repo, ".git")
        os.chmod(git_dir, 0o775)
        review_loop.lock_git_dir(self.repo)
        review_loop._ORIGINAL_MODES.clear()
        os.chmod(git_dir, os.stat(git_dir).st_mode | stat.S_IWUSR)

        self._main(PERSONAS="red_team", PLAN_PERSONAS="red_team")
        for path in review_loop._locked_dirs(self.repo):
            self.assertTrue(os.access(path, os.W_OK), path)
        self.assertEqual(stat.S_IMODE(os.stat(git_dir).st_mode), 0o755)

    def test_a_single_persona_run_leaves_it_writable(self):
        # Nothing runs beside it, so there is nothing to defend against. BOTH
        # modes have to be narrowed: one clone serves both, so a six-persona
        # plan mode locks it even on a cycle whose candidates are all code.
        self._main(PERSONAS="red_team", PLAN_PERSONAS="red_team")
        self.assertTrue(self._can_write())

    def test_a_clone_that_cannot_be_locked_kills_the_run(self):
        # The same ERROR-on-stderr, exit 1 every other startup failure gives,
        # rather than six personas against a tree with no enforcement.
        shutil.rmtree(os.path.join(self.repo, ".git"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                self._main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no .git at", err.getvalue())

    def test_a_concurrent_plan_mode_alone_locks_it(self):
        # The lock is a property of the clone, not of a mode, and a plan PR can
        # arrive on any cycle. Narrowing only code mode must not disarm it.
        self._main(PERSONAS="red_team")
        self.assertFalse(self._can_write())


class ChangeGateTest(unittest.TestCase):
    SIG_A = signals.Signal(head_oid="aaaaaaa", mode="code", newest_human="")
    SIG_B = signals.Signal(head_oid="bbbbbbb", mode="code", newest_human="")
    RT = Pair(12, "code", "red_team")
    SG = Pair(12, "code", "sage")
    GROUP = review_loop.Group(12, "code", (RT, SG))

    def reviewed_and_sessioned(self, s):
        """A supervisor that has already reviewed both pairs at SIG_A."""
        for pair in (self.RT, self.SG):
            s.sessions[pair] = "S1"
            s.reviewed[pair] = self.SIG_A
        return s

    def test_no_signal_runs_every_pair(self):
        s = self.reviewed_and_sessioned(supervisor([]))
        self.assertEqual(s.pairs_to_run(self.GROUP, None), [self.RT, self.SG])

    def test_a_pair_with_no_session_runs_whatever_the_signal_says(self):
        s = supervisor([])
        s.reviewed[self.RT] = self.SIG_A
        s.reviewed[self.SG] = self.SIG_A
        self.assertEqual(s.pairs_to_run(self.GROUP, self.SIG_A), [self.RT, self.SG])

    def test_an_unchanged_signal_runs_nothing(self):
        s = self.reviewed_and_sessioned(supervisor([]))
        self.assertEqual(s.pairs_to_run(self.GROUP, self.SIG_A), [])

    def test_a_changed_signal_runs_every_pair(self):
        s = self.reviewed_and_sessioned(supervisor([]))
        self.assertEqual(s.pairs_to_run(self.GROUP, self.SIG_B), [self.RT, self.SG])

    def test_an_owed_pair_runs_even_when_nothing_changed(self):
        # The "barring retries due to errors" carve-out: an owed pair has no
        # result to preserve, so the gate must not hold it back.
        s = self.reviewed_and_sessioned(supervisor([]))
        s.owed = {self.RT}
        self.assertEqual(s.pairs_to_run(self.GROUP, self.SIG_A), [self.RT])

    def test_a_failed_pair_runs_next_time_because_its_session_was_dropped(self):
        s = self.reviewed_and_sessioned(supervisor([]))
        with contextlib.redirect_stdout(io.StringIO()):
            s._record_failure(self.RT)
        self.assertEqual(s.pairs_to_run(self.GROUP, self.SIG_A), [self.RT])

    def test_a_successful_pass_records_the_fingerprint(self):
        s = supervisor([])
        with contextlib.redirect_stdout(io.StringIO()):
            s._record_success(self.RT, ok("S9"), self.SIG_A)
        self.assertEqual(s.reviewed[self.RT], self.SIG_A)

    def test_a_pass_with_no_fingerprint_records_nothing(self):
        # Fail-open and gate-off both arrive here with signal=None. Recording
        # anything would claim knowledge we do not have.
        s = supervisor([])
        with contextlib.redirect_stdout(io.StringIO()):
            s._record_success(self.RT, ok("S9"), None)
        self.assertNotIn(self.RT, s.reviewed)

    def test_a_cycle_where_nothing_changed_runs_no_passes(self):
        s = self.reviewed_and_sessioned(supervisor([]))
        with contextlib.redirect_stdout(io.StringIO()):
            limited = s.run_cycle([self.GROUP], {12: self.SIG_A})
        self.assertEqual(s.attempted, [])
        self.assertFalse(limited)

    def test_a_cycle_where_the_head_moved_runs_both_pairs(self):
        s = self.reviewed_and_sessioned(supervisor([]))
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle([self.GROUP], {12: self.SIG_B})
        self.assertEqual(sorted(s.attempted), [self.RT, self.SG])

    def test_a_gateless_cycle_runs_both_pairs(self):
        # REVIEW_ON_CHANGE=0 reaches run_cycle as an empty signal map.
        s = self.reviewed_and_sessioned(supervisor([]))
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle([self.GROUP], {})
        self.assertEqual(sorted(s.attempted), [self.RT, self.SG])


    # -- multi-group cycles: the gate's interaction with the cut accounting --

    OTHER_RT = Pair(34, "code", "red_team")
    OTHER_SG = Pair(34, "code", "sage")
    OTHER_GROUP = review_loop.Group(34, "code", (OTHER_RT, OTHER_SG))
    SIG_OTHER = signals.Signal(head_oid="ccccccc", mode="code", newest_human="")

    def test_a_skipped_group_before_a_cut_owes_nothing(self):
        s = self.reviewed_and_sessioned(supervisor([limited(), limited()]))
        with contextlib.redirect_stdout(io.StringIO()):
            was_limited = s.run_cycle(
                [self.GROUP, self.OTHER_GROUP], {12: self.SIG_A}
            )
        self.assertTrue(was_limited)
        self.assertEqual(sorted(s.attempted), [self.OTHER_RT, self.OTHER_SG])
        self.assertEqual(s.owed, {self.OTHER_RT, self.OTHER_SG})
        self.assertEqual(s.cut_group, (34, "code"))

    def test_a_skipped_group_does_not_reset_the_failure_counter(self):
        # Guards the placement of the `continue`: below the any_success handling
        # it would reset consecutive_failures, and a dead provider would never
        # trip MAX_CONSECUTIVE_FAILURES on any list holding one unchanged PR.
        third = Pair(56, "code", "red_team")
        groups = [
            review_loop.Group(56, "code", (third,)),
            self.GROUP,
            self.OTHER_GROUP,
        ]
        s = self.reviewed_and_sessioned(
            supervisor([failed(), failed(), failed()], max_concurrent=1)
        )
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(groups, {12: self.SIG_A})
        # PR 12 is skipped between them, so the three failures are consecutive.
        self.assertEqual(
            sorted(s.attempted), sorted([third, self.OTHER_RT, self.OTHER_SG])
        )
        self.assertEqual(s.cut_group, (34, "code"))

    def test_an_unchanged_group_the_cut_never_reached_is_not_owed(self):
        # PR 34 has never been reviewed, so it runs and reports a limit; PR 12
        # is unchanged and the cycle never reaches it.
        s = self.reviewed_and_sessioned(supervisor([limited(), limited()]))
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(
                [self.OTHER_GROUP, self.GROUP],
                {12: self.SIG_A, 34: self.SIG_OTHER},
            )
        # The cut group's own debt stands; PR 12, which the cycle never reached
        # and which has not changed, owes nothing.
        self.assertEqual(s.owed, {self.OTHER_RT, self.OTHER_SG})
        self.assertEqual(s.cut_group, (34, "code"))

    def test_the_reason_line_is_taken_from_the_pairs_that_are_running(self):
        # A mixed group: sage is held by the gate, and red_team was rotated by
        # MAX_PASSES_PER_SESSION so it runs with no session. red_team last read
        # the PR at SIG_B, so the head really did move for it, and the reason
        # line has to say so. sage sits ahead of it in the group, so reading the
        # fingerprint off the whole group finds the pair that is NOT running and
        # reports "no session" for a push that happened.
        group = review_loop.Group(12, "code", (self.SG, self.RT))
        s = supervisor([])
        s.sessions[self.SG] = "S1"
        s.reviewed[self.SG] = self.SIG_A
        s.reviewed[self.RT] = self.SIG_B  # rotated: no session, stale reading
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle([group], {12: self.SIG_A})
        self.assertEqual(s.attempted, [self.RT])
        self.assertIn("PR #12 [code]: new head aaaaaaa.", buf.getvalue())

    def test_the_reason_line_does_not_invent_a_push_for_a_narrowed_group(self):
        # The other direction, and the one M5 named: a group narrowed by `owed`
        # runs sage, which has already read SIG_A, while red_team's stale SIG_B
        # sits ahead of it in the group. Reading the whole group reports a head
        # change that did not happen and sends an operator after a phantom push.
        s = supervisor([])
        s.sessions[self.RT] = s.sessions[self.SG] = "S1"
        s.reviewed[self.RT] = self.SIG_B
        s.reviewed[self.SG] = self.SIG_A
        s.owed = {self.SG}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle([self.GROUP], {12: self.SIG_A})
        self.assertEqual(s.attempted, [self.SG])
        self.assertNotIn("new head", buf.getvalue())

    def test_a_limit_does_not_owe_the_personas_the_gate_excused(self):
        # sage's fingerprint is the current one, so the gate withholds it and
        # only red_team runs; red_team then reports a limit. Owing sage spends
        # a resumed session on a PR it has nothing new to read, fired exactly
        # when the provider budget has run out.
        s = supervisor([limited()])
        s.sessions[self.RT] = s.sessions[self.SG] = "S1"
        s.reviewed[self.RT] = self.SIG_B
        s.reviewed[self.SG] = self.SIG_A
        with contextlib.redirect_stdout(io.StringIO()):
            was_limited = s.run_cycle([self.GROUP], {12: self.SIG_A})
        self.assertTrue(was_limited)
        self.assertEqual(s.attempted, [self.RT])
        self.assertEqual(s.owed, {self.RT})

    def test_the_three_strikes_exit_does_not_owe_the_gate_excused_either(self):
        # The same question, asked at the other exit: a provider outage must
        # not re-owe a persona that had nothing to review.
        third = Pair(56, "code", "red_team")
        fourth = Pair(78, "code", "red_team")
        groups = [
            review_loop.Group(56, "code", (third,)),
            review_loop.Group(78, "code", (fourth,)),
            self.GROUP,
        ]
        s = supervisor([failed(), failed(), failed()])
        s.sessions[self.RT] = s.sessions[self.SG] = "S1"
        s.reviewed[self.RT] = self.SIG_B
        s.reviewed[self.SG] = self.SIG_A
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(groups, {12: self.SIG_A})
        # red_team ran and failed, so it is not owed -- it had its turn and its
        # session was dropped. sage never ran, and must not be owed either: the
        # gate had nothing for it.
        self.assertEqual(s.attempted, [third, fourth, self.RT])
        self.assertEqual(s.owed, set())

    def test_a_cut_still_owes_the_pairs_the_pool_never_started(self):
        # The other half of the fix: a pair the pool refused was selected to
        # run and was prevented, so it stays owed. Only the gate-excused
        # sibling drops out.
        personas = ["red_team", "sage", "sme"]
        rt = Pair(12, "code", "red_team")
        sg = Pair(12, "code", "sage")
        sme = Pair(12, "code", "sme")
        group = review_loop.Group(12, "code", (rt, sg, sme))
        s = supervisor(
            [ok("S9")], max_concurrent=1,
            personas={"code": personas},
            persona_prompts={("code", p): p for p in personas},
        )
        for pair in (rt, sg, sme):
            s.sessions[pair] = "S1"
            s.reviewed[pair] = self.SIG_B
        s.reviewed[sme] = self.SIG_A  # the gate withholds sme

        real = review_loop.ThreadPoolExecutor

        class Exhausted(real):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._accepted = 0

            def submit(self, *args, **kwargs):
                if self._accepted >= 1:
                    raise RuntimeError("can't start new thread")
                self._accepted += 1
                return super().submit(*args, **kwargs)

        review_loop.ThreadPoolExecutor = Exhausted
        self.addCleanup(setattr, review_loop, "ThreadPoolExecutor", real)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle([group], {12: self.SIG_A})
        self.assertEqual(s.owed, {sg})

    def test_an_owed_group_the_cut_never_reached_stays_owed(self):
        # self.owed still holds last cycle's debt while new_owed is built, and
        # pairs_to_run consults it before the gate, so an unchanged PR that was
        # already owed and was never reached keeps its debt.
        s = self.reviewed_and_sessioned(supervisor([limited(), limited()]))
        s.owed = {self.RT}
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(
                [self.OTHER_GROUP, self.GROUP],
                {12: self.SIG_A, 34: self.SIG_OTHER},
            )
        self.assertEqual(s.owed, {self.OTHER_RT, self.OTHER_SG, self.RT})


class LaunchHoldTest(unittest.TestCase):
    HEAD = "abcdef1234"
    HELD = signals.Signal(HEAD, "code", "", own_head="abcdef1",
                          own_head_since="t2")
    RT = Pair(12, "code", "red_team")
    SG = Pair(12, "code", "sage")
    GROUP = review_loop.Group(12, "code", (RT, SG))

    def test_first_sight_holds_and_runs_nothing(self):
        s = supervisor([])
        line = s.note_signal(12, self.HELD)
        self.assertIn("abcdef1", line)
        self.assertIn("holding it until a push or a reply", line)
        self.assertEqual(s.pairs_to_run(self.GROUP, self.HELD), [])

    def test_only_first_sight_can_hold(self):
        s = supervisor([])
        self.assertIsNone(s.note_signal(12, signals.Signal("x", "code", "")))
        self.assertIsNone(s.note_signal(12, self.HELD))
        self.assertEqual(s.pairs_to_run(self.GROUP, self.HELD), [self.RT, self.SG])

    def test_moved_head_lifts_the_hold(self):
        s = supervisor([])
        s.note_signal(12, self.HELD)
        moved = signals.Signal("bbbbbbb", "code", "", own_head="abcdef1",
                               own_head_since="t2")
        self.assertIn("reviewing it", s.note_signal(12, moved))
        self.assertEqual(s.held, {})
        self.assertEqual(s.pairs_to_run(self.GROUP, moved), [self.RT, self.SG])

    def test_new_human_comment_lifts_the_hold(self):
        s = supervisor([])
        s.note_signal(12, self.HELD)
        replied = signals.Signal(self.HEAD, "code", "t3", own_head="abcdef1",
                                 own_head_since="t2")
        self.assertIsNotNone(s.note_signal(12, replied))
        self.assertEqual(s.pairs_to_run(self.GROUP, replied), [self.RT, self.SG])

    def test_an_unmoved_fingerprint_keeps_the_hold_quietly(self):
        s = supervisor([])
        s.note_signal(12, self.HELD)
        self.assertIsNone(s.note_signal(12, self.HELD))
        self.assertEqual(s.pairs_to_run(self.GROUP, self.HELD), [])

    def test_held_pairs_are_not_owed(self):
        s = supervisor([])
        s.note_signal(12, self.HELD)
        self.assertEqual(s.debt_for(self.GROUP, self.HELD), [])

    def test_a_held_pr_is_skipped_by_a_cycle(self):
        s = supervisor([])
        s.note_signal(12, self.HELD)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle([self.GROUP], {12: self.HELD})
        self.assertEqual(s.attempted, [])


class NoFindingsTest(unittest.TestCase):
    RT = Pair(12, "code", "red_team")
    SG = Pair(12, "code", "sage")
    BEFORE = gh.OwnComments(head_oid="abcdef1234", comment_ids=frozenset({"c:1"}),
                            posted_for_head=False)

    def setUp(self):
        self.lookups = []
        self.modes = []
        self.posts = []

    def wire(self, *lookups, post_ok=True):
        queue = list(lookups)

        def own_comments(pr, mode):
            self.modes.append(mode)
            self.lookups.append(pr)
            return queue.pop(0) if queue else None

        def post(pr, head, new, mode):
            self.posts.append((pr, head, "new" if new else "clean")
                              + ((mode,) if mode != "code" else ()))
            return post_ok
        return dict(own_comments=own_comments, post_no_findings=post)

    def cycle(self, s, groups=None):
        groups = groups or s.build_groups([(12, "code")])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            outcome = s.run_cycle(groups)
        return outcome, out.getvalue()

    def test_posts_when_all_succeed_and_nothing_new(self):
        s = supervisor([ok(), ok("S2")], **self.wire(self.BEFORE, self.BEFORE))
        _, log = self.cycle(s)
        self.assertEqual(self.posts, [(12, "abcdef1234", "clean")])
        self.assertIn("PR #12: no findings; posted the supervisor's comment.", log)

    def test_a_plan_round_is_posted_as_one(self):
        s = supervisor([ok()], personas={"plan": ["red_team"]},
                       **self.wire(self.BEFORE, self.BEFORE))
        self.cycle(s, s.build_groups([(12, "plan")]))
        self.assertEqual(self.posts, [(12, "abcdef1234", "clean", "plan")])
        self.assertEqual(self.modes, ["plan", "plan"])

    def test_no_post_when_a_persona_posted(self):
        after = gh.OwnComments("abcdef1234", frozenset({"c:1", "i:9"}), False)
        s = supervisor([ok(), ok("S2")], **self.wire(self.BEFORE, after))
        self.cycle(s)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.lookups, [12, 12])

    def own(self, *new, replies=(), **kw):
        """BEFORE plus these ids, of which `replies` are signed thread replies."""
        return replace(
            self.BEFORE, comment_ids=self.BEFORE.comment_ids | set(new) | set(replies),
            reply_ids=frozenset(replies), **kw)

    def test_a_round_that_only_replied_says_no_new_findings(self):
        s = supervisor([ok(), ok("S2")],
                       **self.wire(self.BEFORE, self.own(replies=["i:8", "i:9"])))
        _, log = self.cycle(s)
        self.assertEqual(self.posts, [(12, "abcdef1234", "new")])
        self.assertIn("PR #12: no new findings; posted the supervisor's comment.", log)
        self.assertEqual(self.lookups, [12, 12])

    def test_a_reply_beside_any_other_comment_stays_silent(self):
        for other in ("i:10", "c:10", "r:10"):
            with self.subTest(other=other):
                self.posts.clear()
                s = supervisor([ok(), ok("S2")], **self.wire(
                    self.BEFORE, self.own(other, replies=["i:9"])))
                self.cycle(s)
                self.assertEqual(self.posts, [])

    def test_a_clean_round_answers_a_human_who_spoke_since(self):
        asked = self.own(posted_for_head=True, human_since=True)
        for after in (asked, self.own(replies=["i:9"], posted_for_head=True,
                                      human_since=True)):
            with self.subTest(after=after):
                self.posts.clear()
                s = supervisor([ok(), ok("S2")], **self.wire(asked, after))
                self.cycle(s)
                self.assertEqual(self.posts, [(12, "abcdef1234", "new")])

    def test_a_human_who_spoke_mid_round_keeps_it_silent(self):
        # The round never saw that comment, and the next poll starts one that
        # will, even when an earlier comment is still waiting for its answer.
        asked = self.own(posted_for_head=True, human_since=True)
        s = supervisor([ok(), ok("S2")], **self.wire(
            asked, self.own("i:9", posted_for_head=True, human_since=True)))
        self.cycle(s)
        self.assertEqual(self.posts, [])

    def test_replies_in_a_repeat_round_nobody_prompted_stay_silent(self):
        s = supervisor([ok(), ok("S2")], **self.wire(
            self.own(posted_for_head=True),
            self.own(replies=["i:9"], posted_for_head=True)))
        self.cycle(s)
        self.assertEqual(self.posts, [])

    def test_a_push_mid_round_does_not_repeat_the_comment(self):
        # What was said is judged against the head the personas were handed.
        s = supervisor([ok(), ok("S2")], **self.wire(
            self.own(posted_for_head=True),
            replace(self.BEFORE, head_oid="fffffff999")))
        self.cycle(s)
        self.assertEqual(self.posts, [])

    def test_no_duplicate_when_one_already_names_this_head(self):
        # With the gate off every poll is a full round, and a quiet PR would
        # collect one identical comment per poll.
        said = gh.OwnComments("abcdef1234", frozenset({"c:1"}), True)
        s = supervisor([ok(), ok("S2")], **self.wire(said, said))
        _, log = self.cycle(s)
        self.assertEqual(self.posts, [])
        self.assertNotIn("WARN", log)

    def test_no_post_on_limit_or_failure(self):
        for second in (limited(), failed()):
            with self.subTest(result=second):
                self.posts.clear()
                s = supervisor([ok(), second], **self.wire(self.BEFORE, self.BEFORE))
                self.cycle(s)
                self.assertEqual(self.posts, [])

    def test_no_post_when_the_pool_refused_a_pair(self):
        rt = self.RT

        class Refusing(FakeSupervisor):
            def run_group(inner, group, to_run, on_done=None):
                return {rt: ok()}

        defaults = dict(
            personas={"code": ["red_team", "sage"], "plan": ["red_team"]},
            persona_prompts={("code", "red_team"): "rt", ("code", "sage"): "sg",
                             ("plan", "red_team"): "rt"},
            review_prompts={"code": "r", "plan": "p"},
            followup_prompts={"code": "f", "plan": "q"},
            model="m", mcp_args=[], cwd=".", max_passes_per_session=0,
            max_concurrent=1)
        s = Refusing([], **defaults, **self.wire(self.BEFORE, self.BEFORE))
        self.cycle(s)
        self.assertEqual(self.posts, [])

    def test_no_post_when_narrowed_to_owed(self):
        s = supervisor([ok()], **self.wire(self.BEFORE, self.BEFORE))
        s.owed = {self.SG}
        self.cycle(s)
        self.assertEqual(self.lookups, [])
        self.assertEqual(self.posts, [])

    def test_failed_lookup_or_post_warns_and_continues(self):
        cases = [
            ((None, self.BEFORE), True, "could not read PR #12's comments before"),
            ((self.BEFORE, None), True, "could not read PR #12's comments after"),
            ((self.BEFORE, self.BEFORE), False, "could not post the supervisor's"),
        ]
        for lookups, post_ok, warning in cases:
            with self.subTest(warning=warning):
                s = supervisor([ok(), ok("S2")], **self.wire(*lookups, post_ok=post_ok))
                outcome, log = self.cycle(s)
                self.assertEqual(outcome, review_loop.CYCLE_OK)
                self.assertIn("WARN: " + warning, log)
                self.assertNotIn("posted the supervisor's comment", log)

    def test_capped_pairs_do_not_block_the_post(self):
        s = supervisor(
            [ok()],
            personas={"code": ["red_team"], "plan": ["red_team", "sage"]},
            persona_prompts={("code", "red_team"): "rt", ("plan", "red_team"): "rt",
                             ("plan", "sage"): "sg"},
            plan_max_rounds=1,
            **self.wire(self.BEFORE, self.BEFORE))
        s.rounds[Pair(12, "plan", "sage")] = 1
        self.cycle(s, s.build_groups([(12, "plan")]))
        self.assertEqual(self.posts, [(12, "abcdef1234", "clean", "plan")])

    def test_without_the_callables_nothing_is_looked_up(self):
        s = supervisor([ok(), ok("S2")])
        _, log = self.cycle(s)
        self.assertNotIn("no findings", log)


class AbandonBackoffTest(unittest.TestCase):
    """A cycle abandoned to repeated failures waits like a limited one.

    The three-strikes exit means the provider looks dead, and every pair it
    touched had its session dropped, so the retry is a fresh full review rather
    than a resume. At the 60s poll interval that is five times the cost of the
    behavior it replaced, on the one path the change gate cannot reach.
    """

    PAIRS = [Pair(n, "code", "red_team") for n in (12, 13, 14, 15)]

    def test_the_exit_reports_an_unhealthy_cycle(self):
        s = supervisor([failed(), failed(), failed()])
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = s.run_cycle(grouped(*self.PAIRS))
        self.assertEqual(outcome, review_loop.CYCLE_UNHEALTHY)

    def test_a_limited_cycle_still_reports_a_limit(self):
        s = supervisor([limited()])
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = s.run_cycle(grouped(*self.PAIRS))
        self.assertEqual(outcome, review_loop.CYCLE_LIMITED)

    def test_a_clean_cycle_reports_nothing(self):
        s = supervisor([])
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = s.run_cycle(grouped(*self.PAIRS))
        self.assertEqual(outcome, review_loop.CYCLE_OK)

    def test_main_sleeps_the_backoff_after_an_abandoned_cycle(self):
        slept = self._main_with_failures()
        self.assertEqual(slept, [900])

    def _main_with_failures(self):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m", MAX_CYCLES="2",
            PERSONAS="red_team", PLAN_PERSONAS="red_team",
            REVIEW_INTERVAL_SECONDS="7", LIMIT_BACKOFF_SECONDS="900",
            REVIEW_ON_CHANGE="0",
        ))
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                return failed()

        review_loop.Supervisor, original_sup = Recorder, review_loop.Supervisor
        self.addCleanup(setattr, review_loop, "Supervisor", original_sup)

        snaps = [gh.PRSnapshot(n, "code", "abc", "") for n in (12, 13, 14, 15)]
        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = lambda *a, **k: list(snaps)
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        slept = []
        original_sleep = review_loop.time.sleep
        review_loop.time.sleep = lambda n: slept.append(n)
        self.addCleanup(setattr, review_loop.time, "sleep", original_sleep)

        with contextlib.redirect_stdout(io.StringIO()):
            review_loop.main([])
        return slept


class OutageRecoveryTest(unittest.TestCase):
    """The whole degraded-fingerprint story, end to end through main().

    Stage two is down from the start, outlasts the first lookup's retries,
    stays down for another poll, and then answers again.
    The PR is reviewed exactly once while it is down -- the degraded
    fingerprint keys on updatedAt, and Tracker caches the failure against the
    same value, so the next poll asks nothing and reviews nothing. Recovery
    arrives with the next updatedAt change, which is the only thing that
    retries the lookup, and a real fingerprint can never equal a fabricated
    one, so the PR is reviewed once more and then goes quiet again.
    """

    def _stamp(self, age):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))

    def _run(self, snapshot_per_cycle, signal_per_cycle):
        original = os.environ.copy()
        os.environ.clear()
        os.environ.update(preflight_env(
            WORK_REPO=scratch_repo(self), REVIEW_MODEL="m",
            MAX_CYCLES=str(len(snapshot_per_cycle)),
            PERSONAS="red_team", PLAN_PERSONAS="red_team",
            REVIEW_INTERVAL_SECONDS="0",
        ))
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(original)))

        reviewed = []

        class Recorder(review_loop.Supervisor):
            def _run_one(inner, pair, prompt, session_id):
                reviewed.append(pair.pr)
                return ok()

        review_loop.Supervisor, original_sup = Recorder, review_loop.Supervisor
        self.addCleanup(setattr, review_loop, "Supervisor", original_sup)

        counter = {"n": 0}

        def enumerate_prs(*a, **k):
            counter["n"] += 1
            return [snapshot_per_cycle[counter["n"] - 1]]

        original_enum = review_loop.gh.enumerate_candidate_prs
        review_loop.gh.enumerate_candidate_prs = enumerate_prs
        self.addCleanup(setattr, review_loop.gh, "enumerate_candidate_prs", original_enum)

        original_signal = review_loop.gh.pr_signal
        review_loop.gh.pr_signal = lambda s, env, **kw: signal_per_cycle(counter["n"], s)
        self.addCleanup(setattr, review_loop.gh, "pr_signal", original_signal)

        original_run = review_loop.subprocess.run
        review_loop.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")
        self.addCleanup(setattr, review_loop.subprocess, "run", original_run)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            review_loop.main([])
        return reviewed, out.getvalue()

    def test_an_outage_reviews_once_and_recovery_reviews_once_more(self):
        down = gh.PRSnapshot(12, "code", "abc", self._stamp(3600))
        # The comment claudebox posted on its review is itself an updatedAt
        # change, which is what retries the lookup once the outage lifts.
        up = gh.PRSnapshot(12, "code", "abc", self._stamp(600))
        outage = decisions.LOOKUP_RETRIES + 2
        snapshots = [down] * outage + [up, up]

        def signal_per_cycle(n, snap):
            if n <= outage:
                return None
            return signals.Signal(head_oid=snap.head_oid, mode=snap.mode,
                                  newest_human="2026-08-30T00:00:00Z")

        reviewed, log = self._run(snapshots, signal_per_cycle)
        self.assertEqual(reviewed, [12, 12])
        self.assertIn("gating it on updatedAt until the lookup recovers", log)
        self.assertIn("stage-two lookup recovered", log)
        self.assertIn("Unchanged since their last review: #12", log)


if __name__ == "__main__":
    unittest.main()


class RoundsTest(unittest.TestCase):
    """A round is a completed pass. Nothing about the session moves it."""

    RT = Pair(12, "code", "red_team")

    def cycle(self, s):
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))

    def test_first_pass_is_round_one(self):
        s = supervisor([], personas={"code": ["red_team"]})
        self.assertEqual(s.round_for(self.RT), 1)

    def test_success_advances_the_round(self):
        s = supervisor([ok("S1"), ok("S1")], personas={"code": ["red_team"]})
        self.cycle(s)
        self.assertEqual(s.round_for(self.RT), 2)
        self.cycle(s)
        self.assertEqual(s.round_for(self.RT), 3)

    def test_only_a_finished_review_is_timed(self):
        clock = iter([100.0, 100.0, 200.0, 200.0])
        s = supervisor([ok("S1"), limited("S1")], personas={"code": ["red_team"]},
                       clock=lambda: next(clock))
        sig = signals.Signal("a" * 40, "code", "")
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]), {12: sig})
            at = dict(s.state.reviewed_at)
            s.run_cycle(s.build_groups([(12, "code")]), {12: signals.Signal("b" * 40, "code", "")})
        self.assertEqual((at, s.state.reviewed_at), ({self.RT: 100.0}, at))

    def test_failure_does_not_advance_the_round(self):
        s = supervisor([ok("S1"), failed()], personas={"code": ["red_team"]})
        self.cycle(s)
        self.cycle(s)
        self.assertEqual(s.round_for(self.RT), 2)
        self.assertNotIn(self.RT, s.sessions)

    def test_limit_does_not_advance_the_round(self):
        s = supervisor([ok("S1"), limited("S1")], personas={"code": ["red_team"]})
        self.cycle(s)
        self.cycle(s)
        self.assertEqual(s.round_for(self.RT), 2)

    def test_rotation_keeps_the_round(self):
        # MAX_PASSES_PER_SESSION=1 drops the session after every pass, and
        # passes_done goes back to 0. The round is about the PR's history with
        # this persona, not about the session, so it keeps counting.
        s = supervisor([ok("S1"), ok("S2")], personas={"code": ["red_team"]},
                       max_passes_per_session=1)
        self.cycle(s)
        self.assertEqual(s.passes_done[self.RT], 0)
        self.assertEqual(s.round_for(self.RT), 2)
        self.cycle(s)
        self.assertEqual(s.round_for(self.RT), 3)

    def test_the_log_line_names_the_round(self):
        s = supervisor([ok("S1")], personas={"code": ["red_team"]})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertIn("review complete (session S1, pass 1, round 1).", buf.getvalue())


class RoundCapTest(unittest.TestCase):
    """PLAN_MAX_ROUNDS: the backstop behind the plan ladder.

    Zero findings is not a stopping rule a large plan can reach, so a plan
    pair that has completed the cap's worth of rounds stops being reviewed,
    whatever the gate says. Code mode keeps its ladder and has no cap.
    """

    PL = Pair(11, "plan", "red_team")
    CD = Pair(12, "code", "red_team")
    MOVED = signals.Signal(head_oid="b", mode="plan", newest_human="")

    def cycle(self, s, groups, signals_by_pr=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            s.run_cycle(groups, signals_by_pr or {})
        return buf.getvalue()

    def test_a_capped_plan_pair_stops_running_with_the_gate_off(self):
        s = supervisor([], personas={"plan": ["red_team"]}, plan_max_rounds=2)
        for _ in range(4):
            self.cycle(s, grouped(self.PL))
        self.assertEqual(s.attempted, [self.PL, self.PL])

    def test_a_capped_plan_pair_ignores_a_moved_head(self):
        # The spiral's engine is a revision per round: each push moves the
        # head, and a moved head is exactly what the gate reads as "review".
        s = supervisor([], personas={"plan": ["red_team"]}, plan_max_rounds=1)
        self.cycle(s, grouped(self.PL), {11: self.MOVED})
        moved_again = signals.Signal(head_oid="c", mode="plan", newest_human="")
        self.cycle(s, grouped(self.PL), {11: moved_again})
        self.assertEqual(s.attempted, [self.PL])

    def test_zero_is_unlimited(self):
        s = supervisor([], personas={"plan": ["red_team"]}, plan_max_rounds=0)
        for _ in range(5):
            self.cycle(s, grouped(self.PL))
        self.assertEqual(len(s.attempted), 5)

    def test_code_mode_is_not_capped(self):
        s = supervisor([], personas={"code": ["red_team"]}, plan_max_rounds=1)
        for _ in range(3):
            self.cycle(s, grouped(self.CD))
        self.assertEqual(s.attempted, [self.CD] * 3)

    def test_a_capped_pair_is_not_owed(self):
        # A limit cuts the cycle in the code group; the plan group after it
        # was never reached. Its capped pair has nothing to run, so owing it
        # would only narrow the next visit to a pair that will not run.
        s = supervisor([limited("S1")], personas={"code": ["red_team"], "plan": ["red_team"]},
                       plan_max_rounds=1)
        s.rounds[self.PL] = 1
        s.sessions[self.PL] = "Sp"
        self.cycle(s, grouped(self.CD, self.PL))
        self.assertNotIn(self.PL, s.owed)
        self.assertEqual(s.debt_for(grouped(self.PL)[0]), [])

    def test_reaching_the_cap_is_logged_once(self):
        s = supervisor([], personas={"plan": ["red_team"]}, plan_max_rounds=1)
        first = self.cycle(s, grouped(self.PL))
        second = self.cycle(s, grouped(self.PL))
        self.assertIn("reached PLAN_MAX_ROUNDS=1", first)
        self.assertNotIn("PLAN_MAX_ROUNDS", second)

    def test_finished_names_a_group_whose_every_pair_is_capped(self):
        s = supervisor([], personas={"plan": ["red_team"]}, plan_max_rounds=1)
        group = grouped(self.PL)[0]
        self.assertFalse(s.finished(group))
        self.cycle(s, [group])
        self.assertTrue(s.finished(group))

    def test_a_partly_capped_group_is_not_finished(self):
        # Pairs reach the cap at different times, since a failed or limited
        # pass leaves its round where it was. One uncapped persona means a
        # push still wakes the PR, so it must not be logged as finished.
        sg = Pair(11, "plan", "sage")
        s = supervisor([], personas={"plan": ["red_team", "sage"]}, plan_max_rounds=1)
        s.rounds[self.PL] = 1
        self.assertFalse(s.finished(grouped(self.PL, sg)[0]))


class RecallTest(unittest.TestCase):
    """What a new process makes of the rounds an earlier one finished."""

    X, HEAD = "a" * 40, "b" * 40

    def _line(self, mode="code", finished=X, **kw):
        s = supervisor([], personas={mode: ["red_team", "sage"]})
        sig = signals.Signal(self.HEAD, mode, "t9", own_finished=finished, **kw)
        self.said = s.note_signal(12, sig)
        self.sup, self.sig = s, sig
        return [s.decider.round_line_for(Pair(12, mode, p)) for p in ("red_team", "sage")]

    def test_every_persona_starts_after_the_commit_that_was_covered(self):
        self.assertEqual(self._line(), [prompts.round_stanza("code", 2, self.X)] * 2)
        self.assertIn(f"up to commit {self.X}", self._line()[0])
        self.assertEqual(len(self.sup.pairs_to_run(self.sup.build_groups([(12, "code")])[0],
                                                   self.sig)), 2)

    def test_a_pass_a_limit_cut_still_counts_as_unread(self):
        # It leaves a session and no finished pass. Were the recalled commit
        # kept as a review, the gate would call the pair done once the cycle
        # that lost its debt was over.
        s = supervisor([limited("S1")], personas={"code": ["red_team"]})
        sig = signals.Signal(self.HEAD, "code", "t9", own_finished=self.HEAD)
        s.note_signal(12, sig)
        pair, groups = Pair(12, "code", "red_team"), s.build_groups([(12, "code")])
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(groups, {12: sig})
        self.assertIn(pair, s.sessions)
        s.owed.clear()
        self.assertEqual(s.pairs_to_run(groups[0], sig), [pair])
        self.assertNotIn(pair, s.reviewed)

    def test_its_own_review_outranks_the_recalled_commit(self):
        # Once a pair has reviewed a newer head here, a new session has to start
        # from that one.
        s = supervisor([ok("S1")], personas={"code": ["red_team"]})
        sig = signals.Signal(self.HEAD, "code", "t9", own_finished=self.X)
        s.note_signal(12, sig)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]), {12: sig})
        pair = Pair(12, "code", "red_team")
        s.sessions.pop(pair)
        self.assertEqual(s.decider.round_line_for(pair),
                         prompts.round_stanza("code", 3, self.HEAD))

    def test_no_finished_round_is_a_full_review(self):
        self.assertEqual(self._line(finished=""), [prompts.round_stanza("code", 1)] * 2)
        self.assertIsNone(self.said)

    def test_a_plan_starts_over(self):
        # Its rounds count toward PLAN_MAX_ROUNDS, which a restart lifts.
        self.assertEqual(self._line(mode="plan"), [prompts.round_stanza("plan", 1)] * 2)

    def test_a_held_pr_remembers_it_for_the_push_that_lifts_the_hold(self):
        self._line(own_head=self.HEAD, own_head_since="t99")
        self.assertIn("holding it", self.said)
        s, pushed = self.sup, signals.Signal("c" * 40, "code", "t9")
        self.assertIn("activity since the restart hold", s.note_signal(12, pushed))
        self.assertEqual(s.decider.round_line_for(Pair(12, "code", "sage")),
                         prompts.round_stanza("code", 2, self.X))

    def test_it_is_only_asked_at_first_sight(self):
        self._line(finished="")
        self.sup.note_signal(12, signals.Signal("c" * 40, "code", "t9", own_finished=self.X))
        self.assertEqual(self.sup.round_for(Pair(12, "code", "sage")), 1)


    def test_a_pair_the_store_remembers_is_left_as_it_is(self):
        # A store that survives restarts can bring back one persona's records
        # and not another's.
        s = supervisor([], personas={"code": ["red_team", "sage", "sme", "x"]})
        s.rounds[Pair(12, "code", "red_team")] = 4
        s.sessions[Pair(12, "code", "sme")] = "S1"  # a limit cut its first pass
        sig = signals.Signal(self.HEAD, "code", "t9", own_finished=self.X)
        self.assertIn("claudebox finished a round", s.note_signal(12, sig))
        self.assertEqual({p.persona: s.round_for(p) for p in s.build_groups([(12, "code")])[0].pairs},
                         {"red_team": 5, "sage": 2, "sme": 1, "x": 2})

    def test_nothing_is_said_when_every_pair_is_remembered(self):
        s = supervisor([], personas={"code": ["red_team"]})
        s.rounds[Pair(12, "code", "red_team")] = 4
        self.assertIsNone(s.note_signal(
            12, signals.Signal(self.HEAD, "code", "t9", own_finished=self.X)))


class CheckpointTest(unittest.TestCase):
    """When the loop tells the store its records can be written."""

    RT, SG = Pair(12, "code", "red_team"), Pair(12, "code", "sage")

    def _supervisor(self, results, **kw):
        calls = []

        class Store(review_loop.MemoryStateStore):
            def checkpoint(inner, finished=()):
                calls.append((tuple(finished), dict(inner.sessions), set(inner.owed)))
        return supervisor(results, state=Store(), **kw), calls

    def _run(self, s, *pairs):
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(grouped(*pairs))

    def test_after_each_pass_with_its_pair_and_after_the_cycle(self):
        s, calls = self._supervisor([ok("S1"), ok("S2")])
        self._run(s, self.RT, self.SG)
        self.assertEqual([c[0] for c in calls], [(self.RT,), (self.SG,), ()])
        self.assertEqual(calls[0][1], {self.RT: "S1"})

    def test_a_limited_pass_is_kept_and_the_debt_with_it(self):
        s, calls = self._supervisor([limited("S1")])
        self._run(s, self.RT)
        # The debt at once, not when the cycle settles: killed in between, the
        # session would be there and nothing would say its review is not.
        self.assertEqual(calls[0], ((self.RT,), {self.RT: "S1"}, {self.RT}))
        self.assertIn(self.RT, calls[-1][2])

    def test_a_failure_drops_the_session_from_the_store_too(self):
        s, calls = self._supervisor([failed()])
        s.sessions[self.RT] = "S1"
        self._run(s, self.RT)
        # Once for the failure and once for the cycle.
        self.assertEqual(calls, [((), {}, set())] * 2)

    def test_a_finished_pass_does_not_wait_for_a_slower_sibling(self):
        # docker stop kills the supervisor at once. What finished before it
        # must not depend on what had not.
        s, calls = self._supervisor([], max_concurrent=0)
        waited = []

        def run_one(pair, prompt, session_id):
            if pair == self.SG:
                deadline = time.monotonic() + 20
                while not calls and time.monotonic() < deadline:
                    time.sleep(0.01)
                waited.append([c[0] for c in calls])
            return ok("S-" + pair.persona)
        s._run_one = run_one
        self._run(s, self.RT, self.SG)
        self.assertEqual(waited, [[(self.RT,)]])


class PersistTest(unittest.TestCase):
    """STATE_DIR, driven through main(): one call is one container."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.n = tmp.name, 0
        self.state = os.path.join(self.tmp, "state")
        os.mkdir(self.state)
        self.repo = scratch_repo(self)
        self.stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))

    def container(self, head="a" * 40, mode="code", persist=True, version="1.0",
                  limit=(), killed=False, covered=False, **env):
        """(what each pass was given, the cutoffs asked for, the log)"""
        self.n += 1
        home = os.path.join(self.tmp, f"home{self.n}")
        passes_run, cutoffs, stores = [], [], []

        def run_pass(**kw):
            sid = kw["session_id"] or f"S{self.n}-{kw['pair'].persona}"
            folder = os.path.join(home, "sessions", "--w--", sid)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "session.v4.jsonl.zstd"), "a") as fh:
                fh.write("turn\n")
            passes_run.append((kw["pair"].persona, kw["session_id"],
                               kw["persona_prompt"].rsplit("This is ", 1)[1][:7]))
            return limited(sid) if kw["pair"].persona in limit else ok(sid)

        def enumerate_prs(*a, since=None, **k):
            cutoffs.append(since)
            return [gh.PRSnapshot(12, mode, head, self.stamp)]

        def run(argv, **kw):
            return subprocess.CompletedProcess(
                argv, 0, version if list(argv) == ["dsh", "--version"] else "", "")

        opened = review_loop.FileStateStore.open

        def spy(store):
            stores.append(store)
            return opened(store)
        base = dict(
            WORK_REPO=self.repo, REVIEW_MODEL="m", MAX_CYCLES="1", PERSONAS="red_team,sage",
            PLAN_PERSONAS="red_team", REVIEW_INTERVAL_SECONDS="0", AGENT="dsh",
            OLLAMA_API_KEY="k", DSH_HOME=home)
        if persist:
            base["STATE_DIR"] = self.state
        base.update(env)
        with mock.patch.dict(os.environ, preflight_env(**base), clear=True), \
                mock.patch.object(review_loop.dsh_pass, "run_pass", run_pass), \
                mock.patch.object(review_loop.gh, "enumerate_candidate_prs", enumerate_prs), \
                mock.patch.object(review_loop.gh, "pr_signal", lambda s, env, **kw: signals.Signal(
                    s.head_oid, s.mode, "", own_head=s.head_oid if covered else "",
                    own_head_since="t2" if covered else "")), \
                (mock.patch.object(review_loop.Decider, "settle_cycle", side_effect=SystemExit)
                 if killed else contextlib.nullcontext()), \
                mock.patch.object(review_loop.time, "sleep"), \
                mock.patch.object(review_loop.gh, "own_comments", lambda *a, **k: None), \
                mock.patch.object(review_loop.subprocess, "run", run), \
                mock.patch.object(review_loop.FileStateStore, "open", spy), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                review_loop.main([])
            except SystemExit:
                if not killed:
                    raise
        for store in stores:
            os.close(store._lock_fd)  # the container is gone
        return passes_run, cutoffs, out.getvalue()

    def test_an_unchanged_pr_is_left_alone_and_a_changed_one_resumes(self):
        first, _, log = self.container()
        self.assertEqual(first, [("red_team", None, "round 1"), ("sage", None, "round 1")])
        self.assertIn("No saved state yet", log)
        again, _, log = self.container()
        self.assertEqual(again, [])
        self.assertIn("Unchanged since their last review: #12", log)
        moved, _, _ = self.container(head="b" * 40)
        self.assertEqual(moved, [("red_team", "S1-red_team", "round 2"),
                                 ("sage", "S1-sage", "round 2")])

    def test_a_review_a_limit_cut_is_still_owed_after_a_kill(self):
        # Its session is there and its siblings' comments cover the head. Here a
        # new persona has put the PR back at first sight, so GitHub decides, and
        # it says held. The session on its own must not pass for a review. Sage
        # runs last, and a limit keeps it from starting.
        for killed in (True, False):
            with self.subTest(killed=killed):
                self.setUp()
                self.container(PERSONAS="minimalist,red_team,sage", limit=("red_team",),
                               killed=killed)
                again, _, _ = self.container(
                    covered=True, PERSONAS="minimalist,red_team,sage,sme")
                self.assertEqual(again, [("red_team", "S1-red_team", "round 1"),
                                         ("sage", None, "round 1")])

    def test_a_limited_pass_on_an_unmoved_pr_runs_again(self):
        self.container()
        self.container(head="b" * 40, limit=("sage",), killed=True)
        again, _, _ = self.container(head="b" * 40)
        self.assertEqual(again, [("sage", "S1-sage", "round 2")])

    def test_a_limit_on_a_head_it_had_reviewed_still_leaves_a_debt(self):
        # The fingerprint matches and there is a session, so only the saved debt
        # tells the next container that the pass never finished.
        self.container(MAX_PASSES_PER_SESSION="1")
        self.container(MAX_PASSES_PER_SESSION="1", limit=("sage",), killed=True)
        again, _, _ = self.container()
        self.assertIn(("sage", "S2-sage", "round 2"), again)

    def test_without_it_every_container_starts_over(self):
        self.container(persist=False)
        again, _, _ = self.container(persist=False)
        self.assertEqual([p[1:] for p in again], [(None, "round 1")] * 2)
        self.assertEqual(os.listdir(self.state), [])

    def test_the_gate_off_still_resumes(self):
        self.container(REVIEW_ON_CHANGE="0")
        again, _, _ = self.container(REVIEW_ON_CHANGE="0")
        self.assertEqual(again, [("red_team", "S1-red_team", "round 2"),
                                 ("sage", "S1-sage", "round 2")])

    def test_another_release_of_the_agent_starts_clean(self):
        self.container()
        again, _, log = self.container(version="2.0")
        self.assertEqual([p[1] for p in again], [None, None])
        self.assertIn("its agent version was '1.0' and is now '2.0'", log)

    def test_the_plan_cap_outlives_the_container(self):
        first, _, log = self.container(mode="plan", PLAN_MAX_ROUNDS="1")
        self.assertEqual(len(first), 1)
        self.assertIn("until the cap is raised or the saved state is deleted", log)
        again, _, log = self.container(mode="plan", head="b" * 40, PLAN_MAX_ROUNDS="1")
        self.assertEqual(again, [])
        self.assertIn("Finished reviewing (PLAN_MAX_ROUNDS reached): #12", log)
        raised, _, _ = self.container(mode="plan", head="b" * 40, PLAN_MAX_ROUNDS="2")
        self.assertEqual(raised, [("red_team", "S1-red_team", "round 2")])

    def test_the_new_selector_counts_from_the_first_container(self):
        _, first, _ = self.container()
        data = os.path.join(self.state, "claudebox-state.json")
        with open(data) as fh:
            text = fh.read()
        with open(data, "w") as fh:
            fh.write(text.replace(first[0], "2020-01-01T00:00:00Z"))
        _, second, _ = self.container()
        self.assertEqual(second, ["2020-01-01T00:00:00Z"])

    def test_the_store_hears_which_prs_are_candidates(self):
        # It forgets the others in time. With the gate off nothing else names one.
        self.container(REVIEW_ON_CHANGE="0")
        with open(os.path.join(self.state, "claudebox-state.json")) as fh:
            self.assertEqual([(p["pr"], p["seen"]) for p in json.load(fh)["prs"]], [(12, False)])

    def test_which_agents_keep_the_text_a_session_began_with(self):
        got = {}
        for agent in ("claude", "codex", "dsh"):
            with mock.patch.object(review_loop, "FileStateStore") as store, \
                    mock.patch.object(review_loop.subprocess, "run", lambda *a, **k:
                                      subprocess.CompletedProcess(a[0], 0, "1", "")):
                review_loop.open_state({"STATE_DIR": self.state, "HOME": "/h"}, agent, "m",
                                       "/w", {})
                got[agent] = store.call_args.kwargs["keeps_prompt"]
        self.assertEqual(got, {"claude": True, "codex": True, "dsh": False})

    def test_persist_without_a_mount_is_said_out_loud(self):
        # A plain docker run hands the env file on and mounts nothing.
        for value, warned in (("1", True), ("Yes", True), ("maybe", True), ("0", False),
                              ("False", False), ("no", False), ("", False), (None, False)):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                store = review_loop.open_state(
                    {} if value is None else {"PERSIST": value}, "dsh", "m", "/w", {})
            self.assertFalse(store.survives_restart)
            self.assertEqual("PERSIST is set but no state directory" in out.getvalue(), warned)

    def test_a_state_dir_nobody_mounted_is_a_startup_error(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            self.container(STATE_DIR=os.path.join(self.tmp, "nowhere"))
        self.assertIn("With PERSIST=1 in the env file, claudebox.sh mounts one", err.getvalue())


class SystemPromptTest(unittest.TestCase):
    """The system text dsh gets: the round line rides beside the persona."""

    def test_round_line_follows_the_persona(self):
        s = supervisor([], personas={"code": ["red_team"]})
        got = s.system_prompt_for(Pair(12, "code", "red_team"))
        self.assertTrue(got.startswith("rt\n"))
        self.assertIn("This is round 1 of your review", got)

    def test_round_two_after_one_success(self):
        s = supervisor([ok("S1")], personas={"code": ["red_team"]})
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertIn("This is round 2 of your review",
                      s.system_prompt_for(Pair(12, "code", "red_team")))

    def test_plan_mode_carries_its_own_round_line(self):
        s = supervisor([], personas={"plan": ["red_team"]})
        got = s.system_prompt_for(Pair(12, "plan", "red_team"))
        self.assertTrue(got.startswith("rt\n"))
        self.assertIn("This is round 1 of your review of this plan", got)


FOUR = ("red_team", "adversarial", "sme", "sage")


def phased(results, cap, **kwargs):
    """Four code personas, Sage in phase 2."""
    defaults = dict(
        personas={"code": list(FOUR)},
        persona_prompts={("code", p): p for p in FOUR},
        persona_phases={("code", "sage"): 2},
        max_concurrent=cap,
    )
    defaults.update(kwargs)
    return supervisor(results, **defaults)


class PhaseTest(unittest.TestCase):
    """Phase 1 finishes before phase 2 starts, at every cap."""

    def _ordering(self, cap):
        lock = threading.Lock()
        started, finished = [], set()
        violations = []

        class Recorder(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                with lock:
                    started.append(pair.persona)
                    if pair.persona == "sage" and finished != set(FOUR) - {"sage"}:
                        violations.append(sorted(finished))
                time.sleep(0.01)
                with lock:
                    finished.add(pair.persona)
                return ok("S1")

        s = phased([], cap)
        s.__class__ = Recorder
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, list(group.pairs))
        self.assertEqual(violations, [])
        self.assertEqual(started[-1], "sage")
        self.assertEqual(set(results), set(group.pairs))

    def test_unlimited(self):
        self._ordering(0)

    def test_cap_of_one(self):
        self._ordering(1)

    def test_cap_of_two(self):
        self._ordering(2)

    def test_phase_of_defaults_to_one(self):
        s = supervisor([])
        self.assertEqual(s.phase_of(Pair(12, "code", "red_team")), 1)
        self.assertEqual(s.phase_of(Pair(12, "code", "sage")), 1)

    def test_phase_one_still_runs_concurrently(self):
        # Three phase-1 personas cross a barrier of three: the first phase is
        # the same pool it was before phases existed.
        barrier = threading.Barrier(3, timeout=2)

        class Concurrent(FakeSupervisor):
            def _run_one(self, pair, prompt, session_id):
                if pair.persona != "sage":
                    barrier.wait()
                return ok("S1")

        s = phased([], 0)
        s.__class__ = Concurrent
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, list(group.pairs))
        self.assertEqual([r.rc for r in results.values()], [0, 0, 0, 0])

    def test_a_phase_one_limit_leaves_phase_two_unstarted_and_owed(self):
        s = phased([limited("S1"), ok("S2"), ok("S3")], 1)
        s.sessions[Pair(12, "code", "sage")] = "S8"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            outcome = s.run_cycle(s.build_groups([(12, "code")]))
        self.assertEqual(outcome, review_loop.CYCLE_LIMITED)
        self.assertNotIn("sage", [p.persona for p in s.attempted])
        self.assertIn(Pair(12, "code", "sage"), s.owed)
        self.assertEqual(s.sessions[Pair(12, "code", "sage")], "S8")
        self.assertIn("phase 2", buf.getvalue())

    def test_a_phase_one_failure_does_not_skip_phase_two(self):
        # Only a limit withholds phase 2. An ordinary failure is one persona's
        # problem, and Sage may still have siblings' comments to read.
        s = phased([failed(), ok("S2"), ok("S3"), ok("S4")], 1)
        with contextlib.redirect_stdout(io.StringIO()):
            s.run_cycle(s.build_groups([(12, "code")]))
        self.assertIn("sage", [p.persona for p in s.attempted])

    def test_phase_two_alone(self):
        s = phased([ok("S1")], 1)
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, [Pair(12, "code", "sage")])
        self.assertEqual(list(results), [Pair(12, "code", "sage")])

    def test_phase_one_alone(self):
        s = phased([ok("S1")], 1)
        group = s.build_groups([(12, "code")])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            results = s.run_group(group, [Pair(12, "code", "red_team")])
        self.assertEqual(list(results), [Pair(12, "code", "red_team")])

    def test_workers_are_sized_per_phase(self):
        s = phased([], 0)
        group = s.build_groups([(12, "code")])[0]
        phase_one = [p for p in group.pairs if p.persona != "sage"]
        self.assertEqual(s.workers_for(group, phase_one), 3)
        self.assertEqual(s.workers_for(group, [Pair(12, "code", "sage")]), 1)

class IdleRotationTest(unittest.TestCase):
    RT = Pair(12, "code", "red_team")
    A = signals.Signal("a" * 40, "code", "")
    B = signals.Signal("b" * 40, "code", "")

    def setUp(self):
        self.now = 1000.0

    def _sup(self, results=(), idle=7200, **kwargs):
        return supervisor(results, session_max_idle=idle, clock=lambda: self.now, **kwargs)

    def _cycle(self, s, sig):
        """Run RT's group once; return the session it was handed, or None."""
        handed = []
        inner = s._run_one

        def spy(pair, prompt, session_id):
            handed.append(session_id)
            return inner(pair, prompt, session_id)
        s._run_one = spy
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                s.run_cycle(grouped(self.RT), {12: sig})
        finally:
            del s._run_one
        return handed

    def test_a_recent_session_is_resumed(self):
        s = self._sup([ok("S1")])
        self._cycle(s, self.A)
        self.now += 7199
        self.assertEqual(self._cycle(s, self.B), ["S1"])

    def test_an_idle_session_is_replaced_and_the_round_goes_on(self):
        s = self._sup([ok("S1"), ok("S2")])
        self._cycle(s, self.A)
        self.now += 7200
        self.assertEqual(self._cycle(s, self.B), [None])
        self.assertEqual(s.sessions[self.RT], "S2")
        self.assertEqual(s.rounds[self.RT], 2)
        self.assertEqual(s.passes_done[self.RT], 1)

    def test_idling_alone_never_buys_a_review(self):
        # The gate runs any pair with no session, so a session dropped before
        # its pair was due would review an unchanged PR.
        s = self._sup([ok("S1")])
        self._cycle(s, self.A)
        self.now += 10 ** 6
        self.assertEqual(self._cycle(s, self.A), [])
        self.assertEqual(s.sessions[self.RT], "S1")

    def test_a_session_a_limit_cut_is_resumed_however_long_the_limit_lasts(self):
        # It may have posted half its findings, and a fresh one would post
        # them again.
        s = self._sup([ok("S1"), limited("S1")])
        self._cycle(s, self.A)
        self._cycle(s, self.B)
        self.now += 10 ** 6
        self.assertEqual(self._cycle(s, self.B), ["S1"])

    def test_zero_turns_it_off(self):
        s = self._sup([ok("S1")], idle=0)
        self._cycle(s, self.A)
        self.now += 10 ** 6
        self.assertEqual(self._cycle(s, self.B), ["S1"])

    def test_a_fresh_session_is_told_the_commit_it_last_reviewed(self):
        s = self._sup([ok("S1")])
        self._cycle(s, self.A)
        self.assertNotIn("a" * 40, s.system_prompt_for(self.RT))
        s.sessions.clear()
        self.assertIn("up to commit " + "a" * 40, s.system_prompt_for(self.RT))

    def test_a_first_review_is_told_nothing(self):
        self.assertNotIn("up to commit", self._sup().system_prompt_for(self.RT))


class CarryUnchangedDiffTest(unittest.TestCase):
    RT = Pair(12, "code", "red_team")
    SG = Pair(12, "code", "sage")
    GROUP = review_loop.Group(12, "code", (RT, SG))
    OLD = signals.Signal("a" * 40, "code", "t1")
    NEW = signals.Signal("b" * 40, "code", "t1")

    def _reviewed(self, rt=None, sg=None):
        s = supervisor([])
        for pair, sig in ((self.RT, rt or self.OLD), (self.SG, sg or self.OLD)):
            s.sessions[pair] = "S"
            s.reviewed[pair] = sig
        return s

    def test_a_base_merge_runs_nobody(self):
        s = self._reviewed()
        line = s.carry_unchanged_diff(12, self.NEW, lambda a, b: True)
        self.assertIn("bbbbbbb", line)
        self.assertEqual(s.pairs_to_run(self.GROUP, self.NEW), [])
        # Said once: the fingerprint has caught up.
        self.assertIsNone(s.carry_unchanged_diff(12, self.NEW, lambda a, b: True))

    def test_a_real_change_runs_everybody(self):
        s = self._reviewed()
        self.assertIsNone(s.carry_unchanged_diff(12, self.NEW, lambda a, b: False))
        self.assertEqual(s.pairs_to_run(self.GROUP, self.NEW), [self.RT, self.SG])

    def test_a_persona_that_missed_a_real_change_still_runs(self):
        s = self._reviewed(sg=signals.Signal("c" * 40, "code", "t1"))
        s.carry_unchanged_diff(12, self.NEW, lambda a, b: a == "a" * 40)
        self.assertEqual(s.pairs_to_run(self.GROUP, self.NEW), [self.SG])

    def test_a_comment_alongside_the_merge_still_reviews(self):
        s = self._reviewed()
        spoke = signals.Signal("b" * 40, "code", "t2")
        self.assertIsNone(s.carry_unchanged_diff(
            12, spoke, lambda a, b: self.fail("no need to diff")))
        self.assertEqual(s.pairs_to_run(self.GROUP, spoke), [self.RT, self.SG])

    def test_a_retargeted_pr_is_reviewed(self):
        # Merging the new base adds nothing to the old head, and the PR's diff
        # against that base still holds commits nobody reviewed.
        was = replace(self.OLD, base_ref="main")
        now = replace(self.NEW, base_ref="release")
        s = self._reviewed(rt=was, sg=was)
        s.held[12] = was
        self.assertIsNone(s.carry_unchanged_diff(
            12, now, lambda a, b: self.fail("no need to diff")))
        self.assertEqual(s.pairs_to_run(self.GROUP, now), [self.RT, self.SG])

    def test_a_retarget_alone_is_not_a_change(self):
        s = self._reviewed(rt=replace(self.OLD, base_ref="main"))
        self.assertEqual(s.pairs_to_run(self.GROUP, replace(self.OLD, base_ref="release")), [])

    def test_an_unmoved_or_unread_pr_costs_no_git(self):
        s = self._reviewed()
        for sig in (self.OLD, None):
            self.assertIsNone(s.carry_unchanged_diff(
                12, sig, lambda a, b: self.fail("no need to diff")))

    def test_the_restart_hold_survives_a_base_merge(self):
        s = supervisor([])
        held = signals.Signal("a" * 40, "code", "", own_head="aaaaaaa", own_head_since="t2")
        merged = signals.Signal("b" * 40, "code", "", own_head="aaaaaaa", own_head_since="t2")
        self.assertIsNotNone(s.note_signal(12, held))
        self.assertIsNotNone(s.carry_unchanged_diff(12, merged, lambda a, b: True))
        self.assertIsNone(s.note_signal(12, merged))
        self.assertEqual(s.pairs_to_run(self.GROUP, merged), [])

    def test_a_restart_after_a_skipped_merge_holds(self):
        # The merge was never reviewed, so no comment names its commit.
        merged = signals.Signal("b" * 40, "code", "", own_head="aaaaaaa", own_head_since="t2")
        for same, held in ((True, True), (False, False)):
            s = supervisor([])
            line = s.note_signal(12, merged, lambda a, b: same)
            self.assertEqual(line is not None, held)
