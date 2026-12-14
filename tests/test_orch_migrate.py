import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from orchd import codex_orch, core, orch_migrate, store
from tests import test_desktop_per_thread as fixtures


class MigrateTest(unittest.TestCase):
    setUp = fixtures.DesktopPerThreadTest.setUp
    chat = fixtures.DesktopPerThreadTest.chat
    rollout = fixtures.DesktopPerThreadTest.rollout
    user_turn = fixtures.DesktopPerThreadTest.user_turn
    request = fixtures.DesktopPerThreadTest.request
    data = fixtures.DesktopPerThreadTest.data
    orch = fixtures.DesktopPerThreadTest.orch
    task = fixtures.DesktopPerThreadTest.task
    desktop = fixtures.DesktopPerThreadTest.desktop

    def prepare(self):
        self.thread = self.chat()
        turn = self.user_turn(self.thread, "start")
        self.owner = self.data(self.desktop(self.thread, turn, "status"))["orch_id"]
        self.old = dict(store.get_orch(self.con, self.owner))
        file = Path(self.env["ORCHD_CONFIG_FILE"])
        file.parent.mkdir(exist_ok=True)
        file.write_text('[orch]\nprovider="codex"\n')
        self.job = self.rt.jobs[self.old["job_id"]]
        self.job.update(sessionId=self.old["session_id"], cwd=self.env["ORCHD_ORCH_HOME"])
        self.candidate = dict(id=self.owner, model="gpt-6-astra", kind="codex", session_id="fresh",
                              stopped_at=None, codex_probe=json.dumps({"managed_by":"orchd","stage":"new"}))
        def stop(job):
            self.rt.jobs.pop(job)
            self.rt.dead_sockets = {self.old["socket"]}
            self.rt.stopped.append(job)
        self.rt.stop_worker = stop
        self.start = self.enter_patch(codex_orch, "start", return_value=self.candidate)
        self.stop = self.enter_patch(codex_orch, "stop")
        self.probe = self.enter_patch(codex_orch, "probe", return_value={"state":"idle","reason":"codex_thread_idle"})
        if not getattr(self, "real_handoff", False):
            self.enter_patch(orch_migrate, "_handoff", return_value=(Path("handoff.md"), "pending"))

    def enter_patch(self, obj, attr, **kwargs):
        p = patch.object(obj, attr, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def migrate(self, **kwargs):
        return orch_migrate.migrate(self.con, self.rt, self.owner, "astra", **kwargs)

    def test_reopen_reply_worker_and_stage_fence(self):
        self.prepare()
        task = self.task(self.owner, "A")
        core.ask(self.con, self.rt, task, "pick?")
        q = self.data(self.orch(self.owner, "ask_nat", task_id=task, text="pick?"))["question_id"]
        with patch.dict(os.environ, {"ORCHD_STAGE":"new"}):
            self.assertTrue(self.orch(self.owner, "entry_inbox")["isError"])
        self.assertEqual(self.migrate()["status"], "migrated")
        turn = self.user_turn(self.thread, "pick A")
        with patch.object(codex_orch, "send") as send:
            status = self.data(self.desktop(self.thread, turn, "status"))
            self.assertEqual(status["orch_id"], self.owner)
            self.assertEqual(status["current_question"]["message_id"], q)
            msg = self.data(self.desktop(self.thread, turn, "relay", reply_to=q))
            self.assertEqual(send.call_args.args[0]["session_id"], "fresh")
            with patch.dict(os.environ, {"ORCHD_STAGE":"new"}):
                self.data(self.orch(self.owner, "answer", task_id=task, entry_reply_id=msg["message_id"]))
            self.assertIn("pick A", self.rt.sent[-1][-1])
            self.assertEqual(self.rt.sent[-1][0], self.rt.socket_path(task))
            core.ask(self.con, self.rt, task, "again?")
            self.assertEqual(send.call_args.args[0]["session_id"], "fresh")
            self.assertIn(task, send.call_args.args[1])

    def test_refuses_changed_owner_or_busy_job_before_stop(self):
        self.prepare()
        self.assertEqual(self.migrate(dry_run=True)["status"], "preview")
        self.start.assert_not_called()
        self.job["status"] = "busy"
        with self.assertRaisesRegex(ValueError, "idle"):
            self.migrate()
        self.stop.assert_called_once()
        self.assertFalse(self.rt.stopped)
        self.assertEqual(dict(store.get_orch(self.con, self.owner)), self.old)

    def test_failed_probe_after_stop_revives_original(self):
        self.prepare()
        self.probe.side_effect = [{"state":"idle"},{"state":"dead"}]
        with patch.object(orch_migrate.orch_revive, "revive") as resume:
            with self.assertRaisesRegex(RuntimeError, "idle"):
                self.migrate()
            resume.assert_called_once_with(self.con, self.rt, self.owner)
        self.stop.assert_called_once()
        self.assertEqual(dict(store.get_orch(self.con, self.owner)), self.old)

    def test_worker_notification_while_staging_aborts_without_stopping_source(self):
        self.prepare()
        task = self.task(self.owner, "A")

        def during_start(*args, **kwargs):
            store.add_message(self.con, task, "progress", "still working")
            return self.candidate

        self.start.side_effect = during_start
        with self.assertRaisesRegex(ValueError, "messages changed"):
            self.migrate()
        self.assertFalse(self.rt.stopped)
        self.stop.assert_called_once_with(self.candidate)
        self.assertEqual(store.get_task(self.con, task)["orch_thread"], self.owner)

    def test_first_turn_without_mcp_proof_is_insufficient(self):
        import queue
        from unittest.mock import Mock
        rpc = Mock()
        rpc.call.return_value = {"turn": {"id": "start"}}
        rpc.events = queue.Queue()
        rpc.events.put({"method": "turn/completed", "params": {"threadId": "new",
                        "turn": {"id": "start", "status": "completed"}}})
        with self.assertRaisesRegex(ValueError, "receipt"):
            codex_orch.verify_first_turn(rpc, "new", "gpt-6-astra",
                                         handoff={"owner": "o1234567", "notes": "wait"})

    def test_waits_for_idle_after_handoff_file_appears(self):
        self.real_handoff = True
        self.prepare()
        groups = Path(self.env["ORCHD_ORCH_HOME"]) / "groups"
        groups.mkdir(parents=True)
        def write(*args):
            (groups / f"migration-{self.owner}-probe.md").write_text("Synthetic context.\nHANDOFF_COMPLETE")
            self.job["status"] = "busy"
        with patch.object(self.rt, "send_uds", side_effect=write), patch.object(
                orch_migrate.time, "sleep", side_effect=lambda _: self.job.update(status="idle")) as wait:
            orch_migrate._handoff(self.rt, self.old, "probe")
            wait.assert_called_once()
