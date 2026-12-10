import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchd import config, models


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
