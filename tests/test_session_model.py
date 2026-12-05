"""Each agent runs on its own model and effort (Society AI company-lab G16).

The agent's model and effort are settings on Society AI, sent with each
dispatch (session_model, session_effort); this machine can set its own
(CLAUDE_MODEL / CLAUDE_EFFORT in the agent's .env), which wins. They reach the
session as claude flags: a tmux session starts with the tmux server's
environment, so an env var of the bridge never reliably did.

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

from core import policy  # noqa: E402
from agents.claude_code.runner.session_manager import (  # noqa: E402
    PersonaPolicy,
    SessionManager,
    SessionRecord,
    session_effort,
    session_model,
)


def flags(pol, rec):
    return SessionManager._session_flags(None, rec, pol, False)


def rec(**kw):
    return SessionRecord(work_item_key="k", persona=kw.pop("persona", "a"), session_id="sid",
                         tmux_name="t", title="T", background=True, **kw)


def value(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else None


class Flags(unittest.TestCase):
    def test_two_agents_on_one_machine_run_on_different_models(self):
        a = flags(PersonaPolicy(name="a", work_dir="/w"), rec(model="opus", effort="high"))
        b = flags(PersonaPolicy(name="b", work_dir="/w"), rec(persona="b", model="haiku"))
        self.assertEqual((value(a, "--model"), value(a, "--effort")), ("opus", "high"))
        self.assertEqual((value(b, "--model"), value(b, "--effort")), ("haiku", None))

    def test_this_machine_beats_the_agent_setting(self):
        cmd = flags(PersonaPolicy(name="a", work_dir="/w", model="sonnet", effort="low"),
                    rec(model="opus", effort="max"))
        self.assertEqual((value(cmd, "--model"), value(cmd, "--effort")), ("sonnet", "low"))

    def test_nothing_set_leaves_claude_codes_default(self):
        cmd = flags(PersonaPolicy(name="a", work_dir="/w"), rec())
        self.assertNotIn("--model", cmd)
        self.assertNotIn("--effort", cmd)


class Values(unittest.TestCase):
    def test_model_names(self):
        for ok in ("opus", "fable", "claude-opus-5-5", "opus[1m]", "claude-sonnet-5-5-20261101"):
            self.assertEqual(session_model(ok), ok)
        for bad in ("opus; rm -rf /", "a b", "--dangerously-skip-permissions", "gpt-4o", 42, None, "claude-" + "x" * 200):
            self.assertEqual(session_model(bad), "")

    def test_effort_levels(self):
        self.assertEqual(session_effort("High"), "high")
        self.assertEqual(session_effort("xhigh"), "xhigh")
        self.assertEqual(session_effort("extreme"), "")
        self.assertEqual(session_effort(None), "")

    def test_the_agents_env_sets_this_machines_choice(self):
        pol = PersonaPolicy(name="a", work_dir="/w")
        with mock.patch.dict(os.environ, {"CLAUDE_MODEL": "sonnet", "CLAUDE_EFFORT": "bogus"}):
            policy.apply_local_env(pol, "a")
        self.assertEqual((pol.model, pol.effort), ("sonnet", ""))


class Launch(unittest.TestCase):
    """The dispatch's setting is what a launch runs with."""

    def test_a_launch_takes_the_agents_setting(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = SessionManager(f"{d}/channels.sock")
            mgr.set_policy(PersonaPolicy(name="a", work_dir=d))
            mgr._enforce_concurrency = mock.AsyncMock()
            seen = {}

            async def launch(r, pol, *, resume):
                seen["cmd"] = mgr._session_flags(r, pol, resume)
                r.state = "ready"

            mgr._launch = launch
            asyncio.run(mgr.ensure_session("k", "a", model="opus", effort="bad-level"))
        self.assertEqual(value(seen["cmd"], "--model"), "opus")
        self.assertNotIn("--effort", seen["cmd"])


if __name__ == "__main__":
    unittest.main()
