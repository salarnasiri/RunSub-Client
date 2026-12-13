"""Y6: one-time Compose → runsub.yaml + services.json draft generator (host review only)."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .compose_import import load_compose_gap
from .compose_parity import gap_dict, load_parity

SERVICE_ID = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,62}$')
BANNER = """# DRAFT - review before copying into your application repository.
# RunSub init --from-compose never writes into git or the install root without --out.
# Images must be digest-pinned in services.json before production use.
"""


def _slug(name: str) -> str:
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    return slug[:60] or 'project'


def draft_runsub_yaml(project_name: str, service_ids: list[str]) -> str:
    lines = [
        BANNER.rstrip(),
        'version: 1',
        '',
        'project:',
        '  name: %s' % json.dumps(project_name)[1:-1],
        '  slug: %s' % _slug(project_name),
        '  description: >',
        '    Draft from Docker Compose. Add agents and workflows after review.',
        '',
        # Omit empty agents/workflows - flow `[]` is E_YAML_FLOW under the runsub profile.
        'services:',
    ]
    for sid in service_ids:
        lines.append('  - id: %s' % sid)
        lines.append('    role: worker')
        lines.append('    description: Declared from Compose service name (edit role/description).')
    lines.append('')
    return '\n'.join(lines)


def draft_services_json(project_id: str, gap: dict) -> dict:
    services = []
    for row in gap.get('services') or []:
        sid = row['id']
        if not SERVICE_ID.fullmatch(sid):
            continue
        image = row.get('image') or 'REPLACE_WITH_DIGEST_PINNED_IMAGE'
        if '@sha256:' not in image:
            image = 'REPLACE_WITH_DIGEST@sha256:TODO'
        services.append({
            'name': sid,
            'image': image,
            'env': [],
            'description': 'Draft from Compose - review mounts, health, and egress locally.',
        })
    return {
        'project_id': project_id,
        'allow_egress': False,
        'services': services,
    }


def init_from_compose(
    compose_path: Path,
    *,
    out_dir: Path | None = None,
    digests_path: Path | None = None,
    bind_map_path: Path | None = None,
    project_name: str | None = None,
    full: bool = False,
) -> dict:
    """Return drafts and gap report. Writes files only when out_dir is set.

    With full=True, services.json comes from compose_parity (volumes/ports/health/env_files).
    Socket-using services are reported as blockers and omitted (Phase 3).
    Outside-project binds need ``bind_map_path`` or become blockers (never emitted as host escapes).
    """
    compose_path = Path(compose_path)
    name = project_name or compose_path.stem.replace('-', ' ').replace('_', ' ').title()
    if full:
        parity = load_parity(
            compose_path,
            digests_path=str(digests_path) if digests_path else None,
            bind_map_path=str(bind_map_path) if bind_map_path else None,
            project_dir=compose_path.parent,
        )
        gap = gap_dict(parity)
        service_ids = [sid for sid in parity['services_translated'] if SERVICE_ID.fullmatch(sid)]
        services_doc = parity['config']
        # Prefer a human project label in the yaml draft when provided.
        if project_name:
            name = project_name
        else:
            name = parity['project']
    else:
        gap = load_compose_gap(compose_path, str(digests_path) if digests_path else None)
        service_ids = [row['id'] for row in gap.get('services') or [] if SERVICE_ID.fullmatch(row.get('id', ''))]
        services_doc = draft_services_json('00000000-0000-4000-8000-000000000001', gap)
    yaml_text = draft_runsub_yaml(name, service_ids)
    result = {
        'runsub_yaml': yaml_text,
        'services_json': services_doc,
        'gap': gap,
        'blockers': gap.get('blockers', 0),
    }
    if out_dir is not None:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'runsub.yaml').write_text(yaml_text, encoding='utf-8')
        (out / 'services.json').write_text(json.dumps(services_doc, indent=2) + '\n', encoding='utf-8')
        (out / 'compose-gap.json').write_text(json.dumps(gap, indent=2) + '\n', encoding='utf-8')
    return result
