"""One project per SQLite database. Local scheduling never depends on cloud time/state."""
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


class State:
    def __init__(self, path, project_id):
        self.project_id = str(uuid.UUID(project_id))
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS job_audit_pending(container TEXT PRIMARY KEY, record TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job_cleanup(workflow_id TEXT PRIMARY KEY, container TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job_origins(job_id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job_retries(job_id TEXT PRIMARY KEY, ready_at REAL NOT NULL, deadline REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS local_job_results(run_id TEXT PRIMARY KEY, status TEXT NOT NULL, duration INTEGER NOT NULL, exit_code INTEGER);
                CREATE TABLE IF NOT EXISTS identity(project_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS workflows(
                    id TEXT PRIMARY KEY, definition TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS schedules(
                    id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),
                    interval_seconds INTEGER NOT NULL CHECK(interval_seconds>=60),
                    next_at REAL NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)));
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, cloud_id TEXT UNIQUE, workflow_id TEXT REFERENCES workflows(id),
                    definition TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL CHECK(status IN('queued','running','passed','findings','failed','interrupted')),
                    outcome TEXT, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS cron_schedules(
                    id TEXT PRIMARY KEY,workflow_id TEXT NOT NULL REFERENCES workflows(id),
                    expression TEXT NOT NULL,timezone TEXT NOT NULL,missed TEXT NOT NULL CHECK(missed IN('skip','once','all')),
                    cursor REAL NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,concurrency TEXT NOT NULL CHECK(concurrency IN('forbid','allow')));
                CREATE TABLE IF NOT EXISTS service_overrides(name TEXT PRIMARY KEY,enabled INTEGER NOT NULL CHECK(enabled IN(0,1)));
                CREATE TABLE IF NOT EXISTS service_status(name TEXT PRIMARY KEY,status TEXT NOT NULL,health TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deploy_state(
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    status TEXT NOT NULL CHECK(status IN('idle','busy','failed')),
                    updated_at REAL NOT NULL,
                    detail TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS cloud_leases(
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), lease TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS control_revision(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS commands(
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL);
            ''')
            row = db.execute('SELECT project_id FROM identity').fetchone()
            if row and row[0] != self.project_id:
                raise ValueError('State directory belongs to another project')
            db.execute('INSERT OR IGNORE INTO identity VALUES(?)', (self.project_id,))
        os.chmod(path, 0o600)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def workflow(value, local=False):
        if not isinstance(value, dict) or set(value) != {'steps'}:
            raise ValueError('Workflow must contain only steps')
        steps = value['steps']
        if not isinstance(steps, list) or not 1 <= len(steps) <= 20:
            raise ValueError('Workflow must have 1 to 20 steps')
        for step in steps:
            if local and isinstance(step, dict) and step.get('kind') == 'job':
                if set(step) != {'kind', 'job'} or not isinstance(step['job'], str) or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}', step['job']):
                    raise ValueError('Local job step accepts only a job id')
                continue
            if not isinstance(step, dict) or set(step) - {'kind', 'topic'} or step.get('kind') not in {'maintenance', 'content'}:
                raise ValueError('Unsupported agent step')
            if step['kind'] == 'maintenance' and 'topic' in step:
                raise ValueError('Maintenance cannot accept remote text')
            if step['kind'] == 'content' and (not isinstance(step.get('topic'), str) or not 1 <= len(step['topic']) <= 2000):
                raise ValueError('Content requires a bounded topic')
        return json.dumps(value, sort_keys=True)

    def apply_plan(self, envelope):
        if not isinstance(envelope, dict) or type(envelope.get('revision')) is not int or envelope['revision'] < 0:
            raise ValueError('Invalid control revision')
        if envelope.get('projectId', self.project_id) != self.project_id:
            raise ValueError('Desired state belongs to another project')
        plan = envelope['plan']
        if not isinstance(plan, dict):
            raise ValueError('Invalid plan')
        if 'overrides' in plan:
            return self._apply_override_plan(envelope)
        if set(plan)-{'workflows','schedules','services'} or not {'workflows','schedules'} <= set(plan) or len(plan['workflows']) > 20 or len(plan['schedules']) > 20:
            raise ValueError('Invalid plan')
        workflows = {}
        for workflow in plan['workflows']:
            identity = workflow['id']
            if not isinstance(identity, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', identity) or identity in workflows:
                raise ValueError('Invalid workflow identity')
            workflows[identity] = self.workflow({'steps': workflow['steps']})
        schedule_ids = set()
        for schedule in plan['schedules']:
            identity = schedule['id']
            interval = schedule['intervalSeconds']
            if not isinstance(identity, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', identity) or identity in schedule_ids or schedule['workflowId'] not in workflows or type(interval) is not int or not 60 <= interval <= 31536000 or type(schedule['enabled']) is not bool:
                raise ValueError('Invalid schedule')
            schedule_ids.add(identity)
        controls=plan.get('services',[])
        if not isinstance(controls,list) or len(controls)>100:raise ValueError('Invalid service controls')
        for service in controls:
            if set(service)!={'name','enabled'} or not isinstance(service['name'],str) or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}',service['name']) or type(service['enabled']) is not bool:raise ValueError('Invalid service control')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT revision FROM control_revision WHERE id=1').fetchone()
            if old and envelope['revision'] <= old[0]:
                return False
            for service in controls:
                db.execute('INSERT INTO service_overrides VALUES(?,?) ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled',(service['name'],int(service['enabled'])))
            for identity, definition in workflows.items():
                db.execute('INSERT INTO workflows VALUES(?,?,1) ON CONFLICT(id) DO UPDATE SET definition=excluded.definition,revision=revision+1', ('cloud/' + identity, definition))
            db.execute("UPDATE schedules SET enabled=0 WHERE id LIKE 'cloud/%'")
            for schedule in plan['schedules']:
                db.execute('INSERT INTO schedules VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET workflow_id=excluded.workflow_id,interval_seconds=excluded.interval_seconds,enabled=excluded.enabled',
                           ('cloud/' + schedule['id'], 'cloud/' + schedule['workflowId'], schedule['intervalSeconds'], time.time() + schedule['intervalSeconds'], int(schedule['enabled'])))
            db.execute('INSERT INTO control_revision VALUES(1,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision', (envelope['revision'],))
        return True

    def _apply_override_plan(self, envelope):
        """Y5b: enable/disable repo/* schedules and declared services only."""
        plan = envelope['plan']
        if set(plan) - {'overrides', 'manifestSha'} or not isinstance(plan.get('overrides'), dict):
            raise ValueError('Invalid plan')
        overrides = plan['overrides']
        if set(overrides) - {'schedules', 'services'}:
            raise ValueError('Invalid plan')
        schedules = overrides.get('schedules') or []
        services = overrides.get('services') or []
        if not isinstance(schedules, list) or len(schedules) > 20 or not isinstance(services, list) or len(services) > 100:
            raise ValueError('Invalid plan')
        from .manifest_apply import REPO_PREFIX
        for schedule in schedules:
            if set(schedule) != {'id', 'enabled'} or not re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', schedule['id']) or type(schedule['enabled']) is not bool:
                raise ValueError('Invalid schedule override')
        for service in services:
            if set(service) != {'name', 'enabled'} or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}', service['name']) or type(service['enabled']) is not bool:
                raise ValueError('Invalid service override')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT revision FROM control_revision WHERE id=1').fetchone()
            if old and envelope['revision'] <= old[0]:
                return False
            for service in services:
                db.execute(
                    'INSERT INTO service_overrides VALUES(?,?) ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled',
                    (service['name'], int(service['enabled'])),
                )
            for schedule in schedules:
                schedule_id = REPO_PREFIX + schedule['id']
                enabled = int(schedule['enabled'])
                db.execute('UPDATE schedules SET enabled=? WHERE id=?', (enabled, schedule_id))
                db.execute('UPDATE cron_schedules SET enabled=? WHERE id=?', (enabled, schedule_id))
            db.execute('INSERT INTO control_revision VALUES(1,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision', (envelope['revision'],))
        return True

    @staticmethod
    def _reject_reserved_id(identity, label='workflow'):
        if not isinstance(identity, str):
            raise ValueError('Invalid %s identity' % label)
        if identity.startswith('cloud/') or identity.startswith('repo/'):
            raise ValueError('Reserved %s namespace' % label)

    def configure(self, workflow_id, definition):
        self._reject_reserved_id(workflow_id)
        definition = self.workflow(definition, local=True)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if '"kind": "job"' in definition and db.execute("SELECT 1 FROM cron_schedules WHERE workflow_id=? AND concurrency='allow'", (workflow_id,)).fetchone():
                raise ValueError('Local jobs require concurrency forbid')
            db.execute('INSERT INTO workflows VALUES(?,?,1) ON CONFLICT(id) DO UPDATE SET definition=excluded.definition,revision=revision+1', (workflow_id, definition))

    def schedule(self, schedule_id, workflow_id, interval_seconds, now=None):
        self._reject_reserved_id(schedule_id, 'schedule')
        self._reject_reserved_id(workflow_id)
        if type(interval_seconds) is not int or not 60 <= interval_seconds <= 31536000:
            raise ValueError('Schedule interval must be 60 seconds to one year')
        with self.db() as db:
            db.execute('INSERT INTO schedules VALUES(?,?,?,?,1) ON CONFLICT(id) DO UPDATE SET workflow_id=excluded.workflow_id,interval_seconds=excluded.interval_seconds,next_at=excluded.next_at,enabled=1',
                       (schedule_id, workflow_id, interval_seconds, time.time() if now is None else now))

    def cron(self, schedule_id, workflow_id, expression, timezone='UTC', missed='once', concurrency='forbid', now=None):
        self._reject_reserved_id(schedule_id, 'schedule')
        self._reject_reserved_id(workflow_id)
        from .cron import Cron
        with self.db() as db:
            row = db.execute('SELECT definition FROM workflows WHERE id=?', (workflow_id,)).fetchone()
        if row and '"kind": "job"' in row[0] and concurrency != 'forbid':
            raise ValueError('Local jobs require concurrency forbid')
        Cron(expression,timezone)
        if missed not in {'skip','once','all'} or concurrency not in {'forbid','allow'}:raise ValueError('Invalid cron policy')
        now=time.time() if now is None else now
        with self.db() as db:
            db.execute('INSERT INTO cron_schedules VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(id) DO UPDATE SET workflow_id=excluded.workflow_id,expression=excluded.expression,timezone=excluded.timezone,missed=excluded.missed,concurrency=excluded.concurrency,enabled=1',
                       (schedule_id,workflow_id,expression,timezone,missed,int(now//60)*60,concurrency))

    def enqueue(self, workflow_id):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT definition FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            if not row:
                raise ValueError('Unknown workflow')
            if '"kind": "job"' in row[0] and db.execute("SELECT 1 FROM jobs WHERE workflow_id=? AND status IN('queued','running')", (workflow_id,)).fetchone():
                raise ValueError('Local job workflow already active')
            identity = str(uuid.uuid4())
            db.execute("INSERT INTO jobs(id,workflow_id,definition,status,created_at) VALUES(?,?,?,'queued',?)", (identity, workflow_id, row[0], time.time()))
            return identity

    def tick(self, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            from .cron import Cron
            for schedule in db.execute('SELECT s.*,w.definition FROM cron_schedules s JOIN workflows w ON w.id=s.workflow_id WHERE enabled=1').fetchall():
                cron=Cron(schedule['expression'],schedule['timezone'])
                cursor=int(schedule['cursor']//60)*60
                current=int(now//60)*60
                # Bound catch-up scanning to 24 hours and 100 queued occurrences per tick.
                candidates=[minute for minute in range(max(cursor+60,current-86400),current+1,60) if cron.matches(minute)]
                if schedule['missed']=='skip':candidates=[minute for minute in candidates if minute==current]
                elif schedule['missed']=='once':candidates=candidates[-1:]
                for minute in candidates[:100]:
                    if schedule['concurrency']=='forbid' and db.execute("SELECT 1 FROM jobs WHERE workflow_id=? AND status IN('queued','running')",(schedule['workflow_id'],)).fetchone():break
                    identity=str(uuid.uuid5(uuid.NAMESPACE_URL,self.project_id+'/cron/'+schedule['id']+'/'+str(minute)))
                    db.execute("INSERT OR IGNORE INTO jobs(id,workflow_id,definition,status,created_at) VALUES(?,?,?,'queued',?)",(identity,schedule['workflow_id'],schedule['definition'],now))
                    db.execute('INSERT OR IGNORE INTO job_origins VALUES(?,?)', (identity, schedule['id']))
                db.execute('UPDATE cron_schedules SET cursor=? WHERE id=?',(current,schedule['id']))
            for schedule in db.execute('SELECT s.*,w.definition FROM schedules s JOIN workflows w ON w.id=s.workflow_id WHERE enabled=1 AND next_at<=?', (now,)).fetchall():
                if '"kind": "job"' in schedule['definition'] and db.execute("SELECT 1 FROM jobs WHERE workflow_id=? AND status IN('queued','running')", (schedule['workflow_id'],)).fetchone():
                    continue
                # Coalesce missed ticks into one run, avoiding an outage/restart storm.
                identity = str(uuid.uuid5(uuid.NAMESPACE_URL, self.project_id + '/' + schedule['id'] + '/' + str(schedule['next_at'])))
                db.execute("INSERT OR IGNORE INTO jobs(id,workflow_id,definition,status,created_at) VALUES(?,?,?,'queued',?)", (identity, schedule['workflow_id'], schedule['definition'], now))
                db.execute('INSERT OR IGNORE INTO job_origins VALUES(?,?)', (identity, schedule['id']))
                next_at = schedule['next_at'] + (int((now - schedule['next_at']) // schedule['interval_seconds']) + 1) * schedule['interval_seconds']
                db.execute('UPDATE schedules SET next_at=? WHERE id=?', (next_at, schedule['id']))

    def accept_cloud(self, job):
        from .executor import validate_job
        validate_job(job)
        if job['projectId'] != self.project_id:
            raise ValueError('Cross-project dispatch rejected')
        definition = self.workflow({'steps': [{'kind': job['kind'], **({'topic': job['topic']} if job['kind'] == 'content' else {})}]})
        with self.db() as db:
            existing = db.execute('SELECT * FROM jobs WHERE cloud_id=?', (job['taskId'],)).fetchone()
            if existing and existing['definition'] != definition:
                raise ValueError('Cloud job identity reused with a different definition')
            if not existing:
                db.execute("INSERT INTO jobs(id,cloud_id,definition,status,created_at) VALUES(?,?,?,'queued',?)", (job['taskId'], job['taskId'], definition, time.time()))
            db.execute('INSERT INTO cloud_leases VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET lease=excluded.lease', (job['taskId'], json.dumps(job)))

    def next_job(self):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM jobs WHERE status='queued' AND NOT EXISTS(SELECT 1 FROM job_retries r WHERE r.job_id=jobs.id AND r.ready_at > ?) ORDER BY created_at,id LIMIT 1", (time.time(),)).fetchone()
            if row:
                db.execute("UPDATE jobs SET status='running' WHERE id=?", (row['id'],))
            return dict(row) if row else None

    def retry_job(self, job_id, delay=600):
        now = time.time()
        with self.db() as db:
            created = db.execute('SELECT created_at FROM jobs WHERE id=?', (job_id,)).fetchone()[0]
            db.execute('INSERT OR IGNORE INTO job_retries VALUES(?,?,?)', (job_id, now + delay, created + 86400))
            deadline = db.execute('SELECT deadline FROM job_retries WHERE job_id=?', (job_id,)).fetchone()[0]
            db.execute('UPDATE job_retries SET ready_at=? WHERE job_id=?', (min(now + delay, deadline), job_id))
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (job_id,))

    def result(self, job_id):
        with self.db() as db:
            row = db.execute('SELECT status,outcome FROM jobs WHERE id=?', (job_id,)).fetchone()
            return json.loads(row['outcome']) if row and row['outcome'] else None

    def checkpoint(self, job_id, step):
        with self.db() as db:
            db.execute('UPDATE jobs SET step=? WHERE id=?', (step, job_id))

    def finish(self, job_id, outcome, metrics, error=None):
        from .executor import safe_metrics
        result = {'outcome': outcome, 'metrics': safe_metrics(metrics), **({'errorCode': error} if error else {})}
        with self.db() as db:
            db.execute('UPDATE jobs SET status=?,outcome=? WHERE id=?', (outcome, json.dumps(result), job_id))

    def recover(self):
        # A crashed container may have produced effects. Do not blindly rerun it.
        with self.db() as db:
            db.execute("UPDATE jobs SET status='interrupted',outcome=? WHERE status='running'", (json.dumps({'outcome': 'failed', 'metrics': {}, 'errorCode': 'interrupted'}),))
