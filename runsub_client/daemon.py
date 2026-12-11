"""Independent worker and cloud-sync processes sharing project-local durable state."""
import argparse
import fcntl
import json
import sys
import re
import subprocess
import time
import uuid
from pathlib import Path
from .executor import Control, execute, telemetry
from .state import State


def work_once(config, state, executor=execute):
    state.tick()
    job = state.next_job()
    if not job:
        return False
    steps = json.loads(job['definition'])['steps']
    totals = {}
    final = 'passed'
    for index in range(job['step'], len(steps)):
        step = steps[index]
        if step['kind'] == 'job':
            from .local_jobs import execute_local_job
            if job['cloud_id'] or not job['workflow_id'] or job['workflow_id'].startswith(('cloud/', 'repo/')):
                state.finish(job['id'], 'failed', {}, 'configuration')
                return True
            result = execute_local_job(config, state, job, step['job'])
            if result['status'] == 'retry':
                state.retry_job(job['id'])
                return True
            if result['status'] not in {'passed', 'skipped'}:
                state.finish(job['id'], 'failed', {'durationMs': result['durationMs']}, 'configuration' if result['exitCode'] is None else 'container_failed')
                return True
            state.checkpoint(job['id'], index + 1)
            continue
        identity = str(uuid.uuid5(uuid.UUID(job['id']), str(index)))
        envelope = {'taskId': identity, 'projectId': state.project_id, 'kind': step['kind'],
                    'operation': 'repository_audit' if step['kind'] == 'maintenance' else 'content_brief',
                    'leaseToken': '0' * 64, **({'topic': step['topic']} if step['kind'] == 'content' else {})}
        try:
            outcome, metrics, error = executor(config, envelope)
        except Exception:
            outcome, metrics, error = 'failed', {}, 'configuration'
        for key, value in metrics.items():
            if type(value) is int:
                totals[key] = totals.get(key, 0) + value
        if outcome == 'failed':
            state.finish(job['id'], outcome, totals, error)
            return True
        if outcome == 'findings':
            final = 'findings'
        state.checkpoint(job['id'], index + 1)
    state.finish(job['id'], final, totals)
    return True


def sync_once(state, control):
    with state.db() as db:
        pending = db.execute('SELECT lease FROM cloud_leases ORDER BY job_id LIMIT 1').fetchone()
    if pending:
        job = json.loads(pending[0])
        try:
            result = state.result(job['taskId'])
            if result:
                control.post('complete', telemetry(job, result['outcome'], result['metrics'], result.get('errorCode')))
                with state.db() as db: db.execute('DELETE FROM cloud_leases WHERE job_id=?', (job['taskId'],))
            else:
                control.post('heartbeat', {'taskId': job['taskId'], 'leaseToken': job['leaseToken'], 'stage': 'running', 'metrics': {}})
        except Exception as error:
            if getattr(error, 'code', None) != 409:
                raise
            resumed = control.post('resume', {'taskId': job['taskId']}).get('job')
            if resumed:
                state.accept_cloud(resumed)
            else:
                with state.db() as db: db.execute('DELETE FROM cloud_leases WHERE job_id=?', (job['taskId'],))
        return True
    job = control.post('claim', {}).get('job')
    if not job:
        return False
    state.accept_cloud(job)
    return True


def reconcile_yaml(config, state):
    """Apply local runsub.yaml into repo/* (offline). Never pulls git."""
    from .manifest_apply import project_root_from_config, reconcile_repo_manifest, services_path_from_config
    return reconcile_repo_manifest(
        state,
        project_root_from_config(config),
        services_path=services_path_from_config(config),
    )


