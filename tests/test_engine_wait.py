import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from runsub_client import daemon
from runsub_client.state import State

P = '11111111-1111-4111-8111-111111111111'
DOWN = SimpleNamespace(returncode=1, stderr='Cannot connect to the Docker daemon at tcp://engine:2375.\n')
UP = SimpleNamespace(returncode=0, stderr='')


def scripted(results):
    def fake_run(*args, **options):
        result = results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result
    return fake_run


class EngineWaitTests(unittest.TestCase):
    def test_waits_with_capped_backoff_instead_of_exiting(self):
        results = [DOWN] * 8 + [subprocess.TimeoutExpired('docker', 30), UP]
        sleeps = []
        with patch.object(daemon.subprocess, 'run', side_effect=scripted(results)), patch('builtins.print') as say:
            daemon.wait_for_engine(max_delay=60, remind_every=10**6, sleep=sleeps.append)
        self.assertEqual(sleeps, [1, 2, 4, 8, 16, 32, 60, 60, 60])
        self.assertEqual(say.call_count, 2)  # one "waiting" with the reason, one "reachable"
        self.assertIn('Cannot connect to the Docker daemon', say.call_args_list[0].args[0])

    def test_reminds_periodically_while_engine_stays_down(self):
        sleeps = []
        with patch.object(daemon.subprocess, 'run', side_effect=scripted([DOWN] * 12 + [UP])), patch('builtins.print') as say:
            daemon.wait_for_engine(max_delay=60, remind_every=120, sleep=sleeps.append)
        waiting = [call for call in say.call_args_list if call.args[0].startswith('Waiting')]
        self.assertGreater(len(waiting), 1)
        self.assertLess(len(waiting), 12)

    def test_returns_immediately_when_engine_is_up(self):
        sleeps = []
        with patch.object(daemon.subprocess, 'run', return_value=UP), patch('builtins.print') as say:
            daemon.wait_for_engine(sleep=sleeps.append)
        self.assertEqual(sleeps, [])
        say.assert_not_called()

    def test_missing_docker_binary_is_raised_not_retried(self):
        with patch.object(daemon.subprocess, 'run', side_effect=FileNotFoundError('docker')):
            with self.assertRaises(FileNotFoundError):
                daemon.wait_for_engine(sleep=lambda _: self.fail('must not retry'))

    def test_startup_listing_retries_through_an_engine_blip(self):
        failure = subprocess.CalledProcessError(1, 'docker')
        with patch.object(daemon.subprocess, 'check_output', side_effect=[failure, 'abc123def456\n']), \
                patch.object(daemon, 'wait_for_engine') as wait:
            self.assertEqual(daemon.engine_job_containers(P), ['abc123def456'])
        wait.assert_called_once()


class WorkerStartupTests(unittest.TestCase):
    def test_worker_waits_for_engine_before_touching_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            State(root / 'state.sqlite', P)
            config = root / 'client.json'
            config.write_text(json.dumps({'project_id': P, 'state_db': str(root / 'state.sqlite')}))
            order = []

            class Stop(Exception):
                pass

            def listing(project_id):
                order.append('list')
                return []

            def work(*args):
                raise Stop

            with patch.object(daemon, 'wait_for_engine', side_effect=lambda: order.append('wait')), \
                    patch.object(daemon, 'engine_job_containers', side_effect=listing), \
                    patch.object(daemon, 'reconcile_yaml'), patch.object(daemon, 'work_once', side_effect=work):
                with self.assertRaises(Stop):
                    daemon.main(['--config', str(config), 'worker'])
            self.assertEqual(order, ['wait', 'list'])


if __name__ == '__main__':
    unittest.main()
