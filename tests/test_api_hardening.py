"""Offline hardening tests: env loader, pageSize
validation, backtest checkpoint isolation, atomic checkpoint save.

No network, no live services, no real credentials: every value here
is a throwaway fixture.
"""
import http.client
import json
import math
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "bdg_predictor"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "bdg_predictor" / "tools"))

import backtest  # noqa: E402
import env_loader  # noqa: E402
import model_api_server as api  # noqa: E402
import sequence_model  # noqa: E402


class TestEnvLoader(unittest.TestCase):
    def _write_env(self, text):
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".env", delete=False)
        tmp.write(text)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        return tmp.name

    def test_parsing_quotes_comments_export_and_malformed(self):
        path = self._write_env(
            "# a comment\n"
            "\n"
            "BDG_T_PLAIN=value1\n"
            "export BDG_T_EXPORTED=value2\n"
            'BDG_T_DOUBLE="quoted value # not a comment"\n'
            "BDG_T_SINGLE='single # literal'\n"
            "BDG_T_TRAILING=abc   # trailing comment\n"
            "BDG_T_HASH=abc#def\n"
            "BDG_T_EMPTY=\n"
            "BDG_T_SPACED = spaced \n"
            "not a valid line\n"
            "=no-key\n"
            "9BAD=nope\n"
            'BDG_T_UNTERMINATED="oops\n'
        )
        keys = [k for k in list(os.environ) if k.startswith("BDG_T_")]
        for key in keys:
            os.environ.pop(key)
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in list(os.environ):
                if key.startswith("BDG_T_"):
                    del os.environ[key]
            applied = env_loader.load_dotenv(path)
            self.assertEqual(os.environ["BDG_T_PLAIN"], "value1")
            self.assertEqual(os.environ["BDG_T_EXPORTED"], "value2")
            self.assertEqual(os.environ["BDG_T_DOUBLE"],
                             "quoted value # not a comment")
            self.assertEqual(os.environ["BDG_T_SINGLE"], "single # literal")
            self.assertEqual(os.environ["BDG_T_TRAILING"], "abc")
            self.assertEqual(os.environ["BDG_T_HASH"], "abc#def")
            self.assertEqual(os.environ["BDG_T_EMPTY"], "")
            self.assertEqual(os.environ["BDG_T_SPACED"], "spaced")
            self.assertNotIn("BDG_T_UNTERMINATED", os.environ)
            self.assertNotIn("9BAD", os.environ)
            self.assertEqual(set(applied), {
                "BDG_T_PLAIN", "BDG_T_EXPORTED", "BDG_T_DOUBLE",
                "BDG_T_SINGLE", "BDG_T_TRAILING", "BDG_T_HASH",
                "BDG_T_EMPTY", "BDG_T_SPACED"})

    def test_never_overrides_existing_environment(self):
        path = self._write_env(
            "BDG_T_EXISTING=from-file\nBDG_T_NEW=from-file\n")
        with mock.patch.dict(os.environ,
                             {"BDG_T_EXISTING": "from-shell"},
                             clear=False):
            os.environ.pop("BDG_T_NEW", None)
            applied = env_loader.load_dotenv(path)
            self.assertEqual(os.environ["BDG_T_EXISTING"], "from-shell")
            self.assertEqual(os.environ["BDG_T_NEW"], "from-file")
            self.assertNotIn("BDG_T_EXISTING", applied)
            self.assertIn("BDG_T_NEW", applied)

    def test_values_are_never_logged(self):
        marker = "fixture-value-must-not-appear-in-logs"
        path = self._write_env(f"BDG_T_SECRETISH={marker}\n")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BDG_T_SECRETISH", None)
            with self.assertLogs("env_loader", level="DEBUG") as logs:
                env_loader.load_dotenv(path)
            self.assertNotIn(marker, "\n".join(logs.output))

    def test_missing_file_is_silent_noop(self):
        self.assertEqual(
            env_loader.load_dotenv("/nonexistent-dir-xyz/.env"), {})

    def test_searches_cwd_dotenv(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".env").write_text("BDG_T_CWD=found\n")
            old_cwd = os.getcwd()
            os.chdir(tmp)
            self.addCleanup(os.chdir, old_cwd)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("BDG_T_CWD", None)
                applied = env_loader.load_dotenv()
                self.assertEqual(os.environ.get("BDG_T_CWD"), "found")
                self.assertEqual(applied.get("BDG_T_CWD"), "found")


class TestEnvFloat(unittest.TestCase):
    def test_env_float_non_finite_fallback(self):
        with mock.patch.dict(os.environ, {"BDG_T_F": "nan"}, clear=False):
            self.assertEqual(api._env_float("BDG_T_F", 0.85), 0.85)
        with mock.patch.dict(os.environ, {"BDG_T_F": "inf"}, clear=False):
            self.assertEqual(api._env_float("BDG_T_F", 0.85), 0.85)


