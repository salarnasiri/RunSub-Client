"""Local, project-scoped service lifecycle. No control-plane dependency or host socket."""
import hashlib
import json
import os
import subprocess
import time
from . import profiles

CLIENT_ENV={'PATH','HOME','DOCKER_HOST','DOCKER_CONFIG','XDG_RUNTIME_DIR'}
FORBIDDEN_ENV={'RUNSUB_RUNNER_TOKEN','RUNSUB_ENVIRONMENT_TOKEN'}


def docker(args,env=None):
    return subprocess.run(args,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120,check=False)


class Supervisor:
    def __init__(self,config,state,run=docker,process_env=None,clock=time.monotonic):
        self.project_id=state.project_id
        if config['project_id']!=self.project_id:raise ValueError('Project identity mismatch')
        self.config=config;self.state=state;self.services=profiles.validate_services(config)
        self.root=config.get('project_root','/project');self.run=run;self.clock=clock
        self.environment=dict(os.environ if process_env is None else process_env)
        self.failures={};self.retry_at={}
        with state.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS service_overrides(name TEXT PRIMARY KEY,enabled INTEGER NOT NULL CHECK(enabled IN(0,1)));
                CREATE TABLE IF NOT EXISTS service_good(name TEXT PRIMARY KEY,definition TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS service_status(name TEXT PRIMARY KEY,status TEXT NOT NULL,health TEXT NOT NULL);''')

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
        environment={key:value for key,value in self.environment.items() if key in CLIENT_ENV}
        environment.update(values)
        return args,environment,fingerprint

    def observe(self):
        prefix='runsub-'+self.project_id+'-'
        listing=self.run(['docker','ps','--all','--filter','label=runsub.project='+self.project_id,'--filter','label=runsub.service','--format','{{.Names}}'])
        if listing.returncode:raise RuntimeError('Project engine unavailable')
        names=listing.stdout.decode().split()
        if any(not name.startswith(prefix) for name in names):raise ValueError('Mismatched project container')
        if not names:return {}
        inspection=self.run(['docker','inspect',*names])
        if inspection.returncode:raise RuntimeError('Project inspection unavailable')
        found={}
        for item in json.loads(inspection.stdout):
            labels=item.get('Config',{}).get('Labels') or {}
            if labels.get('runsub.project')!=self.project_id:continue
            name=labels.get('runsub.service')
            if not name or not profiles.SERVICE_NAME.fullmatch(name):continue
            state=item.get('State',{})
            found[name]={'status':state.get('Status','unknown'),'health':state.get('Health',{}).get('Status','none'),'fingerprint':labels.get('runsub.fingerprint')}
        return found

    def network_and_volumes(self):
        for kind in {'internal'}|({ 'egress'} if self.config.get('allow_egress') else set()):
            name='runsub-'+self.project_id+'-'+kind
            result=self.run(['docker','network','inspect',name])
            if result.returncode:
                args=['docker','network','create','--label','runsub.project='+self.project_id]
                if kind=='internal':args+=['--internal']
                if self.run(args+[name]).returncode:raise RuntimeError('Project network creation failed')
            else:
                if any((item.get('Labels') or {}).get('runsub.project')!=self.project_id for item in json.loads(result.stdout)):raise ValueError('Network belongs to another project')
        for service in self.services:
            for volume in service.get('volumes',[]):
                if volume.get('type')!='volume':continue
                name='runsub-'+self.project_id+'-'+volume['name']
                result=self.run(['docker','volume','inspect',name])
                if result.returncode:
                    if self.run(['docker','volume','create','--label','runsub.project='+self.project_id,name]).returncode:raise RuntimeError('Project volume creation failed')
                elif any((item.get('Labels') or {}).get('runsub.project')!=self.project_id for item in json.loads(result.stdout)):raise ValueError('Volume belongs to another project')

    def health_ready(self,name,timeout=60):
        deadline=self.clock()+timeout
        while True:
            observed=self.observe().get(name)
            if observed and observed['status']=='running' and observed['health'] in {'none','healthy'}:return True
            if self.clock()>=deadline:return False
            time.sleep(1)

    def image_ready(self,image):
        if not self.run(['docker','image','inspect',image]).returncode:return True
        if not self.config.get('allow_image_pull',False):return False
        return self.run(['docker','pull',image]).returncode==0

    def start(self,service):
        spec=profiles.validate_service(service,self.project_id,self.root)
        if not self.image_ready(spec['image']):return False
        args,environment,_=self.command(service)
        if self.run(args,environment).returncode:return False
        return self.health_ready(service['name'],self.config.get('health_timeout',60))

    def stop(self,name):
        if name not in {service['name'] for service in self.services}:raise ValueError('Unknown service')
        self.set_enabled(name,False)
        return self.run(['docker','stop',self.container(name)]).returncode==0

    def resume(self,name):
        self.set_enabled(name,True)

    def deploy(self,service):
        """Update only this declared project service; restore the last healthy image on failure."""
        name=service['name']
        with self.state.db() as db:row=db.execute('SELECT definition FROM service_good WHERE name=?',(name,)).fetchone()
        if not self.image_ready(service['image']):return False
        self.run(['docker','stop',self.container(name)])
        if self.run(['docker','rm',self.container(name)]).returncode:return False
        if self.start(service):return True
        self.run(['docker','stop',self.container(name)])
        self.run(['docker','rm',self.container(name)])
        if row:self.start(json.loads(row[0]))
        return False

    def reconcile(self):
        self.network_and_volumes()
        observed=self.observe();by_name={service['name']:service for service in self.services}
        ordered=[];visited=set()
        def visit(name):
            if name in visited:return
            for dependency in by_name[name].get('depends_on',[]):visit(dependency)
            visited.add(name);ordered.append(by_name[name])
        for name in by_name:visit(name)
        outcomes=[]
        for service in ordered:
            name=service['name'];current=observed.get(name)
            if not self.enabled(name):
                if current and current['status']=='running':outcomes.append(('stop',name,self.run(['docker','stop',self.container(name)]).returncode==0))
                continue
            if self.retry_at.get(name,0)>self.clock():continue
            if any(not self.enabled(dep) or not self.health_ready(dep,self.config.get('health_timeout',60)) for dep in service.get('depends_on',[])):continue
            _,_,fingerprint=self.command(service)
            action=None
            if not current:action='create';ok=self.start(service)
            elif current['fingerprint']!=fingerprint:action='deploy';ok=self.deploy(service)
            elif current['status']!='running':action='start';ok=self.run(['docker','start',self.container(name)]).returncode==0 and self.health_ready(name)
            elif current['health']=='unhealthy':action='restart';ok=self.run(['docker','restart',self.container(name)]).returncode==0 and self.health_ready(name)
            else:continue
            outcomes.append((action,name,ok))
            if ok:
                self.failures.pop(name,None);self.retry_at.pop(name,None)
                with self.state.db() as db:db.execute('INSERT INTO service_good VALUES(?,?) ON CONFLICT(name) DO UPDATE SET definition=excluded.definition',(name,json.dumps(service)))
            else:
                self.failures[name]=self.failures.get(name,0)+1
                self.retry_at[name]=self.clock()+min(300,2**min(self.failures[name],8))
        # Removed declarations are stopped gracefully. Data volumes are never deleted.
        for name in set(observed)-set(by_name):
            if observed[name]['status']=='running':outcomes.append(('stop',name,self.run(['docker','stop',self.container(name)]).returncode==0))
        with self.state.db() as db:
            for name,current in self.status().items():
                db.execute('INSERT INTO service_status VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status,health=excluded.health',(name,current['status'],current['health']))
        return outcomes

    def status(self):
        observed=self.observe()
        return {service['name']:{'enabled':self.enabled(service['name']),**observed.get(service['name'],{'status':'missing','health':'none'})} for service in self.services}
