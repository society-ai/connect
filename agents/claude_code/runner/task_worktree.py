"""A git worktree per task session (Society AI company-lab G11).

Several agents, or several task sessions of one agent, pointed at the same
repository used to edit one working tree and one index at once: index.lock
errors and branches switched under each other. A task session whose work
folder is in a git repository now gets its own worktree, on a branch named
after the task (``task/<identifier>``), under
``<Society AI folder>/.worktrees/<agent>/<task>/<repo>``. Outside the
repository, so the owner's checkout never shows it as untracked files.

A second session on the same task (its reviewer) finds the branch checked out
in the first one's worktree, and gets a detached copy of the branch instead:
it sees the work and cannot move the branch. Each time it is used again (a
re-review after a rejection) the copy moves to the branch's latest commit,
unless it holds changes of its own, which are never thrown away.

A new task branch starts from the commit the repository's own checkout is on.
Agents whose work folders are different clones do not share branches: one
sees another's task branch only once it is pushed and fetched.

When the task is finished the worktree is removed, the branch kept. A worktree
with uncommitted changes, or a detached one holding commits no branch has, is
kept: nothing is ever lost.
"""

from __future__ import annotations

import logging
import os
import pathlib
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Optional

from core import folders

logger = logging.getLogger(__name__)

WORKTREES_DIRNAME = ".worktrees"
# Board task statuses after which its worktree goes.
FINISHED_STATUSES = frozenset({"done", "cancelled", "failed"})
GIT_TIMEOUT_S = 60
# Concurrent `git worktree add` calls in one repository can meet on a ref lock.
ADD_ATTEMPTS = 3


@dataclass
class TaskWorktree:
    path: str        # the folder the session works in (the worktree, or the work folder's place in it)
    root: str        # the worktree's top
    repo: str        # the repository it belongs to
    branch: str
    detached: bool   # a copy of the branch held by another session
    # A detached copy left at an older commit than the branch: it holds changes of its own.
    behind: bool = False


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", cwd, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def repo_top(path: str) -> Optional[str]:
    """The top of the git working tree holding ``path``, or None outside one."""
    if not path or not os.path.isdir(path):
        return None
    try:
        out = _git(path, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):
        return None
    top = out.stdout.strip()
    return top if out.returncode == 0 and top else None


def branch_name(task_key: str) -> str:
    """task/<identifier>: a valid branch name whatever the identifier holds."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", task_key or "").strip("-.") or "task"
    return f"task/{safe}"


def worktree_root(persona: str, task_key: str, repo: str) -> pathlib.Path:
    return (folders.society_ai_home() / WORKTREES_DIRNAME / folders.folder_name(persona, "agent")
            / folders.folder_name(task_key, "task") / folders.folder_name(os.path.basename(repo), "repo"))


def _is_worktree_of(root: pathlib.Path, repo: str) -> bool:
    if not root.is_dir():
        return False
    top = repo_top(str(root))
    if not top or os.path.realpath(top) != os.path.realpath(str(root)):
        return False
    mine = _git(str(root), "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    theirs = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return bool(mine) and os.path.realpath(mine) == os.path.realpath(theirs)


def _add(repo: str, *args: str) -> subprocess.CompletedProcess:
    out = _git(repo, "worktree", "add", *args)
    for attempt in range(1, ADD_ATTEMPTS):
        if out.returncode == 0 or ".lock" not in out.stderr:
            break
        time.sleep(0.3 * attempt)
        out = _git(repo, "worktree", "add", *args)
    return out


def ensure(work_dir: str, persona: str, task_key: str) -> Optional[TaskWorktree]:
    """This task's worktree of the repository holding ``work_dir``, made if needed. None when
    ``work_dir`` is not in a repository or git refuses (the session then works in ``work_dir``)."""
    repo = repo_top(work_dir)
    if not repo:
        return None
    rel = os.path.relpath(os.path.realpath(work_dir), os.path.realpath(repo))
    root = worktree_root(persona, task_key, repo)
    branch = branch_name(task_key)
    path = str(root if rel == "." else root / rel)
    try:
        if _is_worktree_of(root, repo):
            head = _git(str(root), "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
            if head == branch:
                return TaskWorktree(path, str(root), repo, branch, detached=False)
            return TaskWorktree(path, str(root), repo, branch, detached=True,
                                behind=not _to_branch_tip(str(root), branch))
        if root.exists() and not any(root.iterdir()):
            root.rmdir()
        root.parent.mkdir(parents=True, exist_ok=True)
        has_branch = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
        detached = False
        if has_branch:
            out = _add(repo, str(root), branch)
            if out.returncode != 0:
                # Checked out by another session of this task: a detached copy of it.
                out = _add(repo, "--detach", str(root), branch)
                detached = out.returncode == 0
        else:
            out = _add(repo, "-b", branch, str(root), "HEAD")
        if out.returncode != 0:
            logger.warning("No worktree for task %s in %s (the session works in %s): %s",
                           task_key, repo, work_dir, out.stderr.strip()[:300])
            return None
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("No worktree for task %s in %s: %s", task_key, repo, e)
        return None
    logger.info("Task %s works in worktree %s (%s%s)", task_key, root, branch, ", detached" if detached else "")
    return TaskWorktree(path, str(root), repo, branch, detached)


def _to_branch_tip(root: str, branch: str) -> bool:
    """Move a detached copy to the branch's latest commit, so a reviewer reads the work as
    it is now. False (left where it is) when it has uncommitted changes or commits no branch
    has: those are its own and stay."""
    tip = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if tip.returncode != 0 or _git(root, "rev-parse", "HEAD").stdout.strip() == tip.stdout.strip():
        return True
    if _git(root, "status", "--porcelain").stdout.strip():
        logger.info("Copy %s not moved to %s: it has uncommitted changes", root, branch)
        return False
    if not _git(root, "for-each-ref", "--contains", "HEAD", "refs/heads").stdout.strip():
        logger.info("Copy %s not moved to %s: its commits are on no branch", root, branch)
        return False
    out = _git(root, "checkout", "--quiet", "--detach", f"refs/heads/{branch}")
    if out.returncode != 0:
        logger.warning("Copy %s not moved to %s: %s", root, branch, out.stderr.strip()[:300])
    return out.returncode == 0


def release(root: str, repo: str) -> bool:
    """Remove a finished task's worktree, keeping its branch. False (kept) when it holds
    uncommitted changes, or a detached head with commits no branch has."""
    if not root or not os.path.isdir(root):
        return True
    try:
        if _git(root, "status", "--porcelain").stdout.strip():
            logger.info("Keeping worktree %s: it has uncommitted changes", root)
            return False
        on_branch = _git(root, "symbolic-ref", "--quiet", "HEAD").returncode == 0
        if not on_branch and not _git(root, "for-each-ref", "--contains", "HEAD", "refs/heads").stdout.strip():
            logger.info("Keeping worktree %s: its detached commits are on no branch", root)
            return False
        out = _git(repo, "worktree", "remove", root)
        if out.returncode != 0:
            logger.warning("Could not remove worktree %s: %s", root, out.stderr.strip()[:300])
            return False
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("Could not remove worktree %s: %s", root, e)
        return False
    # The empty <task> folder above it.
    parent = pathlib.Path(root).parent
    if parent.is_dir() and not any(parent.iterdir()):
        shutil.rmtree(parent, ignore_errors=True)
    logger.info("Removed the worktree of a finished task: %s", root)
    return True
