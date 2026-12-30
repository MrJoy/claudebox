import contextlib
import io
import json
import subprocess
import unittest

import _path  # noqa: F401

import gh
import signals
from common import ConfigError


class Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def runner(*results):
    """A subprocess.run stand-in that returns each result in turn and records argv."""
    calls = []
    queue = list(results)

    def run(argv, **kwargs):
        calls.append(argv)
        return queue.pop(0) if queue else Result(0, "")

    run.calls = calls
    return run


class TruthyTest(unittest.TestCase):
    def test_accepts_the_three_spellings_any_case(self):
        for v in ("1", "true", "TRUE", "yes", "Yes"):
            self.assertTrue(gh.pr_truthy(v), v)

    def test_rejects_everything_else(self):
        for v in (None, "", "0", "false", "no", "y", "on"):
            self.assertFalse(gh.pr_truthy(v), repr(v))

    def test_does_not_strip_whitespace(self):
        # The shell version pipes through tr without trimming, so " true" was
        # falsy. Preserved rather than improved: an operator whose .env has a
        # stray space gets today's behavior, not a new one.
        self.assertFalse(gh.pr_truthy(" true"))


class ParsePrIdsTest(unittest.TestCase):
    def test_comma_separated(self):
        self.assertEqual(gh.parse_pr_ids("12,15,20"), [12, 15, 20])

    def test_whitespace_separated(self):
        self.assertEqual(gh.parse_pr_ids("12 15  20"), [12, 15, 20])

    def test_mixed_separators(self):
        self.assertEqual(gh.parse_pr_ids("12, 15,20"), [12, 15, 20])

    def test_a_repeated_pr_id_is_kept_once_in_the_order_given(self):
        self.assertEqual(gh.parse_pr_ids("20,12,20 012,15,12"), [20, 12, 15])

    def test_non_numeric_is_refused(self):
        with self.assertRaises(ConfigError) as cm:
            gh.parse_pr_ids("12,abc")
        self.assertIn("non-numeric", str(cm.exception))

    def test_glob_is_refused_not_expanded(self):
        with self.assertRaises(ConfigError):
            gh.parse_pr_ids("*")

    def test_negative_is_refused(self):
        with self.assertRaises(ConfigError):
            gh.parse_pr_ids("-3")

    def test_empty_yields_nothing(self):
        self.assertEqual(gh.parse_pr_ids(""), [])

    def test_a_digit_int_refuses_is_a_config_error(self):
        # str.isdigit() is True for '\u00b2' and int() then raises, so a bare
        # isdigit() gate turned a typo into a ValueError traceback instead of
        # the startup error the docs promise.
        self.assertTrue("\u00b2".isdigit())
        with self.assertRaises(ConfigError):
            gh.parse_pr_ids("\u00b2")

    def test_a_non_ascii_numeral_is_refused(self):
        # The shell's `*[!0-9]*` guard died on these; int() would quietly read
        # '\u0661\u0662' as 12 and review a PR nobody named.
        with self.assertRaises(ConfigError):
            gh.parse_pr_ids("\u0661\u0662")


class SelectorTest(unittest.TestCase):
    def test_exactly_one_required(self):
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({})
        self.assertIn("no PR selector set", str(cm.exception))

    def test_more_than_one_is_refused(self):
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({"PR_ALL": "1", "PR_IDS": "3"})
        self.assertIn("multiple PR selectors", str(cm.exception))

    def test_each_selector(self):
        self.assertEqual(gh.resolve_pr_selection({"PR_ALL": "true"}), "all")
        self.assertEqual(gh.resolve_pr_selection({"PR_ASSIGNEE": "me"}), "assignee")
        self.assertEqual(gh.resolve_pr_selection({"PR_AUTHOR": "me"}), "author")
        self.assertEqual(gh.resolve_pr_selection({"PR_IDS": "3"}), "ids")
        self.assertEqual(gh.resolve_pr_selection({"PR_SEARCH": "is:open"}), "search")
        self.assertEqual(gh.resolve_pr_selection({"PR_NEW": "1"}), "new")

    def test_falsy_pr_all_does_not_count_as_a_selector(self):
        with self.assertRaises(ConfigError):
            gh.resolve_pr_selection({"PR_ALL": "0"})

    def test_falsy_pr_new_does_not_count_as_a_selector(self):
        # A boolean flag like PR_ALL, so the same falsy-does-not-count rule.
        with self.assertRaises(ConfigError):
            gh.resolve_pr_selection({"PR_NEW": "0"})

    def test_pr_new_collides_with_another_selector(self):
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({"PR_NEW": "1", "PR_ALL": "1"})
        self.assertIn("multiple PR selectors", str(cm.exception))

    def test_pr_new_combines_with_assignee(self):
        # --new narrows --assignee rather than competing with it.
        env = {"PR_NEW": "1", "PR_ASSIGNEE": "me"}
        self.assertEqual(gh.resolve_pr_selection(env), "assignee")
        self.assertTrue(gh.wants_new("assignee", env))
        # ...and only that pair: a third selector beside it is still refused,
        # not swallowed by the exception.
        with self.assertRaises(ConfigError):
            gh.resolve_pr_selection(dict(env, PR_ALL="1"))

    def test_pr_exclude_is_not_a_selector(self):
        # It narrows a selector, so it neither satisfies nor breaks exactly-one.
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({"PR_EXCLUDE": "3"})
        self.assertIn("no PR selector set", str(cm.exception))
        self.assertEqual(
            gh.resolve_pr_selection({"PR_AUTHOR": "me", "PR_EXCLUDE": "3,4"}), "author")

    def test_bad_pr_exclude_fails_at_startup_naming_itself(self):
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({"PR_ALL": "1", "PR_EXCLUDE": "3,#4"})
        self.assertIn("PR_EXCLUDE", str(cm.exception))

    def test_pr_new_combines_with_author(self):
        # The same narrowing --assignee gets, and the same limit on it.
        env = {"PR_NEW": "1", "PR_AUTHOR": "me"}
        self.assertEqual(gh.resolve_pr_selection(env), "author")
        self.assertTrue(gh.wants_new("author", env))
        with self.assertRaises(ConfigError):
            gh.resolve_pr_selection(dict(env, PR_ALL="1"))

    def test_author_and_assignee_together_are_refused(self):
        # PR_NEW beside them must not hide the collision either.
        for env in ({"PR_AUTHOR": "me", "PR_ASSIGNEE": "me"},
                    {"PR_AUTHOR": "me", "PR_ASSIGNEE": "me", "PR_NEW": "1"}):
            with self.assertRaises(ConfigError) as cm:
                gh.resolve_pr_selection(env)
            self.assertIn("multiple PR selectors", str(cm.exception))

    def test_wants_new_is_false_for_a_plain_author(self):
        self.assertFalse(gh.wants_new("author", {"PR_AUTHOR": "me"}))

    def test_pr_author_is_named_in_the_no_selector_message(self):
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({})
        self.assertIn("PR_AUTHOR", str(cm.exception))
        self.assertIn("--author", str(cm.exception))

    def test_wants_new_is_false_for_a_plain_assignee(self):
        self.assertFalse(gh.wants_new("assignee", {"PR_ASSIGNEE": "me"}))
        self.assertTrue(gh.wants_new("new", {"PR_NEW": "1"}))

    def test_pr_new_is_named_in_the_no_selector_message(self):
        with self.assertRaises(ConfigError) as cm:
            gh.resolve_pr_selection({})
        self.assertIn("PR_NEW", str(cm.exception))

    def test_bad_ids_fail_at_startup_not_every_cycle(self):
        with self.assertRaises(ConfigError):
            gh.resolve_pr_selection({"PR_IDS": "12,abc"})


