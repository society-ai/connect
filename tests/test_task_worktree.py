"""A git worktree per task session (Society AI company-lab G11): agents working tasks in one
repository each work on their own branch in their own worktree, a reviewer gets a detached copy,
and a finished task's worktree goes while its branch stays. Runs real git in temp folders."""

import asyncio
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("SESSION_MODE", "false")

from agents.claude_code.runner import task_worktree  # noqa: E402
from agents.claude_code.runner.session_manager import (  # noqa: E402
    PersonaPolicy,
    SessionManager,
    SessionRecord,
)

TASK = "9dceee13-20e1-46c3-bdb6-2ca7135eb905"


def git(cwd, *args):
    out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {out.stderr}")
    return out.stdout.strip()


def commit(cwd, name, text="x"):
    (pathlib.Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"add {name}")


class Repo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.home = self.tmp / "Society AI"
        self._env = mock.patch.dict(os.environ, {"SOCIETY_AI_HOME": str(self.home)})
        self._env.start()
        self.repo = self.tmp / "app"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, "README.md", "hello")

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()


class EachTaskItsOwnBranch(Repo):
    def test_three_agents_on_three_tasks_never_meet(self):
        results = {}

        def work(agent, task):
            wt = task_worktree.ensure(str(self.repo), agent, task)
            commit(wt.path, f"{task}.txt", agent)  # all three commit at once
            results[agent] = wt

        threads = [threading.Thread(target=work, args=(f"agent-{n}", f"SAI-{n}")) for n in (1, 2, 3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len({wt.root for wt in results.values()}), 3)
        for n in (1, 2, 3):
            wt = results[f"agent-{n}"]
            self.assertEqual(wt.branch, f"task/SAI-{n}")
            self.assertFalse(wt.detached)
            self.assertTrue(wt.root.startswith(str(self.home / ".worktrees" / f"agent-{n}")))
            self.assertEqual(git(wt.root, "symbolic-ref", "--short", "HEAD"), f"task/SAI-{n}")
            self.assertEqual(git(self.repo, "log", "-1", "--format=%s", f"task/SAI-{n}"), f"add SAI-{n}.txt")
        # The owner's checkout is untouched: same branch, nothing new in it.
        self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_the_same_task_again_is_the_same_worktree(self):
        first = task_worktree.ensure(str(self.repo), "agent-1", "SAI-1")
        again = task_worktree.ensure(str(self.repo), "agent-1", "SAI-1")
        self.assertEqual(first.root, again.root)
        self.assertFalse(again.detached)

    def test_a_reviewer_gets_a_detached_copy_of_the_branch(self):
        doer = task_worktree.ensure(str(self.repo), "fixer", "SAI-7")
        commit(doer.path, "fix.txt")
        review = task_worktree.ensure(str(self.repo), "reviewer", "SAI-7")
        self.assertTrue(review.detached)
        self.assertTrue((pathlib.Path(review.path) / "fix.txt").exists())
        self.assertEqual(git(doer.root, "symbolic-ref", "--short", "HEAD"), "task/SAI-7")

    def test_a_re_review_moves_the_reviewers_copy_to_the_branch_tip(self):
        doer = task_worktree.ensure(str(self.repo), "fixer", "SAI-7")
        commit(doer.path, "fix.txt")
        first = task_worktree.ensure(str(self.repo), "reviewer", "SAI-7")
        commit(doer.path, "fix-after-review.txt")  # the reviewer rejected; the fixer fixed
        again = task_worktree.ensure(str(self.repo), "reviewer", "SAI-7")
        self.assertEqual(again.root, first.root)
        self.assertTrue(again.detached)
        self.assertFalse(again.behind)
        self.assertEqual(git(again.root, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "task/SAI-7"))
        self.assertTrue((pathlib.Path(again.path) / "fix-after-review.txt").exists())
        self.assertEqual(git(doer.root, "symbolic-ref", "--short", "HEAD"), "task/SAI-7")

    def test_a_reviewers_copy_with_its_own_changes_stays_where_it_is(self):
        doer = task_worktree.ensure(str(self.repo), "fixer", "SAI-7")
        commit(doer.path, "fix.txt")
        review = task_worktree.ensure(str(self.repo), "reviewer", "SAI-7")
        old_head = git(review.root, "rev-parse", "HEAD")
        (pathlib.Path(review.root) / "notes.txt").write_text("my review notes")
        commit(doer.path, "fix-after-review.txt")
        again = task_worktree.ensure(str(self.repo), "reviewer", "SAI-7")
        self.assertTrue(again.behind)
        self.assertEqual(git(again.root, "rev-parse", "HEAD"), old_head)
        self.assertEqual((pathlib.Path(again.root) / "notes.txt").read_text(), "my review notes")

        # Its own commits on no branch are kept too.
        os.remove(pathlib.Path(again.root) / "notes.txt")
        commit(again.root, "reviewer-try.txt")
        own = git(again.root, "rev-parse", "HEAD")
        self.assertTrue(task_worktree.ensure(str(self.repo), "reviewer", "SAI-7").behind)
        self.assertEqual(git(again.root, "rev-parse", "HEAD"), own)

    def test_a_work_folder_inside_the_repo_maps_into_the_worktree(self):
        (self.repo / "web").mkdir()
        commit(self.repo, "web/index.html")
        wt = task_worktree.ensure(str(self.repo / "web"), "agent-1", "SAI-1")
        self.assertEqual(wt.path, str(pathlib.Path(wt.root) / "web"))
        self.assertTrue((pathlib.Path(wt.path) / "index.html").exists())

    def test_outside_a_repository_there_is_no_worktree(self):
        plain = self.tmp / "notes"
        plain.mkdir()
        self.assertIsNone(task_worktree.ensure(str(plain), "agent-1", "SAI-1"))

    def test_an_odd_identifier_still_makes_a_branch(self):
        self.assertEqual(task_worktree.branch_name("TASK DE88:F8"), "task/TASK-DE88-F8")


class FinishedTasks(Repo):
    def test_a_clean_worktree_goes_and_its_branch_stays(self):
        wt = task_worktree.ensure(str(self.repo), "agent-1", "SAI-1")
        commit(wt.path, "done.txt")
        self.assertTrue(task_worktree.release(wt.root, wt.repo))
        self.assertFalse(os.path.exists(wt.root))
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", "task/SAI-1"), "add done.txt")
        # The task comes back: its worktree is made again from the branch.
        back = task_worktree.ensure(str(self.repo), "agent-1", "SAI-1")
        self.assertTrue((pathlib.Path(back.path) / "done.txt").exists())
        self.assertFalse(back.detached)

    def test_uncommitted_work_keeps_the_worktree(self):
        wt = task_worktree.ensure(str(self.repo), "agent-1", "SAI-1")
        (pathlib.Path(wt.path) / "draft.txt").write_text("not committed")
        self.assertFalse(task_worktree.release(wt.root, wt.repo))
        self.assertTrue(os.path.exists(pathlib.Path(wt.root) / "draft.txt"))

    def test_detached_commits_on_no_branch_keep_the_worktree(self):
        task_worktree.ensure(str(self.repo), "fixer", "SAI-7")
        review = task_worktree.ensure(str(self.repo), "reviewer", "SAI-7")
        commit(review.path, "reviewer-change.txt")
        self.assertFalse(task_worktree.release(review.root, review.repo))
        git(review.root, "reset", "-q", "--hard", "task/SAI-7")
        self.assertTrue(task_worktree.release(review.root, review.repo))


class TaskSessions(Repo):
    def setUp(self):
        super().setUp()
        self.mgr = SessionManager(str(self.tmp / "state" / "channels.sock"))
        self.pol = PersonaPolicy(name="agent-x1", display_name="Johnny", work_dir=str(self.repo),
                                 extra_dirs=["/work/extra"], owner_label="Lior")
        self.mgr.set_policy(self.pol)

    def rec(self, agent_task_id="", task_key=""):
        return SessionRecord(work_item_key=agent_task_id or "chat-1", persona="agent-x1", session_id="sid",
                             tmux_name="t", title="Johnny: fix", agent_task_id=agent_task_id, task_key=task_key)

    @staticmethod
    def add_dirs(cmd):
        return [cmd[i + 1] for i, c in enumerate(cmd) if c == "--add-dir"]

    def test_a_task_session_works_in_its_worktree_from_its_own_folder(self):
        rec = self.rec(TASK, "SAI-35")
        asyncio.run(self.mgr._ensure_worktree(rec, self.pol))
        cwd, cmd, _env, _unset = self.mgr._owner_command(rec, self.pol, False)
        self.assertEqual(self.add_dirs(cmd), [rec.worktree, "/work/extra"])
        self.assertEqual(git(rec.worktree, "symbolic-ref", "--short", "HEAD"), "task/SAI-35")
        self.assertEqual(cwd, str(self.home / ".sessions" / "Lior" / "Johnny" / "tasks" / "SAI-35"))
        guide = (pathlib.Path(cwd) / "CLAUDE.md").read_text()
        self.assertIn("on branch `task/SAI-35`", guide)
        # The agent's other sessions keep the shared folder and its plain guide.
        other_cwd, other_cmd, _e, _u = self.mgr._owner_command(self.rec(), self.pol, False)
        self.assertEqual(self.add_dirs(other_cmd), [str(self.repo), "/work/extra"])
        self.assertNotIn("worktree", (pathlib.Path(other_cwd) / "CLAUDE.md").read_text())

    def test_a_session_that_began_in_the_shared_folder_keeps_it(self):
        rec = self.rec(TASK, "SAI-35")
        rec.cwd = str(self.tmp / "old-session-folder")  # started before task worktrees existed
        asyncio.run(self.mgr._ensure_worktree(rec, self.pol))
        self.assertEqual(rec.worktree, "")

    def test_ensure_session_marks_owner_and_act_task_sessions_only(self):
        launched = []

        async def launch(rec, pol, *, resume):
            launched.append(rec)

        with mock.patch.object(self.mgr, "_launch", launch), \
                mock.patch.object(self.mgr, "_enforce_concurrency", mock.AsyncMock()):
            asyncio.run(self.mgr.ensure_session(TASK, "agent-x1", agent_task_id=TASK, task_key="SAI-35"))
            asyncio.run(self.mgr.ensure_session("contact:sai:task:x", "agent-x1", permission="read",
                                                agent_task_id=TASK, task_key="SAI-35"))
        self.assertEqual((launched[0].agent_task_id, launched[0].task_key), (TASK, "SAI-35"))
        self.assertEqual(launched[1].agent_task_id, "")

    def test_a_finished_task_releases_its_worktree_and_remembers_the_repo(self):
        rec = self.rec(TASK, "SAI-35")
        asyncio.run(self.mgr._ensure_worktree(rec, self.pol))
        root = rec.worktree_root
        self.assertTrue(asyncio.run(self.mgr.release_worktree(rec)))
        self.assertFalse(os.path.exists(root))
        self.assertEqual((rec.worktree, rec.worktree_root), ("", ""))
        self.assertTrue(rec.worktree_repo)
        # It comes back (review asked for changes): the worktree is made again.
        rec.cwd = str(self.tmp / "its-session-folder")
        asyncio.run(self.mgr._ensure_worktree(rec, self.pol))
        self.assertTrue(os.path.isdir(rec.worktree))

    def test_a_live_reviewer_session_sent_the_task_again_reads_the_latest_work(self):
        doer = task_worktree.ensure(str(self.repo), "fixer", "SAI-35")
        commit(doer.path, "fix.txt")
        rec = self.rec(TASK, "SAI-35")
        asyncio.run(self.mgr._ensure_worktree(rec, self.pol))
        self.assertIn("moved to the branch's latest commit", rec.worktree_note)
        rec.state = "ready"
        self.mgr._sessions[TASK] = rec
        commit(doer.path, "fix-after-review.txt")  # rejected, fixed, sent to review again
        with mock.patch.object(self.mgr, "_tmux_alive", mock.AsyncMock(return_value=True)):
            same = asyncio.run(self.mgr.ensure_session(TASK, "agent-x1", agent_task_id=TASK, task_key="SAI-35"))
        self.assertIs(same, rec)
        self.assertEqual(git(rec.worktree_root, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "task/SAI-35"))


class BridgeRelease(unittest.TestCase):
    """The bridge removes a closed task session's worktree once the board task is finished."""

    def setUp(self):
        from core import bridge
        self.b = bridge.Bridge.__new__(bridge.Bridge)
        self.b._session_mgr = mock.Mock(release_worktree=mock.AsyncMock(return_value=True))

    def rec(self, state="closed"):
        return SessionRecord(work_item_key=TASK, persona="p", session_id="s", tmux_name="t", title="x",
                             state=state, agent_task_id=TASK, worktree_root="/w", worktree_repo="/r")

    def release(self, rec, status):
        self.b._agent_task_status = mock.AsyncMock(return_value=status)
        asyncio.run(self.b._release_finished_worktree(rec))

    def test_done_cancelled_and_failed_tasks_release(self):
        for status in ("done", "cancelled", "failed"):
            self.b._session_mgr.release_worktree.reset_mock()
            self.release(self.rec(), status)
            self.b._session_mgr.release_worktree.assert_awaited_once()

    def test_open_unreadable_or_live_tasks_keep_it(self):
        for rec, status in ((self.rec(), "in_review"), (self.rec(), None), (self.rec("ready"), "done")):
            self.release(rec, status)
        self.b._session_mgr.release_worktree.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