class TestPageSizeValidation(unittest.TestCase):
    def test_parse_page_size_rejects_invalid(self):
        for raw in ("abc", "1.5", "0", "-1", "501", "99999", True, 1.5,
                    math.nan, [10]):
            with self.assertRaises(ValueError, msg=f"raw={raw!r}"):
                api.parse_page_size(raw)
        self.assertEqual(api.parse_page_size(None), 100)
        self.assertEqual(api.parse_page_size(""), 100)
        self.assertEqual(api.parse_page_size("10"), 10)
        self.assertEqual(api.parse_page_size(10), 10)


class _FakeFetcher:
    def fetch_past_draws(self, game_code=None, page_size=None):
        return {"data": {"list": []}}

    def extract_draws(self, payload):
        return []


class TestHttpValidationContracts(unittest.TestCase):
    """pageSize/page_size invalid -> 400 consistently."""

    @classmethod
    def setUpClass(cls):
        cls.server = api.BDGServer(("127.0.0.1", 0), api.BDGHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        patcher = mock.patch.object(api, "DataFetcher", _FakeFetcher)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for var in ("DISCORD_NOTIFY_TOKEN", "DISCORD_NOTIFY_ENABLED"):
            os.environ.pop(var, None)

    def request(self, method, path, raw_body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=5)
        conn.request(method, path, body=raw_body, headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw) if raw else {}

    def test_invalid_page_size_is_400_on_every_endpoint(self):
        for path in ("/api/history?pageSize=abc",
                     "/api/history?page_size=abc",
                     "/api/history?pageSize=0",
                     "/api/history?page_size=99999",
                     "/api/history?pageSize=1.5",
                     "/health?pageSize=abc",
                     "/api/advanced/predict?page_size=nope",
                     "/api/stats?pageSize=-3"):
            status, _ = self.request("GET", path)
            self.assertEqual(status, 400, path)

    def test_valid_page_size_alias_accepted(self):
        for path in ("/api/history?pageSize=10",
                     "/api/history?page_size=10",
                     "/api/history"):
            status, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)


class TestBacktestCheckpointIsolation(unittest.TestCase):
    def test_flag_set_during_run_and_restored_after(self):
        seen = []

        def spy(history):
            seen.append(os.environ.get("BDG_DISABLE_CHECKPOINT"))
            return [0, 1, 2]

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
            backtest.run_backtest([1] * 60, warmup=50,
                                  predictors={"spy": spy})
            self.assertTrue(seen and all(v == "1" for v in seen))
            self.assertNotIn("BDG_DISABLE_CHECKPOINT", os.environ)
        with mock.patch.dict(os.environ,
                             {"BDG_DISABLE_CHECKPOINT": "0"}, clear=False):
            backtest.run_backtest([1] * 60, warmup=50,
                                  predictors={"spy": spy})
            self.assertEqual(os.environ["BDG_DISABLE_CHECKPOINT"], "0")

    def test_fake_checkpoint_present_but_not_loaded_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "sequence_lstm.pt"
            fake.write_bytes(b"not a real checkpoint")
            load_calls = []
            with mock.patch.object(sequence_model, "TORCH_AVAILABLE", True), \
                    mock.patch.object(
                        sequence_model, "torch",
                        types.SimpleNamespace(
                            device=lambda _name: "cpu")), \
                    mock.patch.object(
                        sequence_model.DeepSequenceModel, "_build",
                        lambda self: None), \
                    mock.patch.object(
                        sequence_model.DeepSequenceModel, "_load",
                        lambda self: load_calls.append(self.model_path)), \
                    mock.patch.dict(
                        os.environ, {"BDG_DISABLE_CHECKPOINT": "1"},
                        clear=False):
                model = sequence_model.DeepSequenceModel(str(fake))
            self.assertEqual(load_calls, [])
            self.assertFalse(model.checkpoint_loaded)
            self.assertTrue(model.checkpoint_disabled)
            self.assertEqual(model.trained_draws, 0)

    def test_checkpoint_loaded_when_not_disabled(self):
        # Control case: same fake checkpoint IS loaded without the
        # flag, proving the test above exercises the real branch.
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "sequence_lstm.pt"
            fake.write_bytes(b"not a real checkpoint")
            load_calls = []
            with mock.patch.object(sequence_model, "TORCH_AVAILABLE", True), \
                    mock.patch.object(
                        sequence_model, "torch",
                        types.SimpleNamespace(
                            device=lambda _name: "cpu")), \
                    mock.patch.object(
                        sequence_model.DeepSequenceModel, "_build",
                        lambda self: None), \
                    mock.patch.object(
                        sequence_model.DeepSequenceModel, "_load",
                        lambda self: load_calls.append(self.model_path)), \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
                model = sequence_model.DeepSequenceModel(str(fake))
            self.assertEqual(load_calls, [str(fake)])
            self.assertTrue(model.checkpoint_loaded)

    def test_loaded_singleton_replaced_when_isolation_enabled(self):
        fake_loaded = types.SimpleNamespace(
            checkpoint_loaded=True, model_path="/tmp/fake.pt")
        replacement = types.SimpleNamespace(checkpoint_loaded=False)
        original = sequence_model._GLOBAL_MODEL
        sequence_model._GLOBAL_MODEL = fake_loaded
        self.addCleanup(
            setattr, sequence_model, "_GLOBAL_MODEL", original)
        with mock.patch.object(sequence_model, "DeepSequenceModel",
                               return_value=replacement) as ctor, \
                mock.patch.dict(os.environ,
                                {"BDG_DISABLE_CHECKPOINT": "1"},
                                clear=False):
            result = sequence_model.get_global_model()
        self.assertIs(result, replacement)
        ctor.assert_called_once_with("/tmp/fake.pt")

    def test_corrupt_checkpoint_does_not_brick_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "sequence_lstm.pt"
            fake.write_bytes(b"corrupt")
            builds = []

            def failing_load(self):
                raise RuntimeError("corrupt checkpoint")

            with mock.patch.object(sequence_model, "TORCH_AVAILABLE", True), \
                    mock.patch.object(
                        sequence_model, "torch",
                        types.SimpleNamespace(
                            device=lambda _name: "cpu")), \
                    mock.patch.object(
                        sequence_model.DeepSequenceModel, "_build",
                        lambda self: builds.append(1)), \
                    mock.patch.object(
                        sequence_model.DeepSequenceModel, "_load",
                        failing_load), \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
                model = sequence_model.DeepSequenceModel(str(fake))
            self.assertFalse(model.checkpoint_loaded)
            self.assertEqual(model.trained_draws, 0)
            self.assertEqual(len(builds), 2)  # initial + fresh rebuild


