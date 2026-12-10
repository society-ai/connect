"""Where an owner's task dispatch goes: the task's working session (Society AI SAI-47).

Society AI records, per task and agent, the Claude Code session the agent
works on the task in, and names it on every dispatch for the task the owner
sends (``metadata.working_session``). This module decides what the bridge
does with it; the bridge (core/bridge.py) carries it out.

- The bridge's own session for the task: resume it, as before.
- Another session of this bridge (a chat or a session started for something
  else that claimed the task): the dispatch goes there.
- A session the owner started in Claude Code on this machine, closed: one
  turn in it, `claude -p --resume <id>` in its own folder. The folder is read
  from its transcript (each entry carries "cwd"), found by its id under
  ~/.claude/projects; no paths are sent to or stored by Society AI.
- That session open in Claude Code: the dispatch waits until it closes
  ("waiting: your session is open elsewhere"). After 15 minutes the owner gets
  one inbox item offering a new session instead.
- On another machine, or its transcript is gone: a new session here, which
  replaces it as the working one.
- No working session, and the bridge's own session for the task was linked
  before: the owner unlinked it, so a new session starts.

The bridge reports the session a dispatch went into after delivery, with how
far it was told of the task's history (``delivered_through``). A held,
failed or dropped dispatch reports nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
from dataclasses import dataclass
from typing import Optional

PROJECTS_DIR = pathlib.Path(os.path.expanduser("~")) / ".claude" / "projects"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# How long a dispatch waits for the owner's open session before the owner is asked.
HOLD_ASK_S = 15 * 60
HOLD_POLL_S = 15.0
# How much of a transcript is read for its folder: the first entries name it.
_CWD_SCAN_LINES = 200

# Plans
OWN = "own"            # this bridge's session for the task (resumed or started)
FRESH = "fresh"        # a new session for the task, under its own key
ALIAS = "alias"        # another session of this bridge
ADOPT = "adopt"        # the owner's own Claude Code session, closed
HOLD = "hold"          # the owner's own Claude Code session, open
REPLACE = "replace"    # a new (or this bridge's own) session replaces it


@dataclass(frozen=True)
class WorkingSession:
    session_id: str
    machine_id: Optional[str]
    seen_through: Optional[str] = None


def parse(value) -> Optional[WorkingSession]:
    """The dispatch's working session, checked; None when absent or malformed."""
    if not isinstance(value, dict):
        return None
    sid = str(value.get("session_id") or "").strip()
    if not SESSION_ID_RE.match(sid) or (value.get("runtime") or "claude_code") != "claude_code":
        return None
    machine = value.get("machine_id")
    seen = value.get("seen_through")
    return WorkingSession(sid, str(machine) if machine else None, str(seen) if seen else None)


def machine_tag() -> str:
    """This machine, as Society AI knows it: a hash of the random machine id kept here."""
    from core.install_identity import _machine_id

    return hashlib.sha256(f"society-ai-machine:{_machine_id()}".encode()).hexdigest()[:32]


def find_transcript(session_id: str) -> Optional[pathlib.Path]:
    """The session's transcript, by its id under ~/.claude/projects/*/<id>.jsonl."""
    if not SESSION_ID_RE.match(session_id or "") or session_id in (".", ".."):
        return None
    try:
        for path in PROJECTS_DIR.glob(f"*/{session_id}.jsonl"):
            if path.is_file():
                return path
    except OSError:
        pass
    return None


def transcript_cwd(path: pathlib.Path) -> Optional[str]:
    """The folder the session runs in, from its transcript's entries."""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= _CWD_SCAN_LINES:
                    break
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                cwd = entry.get("cwd") if isinstance(entry, dict) else None
                if isinstance(cwd, str) and cwd.startswith("/") and os.path.isdir(cwd):
                    return cwd
    except OSError:
        pass
    return None


def plan(ws: Optional[WorkingSession], *, own_session_id: Optional[str], own_linked: bool,
         ours_key: Optional[str], this_machine: str, open_elsewhere: bool,
         transcript_found: bool, owner_chose_new: bool = False) -> str:
    """What to do with an owner's task dispatch.

    ``own_session_id``: this bridge's session for the task (its work item key), if any;
    ``own_linked``: whether that one was reported as the working session before;
    ``ours_key``: the work item key of this bridge's session that IS the working session, if any;
    ``open_elsewhere``: the working session is running in Claude Code (not under this bridge);
    ``transcript_found``: its transcript is on this machine.
    """
    if owner_chose_new:
        return FRESH
    if ws is None:
        # Unlinked by the owner: the next dispatch starts a new session.
        return FRESH if own_session_id and own_linked else OWN
    if own_session_id and ws.session_id == own_session_id:
        return OWN
    if ours_key:
        return ALIAS
    if ws.machine_id and ws.machine_id != this_machine:
        return REPLACE
    if not transcript_found:
        return REPLACE
    return HOLD if open_elsewhere else ADOPT
