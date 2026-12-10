"""Outbound-only connector. Never serializes repository content or process logs to cloud."""
import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

UUID = re.compile(r'^[a-f0-9-]{36}$')
DIGEST = re.compile(r'^(?:[a-zA-Z0-9._:/-]+@)?sha256:[a-f0-9]{64}$')
TOKEN = re.compile(r'^[a-f0-9-]{36}\.[a-f0-9]{64}$')
METRICS = {'durationMs', 'requests', 'responseBytes', 'cpuMs', 'memoryBytes', 'checks', 'findings'}
ERRORS = {'container_failed', 'timeout', 'configuration', 'interrupted'}


def safe_metrics(value):
    """Construct a new numeric-only payload; never forward an agent's dict."""
    return {key: item for key, item in value.items() if key in METRICS and type(item) is int and 0 <= item <= (17179869184 if key in {'memoryBytes', 'responseBytes'} else 86400000)}


def telemetry(job, outcome, measured, error_code=None):
    if not UUID.fullmatch(job.get('taskId', '')) or not re.fullmatch(r'[a-f0-9]{64}', job.get('leaseToken', '')):
        raise ValueError('Invalid job identity')
    if outcome not in {'passed', 'findings', 'failed'} or (error_code is not None and error_code not in ERRORS):
        raise ValueError('Invalid outcome')
    result = {'taskId': job['taskId'], 'leaseToken': job['leaseToken'], 'outcome': outcome, 'metrics': safe_metrics(measured)}
    if error_code:
        result['errorCode'] = error_code
    return result


