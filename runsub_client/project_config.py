"""Load repo-root `runsub.yaml` plus optional `runsub.d/` prompt files.

Aligned to the frozen v1 contract (Y0): docs/runsub-yaml-contract.md.
Uses the zero-dependency RunSub YAML profile (D1). Emits normalized manifests
and `manifestSha` for drift checks. Never returns env/secret values.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import cron
from .yaml_profile import YamlProfileError, parse as parse_yaml_profile

CONFIG_NAME = 'runsub.yaml'
PROMPT_DIR = 'runsub.d'
SCHEMA_VERSION = 1
PROMPT_MAX_CHARS = 2000
YAML_MAX_BYTES = 64 * 1024
PROMPT_DIR_MAX_FILES = 50
MAX_AGENTS = 50
MAX_WORKFLOWS = 20
MAX_STEPS = 20
MAX_SERVICES = 100
INLINE_PROMPT_LINE_HINT = 10

TOP_KEYS = {'version', 'project', 'agents', 'workflows', 'services'}
PROJECT_KEYS = {'name', 'slug', 'description'}
AGENT_KEYS = {'id', 'kind', 'prompt', 'prompt_file'}
WORKFLOW_KEYS = {'id', 'steps', 'schedule'}
STEP_KEYS = {'agent'}
SCHEDULE_KEYS = {'cron', 'interval_seconds', 'timezone', 'missed', 'concurrency', 'enabled'}
SERVICE_KEYS = {'id', 'role', 'description'}

EXEC_KEYS = {
    'image', 'command', 'entrypoint', 'env', 'environment', 'env_files', 'volumes',
    'ports', 'docker_socket', 'cap_add', 'token',
}
AGENT_ID = re.compile(r'^[a-zA-Z0-9_-]{1,60}$')
WORKFLOW_ID = AGENT_ID
SERVICE_ID = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,62}$')
SLUG = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')
MISSED_YAML = {'skip', 'once', 'catch-up'}
CONCURRENCY = {'forbid', 'allow'}
AGENT_KINDS = {'maintenance', 'content'}
SECRET_SHAPED_KEY = re.compile(
    r'^(api[_-]?key|credential|token|password.*|passwd|secret.*)$',
    re.I,
)


class ProjectConfigError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__('%s: %s' % (code, message))


def _warn(findings: list, path: str, message: str, severity: str = 'warning'):
    findings.append({'severity': severity, 'path': path, 'message': message})


def _scan_forbidden_keys(node, path: str):
    if isinstance(node, dict):
        for key, value in node.items():
            lowered = key.lower() if isinstance(key, str) else ''
            here = '%s.%s' % (path, key) if path else key
            if key in EXEC_KEYS or lowered in EXEC_KEYS:
                raise ProjectConfigError(
                    'E_EXEC_FIELD',
                    '%s: execution fields belong in host services.json' % here,
                )
            if SECRET_SHAPED_KEY.match(lowered):
                raise ProjectConfigError('E_SECRET', '%s: secret-shaped keys are forbidden in yaml' % here)
            _scan_forbidden_keys(value, here)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _scan_forbidden_keys(item, '%s[%d]' % (path, index))


def _prompt_lines(text: str) -> int:
    # Must match promptLines in loader.mjs: LF-separated, a final newline ends the last line.
    lines = text.split('\n')
    if lines[-1] == '':
        lines.pop()
    return len(lines)


def find_config_path(root: Path) -> Path | None:
    path = Path(root) / CONFIG_NAME
    return path if path.is_file() else None


def load_yaml_mapping(path: Path) -> dict:
    raw = path.read_bytes()
    if len(raw) > YAML_MAX_BYTES:
        raise ProjectConfigError('E_CAP', 'runsub.yaml exceeds 64 KiB')
    try:
        data = parse_yaml_profile(raw.decode('utf-8'))
    except YamlProfileError as error:
        raise ProjectConfigError(error.code, str(error).split(': ', 1)[-1]) from error
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ProjectConfigError('E_YAML_PARSE', '%s must be a mapping' % path.name)
    return data


def _resolve_prompt(agent: dict, root: Path, findings: list) -> str:
    has_prompt = agent.get('prompt') is not None
    has_file = agent.get('prompt_file') is not None
    if has_prompt == has_file:
        raise ProjectConfigError(
            'E_PROMPT_PATH',
            'agent %s needs exactly one of prompt or prompt_file' % agent.get('id'),
        )
    if has_prompt:
        text = agent['prompt']
        if not isinstance(text, str) or not text.strip():
            raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt must be a non-empty string' % agent['id'])
        if len(text) > PROMPT_MAX_CHARS:
            raise ProjectConfigError('E_PROMPT_SIZE', 'agent %s prompt exceeds %d characters' % (agent['id'], PROMPT_MAX_CHARS))
        if _prompt_lines(text) > INLINE_PROMPT_LINE_HINT:
            _warn(
                findings,
                'agents.%s.prompt' % agent['id'],
                'inline prompt is longer than %d lines; prefer runsub.d/' % INLINE_PROMPT_LINE_HINT,
                'note',
            )
        return text
    relative = agent['prompt_file']
    if not isinstance(relative, str) or not relative or relative.startswith('/') or '\\' in relative or '..' in Path(relative).parts:
        raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt_file must be a relative path under runsub.d/' % agent['id'])
    candidate = root / relative
    path = candidate.resolve()
    prompt_root = (root / PROMPT_DIR).resolve()
    if not prompt_root.is_relative_to(root) or not path.is_relative_to(prompt_root):
        raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt_file must stay under %s/' % (agent['id'], PROMPT_DIR))
    if candidate.is_symlink():
        raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt_file must not be a symlink' % agent['id'])
    if path.suffix.lower() != '.md':
        raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt_file must be a .md file under %s/' % (agent['id'], PROMPT_DIR))
    if not path.is_file():
        raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt_file missing: %s' % (agent['id'], relative))
    text = path.read_text(encoding='utf-8')
    if not text.strip():
        raise ProjectConfigError('E_PROMPT_PATH', 'agent %s prompt_file is empty' % agent['id'])
    if len(text) > PROMPT_MAX_CHARS:
        raise ProjectConfigError('E_PROMPT_SIZE', 'agent %s prompt_file exceeds %d characters' % (agent['id'], PROMPT_MAX_CHARS))
    return text


def _normalize_project(raw, findings: list) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProjectConfigError('E_YAML_PARSE', 'project must be a mapping')
    for key in sorted(set(raw) - PROJECT_KEYS):
        _warn(findings, 'project.%s' % key, 'unknown project key ignored')
    name = raw.get('name')
    if name is not None and (not isinstance(name, str) or not 1 <= len(name) <= 120):
        raise ProjectConfigError('E_ID', 'invalid project.name')
    slug = raw.get('slug')
    if slug is not None and (not isinstance(slug, str) or not SLUG.fullmatch(slug)):
        raise ProjectConfigError('E_ID', 'invalid project.slug')
    description = raw.get('description')
    if description is not None and (not isinstance(description, str) or len(description) > 4000):
        raise ProjectConfigError('E_ID', 'invalid project.description')
    result = {}
    if name is not None:
        result['name'] = name
    if slug is not None:
        result['slug'] = slug
        _warn(findings, 'project.slug', 'slug is a label only; project identity is the cloud UUID', 'note')
    if description is not None:
        result['description'] = description
    return result


def _normalize_agents(raw, root: Path, findings: list) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_AGENTS:
        raise ProjectConfigError('E_CAP', 'agents must be a list of at most %d entries' % MAX_AGENTS)
    agents = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectConfigError('E_YAML_PARSE', 'agents[%d] must be a mapping' % index)
        for key in sorted(set(item) - AGENT_KEYS):
            _warn(findings, 'agents[%d].%s' % (index, key), 'unknown agent key ignored')
        identity = item.get('id')
        if not isinstance(identity, str) or not AGENT_ID.fullmatch(identity):
            raise ProjectConfigError('E_ID', 'invalid agent id')
        if identity in seen:
            raise ProjectConfigError('E_DUP_ID', 'duplicate agent id %s' % identity)
        kind = item.get('kind')
        if kind not in AGENT_KINDS:
            raise ProjectConfigError('E_ID', 'agent %s kind must be maintenance or content' % identity)
        prompt = _resolve_prompt(item, root, findings)
        if kind == 'maintenance':
            _warn(
                findings,
                'agents.%s.prompt' % identity,
                'maintenance agent prompt is display-only in v1',
                'warning',
            )
        seen.add(identity)
        entry = {'id': identity, 'kind': kind, 'prompt': prompt}
        if item.get('prompt_file') is not None:
            entry['prompt_file'] = item['prompt_file']
        agents.append(entry)
    return agents


def _normalize_schedule(raw, workflow_id: str, findings: list) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s schedule must be a mapping' % workflow_id)
    for key in sorted(set(raw) - SCHEDULE_KEYS):
        _warn(findings, 'workflows.%s.schedule.%s' % (workflow_id, key), 'unknown schedule key ignored')
    enabled = raw.get('enabled', True)
    if type(enabled) is not bool:
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s schedule.enabled must be a boolean' % workflow_id)
    has_interval = raw.get('interval_seconds') is not None
    has_cron = raw.get('cron') is not None
    if has_interval == has_cron:
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s schedule needs exactly one of cron or interval_seconds' % workflow_id)
    entry = {'enabled': enabled}
    if has_interval:
        interval = raw['interval_seconds']
        if type(interval) is not int or not 60 <= interval <= 31_536_000:
            raise ProjectConfigError('E_SCHEDULE', 'workflow %s interval_seconds out of range' % workflow_id)
        entry['interval_seconds'] = interval
        return entry
    expression = raw['cron']
    zone = raw.get('timezone', 'UTC')
    missed = raw.get('missed', 'once')
    concurrency = raw.get('concurrency', 'forbid')
    if not isinstance(expression, str) or not isinstance(zone, str):
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s cron/timezone invalid' % workflow_id)
    if missed == 'all':
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s missed must be skip, once, or catch-up (not all)' % workflow_id)
    if not isinstance(missed, str) or missed not in MISSED_YAML:
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s missed must be skip, once, or catch-up' % workflow_id)
    if concurrency not in CONCURRENCY:
        raise ProjectConfigError('E_SCHEDULE', 'workflow %s concurrency must be forbid or allow' % workflow_id)
    cron.Cron(expression, zone)
    # Yaml catch-up maps to client cron `all`.
    entry.update({
        'cron': expression,
        'timezone': zone,
        'missed': 'all' if missed == 'catch-up' else missed,
        'concurrency': concurrency,
    })
    return entry


def _normalize_workflows(raw, agent_ids: set, findings: list) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_WORKFLOWS:
        raise ProjectConfigError('E_CAP', 'workflows must be a list of at most %d entries' % MAX_WORKFLOWS)
    workflows = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectConfigError('E_YAML_PARSE', 'workflows[%d] must be a mapping' % index)
        for key in sorted(set(item) - WORKFLOW_KEYS):
            _warn(findings, 'workflows[%d].%s' % (index, key), 'unknown workflow key ignored')
        identity = item.get('id')
        if not isinstance(identity, str) or not WORKFLOW_ID.fullmatch(identity):
            raise ProjectConfigError('E_ID', 'invalid workflow id')
        if identity.startswith('cloud/') or identity.startswith('repo/'):
            raise ProjectConfigError('E_ID', 'workflow id %r is reserved' % identity)
        if identity in seen:
            raise ProjectConfigError('E_DUP_ID', 'duplicate workflow id %s' % identity)
        steps = item.get('steps')
        if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
            raise ProjectConfigError('E_CAP', 'workflow %s must have 1 to %d steps' % (identity, MAX_STEPS))
        normalized_steps = []
        for step_index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise ProjectConfigError('E_YAML_PARSE', 'workflow %s steps[%d] must be a mapping' % (identity, step_index))
            for key in sorted(set(step) - STEP_KEYS):
                _warn(findings, 'workflows.%s.steps[%d].%s' % (identity, step_index, key), 'unknown step key ignored')
            agent = step.get('agent')
            if not isinstance(agent, str) or agent not in agent_ids:
                raise ProjectConfigError('E_REF', 'workflow %s steps[%d] references unknown agent' % (identity, step_index))
            normalized_steps.append({'agent': agent})
        schedule = _normalize_schedule(item.get('schedule'), identity, findings)
        seen.add(identity)
        workflows.append({'id': identity, 'steps': normalized_steps, 'schedule': schedule})
    return workflows


def _normalize_services(raw, findings: list) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_SERVICES:
        raise ProjectConfigError('E_CAP', 'services must be a list of at most %d entries' % MAX_SERVICES)
    services = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectConfigError('E_YAML_PARSE', 'services[%d] must be a mapping' % index)
        # Forbidden keys already scanned globally; still reject known runtime fields explicitly.
        for key in sorted(set(item) - SERVICE_KEYS):
            if key in EXEC_KEYS or key.lower().startswith('secret') or key.lower().startswith('password'):
                continue  # already raised
            _warn(findings, 'services[%d].%s' % (index, key), 'unknown service key ignored')
        identity = item.get('id')
        if not isinstance(identity, str) or not SERVICE_ID.fullmatch(identity):
            raise ProjectConfigError('E_ID', 'invalid service id')
        if identity in seen:
            raise ProjectConfigError('E_DUP_ID', 'duplicate service id %s' % identity)
        role = item.get('role')
        if role is not None and (not isinstance(role, str) or not 1 <= len(role) <= 64):
            raise ProjectConfigError('E_ID', 'service %s role invalid' % identity)
        description = item.get('description')
        if description is not None and (not isinstance(description, str) or len(description) > 500):
            raise ProjectConfigError('E_ID', 'service %s description invalid' % identity)
        seen.add(identity)
        entry = {'id': identity}
        if role is not None:
            entry['role'] = role
        if description is not None:
            entry['description'] = description
        services.append(entry)
    return services


def _check_prompt_dir_cap(root: Path):
    prompt_dir = root / PROMPT_DIR
    if not prompt_dir.exists():
        return
    # Symlinked runsub.d is rejected when prompts resolve (prompt_root must stay in root).
    if prompt_dir.is_symlink():
        return
    if not prompt_dir.is_dir():
        return
    count = sum(1 for path in prompt_dir.rglob('*') if path.is_file())
    if count > PROMPT_DIR_MAX_FILES:
        raise ProjectConfigError('E_CAP', 'runsub.d exceeds %d files' % PROMPT_DIR_MAX_FILES)


def canonical_manifest(manifest: dict) -> str:
    """Canonical JSON (sorted keys, no whitespace variance) for manifestSha."""
    return json.dumps(manifest, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def manifest_sha(manifest: dict) -> str:
    return hashlib.sha256(canonical_manifest(manifest).encode('utf-8')).hexdigest()


def parse_project_config(data: dict, root) -> dict:
    root = Path(root).resolve()
    if not isinstance(data, dict):
        raise ProjectConfigError('E_YAML_PARSE', 'runsub.yaml must be a mapping')
    _scan_forbidden_keys(data, '')
    _check_prompt_dir_cap(root)
    findings: list = []
    for key in sorted(set(data) - TOP_KEYS):
        _warn(findings, key, 'unknown top-level key ignored')
    if 'version' not in data:
        raise ProjectConfigError('E_VERSION', 'version is required')
    version = data.get('version')
    if version != SCHEMA_VERSION:
        raise ProjectConfigError('E_VERSION', 'unsupported runsub.yaml version %r; upgrade client/website' % (version,))
    project = _normalize_project(data.get('project'), findings)
    agents = _normalize_agents(data.get('agents'), root, findings)
    workflows = _normalize_workflows(data.get('workflows'), {agent['id'] for agent in agents}, findings)
    services = _normalize_services(data.get('services'), findings)
    # Normalized manifest used for hashing — stable field set, sorted later via canonical JSON.
    normalized = {
        'agents': agents,
        'findings': findings,
        'project': project,
        'services': services,
        'version': SCHEMA_VERSION,
        'workflows': workflows,
    }
    return {
        **normalized,
        'blockers': len([item for item in findings if item['severity'] == 'blocker']),
        'manifestSha': manifest_sha(normalized),
        'schema': 'runsub-yaml-contract-v1',
    }


def load_project_config(root, path: Path | None = None) -> dict:
    root = Path(root).resolve()
    config_path = Path(path) if path else find_config_path(root)
    if config_path is None:
        raise ProjectConfigError('E_PATH', 'no runsub.yaml in %s' % root)
    config_path = config_path.resolve()
    if config_path.name != CONFIG_NAME:
        raise ProjectConfigError('E_PATH', 'refusing to load %s; only runsub.yaml is accepted' % config_path.name)
    if not config_path.is_relative_to(root):
        raise ProjectConfigError('E_PATH', 'config path escapes repository root')
    data = load_yaml_mapping(config_path)
    result = parse_project_config(data, root)
    result['path'] = str(config_path.relative_to(root))
    return result


def local_workflow_definition(config: dict, workflow_id: str) -> dict:
    """Map yaml workflow + agents into State.workflow step shape (no truncation)."""
    agents = {item['id']: item for item in config.get('agents') or []}
    for workflow in config.get('workflows') or []:
        if workflow['id'] != workflow_id:
            continue
        steps = []
        for step in workflow['steps']:
            agent = agents[step['agent']]
            if agent['kind'] == 'maintenance':
                steps.append({'kind': 'maintenance'})
            else:
                topic = agent['prompt']
                if len(topic) > PROMPT_MAX_CHARS:
                    raise ProjectConfigError('E_PROMPT_SIZE', 'content prompt exceeds %d characters' % PROMPT_MAX_CHARS)
                steps.append({'kind': 'content', 'topic': topic})
        return {'steps': steps}
    raise ProjectConfigError('E_REF', 'unknown workflow %s' % workflow_id)
