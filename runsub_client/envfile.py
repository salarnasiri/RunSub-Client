"""Compose-style env file loading for project-local variable files.

Load one or more KEY=VALUE files in order (later files win). Values are returned to
the caller and handed to Docker through the client's environment. They are never
placed on a command line.
"""
import os
import re
from pathlib import Path

NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
REFERENCE = re.compile(r'\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([-?])([^}]*))?\}')


def _unquote(raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in '"\'':
        return raw[1:-1], raw[0] == "'"
    return raw.split(' #', 1)[0].rstrip(), False


def parse(text):
    """Return an ordered {name: (raw value, literal)} mapping. Single-quoted values are marked literal."""
    entries = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        name, separator, raw = line.partition('=')
        name = name.strip()
        if not NAME.fullmatch(name):
            raise ValueError('Invalid env line %d' % number)
        # Compose accepts a bare KEY (no '=') as an empty value.
        if not separator:
            entries[name] = ('', False)
            continue
        entries[name] = _unquote(raw)
    return entries


def interpolate(value, lookup):
    """Expand ${NAME}, ${NAME:-default}, ${NAME:?message} and $$ like Compose. `lookup(name)` returns str or None."""
    def replace(match):
        if match.group(0) == '$$':
            return '$'
        name, operator, argument = match.groups()
        found = lookup(name)
        if operator == '-':
            return found if found else argument
        if operator == '?':
            if not found:
                raise ValueError('Required variable %s is not set' % name)
            return found
        return found or ''
    return REFERENCE.sub(replace, value)


def load(paths, base=None, process_env=None):
    """Load files in order (later files win). Interpolation prefers the process environment, then the files."""
    process_env = os.environ if process_env is None else process_env
    merged = {}
    for path in paths:
        file = Path(path)
        if not file.is_absolute() and base is not None:
            file = Path(base) / file
        merged.update(parse(file.read_text()))
    resolved = {}

    def lookup_in(chain):
        def lookup(name):
            if name in process_env:
                return process_env[name]
            if name not in merged:
                return None
            if name in chain:
                raise ValueError('Circular env reference: ' + name)
            value, literal = merged[name]
            return value if literal else interpolate(value, lookup_in(chain | {name}))
        return lookup

    for name, (value, literal) in merged.items():
        resolved[name] = value if literal else interpolate(value, lookup_in(frozenset({name})))
    return resolved


def names(paths, base=None):
    """Variable names only, for parity checks. Never returns values."""
    found = set()
    for path in paths:
        file = Path(path)
        if not file.is_absolute() and base is not None:
            file = Path(base) / file
        found.update(parse(file.read_text()))
    return found

