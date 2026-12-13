"""Fingerprint skip for unchanged sync telemetry POSTs."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from runsub_client.daemon import main as daemon_main
from runsub_client.manifest_apply import mark_absent
from runsub_client.state import State
from runsub_client.sync_telemetry import (
    SYNC_INTERVAL_SECONDS,
    SyncTelemetry,
    payload_fingerprint,
)

P = '11111111-1111-4111-8111-111111111111'
TOKEN = '22222222-2222-4222-8222-222222222222.' + 'b' * 64


class SyncTelemetryUnitTests(unittest.TestCase):
    def test_fingerprint_is_order_independent(self):
        a = payload_fingerprint({'services': [{'name': 'a', 'status': 'running', 'health': 'healthy'}]})
        b = payload_fingerprint({'services': [{'health': 'healthy', 'name': 'a', 'status': 'running'}]})
        self.assertEqual(a, b)

    def test_posts_once_then_skips_until_change(self):
        control = Mock()
        cache = SyncTelemetry()
        body = {'status': 'idle', 'statusAt': None}
        self.assertTrue(cache.post(control, 'deploy', body))
        # Same content, new dict - fingerprint match skips the network.
        self.assertFalse(cache.post(control, 'deploy', dict(body)))
        self.assertEqual(control.post.call_count, 1)
        changed = {'status': 'busy', 'statusAt': '1970-01-01T00:00:01.000Z'}
        self.assertTrue(cache.post(control, 'deploy', changed))
        self.assertEqual(control.post.call_count, 2)
        self.assertEqual(control.post.call_args_list[-1].args, ('deploy', changed))

    def test_failed_post_does_not_cache(self):
        control = Mock()
        control.post.side_effect = [OSError('offline'), None]
        cache = SyncTelemetry()
        body = {'services': [{'name': 'web', 'status': 'running', 'health': 'healthy'}]}
        with self.assertRaises(OSError):
            cache.post(control, 'services', body)
        self.assertTrue(cache.post(control, 'services', body))
        self.assertEqual(control.post.call_count, 2)

    def test_rejects_non_telemetry_action(self):
        with self.assertRaises(ValueError):
            SyncTelemetry().post(Mock(), 'plan', {})

    def test_interval_stays_tight_for_claim_plan(self):
        self.assertEqual(SYNC_INTERVAL_SECONDS, 15)


class SyncTelemetryLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = State(self.root / 'state.sqlite', P)
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('repo/weekly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute("INSERT INTO schedules VALUES('repo/weekly','repo/weekly',86400,9000.0,0)")
            db.execute("INSERT INTO service_status VALUES('web','running','healthy')")
            db.execute(
                "INSERT INTO deploy_state(id,status,updated_at,detail) VALUES(1,'idle',1000.0,'')"
            )
        mark_absent(self.state, source_hash='a' * 64)
        token = self.root / 'token'
        token.write_text(TOKEN, encoding='utf-8')
        self.config = self.root / 'client.json'
        self.config.write_text(json.dumps({
            'project_id': P, 'state_db': str(self.root / 'state.sqlite'),
            'control_url': 'https://runsub.co.uk', 'token_file': str(token),
        }), encoding='utf-8')

    def tearDown(self):
        self.tmp.cleanup()

    def test_second_tick_skips_unchanged_telemetry(self):
        control = Mock()

        def post(kind, body):
            if kind == 'plan':
                return {'revision': 1, 'projectId': P, 'plan': {'workflows': [], 'schedules': []}}
            return {}

        control.post.side_effect = post
        sleeps = []

        class Stop(Exception):
            pass

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise Stop

        with patch('runsub_client.daemon.Control', return_value=control), \
                patch('runsub_client.daemon.time.sleep', side_effect=sleep), \
                patch('runsub_client.daemon.sync_once'):
            with self.assertRaises(Stop):
                daemon_main(['--config', str(self.config), 'sync'])

        self.assertEqual(sleeps, [SYNC_INTERVAL_SECONDS, SYNC_INTERVAL_SECONDS])
        kinds = [call.args[0] for call in control.post.call_args_list]
        # First tick posts all telemetry; second tick only plan (claim patched out).
        self.assertEqual(kinds.count('plan'), 2)
        for action in ('services', 'schedules', 'deploy', 'manifest'):
            self.assertEqual(kinds.count(action), 1, action)

    def test_changed_service_status_reposts(self):
        control = Mock()
        state_path = self.root / 'state.sqlite'

        def post(kind, body):
            if kind == 'plan':
                return {'revision': 1, 'projectId': P, 'plan': {'workflows': [], 'schedules': []}}
            return {}

        control.post.side_effect = post
        sleeps = []

        class Stop(Exception):
            pass

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 1:
                with State(state_path, P).db() as db:
                    db.execute("UPDATE service_status SET status='exited' WHERE name='web'")
            if len(sleeps) >= 2:
                raise Stop

        with patch('runsub_client.daemon.Control', return_value=control), \
                patch('runsub_client.daemon.time.sleep', side_effect=sleep), \
                patch('runsub_client.daemon.sync_once'):
            with self.assertRaises(Stop):
                daemon_main(['--config', str(self.config), 'sync'])

        kinds = [call.args[0] for call in control.post.call_args_list]
        self.assertEqual(kinds.count('services'), 2)
        service_bodies = [call.args[1] for call in control.post.call_args_list if call.args[0] == 'services']
        self.assertEqual(service_bodies[0]['services'][0]['status'], 'running')
        self.assertEqual(service_bodies[1]['services'][0]['status'], 'exited')
        # Unchanged siblings stay skipped on the second tick.
        self.assertEqual(kinds.count('deploy'), 1)
        self.assertEqual(kinds.count('schedules'), 1)
        self.assertEqual(kinds.count('manifest'), 1)


if __name__ == '__main__':
    unittest.main()