def snap(number, mode, head_oid="", updated_at=""):
    return gh.PRSnapshot(number=number, mode=mode, head_oid=head_oid, updated_at=updated_at)


class PrModesTest(unittest.TestCase):
    def test_list_payload_routes_by_label(self):
        payload = [
            {"number": 12, "labels": [{"name": "plan"}]},
            {"number": 13, "labels": [{"name": "bug"}]},
        ]
        self.assertEqual(gh.pr_modes(payload, "plan"), [snap(12, "plan"), snap(13, "code")])

    def test_single_object_payload(self):
        self.assertEqual(
            gh.pr_modes({"number": 12, "labels": []}, "plan"), [snap(12, "code")]
        )

    def test_missing_labels_key_is_code_mode(self):
        # `.labels[]?` in the jq version read a missing key as no labels, so a PR
        # object arriving without one is code mode: the same answer an unlabeled
        # PR gets.
        self.assertEqual(gh.pr_modes({"number": 12}, "plan"), [snap(12, "code")])

    def test_null_number_is_dropped(self):
        # An unguarded .number once produced a candidate PR literally named
        # `null`, which the loop would then review in YOLO mode.
        self.assertEqual(gh.pr_modes([{"number": None, "labels": []}], "plan"), [])

    def test_missing_number_is_dropped(self):
        self.assertEqual(gh.pr_modes([{"labels": []}], "plan"), [])

    def test_empty_list_yields_nothing(self):
        self.assertEqual(gh.pr_modes([], "plan"), [])

    def test_custom_plan_label(self):
        payload = [{"number": 12, "labels": [{"name": "design"}]}]
        self.assertEqual(gh.pr_modes(payload, "design"), [snap(12, "plan")])

    def test_label_without_a_name_key_does_not_crash(self):
        payload = [{"number": 12, "labels": [{"color": "f00"}]}]
        self.assertEqual(gh.pr_modes(payload, "plan"), [snap(12, "code")])

    def test_the_base_branch_rides_along(self):
        payload = [{"number": 12, "labels": [], "baseRefName": "develop"},
                   {"number": 13, "labels": []}, {"number": 14, "baseRefName": None}]
        self.assertEqual([s.base_ref for s in gh.pr_modes(payload, "plan")],
                         ["develop", "", ""])

    def test_head_and_update_time_ride_along(self):
        payload = [{"number": 12, "labels": [], "headRefOid": "abc123",
                     "updatedAt": "2026-08-31T12:00:00Z"}]
        self.assertEqual(
            gh.pr_modes(payload, "plan"),
            [snap(12, "code", head_oid="abc123", updated_at="2026-08-31T12:00:00Z")],
        )


class SnapshotTest(unittest.TestCase):
    ENV = {"GITHUB_REPOSITORY": "o/r", "PLAN_LABEL": "plan"}

    def test_list_payload_carries_head_and_update_time(self):
        payload = json.dumps([
            {"number": 12, "labels": [], "headRefOid": "abc123",
             "updatedAt": "2026-08-31T12:00:00Z"},
        ])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run)
        self.assertEqual(
            got,
            [gh.PRSnapshot(number=12, mode="code", head_oid="abc123",
                           updated_at="2026-08-31T12:00:00Z")],
        )

    def test_stage_one_asks_for_the_new_fields(self):
        run = runner(Result(0, "[]"))
        gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run)
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName", run.calls[0])

    def test_ids_selector_asks_for_the_new_fields(self):
        run = runner(Result(0, json.dumps(
            {"number": 12, "labels": [], "headRefOid": "abc123",
             "updatedAt": "2026-08-31T12:00:00Z"})))
        gh.enumerate_candidate_prs("ids", dict(self.ENV, PR_IDS="12"), run=run)
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName", run.calls[0])

    def test_missing_fields_become_empty_strings(self):
        # A gh that answers without them must not crash the cycle; an empty
        # head_oid simply never matches a recorded one, so the PR is reviewed.
        payload = json.dumps([{"number": 12, "labels": []}])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run)
        self.assertEqual(got[0].head_oid, "")
        self.assertEqual(got[0].updated_at, "")


