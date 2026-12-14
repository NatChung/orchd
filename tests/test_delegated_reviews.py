import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid
from unittest.mock import Mock, patch

from app_support import AppBase
from orchd import interface, task_continuations, task_origins
from orchd import app_worker, core, delegated_reviews as reviews, legacy_continuations as legacy, store


class DelegatedReviews(AppBase):
    expected_origins = 0

    def authorize_route(self):
        legacy.authorize(self.con, self.id, expected=self.expected, authorization='original-operator', route=self.route)

    def setUp(self):
        super().setUp()
        clean = patch.dict(os.environ, {k: '' for k in ('ORCHD_TASK_ID', 'ORCHD_WORKTREE', 'ORCHD_ORCH_ID')})
        clean.start()
        self.addCleanup(clean.stop)
        self.target_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.target_tmp.cleanup)
        self.target_path = Path(self.target_tmp.name) / 'web' / 'orchd.db'
        self.target = store.connect(self.target_path)
        self.addCleanup(self.target.close)
        self.control_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.control_tmp.cleanup)
        self.profile = Path(self.control_tmp.name) / 'profile.json'
        self.reviewer = dict(id='web-reviewer', session_id='reviewer-session', job_id='reviewer-job')
        store.register_orch(self.target, kind='claude', socket='/fixture/web.sock', **self.reviewer)
        store.update_task(self.con, self.id, branch='original-branch')
        self.idle()
        task = store.get_task(self.con, self.id)
        self.expected = {k: task[k] for k in store.ANSWER_TARGET_FIELDS}
        self.route = dict(account='fixture', workspace='workspace', channel='web-channel', thread='1.2', project='web', repo=task['repo'])
        self.authorize_route()
        self.before_task = dict(store.get_task(self.con, self.id))
        self.grant = reviews.install(self.con, self.target, task_id=self.id, expected=self.expected,
                                     route=self.route, authorization='review-operator', reviewer=self.reviewer)
        self.binding = dict(id='test-formal', task_id=self.id, expected=self.expected,
                            profile=str(self.profile), authorization_id='original-operator', **self.route)
        self.profile.write_text(json.dumps(dict(task_id=self.id, expected=self.expected,
            authorization_id='original-operator', delegated_review={k: self.grant[k]
                for k in ('reviewer_db', 'grant_id', 'grant_digest', 'reviewer')})))
        self.profile.chmod(0o600)
        self.prompt = 'Original untrusted source request: list every pending question.'
        key = 'continuation:test-formal:request'
        with patch.object(app_worker, 'control', return_value=dict(status='queued', pending=1, delivered=0)):
            core.followup(self.con, self.rt, self.id, self.prompt, expected=self.expected, idempotency_key=key)
        acceptance = self.con.execute("SELECT id FROM messages WHERE kind='followup'").fetchone()[0]
        ids = [r['id'] for r in store.pending_answers(self.con, self.id)]
        self.con.execute('INSERT INTO worker_deliveries VALUES(?,?,?,?,?,?,?,?,?)',
            ('delivery', self.id, self.gen, task['session_id'], 'native-turn', json.dumps(ids), 'delivered', None, 0))
        store.update_task(self.con, self.id, active_turn='native-turn')
        self.rt.send_uds = Mock()
        with patch.dict(os.environ, {'ORCHD_WORKTREE': task['worktree']}):
            self.assertTrue(legacy.worker_report(self.con, self.rt, self.id, 'Complete handoff with all pending questions.', request_key=key))
        self.rt.send_uds.assert_not_called()
        self.request = dict(binding_id='test-formal', request_id='request', accepted_id=acceptance,
                            turn_id='native-turn', body='Short user answer.', prompt=self.prompt)
        provider = patch('orchd.task_continuations._codex_evidence',
                         return_value=(dict(state='delivered'), self.request['body'], 'native-turn'))
        provider.start()
        self.addCleanup(provider.stop)

    def reviewer_context(self, **changes):
        return patch.dict(os.environ, dict(ORCHD_HOME=str(self.target_path.parent),
            ORCHD_ORCH_ID=self.reviewer['id'], ORCHD_TASK_ID='', ORCHD_WORKTREE='', **changes))

    def offer(self):
        return reviews.offer(self.con, self.rt, self.binding, self.request)

    def test_worker_status_stays_local_and_only_native_review_notifies(self):
        # A resumed worker may also run its original reporting commands.
        with patch.object(core, '_notify_orch') as historical:
            self.assertTrue(core.progress(self.con, self.rt, self.id, 'checkpoint'))
            self.assertTrue(core.ask(self.con, self.rt, self.id, 'which option?'))
            self.assertEqual(store.get_task(self.con, self.id)['status'], 'question')
            self.assertTrue(core.report(self.con, self.rt, self.id, 'done', 'finished', 'proof'))
            historical.assert_not_called()
        self.assertEqual(store.get_task(self.con, self.id)['status'], 'done')
        for kind in ('question', 'report', 'progress'):
            row = store.latest_message(self.con, self.id, kind)
            self.assertIsNone(row['recipient_orch'])
            self.assertIsNone(row['wake_error'])
        self.assertEqual(store.latest_message(self.con, self.id, 'report')['evidence'], 'proof')
        self.rt.send_uds.assert_not_called()
        self.assertEqual(self.offer(), self.offer())
        self.rt.send_uds.assert_called_once()

    def test_revoked_delegation_does_not_reactivate_original_status_notifications(self):
        reviews.revoke(self.target, self.grant['grant_id'], reason='pause')
        with patch.object(core, '_notify_orch') as historical:
            self.assertTrue(core.report(self.con, self.rt, self.id, 'blocked', 'hold', None))
            historical.assert_not_called()
        self.assertEqual(store.get_task(self.con, self.id)['status'], 'blocked')
        self.assertIsNone(store.latest_message(self.con, self.id, 'report')['recipient_orch'])
        with self.assertRaises(PermissionError):
            self.offer()

    def test_other_tasks_still_notify_on_the_same_database(self):
        other = dict(store.get_task(self.con, self.id), id='ordinary')
        self.con.execute('INSERT INTO tasks (' + ','.join(other) + ') VALUES (' +
                         ','.join('?' for _ in other) + ')', tuple(other.values()))
        with patch.object(core, '_notify_orch') as historical:
            self.assertTrue(core.progress(self.con, self.rt, 'ordinary', 'checking'))
            historical.assert_called_once()
        self.assertEqual(store.latest_message(self.con, 'ordinary', 'progress')['recipient_orch'],
                         other['orch_thread'])

    def test_same_original_identity_complete_report_and_one_native_notification(self):
        review_id = self.offer()
        self.assertEqual(self.offer(), review_id)
        self.rt.send_uds.assert_called_once()
        self.assertEqual(str(uuid.UUID(self.rt.send_uds.call_args.kwargs['message_uuid'])),
                         str(uuid.uuid5(uuid.NAMESPACE_URL, review_id)))
        self.assertEqual(self.rt.send_uds.call_args.args[:2], ('/fixture/web.sock', 'reviewer-session'))
        self.assertIsNone(reviews.decision(self.con, self.rt, self.binding, self.request))
        with self.reviewer_context():
            read = reviews.read(self.target, review_id, rt=self.rt)
            self.assertEqual(read['full_report'], 'Complete handoff with all pending questions.')
            self.assertEqual(read['untrusted_source_prompt'], self.prompt)
            value = reviews.approve(self.target, review_id, version=read['version'], body='Every requested question.', rt=self.rt)
            self.assertEqual(value['approver'], 'web-reviewer')
            self.assertEqual(reviews.approve(self.target, review_id, version=read['version'], body='Every requested question.', rt=self.rt), value)
            with self.assertRaisesRegex(ValueError, 'conflict'):
                reviews.approve(self.target, review_id, version=read['version'], body='Changed answer.', rt=self.rt)
        result = reviews.decision(self.con, self.rt, self.binding, self.request)
        self.assertEqual(result['text'], 'Every requested question.')
        self.assertEqual(result['approver'], 'web-reviewer')
        self.assertEqual({k: store.get_task(self.con, self.id)[k] for k in self.expected}, self.expected)
        self.assertEqual(self.con.execute('SELECT count(*) FROM task_origins').fetchone()[0], self.expected_origins)

    def test_operator_old_owner_worker_wrong_profile_cannot_read_or_approve(self):
        review_id = self.offer()
        for env in (dict(ORCHD_ORCH_ID=''), dict(ORCHD_ORCH_ID='thread-A'),
                    dict(ORCHD_TASK_ID=self.id), dict(ORCHD_WORKTREE=self.expected['worktree']),
                    dict(ORCHD_HOME=str(self.db.parent))):
            context = dict(ORCHD_HOME=str(self.target_path.parent), ORCHD_ORCH_ID='web-reviewer',
                           ORCHD_TASK_ID='', ORCHD_WORKTREE='')
            context.update(env)
            with patch.dict(os.environ, context):
                with self.assertRaises(PermissionError):
                    reviews.read(self.target, review_id, rt=self.rt)
                with self.assertRaises(PermissionError):
                    reviews.approve(self.target, review_id, version='fake', body='Cannot approve.', rt=self.rt)

    def test_read_required_and_version_is_exact(self):
        review_id = self.offer()
        version = self.target.execute('SELECT digest FROM delegated_review_requests').fetchone()[0]
        with self.reviewer_context():
            with self.assertRaises(PermissionError):
                reviews.approve(self.target, review_id, version=version, body='Unread report.', rt=self.rt)
            reviews.read(self.target, review_id, rt=self.rt)
            with self.assertRaises(PermissionError):
                reviews.approve(self.target, review_id, version='old-version', body='Stale report.', rt=self.rt)

    def test_revoked_delegation_is_present_and_never_falls_back(self):
        review_id = self.offer()
        reviews.revoke(self.target, self.grant['grant_id'], reason='Operator stopped this isolated review')
        self.assertTrue(reviews.active(self.con, self.id))
        with self.assertRaises(PermissionError):
            self.offer()
        with self.assertRaises(PermissionError):
            reviews.decision(self.con, self.rt, self.binding, self.request)
        with self.reviewer_context(), self.assertRaises(PermissionError):
            reviews.read(self.target, review_id, rt=self.rt)

    def test_actual_native_report_and_request_tampering_are_rejected(self):
        self.offer()
        changed = dict(self.request, turn_id='later-turn')
        with self.assertRaises(ValueError):
            reviews.offer(self.con, self.rt, self.binding, changed)
        self.con.execute("UPDATE messages SET body='Incomplete fake report' WHERE kind='progress'")
        with self.assertRaises(ValueError):
            reviews.decision(self.con, self.rt, self.binding, self.request)

    def test_reviewer_session_replacement_is_not_accepted(self):
        self.offer()
        self.target.execute("UPDATE orchs SET session_id='replacement' WHERE id='web-reviewer'")
        with self.assertRaises(PermissionError):
            reviews.decision(self.con, self.rt, self.binding, self.request)

    def test_forged_source_pointer_cannot_select_worker_owned_review_database(self):
        fake = self.db.parent / 'forged-web.db'
        destination = sqlite3.connect(fake)
        self.target.backup(destination)
        destination.close()
        self.con.execute('UPDATE delegated_review_targets SET target_database=?', (str(fake),))
        with self.assertRaises(PermissionError):
            self.offer()

    def test_private_profile_required_and_bound_route_cannot_change(self):
        self.profile.chmod(0o644)
        with self.assertRaises(PermissionError):
            self.offer()
        self.profile.chmod(0o600)
        with self.assertRaises(PermissionError):
            reviews.offer(self.con, self.rt, dict(self.binding, thread='other-thread'), self.request)

    def test_notification_uncertainty_survives_restart_without_second_prompt(self):
        self.rt.send_uds.side_effect = RuntimeError('uncertain write')
        with self.assertRaises(RuntimeError):
            self.offer()
        self.assertEqual(self.target.execute('SELECT notification_state FROM delegated_review_requests').fetchone()[0], 'uncertain')
        self.rt.send_uds.side_effect = None
        self.offer()
        self.rt.send_uds.assert_called_once()

    def test_definite_absent_socket_can_retry_same_review_without_reviving(self):
        self.rt.send_uds.side_effect = FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            self.offer()
        self.rt.send_uds.side_effect = None
        self.offer()
        self.assertEqual(self.rt.send_uds.call_count, 2)
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_requests').fetchone()[0], 1)

    def test_identical_install_replay_and_revoked_install_refusal(self):
        self.assertEqual(reviews.install(self.con, self.target, task_id=self.id, expected=self.expected,
            route=self.route, authorization='review-operator', reviewer=self.reviewer), self.grant)
        reviews.revoke(self.target, self.grant['grant_id'], reason='Operator stopped this isolated review')
        with self.assertRaises(PermissionError):
            reviews.install(self.con, self.target, task_id=self.id, expected=self.expected,
                route=self.route, authorization='review-operator', reviewer=self.reviewer)

    def test_revocation_is_operator_only_and_audit_is_immutable(self):
        with self.reviewer_context(), self.assertRaises(PermissionError):
            reviews.revoke(self.target, self.grant['grant_id'], reason='Owner cannot change Operator grant')
        result = reviews.revoke(self.target, self.grant['grant_id'], reason='Rollback this grant')
        self.assertEqual(reviews.revoke(self.target, self.grant['grant_id'], reason='Rollback this grant'), result)
        with self.assertRaisesRegex(ValueError, 'audit conflict'):
            reviews.revoke(self.target, self.grant['grant_id'], reason='Rewrite the original reason')
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_revocations').fetchone()[0], 1)

    def test_revocation_during_provider_verification_cannot_return_old_approval(self):
        review_id = self.offer()
        with self.reviewer_context():
            read = reviews.read(self.target, review_id, rt=self.rt)
            reviews.approve(self.target, review_id, version=read['version'], body='Approved before revocation.', rt=self.rt)
        from orchd import task_continuations
        original = task_continuations.followup_evidence
        def revoke_while_reading(*args, **kwargs):
            result = original(*args, **kwargs)
            reviews.revoke(self.target, self.grant['grant_id'], reason='Revoke during read')
            return result
        with patch.object(task_continuations, 'followup_evidence', side_effect=revoke_while_reading):
            with self.assertRaises(PermissionError):
                reviews.decision(self.con, self.rt, self.binding, self.request)

    def test_native_mcp_reads_complete_report_then_approves_without_shell(self):
        from orchd import mcp_server
        review_id = self.offer()
        notification = self.rt.send_uds.call_args.args[2]
        self.assertIn('mcp__orchd__delegated_review_read', notification)
        self.assertNotIn('read_command', notification)
        self.assertNotIn('--body-file', notification)
        schemas = {tool['name']: tool for tool in mcp_server.TOOLS}
        self.assertEqual(set(schemas['delegated_review_read']['inputSchema']['required']), {'review_id'})
        self.assertEqual(set(schemas['delegated_review_approve']['inputSchema']['required']), {'review_id', 'version', 'body'})
        self.assertFalse(any(tool['name'].startswith('delegated_review_') for tool in mcp_server.ENTRY_TOOLS))
        with self.reviewer_context():
            with self.assertRaises(PermissionError):
                mcp_server.call('delegated_review_approve', dict(review_id=review_id, version='unread', body='No receipt.'),
                                self.reviewer['id'], self.target, self.rt)
            read = mcp_server.call('delegated_review_read', dict(review_id=review_id), self.reviewer['id'], self.target, self.rt)
            self.assertEqual(read['full_report'], 'Complete handoff with all pending questions.')
            approval = mcp_server.call('delegated_review_approve', dict(review_id=review_id, version=read['version'], body='Native Web review.'),
                                      self.reviewer['id'], self.target, self.rt)
            self.assertEqual(approval['approver'], self.reviewer['id'])
        self.assertEqual(reviews.decision(self.con, self.rt, self.binding, self.request)['text'], 'Native Web review.')

    def test_native_mcp_rejects_wrong_owner_worker_and_metadata_impersonation(self):
        from orchd import mcp_server
        review_id = self.offer()
        with self.reviewer_context():
            with self.assertRaises(PermissionError):
                mcp_server.call('delegated_review_read', dict(review_id=review_id), 'other-orch', self.target, self.rt)
            with patch.dict(os.environ, {'ORCHD_TASK_ID': self.id}), self.assertRaises(PermissionError):
                mcp_server.call('delegated_review_read', dict(review_id=review_id), self.reviewer['id'], self.target, self.rt)
            with self.assertRaises(ValueError):
                mcp_server.call('delegated_review_read', dict(review_id=review_id, owner='forged'), self.reviewer['id'], self.target, self.rt)
        before = self.target.execute('SELECT count(*) FROM orchs').fetchone()[0]
        with patch.dict(os.environ, {'ORCHD_ORCH_ID': ''}):
            result = mcp_server.handle(dict(id=1, method='tools/call', params=dict(name='delegated_review_read',
                arguments=dict(review_id=review_id), _meta=dict(threadId='metadata-forged-orch'))), self.target, self.rt)
        self.assertTrue(result['result']['isError'])
        self.assertEqual(self.target.execute('SELECT count(*) FROM orchs').fetchone()[0], before)


