"""Deploy status enum telemetry: allowlisted fields only, no detail/paths."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from runsub_client.daemon import main as daemon_main
from runsub_client.deploy_report import deploy_report
from runsub_client.executor import Control
from runsub_client.state import State

P = '11111111-1111-4111-8111-111111111111'
TOKEN = '22222222-2222-4222-8222-222222222222.' + 'b' * 64


class DeployReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = State(self.root / 'state.sqlite', P)

    def tearDown(self):
        self.tmp.cleanup()

    def test_none_when_no_row(self):
        self.assertIsNone(deploy_report(self.state))

    def test_enum_and_iso_omits_detail(self):
        with self.state.db() as db:
            db.execute(
                "INSERT INTO deploy_state(id,status,updated_at,detail) VALUES(1,'busy',1600.5,'/secret/path failed')"
            )
        report = deploy_report(self.state)
        self.assertEqual(set(report), {'status', 'statusAt'})
        self.assertEqual(report['status'], 'busy')
        self.assertEqual(report['statusAt'], '1970-01-01T00:26:40.500Z')
        self.assertNotIn('detail', report)

    def test_validation_rejects_detail_and_unknown(self):
        Control._validate_deploy_report({'status': 'idle', 'statusAt': None})
        Control._validate_deploy_report({'status': 'failed', 'statusAt': '2026-10-25T18:00:00.000Z'})
        with self.assertRaises(ValueError):
            Control._validate_deploy_report({'status': 'idle', 'statusAt': None, 'detail': 'x'})
        with self.assertRaises(ValueError):
            Control._validate_deploy_report({'status': 'unknown', 'statusAt': None})
        with self.assertRaises(ValueError):
            Control._validate_deploy_report({'status': 'idle'})
        with self.assertRaises(ValueError):
            Control('https://runsub.co.uk', TOKEN).post('deploy', {'status': 'idle', 'statusAt': None, 'path': '/etc'})

    def test_sync_posts_deploy_after_schedules(self):
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('repo/weekly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute("INSERT INTO schedules VALUES('repo/weekly','repo/weekly',86400,9000.0,0)")
            db.execute("INSERT INTO service_status VALUES('web','running','healthy')")
            db.execute(
                "INSERT INTO deploy_state(id,status,updated_at,detail) VALUES(1,'failed',2000.0,'/keep/local')"
            )
        token = self.root / 'token'
        token.write_text(TOKEN, encoding='utf-8')
        config = self.root / 'client.json'
        config.write_text(json.dumps({
            'project_id': P, 'state_db': str(self.root / 'state.sqlite'),
            'control_url': 'https://runsub.co.uk', 'token_file': str(token),
        }), encoding='utf-8')
        control = Mock()

        def post(kind, body):
            if kind == 'plan':
                return {'revision': 1, 'projectId': P, 'plan': {'workflows': [], 'schedules': []}}
            return {}

        control.post.side_effect = post

        class Stop(Exception):
            pass

        with patch('runsub_client.daemon.Control', return_value=control), \
                patch('runsub_client.daemon.time.sleep', side_effect=Stop), \
                patch('runsub_client.daemon.sync_once'):
            with self.assertRaises(Stop):
                daemon_main(['--config', str(config), 'sync'])
        kinds = [call.args[0] for call in control.post.call_args_list]
        self.assertIn('services', kinds)
        self.assertIn('schedules', kinds)
        self.assertIn('deploy', kinds)
        self.assertLess(kinds.index('schedules'), kinds.index('deploy'))
        deploy_body = next(call.args[1] for call in control.post.call_args_list if call.args[0] == 'deploy')
        self.assertEqual(deploy_body['status'], 'failed')
        self.assertEqual(set(deploy_body), {'status', 'statusAt'})
        self.assertNotIn('detail', deploy_body)


if __name__ == '__main__':
    unittest.main()