class EnumerateTest(unittest.TestCase):
    ENV = {"GITHUB_REPOSITORY": "owner/repo", "PLAN_LABEL": "plan"}

    def test_all_selector_calls_gh_pr_list_once(self):
        run = runner(Result(0, json.dumps([{"number": 12, "labels": []}])))
        got = gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run)
        self.assertEqual(got, [snap(12, "code")])
        self.assertEqual(len(run.calls), 1)
        self.assertIn("--json", run.calls[0])
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName", run.calls[0])

    def test_list_order_is_kept_by_default(self):
        run = runner(Result(0, json.dumps([{"number": n, "labels": []} for n in (30, 12, 21)])))
        got = gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run)
        self.assertEqual([s.number for s in got], [30, 12, 21])

    def test_oldest_first_sorts_a_list_by_number(self):
        run = runner(Result(0, json.dumps([{"number": n, "labels": []} for n in (30, 12, 21)])))
        got = gh.enumerate_candidate_prs(
            "all", dict(self.ENV, PR_ALL="1", OLDEST_FIRST="1"), run=run)
        self.assertEqual([s.number for s in got], [12, 21, 30])

    def test_oldest_first_sorts_ids_too(self):
        run = runner(
            Result(0, json.dumps({"number": 13, "labels": []})),
            Result(0, json.dumps({"number": 12, "labels": []})),
        )
        got = gh.enumerate_candidate_prs(
            "ids", dict(self.ENV, PR_IDS="13,12", OLDEST_FIRST="1"), run=run)
        self.assertEqual([s.number for s in got], [12, 13])

    def test_oldest_first_off_keeps_ids_as_written(self):
        run = runner(
            Result(0, json.dumps({"number": 13, "labels": []})),
            Result(0, json.dumps({"number": 12, "labels": []})),
        )
        got = gh.enumerate_candidate_prs(
            "ids", dict(self.ENV, PR_IDS="13,12", OLDEST_FIRST="0"), run=run)
        self.assertEqual([s.number for s in got], [13, 12])

    def test_exclude_narrows_a_list_selector(self):
        payload = [
            {"number": n, "labels": [], "author": {"login": "MrJoy"}}
            for n in (1837, 1836, 1800, 1754, 1630)
        ] + [{"number": 1700, "labels": [], "author": {"login": "someone"}}]
        run = runner(Result(0, json.dumps(payload)))
        env = dict(self.ENV, PR_AUTHOR="mrjoy", PR_EXCLUDE="1630,1754,1836,1837")
        got = gh.enumerate_candidate_prs("author", env, run=run)
        self.assertEqual([s.number for s in got], [1800])

    def test_exclude_combines_with_oldest_first(self):
        run = runner(Result(0, json.dumps([{"number": n, "labels": []} for n in (30, 12, 21)])))
        env = dict(self.ENV, PR_ALL="1", PR_EXCLUDE="21", OLDEST_FIRST="1")
        got = gh.enumerate_candidate_prs("all", env, run=run)
        self.assertEqual([s.number for s in got], [12, 30])

    def test_exclude_skips_the_lookup_for_an_excluded_id(self):
        run = runner(Result(0, json.dumps({"number": 13, "labels": []})))
        env = dict(self.ENV, PR_IDS="12,13", PR_EXCLUDE="12")
        got = gh.enumerate_candidate_prs("ids", env, run=run)
        self.assertEqual([s.number for s in got], [13])
        self.assertEqual(len(run.calls), 1)
        self.assertIn("13", run.calls[0])

    def test_failed_list_yields_nothing(self):
        run = runner(Result(1, ""))
        self.assertEqual(
            gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run), []
        )

    def test_unparseable_list_yields_nothing(self):
        run = runner(Result(0, "not json"))
        self.assertEqual(
            gh.enumerate_candidate_prs("all", dict(self.ENV, PR_ALL="1"), run=run), []
        )

    def test_ids_selector_looks_each_pr_up(self):
        run = runner(
            Result(0, json.dumps({"number": 12, "labels": [{"name": "plan"}]})),
            Result(0, json.dumps({"number": 13, "labels": []})),
        )
        got = gh.enumerate_candidate_prs("ids", dict(self.ENV, PR_IDS="12,13"), run=run)
        self.assertEqual(got, [snap(12, "plan"), snap(13, "code")])
        self.assertEqual(len(run.calls), 2)

    def test_ids_failed_lookup_skips_that_pr_only(self):
        # It is never guessed into code mode: a wrong-mode review posts real
        # comments on a real PR and cannot be taken back, where a skip is one
        # log line and a retry next cycle.
        run = runner(Result(1, ""), Result(0, json.dumps({"number": 13, "labels": []})))
        got = gh.enumerate_candidate_prs("ids", dict(self.ENV, PR_IDS="12,13"), run=run)
        self.assertEqual(got, [snap(13, "code")])

    def test_ids_empty_but_successful_lookup_skips(self):
        # A gh that exits 0 with empty stdout must not drop the PR silently.
        run = runner(Result(0, "   "))
        self.assertEqual(
            gh.enumerate_candidate_prs("ids", dict(self.ENV, PR_IDS="12"), run=run), []
        )

    def test_ids_unparseable_output_skips(self):
        # gh exits 0 but stdout is not JSON. Skipping is the only safe answer:
        # guessing code mode would post a code review on a plan PR, which cannot
        # be taken back, where a skip costs one WARN and a retry next cycle.
        run = runner(Result(0, "not json"))
        self.assertEqual(
            gh.enumerate_candidate_prs("ids", dict(self.ENV, PR_IDS="12"), run=run), []
        )

    def test_ids_object_without_a_number_skips(self):
        run = runner(Result(0, json.dumps({"labels": []})))
        self.assertEqual(
            gh.enumerate_candidate_prs("ids", dict(self.ENV, PR_IDS="12"), run=run), []
        )

    def test_assignee_selector_lists_open_prs_and_filters_client_side(self):
        # gh pr list --assignee is search-backed, and GitHub's issue/PR search
        # returns nothing for a fine-grained / privilege-minimized token, so the
        # selector once silently saw no PRs. Enumerate open PRs the non-search
        # way and match the assignee ourselves.
        payload = json.dumps([
            {"number": 12, "labels": [], "assignees": [{"login": "MrJoy"}]},
            {"number": 13, "labels": [], "assignees": [{"login": "alice"}]},
        ])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs("assignee", dict(self.ENV, PR_ASSIGNEE="MrJoy"), run=run)
        self.assertEqual(got, [snap(12, "code")])
        argv = run.calls[0]
        self.assertNotIn("--assignee", argv)
        self.assertIn("--state", argv)
        self.assertIn("assignees", " ".join(argv))
        self.assertEqual(len(run.calls), 1)

    def test_assignee_match_is_case_insensitive(self):
        # GitHub logins are case-insensitive, and the search-backed --assignee
        # matched that way, so preserve it.
        payload = json.dumps([{"number": 12, "labels": [],
                               "assignees": [{"login": "MrJoy"}]}])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs("assignee", dict(self.ENV, PR_ASSIGNEE="mrjoy"), run=run)
        self.assertEqual(got, [snap(12, "code")])

    def test_assignee_pr_with_no_assignees_is_excluded(self):
        payload = json.dumps([{"number": 12, "labels": []}])
        run = runner(Result(0, payload))
        self.assertEqual(
            gh.enumerate_candidate_prs("assignee", dict(self.ENV, PR_ASSIGNEE="MrJoy"), run=run), []
        )

    def test_assignee_one_of_several_assignees_matches(self):
        payload = json.dumps([{"number": 12, "labels": [],
                               "assignees": [{"login": "alice"}, {"login": "MrJoy"}]}])
        run = runner(Result(0, payload))
        self.assertEqual(
            gh.enumerate_candidate_prs("assignee", dict(self.ENV, PR_ASSIGNEE="MrJoy"), run=run),
            [snap(12, "code")],
        )

    def test_author_selector_lists_open_prs_and_filters_client_side(self):
        # gh pr list --author is search-backed, like --assignee, so it gets the
        # same treatment: list open PRs the non-search way and match here.
        payload = json.dumps([
            {"number": 12, "labels": [], "author": {"login": "MrJoy"}},
            {"number": 13, "labels": [], "author": {"login": "alice"}},
        ])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs("author", dict(self.ENV, PR_AUTHOR="MrJoy"), run=run)
        self.assertEqual(got, [snap(12, "code")])
        argv = run.calls[0]
        self.assertNotIn("--author", argv)
        self.assertNotIn("--search", argv)
        self.assertIn("--state", argv)
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName,author", argv)
        self.assertEqual(len(run.calls), 1)

    def test_author_match_is_case_insensitive(self):
        payload = json.dumps([{"number": 12, "labels": [], "author": {"login": "MrJoy"}}])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs("author", dict(self.ENV, PR_AUTHOR="mrjoy"), run=run)
        self.assertEqual(got, [snap(12, "code")])

    def test_author_pr_with_no_usable_author_is_excluded(self):
        # A deleted account comes back as a null author, or with no login.
        payload = json.dumps([
            {"number": 12, "labels": []},
            {"number": 13, "labels": [], "author": None},
            {"number": 14, "labels": [], "author": {}},
            {"number": 15, "labels": [], "author": "MrJoy"},
        ])
        run = runner(Result(0, payload))
        self.assertEqual(
            gh.enumerate_candidate_prs("author", dict(self.ENV, PR_AUTHOR="MrJoy"), run=run), []
        )

    def test_author_matches_a_bot_by_the_login_gh_reports(self):
        payload = json.dumps([{"number": 12, "labels": [],
                               "author": {"login": "app/dependabot", "is_bot": True}}])
        run = runner(Result(0, payload))
        self.assertEqual(
            gh.enumerate_candidate_prs("author", dict(self.ENV, PR_AUTHOR="app/dependabot"),
                                       run=run),
            [snap(12, "code")],
        )

    def test_author_with_new_keeps_only_prs_created_after_the_baseline(self):
        payload = json.dumps([
            {"number": 12, "labels": [], "createdAt": "2026-09-16T10:00:00Z",
             "author": {"login": "MrJoy"}},
            {"number": 13, "labels": [], "createdAt": "2026-09-16T10:00:01Z",
             "author": {"login": "MrJoy"}},
            {"number": 14, "labels": [], "createdAt": "2026-09-16T11:00:00Z",
             "author": {"login": "alice"}},
        ])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs(
            "author", dict(self.ENV, PR_AUTHOR="MrJoy", PR_NEW="1"), run=run,
            since="2026-09-16T10:00:00Z",
        )
        self.assertEqual(got, [snap(13, "code")])
        self.assertNotIn("--search", run.calls[0])
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName,author,createdAt", run.calls[0])

    def test_author_with_new_without_a_baseline_is_a_config_error(self):
        # Asserts the message, not just the type: an enumerate_candidate_prs
        # with no author arm raises ConfigError too ("unknown PR selector").
        run = runner(Result(0, "[]"))
        with self.assertRaises(ConfigError) as cm:
            gh.enumerate_candidate_prs(
                "author", dict(self.ENV, PR_AUTHOR="MrJoy", PR_NEW="1"), run=run)
        self.assertIn("PR_NEW with PR_AUTHOR needs a baseline timestamp", str(cm.exception))

    def test_search_selector_passes_the_query(self):
        run = runner(Result(0, "[]"))
        gh.enumerate_candidate_prs("search", dict(self.ENV, PR_SEARCH="is:open"), run=run)
        self.assertIn("--search", run.calls[0])
        self.assertIn("is:open", run.calls[0])

    def test_new_selector_searches_for_prs_created_after_the_baseline(self):
        run = runner(Result(0, json.dumps([{"number": 12, "labels": []}])))
        got = gh.enumerate_candidate_prs(
            "new", dict(self.ENV, PR_NEW="1"), run=run,
            since="2026-09-16T10:00:00Z",
        )
        self.assertEqual(got, [snap(12, "code")])
        self.assertEqual(len(run.calls), 1)
        self.assertIn("--search", run.calls[0])
        self.assertIn("is:open created:>2026-09-16T10:00:00Z", run.calls[0])
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName", run.calls[0])

    def test_assignee_with_new_keeps_only_prs_created_after_the_baseline(self):
        # Filtered client-side, like the assignee match, so it stays off the
        # search API a privilege-minimized token cannot use.
        payload = json.dumps([
            {"number": 11, "labels": [], "createdAt": "2026-09-16T09:59:59Z",
             "assignees": [{"login": "MrJoy"}]},
            {"number": 12, "labels": [], "createdAt": "2026-09-16T10:00:00Z",
             "assignees": [{"login": "MrJoy"}]},
            {"number": 13, "labels": [], "createdAt": "2026-09-16T10:00:01Z",
             "assignees": [{"login": "MrJoy"}]},
            {"number": 14, "labels": [], "createdAt": "2026-09-16T11:00:00Z",
             "assignees": [{"login": "alice"}]},
        ])
        run = runner(Result(0, payload))
        got = gh.enumerate_candidate_prs(
            "assignee", dict(self.ENV, PR_ASSIGNEE="MrJoy", PR_NEW="1"), run=run,
            since="2026-09-16T10:00:00Z",
        )
        self.assertEqual(got, [snap(13, "code")])
        self.assertNotIn("--search", run.calls[0])
        self.assertIn("number,labels,headRefOid,updatedAt,baseRefName,assignees,createdAt", run.calls[0])

    def test_assignee_with_new_without_a_baseline_is_a_config_error(self):
        run = runner(Result(0, "[]"))
        with self.assertRaises(ConfigError):
            gh.enumerate_candidate_prs(
                "assignee", dict(self.ENV, PR_ASSIGNEE="MrJoy", PR_NEW="1"), run=run)

    def test_new_selector_without_a_baseline_is_a_config_error(self):
        # main captures the baseline once at process start and always passes it;
        # a "new" arm with no since is a wiring bug, not a malformed gh query to
        # send blindly (created:> with nothing after it matches every PR).
        run = runner(Result(0, "[]"))
        with self.assertRaises(ConfigError):
            gh.enumerate_candidate_prs("new", dict(self.ENV, PR_NEW="1"), run=run)


