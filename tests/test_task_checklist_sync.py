"""The bridge syncs Claude Code's checklist to the task after each turn (Society AI task model B5).

A turn of one of the owner's task sessions ends (the Stop hook): the bridge replays the session's
checklist tools (TaskCreate / TaskUpdate, older TodoWrite) from its transcript and sends the
checklist as the runtime's progress report, with the session it read it in, only when it
changed. Society AI refusing it (409: not the working session, or the agent now keeps the
checklist itself; 403/404) stops the sync for that task and session until the next dispatch about
the task. A contact's session, or any
session that is not a task's, sends nothing.

Run: ./venv/bin/python -m unittest tests.test_task_checklist_sync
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
from tests.test_task_sessions import _bridge  # noqa: E402

TASK = "9dceee13-20e1-46c3-bdb6-2ca7135eb905"


def tool(name, **inp):
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}) + "\n"


class Sync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.transcript = pathlib.Path(self._tmp.name) / "s1.jsonl"
        self.transcript.write_text("")
        self.b = _bridge(self._tmp.name)
        self.recs = {}
        self.b._session_mgr.key_for_session = mock.Mock(side_effect=lambda sid: sid if sid in self.recs else None)
        self.b._session_mgr.get = mock.Mock(side_effect=lambda key: self.recs.get(key))
        self.status = 200
        self.post = mock.AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(status_code=self.status))
        self._http = mock.patch.object(bridge, "_get_http_client", lambda: SimpleNamespace(post=self.post))
        self._http.start()

    def tearDown(self):
        self._http.stop()
        self._tmp.cleanup()

    def session(self, sid, **over):
        self.recs[sid] = SimpleNamespace(**{"agent_task_id": TASK, "permission": None, "sender_group": "", **over})

    def write(self, *lines):
        with self.transcript.open("a") as f:
            f.writelines(lines)

    def turn(self, sid="s1"):
        asyncio.run(self.b._sync_checklist_after_turn(sid, str(self.transcript)))

    def sent(self):
        return [c.kwargs["json"] for c in self.post.await_args_list]

    def test_a_task_session_syncs_its_checklist_only_when_it_changed(self):
        self.session("s1")
        self.turn()  # no checklist yet: nothing to send
        self.assertEqual(self.sent(), [])
        self.write(tool("TaskCreate", subject="Read the brief"), tool("TaskCreate", subject="Draft two options"),
                   tool("TaskUpdate", taskId="1", status="completed"), tool("TaskUpdate", taskId="2", status="in_progress"))
        self.turn()
        self.assertEqual(self.post.await_args.args[0], f"https://api.x/api/v1/agent-tasks/{TASK}/progress")
        [body] = self.sent()
        self.assertEqual(body, {"source": "runtime", "session_id": "s1", "checklist": [
            {"text": "Read the brief", "state": "done"}, {"text": "Draft two options", "state": "doing"}]})
        self.turn()  # nothing changed
        self.assertEqual(len(self.sent()), 1)
        self.write(tool("TaskUpdate", taskId="2", status="completed"))
        self.turn()  # only the new part of the transcript is read
        self.assertEqual(self.sent()[-1]["checklist"][1], {"text": "Draft two options", "state": "done"})

    def test_older_todowrite_replaces_the_checklist(self):
        self.session("s1")
        self.write(tool("TodoWrite", todos=[{"content": "One", "status": "completed"}, {"content": "Two", "status": "pending"}]))
        self.turn()
        self.assertEqual(self.sent()[0]["checklist"], [{"text": "One", "state": "done"}, {"text": "Two", "state": "todo"}])

    def test_once_refused_the_session_stops_syncing_the_task(self):
        self.session("s1")
        self.write(tool("TaskCreate", subject="Read"))
        self.status = 409  # the agent keeps the checklist itself now
        self.turn()
        self.write(tool("TaskCreate", subject="Write"))
        self.status = 200
        self.turn()
        self.assertEqual(len(self.sent()), 1)

    def test_a_refusal_is_checked_again_after_the_next_dispatch(self):
        """A reassignment hands the checklist back (Society AI clears who keeps it): the next
        dispatch about the task lets the session try once more."""
        self.session("s1")
        self.write(tool("TaskCreate", subject="Read"))
        self.status = 409
        self.turn()
        self.b._recheck_checklist_sync("another-task")
        self.status = 200
        self.turn()
        self.assertEqual(len(self.sent()), 1)  # a dispatch about another task changes nothing
        self.b._recheck_checklist_sync(TASK)
        self.turn()
        self.assertEqual(len(self.sent()), 2)

    def test_a_failure_is_tried_again_after_the_next_turn(self):
        self.session("s1")
        self.write(tool("TaskCreate", subject="Read"))
        self.status = 502
        self.turn()
        self.status = 200
        self.turn()
        self.assertEqual(len(self.sent()), 2)

    def test_only_the_owners_task_sessions_sync(self):
        self.session("contact", permission="read")
        self.session("group", sender_group="g1")
        self.session("chat", agent_task_id="")
        self.write(tool("TaskCreate", subject="Read"))
        for sid in ("contact", "group", "chat", "unknown"):
            self.turn(sid)
        self.assertEqual(self.sent(), [])
        # The owner's own session linked to a task syncs too.
        self.b._owner_task_sessions["mine"] = TASK
        self.turn("mine")
        self.assertEqual(self.sent()[0]["session_id"], "mine")

    def test_more_than_twenty_steps_sends_the_first_twenty(self):
        self.session("s1")
        self.write(*[tool("TaskCreate", subject=f"Step {i}") for i in range(25)])
        self.turn()
        self.assertEqual(len(self.sent()[0]["checklist"]), 20)


if __name__ == "__main__":
    unittest.main()
