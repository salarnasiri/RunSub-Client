"""Local-only one-shot jobs. No remote input is accepted by this module."""
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import profiles
from .supervisor import CLIENT_ENV, CLI_ROUTING_ENV, FORBIDDEN_ENV


def job_report(state):
    """Construct bounded metadata only. Audit identities and output never leave the host."""
    with state.db() as db:
        rows = db.execute('SELECT status,duration,exit_code FROM local_job_results ORDER BY rowid DESC LIMIT 20').fetchall()
    return {'jobs': [{'status': row[0], 'durationMs': row[1], 'exitCode': row[2]} for row in rows]}


def append_audit(state, record):
    fd = os.open(state.path + '.jobs.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(json.dumps(record, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def recover_local_jobs(state):
    """Called only after startup has confirmed removal of interrupted containers."""
    with state.db() as db:
        pending = db.execute('SELECT container,record FROM job_audit_pending').fetchall()
    for row in pending:
        identity = json.loads(row['record'])
        end = time.time()
        result = {'status': 'failed', 'exitCode': 137,
                  'durationMs': min(86400000, max(0, int((end - identity['start']) * 1000)))}
        append_audit(state, {**identity, 'event': 'recovered', 'end': end, **result})
        with state.db() as db:
            db.execute('INSERT OR REPLACE INTO local_job_results VALUES(?,?,?,?)',
                       (identity['run'], result['status'], result['durationMs'], result['exitCode']))
            db.execute('DELETE FROM job_audit_pending WHERE container=?', (row['container'],))
    with state.db() as db:
        db.execute('DELETE FROM job_cleanup')


def execute_local_job(config, state, job, job_id):
    """Run the complete lock/container lifecycle independently of the worker.

    The child starts a new session so worker termination (including a signal to
    its process group) cannot release exclusion while detached work continues.
    Only the child owns the locks and it releases them after confirmed cleanup.
    """
    payload = json.dumps({'config': config, 'state_path': state.path,
                          'project_id': state.project_id, 'job': dict(job), 'job_id': job_id})
    with subprocess.Popen([sys.executable, '-m', 'runsub_client.local_jobs'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          start_new_session=True) as process:
        output, _ = process.communicate(payload.encode())
        if process.returncode:
            raise RuntimeError('Local job executor failed')
    return json.loads(output)


def _execute_local_job(config, state, job, job_id, run=subprocess.run, clock=time.monotonic):
    start = time.time()
    measured = clock()
    result = {'status': 'refused', 'durationMs': 0, 'exitCode': None}
    with state.db() as db:
        origin = db.execute('SELECT schedule_id FROM job_origins WHERE job_id=?', (job['id'],)).fetchone()
    identity = {'job': job_id, 'workflow': job['workflow_id'], 'run': job['id'],
                'start': start, 'schedule': origin[0] if origin else None}

    def audit(event):
        result['durationMs'] = min(86400000, max(0, int((clock() - measured) * 1000)))
        append_audit(state, {**identity, 'event': event, 'end': time.time(), **result})

    locks = []
    name = 'runsub-' + state.project_id + '-local-job-' + job['id']
    created = False
    environment = {key: value for key, value in os.environ.items() if key in CLIENT_ENV}

    def docker(argv, timeout=30):
        return run(argv, env=environment, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   timeout=timeout, check=False)

    try:
        with state.db() as db:
            retry = db.execute('SELECT deadline FROM job_retries WHERE job_id=?', (job['id'],)).fetchone()
        if retry and time.time() >= retry[0]:
            result.update(status='skipped')
            audit('skipped-window')
            return result
        host = json.loads(Path(config['service_config']).read_text())
        if not isinstance(host, dict):
            raise ValueError('Invalid host services configuration')
        if host.get('project_id', state.project_id) != state.project_id:
            raise ValueError('Project mismatch')
        host = {**host, 'project_id': state.project_id}
        repositories = config.get('project_repositories') or {}
        root = repositories.get(state.project_id, config.get('project_root', host.get('project_root', '/project')))
        host = profiles.controller_services(host, root)
        services = profiles.validate_services(host)
        service = next((entry for entry in services if entry['name'] == job_id and entry['profile'] == 'job'), None)
        if service is None or not service.get('enabled', True):
            audit('refused-not-allowlisted')
            return result
        root = host.get('project_root', '/project')
        # Existing regular file only. Never create, unlink or truncate the operator's lock.
        lock_path = Path(service['lock_file'])
        if lock_path.is_symlink():
            raise ValueError('Symlink lock refused')
        shared = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        locks.append(shared)
        if not stat.S_ISREG(os.fstat(shared).st_mode):
            raise ValueError('Regular lock required')
        workflow_lock = state.path + '.job-' + hashlib.sha256(job['workflow_id'].encode()).hexdigest() + '.lock'
        workflow_fd = os.open(workflow_lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        locks.append(workflow_fd)
        try:
            for fd in locks:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            result.update(status='skipped', exitCode=10)
            audit('skipped-lock')
            return result
        with state.db() as db:
            if db.execute('SELECT 1 FROM job_cleanup WHERE workflow_id=?', (job['workflow_id'],)).fetchone():
                raise ValueError('Previous container cleanup requires attention')
        for item in service.get('env_files', []):
            path = Path(item) if Path(item).is_absolute() else Path(root) / item
            if stat.S_IMODE(path.stat().st_mode) != 0o600 or not path.is_file() or path.is_symlink():
                raise ValueError('Job env files must be private regular files')
        args, values = profiles.service_command(service, state.project_id, root, base=root, process_env={})
        if (FORBIDDEN_ENV | CLI_ROUTING_ENV) & values.keys():
            raise ValueError('Control and Docker routing credentials refused')
        environment.update(values)
        args[args.index('--name') + 1] = name
        # The label enables the existing startup cleanup after an interrupted worker.
        args[2:2] = ['--label', 'runsub.workload=job']
        if service.get('lock_mode', 'runner') == 'script':
            # Existing flock scripts acquire this same inode themselves. Workflow lock stays held.
            fcntl.flock(shared, fcntl.LOCK_UN)
        result['status'] = 'running'
        with state.db() as db:
            db.execute('INSERT INTO job_cleanup VALUES(?,?)', (job['workflow_id'], name))
            db.execute('INSERT INTO job_audit_pending VALUES(?,?)', (name, json.dumps(identity)))
        created = True  # Include ambiguous Docker response loss in cleanup.
        audit('started')
        launched = docker(args)
        if launched.returncode:
            result.update(status='failed', exitCode=125)
        else:
            try:
                waited = docker(['docker', 'wait', name], timeout=service['timeout'])
                code = int(waited.stdout.strip()) if waited.returncode == 0 else 125
                if not 0 <= code <= 255:
                    code = 125
                result.update(status={0: 'passed', 10: 'skipped', 11: 'retry'}.get(code, 'failed'), exitCode=code)
            except subprocess.TimeoutExpired:
                result.update(status='timeout', exitCode=137)
    except subprocess.TimeoutExpired:
        result.update(status='timeout', exitCode=137)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        result.update(status='refused', exitCode=None)
        audit('refused-configuration')
    finally:
        try:
            if created:
                # An ambiguous removal must not release either exclusion lock.
                # Keep the worker here until Docker confirms container removal.
                while True:
                    try:
                        removed = docker(['docker', 'rm', '--force', name])
                        if removed.returncode == 0:
                            break
                        remaining = docker(['docker', 'ps', '--all', '--quiet', '--filter', 'name=^/' + name + '$'])
                        if remaining.returncode == 0 and not remaining.stdout.strip():
                            break
                    except (OSError, subprocess.SubprocessError):
                        pass
                    result.update(status='failed', exitCode=125)
                    time.sleep(1)
            result['durationMs'] = min(86400000, max(0, int((clock() - measured) * 1000)))
            if created:
                audit('finished')
                with state.db() as db:
                    db.execute('DELETE FROM job_cleanup WHERE workflow_id=?', (job['workflow_id'],))
                    db.execute('DELETE FROM job_audit_pending WHERE container=?', (name,))
            with state.db() as db:
                db.execute('INSERT OR REPLACE INTO local_job_results VALUES(?,?,?,?)',
                           (job['id'], result['status'], result['durationMs'], result['exitCode']))
        finally:
            for fd in reversed(locks):
                os.close(fd)
    return result


if __name__ == '__main__':
    from .state import State

    request = json.load(sys.stdin)
    result = _execute_local_job(request['config'], State(request['state_path'], request['project_id']),
                                request['job'], request['job_id'])
    try:
        os.write(sys.stdout.fileno(), json.dumps(result).encode())
    except BrokenPipeError:
        # The scheduling worker may have died. Cleanup and durable audit are
        # already complete; no reader is needed to finish the job safely.
        pass