def enumerate_log(selector, env, run):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        got = gh.enumerate_candidate_prs(selector, env, run=run)
    return got, buf.getvalue()


class SkipDraftsTest(unittest.TestCase):
    ENV = {"GITHUB_REPOSITORY": "owner/repo", "PLAN_LABEL": "plan"}
    FIELDS = "number,labels,headRefOid,updatedAt,baseRefName"

    def list_of(self, *drafts):
        return json.dumps([{"number": n, "labels": [], "isDraft": d} for n, d in drafts])

    def test_skip_drafts_drops_a_draft_from_a_list(self):
        run = runner(Result(0, self.list_of((30, True), (12, False), (21, False))))
        got, out = enumerate_log("all", dict(self.ENV, PR_ALL="1", SKIP_DRAFTS="1"), run)
        self.assertEqual([s.number for s in got], [12, 21])
        self.assertIn(self.FIELDS + ",isDraft", run.calls[0])
        self.assertIn("Skipping draft PRs: #30", out)

    def test_drafts_are_kept_and_not_asked_about_without_it(self):
        run = runner(Result(0, self.list_of((30, True), (12, False))))
        got, out = enumerate_log("all", dict(self.ENV, PR_ALL="1"), run)
        self.assertEqual([s.number for s in got], [30, 12])
        self.assertIn(self.FIELDS, run.calls[0])
        self.assertNotIn("draft", out.lower())

    def test_skip_drafts_applies_to_the_author_filter(self):
        payload = json.dumps([
            {"number": 5, "labels": [], "isDraft": True, "author": {"login": "MrJoy"}},
            {"number": 6, "labels": [], "isDraft": False, "author": {"login": "MrJoy"}},
        ])
        run = runner(Result(0, payload))
        got, _ = enumerate_log(
            "author", dict(self.ENV, PR_AUTHOR="MrJoy", SKIP_DRAFTS="1"), run)
        self.assertEqual([s.number for s in got], [6])
        self.assertIn(self.FIELDS + ",isDraft,author", run.calls[0])

    def test_skip_drafts_applies_to_ids(self):
        run = runner(
            Result(0, json.dumps({"number": 12, "labels": [], "isDraft": True})),
            Result(0, json.dumps({"number": 13, "labels": [], "isDraft": False})),
        )
        got, out = enumerate_log("ids", dict(self.ENV, PR_IDS="12,13", SKIP_DRAFTS="1"), run)
        self.assertEqual([s.number for s in got], [13])
        self.assertIn(self.FIELDS + ",isDraft", run.calls[0])
        self.assertIn("Skipping draft PRs: #12", out)

    def test_skip_drafts_applies_to_search_and_new(self):
        for selector, env in (("search", {"PR_SEARCH": "is:open"}), ("new", {"PR_NEW": "1"})):
            run = runner(Result(0, self.list_of((7, True), (8, False))))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                got = gh.enumerate_candidate_prs(
                    selector, dict(self.ENV, SKIP_DRAFTS="1", **env), run=run,
                    since="2026-12-14T00:00:00Z")
            self.assertEqual([s.number for s in got], [8], selector)
            self.assertIn(self.FIELDS + ",isDraft", run.calls[0], selector)

    def test_a_missing_is_draft_is_reviewed(self):
        # A gh that answers without the field must not hide a PR: skipping a
        # PR wrongly loses its review, reviewing a draft costs some comments.
        run = runner(Result(0, json.dumps([{"number": 12, "labels": []},
                                           {"number": 13, "labels": [], "isDraft": None}])))
        got, _ = enumerate_log("all", dict(self.ENV, PR_ALL="1", SKIP_DRAFTS="1"), run)
        self.assertEqual([s.number for s in got], [12, 13])

    def test_an_excluded_draft_is_not_named_as_skipped(self):
        run = runner(Result(0, self.list_of((30, True), (31, True), (12, False))))
        env = dict(self.ENV, PR_ALL="1", SKIP_DRAFTS="1", PR_EXCLUDE="31")
        got, out = enumerate_log("all", env, run)
        self.assertEqual([s.number for s in got], [12])
        self.assertIn("Skipping draft PRs: #30.", out)

    def test_skip_drafts_combines_with_oldest_first(self):
        run = runner(Result(0, self.list_of((30, False), (12, True), (21, False))))
        env = dict(self.ENV, PR_ALL="1", SKIP_DRAFTS="1", OLDEST_FIRST="1")
        got, _ = enumerate_log("all", env, run)
        self.assertEqual([s.number for s in got], [21, 30])


