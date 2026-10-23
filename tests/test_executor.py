import hashlib
import hmac
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from runsub_client.executor import (
    Control, DIGEST, docker_command, safe_metrics, telemetry, validate_job,
)

P = '11111111-1111-4111-8111-111111111111'
TOKEN = '22222222-2222-4222-8222-222222222222.' + 'b' * 64
IMAGE = 'sha256:' + 'a' * 64
JOB = {
    'taskId': '33333333-3333-4333-8333-333333333333',
    'projectId': P,
    'kind': 'content',
    'operation': 'content_brief',
    'topic': 'Gardening',
    'leaseToken': 'c' * 64,
}


class ExecutorTests(unittest.TestCase):
    def test_control_rejects_bad_endpoints_and_tokens(self):
        for url in [
            'http://runsub.co.uk',
            'https://evil.example',
            'https://runsub.co.uk:443',
            'https://user@runsub.co.uk',
            'https://runsub.co.uk/path',
            'https://runsub.co.uk?q=1',
        ]:
            with self.assertRaises(ValueError):
                Control(url, TOKEN)
        with self.assertRaises(ValueError):
            Control('https://runsub.co.uk', 'not-a-token')
        with self.assertRaises(ValueError):
            Control('https://runsub.co.uk', TOKEN).post('delete', {})

    def test_signed_plan_hmac_and_environment_binding(self):
        control = Control('https://runsub.co.uk', TOKEN)
        payload = json.dumps({
            'environmentId': TOKEN.split('.')[0],
            'revision': 1,
            'projectId': P,
            'plan': {'workflows': [], 'schedules': []},
        })
        key = hashlib.sha256(TOKEN.encode()).digest()
        signature = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
        response = MagicMock()
        response.read.return_value = json.dumps({'payload': payload, 'signature': signature}).encode()
        response.__enter__ = lambda self: response
        response.__exit__ = lambda *args: False
        with patch.object(control.opener, 'open', return_value=response):
            verified = control.post('plan', {})
        self.assertEqual(verified['revision'], 1)

        bad = MagicMock()
        bad.read.return_value = json.dumps({'payload': payload, 'signature': '0' * 64}).encode()
        bad.__enter__ = lambda self: bad
        bad.__exit__ = lambda *args: False
        with patch.object(control.opener, 'open', return_value=bad):
            with self.assertRaisesRegex(ValueError, 'signature'):
                control.post('plan', {})

        foreign = json.dumps({**json.loads(payload), 'environmentId': P})
        foreign_sig = hmac.new(key, foreign.encode(), hashlib.sha256).hexdigest()
        foreign_resp = MagicMock()
        foreign_resp.read.return_value = json.dumps({'payload': foreign, 'signature': foreign_sig}).encode()
        foreign_resp.__enter__ = lambda self: foreign_resp
        foreign_resp.__exit__ = lambda *args: False
        with patch.object(control.opener, 'open', return_value=foreign_resp):
            with self.assertRaisesRegex(ValueError, 'environment'):
                control.post('plan', {})

        unsigned = MagicMock()
        unsigned.read.return_value = json.dumps({'payload': None, 'signature': None}).encode()
        unsigned.__enter__ = lambda self: unsigned
        unsigned.__exit__ = lambda *args: False
        with patch.object(control.opener, 'open', return_value=unsigned):
            with self.assertRaisesRegex(ValueError, 'Unsigned'):
                control.post('plan', {})

    def test_safe_metrics_and_telemetry_filters(self):
        cleaned = safe_metrics({'checks': 2, 'findings': 1, 'secret': 'no', 'durationMs': -1, 'cpuMs': 3.5})
        self.assertEqual(cleaned, {'checks': 2, 'findings': 1})
        ok = telemetry(JOB, 'passed', {'checks': 1})
        self.assertEqual(ok['metrics']['checks'], 1)
        with self.assertRaises(ValueError):
            telemetry({**JOB, 'leaseToken': 'short'}, 'passed', {})
        with self.assertRaises(ValueError):
            telemetry(JOB, 'weird', {})
        with self.assertRaises(ValueError):
            telemetry(JOB, 'failed', {}, 'not_an_error')

    def test_validate_job_and_docker_command_allowlists(self):
        validate_job(JOB)
        for bad in [
            {**JOB, 'kind': 'shell'},
            {**JOB, 'kind': 'maintenance', 'topic': 'x', 'operation': 'repository_audit'},
            {**JOB, 'topic': 'x' * 2001},
            {**JOB, 'extra': True},
            {**JOB, 'taskId': 'not-uuid'},
        ]:
            with self.assertRaises(ValueError):
                validate_job(bad)

        config = {'project_id': P, 'image': IMAGE, 'environment_type': 'client',
                  'project_repositories': {P: str(Path(__file__).resolve().parent)}}
        maintenance = {
            'taskId': JOB['taskId'], 'projectId': P, 'kind': 'maintenance',
            'operation': 'repository_audit', 'leaseToken': JOB['leaseToken'],
        }
        argv = docker_command(config, maintenance, 'name')
        self.assertIn('--network', argv)
        self.assertEqual(argv[argv.index('--network') + 1], 'none')
        self.assertTrue(DIGEST.fullmatch(config['image']))

        with self.assertRaises(ValueError):
            docker_command({**config, 'project_id': '44444444-4444-4444-8444-444444444444'}, JOB, 'n')
        with self.assertRaises(ValueError):
            docker_command({**config, 'environment_type': 'hosted_content'}, maintenance, 'n')
        with self.assertRaises(ValueError):
            docker_command({**config, 'image': 'python:latest'}, JOB, 'n')
        with self.assertRaises(ValueError):
            docker_command({**config, 'project_repositories': {}}, maintenance, 'n')


if __name__ == '__main__':
    unittest.main()
