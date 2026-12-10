"""The context the System of Record needs on the bridge's calls to the router:
the app Chat a piece of agent work happens in, and which Society AI tool
made the call.

Every SoR event names the Chat it was made in. The router learns it from the
`X-Society-Chat` header on HTTP calls, and Society Connect from the `chat_id`
the MCP server fills into catalog calls; it forwards the id to the app, which keeps it only when
that Chat belongs to the agent's owner. A wrong or foreign id is dropped
silently, so a best-effort value is fine, and nothing is sent when unknown.

Where the id comes from:
  - the bridge records it per session (the owner's chat message that
    dispatched the work, else the chat the session's recording projects
    into) and answers `session_chat` over its IPC socket;
  - a session's MCP server asks with its SOCIETY_AI_SESSION_KEY;
  - a one-shot spawn gets it directly as SOCIETY_AI_CHAT_ID;
  - a session the owner started in Claude Code has neither: its MCP server
    finds its session id from Claude Code's registry of the process it runs
    under, and the chat that session is recorded into from the Tracker's
    state. That is the chat an answer to what it asks comes back to.

Calls the society-ai MCP server makes for a tool also send `X-Society-Tool`
with the MCP tool name, so the router records them as that tool's calls.

They also name the Claude Code session they come from (`X-Society-Session`,
its id from Claude Code's registry of the process the MCP server runs under)
and this machine (`X-Society-Machine`, a hash of its random id), so the
router can link the session to a task it claims or starts (SAI-47). A wake's
or a schedule's session never sends them (SOCIETY_AI_NO_TASK_LINK).
The bridge's own housekeeping (recording uploads, delivery ticks) never
does. Claude Code's local tools (Bash, Read, ...) never reach the router.
"""

from __future__ import annotations

import contextvars
import json
import os
import pathlib
import re
import time

from core import bridge_ipc

CHAT_HEADER = "X-Society-Chat"
TOOL_HEADER = "X-Society-Tool"
SESSION_HEADER = "X-Society-Session"
MACHINE_HEADER = "X-Society-Machine"

# The MCP tool being run, set around each call by the MCP server. Tasks a
# tool starts inherit it.
current_tool: contextvars.ContextVar[str] = contextvars.ContextVar("society_tool", default="")
_TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)

# A session's chat can be learned mid-session (its first recording links
# it), so lookups are cached briefly rather than for the process lifetime.
# Only found chats are cached: a session whose chat is learned later (its
# recording links one) must not keep reusing an earlier miss.
_CACHE_TTL_S = 10.0
_cache: dict[str, tuple[float, str]] = {}


def valid_chat_id(value: object) -> str:
    """The id if it is a UUID, else "" (never put anything else in a header)."""
    if isinstance(value, str) and _UUID_RE.match(value.strip()):
        return value.strip().lower()
    return ""


def chat_headers(chat_id: object) -> dict[str, str]:
    chat = valid_chat_id(chat_id)
    return {CHAT_HEADER: chat} if chat else {}


def valid_tool_name(value: object) -> str:
    return value if isinstance(value, str) and _TOOL_RE.match(value) else ""


def tool_headers() -> dict[str, str]:
    tool = valid_tool_name(current_tool.get())
    return {TOOL_HEADER: tool} if tool else {}


async def request_headers() -> dict[str, str]:
    """Everything the MCP server adds to a call to the router."""
    return {**chat_headers(await current_chat_id()), **tool_headers(), **session_headers()}


def this_session_id(pid: int | None = None) -> str | None:
    """This Claude Code session's id: the entry for the MCP server's parent process
    (the claude process) in Claude Code's running-session registry."""
    parent = pid or os.getppid()
    sessions = pathlib.Path(os.path.expanduser("~")) / ".claude" / "sessions"  # per call: HOME can change
    try:
        reg = json.loads((sessions / f"{parent}.json").read_text())
        if isinstance(reg, dict) and reg.get("sessionId") and reg.get("pid", parent) == parent:
            return str(reg["sessionId"])
    except (OSError, ValueError):
        pass
    try:
        for p in sessions.glob("*.json"):
            try:
                data = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("pid") == parent and data.get("sessionId"):
                return str(data["sessionId"])
    except OSError:
        pass
    return None


_SESSION_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def session_headers(*, tool_call: bool = False) -> dict[str, str]:
    """The calling session and this machine, during a tool call only (never the bridge's
    own housekeeping), and never from a wake's or a schedule's session. ``tool_call``: the
    caller is running a catalog tool (its name travels in the call, not in current_tool)."""
    in_call = tool_call or bool(valid_tool_name(current_tool.get()))
    if not in_call or os.environ.get("SOCIETY_AI_NO_TASK_LINK") == "1":
        return {}
    sid = this_session_id()
    if not sid or not _SESSION_RE.match(sid):
        return {}
    out = {SESSION_HEADER: sid}
    try:
        from core.task_sessions import machine_tag

        out[MACHINE_HEADER] = machine_tag()
    except Exception:
        pass
    return out


async def current_chat_id() -> str:
    """The Chat this process's session works in, or "" when there is none
    (automation, no bridge, a session that is not recorded)."""
    direct = valid_chat_id(os.environ.get("SOCIETY_AI_CHAT_ID", ""))
    if direct:
        return direct
    key = os.environ.get("SOCIETY_AI_SESSION_KEY", "").strip()
    if not key:
        return owner_session_chat()
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and now - hit[0] < _CACHE_TTL_S:
        return hit[1]
    try:
        data = await bridge_ipc.call("session_chat", {"session_key": key}, timeout=2.0)
        chat = valid_chat_id((data or {}).get("chat_id")) if isinstance(data, dict) else ""
    except Exception:
        chat = ""
    if chat:
        _cache[key] = (now, chat)
    return chat


# Claude Code's registry of running sessions (<pid>.json -> sessionId) and the
# Tracker's state (session id -> the chat its recording projects into).
CLAUDE_SESSIONS_DIR = pathlib.Path(os.path.expanduser("~")) / ".claude" / "sessions"
TRACKER_STATE = pathlib.Path(os.path.expanduser("~")) / ".cache" / "society-ai" / "tracker" / "state.json"


def owner_session_chat(pid: int | None = None) -> str:
    """The chat of the session the owner started in Claude Code that this MCP
    server runs under (its parent process), or "" when it is not one."""
    try:
        reg = json.loads((CLAUDE_SESSIONS_DIR / f"{pid or os.getppid()}.json").read_text())
        session_id = reg.get("sessionId") if isinstance(reg, dict) else None
        if not session_id:
            return ""
        state = json.loads(TRACKER_STATE.read_text())
        row = (state.get("sessions") or {}).get(session_id) or {}
    except (OSError, ValueError, AttributeError):
        return ""
    if row.get("origin") != "direct":
        return ""
    return valid_chat_id(row.get("chat_id"))
