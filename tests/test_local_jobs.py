import fcntl
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from runsub_client import profiles
from runsub_client.daemon import work_once
from runsub_client.executor import Control, validate_job
from runsub_client.local_jobs import execute_local_job, job_report
from runsub_client.state import State
from runsub_client.supervisor import Supervisor

P = '11111111-1111-4111-8111-111111111111'


class LocalJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lock = self.root / 'worker.lock'
        self.lock.touch()
        self.state = State(self.root / 'state.sqlite', P)
        self.service = {'name': 'worker', 'profile': 'job', 'image': 'registry.example/worker@sha256:' + 'a' * 64,
                        'network': 'internal', 'command': ['worker-once'], 'timeout': 60, 'lock_file': str(self.lock)}
        self.host = {'project_id': P, 'project_root': str(self.root), 'services': [self.service]}
        self.config_path = self.root / 'services.json'
        self.config = {'service_config': str(self.config_path)}
        self.state.configure('weekly', {'steps': [{'kind': 'job', 'job': 'worker'}]})
        self.identity = self.state.enqueue('weekly')
        self.job = self.state.next_job()
        self.docker = Mock(side_effect=self.response)
        self.code = 0
        self.write_config()

    def write_config(self):
        self.config_path.write_text(json.dumps(self.host))

    def response(self, args, **kwargs):
        if args[1] == 'wait':
            return subprocess.CompletedProcess(args, 0, str(self.code).encode())
        return subprocess.CompletedProcess(args, 0, b'')

    def execute(self, job_id='worker'):
        return execute_local_job(self.config, self.state, self.job, job_id, run=self.docker)

    def events(self):
        return [json.loads(line) for line in Path(self.state.path + '.jobs.jsonl').read_text().splitlines()]

    def test_approved_argv_caps_env_and_audit(self):
        secret = self.root / 'worker.env'
        secret.write_text('PROVIDER_KEY=private-value\n')
        secret.chmod(0o600)
        self.service.update(env_files=['worker.env'], cap_add=['CHOWN'], cpus=2, memory='1g', pids_limit=99,
                            volumes=[{'type': 'bind', 'src': str(self.root), 'dst': '/workspace'}])
        self.write_config()
        self.assertEqual(self.execute()['status'], 'passed')
        call = self.docker.call_args_list[0]
        argv = call.args[0]
        for item in ['--detach', '--cap-drop=ALL', '--cap-add=CHOWN', '--read-only', '1g', '99', self.service['image'], 'worker-once']:
            self.assertIn(item, argv)
        self.assertNotIn('private-value', str(argv))
        self.assertEqual(call.kwargs['env']['PROVIDER_KEY'], 'private-value')
        self.assertEqual([r['event'] for r in self.events()], ['started', 'finished'])
        self.assertEqual(self.events()[-1]['workflow'], 'weekly')
        self.assertEqual(Path(self.state.path + '.jobs.jsonl').stat().st_mode & 0o777, 0o600)
        report = job_report(self.state)
        Control._validate_job_report(report)
        self.assertEqual(set(report['jobs'][0]), {'status', 'durationMs', 'exitCode'})
        self.assertNotIn('private-value', json.dumps(report) + json.dumps(self.events()))

    def test_undeclared_missing_lock_socket_and_tokens_refused(self):
        self.assertEqual(self.execute('unknown')['status'], 'refused')
        self.assertEqual(self.events()[-1]['event'], 'refused-not-allowlisted')
        for change in [ {'lock_file': str(self.root / 'missing.lock')}, {'docker_socket': True},
                        {'volumes': [{'type': 'bind', 'src': '/var/run/docker.sock', 'dst': '/socket'}]},
                        {'env': {'RUNSUB_RUNNER_TOKEN': 'secret'}}, {'env': {'RUNSUB_ENVIRONMENT_TOKEN': 'secret'}} ]:
            original = dict(self.service)
            self.service.update(change)
            self.write_config()
            self.assertEqual(self.execute()['status'], 'refused')
            self.service.clear()
            self.service.update(original)
        self.docker.assert_not_called()
        self.assertEqual(len(self.events()), 6)

    def test_held_lock_does_not_start_container(self):
        with self.lock.open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.execute()['exitCode'], 10)
        self.docker.assert_not_called()
        self.assertEqual(self.events()[-1]['event'], 'skipped-lock')

    def test_exit_mapping_and_timeout_cleanup(self):
        for code, expected in [(0, 'passed'), (10, 'skipped'), (11, 'retry'), (1, 'failed')]:
            self.code = code
            self.assertEqual(self.execute()['status'], expected)
        def timeout(args, **kwargs):
            if args[1] == 'wait':
                self.assertEqual(kwargs['timeout'], 60)
                raise subprocess.TimeoutExpired(args, 60)
            return subprocess.CompletedProcess(args, 0, b'')
        self.docker.side_effect = timeout
        self.assertEqual(self.execute()['status'], 'timeout')
        self.assertEqual(self.docker.call_args.args[0][1:3], ['rm', '--force'])
        self.assertEqual(self.events()[-1]['exitCode'], 137)

    def test_local_steps_cannot_come_from_plan_remote_or_yaml(self):
        for step in [{'kind': 'job', 'job': 'worker'}, {'kind': 'job', 'job': 'worker', 'command': ['bad']}]:
            with self.assertRaises(ValueError):
                State.workflow({'steps': [step]})
            with self.assertRaises(ValueError):
                self.state.apply_plan({'revision': 1, 'plan': {'workflows': [{'id': 'bad', 'steps': [step]}], 'schedules': []}})
        with self.assertRaises(ValueError):
            self.state.configure('bad', {'steps': [{'kind': 'job', 'job': 'worker', 'command': ['bad']}]})
        with self.assertRaises(ValueError):
            validate_job({'kind': 'job', 'command': ['bad']})
        from runsub_client.project_config import load_project_config
        (self.root / 'runsub.yaml').write_text('version: 1\nservices:\n  - id: worker\n    command: bad\n')
        with self.assertRaises(ValueError):
            load_project_config(self.root)

    def test_jobs_never_supervised_or_deployed(self):
        supervisor = Supervisor(self.host, self.state, run=Mock())
        self.assertEqual(supervisor.owned_side_agents(), set())
        with self.assertRaises(ValueError):
            profiles.validate_service({**self.service, 'owned': True}, P, str(self.root))
        with self.assertRaises(ValueError):
            self.state.cron('weekly', 'weekly', '* * * * *', concurrency='allow')
        with self.assertRaises(ValueError):
            self.state.enqueue('weekly')

    def test_retry_is_delayed_and_expires_without_rerunning(self):
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (self.identity,))
        self.state.tick = lambda: None
        with patch('runsub_client.local_jobs.execute_local_job', return_value={'status': 'retry', 'durationMs': 1, 'exitCode': 11}):
            work_once(self.config, self.state)
        self.assertIsNone(self.state.next_job())
        with self.state.db() as db:
            db.execute('UPDATE job_retries SET ready_at=0,deadline=0')
        self.assertEqual(self.execute()['status'], 'skipped')
        self.docker.assert_not_called()
        self.assertEqual(self.events()[-1]['event'], 'skipped-window')

    def test_tehran_missed_skip_once_per_window(self):
        with self.state.db() as db:
            db.execute('DELETE FROM jobs')
        monday = datetime(2026, 12, 13, 23, 30, tzinfo=timezone.utc).timestamp()
        self.state.cron('weekly', 'weekly', '0 3 * * 1', 'Asia/Tehran', 'skip', now=monday - 120)
        self.state.tick(now=monday)
        self.state.tick(now=monday + 30)
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT schedule_id FROM job_origins').fetchone()[0], 'weekly')
            db.execute('DELETE FROM jobs')
        self.state.tick(now=monday + 7 * 86400 + 60)
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)

    def test_report_rejects_output_and_secrets(self):
        for row in [{'status': 'passed', 'durationMs': 1, 'exitCode': 0, 'log': 'secret'},
                    {'status': 'secret', 'durationMs': 1, 'exitCode': 0}]:
            with self.assertRaises(ValueError):
                Control._validate_job_report({'jobs': [row]})

    def test_worker_executes_local_job_without_remote_executor(self):
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (self.identity,))
        self.state.tick = lambda: None
        remote = Mock()
        real = execute_local_job
        with patch('runsub_client.local_jobs.execute_local_job', side_effect=lambda c, s, j, i: real(c, s, j, i, run=self.docker)):
            self.assertTrue(work_once(self.config, self.state, executor=remote))
        remote.assert_not_called()
        self.assertEqual(self.state.result(self.identity)['outcome'], 'passed')
        self.assertEqual(self.events()[-1]['event'], 'finished')

    def test_script_lock_handoff_and_runner_lock_retention(self):
        for mode in ['runner', 'script']:
            self.service['lock_mode'] = mode
            self.write_config()
            def check_lock(args, **kwargs):
                if args[1] == 'run':
                    with self.lock.open('r+') as other:
                        if mode == 'runner':
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        else:
                            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self.response(args, **kwargs)
            self.docker.side_effect = check_lock
            self.assertEqual(self.execute()['status'], 'passed')

    def test_private_env_and_cleanup_failure(self):
        secret = self.root / 'worker.env'
        secret.write_text('PROVIDER_KEY=private-value\n')
        secret.chmod(0o644)
        self.service['env_files'] = ['worker.env']
        self.write_config()
        self.assertEqual(self.execute()['status'], 'refused')
        self.docker.assert_not_called()
        secret.chmod(0o600)
        def cleanup_failure(args, **kwargs):
            if args[1] == 'rm':
                raise subprocess.TimeoutExpired(args, 30)
            return self.response(args, **kwargs)
        self.docker.side_effect = cleanup_failure
        self.assertEqual(self.execute()['status'], 'failed')
        self.assertEqual(self.events()[-1]['event'], 'finished')

    def test_usage_limit_persists_without_failure(self):
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (self.identity,))
        self.state.tick = lambda: None
        self.code = 11
        real = execute_local_job
        with patch('runsub_client.local_jobs.execute_local_job', side_effect=lambda c, s, j, i: real(c, s, j, i, run=self.docker)):
            work_once(self.config, self.state)
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT status,step FROM jobs').fetchone()[0], 'queued')
        self.assertIsNone(self.state.result(self.identity))
        self.assertEqual(job_report(self.state)['jobs'][0]['status'], 'retry')
        self.assertIsNone(self.state.next_job())

    def test_failed_cleanup_blocks_later_start(self):
        def fail_remove(args, **kwargs):
            return subprocess.CompletedProcess(args, 1 if args[1] == 'rm' else 0, b'0')
        self.docker.side_effect = fail_remove
        self.assertEqual(self.execute()['status'], 'failed')
        self.docker.reset_mock()
        self.assertEqual(self.execute()['status'], 'refused')
        self.docker.assert_not_called()

    def test_jobs_telemetry_is_sent_once_and_never_contains_audit(self):
        from runsub_client.sync_telemetry import SyncTelemetry
        self.execute()
        control = Mock()
        telemetry = SyncTelemetry()
        self.assertTrue(telemetry.post(control, 'jobs', job_report(self.state)))
        self.assertFalse(telemetry.post(control, 'jobs', job_report(self.state)))
        control.post.assert_called_once_with('jobs', {'jobs': [{'status': 'passed', 'durationMs': job_report(self.state)['jobs'][0]['durationMs'], 'exitCode': 0}]})

    def test_existing_overlap_policy_cannot_be_reconfigured_to_job(self):
        self.state.configure('other', {'steps': [{'kind': 'maintenance'}]})
        self.state.cron('other', 'other', '* * * * *', concurrency='allow')
        with self.assertRaises(ValueError):
            self.state.configure('other', {'steps': [{'kind': 'job', 'job': 'worker'}]})

    def test_job_profile_requires_timeout_and_rejects_restarts(self):
        for patch in [{'timeout': None}, {'timeout': 0}, {'timeout': 86401}, {'restart': 'always'}, {'ports': ['127.0.0.1:8080:80']}]:
            with self.assertRaises(ValueError):
                profiles.validate_service({**self.service, **patch}, P, str(self.root))

    def test_workflow_lock_excludes_script_mode_contenders(self):
        self.service['lock_mode'] = 'script'
        self.write_config()
        def contender(args, **kwargs):
            if args[1] == 'run':
                second = Mock()
                result = execute_local_job(self.config, self.state, self.job, 'worker', run=second)
                self.assertEqual(result['status'], 'skipped')
                self.assertEqual(result['exitCode'], 10)
                second.assert_not_called()
            return self.response(args, **kwargs)
        self.docker.side_effect = contender
        self.assertEqual(self.execute()['status'], 'passed')

    def test_interval_ticks_do_not_overlap_local_job(self):
        self.state.schedule('hourly', 'weekly', 3600, now=0)
        self.state.tick(now=7200)
        self.state.tick(now=10800)
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
