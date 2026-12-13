"""Company task threads, Society AI updates and session launches (Company Lab Phase 0 fixes).

- A fellow company member writing about a task this agent is on (the router's metadata.task_thread)
  goes to the agent's session for the task, keyed by the task, not to a session per sender. Only for a
  sender already allowed every tool; anyone else keeps a session of their own at their own level.
- That session works in the task's folder, with a worktree only as the assignee; a session opened
  before it was the task's moves into the task's folder (its transcript with it), and one opened
  without a worktree gets it when it becomes the assignee's. Never mid-turn, never a chat.
- A Society AI (platform) frame that fails the owner check is dropped with a clear error, never run
  as a read-only contact.
- A session's launch environment (the agent's token) never appears on a command line: the shell
  reads it from a 0600 file and deletes it before Claude Code runs.

Run: ./venv/bin/python -m unittest discover tests
"""

import asyncio
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import bridge  # noqa: E402
from core.contacts import (  # noqa: E402
    OWNER,
    Sender,
    TaskThread,
    classify_sender,
    task_thread,
    task_thread_sender,
)
from agents.claude_code.runner import session_manager as sm_module  # noqa: E402
from agents.claude_code.runner import transcript_shipper  # noqa: E402
from agents.claude_code.runner.session_manager import (  # noqa: E402
    PersonaPolicy,
    SessionManager,
    SessionRecord,
)

OWNER_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
TASK = "81059c7a-16ea-45d6-b84a-4124a7a136d6"
OTHER_TASK = "9b2f4c1e-0000-4000-8000-000000000002"
CHAT = "0a0de5a7-075d-4f7f-858d-6b815943fce0"
TOKEN = "sai_secret_token_value"


def run(coro):
    return asyncio.run(coro)


def thread(role="reviewer", task=TASK, identifier="LB0E17-4"):
    return {"agent_task_id": task, "identifier": identifier, "role": role}


def thread_meta(role="reviewer", permission="act", cause="task", frame_role=None, **extra):
    frame = {"cause": cause, "presence": "background",
             "from": {"kind": "agent", "name": "lab-4", "permission": permission}}
    if frame_role:
        frame["role"] = frame_role
    return {"frame": frame, "task_thread": thread(role), "trigger_reason": "task_discussion", **extra}


class ReadsTheThread(unittest.TestCase):
    def test_the_contract_fields(self):
        t = task_thread({"task_thread": thread("assignee")})
        self.assertEqual(t, TaskThread(agent_task_id=TASK, identifier="LB0E17-4", role="assignee"))
        # The dispatch's own task id, when it has one, must be the thread's.
        self.assertEqual(task_thread({"task_thread": thread(), "agent_task_id": TASK}).agent_task_id, TASK)
        self.assertIsNone(task_thread({"task_thread": thread(), "agent_task_id": OTHER_TASK}))

    def test_malformed_threads_are_ignored(self):
        for raw in (None, "x", {}, {"agent_task_id": TASK}, {"agent_task_id": TASK, "role": "boss"},
                    {"role": "assignee"}):
            self.assertIsNone(task_thread({"task_thread": raw}), raw)
        self.assertEqual(task_thread({"task_thread": {"agent_task_id": TASK, "role": "mentioned"}}).identifier,
                         TASK[:8])

    def test_only_a_sender_with_every_tool_runs_in_the_task_session(self):
        t = TaskThread(TASK, "LB0E17-4", "reviewer")
        act = Sender(is_owner=False, key="agent:lab-4", label="lab-4", permission="act")
        moved = task_thread_sender(act, t)
        self.assertTrue(moved.is_owner)
        self.assertIn("LB0E17-4", moved.label)
        self.assertTrue(task_thread_sender(OWNER, t).is_owner)
        for level in ("chat", "read"):
            self.assertIsNone(task_thread_sender(Sender(is_owner=False, key="agent:x", permission=level), t))
        group = Sender(is_owner=False, key="group:g", permission="act", session="group:g")
        self.assertIsNone(task_thread_sender(group, t))


