"""Each message of a chat is its own dispatch (Society AI, 2026-12-16).

Every message in a chat comes as the same A2A task (the chat's). Jenkins was answering "implement
it fully" when Lior asked "are you still working?": the second message's journal entry replaced
the first one's, and finishing the first deleted the second's; on Society AI the long answer
landed under the second message and the second answer was dropped. Routers now send a
dispatch_id with each message. The bridge keys each message's own record by it (the dispatch
journal, the active set, the turn it waits for) and echoes it on its replies, while the task id
still names the conversation (its lock, its session).

Run: ./venv/bin/python -m unittest discover tests
"""

import asyncio
import json
import os
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("SESSION_MODE", "false")

from core import bridge  # noqa: E402
from core.contacts import OWNER  # noqa: E402

TASK = "b9397103-chat-task"


def _bridge(d):
    ctx = bridge.AgentContext(
        name="jenkins", token="sai_x", work_dir=d, extra_dirs=[], company_id="",
        api_url="https://api.x", socket=f"{d}/b.sock", state_dir=d,
    )
    b = bridge.Bridge(ctx)
    b.send_rpc = mock.AsyncMock()
    return b


def _frame(dispatch_id=None, text="hi"):
    params = {"id": TASK, "sessionId": "chat-1",
              "message": {"role": "user", "parts": [{"type": "text", "text": text}]}, "metadata": {}}
    if dispatch_id:
        params["dispatch_id"] = dispatch_id
    return json.dumps({"jsonrpc": "2.0", "id": TASK, "method": "task.execute", "params": params})


async def _as_dispatch(dispatch_id, make):
    """Run ``make()`` as handle_task_execute would for that dispatch (in its own context)."""
    bridge._DISPATCH.set(dispatch_id)
    return await make()


def _sent(b, method="task.complete"):
    return [c.args[1] for c in b.send_rpc.await_args_list if c.args[0] == method]


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class EachMessageKeepsItsOwnRecord(Base):
    def test_two_messages_of_one_chat_are_two_journal_entries(self):
        self.b.handle_task_execute = mock.AsyncMock()

        async def go():
            await self.b.handle_message(_frame("d1", "implement it fully"))
            await self.b.handle_message(_frame("d2", "are you still working?"))

        asyncio.run(go())
        entries = dict(self.b._journal.entries())
        self.assertEqual(set(entries), {"d1", "d2"})
        self.assertEqual(entries["d2"]["params"]["message"]["parts"][0]["text"], "are you still working?")

    def test_finishing_one_message_leaves_the_other(self):
        self.b._journal.accept("d1", TASK, {"id": TASK, "dispatch_id": "d1"})
        self.b._journal.accept("d2", TASK, {"id": TASK, "dispatch_id": "d2"})
        self.b._active_tasks.update({"d1", "d2"})

        asyncio.run(_as_dispatch("d1", self._finish))

        self.assertEqual([k for k, _ in self.b._journal.entries()], ["d2"])
        self.assertEqual(self.b._active_tasks, {"d2"})

    async def _finish(self):
        self.b._finish_dispatch(TASK)

    def test_a_router_without_dispatch_ids_keeps_one_entry_per_task(self):
        self.b.handle_task_execute = mock.AsyncMock()
        asyncio.run(self.b.handle_message(_frame()))
        self.assertEqual([k for k, _ in self.b._journal.entries()], [TASK])


class RepliesNameTheirMessage(Base):
    def test_the_reply_carries_its_dispatch_id(self):
        async def reply():
            await self.b._send_task_complete(TASK, "Task opened and built.")
            await self.b._send_status_update(TASK, [{"type": "data", "data": {"component": "delivery"}}])

        asyncio.run(_as_dispatch("d1", reply))
        (complete,) = _sent(self.b)
        (status,) = _sent(self.b, "task.status")
        self.assertEqual((complete["task_id"], complete["dispatch_id"]), (TASK, "d1"))
        self.assertEqual((status["task_id"], status["dispatch_id"]), (TASK, "d1"))

    def test_a_reply_from_an_older_router_s_dispatch_has_no_dispatch_id(self):
        asyncio.run(_as_dispatch(None, lambda: self.b._send_task_complete(TASK, "ok")))
        (complete,) = _sent(self.b)
        self.assertEqual(complete["task_id"], TASK)
        self.assertNotIn("dispatch_id", complete)

    def test_a_restart_answers_each_unfinished_message_under_its_own_dispatch(self):
        self.b._session_mode = False
        for d in ("d1", "d2"):
            self.b._journal.accept(d, TASK, {"id": TASK, "dispatch_id": d})
            self.b._journal.started(d)

        asyncio.run(self.b._resume_dispatches())

        self.assertEqual([(m["task_id"], m["dispatch_id"]) for m in _sent(self.b)], [(TASK, "d1"), (TASK, "d2")])
        self.assertEqual(self.b._journal.entries(), [])
        self.assertIsNone(bridge._DISPATCH.get())  # the restart's own context is left as it was


class OneSessionTwoMessages(Base):
    """Both messages go to the chat's session one turn at a time, each turn with its own id."""

    def setUp(self):
        super().setUp()
        owner = mock.patch.object(bridge, "classify_sender", return_value=OWNER)
        owner.start()
        self.addCleanup(owner.stop)

    def test_each_message_gets_its_own_turn_and_reply(self):
        rec = SimpleNamespace(state="ready", work_item_key="chat-1", session_id="sid", tmux_name="t",
                              fresh_launch=False, chat_id="", title="", cwd="")
        b = self.b
        b._session_mgr = mock.Mock(get=mock.Mock(return_value=rec),
                                   ensure_session=mock.AsyncMock(return_value=rec),
                                   session_cwd=mock.Mock(return_value=self._tmp.name))
        b._channel_hub = mock.Mock(is_connected=mock.Mock(return_value=True))
        b._shipper = None
        b._pending_session_tasks = {}
        b._session_awaiting = {}
        b._turn_usage = mock.Mock(return_value=None)
        b._turn_files = mock.Mock(return_value=[])
        delivered = []

        async def deliver(channel_key, session_id, cwd, content, meta):
            delivered.append(meta["event_id"])
            return True

        async def await_turn(fut, rec, work_dir, turn):
            return await fut, None, "replied"

        b._deliver_to_session = deliver
        b._await_turn = await_turn

        def execute(text):
            return lambda: b._execute_via_session(TASK, "chat-1", "title", text, kind="chat")

        async def go():
            first = asyncio.ensure_future(_as_dispatch("d1", execute("implement it fully")))
            second = asyncio.ensure_future(_as_dispatch("d2", execute("are you still working?")))
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(delivered, ["d1"])  # the second waits for the first turn
            b._pending_session_tasks["d1"].set_result("Task opened and built.")
            await first
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(delivered, ["d1", "d2"])
            b._pending_session_tasks["d2"].set_result("No, I've finished.")
            await second

        asyncio.run(go())
        replies = [(m["dispatch_id"], m["status"]["message"]["parts"][0]["text"]) for m in _sent(b)]
        self.assertEqual(replies, [("d1", "Task opened and built."), ("d2", "No, I've finished.")])
        self.assertEqual(b._session_awaiting, {})


if __name__ == "__main__":
    unittest.main()
