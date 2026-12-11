"""Local, project-scoped service lifecycle. No control-plane dependency or host socket.

Phase 0 wrap: optional read-only observation of an external Compose stack. Mutating
docker calls always use the process DOCKER_HOST (project DinD). Observe-only host
targeting uses wrap.docker_host or RUNSUB_OBSERVE_DOCKER_HOST and never stop/start/rm.

Phase 3: project-scoped deploy recreates labelled siblings in depends_on order with
digest pull, health-gated rollback, and a local idle/busy/failed status. Loopback HTTP
wrapping this primitive lives in deploy_api (127.0.0.1 + shared secret); workloads never
receive the socket, secret, or listen route.

Side-admin boundary: mutate paths (deploy_project, deploy serve, start/stop/restart,
reconcile, rollback) only touch services with local ``owned: true``. Reserved app
runtime names (web/db/nginx) are always refused; labels and request ``names`` cannot
grant ownership.
"""
import fcntl
import hashlib
import json
import os
import subprocess
import time
from contextlib import contextmanager
from . import profiles

CLIENT_ENV={'PATH','HOME','DOCKER_HOST','DOCKER_CONFIG','XDG_RUNTIME_DIR'}
# Proxy/routing vars must not ride on the docker CLI process env: with DOCKER_HOST=tcp://…
# Go's HTTP transport can honor them and redirect mutate traffic off the project engine.
PROXY_ENV={
    'HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY',
    'http_proxy','https_proxy','all_proxy','no_proxy',
}
# Keys that affect CLI routing/transport; workload values go to the container via --env NAME=value.
CLI_ROUTING_ENV=CLIENT_ENV|PROXY_ENV
FORBIDDEN_ENV={'RUNSUB_RUNNER_TOKEN','RUNSUB_ENVIRONMENT_TOKEN'}
COMPOSE_PROJECT_LABEL='com.docker.compose.project'
COMPOSE_SERVICE_LABEL='com.docker.compose.service'
DEPLOY_STATUSES=frozenset({'idle','busy','failed'})


class DeployBusy(RuntimeError):
    """Another project deploy holds the exclusive lock (409-equivalent)."""


def docker(args,env=None):
    return subprocess.run(args,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120,check=False)


