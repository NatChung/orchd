from pathlib import Path
import json
import os
import unittest
import uuid
import shutil
import subprocess
from unittest.mock import patch

from orchd import orch_prune, store, inventory, mcp_server, codex_orch
from tests import test_orch_prune as fixtures


class ArchivedPruneTest(unittest.TestCase):
    setUp = fixtures.PruneTest.setUp
    owner = fixtures.PruneTest.owner

    def prepare(self):
        if hasattr(self, "root"):
            return
        self.root = self.path.parent
        self.active = self.root / "sessions" / "2026" / "11" / "01"
        self.archived = self.root / "archived_sessions"
        for folder in (self.active, self.archived, self.root / "interface"):
            folder.mkdir(parents=True)
        environment = patch.dict(os.environ, {
            "ORCHD_CODEX_SESSIONS": str(self.root / "sessions"),
            "ORCHD_INTERFACE_HOME": str(self.root / "interface"),
        })
        environment.start()
        self.addCleanup(environment.stop)

    def rollout(self, folder, thread, header_id=None):
        path = folder / f"rollout-2026-11-01T11-00-00-{thread}.jsonl"
        payload = {"id": header_id or thread, "cwd": str(self.root / "interface"), "originator": "Codex Desktop"}
        path.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n", encoding="utf-8")
        return path

    def chat(self, name, archived=True, entry=None):
        self.prepare()
        thread = str(uuid.uuid4())
        entry = entry or f"chat-{thread}"
        self.owner(name)
        self.con.execute("INSERT INTO entries(id,orch_id,thread_id,bound_at) VALUES(?,?,?,1)", (entry, name, thread))
        if archived:
            self.rollout(self.archived, thread)
        return entry, thread

    def message(self, entry, owner, direction, kind, state, delivery):
        self.con.execute(
            "INSERT INTO entry_messages(entry_id,orch_id,direction,kind,body,body_bytes,body_sha256,"
            "question_state,delivery,created_at) VALUES(?,?,?,?,'q',1,'hash',?,?,1)",
            (entry, owner, direction, kind, state, delivery),
        )

    def apply(self, name):
        result, = orch_prune.run(self.con, self.rt, name, apply=True, routing_config=self.manifest)
        return result

    def assert_retained(self, name, entry, *expected):
        result = self.apply(name)
        self.assertEqual(result["status"], "retained", result)
        self.assertTrue(set(expected) & set(result["reasons"]), result)
        self.assertIsNotNone(self.con.execute("SELECT 1 FROM entries WHERE id=?", (entry,)).fetchone())
        self.assertIsNone(store.get_orch(self.con, name)["archived_at"])
        self.rt.stop_worker.assert_not_called()

    def test_archived_chat_is_pruned_and_history_is_kept(self):
        entry, _ = self.chat("readable")
        self.message(entry, "readable", "out", "question", "answered", "delivered")
        preview, = orch_prune.run(self.con, self.rt)
        self.assertEqual(preview["status"], "eligible", preview)
        self.assertIsNotNone(self.con.execute("SELECT 1 FROM entries WHERE id=?", (entry,)).fetchone())
        result = self.apply("readable")
        self.assertEqual(result["status"], "stopped_and_archived", result)
        self.assertIsNone(self.con.execute("SELECT 1 FROM entries WHERE id=? AND orch_id='readable'", (entry,)).fetchone())
        history = self.con.execute("SELECT COUNT(*) FROM entry_messages WHERE entry_id=?", (entry,)).fetchone()
        self.assertEqual(history[0], 1)
        self.assertIsNotNone(store.get_orch(self.con, "readable")["archived_at"])
        self.rt.stop_worker.assert_called_once_with("readable")
        self.assertFalse(self.con.execute("PRAGMA foreign_key_check").fetchall())
        inventory.list_orchs(self.con, self.rt, observe=True)
        self.assertIsNotNone(store.get_orch(self.con, "readable")["archived_at"])
        thread = entry[5:]
        self.rollout(self.active, thread)
        with self.assertRaisesRegex(ValueError, "Start a new Desktop chat"):
            mcp_server._thread_entry(self.con, self.rt, thread, resume=True)

    def test_unverified_archive_state_is_retained(self):
        duplicate, thread = self.chat("duplicate")
        self.rollout(self.active, thread)
        active, thread = self.chat("active", archived=False)
        self.rollout(self.active, thread)
        symlink, thread = self.chat("symlink", archived=False)
        target = self.rollout(self.root, thread)
        (self.archived / target.name).symlink_to(target)
        missing, _ = self.chat("missing", archived=False)
        mismatch, thread = self.chat("mismatch", archived=False)
        self.rollout(self.archived, thread, str(uuid.uuid4()))
        for name, entry in (("duplicate", duplicate), ("active", active), ("symlink", symlink),
                            ("missing", missing), ("mismatch", mismatch)):
            with self.subTest(name=name):
                self.assert_retained(name, entry, "desktop_binding", "runtime_unverified")

    def test_fixed_desktop_entry_is_retained(self):
        entry, _ = self.chat("fixed", entry="desktop")
        self.assert_retained("fixed", entry, "desktop_binding")

    def test_pending_tasks_and_messages_are_retained(self):
        task, _ = self.chat("task")
        self.con.execute(
            "INSERT INTO tasks(id,repo,repo_path,title,instructions,done_when,orch_thread,codex_bin,status,"
            "created_at,updated_at) VALUES('t','r','/r','title','do','done','task','codex',?,1,1)",
            (next(iter(store.OPEN)),),
        )
        self.assert_retained("task", task, "open_tasks")
        for name, direction, kind, state, delivery in (
            ("question", "out", "question", "current", "delivered"),
            ("outgoing", "out", "message", None, "pending"),
            ("incoming", "in", "message", None, "delivered"),
        ):
            with self.subTest(name=name):
                entry, _ = self.chat(name)
                self.message(entry, name, direction, kind, state, delivery)
                self.assert_retained(name, entry, "pending_entry_work")

    def test_explicit_legacy_listener_owners_are_retained(self):
        slack, _ = self.chat("slack-owner")
        line, _ = self.chat("line-owner")
        slack_config = self.root / "slack.toml"
        slack_config.write_text('[[accounts]]\norchd_orch_id="slack-owner"\n', encoding="utf-8")
        line_config = self.root / "line.toml"
        line_config.write_text('[runner.owners]\nproject="line-owner"\n', encoding="utf-8")
        self.manifest.write_text(
            f"slack_configs=[{json.dumps(str(slack_config))}]\n"
            f"line_configs=[{json.dumps(str(line_config))}]\n", encoding="utf-8")
        for name, entry in (("slack-owner", slack), ("line-owner", line)):
            with self.subTest(name=name):
                self.assert_retained(name, entry, "external_listener_binding")

    def test_archived_workflow_retained(self):
        entry, _ = self.chat("workflow")
        self.con.execute("INSERT INTO workflow_runs(id,request_id,orch_thread,idempotency_key,plan,"
                         "plan_digest,origin,state,created_at,updated_at) "
                         "VALUES('run',1,'workflow','key','{}','digest','desktop','active',1,1)")
        self.assert_retained("workflow", entry, "pending_workflow")

    def test_unarchive_during_reservation_prevents_stop(self):
        key, thread = self.chat("race")
        def recheck(**kwargs):
            if store.get_orch(self.con, "race")["prune_requested_at"]:
                self.rollout(self.active, thread)
            return self.jobs.copy()
        self.rt.live_jobs.side_effect = recheck
        self.assert_retained("race", key, "binding_or_work_changed")
        self.assertIsNone(store.get_orch(self.con, "race")["stopped_at"])

    def assert_recoverable(self, name, key, thread):
        owner = store.get_orch(self.con, name)
        for field in ("archived_at", "stopped_at", "prune_requested_at"):
            self.assertIsNone(owner[field], field)
        binding = self.con.execute("SELECT orch_id,thread_id FROM entries WHERE id=?", (key,)).fetchone()
        self.assertEqual(tuple(binding), (name, thread))

    def test_restore_binding_if_archive_or_routing_changes_during_stop(self):
        stop = self.rt.stop_worker.side_effect

        def change_during_stop(job):
            if job == "restored":
                path = next(self.archived.glob(f"*-{thread}.jsonl"))
                path.rename(self.active / path.name)
            elif job == "listener":
                with self.manifest.open("a") as stream:
                    stream.write('line_bound_owners=["listener"]\n')
            elif job == "incoming":
                self.message(key, job, "in", "message", None, "delivered")
            else:
                self.manifest.unlink()
            stop(job)

        self.rt.stop_worker.side_effect = change_during_stop
        for name in ("restored", "listener", "incoming", "unreadable"):
            with self.subTest(name=name):
                key, thread = self.chat(name)
                result = self.apply(name)
                self.assertEqual(result["status"], "unconfirmed")
                self.assertNotIn(name, self.jobs)
                self.assert_recoverable(name, key, thread)

    def test_final_codex_probe_can_cancel_without_leaving_stop_intent(self):
        key, thread = self.chat("busy")
        self.con.execute("UPDATE orchs SET kind='codex',codex_probe=? WHERE id='busy'",
                         (json.dumps({"managed_by":"orchd"}),))
        for last in ({"state": "alive"}, {"state": "unknown"}, OSError("probe failed")):
            with self.subTest(last=last), patch.object(codex_orch, "probe", side_effect=[
                {"state": "idle"}, {"state": "idle"}, last
            ]), patch.object(codex_orch, "stop") as stop:
                self.assertEqual(self.apply("busy")["status"], "retained")
                stop.assert_not_called()
                self.assert_recoverable("busy", key, thread)

    def test_retry_releases_uncertain_stop_after_unarchive_only_on_confirmed_exit(self):
        for batch in (False, True):
            name = "retry-batch" if batch else "retry-one"
            key, thread = self.chat(name)
            self.con.execute("UPDATE orchs SET kind='codex',codex_probe=? WHERE id=?",
                             (json.dumps({"managed_by": "orchd"}), name))
            with self.subTest(batch=batch), patch.object(codex_orch, "probe") as probe, \
                    patch.object(codex_orch, "stop") as stop:
                probe.return_value = {"state": "idle"}
                self.assertEqual(self.apply(name)["status"], "unconfirmed")
                path = next(self.archived.glob(f"*-{thread}.jsonl"))
                path.rename(self.active / path.name)
                target = None if batch else name

                def retry(apply):
                    rows = orch_prune.run(self.con, self.rt, target, apply=apply, routing_config=self.manifest)
                    row = next(item for item in rows if item["orch_id"] == name)
                    self.assertEqual(row["status"], "retained")
                    self.assertIn("desktop_binding", row["reasons"])

                for state in ("unknown", "idle", "alive"):
                    probe.return_value = {"state": state}
                    retry(True)
                    self.assertIsNotNone(store.get_orch(self.con, name)["prune_requested_at"])
                probe.return_value = {"state": "dead"}
                retry(False)
                self.assertIsNotNone(store.get_orch(self.con, name)["prune_requested_at"])
                retry(True)
                stop.assert_called_once()
                self.assert_recoverable(name, key, thread)
                self.rt.stop_worker.assert_not_called()

    def test_managed_codex_only_stops_when_idle_and_confirms_death(self):
        key, _ = self.chat("codex")
        self.con.execute("UPDATE orchs SET kind='codex',codex_probe=? WHERE id='codex'",
                         (json.dumps({"managed_by":"orchd"}),))
        with patch.object(codex_orch, "probe") as probe, patch.object(codex_orch, "stop") as stop:
            probe.return_value = {"state":"alive"}
            self.assert_retained("codex", key, "orch_not_idle")
            probe.return_value = {"state":"unknown"}
            self.assert_retained("codex", key, "runtime_unverified")
            stop.assert_not_called()
            probe.return_value = {"state":"idle"}
            self.assertEqual(self.apply("codex")["status"], "unconfirmed")
            self.assertIsNotNone(self.con.execute("SELECT 1 FROM entries WHERE orch_id='codex'").fetchone())
            stop.assert_called_once()
            probe.return_value = {"state":"dead"}
            self.assertEqual(self.apply("codex")["status"], "stopped_and_archived")
            self.assertIsNone(self.con.execute("SELECT 1 FROM entries WHERE orch_id='codex'").fetchone())
            stop.assert_called_once()
        self.rt.stop_worker.assert_not_called()

    @unittest.skipUnless(shutil.which("zstd"), "optional zstd reader")
    def test_compressed_archive_and_active_segment(self):
        key, thread = self.chat("compressed")
        path = next(self.archived.glob("*.jsonl"))
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        preview, = orch_prune.run(self.con, self.rt)
        self.assertEqual(preview["status"], "eligible")
        (self.active / f"rollout-now-{thread}_2.jsonl.zst").touch()
        self.assert_retained("compressed", key, "desktop_binding")

    def test_unreadable_archive_retained(self):
        key, _ = self.chat("unreadable")
        with patch("orchd.archived_chat._header", side_effect=PermissionError):
            self.assert_retained("unreadable", key, "desktop_binding")
