#!/usr/bin/env python3
"""Run from a reviewed checkout. Provision only this project's container stack."""
import argparse
import getpass
import json
import os
import platform
import shutil
import re
import subprocess
import uuid
from pathlib import Path
from runsub_client.executor import Control


def run(*args, **options):
    return subprocess.run(args, check=True, **options)


def preflight(directory):
    if platform.machine() not in {'x86_64','aarch64','arm64'}:raise ValueError('Supported architectures: amd64 and arm64')
    if not Path('/sys/fs/cgroup/cgroup.controllers').exists():raise ValueError('cgroup v2 is required for resource controls')
    available=directory
    while not available.exists():available=available.parent
    if shutil.disk_usage(available).free<2*1024**3:raise ValueError('At least 2 GiB free disk is required')
    version=subprocess.check_output(['docker','version','--format','{{.Server.Version}}'],text=True).strip()
    if int(version.split('.')[0])<23:raise ValueError('Docker Engine 23+ is required')
    run('docker','compose','version')


ENGINE_APPARMOR_PROFILE='runsub-engine'
APPARMOR_INSTALL_HINT=('sudo install -m 0644 apparmor/runsub-engine /etc/apparmor.d/runsub-engine && '
                       'sudo apparmor_parser -r /etc/apparmor.d/runsub-engine')


def engine_profile_required():
    """True when the rootless engine needs the named AppArmor profile: the host restricts
    unprivileged user namespaces for unconfined processes (Ubuntu 23.10+) and the Docker
    daemon actually applies AppArmor. Older AppArmor 3 hosts (Debian 12, Ubuntu 22.04) have
    no restriction and cannot parse the profile, so they must not require it."""
    try:restricted=Path('/proc/sys/kernel/apparmor_restrict_unprivileged_userns').read_text().strip()=='1'
    except OSError:return False
    if not restricted:return False
    try:options=subprocess.check_output(['docker','info','--format','{{json .SecurityOptions}}'],text=True,timeout=60)
    except (OSError,subprocess.SubprocessError):return False
    return 'name=apparmor' in options


def engine_security_opt(engine_image):
    """AppArmor options for the engine. A privileged container is otherwise "unconfined", and
    hosts with kernel.apparmor_restrict_unprivileged_userns=1 block unconfined processes from
    using user namespaces, so rootless Docker-in-Docker cannot start (see apparmor/runsub-engine)."""
    if not engine_profile_required():return []
    try:
        probe=subprocess.run(['docker','run','--rm','--pull','missing','--network','none','--privileged',
                              '--security-opt','apparmor='+ENGINE_APPARMOR_PROFILE,'--entrypoint','true',engine_image],
                             stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True,timeout=300)
    except subprocess.TimeoutExpired:
        raise ValueError('Timed out checking the engine image under AppArmor profile '+ENGINE_APPARMOR_PROFILE) from None
    if probe.returncode:
        detail=probe.stderr.strip()
        if 'apparmor' not in detail.lower():
            raise ValueError('Could not start the engine image to check its AppArmor profile:\n'+detail)
        raise ValueError('AppArmor profile '+ENGINE_APPARMOR_PROFILE+' is not loaded on this host; the rootless engine '
                         'cannot start without it. Run from this checkout: '+APPARMOR_INSTALL_HINT+'\n'+detail)
    return ['apparmor='+ENGINE_APPARMOR_PROFILE]


def upgrade_engine_security(compose_path):
    """Give an existing installation's engine the AppArmor profile when this host needs it.
    Re-running the installer otherwise restarts the old compose file, which would keep a
    rootless engine that cannot start. Idempotent; leaves every other setting unchanged."""
    compose=json.loads(compose_path.read_text())
    engine=compose.get('services',{}).get('engine')
    if not engine:return
    current=engine.get('security_opt',[])
    if 'apparmor='+ENGINE_APPARMOR_PROFILE in current:return
    wanted=engine_security_opt(engine['image'])
    if not wanted:return
    engine['security_opt']=[option for option in current if not re.match(r'apparmor[:=]',option)]+wanted
    compose_path.write_text(json.dumps(compose,indent=2))
    print('Engine now runs under AppArmor profile '+ENGINE_APPARMOR_PROFILE+'.')