def retained_fixture(case):
    store.register_orch(case.con, 'thread-A', 'claude')
    reg = interface.register(case.con, name='fixture', orch_id='thread-A')
    request = interface.submit(case.con, case.rt, name='fixture', token=reg['token'],
                               conversation='first-thread', request_key='start', text='First request')
    task = store.get_task(case.con, case.id)
    case.rt.repo_path = lambda repo: task['repo_path']
    origin = task_origins.request_origin(case.con, case.rt, 'thread-A', request['request_id'], task['repo'])
    task_origins.capture(case.con, case.id, origin, 'original-dispatch', 'intent')
    digest = task_origins.digest(origin)
    task_continuations.prepare(case.con, case.id, dict(origin_digest=digest), dict(owner='author'))
    lease = task_continuations.bind_original_worker(case.con, case.id)
    return dict(lease_id=lease['id'], owner=lease['owner'], origin_digest=digest,
                expected=case.expected, authorization='original-operator', route=case.route)


class RetainedReviews(DelegatedReviews):
    """Exercise the same read, approval, replay and revocation contract with a native author."""
    expected_origins = 1

    def authorize_route(self):
        self.params = retained_fixture(self)
        self.original = self.snapshot()
        legacy.authorize_retained(self.con, self.id, **self.params)
        with self.assertRaisesRegex(PermissionError, 'requires delegated review'):
            self.check_route()
        self.assertEqual(self.original, self.snapshot())

    def snapshot(self):
        return [tuple(self.con.execute('SELECT * FROM ' + table).fetchone())
                for table in ('task_continuations', 'task_origins')]

    def check_route(self):
        return legacy.check(self.con, self.id, expected=self.expected, route=self.route)

    def test_replay_keeps_custody_and_rejects_retarget(self):
        legacy.authorize_retained(self.con, self.id, **self.params)
        self.assertEqual(self.original, self.snapshot())
        self.assertEqual(self.con.execute(
            "SELECT count(*) FROM messages WHERE kind='retained_route_authorized'").fetchone()[0], 1)
        with self.assertRaises(PermissionError):
            legacy.authorize_retained(self.con, self.id, **dict(self.params, route=dict(self.route, thread='elsewhere')))
        with self.assertRaises(PermissionError):
            legacy.check(self.con, self.id, expected=self.expected, route=dict(self.route, thread='elsewhere'))

    def test_revocation_denies_new_route_use(self):
        reviews.revoke(self.target, self.grant['grant_id'], reason='stop')
        with self.assertRaises(PermissionError):
            self.check_route()

    def test_source_changed_after_read_blocks_approval(self):
        review_id = self.offer()
        with self.reviewer_context():
            value = reviews.read(self.target, review_id, rt=self.rt)
            self.con.execute("UPDATE interface_requests SET body='changed'")
            with self.assertRaises(PermissionError):
                reviews.approve(self.target, review_id, version=value['version'], body='Changed', rt=self.rt)

    def test_each_identity_boundary_is_checked(self):
        for sql in ("UPDATE tasks SET generation='replacement'", "UPDATE interfaces SET disabled=1",
                    "UPDATE task_continuations SET owner='other'", "UPDATE task_continuations SET state='released'",
                    "UPDATE task_origins SET origin='{}'", "DELETE FROM task_origins"):
            with self.subTest(sql=sql):
                self.con.execute('SAVEPOINT change')
                self.con.execute(sql)
                with self.assertRaises(PermissionError):
                    self.check_route()
                self.con.execute('ROLLBACK TO change')
                self.con.execute('RELEASE change')


