"""Load repo-root `runsub.yaml` plus optional `runsub.d/` prompt files.

Field names follow the RunSub `runsub.yaml` product contract:
`version`, `project`, `agents`, `workflows` (optional nested `schedule`), `services`.

Project definition comes from git-connected yaml — not Compose discovery.
Image digests, mounts, and env values stay host-local (e.g. services.json).
Server/environment enrollment is a separate website step.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import cron

CONFIG_NAMES = ('runsub.yaml', 'runsub.yml')
EXAMPLE_SUFFIX = '.example.yaml'
PROMPT_DIR = 'runsub.d'
SCHEMA_VERSION = 1
INLINE_PROMPT_LINE_HINT = 10
INLINE_PROMPT_MAX_CHARS = 4000
PROMPT_FILE_MAX_CHARS = 100_000

# Forward-compatible known keys (unknown keys → warning, not hard fail).
TOP_KEYS = {'version', 'project', 'agents', 'workflows', 'services'}
PROJECT_KEYS = {'name', 'slug', 'description'}
AGENT_KEYS = {'id', 'kind', 'prompt', 'prompt_file'}
WORKFLOW_KEYS = {'id', 'steps', 'schedule'}
STEP_KEYS = {'agent'}
SCHEDULE_KEYS = {'cron', 'interval_seconds', 'timezone', 'missed', 'concurrency', 'enabled'}
SERVICE_KEYS = {'id', 'role', 'description'}

AGENT_ID = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$')
WORKFLOW_ID = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,59}$')
SERVICE_ID = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,62}$')
SLUG = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')
# Contract: skip | once | catch-up. Client cron historically used `all` for catch-up.
MISSED = {'skip', 'once', 'catch-up', 'all'}
CONCURRENCY = {'forbid', 'allow'}
AGENT_KINDS = {'maintenance', 'content'}


class ProjectConfigError(ValueError):
    """Invalid runsub.yaml / runsub.d content."""


def _require_yaml():
    try:
        import yaml  # type: ignore
    except ImportError as error:
        raise ProjectConfigError(
            'PyYAML is required to read runsub.yaml (pip install pyyaml)'
        ) from error
    return yaml


def find_config_path(root: Path) -> Path | None:
    """Return runsub.yaml/yml if present. Ignores *.example.yaml (installer examples)."""
    root = Path(root)
    for name in CONFIG_NAMES:
        path = root / name
        if path.is_file():
            return path
    return None


def load_yaml_mapping(path: Path) -> dict:
    yaml = _require_yaml()
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ProjectConfigError('%s must be a mapping' % path.name)
    return data


def _warn(findings: list, path: str, message: str, severity: str = 'warning'):
    findings.append({'severity': severity, 'path': path, 'message': message})


def _prompt_lines(text: str) -> int:
    return len(text.splitlines()) or (1 if text else 0)


def _normalize_missed(value: str) -> str:
    if value == 'all':
        return 'catch-up'
    return value


def _resolve_prompt(agent: dict, root: Path, findings: list) -> str:
    has_prompt = agent.get('prompt') is not None
    has_file = agent.get('prompt_file') is not None
    if has_prompt == has_file:
        raise ProjectConfigError(
            'agent %s needs exactly one of prompt or prompt_file' % agent.get('id')
        )
    if has_prompt:
        text = agent['prompt']
        if not isinstance(text, str) or not text.strip():
            raise ProjectConfigError('agent %s prompt must be a non-empty string' % agent['id'])
        if len(text) > INLINE_PROMPT_MAX_CHARS:
            raise ProjectConfigError(
                'agent %s prompt exceeds %d characters' % (agent['id'], INLINE_PROMPT_MAX_CHARS)
            )
        if _prompt_lines(text) > INLINE_PROMPT_LINE_HINT:
            _warn(
                findings,
                'agents.%s.prompt' % agent['id'],
                'inline prompt is longer than %d lines; prefer runsub.d/' % INLINE_PROMPT_LINE_HINT,
                'note',
            )
        return text
    relative = agent['prompt_file']
    if not isinstance(relative, str) or not relative or relative.startswith('/') or '\\' in relative:
        raise ProjectConfigError('agent %s prompt_file must be a relative path' % agent['id'])
    path = (root / relative).resolve()
    prompt_root = (root / PROMPT_DIR).resolve()
    if not prompt_root.is_relative_to(root) or not path.is_relative_to(prompt_root):
        raise ProjectConfigError(
            'agent %s prompt_file must stay under %s/' % (agent['id'], PROMPT_DIR)
        )
    if path.suffix.lower() != '.md':
        raise ProjectConfigError(
            'agent %s prompt_file must be a .md file under %s/' % (agent['id'], PROMPT_DIR)
        )
    if not path.is_file():
        raise ProjectConfigError('agent %s prompt_file missing: %s' % (agent['id'], relative))
    text = path.read_text(encoding='utf-8')
    if not text.strip():
        raise ProjectConfigError('agent %s prompt_file is empty' % agent['id'])
    if len(text) > PROMPT_FILE_MAX_CHARS:
        raise ProjectConfigError('agent %s prompt_file exceeds size limit' % agent['id'])
    return text


def _normalize_project(raw, findings: list) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProjectConfigError('project must be a mapping')
    unknown = sorted(set(raw) - PROJECT_KEYS)
    for key in unknown:
        _warn(findings, 'project.%s' % key, 'unknown project key ignored')
    name = raw.get('name')
    if name is not None and (not isinstance(name, str) or not 1 <= len(name) <= 120):
        raise ProjectConfigError('invalid project.name')
    slug = raw.get('slug')
    if slug is not None and (not isinstance(slug, str) or not SLUG.fullmatch(slug)):
        raise ProjectConfigError('invalid project.slug')
    description = raw.get('description')
    if description is not None and (not isinstance(description, str) or len(description) > 4000):
        raise ProjectConfigError('invalid project.description')
    result = {}
    if name is not None:
        result['name'] = name
    if slug is not None:
        result['slug'] = slug
    if description is not None:
        result['description'] = description
    return result


def _normalize_agents(raw, root: Path, findings: list) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 100:
        raise ProjectConfigError('agents must be a list of at most 100 entries')
    agents = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectConfigError('agents[%d] must be a mapping' % index)
        unknown = sorted(set(item) - AGENT_KEYS)
        for key in unknown:
            _warn(findings, 'agents[%d].%s' % (index, key), 'unknown agent key ignored')
        identity = item.get('id')
        if not isinstance(identity, str) or not AGENT_ID.fullmatch(identity) or identity in seen:
            raise ProjectConfigError('invalid or duplicate agent id')
        kind = item.get('kind')
        if kind not in AGENT_KINDS:
            raise ProjectConfigError('agent %s kind must be maintenance or content' % identity)
        prompt = _resolve_prompt(item, root, findings)
        seen.add(identity)
        agents.append({
            'id': identity,
            'kind': kind,
            'prompt': prompt,
            'prompt_file': item.get('prompt_file') if item.get('prompt_file') is not None else None,
        })
    return agents


def _normalize_schedule(raw, workflow_id: str, findings: list) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProjectConfigError('workflow %s schedule must be a mapping' % workflow_id)
    unknown = sorted(set(raw) - SCHEDULE_KEYS)
    for key in unknown:
        _warn(findings, 'workflows.%s.schedule.%s' % (workflow_id, key), 'unknown schedule key ignored')
    enabled = raw.get('enabled', True)
    if type(enabled) is not bool:
        raise ProjectConfigError('workflow %s schedule.enabled must be a boolean' % workflow_id)
    has_interval = raw.get('interval_seconds') is not None
    has_cron = raw.get('cron') is not None
    if has_interval == has_cron:
        raise ProjectConfigError(
            'workflow %s schedule needs exactly one of cron or interval_seconds' % workflow_id
        )
    entry = {'enabled': enabled}
    if has_interval:
        interval = raw['interval_seconds']
        if type(interval) is not int or not 60 <= interval <= 31_536_000:
            raise ProjectConfigError('workflow %s interval_seconds out of range' % workflow_id)
        entry['interval_seconds'] = interval
        return entry
    expression = raw['cron']
    zone = raw.get('timezone', 'UTC')
    missed = raw.get('missed', 'once')
    concurrency = raw.get('concurrency', 'forbid')
    if not isinstance(expression, str) or not isinstance(zone, str):
        raise ProjectConfigError('workflow %s cron/timezone invalid' % workflow_id)
    if not isinstance(missed, str) or missed not in MISSED:
        raise ProjectConfigError('workflow %s missed must be skip, once, or catch-up' % workflow_id)
    if concurrency not in CONCURRENCY:
        raise ProjectConfigError('workflow %s concurrency must be forbid or allow' % workflow_id)
    cron.Cron(expression, zone)
    entry.update({
        'cron': expression,
        'timezone': zone,
        'missed': _normalize_missed(missed),
        'concurrency': concurrency,
    })
    return entry


def _normalize_workflows(raw, agent_ids: set, findings: list) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 20:
        raise ProjectConfigError('workflows must be a list of at most 20 entries')
    workflows = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectConfigError('workflows[%d] must be a mapping' % index)
        unknown = sorted(set(item) - WORKFLOW_KEYS)
        for key in unknown:
            _warn(findings, 'workflows[%d].%s' % (index, key), 'unknown workflow key ignored')
        identity = item.get('id')
        if not isinstance(identity, str) or not WORKFLOW_ID.fullmatch(identity) or identity in seen:
            raise ProjectConfigError('invalid or duplicate workflow id')
        if identity.startswith('cloud/'):
            raise ProjectConfigError('workflow id %r is reserved' % identity)
        steps = item.get('steps')
        if not isinstance(steps, list) or not 1 <= len(steps) <= 20:
            raise ProjectConfigError('workflow %s must have 1 to 20 steps' % identity)
        normalized_steps = []
        for step_index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise ProjectConfigError('workflow %s steps[%d] must be a mapping' % (identity, step_index))
            unknown_step = sorted(set(step) - STEP_KEYS)
            for key in unknown_step:
                _warn(
                    findings,
                    'workflows.%s.steps[%d].%s' % (identity, step_index, key),
                    'unknown step key ignored',
                )
            agent = step.get('agent')
            if not isinstance(agent, str) or agent not in agent_ids:
                raise ProjectConfigError(
                    'workflow %s steps[%d] references unknown agent' % (identity, step_index)
                )
            normalized_steps.append({'agent': agent})
        schedule = _normalize_schedule(item.get('schedule'), identity, findings)
        seen.add(identity)
        workflows.append({'id': identity, 'steps': normalized_steps, 'schedule': schedule})
    return workflows


def _normalize_services(raw, findings: list) -> list:
    """Service ids/roles for UI and supervision — not runtime image/mount specs."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 100:
        raise ProjectConfigError('services must be a list of at most 100 entries')
    services = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProjectConfigError('services[%d] must be a mapping' % index)
        unknown = sorted(set(item) - SERVICE_KEYS)
        for key in unknown:
            _warn(findings, 'services[%d].%s' % (index, key), 'unknown service key ignored')
        identity = item.get('id')
        if not isinstance(identity, str) or not SERVICE_ID.fullmatch(identity) or identity in seen:
            raise ProjectConfigError('invalid or duplicate service id')
        role = item.get('role')
        if role is not None and (not isinstance(role, str) or not 1 <= len(role) <= 64):
            raise ProjectConfigError('service %s role invalid' % identity)
        description = item.get('description')
        if description is not None and (not isinstance(description, str) or len(description) > 500):
            raise ProjectConfigError('service %s description invalid' % identity)
        # Reject accidental secret-bearing fields if someone pastes a Compose fragment.
        for banned in ('image', 'env', 'environment', 'env_files', 'command', 'volumes'):
            if banned in item:
                raise ProjectConfigError(
                    'service %s must not include host runtime field %r (keep digests/env on the host)'
                    % (identity, banned)
                )
        seen.add(identity)
        entry = {'id': identity}
        if role is not None:
            entry['role'] = role
        if description is not None:
            entry['description'] = description
        services.append(entry)
    return services


