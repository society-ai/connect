"""The folder-trust prompt defaults to "No, exit": the bridge must never press
Enter while the cursor is there, even when a key it sends is dropped. Every
wording the CLI has used must be answered: an unrecognised one leaves the
session on the prompt until the 2-minute startup gate fails the dispatch."""

import asyncio
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from agents.claude_code.runner.session_manager import SessionManager  # noqa: E402

TRUST_NO = (" Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ No, exit\n   Yes, I trust this folder\n Enter to confirm")
TRUST_YES = (" Quick safety check: Is this a project you created or one you trust?\n"
             "   No, exit\n ❯ Yes, I trust this folder\n Enter to confirm")

# CLI 2.1.33x: the working folder's prompt and the --add-dir folder's prompt,
# as a stuck bridge pane showed them on 2026-12-09.
_NEW_BODY = (" This session hasn't worked here before. Is this a directory you created or one you trust?\n"
             " Claude Code'll be able to read, edit, and execute files here.\n"
             " session. Starting Claude Code in this directory and trusting it there lasts.\n"
             " Security guide\n")
FOLDER_NO = _NEW_BODY + " ❯ No, exit\n   Yes, add it\n Enter to confirm · Esc to cancel"
FOLDER_YES = _NEW_BODY + "   No, exit\n ❯ Yes, add it\n Enter to confirm · Esc to cancel"
_ADD_DIR = " Adding a new directory:\n /Users/x/Society AI/buzz\n" + _NEW_BODY
ADD_DIR_NO = _ADD_DIR + " ❯ No, start without it\n   Yes, add it\n Enter to confirm · Esc to exit"
ADD_DIR_YES = _ADD_DIR + "   No, start without it\n ❯ Yes, add it\n Enter to confirm · Esc to exit"

READY = "▎ Channels (experimental) messages from server:society-ai-channel inject\n❯ "


class FakeTUI:
    """A TUI showing one trust prompt, which drops the first `drop` keys (not
    accepting input yet)."""

    def __init__(self, drop: int, no: str, yes: str):
        self.drop, self.no, self.yes = drop, no, yes
        self.screen, self.events = no, []

    async def capture(self, name):
        return self.screen

    async def send(self, name, keys, *, enter=False):
        self.events.append((keys, enter, self.screen == self.no))
        if self.drop > 0:
            self.drop -= 1
            return
        if keys == "Down" and self.screen == self.no:
            self.screen = self.yes
        elif enter and self.screen == self.yes:
            self.screen = READY
        elif enter and self.screen == self.no:
            self.screen = None  # "No": the session exits (or loses the folder)


PROMPTS = {
    "trust this folder": (TRUST_NO, TRUST_YES),
    "folder, add it": (FOLDER_NO, FOLDER_YES),
    "added directory": (ADD_DIR_NO, ADD_DIR_YES),
}


class TrustPrompt(unittest.TestCase):
    def run_prompts(self, drop, no, yes):
        mgr = SessionManager("/tmp/never-used.sock")
        tui = FakeTUI(drop, no, yes)
        mgr._tmux_capture, mgr._tmux_send = tui.capture, tui.send
        ready = asyncio.run(mgr._clear_startup_prompts("t", timeout_s=15))
        return ready, tui

    def test_dropped_key_never_answers_no(self):
        for name, (no, yes) in PROMPTS.items():
            with self.subTest(name):
                ready, tui = self.run_prompts(1, no, yes)
                self.assertTrue(ready)
                self.assertFalse(any(enter and on_no for _, enter, on_no in tui.events),
                                 f"Enter pressed on 'No': {tui.events}")

    def test_normal_path(self):
        for name, (no, yes) in PROMPTS.items():
            with self.subTest(name):
                ready, _ = self.run_prompts(0, no, yes)
                self.assertTrue(ready)


if __name__ == "__main__":
    unittest.main()
