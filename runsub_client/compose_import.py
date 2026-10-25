"""Optional offline Compose → digest/gap helper.

Not project discovery. Source of truth remains runsub.yaml. This module only helps
operators translate a Compose file into host-local notes (digest pins / gap report)
when preparing services.json. Gap findings never include env values or secrets.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DIGEST = re.compile(r'^[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}$')
TAG_IMAGE = re.compile(r'^[a-zA-Z0-9._:/-]+$')


class ComposeImportError(ValueError):
    pass


def _require_yaml():
    try:
        import yaml  # type: ignore
    except ImportError as error:
        raise ComposeImportError('PyYAML is required (pip install pyyaml)') from error
    return yaml


def apply_digest(image: str, digests: dict[str, str]) -> tuple[str | None, str | None]:
    """Return (pinned_image, blocker_message). digests maps tag refs → sha256:…"""
    if not isinstance(image, str) or not image:
        return None, 'missing image'
    if DIGEST.fullmatch(image):
        return image, None
    pinned = digests.get(image)
    if not pinned:
        return None, 'image %r is not digest-pinned; supply an operator-approved digest' % image
    if not pinned.startswith('sha256:') or len(pinned) != 71:
        return None, 'digest for %r is malformed' % image
    # Strip tag when present on the last path segment.
    name = image
    last = image.rsplit('/', 1)[-1]
    if ':' in last:
        name = image.rsplit(':', 1)[0]
    return '%s@%s' % (name, pinned), None


def gap_report(compose: dict, digests: dict[str, str] | None = None) -> dict:
    """Read-only gap report for Compose services. Never opens env files or emits values."""
    digests = digests or {}
    services = compose.get('services') or {}
    if not isinstance(services, dict):
        raise ComposeImportError('compose services must be a mapping')
    findings = []
    translated = []
    for name, spec in services.items():
        if not isinstance(spec, dict):
            findings.append({'service': name, 'severity': 'blocker', 'message': 'service must be a mapping'})
            continue
        image = spec.get('image')
        if not image:
            findings.append({
                'service': name,
                'severity': 'blocker',
                'message': 'no image (build-only services need a published digest-pinned image)',
            })
            continue
        if not isinstance(image, str):
            findings.append({'service': name, 'severity': 'blocker', 'message': 'image must be a string'})
            continue
        # Do not interpolate env into the report — only note when the image looks like a reference.
        if '${' in image:
            findings.append({
                'service': name,
                'severity': 'blocker',
                'message': 'image contains an unevaluated ${} reference; resolve tags locally then pass --digests',
            })
            continue
        pinned, blocker = apply_digest(image, digests)
        if blocker:
            findings.append({'service': name, 'severity': 'blocker', 'message': blocker})
        else:
            translated.append({'id': name, 'image': pinned})
        if spec.get('env_file') or spec.get('environment'):
            findings.append({
                'service': name,
                'severity': 'note',
                'message': 'env_file/environment present in Compose; keep values on the host, names only in runtime config',
            })
        for volume in spec.get('volumes') or []:
            text = volume if isinstance(volume, str) else json.dumps(volume, sort_keys=True)
            if 'docker.sock' in text:
                findings.append({
                    'service': name,
                    'severity': 'blocker',
                    'message': 'Docker socket mounts are rejected by the runtime',
                })
    blockers = [item for item in findings if item['severity'] == 'blocker']
    return {
        'services': translated,
        'findings': findings,
        'blockers': len(blockers),
        'discovery': False,
        'note': 'Compose import is offline assistance only; project SoT is runsub.yaml',
    }


def _compose_safe_loader(yaml_mod):
    """SafeLoader that keeps yes/on/true/no/off/false as strings (Compose key parity).

    PyYAML's default implicit bool resolver turns ``ON: public`` into ``{True: …}``,
    which then crashes environment translation. Compose treats mapping keys as strings.
    """
    loader = type('ComposeSafeLoader', (yaml_mod.SafeLoader,), {})
    # Copy parent resolvers, dropping bool so ON/YES/TRUE stay plain scalars.
    resolvers = {}
    for first, entries in yaml_mod.SafeLoader.yaml_implicit_resolvers.items():
        kept = [(tag, regexp) for tag, regexp in entries if tag != 'tag:yaml.org,2002:bool']
        if kept:
            resolvers[first] = kept
    loader.yaml_implicit_resolvers = resolvers
    return loader


def load_compose_yaml(path) -> dict:
    """Load Compose YAML without echoing secret-bearing source lines on parse failure."""
    yaml = _require_yaml()
    compose_path = Path(path)
    try:
        source = compose_path.read_text(encoding='utf-8')
    except OSError as error:
        raise ComposeImportError('compose file could not be read') from error
    try:
        compose = yaml.load(source, Loader=_compose_safe_loader(yaml))
    except yaml.YAMLError:
        raise ComposeImportError('compose file could not be parsed (YAML syntax error)') from None
    if not isinstance(compose, dict):
        raise ComposeImportError('compose file must be a mapping')
    return compose


def load_compose_gap(path, digests_path=None) -> dict:
    compose = load_compose_yaml(path)
    digests = {}
    if digests_path:
        digests = json.loads(Path(digests_path).read_text(encoding='utf-8'))
        if not isinstance(digests, dict):
            raise ComposeImportError('digests file must be a JSON object')
    return gap_report(compose, digests)