class Control:
    def __init__(self, url, token):
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.hostname != 'runsub.co.uk' or parts.port or parts.username or parts.password or parts.path not in {'', '/'} or parts.query or parts.fragment:
            raise ValueError('Control endpoint must be https://runsub.co.uk')
        if not TOKEN.fullmatch(token):
            raise ValueError('Invalid runner token')
        self.url, self.token = url.rstrip('/'), token
        # Ignore proxy environment variables; never forward credentials on redirects.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def post(self, action, payload):
        if action not in {'claim', 'heartbeat', 'complete', 'resume', 'plan', 'identity', 'services', 'manifest', 'schedules', 'deploy', 'jobs'}:
            raise ValueError('Unsupported action')
        if action == 'jobs':
            self._validate_job_report(payload)
        if action == 'manifest':
            self._validate_manifest_report(payload)
        if action == 'schedules':
            self._validate_schedule_report(payload)
        if action == 'deploy':
            self._validate_deploy_report(payload)
        encoded = json.dumps(payload).encode()
        if len(encoded) > 8192:
            raise ValueError('Metadata payload too large')
        request = urllib.request.Request(self.url + '/api/runner/' + action, data=encoded,
                    headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json', 'User-Agent': 'Runsub-Connector/1.0'}, method='POST')
        with self.opener.open(request, timeout=15) as response:
            content = response.read(16385)
            if len(content) > 16384:
                raise ValueError('Control response too large')
            envelope = json.loads(content)
            if action == 'plan':
                payload = envelope.get('payload')
                signature = envelope.get('signature')
                if not isinstance(payload, str) or not isinstance(signature, str):
                    raise ValueError('Unsigned desired state rejected')
                key = hashlib.sha256(self.token.encode()).digest()
                expected = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(signature, expected):
                    raise ValueError('Desired-state signature invalid')
                verified = json.loads(payload)
                if verified.get('environmentId') != self.token.split('.')[0]:
                    raise ValueError('Desired state belongs to another environment')
                return verified
            return envelope

    @staticmethod
    def _validate_manifest_report(payload):
        """Hex + integers + short warning strings only (no prompts/paths/secrets)."""
        if not isinstance(payload, dict):
            raise ValueError('Invalid manifest report')
        allowed = {'manifestSha', 'version', 'workflows', 'schedules', 'services', 'status', 'errorCode', 'warnings'}
        if set(payload) - allowed:
            raise ValueError('Unsupported manifest report fields')
        status = payload.get('status')
        if status not in {'applied', 'manifest_invalid', 'absent'}:
            raise ValueError('Invalid manifest status')
        sha = payload.get('manifestSha')
        if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha)):
            raise ValueError('Invalid manifestSha')
        version = payload.get('version')
        if version is not None and (type(version) is not int or version < 1 or version > 100):
            raise ValueError('Invalid manifest version')
        for key in ('workflows', 'schedules', 'services'):
            value = payload.get(key, 0)
            if type(value) is not int or not 0 <= value <= 1000:
                raise ValueError('Invalid manifest count')
        code = payload.get('errorCode')
        if code is not None and (not isinstance(code, str) or not re.fullmatch(r'E_[A-Z0-9_]{1,40}', code)):
            raise ValueError('Invalid manifest errorCode')
        warnings = payload.get('warnings', [])
        if not isinstance(warnings, list) or len(warnings) > 20:
            raise ValueError('Invalid manifest warnings')
        for item in warnings:
            if not isinstance(item, str) or len(item) > 200:
                raise ValueError('Invalid manifest warning')

    @staticmethod
    def _validate_job_report(payload):
        if not isinstance(payload, dict) or set(payload) != {'jobs'} or not isinstance(payload['jobs'], list) or len(payload['jobs']) > 20:
            raise ValueError('Invalid local job report')
        for row in payload['jobs']:
            if not isinstance(row, dict) or set(row) != {'status', 'durationMs', 'exitCode'}:
                raise ValueError('Invalid local job report fields')
            if row['status'] not in {'passed', 'skipped', 'retry', 'timeout', 'failed', 'refused'}:
                raise ValueError('Invalid local job status')
            if type(row['durationMs']) is not int or not 0 <= row['durationMs'] <= 86400000:
                raise ValueError('Invalid local job duration')
            if row['exitCode'] is not None and (type(row['exitCode']) is not int or not 0 <= row['exitCode'] <= 255):
                raise ValueError('Invalid local job exit code')

    @staticmethod
    def _validate_schedule_report(payload):
        """Enum telemetry only: id, enabled, lastTickAt, nextTickAt (no history/paths)."""
        if not isinstance(payload, dict) or set(payload) != {'schedules'}:
            raise ValueError('Invalid schedule report')
        rows = payload['schedules']
        if not isinstance(rows, list) or len(rows) > 32:
            raise ValueError('Invalid schedule report')
        seen = set()
        tick = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,3})?Z$')
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'id', 'enabled', 'lastTickAt', 'nextTickAt'}:
                raise ValueError('Invalid schedule state')
            identity = row['id']
            if not isinstance(identity, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', identity) or identity in seen:
                raise ValueError('Invalid schedule identity')
            if type(row['enabled']) is not bool:
                raise ValueError('Invalid schedule enablement')
            for key in ('lastTickAt', 'nextTickAt'):
                value = row[key]
                if value is not None and (not isinstance(value, str) or not tick.fullmatch(value)):
                    raise ValueError('Invalid schedule tick time')
            seen.add(identity)

    @staticmethod
    def _validate_deploy_report(payload):
        """Enum telemetry only: status + statusAt (no detail/logs/paths)."""
        if not isinstance(payload, dict) or set(payload) != {'status', 'statusAt'}:
            raise ValueError('Invalid deploy report')
        if payload['status'] not in {'idle', 'busy', 'failed'}:
            raise ValueError('Invalid deploy status')
        tick = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,3})?Z$')
        value = payload['statusAt']
        if value is not None and (not isinstance(value, str) or not tick.fullmatch(value)):
            raise ValueError('Invalid deploy statusAt')


def validate_job(job):
    allowed = {'taskId', 'projectId', 'kind', 'operation', 'leaseToken', 'topic'}
    if not isinstance(job, dict) or set(job) - allowed or not UUID.fullmatch(job.get('taskId', '')) or not UUID.fullmatch(job.get('projectId', '')) or not re.fullmatch(r'[a-f0-9]{64}', job.get('leaseToken', '')):
        raise ValueError('Invalid job metadata')
    if job.get('kind') not in {'maintenance', 'content'}:
        raise ValueError('Invalid job kind')
    if job['kind'] == 'maintenance' and 'topic' in job:
        raise ValueError('Maintenance cannot receive content text')
    if job['kind'] == 'content' and (not isinstance(job.get('topic'), str) or len(job['topic']) > 2000):
        raise ValueError('Invalid content topic')