class WarningTest(unittest.TestCase):
    """The log lines are the entire observable effect of two decisions, so
    nothing else can pin them."""

    ENV = {"GITHUB_REPOSITORY": "owner/repo", "PLAN_LABEL": "plan"}

    def test_a_failed_list_says_so(self):
        # The one deliberate departure from a faithful port: the shell logged
        # the same "No candidate PRs" line whether gh failed or there simply
        # were none, so a broken token read as a quiet repo.
        _, out = enumerate_log("all", dict(self.ENV, PR_ALL="1"), runner(Result(1, "")))
        self.assertIn("`gh pr list` failed or returned nothing usable", out)
        self.assertIn("'all'", out)

    def test_a_list_that_simply_found_nothing_does_not_warn(self):
        _, out = enumerate_log("all", dict(self.ENV, PR_ALL="1"), runner(Result(0, "[]")))
        self.assertNotIn("WARN", out)

    def test_an_ids_lookup_that_yields_nothing_says_so(self):
        # Without the WARN the PR vanishes from the cycle silently, which reads
        # exactly like having been reviewed clean.
        _, out = enumerate_log("ids", dict(self.ENV, PR_IDS="12"), runner(Result(0, "   ")))
        self.assertIn("could not read labels for PR #12", out)

    def test_ghs_own_stderr_reaches_the_log(self):
        # capture_output means gh no longer writes into the container log
        # itself, so a rate limit, a 401 and a bad --search query would
        # otherwise be one indistinguishable generic WARN.
        run = runner(Result(1, "", "gh: API rate limit exceeded for user"))
        _, out = enumerate_log("all", dict(self.ENV, PR_ALL="1"), run)
        self.assertIn("API rate limit exceeded", out)

    def test_ghs_stderr_reaches_the_log_on_the_ids_arm_too(self):
        run = runner(Result(1, "", "gh: could not resolve to a PullRequest"))
        _, out = enumerate_log("ids", dict(self.ENV, PR_IDS="12"), run)
        self.assertIn("could not resolve to a PullRequest", out)

    def test_a_long_stderr_line_is_truncated(self):
        # gh's stderr is not a stream that can be assumed credential-free, the
        # same reason the usage-limit line is truncated.
        run = runner(Result(1, "", "x" * 900))
        _, out = enumerate_log("all", dict(self.ENV, PR_ALL="1"), run)
        self.assertIn("x" * 400, out)
        self.assertNotIn("x" * 401, out)


class SpawnFailureTest(unittest.TestCase):
    """A gh that cannot be spawned at all -- EAGAIN against --pids-limit,
    ENOMEM against --memory, a gh that is not on PATH. The shell's `|| true`
    made that an empty cycle; an OSError out of PID 1 restarts the container and
    loses the in-memory session map, so every pair re-posts what it posted."""

    ENV = {"GITHUB_REPOSITORY": "owner/repo", "PLAN_LABEL": "plan"}

    def _raising(self, *a, **k):
        raise OSError(11, "Resource temporarily unavailable")

    def test_the_list_arm_degrades_to_an_empty_cycle(self):
        got, out = enumerate_log("all", dict(self.ENV, PR_ALL="1"), self._raising)
        self.assertEqual(got, [])
        self.assertIn("could not run gh", out)

    def test_the_ids_arm_skips_the_pr(self):
        got, out = enumerate_log("ids", dict(self.ENV, PR_IDS="12"), self._raising)
        self.assertEqual(got, [])
        self.assertIn("could not read labels for PR #12", out)


