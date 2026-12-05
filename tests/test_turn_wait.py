"""A session's turn is waited for until it ends (Society AI company-lab G13).

A long coding turn used to be cut off after 600s and reported to Society AI as
unfinished (or as its partial text) while the session went on working. Now the
bridge waits for the real reply, checking that the session is still running,
and stops only when the session has stopped, Claude Code reported an error, or
TURN_MAX_S passed.
"""

import asyncio
import os
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("SESSION_MODE", "false")

from core import bridge  # noqa: E402


def _bridge(alive=True, error=None, transcript=((None, False), None)):
    b = bridge.Bridge.__new__(bridge.Bridge)
    b.API_ERROR_POLL_S = 0.01
    b._session_mgr = mock.Mock(_tmux_alive=mock.AsyncMock(return_value=alive))
    b._turn_api_error = mock.Mock(return_value=error)
    reply, size = transcript
    b._turn_reply = mock.Mock(return_value=reply)
    b._transcript_size = mock.Mock(return_value=size)
    return b


REC = SimpleNamespace(session_id="sid", tmux_name="t")


async def _wait(b, reply_after=None, reply="done"):
    fut = asyncio.get_event_loop().create_future()
    if reply_after is not None:
        asyncio.get_event_loop().call_later(reply_after, fut.set_result, reply)
    return await b._await_turn(fut, REC, "/work", "task-1")


class TurnWait(unittest.TestCase):
    def test_a_turn_longer_than_the_check_interval_still_gets_its_reply(self):
        """Twenty check intervals (the old cut-off was one): the real reply comes back."""
        b = _bridge()
        with mock.patch.object(bridge, "TURN_CHECK_S", 0.02), mock.patch.object(bridge, "TURN_MAX_S", 60):
            text, reported, outcome = asyncio.run(_wait(b, reply_after=0.4, reply="the whole answer"))
        self.assertEqual((text, reported, outcome), ("the whole answer", None, "replied"))
        self.assertGreater(b._session_mgr._tmux_alive.await_count, 5)  # it kept checking, and kept waiting

    def test_a_session_that_stopped_ends_the_wait(self):
        b = _bridge(alive=False)
        with mock.patch.object(bridge, "TURN_CHECK_S", 0.02), mock.patch.object(bridge, "TURN_MAX_S", 60):
            self.assertEqual(asyncio.run(_wait(b)), (None, None, "ended"))

    def test_an_error_claude_code_reported_ends_the_wait(self):
        b = _bridge(error="rate limit")
        with mock.patch.object(bridge, "TURN_CHECK_S", 600), mock.patch.object(bridge, "TURN_MAX_S", 60):
            self.assertEqual(asyncio.run(_wait(b)), (None, "rate limit", "error"))

    def test_the_hard_limit_says_still_working(self):
        b = _bridge()
        with mock.patch.object(bridge, "TURN_CHECK_S", 600), mock.patch.object(bridge, "TURN_MAX_S", 0.1):
            self.assertEqual(asyncio.run(_wait(b)), (None, None, "still_working"))


class MissedStopHook(unittest.TestCase):
    """A turn that ended without its Stop hook firing is picked up from the transcript, so it
    does not hold the session (and every dispatch queued behind it) for TURN_MAX_S."""

    def test_a_final_turn_with_nothing_new_written_is_the_reply_at_the_next_check(self):
        b = _bridge(transcript=(("all done", True), 1234))
        with mock.patch.object(bridge, "TURN_CHECK_S", 0.02), mock.patch.object(bridge, "TURN_MAX_S", 60):
            self.assertEqual(asyncio.run(_wait(b)), ("all done", None, "replied"))
        self.assertEqual(b._session_mgr._tmux_alive.await_count, 2)  # final at two checks in a row

    def test_a_turn_still_writing_is_not_taken_as_ended(self):
        b = _bridge()
        sizes = iter(range(100, 10_000, 10))  # the transcript grows between every check
        b._turn_reply = mock.Mock(return_value=("partial", True))
        b._transcript_size = mock.Mock(side_effect=lambda *_: next(sizes))
        with mock.patch.object(bridge, "TURN_CHECK_S", 0.02), mock.patch.object(bridge, "TURN_MAX_S", 0.3):
            self.assertEqual(asyncio.run(_wait(b)), (None, None, "still_working"))

    def test_a_turn_that_is_not_final_keeps_being_waited_for(self):
        b = _bridge(transcript=(("calling a tool", False), 500))
        with mock.patch.object(bridge, "TURN_CHECK_S", 0.02), mock.patch.object(bridge, "TURN_MAX_S", 60):
            text = asyncio.run(_wait(b, reply_after=0.3, reply="the real reply"))
        self.assertEqual(text, ("the real reply", None, "replied"))


if __name__ == "__main__":
    unittest.main()
