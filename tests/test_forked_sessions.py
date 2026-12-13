"""A session Claude Code copies into a new id continues its chat.

Editing or rewinding a message in Claude Code starts a new session with the
conversation so far (its transcript's `derived-from` record names the parent).
It is the same conversation, so:

- forked_from() reads the parent from the record: a fork, resume or compact
  continues; a launch or /clear is a new conversation.
- The Tracker runner registers it with `forked_from`; when the platform gives it
  the parent's chat, the parent's state lets go of that chat, so replies from the
  chat page reach the copy, and the parent is not tracked again. A server from
  before `forked_from` (400) registers it as a session of its own.
- The agent's bridge records the copy without the history it copied (already in
  the chat), and stops recording the parent.
"""

import asyncio
import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.claude_code.runner import direct_reply as dr  # noqa: E402
from agents.claude_code.runner import session_tracker as st  # noqa: E402
from agents.claude_code.runner import transcript_shipper as ts  # noqa: E402


def derived(sid, *steps):
    return {"type": "derived-from", "v": 1, "sessionId": sid,
            "sessions": [{"type": "claude_code_session", "id": i, "via": v} for i, v in steps]}


def user(text, uid):
    return {"type": "user", "uuid": uid, "timestamp": "2026-12-13T09:40:00Z", "message": {"content": text}}


def agent(text, uid):
    return {"type": "assistant", "uuid": uid, "timestamp": "2026-12-13T09:41:00Z",
            "message": {"content": [{"type": "text", "text": text}]}}