def docker_command(config, job, name):
    """Remote job data cannot choose commands, images, mounts, or network policy."""
    validate_job(job)
    if config.get('project_id') and job['projectId'] != config['project_id']:
        raise ValueError('Job belongs to a different project')
    expected = 'repository_audit' if job['kind'] == 'maintenance' else 'content_brief'
    if job.get('operation') != expected or job['kind'] not in {'maintenance', 'content'}:
        raise ValueError('Unsupported operation')
    # `hosted_content` is a deprecated legacy environment type kept for plan
    # compatibility with older control-plane responses. New installs use `client`
    # only; prefer client-platform local execution over any hosted-pool model.
    if config['environment_type'] == 'hosted_content' and job['kind'] != 'content':
        raise ValueError('Hosted content environments refuse maintenance jobs')
    if config['environment_type'] not in {'client', 'hosted_content'} or not DIGEST.fullmatch(config['image']):
        raise ValueError('Use an approved digest-pinned image and environment type')
    args = ['docker', 'run', '--rm', '--pull=never', '--name', name, '--network', 'none',
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--user', '65532:65532', '--cpus', '1', '--memory', '512m', '--pids-limit', '64',
            '--tmpfs', '/tmp:rw,noexec,nosuid,size=64m', '--env', 'RUNSUB_OPERATION=' + expected]
    if job['kind'] == 'maintenance':
        root = config.get('project_repositories', {}).get(job['projectId'])
        if not root or not Path(root).is_dir() or Path(root).is_symlink():
            raise ValueError('Project repository must be configured locally')
        root = str(Path(root).resolve())
        if ',' in root or root == '/':
            raise ValueError('Invalid local repository mount')
        args += ['--mount', 'type=bind,src=' + root + ',dst=/workspace,readonly']
    if config.get('project_id'):
        args += ['--label', 'runsub.project=' + config['project_id'], '--label', 'runsub.workload=job']
    args += ['--interactive', config['image']]
    return args


def execute(config, job):
    validate_job(job)
    artifact = Path(config['artifact_dir']) / (job['taskId'] + '.json')
    artifact.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    artifact.parent.chmod(0o700)
    name = 'runsub-' + job['taskId']
    args = docker_command(config, job, name)
    started = time.monotonic()
    result = {'durationMs': 0}
    process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    captured = bytearray()
    oversized = threading.Event()
    def capture():
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                break
            if len(captured) + len(chunk) > 1_000_000:
                oversized.set()
                process.kill()
                break
            captured.extend(chunk)
    thread = threading.Thread(target=capture, daemon=True)
    thread.start()
    timed_out = False
    try:
        if job['kind'] == 'content':
            topic = job.get('topic')
            if not isinstance(topic, str) or len(topic) > 2000:
                raise ValueError('Invalid content topic')
            process.stdin.write(json.dumps({'topic': topic}).encode() + b'\n')
        process.stdin.close()
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        process.wait()
    finally:
        # Killing docker's client alone does not guarantee the container stops.
        subprocess.run(['docker', 'rm', '--force', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
        thread.join(timeout=3)
        artifact.write_bytes(bytes(captured))
        artifact.chmod(0o600)
    result['durationMs'] = min(86400000, int((time.monotonic() - started) * 1000))
    if timed_out:
        return 'failed', result, 'timeout'
    if process.returncode or oversized.is_set():
        return 'failed', result, 'container_failed'
    try:
        report = json.loads(captured)
        if type(report.get('checks')) is int:
            result['checks'] = report['checks']
        if isinstance(report.get('findings'), list):
            result['findings'] = len(report['findings'])
        return 'findings' if result.get('findings') or job['kind'] == 'content' else 'passed', result, None
    except (ValueError, AttributeError):
        return 'failed', result, 'container_failed'


def run_once(config, control):
    job = control.post('claim', {}).get('job')
    if not job:
        return False
    try:
        # This heartbeat has only a fixed code; no stdout, source, error strings, or paths.
        control.post('heartbeat', {'taskId': job['taskId'], 'leaseToken': job['leaseToken'], 'stage': 'running', 'metrics': {}})
        outcome, measured, code = execute(config, job)
    except Exception:
        # Detailed diagnostics stay local; exception strings must never enter telemetry.
        outcome, measured, code = 'failed', {}, 'configuration'
    control.post('complete', telemetry(job, outcome, measured, code))
    return True


def main():
    parser = argparse.ArgumentParser(description='RunSub client connector (outbound sync and local job execution)')
    parser.add_argument('--config', required=True)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    # Inject via the client/operator secret manager. Never mount this into an agent container.
    control = Control(config['control_url'], os.environ.get('RUNSUB_RUNNER_TOKEN', ''))
    while True:
        try:
            processed = run_once(config, control)
        except Exception:
            print('Control connection unavailable; no local diagnostics uploaded.')
            processed = False
        if args.once:
            return
        if not processed:
            time.sleep(15)


if __name__ == '__main__':
    main()
