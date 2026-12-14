import os
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from orchd import codex_orch, config, core, models


class GPTProfileTests(unittest.TestCase):
    def test_profile_pins_roles_and_limits_review_and_escalation(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "config.toml"
            file.write_text('[profile]\nprovider="gpt-only"\n[models.astra]\nid="gpt-6.2-astra"\n')
            with patch.dict(os.environ, {"ORCHD_CONFIG_FILE": str(file)}, clear=True):
                self.assertEqual(config.orch_model()[0], "gpt-6.2-astra")
                self.assertEqual(config.worker_model()[0], "sol")
                self.assertEqual(models.pair("sol"), "sol")
                self.assertEqual(models.escalate("sol"), "astra")
                self.assertIsNone(models.capacity_fallback("sol"))
                with self.assertRaises(ValueError):
                    config.orch_model("opus")
                with self.assertRaises(ValueError):
                    config.worker_model("sonnet")
                file.unlink()
                self.assertEqual(config.orch_model()[0], "opus")
                self.assertEqual(config.worker_model()[0], "sonnet")
                self.assertEqual(models.pair("sol"), "sonnet")

    def test_mixed_codex_launcher_and_configured_review(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            file = home / "config.toml"
            file.write_text('[orch]\nprovider="codex"\nmodel="gpt-6.3-astra"\n'
                            '[worker]\nmodel="sol"\n[models.sol]\nid="gpt-6.2-sol"\n'
                            '[review]\nmodel="sonnet"\n')
            (home / "AGENTS.md").write_text("Local rules")
            with patch.dict(os.environ, {"ORCHD_CONFIG_FILE": str(file)}, clear=True):
                self.assertEqual(config.show()["orch-provider"], "codex")
                self.assertEqual(config.show()["review"], "sonnet")
                self.assertEqual(config.worker_model()[0], "sol")
                self.assertEqual(models.pair("gpt-6.3-astra"), "sonnet")
                self.assertEqual(models.pair("sonnet"), "terra")
                rules = codex_orch.thread_settings(home, "gpt-6.3-astra")["developerInstructions"]
                self.assertIn("Claude and Codex", rules)
                with patch.object(core, "orch_home", return_value=home), patch.object(codex_orch, "start") as start:
                    core.start_orch(None, None)
                    start.assert_called_once_with(None, None, home, "gpt-6.3-astra")
                config.set_value("orch-model", "sol")
                self.assertEqual(config.orch_model()[0], "gpt-6.2-sol")
                with self.assertRaises(ValueError):
                    config.set_value("orch-model", "sonnet")

    def test_mixed_settings_reject_invalid_providers_and_reviewers(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "config.toml"
            for setting in ('[orch]\nprovider="other"', '[review]\nmodel="missing"',
                            '[profile]\nprovider="gpt-only"\n[orch]\nprovider="claude"'):
                file.write_text(setting)
                with self.assertRaises(ValueError):
                    config.show({"ORCHD_CONFIG_FILE": str(file)})

    def test_first_turn_checks_terminal_result_for_its_own_thread_and_turn(self):
        rpc = Mock()
        rpc.call.return_value = {"turn": {"id": "first"}}
        rpc.events = queue.Queue()
        for thread, turn, status in (("other", "first", "completed"), ("orch", "other", "completed"),
                                     ("orch", "first", "failed")):
            rpc.events.put({"method": "turn/completed", "params": {"threadId": thread,
                            "turn": {"id": turn, "status": status, "error": "model unavailable"}}})
        with self.assertRaisesRegex(ValueError, "Codex Orch gpt-test: model unavailable"):
            codex_orch.verify_first_turn(rpc, "orch", "gpt-test", timeout=1)

    def test_turn_start_lost_receipt_is_distinct_from_definitive_rejection(self):
        orch = {"id": "o1", "kind": "codex", "stopped_at": None, "session_id": "thread",
                "codex_probe": '{"managed_by":"orchd","server_identity":"test","endpoint":"socket"}'}
        for failure, expected in ((TimeoutError(), codex_orch.TurnReceiptUnknown),
                                  (codex_orch.RPCError("rejected"), codex_orch.RPCError)):
            with self.subTest(expected=expected), patch.object(codex_orch, "private_socket"), \
                    patch.object(codex_orch.app_worker, "process"), patch.object(codex_orch, "RPC") as client:
                client.return_value.call.side_effect = [{"thread": {"status": {"type": "idle"}}}, failure]
                with self.assertRaises(expected):
                    codex_orch.send(orch, "wake")
