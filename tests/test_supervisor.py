import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from runsub_client.state import State
from runsub_client.supervisor import Supervisor

P = '11111111-1111-4111-8111-111111111111'
IMAGE = 'registry.example/worker@sha256:' + 'a' * 64


def service(**patch):
    return {
        'name': 'worker',
        'profile': 'agent',
        'image': IMAGE,
        'network': 'internal',
        'owned': True,
        **patch,
    }


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = State(self.root / 'state.sqlite', P)
        self.config = {'project_id': P, 'project_root': str(self.root), 'services': [service()]}

    def test_project_mismatch_and_forbidden_credentials(self):
        with self.assertRaises(ValueError):
            Supervisor({**self.config, 'project_id': '44444444-4444-4444-8444-444444444444'}, self.state, run=Mock())
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b''))
        s = Supervisor(self.config, self.state, run=run, process_env={})
        with self.assertRaisesRegex(ValueError, 'credentials'):
            s.command(service(env={'RUNSUB_RUNNER_TOKEN': 'leak'}))

    def test_image_ready_without_pull_and_health_ready(self):
        clock = {'now': 0}
        calls = []

        def run(argv, env=None):
            calls.append(argv)
            if argv[:3] == ['docker', 'image', 'inspect']:
                return SimpleNamespace(returncode=1, stdout=b'')
            if argv[:2] == ['docker', 'pull']:
                return SimpleNamespace(returncode=0, stdout=b'')
            return SimpleNamespace(returncode=0, stdout=b'')

        s = Supervisor(self.config, self.state, run=run, process_env={}, clock=lambda: clock['now'])
        self.assertFalse(s.image_ready(IMAGE))
        s.config = {**self.config, 'allow_image_pull': True}
        self.assertTrue(s.image_ready(IMAGE))
        self.assertTrue(any(argv[:2] == ['docker', 'pull'] for argv in calls))

        observe_states = iter([
            {},
            {'worker': {'status': 'running', 'health': 'starting', 'fingerprint': 'x'}},
            {'worker': {'status': 'running', 'health': 'healthy', 'fingerprint': 'x'}},
        ])
        s.observe = lambda: next(observe_states, {'worker': {'status': 'running', 'health': 'healthy', 'fingerprint': 'x'}})

        def fake_sleep(seconds):
            clock['now'] += seconds

        with patch('runsub_client.supervisor.time.sleep', fake_sleep):
            self.assertTrue(s.health_ready('worker', timeout=5))

        clock['now'] = 0
        s.observe = lambda: {'worker': {'status': 'exited', 'health': 'none', 'fingerprint': 'x'}}
        with patch('runsub_client.supervisor.time.sleep', fake_sleep):
            self.assertFalse(s.health_ready('worker', timeout=2))

    def test_observe_rejects_foreign_container_names(self):
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b'foreign-name\n'))
        s = Supervisor(self.config, self.state, run=run, process_env={})
        with self.assertRaisesRegex(ValueError, 'Mismatched'):
            s.observe()

    def test_reconcile_backoff_on_start_failure(self):
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b''))
        clock = {'now': 100}
        s = Supervisor(self.config, self.state, run=run, process_env={}, clock=lambda: clock['now'])
        s.network_and_volumes = Mock()
        s.observe = Mock(return_value={})
        s.command = Mock(return_value=([], {}, 'fp'))
        s.start = Mock(return_value=False)
        outcomes = s.reconcile()
        self.assertEqual(outcomes[0][0], 'create')
        self.assertFalse(outcomes[0][2])
        self.assertIn('worker', s.retry_at)
        s.start.reset_mock()
        s.reconcile()
        s.start.assert_not_called()

    def test_status_and_unknown_service(self):
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b''))
        s = Supervisor(self.config, self.state, run=run, process_env={})
        s.observe = Mock(return_value={})
        status = s.status()
        self.assertEqual(status['worker']['status'], 'missing')
        self.assertTrue(status['worker']['enabled'])
        with self.assertRaises(ValueError):
            s.stop('missing')


if __name__ == '__main__':
    unittest.main()
