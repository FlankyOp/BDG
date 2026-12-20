"""Offline tests for env_loader malformed-file handling, notify-token
auth, bind resolution, and Docker/CI hardening.

No network, no live services, throwaway values.
"""
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import env_loader
import model_api_server as api

ROOT = Path(__file__).resolve().parent.parent
class TestNotifyAuthAndBind(unittest.TestCase):


    def test_non_ascii_bearer_token(self):
        token = "tökén-🔑-fixture"
        with mock.patch.dict(os.environ, {"DISCORD_NOTIFY_TOKEN": token},
                             clear=False):
            self.assertTrue(api.is_authorized(
                {"Authorization": f"Bearer {token}"}))
            self.assertTrue(api.is_authorized({"X-Notify-Token": token}))
            self.assertFalse(api.is_authorized(
                {"Authorization": "Bearer tökén-wrong"}))
            self.assertFalse(api.is_authorized(
                {"Authorization": "Bearer \ud800lone-surrogate"}))
            self.assertFalse(api.is_authorized({}))
            self.assertFalse(api.is_authorized(None))

    def test_resolve_bind_empty_port_is_unset(self):
        with mock.patch.dict(os.environ, {"PORT": ""}, clear=False):
            os.environ.pop("HOST", None)
            self.assertEqual(api.resolve_bind(), ("127.0.0.1", 8787))
        with mock.patch.dict(os.environ, {"PORT": "  "}, clear=False):
            os.environ.pop("HOST", None)
            self.assertEqual(api.resolve_bind(), ("127.0.0.1", 8787))


class TestEnvLoaderMalformed(unittest.TestCase):
    def load_bytes(self, data: bytes):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_bytes(data)
            with mock.patch.dict(os.environ, {}, clear=False):
                for key in list(os.environ):
                    if key.startswith("BDG_X_"):
                        del os.environ[key]
                applied = env_loader.load_dotenv(path)
                return applied, {k: v for k, v in os.environ.items()
                                 if k.startswith("BDG_X_")}

    def test_bom_and_invalid_bytes_do_not_crash(self):
        applied, env = self.load_bytes(
            b"\xef\xbb\xbfBDG_X_BOM=first\n"
            b"BDG_X_BADBYTES=caf\xff\xfe\n"
            b"BDG_X_AFTER=ok\n")
        self.assertEqual(env["BDG_X_BOM"], "first")
        self.assertIn("\ufffd", env["BDG_X_BADBYTES"])
        self.assertEqual(env["BDG_X_AFTER"], "ok")
        self.assertEqual(set(applied), set(env))

    def test_nul_values_skipped(self):
        applied, env = self.load_bytes(
            b"BDG_X_NUL=before\x00after\n"
            b'BDG_X_NUL_QUOTED="a\x00b"\n'
            b"BDG_X_GOOD=yes\n")
        self.assertNotIn("BDG_X_NUL", env)
        self.assertNotIn("BDG_X_NUL_QUOTED", env)
        self.assertEqual(env["BDG_X_GOOD"], "yes")
        self.assertNotIn("BDG_X_NUL", applied)

    def test_multiline_double_quote_cannot_inject(self):
        applied, env = self.load_bytes(
            b'BDG_X_MULTI="line one\n'
            b"BDG_X_INJECTED=evil\n"
            b'line three"\n'
            b"BDG_X_AFTER=ok\n")
        self.assertNotIn("BDG_X_MULTI", env)
        self.assertNotIn("BDG_X_INJECTED", env)
        self.assertEqual(env["BDG_X_AFTER"], "ok")

    def test_multiline_single_quote_cannot_inject(self):
        applied, env = self.load_bytes(
            b"BDG_X_MULTI='line one\n"
            b"BDG_X_INJECTED=evil\n"
            b"'\n"
            b"BDG_X_AFTER=ok\n")
        self.assertNotIn("BDG_X_INJECTED", env)
        self.assertEqual(env["BDG_X_AFTER"], "ok")

    def test_unterminated_quote_swallows_rest_of_file(self):
        applied, env = self.load_bytes(
            b"BDG_X_BEFORE=ok\n"
            b'BDG_X_OPEN="never closed\n'
            b"BDG_X_INJECTED=evil\n")
        self.assertEqual(env["BDG_X_BEFORE"], "ok")
        self.assertNotIn("BDG_X_OPEN", env)
        self.assertNotIn("BDG_X_INJECTED", env)

    def test_escaped_quote_does_not_close_multiline(self):
        applied, env = self.load_bytes(
            b'BDG_X_MULTI="a\\"\n'
            b"BDG_X_INJECTED=evil\n"
            b'"\n'
            b"BDG_X_AFTER=ok\n")
        self.assertNotIn("BDG_X_INJECTED", env)
        self.assertEqual(env["BDG_X_AFTER"], "ok")

    def test_quote_in_unquoted_value_or_comment_is_not_multiline(self):
        applied, env = self.load_bytes(
            b'BDG_X_HASH=abc"def\n'
            b"BDG_X_COMMENT=abc # it's fine\n"
            b"BDG_X_AFTER=ok\n")
        self.assertEqual(env["BDG_X_HASH"], 'abc"def')
        self.assertEqual(env["BDG_X_COMMENT"], "abc")
        self.assertEqual(env["BDG_X_AFTER"], "ok")

    def test_crlf_and_bom_mid_file(self):
        applied, env = self.load_bytes(
            b"BDG_X_ONE=1\r\n\xef\xbb\xbfBDG_X_TWO=2\r\n")
        self.assertEqual(env, {"BDG_X_ONE": "1", "BDG_X_TWO": "2"})


class TestDockerAndCiHardening(unittest.TestCase):
    def test_dockerignore_broad_secret_patterns(self):
        text = (ROOT / ".dockerignore").read_text()
        for pattern in ("**/service-account*.json",
                        "**/*[Cc]redentials*.json", "**/*.p12",
                        "**/id_rsa*", "**/*.token", "**/*.pt",
                        "**/*.key", "**/.env*", "**/*.env.*",
                        "**/*.log", "**/*.bak", "**/token.txt"):
            self.assertIn(pattern, text)
        # .env.example re-inclusion must come after the exclusions.
        self.assertGreater(text.rindex("!.env.example"),
                           text.index("**/.env*"))
        self.assertNotIn("!**/.env.example", text)

    def test_dockerfile_healthcheck_handles_empty_port(self):
        text = (ROOT / "Dockerfile").read_text()
        self.assertIn("os.environ.get('PORT') or ''", text)
        self.assertIn("or '8787'", text)
        self.assertNotIn("os.environ.get('PORT', '8787')", text)

    def test_ci_no_deleted_app_js_and_checks_image_and_health(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertNotIn("assets/js/app.js", text)
        self.assertIn("docker build", text)
        self.assertIn("/health", text)
        self.assertIn("secret-pattern", text)
        # Secret scan fails closed on grep error and is broader than
        # Discord webhooks.
        self.assertIn("PRIVATE KEY", text)
        self.assertIn("hooks", text)  # Slack webhook shape
        self.assertIn("_live_", text)  # Stripe live-key shape
        self.assertIn("ASIA", text)  # AWS session-key shape
        self.assertNotIn("flanky", text)
        self.assertRegex(text, re.compile(r"status.*-gt 1|\"\$status\" -gt 1"))


if __name__ == "__main__":
    unittest.main()
