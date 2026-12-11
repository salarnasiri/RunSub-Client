"""Engine-side lock owner. Executed with the installed reference-agent Python image.

This module is copied as source, so it must use only the standard library and
must not depend on the controller filesystem or its PID namespace.
"""
import fcntl
import json
import os
import stat
import subprocess
import time


def execute(request, run=subprocess.run, sleep=time.sleep):
    result = {'status': 'refused', 'exitCode': None}
    descriptors = []
    created = False
    environment = {'PATH': '/usr/local/bin:/usr/bin:/bin',
                   'DOCKER_HOST': 'tcp://127.0.0.1:2375', **request['environment']}
    # Routing is infrastructure-owned, never supplied by a workload.
    environment['DOCKER_HOST'] = 'tcp://127.0.0.1:2375'

    def docker(args, timeout=30):
        return run(['/runsub-docker', *args], env=environment, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, timeout=timeout, check=False)

    try:
        shared = os.open('/runsub-job.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        descriptors.append(shared)
        if not stat.S_ISREG(os.fstat(shared).st_mode):
            raise ValueError('Regular lock required')
        workflow = os.open('/runsub-locks/' + request['workflow'],
                           os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        descriptors.append(workflow)
        try:
            for fd in descriptors:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'skipped', 'exitCode': 10}
        if request['script_lock']:
            fcntl.flock(shared, fcntl.LOCK_UN)
        created = True  # A lost start response can still leave a running job.
        launched = docker(request['args'][1:])
        if launched.returncode:
            result.update(status='failed', exitCode=125)
        else:
            waited = docker(['wait', request['name']], timeout=request['timeout'])
            code = int(waited.stdout.strip()) if waited.returncode == 0 else 125
            if not 0 <= code <= 255:
                code = 125
            result.update(status={0: 'passed', 10: 'skipped', 11: 'retry'}.get(code, 'failed'), exitCode=code)
    except subprocess.TimeoutExpired:
        result.update(status='timeout', exitCode=137)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        result.update(status='failed', exitCode=125)
    finally:
        try:
            while created:
                try:
                    removed = docker(['rm', '--force', request['name']])
                    if removed.returncode == 0:
                        break
                    remaining = docker(['ps', '--all', '--quiet', '--filter', 'name=^/' + request['name'] + '$'])
                    if remaining.returncode == 0 and not remaining.stdout.strip():
                        break
                except (OSError, subprocess.SubprocessError):
                    pass
                result.update(status='failed', exitCode=125)
                sleep(1)
        finally:
            for fd in reversed(descriptors):
                os.close(fd)
    return result


if __name__ == '__main__':
    with open('/runsub-request.json') as stream:
        request = json.load(stream)
    os.unlink('/runsub-request.json')
    print(json.dumps(execute(request)), flush=True)
