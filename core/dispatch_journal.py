"""Dispatches this bridge accepted and has not finished, kept on disk.

The hub waits for every task.execute it sends until the bridge answers with
task.complete, with no deadline. Before this file, a bridge restart lost every
dispatch it held (queued behind the concurrency limit, or waiting for a
session's turn) and the sender waited forever (company-lab.md G14). Now each
one is written here when it is accepted and removed once it is answered; a
restarted bridge reads what is left and finishes it (Bridge._resume_dispatches).

An entry moves through three steps: accepted (queued, nothing ran), started
(its work began) and delivered (the message reached a session, named by its
Claude session id). Which step it reached says what a restart may do: run it
again, wait for the turn already running, or say the work was interrupted.

A dispatch waiting for its task's working session, open in Claude Code (SAI-47,
core/task_sessions.py), is marked ``held``: it is kept past the age limit until
the owner answers the inbox item about it.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)


class DispatchJournal:
    def __init__(self, path: str, max_age_s: float):
        self._path = path
        self._max_age_s = max_age_s
        self._entries: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            logger.warning("Could not read the dispatch journal %s: %s", self._path, e)
            return
        now = time.time()
        for task_id, entry in (data.get("dispatches") or {}).items():
            if not isinstance(entry, dict) or not isinstance(entry.get("params"), dict):
                continue
            held = entry.get("held") if isinstance(entry.get("held"), dict) else None
            if held and not held.get("answered"):
                self._entries[task_id] = entry  # waits for the owner's answer, however long
                continue
            if now - float(entry.get("accepted_at") or 0) > self._max_age_s:
                # Older than any turn is waited for: nothing is left to finish.
                logger.warning("Dropping dispatch %s: accepted %.1f hours ago", task_id,
                               (now - float(entry.get("accepted_at") or 0)) / 3600)
                continue
            self._entries[task_id] = entry
        self._save()

    def _save(self) -> None:
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            # The messages themselves are in here: readable by this user only.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"dispatches": self._entries}, fh)
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning("Could not save the dispatch journal %s: %s", self._path, e)

    def accept(self, task_id: str, msg_id: Optional[str], params: dict) -> None:
        self._entries[task_id] = {"msg_id": msg_id, "params": params, "accepted_at": time.time(),
                                  "step": "accepted"}
        self._save()

    def started(self, task_id: str) -> None:
        entry = self._entries.get(task_id)
        if entry is not None and entry.get("step") == "accepted":  # a resumed one keeps its step
            self._update(task_id, step="started")

    def delivered(self, task_id: str, session_id: str, cwd: str, work_item_key: str) -> None:
        self._update(task_id, step="delivered", session_id=session_id, cwd=cwd,
                     work_item_key=work_item_key)

    def hold(self, task_id: str, *, since: float, inbox_item_id: Optional[str] = None,
             answered: bool = False, **extra) -> None:
        """The dispatch waits for its task's working session, open in Claude Code. ``extra``: the
        task and session it waits for, and the owner's answer when it came before the wait resumed."""
        self._update(task_id, held={"since": since, "inbox_item_id": inbox_item_id, "answered": answered, **extra})

    def _update(self, task_id: str, **fields) -> None:
        entry = self._entries.get(task_id)
        if entry is not None:
            entry.update(fields)
            self._save()

    def done(self, task_id: str) -> None:
        if self._entries.pop(task_id, None) is not None:
            self._save()

    def get(self, task_id: str) -> Optional[dict]:
        return self._entries.get(task_id)

    def entries(self) -> list[tuple[str, dict]]:
        """Oldest first, so a restart finishes them in the order they came."""
        return sorted(self._entries.items(), key=lambda kv: float(kv[1].get("accepted_at") or 0))