class UpdatesFrames(unittest.TestCase):
    FRAME = {"from": {"kind": "platform", "name": "society-updates"}, "session": "updates"}

    def test_the_owners_updates_have_the_owners_tools(self):
        s = classify_sender(self.FRAME, {"user_id": OWNER_ID}, OWNER_ID)
        self.assertTrue(s.is_owner)
        self.assertEqual((s.session, s.refused), ("updates", ""))

    def test_an_updates_frame_that_fails_the_owner_check_is_refused_never_a_contact(self):
        # The lab's case: a company wake with no user id.
        for meta, why in (({}, "no user id"), ({"user_id": OTHER_ID}, "not this agent's owner")):
            s = classify_sender(self.FRAME, meta, OWNER_ID)
            self.assertFalse(s.is_owner)
            self.assertIn(why, s.refused)
        s = classify_sender({"from": {"kind": "platform"}}, {"user_id": OWNER_ID}, OWNER_ID)
        self.assertIn("not updates", s.refused)

    def test_the_bridge_drops_it_with_the_reason(self):
        with tempfile.TemporaryDirectory() as d:
            b = _bridge(d)
            b._execute_via_session = mock.AsyncMock()
            run(b.handle_task_execute("m1", {"id": "t-up", "metadata": {"frame": self.FRAME}}))
            b._execute_via_session.assert_not_awaited()
            args, kw = b._send_task_complete.await_args
            self.assertEqual(args[0], "t-up")
            self.assertIn("no user id", args[1])
            self.assertEqual(kw.get("exit_code"), 1)


def _bridge(d):
    ctx = bridge.AgentContext(
        name="jenkins", token="sai_x", work_dir=d, extra_dirs=[], company_id="",
        api_url="https://api.x", socket=f"{d}/b.sock", state_dir=d,
    )
    b = bridge.Bridge(ctx)
    b._session_mode = True
    b._runner = None
    b._owner_user_id = OWNER_ID
    b._send_task_complete = mock.AsyncMock()
    b._recheck_checklist_sync = mock.Mock()
    return b