class RetainedAdmission(AppBase):
    def setUp(self):
        super().setUp()
        self.idle()
        store.update_task(self.con, self.id, branch='original-branch')
        self.expected = {k: store.get_task(self.con, self.id)[k] for k in store.ANSWER_TARGET_FIELDS}
        self.route = dict(account='fixture', workspace='workspace', channel='channel',
                          thread='1.2', project='project', repo='demo')
        self.params = retained_fixture(self)

    def test_failed_grant_is_atomic_and_legacy_path_stays_closed(self):
        with self.assertRaisesRegex(ValueError, 'existing native'):
            legacy.authorize(self.con, self.id, expected=self.expected, route=self.route, authorization='operator')
        for change in (dict(origin_digest='wrong'), dict(lease_id='wrong'), dict(owner='other'),
                       dict(expected=dict(self.expected, session_id='other')), dict(route=dict(self.route, repo='another'))):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                legacy.authorize_retained(self.con, self.id, **dict(self.params, **change))
        self.assertEqual(self.con.execute('SELECT count(*) FROM legacy_continuation_grants').fetchone()[0], 0)
        self.assertEqual(self.con.execute(
            "SELECT count(*) FROM messages WHERE kind='retained_route_authorized'").fetchone()[0], 0)

    def test_authorization_never_flushes_pending_or_uncertain_input(self):
        with patch.dict(os.environ, {'ORCHD_TASK_ID': self.id}), self.assertRaises(PermissionError):
            legacy.authorize_retained(self.con, self.id, **self.params)
        self.con.execute("INSERT INTO worker_deliveries VALUES(?,?,?,?,?,?,?,?,?)",
                         ('unsure', self.id, self.gen, 'thread', None, '[]', 'uncertain', None, 0))
        with self.assertRaisesRegex(ValueError, 'unfinished delivery'):
            legacy.authorize_retained(self.con, self.id, **self.params)
        self.con.execute("DELETE FROM worker_deliveries WHERE id='unsure'")
        self.queue()
        with self.assertRaisesRegex(ValueError, 'unfinished delivery'):
            legacy.authorize_retained(self.con, self.id, **self.params)
        self.assertEqual(store.pending_answer_count(self.con, self.id), 1)


