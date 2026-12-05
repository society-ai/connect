"""Tokens per turn (Society AI company-lab G12): one turn's usage per model from the transcript,
each message once, subagents included, nothing from the turns around it."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agents.claude_code.runner import transcript_shipper
from agents.claude_code.runner.turn_usage import turn_usage

SESSION = "11111111-2222-3333-4444-555555555555"


def _event(event_id, ts):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": f'<channel source="society-ai" event_id="{event_id}">do it</channel>'}}


def _said(msg_id, model, ts, usage, sidechain=False):
    return {"type": "assistant", "timestamp": ts, "isSidechain": sidechain,
            "message": {"id": msg_id, "model": model, "role": "assistant",
                        "content": [{"type": "text", "text": "ok"}], "usage": usage}}


def _usage(inp, out, write=0, write_1h=0, read=0):
    return {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": write,
            "cache_read_input_tokens": read,
            "cache_creation": {"ephemeral_1h_input_tokens": write_1h, "ephemeral_5m_input_tokens": write - write_1h}}


class TurnUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(transcript_shipper, "_PROJECTS_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def transcript(self, records, subagents=None):
        cwd = self.tmp / "work"
        cwd.mkdir(exist_ok=True)
        path = transcript_shipper.transcript_path(str(cwd), SESSION)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        for name, sub in (subagents or {}).items():
            folder = path.parent / SESSION / "subagents"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text("\n".join(json.dumps(r) for r in sub) + "\n")
        return str(cwd)

    def test_counts_each_message_once_per_model_within_the_turn(self):
        cwd = self.transcript([
            _event("t0", "2026-12-05T10:00:00Z"),
            _said("m0", "claude-opus-5-5", "2026-12-05T10:00:05Z", _usage(9, 9)),        # an earlier turn
            _event("t1", "2026-12-05T11:00:00Z"),
            _said("m1", "claude-opus-5-5", "2026-12-05T11:00:05Z", _usage(10, 100, write=1000, write_1h=800, read=5000)),
            _said("m1", "claude-opus-5-5", "2026-12-05T11:00:06Z", _usage(10, 100, write=1000, write_1h=800, read=5000)),
            _said("m2", "claude-opus-5-5", "2026-12-05T11:00:07Z", _usage(5, 50, read=6000)),
            _said("s1", "claude-haiku-5-5", "2026-12-05T11:00:08Z", _usage(1, 2), sidechain=True),
            _said("x", "<synthetic>", "2026-12-05T11:00:09Z", _usage(0, 0)),
            _event("t2", "2026-12-05T12:00:00Z"),
            _said("m3", "claude-opus-5-5", "2026-12-05T12:00:05Z", _usage(7, 7)),       # the next turn
        ])
        assert turn_usage(cwd, SESSION, "t1") == {
            "claude-opus-5-5": {"input": 15, "output": 150, "cache_write_5m": 200, "cache_write_1h": 800,
                                "cache_read": 11000},
            "claude-haiku-5-5": {"input": 1, "output": 2, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0},
        }


    def test_subagent_files_count_by_time_within_the_turn(self):
        cwd = self.transcript(
            [
                _event("t1", "2026-12-05T11:00:00Z"),
                _said("m1", "claude-opus-5-5", "2026-12-05T11:00:05Z", _usage(1, 1)),
                _event("t2", "2026-12-05T12:00:00Z"),
            ],
            subagents={"agent-a.jsonl": [
                _said("a1", "claude-sonnet-5-5", "2026-12-05T11:30:00Z", _usage(100, 10), sidechain=True),
                _said("a2", "claude-sonnet-5-5", "2026-12-05T12:30:00Z", _usage(999, 999), sidechain=True),
            ]},
        )
        usage = turn_usage(cwd, SESSION, "t1")
        assert usage["claude-sonnet-5-5"]["input"] == 100 and usage["claude-sonnet-5-5"]["output"] == 10


    def test_an_event_not_in_the_transcript_reports_nothing(self):
        cwd = self.transcript([_event("t1", "2026-12-05T11:00:00Z")])
        assert turn_usage(cwd, SESSION, "other") == {}
        assert turn_usage(cwd, "no-such-session", "t1") == {}


    def test_task_complete_carries_the_turn_usage_with_its_task_and_session(self):
        from core.bridge import Bridge

        cwd = self.transcript([
            _event("t1", "2026-12-05T11:00:00Z"),
            _said("m1", "claude-opus-5-5", "2026-12-05T11:00:05Z", _usage(10, 100)),
        ])
        block = Bridge._turn_usage(cwd, SESSION, "t1", "task-uuid", "chat-uuid")
        assert block["models"]["claude-opus-5-5"]["output"] == 100
        assert block["claude_session_id"] == SESSION
        assert block["agent_task_id"] == "task-uuid" and block["chat_id"] == "chat-uuid"
        assert Bridge._turn_usage(cwd, SESSION, "missing", None, None) is None