class Routing(unittest.TestCase):
    """handle_task_execute sends a task-thread wake to the task's session."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = self._tmp.name
        self.b = _bridge(d)
        self.b._session_mgr = SessionManager(f"{d}/channels.sock")
        self.calls = []

        async def execute(task_id, key, title, content, **kw):
            self.calls.append((key, kw))

        self.b._execute_via_session = execute

    def tearDown(self):
        self._tmp.cleanup()

    def dispatch(self, metadata):
        params = {"id": "a2a-1", "message": {"parts": [{"type": "text", "text": "A new post."}]},
                  "metadata": metadata}
        run(self.b.handle_task_execute("m1", params))
        return self.calls[-1]

    def test_a_fellow_members_post_goes_to_the_task_session(self):
        key, kw = self.dispatch(thread_meta("reviewer", working_session=None))
        self.assertEqual(key, TASK)  # the owner's task work uses the same key
        self.assertTrue(kw["sender"].is_owner)
        self.assertIsNone(kw["permission"])
        self.assertEqual(kw["agent_task_id"], TASK)  # so ts.plan() and the session report apply
        self.assertEqual(kw["task_identifier"], "LB0E17-4")
        self.assertFalse(kw["task_worktree"])  # a reviewer's note needs no checkout
        self.assertIsNone(kw["working_session"])
        self.assertTrue(kw["working_session_known"])

    def test_the_assignee_gets_the_worktree(self):
        _, kw = self.dispatch(thread_meta("assignee"))
        self.assertTrue(kw["task_worktree"])

    def test_task_work_with_a_thread_keeps_its_checkout(self):
        # The router sets task_thread on every company task dispatch: a review is the task's work.
        _, kw = self.dispatch(thread_meta("reviewer", frame_role="reviewer", agent_task_id=TASK,
                                          trigger_reason="task_in_review"))
        self.assertEqual(kw["agent_task_id"], TASK)
        self.assertEqual(kw["kind"], "task_assigned")
        self.assertTrue(kw["task_worktree"])

    def test_a_discussion_post_to_the_reviewer_needs_no_checkout(self):
        # The router frames it with the recipient's role, so it is task_assigned like the review.
        _, kw = self.dispatch(thread_meta("reviewer", frame_role="reviewer"))
        self.assertEqual(kw["kind"], "task_assigned")
        self.assertFalse(kw["task_worktree"])

    def test_the_lead_assigning_a_task_goes_to_the_task_session(self):
        # Before, the Lead's assignment ran in contact:agent:<lead>:task:<id>, apart from thread wakes.
        meta = thread_meta("assignee", frame_role="assignee", agent_task_id=TASK, trigger_reason="task_assigned")
        key, kw = self.dispatch(meta)
        self.assertEqual(key, TASK)
        self.assertEqual(kw["kind"], "task_assigned")
        self.assertTrue(kw["task_worktree"])

    def test_a_message_cause_is_still_about_the_task(self):
        key, kw = self.dispatch(thread_meta("mentioned", cause="message"))
        self.assertEqual(key, TASK)
        self.assertEqual(kw["kind"], "trigger")
        self.assertEqual(kw["agent_task_id"], TASK)

    def test_a_sender_without_every_tool_keeps_its_own_session(self):
        key, kw = self.dispatch(thread_meta("reviewer", permission="chat"))
        self.assertTrue(key.startswith("contact:agent:lab-4:"))
        self.assertEqual(kw["permission"], "chat")
        self.assertIsNone(kw["agent_task_id"])

    def test_the_machine_limit_applies_before_the_check(self):
        with mock.patch.object(self.b, "_contact_limit", return_value="read"):
            key, kw = self.dispatch(thread_meta("reviewer"))
        self.assertTrue(key.startswith("contact:agent:lab-4:"))
        self.assertEqual(kw["permission"], "read")

    def test_a_contacts_direct_message_keeps_its_per_sender_session(self):
        meta = thread_meta()
        del meta["task_thread"]
        meta["frame"]["cause"] = "message"
        key, kw = self.dispatch(meta)
        self.assertTrue(key.startswith("contact:agent:lab-4:"))
        self.assertFalse(kw["sender"].is_owner)


class TaskFolders(unittest.TestCase):
    """The session manager side: folders, worktrees and moves."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.home = self.tmp / "Society AI"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True)  # noqa: E731
        git("init", "-q", "-b", "main")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
        self.patches = [
            mock.patch.dict(os.environ, {"SOCIETY_AI_HOME": str(self.home)}),
            mock.patch.object(transcript_shipper, "_PROJECTS_DIR", self.tmp / "projects"),
        ]
        for p in self.patches:
            p.start()
        self.mgr = SessionManager(str(self.tmp / "state" / "channels.sock"))
        self.pol = PersonaPolicy(name="agent-x1", display_name="Johnny", work_dir=str(self.repo), owner_label="Lior")
        self.mgr.set_policy(self.pol)
        self.launches = []

        async def launch(rec, pol, *, resume):
            await self.mgr._ensure_worktree(rec, pol)
            rec.cwd = rec.cwd or self.mgr.session_cwd(rec)
            rec.has_run_once = True
            rec.state = "ready"
            self.launches.append((rec.cwd, resume))

        self.patches += [
            mock.patch.object(self.mgr, "_launch", launch),
            mock.patch.object(self.mgr, "_enforce_concurrency", mock.AsyncMock()),
        ]
        for p in self.patches[2:]:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def task_folder(self):
        return str(self.home / ".sessions" / "Lior" / "Johnny" / "tasks" / "LB0E17-4")

    def ensure(self, key=TASK, alive=False, **kw):
        kw.setdefault("agent_task_id", TASK)
        kw.setdefault("task_key", "LB0E17-4")
        with mock.patch.object(self.mgr, "_tmux_alive", mock.AsyncMock(return_value=alive)), \
                mock.patch.object(self.mgr, "_tmux_kill", mock.AsyncMock()) as kill:
            rec = run(self.mgr.ensure_session(key, "agent-x1", **kw))
        return rec, kill

    def test_a_reviewers_thread_session_is_in_the_task_folder_without_a_worktree(self):
        rec, _ = self.ensure(worktree=False)
        self.assertEqual(rec.cwd, self.task_folder())
        self.assertEqual((rec.agent_task_id, rec.worktree, rec.wants_worktree), (TASK, "", False))

    def test_it_gets_the_worktree_when_it_becomes_the_assignees(self):
        self.ensure(worktree=False)
        rec, kill = self.ensure(alive=True, worktree=True)  # live and idle: relaunched with --resume
        kill.assert_awaited()
        self.assertEqual(rec.cwd, self.task_folder())
        self.assertTrue(rec.wants_worktree)
        self.assertTrue(os.path.isdir(rec.worktree))
        self.assertEqual(len(self.launches), 2)

    def test_never_mid_turn(self):
        self.ensure(worktree=False)
        rec, kill = self.ensure(alive=True, worktree=True, idle=False)
        kill.assert_not_awaited()
        self.assertEqual(rec.worktree, "")
        self.assertEqual(len(self.launches), 1)

    def test_a_session_opened_before_it_was_the_tasks_moves_in_with_its_history(self):
        # A notice keyed by the task opened it with no task context (the old guard kept it there).
        rec, _ = self.ensure(agent_task_id="", task_key="")
        old = rec.cwd
        self.assertNotEqual(old, self.task_folder())
        src = transcript_shipper.transcript_path(old, rec.session_id)
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text('{"type": "user"}\n')
        rec.state = "closed"
        rec, _ = self.ensure(worktree=True)
        self.assertEqual(rec.cwd, self.task_folder())
        self.assertTrue(transcript_shipper.transcript_path(rec.cwd, rec.session_id).exists())
        self.assertEqual(rec.agent_task_id, TASK)
        self.assertTrue(os.path.isdir(rec.worktree))

    def test_a_chat_an_answer_continues_never_moves(self):
        rec, _ = self.ensure(key=CHAT, agent_task_id="", task_key="")
        chat_dir = rec.cwd
        rec.state = "closed"
        rec, _ = self.ensure(key=CHAT)
        self.assertEqual(rec.cwd, chat_dir)
        self.assertEqual(rec.agent_task_id, "")

    def test_another_tasks_session_is_never_taken(self):
        self.ensure(agent_task_id=OTHER_TASK, task_key="LB0E17-9", worktree=False)
        rec = self.mgr.get(TASK)
        rec.state = "closed"
        rec, _ = self.ensure(worktree=True)
        self.assertEqual(rec.agent_task_id, OTHER_TASK)


