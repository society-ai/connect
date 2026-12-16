"""The "still working" heartbeat (Lior, 2026-12-16).

A long coding turn started from a chat message (Jenkins implementing a task) read "Jenkins read
your message but hasn't answered yet" after 10 minutes, as if it had stalled, while it was
working. While a turn that took the owner's chat message still runs, the bridge now reports
`working` every HEARTBEAT_S, and the chat shows "still working" while the beats keep coming.

Run: ./venv/bin/python -m unittest discover tests
"""

import asyncio
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("SESSION_MODE", "false")

from core import bridge  # noqa: E402


class WorkingHeartbeat(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = self._tmp.name
        ctx = bridge.AgentContext(
            name="jenkins", token="sai_x", work_dir=d, extra_dirs=[], company_id="",
            api_url="https://api.x", socket=f"{d}/b.sock", state_dir=d,
        )
        self.b = bridge.Bridge(ctx)
        self.b.HEARTBEAT_S = 0.02
        self.b._report_delivery = mock.AsyncMock()

    def tearDown(self):
        self._tmp.cleanup()

    def beats(self):
        return [c.args for c in self.b._report_delivery.await_args_list]

    def test_beats_while_the_turn_runs_and_stops_after(self):
        async def scenario():
            async with self.b._working_heartbeat("chat-9"):
                await asyncio.sleep(0.11)
            during = len(self.beats())
            await asyncio.sleep(0.08)
            return during

        during = asyncio.run(scenario())
        self.assertGreaterEqual(during, 3)
        self.assertEqual(len(self.beats()), during)  # nothing once the turn ended
        self.assertEqual(set(self.beats()), {("chat-9", "working")})

    def test_no_beat_before_the_first_interval(self):
        self.b.HEARTBEAT_S = 60.0

        async def scenario():
            async with self.b._working_heartbeat("chat-9"):
                await asyncio.sleep(0.03)

        asyncio.run(scenario())
        self.assertEqual(self.beats(), [])

    def test_skips_beats_while_the_session_is_not_working(self):
        working = {"now": False}

        async def scenario():
            async with self.b._working_heartbeat("chat-9", lambda: working["now"]):
                await asyncio.sleep(0.07)
                self.assertEqual(self.beats(), [])
                working["now"] = True
                await asyncio.sleep(0.07)

        asyncio.run(scenario())
        self.assertTrue(self.beats())

    def test_nothing_without_a_chat(self):
        async def scenario():
            async with self.b._working_heartbeat(None):
                await asyncio.sleep(0.07)

        asyncio.run(scenario())
        self.assertEqual(self.beats(), [])

    def test_an_error_in_the_turn_still_stops_the_beats(self):
        async def scenario():
            with self.assertRaises(RuntimeError):
                async with self.b._working_heartbeat("chat-9"):
                    await asyncio.sleep(0.05)
                    raise RuntimeError("turn failed")
            count = len(self.beats())
            await asyncio.sleep(0.06)
            self.assertEqual(len(self.beats()), count)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
