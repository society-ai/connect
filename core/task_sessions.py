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
- No working session (Society AI read it and found none), and the bridge has
  a session for the task it reported before: the owner unlinked it, so a new
  session starts. When Society AI could not say (the key is missing: a failed
  read, or an older router), the bridge keeps the task's own session.
- Only the owner's sessions do the owner's task work: a contact's session never
  becomes the working one (its tools never name the session), and a working
  session that is a contact's is replaced, never resumed.
- The owner's closed session gets its turn only when its transcript sits in the
  project folder its own folder names (~/.claude/projects/<folder, dashed>);
  otherwise the turn would load another folder's hooks and .mcp.json, so a new
  session replaces it. The turn runs with this agent's own permission mode,
  as its bridge sessions do.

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
# When asking the owner failed, it is tried again this long after.
HOLD_ASK_RETRY_S = 30.0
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


def project_dir_name(cwd: str) -> str:
    """The folder under ~/.claude/projects Claude Code keeps a folder's sessions in."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def folder_matches(transcript: pathlib.Path, cwd: str) -> bool:
    """The transcript sits where Claude Code keeps sessions of ``cwd``: the folder it names is its own."""
    want, have = project_dir_name(cwd), transcript.parent.name
    if have == want:
        return True
    # Claude Code shortens a long folder's name (past 200 characters) and adds a hash.
    return len(want) > 200 and have.startswith(want[:200])


def plan(ws: Optional[WorkingSession], *, own_session_id: Optional[str], own_linked: Optional[bool],
         ours_key: Optional[str], this_machine: str, open_elsewhere: bool,
         transcript_found: bool, owner_chose_new: bool = False, known: bool = True,
         ours_owner: bool = True) -> str:
    """What to do with an owner's task dispatch.

    ``own_session_id``: this bridge's session for the task (its work item key), if any;
    ``own_linked``: what Society AI said when that one was reported (True: the working session,
    False: another one was), None when it was never reported;
    ``ours_key``: the work item key of this bridge's session that IS the working session, if any;
    ``ours_owner``: that session is the owner's (not a contact's);
    ``open_elsewhere``: the working session is running in Claude Code (not under this bridge);
    ``transcript_found``: its transcript is on this machine;
    ``known``: Society AI said whether the task has a working session (``ws`` None and known:
    it has none).
    """
    if owner_chose_new:
        return FRESH
    if ws is None:
        if not known:
            return OWN  # Society AI could not say: keep the task's own session
        # None: the owner unlinked it, or it was never linked. A session the bridge reported for
        # the task before is not resumed: a new one starts.
        return FRESH if own_session_id and own_linked is not None else OWN
    if own_session_id and ws.session_id == own_session_id:
        return OWN
    if ours_key:
        # A contact's session never does the owner's work: a new one replaces it.
        return ALIAS if ours_owner else REPLACE
    if ws.machine_id and ws.machine_id != this_machine:
        return REPLACE
    if not transcript_found:
        return REPLACE
    return HOLD if open_elsewhere else ADOPT
