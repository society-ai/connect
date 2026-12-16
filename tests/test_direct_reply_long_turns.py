"""A long turn sent from the app into a session started in Claude Code (2026-12-16).

The owner said "yes" to "commit and push?" from the chat page. The session was closed, so
the bridge resumed it (`claude -p --resume`) with the 10-minute dispatch timeout. The turn
pushed, then watched the deploy; at 10 minutes the bridge killed it mid-command, left the
command running on its own, and told the owner the session did not answer. Now:

- A turn in a closed session runs as long as it would in Claude Code, up to TURN_MAX_S.
- A turn that is stopped takes the commands it started with it (its process group).
- A running session's reply is waited for past the dispatch timeout while the session is
  still in the turn (Claude Code marks it busy), up to TURN_MAX_S.
- When the wait ends without a reply, the message says what happened.

Run: ./venv/bin/python -m unittest discover tests
"""

import asyncio
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import bridge  # noqa: E402
from agents.claude_code.runner import direct_reply as dr  # noqa: E402
from agents.claude_code.runner import session_tracker as st  # noqa: E402

SESSION = dr.DirectSession("408e74c1-657a-4250-9c59-acb7954270b3", "/repo", "chat-1")
REAL_SLEEP = asyncio.sleep


async def _fast_sleep(delay, *a, **kw):
    await REAL_SLEEP(0)


class StillWorking(unittest.TestCase):
    def test_busy_running_session(self):
        with mock.patch.object(st, "running_session", return_value={"pid": 1, "status": "busy"}):
            self.assertTrue(dr.still_working(SESSION.session_id))

    def test_idle_or_closed_session(self):
        with mock.patch.object(st, "running_session", return_value={"pid": 1, "status": "idle"}):
            self.assertFalse(dr.still_working(SESSION.session_id))
        with mock.patch.object(st, "running_session", return_value=None):
            self.assertFalse(dr.still_working(SESSION.session_id))


class StoppedTurnStopsItsCommands(unittest.TestCase):
    def test_timeout_kills_the_whole_process_group(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = pathlib.Path(d) / "child.pid"
            cmd = ["bash", "-c", f"sleep 30 & echo $! > {pidfile}; wait"]
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(dr._run(cmd, cwd=d, timeout=1.0))
            child = int(pidfile.read_text().strip())
            for _ in range(50):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(child, 9)
                self.fail("the turn's command outlived the stopped turn")

    def test_a_stopped_closed_turn_says_so(self):
        with mock.patch.object(st, "running_session", return_value=None), \
                mock.patch.object(dr, "_run", mock.AsyncMock(side_effect=asyncio.TimeoutError)):
            with self.assertRaises(dr.DirectReplyError) as e:
                asyncio.run(dr.ask_closed_session(SESSION, "yes", "auto", 1))
        self.assertEqual(str(e.exception), dr.TOO_LONG)


class ReplyIntoDirectSession(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = self._tmp.name
        ctx = bridge.AgentContext(
            name="jenkins", token="sai_x", work_dir=d, extra_dirs=[], company_id="",
            api_url="https://api.x", socket=f"{d}/b.sock", state_dir=d,
        )
        self.b = bridge.Bridge(ctx)
        self.b._shipper = None
        self.b._send_task_complete = mock.AsyncMock()
        self.transcript = pathlib.Path(d) / "s.jsonl"
        self.transcript.write_text("")
        self.patches = [
            mock.patch.object(dr, "transcript_of", return_value=self.transcript),
            mock.patch.object(dr, "permission_mode", return_value="auto"),
            mock.patch.object(dr, "relay", mock.AsyncMock(return_value="m-1")),
            mock.patch.object(dr, "find_delivered", return_value=0),
            mock.patch.object(bridge.asyncio, "sleep", _fast_sleep),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def completed(self):
        self.b._send_task_complete.assert_awaited_once()
        args, kwargs = self.b._send_task_complete.await_args
        return args[1], kwargs["exit_code"]

    def test_a_closed_session_turn_is_not_cut_at_the_dispatch_timeout(self):
        ask = mock.AsyncMock(return_value="Both are pushed to main. The deploy finished.")
        with mock.patch.object(st, "running_session", return_value=None), \
                mock.patch.object(dr, "ask_closed_session", ask):
            asyncio.run(self.b._reply_into_direct_session("t1", SESSION, "yes", None, 600, False))
        self.assertEqual(ask.await_args.args[3], dr.TURN_MAX_S)
        self.assertEqual(self.completed(), ("Both are pushed to main. The deploy finished.", 0))

    def run_live(self, status, stop_after=None, reply="Both are pushed to main.", timeout_s=0.01,
                 chat_id=None):
        """A running session; with ``stop_after``, its turn ends that many seconds in."""
        state = {"status": status, "stopped": False}

        def running(_sid):
            return {"pid": 1, "name": "Company Lab", "status": state["status"]}

        def reply_after(_t, _o):
            return reply if state["stopped"] else ""

        async def scenario():
            work = asyncio.ensure_future(
                self.b._reply_into_direct_session("t1", SESSION, "yes", chat_id, timeout_s, False))
            if stop_after is not None:
                await REAL_SLEEP(stop_after)
                state["stopped"], state["status"] = True, "idle"
                event = self.b._direct_turn_events.get(SESSION.session_id)
                if event is not None:
                    event.set()
            await asyncio.wait_for(work, 10)

        with mock.patch.object(st, "running_session", side_effect=running), \
                mock.patch.object(dr, "reply_after", side_effect=reply_after):
            asyncio.run(scenario())

    def test_a_busy_session_is_waited_for_past_the_dispatch_timeout(self):
        self.run_live("busy", stop_after=0.3)
        self.assertEqual(self.completed(), ("Both are pushed to main.", 0))

    def test_an_idle_session_past_the_timeout_ends_the_wait(self):
        self.run_live("idle", reply="")
        text, code = self.completed()
        self.assertEqual(code, 1)
        self.assertIn("ended its turn without a reply", text)

    def test_a_busy_session_tells_the_chat_it_is_still_working(self):
        # asyncio.sleep is instant here, so the heartbeat beats on every pass of the loop.
        self.b._report_delivery = mock.AsyncMock()
        self.b._stream_delivery = mock.AsyncMock()
        self.run_live("busy", stop_after=0.3, chat_id="chat-1")
        states = [c.args for c in self.b._report_delivery.await_args_list]
        self.assertIn(("chat-1", "received"), states)
        self.assertIn(("chat-1", "working"), states)
        self.assertEqual(self.completed(), ("Both are pushed to main.", 0))

    def test_a_closed_session_turn_tells_the_chat_it_is_still_working(self):
        self.b._report_delivery = mock.AsyncMock()
        self.b._stream_delivery = mock.AsyncMock()

        async def long_turn(*_a):
            await REAL_SLEEP(0.05)
            return "Done."

        with mock.patch.object(st, "running_session", return_value=None), \
                mock.patch.object(dr, "ask_closed_session", side_effect=long_turn):
            asyncio.run(self.b._reply_into_direct_session("t1", SESSION, "yes", "chat-1", 600, False))
        self.assertIn(("chat-1", "working"), [c.args for c in self.b._report_delivery.await_args_list])
        self.assertEqual(self.completed(), ("Done.", 0))

    def test_a_session_still_busy_at_the_cap_says_so(self):
        with mock.patch.object(dr, "TURN_MAX_S", 0.2):
            self.run_live("busy")
        self.assertEqual(self.completed(), (dr.STILL_WORKING, 1))


if __name__ == "__main__":
    unittest.main()
