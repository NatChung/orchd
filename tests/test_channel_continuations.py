"""Native channel origins must retain the exact author without interface shims."""
import os
from pathlib import Path
from unittest.mock import patch

from tests.channel_helpers import ChannelCase, NOW
from tests.test_orchd import FakeRuntime
from orchd import core, store, task_origins, task_continuations


class ChannelContinuationTests(ChannelCase):
    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name).resolve()
        self.env = patch.dict(os.environ, {
            'ORCHD_CONFIG_FILE': str(root / 'config.toml'),
            'ORCHD_HOME': str(root / 'state'),
            'ORCHD_CONFIG_DIR': str(root / 'config'),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        clock = patch('orchd.task_origins.time.time', return_value=NOW.timestamp())
        clock.start()
        self.addCleanup(clock.stop)
        (root / 'config.toml').write_text('[continuation]\nrepositories=["demo"]\n')
        self.adapter = self.source()
        self.receipt = self.svc.receive('s', self.event(), caller=self.adapter)
        self.rt = FakeRuntime()
        self.rt.send_uds = lambda *args, **kwargs: None

    def dispatch(self, **changes):
        options = dict(orch_thread='orch', repo='demo', title='Scoped work',
                       instructions='Synthetic request', done_when='Evidence', model='sonnet',
                       model_reason='fixture', task_type='code', backend='exec',
                       origin_message_id=self.receipt['message_id'], dispatch_key='author')
        options.update(changes)
        return core.dispatch(self.svc.con, self.rt, **options)

    def test_channel_dispatch_replay_retains_origin_and_author(self):
        task = self.dispatch()
        origin = task_origins.for_task(self.svc.con, task['id'])
        self.assertEqual(origin['source'], 'channel_message')
        self.assertEqual(origin['message_id'], self.receipt['message_id'])
        self.assertEqual(origin['receipt_id'], self.receipt['receipt_id'])
        self.assertEqual(task_continuations.get(self.svc.con, task['id'])['state'], 'held')
        self.assertEqual(task['id'], self.dispatch()['id'])
        with self.assertRaisesRegex(ValueError, 'conflict'):
            self.dispatch(instructions='Different request')
        with self.assertRaisesRegex(ValueError, 'together|exclusive|one origin'):
            self.dispatch(origin_request_id=1)
        self.assertEqual(self.svc.con.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)

    def test_foreign_deleted_disabled_and_acked_origins_cannot_launch(self):
        con = self.svc.con
        store.register_orch(con, 'other', 'claude')
        with self.assertRaisesRegex(ValueError, 'owned'):
            self.dispatch(orch_thread='other')
        for table, field, value, restore in [
            ('channel_sources', 'enabled', 0, 1),
            ('channel_messages', 'deleted_at', '2026-01-03T00:00:00+00:00', None),
            ('intake_events', 'state', 'acked', 'received'),
            ('channel_messages', 'received_at', '2025-01-01T00:00:00+00:00', NOW.isoformat()),
        ]:
            with self.subTest(table=table):
                con.execute(f'UPDATE {table} SET {field}=?', (value,))
                with self.assertRaises(ValueError):
                    self.dispatch()
                con.execute(f'UPDATE {table} SET {field}=?', (restore,))
        self.assertEqual(con.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)
