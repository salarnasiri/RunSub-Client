"""Y2 read-only manifest CLI helpers: check / show / service alignment.

Wraps `project_config` (zero-dep loader). Never applies SQLite state and never
touches images/commands — those stay in host `services.json`.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from . import project_config
from .project_config import ProjectConfigError

DEFAULT_REPO = '/project'


def resolve_repo(path: str | Path | None) -> Path:
    return Path(path or DEFAULT_REPO).resolve()


def service_names_from_file(path: Path | None) -> set[str]:
    if path is None or not Path(path).is_file():
        return set()
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    services = data.get('services') if isinstance(data, dict) else None
    if not isinstance(services, list):
        return set()
    names = set()
    for item in services:
        if isinstance(item, dict) and isinstance(item.get('name'), str):
            names.add(item['name'])
    return names


def service_alignment(declared_ids, defined_names) -> list[dict]:
    """Cross-check yaml service ids against host services.json names."""
    declared = set(declared_ids)
    defined = set(defined_names)
    rows = []
    for name in sorted(declared | defined):
        if name in declared and name in defined:
            status = 'aligned'
        elif name in declared:
            status = 'declared_not_defined'
        else:
            status = 'defined_not_declared'
        rows.append({'id': name, 'status': status})
    return rows


def strip_prompts(manifest: dict) -> dict:
    """Copy suitable for `show` without `--prompts` (no prompt bodies)."""
    agents = []
    for agent in manifest.get('agents') or []:
        entry = {key: value for key, value in agent.items() if key != 'prompt'}
        if 'prompt' in agent:
            entry['promptChars'] = len(agent['prompt'])
        agents.append(entry)
    return {
        'version': manifest.get('version'),
        'project': manifest.get('project'),
        'agents': agents,
        'workflows': manifest.get('workflows') or [],
        'services': manifest.get('services') or [],
        'findings': manifest.get('findings') or [],
        'manifestSha': manifest.get('manifestSha'),
        'schema': manifest.get('schema'),
        'blockers': manifest.get('blockers', 0),
        **({'path': manifest['path']} if 'path' in manifest else {}),
    }


def load_for_cli(repo: Path) -> dict:
    return project_config.load_project_config(repo)


def check_report(repo: Path, services_path: Path | None = None) -> dict:
    """Load + validate; attach service alignment. Raises ProjectConfigError."""
    config = load_for_cli(repo)
    declared = [item['id'] for item in config.get('services') or []]
    defined = service_names_from_file(services_path)
    alignment = service_alignment(declared, defined)
    warnings = [item['message'] for item in config.get('findings') or [] if item.get('severity') in {'warning', 'note'}]
    for row in alignment:
        if row['status'] != 'aligned':
            warnings.append('service %s: %s' % (row['id'], row['status']))
    return {
        'ok': True,
        'manifestSha': config['manifestSha'],
        'version': config['version'],
        'workflows': len(config.get('workflows') or []),
        'schedules': sum(1 for item in config.get('workflows') or [] if item.get('schedule')),
        'services': len(declared),
        'agents': len(config.get('agents') or []),
        'serviceStatus': alignment,
        'warnings': warnings,
        'findings': config.get('findings') or [],
    }


def show_report(repo: Path, *, prompts: bool = False) -> dict:
    config = load_for_cli(repo)
    return config if prompts else strip_prompts(config)


def run_check(repo: Path, services_path: Path | None = None, stream=None) -> int:
    out = stream or sys.stdout
    err = sys.stderr
    try:
        report = check_report(repo, services_path)
    except ProjectConfigError as error:
        print(error.code, file=err)
        print(str(error), file=err)
        return 1
    except Exception as error:
        print('E_PATH', file=err)
        print(str(error), file=err)
        return 1
    print(json.dumps(report, sort_keys=True, indent=2), file=out)
    return 0


def run_show(repo: Path, *, prompts: bool = False, stream=None) -> int:
    out = stream or sys.stdout
    err = sys.stderr
    try:
        report = show_report(repo, prompts=prompts)
    except ProjectConfigError as error:
        print(error.code, file=err)
        print(str(error), file=err)
        return 1
    except Exception as error:
        print('E_PATH', file=err)
        print(str(error), file=err)
        return 1
    print(json.dumps(report, sort_keys=True, indent=2), file=out)
    return 0
