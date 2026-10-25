"""Schedule enum telemetry: allowlisted fields only, repo/* preferred."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from runsub_client.daemon import main as daemon_main
from runsub_client.executor import Control
from runsub_client.schedule_report import schedule_report
from runsub_client.state import State

P = '11111111-1111-4111-8111-111111111111'
TOKEN = '22222222-2222-4222-8222-222222222222.' + 'b' * 64


class ScheduleReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = State(self.root / 'state.sqlite', P)

    def tearDown(self):
        self.tmp.cleanup()

    def test_prefers_repo_strips_prefix_and_omits_secrets(self):
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('repo/nightly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute("INSERT INTO workflows VALUES('cloud/nightly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute(
                "INSERT INTO cron_schedules VALUES('repo/nightly','repo/nightly','0 3 * * *','UTC','once',1000.0,0,'forbid')"
            )
            db.execute(
                "INSERT INTO schedules VALUES('cloud/nightly','cloud/nightly',3600,2000.0,1)"
            )
            db.execute(
                "INSERT INTO jobs(id,workflow_id,definition,status,created_at) VALUES('j1','repo/nightly','{}','passed',1500.0)"
            )
        report = schedule_report(self.state, now=1600.0)
        self.assertEqual(list(report), ['schedules'])
        self.assertEqual(len(report['schedules']), 1)
        row = report['schedules'][0]
        self.assertEqual(set(row), {'id', 'enabled', 'lastTickAt', 'nextTickAt'})
        self.assertEqual(row['id'], 'nightly')
        self.assertFalse(row['enabled'])
        self.assertEqual(row['lastTickAt'], '1970-01-01T00:25:00.000Z')
        self.assertIsInstance(row['nextTickAt'], str)
        self.assertNotIn('expression', row)
        self.assertNotIn('timezone', row)
        self.assertNotIn('workflow_id', row)
        Control._validate_schedule_report(report)

    def test_interval_next_tick_and_cloud_only(self):
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('cloud/audit','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute("INSERT INTO schedules VALUES('cloud/audit','cloud/audit',3600,5000.0,1)")
        report = schedule_report(self.state, now=4000.0)
        row = report['schedules'][0]
        self.assertEqual(row['id'], 'audit')
        self.assertTrue(row['enabled'])
        self.assertIsNone(row['lastTickAt'])
        self.assertEqual(row['nextTickAt'], '1970-01-01T01:23:20.000Z')

    def test_interval_to_cron_transition_prefers_enabled_cron(self):
        """manifest_apply disables but keeps the old interval row; cron must win."""
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('repo/nightly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            # Retained after interval→cron type change (enabled=0, stale next_at).
            db.execute(
                "INSERT INTO schedules VALUES('repo/nightly','repo/nightly',3600,9999.0,0)"
            )
            db.execute(
                "INSERT INTO cron_schedules VALUES('repo/nightly','repo/nightly',"
                "'0 3 * * *','UTC','once',1000.0,1,'forbid')"
            )
        report = schedule_report(self.state, now=1600.0)
        self.assertEqual(len(report['schedules']), 1)
        row = report['schedules'][0]
        self.assertEqual(row['id'], 'nightly')
        self.assertTrue(row['enabled'])
        # Must not surface the disabled interval's stale next_at (9999).
        self.assertNotEqual(row['nextTickAt'], '1970-01-01T02:46:39.000Z')
        self.assertIsInstance(row['nextTickAt'], str)
        Control._validate_schedule_report(report)

    def test_cron_to_interval_transition_prefers_enabled_interval(self):
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('repo/weekly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute(
                "INSERT INTO cron_schedules VALUES('repo/weekly','repo/weekly',"
                "'0 3 * * *','UTC','once',1000.0,0,'forbid')"
            )
            db.execute(
                "INSERT INTO schedules VALUES('repo/weekly','repo/weekly',86400,9000.0,1)"
            )
        report = schedule_report(self.state, now=8000.0)
        row = report['schedules'][0]
        self.assertEqual(row['id'], 'weekly')
        self.assertTrue(row['enabled'])
        self.assertEqual(row['nextTickAt'], '1970-01-01T02:30:00.000Z')

    def test_validation_rejects_secrets_and_oversize(self):
        Control._validate_schedule_report({
            'schedules': [{'id': 'ok', 'enabled': False, 'lastTickAt': None, 'nextTickAt': None}],
        })
        with self.assertRaises(ValueError):
            Control._validate_schedule_report({
                'schedules': [{'id': 'ok', 'enabled': False, 'lastTickAt': None, 'nextTickAt': None, 'logs': 'SECRET'}],
            })
        with self.assertRaises(ValueError):
            Control._validate_schedule_report({
                'schedules': [
                    {'id': f's{i}', 'enabled': True, 'lastTickAt': None, 'nextTickAt': None}
                    for i in range(33)
                ],
            })
        with self.assertRaises(ValueError):
            Control('https://runsub.co.uk', TOKEN).post('schedules', {'schedules': [], 'path': '/etc'})

    def test_sync_posts_schedules_after_services(self):
        with self.state.db() as db:
            db.execute("INSERT INTO workflows VALUES('repo/weekly','{\"steps\":[{\"kind\":\"maintenance\"}]}',1)")
            db.execute("INSERT INTO schedules VALUES('repo/weekly','repo/weekly',86400,9000.0,0)")
            db.execute("INSERT INTO service_status VALUES('web','running','healthy')")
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
        self.assertLess(kinds.index('services'), kinds.index('schedules'))
        schedule_body = next(call.args[1] for call in control.post.call_args_list if call.args[0] == 'schedules')
        self.assertEqual(schedule_body['schedules'][0]['id'], 'weekly')
        self.assertFalse(schedule_body['schedules'][0]['enabled'])


if __name__ == '__main__':
    unittest.main()
