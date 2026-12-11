"""A task's working session (Society AI SAI-47): where the owner's task work goes.

- The plan: the bridge's own session, another of its sessions, the owner's
  own Claude Code session (closed: one turn in it; open: wait), or a new
  session that replaces it; a new one after the owner unlinked it.
- The owner's session is found by its id under ~/.claude/projects, and its
  folder read from its transcript: no paths travel.
- A dispatch waits while that session is open; after 15 minutes the owner is
  asked once, and approving starts a new session. The wait outlives the
  journal's age limit until the owner answers.
- The session's MCP server names the session and this machine on tool calls,
  never from a wake's or a contact's session and never on the bridge's own calls.
- Review fixes: a missing working session (Society AI could not say) keeps the
  task's session; a contact's session is replaced, never resumed; the owner's
  closed session gets its turn in its own folder only, with this agent's
  permission mode, one turn at a time, and a failed turn is replaced; one inbox
  item per task and session, asked again when asking failed; a waiting dispatch
  is not counted in flight; the owner's answer survives a restart; the task page
  stops saying a dispatch waits once it is over.

Run: ./venv/bin/python -m unittest tests.test_task_sessions
"""

import asyncio
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import bridge, chat_context, task_sessions as ts  # noqa: E402
from core.contacts import OWNER  # noqa: E402
from core.dispatch_journal import DispatchJournal  # noqa: E402
from agents.claude_code.runner.session_manager import SessionManager, SessionRecord  # noqa: E402

SID = "0d6c7a52-1f0b-4a51-9a3e-2b7c0e0f9e11"
TASK = "81059c7a-16ea-45d6-b84a-4124a7a136d6"
HERE = "machine-here"


def run(coro):
    return asyncio.run(coro)


def plan(ws=None, **kw):
    args = dict(own_session_id=None, own_linked=None, ours_key=None, this_machine=HERE,
                open_elsewhere=False, transcript_found=True)
    args.update(kw)
    return ts.plan(ws, **args)


class Plan(unittest.TestCase):
    ws = ts.WorkingSession(SID, HERE)

    def test_no_working_session_runs_the_bridges_own(self):
        self.assertEqual(plan(None), ts.OWN)
        self.assertEqual(plan(None, own_session_id="mine"), ts.OWN)

    def test_after_an_unlink_a_new_session_starts(self):
        self.assertEqual(plan(None, own_session_id="mine", own_linked=True), ts.FRESH)
        # Reported before, though another session was the working one: still a new one.
        self.assertEqual(plan(None, own_session_id="mine", own_linked=False), ts.FRESH)

    def test_when_society_ai_could_not_say_the_tasks_session_is_kept(self):
        self.assertEqual(plan(None, own_session_id="mine", own_linked=True, known=False), ts.OWN)

    def test_a_contacts_session_is_replaced_never_resumed(self):
        self.assertEqual(plan(self.ws, ours_key="contact-key", ours_owner=False), ts.REPLACE)

    def test_its_own_session_is_resumed(self):
        self.assertEqual(plan(self.ws, own_session_id=SID), ts.OWN)

    def test_another_session_of_this_bridge_takes_it(self):
        self.assertEqual(plan(self.ws, own_session_id="mine", ours_key="chat-key"), ts.ALIAS)

    def test_the_owners_closed_session_gets_a_turn(self):
        self.assertEqual(plan(self.ws), ts.ADOPT)

    def test_the_owners_open_session_is_waited_for(self):
        self.assertEqual(plan(self.ws, open_elsewhere=True), ts.HOLD)

    def test_another_machine_or_a_missing_transcript_is_replaced(self):
        self.assertEqual(plan(ts.WorkingSession(SID, "elsewhere")), ts.REPLACE)
        self.assertEqual(plan(self.ws, transcript_found=False), ts.REPLACE)

    def test_the_owners_choice_starts_a_new_one(self):
        self.assertEqual(plan(self.ws, open_elsewhere=True, owner_chose_new=True), ts.FRESH)

    def test_a_malformed_working_session_is_none(self):
        self.assertIsNone(ts.parse({"session_id": "../x y"}))
        self.assertIsNone(ts.parse({"session_id": SID, "runtime": "codex"}))
        self.assertEqual(ts.parse({"session_id": SID, "machine_id": "m"}), ts.WorkingSession(SID, "m"))


