"""Where a task's code stands in one folder (Society AI SAI-54): runs real git in temp folders.

The remote is named by a GitHub URL (what is reported) and reached through a
local bare repository (url.<path>.insteadOf), so pushes and fetches work
offline.

Run: ./venv/bin/python -m unittest tests.test_git_state
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import git_state  # noqa: E402

URL = "git@github.com:Society-AI/connect.git"
ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def git(cwd, *args):
    out = subprocess.run(["git", "-C", str(cwd), *ID, *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {out.stderr}")
    return out.stdout.strip()


def commit(cwd, name, text="x"):
    (pathlib.Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", f"add {name}")


class Repo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = pathlib.Path(self._tmp.name)
        self.bare = tmp / "remote.git"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.repo = self.clone(tmp / "app")
        commit(self.repo, "README.md", "hello")
        git(self.repo, "push", "-q", "-u", "origin", "main")
        git(self.repo, "remote", "set-head", "origin", "main")
        git(self.repo, "checkout", "-q", "-b", "fix/x")

    def clone(self, path):
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "remote", "add", "origin", URL)
        git(path, "config", f"url.{self.bare}.insteadOf", URL)
        return path

    def tearDown(self):
        self._tmp.cleanup()

    def state(self, folder=None):
        s = git_state.read(str(folder or self.repo))
        return None if s is None else (s.repo, s.branch, s.state, s.ahead)


class States(Repo):
    def test_a_fresh_branch_has_nothing_of_its_own(self):
        self.assertEqual(self.state(), ("Society-AI/connect", "fix/x", "none", 0))

    def test_a_dirty_tree_is_uncommitted(self):
        (self.repo / "new.txt").write_text("draft")  # untracked counts
        self.assertEqual(self.state()[2:], ("uncommitted", 0))
        commit(self.repo, "a.txt")
        (self.repo / "a.txt").write_text("changed")
        self.assertEqual(self.state()[2:], ("uncommitted", 1))

    def test_commits_ahead_of_the_remote(self):
        commit(self.repo, "a.txt")
        commit(self.repo, "b.txt")
        self.assertEqual(self.state()[2:], ("committed", 2))
        git(self.repo, "push", "-q", "-u", "origin", "fix/x")
        self.assertEqual(self.state()[2:], ("pushed", 0))
        commit(self.repo, "c.txt")
        self.assertEqual(self.state()[2:], ("committed", 1))  # ahead of its upstream

    def test_pushed_without_tracking_still_counts_as_pushed(self):
        commit(self.repo, "a.txt")
        git(self.repo, "push", "-q", "origin", "fix/x")  # no -u
        self.assertEqual(self.state()[2:], ("pushed", 0))

    def test_merged_once_on_the_default_branch(self):
        commit(self.repo, "a.txt")
        git(self.repo, "push", "-q", "origin", "fix/x:main")  # fast-forwarded into main
        git(self.repo, "fetch", "-q", "origin")
        self.assertEqual(self.state()[2:], ("merged", 0))

    def test_merged_when_replayed_under_other_hashes(self):
        commit(self.repo, "a.txt", "work")
        other = self.clone(pathlib.Path(self._tmp.name) / "other")
        git(other, "fetch", "-q", "origin")
        git(other, "checkout", "-q", "-b", "main", "origin/main")
        commit(other, "z.txt")  # main moved on, then the work is replayed onto it
        (other / "a.txt").write_text("work")
        git(other, "add", "a.txt")
        git(other, "commit", "-q", "-m", "add a.txt")
        git(other, "push", "-q", "origin", "main")
        git(self.repo, "fetch", "-q", "origin")
        self.assertEqual(self.state()[2:], ("merged", 0))

    def test_catching_up_with_main_is_not_work_of_its_own(self):
        other = self.clone(pathlib.Path(self._tmp.name) / "other")
        git(other, "fetch", "-q", "origin")
        git(other, "checkout", "-q", "-b", "main", "origin/main")
        commit(other, "z.txt")
        git(other, "push", "-q", "origin", "main")
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "merge", "-q", "--ff-only", "origin/main")
        self.assertEqual(self.state()[2:], ("none", 0))

    def test_squash_merged_and_deleted_on_the_remote_is_pushed(self):
        commit(self.repo, "a.txt")
        commit(self.repo, "b.txt")
        git(self.repo, "push", "-q", "-u", "origin", "fix/x")
        other = self.clone(pathlib.Path(self._tmp.name) / "other")
        git(other, "fetch", "-q", "origin")
        git(other, "checkout", "-q", "-b", "main", "origin/main")
        git(other, "merge", "-q", "--squash", "origin/fix/x")  # one commit, another patch
        git(other, "commit", "-q", "-m", "fix x (#1)")
        git(other, "push", "-q", "origin", "main", ":fix/x")  # and the branch deleted
        git(self.repo, "fetch", "-q", "--prune", "origin")
        self.assertEqual(self.state()[2:], ("pushed", None))  # never "committed, not pushed"
        (self.repo / "draft.txt").write_text("x")
        self.assertEqual(self.state()[2:], ("uncommitted", None))

    def test_a_detached_head(self):
        commit(self.repo, "a.txt")
        git(self.repo, "checkout", "-q", "--detach")
        repo, branch, state, ahead = self.state()
        self.assertEqual((branch, state, ahead), (None, "committed", 1))
        self.assertEqual(git_state.read(str(self.repo)).head, git(self.repo, "rev-parse", "--short=7", "HEAD"))

    def test_the_default_branch_itself(self):
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(self.state()[1:], ("main", "none", 0))
        commit(self.repo, "a.txt")
        self.assertEqual(self.state()[2:], ("committed", 1))

    def test_a_subfolder_reads_its_repository(self):
        sub = self.repo / "src"
        sub.mkdir()
        self.assertEqual(self.state(sub)[0], "Society-AI/connect")

    def test_no_origin_head_falls_back_to_main(self):
        git(self.repo, "remote", "set-head", "origin", "--delete")
        commit(self.repo, "a.txt")
        self.assertEqual(self.state()[2:], ("committed", 1))


class NothingToReport(Repo):
    def test_not_a_repository(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(git_state.read(d))
        self.assertIsNone(git_state.read(""))
        self.assertIsNone(git_state.read("/no/such/folder"))

    def test_a_remote_that_is_a_local_path_is_never_reported(self):
        git(self.repo, "remote", "set-url", "origin", str(self.bare))
        self.assertIsNone(git_state.read(str(self.repo)))

    def test_no_remote(self):
        git(self.repo, "remote", "remove", "origin")
        self.assertIsNone(git_state.read(str(self.repo)))

    def test_the_report_holds_no_path(self):
        commit(self.repo, "secret-name.txt")
        report = git_state.read(str(self.repo)).report()
        self.assertEqual(set(report), {"repo", "branch", "state", "ahead", "head"})
        self.assertNotIn(self._tmp.name, repr(report))
        self.assertNotIn("secret-name", repr(report))


class RepoNames(unittest.TestCase):
    def test_owner_and_name_from_a_remote_url(self):
        cases = {
            "git@github.com:Society-AI/connect.git": "Society-AI/connect",
            "https://github.com/Society-AI/connect": "Society-AI/connect",
            "https://user:token@github.com/Society-AI/connect.git": "Society-AI/connect",
            "ssh://git@gitlab.com:2222/group/sub/name.git": "group/sub/name",
            "git://host.example/a/b.git": "a/b",
        }
        for url, want in cases.items():
            self.assertEqual(git_state.repo_name(url), want, url)

    def test_anything_else_is_no_name(self):
        for url in ["/Users/me/code/app", "file:///Users/me/app.git", "../app", "C:\\code\\app",
                    "https://github.com/onlyone", "https://h/a/../b", "", "git@github.com:a/b/c/d/e.git"]:
            self.assertIsNone(git_state.repo_name(url), url)


if __name__ == "__main__":
    unittest.main()
