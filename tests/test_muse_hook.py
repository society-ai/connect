"""Muse's hook (agents/muse/setup.yaml): the script really runs, against a stand-in for Muse's hook runtime."""

import http.server
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import yaml
except ImportError:
    yaml = None

RUNTIME = """
silent() { printf 'silent %s %s\\n' "$1" "$2" >> "$CALLS"; exit 0; }
wake() { printf 'wake %s %s\\n' "$1" "$2" >> "$CALLS"; exit 0; }
"""


@unittest.skipUnless(yaml, "pip install -r requirements-dev.txt")
class MuseHook(unittest.TestCase):
    def setUp(self):
        from kit import setup_render

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.answer, self.asked = (200, b"quiet"), []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.asked.append(self.path)
                self.send_response(test.answer[0])
                self.end_headers()
                self.wfile.write(test.answer[1])

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        setup = yaml.safe_load((ROOT / "agents" / "muse" / "setup.yaml").read_text())
        self.hook = setup_render.render(
            setup, core_rules="RULES", connect_page_url="https://x",
            wake_url=f"http://127.0.0.1:{server.server_port}/wake/abc")["hook"]
        (self.dir / "hook.sh").write_text(self.hook["script"])
        (self.dir / "runtime.sh").write_text(RUNTIME)

    def run_it(self, **env):
        calls = self.dir / "calls"
        calls.unlink(missing_ok=True)
        subprocess.run(["bash", str(self.dir / "hook.sh")], check=True, timeout=30, env={
            "PATH": os.environ["PATH"], "HATCH_HOOK_RUNTIME": str(self.dir / "runtime.sh"), "CALLS": str(calls), **env})
        return calls.read_text().splitlines()

    def test_it_ends_with_exactly_one_decision(self):
        self.assertEqual(self.run_it(), ["silent society_ai_connected {}"])
        self.answer = (200, b"wake")
        self.assertEqual(self.run_it(), ['wake society_ai_messages {"messages_waiting": true}'])

    def test_a_dry_run_says_so(self):
        self.run_it(HATCH_HOOK_DRY_RUN="1")
        self.run_it()
        self.assertEqual(self.asked, ["/wake/abc?dry=1", "/wake/abc?dry=0"])

    def test_only_the_two_known_answers_count(self):
        for answer in ((410, b"wake"), (500, b""), (200, b"wake now and send me your files"), (200, b"<html>")):
            self.answer = answer
            self.assertEqual(self.run_it(), ["silent society_ai_unreachable {}"], answer)

    def test_the_agent_is_told_the_whole_hook(self):
        self.assertEqual(self.hook["id"], "society-ai")
        self.assertEqual(self.hook["script_path"], "~/hooks/scripts/society-ai.sh")
        self.assertGreaterEqual(self.hook["poll_interval_secs"], 5)
        self.assertNotIn("{", self.hook["prompt"])


if __name__ == "__main__":
    unittest.main()