class PRSignalTest(unittest.TestCase):
    ENV = {"GITHUB_REPOSITORY": "o/r"}
    SNAP = None  # set in setUp, because gh.PRSnapshot arrives in Task 2

    def setUp(self):
        self.SNAP = gh.PRSnapshot(
            number=12, mode="code", head_oid="abc123",
            updated_at="2026-08-31T12:00:00Z", base_ref="develop")

    def test_the_fingerprint_records_the_base(self):
        run = runner(Result(0, '{"comments": [], "reviews": []}'), Result(0, "[]"))
        self.assertEqual(gh.pr_signal(self.SNAP, self.ENV, run=run).base_ref, "develop")

    def test_unsigned_conversation_comment_sets_newest_human(self):
        view = json.dumps({
            "comments": [
                {"createdAt": "2026-08-31T09:00:00Z", "body": "-claudebox (sage)"},
                {"createdAt": "2026-08-31T10:00:00Z", "body": "I disagree."},
            ],
            "reviews": [],
        })
        run = runner(Result(0, view), Result(0, "[]"))
        got = gh.pr_signal(self.SNAP, self.ENV, run=run)
        self.assertEqual(got.newest_human, "2026-08-31T10:00:00Z")
        self.assertEqual(got.head_oid, "abc123")
        self.assertEqual(got.mode, "code")

    def test_only_signed_comments_leave_newest_human_empty(self):
        view = json.dumps({
            "comments": [{"createdAt": "2026-08-31T10:00:00Z",
                          "body": "Nit here.\n\n-claudebox (red_team)"}],
            "reviews": [],
        })
        run = runner(Result(0, view), Result(0, "[]"))
        self.assertEqual(gh.pr_signal(self.SNAP, self.ENV, run=run).newest_human, "")

    def test_a_review_with_an_empty_body_counts_as_a_human_event(self):
        view = json.dumps({
            "comments": [],
            "reviews": [{"submittedAt": "2026-08-31T11:00:00Z", "body": ""}],
        })
        run = runner(Result(0, view), Result(0, "[]"))
        self.assertEqual(
            gh.pr_signal(self.SNAP, self.ENV, run=run).newest_human,
            "2026-08-31T11:00:00Z",
        )

    def test_the_bodiless_review_around_an_inline_comment_is_not_an_event(self):
        # GitHub wraps a standalone inline comment in a COMMENTED review with
        # no body. Counted, every finding claudebox posts inline would look
        # like a human event and the PR would be re-reviewed on every poll.
        view = json.dumps({
            "comments": [],
            "reviews": [{"submittedAt": "2026-08-31T11:00:00Z", "body": "",
                         "state": "COMMENTED"}],
        })
        inline = json.dumps([
            {"created_at": "2026-08-31T11:00:00Z",
             "body": "blocking: x\n\n-claudebox (sage)"},
        ])
        run = runner(Result(0, view), Result(0, inline))
        self.assertEqual(gh.pr_signal(self.SNAP, self.ENV, run=run).newest_human, "")

    def test_a_bodiless_approval_still_counts_as_a_human_event(self):
        view = json.dumps({
            "comments": [],
            "reviews": [{"submittedAt": "2026-08-31T11:00:00Z", "body": "",
                         "state": "APPROVED"}],
        })
        run = runner(Result(0, view), Result(0, "[]"))
        self.assertEqual(
            gh.pr_signal(self.SNAP, self.ENV, run=run).newest_human,
            "2026-08-31T11:00:00Z")

    def test_inline_review_comments_are_read_over_the_rest_api(self):
        view = json.dumps({"comments": [], "reviews": []})
        inline = json.dumps([
            {"created_at": "2026-08-31T13:00:00Z", "body": "this line is wrong"},
        ])
        run = runner(Result(0, view), Result(0, inline))
        got = gh.pr_signal(self.SNAP, self.ENV, run=run)
        self.assertEqual(got.newest_human, "2026-08-31T13:00:00Z")
        self.assertEqual(run.calls[1], [
            "gh", "api",
            "repos/o/r/pulls/12/comments?sort=created&direction=desc&per_page=100",
        ])

    def test_the_inline_lookup_is_capped_rather_than_paginated(self):
        # One max() does not justify walking every inline comment a long-lived
        # PR ever collected, once per poll, at a 60s poll interval. The newest
        # page is enough to find the newest unsigned comment, and an
        # unbounded walk fails into a rate limit, which degrades to an empty
        # candidate list and a reviewer that silently reviews nothing.
        run = runner(Result(0, json.dumps({"comments": [], "reviews": []})),
                     Result(0, "[]"))
        gh.pr_signal(self.SNAP, self.ENV, run=run)
        self.assertNotIn("--paginate", run.calls[1])
        self.assertIn("per_page=100", run.calls[1][-1])
        self.assertIn("direction=desc", run.calls[1][-1])

    def test_stage_two_never_asks_for_status_checks(self):
        run = runner(Result(0, json.dumps({"comments": [], "reviews": []})),
                     Result(0, "[]"))
        gh.pr_signal(self.SNAP, self.ENV, run=run)
        self.assertNotIn("statusCheckRollup", " ".join(run.calls[0]))

    def test_a_failed_view_returns_none(self):
        run = runner(Result(1, "", "gh: HTTP 502"), Result(0, "[]"))
        self.assertIsNone(gh.pr_signal(self.SNAP, self.ENV, run=run))

    def test_a_failed_inline_lookup_returns_none(self):
        view = json.dumps({"comments": [], "reviews": []})
        run = runner(Result(0, view), Result(1, "", "gh: HTTP 502"))
        self.assertIsNone(gh.pr_signal(self.SNAP, self.ENV, run=run))

    def test_a_gh_that_cannot_be_spawned_returns_none(self):
        def run(argv, **kwargs):
            raise OSError("no such file")
        self.assertIsNone(gh.pr_signal(self.SNAP, self.ENV, run=run))


    def test_own_head_from_inline_original_commit(self):
        view = json.dumps({"comments": [], "reviews": []})
        inline = json.dumps([
            {"id": 7, "created_at": "2026-08-31T13:00:00Z",
             "body": "blocking: x\n\n-claudebox (sage)",
             "original_commit_id": "c1", "commit_id": "c2"},
        ])
        got = gh.pr_signal(self.SNAP, self.ENV,
                           run=runner(Result(0, view), Result(0, inline)))
        self.assertEqual(got.own_head, "c1")
        self.assertEqual(got.own_head_since, "2026-08-31T13:00:00Z")

    def test_own_head_from_supervisor_comment(self):
        view = json.dumps({"comments": [
            {"id": "IC_1", "createdAt": "2026-08-31T13:00:00Z",
             "body": signals.no_findings_body("abcdef1234")}], "reviews": []})
        got = gh.pr_signal(self.SNAP, self.ENV,
                           run=runner(Result(0, view), Result(0, "[]")))
        self.assertEqual(got.own_head, "abcdef1")

    def test_own_head_from_a_signed_review(self):
        view = json.dumps({"comments": [], "reviews": [
            {"id": "PRR_1", "submittedAt": "2026-08-31T13:00:00Z",
             "body": "x -claudebox (sage)", "state": "COMMENTED",
             "commit": {"oid": "r1"}}]})
        got = gh.pr_signal(self.SNAP, self.ENV,
                           run=runner(Result(0, view), Result(0, "[]")))
        self.assertEqual(got.own_head, "r1")

    def test_thread_reply_on_old_commit_is_the_own_head(self):
        view = json.dumps({"comments": [], "reviews": []})
        inline = json.dumps([
            {"id": 9, "created_at": "2026-08-31T14:00:00Z",
             "body": "Fair point.\n\n-claudebox (sage)", "original_commit_id": "old"},
            {"id": 8, "created_at": "2026-08-31T13:00:00Z",
             "body": "x -claudebox (sage)", "original_commit_id": "new"},
        ])
        got = gh.pr_signal(self.SNAP, self.ENV,
                           run=runner(Result(0, view), Result(0, inline)))
        self.assertEqual(got.own_head, "old")

    def test_a_clean_round_after_the_replies_is_held(self):
        head = "abcdef1234"
        snap = gh.PRSnapshot(12, "code", head, "2026-08-31T12:00:00Z")
        view = json.dumps({"comments": [
            {"id": "IC_1", "createdAt": "2026-08-31T09:39:56Z",
             "body": signals.no_findings_body(head)}], "reviews": []})
        inline = json.dumps([
            {"id": 8, "created_at": "2026-08-31T09:38:26Z", "body": "Left as it is.",
             "original_commit_id": head},
            {"id": 7, "created_at": "2026-08-31T09:36:34Z",
             "body": "should-fix: x\n\n-claudebox (Adversarial)",
             "original_commit_id": head}])
        got = gh.pr_signal(snap, self.ENV,
                           run=runner(Result(0, view), Result(0, inline)))
        self.assertTrue(signals.held_at_launch(got))

    def _replied_round(self, *conversation):
        """An old finding, a human's answer, a persona's reply, then these."""
        head = "abcdef1234"
        inline = [
            {"id": 9, "created_at": "2026-08-31T09:39:00Z", "in_reply_to_id": 7,
             "body": "Agreed.\n\n-claudebox (Sage)", "original_commit_id": "0ld"},
            {"id": 8, "created_at": "2026-08-31T09:38:00Z", "in_reply_to_id": 7,
             "body": "Fixed.", "original_commit_id": "0ld"},
            {"id": 7, "created_at": "2026-08-31T09:30:00Z",
             "body": "should-fix: x\n\n-claudebox (Sage)", "original_commit_id": "0ld"}]
        view = {"comments": [
            {"id": f"IC_{i}", "createdAt": stamp, "body": body}
            for i, (stamp, body) in enumerate(conversation)], "reviews": []}
        return gh.pr_signal(
            gh.PRSnapshot(12, "code", head, "2026-08-31T12:00:00Z"), self.ENV,
            run=runner(Result(0, json.dumps(view)), Result(0, json.dumps(inline))))

    def test_a_round_that_only_replied_is_held_once_the_supervisor_spoke(self):
        spoke = ("2026-08-31T09:40:00Z", signals.no_new_findings_body("abcdef1234"))
        self.assertFalse(signals.held_at_launch(self._replied_round()))
        got = self._replied_round(spoke)
        self.assertEqual((got.own_head, got.own_head_since), ("abcdef1", spoke[0]))
        self.assertTrue(signals.held_at_launch(got))
        self.assertEqual(got.own_finished, "abcdef1")

    def test_no_new_findings_leaves_the_change_gate_alone(self):
        spoke = ("2026-08-31T09:40:00Z", signals.no_new_findings_body("abcdef1234"))
        before, after = self._replied_round(), self._replied_round(spoke)
        # Read as the supervisor's word on this head, and still no change.
        self.assertEqual((after.own_head, after.own_head_since), ("abcdef1", spoke[0]))
        self.assertEqual(before, after)
        # A person answering it does wake the gate, and lifts the hold.
        answered = self._replied_round(spoke, ("2026-08-31T09:41:00Z", "And this?"))
        self.assertNotEqual(after, answered)
        self.assertFalse(signals.held_at_launch(answered))

    def test_a_round_that_opens_top_level_is_not_held_past_a_reply(self):
        view = json.dumps({"comments": [
            {"id": "IC_1", "createdAt": "2026-08-31T10:00:00Z",
             "body": "blocking: x\n\n-claudebox (red_team)"},
            {"id": "IC_2", "createdAt": "2026-08-31T10:02:00Z",
             "body": "please address this"}], "reviews": []})
        inline = json.dumps([
            {"id": 7, "created_at": "2026-08-31T10:05:00Z",
             "body": "should-fix: y\n\n-claudebox (sage)",
             "original_commit_id": self.SNAP.head_oid}])
        got = gh.pr_signal(self.SNAP, self.ENV,
                           run=runner(Result(0, view), Result(0, inline)))
        self.assertEqual(got.own_head_since, "2026-08-31T10:00:00Z")
        self.assertFalse(signals.held_at_launch(got))


