"""Locally approved, project-scoped profiles for long-lived services.

The `strict` profile (connector.docker_command) is unchanged and is the only profile remote jobs can reach.
`agent`, `deploy` and `job` services are declared in the local runner config only; nothing a remote job sends can
select a profile, image, mount, network or command.
"""
import os
import re
import shlex
import uuid
from pathlib import Path

from . import envfile

DIGEST = re.compile(r'^[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}$')
SERVICE_NAME = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,62}$')
VOLUME_NAME = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$')
NETWORK = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$')
MEMORY = re.compile(r'^[1-9][0-9]{0,5}[mg]$')
LOOPBACK_PORT = re.compile(r'^127\.0\.0\.1:([0-9]{2,5}):([0-9]{2,5})$')
# Docker's default set minus NET_RAW. Services keep these for parity; dropping more is a separate, deliberate step.
CAPABILITIES = {'AUDIT_WRITE', 'CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'FSETID', 'KILL', 'MKNOD', 'NET_BIND_SERVICE', 'SETFCAP', 'SETGID', 'SETPCAP', 'SETUID', 'SYS_CHROOT'}
RESTART = {'no', 'unless-stopped', 'on-failure'}
PROFILES = {'agent', 'deploy', 'service', 'job'}
SOCKETS = {'/var/run/docker.sock', '/run/docker.sock'}
SERVICE_KEYS = {'name', 'profile', 'image', 'command', 'env', 'env_files', 'volumes', 'network', 'cpus', 'memory',
                'pids_limit', 'restart', 'ports', 'user', 'workdir', 'cap_add', 'docker_socket', 'read_only', 'healthcheck', 'stop_timeout', 'entrypoint', 'depends_on', 'enabled', 'owned', 'timeout', 'lock_file', 'lock_mode'}
DURATION = re.compile(r'^[1-9][0-9]{0,3}[sm]$')
HEALTH_KEYS = {'command', 'interval', 'timeout', 'retries', 'start_period'}
STATE_PATHS = {'/', '/etc', '/proc', '/sys', '/dev', '/boot', '/root'}
# Phase 0 wrap: observe an external Compose project without granting workload docker.sock.
WRAP_KEYS = {'compose_project', 'name_prefix', 'docker_host', 'mutate'}
COMPOSE_PROJECT = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$')
DOCKER_HOST_URI = re.compile(r'^(unix|tcp|fd|npipe|ssh)://.+$')
# Product / app-runtime ids: never owned side agents. Labels and YAML cannot override.
# Positive local ``owned: true`` is still required for every other mutate target.
RESERVED_APP_RUNTIME_NAMES = frozenset({'web', 'db', 'nginx'})


def _path(value, label):
    if not isinstance(value, str) or not value.startswith('/') or ',' in value or '..' in Path(value).parts or '\n' in value:
        raise ValueError('Invalid ' + label)
    return value


def _volume(entry, project_id, project_root):
    if not isinstance(entry, dict) or set(entry) - {'type', 'name', 'src', 'dst', 'readonly'}:
        raise ValueError('Invalid volume')
    destination = _path(entry.get('dst'), 'volume destination')
    if destination in SOCKETS or destination.endswith('docker.sock'):
        raise ValueError('Docker socket mounts are not allowed')
    readonly = entry.get('readonly', False)
    if type(readonly) is not bool:
        raise ValueError('Invalid volume readonly flag')
    if entry.get('type') == 'volume':
        if not isinstance(entry.get('name'), str) or not VOLUME_NAME.fullmatch(entry['name']):
            raise ValueError('Invalid volume name')
        return 'type=volume,src=%s,dst=%s%s' % ('runsub-' + project_id + '-' + entry['name'], destination, ',readonly' if readonly else '')
    if entry.get('type') != 'bind':
        raise ValueError('Volume type must be volume or bind')
    source = _path(entry.get('src'), 'bind source')
    if source in SOCKETS or source.endswith('docker.sock'):
        raise ValueError('Docker socket mounts are not allowed for project services')
    if source.rstrip('/') in STATE_PATHS or source == '/':
        raise ValueError('Refusing to bind a system directory')
    resolved = Path(source).resolve()
    if str(resolved).endswith('docker.sock') or resolved in {Path('/run'), Path('/var/run')} or resolved.is_socket():
        raise ValueError('Docker socket mounts are not allowed')
    if not resolved.is_relative_to(Path(project_root).resolve()):
        raise ValueError('Bind source must stay inside this project')
    return 'type=bind,src=%s,dst=%s%s' % (str(resolved), destination, ',readonly' if readonly else '')


def validate_service(service, project_id, project_root):
    project_id = str(uuid.UUID(project_id))
    """Return a normalised copy of one service entry, or raise ValueError."""
    if not isinstance(service, dict) or set(service) - SERVICE_KEYS:
        raise ValueError('Invalid service keys')
    if not isinstance(service.get('name'), str) or not SERVICE_NAME.fullmatch(service['name']):
        raise ValueError('Invalid service name')
    profile = service.get('profile')
    if profile not in PROFILES:
        raise ValueError('Service profile must be agent, deploy, service or job')
    if not isinstance(service.get('image'), str) or not DIGEST.fullmatch(service['image']):
        raise ValueError('Use an approved digest-pinned image')
    if profile == 'job':
        if not service.get('command'):
            raise ValueError('Job requires fixed command')
        if type(service.get('timeout')) is not int or not 1 <= service['timeout'] <= 86400:
            raise ValueError('Job requires bounded timeout')
        _path(service.get('lock_file'), 'job lock file')
        if service.get('lock_mode', 'runner') not in {'runner', 'script'}:
            raise ValueError('Invalid job lock mode')
        if service.get('restart', 'no') != 'no' or service.get('owned', False):
            raise ValueError('Jobs cannot restart or be owned services')
    elif {'timeout', 'lock_file', 'lock_mode'} & service.keys():
        raise ValueError('Job settings require job profile')
    network = service.get('network')
    if not isinstance(network, str) or not NETWORK.fullmatch(network) or network in {'host', 'none'}:
        raise ValueError('Services need an explicit non-host network')
    if network not in {'internal','egress'}:raise ValueError('Select the project internal or egress network')
    command = service.get('command', [])
    if not isinstance(command, list) or any(not isinstance(item, str) or not item for item in command):
        raise ValueError('Invalid command')
    entrypoint = service.get('entrypoint')
    if entrypoint is not None and (not isinstance(entrypoint, list) or not entrypoint or any(not isinstance(item, str) or not item for item in entrypoint)):
        raise ValueError('Invalid entrypoint')
    # Limits are optional so an uncapped service stays uncapped, but agent services (LLM CLIs) must be capped.
    cpus, memory, pids = service.get('cpus',1), service.get('memory','512m'), service.get('pids_limit',128)
    if cpus is None or memory is None or pids is None:
        raise ValueError('Agent services must set cpus and memory')
    if cpus is not None and (type(cpus) not in {int, float} or not 0 < cpus <= 8):
        raise ValueError('Invalid cpus')
    if memory is not None and (not isinstance(memory, str) or not MEMORY.fullmatch(memory)):
        raise ValueError('Invalid memory')
    if pids is not None and (type(pids) is not int or not 1 <= pids <= 4096):
        raise ValueError('Invalid pids_limit')
    restart = service.get('restart', 'no' if profile == 'job' else 'unless-stopped')
    if restart not in RESTART:
        raise ValueError('Invalid restart policy')
    capabilities = service.get('cap_add', [])
    if not isinstance(capabilities, list) or set(capabilities) - CAPABILITIES:
        raise ValueError('Capability not allowed')
    env = service.get('env', {})
    if not isinstance(env, dict) or any(not envfile.NAME.fullmatch(key) or not isinstance(value, str) or '\n' in value for key, value in env.items()):
        raise ValueError('Invalid env')
    files = service.get('env_files', [])
    if not isinstance(files, list) or any(not isinstance(item, str) or not item for item in files):
        raise ValueError('Invalid env_files')
    ports = service.get('ports', [])
    if not isinstance(ports, list) or any(not isinstance(item, str) or not LOOPBACK_PORT.fullmatch(item) for item in ports):
        raise ValueError('Only 127.0.0.1 port bindings are allowed')
    if profile in {'agent', 'job'} and ports:
        raise ValueError('Agent services publish no ports')
    wants_socket = service.get('docker_socket', False)
    if type(wants_socket) is not bool:
        raise ValueError('Invalid docker_socket flag')
    if wants_socket:
        raise ValueError('Docker socket access is not allowed for project services')
    user = service.get('user','65532:65532')
    if user is not None and (not isinstance(user, str) or not re.fullmatch(r'[0-9]{1,6}(:[0-9]{1,6})?', user)):
        raise ValueError('Invalid user')
    workdir = service.get('workdir')
    if workdir is not None:
        _path(workdir, 'workdir')
    volumes = [_volume(item,project_id,project_root) for item in service.get('volumes', [])]
    health = service.get('healthcheck')
    if health is not None:
        if not isinstance(health, dict) or set(health) - HEALTH_KEYS or not health.get('command'):
            raise ValueError('Invalid healthcheck')
        if not isinstance(health['command'], list) or any(not isinstance(item, str) or not item or '\n' in item for item in health['command']):
            raise ValueError('Invalid healthcheck command')
        for key in ('interval', 'timeout', 'start_period'):
            if key in health and (not isinstance(health[key], str) or not DURATION.fullmatch(health[key])):
                raise ValueError('Invalid healthcheck ' + key)
        if 'retries' in health and (type(health['retries']) is not int or not 1 <= health['retries'] <= 20):
            raise ValueError('Invalid healthcheck retries')
    stop_timeout = service.get('stop_timeout', 30)
    if type(stop_timeout) is not int or not 1 <= stop_timeout <= 300:
        raise ValueError('Invalid stop_timeout')
    read_only = service.get('read_only', True)
    if type(read_only) is not bool:
        raise ValueError('Invalid read_only flag')
    dependencies=service.get('depends_on',[])
    if not isinstance(dependencies,list) or any(not isinstance(name,str) or not SERVICE_NAME.fullmatch(name) for name in dependencies):raise ValueError('Invalid dependencies')
    if type(service.get('enabled',True)) is not bool:raise ValueError('Invalid enabled flag')
    owned = service.get('owned', False)
    if type(owned) is not bool:
        raise ValueError('Invalid owned flag')
    if owned and service['name'] in RESERVED_APP_RUNTIME_NAMES:
        raise ValueError('App runtime service cannot be an owned side agent')
    return {**service, 'command': command, 'cpus': cpus, 'memory': memory, 'pids_limit': pids, 'restart': restart,
            'cap_add': capabilities, 'env': env, 'env_files': files, 'ports': ports, 'volumes': volumes,
            'entrypoint': entrypoint, 'docker_socket': wants_socket, 'read_only': read_only, 'healthcheck': health,
            'stop_timeout': stop_timeout, 'user': user, 'workdir': workdir, 'owned': owned}


def service_container_name(service,project_id):
    return 'runsub-' + str(uuid.UUID(project_id)) + '-' + service['name']


def service_command(service, project_id, project_root, base=None, process_env=None):
    """Return (docker argv, environment for the docker client). Secret values never appear in argv."""
    spec = validate_service(service, project_id,project_root)
    process_env = os.environ if process_env is None else process_env
    for name in spec['env_files']:
        file=Path(name) if Path(name).is_absolute() else Path(base or project_root)/name
        if not file.resolve().is_relative_to(Path(project_root).resolve()):raise ValueError('Env file outside project')
    values = envfile.load(spec['env_files'], base=base, process_env=process_env)
    lookup = lambda name: process_env.get(name) if name in process_env else values.get(name)
    values.update({key: envfile.interpolate(item, lookup) for key, item in spec['env'].items()})
    args = ['docker', 'run', '--detach', '--pull=never', '--name', service_container_name(spec,project_id),
            '--network', 'runsub-' + project_id + '-' + spec['network'], '--network-alias', spec['name'], '--restart', spec['restart'],
            '--cap-drop=ALL', '--security-opt=no-new-privileges',

            '--label','runsub.project=' + project_id, '--label', 'runsub.service=' + spec['name'], '--label', 'runsub.profile=' + spec['profile']]
    if spec['cpus'] is not None:
        args += ['--cpus', str(spec['cpus'])]
    if spec['memory'] is not None:
        args += ['--memory', spec['memory'], '--memory-swap', spec['memory']]
    if spec['pids_limit'] is not None:
        args += ['--pids-limit', str(spec['pids_limit'])]
    args += ['--stop-timeout', str(spec['stop_timeout'])]
    if spec['healthcheck']:
        health = spec['healthcheck']
        args += ['--health-cmd', shlex.join(health['command'])]
        for key, flag in (('interval', '--health-interval'), ('timeout', '--health-timeout'), ('start_period', '--health-start-period')):
            if key in health:
                args += [flag, health[key]]
        if 'retries' in health:
            args += ['--health-retries', str(health['retries'])]
    for capability in sorted(spec['cap_add']):
        args += ['--cap-add=' + capability]
    if spec['read_only']:
        args += ['--read-only', '--tmpfs', '/tmp:rw,nosuid,size=256m']
    if spec['user']:
        args += ['--user', spec['user']]
    if spec['workdir']:
        args += ['--workdir', spec['workdir']]
    if spec['entrypoint']:
        args += ['--entrypoint', spec['entrypoint'][0]]
    for mount in spec['volumes']:
        args += ['--mount', mount]
    # docker_socket is always rejected in validate_service; never mount a host socket.
    for port in spec['ports']:
        args += ['--publish', port]
    for name in values:
        args += ['--env', name]
    args += [spec['image']] + spec['entrypoint'][1:] + spec['command'] if spec['entrypoint'] else [spec['image']] + spec['command']
    return args, values


def validate_wrap(wrap):
    """Normalise optional top-level wrap observe config, or raise ValueError."""
    if wrap is None:
        return None
    if not isinstance(wrap, dict) or set(wrap) - WRAP_KEYS:
        raise ValueError('Invalid wrap keys')
    project = wrap.get('compose_project')
    prefix = wrap.get('name_prefix')
    if project is not None and (not isinstance(project, str) or not COMPOSE_PROJECT.fullmatch(project)):
        raise ValueError('Invalid wrap compose_project')
    if prefix is not None and (not isinstance(prefix, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}-?', prefix)):
        raise ValueError('Invalid wrap name_prefix')
    if not project and not prefix:
        raise ValueError('wrap requires compose_project or name_prefix')
    host = wrap.get('docker_host')
    if host is not None and (not isinstance(host, str) or not DOCKER_HOST_URI.fullmatch(host)):
        raise ValueError('Invalid wrap docker_host')
    mutate = wrap.get('mutate', False)
    if type(mutate) is not bool:
        raise ValueError('Invalid wrap mutate flag')
    return {'compose_project': project, 'name_prefix': prefix, 'docker_host': host, 'mutate': mutate}


def controller_services(config, project_root):
    """Translate repository paths into the controller's mounted repository."""
    source = Path(config.get('project_root', project_root))
    target = Path(project_root)

    def translate(value):
        path = Path(value)
        if path.is_absolute() and path.is_relative_to(source):
            return str(target / path.relative_to(source))
        return value

    services = []
    for entry in config.get('services', []):
        entry = dict(entry)
        entry['volumes'] = [{**volume, 'src': translate(volume['src'])}
                            if volume.get('type') == 'bind' else dict(volume)
                            for volume in entry.get('volumes', [])]
        entry['env_files'] = [translate(item) for item in entry.get('env_files', [])]
        if 'lock_file' in entry:
            entry['lock_file'] = translate(entry['lock_file'])
            if not Path(entry['lock_file']).is_relative_to(target):
                raise ValueError('Job lock must stay inside the mounted project')
        services.append(entry)
    return {**config, 'project_root': str(target), 'services': services}


def validate_services(config):
    project_id = str(uuid.UUID(config['project_id']))
    project_root = config.get('project_root','/project')
    if config.get('allow_docker_socket'):
        raise ValueError('Docker socket access is not allowed for project services')
    validate_wrap(config.get('wrap'))
    services=config.get('services',[])
    if not isinstance(services,list) or len(services)>100:raise ValueError('Invalid service list')
    for service in services:
        validate_service(service,project_id,project_root)
        if service['network']=='egress' and not config.get('allow_egress',False):raise ValueError('Project egress is not approved locally')
    names=[service['name'] for service in services]
    if len(set(names))!=len(names):raise ValueError('Duplicate service name')
    graph={service['name']:service.get('depends_on',[]) for service in services}
    visited=set()
    def visit(name,chain):
        if name not in graph:raise ValueError('Unknown dependency')
        if name in chain:raise ValueError('Dependency cycle')
        if name in visited:return
        for dependency in graph[name]:visit(dependency,chain|{name})
        visited.add(name)
    for name in graph:visit(name,set())
    return services
