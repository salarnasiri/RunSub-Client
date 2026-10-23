"""Y3: apply runsub.yaml workflows/schedules into the `repo/*` SQLite namespace.

Offline-first. Invalid yaml keeps the last-good applied rows (same idea as
`service_good`). Host `services.json` remains the only source of images/commands;
yaml service ids are cross-checked only.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from . import project_config
from .manifest import service_alignment, service_names_from_file
from .project_config import ProjectConfigError

REPO_PREFIX = 'repo/'
STATUS_APPLIED = 'applied'
STATUS_INVALID = 'manifest_invalid'
STATUS_ABSENT = 'absent'


def repo_workflow_id(local_id: str) -> str:
    return REPO_PREFIX + local_id


def source_fingerprint(root: Path, services_path: Path | None = None) -> str:
    """Hash of runsub.yaml + runsub.d/*.md + host services.json for change detection (no network).

    Always non-empty and stable for unchanged inputs (including absent or unreadable yaml),
    so an idle reconcile loop never rewrites SQLite.
    """
    root = Path(root)
    digest = hashlib.sha256()
    if services_path is not None and Path(services_path).is_file():
        digest.update(b'services\0')
        digest.update(Path(services_path).read_bytes())
    digest.update(b'\0')
    yaml_path = root / project_config.CONFIG_NAME
    if not yaml_path.is_file():
        digest.update(b'absent')
        return digest.hexdigest()
    resolved = yaml_path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        digest.update(b'escape')
        return digest.hexdigest()
    digest.update(b'yaml\0')
    digest.update(resolved.read_bytes())
    prompt_dir = root / project_config.PROMPT_DIR
    if prompt_dir.is_dir() and not prompt_dir.is_symlink():
        for path in sorted(p for p in prompt_dir.rglob('*.md') if p.is_file() and not p.is_symlink()):
            digest.update(str(path.relative_to(root)).encode('utf-8'))
            digest.update(b'\0')
            digest.update(path.read_bytes())
            digest.update(b'\0')
    return digest.hexdigest()


def _ensure_manifest_table(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS manifest_good(
            id INTEGER PRIMARY KEY CHECK(id=1),
            manifest_sha TEXT,
            version INTEGER,
            status TEXT NOT NULL,
            error_code TEXT,
            workflows INTEGER NOT NULL DEFAULT 0,
            schedules INTEGER NOT NULL DEFAULT 0,
            services INTEGER NOT NULL DEFAULT 0,
            warnings TEXT NOT NULL DEFAULT '[]',
            service_status TEXT NOT NULL DEFAULT '[]',
            source_hash TEXT,
            applied_at REAL NOT NULL
        )
    ''')


def read_manifest_status(state) -> dict | None:
    with state.db() as db:
        _ensure_manifest_table(db)
        row = db.execute('SELECT * FROM manifest_good WHERE id=1').fetchone()
    return dict(row) if row else None


def _write_status(db, *, manifest_sha, version, status, error_code, workflows, schedules, services,
                  warnings, service_status, source_hash, applied_at):
    _ensure_manifest_table(db)
    db.execute(
        '''INSERT INTO manifest_good(
            id,manifest_sha,version,status,error_code,workflows,schedules,services,
            warnings,service_status,source_hash,applied_at
        ) VALUES(1,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            manifest_sha=excluded.manifest_sha,
            version=excluded.version,
            status=excluded.status,
            error_code=excluded.error_code,
            workflows=excluded.workflows,
            schedules=excluded.schedules,
            services=excluded.services,
            warnings=excluded.warnings,
            service_status=excluded.service_status,
            source_hash=excluded.source_hash,
            applied_at=excluded.applied_at
        ''',
        (
            manifest_sha, version, status, error_code, workflows, schedules, services,
            json.dumps(warnings), json.dumps(service_status), source_hash, applied_at,
        ),
    )


def _schedule_count(config: dict) -> int:
    return sum(1 for item in config.get('workflows') or [] if item.get('schedule'))


def apply_repo_manifest(state, config: dict, *, defined_names: set | None = None, source_hash: str = '',
                        now: float | None = None) -> dict:
    """Write yaml workflows/schedules under `repo/*`. Does not touch cloud/* or CLI ids."""
    now = time.time() if now is None else now
    defined_names = set() if defined_names is None else set(defined_names)
    declared = [item['id'] for item in config.get('services') or []]
    alignment = service_alignment(declared, defined_names)
    warnings = [
        item['message'] for item in config.get('findings') or []
        if item.get('severity') in {'warning', 'note'}
    ]
    for row in alignment:
        if row['status'] != 'aligned':
            warnings.append('service %s: %s' % (row['id'], row['status']))

    desired_ids = set()
    with state.db() as db:
        db.execute('BEGIN IMMEDIATE')
        for workflow in config.get('workflows') or []:
            local_id = workflow['id']
            identity = repo_workflow_id(local_id)
            desired_ids.add(identity)
            definition = project_config.local_workflow_definition(config, local_id)
            encoded = state.workflow(definition)
            db.execute(
                'INSERT INTO workflows VALUES(?,?,1) ON CONFLICT(id) DO UPDATE SET definition=excluded.definition,revision=revision+1',
                (identity, encoded),
            )
            schedule = workflow.get('schedule')
            if schedule is None:
                db.execute('UPDATE schedules SET enabled=0 WHERE id=?', (identity,))
                db.execute('UPDATE cron_schedules SET enabled=0 WHERE id=?', (identity,))
                continue
            enabled = int(bool(schedule.get('enabled', True)))
            if 'interval_seconds' in schedule:
                db.execute('UPDATE cron_schedules SET enabled=0 WHERE id=?', (identity,))
                db.execute(
                    'INSERT INTO schedules VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                    'workflow_id=excluded.workflow_id,interval_seconds=excluded.interval_seconds,'
                    'next_at=CASE WHEN schedules.interval_seconds!=excluded.interval_seconds '
                    'OR schedules.enabled=0 THEN excluded.next_at ELSE schedules.next_at END,'
                    'enabled=excluded.enabled',
                    (identity, identity, schedule['interval_seconds'], now + schedule['interval_seconds'], enabled),
                )
            else:
                db.execute('UPDATE schedules SET enabled=0 WHERE id=?', (identity,))
                from .cron import Cron
                Cron(schedule['cron'], schedule.get('timezone', 'UTC'))
                db.execute(
                    'INSERT INTO cron_schedules VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                    'workflow_id=excluded.workflow_id,expression=excluded.expression,timezone=excluded.timezone,'
                    'missed=excluded.missed,concurrency=excluded.concurrency,enabled=excluded.enabled',
                    (
                        identity, identity, schedule['cron'], schedule.get('timezone', 'UTC'),
                        schedule.get('missed', 'once'), int(now // 60) * 60,
                        enabled, schedule.get('concurrency', 'forbid'),
                    ),
                )

        # Workflows removed from yaml: disable schedules (keep rows + job history).
        for row in db.execute("SELECT id FROM schedules WHERE id LIKE 'repo/%'").fetchall():
            if row['id'] not in desired_ids:
                db.execute('UPDATE schedules SET enabled=0 WHERE id=?', (row['id'],))
        for row in db.execute("SELECT id FROM cron_schedules WHERE id LIKE 'repo/%'").fetchall():
            if row['id'] not in desired_ids:
                db.execute('UPDATE cron_schedules SET enabled=0 WHERE id=?', (row['id'],))

        _write_status(
            db,
            manifest_sha=config['manifestSha'],
            version=config['version'],
            status=STATUS_APPLIED,
            error_code=None,
            workflows=len(config.get('workflows') or []),
            schedules=_schedule_count(config),
            services=len(declared),
            warnings=warnings,
            service_status=alignment,
            source_hash=source_hash,
            applied_at=now,
        )

    return report_payload(state)


def mark_invalid(state, *, error_code: str, source_hash: str = '', now: float | None = None) -> dict:
    """Keep last-good applied rows; flip status to manifest_invalid."""
    now = time.time() if now is None else now
    with state.db() as db:
        db.execute('BEGIN IMMEDIATE')
        _ensure_manifest_table(db)
        row = db.execute('SELECT * FROM manifest_good WHERE id=1').fetchone()
        if row:
            _write_status(
                db,
                manifest_sha=row['manifest_sha'],
                version=row['version'],
                status=STATUS_INVALID,
                error_code=error_code,
                workflows=row['workflows'],
                schedules=row['schedules'],
                services=row['services'],
                warnings=json.loads(row['warnings'] or '[]'),
                service_status=json.loads(row['service_status'] or '[]'),
                source_hash=source_hash or row['source_hash'],
                applied_at=now,
            )
        else:
            _write_status(
                db,
                manifest_sha=None,
                version=None,
                status=STATUS_INVALID,
                error_code=error_code,
                workflows=0,
                schedules=0,
                services=0,
                warnings=[],
                service_status=[],
                source_hash=source_hash,
                applied_at=now,
            )
    return report_payload(state)


def mark_absent(state, *, source_hash: str = '', now: float | None = None) -> dict:
    now = time.time() if now is None else now
    with state.db() as db:
        db.execute('BEGIN IMMEDIATE')
        # No yaml: disable repo/* schedules but leave definitions for history.
        db.execute("UPDATE schedules SET enabled=0 WHERE id LIKE 'repo/%'")
        db.execute("UPDATE cron_schedules SET enabled=0 WHERE id LIKE 'repo/%'")
        _write_status(
            db,
            manifest_sha=None,
            version=None,
            status=STATUS_ABSENT,
            error_code=None,
            workflows=0,
            schedules=0,
            services=0,
            warnings=[],
            service_status=[],
            source_hash=source_hash,
            applied_at=now,
        )
    return report_payload(state)


def report_payload(state) -> dict:
    """Strict sync payload: hex, integers, enums, short warning strings only."""
    row = read_manifest_status(state)
    if not row:
        return {
            'manifestSha': None,
            'version': None,
            'workflows': 0,
            'schedules': 0,
            'services': 0,
            'status': STATUS_ABSENT,
            'warnings': [],
        }
    warnings = json.loads(row['warnings'] or '[]')
    if not isinstance(warnings, list):
        warnings = []
    warnings = [str(item)[:200] for item in warnings[:20]]
    payload = {
        'manifestSha': row['manifest_sha'],
        'version': row['version'],
        'workflows': int(row['workflows'] or 0),
        'schedules': int(row['schedules'] or 0),
        'services': int(row['services'] or 0),
        'status': row['status'],
        'warnings': warnings,
    }
    if row['error_code']:
        payload['errorCode'] = row['error_code']
    return payload


def reconcile_repo_manifest(state, root, *, services_path: Path | None = None, force: bool = False) -> dict:
    """Load `/project/runsub.yaml` (or host `--repo`) and apply when fingerprint changes."""
    root = Path(root)
    try:
        fingerprint = source_fingerprint(root, services_path)
    except OSError:
        return mark_invalid(state, error_code='E_PATH')
    current = read_manifest_status(state)
    if not force and current and current.get('source_hash') == fingerprint:
        return report_payload(state)

    yaml_path = root / project_config.CONFIG_NAME
    if not yaml_path.is_file():
        return mark_absent(state, source_hash=fingerprint)

    try:
        defined = service_names_from_file(services_path)
    except (OSError, ValueError):
        defined = set()
    try:
        config = project_config.load_project_config(root)
    except ProjectConfigError as error:
        return mark_invalid(state, error_code=error.code, source_hash=fingerprint)
    except Exception:
        return mark_invalid(state, error_code='E_PATH', source_hash=fingerprint)

    return apply_repo_manifest(state, config, defined_names=defined, source_hash=fingerprint)


DEFAULT_PROJECT = '/project'


def project_root_from_config(config: dict) -> Path:
    repositories = config.get('project_repositories') or {}
    project_id = config.get('project_id')
    if project_id and isinstance(repositories, dict) and project_id in repositories:
        return Path(repositories[project_id])
    if config.get('project_root'):
        return Path(config['project_root'])
    return Path(DEFAULT_PROJECT)


def services_path_from_config(config: dict) -> Path | None:
    path = config.get('service_config')
    return Path(path) if path else None
