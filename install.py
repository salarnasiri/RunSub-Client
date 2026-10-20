#!/usr/bin/env python3
"""Run from a reviewed checkout. Provision only this project's container stack."""
import argparse
import getpass
import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from runsub_client.executor import Control


def run(*args, **options):
    return subprocess.run(args, check=True, **options)


def main():
    parser = argparse.ArgumentParser(description='Install one isolated Runsub client project')
    parser.add_argument('--project-id', required=True, type=uuid.UUID)
    parser.add_argument('--repository', required=True, type=Path)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--python-image', required=True)
    parser.add_argument('--docker-cli-image', required=True)
    parser.add_argument('--standalone', action='store_true', help='Install without cloud credentials or sync container')
    parser.add_argument('--engine-image', required=True, help='Approved docker:dind-rootless image pinned by digest')
    args = parser.parse_args()
    for image in [args.python_image, args.docker_cli_image, args.engine_image]:
        if not re.fullmatch(r'[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}', image):
            parser.error('All bootstrap images must be approved sha256-pinned references')
    root = args.directory.resolve()
    repository = args.repository.resolve(strict=True)
    if not repository.is_dir() or repository == Path('/') or ',' in str(repository):
        parser.error('Use a project repository directory')
    os.umask(0o077)
    token = ''
    if not args.standalone:
        token = getpass.getpass('Paste the project-scoped Runsub environment token: ').strip()
        identity = Control('https://runsub.co.uk',token).post('identity',{})
        if identity.get('projectId') != str(args.project_id) or identity.get('type') != 'client':
            parser.error('Environment credential must belong to this project and be client-owned')
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    if token: (root / 'token').write_text(token + '\n')
    project_id = str(args.project_id)
    stack = 'runsub-' + project_id
    source = Path(__file__).resolve().parent
    controller_tag = stack + '-controller:local'
    agent_tag = stack + '-agent:local'
    run('docker', 'build', '--build-arg', 'PYTHON_IMAGE=' + args.python_image, '--build-arg', 'DOCKER_CLI_IMAGE=' + args.docker_cli_image, '-t', controller_tag, str(source))
    run('docker', 'build', '--build-arg', 'PYTHON_IMAGE=' + args.python_image, '-f', str(source / 'Agent.Dockerfile'), '-t', agent_tag, str(source))
    controller = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}', controller_tag], text=True).strip()
    agent = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}', agent_tag], text=True).strip()
    config = {'project_id': project_id, 'control_url': 'https://runsub.co.uk', 'token_file': '/run/secrets/runner_token', 'environment_type': 'client', 'image': agent, 'state_db': '/state/client.sqlite', 'artifact_dir': '/artifacts', 'project_repositories': {project_id: '/project'}}
    (root / 'client.json').write_text(json.dumps(config, indent=2))
    common = {'image': controller, 'read_only': True, 'cap_drop': ['ALL'], 'security_opt': ['no-new-privileges:true'], 'tmpfs': ['/tmp:size=64m'], 'restart': 'unless-stopped', 'mem_limit': '512m', 'cpus': 1, 'pids_limit': 128, 'volumes': [str(root / 'client.json') + ':/config/client.json:ro', 'state:/state']}
    services = {
        'engine': {'image': args.engine_image, 'privileged': True, 'environment': {'DOCKER_TLS_CERTDIR': '', 'DOCKERD_ROOTLESS_ROOTLESSKIT_FLAGS': '-p 0.0.0.0:2375:2375/tcp'}, 'command': ['--host=tcp://0.0.0.0:2375','--tls=false'], 'volumes': ['engine:/home/rootless/.local/share/docker', str(repository) + ':/project:ro'], 'networks': ['engine'], 'restart': 'unless-stopped', 'mem_limit': '2g', 'cpus': 2, 'pids_limit': 512},
        'worker': {**common, 'command': ['worker'], 'environment': {'DOCKER_HOST': 'tcp://engine:2375'}, 'networks': ['engine'], 'volumes': common['volumes'] + ['artifacts:/artifacts', str(repository) + ':/project:ro']},
        'sync': {**common, 'command': ['sync'], 'networks': ['control'], 'secrets': ['runner_token']}
    }
    if args.standalone: services.pop('sync')
    compose = {'name': stack, 'services': services, 'volumes': {'state': {}, 'artifacts': {}, 'engine': {}}, 'networks': {'engine': {'internal': True}, 'control': {}}, 'secrets': {'runner_token': {'file': str(root / 'token')}}}
    if args.standalone: compose.pop('secrets')
    compose_path = root / 'compose.json'
    compose_path.write_text(json.dumps(compose, indent=2))
    run('docker', 'compose', '-f', str(compose_path), 'up', '-d', 'engine')
    run('docker', 'compose', '-f', str(compose_path), 'exec', '-T', 'engine', 'sh', '-c', 'until docker info >/dev/null 2>&1; do sleep 1; done', timeout=120)
    with subprocess.Popen(['docker', 'image', 'save', agent_tag], stdout=subprocess.PIPE) as archive:
        run('docker', 'compose', '-f', str(compose_path), 'exec', '-T', 'engine', 'docker', 'image', 'load', stdin=archive.stdout)
        archive.stdout.close()
        if archive.wait(): raise RuntimeError('Agent image export failed')
    run('docker', 'compose', '-f', str(compose_path), 'up', '-d')
    print('Installed. Local management: docker compose -f ' + str(compose_path) + ' run --rm worker status')


if __name__ == '__main__':
    main()