class OwnCommentsTest(unittest.TestCase):
    ENV = {"GITHUB_REPOSITORY": "o/r"}

    def test_own_comments_reads_head_and_ids(self):
        view = json.dumps({
            "headRefOid": "abcdef1234",
            "comments": [{"id": "IC_1", "createdAt": "t",
                          "body": "a -claudebox (sage)"}],
            "reviews": []})
        inline = json.dumps([{"id": 7, "created_at": "t", "body": "b -claudebox (sage)"}])
        run = runner(Result(0, view), Result(0, inline))
        got = gh.own_comments(12, self.ENV, run=run)
        self.assertEqual(run.calls[0][-1], "comments,reviews,headRefOid")
        self.assertEqual(got, gh.OwnComments(
            head_oid="abcdef1234", comment_ids=frozenset({"c:IC_1", "i:7"}),
            posted_for_head=False))

    def test_own_comments_counts_unsigned_comments_too(self):
        # A persona that forgets its signature has still posted a finding,
        # and "No findings" beside it would be false.
        view = json.dumps({
            "headRefOid": "abcdef1234",
            "comments": [{"id": "IC_1", "createdAt": "t", "body": "unsigned finding"}],
            "reviews": [{"id": "PRR_1", "submittedAt": "t", "body": "",
                         "state": "COMMENTED"}]})
        inline = json.dumps([{"id": 7, "created_at": "t", "body": "also unsigned"}])
        got = gh.own_comments(12, self.ENV,
                              run=runner(Result(0, view), Result(0, inline)))
        self.assertEqual(got.comment_ids, frozenset({"c:IC_1", "i:7"}))

    def test_own_comments_sees_a_no_findings_already_posted_for_this_head(self):
        def got(head):
            view = json.dumps({
                "headRefOid": "abcdef1234",
                "comments": [{"id": "IC_1", "createdAt": "t",
                              "body": signals.no_findings_body(head)}],
                "reviews": []})
            return gh.own_comments(12, self.ENV,
                                   run=runner(Result(0, view), Result(0, "[]")))
        self.assertTrue(got("abcdef1234").posted_for_head)
        self.assertFalse(got("1111111222").posted_for_head)

    def _own(self, comments=(), inline=(), reviews=()):
        view = json.dumps({
            "headRefOid": "abcdef1234", "reviews": list(reviews),
            "comments": [{"id": f"IC_{i}", "createdAt": stamp, "body": body}
                         for i, (stamp, body) in enumerate(comments)]})
        return gh.own_comments(12, self.ENV, run=runner(
            Result(0, view), Result(0, json.dumps(list(inline)))))

    def test_own_comments_tells_signed_thread_replies_apart(self):
        got = self._own(
            comments=[("t", "Fair point. -claudebox (sage)")],
            reviews=[{"id": "PRR_1", "submittedAt": "t", "state": "COMMENTED",
                      "body": "x -claudebox (sage)"}],
            inline=[
                {"id": 1, "created_at": "t", "body": "x -claudebox (sage)"},
                {"id": 2, "created_at": "t", "body": "y -claudebox (sage)",
                 "in_reply_to_id": None},
                {"id": 3, "created_at": "t", "body": "Agreed. -claudebox (sage)",
                 "in_reply_to_id": 1},
                {"id": 4, "created_at": "t", "body": "Fixed.", "in_reply_to_id": 1}])
        self.assertEqual(got.reply_ids, frozenset({"i:3"}))
        self.assertEqual(got.comment_ids, frozenset(
            {"c:IC_0", "r:PRR_1", "i:1", "i:2", "i:3", "i:4"}))

    def test_own_comments_sees_a_human_after_the_supervisors_last_word(self):
        first = signals.no_findings_body("abcdef1234")
        again = signals.no_new_findings_body("abcdef1234")
        cases = [
            ("nobody", [("t2", first)], False),
            ("before it", [("t1", "Fixed."), ("t2", first)], False),
            ("after it", [("t2", first), ("t3", "Why?")], True),
            # The hold counts the same second as unanswered, so this must too.
            ("same second", [("t2", first), ("t2", "Why?")], True),
            ("a persona", [("t2", first), ("t3", "x -claudebox (sage)")], False),
            ("answered", [("t2", first), ("t3", "Why?"), ("t4", again)], False),
            ("asked again",
             [("t2", first), ("t3", "Why?"), ("t4", again), ("t5", "And?")], True),
        ]
        for label, comments, expected in cases:
            with self.subTest(label):
                got = self._own(comments)
                self.assertTrue(got.posted_for_head)
                self.assertEqual(got.human_since, expected)
        # In a thread as much as in the conversation.
        got = self._own([("t2", first)], inline=[
            {"id": 4, "created_at": "t3", "body": "Why?", "in_reply_to_id": 1}])
        self.assertTrue(got.human_since)

    def test_own_comments_goes_by_the_mode(self):
        for said, asked, posted in (("plan", "code", False), ("plan", "plan", True),
                                    ("code", "plan", False), ("code", "code", True)):
            with self.subTest(said=said, asked=asked):
                view = {"headRefOid": "abcdef1234", "reviews": [], "comments": [
                    {"id": "IC_1", "createdAt": "2026-08-31T10:00:00Z",
                     "body": signals.no_findings_body("abcdef1234", said)}]}
                got = gh.own_comments(12, self.ENV, asked, run=runner(
                    Result(0, json.dumps(view)), Result(0, "[]")))
                self.assertEqual(got.posted_for_head, posted)

    def test_pr_signal_reads_coverage_in_the_prs_mode(self):
        view = json.dumps({"reviews": [], "comments": [
            {"id": "IC_1", "createdAt": "2026-08-31T10:00:00Z",
             "body": signals.no_findings_body("abcdef1234", "plan")}]})
        for mode, held in (("code", False), ("plan", True)):
            got = gh.pr_signal(gh.PRSnapshot(12, mode, "abcdef1234", "2026-08-31T12:00:00Z"),
                               self.ENV, run=runner(Result(0, view), Result(0, "[]")))
            self.assertEqual(signals.held_at_launch(got), held)

    def test_own_comments_takes_only_the_supervisors_word(self):
        got = self._own([("t2", "No findings at abcdef1.\n\n-claudebox (Sage)")])
        self.assertFalse(got.posted_for_head)
        self.assertTrue(self._own(
            [("t2", signals.no_new_findings_body("abcdef1234"))]).posted_for_head)
        self.assertFalse(self._own(
            [("t2", signals.no_new_findings_body("1111111222"))]).posted_for_head)

    def test_own_comments_none_on_failure_or_missing_head(self):
        view = json.dumps({"comments": [], "reviews": []})
        self.assertIsNone(gh.own_comments(
            12, self.ENV, run=runner(Result(0, view), Result(0, "[]"))))
        self.assertIsNone(gh.own_comments(
            12, self.ENV, run=runner(Result(1, "", "boom"), Result(0, "[]"))))
        good = json.dumps({"headRefOid": "abc", "comments": [], "reviews": []})
        self.assertIsNone(gh.own_comments(
            12, self.ENV, run=runner(Result(0, good), Result(1, "", "boom"))))

    def test_post_no_findings_argv(self):
        run = runner(Result(0, ""))
        self.assertTrue(gh.post_no_findings(12, "abcdef1234", self.ENV, run=run))
        self.assertEqual(run.calls[0], [
            "gh", "pr", "comment", "12", "-R", "o/r",
            "--body", signals.no_findings_body("abcdef1234")])
        run = runner(Result(0, ""))
        self.assertTrue(gh.post_no_findings(12, "abcdef1234", self.ENV, new=True, run=run))
        self.assertEqual(run.calls[0][-1], signals.no_new_findings_body("abcdef1234"))
        run = runner(Result(0, ""))
        gh.post_no_findings(12, "abcdef1234", self.ENV, mode="plan", run=run)
        self.assertEqual(run.calls[0][-1], signals.no_findings_body("abcdef1234", "plan"))
        self.assertFalse(gh.post_no_findings(
            12, "abcdef1234", self.ENV, run=runner(Result(1, "", "nope"))))

        def boom(argv, **kwargs):
            raise OSError("no such file")
        self.assertFalse(gh.post_no_findings(12, "abcdef1234", self.ENV, run=boom))


if __name__ == "__main__":
    unittest.main()