def wait_for_engine(max_delay=60, remind_every=600, sleep=time.sleep):
    """Block until the project engine answers, backing off up to max_delay seconds.

    The engine may still be starting, or may be failing for a host reason. Exiting here
    would make the restart policy relaunch the worker in a tight loop and add load to
    the host, so wait in place, say why, and remind every remind_every seconds. A missing
    docker binary is a permanent image fault and is raised, not retried."""
    delay, waited, next_notice = 1, 0, 0
    while True:
        try:
            result = subprocess.run(['docker', 'info', '--format', '{{.ID}}'], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, timeout=30)
            if result.returncode == 0:
                if waited:
                    print('Project engine is reachable.', flush=True)
                return
            reason = (result.stderr or '').strip().splitlines()[-1:] or ['no error output']
            reason = reason[0]
        except subprocess.TimeoutExpired:
            reason = 'docker info timed out'
        if waited >= next_notice:
            print('Waiting for the project engine to become reachable: ' + reason[:300], flush=True)
            next_notice = waited + remind_every
        sleep(delay)
        waited += delay
        delay = min(delay * 2, max_delay)


def engine_job_containers(project_id, attempts=5, sleep=time.sleep):
    """Startup listing of this project's job containers, tolerant of a brief engine blip."""
    command = ['docker', 'ps', '--all', '--quiet', '--filter', 'label=runsub.project=' + project_id,
               '--filter', 'label=runsub.workload=job']
    for attempt in range(attempts):
        try:
            return subprocess.check_output(command, text=True, timeout=60).split()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == attempts - 1:
                raise
            wait_for_engine(sleep=sleep)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('worker')
    commands.add_parser('sync')
    commands.add_parser('services')
    lifecycle = commands.add_parser('service')
    lifecycle.add_argument('action', choices=['status', 'start', 'stop', 'restart', 'logs', 'deploy'])
    lifecycle.add_argument('name', nargs='?')
    deploy = commands.add_parser('deploy', help='Project-scoped deploy (CLI break-glass + loopback HTTP API)')
    deploy_cmds = deploy.add_subparsers(dest='deploy_command', required=True)
    deploy_run = deploy_cmds.add_parser('run', help='Pull digests and recreate labelled project services')
    deploy_run.add_argument('--names', default='', help='Comma-separated allowlist of service names')
    deploy_run.add_argument('--skip', default='', help='Comma-separated services to leave untouched')
    pull_group = deploy_run.add_mutually_exclusive_group()
    pull_group.add_argument(
        '--pull',
        action='store_true',
        help='Pull missing digest-pinned images (overrides services.json allow_image_pull)',
    )
    pull_group.add_argument(
        '--no-pull',
        action='store_true',
        help='Never pull; images must already exist on the project engine',
    )
    deploy_cmds.add_parser('status', help='Show local deploy status (idle/busy/failed)')
    deploy_serve = deploy_cmds.add_parser(
        'serve',
        help='Loopback HTTP deploy API (127.0.0.1 only; requires RUNSUB_DEPLOY_API_SECRET)',
    )
    deploy_serve.add_argument(
        '--port',
        type=int,
        default=None,
        help='Listen port (default 9473 or RUNSUB_DEPLOY_API_PORT)',
    )
    deploy_serve.add_argument(
        '--secret-file',
        type=Path,
        default=None,
        help='Read shared secret from this file (else RUNSUB_DEPLOY_API_SECRET)',
    )
    create = commands.add_parser('workflow')
    create.add_argument('id')
    create.add_argument('definition')
    schedule = commands.add_parser('schedule')
    schedule.add_argument('id')
    schedule.add_argument('workflow')
    schedule.add_argument('--every', type=int, required=True)
    cron = commands.add_parser('cron')
    cron.add_argument('id')
    cron.add_argument('workflow')
    cron.add_argument('expression')
    cron.add_argument('--timezone', default='UTC')
    cron.add_argument('--missed', choices=['skip', 'once', 'all'], default='once')
    cron.add_argument('--concurrency', choices=['forbid', 'allow'], default='forbid')
    pause = commands.add_parser('pause')
    pause.add_argument('schedule')
    enqueue = commands.add_parser('run')
    enqueue.add_argument('workflow')
    commands.add_parser('status')
    commands.add_parser('jobs', help='List locally approved one-shot job ids')
    manifest = commands.add_parser('manifest')
    manifest_cmds = manifest.add_subparsers(dest='manifest_command', required=True)
    check = manifest_cmds.add_parser('check')
    check.add_argument('--repo', default=None, help='Repository root containing runsub.yaml (default /project)')
    check.add_argument('--services', default=None, help='Optional host services.json for id cross-check')
    show = manifest_cmds.add_parser('show')
    show.add_argument('--repo', default=None)
    show.add_argument('--prompts', action='store_true', help='Include resolved prompt bodies')
    init = commands.add_parser('init', help='Offline bootstrap helpers (never writes without --out)')
    init.add_argument('--from-compose', dest='compose', type=Path, help='Docker Compose file to draft from')
    init.add_argument('--out', type=Path, help='Write drafts here (required to emit files)')
    init.add_argument('--digests', type=Path, help='Optional JSON map of image tag → sha256 digest')
    init.add_argument(
        '--bind-map',
        type=Path,
        help='Optional JSON map of host bind sources → project-relative paths (full parity only)',
    )
    init.add_argument('--project-name', default=None, help='Project label for runsub.yaml draft')
    init.add_argument(
        '--full',
        action='store_true',
        help='Emit full Compose→services.json parity (volumes/ports/health/env_files); never emits docker.sock services',
    )
    parity = commands.add_parser(
        'compose-parity',
        help='Full offline Compose→services.json parity + gap report (PyYAML; never writes without --emit)',
    )
    parity.add_argument('--compose', type=Path, required=True, help='Docker Compose file')
    parity.add_argument('--project-dir', type=Path, default=None, help='Project root (default: compose directory)')
    parity.add_argument('--env-file', action='append', default=[], help='Repeatable; later files win (names+interpolation)')
    parity.add_argument('--env-example', action='append', default=[], help='Names-only file that must be covered')
    parity.add_argument('--digests', type=Path, help='JSON map of image tag → sha256 digest')
    parity.add_argument(
        '--bind-map',
        type=Path,
        help='JSON map of host bind sources → project-relative paths (SSH keys, Docker config, nested checkouts)',
    )
    parity.add_argument('--agent-services', default='', help='Comma-separated Compose services that use the agent profile')
    parity.add_argument('--emit', type=Path, help='Write translated services.json candidate here (no secret values)')
    parity.add_argument('--json', action='store_true', help='Print full gap JSON on stdout')
    args = parser.parse_args(argv)

    if args.command == 'compose-parity':
        from .compose_import import ComposeImportError
        from .compose_parity import gap_dict, load_parity
        agents = [item for item in args.agent_services.split(',') if item]
        try:
            result = load_parity(
                args.compose,
                digests_path=args.digests,
                bind_map_path=args.bind_map,
                project_dir=args.project_dir,
                env_files=args.env_file,
                env_examples=args.env_example,
                agent_services=agents,
            )
        except ComposeImportError as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(2)
        if args.emit:
            Path(args.emit).write_text(json.dumps(result['config'], indent=2) + '\n', encoding='utf-8')
        gap = gap_dict(result)
        if args.json:
            print(json.dumps(gap, indent=2))
        else:
            print(
                'project %s: %d services translated, %d blockers'
                % (result['project'], len(result['services_translated']), result['blockers']),
                flush=True,
            )
            for severity in ('blocker', 'deviation', 'note'):
                for item in result['findings']:
                    if item['severity'] == severity:
                        print('%-9s %-22s %s' % (severity, item['service'], item['message']), flush=True)
        raise SystemExit(1 if result['blockers'] else 0)

    if args.command == 'init':
        if not args.compose:
            parser.error('init requires --from-compose PATH')
        from .compose_import import ComposeImportError
        from .compose_bootstrap import init_from_compose
        try:
            result = init_from_compose(
                args.compose,
                out_dir=args.out,
                digests_path=args.digests,
                bind_map_path=args.bind_map,
                project_name=args.project_name,
                full=args.full,
            )
        except ComposeImportError as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(2)
        if args.out:
            print('Wrote drafts to %s (review before git commit or install).' % args.out, flush=True)
        else:
            print(json.dumps({'blockers': result['blockers'], 'services': len(result['services_json']['services'])}, indent=2))
        raise SystemExit(1 if result['blockers'] else 0)

    if args.command == 'manifest':
        from . import manifest as manifest_cli
        repo = manifest_cli.resolve_repo(args.repo)
        if args.manifest_command == 'check':
            services = Path(args.services) if args.services else None
            raise SystemExit(manifest_cli.run_check(repo, services))
        raise SystemExit(manifest_cli.run_show(repo, prompts=args.prompts))

    if not args.config:
        parser.error('--config is required')
    config = json.loads(Path(args.config).read_text())
    state = State(config['state_db'], config['project_id'])
    if args.command == 'jobs':
        from .profiles import controller_services, validate_services
        host = json.loads(Path(config['service_config']).read_text())
        from .manifest_apply import project_root_from_config
        host = controller_services({**host, 'project_id': state.project_id}, project_root_from_config(config))
        print(json.dumps([entry['name'] for entry in validate_services(host) if entry['profile'] == 'job']))
        return
    if args.command == 'workflow':
        state.configure(args.id, json.loads(sys.stdin.read() if args.definition == '-' else Path(args.definition).read_text()))
        return
    if args.command == 'cron':
        state.cron(args.id, args.workflow, args.expression, args.timezone, args.missed, args.concurrency)
        return
    if args.command == 'schedule':
        state.schedule(args.id, args.workflow, args.every)
        return
    if args.command == 'pause':
        with state.db() as db:
            db.execute('UPDATE schedules SET enabled=0 WHERE id=?', (args.schedule,))
            db.execute('UPDATE cron_schedules SET enabled=0 WHERE id=?', (args.schedule,))
        return
    if args.command == 'run':
        print(state.enqueue(args.workflow))
        return
    if args.command == 'status':
        with state.db() as db:
            print(json.dumps([dict(row) for row in db.execute('SELECT id,status,step,created_at FROM jobs ORDER BY created_at DESC LIMIT 100')]))
        return
    if args.command == 'deploy':
        from .supervisor import DeployBusy, Supervisor
        service_config = json.loads(Path(config['service_config']).read_text())
        service_config = {**service_config, 'project_id': state.project_id, 'project_root': '/project'}
        supervisor = Supervisor(service_config, state)
        if args.deploy_command == 'status':
            print(json.dumps(supervisor.deploy_status()))
            return
        if args.deploy_command == 'serve':
            import os
            from .deploy_api import DEFAULT_PORT, DeployApiConfigError, DeployApiServer
            secret = None
            if args.secret_file:
                secret = Path(args.secret_file).read_text(encoding='utf-8').strip()
            else:
                secret = os.environ.get('RUNSUB_DEPLOY_API_SECRET')
            port = args.port
            if port is None:
                port = int(os.environ.get('RUNSUB_DEPLOY_API_PORT') or DEFAULT_PORT)
            try:
                server = DeployApiServer(supervisor, secret, port=port)
            except DeployApiConfigError as error:
                print(str(error), file=sys.stderr)
                raise SystemExit(2)
            print(
                'Deploy API listening on http://127.0.0.1:%d (POST /v1/deploy, GET /v1/deploy/status)'
                % port,
                flush=True,
            )
            server.serve_forever()
            return
        names = [item for item in args.names.split(',') if item] or None
        skip = [item for item in args.skip.split(',') if item] or None
        pull = True if args.pull else (False if args.no_pull else None)
        try:
            result = supervisor.deploy_project(names=names, skip=skip, pull=pull)
        except DeployBusy as error:
            print(json.dumps({'ok': False, 'status': 'busy', 'detail': str(error)}))
            raise SystemExit(1)
        print(json.dumps(result))
        raise SystemExit(0 if result.get('ok') else 1)
    if args.command in {'services', 'service'}:
        from .supervisor import Supervisor
        service_config = json.loads(Path(config['service_config']).read_text())
        service_config = {**service_config, 'project_id': state.project_id, 'project_root': '/project'}
        supervisor = Supervisor(service_config, state)
        if args.command == 'service':
            if args.action == 'status':
                print(json.dumps(supervisor.status()))
                return
            if args.name not in {service['name'] for service in supervisor.services}:
                raise ValueError('Unknown project service')
            if args.action == 'stop':
                supervisor.stop(args.name)
            elif args.action == 'start':
                supervisor.resume(args.name)
            elif args.action == 'restart':
                supervisor.stop(args.name)
                supervisor.resume(args.name)
            elif args.action == 'logs':
                subprocess.run(['docker', 'logs', '--tail', '100', supervisor.container(args.name)], check=True)
            elif args.action == 'deploy':
                supervisor.resume(args.name)
                supervisor.reconcile()
            return
        with open(config['state_db'] + '.services.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            while True:
                try:
                    latest = json.loads(Path(config['service_config']).read_text())
                    latest = {**latest, 'project_id': state.project_id, 'project_root': '/project'}
                    from .profiles import validate_services
                    supervisor.services = validate_services(latest)
                    supervisor.config = latest
                    supervisor.reconcile()
                except Exception:
                    print('Local project reconciliation needs attention.', flush=True)
                time.sleep(15)
    # Only one worker per project engine/state, including across restarts.
    with open(config['state_db'] + '.' + args.command + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == 'worker':
            wait_for_engine()
            from .local_jobs import recover_job_guardians, recover_local_jobs
            recover_job_guardians(state.project_id)
            containers = engine_job_containers(state.project_id)
            if any(not re.fullmatch(r'[a-f0-9]{12,64}', identity) for identity in containers):
                raise ValueError('Unexpected container identity')
            if containers:
                subprocess.run(['docker', 'rm', '--force', *containers], check=True, timeout=30)
            recover_local_jobs(state)
            state.recover()
            while True:
                try:
                    reconcile_yaml(config, state)
                except Exception:
                    pass
                if not work_once(config, state):
                    time.sleep(1)
        token_file = Path(config['token_file'])
        control = Control(config['control_url'], token_file.read_text().strip())
        from .sync_telemetry import SYNC_INTERVAL_SECONDS, SyncTelemetry
        telemetry = SyncTelemetry()
        while True:
            try:
                state.apply_plan(control.post('plan', {}))
                sync_once(state, control)
                with state.db() as db:
                    services = [dict(row) for row in db.execute('SELECT name,status,health FROM service_status ORDER BY name LIMIT 100')]
                if services:
                    telemetry.post(control, 'services', {'services': services})
                from .schedule_report import schedule_report
                schedules = schedule_report(state)
                if schedules['schedules']:
                    telemetry.post(control, 'schedules', schedules)
                from .deploy_report import deploy_report
                deploy = deploy_report(state)
                if deploy:
                    telemetry.post(control, 'deploy', deploy)
            except Exception:
                pass  # Network failure cannot stop the independent worker.
            try:
                from .local_jobs import job_report
                jobs = job_report(state)
                if jobs['jobs']:
                    telemetry.post(control, 'jobs', jobs)
            except Exception:
                pass  # Older control planes can omit the optional jobs endpoint.
            try:
                # The worker owns yaml reconcile (sync has no /project mount); sync only reports.
                from .manifest_apply import report_payload
                telemetry.post(control, 'manifest', report_payload(state))
            except Exception:
                pass
            time.sleep(SYNC_INTERVAL_SECONDS)


if __name__ == '__main__':
    main()