class TestAtomicCheckpointSave(unittest.TestCase):
    def _bare_model(self, path):
        model = sequence_model.DeepSequenceModel.__new__(
            sequence_model.DeepSequenceModel)
        model.model_path = str(path)
        model._net = types.SimpleNamespace(state_dict=lambda: {"w": 1})
        model._optimizer = types.SimpleNamespace(
            state_dict=lambda: {"lr": 0.001})
        model.trained_draws = 123
        model.loss_history = [0.5]
        return model

    def test_save_replaces_atomically_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ckpt.pt"
            target.write_bytes(b"old")
            model = self._bare_model(target)

            def fake_save(payload, fh):
                self.assertEqual(payload["trained_draws"], 123)
                fh.write(b"new-checkpoint")

            fake_torch = types.SimpleNamespace(save=fake_save)
            with mock.patch.object(sequence_model, "TORCH_AVAILABLE", True), \
                    mock.patch.object(
                        sequence_model, "torch",
                        types.SimpleNamespace(
                            device=lambda _name: "cpu")), \
                    mock.patch.object(sequence_model, "torch", fake_torch,
                                      create=True), \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
                model._save()
            self.assertEqual(target.read_bytes(), b"new-checkpoint")
            self.assertEqual(os.listdir(tmp), ["ckpt.pt"])

    def test_failed_save_preserves_original_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ckpt.pt"
            target.write_bytes(b"original")
            model = self._bare_model(target)

            def exploding_save(payload, fh):
                fh.write(b"partial-garbage")
                raise RuntimeError("disk exploded mid-save")

            fake_torch = types.SimpleNamespace(save=exploding_save)
            with mock.patch.object(sequence_model, "TORCH_AVAILABLE", True), \
                    mock.patch.object(
                        sequence_model, "torch",
                        types.SimpleNamespace(
                            device=lambda _name: "cpu")), \
                    mock.patch.object(sequence_model, "torch", fake_torch,
                                      create=True), \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
                model._save()  # must log, not raise
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(os.listdir(tmp), ["ckpt.pt"])

    def test_save_is_noop_when_checkpoint_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ckpt.pt"
            model = self._bare_model(target)
            fake_torch = types.SimpleNamespace(
                save=mock.Mock(side_effect=AssertionError("must not save")))
            with mock.patch.object(sequence_model, "TORCH_AVAILABLE", True), \
                    mock.patch.object(
                        sequence_model, "torch",
                        types.SimpleNamespace(
                            device=lambda _name: "cpu")), \
                    mock.patch.object(sequence_model, "torch", fake_torch,
                                      create=True), \
                    mock.patch.dict(
                        os.environ, {"BDG_DISABLE_CHECKPOINT": "1"},
                        clear=False):
                model._save()
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
