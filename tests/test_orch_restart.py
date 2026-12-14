import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from orchd import cli, core, entry, intake, interface, mcp_server, orch_restart, store
from orchd.runtime import ORCH_MODELS
from tests.test_intake import PRODUCERS, fixture
from tests.test_orchd import FakeRuntime


class RestartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "orchd.db"
        self.con = store.connect(self.path)
        self.addCleanup(self.con.close)
        self.rt = FakeRuntime()
        self.rt.jobs = {"oldjob": dict(pid=4242, status="busy")}
        store.register_orch(self.con, "old", "claude", model=ORCH_MODELS["sonnet"],
                            socket="/fake/old", session_id="old-session", job_id="oldjob")
        self.con.execute("INSERT INTO entries(id,orch_id,bound_at) VALUES('desktop','old',0)")
        self.rt.stop_worker = Mock(side_effect=self.stop)
        self.rt.start_orch = Mock(side_effect=self.start)

    def stop(self, job):
        self.rt.jobs.pop(job, None)
        self.rt.dead_sockets = {"/fake/old"}

    def start(self, orch_id, model, home):
        self.rt.jobs["newjob"] = dict(pid=4243, status="idle")
        return "/fake/new", "newjob", "new-session"

    def task(self):
        return core.dispatch(self.con, self.rt, orch_thread="old", repo="demo", title="T",
                             instructions="x", done_when="y", model="sonnet", model_reason="r",
                             task_type="code")["id"]

    def run_restart(self, **kwargs):
        return orch_restart.restart(self.con, self.rt, **kwargs)

    def assert_no_start(self, result, step):
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["step"], step)
        self.assertIn("manual_recovery", result)
        self.rt.start_orch.assert_not_called()

    def test_codex_profile_rejects_claude_restart_before_stop(self):
        file = self.path.with_name("config.toml")
        file.write_text('[orch]\nprovider="codex"\n')
        with patch.dict(os.environ, {"ORCHD_CONFIG_FILE": str(file)}):
            self.assert_no_start(self.run_restart(), "select")
        self.rt.stop_worker.assert_not_called()

    def test_normal_sequence_adopts_real_task_and_reads_back_binding(self):
        tid = self.task()
        worker = dict(store.get_task(self.con, tid))
        out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["model"], "sonnet")
        self.assertEqual(out["adopt"]["adopted"], [tid])
        self.assertTrue(out["adopt"]["committed"])
        self.assertEqual(out["adopt"]["notification_errors"], {})
        self.assertEqual(store.get_task(self.con, tid)["orch_thread"], out["new_orch"])
        for key in ("job_id", "worktree", "branch", "session_id"):
            self.assertEqual(store.get_task(self.con, tid)[key], worker[key])
        self.assertEqual(out["binding_status"]["orch_id"], out["new_orch"])
        self.rt.stop_worker.assert_called_once_with("oldjob")
        self.assertEqual([s["step"] for s in out["steps"]],
                         ["stop", "confirm-dead", "start", "wait-alive", "adopt", "binding"])
        self.assertEqual(out["first_prompt"], "盤點上次")

    def test_continuation_wakes_replacement_after_rebinding_and_adoption(self):
        tid = self.task()
        home = Path(self.tmp.name)
        (home / "groups").mkdir()
        (home / "groups" / "old.md").write_text("older entry\n## Restart handoff example\nnewer entry", encoding="utf-8")
        original = self.rt.send_uds

        def send(path, session, text):
            if text.startswith("[orchd restart]"):
                bound = entry.get_entry(self.con, "desktop")["orch_id"]
                self.assertNotEqual(bound, "old")
                self.assertEqual(store.get_task(self.con, tid)["orch_thread"], bound)
            original(path, session, text)

        self.rt.send_uds = send
        with patch.object(core, "orch_home", return_value=home):
            result = self.run_restart()
        self.assertEqual(result["continuation"], {"status": "sent", "notes": "groups/old.md"})
        wakes = [(path, session, text) for path, session, text in self.rt.sent if text.startswith("[orchd restart]")]
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0][:2], ("/fake/new", "new-session"))
        self.assertIn("groups/old.md", wakes[0][2])
        self.assertIn("starts at line 2", wakes[0][2])

    def test_unconfirmed_continuation_keeps_the_replacement_and_reports_recovery(self):
        original = self.rt.send_uds

        def send(path, session, text):
            if text.startswith("[orchd restart]"):
                raise OSError("notification uncertain")
            original(path, session, text)

        self.rt.send_uds = send
        result = self.run_restart()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["continuation"]["status"], "unconfirmed")
        self.assertIn(result["new_orch"], result["continuation"]["recovery"])
        self.assertEqual(entry.get_entry(self.con, "desktop")["orch_id"], result["new_orch"])
        self.rt.start_orch.assert_called_once()

    def test_no_tasks_skips_adopt_and_model_override(self):
        with patch.object(core, "adopt") as adopt:
            out = self.run_restart(model="opus")
        self.assertEqual(out["status"], "done", out)
        self.assertTrue(out["adopt"]["skipped"])
        adopt.assert_not_called()
        self.assertEqual(self.rt.start_orch.call_args.args[1], ORCH_MODELS["opus"])

    def test_restart_defaults_to_the_saved_full_claude_model_id(self):
        self.con.execute("UPDATE orchs SET model=? WHERE id='old'", ("claude-custom-1",))
        out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["model"], "claude-custom-1")
        self.assertEqual(self.rt.start_orch.call_args.args[1], "claude-custom-1")

    def test_failed_stop_output_is_not_death_evidence(self):
        self.rt.stop_worker.side_effect = None  # stop silently fails, as check=False can do
        out = self.run_restart()
        self.assert_no_start(out, "confirm-dead")
        self.assertEqual(out["old_health"]["state"], "alive")
        self.assertIsNotNone(store.get_orch(self.con, "old")["stopped_at"])

    def test_runtime_unknown_never_starts(self):
        self.rt.live_jobs = Mock(return_value=None)
        self.assert_no_start(self.run_restart(), "confirm-dead")

    def test_runtime_probe_failure_never_starts(self):
        self.rt.live_jobs = Mock(side_effect=OSError("probe failed"))
        self.assert_no_start(self.run_restart(), "confirm-dead")

    def test_dead_job_with_live_or_unknown_socket_never_starts(self):
        for listening in (True, None):
            with self.subTest(listening=listening):
                self.rt.socket_listening = Mock(return_value=listening)
                self.assert_no_start(self.run_restart(), "confirm-dead")

    def test_missing_binding_lists_candidates_and_does_not_guess(self):
        self.con.execute("DELETE FROM entries")
        out = self.run_restart()
        self.assert_no_start(out, "select")
        self.assertEqual(out["candidates"]["orchs"][0]["orch_id"], "old")
        self.rt.stop_worker.assert_not_called()

    def test_stale_binding_lists_candidates(self):
        self.con.execute("UPDATE entries SET orch_id='missing'")
        out = self.run_restart()
        self.assert_no_start(out, "select")
        self.assertIn("candidates", out)

    def test_explicit_unbound_old_leaves_binding_alone(self):
        self.con.execute("DELETE FROM entries")
        out = self.run_restart(old_id="old")
        self.assertEqual(out["status"], "done", out)
        self.assertNotIn("binding", out)
        self.assertEqual(self.con.execute("SELECT count(*) FROM entries").fetchone()[0], 0)

    def test_partial_adopt_notification_failure_stops_after_commit(self):
        tid = self.task()
        self.rt.send_uds = Mock(side_effect=OSError("socket failed"))
        out = self.run_restart()
        self.assertEqual(out["step"], "adopt")
        self.assertEqual(out["status"], "failed")
        self.assertTrue(out["adopt"]["committed"])
        self.assertIn("new_owner_error", out["adopt"])
        self.assertEqual(store.get_task(self.con, tid)["orch_thread"], out["new_orch"])
        self.assertEqual(entry.get_entry(self.con, "desktop")["orch_id"], "old")
        self.assertIn("already committed", out["manual_recovery"])

    def test_adopt_uncommitted_or_notification_errors_stop_before_binding(self):
        self.task()
        for adoption in (dict(committed=False), dict(committed=True, notification_errors={"old": "failed"})):
            with self.subTest(adoption=adoption), patch.object(core, "adopt", return_value=adoption):
                out = self.run_restart()
                self.assertEqual(out["step"], "adopt")
                self.assertEqual(out["status"], "failed")
                self.assertEqual(entry.get_entry(self.con, "desktop")["orch_id"], "old")

    def test_dry_run_does_not_mutate_any_registry_or_runtime_state(self):
        self.task()
        before = list(self.con.iterdump())
        out = self.run_restart(dry_run=True)
        self.assertEqual(out["status"], "dry-run")
        self.assertIn("orchd orch start --model sonnet --no-attach", out["plan"])
        self.assertEqual(list(self.con.iterdump()), before)
        self.rt.stop_worker.assert_not_called()
        self.rt.start_orch.assert_not_called()

    def test_cli_dry_run_uses_private_snapshot_and_reports_plan(self):
        before = list(self.con.iterdump())
        with patch.dict(os.environ, ORCHD_HOME=self.tmp.name), patch.object(cli, "Runtime", return_value=self.rt), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["orch", "restart", "--dry-run"]), 0)
        self.assertIn('"status": "dry-run"', output.getvalue())
        self.assertEqual(list(self.con.iterdump()), before)
        self.rt.stop_worker.assert_not_called()
        self.rt.start_orch.assert_not_called()

    def test_cli_success_prints_new_id_and_continuation_on_last_line(self):
        with patch.dict(os.environ, ORCHD_HOME=self.tmp.name), patch.object(cli, "Runtime", return_value=self.rt), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["orch", "restart"]), 0)
        new_id = entry.get_entry(self.con, "desktop")["orch_id"]
        self.assertEqual(output.getvalue().splitlines()[-1], f"New Orch: {new_id}; continuation prompt sent")

    def test_cli_failed_confirmation_returns_nonzero(self):
        self.rt.stop_worker.side_effect = None
        with patch.dict(os.environ, ORCHD_HOME=self.tmp.name), patch.object(cli, "Runtime", return_value=self.rt), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["orch", "restart"]), 1)
        self.assertIn('"step": "confirm-dead"', output.getvalue())
        self.rt.start_orch.assert_not_called()

    def test_stop_and_start_failures_have_exact_stage_and_recovery(self):
        self.rt.stop_worker.side_effect = OSError("stop failed")
        self.assert_no_start(self.run_restart(), "stop")
        self.rt.stop_worker.side_effect = self.stop
        self.rt.start_orch.side_effect = OSError("start failed")
        out = self.run_restart()
        self.assertEqual(out["step"], "start")
        self.assertEqual(out["status"], "failed")
        self.assertIn("orchd orch start --model sonnet --no-attach", out["manual_recovery"])

    def startup_window_runtime(self, window_calls):
        """live_jobs() lists the new job without pid/status for the first `window_calls` calls after start."""
        real = self.rt.live_jobs
        state = dict(started=False, calls=0)
        start = self.start

        def started(orch_id, model, home):
            state["started"] = True
            return start(orch_id, model, home)

        def live_jobs(timeout=None):
            jobs = {k: dict(v) for k, v in real().items()}
            if state["started"] and "newjob" in jobs:
                state["calls"] += 1
                if state["calls"] <= window_calls:
                    jobs["newjob"] = dict(pid=None, status=None)
            return jobs

        self.rt.start_orch.side_effect = started
        self.rt.live_jobs = live_jobs
        return state

    def test_fresh_orch_in_startup_window_is_waited_for_not_judged_dead(self):
        tid = self.task()
        self.startup_window_runtime(window_calls=2)
        with patch.object(orch_restart.time, "sleep") as sleep:
            out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["adopt"]["adopted"], [tid])
        self.assertEqual(out["binding_status"]["orch_id"], out["new_orch"])
        self.assertGreaterEqual(sleep.call_count, 1)
        self.assertIn("wait-alive", [s["step"] for s in out["steps"]])

    def test_orch_that_stays_retired_fails_after_bounded_wait_with_recovery_hint(self):
        self.task()
        state = self.startup_window_runtime(window_calls=10 ** 6)
        clock = dict(now=0.0)
        with patch.object(orch_restart.time, "sleep", side_effect=lambda s: clock.update(now=clock["now"] + s)), \
                patch.object(orch_restart.time, "monotonic", side_effect=lambda: clock["now"]):
            out = self.run_restart()
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["step"], "wait-alive")
        self.assertIn("job_retired", out["error"])
        self.assertIn(f"orchd adopt {out['new_orch']} --from old", out["manual_recovery"])
        self.assertLessEqual(state["calls"], 31)
        self.assertEqual(store.get_task(self.con, store.open_tasks(self.con)[0]["id"])["orch_thread"], "old")

    def manual_recovery(self, *, tasks=True, receipts=True, desktop="old"):
        """Run the documented CLI sequence on a private DB; no real runtime or service."""
        tid = self.task() if tasks else None
        rid = intake.submit(self.con, dict(fixture("event_email.json"), owner_orch="old"),
                            producer="email-adapter", producers=PRODUCERS)["receipt_id"] if receipts else None
        registration = interface.register(self.con, name="adapter", orch_id="old")
        auth = {k: registration[k] for k in ("name", "token")}
        request = interface.submit(self.con, self.rt, **auth, conversation="route",
                                   request_key="pending", text="body")["request_id"]
        disabled = interface.register(self.con, name="disabled", orch_id="old")
        interface.deregister(self.con, name=disabled["name"], token=disabled["token"])

        def command(*args, expected=0):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(list(args)), expected, output.getvalue())
            return json.loads(output.getvalue())

        self.startup_window_runtime(window_calls=10 ** 6)
        clock = dict(now=0.0)
        # Isolate DB, home migration files and Operator identity from the worker environment.
        with patch.dict(os.environ, ORCHD_HOME=self.tmp.name, ORCHD_ROOT=self.tmp.name,
                        ORCHD_ORCH_HOME=str(Path(self.tmp.name) / "home"),
                        ORCHD_INTERFACE_HOME=str(Path(self.tmp.name) / "interface"),
                        ORCHD_ORCH_ID="", ORCHD_WORKTREE=""), \
                patch.object(cli, "Runtime", return_value=self.rt):
            with patch.object(orch_restart.time, "sleep", side_effect=lambda s: clock.update(now=clock["now"] + s)), \
                    patch.object(orch_restart.time, "monotonic", side_effect=lambda: clock["now"]):
                failed = command("orch", "restart", expected=1)
            self.assertEqual(failed["step"], "wait-alive")
            new = failed["new_orch"]
            self.assertIsNotNone(store.get_orch(self.con, "old")["stopped_at"])
            self.assertEqual(entry.get_entry(self.con, "desktop")["orch_id"], "old")
            self.assertEqual({r[0] for r in self.con.execute("SELECT orch_id FROM interface_requests")}, {"old"})
            # NEW finishes publishing its runtime state after the timeout.
            self.rt.live_jobs = lambda timeout=None: self.rt.jobs
            inventory = command("orch", "list", "--all", "--json")
            self.assertEqual(next(o for o in inventory["orchs"] if o["orch_id"] == new)["health"], "alive")
            original = command("binding", "--status")
            self.assertEqual({r["orch_id"] for r in command("interface", "list")}, {"old"})
            open_tasks = command("list")
            backlog = command("intake", "backlog", "--owner", "old")
            if any(t["orch_thread"] == "old" for t in open_tasks) or any(
                    q["owner"] == "old" and q["waiting"] for q in backlog["queues"]):
                adopted = command("adopt", new, "--from", "old")
                self.assertTrue(adopted["committed"])
                self.assertEqual(adopted["notification_errors"], {})
            else:
                self.assertFalse(tasks or receipts)  # empty ownership must skip adopt

            before = list(self.con.iterdump())
            preview = command("interface", "rebind", "--from", "old", "--to", new, "--dry-run")
            self.assertEqual((preview["status"], preview["unanswered"]), ("dry-run", 1))
            self.assertEqual(list(self.con.iterdump()), before)
            sent_before = len(self.rt.sent)
            moved = command("interface", "rebind", "--from", "old", "--to", new)
            self.assertTrue(moved["committed"])
            self.assertEqual(moved["interfaces_migrated"], 2)
            self.assertEqual(moved["interface_wakes"], {str(request): None})
            self.assertNotIn("wake_error", moved)
            self.assertEqual(len(self.rt.sent), sent_before + 1)
            self.assertEqual(self.rt.sent[-1][:2], ("/fake/new", "new-session"))

            if desktop != "old":
                # Another Operator changed Desktop during recovery; preserve that choice.
                store.register_orch(self.con, desktop, "claude", socket="/fake/other", job_id="otherjob")
                self.rt.jobs["otherjob"] = dict(pid=4244, status="idle")
                command("binding", "--to", desktop)
            current = command("binding", "--status")
            if original["orch_id"] == "old" and current["orch_id"] == "old":
                self.assertEqual(command("binding", "--to", new)["notice"], "sent")
            self.assertEqual(command("binding", "--status")["orch_id"], new if desktop == "old" else desktop)
            self.assertEqual({r["orch_id"] for r in command("interface", "list")}, {new})
            self.assertEqual({t["orch_thread"] for t in command("list")}, {new} if tasks else set())
            recovered = command("intake", "backlog", "--owner", new)
            self.assertEqual([(q["owner"], q["waiting"]) for q in recovered["queues"]],
                             [(new, 1)] if receipts else [])
            pending = mcp_server.call("interface_requests", {}, new, self.con, self.rt)
            self.assertEqual([r["id"] for r in pending], [request])
            row = self.con.execute("SELECT * FROM interface_requests WHERE id=?", (request,)).fetchone()
            self.assertEqual(row["orch_id"], new)
            self.assertIsNotNone(row["wake_at"])
            self.assertIsNone(row["wake_error"])
            if tid:
                self.assertEqual(store.get_task(self.con, tid)["orch_thread"], new)
            if rid:
                owner = self.con.execute("SELECT owner_orch FROM intake_events WHERE receipt_id=?", (rid,)).fetchone()[0]
                self.assertEqual(owner, new)

    def test_documented_manual_recovery_moves_tasks_desktop_interfaces_and_pending_requests(self):
        self.manual_recovery()

    def test_documented_manual_recovery_adopts_receipts_without_tasks(self):
        self.manual_recovery(tasks=False)

    def test_documented_manual_recovery_skips_empty_adopt(self):
        self.manual_recovery(tasks=False, receipts=False)

    def test_documented_manual_recovery_preserves_changed_desktop_binding(self):
        self.manual_recovery(desktop="other")

    def test_slow_probes_cannot_carry_the_wait_past_the_deadline(self):
        """Each probe may only use the remaining budget; an alive answer that lands late is not accepted."""
        self.task()
        clock = dict(now=0.0)
        budgets = []
        self.startup_window_runtime(window_calls=2)  # alive only on the third probe
        window = self.rt.live_jobs

        def slow_probe(timeout=None):
            if timeout is None:  # restart's own pre-start probes
                return window()
            budgets.append(timeout)
            clock["now"] += min(14, timeout)  # each probe runs up to 14s or its budget
            return window()

        self.rt.live_jobs = slow_probe
        with patch.object(orch_restart.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(orch_restart.time, "sleep", side_effect=lambda s: clock.update(now=clock["now"] + s)):
            out = self.run_restart()
        self.assertEqual(out["status"], "failed", out)
        self.assertEqual(out["step"], "wait-alive")
        self.assertLessEqual(clock["now"], orch_restart.STARTUP_WAIT_SECONDS + 1e-9)
        self.assertTrue(all(b <= orch_restart.STARTUP_WAIT_SECONDS for b in budgets))
        self.assertEqual(budgets, [15, 15])  # capped at the probe limit; never a third probe past 30s

    def test_new_job_that_is_absent_or_failed_is_not_waited_for(self):
        self.task()
        self.rt.start_orch.side_effect = lambda *a: ("/fake/new", "newjob", "new-session")
        with patch.object(orch_restart.time, "sleep") as sleep:
            out = self.run_restart()
        self.assertEqual(out["step"], "wait-alive")
        self.assertIn("job_absent", out["error"])
        sleep.assert_not_called()

    def test_binding_failure_and_readback_failure_are_reported(self):
        with patch.object(entry, "bind", side_effect=OSError("bind failed")):
            out = self.run_restart()
        self.assertEqual(out["step"], "binding")
        self.assertIsNotNone(out["new_orch"])
        with patch.object(entry, "snapshot", side_effect=OSError("readback failed")):
            out = self.run_restart()
        self.assertEqual(out["step"], "binding-status")
        self.assertEqual(out["status"], "failed")

    def test_binding_notice_failure_preserves_committed_binding(self):
        self.rt.send_uds = Mock(side_effect=OSError("notice failed"))
        out = self.run_restart()
        self.assertEqual(out["step"], "binding-status")
        self.assertEqual(out["binding_status"]["orch_id"], out["new_orch"])
        self.assertEqual(out["status"], "failed")

    def test_changed_binding_is_not_overwritten(self):
        original = self.start

        def change_binding(*args):
            self.con.execute("UPDATE entries SET orch_id='other'")
            return original(*args)

        self.rt.start_orch.side_effect = change_binding
        out = self.run_restart()
        self.assertEqual(out["step"], "binding")
        self.assertEqual(out["status"], "failed")
        self.assertEqual(entry.get_entry(self.con, "desktop")["orch_id"], "other")

    def adapter(self, name="adapter"):
        registration = interface.register(self.con, name=name, orch_id="old")
        return dict(name=name, token=registration["token"])

    def submit(self, auth, key="one", con=None):
        return interface.submit(con or self.con, self.rt, **auth, conversation="thread",
                                request_key=key, text="question")

    def test_stale_registration_follows_two_restarts(self):
        auth = self.adapter()
        first = self.run_restart()
        self.assertEqual(first["status"], "done", first)
        renewed = interface.register(self.con, **auth, orch_id="old")
        self.assertEqual(renewed["orch_id"], first["new_orch"])
        self.submit(auth, key="first")
        self.assertEqual(len(interface.requests(self.con, first["new_orch"])), 1)

        self.rt.stop_worker.side_effect = lambda job: (self.rt.jobs.pop(job, None),
                                                       setattr(self.rt, "dead_sockets", {"/fake/new"}))
        second = self.run_restart()
        self.assertEqual(second["status"], "done", second)
        renewed = interface.register(self.con, **auth, orch_id="old")
        self.assertEqual(renewed["orch_id"], second["new_orch"])
        self.submit(auth, key="second")
        self.assertEqual(len(interface.requests(self.con, second["new_orch"])), 2)

    def test_registration_without_successor_still_rejects_stopped_owner(self):
        auth = self.adapter()
        store.stop_orch(self.con, "old")
        with self.assertRaisesRegex(ValueError, "Orch stopped or missing"):
            interface.register(self.con, **auth, orch_id="old")

    def test_restart_moves_all_interfaces_preserving_tokens_and_inactive_leases(self):
        active = self.adapter()
        disabled = self.adapter("disabled")
        self.adapter("expired")
        interface.deregister(self.con, **disabled)
        self.con.execute("UPDATE interfaces SET expires_at=0 WHERE name='expired'")
        before = [dict(row) for row in self.con.execute("SELECT * FROM interfaces ORDER BY name")]
        out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["interfaces_migrated"], 3)
        after = [dict(row) for row in self.con.execute("SELECT * FROM interfaces ORDER BY name")]
        self.assertEqual(after, [dict(row, orch_id=out["new_orch"]) for row in before])
        interface.register(self.con, **active, orch_id=out["new_orch"])
        interface.register(self.con, name="new-adapter", orch_id=out["new_orch"])
        with self.assertRaises(ValueError):
            interface.register(self.con, name="wrong-owner", orch_id="old")
        with self.assertRaisesRegex(ValueError, "inactive"):
            self.submit(disabled)
        with patch.object(core, "_notify_orch") as notify:
            self.assertIsNone(self.submit(active)["wake_error"])
            self.assertEqual(notify.call_args.args[2], out["new_orch"])

    def test_restart_preserves_pending_replies_and_immutable_origin_routes(self):
        auth = self.adapter()
        rid = self.submit(auth)["request_id"]
        interface.reply(self.con, "old", request_id=rid, text="answer")
        before = dict(self.con.execute("SELECT * FROM interface_requests WHERE id=?", (rid,)).fetchone())
        out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        after = dict(self.con.execute("SELECT * FROM interface_requests WHERE id=?", (rid,)).fetchone())
        self.assertEqual(after, dict(before, orch_id=out["new_orch"]))
        self.assertEqual(interface.fetch(self.con, **auth, conversation="thread"),
                         [dict(request_id=rid, conversation="thread", reply="answer")])
        self.assertEqual(self.submit(auth)["request_id"], rid)
        for _ in range(2):
            interface.ack(self.con, **auth, conversation="thread", request_id=rid)
        self.assertEqual(interface.fetch(self.con, **auth, conversation="thread"), [])

    def test_restart_carries_pending_interim_and_accepts_final_from_new_owner(self):
        auth = self.adapter()
        rid = self.submit(auth)["request_id"]
        interface.reply(self.con, "old", request_id=rid, text="working", kind="interim")
        out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        both = ["interim", "final"]
        self.assertEqual(interface.fetch(self.con, **auth, conversation="thread", kinds=both),
                         [dict(request_id=rid, conversation="thread", kind="interim", reply="working")])
        self.assertEqual([r["id"] for r in interface.requests(self.con, out["new_orch"])], [rid])
        interface.reply(self.con, out["new_orch"], request_id=rid, text="done")
        self.assertEqual([r["kind"] for r in interface.fetch(self.con, **auth, conversation="thread", kinds=both)], both)

    def test_restart_rewakes_unanswered_requests_including_previously_delivered(self):
        auth = self.adapter()
        delivered = self.submit(auth)["request_id"]
        with patch.object(interface, "wake", return_value="OSError"):
            pending = self.submit(auth, "pending")["request_id"]
        with patch.object(core, "_notify_orch") as notify:
            out = self.run_restart()
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["interface_wakes"], {delivered: None, pending: None})
        self.assertEqual([call.args[2] for call in notify.call_args_list], [out["new_orch"]] * 2)
        self.assertEqual([r["id"] for r in interface.requests(self.con, out["new_orch"])], [delivered, pending])
        interface.reply(self.con, out["new_orch"], request_id=pending, text="recovered")
        self.assertEqual(interface.fetch(self.con, **auth, conversation="thread")[0]["request_id"], pending)

    def test_interface_move_rolls_back_with_binding(self):
        self.adapter()
        original = interface.migrate_owner

        def fail(*args):
            original(*args)
            raise OSError("migration failed")

        with patch.object(interface, "migrate_owner", side_effect=fail):
            out = self.run_restart()
        self.assertEqual(out["status"], "failed")
        self.assertEqual(entry.get_entry(self.con, "desktop")["orch_id"], "old")
        self.assertEqual(self.con.execute("SELECT orch_id FROM interfaces").fetchone()[0], "old")

    def test_restart_unbound_orch_still_migrates_interfaces(self):
        auth = self.adapter()
        self.con.execute("DELETE FROM entries")
        out = self.run_restart(old_id="old")
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["interfaces_migrated"], 1)
        self.assertIsNone(self.submit(auth)["wake_error"])

    def test_restart_serializes_with_submit_committed_before_wake(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        auth = self.adapter()
        committed, resume = Event(), Event()
        original = interface.wake

        def pause(con, rt, rid):
            committed.set()
            if not resume.wait(10):
                raise TimeoutError("restart did not finish")
            return original(con, rt, rid)

        def send():
            con = store.connect(self.path)
            try:
                with patch.object(interface, "wake", side_effect=pause):
                    return self.submit(auth, con=con)
            finally:
                con.close()

        # Restart's sweep must use the real wake rather than the paused submit.
        original_sweep = interface.sweep
        def sweep(con, rt):
            with patch.object(interface, "wake", original):
                return original_sweep(con, rt)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(send)
            try:
                self.assertTrue(committed.wait(10))
                with patch.object(interface, "sweep", side_effect=sweep):
                    out = self.run_restart()
                self.assertEqual(out["status"], "done", out)
            finally:
                resume.set()
            receipt = future.result(timeout=10)
        self.assertIsNone(receipt["wake_error"])
        row = self.con.execute("SELECT * FROM interface_requests WHERE id=?", (receipt["request_id"],)).fetchone()
        self.assertEqual(row["orch_id"], out["new_orch"])
        self.assertIsNotNone(row["wake_at"])

    def test_submit_during_migration_waits_and_uses_new_owner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        auth = self.adapter()
        ready, submit_now, started = Event(), Event(), Event()
        original = interface.migrate_owner

        def send():
            con = store.connect(self.path)
            try:
                ready.set()
                if not submit_now.wait(10):
                    raise TimeoutError("migration did not start")
                started.set()
                return self.submit(auth, con=con)
            finally:
                con.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(send)
            try:
                self.assertTrue(ready.wait(10))
                def migrate(*args):
                    submit_now.set()
                    self.assertTrue(started.wait(10))
                    return original(*args)
                with patch.object(interface, "migrate_owner", side_effect=migrate):
                    out = self.run_restart()
                self.assertEqual(out["status"], "done", out)
            finally:
                submit_now.set()
            receipt = future.result(timeout=10)
        self.assertIsNone(receipt["wake_error"])
        self.assertEqual(self.con.execute("SELECT orch_id FROM interface_requests WHERE id=?",
                                         (receipt["request_id"],)).fetchone()[0], out["new_orch"])