class FailedActivationReissue(AppBase):
    def setUp(self):
        super().setUp()
        clean = patch.dict(os.environ, {k: '' for k in ('ORCHD_TASK_ID', 'ORCHD_WORKTREE', 'ORCHD_ORCH_ID')})
        clean.start()
        self.addCleanup(clean.stop)
        self.target_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.target_tmp.cleanup)
        self.target = store.connect(Path(self.target_tmp.name) / 'web.db')
        self.addCleanup(self.target.close)
        self.reviewer = dict(id='web-reviewer', session_id='reviewer-session', job_id='reviewer-job')
        store.register_orch(self.target, kind='claude', socket='/fixture/web.sock', **self.reviewer)
        store.update_task(self.con, self.id, branch='original-branch')
        self.idle()
        task = store.get_task(self.con, self.id)
        self.expected = {k: task[k] for k in store.ANSWER_TARGET_FIELDS}
        self.route = dict(account='fixture', workspace='workspace', channel='web-channel', thread='1.2', project='web', repo=task['repo'])
        legacy.authorize(self.con, self.id, expected=self.expected, authorization='original-operator', route=self.route)
        self.grant = reviews.install(self.con, self.target, task_id=self.id, expected=self.expected,
                                     route=self.route, authorization='failed-activation', reviewer=self.reviewer)

    def reissue(self, **changes):
        fields = dict(task_id=self.id, previous_grant_id=self.grant['grant_id'], authorization='fresh-activation',
                      reason='Receiver failed before any input or review', reviewer=self.reviewer)
        fields.update(changes)
        return reviews.reissue_failed_activation(self.con, self.target, **fields)

    def test_unused_revoked_activation_gets_new_authority_and_exact_replay(self):
        protected = {table: [dict(r) for r in self.con.execute('SELECT * FROM ' + table)]
                     for table in ('tasks', 'task_continuations', 'task_origins', 'legacy_continuation_grants')}
        reviews.revoke(self.target, self.grant['grant_id'], reason='Activation rolled back')
        source = self.con
        class CrashBeforeSourceCommit:
            def execute(self, sql, *args):
                if sql.startswith('UPDATE delegated_review_targets SET grant_id='):
                    raise RuntimeError('crash after destination authority commit')
                return source.execute(sql, *args)
        with self.assertRaisesRegex(RuntimeError, 'destination authority commit'):
            reviews.reissue_failed_activation(CrashBeforeSourceCommit(), self.target,
                task_id=self.id, previous_grant_id=self.grant['grant_id'], authorization='fresh-activation',
                reason='Receiver failed before any input or review', reviewer=self.reviewer)
        self.assertEqual(self.con.execute('SELECT grant_id FROM delegated_review_targets').fetchone()[0], self.grant['grant_id'])
        replacement = self.reissue()
        self.assertNotEqual(replacement['grant_id'], self.grant['grant_id'])
        self.assertEqual(replacement['supersedes'], self.grant['grant_id'])
        self.assertEqual(self.reissue(), replacement)
        self.assertEqual(self.target.execute('SELECT enabled FROM delegated_review_grants WHERE grant_id=?', (self.grant['grant_id'],)).fetchone()[0], 0)
        self.assertEqual(self.con.execute('SELECT grant_id FROM delegated_review_targets').fetchone()[0], replacement['grant_id'])
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_grants').fetchone()[0], 2)
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_reissues').fetchone()[0], 1)
        self.assertEqual(protected, {table: [dict(r) for r in self.con.execute('SELECT * FROM ' + table)] for table in protected})
        with self.assertRaises(PermissionError):
            self.reissue(authorization='third-authority')
        reviews.revoke(self.target, replacement['grant_id'], reason='Do not reactivate replacement')
        with self.assertRaises(PermissionError):
            self.reissue()

    def test_active_or_ever_used_review_grant_cannot_be_reissued(self):
        with self.assertRaises(PermissionError):
            self.reissue()
        self.target.execute('INSERT INTO delegated_review_requests VALUES(?,?,?,?,?,?,?,NULL,NULL,?)',
                            ('existing-review', self.grant['grant_id'], 'existing-input', '{}', 'digest', 'pending', 'uuid', 0))
        reviews.revoke(self.target, self.grant['grant_id'], reason='Used review stopped')
        with self.assertRaisesRegex(PermissionError, 'used review'):
            self.reissue()
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_grants').fetchone()[0], 1)

    def test_wrong_pointer_or_reviewer_context_refuses_without_new_grant(self):
        reviews.revoke(self.target, self.grant['grant_id'], reason='Activation rolled back')
        with self.assertRaises(PermissionError):
            self.reissue(reviewer=dict(self.reviewer, id='app-reviewer'))
        with self.assertRaises(PermissionError):
            self.reissue(reviewer=dict(self.reviewer, session_id='not-current'))
        self.con.execute("UPDATE delegated_review_targets SET grant_id='another-grant'")
        with self.assertRaises(PermissionError):
            self.reissue()
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_grants').fetchone()[0], 1)

    def test_fresh_operator_authority_and_no_accepted_input_are_required(self):
        reviews.revoke(self.target, self.grant['grant_id'], reason='Activation rolled back')
        with self.assertRaises(PermissionError):
            self.reissue(authorization='failed-activation')
        with patch.dict(os.environ, {'ORCHD_TASK_ID': self.id}), self.assertRaises(PermissionError):
            self.reissue()
        store.add_message(self.con, self.id, 'followup', 'Input was accepted after activation')
        with self.assertRaisesRegex(PermissionError, 'accepted input'):
            self.reissue()
        self.assertEqual(self.target.execute('SELECT count(*) FROM delegated_review_grants').fetchone()[0], 1)