def write(path: pathlib.Path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


PARENT = [user("Explore a city for agents", "u1"), agent("Here is the idea", "a1"),
          user("Plan the architecture", "u2"), agent("Starting", "a2")]
# The copy: header records, the parent's history up to the edited message, then its own.
FORK = [{"type": "custom-title", "customTitle": "City"}, derived("fork", ("parent", "fork")),
        user("Explore a city for agents", "u1"), agent("Here is the idea", "a1"),
        user("Plan the architecture, and how it connects", "u3"), agent("The plan", "a3")]


class ForkedFrom(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.tmp.name) / "fork.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def parent_of(self, records):
        write(self.path, records)
        return st.forked_from(self.path)

    def test_a_copy_names_its_parent(self):
        self.assertEqual(self.parent_of(FORK), "parent")
        for via in ("resume", "compact"):
            self.assertEqual(self.parent_of([derived("s", ("p", via))]), "p")
        # The lineage lists ancestors oldest first: the last step made this session.
        self.assertEqual(self.parent_of([derived("s", ("a", "resume"), ("a", "compact"), ("b", "fork"))]), "b")

    def test_a_new_conversation_has_none(self):
        self.assertIsNone(self.parent_of([derived("s", (None, "launch"))]))
        self.assertIsNone(self.parent_of([derived("s", ("p", "clear"))]))
        self.assertIsNone(self.parent_of([derived("s", ("p", "subprocess"))]))
        self.assertIsNone(self.parent_of([derived("s", ("s", "compact"))]))  # compacted in place
        self.assertIsNone(self.parent_of([user("hello", "u1")]))
        self.assertIsNone(st.forked_from(pathlib.Path(self.tmp.name) / "missing.jsonl"))
        self.assertIsNone(st.forked_from(None))

    def test_only_the_records_a_new_session_starts_with_are_read(self):
        late = [user(f"turn {i}", f"u{i}") for i in range(st._DERIVED_SCAN_LINES)] + [derived("s", ("p", "fork"))]
        self.assertIsNone(self.parent_of(late))


class Registering(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.patches = [
            mock.patch.object(st, "BASE_DIR", base / "tracker"),
            mock.patch.object(st, "CLAUDE_SESSIONS_DIR", base / "claude-sessions"),
            mock.patch.object(st, "SOCIETY_CACHE", base / "cache"),
        ]
        for p in self.patches:
            p.start()
        (base / "tracker").mkdir()
        (base / "claude-sessions").mkdir()
        (base / "cache").mkdir()
        self.transcript = base / "fork.jsonl"
        write(self.transcript, FORK)
        self.runner = st.SessionTrackerRunner("jenkins", "sai_persona", "https://api.test", default_agent="jenkins")
        self.runner._lock_fd = 99
        self.runner._state["sessions"]["parent"] = {
            "tracker_id": "t1", "agent": "jenkins", "chat_id": "c1", "chat_url": "https://app/chat/c1",
            "origin": "direct", "mirrored": True, "cwd": "/w", "cursor": 10, "tasks": {},
        }
        self.calls, self.responses = [], []

        async def fake_call(agent_name, method, path, body=None):
            self.calls.append((method, path, dict(body or {})))
            return self.responses.pop(0)

        self.runner._call = fake_call

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def start(self):
        with mock.patch.object(self.runner, "_agent_token", return_value="sai_persona"):
            return asyncio.run(self.runner.session_start({
                "session_id": "fork", "cwd": "/w", "prompt": "Plan the architecture, and how it connects",
                "transcript_path": str(self.transcript),
            }))

    def test_a_copy_continues_the_parents_chat(self):
        tracker = {"id": "t1", "origin": "direct", "chatId": "c1"}
        self.responses = [(200, {"tracker": tracker, "chat_url": "https://app/chat/c1"})]
        answer = self.start()
        self.assertEqual(self.calls[0][2]["forked_from"], "parent")
        self.assertEqual(answer["chat_url"], "https://app/chat/c1")

        saved = json.loads((st.BASE_DIR / "state.json").read_text())["sessions"]
        self.assertEqual(saved["fork"]["chat_id"], "c1")
        self.assertEqual(saved["fork"]["forked_from"], "parent")
        self.assertNotIn("chat_id", saved["parent"])
        self.assertNotIn("tracker_id", saved["parent"])
        self.assertEqual((saved["parent"]["mirrored"], saved["parent"]["reason"]), (False, "forked"))
        self.assertEqual(saved["parent"]["forked_to"], "fork")

        # A reply on the chat page goes to the copy, the session Claude Code is running.
        with mock.patch.object(dr.st, "BASE_DIR", st.BASE_DIR):
            self.assertEqual(dr.direct_session_for_chat("c1").session_id, "fork")

        # The parent is not tracked again.
        asyncio.run(self.runner._process("parent", {"event": "stop", "cwd": "/w", "transcript_path": None}))
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.runner._live_target("parent"))

    def test_a_copy_given_a_chat_of_its_own_leaves_the_parent_alone(self):
        tracker = {"id": "t2", "origin": "direct", "chatId": "c2"}
        self.responses = [(201, {"tracker": tracker, "chat_url": "https://app/chat/c2"})]
        self.start()
        sessions = self.runner._state["sessions"]
        self.assertNotIn("forked_from", sessions["fork"])
        self.assertEqual(sessions["parent"]["chat_id"], "c1")
        self.assertTrue(sessions["parent"]["mirrored"])

    def test_a_server_from_before_forked_from_registers_it_on_its_own(self):
        tracker = {"id": "t2", "origin": "direct", "chatId": "c2"}
        self.responses = [(400, {"detail": "Unrecognized key"}), (201, {"tracker": tracker, "chat_url": "u"})]
        answer = self.start()
        self.assertEqual(answer["mirrored"], True)
        self.assertIn("forked_from", self.calls[0][2])
        self.assertNotIn("forked_from", self.calls[1][2])
        self.assertEqual(self.runner._state["sessions"]["parent"]["chat_id"], "c1")


class Recording(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        write(self.dir / "parent.jsonl", PARENT)
        write(self.dir / "fork.jsonl", FORK)
        self.path = mock.patch.object(ts, "transcript_path", side_effect=lambda cwd, sid: self.dir / f"{sid}.jsonl")
        self.path.start()
        self.posted = []
        self.status = 200

        def handler(request):
            self.posted.append(json.loads(request.content))
            return httpx.Response(self.status, json={"chatId": "c1"})

        self.shipper = ts.TranscriptShipper("https://api.x", "sai_x", str(self.dir))
        self.shipper._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def tearDown(self):
        self.path.stop()
        self.tmp.cleanup()

    def shipped_texts(self):
        return [e["content"]["text"] for b in self.posted for e in b.get("entries", [])]

    def test_the_copied_history_is_not_shipped_again(self):
        self.shipper.register("fork", cwd=str(self.dir), work_item_kind="direct", copied_from="parent")
        self.assertTrue(asyncio.run(self.shipper.ship("fork")))
        self.assertEqual(self.shipped_texts(), ["Plan the architecture, and how it connects", "The plan"])
        self.assertEqual([e["seq"] for e in self.posted[0]["entries"]], [0, 1])
        # Past the copy, the parent's transcript is no longer needed.
        self.assertNotIn("copied_from", self.shipper._state["fork"])

        # Later turns ship as usual.
        with (self.dir / "fork.jsonl").open("a") as f:
            f.write(json.dumps(user("And the renderer?", "u4")) + "\n")
        asyncio.run(self.shipper.ship("fork"))
        self.assertEqual(self.shipped_texts()[-1], "And the renderer?")

    def test_a_failed_ship_still_skips_the_copy_next_time(self):
        self.shipper.register("fork", cwd=str(self.dir), work_item_kind="direct", copied_from="parent")
        self.status = 500
        self.assertFalse(asyncio.run(self.shipper.ship("fork")))
        self.assertEqual(self.shipper._state["fork"]["copied_from"], "parent")
        self.status = 200
        self.posted.clear()
        self.assertTrue(asyncio.run(self.shipper.ship("fork")))
        self.assertEqual(self.shipped_texts(), ["Plan the architecture, and how it connects", "The plan"])

    def test_a_copy_with_a_chat_of_its_own_ships_whole(self):
        self.shipper.register("fork", cwd=str(self.dir), work_item_kind="direct")
        asyncio.run(self.shipper.ship("fork"))
        self.assertEqual(len(self.shipped_texts()), 4)

    def test_copied_from_counts_only_for_a_new_registration(self):
        self.shipper.register("fork", cwd=str(self.dir), work_item_kind="direct")
        self.shipper.register("fork", cwd=str(self.dir), work_item_kind="direct", copied_from="parent")
        self.assertNotIn("copied_from", self.shipper._state["fork"])


class Adopting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self.tmp.name)
        self.patch = mock.patch.object(st, "BASE_DIR", self.base)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_the_bridge_records_the_copy_and_lets_the_parent_go(self):
        from core.bridge import Bridge
        shipper = ts.TranscriptShipper("https://api.x", "sai_x", str(self.base / "jenkins"))
        shipper.register("parent", cwd="/w", work_item_kind="direct", chat_id="c1")
        (self.base / "state.json").write_text(json.dumps({"sessions": {
            "parent": {"mirrored": False, "reason": "forked", "forked_to": "fork", "agent": "jenkins"},
            "fork": {"mirrored": True, "agent": "jenkins", "chat_id": "c1", "forked_from": "parent"},
        }}))
        fake = types.SimpleNamespace(_shipper=shipper, ctx=types.SimpleNamespace(name="jenkins"))
        Bridge._adopt_direct_session(fake, "fork", {"cwd": "/w"})
        self.assertTrue(shipper.is_registered("fork"))
        self.assertEqual(shipper._state["fork"]["copied_from"], "parent")
        self.assertFalse(shipper.is_registered("parent"))

    def test_a_turn_in_the_parent_after_the_copy_is_not_recorded(self):
        from core.bridge import Bridge
        shipper = ts.TranscriptShipper("https://api.x", "sai_x", str(self.base / "jenkins"))
        shipper.register("parent", cwd="/w", work_item_kind="direct", chat_id="c1")
        (self.base / "state.json").write_text(json.dumps({"sessions": {
            "parent": {"mirrored": False, "reason": "forked", "forked_to": "fork", "agent": "jenkins"},
        }}))
        fake = types.SimpleNamespace(_shipper=shipper, ctx=types.SimpleNamespace(name="jenkins"))
        Bridge._adopt_direct_session(fake, "parent", {"cwd": "/w"})
        self.assertFalse(shipper.is_registered("parent"))


if __name__ == "__main__":
    unittest.main()
