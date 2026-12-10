"""The versions a session saw (Society AI SAI-53).

A dispatch names the company role and skill versions in effect (frame.versions).
The role and its skills list are standing blocks: a warm session saw them only
at launch. So the bridge reports, with the reply, the versions in effect and
whether the session was sent its standing blocks this turn (``standing_sent``),
and Society AI records both on the turn.

Run: ./venv/bin/python -m unittest tests.test_dispatch_versions
"""

import asyncio
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core.contacts import OWNER  # noqa: E402
from tests.test_task_sessions import _bridge  # noqa: E402

VERSIONS = {"role": {"id": "r1", "version": 3}, "skills": [{"slug": "release", "version": 4, "source": "role"}]}


class Versions(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)
        self.b.send_rpc = mock.AsyncMock()
        self.b._shipper = None  # no transcript mirroring here
        self.b._session_mgr.get = mock.Mock(return_value=None)

    def tearDown(self):
        self._tmp.cleanup()

    def dispatch(self, *, fresh: bool):
        # The session does not come up, so the dispatch answers right after it composed the prompt.
        rec = SimpleNamespace(fresh_launch=fresh, state="failed", failure="no", session_id="sess-1",
                              chat_id="", work_item_key="k", title="x")
        self.b._session_mgr.ensure_session = mock.AsyncMock(return_value=rec)
        asyncio.run(self.b._execute_via_session(
            "t1", "k", "title", "Do the work", kind="chat", sender=OWNER,
            standing_text="## Your role: Release manager", versions=VERSIONS,
        ))
        return self.b.send_rpc.await_args.args[1]

    def test_a_launch_says_the_standing_blocks_were_sent(self):
        params = self.dispatch(fresh=True)
        self.assertEqual(params["context"], {"versions": VERSIONS, "standing_sent": True,
                                             "claude_session_id": "sess-1"})

    def test_a_warm_session_says_they_were_not(self):
        self.assertFalse(self.dispatch(fresh=False)["context"]["standing_sent"])

    def test_no_versions_no_context(self):
        rec = SimpleNamespace(fresh_launch=True, state="failed", failure="no", session_id="s", chat_id="",
                              work_item_key="k", title="x")
        self.b._session_mgr.ensure_session = mock.AsyncMock(return_value=rec)
        asyncio.run(self.b._execute_via_session("t2", "k", "title", "x", kind="chat", sender=OWNER))
        self.assertNotIn("context", self.b.send_rpc.await_args.args[1])
        self.assertEqual(self.b._turn_context, {})


if __name__ == "__main__":
    unittest.main()
