import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from orchd import codex_orch, core, entry, orch_migrate, orch_revive, store
from orchd.runtime import UDSWriteUncertain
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
            resume.assert_called_once_with(self.con, self.rt, self.owner, expected=self.old)
        self.stop.assert_called_once()
        self.assertEqual(dict(store.get_orch(self.con, self.owner)), self.old)

    def test_stale_claude_send_follows_completed_cutover_once(self):
        self.prepare()

        def cutover_before_connect(*args):
            self.migrate()
            raise ConnectionRefusedError(self.old["socket"])

        with patch.object(self.rt, "send_uds", side_effect=cutover_before_connect) as claude_send, \
                patch.object(codex_orch, "send") as codex_send:
            delivered = orch_revive.send(self.con, self.rt, self.owner, "wake")
        claude_send.assert_called_once_with(self.old["socket"], self.old["session_id"], "wake")
        codex_send.assert_called_once_with(delivered, "wake")
        self.assertEqual(delivered["session_id"], self.candidate["session_id"])
        self.assertFalse(getattr(self.rt, "resumed_orchs", []))

    def test_entry_does_not_retry_uncertain_claude_write_after_cutover(self):
        self.prepare()
        turn = self.user_turn(self.thread, "stay once")
        with patch.object(self.rt, "send_uds", side_effect=UDSWriteUncertain()) as send:
            msg = self.data(self.desktop(self.thread, turn, "relay"))
            self.assertEqual(msg["status"], "uncertain")
            send.assert_called_once()
        self.migrate()
        with patch.object(codex_orch, "send") as send:
            entry.deliver_inbound(self.con, self.rt, "chat-" + self.thread)
            send.assert_not_called()

    def test_still_listed_retired_source_can_be_resumed(self):
        self.prepare()
        self.job.update(pid=None, status=None)
        self.rt.dead_sockets = {self.old["socket"]}
        start = self.rt.start_orch

        def resume(*args, **kwargs):
            socket, job, session = start(*args, **kwargs)
            self.rt.dead_sockets.clear()
            self.rt.jobs[job].update(sessionId=session, cwd=self.env["ORCHD_ORCH_HOME"])
            return socket, job, session

        with patch.object(self.rt, "start_orch", side_effect=resume):
            self.assertEqual(self.migrate()["status"], "migrated")
        self.assertEqual(self.rt.resumed_orchs, [(self.owner, self.old["model"], self.old["session_id"])])
        self.assertEqual(self.rt.stopped, ["resumed1"])

    def test_cutover_accepts_stop_with_matching_historical_job(self):
        self.prepare()

        def stop(job):
            self.rt.dead_sockets = {self.old["socket"]}
            self.rt.jobs[job].update(pid=None, status=None)

        with patch.object(self.rt, "stop_worker", side_effect=stop):
            self.assertEqual(self.migrate()["status"], "migrated")
        self.assertFalse(getattr(self.rt, "resumed_orchs", []))

    def test_refuses_unverified_source_identity_even_with_dead_socket(self):
        cases = ({"pid": None, "status": None, "sessionId": "wrong"},
                 {"pid": None, "status": None, "cwd": "/wrong-home"},
                 {"pid": 4242, "status": "idle"})
        self.prepare()
        self.rt.dead_sockets = {self.old["socket"]}
        original = self.job.copy()
        for changes in cases:
            with self.subTest(changes=changes):
                self.job.update(original | changes)
                with self.assertRaisesRegex(ValueError, "idle"):
                    self.migrate()
        self.assertFalse(getattr(self.rt, "resumed_orchs", []))
        self.assertFalse(self.rt.stopped)
        self.assertEqual(dict(store.get_orch(self.con, self.owner)), self.old)

    def test_historical_job_identity_conflict_after_stop_blocks_cutover_and_recovery(self):
        self.prepare()

        def stop(job):
            self.rt.dead_sockets = {self.old["socket"]}
            self.job.update(pid=None, status=None, sessionId="different-session")

        with patch.object(self.rt, "stop_worker", side_effect=stop), \
                patch.object(orch_migrate.time, "monotonic", side_effect=range(0, 101, 20)):
            with self.assertRaisesRegex(RuntimeError, "stop unconfirmed"):
                self.migrate()
        self.stop.assert_called_once_with(self.candidate)
        self.assertFalse(getattr(self.rt, "resumed_orchs", []))
        self.assertEqual(dict(store.get_orch(self.con, self.owner)), self.old)

    def test_both_cleanup_failures_are_reported_with_original_error(self):
        self.prepare()
        primary = RuntimeError("cutover check failed")
        self.probe.side_effect = [{"state": "idle"}, primary]
        self.stop.side_effect = OSError("cleanup socket error")
        with patch.object(self.rt, "start_orch", side_effect=ValueError("cannot resume")) as resume:
            with self.assertRaises(RuntimeError) as caught:
                self.migrate()
            resume.assert_called_once()
        self.assertIs(caught.exception, primary)
        self.assertEqual(caught.exception.__notes__, ["Codex candidate cleanup failed (OSError)",
                                                      "Claude source recovery failed (ValueError)"])

    def test_cleanup_leaves_committed_candidate_running(self):
        self.prepare()
        cutover = orch_migrate._cutover

        def fail_after_commit(*args):
            cutover(*args)
            raise RuntimeError("post-commit failure")

        with patch.object(orch_migrate, "_cutover", side_effect=fail_after_commit):
            with self.assertRaisesRegex(RuntimeError, "post-commit failure"):
                self.migrate()
        self.stop.assert_not_called()
        self.assertFalse(getattr(self.rt, "resumed_orchs", []))
        self.assertEqual(store.get_orch(self.con, self.owner)["session_id"], self.candidate["session_id"])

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

    def test_handoff_waits_for_partial_utf8_and_standalone_marker(self):
        self.real_handoff = True
        self.prepare()
        groups = Path(self.env["ORCHD_ORCH_HOME"]) / "groups"
        groups.mkdir(parents=True)
        path = groups / f"migration-{self.owner}-probe.md"
        notes = "已交接待辦事項，後續作業請參閱任務記錄。"
        payload = f"{notes}\nHANDOFF_COMPLETE"
        updates = iter([f"{notes} ending in HANDOFF_COMPLETE", payload])
        with patch.object(self.rt, "send_uds", side_effect=lambda *_: path.write_bytes("交".encode()[:2])), \
                patch.object(orch_migrate.time, "sleep", side_effect=lambda _: path.write_text(next(updates))) as wait:
            self.assertEqual(orch_migrate._handoff(self.rt, self.old, "probe"), (path, payload))
            self.assertEqual(wait.call_count, 2)
