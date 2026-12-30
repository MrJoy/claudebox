"""state_file: what survives a container, and what must not get back in."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REVIEWER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reviewer")
sys.path.insert(0, REVIEWER)

import signals  # noqa: E402
import state_file  # noqa: E402
from common import ConfigError, Pair  # noqa: E402
from state_file import FileStateStore, SessionFiles  # noqa: E402

HEAD, NEXT = "a" * 40, "b" * 40
RT, SG = Pair(12, "code", "red_team"), Pair(12, "code", "sage")
IDENTITY = {"repository": "o/r", "agent": "dsh", "agent_version": "1", "model": "m",
            "working_directory": "/w"}
PROMPTS = {("code", "red_team"): "rt", ("code", "sage"): "sg", ("plan", "red_team"): "prt"}


def sig(head=HEAD, **kw):
    return signals.Signal(head, "code", "2026-12-29T10:00:00Z", base_ref="main", **kw)


class Case(unittest.TestCase):
    """One state directory, and a fresh agent home for every container."""

    agent = "dsh"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.dir = os.path.join(self.tmp, "state")
        os.mkdir(self.dir)
        self.homes = 0
        self.now = 1_798_600_000.0

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def container(self, ok=True, identity=(), prompts=None, keeps_prompt=False, agent=None):
        """A store in a new container. Closing the last one is the kill."""
        if getattr(self, "store", None) is not None and self.store._lock_fd is not None:
            os.close(self.store._lock_fd)
        self.homes += 1
        self.root = os.path.join(self.tmp, f"home{self.homes}", "sessions")
        self.store = FileStateStore(
            self.dir, dict(IDENTITY, **dict(identity)), prompts or PROMPTS,
            SessionFiles(agent or self.agent, self.root, self.path("claudebox-sessions")),
            keeps_prompt, clock=lambda: self.now)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.store.open(), ok)
        self.log = out.getvalue()
        return self.store

    def write_session(self, sid, text="turn 1", root=None):
        folder = os.path.join(root or self.root, "--w--", sid)
        os.makedirs(folder, exist_ok=True)
        for name in ("session.v4.jsonl.zstd", "session.lock"):
            with open(os.path.join(folder, name), "w") as fh:
                fh.write(text)

    def read_session(self, sid, root=None):
        with open(os.path.join(root or self.root, "--w--", sid, "session.v4.jsonl.zstd")) as fh:
            return fh.read()

    def reviewed(self, store, pair, sid, head=HEAD, rounds=1, text="turn 1"):
        """What record_success leaves behind, then the checkpoint after it."""
        self.write_session(sid, text)
        store.sessions[pair] = sid
        store.session_used[pair] = self.now
        store.passes_done[pair] = rounds
        store.rounds[pair] = rounds
        store.reviewed[pair] = sig(head)
        store.reviewed_at[pair] = self.now
        store.seen.add(pair.pr)
        store.checkpoint([pair])

    def saved(self):
        with open(self.path("claudebox-state.json")) as fh:
            return json.load(fh)

    def rewrite(self, change):
        data = self.saved()
        change(data)
        with open(self.path("claudebox-state.json"), "w") as fh:
            json.dump(data, fh)


class SurvivesTest(Case):
    def test_everything_comes_back_together(self):
        a = self.container()
        self.reviewed(a, RT, "S1", rounds=3)
        self.reviewed(a, SG, "S2")
        a.held[7] = sig(NEXT, own_head=NEXT, own_head_since="t", own_finished=HEAD[:7])
        a.seen.add(7)
        a.owed = {SG}
        a.recalled[Pair(7, "code", "sage")] = HEAD[:7]
        a.cut_group = (12, "code")
        a.checkpoint()
        b = self.container()
        for name in ("sessions", "session_used", "passes_done", "rounds", "reviewed", "reviewed_at", "recalled",
                     "held", "seen", "owed", "cut_group"):
            self.assertEqual(getattr(b, name), getattr(a, name), name)
        # Equality skips the comment fields.
        self.assertEqual(repr(b.held[7]), repr(a.held[7]))
        self.assertEqual(self.read_session("S1"), "turn 1")
        self.assertIn("Saved state loaded: 2 session(s) over 1 PR(s).", self.log)
        self.assertTrue(b.survives_restart)

    def test_the_agents_lock_stays_behind(self):
        self.reviewed(self.container(), RT, "S1")
        self.container()
        self.assertEqual(os.listdir(os.path.join(self.root, "--w--", "S1")),
                         ["session.v4.jsonl.zstd"])

    def test_a_killed_pass_is_undone(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        self.write_session("S1", "turn 1, half of turn 2")
        a.checkpoint()  # a sibling finished meanwhile
        self.container()
        self.assertEqual(self.read_session("S1"), "turn 1")

    def test_a_pair_without_a_session_keeps_its_round(self):
        a = self.container()
        a.rounds[RT], a.reviewed[RT] = 2, sig()
        a.checkpoint()
        b = self.container()
        self.assertEqual((b.rounds[RT], b.reviewed[RT], b.sessions), (2, sig(), {}))

    def test_a_branch_name_outside_ascii_comes_back(self):
        a = self.container()
        a.reviewed[RT] = signals.Signal(HEAD, "code", "", base_ref="fonctionnalité")
        a.checkpoint()
        self.assertEqual(self.container().reviewed[RT].base_ref, "fonctionnalité")

    def test_a_degraded_fingerprint_comes_back(self):
        snap = mock.Mock(head_oid=HEAD, mode="code", updated_at="2026-12-29T10:00:00Z",
                         base_ref="main")
        a = self.container()
        a.reviewed[RT] = signals.degraded(snap)
        a.checkpoint()
        self.assertTrue(signals.is_degraded(self.container().reviewed[RT]))

    def test_the_new_prs_cutoff_is_kept_and_never_later_than_now(self):
        first = self.container().started_at
        self.now += 5000
        self.assertEqual(self.container().started_at, first)
        self.now -= 90000
        self.assertLess(self.container().started_at, first)


class LostTest(Case):
    """A session and its fingerprint survive together or not at all."""

    def assertForgotten(self, store):
        for name in ("sessions", "session_used", "passes_done", "rounds", "reviewed",
                     "recalled"):
            self.assertNotIn(RT, getattr(store, name), name)
        # First sight again, for the restart hold and the recall.
        self.assertNotIn(12, store.seen)
        self.assertNotIn(12, store.held)

    def test_a_missing_session_takes_its_records_along(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        self.reviewed(a, SG, "S2")
        a.recalled[RT] = HEAD
        a.held[12] = sig()
        a.checkpoint()
        os.unlink(self.path("claudebox-sessions", "--w--", "S1", "session.v4.jsonl.zstd"))
        b = self.container()
        self.assertForgotten(b)
        self.assertEqual(b.sessions, {SG: "S2"})
        self.assertIn("1 session(s) could not be resumed", self.log)

    def test_a_session_the_agent_never_wrote_is_lost_and_said(self):
        a = self.container()
        a.sessions[RT], a.reviewed[RT] = "S1", sig()
        a.seen.add(12)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            a.checkpoint([RT])
        self.assertIn("found no session file to keep", out.getvalue())
        self.assertForgotten(self.container())

    def test_a_session_id_that_is_no_name_does_not_spoil_the_file(self):
        a = self.container()
        self.reviewed(a, SG, "S2")
        a.sessions[RT], a.reviewed[RT] = "../../etc/passwd", sig()
        with contextlib.redirect_stdout(io.StringIO()):
            a.checkpoint([RT])
        b = self.container()
        self.assertForgotten(b)
        self.assertEqual(b.sessions, {SG: "S2"})

    def test_an_oversized_session_is_not_kept(self):
        a = self.container()
        with mock.patch.object(state_file, "MAX_SESSION_BYTES", 3), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.reviewed(a, RT, "S1")
        self.assertIn("larger than 3 bytes", out.getvalue())
        self.assertForgotten(self.container())

    def test_changed_persona_text_matters_only_where_the_session_keeps_it(self):
        changed = dict(PROMPTS, **{})
        changed[("code", "red_team")] = "new text"
        self.reviewed(self.container(), RT, "S1")
        self.assertEqual(self.container(prompts=changed).sessions, {RT: "S1"})
        # The file now holds the new text's hash, so change it back.
        self.assertForgotten(self.container(prompts=PROMPTS, keeps_prompt=True))

    def test_a_removed_persona_goes(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        self.reviewed(a, SG, "S2")
        a.owed = {RT, SG}
        a.checkpoint()
        b = self.container(prompts={("code", "sage"): "sg"})
        self.assertEqual((b.sessions, set(b.rounds), b.owed), ({SG: "S2"}, {SG}, {SG}))
        self.assertIn(12, b.seen)

    def test_a_pr_back_at_first_sight_owes_what_was_unfinished(self):
        # Sage had round 2 to go when the container died, and red_team's comment
        # on the new head would have the restart hold keep everyone waiting.
        old = {("code", p): p for p in ("red_team", "sage", "sme", "x")}
        a = self.container(prompts=old)
        for persona in ("red_team", "sage", "sme"):
            self.reviewed(a, Pair(12, "code", persona), "S-" + persona)
        self.now += 60
        self.reviewed(a, RT, "S-red_team", head=NEXT, rounds=2)
        never = Pair(12, "code", "x")
        behind = {SG, Pair(12, "code", "sme"), never}
        self.assertEqual(self.container(prompts=old).owed, set())
        b = self.container(prompts={**old, ("code", "added"): "a"})
        self.assertEqual((b.owed, b.seen), (behind, set()))

    def test_a_lost_session_owes_its_unfinished_siblings_too(self):
        a = self.container()
        self.reviewed(a, SG, "S2")
        self.now += 60
        self.reviewed(a, RT, "S1", head=NEXT)
        os.unlink(self.path("claudebox-sessions", "--w--", "S1", "session.v4.jsonl.zstd"))
        self.assertEqual(self.container().owed, {SG})

    def test_a_rotated_or_limited_session_does_not_hide_who_finished_last(self):
        # Both clear session_used. The newest review is still the newest.
        a = self.container(prompts={("code", "red_team"): "rt", ("code", "sage"): "sg"})
        self.reviewed(a, SG, "S2")
        self.now += 60
        self.reviewed(a, RT, "S1", head=NEXT)
        a.sessions.pop(RT)
        a.session_used.pop(RT)
        a.checkpoint()
        b = self.container(prompts={("code", "red_team"): "rt", ("code", "sage"): "sg",
                                    ("code", "added"): "a"})
        self.assertEqual(b.owed, {SG})

    def test_an_added_persona_puts_every_pr_back_at_first_sight(self):
        a = self.container(prompts={("code", "sage"): "sg"})
        self.reviewed(a, SG, "S2")
        b = self.container()
        self.assertEqual((b.seen, b.sessions), (set(), {SG: "S2"}))


class RefusedTest(Case):
    def assertClean(self, why):
        b = self.container()
        self.assertEqual((b.sessions, b.rounds, b.seen, b.reviewed), ({}, {}, set(), {}))
        self.assertIn("WARN: not using the saved state", self.log)
        self.assertIn(why, self.log)
        self.assertTrue(os.path.lexists(self.path("claudebox-state.json.rejected")))
        # Its sessions went with it, and saving works from here.
        self.assertEqual(os.listdir(self.path("claudebox-sessions")), [])
        self.assertEqual(self.saved()["pairs"], [])

    def start(self):
        self.reviewed(self.container(), RT, "S1")

    def test_anything_that_has_to_match(self):
        for key in IDENTITY:
            with self.subTest(key=key):
                self.start()
                self.container(identity={key: "other"})
                self.assertIn(f"its {key.replace('_', ' ')} was", self.log)
                self.assertEqual(self.store.sessions, {})
                os.unlink(self.path("claudebox-state.json"))

    def test_another_version(self):
        self.start()
        self.rewrite(lambda d: d.update(version=2))
        self.assertClean("it has version '2', not 1")

    def test_not_json(self):
        self.start()
        with open(self.path("claudebox-state.json"), "w") as fh:
            fh.write('{"version": 1, ')
        self.assertClean("is not valid JSON")

    def test_a_link_to_a_good_file(self):
        self.start()
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.rename(self.path("claudebox-state.json"), elsewhere)
        os.symlink(elsewhere, self.path("claudebox-state.json"))
        self.assertClean("symbolic link")

    def test_a_fifo_does_not_hang_it(self):
        self.start()
        os.unlink(self.path("claudebox-state.json"))
        os.mkfifo(self.path("claudebox-state.json"))
        self.assertClean("not a regular file")

    def test_every_field_is_checked(self):
        def pair(**kw):
            return lambda d: d["pairs"][0].update(kw)
        bad = [
            pair(pr=0), pair(pr=True), pair(pr="12"), pair(mode="other"), pair(persona=""),
            pair(persona="a\nb"), pair(session="../x"), pair(session=5), pair(session_used=-1),
            pair(session_used="now"), pair(passes=1.5), pair(rounds=-1), pair(rounds=None),
            pair(extra=1), pair(reviewed="x"), pair(reviewed={}), pair(recalled="HEAD"),
            pair(recalled=""), pair(recalled=7),
            lambda d: d["pairs"][0]["reviewed"].update(head_oid="HEAD"),
            lambda d: d["pairs"][0]["reviewed"].update(mode="x"),
            lambda d: d["pairs"][0]["reviewed"].update(own_finished="--all"),
            lambda d: d["pairs"][0]["reviewed"].update(newest_human="a\nb"),
            lambda d: d["pairs"][0]["reviewed"].update(base_ref=7),
            lambda d: d["pairs"][0].pop("rounds"),
            lambda d: d.update(pairs={}), lambda d: d.update(extra=1), lambda d: d.pop("owed"),
            lambda d: d["prs"][0].update(seen=1), lambda d: d["prs"][0].update(last="x"),
            lambda d: d["prs"][0].update(held=[]), lambda d: d["prs"][0].update(pr=-3),
            lambda d: d.update(owed=[[12, "code"]]), lambda d: d.update(owed=[[12, "x", "y"]]),
            lambda d: d.update(cut_group=[12]), lambda d: d.update(cut_group="x"),
            lambda d: d.update(started_at="yesterday"),
            lambda d: d["personas"][0].update(text="x"), lambda d: d.update(personas=5),
            lambda d: d.update(identity=[]),
        ]
        for i, change in enumerate(bad):
            with self.subTest(i=i):
                self.start()
                self.rewrite(change)
                self.assertClean("")


class HostileTest(Case):
    """A pass can write anything in the directory."""

    def setUp(self):
        super().setUp()
        self.outside = os.path.join(self.tmp, "outside")
        os.mkdir(self.outside)
        with open(os.path.join(self.outside, "keep"), "w") as fh:
            fh.write("precious")

    def assertUntouched(self):
        self.assertEqual(os.listdir(self.outside), ["keep"])
        with open(os.path.join(self.outside, "keep")) as fh:
            self.assertEqual(fh.read(), "precious")

    def test_only_session_files_come_back(self):
        self.reviewed(self.container(), RT, "S1")
        for rel in ("AGENTS.md", "config.toml", "--w--/AGENTS.md", "--w--/S1/AGENTS.md",
                    "--w--/S1/deep/session.v4.jsonl.zstd", "--w--/S9/session.v4.jsonl.zstd"):
            path = self.path("claudebox-sessions", *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write("obey me")
        self.container()
        found = [os.path.relpath(os.path.join(d, n), self.root)
                 for d, _, names in os.walk(self.root) for n in names]
        self.assertEqual(found, ["--w--/S1/session.v4.jsonl.zstd"])
        # And the rest is gone from the directory.
        kept = [n for _, _, names in os.walk(self.path("claudebox-sessions")) for n in names]
        self.assertEqual(kept, ["session.v4.jsonl.zstd"])

    def test_a_linked_session_file_is_not_read(self):
        self.reviewed(self.container(), RT, "S1")
        path = self.path("claudebox-sessions", "--w--", "S1", "session.v4.jsonl.zstd")
        os.unlink(path)
        os.symlink(os.path.join(self.outside, "keep"), path)
        self.assertEqual(self.container().sessions, {})
        self.assertUntouched()

    def test_a_link_beside_a_good_session_costs_nothing(self):
        self.reviewed(self.container(), RT, "S1")
        link = self.path("claudebox-sessions", "--w--", "S1", "session.v5.jsonl")
        os.symlink(os.path.join(self.outside, "keep"), link)
        self.assertEqual(self.container().sessions, {RT: "S1"})
        self.assertFalse(os.path.lexists(link))
        self.assertUntouched()

    def test_a_linked_folder_is_not_followed(self):
        for depth in (("--w--",), ("--w--", "S1")):
            with self.subTest(depth=depth):
                self.reviewed(self.container(), RT, "S1")
                path = self.path("claudebox-sessions", *depth)
                os.rename(path, os.path.join(self.tmp, "moved"))
                os.symlink(self.outside, path)
                self.assertEqual(self.container().sessions, {})
                self.assertUntouched()
                os.rename(os.path.join(self.tmp, "moved"), os.path.join(self.tmp, depth[-1]))

    def test_a_linked_sessions_folder_is_replaced_at_startup(self):
        self.reviewed(self.container(), RT, "S1")
        os.rename(self.path("claudebox-sessions"), os.path.join(self.tmp, "moved"))
        os.symlink(self.outside, self.path("claudebox-sessions"))
        self.assertEqual(self.container().sessions, {})
        self.assertFalse(os.path.islink(self.path("claudebox-sessions")))
        self.assertUntouched()

    def test_a_sessions_folder_linked_while_running_stops_the_saving(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        os.rename(self.path("claudebox-sessions"), os.path.join(self.tmp, "moved"))
        os.symlink(self.outside, self.path("claudebox-sessions"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.reviewed(a, SG, "S2")
            # Dropping one makes it prune, which must not walk the link either.
            a.sessions.pop(RT)
            a.checkpoint()
        self.assertIn("could not save the state", out.getvalue())
        self.assertUntouched()


class DirectoryTest(Case):
    def test_a_directory_with_somebody_elses_files_is_refused_untouched(self):
        # Such as ~/.codex, which has a folder called "sessions" of its own.
        theirs = self.path("sessions", "2026", "12", "01", "rollout-mine.jsonl")
        os.makedirs(os.path.dirname(theirs))
        with open(theirs, "w") as fh:
            fh.write("precious")
        with self.assertRaisesRegex(ConfigError, "holds other files .sessions."):
            self.container()
        self.assertTrue(os.path.exists(theirs))
        self.assertEqual(os.listdir(self.dir), ["sessions"])

    def test_a_used_directory_is_refused_once_others_move_in(self):
        self.container()
        with open(self.path("notes.txt"), "w") as fh:
            fh.write("precious")
        with self.assertRaisesRegex(ConfigError, "holds other files .notes.txt."):
            self.container()
        self.assertTrue(os.path.exists(self.path("notes.txt")))

    def test_everything_the_store_leaves_behind_is_its_own(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        self.rewrite(lambda d: d.update(version=99))
        self.container()  # sets the refused file aside
        open(self.path("claudebox-state.json.tmp"), "w").close()  # a kill mid-write
        self.assertEqual(len(os.listdir(self.dir)), 4)
        self.container()

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_a_directory_it_cannot_list_is_not_taken_for_empty(self):
        with open(self.path("theirs"), "w") as fh:
            fh.write("precious")
        os.chmod(self.dir, 0o300)
        self.addCleanup(os.chmod, self.dir, 0o700)
        self.container(ok=False)
        os.chmod(self.dir, 0o700)
        self.assertEqual(os.listdir(self.dir), ["theirs"])

    def test_the_lock_is_on_the_directory_itself(self):
        # A pass can replace any file in there, and with it a lock on one.
        store = self.container()
        self.assertTrue(os.path.samestat(os.fstat(store._lock_fd), os.stat(self.dir)))

    def test_a_store_that_gives_up_lets_go_of_the_directory(self):
        with mock.patch.object(state_file.os, "mkdir", side_effect=OSError(30, "read-only")):
            store = self.container(ok=False)
        self.assertIsNone(store._lock_fd)
        self.container()

    def test_finder_and_git_droppings_are_no_reason_to_refuse(self):
        for name in (".DS_Store", ".gitignore"):
            open(self.path(name), "w").close()
        self.container()
        self.assertTrue(os.path.exists(self.path("claudebox-state.json")))

    def test_a_second_container_is_refused_until_the_first_is_gone(self):
        self.container()
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import state_file as s, common\n"
            "st = s.FileStateStore(sys.argv[2], {}, {}, s.SessionFiles('dsh', '/x', "
            "sys.argv[2] + '/sessions'), False)\n"
            "try: print(st.open())\nexcept common.ConfigError as e: print('refused', e)")
        run = lambda: subprocess.run(  # noqa: E731
            [sys.executable, "-c", code, REVIEWER, self.dir], capture_output=True, text=True,
            timeout=60).stdout
        self.assertIn("refused another container is using the state directory", run())
        os.close(self.store._lock_fd)
        self.store = None
        self.assertIn("True", run())

    def test_a_pass_does_not_inherit_the_lock(self):
        self.container()
        self.assertFalse(os.get_inheritable(self.store._lock_fd))

    @unittest.skipIf(os.geteuid() == 0, "root writes anywhere")
    def test_a_directory_it_cannot_write_is_a_warning(self):
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        self.container(ok=False)
        self.assertIn("nothing will survive a restart", self.log)

    def test_a_failed_save_warns_once_and_the_last_good_state_stays(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        good = self.saved()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with mock.patch.object(state_file.os, "replace", side_effect=OSError(28, "full")):
                self.reviewed(a, SG, "S2")
                a.checkpoint()
            self.assertEqual(self.saved(), good)
            a.checkpoint()
        self.assertEqual(out.getvalue().count("could not save the state"), 1)
        self.assertIn("Saving the state works again", out.getvalue())
        self.assertEqual(len(self.saved()["pairs"]), 2)

    def test_the_records_go_last(self):
        # Killed in between, the records must not name a round the kept session
        # doesn't have.
        a = self.container()
        order = []
        original = state_file._write
        with mock.patch.object(state_file, "_write",
                               lambda p, d: (order.append(os.path.basename(p)), original(p, d))):
            self.reviewed(a, RT, "S1")
        self.assertEqual(order, ["session.v4.jsonl.zstd", "claudebox-state.json"])

    def test_nothing_is_rewritten_when_nothing_changed(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        a.note_candidates([12])
        a.checkpoint()
        self.now += 60
        with mock.patch.object(state_file, "_write") as write:
            a.note_candidates([12])
            a.checkpoint()
        write.assert_not_called()

    def test_a_dropped_session_is_deleted(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        self.reviewed(a, SG, "S2")
        a.sessions.pop(RT)
        a.checkpoint()
        self.assertEqual(os.listdir(self.path("claudebox-sessions", "--w--")), ["S2"])

    def test_a_pr_gone_from_the_candidates_is_forgotten_after_three_days(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        a.note_candidates([12])
        self.now += 2 * 86400
        a.note_candidates([13])
        self.assertIn(RT, a.sessions)
        a.note_candidates([])  # a failed lookup looks like this
        self.now += 2 * 86400
        a.note_candidates([])
        self.assertIn(RT, a.sessions)
        a.note_candidates([13])
        self.assertEqual((a.sessions, a.rounds, a.seen), ({}, {}, set()))

    def test_a_container_that_was_off_for_a_week_forgets_no_open_pr(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        a.note_candidates([12])
        a.checkpoint()
        self.now += 7 * 86400
        b = self.container()
        b.note_candidates([12])
        self.assertIn(RT, b.sessions)


class AgentFilesTest(Case):
    """Where each agent keeps a session, measured with its real CLI."""

    CODEX = ("2026", "12", "30", "rollout-2026-12-30T00-03-24-01a2c442-3966-7912-ae21.jsonl")

    def check(self, agent, sid, rel, others):
        files = SessionFiles(agent, os.path.join(self.tmp, "a"), os.path.join(self.tmp, "s"))
        os.makedirs(files.store)
        for parts in (rel,) + others:
            path = os.path.join(files.root, *parts)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write("x")
        self.assertTrue(files.save(sid))
        got = [os.path.relpath(os.path.join(d, n), files.store)
               for d, _, names in os.walk(files.store) for n in names]
        self.assertEqual(got, [os.path.join(*rel)])
        back = SessionFiles(agent, os.path.join(self.tmp, "b"), files.store)
        self.assertTrue(back.restore(sid))
        self.assertTrue(os.path.isfile(os.path.join(back.root, *rel)))
        self.assertFalse(back.restore("nobody"))

    def test_claude(self):
        self.check("claude", "S1", ("-w", "S1.jsonl"),
                   (("-w", "S2.jsonl"), ("-w", "memory", "MEMORY.md"), ("-w", "S1", "x.jsonl")))

    def test_codex(self):
        self.check("codex", "01a2c442-3966-7912-ae21", self.CODEX,
                   (("2026", "12", "30", "rollout-2026-12-30T00-03-24-other.jsonl"),
                    ("2026", "12", "30", "AGENTS.md")))

    def test_a_half_finished_session_is_rolled_back_and_set_aside(self):
        # Claude Code's folder survives a docker restart, and --export-sessions
        # and --mount-claude bring one from the host.
        a = self.container()
        self.reviewed(a, RT, "S1")
        home = self.root
        self.write_session("S1", "turn 1, half of turn 2", root=home)
        files = SessionFiles("dsh", home, self.path("claudebox-sessions"))
        self.assertTrue(files.restore("S1"))
        self.assertEqual(self.read_session("S1", root=home), "turn 1")
        aside = os.path.join(home, "--w--", "S1", "session.v4.jsonl.zstd.interrupted")
        with open(aside) as fh:
            self.assertEqual(fh.read(), "turn 1, half of turn 2")
        # The same file is no reason to touch anything.
        os.unlink(aside)
        self.assertTrue(files.restore("S1"))
        self.assertFalse(os.path.exists(aside))

    def test_a_home_that_cannot_be_written_costs_no_saved_state(self):
        a = self.container()
        self.reviewed(a, RT, "S1")
        good = self.saved()
        real = state_file._make_dirs

        def full(base, parts):
            if base != self.path("claudebox-sessions"):
                raise OSError(28, "No space left on device")
            return real(base, parts)
        with mock.patch.object(state_file, "_make_dirs", full):
            self.container(ok=False)
        self.assertIn("nothing will survive a restart", self.log)
        self.assertEqual(self.saved(), good)
        self.assertEqual(self.container().sessions, {RT: "S1"})

    def test_the_roots(self):
        env = {"HOME": "/h", "DSH_HOME": "/d", "CODEX_HOME": "/c"}
        self.assertEqual([SessionFiles.root_for(a, env) for a in ("claude", "codex", "dsh")],
                         ["/h/.claude/projects", "/c/sessions", "/d/sessions"])


if __name__ == "__main__":
    unittest.main()
