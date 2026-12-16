"""A session with a turn running is never killed, and a restart loses no work (company-lab G14).

- Over the concurrency cap, the idle reaper and a bridge shutdown all pass over
  a session whose turn the bridge is waiting for.
- Every dispatch is kept on disk from acceptance to its answer (dispatch
  journal); a restarted bridge takes back the sessions still running in tmux
  and finishes each dispatch: runs it again, waits for its turn, or says the
  work stopped.

Run: ./venv/bin/python -m unittest discover tests
"""

import asyncio
import json
import os
import pathlib
import stat
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("SESSION_MODE", "false")

from core import bridge  # noqa: E402
from core.contacts import OWNER  # noqa: E402
from core.dispatch_journal import DispatchJournal  # noqa: E402
from agents.claude_code.runner.session_manager import (  # noqa: E402
    PersonaPolicy,
    SessionManager,
    SessionRecord,
)


def run(coro):
    return asyncio.run(coro)


class Journal(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "dispatches.json")

    def tearDown(self):
        self._tmp.cleanup()

    def test_an_entry_is_kept_until_it_is_answered(self):
        j = DispatchJournal(self.path, max_age_s=3600)
        j.accept("t1", "m1", {"id": "t1", "message": {"parts": [{"type": "text", "text": "hi"}]}})
        j.started("t1")
        j.delivered("t1", "sid", "/work", "key")
        again = DispatchJournal(self.path, max_age_s=3600)  # a restarted bridge
        self.assertEqual(again.get("t1")["step"], "delivered")
        self.assertEqual(again.get("t1")["session_id"], "sid")
        self.assertEqual(again.get("t1")["params"]["id"], "t1")
        again.done("t1")
        self.assertEqual(DispatchJournal(self.path, max_age_s=3600).entries(), [])

    def test_only_its_owner_can_read_it(self):
        DispatchJournal(self.path, max_age_s=3600).accept("t1", None, {"id": "t1"})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_a_resumed_dispatch_keeps_its_step(self):
        j = DispatchJournal(self.path, max_age_s=3600)
        j.accept("t1", None, {"id": "t1"})
        j.delivered("t1", "sid", "/work", "key")
        j.started("t1")  # handle_task_execute runs it again
        self.assertEqual(j.get("t1")["step"], "delivered")

    def test_an_entry_older_than_any_turn_is_dropped(self):
        j = DispatchJournal(self.path, max_age_s=3600)
        j.accept("old", None, {"id": "old"})
        j.accept("new", None, {"id": "new"})
        data = json.loads(pathlib.Path(self.path).read_text())
        data["dispatches"]["old"]["accepted_at"] = time.time() - 7200
        pathlib.Path(self.path).write_text(json.dumps(data))
        self.assertEqual([t for t, _ in DispatchJournal(self.path, max_age_s=3600).entries()], ["new"])


