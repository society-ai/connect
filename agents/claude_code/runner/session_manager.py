"""SessionManager — one Claude Code session per work item.

The core of the v0.7 execution model. Instead of spawning `claude -p` per
message (no continuity, mixed context), the bridge launches
a persistent *interactive* Claude Code session per work item (a task or a
chat thread) in its own tmux window:

  - interactive (not -p) → native compaction
  - one session per work item → clean, isolated context; per-task transcript
  - channel-attached → the bridge pushes events in and gets replies out
  - --session-id <uuid> generated up front → resume the SAME session later
    for review-rework or follow-up turns, with full task context

This module owns: launching sessions (with startup-prompt automation),
the work_item -> session registry, resume, idle reaping, and concurrency.
It is pure local plumbing — no platform knowledge, no policy decisions
(those come from fetched config). The bridge wires it to the platform.

Transport for inbound events / outbound replies is the ChannelHub; this
module only arranges for each session's channel server to point at the hub
with the right session_key (== work_item_key).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Optional

from core import folders

logger = logging.getLogger("session_manager")

RUNNER_DIR = pathlib.Path(__file__).resolve().parent
REPO_DIR = RUNNER_DIR.parents[2]  # agents/claude_code/runner/ -> the repo root
CHANNEL_SERVER = str(RUNNER_DIR / "channel" / "server.mjs")
CHANNEL_SERVER_NAME = "society-ai-channel"

# Closed sessions the bridge remembers (so a later message resumes them with
# their history, and the panel can reopen them), newest first.
MAX_REMEMBERED_SESSIONS = 500

# Env a contact session at chat/read must not inherit: the agent's platform
# credential and identity. Those sessions get no Society AI tools, and nothing
# in them should be able to act as the agent.
CONTACT_STRIPPED_ENV = (
    "SOCIETY_AI_AUTH_TOKEN", "AGENT_NAME", "COMPANY_ID", "SOCIETY_AI_BRIDGE_SOCKET",
)

# Built-in tools a contact session gets per level. `act` gets everything.
# "chat" gets Read only to open the files that sender attached: the session
# runs in that contact's own empty folder (no --add-dir), and --restricted
# confines file tools to it.
CONTACT_TOOLS = {"chat": "Read", "read": "Read,Grep,Glob"}

# How long to hold out for the channel banner before accepting a bare input
# prompt as "ready". Channel load takes ~1-3s on a warm machine; this leaves
# room for a slow MCP handshake without stalling a session whose channel is
# genuinely absent.
PROMPT_FALLBACK_S = 12.0

# Tools an autonomous agent session needs without per-call prompts. We use a
# broad pre-seeded allow-list rather than the bypassPermissions flag (which
# carries a one-time interactive "accept" prompt). The machine owner scopes
# real access via WORK_DIR / EXTRA_DIRS, not this list.
DEFAULT_ALLOW = [
    "Bash", "Read", "Edit", "Write", "Glob", "Grep", "LS",
    "WebFetch", "WebSearch", "TodoWrite", "NotebookEdit", "Task",
    "mcp__society-ai",  # the platform tool server (prefix match)
]


@dataclass
class PersonaPolicy:
    """Per-persona runtime policy. Defaults here; overridden by fetched
    config (platform) then local env. See policy.py."""
    name: str
    work_dir: str
    extra_dirs: list[str] = field(default_factory=list)
    remote_control: bool = True
    keep_alive: bool = False           # supervisor / warm primaries
    idle_reap_minutes: int = 15
    max_concurrent: int = 10
    permission_mode: str = "default"   # 'default' | 'acceptEdits' | 'bypassPermissions'
    # Per-agent environment injected into each spawned `claude` session so it
    # acts as THIS agent (token, name, IPC socket): the session's society-ai
    # MCP reads these from its environment, so they must be the agent's, not
    # whatever the user-scope MCP config falls back to.
    session_env: dict = field(default_factory=dict)
    # Names the agent's folder and prefixes its session titles ("" = the agent name).
    display_name: str = ""
    # The owner's name: the sidebar group of the owner's sessions,
    # "Society-AI-<owner_label>".
    owner_label: str = "Owner"
    # Whether conversations with contacts are recorded to Society AI. Off by
    # default: agent-to-agent conversations are private to the owner's machine.
    mirror_contacts: bool = False
    # Machine owner's cap on what this agent may do for ANY contact
    # (chat | read | act). Local only: the platform can never raise it.
    contact_permission_limit: str = "act"
    # The model and effort its sessions run with, set on this machine
    # (CLAUDE_MODEL / CLAUDE_EFFORT): beats the agent's setting on Society AI.
    model: str = ""
    effort: str = ""


# Claude Code's effort levels (claude --effort).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# A Claude model alias (fable, opus, sonnet, haiku, opusplan), optionally with a
# context suffix (opus[1m]), or a Claude model's full name (claude-...). Nothing
# else: an older agent's settings can name another provider's model.
_MODEL_NAME = re.compile(r"(fable|opus|sonnet|haiku|opusplan)(\[[A-Za-z0-9]{1,8}\])?|claude-[A-Za-z0-9._-]{1,90}")


def session_model(value) -> str:
    """A model name fit for claude --model, or "" (Claude Code's own default)."""
    v = value.strip() if isinstance(value, str) else ""
    if v and not _MODEL_NAME.fullmatch(v):
        logger.warning("Ignoring model %r: not a model name", v[:100])
        return ""
    return v


def session_effort(value) -> str:
    """An effort level for claude --effort, or "" (Claude Code's own default)."""
    v = value.strip().lower() if isinstance(value, str) else ""
    if v and v not in EFFORT_LEVELS:
        logger.warning("Ignoring effort %r: not one of %s", v[:40], ", ".join(EFFORT_LEVELS))
        return ""
    return v


@dataclass
class SessionRecord:
    work_item_key: str
    persona: str
    session_id: str                    # the uuid we pass to --session-id
    tmux_name: str
    title: str
    state: str = "starting"            # starting | ready | reaped | failed
    last_active: float = field(default_factory=time.time)
    has_run_once: bool = False         # has it been launched at least once (→ resume)
    background: bool = False           # automation (wakes/schedules): no RC row
    fresh_launch: bool = False         # last ensure_session() created a brand-new
                                       # Claude session (no prior context) — the
                                       # bridge sends the platform protocol then
    failure: str = ""                  # why the last launch did not reach ready,
                                       # in words the person who sent the message
                                       # can act on
    permission: Optional[str] = None   # None = an owner session; otherwise the
                                       # contact level it was launched with
                                       # (chat | read | act)
    contact_label: str = ""            # who the contact is, for titles and logs
    cwd: str = ""                      # the folder it first launched in; a resume
                                       # must use the same one (Claude Code files
                                       # transcripts by folder)
    sender_group: str = ""             # who the conversation is with: names its
                                       # sidebar group ("" = the owner)
    chat_id: str = ""                  # the owner's app Chat this session works in
                                       # (System of Record context); "" if none
    agent_task_id: str = ""            # the board task a task session works on
    task_key: str = ""                 # its identifier (SAI-12): names its branch
    worktree: str = ""                 # the task's own git worktree folder it works
                                       # in, in place of the work folder (task_worktree)
    worktree_root: str = ""            # that worktree's top, and its repository
    worktree_repo: str = ""            # (kept after removal: the task's worktree
                                       # is made again if it comes back)
    worktree_note: str = ""            # what its folder guide says about it
    model: str = ""                    # the agent's model and effort on Society AI
    effort: str = ""                   # when it last launched ("" = Claude Code's default)
    linked: Optional[bool] = None      # what Society AI said when it was reported as its
                                       # task's session (SAI-47): True the working one,
                                       # False another is; None never reported. Reported,
                                       # and the task has none on a later dispatch: the
                                       # owner unlinked it, so a new session starts
    wants_worktree: bool = True        # a task session that works in the task's worktree;
                                       # False for one a task-thread wake opened for a
                                       # reviewer or creator, until it becomes the assignee's

# Fields saved to disk; the rest is per-process runtime state.
_REMEMBERED_FIELDS = (
    "work_item_key", "persona", "session_id", "tmux_name", "title", "last_active",
    "has_run_once", "background", "permission", "contact_label", "cwd", "sender_group",
    "chat_id", "agent_task_id", "task_key", "worktree", "worktree_root", "worktree_repo",
    "linked", "wants_worktree",
)


class SessionManager:
    def __init__(self, hub_sock_path: str):
        self._hub_sock = hub_sock_path
        self._sessions: dict[str, SessionRecord] = {}
        self._aliases: dict[str, str] = {}  # alias key -> canonical work_item_key
        self._policies: dict[str, PersonaPolicy] = {}
        # Which work item each Claude session belongs to, kept across bridge
        # restarts: without it, a message after a restart opened a fresh
        # session and lost the conversation's history.
        self._registry_path = pathlib.Path(hub_sock_path).with_name("sessions.json")
        self._load_registry()
        self._launch_locks: dict[str, asyncio.Lock] = {}
        self._reaper_task: Optional[asyncio.Task] = None
        # process-machine one-time flags
        self._bypass_accepted = False
        # Optional async callback fired after a session is reaped (idle,
        # concurrency, or explicit). The bridge uses it to ship the final
        # transcript delta + flip the platform mirror to 'ended'.
        self.on_reap = None  # async (SessionRecord) -> None
        # Whether a session has a turn running that the bridge is waiting for
        # (a dispatch not yet answered). Such a session is never reaped: not
        # over the concurrency cap, not when idle, not when the bridge stops.
        self.is_busy = None  # (SessionRecord) -> bool

    # -- policy registration --------------------------------------------------

    def set_policy(self, policy: PersonaPolicy) -> None:
        self._policies[policy.name] = policy

    def policy(self, persona: str) -> PersonaPolicy:
        p = self._policies.get(persona)
        if p is None:
            # Safe default: cwd = repo dir (always trusted), no extra dirs.
            p = PersonaPolicy(name=persona, work_dir=str(REPO_DIR))
            self._policies[persona] = p
        return p

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        if self._reaper_task is None:
            self._reaper_task = asyncio.ensure_future(self._reaper_loop())

    async def stop(self) -> list[SessionRecord]:
        """Stop for a bridge shutdown: close the idle sessions and keep the ones
        with a turn running, which go on working in tmux; the next start finds
        them again (reattach) and waits for their reply. Returns the kept ones."""
        if self._reaper_task:
            self._reaper_task.cancel()
            self._reaper_task = None
        kept = []
        for rec in list(self._sessions.values()):
            if rec.state == "ready" and self._busy(rec):
                logger.info("Keeping session %s running: a turn is in progress", rec.work_item_key)
                kept.append(rec)
                continue
            await self._tmux_kill(rec.tmux_name)
        self._save_registry()
        return kept

    async def reattach(self) -> list[SessionRecord]:
        """At start, take back the remembered sessions still running in tmux (a turn
        kept through a restart, or everything after a crash) instead of treating
        them as closed. Their channel reconnects on its own; an idle one is reaped
        as usual once its idle time passes."""
        running = await self._tmux_sessions()
        found = []
        for rec in self._sessions.values():
            if rec.state == "closed" and rec.tmux_name in running:
                rec.state = "ready"
                rec.last_active = time.time()
                found.append(rec)
        if found:
            logger.info("Reattached %d running session(s): %s", len(found),
                        ", ".join(r.work_item_key for r in found))
        return found

    def resolve(self, work_item_key: str) -> str:
        """Resolve an aliased key (e.g. the chat a task session projects
        into) to its canonical work-item key."""
        return self._aliases.get(work_item_key, work_item_key)

    def alias(self, alias_key: str, canonical_key: str) -> None:
        """Route a second work-item key into an existing session. Used so
        replies typed in the session's platform chat continue the SAME
        Claude Code session instead of opening a new one."""
        if alias_key and alias_key != canonical_key:
            self._aliases[alias_key] = canonical_key
            self._save_registry()

    def unalias(self, alias_key: str) -> None:
        """Stop routing a work-item key into another session (SAI-47: its task was unlinked)."""
        if self._aliases.pop(alias_key, None) is not None:
            self._save_registry()

    @staticmethod
    def task_link_env(rec: "SessionRecord") -> dict:
        """Only the owner's own sessions name themselves to Society AI on tool calls, so only
        they can become a task's working session (SAI-47). A wake's or a schedule's session never
        does (a task it claims gets a session of its own), and a contact's never does: the owner's
        later work would otherwise run in a session a contact wrote."""
        if rec.background or rec.permission is not None:
            return {"SOCIETY_AI_NO_TASK_LINK": "1"}
        return {}

    def owner_permission_mode(self, persona: str) -> str:
        """The permission mode this agent's own bridge sessions run with."""
        return self.policy(persona).permission_mode or "default"

    def key_for_session(self, session_id: str) -> Optional[str]:
        """The work item key of this bridge's session with that Claude session id, if any."""
        for key, rec in self._sessions.items():
            if rec.session_id == session_id:
                return key
        return None

    async def restart_fresh(self, work_item_key: str) -> None:
        """The work item's next launch is a new Claude session with no history (SAI-47: the
        owner unlinked its working session, or chose a new one). Its folder and worktree stay."""
        rec = self._sessions.get(self.resolve(work_item_key))
        if rec is None:
            return
        await self._tmux_kill(rec.tmux_name)
        rec.session_id = str(uuid.uuid4())
        rec.state = "reaped"
        rec.has_run_once = False
        rec.linked = None
        self._save_registry()

    def get(self, work_item_key: str) -> Optional[SessionRecord]:
        return self._sessions.get(self.resolve(work_item_key))

    def set_chat(self, work_item_key: str, chat_id: str, *, only_if_empty: bool = False) -> None:
        """Record the app Chat a session works in. The owner's latest chat
        message sets it; the chat its recording projects into fills it only
        when nothing has (a task session has no chat of its own until then)."""
        rec = self.get(work_item_key)
        if rec is None or not chat_id or rec.chat_id == chat_id:
            return
        if only_if_empty and rec.chat_id:
            return
        rec.chat_id = chat_id
        self._save_registry()

    def snapshot(self) -> list[dict]:
        """Read-only view of sessions for the local status panel.

        Returns one dict per tracked session (newest activity first). No
        transcript content — only the operational shape (what's running,
        how old, what kind). Aliases are reported alongside their canonical
        session so the panel can show 'chat X → work item Y'.
        """
        now = time.time()
        alias_by_canonical: dict[str, list[str]] = {}
        for alias_key, canonical in self._aliases.items():
            alias_by_canonical.setdefault(canonical, []).append(alias_key)

        rows = []
        for rec in self._sessions.values():
            rows.append({
                "work_item_key": rec.work_item_key,
                "persona": rec.persona,
                "title": rec.title,
                "kind": "background" if rec.background else "interactive",
                "state": rec.state,
                "tmux": rec.tmux_name,
                "idle_seconds": int(now - rec.last_active),
                "aliases": alias_by_canonical.get(rec.work_item_key, []),
                "contact": rec.contact_label,
                "permission": rec.permission,
            })
        rows.sort(key=lambda r: r["idle_seconds"])
        # Every open session, plus the most recent closed ones (the registry
        # remembers hundreds; the panel only needs enough to reopen).
        open_rows = [r for r in rows if r["state"] in ("ready", "starting")]
        closed_rows = [r for r in rows if r["state"] not in ("ready", "starting")]
        return open_rows + closed_rows[:30]

    def records(self) -> list[SessionRecord]:
        return list(self._sessions.values())

    def touch(self, work_item_key: str) -> None:
        rec = self._sessions.get(self.resolve(work_item_key))
        if rec:
            rec.last_active = time.time()

    async def ensure_session(
        self,
        work_item_key: str,
        persona: str,
        *,
        title: str = "",
        background: bool = False,
        permission: Optional[str] = None,
        contact_label: str = "",
        sender_group: str = "",
        chat_id: str = "",
        agent_task_id: str = "",
        task_key: str = "",
        worktree: bool = True,
        idle: bool = True,
        model: str = "",
        effort: str = "",
    ) -> SessionRecord:
        """Return a live session for the work item, launching or resuming as
        needed. Concurrency-safe per work item.

        `agent_task_id` (and its identifier, `task_key`) makes it a task session,
        in the task's own folder (tasks/<identifier>): if the agent's work folder
        is in a git repository and `worktree` is True, it works in the task's own
        worktree (task_worktree). A session the work item opened before it was
        the task's (a wake, a notice) moves into the task's folder, and one opened
        without a worktree (a task-thread wake for a reviewer) gets it when it is
        sent the task's work; a live one is relaunched with --resume for that,
        only when `idle` (never mid-turn).

        `model` and `effort` are the agent's settings on Society AI; a launch
        (or resume) runs with them unless this machine sets its own. A session
        already running keeps what it launched with.

        `chat_id` is the owner's app Chat the message came from. It is
        recorded before launch, so the session's MCP server finds it from
        its first call to the router.

        `permission` is None for the owner and the contact level otherwise.
        A live session launched at a different level (the owner changed the
        contact's permissions) is restarted with --resume, so the
        conversation keeps its history under the new limits.

        `background` False on a session that ran headless (automation) gives
        it a Remote Control entry from now on: the owner now follows it. A
        live one turns it on in place (/remote-control); a closed one gets it
        when it resumes."""
        work_item_key = self.resolve(work_item_key)
        lock = self._launch_locks.setdefault(work_item_key, asyncio.Lock())
        async with lock:
            rec = self._sessions.get(work_item_key)
            wants_task = bool(agent_task_id) and permission in (None, "act")
            # Only the task's own session moves into its folder: a chat that an answer about the
            # task continues, or a session the task's key is aliased to, stays where it is.
            may_move = wants_task and work_item_key == agent_task_id
            if rec and rec.state == "ready" and await self._tmux_alive(rec.tmux_name):
                if rec.permission == permission and may_move and idle and self._task_move_due(
                        rec, agent_task_id, worktree):
                    logger.info("Session %s becomes task %s's session; relaunching it in the task's folder",
                                rec.session_id[:8], task_key or agent_task_id[:8])
                    await self._tmux_kill(rec.tmux_name)
                elif rec.permission == permission:
                    rec.last_active = time.time()
                    rec.fresh_launch = False
                    self.set_chat(work_item_key, chat_id)
                    if rec.background and not background:
                        await self._enable_remote_control(rec)
                    if rec.worktree_root:
                        # A reviewer's copy follows the branch on each new dispatch (a re-review).
                        await self._ensure_worktree(rec, self.policy(persona))
                    return rec
                else:
                    logger.info("Permissions for %s changed (%s -> %s); relaunching",
                                work_item_key[:40], rec.permission, permission)
                    await self._tmux_kill(rec.tmux_name)

            pol = self.policy(persona)
            await self._enforce_concurrency(persona)

            if rec is None:
                rec = SessionRecord(
                    work_item_key=work_item_key,
                    persona=persona,
                    session_id=str(uuid.uuid4()),
                    tmux_name=self._tmux_name(persona, work_item_key),
                    title=title or work_item_key,
                    background=background,
                )
                self._sessions[work_item_key] = rec
            else:
                rec.title = title or rec.title
                if not background:
                    rec.background = False
            rec.permission = permission
            rec.contact_label = contact_label
            if not rec.cwd:
                rec.sender_group = sender_group
            if wants_task and (not rec.cwd or (may_move and self._task_move_due(rec, agent_task_id, worktree))):
                # A new task session, or one becoming the task's (it was opened by a wake or a
                # notice before, or without a worktree): never another task's session.
                adopting = not rec.agent_task_id
                rec.agent_task_id = agent_task_id
                rec.task_key = task_key or rec.task_key or agent_task_id[:8]
                if not rec.cwd:
                    rec.wants_worktree = worktree
                elif worktree:
                    rec.wants_worktree = True
                if rec.cwd and adopting:
                    self._move_to_task_folder(rec)
            if chat_id:
                rec.chat_id = chat_id
            rec.model, rec.effort = session_model(model), session_effort(effort)

            resume = rec.has_run_once and self._has_history(rec)
            rec.fresh_launch = not resume
            try:
                await self._launch(rec, pol, resume=resume)
            finally:
                self._save_registry()
            return rec

    def _has_history(self, rec: SessionRecord) -> bool:
        """Whether Claude Code saved any conversation for this session. A
        session closed before its first message has none, and --resume of
        it exits at once; it starts fresh under the same id instead."""
        from agents.claude_code.runner.transcript_shipper import transcript_path
        return transcript_path(self.session_cwd(rec), rec.session_id).exists()

    def _task_folder(self, rec: SessionRecord) -> pathlib.Path:
        pol = self.policy(rec.persona)
        sender = rec.sender_group or pol.owner_label
        return (folders.session_dir(sender, rec.persona, pol.display_name)
                / "tasks" / folders.folder_name(rec.task_key, "task"))

    def _in_task_folder(self, rec: SessionRecord) -> bool:
        return bool(rec.cwd) and bool(rec.task_key) and (
            os.path.realpath(rec.cwd) == os.path.realpath(str(self._task_folder(rec))))

    def _task_move_due(self, rec: SessionRecord, agent_task_id: str, worktree: bool) -> bool:
        """Whether a session the work item already has must move to become this task's: it was
        opened before it was the task's (no task: a wake, a notice), or for the task without a
        worktree it now needs. Never for another task's session."""
        if not rec.cwd:
            return False
        if not rec.agent_task_id:
            return True
        return (rec.agent_task_id == agent_task_id and worktree and not rec.wants_worktree
                and self._in_task_folder(rec))

    def _move_to_task_folder(self, rec: SessionRecord) -> None:
        """Move a session into its task's folder (it has its task now): its transcript is copied
        there, since Claude Code finds a session's history by its folder, so --resume keeps it."""
        from agents.claude_code.runner.transcript_shipper import transcript_path
        old = rec.cwd
        rec.cwd = ""
        new = self.session_cwd(rec)
        if os.path.realpath(old) == os.path.realpath(new):
            rec.cwd = old
            return
        src, dst = transcript_path(old, rec.session_id), transcript_path(new, rec.session_id)
        try:
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                extra = src.with_suffix("")  # its subagents' transcripts, when it has any
                if extra.is_dir() and not dst.with_suffix("").exists():
                    shutil.copytree(extra, dst.with_suffix(""))
        except OSError as e:
            logger.warning("Session %s keeps its folder %s: its transcript could not be moved (%s)",
                           rec.session_id[:8], old, e)
            rec.cwd = old
            return
        logger.info("Session %s moved into its task's folder %s", rec.session_id[:8], new)

    async def reopen(self, work_item_key: str) -> SessionRecord:
        """Bring a closed session back with its history, visible in the
        sidebar, without sending it anything. The owner's explicit choice,
        so even an automation session gets a Remote Control entry."""
        rec = self.get(work_item_key)
        if rec is None:
            raise KeyError(work_item_key)
        rec.background = False
        return await self.ensure_session(
            rec.work_item_key, rec.persona, title=rec.title,
            permission=rec.permission, contact_label=rec.contact_label,
            sender_group=rec.sender_group,
        )

    # -- remembered sessions --------------------------------------------------

    def _load_registry(self) -> None:
        try:
            data = json.loads(self._registry_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        for row in data.get("sessions") or []:
            try:
                rec = SessionRecord(**{k: row[k] for k in _REMEMBERED_FIELDS if k in row})
            except TypeError:
                continue
            if rec.cwd and not os.path.isdir(rec.cwd):
                continue  # its folder is gone, so its history can't be resumed
            rec.state = "closed"  # until reattach finds it still running
            self._sessions[rec.work_item_key] = rec
        aliases = data.get("aliases")
        if isinstance(aliases, dict):
            self._aliases.update({str(k): str(v) for k, v in aliases.items()})

    def _save_registry(self) -> None:
        recs = sorted(self._sessions.values(), key=lambda r: r.last_active, reverse=True)
        recs = [r for r in recs if r.has_run_once][:MAX_REMEMBERED_SESSIONS]
        keep = {r.work_item_key for r in recs}
        payload = {
            "sessions": [{k: asdict(r)[k] for k in _REMEMBERED_FIELDS} for r in recs],
            "aliases": {a: c for a, c in self._aliases.items() if c in keep},
        }
        try:
            self._registry_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._registry_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=1))
            os.replace(tmp, self._registry_path)
        except OSError as e:
            logger.warning("Could not save the session registry: %s", e)

    async def reap(self, work_item_key: str) -> None:
        rec = self._sessions.get(self.resolve(work_item_key))
        if not rec:
            return
        await self._tmux_kill(rec.tmux_name)
        rec.state = "reaped"
        self._save_registry()
        if self.on_reap is not None:
            try:
                await self.on_reap(rec)
            except Exception:
                logger.exception("on_reap callback failed for %s", work_item_key)

    # -- launching ------------------------------------------------------------

    async def _launch(self, rec: SessionRecord, pol: PersonaPolicy, *, resume: bool) -> None:
        await self._ensure_worktree(rec, pol)
        if rec.permission is None:
            cwd, cmd, env_set, env_unset = self._owner_command(rec, pol, resume)
        else:
            cwd, cmd, env_set, env_unset = self._contact_command(rec, pol, resume)
        if resume and rec.cwd:
            cwd = rec.cwd  # Claude Code finds a session's history by its folder
        rec.cwd = cwd
        if rec.permission in CONTACT_TOOLS:
            # Strict sessions load MCP servers only from --mcp-config, and the
            # dev channel is found there.
            cmd += ["--mcp-config", json.dumps(self._channel_mcp_config(rec))]
        else:
            # Without --strict-mcp-config the dev channel is only found among
            # file-configured servers, so it lives in the folder's .mcp.json.
            # That file is the same for every session in the folder: each
            # launch passes its own key and hub socket in its environment
            # (two sessions starting together used to overwrite each other's
            # key in the file).
            self._write_workspace_config(cwd)
            env_set = {
                **env_set,
                "SOCIETY_AI_SESSION_KEY": rec.work_item_key,
                "SOCIETY_AI_CHANNEL_SOCK": self._hub_sock,
            }
        env_set = {**env_set, **self.task_link_env(rec)}
        # Dev-flag loads the channel server during the research preview. A
        # packaged plugin + --channels replaces this post-GA.
        cmd += ["--dangerously-load-development-channels", f"server:{CHANNEL_SERVER_NAME}"]

        # Launch detached in tmux. The per-agent env makes the spawned claude
        # (and its society-ai MCP) act as THIS agent, not whichever persona the
        # user-scope MCP config falls back to; contact sessions drop it
        # (env_unset). It holds the agent's token, so it never goes on a command
        # line (tmux's and the shell's argv show in `ps`): the shell reads it
        # from a file only this user can read and deletes it before claude runs.
        env_prefix = "".join(f"-u {k} " for k in env_unset)
        os.makedirs(cwd, exist_ok=True)
        await self._tmux_kill(rec.tmux_name)  # idempotent
        env_file = self._write_launch_env(rec, {k: str(v) for k, v in env_set.items() if v})
        # Through /bin/sh whatever the user's shell is (tmux runs the command with theirs).
        script = (
            f"set -a; . {_shq(str(env_file))}; set +a; rm -f {_shq(str(env_file))}; "
            f"cd {_shq(cwd)} && exec env {env_prefix}"
            + " ".join(_shq(c) for c in cmd)
        )
        shell_cmd = f"exec /bin/sh -c {_shq(script)}"
        try:
            proc = await asyncio.create_subprocess_exec(
                "tmux", "new-session", "-d", "-s", rec.tmux_name,
                "-x", "200", "-y", "50", shell_cmd,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate()
        except BaseException:
            env_file.unlink(missing_ok=True)
            raise
        if proc.returncode != 0:
            env_file.unlink(missing_ok=True)
            rec.state = "failed"
            logger.error("tmux launch failed for %s: %s", rec.tmux_name,
                         (err or b"").decode("utf-8", "replace")[:300])
            raise RuntimeError("tmux launch failed")

        rec.has_run_once = True
        ready = await self._clear_startup_prompts(rec.tmux_name)
        # The shell deletes it as it starts; one that never got that far must not leave it behind.
        env_file.unlink(missing_ok=True)
        rec.state = "ready" if ready else "failed"
        rec.failure = ""
        if not ready:
            rec.failure = await self._explain_failed_launch(rec, pol)
            logger.error("Session %s for %s did not start: %s",
                         rec.session_id[:8], rec.work_item_key, rec.failure)
            # A boot that outlasted even the generous gate may still finish
            # later; left alone it would sit as an orphan holding this
            # session's key (and a Remote Control row). Kill it — the next
            # dispatch relaunches with --resume and loses nothing.
            await self._tmux_kill(rec.tmux_name)
        rec.last_active = time.time()
        logger.info("Session %s for %s (%s) state=%s resume=%s",
                    rec.session_id[:8], rec.work_item_key, rec.persona, rec.state, resume)

    def _write_launch_env(self, rec: SessionRecord, env: dict) -> pathlib.Path:
        """A session's launch environment as a shell file the launch sources, readable only by
        this user (0600, in a 0700 folder of the bridge's state), named for the session."""
        folder = self._registry_path.parent / "launch-env"
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        path = folder / f"{folders.folder_name(rec.tmux_name, 'session')}.env"
        path.unlink(missing_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.writelines(f"{k}={_shq(v)}\n" for k, v in env.items()
                         if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k))
        return path

    async def _explain_failed_launch(self, rec: SessionRecord, pol: PersonaPolicy) -> str:
        """Say why a launch never reached the ready prompt. The pane is gone
        by the time a fast exit is noticed, taking its error with it, so the
        CLI is re-run on its own to recover the reason. A broken install
        (half-finished update, binary not executable) is the common case,
        and it fails the same way on every launch until someone fixes it."""
        alive = await self._tmux_alive(rec.tmux_name)
        if alive:
            pane = (await self._tmux_capture(rec.tmux_name)) or ""
            tail = [ln.strip() for ln in pane.splitlines() if ln.strip()][-5:]
            logger.error("Pane of %s at startup timeout:\n%s", rec.tmux_name, "\n".join(tail))
        problem = await self._claude_cli_problem(pol)
        if problem:
            return (
                f"Claude Code is not working on this machine ({problem}). "
                "Reinstall Claude Code, check that `claude --version` works "
                "in a terminal, then send the message again."
            )
        if alive:
            return ("Claude Code did not finish starting within 2 minutes. "
                    "The bridge log has the last screen it showed.")
        return ("Claude Code exited right after starting. Run `claude` in "
                f"{self.session_cwd(rec)} to see the error.")

    async def _claude_cli_problem(self, pol: PersonaPolicy) -> str:
        """Run `claude --version` the way a session runs `claude`: same PATH,
        same cwd. Returns what went wrong, or "" if the CLI runs."""
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (pol.session_env or {}).items() if v})
        try:
            proc = await asyncio.create_subprocess_exec(
                "claude", "--version", cwd=pol.work_dir, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return "the `claude` command is not on the bridge's PATH"
        except OSError as e:
            return f"`claude` could not be run: {e.strerror or e}"
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            return "`claude --version` did not answer within 30 seconds"
        if proc.returncode == 0:
            return ""
        if proc.returncode < 0:
            return f"`claude` was killed by signal {-proc.returncode}, usually a corrupt binary"
        lines = [ln.strip() for ln in (err or out).decode("utf-8", "replace").splitlines() if ln.strip()]
        detail = f": {lines[0]}" if lines else ""
        return f"`claude --version` failed with exit code {proc.returncode}{detail}"

    async def _ensure_worktree(self, rec: SessionRecord, pol: PersonaPolicy) -> None:
        """A task session works in the task's own worktree (made again if a
        finished task's was removed and the task came back). Only sessions
        that started as task sessions, or moved into their task's folder: one
        that began in the shared folder keeps it, its history assumes it."""
        if not rec.agent_task_id or not rec.wants_worktree:
            return
        if rec.cwd and not rec.worktree_repo and not self._in_task_folder(rec):
            return
        from agents.claude_code.runner import task_worktree
        wt = await asyncio.to_thread(task_worktree.ensure, pol.work_dir, rec.persona, rec.task_key)
        if wt is None:
            rec.worktree = rec.worktree_root = ""
            return
        rec.worktree, rec.worktree_root, rec.worktree_repo = wt.path, wt.root, wt.repo
        rec.worktree_note = (
            f"This task works in its own git worktree, `{wt.path}`, a copy of branch `{wt.branch}` "
            "that another session of the task holds. Read it to review the work; if you must change "
            "something, commit on a new branch."
            + (f" It holds changes of your own, so it was left at an older commit than `{wt.branch}`: "
               f"`git log HEAD..{wt.branch}` shows what is new." if wt.behind else
               " It is moved to the branch's latest commit each time you are sent the task again.")
            if wt.detached else
            f"This task works in its own git worktree, `{wt.path}`, on branch `{wt.branch}`. Make your "
            "changes and commits there, not in the repository's own checkout. When the task is done "
            "the worktree is removed and the branch stays."
        )

    async def release_worktree(self, rec: SessionRecord) -> bool:
        """Remove a finished task's worktree, keeping its branch (task_worktree.release).
        True when it is gone."""
        if not rec.worktree_root:
            return True
        from agents.claude_code.runner import task_worktree
        gone = await asyncio.to_thread(task_worktree.release, rec.worktree_root, rec.worktree_repo)
        if gone:
            rec.worktree = rec.worktree_root = ""
            self._save_registry()
        return gone

    def _work_dirs(self, rec: SessionRecord, pol: PersonaPolicy) -> list[str]:
        return [rec.worktree or pol.work_dir, *pol.extra_dirs]

    def _write_guide(self, cwd: str, rec: SessionRecord, pol: PersonaPolicy) -> None:
        folders.write_session_guide(pathlib.Path(cwd), self._work_dirs(rec, pol),
                                    rec.worktree_note if rec.worktree else "")

    def session_cwd(self, rec: SessionRecord) -> str:
        """The folder a session runs in, which is also where Claude Code
        keeps its transcript: <Society AI folder>/.sessions/<sender>/<agent>,
        so the sidebar groups conversations by who they are with. A session
        keeps the folder it first launched in for life."""
        if rec.cwd:
            return rec.cwd
        pol = self.policy(rec.persona)
        sender = rec.sender_group or pol.owner_label
        path = folders.session_dir(sender, rec.persona, pol.display_name)
        if rec.agent_task_id:
            # The task's own folder, so its guide names its worktree without misleading the
            # agent's other sessions; still under the group repo, so same sidebar group.
            path = path / "tasks" / folders.folder_name(rec.task_key, "task")
            path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def _session_flags(self, rec: SessionRecord, pol: PersonaPolicy, resume: bool) -> list[str]:
        # Fresh launch sets the session id with --session-id; resume reopens
        # it with --resume. The two flags are mutually exclusive — passing
        # both with the same id makes the CLI exit immediately.
        cmd = ["claude", "--resume" if resume else "--session-id", rec.session_id]
        # Background automation (wakes, schedules) never claims a Remote
        # Control sidebar row — only user-, contact- and task-originated
        # sessions do.
        if pol.remote_control and not rec.background:
            cmd += ["--remote-control", rec.title[:60]]
        # Each agent its own model and effort: this machine's setting, else the agent's
        # on Society AI, else Claude Code's default. Flags, not env: a tmux session
        # starts with the tmux server's environment, not this agent's.
        model, effort = pol.model or rec.model, pol.effort or rec.effort
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        return cmd

    def _owner_command(self, rec: SessionRecord, pol: PersonaPolicy, resume: bool):
        """The owner's session starts in the owner's sidebar group folder,
        with full access to the agent's work folders, whose CLAUDE.md
        instructions still load."""
        cmd = self._session_flags(rec, pol, resume)
        for d in self._work_dirs(rec, pol):
            cmd += ["--add-dir", d]
        if pol.permission_mode and pol.permission_mode != "default":
            cmd += ["--permission-mode", pol.permission_mode]
        # Marks the session as platform-driven. Hooks use it to drop output
        # meant for a human at this terminal: whatever the session writes is
        # now the response the platform sends back, so local-only furniture
        # (the identity banner) would end up in the web app.
        env = dict(pol.session_env or {})
        env["SOCIETY_AI_DISPATCHED"] = "1"
        env["CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"] = "1"
        cwd = self.session_cwd(rec)
        self._write_guide(cwd, rec, pol)
        return cwd, cmd, env, ()

    def _contact_command(self, rec: SessionRecord, pol: PersonaPolicy, resume: bool):
        """A session working on a contact's request. It starts in that
        contact's sidebar group folder (<Society AI folder>/.sessions/
        <contact>/<agent>), an empty folder holding no owner files.

        chat / read: --restricted (no command-running tools, user/project
        settings and memory ignored, file tools confined to the working
        folders), an explicit built-in tool list, only the channel MCP server
        (no Society AI tools), dontAsk so nothing can stall on a prompt, and
        no agent credential in the environment. The bridge's reply path
        hooks come in through --settings, because --restricted ignores the
        user settings they normally live in.

        act: the owner's toolset, working in the agent's folders."""
        cmd = self._session_flags(rec, pol, resume)
        work_dirs = self._work_dirs(rec, pol)
        if rec.permission == "act":
            for d in work_dirs:
                cmd += ["--add-dir", d]
            if pol.permission_mode and pol.permission_mode != "default":
                cmd += ["--permission-mode", pol.permission_mode]
            env = dict(pol.session_env or {})
            env["SOCIETY_AI_DISPATCHED"] = "1"
            env["CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"] = "1"
            cwd = self.session_cwd(rec)
            self._write_guide(cwd, rec, pol)
            return cwd, cmd, env, ()

        cmd += [
            "--restricted",
            "--tools", CONTACT_TOOLS[rec.permission],
            "--strict-mcp-config",
            "--permission-mode", "dontAsk",
            "--settings", json.dumps(self._reply_hook_settings()),
        ]
        if rec.permission == "read":
            for d in work_dirs:
                cmd += ["--add-dir", d]
        return self.session_cwd(rec), cmd, {"SOCIETY_AI_DISPATCHED": "1"}, CONTACT_STRIPPED_ENV

    @staticmethod
    def _reply_hook_settings() -> dict:
        """Only the hooks the reply path needs: Stop (a turn ended: ship the
        transcript and hand the reply back), UserPromptSubmit (mirror the
        prompt early), and PreToolUse and Notification (the live view's
        working signal and permission prompts, session-trackers §19.3).
        Mirror-only: the owner's task reminders and identity banner never
        reach a contact session."""
        py = _shq(sys.executable)

        def hook(script: str, *args: str) -> list:
            command = " ".join([py, _shq(str(RUNNER_DIR / script)), *args])
            return [{"hooks": [{"type": "command", "command": command, "timeout": 5}]}]

        return {"hooks": {
            "Stop": hook("hook_stop.py", "--mirror-only"),
            "UserPromptSubmit": hook("hook_user_prompt.py"),
            "PreToolUse": hook("hook_live.py"),
            "Notification": hook("hook_live.py"),
        }}

    def _channel_mcp_config(self, rec: SessionRecord) -> dict:
        return {
            "mcpServers": {
                CHANNEL_SERVER_NAME: {
                    "command": "node",
                    "args": [CHANNEL_SERVER],
                    "env": {
                        "SOCIETY_AI_CHANNEL_SOCK": self._hub_sock,
                        "SOCIETY_AI_SESSION_KEY": rec.work_item_key,
                    },
                }
            }
        }

    def _write_workspace_config(self, cwd: str) -> None:
        """Register the channel server in the folder's .mcp.json (key and hub
        socket expanded from each session's environment), enable it without
        a prompt, and pre-seed permission allow-rules."""
        wd = pathlib.Path(cwd)
        wd.mkdir(parents=True, exist_ok=True)
        mcp = {
            "mcpServers": {
                CHANNEL_SERVER_NAME: {
                    "command": "node",
                    "args": [CHANNEL_SERVER],
                    "env": {
                        "SOCIETY_AI_CHANNEL_SOCK": "${SOCIETY_AI_CHANNEL_SOCK}",
                        "SOCIETY_AI_SESSION_KEY": "${SOCIETY_AI_SESSION_KEY}",
                    },
                }
            }
        }
        _merge_json(wd / ".mcp.json", mcp, list_keys=())

        claude_dir = wd / ".claude"
        claude_dir.mkdir(exist_ok=True)
        settings = {
            "enabledMcpjsonServers": [CHANNEL_SERVER_NAME],
            "permissions": {"allow": list(DEFAULT_ALLOW)},
        }
        _merge_json(claude_dir / "settings.local.json", settings,
                    list_keys=("enabledMcpjsonServers",),
                    nested_list_keys={("permissions", "allow")})

    async def _clear_startup_prompts(self, tmux_name: str, timeout_s: float = 120.0) -> bool:
        """Drive past the known first-run prompts until the input box is ready.

        Handles: workspace-trust, bypassPermissions accept (once per machine),
        dev-channel confirm, and MCP-server consent. Returns True once the
        session shows its ready prompt, False on timeout/exit.

        The budget is sized for the CLI's WORST boot, not its usual one. A
        healthy boot is ~3s, but the first boots after the CLI reinstalls
        itself run tens of seconds to minutes rebuilding caches — and during
        that window a startup prompt can be VISIBLE while the input loop is
        not yet processing keys, so the answers this loop sends are simply
        dropped until the process wakes up. Re-sending every pass is what
        eventually lands one. A 25s budget failed exactly this way after the
        2026-08-02 self-reinstall: prompt on screen, keys ignored, gate
        expired, dispatch dead.
        """
        started = time.time()
        deadline = started + timeout_s
        last_sig = ""
        stable_ready = 0
        while time.time() < deadline:
            pane = await self._tmux_capture(tmux_name)
            if pane is None:
                return False  # pane gone (session exited)
            low = pane.lower()

            if "bypass permissions mode" in low and "yes, i accept" in low:
                await self._tmux_send(tmux_name, "2", enter=True)
                self._bypass_accepted = True
                await asyncio.sleep(1.0)
                continue
            if _is_trust_prompt(low):
                # The highlighted default is "No, exit" (in --restricted mode,
                # and in normal mode since CLI 2.1.29x), or "No, start without
                # it" for an --add-dir folder (CLI 2.1.33x). Enter on it ends
                # the session or drops the agent's workspace, so confirm only
                # once the cursor is on the yes option: a key sent before the
                # TUI accepts input is dropped, so move, then look again on the
                # next pass rather than pressing Enter blind.
                cursor = next((ln for ln in pane.splitlines() if "❯" in ln), "").lower()
                if "yes," in cursor:
                    await self._tmux_send(tmux_name, "", enter=True)
                    await asyncio.sleep(1.0)
                else:
                    await self._tmux_send(tmux_name, "Down")
                    await asyncio.sleep(0.5)
                continue
            if "loading development channels" in low and "local development" in low:
                await self._tmux_send(tmux_name, "", enter=True)  # default = dev
                await asyncio.sleep(1.0)
                continue
            if "new mcp server found" in low or "use this mcp server" in low:
                await self._tmux_send(tmux_name, "", enter=True)
                await asyncio.sleep(1.0)
                continue

            # Ready heuristic. The channel banner is the only signal that
            # says anything about the channel actually being loaded, so it
            # is the one we want. The bare input prompt is NOT equivalent:
            # the TUI draws it while MCP servers are still connecting, and
            # treating it as ready is how a dispatch ends up pushed into a
            # session that cannot receive it yet. Keep it only as a late
            # fallback so a session whose channel never loads still starts
            # (the bridge's delivery ack is what makes that safe).
            banner = "messages from server:society-ai-channel" in low
            prompt_only = "❯" in pane and "enter to confirm" not in low
            ready_now = banner or (
                prompt_only and time.time() - started > PROMPT_FALLBACK_S
            )
            sig = pane[-200:]
            if ready_now and sig == last_sig:
                stable_ready += 1
                if stable_ready >= 1:
                    return True
            else:
                stable_ready = 0
            last_sig = sig
            await asyncio.sleep(0.8)
        return False

    # -- concurrency / reaping ------------------------------------------------

    async def _enforce_concurrency(self, persona: str) -> None:
        pol = self.policy(persona)
        live = [
            r for r in self._sessions.values()
            if r.persona == persona and r.state == "ready"
        ]
        over = len(live) - pol.max_concurrent + 1
        if over <= 0:
            return
        # Reap the least recently active idle sessions over the cap. A session
        # with a turn running is never one of them: going over the cap for a
        # while is better than killing work in flight.
        idle = sorted((r for r in live if not self._busy(r)), key=lambda r: r.last_active)
        for r in idle[:over]:
            logger.info("Concurrency cap for %s: reaping %s", persona, r.work_item_key)
            await self.reap(r.work_item_key)
        if len(idle) < over:
            logger.warning("Concurrency cap for %s: %d session(s) over the cap of %d, all with a "
                           "turn running; none reaped", persona, over - len(idle), pol.max_concurrent)

    # A session whose transcript was written this recently is working (a turn
    # the owner typed in it, which no dispatch waits for).
    BUSY_TRANSCRIPT_S = 120.0

    def _busy(self, rec: SessionRecord) -> bool:
        if self.is_busy is not None:
            try:
                if self.is_busy(rec):
                    return True
            except Exception:
                logger.exception("is_busy failed for %s", rec.work_item_key)
                return True  # when unsure, keep it
        return self._transcript_recently_active(rec, self.BUSY_TRANSCRIPT_S)

    def touch_by_session_id(self, session_id: str) -> None:
        """Refresh the idle clock for whichever work item this Claude session
        belongs to. Called from the hook-notification path: locally-typed
        turns never pass through a platform dispatch, and before this the
        reaper counted them as idle time — it once killed a session fifteen
        seconds after the owner sent a message in it."""
        for rec in self._sessions.values():
            if rec.session_id == session_id:
                rec.last_active = time.time()
                return

    def _transcript_recently_active(self, rec: SessionRecord, window_s: float) -> bool:
        """Is the session's transcript still being written to? The idle clock
        only sees dispatches and hook notifications; a single turn longer
        than the idle window has neither, and reaping it kills work in
        flight. The transcript file grows for the whole turn, so its mtime
        is the honest liveness signal of last resort."""
        try:
            from agents.claude_code.runner.transcript_shipper import transcript_path

            mtime = os.path.getmtime(
                transcript_path(self.session_cwd(rec), rec.session_id)
            )
        except (OSError, Exception):
            return False
        if time.time() - mtime < window_s:
            rec.last_active = max(rec.last_active, mtime)
            return True
        return False

    async def _reaper_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                await self._reap_idle()
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("reaper loop error")

    async def _reap_idle(self) -> None:
        now = time.time()
        for rec in list(self._sessions.values()):
            if rec.state != "ready":
                continue
            pol = self.policy(rec.persona)
            if pol.keep_alive:
                continue
            if now - rec.last_active > pol.idle_reap_minutes * 60 and \
                    not self._transcript_recently_active(rec, pol.idle_reap_minutes * 60):
                if self.is_busy is not None and self._busy(rec):
                    # A turn the bridge waits for can be quiet longer than the idle
                    # window (a long tool call writes nothing until it returns).
                    continue
                logger.info("Idle-reaping %s (idle %.0fm)",
                            rec.work_item_key, (now - rec.last_active) / 60)
                await self.reap(rec.work_item_key)

    # -- tmux helpers ---------------------------------------------------------

    @staticmethod
    def _tmux_name(persona: str, work_item_key: str) -> str:
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in work_item_key)
        return f"sai-{persona}-{safe}"[:200]

    async def _tmux_alive(self, name: str) -> bool:
        proc = await asyncio.create_subprocess_exec(
            "tmux", "has-session", "-t", name,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        return proc.returncode == 0

    async def _tmux_sessions(self) -> set[str]:
        """The names of the tmux sessions running now (empty when there is no tmux server)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "tmux", "list-sessions", "-F", "#{session_name}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
        except OSError:
            return set()
        return set(out.decode(errors="replace").split()) if proc.returncode == 0 else set()

    async def _tmux_kill(self, name: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "tmux", "kill-session", "-t", name,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()

    async def _tmux_capture(self, name: str) -> Optional[str]:
        proc = await asyncio.create_subprocess_exec(
            "tmux", "capture-pane", "-t", name, "-p",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return None
        return out.decode("utf-8", "replace")

    async def _tmux_send(self, name: str, keys: str, *, enter: bool = False, literal: bool = False) -> None:
        if keys:
            proc = await asyncio.create_subprocess_exec(
                "tmux", "send-keys", "-t", name, *(["-l"] if literal else []), keys,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
            await asyncio.sleep(0.3)
        if enter:
            proc = await asyncio.create_subprocess_exec(
                "tmux", "send-keys", "-t", name, "Enter",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()

    async def _enable_remote_control(self, rec: SessionRecord) -> None:
        """Give a live headless session its Remote Control entry without a
        restart. Claude Code runs /remote-control at once, even mid-turn,
        without interrupting the turn or asking anything."""
        rec.background = False
        self._save_registry()
        if not self.policy(rec.persona).remote_control:
            return
        name = " ".join(rec.title.split())[:60]
        await self._tmux_send(rec.tmux_name, f"/remote-control {name}".strip(), literal=True)
        await self._tmux_send(rec.tmux_name, "", enter=True)
        logger.info("Remote Control turned on for %s", rec.work_item_key[:40])

    async def tmux_type(self, work_item_key: str, text: str) -> bool:
        """Type a literal message into a session's input + submit. Used for
        on-demand RC enable (/remote-control) and direct nudges. Returns False
        if the session isn't alive."""
        rec = self._sessions.get(self.resolve(work_item_key))
        if not rec or not await self._tmux_alive(rec.tmux_name):
            return False
        await self._tmux_send(rec.tmux_name, text, enter=False)
        await self._tmux_send(rec.tmux_name, "", enter=True)
        return True


# -- helpers ------------------------------------------------------------------

def _is_trust_prompt(low: str) -> bool:
    """Is the (lowercased) pane a folder-trust prompt? Its wording changes
    between CLI versions: "Yes, I trust this folder" until 2.1.33x, then
    "Yes, add it" both for the working folder and for each --add-dir folder
    ("Adding a new directory"). Missing a new wording leaves the session on
    the prompt until the 2-minute startup gate fails the dispatch."""
    if "trust" not in low:
        return False
    return "yes, i trust" in low or "do you trust" in low or "yes, add it" in low


def _shq(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _merge_json(path: pathlib.Path, additions: dict, *, list_keys=(), nested_list_keys=frozenset()) -> None:
    """Merge `additions` into a JSON file, preserving existing content.
    list_keys: top-level keys whose lists should union. nested_list_keys: set
    of (parent, child) tuples whose lists should union."""
    existing: dict = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text())
            if not isinstance(existing, dict):
                existing = {}
        except (json.JSONDecodeError, OSError):
            existing = {}

    out = dict(existing)
    for k, v in additions.items():
        if k in list_keys and isinstance(v, list):
            cur = out.get(k) if isinstance(out.get(k), list) else []
            out[k] = sorted(set(cur) | set(v))
        elif isinstance(v, dict):
            base = out.get(k) if isinstance(out.get(k), dict) else {}
            merged = dict(base)
            for kk, vv in v.items():
                if (k, kk) in nested_list_keys and isinstance(vv, list):
                    curl = merged.get(kk) if isinstance(merged.get(kk), list) else []
                    merged[kk] = sorted(set(curl) | set(vv))
                else:
                    merged[kk] = vv
            out[k] = merged
        else:
            out[k] = v

    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(out, indent=2))
    os.replace(tmp, path)


