"""Where a task's code stands in one folder (Society AI SAI-54).

After each turn of a task session the bridge reads git in the session's
working folder (the task's worktree, or the folder of the owner's linked
Claude Code session) and reports it on the task. What leaves the machine is
only this: the remote's owner/name (never a path), the branch, a state, how
many commits are ahead, and the short head hash. No paths, no diffs, no file
names.

States, from least to most done:

- ``none``: nothing of its own yet (a clean tree on a fresh branch).
- ``uncommitted``: the working tree has changes (untracked files count).
- ``committed``: commits that are not on the remote yet.
- ``pushed``: every commit is on the remote, not yet on its default branch.
- ``merged``: the branch's commits are on the remote's default branch (also
  when they were replayed there under other hashes).

Read from the local refs only: nothing is fetched, so ``merged`` shows once
the remote's default branch was fetched (the agent's own pushes and pulls do
that). A squash or rebase merge made on GitHub shows as ``pushed``, not
``merged``: the commits on the default branch differ from the branch's. A
branch the remote deleted after it was pushed is ``pushed``, with no count
ahead. When git cannot say, the folder is not reported: never a guess.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import asdict, dataclass
from typing import Optional

GIT_TIMEOUT_S = 15
STATES = ("none", "uncommitted", "committed", "pushed", "merged")

_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
# scp-like: git@github.com:Owner/Name.git
_SCP = re.compile(r"^[^@/\s]+@[^:/\s]+:(?P<path>[^\s]+)$")
# URL: https://host/Owner/Name.git, ssh://git@host:22/group/sub/name.git
_URL = re.compile(r"^(?:https?|ssh|git)://[^/\s]+/(?P<path>[^\s?#]+)")


@dataclass(frozen=True)
class RepoState:
    repo: str                # the remote's owner/name
    branch: Optional[str]    # None: a detached HEAD
    state: str
    ahead: Optional[int]     # commits not on the remote (or, with none tracked, not on its default branch)
    head: Optional[str]      # short hash; None before the first commit

    def report(self) -> dict:
        return asdict(self)


def repo_name(url: str) -> Optional[str]:
    """owner/name from a remote URL, or None for anything else (a local path, a file:// URL)."""
    url = (url or "").strip()
    m = _URL.match(url) or _SCP.match(url)
    if not m:
        return None
    path = m.group("path").strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if not 2 <= len(parts) <= 4 or any(p in (".", "..") or not _SEGMENT.match(p) for p in parts):
        return None
    return "/".join(parts)


def _git(folder: str, *args: str) -> Optional[str]:
    """git's output, or None when it failed. Never takes a lock another git command may need."""
    try:
        out = subprocess.run(
            ["git", "-C", folder, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
            # `git status` refreshes the index under a lock: never contend with the agent's own git.
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _count(folder: str, revs: str) -> Optional[int]:
    out = _git(folder, "rev-list", "--count", revs)
    return int(out) if out is not None and out.isdigit() else None


def _ref(folder: str, ref: str) -> bool:
    return _git(folder, "rev-parse", "--verify", "--quiet", ref) is not None


def read(folder: str) -> Optional[RepoState]:
    """The state of the git repository ``folder`` is in, or None (not a repository, no remote
    with an owner/name, or git could not say)."""
    if not folder or not os.path.isdir(folder) or _git(folder, "rev-parse", "--show-toplevel") is None:
        return None
    branch = _git(folder, "symbolic-ref", "--quiet", "--short", "HEAD")  # None: detached
    remotes = (_git(folder, "remote") or "").split()
    remote = (_git(folder, "config", "--get", f"branch.{branch}.remote") if branch else None) or (
        "origin" if "origin" in remotes else (remotes[0] if len(remotes) == 1 else None))
    if not remote or remote not in remotes:
        return None
    # The URL as configured: never one an insteadOf rewrote into a local path.
    repo = repo_name(_git(folder, "config", "--get", f"remote.{remote}.url") or "")
    if repo is None:
        return None

    head = _git(folder, "rev-parse", "--short=7", "HEAD")
    dirty = bool(_git(folder, "status", "--porcelain", "--untracked-files=normal"))
    if head is None:  # no commit yet
        return RepoState(repo, branch, "uncommitted" if dirty else "none", 0, None)

    # The remote's default branch, as last fetched.
    default = _git(folder, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD")
    if not default:
        default = next((f"refs/remotes/{remote}/{b}" for b in ("main", "master")
                        if _ref(folder, f"refs/remotes/{remote}/{b}")), None)
    # Where the branch is pushed: its upstream, or the remote's branch of the same name.
    upstream = _git(folder, "rev-parse", "--symbolic-full-name", "@{upstream}") if branch else None
    if not upstream and branch and _ref(folder, f"refs/remotes/{remote}/{branch}"):
        upstream = f"refs/remotes/{remote}/{branch}"
    unpushed = _count(folder, f"{upstream}..HEAD") if upstream else None
    # Pushed once, then dropped by the remote: a branch deleted after a merge (GitHub's "delete
    # branch"), then pruned. Its commits were pushed; how many are ahead can no longer be told.
    gone = bool(branch and not upstream and _git(folder, "config", "--get", f"branch.{branch}.merge"))

    if default is None:
        if gone:
            return RepoState(repo, branch, "uncommitted" if dirty else "pushed", None, head)
        if upstream is None or unpushed is None:
            return None  # nothing to measure against
        state = "uncommitted" if dirty else ("committed" if unpushed else "pushed")
        return RepoState(repo, branch, state, unpushed, head)

    # Commits not on the default branch: '+' not there, '-' there under another hash (replayed).
    cherry = _git(folder, "cherry", default, "HEAD")
    if cherry is None:
        return None
    lines = [ln for ln in cherry.splitlines() if ln[:1] in "+-"]
    own_left = sum(1 for ln in lines if ln.startswith("+"))
    replayed = len(lines) - own_left
    ahead = None if gone else (unpushed if unpushed is not None else own_left)
    if dirty:
        return RepoState(repo, branch, "uncommitted", ahead, head)
    if own_left:
        # A squash or rebase merge made on the remote put other commits on its default branch:
        # this branch's own still read as not there, so it shows as pushed, not merged.
        if gone:
            return RepoState(repo, branch, "pushed", None, head)
        return RepoState(repo, branch, "pushed" if unpushed == 0 else "committed", ahead, head)
    if replayed or _had_own_commits(folder, branch, default):
        return RepoState(repo, branch, "merged", 0, head)
    return RepoState(repo, branch, "none", 0, head)


def _had_own_commits(folder: str, branch: Optional[str], default: str) -> bool:
    """HEAD is on the default branch: were commits made on this branch (now merged), or is it a
    fresh branch, or one that only caught up with the default branch? Its reflog says what moved
    it. Never true for the default branch itself or a detached HEAD, which have no work of their
    own to have merged."""
    if not branch or default.endswith(f"/{branch}"):
        return False
    moves = _git(folder, "reflog", "show", "--format=%gs", f"refs/heads/{branch}")
    if moves:
        return any(m.startswith(_OWN_WORK) for m in moves.splitlines())
    # No reflog: a branch that was pushed and is now all on the default branch was merged.
    return _git(folder, "config", "--get", f"branch.{branch}.merge") is not None


# Reflog entries that put the branch's own work on it (not a fast-forward to the default branch).
_OWN_WORK = ("commit", "cherry-pick", "revert", "rebase (pick)", "rebase (reword)", "rebase (squash)",
             "rebase (fixup)", "rebase -i (pick)", "am:")