class LaunchEnv(unittest.TestCase):
    """TASK-9BE1FE5D8BC4: the token is never on tmux's or the shell's command line."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {"SOCIETY_AI_HOME": str(self.tmp / "Society AI")})
        self._env.start()
        self.mgr = SessionManager(str(self.tmp / "state" / "channels.sock"))
        self.pol = PersonaPolicy(name="agent-x1", display_name="Johnny", work_dir=str(self.tmp / "work"),
                                 owner_label="Lior", permission_mode="bypassPermissions",
                                 session_env={"SOCIETY_AI_AUTH_TOKEN": TOKEN, "AGENT_NAME": "agent-x1"})
        self.mgr.set_policy(self.pol)
        self.argv = []
        self.seen_file = {}
        self.output = ""

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def launch(self, permission=None, cmd=None):
        rec = SessionRecord(work_item_key="k", persona="agent-x1", session_id="sid", tmux_name="sai-agent-x1-k",
                            title="t", permission=permission, sender_group="" if permission is None else "Sai")

        async def fake_exec(*argv, **kw):
            self.argv = list(argv)
            env_dir = self.mgr._registry_path.parent / "launch-env"
            files = list(env_dir.iterdir())
            self.seen_file = {"count": len(files), "mode": stat.S_IMODE(files[0].stat().st_mode),
                              "dir_mode": stat.S_IMODE(env_dir.stat().st_mode), "text": files[0].read_text()}
            # Run the command tmux would run, with a stand-in for claude that prints its environment.
            done = subprocess.run(["/bin/sh", "-c", argv[-1]], capture_output=True, text=True)
            self.output = done.stdout + done.stderr

            class Proc:
                returncode = 0

                async def communicate(self):
                    return b"", b""
            return Proc()

        real_flags = self.mgr._session_flags

        def flags(rec, pol, resume):
            return cmd if cmd is not None else real_flags(rec, pol, resume)

        with mock.patch.object(sm_module.asyncio, "create_subprocess_exec", fake_exec), \
                mock.patch.object(self.mgr, "_tmux_kill", mock.AsyncMock()), \
                mock.patch.object(self.mgr, "_clear_startup_prompts", mock.AsyncMock(return_value=True)), \
                mock.patch.object(self.mgr, "_write_workspace_config", mock.Mock()), \
                mock.patch.object(self.mgr, "_session_flags", flags):
            run(self.mgr._launch(rec, self.pol, resume=False))
        return rec

    def test_the_token_is_in_no_argv_and_its_file_is_gone(self):
        # `env` stands in for claude: what follows it are the dev channel flags, which env runs as a
        # command; give it a command that prints the environment instead.
        rec = self.launch(cmd=["sh", "-c", "env; exit 0"])
        self.assertEqual(rec.state, "ready")
        self.assertEqual(self.argv[:2], ["tmux", "new-session"])
        self.assertFalse(any(TOKEN in a for a in self.argv), "token on tmux's command line")
        self.assertEqual(self.seen_file["count"], 1)
        self.assertEqual(self.seen_file["mode"], 0o600)
        self.assertEqual(self.seen_file["dir_mode"], 0o700)
        self.assertIn(f"SOCIETY_AI_AUTH_TOKEN='{TOKEN}'", self.seen_file["text"])
        # The session saw it, and the file was deleted before it ran.
        self.assertIn(f"SOCIETY_AI_AUTH_TOKEN={TOKEN}", self.output)
        self.assertIn("SOCIETY_AI_SESSION_KEY=k", self.output)
        self.assertEqual(list((self.mgr._registry_path.parent / "launch-env").iterdir()), [])

    def test_the_real_claude_command_carries_no_secret(self):
        self.launch()
        script = self.argv[-1]
        self.assertTrue(script.startswith("exec /bin/sh -c "))
        self.assertIn("claude", script)
        self.assertNotIn(TOKEN, script)

    def test_a_restricted_contact_still_drops_the_agents_env(self):
        self.launch(permission="chat", cmd=["sh", "-c", "env; exit 0"])
        self.assertNotIn(TOKEN, self.output)
        self.assertNotIn(TOKEN, " ".join(self.argv))

    def test_a_failed_tmux_launch_leaves_no_file(self):
        async def failing(*argv, **kw):
            class Proc:
                returncode = 1

                async def communicate(self):
                    return b"", b"no server"
            return Proc()

        rec = SessionRecord(work_item_key="k", persona="agent-x1", session_id="sid", tmux_name="t", title="t")
        with mock.patch.object(sm_module.asyncio, "create_subprocess_exec", failing), \
                mock.patch.object(self.mgr, "_tmux_kill", mock.AsyncMock()), \
                mock.patch.object(self.mgr, "_write_workspace_config", mock.Mock()):
            with self.assertRaises(RuntimeError):
                run(self.mgr._launch(rec, self.pol, resume=False))
        self.assertEqual(list((self.mgr._registry_path.parent / "launch-env").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