class Manager(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(str(pathlib.Path(self._tmp.name) / "channels.sock"))
        self.mgr.set_policy(PersonaPolicy(name="p", work_dir=self._tmp.name, max_concurrent=2))
        self.killed = []

        async def kill(name):
            self.killed.append(name)

        self.mgr._tmux_kill = kill
        self.busy = set()
        self.mgr.is_busy = lambda rec: rec.work_item_key in self.busy

    def tearDown(self):
        self._tmp.cleanup()

    def add(self, key, *, idle_s=0.0, state="ready"):
        rec = SessionRecord(work_item_key=key, persona="p", session_id=f"sid-{key}", title=key,
                            tmux_name=f"t-{key}", last_active=time.time() - idle_s, state=state)
        self.mgr._sessions[key] = rec
        return rec

    def test_the_cap_reaps_the_least_recent_idle_session_not_a_busy_one(self):
        self.add("busy-oldest", idle_s=300)
        self.add("idle", idle_s=100)
        self.busy.add("busy-oldest")
        run(self.mgr._enforce_concurrency("p"))
        self.assertEqual(self.killed, ["t-idle"])
        self.assertEqual(self.mgr.get("busy-oldest").state, "ready")

    def test_over_the_cap_with_every_session_busy_nothing_is_reaped(self):
        self.add("a", idle_s=300)
        self.add("b", idle_s=100)
        self.busy.update({"a", "b"})
        run(self.mgr._enforce_concurrency("p"))
        self.assertEqual(self.killed, [])

    def test_the_idle_reaper_passes_over_a_quiet_turn(self):
        self.add("quiet-turn", idle_s=3600)
        self.add("idle", idle_s=3600)
        self.busy.add("quiet-turn")
        run(self.mgr._reap_idle())
        self.assertEqual(self.killed, ["t-idle"])

    def test_a_shutdown_keeps_the_sessions_with_a_turn_running(self):
        self.add("working")
        self.add("idle")
        self.busy.add("working")
        kept = run(self.mgr.stop())
        self.assertEqual([r.work_item_key for r in kept], ["working"])
        self.assertEqual(self.killed, ["t-idle"])

    def test_a_start_takes_back_the_sessions_still_running(self):
        self.add("working", state="closed")
        self.add("gone", state="closed")

        async def running():
            return {"t-working", "someone-else"}

        self.mgr._tmux_sessions = running
        found = run(self.mgr.reattach())
        self.assertEqual([r.work_item_key for r in found], ["working"])
        self.assertEqual(self.mgr.get("working").state, "ready")
        self.assertEqual(self.mgr.get("gone").state, "closed")


def _bridge(d):
    ctx = bridge.AgentContext(
        name="jenkins", token="sai_x", work_dir=d, extra_dirs=[], company_id="",
        api_url="https://api.x", socket=f"{d}/b.sock", state_dir=d,
    )
    b = bridge.Bridge(ctx)
    b._send_task_complete = mock.AsyncMock()
    return b


class Restart(unittest.TestCase):
    """What a restarted bridge does with each dispatch left in the journal."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)
        self.rerun = []

        async def execute(msg_id, params):
            self.rerun.append(params["id"])

        self.b.handle_task_execute = execute

    def tearDown(self):
        self._tmp.cleanup()

    def resume(self, session_mode=True, live=None, turn=(None, False)):
        self.b._session_mode = session_mode
        self.b._session_mgr = mock.Mock(get=mock.Mock(return_value=live))
        self.b._turn_reply = mock.Mock(return_value=turn)

        async def go():
            await self.b._resume_dispatches()
            await asyncio.sleep(0)  # let the re-run tasks start

        run(go())

    def test_a_dispatch_accepted_by_a_bridge_restarts_with_it(self):
        self.b._journal.accept("queued", "m1", {"id": "queued"})
        self.resume()
        self.assertEqual(self.rerun, ["queued"])
        self.assertIn("queued", dict(self.b._journal.entries()))  # until it is answered

    def test_a_turn_still_running_is_waited_for_again(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        self.b._journal.delivered("t1", "sid", "/work", "key")
        self.resume(live=SimpleNamespace(state="ready", session_id="sid"))
        self.assertEqual(self.rerun, ["t1"])

    def test_a_turn_that_ended_while_the_bridge_was_down_sends_its_reply(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        self.b._journal.delivered("t1", "sid", "/work", "key")
        self.resume(live=None, turn=("the answer", True))
        self.assertEqual(self.rerun, [])
        self.b._send_task_complete.assert_awaited_once_with("t1", "the answer", exit_code=0)
        self.assertEqual(self.b._journal.entries(), [])

    def test_a_session_that_stopped_mid_turn_is_reported(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        self.b._journal.delivered("t1", "sid", "/work", "key")
        self.resume(live=None, turn=("half of it", False))
        (task_id, text), kw = self.b._send_task_complete.await_args
        self.assertEqual((task_id, kw), ("t1", {"exit_code": 1}))
        self.assertTrue(text.startswith("half of it"))
        self.assertIn("stopped before it replied", text)
        self.assertEqual(self.b._journal.entries(), [])

    def test_work_another_agent_type_had_started_is_not_run_twice(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        self.b._journal.started("t1")
        self.resume(session_mode=False)
        self.assertEqual(self.rerun, [])
        self.assertIn("Send it again", self.b._send_task_complete.await_args.args[1])


class Dispatch(unittest.TestCase):
    """The journal follows a dispatch through the bridge."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)
        owner = mock.patch.object(bridge, "classify_sender", return_value=OWNER)
        owner.start()
        self.addCleanup(owner.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_dispatch_is_written_down_when_accepted_and_removed_when_answered(self):
        seen = {}

        async def execute(msg_id, params):
            seen["entry"] = self.b._journal.get(params["id"])

        self.b.handle_task_execute = execute

        async def go():
            await self.b.handle_message(json.dumps(
                {"jsonrpc": "2.0", "id": "m1", "method": "task.execute", "params": {"id": "t1"}}))
            await asyncio.sleep(0)

        run(go())
        self.assertEqual(seen["entry"]["step"], "accepted")

    def test_a_dispatch_cut_off_by_shutdown_stays_written_down(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        started = asyncio.Event()

        async def go():
            async def chat(*a, **k):
                started.set()
                await asyncio.sleep(60)

            self.b._execute_chat_task = chat
            self.b._session_mode = False
            task = asyncio.ensure_future(self.b.handle_task_execute(None, {"id": "t1"}))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        run(go())
        self.assertEqual(self.b._journal.get("t1")["step"], "started")

    def test_a_finished_dispatch_is_removed(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        self.b._execute_chat_task = mock.AsyncMock()
        self.b._session_mode = False
        run(self.b.handle_task_execute(None, {"id": "t1"}))
        self.assertIsNone(self.b._journal.get("t1"))

    def test_a_resumed_turn_is_not_sent_again_and_its_reply_is_read_back(self):
        self.b._journal.accept("t1", None, {"id": "t1"})
        self.b._journal.delivered("t1", "sid", self._tmp.name, "key")
        rec = SimpleNamespace(state="ready", work_item_key="key", session_id="sid", tmux_name="t",
                              fresh_launch=False, chat_id="", title="", cwd="")
        self.b._session_mgr = mock.Mock(get=mock.Mock(return_value=rec),
                                        ensure_session=mock.AsyncMock(return_value=rec),
                                        session_cwd=mock.Mock(return_value=self._tmp.name))
        self.b._channel_hub = mock.Mock(is_connected=mock.Mock(return_value=True))
        self.b._shipper = None
        self.b._pending_session_tasks = {}
        self.b._session_awaiting = {}
        self.b._deliver_to_session = mock.AsyncMock(side_effect=AssertionError("sent twice"))
        self.b._turn_reply = mock.Mock(return_value=("finished while you were away", True))
        self.b._turn_usage = mock.Mock(return_value=None)
        self.b._turn_files = mock.Mock(return_value=[])
        self.b._turn_api_error = mock.Mock(return_value=None)
        run(self.b._execute_via_session("t1", "key", "title", "work", kind="task"))
        self.b._deliver_to_session.assert_not_awaited()
        self.assertEqual(self.b._send_task_complete.await_args.args[:2],
                         ("t1", "finished while you were away"))



class OneTurnAtATime(unittest.TestCase):
    """A second dispatch into a session mid-turn waits for that turn (company-lab.md G15).

    The turn watch is per session: a dispatch delivered mid-turn used to replace the running
    turn's watch, and the first dispatch then waited with nothing listening for its reply."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)
        owner = mock.patch.object(bridge, "classify_sender", return_value=OWNER)
        owner.start()
        self.addCleanup(owner.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def test_each_dispatch_is_delivered_after_the_turn_before_it_and_gets_its_own_reply(self):
        rec = SimpleNamespace(state="ready", work_item_key="key", session_id="sid", tmux_name="t",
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

        async def await_turn(fut, rec, work_dir, task_id):
            return await fut, None, "replied"

        b._deliver_to_session = deliver
        b._await_turn = await_turn

        async def go():
            first = asyncio.ensure_future(b._execute_via_session("t1", "key", "title", "one", kind="task"))
            second = asyncio.ensure_future(b._execute_via_session("t2", "key", "title", "two", kind="task"))
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(delivered, ["t1"])  # the second waits for the first turn
            self.assertEqual(b._session_awaiting["sid"]["event_id"], "t1")  # the first keeps its watch
            b._pending_session_tasks["t1"].set_result("reply one")
            await first
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(delivered, ["t1", "t2"])
            self.assertEqual(b._session_awaiting["sid"]["event_id"], "t2")
            b._pending_session_tasks["t2"].set_result("reply two")
            await second

        run(go())
        replies = [(c.args[0], c.args[1]) for c in b._send_task_complete.await_args_list]
        self.assertEqual(replies, [("t1", "reply one"), ("t2", "reply two")])
        self.assertEqual(b._session_awaiting, {})

    def test_a_turn_whose_stop_hook_never_fired_releases_the_next_dispatch(self):
        """The first turn ends but no Stop hook comes: at the checks its reply is read from the
        transcript, and the dispatch queued behind it then runs (company-lab.md G13, G15)."""
        rec = SimpleNamespace(state="ready", work_item_key="key", session_id="sid", tmux_name="t",
                              fresh_launch=False, chat_id="", title="", cwd="")
        b = self.b
        b.API_ERROR_POLL_S = 0.01
        b._session_mgr = mock.Mock(get=mock.Mock(return_value=rec),
                                   ensure_session=mock.AsyncMock(return_value=rec),
                                   session_cwd=mock.Mock(return_value=self._tmp.name),
                                   _tmux_alive=mock.AsyncMock(return_value=True))
        b._channel_hub = mock.Mock(is_connected=mock.Mock(return_value=True))
        b._shipper = None
        b._pending_session_tasks = {}
        b._session_awaiting = {}
        b._turn_usage = mock.Mock(return_value=None)
        b._turn_files = mock.Mock(return_value=[])
        b._turn_api_error = mock.Mock(return_value=None)
        b._turn_reply = mock.Mock(side_effect=lambda cwd, sid, task: ("reply one", True) if task == "t1"
                                  else (None, False))
        b._transcript_size = mock.Mock(return_value=4096)
        delivered = []

        async def deliver(channel_key, session_id, cwd, content, meta):
            delivered.append(meta["event_id"])
            return True

        b._deliver_to_session = deliver

        async def go():
            first = asyncio.ensure_future(b._execute_via_session("t1", "key", "title", "one", kind="task"))
            second = asyncio.ensure_future(b._execute_via_session("t2", "key", "title", "two", kind="task"))
            await asyncio.wait_for(first, 5)  # no Stop hook ever sets t1's future
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(delivered, ["t1", "t2"])
            b._pending_session_tasks["t2"].set_result("reply two")  # t2's hook does fire
            await asyncio.wait_for(second, 5)

        with mock.patch.object(bridge, "TURN_CHECK_S", 0.02):
            run(go())
        replies = [(c.args[0], c.args[1]) for c in b._send_task_complete.await_args_list]
        self.assertEqual(replies, [("t1", "reply one"), ("t2", "reply two")])
        self.assertFalse(b._session_turn_locks["sid"].locked())


if __name__ == "__main__":
    unittest.main()
