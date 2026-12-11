import fcntl
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from runsub_client import job_guardian, profiles
from runsub_client.daemon import work_once, main
from runsub_client.executor import Control, validate_job
from runsub_client.local_jobs import _execute_local_job, job_report
from runsub_client.state import State
from runsub_client.supervisor import Supervisor

FAKE_DOCKER = r"""
import base64, json, socket, sys
from pathlib import Path
request = {'args': sys.argv[1:], 'input': base64.b64encode(
    sys.stdin.buffer.read() if sys.argv[1] == 'cp' else b'').decode()}
with socket.socket(socket.AF_UNIX) as connection:
    connection.connect(str(Path(__file__).parent / 'engine.sock'))
    connection.sendall(json.dumps(request).encode() + b'\n')
    response = json.loads(connection.makefile('rb').readline())
sys.stdout.buffer.write(base64.b64decode(response['output']))
raise SystemExit(response['code'])
"""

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
        return _execute_local_job(self.config, self.state, self.job, job_id, run=self.docker)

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

    def wait_for(self, predicate):
        deadline = time.monotonic() + 10
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail('Timed out waiting for local job process')
            time.sleep(0.02)

    def test_fifo_lock_is_refused_without_waiting_for_writer(self):
        self.lock.unlink()
        os.mkfifo(self.lock)
        code = ("import json,sys; from runsub_client.local_jobs import _execute_local_job; "
                "from runsub_client.state import State; r=json.loads(sys.argv[1]); "
                "print(json.dumps(_execute_local_job(r['config'], "
                "State(r['state_path'], r['project_id']), r['job'], 'worker')))")
        payload = json.dumps({'config': self.config, 'state_path': self.state.path,
                              'project_id': P, 'job': dict(self.job)})
        completed = subprocess.run([sys.executable, '-c', code, payload],
                                   capture_output=True, timeout=5, check=True)
        self.assertEqual(json.loads(completed.stdout)['status'], 'refused')
        self.assertEqual(self.events()[-1]['event'], 'refused-configuration')
        self.assertFalse(stat.S_ISREG(self.lock.stat().st_mode))

    def guardian_execute(self, script=False, sleep=lambda _: None):
        original_open = os.open

        def opened(path, flags, mode=0o777):
            path = self.lock if path == '/runsub-job.lock' else self.root / 'guardian-workflow.lock'
            return original_open(path, flags, mode)

        request = {'args': ['docker', 'run'], 'name': 'example-job', 'workflow': 'weekly',
                   'script_lock': script, 'timeout': 60, 'environment': {'PROVIDER_KEY': 'private-value'}}
        with patch('runsub_client.job_guardian.os.open', side_effect=opened):
            return job_guardian.execute(request, run=self.docker, sleep=sleep)

    def test_guardian_holds_runner_and_workflow_locks_and_hands_off_script_lock(self):
        for script in [False, True]:
            def check_lock(args, **kwargs):
                self.assertEqual(kwargs['env']['DOCKER_HOST'], 'tcp://127.0.0.1:2375')
                self.assertEqual(kwargs['env']['PROVIDER_KEY'], 'private-value')
                self.assertNotIn('private-value', str(args))
                if args[1] in ['run', 'wait', 'rm']:
                    for path in [self.lock, self.root / 'guardian-workflow.lock']:
                        with path.open('r') as other:
                            if script and path == self.lock:
                                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            else:
                                with self.assertRaises(BlockingIOError):
                                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self.response(args, **kwargs)
            self.docker.side_effect = check_lock
            self.assertEqual(self.guardian_execute(script)['status'], 'passed')

    def test_guardian_contention_exit_mapping_and_ambiguous_timeout_cleanup(self):
        with self.lock.open('r') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.guardian_execute()['exitCode'], 10)
        self.docker.assert_not_called()
        for self.code, status in [(0, 'passed'), (10, 'skipped'), (11, 'retry'), (1, 'failed')]:
            self.assertEqual(self.guardian_execute()['status'], status)
        for failure in ['run', 'wait']:
            removals = 0

            def timeout(args, **kwargs):
                nonlocal removals
                if args[1] == failure:
                    raise subprocess.TimeoutExpired(args, 30)
                if args[1] == 'rm':
                    removals += 1
                    if removals == 1:
                        raise subprocess.TimeoutExpired(args, 30)
                return self.response(args, **kwargs)

            def excluded(_):
                for path in [self.lock, self.root / 'guardian-workflow.lock']:
                    with path.open('r') as other:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

            self.docker.side_effect = timeout
            self.assertEqual(self.guardian_execute(sleep=excluded)['status'], 'failed')
            self.assertEqual(removals, 2)

    def start_fake_engine(self):
        engine = self.root / 'engine.py'
        engine.write_text((Path(__file__).parent / 'helpers' / 'local_job_engine.py').read_text())
        docker = self.root / 'docker'
        docker.write_text('#!' + sys.executable + '\n' + textwrap.dedent(FAKE_DOCKER))
        docker.chmod(0o700)
        self.config['image'] = 'sha256:' + 'b' * 64
        server = subprocess.Popen([sys.executable, str(engine)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: server.communicate(timeout=5))
        self.addCleanup(server.kill)
        self.wait_for((self.root / 'engine.sock').exists)

    def test_engine_guardian_completes_normal_worker_result_and_audit(self):
        from runsub_client.local_jobs import execute_local_job
        self.start_fake_engine()
        (self.root / 'release').touch()
        (self.root / 'allow-removal').touch()
        with patch.dict(os.environ, {'PATH': str(self.root) + os.pathsep + os.environ['PATH']}):
            result = execute_local_job(self.config, self.state, self.job, 'worker')
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['exitCode'], 0)
        self.assertEqual([event['event'] for event in self.events()], ['started', 'finished'])
        self.assertFalse((self.root / 'running').exists())
        with self.state.db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM job_cleanup').fetchone())

    def test_worker_namespace_death_preserves_engine_locks_until_removal(self):
        # The fake engine is outside the worker process tree. Killing every
        # process in that tree models PID 1 exit, including its setsid executor.
        # Use real guardian processes and flocks, without accessing Docker.
        self.start_fake_engine()
        code = ("import json,sys; from runsub_client.local_jobs import execute_local_job; "
                "from runsub_client.state import State; r=json.loads(sys.argv[1]); "
                "print(json.dumps(execute_local_job(r['config'], "
                "State(r['state_path'], r['project_id']), r['job'], 'worker')))")
        payload = json.dumps({'config': self.config, 'state_path': self.state.path,
                              'project_id': P, 'job': dict(self.job)})
        worker = subprocess.Popen([sys.executable, '-c', code, payload],
                                  env={**os.environ, 'PATH': str(self.root) + os.pathsep + os.environ['PATH']},
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        contender = ("import fcntl,sys; f=open(sys.argv[1]); "
                     "fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)")
        workflow_lock = self.root / 'engine-locks' / hashlib.sha256(b'weekly').hexdigest()
        recovery = None
        guardian = None
        try:
            self.wait_for((self.root / 'ready').exists)
            guardian = int((self.root / 'guardian.pid').read_text())
            # Snapshot the namespace membership while the worker is alive.
            pairs = [tuple(map(int, line.split())) for line in subprocess.check_output(
                ['ps', '-eo', 'pid=,ppid='], text=True).splitlines()]
            members = {worker.pid}
            while True:
                children = {pid for pid, parent in pairs if parent in members}
                if children <= members:
                    break
                members |= children
            self.assertGreater(len(members), 1)  # Includes the detached executor.
            self.assertNotIn(guardian, members)
            for pid in members:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            worker.communicate(timeout=5)
            os.kill(guardian, 0)
            self.assertTrue((self.root / 'running').exists())
            os.kill(int((self.root / 'running').read_text()), 0)
            recovery = subprocess.Popen([sys.executable, '-c',
                'from runsub_client.local_jobs import recover_job_guardians; recover_job_guardians("' + P + '")'],
                env={**os.environ, 'PATH': str(self.root) + os.pathsep + os.environ['PATH']},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.wait_for((self.root / 'recovery-waiting').exists)
            for stage in ['running', 'removal-ambiguous']:
                if stage == 'removal-ambiguous':
                    (self.root / 'release').touch()
                    self.wait_for((self.root / 'removal-attempted').exists)
                for lock in [self.lock, workflow_lock]:
                    attempt = subprocess.run([sys.executable, '-c', contender, str(lock)],
                                             capture_output=True, timeout=5)
                    self.assertNotEqual(attempt.returncode, 0)
                    self.assertIn(b'BlockingIOError', attempt.stderr)
                self.assertIsNone(recovery.poll())
            (self.root / 'allow-removal').touch()
            self.wait_for(lambda: not (self.root / 'running').exists())
            for lock in [self.lock, workflow_lock]:
                self.wait_for(lambda: subprocess.run([sys.executable, '-c', contender, str(lock)],
                                                     capture_output=True, timeout=5).returncode == 0)
            _, errors = recovery.communicate(timeout=5)
            self.assertEqual(recovery.returncode, 0, errors)
            from runsub_client.local_jobs import recover_local_jobs
            recover_local_jobs(self.state)
            self.assertEqual(self.events()[-1]['event'], 'recovered')
            self.assertEqual(job_report(self.state)['jobs'][0]['status'], 'failed')
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=5)
            (self.root / 'release').touch()
            (self.root / 'allow-removal').touch()
            if recovery is not None:
                if recovery.poll() is None:
                    recovery.kill()
                recovery.communicate(timeout=5)
            if guardian is not None:
                try:
                    os.kill(guardian, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if (self.root / 'running').exists():
                try:
                    os.kill(int((self.root / 'running').read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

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
        real = _execute_local_job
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
        removals = 0
        def cleanup_failure(args, **kwargs):
            nonlocal removals
            if args[1] == 'rm':
                removals += 1
                if removals == 1:
                    raise subprocess.TimeoutExpired(args, 30)
            return self.response(args, **kwargs)
        self.docker.side_effect = cleanup_failure
        with patch('runsub_client.local_jobs.time.sleep'):
            self.assertEqual(self.execute()['status'], 'failed')
        self.assertEqual(removals, 2)
        self.assertEqual(self.events()[-1]['event'], 'finished')

    def test_usage_limit_persists_without_failure(self):
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (self.identity,))
        self.state.tick = lambda: None
        self.code = 11
        real = _execute_local_job
        with patch('runsub_client.local_jobs.execute_local_job', side_effect=lambda c, s, j, i: real(c, s, j, i, run=self.docker)):
            work_once(self.config, self.state)
        with self.state.db() as db:
            self.assertEqual(db.execute('SELECT status,step FROM jobs').fetchone()[0], 'queued')
        self.assertIsNone(self.state.result(self.identity))
        self.assertEqual(job_report(self.state)['jobs'][0]['status'], 'retry')
        self.assertIsNone(self.state.next_job())

    def test_failed_cleanup_retains_locks_against_external_contender(self):
        workflow_lock = self.state.path + '.job-' + hashlib.sha256(b'weekly').hexdigest() + '.lock'
        contender = ("import fcntl,sys; f=open(sys.argv[1]); "
                     "fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)")
        for failure in ['error', 'timeout']:
            with self.subTest(failure=failure):
                removals = 0
                def fail_remove(args, **kwargs):
                    nonlocal removals
                    if args[1] == 'wait':
                        raise subprocess.TimeoutExpired(args, 60)
                    if args[1] == 'rm':
                        removals += 1
                        if removals == 1:
                            if failure == 'timeout':
                                raise subprocess.TimeoutExpired(args, 30)
                            return subprocess.CompletedProcess(args, 1, b'')
                    if args[1] == 'ps':
                        return subprocess.CompletedProcess(args, 0, b'container-id')
                    return self.response(args, **kwargs)
                def check_exclusion(_):
                    for lock in [self.lock, workflow_lock]:
                        attempt = subprocess.run([sys.executable, '-c', contender, str(lock)],
                                                 capture_output=True)
                        self.assertNotEqual(attempt.returncode, 0)
                        self.assertIn(b'BlockingIOError', attempt.stderr)
                    with self.state.db() as db:
                        self.assertEqual(db.execute('SELECT count(*) FROM job_cleanup').fetchone()[0], 1)
                self.docker.side_effect = fail_remove
                with patch('runsub_client.local_jobs.time.sleep', side_effect=check_exclusion) as sleep:
                    self.assertEqual(self.execute()['status'], 'failed')
                sleep.assert_called_once_with(1)
                self.assertEqual(removals, 2)
                for lock in [self.lock, workflow_lock]:
                    self.assertEqual(subprocess.run([sys.executable, '-c', contender, str(lock)],
                                                   capture_output=True).returncode, 0)

    def test_lost_removal_response_confirms_absence_before_unlocking(self):
        def lost_response(args, **kwargs):
            return subprocess.CompletedProcess(args, 1 if args[1] == 'rm' else 0,
                                               b'0' if args[1] == 'wait' else b'')
        self.docker.side_effect = lost_response
        self.assertEqual(self.execute()['status'], 'passed')
        self.assertEqual(self.docker.call_args.args[0][1], 'ps')

    def test_installer_shaped_paths_use_controller_repository(self):
        secret = self.root / 'worker.env'
        secret.write_text('PROVIDER_KEY=private-value\n')
        secret.chmod(0o600)
        # Older installers retained the host root and lock but remapped other paths.
        self.host['project_root'] = '/srv/example-repository'
        self.service.update(lock_file='/srv/example-repository/worker.lock',
                            env_files=[str(secret)],
                            volumes=[{'type': 'bind', 'src': str(self.root), 'dst': '/workspace'}])
        self.config['project_repositories'] = {P: str(self.root)}
        self.write_config()
        self.assertEqual(self.execute()['status'], 'passed')
        argv = self.docker.call_args_list[0].args[0]
        self.assertIn('type=bind,src=' + str(self.root) + ',dst=/workspace', argv)
        self.assertEqual(self.docker.call_args_list[0].kwargs['env']['PROVIDER_KEY'], 'private-value')
        with patch('runsub_client.local_jobs.os.open', wraps=os.open) as opened:
            self.assertEqual(self.execute()['status'], 'passed')
        lock_call = next(call for call in opened.call_args_list if call.args[0] == self.lock)
        self.assertEqual(lock_call.args[1] & os.O_ACCMODE, os.O_RDONLY)

    def test_restart_audits_interrupted_local_job_before_cleanup_state_is_deleted(self):
        class Crash(BaseException):
            pass
        def crash_on_launch(args, **kwargs):
            raise Crash()
        with self.state.db() as db:
            db.execute('INSERT INTO job_origins VALUES(?,?)', (self.identity, 'weekly-schedule'))
        self.docker.side_effect = crash_on_launch
        with self.assertRaises(Crash):
            self.execute()
        self.assertEqual([event['event'] for event in self.events()], ['started'])
        reopened = State(self.state.path, P)
        config = {**self.config, 'project_id': P, 'state_db': reopened.path}
        client = self.root / 'client.json'
        client.write_text(json.dumps(config))
        def removed(args, **kwargs):
            self.assertEqual(args[1:3], ['rm', '--force'])
            with reopened.db() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM job_cleanup').fetchone()[0], 1)
            self.assertEqual(len(self.events()), 1)
        with patch('runsub_client.local_jobs.recover_job_guardians'), \
                patch('runsub_client.daemon.wait_for_engine'), \
                patch('runsub_client.daemon.engine_job_containers', return_value=['a' * 12]), \
                patch('runsub_client.daemon.subprocess.run', side_effect=subprocess.CalledProcessError(1, 'docker')):
            with self.assertRaises(subprocess.CalledProcessError):
                main(['--config', str(client), 'worker'])
        self.assertEqual(len(self.events()), 1)
        with reopened.db() as db:
            self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?', (self.identity,)).fetchone()[0], 'running')
            self.assertEqual(db.execute('SELECT count(*) FROM job_audit_pending').fetchone()[0], 1)
        from runsub_client.local_jobs import recover_local_jobs
        with patch('runsub_client.local_jobs.append_audit', side_effect=OSError('audit unavailable')):
            with self.assertRaises(OSError):
                recover_local_jobs(reopened)
        with reopened.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM job_cleanup').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM job_audit_pending').fetchone()[0], 1)
        with patch('runsub_client.local_jobs.recover_job_guardians'), \
                patch('runsub_client.daemon.wait_for_engine'), \
                patch('runsub_client.daemon.engine_job_containers', return_value=['a' * 12]), \
                patch('runsub_client.daemon.subprocess.run', side_effect=removed), \
                patch('runsub_client.daemon.reconcile_yaml'), \
                patch('runsub_client.daemon.work_once', side_effect=Crash):
            with self.assertRaises(Crash):
                main(['--config', str(client), 'worker'])
        record = self.events()[-1]
        self.assertEqual(record['event'], 'recovered')
        for key in ['job', 'workflow', 'run', 'schedule', 'start']:
            self.assertEqual(record[key], self.events()[0][key])
        self.assertEqual(record['status'], 'failed')
        self.assertEqual(record['exitCode'], 137)
        self.assertGreaterEqual(record['end'], record['start'])
        self.assertEqual(reopened.result(self.identity)['errorCode'], 'interrupted')
        self.assertEqual(job_report(reopened)['jobs'][0]['status'], 'failed')
        with reopened.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM job_cleanup').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM job_audit_pending').fetchone()[0], 0)
        recover_local_jobs(reopened)
        self.assertEqual(len(self.events()), 2)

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
                result = _execute_local_job(self.config, self.state, self.job, 'worker', run=second)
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
