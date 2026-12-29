import os
import subprocess
import tempfile
import unittest

import _path  # noqa: F401

import diffs

BASE = "".join(f"line {n}\n" for n in range(1, 41))


class RepoCase(unittest.TestCase):
    """A real clone's worth of refs: origin/main and one PR branch."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.git("init", "-q", "-b", "main")
        self.write("a.txt", BASE)
        self.write("b.bin", b"\0\1\2")
        self.commit("base")
        self.git("checkout", "-q", "-b", "pr")
        self.write("a.txt", BASE.replace("line 30\n", "line thirty\n"))
        self.write("b.bin", b"\0\1\3")
        self.old = self.commit("the change")
        self.publish()

    def git(self, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        return subprocess.run(["git", *args], cwd=self.dir, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, name, content):
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(os.path.join(self.dir, name), mode) as fh:
            fh.write(content)

    def read(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return fh.read()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def publish(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")

    def advance_base(self, old="line 2\n", new="line two\nline two and a half\n"):
        """main edits the same file, far from the PR's hunk, moving its lines."""
        self.git("checkout", "-q", "main")
        self.write("a.txt", BASE.replace(old, new))
        self.commit("base moves")
        self.publish()
        self.git("checkout", "-q", "pr")

    def same(self, new, base="main", old=None):
        return diffs.same_change(self.dir, base, old or self.old, new)