class Supervisor:
    def __init__(self,config,state,run=docker,process_env=None,clock=time.monotonic):
        self.project_id=state.project_id
        if config['project_id']!=self.project_id:raise ValueError('Project identity mismatch')
        self.config=config;self.state=state;self.services=profiles.validate_services(config)
        self.root=config.get('project_root','/project');self.run=run;self.clock=clock
        self.environment=dict(os.environ if process_env is None else process_env)
        self.wrap=profiles.validate_wrap(config.get('wrap'))
        host=None
        if self.wrap and self.wrap.get('docker_host'):
            host=self.wrap['docker_host']
        elif self.environment.get('RUNSUB_OBSERVE_DOCKER_HOST'):
            host=self.environment['RUNSUB_OBSERVE_DOCKER_HOST']
            if not profiles.DOCKER_HOST_URI.fullmatch(host):
                raise ValueError('Invalid RUNSUB_OBSERVE_DOCKER_HOST')
        self.observe_docker_host=host
        self.failures={};self.retry_at={}
        with state.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS service_overrides(name TEXT PRIMARY KEY,enabled INTEGER NOT NULL CHECK(enabled IN(0,1)));
                CREATE TABLE IF NOT EXISTS service_good(name TEXT PRIMARY KEY,definition TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS service_status(name TEXT PRIMARY KEY,status TEXT NOT NULL,health TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deploy_state(
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    status TEXT NOT NULL CHECK(status IN('idle','busy','failed')),
                    updated_at REAL NOT NULL,
                    detail TEXT NOT NULL DEFAULT '');''')
            db.execute(
                "INSERT OR IGNORE INTO deploy_state(id,status,updated_at,detail) VALUES(1,'idle',?, '')",
                (time.time(),),
            )

    def container(self,name):
        return profiles.service_container_name({'name':name},self.project_id)

    def enabled(self,name):
        spec=next(service for service in self.services if service['name']==name)
        with self.state.db() as db:
            row=db.execute('SELECT enabled FROM service_overrides WHERE name=?',(name,)).fetchone()
        return bool(row[0]) if row else spec.get('enabled',True)

    def set_enabled(self,name,value):
        if name not in {service['name'] for service in self.services}:raise ValueError('Unknown service')
        with self.state.db() as db:
            db.execute('INSERT INTO service_overrides VALUES(?,?) ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled',(name,int(value)))

    def command(self,service):
        args,values=profiles.service_command(service,self.project_id,self.root,base=self.root,process_env=self.environment)
        if FORBIDDEN_ENV & values.keys():raise ValueError('Control credentials cannot enter a workload')
        fingerprint=hashlib.sha256(json.dumps({'argv':args,'environment':values},sort_keys=True).encode()).hexdigest()
        at=args.index('--network')
        args[at:at]=['--label','runsub.fingerprint='+fingerprint]
        # Workload env is copied into the docker CLI process so bare `--env NAME` works,
        # but CLI routing keys (DOCKER_HOST, HTTP_PROXY, …) must never redirect the CLI away
        # from the project engine. Container values for those keys use `--env NAME=value`.
        client=self._client_env(for_observe=False)
        environment=dict(client)
        for key,value in values.items():
            if key in CLI_ROUTING_ENV:
                self._env_flag_set(args,key,value)
            else:
                environment[key]=value
        return args,self._pin_mutate_env(environment),fingerprint

    @staticmethod
    def _env_flag_set(args,key,value):
        """Replace bare `--env KEY` with `--env KEY=value` so the container gets KEY without CLI pickup."""
        if not isinstance(value,str) or '\n' in value or '\x00' in value:
            raise ValueError('Invalid environment value for ' + key)
        for index,item in enumerate(args):
            if item=='--env' and index+1<len(args) and args[index+1]==key:
                args[index+1]=key+'='+value
                return
            if item.startswith('--env=') and item[6:].split('=',1)[0]==key:
                args[index]='--env='+key+'='+value
                return
        args+=['--env',key+'='+value]

    def _client_env(self,for_observe=False):
        """Docker client env for inspect/ps/mutate. Never carries proxy or observe-host overrides."""
        environment={key:value for key,value in self.environment.items() if key in CLIENT_ENV}
        # Process-level proxies must not ride along either (subprocess env replaces os.environ).
        if for_observe and self.observe_docker_host:
            environment=dict(environment)
            environment['DOCKER_HOST']=self.observe_docker_host
        return environment

    def _pin_mutate_env(self,environment):
        """Keep DinD DOCKER_HOST; drop every proxy/routing key from the CLI process env."""
        pinned={key:value for key,value in environment.items() if key not in PROXY_ENV}
        client=self._client_env(for_observe=False)
        for key in CLIENT_ENV:
            if key in client:
                pinned[key]=client[key]
            else:
                pinned.pop(key,None)
        for key in PROXY_ENV:
            pinned.pop(key,None)
        return pinned

    def _mutate(self,args):
        """Project-engine mutations only. Never redirects to observe docker_host."""
        if not args or args[0]!='docker':
            raise ValueError('Mutations must use the docker CLI')
        # Observe host and proxies are intentionally omitted from mutate env.
        return self.run(args,self._pin_mutate_env(self._client_env(for_observe=False)))

    def _run_create(self,args,environment):
        """docker run for a project service: pin mutate client routing after workload env merge."""
        return self.run(args,self._pin_mutate_env(environment))

    def _inspect_states(self,names,for_observe=False):
        if not names:return []
        inspection=self.run(['docker','inspect',*names],self._client_env(for_observe=for_observe))
        if inspection.returncode:raise RuntimeError('Project inspection unavailable')
        return json.loads(inspection.stdout)

    def _state_from_inspect(self,item,source,fingerprint=None):
        state=item.get('State',{})
        return {
            'status':state.get('Status','unknown'),
            'health':state.get('Health',{}).get('Status','none'),
            'fingerprint':fingerprint,
            'source':source,
            'container':(item.get('Name') or '').lstrip('/') or None,
        }

    def _observe_owned(self):
        prefix='runsub-'+self.project_id+'-'
        listing=self.run(
            ['docker','ps','--all','--filter','label=runsub.project='+self.project_id,'--filter','label=runsub.service','--format','{{.Names}}'],
            self._client_env(for_observe=False),
        )
        if listing.returncode:raise RuntimeError('Project engine unavailable')
        names=listing.stdout.decode().split()
        if any(not name.startswith(prefix) for name in names):raise ValueError('Mismatched project container')
        if not names:return {}
        found={}
        for item in self._inspect_states(names,for_observe=False):
            labels=item.get('Config',{}).get('Labels') or {}
            if labels.get('runsub.project')!=self.project_id:continue
            name=labels.get('runsub.service')
            if not name or not profiles.SERVICE_NAME.fullmatch(name):continue
            found[name]=self._state_from_inspect(item,'owned',labels.get('runsub.fingerprint'))
        return found

    def _observe_wrap(self):
        """Map declared service ids to external Compose containers. Read-only; no mutate env."""
        if not self.wrap:return {}
        declared={service['name'] for service in self.services}
        project=self.wrap.get('compose_project')
        prefix=self.wrap.get('name_prefix')
        found={}
        if project:
            listing=self.run(
                ['docker','ps','--all','--filter','label='+COMPOSE_PROJECT_LABEL+'='+project,'--format','{{.Names}}'],
                self._client_env(for_observe=True),
            )
            if listing.returncode:raise RuntimeError('Wrap observe engine unavailable')
            names=listing.stdout.decode().split()
            if not names:return {}
            for item in self._inspect_states(names,for_observe=True):
                labels=item.get('Config',{}).get('Labels') or {}
                if labels.get(COMPOSE_PROJECT_LABEL)!=project:continue
                name=labels.get(COMPOSE_SERVICE_LABEL)
                if name not in declared:continue
                # Owned runsub containers win when both engines report the same id.
                found[name]=self._state_from_inspect(item,'wrap')
            return found
        # name_prefix path: prefer exact `{prefix}{service}`, else Compose default `{prefix}{service}-N`.
        listing=self.run(['docker','ps','--all','--format','{{.Names}}'],self._client_env(for_observe=True))
        if listing.returncode:raise RuntimeError('Wrap observe engine unavailable')
        present=set(listing.stdout.decode().split())
        inspect_names=[]
        for name in declared:
            exact=prefix+name
            if exact in present:
                inspect_names.append(exact)
                continue
            # Compose default container name: project-service-replica
            matches=sorted(item for item in present if item==exact or item.startswith(exact+'-'))
            if matches:
                inspect_names.append(matches[0])
        if not inspect_names:return {}
        for item in self._inspect_states(inspect_names,for_observe=True):
            labels=item.get('Config',{}).get('Labels') or {}
            name=labels.get(COMPOSE_SERVICE_LABEL)
            container=(item.get('Name') or '').lstrip('/')
            if name not in declared:
                # Fall back to stripping prefix when Compose service label is absent.
                if prefix and container.startswith(prefix):
                    stripped=container[len(prefix):]
                    if stripped in declared:
                        name=stripped
                    elif '-' in stripped and stripped.rsplit('-',1)[-1].isdigit():
                        base=stripped.rsplit('-',1)[0]
                        name=base if base in declared else None
                    else:
                        name=None
                else:
                    name=None
            if name not in declared:continue
            found[name]=self._state_from_inspect(item,'wrap')
        return found

    def observe(self):
        found=self._observe_owned()
        if self.wrap:
            for name,current in self._observe_wrap().items():
                found.setdefault(name,current)
        return found

    def network_and_volumes(self):
        for kind in {'internal'}|({ 'egress'} if self.config.get('allow_egress') else set()):
            name='runsub-'+self.project_id+'-'+kind
            result=self._mutate(['docker','network','inspect',name])
            if result.returncode:
                args=['docker','network','create','--label','runsub.project='+self.project_id]
                if kind=='internal':args+=['--internal']
                if self._mutate(args+[name]).returncode:raise RuntimeError('Project network creation failed')
            else:
                if any((item.get('Labels') or {}).get('runsub.project')!=self.project_id for item in json.loads(result.stdout)):raise ValueError('Network belongs to another project')
        for service in self.services:
            for volume in service.get('volumes',[]):
                if volume.get('type')!='volume':continue
                name='runsub-'+self.project_id+'-'+volume['name']
                result=self._mutate(['docker','volume','inspect',name])
                if result.returncode:
                    if self._mutate(['docker','volume','create','--label','runsub.project='+self.project_id,name]).returncode:raise RuntimeError('Project volume creation failed')
                elif any((item.get('Labels') or {}).get('runsub.project')!=self.project_id for item in json.loads(result.stdout)):raise ValueError('Volume belongs to another project')

    def health_ready(self,name,timeout=60):
        deadline=self.clock()+timeout
        while True:
            observed=self.observe().get(name)
            if observed and observed['status']=='running' and observed['health'] in {'none','healthy'}:return True
            if self.clock()>=deadline:return False
            time.sleep(1)

    def image_ready(self,image,*,allow_pull=None):
        if not isinstance(image,str) or not profiles.DIGEST.fullmatch(image):
            raise ValueError('Refuse tag-only image; use an approved digest-pinned image')
        if not self._mutate(['docker','image','inspect',image]).returncode:return True
        pull=self.config.get('allow_image_pull',False) if allow_pull is None else bool(allow_pull)
        if not pull:return False
        return self._mutate(['docker','pull',image]).returncode==0

    def owned_side_agents(self):
        """Local positive allowlist: services.json ``owned: true`` (never web/db/nginx)."""
        return {service['name'] for service in self.services if service.get('owned') and service.get('profile') != 'job'}

    def require_owned_side_agent(self,name):
        """Raise before any Docker mutate when the target is not a local side agent."""
        if name in profiles.RESERVED_APP_RUNTIME_NAMES:
            raise ValueError('Refusing to mutate app runtime service')
        if name not in self.owned_side_agents():
            raise ValueError('Service is not an owned side agent')

    def start(self,service):
        if self.wrap and not self.wrap.get('mutate',False):
            raise ValueError('Wrap observe mode refuses to create containers')
        spec=profiles.validate_service(service,self.project_id,self.root)
        self.require_owned_side_agent(spec['name'])
        if not self.image_ready(spec['image']):return False
        args,environment,_=self.command(service)
        if self._run_create(args,environment).returncode:return False
        return self.health_ready(service['name'],self.config.get('health_timeout',60))

    def _owned_container(self,name,*,missing_ok=False):
        """Return container name only when live labels match this project+service.

        Name prefix alone is not ownership: refuse stop/rm when runsub.project /
        runsub.service labels are missing or foreign. Local ``owned: true`` is a
        separate gate (require_owned_side_agent / validate_deploy_args) on public
        mutate paths; reserved app runtime names are never stopped here either.
        """
        if name in profiles.RESERVED_APP_RUNTIME_NAMES:
            raise ValueError('Refusing to mutate app runtime service')
        target=self.container(name)
        if not target.startswith('runsub-'+self.project_id+'-'):
            raise ValueError('Refusing to mutate non-project container')
        inspection=self._mutate(['docker','inspect',target])
        if inspection.returncode:
            if missing_ok:
                return None
            raise ValueError('Project container unavailable')
        try:
            items=json.loads(inspection.stdout or b'[]')
        except (TypeError, json.JSONDecodeError):
            items=[]
        if not items:
            if missing_ok:
                return None
            raise ValueError('Project container unavailable')
        labels=(items[0].get('Config') or {}).get('Labels') or {}
        if labels.get('runsub.project')!=self.project_id:
            raise ValueError('Refusing to mutate container owned by another project')
        if labels.get('runsub.service')!=name:
            raise ValueError('Refusing to mutate mismatched project service')
        return target

    def _stop_owned(self,name,*,missing_ok=True):
        target=self._owned_container(name,missing_ok=missing_ok)
        if target is None:
            return True
        return self._mutate(['docker','stop',target]).returncode==0

    def _stop_rm_owned(self,name,*,missing_ok=True):
        target=self._owned_container(name,missing_ok=missing_ok)
        if target is None:
            return True
        self._mutate(['docker','stop',target])
        return self._mutate(['docker','rm',target]).returncode==0

    def stop(self,name):
        if name not in {service['name'] for service in self.services}:raise ValueError('Unknown service')
        if self.wrap and not self.wrap.get('mutate',False):
            # Persist disable locally; never stop a foreign wrap container.
            self.set_enabled(name,False)
            return True
        self.require_owned_side_agent(name)
        self.set_enabled(name,False)
        return self._stop_owned(name,missing_ok=True)

    def resume(self,name):
        if name not in {service['name'] for service in self.services}:raise ValueError('Unknown service')
        self.require_owned_side_agent(name)
        self.set_enabled(name,True)

    def deploy(self,service):
        """Update only this owned side agent; restore the last healthy image on failure."""
        if self.wrap and not self.wrap.get('mutate',False):
            raise ValueError('Wrap observe mode refuses to deploy containers')
        name=service['name']
        self.require_owned_side_agent(name)
        with self.state.db() as db:row=db.execute('SELECT definition FROM service_good WHERE name=?',(name,)).fetchone()
        if not self.image_ready(service['image']):return False
        if not self._stop_rm_owned(name,missing_ok=True):
            return False
        if self.start(service):return True
        self._stop_rm_owned(name,missing_ok=True)
        if row:self.start(json.loads(row[0]))
        return False

    def deploy_lock_path(self):
        return self.state.path+'.deploy.lock'

    def deploy_status(self):
        with self.state.db() as db:
            row=db.execute('SELECT status,updated_at,detail FROM deploy_state WHERE id=1').fetchone()
        if not row:
            return {'status':'idle','updated_at':None,'detail':''}
        status,updated_at,detail=row[0],row[1],row[2] or ''
        if status!='busy':
            return {'status':status,'updated_at':updated_at,'detail':detail}
        # Hold the lock across recheck+write so we never overwrite a live deploy's busy.
        # DeployBusy → another holder is active; report busy without writing.
        try:
            with self._exclusive_deploy_lock():
                with self.state.db() as db:
                    row=db.execute('SELECT status,updated_at,detail FROM deploy_state WHERE id=1').fetchone()
                if not row:
                    return {'status':'idle','updated_at':None,'detail':''}
                if row[0]!='busy':
                    return {'status':row[0],'updated_at':row[1],'detail':row[2] or ''}
                detail='stale busy cleared after crash'
                self._set_deploy_status('failed',detail)
                with self.state.db() as db:
                    row=db.execute('SELECT status,updated_at,detail FROM deploy_state WHERE id=1').fetchone()
                return {'status':row[0],'updated_at':row[1],'detail':row[2] or ''}
        except DeployBusy:
            return {'status':'busy','updated_at':updated_at,'detail':detail}

    def _set_deploy_status(self,status,detail=''):
        if status not in DEPLOY_STATUSES:
            raise ValueError('Invalid deploy status')
        with self.state.db() as db:
            db.execute(
                'INSERT INTO deploy_state(id,status,updated_at,detail) VALUES(1,?,?,?) '
                'ON CONFLICT(id) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at,detail=excluded.detail',
                (status,time.time(),detail or ''),
            )

    @contextmanager
    def _exclusive_deploy_lock(self,handle=None):
        # Optional pre-held handle lets the loopback API reserve the lock before 202.
        if handle is not None:
            yield handle
            return
        with open(self.deploy_lock_path(),'w') as owned:
            try:
                fcntl.flock(owned,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise DeployBusy('Project deploy already running') from error
            try:
                yield owned
            finally:
                fcntl.flock(owned,fcntl.LOCK_UN)

    def _ordered_services(self):
        by_name={service['name']:service for service in self.services}
        ordered=[];visited=set()
        def visit(name):
            if name in visited:return
            for dependency in by_name[name].get('depends_on',[]):visit(dependency)
            visited.add(name);ordered.append(by_name[name])
        for name in by_name:visit(name)
        return ordered

    def _load_service_good(self,name):
        with self.state.db() as db:
            row=db.execute('SELECT definition FROM service_good WHERE name=?',(name,)).fetchone()
        return json.loads(row[0]) if row else None

    def _save_service_good(self,service):
        with self.state.db() as db:
            db.execute(
                'INSERT INTO service_good VALUES(?,?) ON CONFLICT(name) DO UPDATE SET definition=excluded.definition',
                (service['name'],json.dumps(service)),
            )

    def _rollback_switched(self,names,snapshots,outcomes):
        """Restore each switched sibling; never abort the rest on one failure."""
        for prior in reversed(list(names)):
            try:
                restored=self._restore_service_good(snapshots.get(prior))
            except Exception:
                restored=False
            outcomes.append(('rollback',prior,restored))

    def _restore_service_good(self,definition):
        """Recreate an owned side agent from a prior good definition (labelled siblings only)."""
        if not definition:
            return False
        name=definition['name']
        self.require_owned_side_agent(name)
        if not self._stop_rm_owned(name,missing_ok=True):
            return False
        if not self.start(definition):
            return False
        self._save_service_good(definition)
        return True

    def validate_deploy_args(self,names=None,skip=None):
        """Refuse wrap observe, app runtime ids, and non-owned targets before lock/status change.

        Positive local authorization: only services.json entries with ``owned: true``
        may be selected. Reserved app runtime names (web/db/nginx) are always refused.
        Omitted names resolve to the owned side-agent set (fail closed when empty).
        """
        if self.wrap and not self.wrap.get('mutate',False):
            raise ValueError('Wrap observe mode refuses to deploy containers')
        known={service['name'] for service in self.services}
        owned=self.owned_side_agents()
        skip_set=set(skip or ())
        if skip_set-known:
            raise ValueError('Unknown service in skip list')
        if names is not None:
            name_set=set(names)
            if not name_set:
                raise ValueError('Empty service allowlist')
            if name_set-known:
                raise ValueError('Unknown service')
            reserved=name_set&profiles.RESERVED_APP_RUNTIME_NAMES
            if reserved:
                raise ValueError('Refusing to mutate app runtime service')
            if name_set-owned:
                raise ValueError('Service is not an owned side agent')
        else:
            if not owned:
                raise ValueError('No owned side agents configured')
            name_set=None
        return name_set,skip_set

    def deploy_project(self,names=None,skip=None,*,pull=None,lock_handle=None):
        """Pull digests and recreate owned side agents only (never web/db/nginx).

        Walks enabled owned services in depends_on order (optional allowlist / skip),
        health-gates each recreate, and on mid-batch failure rolls already-switched
        services back to their pre-deploy service_good snapshots. Status is
        idle/busy/failed with an exclusive file lock (crash clears stale busy).
        Pass lock_handle when the caller already holds the deploy lock (HTTP 202 path).
        Does not expand depends_on into non-owned app services.
        """
        name_set,skip_set=self.validate_deploy_args(names=names,skip=skip)
        owned=self.owned_side_agents()
        with self._exclusive_deploy_lock(handle=lock_handle):
            current=self.deploy_status()
            if current['status']=='busy':
                # Holding the lock ourselves: deploy_status will not auto-clear.
                self._set_deploy_status('failed','stale busy cleared after crash')
            self._set_deploy_status('busy','')
            outcomes=[]
            switched=[]
            snapshots={}
            in_flight=None
            try:
                self.network_and_volumes()
                targets=[]
                for service in self._ordered_services():
                    name=service['name']
                    if name not in owned:
                        continue
                    if name in skip_set:
                        continue
                    if name_set is not None and name not in name_set:
                        continue
                    if not self.enabled(name):
                        continue
                    targets.append(service)
                allow_pull=self.config.get('allow_image_pull',False) if pull is None else bool(pull)
                for service in targets:
                    image=service['image']
                    if not self.image_ready(image,allow_pull=allow_pull):
                        detail='image unavailable for '+service['name']
                        self._set_deploy_status('failed',detail)
                        return {'ok':False,'status':'failed','outcomes':outcomes,'detail':detail}
                    outcomes.append(('pull',service['name'],True))
                snapshots={service['name']:self._load_service_good(service['name']) for service in targets}
                for service in targets:
                    name=service['name']
                    in_flight=name
                    ok=self.deploy(service)
                    outcomes.append(('deploy',name,ok))
                    if not ok:
                        detail='health-gated deploy failed for '+name
                        try:
                            self._rollback_switched(switched,snapshots,outcomes)
                        finally:
                            self._set_deploy_status('failed',detail)
                        return {'ok':False,'status':'failed','outcomes':outcomes,'detail':detail}
                    switched.append(name)
                    in_flight=None
                    self._save_service_good(service)
                    self.failures.pop(name,None)
                    self.retry_at.pop(name,None)
                self._persist_status()
                self._set_deploy_status('idle','')
                return {'ok':True,'status':'idle','outcomes':outcomes,'detail':''}
            except DeployBusy:
                raise
            except Exception as error:
                # Health-False path returns above; exceptions must still restore snapshots.
                rollback_names=list(switched)
                if in_flight and in_flight not in rollback_names:
                    rollback_names.append(in_flight)
                    outcomes.append(('deploy',in_flight,False))
                detail=str(error)[:200]
                try:
                    if rollback_names:
                        self._rollback_switched(rollback_names,snapshots,outcomes)
                except Exception:
                    pass  # per-sibling failures already recorded; never block status clear
                # Always clear busy even if rollback raised (do not rely on bare raise).
                self._set_deploy_status('failed',detail)
                raise error

    def _persist_status(self):
        with self.state.db() as db:
            for name,current in self.status().items():
                db.execute('INSERT INTO service_status VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status,health=excluded.health',(name,current['status'],current['health']))

    def reconcile(self):
        # Wrap default is status-only: report health for foreign Compose containers, never mutate them.
        if self.wrap and not self.wrap.get('mutate',False):
            self._persist_status()
            return []
        # Share the deploy lock so reconcile cannot interleave with deploy_project.
        try:
            with self._exclusive_deploy_lock():
                return self._reconcile_mutate()
        except DeployBusy:
            return []

    def _reconcile_mutate(self):
        self.network_and_volumes()
        observed=self.observe()
        ordered=self._ordered_services()
        owned=self.owned_side_agents()
        outcomes=[]
        for service in ordered:
            name=service['name'];current=observed.get(name)
            if name not in owned:
                # Observed app stubs / non-owned ids: never create/stop/restart.
                continue
            if not self.enabled(name):
                # Never stop wrap-sourced containers; only project-owned runsub-* names.
                if current and current['status']=='running' and current.get('source')!='wrap':
                    outcomes.append(('stop',name,self._stop_owned(name,missing_ok=True)))
                continue
            if self.retry_at.get(name,0)>self.clock():continue
            # depends_on may name external app services: health/reachability only, never expand mutate.
            if any(not self.enabled(dep) or not self.health_ready(dep,self.config.get('health_timeout',60)) for dep in service.get('depends_on',[])):continue
            _,_,fingerprint=self.command(service)
            action=None
            if current and current.get('source')=='wrap':
                # Foreign container is visible but not owned; do not deploy/restart it.
                continue
            if not current:action='create';ok=self.start(service)
            elif current['fingerprint']!=fingerprint:action='deploy';ok=self.deploy(service)
            elif current['status']!='running':
                target=self._owned_container(name,missing_ok=True)
                action='start'
                ok=bool(target) and self._mutate(['docker','start',target]).returncode==0 and self.health_ready(name)
            elif current['health']=='unhealthy':
                target=self._owned_container(name,missing_ok=False)
                action='restart'
                ok=self._mutate(['docker','restart',target]).returncode==0 and self.health_ready(name)
            else:continue
            outcomes.append((action,name,ok))
            if ok:
                self.failures.pop(name,None);self.retry_at.pop(name,None)
                with self.state.db() as db:db.execute('INSERT INTO service_good VALUES(?,?) ON CONFLICT(name) DO UPDATE SET definition=excluded.definition',(name,json.dumps(service)))
            else:
                self.failures[name]=self.failures.get(name,0)+1
                self.retry_at[name]=self.clock()+min(300,2**min(self.failures[name],8))
        # Former side agents removed from services.json: stop labelled siblings only.
        # Never touch wrap-sourced or reserved app runtime names. Data volumes stay.
        declared={service['name'] for service in self.services}
        for name in set(observed)-declared:
            if observed[name].get('source')=='wrap':continue
            if name in profiles.RESERVED_APP_RUNTIME_NAMES:continue
            if observed[name]['status']=='running':
                try:
                    outcomes.append(('stop',name,self._stop_owned(name,missing_ok=True)))
                except ValueError:
                    outcomes.append(('stop',name,False))
        self._persist_status()
        return outcomes

    def status(self):
        observed=self.observe()
        return {service['name']:{'enabled':self.enabled(service['name']),**observed.get(service['name'],{'status':'missing','health':'none'})} for service in self.services}