class Transcript(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.patch = mock.patch.object(ts, "PROJECTS_DIR", self.root / "projects")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self._tmp.cleanup()

    def test_found_by_id_and_its_folder_read_from_its_entries(self):
        work = self.root / "work"
        work.mkdir()
        folder = self.root / "projects" / "-some-encoded-folder"
        folder.mkdir(parents=True)
        (folder / f"{SID}.jsonl").write_text(
            json.dumps({"type": "summary"}) + "\n" + json.dumps({"type": "user", "cwd": str(work)}) + "\n"
        )
        path = ts.find_transcript(SID)
        self.assertEqual(path, folder / f"{SID}.jsonl")
        self.assertEqual(ts.transcript_cwd(path), str(work))

    def test_none_when_absent_or_not_a_session_id(self):
        self.assertIsNone(ts.find_transcript(SID))
        self.assertIsNone(ts.find_transcript("*"))


class SessionHeaders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        sessions = pathlib.Path(self._tmp.name) / ".claude" / "sessions"
        sessions.mkdir(parents=True)
        (sessions / f"{os.getppid()}.json").write_text(json.dumps({"pid": os.getppid(), "sessionId": SID}))
        self.patches = [
            mock.patch.object(ts, "machine_tag", lambda: HERE),
            mock.patch.dict(os.environ, {"HOME": self._tmp.name}, clear=False),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("SOCIETY_AI_NO_TASK_LINK", None)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def test_a_tool_call_names_the_session_and_the_machine(self):
        token = chat_context.current_tool.set("update_task")
        try:
            self.assertEqual(chat_context.session_headers(),
                             {"X-Society-Session": SID, "X-Society-Machine": HERE})
        finally:
            chat_context.current_tool.reset(token)
        self.assertEqual(chat_context.session_headers(tool_call=True)["X-Society-Session"], SID)

    def test_the_bridges_own_calls_never_do(self):
        self.assertEqual(chat_context.session_headers(), {})

    def test_a_wakes_session_never_does(self):
        os.environ["SOCIETY_AI_NO_TASK_LINK"] = "1"
        self.assertEqual(chat_context.session_headers(tool_call=True), {})


class Folder(unittest.TestCase):
    def test_the_transcript_must_sit_in_its_own_folders_project(self):
        cwd = "/Users/me/Coding/A2A/.claude/worktrees/x"
        here = ts.PROJECTS_DIR / "-Users-me-Coding-A2A--claude-worktrees-x" / f"{SID}.jsonl"
        self.assertTrue(ts.folder_matches(here, cwd))
        elsewhere = ts.PROJECTS_DIR / "-Users-me-Coding-other" / f"{SID}.jsonl"
        self.assertFalse(ts.folder_matches(elsewhere, cwd))
        long = "/" + "a" * 250
        self.assertTrue(ts.folder_matches(ts.PROJECTS_DIR / ("-" + "a" * 199 + "-k3y") / "s.jsonl", long))


class LinkEnv(unittest.TestCase):
    def rec(self, **kw):
        return SessionRecord(work_item_key="k", persona="jenkins", session_id=SID, tmux_name="t", title="x", **kw)

    def test_only_the_owners_own_sessions_name_themselves(self):
        self.assertEqual(SessionManager.task_link_env(self.rec()), {})
        for kw in ({"background": True}, {"permission": "act"}, {"permission": "read"}, {"permission": "chat"}):
            self.assertEqual(SessionManager.task_link_env(self.rec(**kw)), {"SOCIETY_AI_NO_TASK_LINK": "1"}, kw)


class Journal(unittest.TestCase):
    def test_a_held_dispatch_outlives_the_age_limit_until_answered(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dispatches.json")
            j = DispatchJournal(path, max_age_s=60)
            for t in ("held", "answered", "old"):
                j.accept(t, None, {"id": t})
            j.hold("held", since=time.time(), inbox_item_id="item-1")
            j.hold("answered", since=time.time(), inbox_item_id="item-2", answered=True)
            data = json.loads(pathlib.Path(path).read_text())
            for entry in data["dispatches"].values():
                entry["accepted_at"] = time.time() - 3600
            pathlib.Path(path).write_text(json.dumps(data))
            self.assertEqual([t for t, _ in DispatchJournal(path, max_age_s=60).entries()], ["held"])


class Manager(unittest.TestCase):
    def test_a_fresh_start_gives_the_work_item_a_new_session(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = SessionManager(os.path.join(d, "channels.sock"))
            mgr._tmux_kill = mock.AsyncMock()
            rec = SessionRecord(work_item_key=TASK, persona="jenkins", session_id=SID, tmux_name="t",
                                title="x", has_run_once=True, linked=True, cwd=d)
            mgr._sessions[TASK] = rec
            self.assertEqual(mgr.key_for_session(SID), TASK)
            run(mgr.restart_fresh(TASK))
            self.assertNotEqual(rec.session_id, SID)
            self.assertFalse(rec.has_run_once)
            self.assertIsNone(rec.linked)
            self.assertEqual(rec.cwd, d)  # its folder (and worktree) stay
            self.assertIsNone(mgr.key_for_session(SID))


def _bridge(d):
    ctx = bridge.AgentContext(name="jenkins", token="sai_x", work_dir=d, extra_dirs=[], company_id="",
                              api_url="https://api.x", socket=f"{d}/b.sock", state_dir=d)
    b = bridge.Bridge(ctx)
    b._session_mgr = mock.Mock()
    b._session_mgr.key_for_session = mock.Mock(return_value=None)
    b._report_task_session = mock.AsyncMock(return_value=True)
    return b


META = {"working_session": {"session_id": SID, "machine_id": HERE}}
FRAME = {"cause": "task", "role": "assignee", "task_identifier": "SAI-47"}


class Hold(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)
        self.open = True
        self.patches = [
            mock.patch.object(ts, "machine_tag", lambda: HERE),
            mock.patch.object(ts, "find_transcript", lambda sid: pathlib.Path("/x.jsonl")),
            mock.patch.object(ts, "HOLD_POLL_S", 0.01),
            mock.patch("agents.claude_code.runner.session_tracker.running_session",
                       lambda sid: {"name": "my work"} if self.open else None),
        ]
        for p in self.patches:
            p.start()
        self.b._journal.accept("t1", None, {"id": "t1"})

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def test_it_waits_while_the_session_is_open_and_delivers_once_it_closes(self):
        async def go():
            hold = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
            await asyncio.sleep(0.05)
            self.assertFalse(hold.done())
            self.b._report_task_session.assert_awaited_once_with(TASK, SID, waiting=True)
            self.open = False
            return await asyncio.wait_for(hold, 1)

        self.assertFalse(run(go()))

    def test_after_15_minutes_the_owner_is_asked_once_and_approving_starts_a_new_session(self):
        self.b._ask_owner_about_hold = mock.AsyncMock(return_value="item-1")

        async def go():
            with mock.patch.object(ts, "HOLD_ASK_S", 0):
                hold = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
                await asyncio.sleep(0.05)
                self.assertEqual(self.b._journal.get("t1")["held"]["inbox_item_id"], "item-1")
                answer = {"trigger_reason": "inbox_responded", "inbox_item_id": "item-1",
                          "inbox_response": "approved"}
                self.assertTrue(self.b._take_hold_answer(answer))
                return await asyncio.wait_for(hold, 1)

        self.assertEqual(run(go()), ts.FRESH)
        self.b._ask_owner_about_hold.assert_awaited_once()

    def test_two_dispatches_share_one_item_and_only_the_first_starts_the_new_session(self):
        self.b._ask_owner_about_hold = mock.AsyncMock(return_value="item-1")
        self.b._journal.accept("t2", None, {"id": "t2"})

        async def go():
            with mock.patch.object(ts, "HOLD_ASK_S", 0):
                a = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
                await asyncio.sleep(0.05)
                b = asyncio.create_task(self.b._hold_for_working_session("t2", META, TASK, FRAME))
                await asyncio.sleep(0.05)
                self.assertEqual(self.b._journal.get("t2")["held"]["inbox_item_id"], "item-1")
                self.b._take_hold_answer({"trigger_reason": "inbox_responded", "inbox_item_id": "item-1",
                                          "inbox_response": "approved"})
                return sorted([await asyncio.wait_for(a, 1), await asyncio.wait_for(b, 1)])

        self.assertEqual(run(go()), sorted([ts.FRESH, ts.REPLACE]))
        self.b._ask_owner_about_hold.assert_awaited_once()

    def test_asking_again_when_asking_failed(self):
        self.b._ask_owner_about_hold = mock.AsyncMock(side_effect=[None, "item-2"])

        async def go():
            with mock.patch.object(ts, "HOLD_ASK_S", 0), mock.patch.object(ts, "HOLD_ASK_RETRY_S", 0.02):
                hold = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
                await asyncio.sleep(0.1)
                self.assertEqual(self.b._journal.get("t1")["held"]["inbox_item_id"], "item-2")
                self.open = False
                return await asyncio.wait_for(hold, 1)

        self.assertIsNone(run(go()))
        self.assertEqual(self.b._ask_owner_about_hold.await_count, 2)

    def test_a_waiting_dispatch_is_not_in_flight(self):
        self.b._inflight_dispatches = 1
        self.b._pending_update = {"latest_version": "9", "reason": "x"}
        self.b._start_pending_update = mock.Mock()

        async def go():
            hold = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
            await asyncio.sleep(0.05)
            self.assertEqual(self.b._inflight_dispatches, 0)
            self.b._start_pending_update.assert_called_once()
            self.open = False
            await asyncio.wait_for(hold, 1)

        run(go())
        self.assertEqual(self.b._inflight_dispatches, 1)

    def test_an_answer_before_the_wait_resumes_is_kept(self):
        # After a restart the owner's answer can come before the resumed dispatch reaches its wait.
        self.b._journal.hold("t1", since=time.time() - 3600, inbox_item_id="item-1",
                             agent_task_id=TASK, session_id=SID)
        self.assertTrue(self.b._take_hold_answer({"trigger_reason": "inbox_responded", "inbox_item_id": "item-1",
                                                  "inbox_response": "approved"}))
        self.assertEqual(run(self.b._hold_for_working_session("t1", META, TASK, FRAME)), ts.FRESH)

    def test_the_page_stops_saying_it_waits_once_the_dispatch_is_over(self):
        async def go():
            hold = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
            await asyncio.sleep(0.05)
            self.open = False
            await asyncio.wait_for(hold, 1)
            self.b._finish_dispatch("t1")  # failed or dropped after the wait
            await asyncio.sleep(0)

        run(go())
        self.b._report_task_session.assert_any_await(TASK, SID, waiting=False)

    def test_rejecting_keeps_waiting_and_ends_the_exemption(self):
        self.b._ask_owner_about_hold = mock.AsyncMock(return_value="item-1")

        async def go():
            with mock.patch.object(ts, "HOLD_ASK_S", 0):
                hold = asyncio.create_task(self.b._hold_for_working_session("t1", META, TASK, FRAME))
                await asyncio.sleep(0.05)
                self.b._take_hold_answer({"trigger_reason": "inbox_responded", "inbox_item_id": "item-1",
                                          "inbox_response": "rejected"})
                await asyncio.sleep(0.05)
                self.assertFalse(hold.done())
                self.assertTrue(self.b._journal.get("t1")["held"]["answered"])
                self.open = False
                return await asyncio.wait_for(hold, 1)

        self.assertFalse(run(go()))
        self.b._ask_owner_about_hold.assert_awaited_once()

    def test_no_wait_for_its_own_session_another_machine_or_a_closed_one(self):
        self.b._session_mgr.key_for_session = mock.Mock(return_value="chat-key")
        self.assertIsNone(run(self.b._hold_for_working_session("t1", META, TASK, FRAME)))
        self.b._session_mgr.key_for_session = mock.Mock(return_value=None)
        other = {"working_session": {"session_id": SID, "machine_id": "elsewhere"}}
        self.assertFalse(run(self.b._hold_for_working_session("t1", other, TASK, FRAME)))
        self.open = False
        self.assertFalse(run(self.b._hold_for_working_session("t1", META, TASK, FRAME)))
        self.b._report_task_session.assert_not_awaited()

    def test_an_unrelated_inbox_answer_is_not_taken(self):
        self.assertFalse(self.b._take_hold_answer({"trigger_reason": "inbox_responded", "inbox_item_id": "x"}))


class Route(unittest.TestCase):
    """_execute_via_session picks the session from the plan and reports it after delivery."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.b = _bridge(self._tmp.name)
        self.b._send_task_complete = mock.AsyncMock()
        self.patches = [
            mock.patch.object(ts, "machine_tag", lambda: HERE),
            mock.patch("agents.claude_code.runner.session_tracker.running_session", lambda sid: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def dispatch(self, **kw):
        return run(self.b._execute_via_session(
            "t1", TASK, "title", "Do the work", kind="task_assigned", sender=OWNER, agent_task_id=TASK,
            history_through="2026-12-06T13:00:00+00:00", **kw,
        ))

    def owner_session(self, ask, *, folder=None):
        work = pathlib.Path(self._tmp.name) / "work"
        work.mkdir(exist_ok=True)
        transcript = ts.PROJECTS_DIR / (folder or ts.project_dir_name(str(work))) / f"{SID}.jsonl"
        self.b._session_mgr.get = mock.Mock(return_value=None)
        self.b._session_mgr.resolve = mock.Mock(side_effect=lambda k: k)
        self.b._session_mgr.owner_permission_mode = mock.Mock(return_value="bypassPermissions")
        with mock.patch.object(ts, "find_transcript", lambda sid: transcript), \
                mock.patch.object(ts, "transcript_cwd", lambda path: str(work)), \
                mock.patch("agents.claude_code.runner.direct_reply.ask_closed_session", ask):
            self.dispatch(working_session={"session_id": SID, "machine_id": HERE}, working_session_known=True)
        return work

    def test_the_owners_closed_session_gets_one_turn_in_its_own_folder(self):
        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=AssertionError("no launch"))
        ask = mock.AsyncMock(return_value="Done.")
        work = self.owner_session(ask)
        session, content, mode, _ = ask.await_args.args
        # This agent's own permission mode, not the session's.
        self.assertEqual((session.session_id, session.cwd, content, mode),
                         (SID, str(work), "Do the work", "bypassPermissions"))
        self.b._report_task_session.assert_awaited_once_with(
            TASK, SID, delivered_through="2026-12-06T13:00:00+00:00")
        self.b._send_task_complete.assert_awaited_once_with("t1", "Done.")

    def test_a_transcript_outside_its_folders_project_is_replaced_not_resumed(self):
        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        ask = mock.AsyncMock(return_value="Done.")
        self.owner_session(ask, folder="-Users-someone-else")
        ask.assert_not_awaited()
        self.assertEqual(self.b._session_mgr.ensure_session.await_args.args[0], TASK)

    def test_a_comment_on_the_task_goes_to_its_working_session_and_reports_delivery(self):
        # Society AI's task model A3: not a background turn in the bridge's own session.
        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=AssertionError("no launch"))
        ask = mock.AsyncMock(return_value="Read it.")
        work = pathlib.Path(self._tmp.name) / "work"
        work.mkdir(exist_ok=True)
        transcript = ts.PROJECTS_DIR / ts.project_dir_name(str(work)) / f"{SID}.jsonl"
        self.b._session_mgr.get = mock.Mock(return_value=None)
        self.b._session_mgr.resolve = mock.Mock(side_effect=lambda k: k)
        self.b._session_mgr.owner_permission_mode = mock.Mock(return_value="default")
        with mock.patch.object(ts, "find_transcript", lambda sid: transcript), \
                mock.patch.object(ts, "transcript_cwd", lambda path: str(work)), \
                mock.patch("agents.claude_code.runner.direct_reply.ask_closed_session", ask):
            run(self.b._execute_via_session(
                "t1", TASK, "title", "New comment from Lior", kind="trigger", sender=OWNER, agent_task_id=TASK,
                history_through="2026-12-06T13:00:00+00:00",
                working_session={"session_id": SID, "machine_id": HERE}, working_session_known=True,
            ))
        self.assertEqual(ask.await_args.args[1], "New comment from Lior")
        self.b._report_task_session.assert_awaited_once_with(
            TASK, SID, delivered_through="2026-12-06T13:00:00+00:00")

    def test_a_failed_turn_in_the_owners_session_falls_back_to_a_new_one(self):
        from agents.claude_code.runner import direct_reply as dr

        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        self.owner_session(mock.AsyncMock(side_effect=dr.DirectReplyError("timed out")))
        self.assertEqual(self.b._session_mgr.ensure_session.await_args.args[0], TASK)
        # The dispatch is not failed on the turn: it goes on in the new session.
        self.assertNotIn("timed out", str(self.b._send_task_complete.await_args_list))

    def test_one_turn_at_a_time_in_an_owners_session(self):
        from agents.claude_code.runner import direct_reply as dr

        running = []

        async def ask(session, content, mode, timeout):
            running.append(1)
            self.assertEqual(len(running), 1)
            await asyncio.sleep(0.02)
            running.pop()
            return "ok"

        async def go():
            ws = ts.WorkingSession(SID, HERE)
            self.b._session_mgr.owner_permission_mode = mock.Mock(return_value="default")
            with mock.patch.object(dr, "ask_closed_session", ask):
                return await asyncio.gather(*(
                    self.b._task_turn_in_owner_session(t, TASK, ws, self._tmp.name, "x", None) for t in ("a", "b")
                ))

        self.assertEqual(run(go()), [True, True])

    def test_after_an_unlink_the_work_item_starts_a_new_session(self):
        own = SessionRecord(work_item_key=TASK, persona="jenkins", session_id="mine", tmux_name="t",
                            title="x", linked=True)
        self.b._session_mgr.get = mock.Mock(return_value=own)
        self.b._session_mgr.resolve = mock.Mock(side_effect=lambda k: k)
        self.b._session_mgr.restart_fresh = mock.AsyncMock()
        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        self.b._session_mgr.unalias = mock.Mock()
        self.dispatch(working_session=None, working_session_known=True)
        self.b._session_mgr.restart_fresh.assert_awaited_once_with(TASK)
        self.b._session_mgr.unalias.assert_called_once_with(TASK)

    def test_without_word_from_society_ai_the_tasks_session_is_kept(self):
        own = SessionRecord(work_item_key=TASK, persona="jenkins", session_id="mine", tmux_name="t",
                            title="x", linked=True)
        self.b._session_mgr.get = mock.Mock(return_value=own)
        self.b._session_mgr.resolve = mock.Mock(side_effect=lambda k: k)
        self.b._session_mgr.restart_fresh = mock.AsyncMock()
        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        self.dispatch(working_session=None, working_session_known=False)
        self.b._session_mgr.restart_fresh.assert_not_awaited()
        self.assertEqual(self.b._session_mgr.ensure_session.await_args.args[0], TASK)

    def other_session(self, permission):
        other = SessionRecord(work_item_key="chat-key", persona="jenkins", session_id=SID, tmux_name="t",
                              title="x", permission=permission)
        self.b._session_mgr.get = mock.Mock(side_effect=lambda k: other if k == "chat-key" else None)
        self.b._session_mgr.resolve = mock.Mock(side_effect=lambda k: k)
        self.b._session_mgr.key_for_session = mock.Mock(return_value="chat-key")
        self.b._session_mgr.ensure_session = mock.AsyncMock(side_effect=RuntimeError("stop here"))
        self.dispatch(working_session={"session_id": SID, "machine_id": HERE}, working_session_known=True)
        return self.b._session_mgr.ensure_session.await_args

    def test_another_session_of_this_bridge_takes_the_work(self):
        self.assertEqual(self.other_session(None).args[0], "chat-key")

    def test_a_contacts_session_never_takes_the_owners_work(self):
        call = self.other_session("act")
        self.assertEqual(call.args[0], TASK)
        self.assertIsNone(call.kwargs["permission"])


if __name__ == "__main__":
    unittest.main()


class ReachesTaskContext(unittest.TestCase):
    """Which owner dispatches about a task go to its working session (task model A3)."""

    def test_the_tasks_work_and_what_happens_on_it(self):
        for role in ("assignee", "reviewer", None):
            self.assertTrue(bridge._reaches_task_context({"cause": "task", "role": role}, {}), role)

    def test_an_answer_about_the_task(self):
        self.assertTrue(bridge._reaches_task_context({"cause": "inbox"}, {"agent_task_id": TASK}))
        self.assertFalse(bridge._reaches_task_context({"cause": "inbox"}, {}))

    def test_not_open_work_nor_a_former_assignee(self):
        for role in ("pool", "former_assignee"):
            self.assertFalse(bridge._reaches_task_context({"cause": "task", "role": role}, {}), role)
        self.assertFalse(bridge._reaches_task_context({"cause": "message"}, {"agent_task_id": TASK}))


class RuntimeCalls(unittest.TestCase):
    """The bridge's own reads and reports say they are housekeeping (task model D7): Society AI
    never counts them as the agent's activity on the task."""

    def test_status_read_and_session_report_carry_the_runtime_header(self):
        with tempfile.TemporaryDirectory() as d:
            b = _bridge(d)
            b._report_task_session = bridge.Bridge._report_task_session.__get__(b)
            client = mock.Mock()
            client.get = mock.AsyncMock(return_value=mock.Mock(status_code=200, json=lambda: {"status": "done"}))
            client.put = mock.AsyncMock(return_value=mock.Mock(status_code=200, json=lambda: {"linked": True}))
            with mock.patch.object(bridge, "_get_http_client", return_value=client):
                self.assertEqual(asyncio.run(b._agent_task_status(TASK)), "done")
                self.assertTrue(asyncio.run(b._report_task_session(TASK, SID)))
            for call in (client.get.await_args, client.put.await_args):
                self.assertEqual(call.kwargs["headers"].get(bridge.RUNTIME_HEADER), "bridge")