class SameChangeTest(RepoCase):
    def test_a_base_merge_is_the_same_diff(self):
        self.advance_base()
        self.git("merge", "-q", "--no-edit", "main")
        self.assertTrue(self.same(self.git("rev-parse", "HEAD")))

    def test_a_rebase_is_the_same_diff(self):
        self.advance_base()
        self.git("rebase", "-q", "main")
        self.assertTrue(self.same(self.git("rev-parse", "HEAD")))

    def test_a_new_commit_is_not(self):
        self.write("c.txt", "new\n")
        self.assertFalse(self.same(self.commit("more")))

    def test_a_merge_carrying_an_edit_is_not(self):
        self.advance_base()
        self.git("merge", "-q", "--no-commit", "--no-ff", "main")
        self.write("a.txt", self.read("a.txt").replace("line thirty\n", "line 30!\n"))
        self.assertFalse(self.same(self.commit("merge with a fix in it")))

    def test_a_merge_followed_by_a_commit_is_not(self):
        self.advance_base()
        self.git("merge", "-q", "--no-edit", "main")
        self.write("c.txt", "new\n")
        self.assertFalse(self.same(self.commit("more")))

    def test_a_whitespace_change_counts(self):
        self.write("a.txt", BASE.replace("line 30\n", "    line thirty\n"))
        self.assertFalse(self.same(self.commit("indent")))

    def test_a_binary_change_counts(self):
        self.write("b.bin", b"\0\1\4")
        self.assertFalse(self.same(self.commit("binary")))

    def test_a_mode_change_counts(self):
        os.chmod(os.path.join(self.dir, "a.txt"), 0o755)
        self.assertFalse(self.same(self.commit("chmod")))

    def test_a_base_merge_that_moves_the_context_is_the_same(self):
        # The base edits a line inside the PR's hunk, so the diff's text differs.
        self.advance_base("line 27\n", "line twenty-seven\n")
        self.git("merge", "-q", "--no-edit", "main")
        new = self.git("rev-parse", "HEAD")
        self.assertTrue(self.same(new))

    def test_a_rebase_that_moves_the_context_is_the_same(self):
        self.advance_base("line 27\n", "line twenty-seven\n")
        self.git("rebase", "-q", "main")
        self.assertTrue(self.same(self.git("rev-parse", "HEAD")))

    def _twin_blocks(self):
        """A PR that edits the second of two identical blocks."""
        block = "".join(f"{c}\n" for c in "pqrsTuvw")
        edited = block.replace("T", "X")
        self.git("checkout", "-q", "main")
        self.write("twin.txt", block * 2)
        self.commit("twins")
        self.publish()
        self.git("checkout", "-q", "-B", "pr", "main")
        self.write("twin.txt", block + edited)
        self.old = self.commit("edit the second")
        return edited + block

    def test_a_change_moved_between_identical_blocks_is_not(self):
        # Both diffs read the same but for their line numbers.
        self.write("twin.txt", self._twin_blocks())
        self.assertFalse(self.same(self.commit("edit the first instead")))

    def test_a_change_moved_during_a_rebase_is_not(self):
        moved = self._twin_blocks()
        self.advance_base()
        self.git("rebase", "-q", "main")
        self.write("twin.txt", moved)
        self.git("add", "-A")
        self.git("commit", "-q", "--amend", "--no-edit")
        self.assertFalse(self.same(self.git("rev-parse", "HEAD")))

    def test_a_base_that_moved_on_after_the_merge_is_the_same(self):
        # The push is compared at the point it forks from the base, since the
        # base's tip can already hold work the author never merged.
        self.advance_base()
        self.git("merge", "-q", "--no-edit", "main")
        new = self.git("rev-parse", "HEAD")
        self.advance_base("line 10\n", "line ten\n")
        self.assertTrue(self.same(new))

    def test_the_base_is_the_fetched_ref_not_the_local_branch(self):
        # A fetch never moves the clone's own main, which stays where it was cloned.
        cloned = self.git("rev-parse", "main")
        self.advance_base()
        self.git("branch", "-f", "main", cloned)
        self.git("merge", "-q", "--no-edit", "origin/main")
        self.assertTrue(self.same(self.git("rev-parse", "HEAD")))

    def test_several_base_merges_in_one_push_are_the_same(self):
        for n in (27, 33):
            self.advance_base(f"line {n}\n", f"LINE {n}\n")
            self.git("merge", "-q", "--no-edit", "main")
        self.assertTrue(self.same(self.git("rev-parse", "HEAD")))

    def test_a_merge_that_settled_a_conflict_is_not(self):
        self.advance_base("line 30\n", "line XXX\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "-q", "--no-edit", "main")
        self.write("a.txt", BASE.replace("line 30\n", "line thirty XXX\n"))
        self.assertFalse(self.same(self.commit("merge, conflict settled")))

    def test_a_merge_of_some_other_branch_is_not(self):
        self.git("checkout", "-q", "-b", "other", "main")
        self.write("c.txt", "from elsewhere\n")
        self.commit("other work")
        self.git("checkout", "-q", "pr")
        self.git("merge", "-q", "--no-edit", "other")
        self.assertFalse(self.same(self.git("rev-parse", "HEAD")))

    def test_the_check_writes_nothing_to_the_clone(self):
        self.advance_base("line 27\n", "line twenty-seven\n")
        self.git("merge", "-q", "--no-edit", "main")
        new = self.git("rev-parse", "HEAD")
        before = self.git("count-objects", "-v")
        self.assertTrue(self.same(new))
        self.assertEqual(self.git("count-objects", "-v"), before)

    def test_an_abbreviated_commit_works(self):
        self.advance_base()
        self.git("merge", "-q", "--no-edit", "main")
        self.assertTrue(self.same(self.git("rev-parse", "HEAD"), old=self.old[:7]))

    def test_two_heads_the_base_already_contains_are_not_a_match(self):
        self.write("c.txt", "new\n")
        new = self.commit("more")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-edit", "pr")
        self.publish()
        self.assertFalse(self.same(new))

    def test_every_doubt_is_a_difference(self):
        self.assertFalse(self.same(self.old, base=""))
        self.assertFalse(self.same(self.old, base="gone"))
        self.assertFalse(self.same("f" * 40))
        self.assertFalse(self.same("--output=x"))
        self.assertFalse(self.same(""))


class GitFailureTest(unittest.TestCase):
    def test_a_git_that_cannot_run_or_hangs_is_a_difference(self):
        def boom(exc):
            def run(*a, **k):
                raise exc
            return run
        for exc in (OSError("no git"), subprocess.TimeoutExpired("git", 60)):
            self.assertFalse(diffs.same_change(".", "main", "a" * 40, "b" * 40, run=boom(exc)))


if __name__ == "__main__":
    unittest.main()
