"""The bridge reports where a task's code stands after each turn (Society AI SAI-54).

A turn of one of the owner's task sessions ends (the Stop hook): the bridge
reads git where the session works (the task's worktree, or the folder of the
owner's own session linked to the task) and reports it with source=runtime,
only when it changed. A contact's session, or any session that is not a task's,
reports nothing.

Run: ./venv/bin/python -m unittest tests.test_task_git_report
"""

import asyncio
import json
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import bridge  # noqa: E402
from tests.test_git_state import URL, commit, git  # noqa: E402
from tests.test_task_sessions import _bridge  # noqa: E402

TASK = "9dceee13-20e1-46c3-bdb6-2ca7135eb905"


class Report(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = pathlib.Path(self._tmp.name)
        bare = tmp / "remote.git"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(bare))
        self.repo = tmp / "worktree"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "remote", "add", "origin", URL)
        git(self.repo, "config", f"url.{bare}.insteadOf", URL)
        commit(self.repo, "README.md")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "-b", "task/SAI-54")
        commit(self.repo, "work.txt")
        self.b = _bridge(self._tmp.name)
        self.recs = {}
        self.b._session_mgr.key_for_session = mock.Mock(side_effect=lambda sid: sid if sid in self.recs else None)
        self.b._session_mgr.get = mock.Mock(side_effect=lambda key: self.recs.get(key))
        self.put = mock.AsyncMock(return_value=SimpleNamespace(status_code=200))
        self._http = mock.patch.object(bridge, "_get_http_client", lambda: SimpleNamespace(put=self.put))
        self._http.start()

    def tearDown(self):
        self._http.stop()
        self._tmp.cleanup()

    def session(self, sid, **over):
        self.recs[sid] = SimpleNamespace(**{"agent_task_id": TASK, "permission": None, "sender_group": "",
                                            "worktree": str(self.repo), **over})

    def turn(self, sid, cwd=""):
        asyncio.run(self.b._report_git_after_turn(sid, cwd))

    def sent(self):
        return [c.kwargs["json"] for c in self.put.await_args_list]

    def test_a_task_session_reports_after_its_turn_and_only_when_it_changed(self):
        self.session("s1")
        self.turn("s1")
        self.assertEqual(self.put.await_args.args[0], f"https://api.x/api/v1/agent-tasks/{TASK}/git")
        [body] = self.sent()
        self.assertEqual(body["source"], "runtime")
        self.assertEqual(body["session_id"], "s1")  # taken only while it is the task's session
        self.assertEqual(body["repos"][0]["repo"], "Society-AI/connect")
        self.assertEqual(body["repos"][0]["state"], "committed")
        self.turn("s1")  # nothing changed
        self.assertEqual(len(self.sent()), 1)
        (self.repo / "draft.txt").write_text("x")
        self.turn("s1")
        self.assertEqual(self.sent()[-1]["repos"][0]["state"], "uncommitted")

    def test_no_path_leaves_the_machine(self):
        self.session("s1")
        self.turn("s1")
        self.assertNotIn(self._tmp.name, json.dumps(self.sent()))

    def test_a_contacts_session_reports_nothing(self):
        self.session("c1", permission="act", sender_group="dana")
        self.session("c2", permission="read")
        self.turn("c1")
        self.turn("c2")
        self.put.assert_not_awaited()

    def test_a_session_that_is_not_a_tasks_reports_nothing(self):
        self.session("chat", agent_task_id="")
        self.turn("chat")
        self.turn("someone-elses", str(self.repo))  # an owner's session no task named
        self.put.assert_not_awaited()

    def test_the_owners_own_session_linked_to_the_task_reports_from_its_folder(self):
        self.b._remember_owner_task_session("desk", TASK)
        self.turn("desk", str(self.repo))
        self.assertEqual(self.sent()[0]["repos"][0]["state"], "committed")
        # Kept across a bridge restart.
        again = _bridge(self._tmp.name)
        self.assertEqual(again._owner_task_sessions, {"desk": TASK})
        # Replaced by a new session: no longer reports.
        self.b._remember_owner_task_session("desk", None)
        (self.repo / "draft.txt").write_text("x")
        self.turn("desk", str(self.repo))
        self.assertEqual(len(self.sent()), 1)

    def test_unlinked_or_replaced_the_owners_session_stops_reporting(self):
        for refused in (409, 403, 404):
            with self.subTest(refused=refused):
                self.put.reset_mock()
                self.b._git_reports.clear()
                self.b._remember_owner_task_session("desk", TASK)
                self.put.return_value = SimpleNamespace(status_code=refused)
                self.turn("desk", str(self.repo))
                self.assertEqual(self.sent()[0]["session_id"], "desk")
                self.assertNotIn("desk", self.b._owner_task_sessions)  # forgotten, on disk too
                self.assertNotIn("desk", _bridge(self._tmp.name)._owner_task_sessions)
                self.put.return_value = SimpleNamespace(status_code=200)
                (self.repo / f"draft{refused}.txt").write_text("x")
                self.turn("desk", str(self.repo))
                self.assertEqual(len(self.sent()), 1)  # its later turns send nothing

    def test_the_linked_session_is_taken(self):
        self.b._remember_owner_task_session("desk", TASK)
        self.turn("desk", str(self.repo))
        self.assertEqual(self.sent()[0]["session_id"], "desk")
        self.assertIn("desk", self.b._owner_task_sessions)

    def test_the_background_report_is_kept_until_done(self):
        async def go():
            started = asyncio.Event()

            async def work():
                started.set()
                await asyncio.sleep(0)

            task = self.b._spawn(work())
            self.assertIn(task, self.b._bg_tasks)
            await task
            await asyncio.sleep(0)
            self.assertNotIn(task, self.b._bg_tasks)
        asyncio.run(go())

    def test_a_failed_send_is_tried_again_next_turn(self):
        self.session("s1")
        self.put.return_value = SimpleNamespace(status_code=503)
        self.turn("s1")
        self.put.return_value = SimpleNamespace(status_code=200)
        self.turn("s1")
        self.assertEqual(len(self.sent()), 2)

    def test_the_stop_hook_starts_it(self):
        # Only the git report is under test: the rest of the Stop handling is stubbed.
        with mock.patch.object(self.b, "_report_git_after_turn", mock.AsyncMock()) as report, \
                mock.patch.object(self.b, "_close_turn_from_transcript", mock.AsyncMock(return_value=False),
                                  create=True), \
                mock.patch.object(self.b, "_shipper", None):
            async def go():
                await self.b.ipc_mirror_notify({"session_id": "s1", "event": "stop", "cwd": "/w"})
                await asyncio.sleep(0)
            asyncio.run(go())
        report.assert_awaited_once_with("s1", "/w")


if __name__ == "__main__":
    unittest.main()
