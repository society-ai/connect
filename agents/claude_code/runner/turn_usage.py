"""Tokens one turn of a session used, per model, read from its local transcript.

Claude Code writes every assistant message to the session transcript with the
model and its ``usage``. A message with several content blocks is written as
several entries that repeat the same ``message.id`` and usage, so each message
counts once. A turn is the window _turn_reply reads: the entries after our
channel event, up to the next one. Subagents count too: their entries are
sidechain lines in the transcript (older Claude Code) or their own files in
``<session_id>/subagents/`` (newer), taken by timestamp within the turn.

Only token counts leave the machine (model names and numbers): what the turn
said or did stays local. Society AI estimates the cost from list prices.
"""

from __future__ import annotations

import json
import logging
import pathlib
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# The counts sent per model, from Claude Code's usage fields.
FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")


def _counts(usage: dict) -> dict[str, int]:
    def n(value) -> int:
        return value if isinstance(value, int) and value > 0 else 0

    creation = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    write_1h = n(creation.get("ephemeral_1h_input_tokens"))
    write_total = n(usage.get("cache_creation_input_tokens"))
    return {
        "input": n(usage.get("input_tokens")),
        "output": n(usage.get("output_tokens")),
        # Writes without the split (older Claude Code) count as 5-minute writes.
        "cache_write_5m": max(write_total - write_1h, 0),
        "cache_write_1h": write_1h,
        "cache_read": n(usage.get("cache_read_input_tokens")),
    }


def _when(record: dict) -> Optional[datetime]:
    ts = record.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_channel_event(record: dict) -> bool:
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return record.get("type") == "user" and isinstance(content, str) and "<channel source=" in content


class _Totals:
    def __init__(self) -> None:
        self.models: dict[str, dict[str, int]] = {}
        self._seen: set[str] = set()

    def add(self, record: dict) -> None:
        msg = record.get("message")
        if record.get("type") != "assistant" or not isinstance(msg, dict):
            return
        usage = msg.get("usage")
        model = msg.get("model")
        if not isinstance(usage, dict) or not isinstance(model, str) or model.startswith("<"):
            return  # Claude Code's own notes (model "<synthetic>") cost nothing
        key = str(msg.get("id") or record.get("uuid") or "")
        if key in self._seen:
            return
        self._seen.add(key)
        row = self.models.setdefault(model, dict.fromkeys(FIELDS, 0))
        for field, value in _counts(usage).items():
            row[field] += value


def _records(path: pathlib.Path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    record = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


def turn_usage(cwd: str, session_id: str, event_id: str) -> dict[str, dict[str, int]]:
    """{model: {input, output, cache_write_5m, cache_write_1h, cache_read}} for the turn that
    answered channel event ``event_id``; {} when the event is not in the transcript."""
    from agents.claude_code.runner.transcript_shipper import transcript_path

    path = transcript_path(cwd, session_id)
    needles = (f'event_id="{event_id}"', f'event_id=\\"{event_id}\\"')
    records = list(_records(path))
    start = max((i for i, r in enumerate(records) if _is_channel_event(r)
                 and any(n in json.dumps(r) for n in needles)), default=-1)
    if start < 0:
        return {}

    totals = _Totals()
    began = _when(records[start])
    ended: Optional[datetime] = None
    for record in records[start + 1:]:
        if _is_channel_event(record) and not record.get("isSidechain"):
            ended = _when(record)
            break
        totals.add(record)

    # Subagents of newer Claude Code write their own files: count what they wrote during the turn.
    if began is not None:
        until = ended or datetime.now(timezone.utc)
        for sub in sorted((path.parent / session_id / "subagents").glob("*.jsonl")):
            for record in _records(sub):
                when = _when(record)
                if when is not None and began <= when <= until:
                    totals.add(record)
    return totals.models