def main():
    parser = argparse.ArgumentParser(description='Install one isolated Runsub client project')
    parser.add_argument('--project-id', required=True, type=uuid.UUID)
    parser.add_argument('--repository', type=Path)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--python-image')
    parser.add_argument('--docker-cli-image')
    parser.add_argument('--services', type=Path, help='Locally reviewed project service definitions (JSON)')
    parser.add_argument('--writable-project', action='store_true', help='Approve project-root write mounts for local services')
    parser.add_argument('--standalone', action='store_true', help='Install without cloud credentials or sync container')
    parser.add_argument('--engine-image', help='Approved docker:dind-rootless image pinned by digest')
    parser.add_argument('--uninstall',action='store_true',help='Stop this project stack; keep its data volumes and private configuration')
    args = parser.parse_args()
    root=args.directory.resolve()
    if (root/'client.json').exists():
        existing=json.loads((root/'client.json').read_text())
        if existing.get('project_id')!=str(args.project_id):parser.error('Installation belongs to another project')
        if args.uninstall:
            run('docker','compose','-f',str(root/'compose.json'),'down');return
        try:upgrade_engine_security(root/'compose.json')
        except ValueError as error:parser.error(str(error))
        run('docker','compose','-f',str(root/'compose.json'),'up','-d');return
    if args.uninstall:parser.error('No installation found at that project directory')
    if not args.repository or not all([args.python_image,args.docker_cli_image,args.engine_image]):parser.error('First installation requires repository and three approved image references')
    preflight(root)
    for image in [args.python_image, args.docker_cli_image, args.engine_image]:
        if not re.fullmatch(r'[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}', image):
            parser.error('All bootstrap images must be approved sha256-pinned references')
    try:engine_security=engine_security_opt(args.engine_image)
    except ValueError as error:parser.error(str(error))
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
        'engine': {'image': args.engine_image, 'privileged': True, 'environment': {'DOCKER_TLS_CERTDIR': '', 'DOCKERD_ROOTLESS_ROOTLESSKIT_FLAGS': '-p 0.0.0.0:2375:2375/tcp'}, 'command': ['--host=tcp://0.0.0.0:2375','--tls=false'], 'volumes': ['engine:/home/rootless/.local/share/docker', str(repository) + ':/project:ro'], 'networks': ['engine'], 'restart': 'unless-stopped', 'mem_limit': '2g', 'cpus': 2, 'pids_limit': 512, **({'security_opt': engine_security} if engine_security else {})},
        'worker': {**common, 'command': ['worker'], 'environment': {'DOCKER_HOST': 'tcp://engine:2375'}, 'networks': ['engine'], 'volumes': common['volumes'] + ['artifacts:/artifacts', str(repository) + ':/project:ro']},
        'sync': {**common, 'command': ['sync'], 'networks': ['control'], 'secrets': ['runner_token']}
    }
    if args.standalone: services.pop('sync')
    compose = {'name': stack, 'services': services, 'volumes': {'state': {}, 'artifacts': {}, 'engine': {}}, 'networks': {'engine': {'internal': True}, 'control': {}}, 'secrets': {'runner_token': {'file': str(root / 'token')}}}
    if args.standalone: compose.pop('secrets')
    if args.services:
        from runsub_client.profiles import validate_services
        definitions=json.loads(args.services.read_text())
        definitions={**definitions,'project_id':project_id,'project_root':str(repository)}
        validate_services(definitions)
        for service in definitions.get('services',[]):
            for volume in service.get('volumes',[]):
                if volume.get('type')=='bind':volume['src']='/project/'+str(Path(volume['src']).resolve().relative_to(repository))
            service['env_files']=['/project/'+str(Path(item).resolve().relative_to(repository)) if Path(item).is_absolute() else item for item in service.get('env_files',[])]
        (root/'services.json').write_text(json.dumps(definitions,indent=2))
        config['service_config']='/config/services.json'
        (root/'client.json').write_text(json.dumps(config,indent=2))
        services['worker']['volumes']=services['worker']['volumes']+[str(root/'services.json')+':/config/services.json:ro']
        services['services']={**common,'command':['services'],'environment':{'DOCKER_HOST':'tcp://engine:2375'},'networks':['engine'],'volumes':common['volumes']+[str(root/'services.json')+':/config/services.json:ro',str(repository)+':/project'+('' if args.writable_project else ':ro')]}
        if definitions.get('allow_egress'):
            services['engine']['networks'].append('workload-egress')
            compose['networks']['workload-egress']={}
        if args.writable_project:
            services['engine']['volumes']=[volume.removesuffix(':ro') if volume.startswith(str(repository)+':') else volume for volume in services['engine']['volumes']]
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