def parse_project_config(data: dict, root) -> dict:
    """Validate a mapping and resolve runsub.d prompts. Never returns env/secret values."""
    root = Path(root).resolve()
    if not isinstance(data, dict):
        raise ProjectConfigError('runsub.yaml must be a mapping')
    findings: list = []
    unknown = sorted(set(data) - TOP_KEYS)
    for key in unknown:
        _warn(findings, key, 'unknown top-level key ignored')
    version = data.get('version', SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ProjectConfigError('unsupported runsub.yaml version %r' % (version,))
    project = _normalize_project(data.get('project'), findings)
    agents = _normalize_agents(data.get('agents'), root, findings)
    workflows = _normalize_workflows(
        data.get('workflows'), {agent['id'] for agent in agents}, findings
    )
    services = _normalize_services(data.get('services'), findings)
    blockers = [item for item in findings if item['severity'] == 'blocker']
    return {
        'version': SCHEMA_VERSION,
        'project': project,
        'agents': agents,
        'workflows': workflows,
        'services': services,
        'findings': findings,
        'blockers': len(blockers),
        'schema': 'runsub-yaml-contract-v1',
    }


def load_project_config(root, path: Path | None = None) -> dict:
    """Load and validate runsub.yaml from a repository root."""
    root = Path(root).resolve()
    config_path = Path(path) if path else find_config_path(root)
    if config_path is None:
        raise ProjectConfigError('no runsub.yaml or runsub.yml in %s' % root)
    # Resolve before the root check so a symlink escape cannot be read.
    config_path = config_path.resolve()
    if config_path.name.endswith(EXAMPLE_SUFFIX) or config_path.name == 'runsub.example.yaml':
        raise ProjectConfigError('refusing to load example config %s' % config_path.name)
    if not config_path.is_relative_to(root):
        raise ProjectConfigError('config path escapes repository root')
    data = load_yaml_mapping(config_path)
    result = parse_project_config(data, root)
    result['path'] = str(config_path.relative_to(root))
    return result


def local_workflow_definition(config: dict, workflow_id: str) -> dict:
    """Map a yaml workflow + agents into the local State.workflow step shape.

    Content prompts are truncated to the existing topic bound (2000). Full prompt
    text remains on the parsed agents list for local use; it is never a secret store.
    """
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
                topic = agent['prompt'].strip()
                if len(topic) > 2000:
                    topic = topic[:2000]
                steps.append({'kind': 'content', 'topic': topic})
        return {'steps': steps}
    raise ProjectConfigError('unknown workflow %s' % workflow_id)
