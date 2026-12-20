"""Auto-betting was removed entirely; BDG is read-only.

These tests pin that removal: the former command endpoints return
404, the userscript/launcher files are gone, and no bet-execution
code paths remain anywhere in the tree.
"""
import http.client
import json
import re
import threading
import unittest
from pathlib import Path

import model_api_server as api

ROOT = Path(__file__).resolve().parent.parent

# Bet-execution vocabulary that must not reappear in code/config.
FORBIDDEN = re.compile(
    r"autobot|auto-?bet|martingale|broker|ENABLE_AUTO_BET|"
    r"BOT_API_TOKEN|BOT_MAX_STAKE|BOT_DAILY_LIMIT|flanky_autobot|"
    r"BotBroker|bet_plan|userscript|/api/bot",
    re.IGNORECASE)

# Files allowed to mention the removal historically.
REMOVAL_NOTES = {"README.md", "TODO.md"}
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "logs", "public"}


class BotEndpointsGoneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = api.BDGServer(("127.0.0.1", 0), api.BDGHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = json.dumps(body) if body is not None else None
        conn.request(method, path, body=payload,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status

    def test_bot_command_and_status_are_404(self):
        for path in ("/api/bot/command", "/api/bot/status"):
            self.assertEqual(self.request("GET", path), 404, path)
            self.assertEqual(
                self.request("POST", path, {"period": "1"}), 404, path)

    def test_no_broker_attributes_on_api_module(self):
        for name in ("BotBroker", "BOT_BROKER", "BOT_STATE",
                     "auto_bet_enabled", "broker_cap_config"):
            self.assertFalse(hasattr(api, name), name)


class NoBetExecutionCodeTests(unittest.TestCase):
    def test_userscript_and_launcher_deleted(self):
        self.assertFalse((ROOT / "flanky_autobot.user.js").exists())
        self.assertFalse((ROOT / "START_FLANKY_BOT.bat").exists())

    def test_no_bet_execution_code_in_tree(self):
        this_file = Path(__file__).resolve()
        offenders = []
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file():
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if path.resolve() == this_file:
                continue
            if path.name in REMOVAL_NOTES and path.parent == ROOT:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if not FORBIDDEN.search(line):
                    continue
                # Absence assertions in other tests are not code paths.
                if ("assertNot" in line or "(?i)" in line
                        or "removed" in line.lower()):
                    continue
                offenders.append(
                    f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [],
                         "bet-execution references remain:\n"
                         + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
