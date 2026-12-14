"""External listeners can coexist with an old DB without inheriting private records."""
from orchd import intake, intake_bridge, intake_decide, intake_notify, interface
from tests.test_intake import IntakeBase, fixture
from tests.test_orchd import FakeRuntime
from tests.test_intake_decide import DecideBase


class LegacyGuardTests(IntakeBase):
    def test_reserved_account_rejects_both_versions_without_blocking_other_sources(self):
        self.con.executescript("""
            CREATE TABLE channel_sources(id TEXT, adapter_id TEXT, provider TEXT, account_ref TEXT);
            INSERT INTO channel_sources VALUES ('private', 'listener', 'gmail', 'alice@example.com');
        """)
        for name in ('event_email.json', 'event_v2_email.json'):
            with self.assertRaises(PermissionError):
                self.submit(name)
        with self.assertRaises(intake.IntakeError):
            intake.draft(self.con, fixture('draft_v1.json'))
        self.assertEqual(self.con.execute('SELECT count(*) FROM intake_drafts').fetchone()[0], 0)
        registration = interface.register(self.con, name='listener', orch_id='orch-1')
        with self.assertRaises(PermissionError):
            interface.submit(self.con, FakeRuntime(), name='listener', token=registration['token'],
                             conversation='dm', request_key='1', text='hello')
        self.assertEqual(self.submit('event_line_owned.json', 'line-adapter')['status'], 'received')

    def test_hidden_receipt_cannot_be_shown_or_block_the_queue(self):
        old = self.submit('event_v2_email.json')['receipt_id']
        new = self.submit()['receipt_id']
        self.con.execute('CREATE TABLE channel_messages(intake_receipt_id TEXT)')
        self.con.execute('INSERT INTO channel_messages VALUES (?)', (old,))
        self.assertEqual([r['receipt_id'] for r in intake.pending(self.con, limit=1)['events']], [new])
        with self.assertRaises(PermissionError):
            intake_bridge.show(self.con, old, 'operator')

    def test_linked_requests_hidden_before_pagination_and_cannot_be_answered(self):
        registration = interface.register(self.con, name='listener', orch_id='orch-1')
        auth = dict(name='listener', token=registration['token'], conversation='dm')
        old, new = [interface.submit(self.con, FakeRuntime(), **auth, request_key=key, text=key)['request_id']
                    for key in ('old', 'new')]
        self.con.execute('CREATE TABLE channel_legacy_refs(system TEXT, old_id TEXT, new_kind TEXT)')
        self.con.execute("INSERT INTO channel_legacy_refs VALUES ('interface', ?, 'message')", (str(old),))
        self.assertEqual([r['id'] for r in interface.requests(self.con, 'orch-1', limit=1)], [new])
        with self.assertRaises(PermissionError):
            interface.reply(self.con, 'orch-1', request_id=old, text='blocked')
        self.con.execute("UPDATE interface_requests SET reply='restricted' WHERE id=?", (old,))
        interface.reply(self.con, 'orch-1', request_id=new, text='ok')
        self.assertEqual([r['reply'] for r in interface.fetch(self.con, **auth, limit=1)], ['ok'])

    def test_retired_tools_and_dispatch_arguments_do_not_silently_fall_back(self):
        from orchd import cli, mcp_server
        self.assertNotIn("channels", cli.build_parser()._subparsers._group_actions[0].choices)
        self.assertFalse(any(t["name"].startswith("channels_") for t in mcp_server.TOOLS))
        for key in ("origin_message_id", "attachment_refs"):
            for tool, args in (("dispatch", {key: "old"}), ("dispatch_batch", {"tasks": [{key: "old"}]})):
                with self.assertRaisesRegex(ValueError, "Channels retired"):
                    mcp_server.call(tool, args, "orch-1", self.con, FakeRuntime())
        self.assertEqual(self.con.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_old_payload_does_not_become_an_ordinary_draft(self):
        intake.draft(self.con, fixture("draft_v1.json"))
        self.con.execute("ALTER TABLE intake_drafts ADD COLUMN payload_json TEXT")
        self.con.execute("UPDATE intake_drafts SET payload_json='{}'")
        with self.assertRaises(intake.IntakeError):
            intake.draft(self.con, fixture("draft_v1.json"))


class LegacyQueueTests(DecideBase):
    def test_linked_decisions_and_wakes_stay_private(self):
        old = self.receipt()
        self.decide(old, "attach_existing", issue_ref="github:example-org/example-app#12", goal_id=self.goal)
        hidden = self.receipt()
        visible = self.receipt()
        self.con.execute("CREATE TABLE channel_messages(intake_receipt_id TEXT)")
        self.con.executemany("INSERT INTO channel_messages VALUES (?)", [(old,), (hidden,)])
        self.assertEqual(intake_decide.decisions(self.con)["decisions"], [])
        self.assertEqual(intake_decide.backlog(self.con)["queues"][0]["waiting"], 1)
        self.rt.sent.clear()
        intake_notify.deliver_due(self.con, self.rt, now=10**10)
        self.assertEqual(len(self.rt.sent), 1)
        self.assertIn(visible, self.rt.sent[0][-1])
        self.assertNotIn(hidden, self.rt.sent[0][-1])
