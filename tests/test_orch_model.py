import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from orchd import entry, inventory, orch_model, store
from tests.test_orchd import FakeRuntime


class ModelEvidenceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"ORCHD_CODEX_SESSIONS":str(self.root), "ORCHD_ORCH_HOME":str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.con = store.connect(self.root / "test.db")
        self.addCleanup(self.con.close)
        self.thread = str(uuid.uuid4())
        self.row = store.register_orch(self.con, "o1", "codex", model="gpt-6-astra", session_id=self.thread)
        self.con.execute("INSERT INTO entries(id,orch_id,thread_id,bound_at) VALUES ('desktop','o1','chat',1)")
        self.rollout = self.root / f"rollout-now-{self.thread}.jsonl"

    def write(self, thread):
        records = [{"type":"session_meta","payload":{"id":thread,"cwd":str(self.root)}},
                   {"type":"turn_context","timestamp":"2026-12-14T07:00:00Z","payload":{"model":"gpt-6-astra"}},
                   {"type":"turn_context","timestamp":"2026-12-14T07:39:55Z","payload":{"model":"gpt-6.3-astra"}},
                   {"type":"response_item","payload":{"text":"private-message-sentinel", "model":"untrusted"}}]
        self.rollout.write_text("".join(json.dumps(v)+"\n" for v in records))

    def test_registration_distinct_from_observed_turn_in_both_roles(self):
        self.write(self.thread)
        rt = FakeRuntime()
        for data in (entry.inbox(self.con, "o1"), entry.status(self.con, rt, "desktop", "chat")):
            self.assertEqual(data["orch_model"], "gpt-6-astra")
            self.assertEqual(data["orch_last_turn"], dict(model="gpt-6.3-astra",
                             observed_at="2026-12-14T07:39:55Z", source="turn_context.model"))
        report = inventory.list_orchs(self.con, rt)
        self.assertEqual(report["orchs"][0]["last_turn"], data["orch_last_turn"])
        self.assertNotIn("private-message-sentinel", json.dumps(report))
        self.assertIn("last_turn=gpt-6.3-astra", inventory.render(report, all=True))

    def test_missing_mismatched_or_malformed_rollout_never_claims_launch_id_as_evidence(self):
        self.assertIsNone(orch_model.last_turn(self.row))
        self.write(str(uuid.uuid4()))
        self.assertIsNone(orch_model.last_turn(self.row))
        self.write(self.thread)
        with self.rollout.open("a") as f:
            f.write('{"type":"turn_context","payload":{}}\n')
        self.assertIsNone(orch_model.last_turn(self.row))
